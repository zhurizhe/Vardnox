"""Verify the documented stopped-instance copy using isolated homes."""

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from vardnox.core.state import State
from vardnox.home import initialize


class MigrationTest(unittest.TestCase):
    def test_upgrade_preserves_old_schedules_and_unattributed_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            initialize(home)
            with closing(sqlite3.connect(home / "tasks/state.sqlite3")) as db:
                db.executescript("""
                    CREATE TABLE tasks (id INTEGER PRIMARY KEY, task TEXT NOT NULL, due REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'queued', started REAL, finished REAL,
                        result TEXT, error TEXT, error_code TEXT);
                    CREATE TABLE schedules (id INTEGER PRIMARY KEY, task TEXT NOT NULL,
                        kind TEXT NOT NULL, spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                        next_due REAL NOT NULL, last_enqueued REAL, created REAL NOT NULL);
                    INSERT INTO schedules VALUES (42,'same','every','60',1,1000,940,880);
                    INSERT INTO tasks(task,due) VALUES ('same',940),('same',940);
                """)
            state = State(home)
            with closing(state.db):
                self.assertEqual(state.list_schedules()[0]["last_enqueued"], 940)
                self.assertEqual(state.materialize(1000), [3])
                self.assertEqual(state.materialize(1060), [])
                self.assertEqual([state.status(i)["schedule_id"] for i in (1, 2, 3)],
                                 [None, None, 42])
                state.remove_schedule(42)
            again = State(home)
            with closing(again.db):
                self.assertGreater(again.add_schedule("same", "every", "60", 1120), 42)
                self.assertEqual(again.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_stopped_copy_preserves_assets_and_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            target = Path(tmp) / "restored"

            def cli(home, *args):
                return subprocess.check_output(
                    [sys.executable, "-m", "vardnox", "--home", str(home), *args],
                    text=True, timeout=10,
                ).strip()

            cli(source, "init")
            assets = {
                "constitution/CONSTITUTION.md": "Follow my rules",
                "identity/IDENTITY.md": "Personal identity",
                "identity/USER.md": "User context",
                "goals/GOALS.md": "Goal",
                "memory/MEMORY.md": "Memory",
                "workspaces/project.txt": "Project",
                "skills/custom.md": "Skill",
            }
            for path, content in assets.items():
                (source / path).write_text(content, encoding="utf-8")
            queued = cli(source, "enqueue", "pending", "--delay", "60")
            cancelled = cli(source, "enqueue", "cancelled")
            cli(source, "cancel", cancelled)
            original_config = (source / "config.toml").read_bytes()
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("runtime"))
            cli(target, "init")
            self.assertEqual((target / "config.toml").read_bytes(), original_config)
            for path, content in assets.items():
                self.assertEqual((target / path).read_text(encoding="utf-8"), content)
            self.assertTrue((target / "runtime").is_dir())
            self.assertIn("Memory", cli(target, "preview", "check"))
            for task_id, expected in [(queued, "queued"), (cancelled, "cancelled")]:
                self.assertEqual(json.loads(cli(target, "status", task_id))["status"], expected)
            with closing(sqlite3.connect(target / "tasks/state.sqlite3")) as database:
                self.assertEqual(database.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            cli(target, "cancel", queued)
            self.assertEqual(json.loads(cli(source, "status", queued))["status"], "queued")
