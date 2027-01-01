"""The operator can start Dot without importing or invoking the legacy planner."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_dot_session import DOT
from vardnox.core import service_state
from vardnox.core.state import State
from vardnox.dot import store
from vardnox.home import initialize


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def cli(self, *args, ok=True):
        p = subprocess.run([sys.executable, '-B', '-m', 'vardnox', '--home', str(self.home), *args],
                           capture_output=True, text=True, timeout=15,
                           env={"PATH": os.defpath, "HOME": str(self.home)})
        self.assertEqual(p.returncode == 0, ok, p.stderr + p.stdout)
        return p.stdout if ok else p.stderr

    def setup_db(self):
        initialize(self.home)
        (self.home / "config.toml").write_text(DOT)
        s = State(self.home)
        self.addCleanup(s.db.close)
        return s

    def test_opt_in_offline_reopen_and_no_legacy_command(self):
        self.cli("init", "--dot")
        self.assertIn("execution_disabled", json.loads(self.cli("health"))["blockers"])
        before = (self.home / "config.toml").read_bytes()
        self.cli("init", "--dot")
        self.assertEqual(before, (self.home / "config.toml").read_bytes())
        self.assertIn("Dot", self.cli("enqueue", "legacy", ok=False))
        self.assertIn("Dot", self.cli("delegate", "legacy", ok=False))
        self.assertIn("execution_disabled", self.cli("ask", "状态", "--execute"))
        s = State(self.home)
        self.addCleanup(s.db.close)
        self.assertEqual(s.db.execute("select state from deliveries").fetchone()[0], "sent")
        self.assertEqual(s.db.execute("select count(*) from tasks").fetchone()[0], 0)
        self.assertEqual(s.db.execute("select count(*) from dot_attempts").fetchone()[0], 0)

    def test_never_silently_convert_a_legacy_init(self):
        self.cli("init")
        before = (self.home / "config.toml").read_bytes()
        self.cli("init", "--dot", ok=False)
        self.assertEqual(before, (self.home / "config.toml").read_bytes())

    def test_idle_worker_and_reconciliation(self):
        s = self.setup_db()
        before = store.local_input(self.home, s, "was started")
        s.db.execute("UPDATE dot_inbox SET status='running',native_turn='t' WHERE id=?", (before,))
        with patch("vardnox.dot.native.open_server") as app:
            from vardnox.dot.worker import work
            work(self.home, s, once=True, role="chat")
            app.assert_not_called()
        record = s.db.execute("SELECT * FROM dot_inbox WHERE id=?", (before,)).fetchone()
        self.assertEqual(record["status"], "needs_review")
        self.assertEqual(service_state.worker_snapshot(s.db, role="chat")["status"], "stopped")
        self.assertEqual(s.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
        self.cli("work", "--role", "chat", "--execute", "--once")
        self.assertEqual(s.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)

    def test_lock_prevents_cross_worker_recovery(self):
        from vardnox.dot.worker import owned
        s = self.setup_db()
        with owned(self.home, s, "chat"):
            self.assertEqual(service_state.worker_snapshot(s.db, role="chat")["status"], "running")
            self.assertIn("worker", self.cli("work", "--role", "chat", "--execute", "--once", ok=False))
            self.assertEqual(service_state.worker_snapshot(s.db, role="chat")["status"], "running")

    def test_fail_closed_when_execution_not_available(self):
        s = self.setup_db()
        self.cli("ask", "文字测试，没有模型不要重放", "--execute", ok=False)
        self.assertEqual(s.db.execute("SELECT status FROM dot_inbox").fetchone()[0], "failed")
        self.assertEqual(s.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(s.db.execute("SELECT count(*) FROM goals").fetchone()[0], 0)
