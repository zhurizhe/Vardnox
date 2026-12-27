import fcntl
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import tomllib
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vardnox.core.errors import TaskFailure
from vardnox.core.gateway import cli
from vardnox.core.state import State
from vardnox.editions import load_harness


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.bin = Path(tmp.name) / "codex"
        self.capture = self.home / "workspaces/request.txt"
        # Even a missing stub must never fall back to the operator's real CLI.
        self.enterContext(patch.dict(os.environ, PATH=tmp.name))
        self.call("init")
        self.config = self.home / "config.toml"
        self.stub("""
import sys, pathlib
args = sys.argv[1:]
assert args[0] == "exec" and args[-1] == "-"
assert "--ephemeral" in args and args[args.index("--sandbox")+1] == "read-only"
pathlib.Path("request.txt").write_bytes(sys.stdin.buffer.read())
pathlib.Path(args[args.index("--output-last-message")+1]).write_text("reply")
""")

    def call(self, *args):
        return self.call_home(self.home, *args)

    def call_home(self, home, *args):
        with redirect_stdout(io.StringIO()) as out:
            cli(load_harness, ["--home", str(home), *args])
        return out.getvalue().strip()

    def stub(self, code, help_text="--ephemeral --sandbox --skip-git-repo-check --output-last-message",
             *, on_help="pass"):
        self.bin.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 1.0")
    sys.exit()
