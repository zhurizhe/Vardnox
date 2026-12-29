#!/usr/bin/env python3
"""Explicit Linux process-lifecycle check for restricted Slack browsing (R07).

Run on Linux with the candidate package installed (not part of the default unit
suite because it drives real worker/supervisor processes):

    python3 scripts/linux_browser_lifecycle_check.py

For each blocking point (initialize, navigate, snapshot) it verifies:
  * total timeout: task failed/timeout, charged once, MCP process group and its
    child are gone and the output directory is removed before the slot is reusable;
  * strong kill of the worker: the supervisor keeps the lock, a second worker is
    refused, the orphaned MCP group/output are reaped, and the next worker
    recovers the task as interrupted without charging again;
  * group exit (leader dies, child survives): the reader reaps the whole group
    and removes the output directory before the slot is reusable.
"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vardnox.core.browser import session_slot  # noqa: E402
from vardnox.core.state import State  # noqa: E402
from vardnox.home import initialize  # noqa: E402
from vardnox import slack  # noqa: E402

PHASES = ("initialize", "navigate", "snapshot")

MCP_STUB = '''#!{python}
import json, os, pathlib, subprocess, sys, time
phase = {phase!r}
marker = pathlib.Path({marker!r})
args = sys.argv[1:]
if "--version" in args:
    print("Playwright MCP 0.0.88"); sys.exit(0)
if "--help" in args:
    print("--headless --isolated --timeout-navigation --idle-timeout --no-webmcp "
          "--block-service-workers --output-dir --allowed-origins"); sys.exit(0)
out = pathlib.Path(args[args.index("--output-dir") + 1])
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
def record():
    marker.write_text(json.dumps({{"pid": os.getpid(), "pgid": os.getpgrp(),
                                  "child": child.pid, "output_dir": str(out)}}))
record()
def block():
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        time.sleep(0.05)
def reply(i, result):
    print(json.dumps({{"jsonrpc": "2.0", "id": i, "result": result}}), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        if phase == "initialize":
            block()
        reply(msg["id"], {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "serverInfo": {{}}}})
    elif method == "tools/call":
        name = msg["params"]["name"]
        if name == "browser_navigate":
            if phase == "navigate":
                block()
            text = "### Page\\n- Page URL: https://example.com/\\n- Page Title: Example Domain\\n"
            reply(msg["id"], {{"content": [{{"type": "text", "text": text}}], "isError": False}})
        elif name == "browser_snapshot":
            if phase == "snapshot":
                block()
            text = ("### Page\\n- Page URL: https://example.com/\\n- Page Title: Example Domain\\n"
                    "### Snapshot r1\\n```yaml\\n- paragraph: body\\n```")
            reply(msg["id"], {{"content": [{{"type": "text", "text": text}}], "isError": False}})
'''

CODEX_STUB = '''#!{python}
import json, pathlib, subprocess, sys, time, tomllib
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli offline"); sys.exit(0)
if args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config"); sys.exit(0)
overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
parsed = tomllib.loads("\\n".join(overrides)) if overrides else {{}}
server = parsed.get("mcp_servers", {{}}).get("vardnox_browser")
sys.stdin.read()
reply = "普通聊天回复"
if server:
    proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    def call(i, method, params):
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)) + "\\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())
    call(1, "initialize", {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "clientInfo": {{"name": "codex", "version": "1"}}}})
    call(2, "tools/list", {{}})
    out = call(3, "tools/call", {{"name": "read_page", "arguments": {{}}}})["result"]
    reply = "网页内容"
    # Keep the old harness alive briefly after the worker dies so the
    # supervisor lock protection can be observed deterministically.
    time.sleep(1.5)
    proc.stdin.close(); proc.wait(timeout=5)
pathlib.Path(args[args.index("--output-last-message") + 1]).write_text(reply)
'''


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Reaped-but-zombie counts as dead for our purpose only after wait; check state.
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except OSError:
        return False


def wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def wait_clean(home: Path, output: Path, timeout: float = 10.0) -> bool:
    """Wait until the supervisor has removed the output and managed task dirs."""
    runs = home / "runtime/codex-runs"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        leftovers = list(runs.iterdir()) if runs.exists() else []
        if not output.exists() and not leftovers:
            return True
        time.sleep(0.05)
    return False


def write_config(root: Path, codex: Path, mcp: Path) -> Path:
    config = root / "home" / "config.toml"
    config.write_text(f"""execution_enabled = true
timeout_seconds = 2

[harness]
name = "codex"
executable = {json.dumps(str(codex))}

[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
headless = true
max_concurrent_sessions = 1
navigation_timeout_seconds = 30
idle_timeout_seconds = 60
command = {json.dumps(str(mcp))}

[policy]
failure_threshold = 10
daily_call_limit = 100

[slack]
enabled = true
app_id = "A1"
team_id = "T1"
user_id = "U1"
""", encoding="utf-8")
    return config


def queue_browser_task(home: Path) -> int:
    state = State(home)
    slack._prepare(state)
    with state.write_transaction():
        task_id = state.enqueue("浏览 https://example.com/ 测试", time.time())
        state.db.execute("""INSERT INTO slack_messages
            (task_id,event_id,app_id,team_id,user_id,bot_id,channel,thread_ts,browser_url)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (task_id, f"Ev{task_id}", "A1", "T1", "U1", "B1", "D1", "1.1",
             "https://example.com/"))
        state.db.execute("INSERT INTO browser_tasks(task_id, browser_url) VALUES (?, ?)",
                         (task_id, "https://example.com/"))
    state.db.close()
    return task_id


