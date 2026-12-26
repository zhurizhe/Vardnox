"""Offline checks across real worker processes and SQLite connections."""

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path


STUB = """
import fcntl, json, os, subprocess, sys, time, tomllib
from pathlib import Path
root = Path(os.environ["VARDNOX_HOME"])
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli offline")
elif args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config")
    (root / "ready").touch()
else:
    task = sys.stdin.read().splitlines()[-1]
    output = Path(args[args.index("--output-last-message") + 1])
    overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
    server = tomllib.loads("\\n".join(overrides))["mcp_servers"]["vardnox_browser"] if overrides else None
    output.write_text("private early reply")
    (root / "call-files").write_text(json.dumps(dict(
        directory=str(output.parent), pgid=os.getpgid(0),
        snapshot=server["args"][3] if server else None)))
    if task == "hold":
        lock = (root / "child.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
    with (root / "calls").open("a") as calls:
        print(task, file=calls)
    if task == "hold":
        deadline = time.monotonic() + 15
        while not (root / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.03)
    if server:
        # Lazy launch and reconnect must still work after the worker has died.
        for _ in range(2):
            subprocess.run([server["command"], *server["args"]], check=True)
    if task == "fail":
        sys.exit(7)
    Path(args[args.index("--output-last-message") + 1]).write_text("done " + task)
"""


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        stub = root / "codex"
        stub.write_text(f"#!{sys.executable}\n" + STUB)
        stub.chmod(0o700)
        self.env = dict(os.environ, VARDNOX_HOME=str(self.home), PATH=str(root), TMPDIR=str(root))
        self.cmd = [sys.executable, "-m", "vardnox", "--home", str(self.home)]
        self.cli("init")
        (self.home / "config.toml").write_text("execution_enabled = true\ntimeout_seconds = 20\n")
        self.addCleanup(self.release_child)

    def cli(self, *args):
        return subprocess.check_output(self.cmd + list(args), env=self.env, text=True,
                                       timeout=10).strip()

    def start(self):
        worker = subprocess.Popen(self.cmd + ["work", "--execute"], env=self.env,
                                  stderr=subprocess.PIPE, text=True)
        self.addCleanup(worker.stderr.close)
        self.addCleanup(worker.wait, timeout=5)
        self.addCleanup(worker.terminate)
        return worker

    def status(self, key):
        return json.loads(self.cli("status", key))

    def calls(self):
        log = self.home / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while not condition():
            if time.monotonic() >= deadline:
                self.fail(f"Timed out. Calls: {self.calls()}")
            time.sleep(0.05)

    def child_active(self):
        with (self.home / "child.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def release_child(self):
        (self.home / "release").touch()
        self.wait_for(lambda: not self.child_active())

    def enable_browser(self):
        browser = self.home.parent / "browser"
        browser.write_text(f"#!{sys.executable}\n" + """
import os, sys
if "--version" in sys.argv:
    print("offline-browser")
elif "--help" in sys.argv:
    print("--headless --isolated --timeout-navigation --idle-timeout")
else:
    assert os.environ["PRIVATE_BROWSER_TOKEN"] == "private-token"
    with open(os.path.join(os.environ["VARDNOX_HOME"], "browser-launches"), "a") as log:
        log.write("ok\\n")
""")
        browser.chmod(0o700)
        with (self.home / "config.toml").open("a") as config:
            config.write(f'\n[browser]\nenabled = true\ncommand = "{browser}"\n'
                         '[browser.env]\nPRIVATE_BROWSER_TOKEN = "private-token"\n')

    def call_files(self):
        return json.loads((self.home / "call-files").read_text())

    def test_sigkill_cleans_sensitive_files_only_after_old_harness_exits(self):
        self.enable_browser()
        self.cli("enqueue", "hold")
        worker = self.start()
        self.wait_for(lambda: self.calls() == ["hold"] and self.child_active())
        files = self.call_files()
        directory, snapshot = Path(files["directory"]), Path(files["snapshot"])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
        self.assertEqual((directory / "reply.txt").stat().st_mode & 0o777, 0o600)
        worker.kill()
        self.assertEqual(worker.wait(timeout=5), -signal.SIGKILL)
        blocked = subprocess.run(self.cmd + ["work", "--execute", "--once"], env=self.env,
                                 capture_output=True, text=True, timeout=5)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("already owns", blocked.stderr)
        self.assertTrue(snapshot.is_file())
        self.assertTrue((directory / "reply.txt").is_file())
        self.release_child()
        self.wait_for(lambda: not directory.exists())
        self.assertEqual((self.home / "browser-launches").read_text().splitlines(), ["ok", "ok"])

    def test_killed_process_group_files_recovered_by_next_locked_start(self):
        self.enable_browser()
        self.cli("enqueue", "hold")
        worker = self.start()
        self.wait_for(lambda: self.calls() == ["hold"] and self.child_active())
        files = self.call_files()
        directory = Path(files["directory"])
        worker.kill()
        self.assertEqual(worker.wait(timeout=5), -signal.SIGKILL)
        os.killpg(files["pgid"], signal.SIGKILL)
        self.wait_for(lambda: not self.child_active())
        self.assertTrue(directory.exists())
        self.cli("work", "--execute", "--once")
        self.assertFalse(directory.exists())

    def test_timeout_cleans_sensitive_files(self):
        self.enable_browser()
        config = self.home / "config.toml"
        config.write_text(config.read_text().replace("timeout_seconds = 20", "timeout_seconds = 1"))
        key = self.cli("enqueue", "hold")
        worker = self.start()
        self.assertEqual(worker.wait(timeout=5), 1)
        self.assertEqual(self.status(key)["error_code"], "timeout")
        self.assertFalse(self.child_active())
        self.assertFalse(Path(self.call_files()["directory"]).exists())

    def test_idle_worker_wakes_and_runs_due_tasks_once(self):
        worker = self.start()
        self.wait_for(lambda: (self.home / "ready").exists())
        time.sleep(2.2)  # One real idle poll.
        self.assertEqual(self.calls(), [])
        other = subprocess.run(self.cmd + ["work", "--execute", "--once"], env=self.env,
                               capture_output=True, text=True, timeout=5)
        self.assertEqual(other.returncode, 1)
        self.assertIn("already owns", other.stderr)
        later = self.cli("enqueue", "later", "--delay", "3")
        now = self.cli("enqueue", "now")
        self.wait_for(lambda: self.status(later)["status"] == "succeeded")
        self.assertEqual(self.calls(), ["now", "later"])
        self.assertEqual(self.status(now)["result"], "done now")
        delayed = self.status(later)
        self.assertGreaterEqual(delayed["started"], delayed["due"])
        self.assertIsNone(worker.poll())

    def test_sigterm_stops_active_child(self):
        self.enable_browser()
        key = self.cli("enqueue", "hold")
        worker = self.start()
        self.wait_for(lambda: self.calls() == ["hold"] and self.child_active())
        worker.terminate()
        self.assertEqual(worker.wait(timeout=5), 130)
        self.assertFalse(self.child_active())
        self.assertFalse(Path(self.call_files()["directory"]).exists())
        self.assertEqual(self.status(key)["status"], "interrupted")
        self.cli("work", "--execute", "--once")
        self.assertEqual(self.calls(), ["hold"])

    def test_sigkill_blocks_restart_until_child_exits(self):
        key = self.cli("enqueue", "hold")
        next_key = self.cli("enqueue", "next")
        worker = self.start()
        self.wait_for(lambda: self.calls() == ["hold"] and self.child_active())
        worker.kill()
        self.assertEqual(worker.wait(timeout=5), -signal.SIGKILL)
        self.assertEqual(self.status(key)["status"], "running")
        blocked = subprocess.run(self.cmd + ["work", "--execute", "--once"], env=self.env,
                                 capture_output=True, text=True, timeout=5)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("already owns", blocked.stderr)
        self.assertTrue(self.child_active())
        self.assertEqual(self.status(key)["status"], "running")
        self.assertEqual(self.status(next_key)["status"], "queued")
        self.assertEqual(self.calls(), ["hold"])
        self.release_child()  # SIGKILL cannot run the worker's cleanup handler.
        # The lock holder can finish waiting just after the harness exits.
        deadline = time.monotonic() + 5
        while True:
            restarted = subprocess.run(self.cmd + ["work", "--execute", "--once"], env=self.env,
                                       capture_output=True, text=True, timeout=5)
            if restarted.returncode == 0:
                break
            self.assertIn("already owns", restarted.stderr)
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertEqual(self.status(key)["status"], "interrupted")
        self.assertEqual(self.status(next_key)["status"], "succeeded")
        self.assertEqual(self.calls(), ["hold", "next"])

    def test_failure_stops_queue_until_restart(self):
        self.enable_browser()
        failed = self.cli("enqueue", "fail")
        pending = self.cli("enqueue", "next")
        worker = self.start()
        self.assertEqual(worker.wait(timeout=5), 1)
        self.assertFalse(Path(self.call_files()["directory"]).exists())
        self.assertEqual(self.status(failed)["error_code"], "process_exit")
        self.assertEqual(self.status(pending)["status"], "queued")
        self.cli("work", "--execute", "--once")
        self.assertEqual(self.status(pending)["result"], "done next")
        self.assertEqual(self.calls(), ["fail", "next"])

    def test_scheduled_task_runs_once_and_advances(self):
        schedule_id = int(self.cli("schedule", "add", "tick", "--every", "60"))
        with closing(sqlite3.connect(self.home / "tasks/state.sqlite3")) as db:
            db.execute("UPDATE schedules SET next_due=? WHERE id=?",
                       (time.time() + 1, schedule_id))
            db.commit()
        worker = self.start()

        def succeeded():
            result = subprocess.run(self.cmd + ["status", "1"], env=self.env,
                                    capture_output=True, text=True, timeout=10)
            return result.returncode == 0 and json.loads(result.stdout)["status"] == "succeeded"

        self.wait_for(succeeded)
        self.assertEqual(self.calls(), ["tick"])
        self.assertEqual(self.status("1")["result"], "done tick")
        row = json.loads(self.cli("schedule", "list"))[0]
        self.assertGreater(row["next_due"], time.time())
        self.assertIsNotNone(row["last_enqueued"])
        time.sleep(2.3)  # One idle poll must not materialize the schedule again.
        self.assertEqual(self.calls(), ["tick"])
        self.assertIsNone(worker.poll())
