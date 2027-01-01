"""Codex App Server stdio client. Codex owns the conversation and the agent loop."""

from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import threading
import time


# Tool errors are fixed lowercase snake_case codes. Anything else is never relayed.
SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}\Z")


class NativeError(RuntimeError):
    """Only stable codes cross the boundary. Server errors may contain private inputs."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Reply:
    thread: str
    turn: str
    text: str


def _failure(turn):
    if turn.get("status") == "interrupted":
        return "interrupted"
    info = (turn.get("error") or {}).get("codexErrorInfo")
    if isinstance(info, dict):
        for name in ("httpConnectionFailed", "responseStreamConnectionFailed",
                     "responseStreamDisconnected", "responseTooManyFailedAttempts"):
            detail = info.get(name)
            if isinstance(detail, dict):
                return {401: "auth", 403: "auth", 429: "rate_limit"}.get(
                    detail.get("httpStatusCode"), "network")
    if info in ("unauthorized", "authenticationFailed"):
        return "auth"
    if info == "usageLimitExceeded":
        return "quota"
    return "process_exit"


def stop_group(proc):
    """End the owned group even if the leader already reported an interrupted turn."""
    for sig, grace in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.5)):
        proc.poll()
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        end = time.monotonic() + grace
        while time.monotonic() < end:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return proc.poll() is not None
            time.sleep(.025)
    return False


class AppServer:
    """One owner per subprocess. A persisted native thread can outlive the process."""

    def __init__(self, executable: str, profile: Path, workspace: Path, env: dict, *,
                 launcher=(), overrides=()):
        self.workspace = str(workspace)
        self.messages = queue.Queue(maxsize=256)
        self.closed = threading.Event()
        self.serial = 0
        self.thread = self.active = None
        self.dispatch = self.approve = None
        self.done = None
        self.starting = False
        self.early = []
        self._close_done = False
        self.deadline = time.monotonic() + 15
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        disabled = ("plugins", "remote_plugin", "apps", "plugin_sharing", "recommended_plugins",
                    "goals", "hooks", "shell_tool", "shell_snapshot", "view_image",
                    "browser_use", "browser_use_external", "computer_use", "image_generation",
                    "code_mode", "code_mode_host", "memories", "external_agent_memory_import",
                    "api_key_model_discovery", "respect_system_proxy", "system_proxy_fallback",
                    "unbounded_connection_retries")
        flags = [arg for feature in disabled for arg in ("--disable", feature)] + [
                 "--enable", "skip_host_skill_discovery",
                 "-c", "agents.enabled=false", "-c", 'web_search="disabled"',
                 "-c", "analytics.enabled=false", "-c", "check_for_update_on_startup=false"]
        # Never inherit the bridge's environment, user login, checkout or global config.
        process_env = {"PATH": os.defpath, "HOME": str(profile),
                       "CODEX_HOME": str(profile), "LANG": "C.UTF-8", "TERM": "dumb", **env}
        self.proc = subprocess.Popen(
            [*launcher, executable, "app-server", *flags, *overrides],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=workspace, env=process_env, start_new_session=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self._rpc("initialize", {"clientInfo": {"name": "vardnox", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self._send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def _read(self):
        def emit(value):
            while not self.closed.is_set():
                try:
                    self.messages.put(value, timeout=.2)
                    return
                except queue.Full:
                    pass
        try:
            while not self.closed.is_set():
                line = self.proc.stdout.readline(8 * 1024 * 1024)
                if not line.endswith(b"\n"):
                    break
                message = json.loads(line)
                if not isinstance(message, dict):
                    break
                emit(message)
        except (ValueError, OSError, RecursionError):
            pass
        finally:
            emit(None)

    def _send(self, message):
        try:
            data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False,
                              allow_nan=False).encode() + b"\n"
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise NativeError("process_exit") from None

    def _request(self, message):
        method, p = message["method"], message.get("params", {})
        reply = {"id": message["id"]}
        current = self.active and (p.get("threadId"), p.get("turnId")) == (self.thread, self.active)
        if method == "item/tool/call":
            ok, payload = False, {"error": "stale_or_invalid_call"}
            if (current and not p.get("namespace") and isinstance(p.get("arguments"), dict)
                    and isinstance(p.get("callId"), str) and p["callId"]
                    and isinstance(p.get("tool"), str)):
                try:
                    payload = self.dispatch(p["tool"], p["arguments"], p["callId"])
                    ok = True
                except ValueError as exc:
                    # A tool may opt into an explicitly public error. Never relay a raw exception.
                    code = getattr(exc, "public_code", None)
                    if not isinstance(code, str) or not SAFE_CODE.fullmatch(code):
                        message = str(exc)
                        code = message if SAFE_CODE.fullmatch(message) else "invalid_arguments"
                    payload = {"error": code}
            text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if len(text.encode()) > 64000:
                ok, text = False, '{"error":"result_too_large"}'
            reply["result"] = {"success": ok, "contentItems": [{"type": "inputText", "text": text}]}
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            allowed = (current and self.approve and p.get("itemId") and self.approve(method, p))
            reply["result"] = {"decision": "accept" if allowed else "decline"}
        elif method == "item/permissions/requestApproval":
            reply["result"] = {"permissions": {}, "scope": "turn"}
        elif method == "item/tool/requestUserInput":
            reply["result"] = {"answers": {}}
        else:
            reply["error"] = {"code": -32601, "message": "unsupported request"}
        self._send(reply)

    def _pump(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise NativeError("timeout")
        try:
            msg = self.messages.get(timeout=min(.15, left))
        except queue.Empty:
            return None
        if msg is None:
            raise NativeError("process_exit")
        if "method" not in msg:
            return msg
        if self.starting and ("id" in msg or msg["method"] == "turn/completed"):
            if len(self.early) >= 32:
                raise NativeError("invalid_reply")
            self.early.append(msg)
            return None
        if "id" in msg:
            self._request(msg)
            return None
        p = msg.get("params") or {}
        if msg["method"] == "turn/completed" and p.get("threadId") == self.thread:
            turn = p.get("turn", {})
            if self.active and turn.get("id") == self.active:
                self.done = turn
        return None

    def _rpc(self, method, params):
        self.serial += 1
        ident = self.serial
        self._send({"method": method, "id": ident, "params": params})
        while True:
            msg = self._pump()
            if msg and msg.get("id") == ident:
                if "error" in msg or not isinstance(msg.get("result"), dict):
                    raise NativeError("resume_failed" if method == "thread/resume" else "rpc_failed")
                return msg["result"]

    def turn(self, text, thread, tools, instructions, dispatch, timeout, *,
             on_start=None, control=None, approve=None):
        self.deadline = time.monotonic() + timeout
        self.done = None
        params = {"cwd": self.workspace, "approvalPolicy": "never", "sandbox": "read-only",
                  "developerInstructions": instructions}
        if thread:
            opened = self._rpc("thread/resume", dict(params, threadId=thread, excludeTurns=True))
        else:
            opened = self._rpc("thread/start", dict(params, dynamicTools=tools, ephemeral=False))
        self.thread = opened["thread"]["id"]
        if not self.thread or thread and thread != self.thread:
            raise NativeError("thread_mismatch")
        self.dispatch, self.approve = dispatch, approve
        self.starting = True
        try:
            value = self._rpc("turn/start", {"threadId": self.thread,
                               "input": [{"type": "text", "text": text}]})
        finally:
            self.starting = False
        self.active = value["turn"]["id"]
        if not self.active:
            raise NativeError("invalid_reply")
        try:
            if on_start:
                on_start(self.thread, self.active)
            for msg in self.early:
                p = msg.get("params") or {}
                if "id" in msg:
                    self._request(msg)
                elif (p.get("threadId") == self.thread
                      and p.get("turn", {}).get("id") == self.active):
                    self.done = p["turn"]
            self.early.clear()
            while self.done is None:
                action = control() if control else None
                if action == "interrupt":
                    self.deadline = min(self.deadline, time.monotonic() + 2)
                    try:
                        self._rpc("turn/interrupt", {"threadId": self.thread, "turnId": self.active})
                    finally:
                        self.close()
                    raise NativeError("interrupted")
                if isinstance(action, tuple) and action[0] == "steer":
                    response = self._rpc("turn/steer", {"threadId": self.thread,
                        "expectedTurnId": self.active, "input": [{"type": "text", "text": action[1]}]})
                    if response.get("turnId") != self.active:
                        raise NativeError("thread_mismatch")
                self._pump()
            if self.done.get("status") != "completed":
                raise NativeError(_failure(self.done))
            answers = [i["text"] for i in self.done.get("items", [])
                       if i.get("type") == "agentMessage" and i.get("phase") in ("final_answer", None)
                       and isinstance(i.get("text"), str) and i["text"].strip()]
            if not answers:
                raise NativeError("no_reply")
            return Reply(self.thread, self.active, answers[-1])
        finally:
            self.active = self.approve = self.dispatch = None

    def close(self):
        if self._close_done:
            return
        self.closed.set()
        stopped = stop_group(self.proc)
        with suppress(OSError):
            self.proc.stdin.close()
        self.reader.join(timeout=1)
        if not self.reader.is_alive():
            self.proc.stdout.close()
        if not stopped:
            raise NativeError("needs_review")
        self._close_done = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