def task_row(home: Path, task_id: int):
    db = sqlite3.connect(home / "tasks/state.sqlite3")
    row = db.execute("SELECT status, error_code FROM tasks WHERE id=?", (task_id,)).fetchone()
    attempts = db.execute("SELECT count(*) FROM call_attempts WHERE task_id=?", (task_id,)).fetchone()[0]
    db.close()
    return row, attempts


def slot_free(home: Path) -> bool:
    with session_slot(home, 1):
        return True


def run_worker(home: Path, timeout: float = 30.0):
    return subprocess.Popen(
        [sys.executable, "-m", "vardnox", "--home", str(home), "work", "--execute", "--once"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True)


def wait_marker(marker: Path, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists():
            try:
                return json.loads(marker.read_text())
            except ValueError:
                pass
        time.sleep(0.05)
    raise AssertionError("MCP did not reach the blocking point")


def wait_task_done(home: Path, task_id: int, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row, attempts = task_row(home, task_id)
        if row[0] not in ("queued", "running"):
            return row, attempts
        time.sleep(0.1)
    raise AssertionError("task did not finish")


def cleanup(procs, root: Path):
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            pass


def scenario(root: Path, phase: str, kind: str) -> None:
    case = root / f"{phase}-{kind}"
    case.mkdir(parents=True)
    home = case / "home"
    initialize(home)
    marker = case / "marker.json"
    codex = case / "codex"
    mcp = case / "mcp-stub"
    codex.write_text(CODEX_STUB.format(python=sys.executable), encoding="utf-8")
    mcp.write_text(MCP_STUB.format(python=sys.executable, phase=phase, marker=str(marker)),
                   encoding="utf-8")
    codex.chmod(0o700)
    mcp.chmod(0o700)
    write_config(case, codex, mcp)
    task_id = queue_browser_task(home)
    procs = []
    try:
        worker = run_worker(home)
        procs.append(worker)
        info = wait_marker(marker)
        pid, child, output = info["pid"], info["child"], Path(info["output_dir"])
        assert alive(pid) and alive(child), "stub not alive at blocking point"

        if kind == "timeout":
            out, err = worker.communicate(timeout=15)
            row, attempts = task_row(home, task_id)
            assert row == ("failed", "timeout"), (row, err[-400:])
            assert attempts == 1, attempts
            assert wait_dead(pid) and wait_dead(child), "process group survived timeout"
            assert not output.exists(), "output directory survived timeout"
            assert slot_free(home), "slot not reusable after timeout"
            assert not (home / "runtime/codex-runs").exists() or not any(
                (home / "runtime/codex-runs").iterdir()), "task directory survived"
        elif kind == "strong_kill":
            os.kill(worker.pid, signal.SIGKILL)
            worker.wait(timeout=5)
            # The supervisor still holds worker.lock until the old call exits.
            second = run_worker(home)
            procs.append(second)
            out, err = second.communicate(timeout=10)
            assert second.returncode != 0 and "already owns this home" in err, (out, err)
            assert wait_dead(pid) and wait_dead(child), "orphaned MCP group survived supervisor cleanup"
            assert wait_clean(home, output), "orphaned output directory or task files survived"
            # Supervisor released the lock; next worker recovers as interrupted.
            deadline = time.monotonic() + 10
            while True:
                third = run_worker(home)
                procs.append(third)
                out3, err3 = third.communicate(timeout=15)
                if third.returncode == 0 or time.monotonic() >= deadline:
                    break
                if "already owns this home" not in err3:
                    break
                time.sleep(0.05)
            row, attempts = task_row(home, task_id)
            assert row == ("interrupted", "interrupted"), (row, out3, err3)
            assert attempts == 1, attempts
            assert slot_free(home), "slot not reusable after recovery"
            assert not output.exists(), "output directory survived recovery"
        elif kind == "group_exit":
            os.kill(pid, signal.SIGKILL)  # leader dies; child stays in the group
            out, err = worker.communicate(timeout=15)
            assert wait_dead(child), "child in MCP group survived group exit"
            assert not output.exists(), "output directory survived group exit"
            row, attempts = task_row(home, task_id)
            assert row[0] in ("cancelled", "failed"), row
            assert attempts == 1, attempts
            assert slot_free(home), "slot not reusable after group exit"
        else:
            raise AssertionError(kind)
        print(f"PASS {phase}/{kind}")
    finally:
        cleanup(procs, case)
        # Release any stray stub children even on failure.
        if marker.exists():
            try:
                info = json.loads(marker.read_text())
                for pid in (info.get("pid"), info.get("child")):
                    if isinstance(pid, int):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
            except ValueError:
                pass


def main() -> int:
    if sys.platform != "linux":
        print("This check is intended for Linux only.", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="vardnox-lifecycle-") as tmp:
        root = Path(tmp)
        for phase in PHASES:
            for kind in ("timeout", "strong_kill", "group_exit"):
                scenario(root, phase, kind)
    print("SUMMARY: 9/9 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
