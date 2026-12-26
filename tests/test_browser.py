"""Browser capability: config, preflight, Codex MCP injection and session limits."""

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vardnox.core.browser import BrowserConfig, load_browser_config
from vardnox.core.gateway import cli
from vardnox.editions import load_harness


def toml_string(value: str) -> str:
    return json.dumps(value)


class BrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        self.capture = root / "codex-args.json"
        self.browser_capture = root / "browser.json"
        self.codex = self.bin_dir / "codex"
        self.codex.write_text(f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys, tomllib
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 1.0")
elif args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message --config")
else:
    observation = dict(argv=args, token=os.getenv("VARDNOX_TEST_TOKEN"))
    pathlib.Path({str(self.capture)!r}).write_text(json.dumps(observation))
    overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
    if overrides:
        server = tomllib.loads("\\n".join(overrides))["mcp_servers"]["vardnox_browser"]
        env = os.environ.copy()
        env.update(server.get("env", {{}}))
        subprocess.run([server["command"], *server["args"]], env=env, check=True)
    pathlib.Path(args[args.index("--output-last-message") + 1]).write_text("reply")
""")
        self.codex.chmod(0o700)
        self.browser = self.bin_dir / "browser-mcp"
        self.write_browser_stub()
        self.enterContext(patch.dict(os.environ, PATH=str(self.bin_dir)))
        self.config = self.home / "config.toml"
        self.call("init")

    def write_browser_stub(self, *, version=True, help_flags=True, body="", version_exit=0):
        help_text = "--headless --isolated --timeout-navigation --idle-timeout --executable-path"
        if not help_flags:
            help_text = "--headless --isolated --timeout-navigation"
        self.browser.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys
args = sys.argv[1:]
if "--version" in args:
    {body}
    if {version_exit}:
        sys.exit({version_exit})
    if {version}:
        print("Playwright MCP 0.0.88")
    sys.exit(0)
if "--help" in args:
    print({help_text!r})
    sys.exit(0)
observation = dict(argv=args, token=os.getenv("VARDNOX_TEST_TOKEN"),
                   library_path=os.getenv("LD_LIBRARY_PATH"))
pathlib.Path({str(self.browser_capture)!r}).write_text(json.dumps(observation))
""")
        self.browser.chmod(0o700)

    def call(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            cli(load_harness, ["--home", str(self.home), *args])
        return out.getvalue().strip()

    def write_config(self, browser_body=None):
        text = (
            "execution_enabled = true\n"
            "timeout_seconds = 5\n\n"
            "[harness]\n"
            'name = "codex"\n'
            f"executable = {toml_string(str(self.codex))}\n"
        )
        if browser_body is not None:
            text += "\n[browser]\n" + browser_body.strip() + "\n"
        self.config.write_text(text, encoding="utf-8")

    def browser_body(self, **overrides):
        values = {
            "enabled": "true",
            "headless": "true",
            "max_concurrent_sessions": "1",
            "navigation_timeout_seconds": "30",
            "idle_timeout_seconds": "300",
            "command": toml_string(str(self.browser)),
        }
        values.update({key: str(value) for key, value in overrides.items()})
        return "\n".join(f"{key} = {value}" for key, value in values.items())

    def tick(self):
        self.call("work", "--execute", "--once")

    def status(self, key):
        return json.loads(self.call("status", key))

    def codex_overrides(self):
        argv = json.loads(self.capture.read_text(encoding="utf-8"))["argv"]
        overrides = {}
        for index, item in enumerate(argv):
            if item == "-c":
                key, value = argv[index + 1].split("=", 1)
                overrides[key] = value
        return argv, overrides

    def test_default_config_disables_browser(self):
        config = tomllib.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(config["browser"], {
            "enabled": False, "headless": True, "max_concurrent_sessions": 1,
            "navigation_timeout_seconds": 30, "idle_timeout_seconds": 300,
        })
        self.assertEqual(load_browser_config(config), BrowserConfig())
        self.assertIn("Browser: disabled in config.toml.", self.call("init"))
        self.assertIn("codex-cli 1.0", self.call("check"))

    def test_config_defaults_and_validation(self):
        self.assertEqual(load_browser_config({}), BrowserConfig())
        partial = load_browser_config({"browser": {"enabled": False, "headless": False}})
        self.assertEqual(partial, BrowserConfig(enabled=False, headless=False))
        idle_off = load_browser_config({
            "browser": {"enabled": True, "command": str(self.browser), "idle_timeout_seconds": 0}})
        self.assertEqual(idle_off.idle_timeout_seconds, 0)
        self.assertEqual(idle_off.command, str(self.browser))
        by_name = load_browser_config({"browser": {"enabled": True, "command": "browser-mcp"}})
        self.assertEqual(by_name.command, str(self.browser))

        invalid = [
            ({"enabled": "true"}, "browser.enabled"),
            ({"headless": 1}, "browser.headless"),
            ({"max_concurrent_sessions": 0}, "browser.max_concurrent_sessions"),
            ({"max_concurrent_sessions": 17}, "browser.max_concurrent_sessions"),
            ({"max_concurrent_sessions": True}, "browser.max_concurrent_sessions"),
            ({"navigation_timeout_seconds": 0}, "browser.navigation_timeout_seconds"),
            ({"navigation_timeout_seconds": 3601}, "browser.navigation_timeout_seconds"),
            ({"idle_timeout_seconds": -1}, "browser.idle_timeout_seconds"),
            ({"idle_timeout_seconds": 86401}, "browser.idle_timeout_seconds"),
            ({"args": "x"}, "browser.args"),
            ({"args": [1]}, "browser.args"),
            ({"args": ["--headless"]}, "managed|must not set --headless"),
            ({"args": ["--idle-timeout=5"]}, "must not set --idle-timeout"),
            ({"env": {"1BAD": "x"}}, "environment variable"),
            ({"env": {"OK": 1}}, "browser.env.OK"),
            ({"command": ""}, "browser.command"),
            ({"command": "./relative"}, "absolute path"),
            ({"enabled": True}, "browser.command is required"),
            ({"enabled": True, "command": "missing-browser"}, "missing or not executable"),
            ({"unexpected": 1}, "Unsupported \\[browser\\] keys"),
        ]
        for extra, message in invalid:
            with self.subTest(extra=extra):
                spec = {"enabled": False}
                spec.update(extra)
                with self.assertRaisesRegex(ValueError, message):
                    load_browser_config({"browser": spec})
        with self.assertRaisesRegex(ValueError, "Expected \\[browser\\] table"):
            load_browser_config({"browser": []})

    def test_check_reports_browser_and_rejects_incompatible_runtime(self):
        self.write_config(self.browser_body())
        output = self.call("check")
        self.assertIn("codex-cli 1.0", output)
        self.assertIn(f"browser: Playwright MCP 0.0.88 at {self.browser}", output)
        self.assertIn("Browser: enabled in config.toml", self.call("init"))

        self.write_browser_stub(help_flags=False)
        with self.assertRaisesRegex(RuntimeError, "missing --idle-timeout"):
            self.call("check")
        self.write_browser_stub(version=False)
        with self.assertRaisesRegex(RuntimeError, "returned no version"):
            self.call("check")
        self.write_browser_stub(version_exit=3)
        with self.assertRaisesRegex(RuntimeError, "--version check failed \\(exit 3\\)"):
            self.call("check")

    def test_enabled_browser_requires_codex_config_override_flag(self):
        self.codex.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 1.0")
elif sys.argv[1:] == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message")
else:
    sys.exit(2)
""")
        self.codex.chmod(0o700)
        self.write_config(self.browser_body())
        key = self.call("enqueue", "pending")
        with self.assertRaisesRegex(RuntimeError, "missing --config"):
            self.tick()
        self.assertEqual(self.status(key)["status"], "queued")
        self.assertFalse(self.capture.exists())

    def test_browser_probe_timeout_is_bounded(self):
        self.write_config(self.browser_body())
        self.write_browser_stub(body="import time; time.sleep(30)")
        with patch("vardnox.core.browser._PROBE_TIMEOUT_SECONDS", 0.3):
            with self.assertRaisesRegex(RuntimeError, "--version check timed out"):
                self.call("check")

    def test_disabled_browser_adds_no_mcp_overrides(self):
        self.write_config()
        key = self.call("enqueue", "plain")
        self.tick()
        argv, overrides = self.codex_overrides()
        self.assertEqual(argv[0], "exec")
        self.assertEqual(argv[-1], "-")
        self.assertEqual(overrides, {})
        self.assertEqual(self.status(key)["result"], "reply")

    def test_enabled_browser_injects_mcp_configuration(self):
        self.write_config(
            self.browser_body(headless="true", navigation_timeout_seconds=45,
                              idle_timeout_seconds=120)
            + '\nargs = ["--executable-path", "/opt/chrome"]\n')
        key = self.call("enqueue", "browse")
        self.tick()
        argv, overrides = self.codex_overrides()
        prefix = "mcp_servers.vardnox_browser"
        self.assertEqual(overrides[f"{prefix}.enabled"], "true")
        self.assertEqual(tomllib.loads("v = " + overrides[f"{prefix}.command"])["v"],
                         str(self.browser))
        args = tomllib.loads("v = " + overrides[f"{prefix}.args"])["v"]
        self.assertEqual(args, [
            "--executable-path", "/opt/chrome", "--headless", "--isolated",
            "--timeout-navigation", "45000", "--idle-timeout", "120000",
        ])
        self.assertEqual(overrides[f"{prefix}.startup_timeout_sec"], "30")
        self.assertEqual(overrides[f"{prefix}.tool_timeout_sec"], "120")
        self.assertEqual(tomllib.loads(
            "v = " + overrides[f"{prefix}.default_tools_approval_mode"])["v"], "approve")
        self.assertEqual(argv[-1], "-")
        self.assertEqual(self.status(key)["status"], "succeeded")
        self.assertEqual(self.status(key)["result"], "reply")

    def test_browser_env_reaches_only_browser_and_stays_out_of_argv(self):
        marker = "private-browser-sentinel"
        token = marker + '="测试"\\path\nline two'
        self.write_config(
            self.browser_body() + '\nargs = ["--executable-path", "/opt/chrome"]\n'
            + '\n[browser.env]\nLD_LIBRARY_PATH = "/opt/sysroot/lib"\n'
            + f"VARDNOX_TEST_TOKEN = {toml_string(token)}\n")
        key = self.call("enqueue", "browse")
        with patch.dict(os.environ, VARDNOX_TEST_TOKEN="parent"), \
                patch("subprocess.Popen", wraps=subprocess.Popen) as launches:
            self.tick()
            self.assertEqual(os.environ["VARDNOX_TEST_TOKEN"], "parent")

        self.assertEqual(self.status(key)["status"], "succeeded")
        browser = json.loads(self.browser_capture.read_text(encoding="utf-8"))
        self.assertEqual(browser["token"], token)
        self.assertEqual(browser["library_path"], "/opt/sysroot/lib")
        self.assertEqual(browser["argv"], [
            "--executable-path", "/opt/chrome", "--headless", "--isolated",
            "--timeout-navigation", "30000", "--idle-timeout", "300000",
        ])
        codex = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(codex["token"], "parent")
        # Include the preflight commands and the wait helper that launches Codex.
        commands = [call.args[0] for call in launches.call_args_list]
        for argv in [*commands, codex["argv"], browser["argv"]]:
            self.assertNotIn(marker, "\n".join(argv))
            self.assertNotIn("/opt/sysroot/lib", "\n".join(argv))

    def test_headed_mode_omits_headless_flag(self):
        self.write_config(self.browser_body(headless="false"))
        key = self.call("enqueue", "headed")
        self.tick()
        _, overrides = self.codex_overrides()
        args = tomllib.loads("v = " + overrides["mcp_servers.vardnox_browser.args"])["v"]
        self.assertNotIn("--headless", args)
        self.assertIn("--isolated", args)
        self.assertEqual(self.status(key)["status"], "succeeded")

    def test_preflight_failure_preserves_queue(self):
        key = self.call("enqueue", "pending")
        self.write_config(self.browser_body())
        self.write_browser_stub(help_flags=False)
        with self.assertRaisesRegex(RuntimeError, "missing --idle-timeout"):
            self.tick()
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.status(key)["status"], "queued")
        self.write_config(self.browser_body(command='"/missing/browser"'))
        with self.assertRaisesRegex(ValueError, "missing or not executable"):
            self.tick()
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.status(key)["status"], "queued")

    def test_browser_config_change_stops_worker_before_next_claim(self):
        self.write_config(self.browser_body())

        def change_config(_):
            self.write_config(self.browser_body(headless="false"))
            self.call("enqueue", "pending")

        with patch("vardnox.core.scheduler.time.sleep", side_effect=change_config):
            with self.assertRaisesRegex(RuntimeError, "Browser configuration changed"):
                self.call("work", "--execute")
        self.assertFalse(self.capture.exists())
        self.assertEqual(len(json.loads(self.call("status"))), 1)
        self.assertEqual(self.status("1")["status"], "queued")

    def test_session_limit_blocks_and_releases(self):
        self.write_config(self.browser_body(max_concurrent_sessions=1))
        sessions = self.home / "runtime/browser/sessions"
        sessions.mkdir(parents=True)
        with (sessions / "slot-0.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            key = self.call("enqueue", "blocked")
            with self.assertRaisesRegex(RuntimeError, r"\[browser_busy\]"):
                self.tick()
            task = self.status(key)
            self.assertEqual(task["status"], "failed")
            self.assertEqual(task["error_code"], "browser_busy")
            self.assertTrue(task["hint"])
            self.assertFalse(self.capture.exists())

            self.write_config(self.browser_body(max_concurrent_sessions=2))
            second = self.call("enqueue", "second")
            self.tick()
            self.assertEqual(self.status(second)["status"], "succeeded")

        self.write_config(self.browser_body(max_concurrent_sessions=1))
        third = self.call("enqueue", "released")
        self.tick()
        self.assertEqual(self.status(third)["status"], "succeeded")

    def test_runtime_change_after_preflight_requires_restart(self):
        self.write_config(self.browser_body())
        config = tomllib.loads(self.config.read_text(encoding="utf-8"))
        harness = load_harness(config)
        self.assertIn("browser:", harness.check())
        self.browser.write_text(self.browser.read_text() + "\n# changed\n", encoding="utf-8")
        self.browser.chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "Browser runtime changed"):
            harness.check()