if sys.argv[1:] == ["exec", "--help"]:
    {on_help}
    print({help_text!r})
    sys.exit()
{code}
""")
        self.bin.chmod(0o700)

    def enable(self):
        self.config.write_text("execution_enabled = true\ntimeout_seconds = 1\n")

    def tick(self):
        self.call("work", "--execute", "--once")

    def status(self, key):
        return json.loads(self.call("status", key))

    def test_explicit_path_for_check_and_execution(self):
        self.assertIn('[harness]\nname = "codex"', self.config.read_text())
        custom = self.bin.rename(self.bin.with_name("custom codex"))
        self.config.write_text(self.config.read_text().replace(
            'executable = "codex"', f'executable = "{custom}"'))
        self.assertIn(str(custom), self.call("check"))
        self.assertFalse(self.capture.exists())
        self.config.write_text(self.config.read_text().replace(
            "execution_enabled = false", "execution_enabled = true"))
        key = self.call("enqueue", "run")
        self.tick()
        self.assertEqual(self.status(key)["result"], "reply")

    def test_bad_binding_never_falls_back_or_claims(self):
        key = self.call("enqueue", "pending")
        for spec in ['name = "other"', 'name = "codex"\nexecutable = "missing"',
                     'name = "codex"\nexecutable = "./codex"', 'name = 3',
                     'name = "codex"\nexectuable = "typo"']:
            with self.subTest(spec=spec):
                self.enable()
                self.config.write_text(self.config.read_text() + "[harness]\n" + spec)
                with self.assertRaises(ValueError):
                    self.tick()
                self.assertEqual(self.status(key)["status"], "queued")
        self.assertFalse(self.capture.exists())

    def test_offline_commands_without_executable_and_incompatible_cli(self):
        self.enable()  # Legacy config with no [harness].
        self.bin.chmod(0o600)
        key = self.call("enqueue", "pending")
        self.assertIn("pending", self.call("preview", "pending"))
        with self.assertRaisesRegex(ValueError, "not executable"):
            self.tick()
        self.stub("pass", help_text="--sandbox")
        with self.assertRaisesRegex(RuntimeError, "missing --ephemeral"):
            self.tick()
        self.assertEqual(self.status(key)["status"], "queued")

    def test_binding_change_stops_worker_before_next_claim(self):
        self.enable()
        def change_config(_):
            self.config.write_text(self.config.read_text() + '[harness]\nname = "other"')
            self.call("enqueue", "wait")
        with patch("vardnox.core.scheduler.time.sleep", side_effect=change_config):
            with self.assertRaisesRegex(RuntimeError, "configuration changed"):
                self.call("work", "--execute")
        self.assertEqual(self.status("1")["status"], "queued")

    def test_preflight_cannot_bypass_policy_changes(self):
        key = self.call("enqueue", "pending")
        rule = self.call("schedule", "add", "tick", "--every", "60")
        with closing(State(self.home).db) as db:
            db.execute("UPDATE schedules SET next_due=0 WHERE id=?", (rule,))
        for config, error, message in [
            ("execution_enabled = false\n", ValueError, "disabled"),
            ('execution_enabled = true\ntimeout_seconds = 1\n[harness]\nname = "other"',
             RuntimeError, "configuration changed"),
        ]:
            with self.subTest(config=config):
                self.enable()
                # Change the config in the actual --help subprocess, before it returns.
                self.stub(f"import pathlib; pathlib.Path({str(self.capture)!r}).touch()",
                          on_help=f"import pathlib; pathlib.Path({str(self.config)!r}).write_text({config!r})")
                with self.assertRaisesRegex(error, message):
                    self.tick()
                self.assertEqual(self.status(key)["status"], "queued")
                self.assertEqual(len(json.loads(self.call("status"))), 1)
                self.assertFalse(self.capture.exists())

    def test_disabling_during_scheduling_rolls_back_tick_before_claim(self):
        self.enable()
        manual = self.call("enqueue", "manual")
        with closing(State(self.home).db) as db:
            db.execute("INSERT INTO schedules(task,kind,spec,next_due,created) "
                       "VALUES ('tick','every','60',0,0)")
        materialize = State.materialize

        def disable_during_tick(state, now):
            created = materialize(state, now)
            self.config.write_text("execution_enabled = false\n")
            return created

        with patch.object(State, "materialize", disable_during_tick):
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.tick()
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.status(manual)["status"], "queued")
        self.assertEqual(len(json.loads(self.call("status"))), 1)
        self.assertEqual(json.loads(self.call("schedule", "list"))[0]["next_due"], 0)

    def test_init_preserves_assets_and_preview_matches_stdin(self):
        memory = self.home / "memory/MEMORY.md"
        memory.write_text("用户记忆")
        self.enable()
        self.call("init")
        task = "summarize $(echo example)"
        preview = self.call("preview", task)
        self.assertIn("用户记忆", preview)
        self.assertFalse(self.capture.exists())
        key = self.call("enqueue", task)
        self.tick()
        self.assertEqual(self.capture.read_text(), preview)
        self.assertEqual(self.status(key)["result"], "reply")
        self.assertEqual(self.status(key)["status"], "succeeded")

    def test_existing_home_is_made_private_without_losing_data(self):
        key = self.call("enqueue", "existing task")
        config = self.config.read_bytes()
        for command in [("init",), ("status", key)]:
            with self.subTest(command=command[0]):
                self.home.chmod(0o755)
                self.call(*command)
                self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
                self.assertEqual(self.config.read_bytes(), config)
                self.assertEqual(self.status(key)["task"], "existing task")

    def test_init_secures_precreated_home_before_use(self):
        home = self.home.with_name("precreated")
        home.mkdir()
        home.chmod(0o777)
        self.call_home(home, "init")
        self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)

    def test_init_without_codex_keeps_offline_commands_working(self):
        fresh = self.home.parent / "fresh"
        empty = self.home.parent / "empty"
        empty.mkdir()
        with patch.dict(os.environ, PATH=str(empty)):
            output = self.call_home(fresh, "init")
            self.assertIn("Harness: codex not found", output)
            self.assertIn("Offline commands still work", output)
            self.assertIn("Execution is disabled", output)
            config = (fresh / "config.toml").read_text()
            self.assertIn("execution_enabled = false", config)
            self.assertIn('executable = "codex"', config)
            self.assertIn("offline task", self.call_home(fresh, "preview", "offline task"))
            key = self.call_home(fresh, "enqueue", "queued offline")
            self.assertEqual(json.loads(self.call_home(fresh, "status", key))["status"], "queued")

    def test_init_detects_and_pins_local_codex(self):
        self.stub("pass")
        fresh = self.home.parent / "detected"
        output = self.call_home(fresh, "init")
        self.assertIn(f"codex at {self.bin}", output)
        self.assertIn(f'executable = "{self.bin}"', (fresh / "config.toml").read_text())
        self.assertIn(str(self.bin), self.call_home(fresh, "check"))

    def test_init_round_trips_unicode_executable_in_toml(self):
        chosen = self.bin.rename(self.bin.with_name('模型🚀 "local" \\codex'))
        fresh = self.home.parent / "unicode"
        self.call_home(fresh, "init", "--harness-executable", str(chosen))
        config = tomllib.loads((fresh / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["harness"]["executable"], str(chosen))
        self.assertIn(str(chosen), self.call_home(fresh, "check"))

    def test_init_can_choose_another_executable_only_on_first_setup(self):
        self.stub("pass")
        chosen = self.bin.rename(self.bin.with_name("chosen codex"))
        fresh = self.home.parent / "chosen"
        output = self.call_home(fresh, "init", "--harness-executable", str(chosen))
        self.assertIn(f"codex at {chosen}", output)
        self.assertIn(f'executable = "{chosen}"', (fresh / "config.toml").read_text())
        self.assertIn(str(chosen), self.call_home(fresh, "check"))

        by_name = self.home.parent / "by-name"
        self.call_home(by_name, "init", "--harness-executable", "chosen codex")
        self.assertIn(f'executable = "{chosen}"', (by_name / "config.toml").read_text())

        before = (fresh / "config.toml").read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.call_home(fresh, "init", "--harness-executable", str(chosen))
        self.assertEqual((fresh / "config.toml").read_bytes(), before)

        for value in ("./codex", str(self.bin), "missing-command"):
            with self.subTest(value=value):
                broken = self.home.parent / "broken"
                with self.assertRaisesRegex(ValueError, "missing|absolute path"):
                    self.call_home(broken, "init", "--harness-executable", value)
                self.assertFalse(broken.exists())

    def test_reinit_reports_existing_config_unchanged(self):
        config = self.config.read_text()
        output = self.call("init")
        self.assertIn("Existing files preserved", output)
        self.assertEqual(self.config.read_text(), config)

    def test_both_execution_switches_required(self):
        key = self.call("enqueue", "stay queued")
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.tick()
        self.enable()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.call("work", "--once")
        self.assertEqual(self.status(key)["status"], "queued")
        self.assertFalse(self.capture.exists())

    def test_due_order_cancellation_and_idle(self):
        self.enable()
        later = self.call("enqueue", "later", "--delay", "600")
        now = self.call("enqueue", "now")
        self.tick()
        self.assertEqual(self.status(now)["status"], "succeeded")
        self.capture.unlink()
        self.tick()
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.status(later)["status"], "queued")
        self.call("cancel", later)
        self.assertEqual(self.status(later)["status"], "cancelled")
        with self.assertRaises(ValueError):
            self.call("cancel", now)

    def test_worker_lock_and_recovery_never_replay(self):
        self.enable()
        key = self.call("enqueue", "interrupted")
        state = State(self.home)
        with closing(state.db):
            state.claim(self.status(key)["due"])
        with (self.home / "runtime/worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "already owns"):
                self.tick()
            self.assertEqual(self.status(key)["status"], "running")
        self.tick()
        self.assertEqual(self.status(key)["status"], "interrupted")
        self.assertEqual(self.status(key)["error_code"], "interrupted")
        self.assertFalse(self.capture.exists())

    def test_fail_closed(self):
        self.enable()
        # Independent diagnostic cases must not trip the default failure gate.
        self.config.write_text(self.config.read_text() + "[policy]\nfailure_threshold = 100\n")
        for code, reason, category in [
            ("raise SystemExit(7)", "code 7", "process_exit"),
            ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "signal 9", "process_exit"),
            ("pass", "no final", "no_reply"),
            ("import time; time.sleep(10)", "timed out", "timeout"),
            ("from pathlib import Path\nPath(sys.argv[-2]).write_bytes(b'\\xff')",
             "Invalid Codex reply", "invalid_reply"),
        ]:
            with self.subTest(reason=reason):
                self.stub(code)
                key = self.call("enqueue", "fail")
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.tick()
                task = self.status(key)
                self.assertEqual(task["status"], "failed")
                self.assertIn(reason, task["error"])
                self.assertEqual(task["error_code"], category)
                self.assertTrue(task["hint"])

    def test_cli_failures_keep_only_safe_diagnostics(self):
        self.enable()
        self.config.write_text(self.config.read_text() + "[policy]\nfailure_threshold = 100\n")
        for detail, category in [
            ("ERROR: status 401 Unauthorized", "auth"),
            ("ERROR: status 429 insufficient_quota", "quota"),
            ("ERROR: rate limit exceeded", "rate_limit"),
            ("ERROR: failed to connect", "network"),
            ("prompt mentions unauthorized", "process_exit"),
            ("ERROR: unauthorized\nERROR: unrelated", "process_exit"),
        ]:
            with self.subTest(category=category):
                self.stub(f"print({detail!r}, 'PRIVATE_MARKER', file=sys.stderr); sys.exit(9)")
                key = self.call("enqueue", "fail")
                with self.assertRaises(TaskFailure) as caught:
                    self.tick()
                task = self.status(key)
                self.assertEqual(task["error_code"], category)
                self.assertIn("code 9", task["error"])
                self.assertIn(task["hint"], str(caught.exception))
                self.assertNotIn("PRIVATE_MARKER", str(caught.exception) + json.dumps(task))

    def test_legacy_errors_survive_upgrade_without_guessed_category(self):
        with closing(sqlite3.connect(self.home / "tasks/state.sqlite3")) as db:
            db.execute("""CREATE TABLE tasks (id INTEGER PRIMARY KEY, task TEXT, due REAL,
                       status TEXT, started REAL, finished REAL, result TEXT, error TEXT)""")
            db.execute("INSERT INTO tasks(id, status, error) VALUES (1, 'failed', 'old error')")
            db.commit()
        old = self.status("1")
        self.assertEqual(old["error"], "old error")
        self.assertIsNone(old["error_code"])
        self.assertIsNone(old["hint"])

    def test_empty_constitution_blocks_execution(self):
        self.enable()
        (self.home / "constitution/CONSTITUTION.md").write_text(" ")
        key = self.call("enqueue", "test")
        with self.assertRaisesRegex(TaskFailure, "Constitution"):
            self.tick()
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.status(key)["status"], "failed")
        self.assertEqual(self.status(key)["error_code"], "context")
