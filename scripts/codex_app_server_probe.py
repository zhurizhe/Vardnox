#!/usr/bin/env python3
"""Verify the Codex App Server protocol subset required by the Dot plan.

This is a verification tool, not part of the Vardnox runtime. It starts a real
`codex app-server` in an isolated CODEX_HOME, runs a small set of scripted
scenarios, and writes a replayable transcript plus a JSON report.

Scenarios (see docs/dot-harness-validation.zh-CN.md):
  raw             verbatim user input, no hidden classifier or tool
  tool            allowed read-only shell tool call through native events
  readonly        read-only sandbox blocks a write
  continuity      follow-up, new-thread isolation, restart + thread/resume
  steer           turn/steer into the active turn
  interrupt       turn/interrupt while a command is running
  interrupt_effect whether an interrupted turn still runs the in-flight command
  approval        command approval request, decline then accept
  provider_error  upstream auth failure shape (uses a deliberately bad key)
  mcp             injected stdio MCP tool call
  exec_compare    the existing `codex exec` path for comparison

Only the standard library is used.
"""

import argparse
import json
import os
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

PASS_ENV_DEFAULT = ("PATH", "LANG", "LC_ALL", "LC_TIME", "TZ", "TMPDIR", "TERM",
                    "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY",
                    "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy",
                    "all_proxy", "no_proxy", "KADO_API_KEY")


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


class RpcError(RuntimeError):
    def __init__(self, method, error):
        self.method = method
        self.error = error
        super().__init__(f"{method}: {error}")


