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


class MigrationTest(unittest.TestCase):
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
