"""Preflight cleanup across a real wrapper and its child process."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.lock = root / "child.lock"
        self.pid = root / "child.pid"
        stub = root / "codex"
        stub.write_text(f"""#!{sys.executable}
import fcntl, os, subprocess, sys, time
if sys.argv[1:] == ["child"]:
    lock = open({str(self.lock)!r}, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    open({str(self.pid)!r}, "w").write(str(os.getpid()))
else:
    subprocess.Popen([sys.executable, __file__, "child"])
time.sleep(30)
""")
        stub.chmod(0o700)
        self.cmd = [sys.executable, "-m", "vardnox", "--home", str(self.home)]
        subprocess.run(self.cmd + ["init"], check=True, stdout=subprocess.DEVNULL)
        (self.home / "config.toml").write_text(
            'execution_enabled = true\ntimeout_seconds = 20\n'
            f'[harness]\nname = "codex"\nexecutable = "{stub}"\n')
        subprocess.run(self.cmd + ["enqueue", "stay queued"], check=True, stdout=subprocess.DEVNULL)
        self.addCleanup(self.cleanup_child)

    def cleanup_child(self):
        if self.pid.exists():
            try:
                os.kill(int(self.pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass

    def child_active(self):
        with self.lock.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.assertLess(time.monotonic(), deadline, "Process state did not settle")
            time.sleep(0.03)

    def verify_cleanup(self, interrupt):
        with subprocess.Popen(self.cmd + ["work", "--execute", "--once"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as worker:
            try:
                self.wait_for(lambda: self.pid.exists() and self.child_active())
                if interrupt:
                    worker.terminate()
                self.assertEqual(worker.wait(timeout=8), 130 if interrupt else 1)
                if not interrupt:
                    self.assertIn("check timed out", worker.stderr.read())
                status = subprocess.check_output(self.cmd + ["status", "1"], text=True)
                self.assertEqual(json.loads(status)["status"], "queued")
                self.wait_for(lambda: not self.child_active())
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait()

    def test_timeout_cleans_descendant_and_preserves_queue(self):
        self.verify_cleanup(interrupt=False)

    def test_sigterm_cleans_descendant_and_preserves_queue(self):
        self.verify_cleanup(interrupt=True)