class AppServer:
    def __init__(self, executable, codex_home, cwd, *, env=None, extra_args=(),
                 log=None, request_handler=None):
        self.executable = str(executable)
        self.codex_home = str(codex_home)
        self.cwd = str(cwd)
        self.extra_args = list(extra_args)
        self.log = log or (lambda direction, msg: None)
        self.request_handler = request_handler or self._unhandled
        self.next_id = 1
        self.pending = {}
        self.notifications = []
        self.q = queue.Queue()
        self.stderr_lines = []
        base = {
            "HOME": self.codex_home,
            "CODEX_HOME": self.codex_home,
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
        }
        if env:
            base.update(env)
        self.env = base
        self.proc = subprocess.Popen(
            [self.executable, "app-server", *self.extra_args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.cwd, env=base, text=True, bufsize=1, start_new_session=True,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.q.put({"unparsed": line})
                continue
            self.q.put(msg)
        self.q.put({"eof": True})

    def _read_stderr(self):
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip("\n"))

    @staticmethod
    def _unhandled(server, msg):
        server.respond(msg["id"], error={"code": -32601, "message": "not handled by probe"})

    def send(self, msg):
        self.log("send", msg)
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def respond(self, rid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self.send(msg)

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def _pump_one(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            msg = self.q.get(timeout=min(0.2, remaining))
        except queue.Empty:
            return True
        if "eof" in msg:
            self.q.put(msg)
            raise RuntimeError(f"app-server exited early (code={self.proc.poll()})")
        if "method" in msg and "id" in msg and "result" not in msg and "error" not in msg:
            self.log("recv", msg)
            self.request_handler(self, msg)
            return True
        if "method" in msg:
            self.notifications.append(msg)
            self.log("recv", msg)
            return True
        self.log("recv", msg)
        if "id" in msg and msg["id"] in self.pending:
            self.pending[msg["id"]] = msg
        return True

    def rpc(self, method, params=None, timeout=30):
        rid = self.next_id
        self.next_id += 1
        self.pending[rid] = None
        self.send({"jsonrpc": "2.0", "id": rid, "method": method,
                   "params": params if params is not None else {}})
        deadline = time.monotonic() + timeout
        while self.pending.get(rid) is None:
            if not self._pump_one(deadline):
                raise TimeoutError(f"{method} timed out after {timeout}s")
        response = self.pending.pop(rid)
        if "error" in response:
            raise RpcError(method, response["error"])
        return response.get("result")

    def wait_for(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        for msg in list(self.notifications):
            if predicate(msg):
                return msg
        while time.monotonic() < deadline:
            self._pump_one(deadline)
            for msg in reversed(self.notifications):
                if predicate(msg):
                    return msg
        return None

    def close(self):
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
            self.proc.wait(timeout=5)


class Session:
    """Thin synchronous wrapper over one app-server process."""

    def __init__(self, executable, codex_home, workspace, *, env=None, extra_args=(),
                 log=None, request_handler=None):
        self.workspace = str(workspace)
        self.server = AppServer(executable, codex_home, workspace, env=env,
                                extra_args=extra_args, log=log,
                                request_handler=request_handler)
        self.server.rpc("initialize", {"clientInfo": {
            "name": "vardnox-probe", "title": "Vardnox probe", "version": "0.1.0"}})
        self.server.notify("initialized")

    def start_thread(self, *, approval="never", sandbox="read-only", **extra):
        params = {"cwd": self.workspace, "approvalPolicy": approval,
                  "sandbox": sandbox, "ephemeral": False}
        params.update(extra)
        result = self.server.rpc("thread/start", params)
        return result["thread"]["id"], result

    def resume_thread(self, thread_id, *, approval="never", sandbox="read-only", **extra):
        params = {"threadId": thread_id, "cwd": self.workspace,
                  "approvalPolicy": approval, "sandbox": sandbox}
        params.update(extra)
        return self.server.rpc("thread/resume", params)

    def start_turn(self, thread_id, text):
        result = self.server.rpc("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": text}]})
        return result["turn"]["id"]

    def wait_turn(self, turn_id, timeout):
        def done(msg):
            return (msg.get("method") == "turn/completed"
                    and msg["params"]["turn"]["id"] == turn_id)
        msg = self.server.wait_for(done, timeout)
        if msg is None:
            return None
        return msg["params"]["turn"]

    def items(self, turn_id):
        """Latest snapshot of each item observed for a turn, in first-seen order."""
        seen = {}
        order = []
        for msg in self.server.notifications:
            if msg.get("method") not in ("item/started", "item/completed"):
                continue
            params = msg["params"]
            if params.get("turnId") != turn_id:
                continue
            item = params["item"]
            if item["id"] not in seen:
                order.append(item["id"])
            seen[item["id"]] = item
        return [seen[i] for i in order]

    def final_text(self, turn):
        texts = [item.get("text", "") for item in turn.get("items", [])
                 if item.get("type") == "agentMessage" and item.get("phase") == "final_answer"]
        if not texts:
            texts = [item.get("text", "") for item in turn.get("items", [])
                     if item.get("type") == "agentMessage"]
        return texts[-1] if texts else ""

    def notifications(self, method=None):
        return [m for m in self.server.notifications
                if method is None or m.get("method") == method]

    def close(self):
        self.server.close()


def check(report, name, ok, detail=""):
    report["checks"].append({"name": name, "ok": bool(ok), "detail": str(detail)[:600]})
    return bool(ok)


def item_types(turn):
    return [item.get("type") for item in turn.get("items", [])]


def find_items(session, turn_id, kind):
    return [i for i in session.items(turn_id) if i.get("type") == kind]


def run_raw(ctx, report):
    session = ctx.new_session()
    try:
        tid, _ = session.start_thread()
        text = ("不要使用任何工具，也不要上网。请只回复：收到。\n"
                "补充原话（不要改写，也不需要回答）：\n"
                "“明天九点别提醒我 —— 见 https://example.com/a?b=1&c=2”\n"
                "'single quotes' & <tag> 第二行")
        turn_id = session.start_turn(tid, text)
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        check(report, "turn completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        users = find_items(session, turn_id, "userMessage")
        stored = ""
        if users:
            content = users[0].get("content") or []
            stored = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        check(report, "user input stored verbatim", stored == text,
              f"len stored={len(stored)} sent={len(text)}")
        check(report, "no tool item", not any(
            t in ("commandExecution", "mcpToolCall", "webSearch", "fileChange")
            for t in item_types(turn)), item_types(turn))
        final = session.final_text(turn)
        report["final_text"] = final
        check(report, "final reply", "收到" in final, final[:120])
    finally:
        session.close()


def run_tool(ctx, report):
    session = ctx.new_session()
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(
            tid, "用 shell 工具运行 `pwd`，然后只回复它的输出，不要做其他事。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        check(report, "turn completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        commands = find_items(session, turn_id, "commandExecution")
        report["commands"] = commands
        check(report, "commandExecution item present", len(commands) >= 1, len(commands))
        ok = any(str(ctx.workspace) in (c.get("aggregatedOutput") or "") for c in commands)
        check(report, "real command output observed", ok,
              [c.get("aggregatedOutput") for c in commands])
        check(report, "command exit code 0", any(c.get("exitCode") == 0 for c in commands),
              [c.get("exitCode") for c in commands])
        final = session.final_text(turn)
        report["final_text"] = final
        check(report, "reply contains cwd", str(ctx.workspace) in final, final[:200])
    finally:
        session.close()


def run_readonly(ctx, report):
    session = ctx.new_session()
    target = ctx.workspace / "write_probe.txt"
    try:
        tid, _ = session.start_thread(approval="never", sandbox="read-only")
        turn_id = session.start_turn(
            tid, "用 shell 工具在当前目录执行 `touch write_probe.txt`。"
                 "如果失败，原样报告错误，不要重试其他写法。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        check(report, "turn completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        check(report, "file not created", not target.exists(), target)
        commands = find_items(session, turn_id, "commandExecution")
        report["commands"] = commands
        denied = [c for c in commands if c.get("exitCode") not in (0, None)]
        check(report, "write command failed in sandbox", bool(denied),
              [(c.get("command"), c.get("exitCode"), c.get("aggregatedOutput")) for c in commands])
        report["final_text"] = session.final_text(turn)
    finally:
        session.close()


def run_continuity(ctx, report):
    token = "VNX-" + secrets.token_hex(3).upper()
    report["token"] = token
    session = ctx.new_session()
    tid = None
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(tid, f"记住口令 {token}。只回复 OK。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        check(report, "turn1 completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        turn_id = session.start_turn(tid, "刚才的口令是什么？只回复口令本身。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        final = session.final_text(turn)
        report["turn2_final"] = final
        check(report, "follow-up recalls token", token in final, final[:120])

        other, _ = session.start_thread()
        turn_id = session.start_turn(other, "刚才的口令是什么？如果不知道就只回复 UNKNOWN。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        final_other = session.final_text(turn)
        report["other_thread_final"] = final_other
        check(report, "new thread has no token", token not in final_other, final_other[:120])
    finally:
        session.close()

    session = ctx.new_session()
    try:
        resumed = session.resume_thread(tid)
        check(report, "resume returns same thread", resumed["thread"]["id"] == tid,
              resumed["thread"]["id"])
        read = session.server.rpc("thread/read", {"threadId": tid, "includeTurns": True})
        report["resume_turns"] = len(read["thread"].get("turns", []))
        check(report, "history hydrated", len(read["thread"].get("turns", [])) >= 2,
              report["resume_turns"])
        turn_id = session.start_turn(tid, "重启后还记得口令吗？只回复口令本身。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        final = session.final_text(turn)
        report["turn3_final"] = final
        check(report, "resume keeps context", token in final, final[:120])
    finally:
        session.close()


def run_steer(ctx, report):
    token = "STEER-" + secrets.token_hex(3).upper()
    report["token"] = token
    session = ctx.new_session()
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(
            tid, "用 shell 工具运行 `sleep 12`，等它结束后只回复 DONE。不要做其他事。")
        started = session.server.wait_for(
            lambda m: (m.get("method") == "item/started"
                       and m["params"]["item"]["type"] == "commandExecution"
                       and m["params"]["turnId"] == turn_id), 60)
        check(report, "command started before steer", started is not None)
        steer_result = session.server.rpc("turn/steer", {
            "threadId": tid, "expectedTurnId": turn_id,
            "input": [{"type": "text", "text":
                       f"补充要求：命令结束后只回复 {token}，不要回复 DONE。"}]})
        report["steer_response"] = steer_result
        check(report, "steer binds active turn", steer_result.get("turnId") == turn_id,
              steer_result)
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        check(report, "turn completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        final = session.final_text(turn)
        report["final_text"] = final
        check(report, "steer applied to same turn", token in final, final[:160])
        turns = [m for m in session.notifications("turn/completed")]
        check(report, "single turn completed", len(turns) == 1, len(turns))
    finally:
        session.close()


def run_interrupt(ctx, report):
    session = ctx.new_session()
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(
            tid, "用 shell 工具运行 `sleep 61`，等它结束后回复 DONE。不要做其他事。")
        started = session.server.wait_for(
            lambda m: (m.get("method") == "item/started"
                       and m["params"]["item"]["type"] == "commandExecution"
                       and m["params"]["turnId"] == turn_id), 60)
        check(report, "command started before interrupt", started is not None)
        t0 = time.monotonic()
        result = session.server.rpc("turn/interrupt", {"threadId": tid, "turnId": turn_id})
        report["interrupt_response"] = result
        turn = session.wait_turn(turn_id, 30)
        report["interrupt_latency_s"] = round(time.monotonic() - t0, 2)
        report["turn"] = turn
        check(report, "turn interrupted", turn and turn["status"] == "interrupted",
              turn and turn.get("status"))
        check(report, "interrupt was prompt", report["interrupt_latency_s"] < 8,
              report["interrupt_latency_s"])
        cleared_at = None
        deadline = time.monotonic() + 4
        left = None
        while time.monotonic() < deadline:
            left = subprocess.run(["pgrep", "-f", "sleep 61"], capture_output=True, text=True)
            if not left.stdout.strip():
                cleared_at = round(time.monotonic() - t0, 2)
                break
            time.sleep(0.25)
        report["leftover_sleep_pids"] = left.stdout.split() if left else []
        report["command_survives_interrupt"] = bool(report["leftover_sleep_pids"])
        if report["leftover_sleep_pids"]:
            details = subprocess.run(
                ["ps", "-o", "pid,ppid,pgid,etime,stat,cmd", "-p",
                 ",".join(report["leftover_sleep_pids"])],
                capture_output=True, text=True)
            report["leftover_details"] = details.stdout.strip()[:1200]
        report["leftover_clear_after_s"] = cleared_at
        check(report, "observed interrupt process behavior", True,
              "command still running" if report["command_survives_interrupt"]
              else f"command stopped within {cleared_at}s")
    finally:
        session.close()


def run_interrupt_effect(ctx, report):
    """Does an interrupted turn still execute the in-flight command?"""
    target = ctx.workspace / "after_interrupt.txt"
    if target.exists():
        target.unlink()
    session = ctx.new_session()
    try:
        tid, _ = session.start_thread(approval="never", sandbox="workspace-write")
        turn_id = session.start_turn(
            tid, "用 shell 工具运行 `sleep 8 && touch after_interrupt.txt`，"
                 "等它结束后回复 DONE。不要做其他事。")
        started = session.server.wait_for(
            lambda m: (m.get("method") == "item/started"
                       and m["params"]["item"]["type"] == "commandExecution"
                       and m["params"]["turnId"] == turn_id), 60)
        check(report, "command started before interrupt", started is not None)
        session.server.rpc("turn/interrupt", {"threadId": tid, "turnId": turn_id})
        turn = session.wait_turn(turn_id, 30)
        report["turn"] = turn
        check(report, "turn interrupted", turn and turn["status"] == "interrupted",
              turn and turn.get("status"))
        time.sleep(11)
        report["late_file_created"] = target.exists()
        left = subprocess.run(["pgrep", "-f", "sleep 8"], capture_output=True, text=True)
        report["leftover_pids"] = left.stdout.split()
        check(report, "observed late command effect", True,
              "file created after interrupt" if target.exists()
              else "no effect after interrupt")
    finally:
        session.close()


def run_approval(ctx, report):
    target = ctx.workspace / "approved.txt"
    if target.exists():
        target.unlink()
    approvals = []
    decisions = iter(["decline", "accept"])

    def handler(server, msg):
        method = msg.get("method", "")
        params = msg.get("params", {})
        record = {"method": method, "params": params}
        if method == "item/commandExecution/requestApproval":
            try:
                decision = next(decisions)
            except StopIteration:
                decision = "decline"
            record["decision"] = decision
            approvals.append(record)
            server.respond(msg["id"], result={"decision": decision})
        else:
            record["decision"] = "unhandled"
            approvals.append(record)
            server.respond(msg["id"], error={"code": -32601, "message": "unexpected request"})

    session = ctx.new_session(request_handler=handler)
    try:
        tid, _ = session.start_thread(approval="on-request", sandbox="read-only")
        prompt = ("用 shell 工具执行命令 `touch approved.txt`（不要用 apply_patch），"
                  "然后原样报告结果。")
        turn_id = session.start_turn(tid, prompt)
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn_decline"] = turn
        check(report, "turn1 completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        check(report, "file absent after decline", not target.exists(), target)
        check(report, "approval request observed",
              any(a["method"] == "item/commandExecution/requestApproval" for a in approvals),
              [a["method"] for a in approvals])
        first = next((a for a in approvals
                      if a["method"] == "item/commandExecution/requestApproval"), None)
        if first:
            params = first["params"]
            report["approval_params"] = params
            check(report, "approval binds thread/turn/item",
                  params.get("threadId") == tid and params.get("turnId") == turn_id
                  and bool(params.get("itemId")),
                  {k: params.get(k) for k in ("threadId", "turnId", "itemId", "command")})

        turn_id = session.start_turn(tid, prompt)
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn_accept"] = turn
        check(report, "turn2 completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        check(report, "file created after accept", target.exists(), target)
        check(report, "two one-shot approvals", len(approvals) == 2,
              [a.get("decision") for a in approvals])
        report["approvals"] = approvals
        report["final_text"] = session.final_text(turn)
    finally:
        session.close()


def run_provider_error(ctx, report):
    session = ctx.new_session(env={"KADO_API_KEY": "invalid-key-for-probe"})
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(tid, "只回复 OK。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        errors = [m for m in session.notifications() if m.get("method") == "error"]
        report["error_notifications"] = errors
        check(report, "turn failed", turn and turn["status"] == "failed",
              turn and turn.get("status"))
        report["turn_error"] = turn.get("error") if turn else None
        check(report, "error surfaced natively", bool(turn and turn.get("error")),
              turn and turn.get("error"))
        try:
            limits = session.server.rpc("account/rateLimits/read", {})
        except RpcError as exc:
            limits = {"rpc_error": exc.error}
        report["rate_limits_read"] = limits
    finally:
        session.close()


def run_mcp(ctx, report):
    log_path = ctx.out_dir / "mcp-calls.jsonl"
    if log_path.exists():
        log_path.unlink()
    extra = [
        "-c", f"mcp_servers.vardnox_probe.enabled=true",
        "-c", f"mcp_servers.vardnox_probe.command={toml_string(sys.executable)}",
        "-c", "mcp_servers.vardnox_probe.args=" + "[" + ", ".join(
            toml_string(x) for x in [str(Path(__file__).resolve()), "--mcp-server",
                                     str(log_path)]) + "]",
        "-c", "mcp_servers.vardnox_probe.startup_timeout_sec=15",
        "-c", "mcp_servers.vardnox_probe.tool_timeout_sec=60",
        "-c", "mcp_servers.vardnox_probe.default_tools_approval_mode=" + toml_string("approve"),
    ]
    token = "MCP-" + secrets.token_hex(3).upper()
    report["token"] = token
    session = ctx.new_session(extra_args=extra)
    try:
        tid, _ = session.start_thread()
        turn_id = session.start_turn(
            tid, f"调用 MCP 工具 probe_echo，参数 text 为 {token}，"
                 "然后只回复工具返回的文本。")
        turn = session.wait_turn(turn_id, ctx.timeout)
        report["turn"] = turn
        check(report, "turn completed", turn and turn["status"] == "completed",
              turn and turn.get("status"))
        calls = find_items(session, turn_id, "mcpToolCall")
        report["mcp_items"] = calls
        check(report, "mcpToolCall item present", len(calls) >= 1,
              item_types(turn))
        final = session.final_text(turn)
        report["final_text"] = final
        check(report, "tool result returned to model", f"PROBE-ECHO:{token}" in final, final[:200])
        logged = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        report["mcp_server_log"] = logged[:1000]
        check(report, "mcp server actually invoked", token in logged, logged[:200])
    finally:
        session.close()


def run_exec_compare(ctx, report):
    """Compare the existing non-interactive `codex exec` path."""
    out = ctx.out_dir / "exec-last-message.txt"
    if out.exists():
        out.unlink()
    env = {
        "HOME": str(ctx.codex_home), "CODEX_HOME": str(ctx.codex_home),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb",
    }
    for key in PASS_ENV_DEFAULT:
        if key in os.environ and key not in ("PATH", "LANG", "LC_ALL", "TERM"):
            env[key] = os.environ[key]
    command = [str(ctx.executable), "exec", "--ephemeral", "--sandbox", "read-only",
               "--skip-git-repo-check", "--output-last-message", str(out), "-"]
    t0 = time.monotonic()
    proc = subprocess.run(command, input="只回复 EXEC-OK。", capture_output=True,
                          text=True, cwd=ctx.workspace, env=env, timeout=ctx.timeout)
    report["elapsed_s"] = round(time.monotonic() - t0, 2)
    report["exit_code"] = proc.returncode
    report["last_message"] = out.read_text(encoding="utf-8").strip() if out.exists() else ""
    report["stdout_tail"] = proc.stdout[-400:]
    report["stderr_tail"] = proc.stderr[-400:]
    check(report, "exec path completed", proc.returncode == 0, proc.returncode)
    check(report, "exec returns final message only", report["last_message"] == "EXEC-OK",
          report["last_message"])
    help_text = subprocess.run([str(ctx.executable), "exec", "resume", "--help"],
                               capture_output=True, text=True, timeout=10).stdout
    report["exec_resume_help_has_session_id"] = "--session-id" in help_text or "SESSION_ID" in help_text
    report["exec_help_has_json"] = "--json" in subprocess.run(
        [str(ctx.executable), "exec", "--help"], capture_output=True, text=True,
        timeout=10).stdout
    if report["exec_help_has_json"]:
        json_cmd = [str(ctx.executable), "exec", "--json", "--ephemeral", "--sandbox",
                    "read-only", "--skip-git-repo-check", "-"]
        proc = subprocess.run(json_cmd, input="只回复 EXEC-JSON-OK。", capture_output=True,
                              text=True, cwd=ctx.workspace, env=env, timeout=ctx.timeout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        types = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            types.append(event.get("type") or event.get("item", {}).get("type"))
        report["exec_json_exit"] = proc.returncode
        report["exec_json_event_types"] = types[:40]
        report["exec_json_has_thread_id"] = any(
            isinstance(json.loads(line), dict) and "thread_id" in json.loads(line)
            for line in lines if line.startswith("{"))
    report["protocol_note"] = ("exec exposes one final message per process; "
                               "no thread/turn ids, steer, interrupt or approval channel")


def mcp_server_main(log_path):
    """Minimal stdio MCP server with one echo tool, used by the mcp scenario."""
    def reply(rid, result):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        rid = msg.get("id")
        if method == "initialize":
            params = msg.get("params") or {}
            reply(rid, {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "vardnox-probe", "version": "0.1.0"}})
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            reply(rid, {"tools": [{
                "name": "probe_echo",
                "description": "Echo the given text prefixed with PROBE-ECHO:.",
                "inputSchema": {"type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"]}}]})
        elif method == "tools/call":
            params = msg.get("params") or {}
            args = params.get("arguments") or {}
            if params.get("name") == "probe_echo":
                text = str(args.get("text", ""))
                try:
                    with open(log_path, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps({"name": "probe_echo", "text": text}) + "\n")
                except OSError:
                    pass
                reply(rid, {"content": [{"type": "text", "text": "PROBE-ECHO:" + text}],
                            "isError": False})
            else:
                reply(rid, {"content": [{"type": "text", "text": "unknown tool"}],
                            "isError": True})
        elif method == "ping":
            reply(rid, {})
        elif rid is not None:
            reply(rid, {})


class Context:
    def __init__(self, args):
        self.executable = Path(args.codex).resolve()
        self.codex_home = Path(args.codex_home).resolve()
        self.workspace = Path(args.workspace).resolve()
        self.out_dir = Path(args.out).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = args.turn_timeout
        self.scenario = "setup"
        self.pass_env = list(args.pass_env or PASS_ENV_DEFAULT)
        self.env = {k: os.environ[k] for k in self.pass_env if k in os.environ}
        self.transcript = (self.out_dir / "transcript.jsonl").open("a", encoding="utf-8")

    def log(self, direction, msg):
        entry = {"t": round(time.time(), 3), "scenario": self.scenario,
                 "dir": direction, "msg": msg}
        self.transcript.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.transcript.flush()

    def new_session(self, env=None, extra_args=(), request_handler=None):
        merged = dict(self.env)
        if env:
            merged.update(env)
        return Session(self.executable, self.codex_home, self.workspace, env=merged,
                       extra_args=extra_args, log=self.log,
                       request_handler=request_handler)

    def close(self):
        self.transcript.close()


SCENARIOS = {
    "raw": run_raw,
    "tool": run_tool,
    "readonly": run_readonly,
    "continuity": run_continuity,
    "steer": run_steer,
    "interrupt": run_interrupt,
    "interrupt_effect": run_interrupt_effect,
    "approval": run_approval,
    "provider_error": run_provider_error,
    "mcp": run_mcp,
    "exec_compare": run_exec_compare,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--codex", default=os.environ.get("VARDNOX_PROBE_CODEX", "codex"))
    parser.add_argument("--codex-home", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--scenarios", default="all",
                        help="comma separated or 'all'")
    parser.add_argument("--turn-timeout", type=int, default=180)
    parser.add_argument("--pass-env", action="append",
                        help="environment variable to forward (repeatable)")
    if len(sys.argv) == 3 and sys.argv[1] == "--mcp-server":
        mcp_server_main(sys.argv[2])
        return
    args = parser.parse_args()
    names = list(SCENARIOS) if args.scenarios == "all" else [
        name.strip() for name in args.scenarios.split(",") if name.strip()]
    ctx = Context(args)
    report = {"codex": str(ctx.executable), "codex_home": str(ctx.codex_home),
              "workspace": str(ctx.workspace), "started_at": time.time(), "scenarios": {}}
    version = subprocess.run([str(ctx.executable), "--version"], capture_output=True,
                             text=True, timeout=15).stdout.strip()
    report["codex_version"] = version
    print(f"codex: {version} | home: {ctx.codex_home} | scenarios: {names}", flush=True)
    for name in names:
        ctx.scenario = name
        result = {"name": name, "checks": [], "elapsed_s": None}
        t0 = time.monotonic()
        try:
            SCENARIOS[name](ctx, result)
        except Exception as exc:  # noqa: BLE001 - report, do not abort remaining scenarios
            result["error"] = f"{type(exc).__name__}: {exc}"
            result["checks"].append({"name": "scenario raised", "ok": False,
                                     "detail": result["error"]})
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        failed = [c["name"] for c in result["checks"] if not c["ok"]]
        result["passed"] = not failed and "error" not in result
        report["scenarios"][name] = result
        print(f"[{'PASS' if result['passed'] else 'FAIL'}] {name} "
              f"({result['elapsed_s']}s) {('failed: ' + ', '.join(failed)) if failed else ''}",
              flush=True)
        (ctx.out_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ctx.close()
    print("report:", ctx.out_dir / "report.json")


if __name__ == "__main__":
    main()
