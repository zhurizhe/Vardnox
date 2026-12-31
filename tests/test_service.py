"""Systemd user service rendering and lifecycle with a fake systemctl."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from vardnox.core import service
from vardnox.core.gateway import cli
from vardnox.editions import load_harness
from vardnox.home import initialize

SYSTEMD_ANALYZE = shutil.which("systemd-analyze")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        self.config_home = root / "config"
        self.log = root / "calls.log"
        self.fail_flag = root / "fail"
        self.start_failure = root / "start-failure"
        self.active = root / "active"
        self.unit = self.config_home / "systemd/user/vardnox.service"
        self.link = self.unit.parent / "default.target.wants/vardnox.service"
        fake = self.bin_dir / "systemctl"
        fake.write_text(f"""#!/bin/sh
echo "$@" >> "{self.log}"
if [ -f "{self.fail_flag}" ]; then
    echo "simulated failure" >&2
    exit 1
fi
case "$2" in
    is-enabled)
        if [ -L "{self.link}" ]; then echo enabled; else echo disabled; exit 1; fi ;;
    is-active)
        if [ -e "{self.active}" ]; then echo active; else echo inactive; exit 3; fi ;;
    enable)
        mkdir -p "{self.link.parent}" && ln -sf "{self.unit}" "{self.link}" || exit 1
        if [ -e "{self.start_failure}" ]; then echo "start failed" >&2; exit 1; fi
        touch "{self.active}" ;;
    disable)
        rm -f "{self.link}"
        if [ "$3" = "--now" ]; then rm -f "{self.active}"; fi ;;
    stop) rm -f "{self.active}" ;;
esac
exit 0
""", encoding="utf-8")
        fake.chmod(0o700)
        self.codex = self.bin_dir / "codex"
        self.codex.write_text("""#!/bin/sh
case "$*" in
    "--version") echo "codex-cli test" ;;
    "exec --help") echo "--ephemeral --sandbox --skip-git-repo-check --output-last-message" ;;
    *) exit 2 ;;
esac
""", encoding="utf-8")
        self.codex.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=f"{self.bin_dir}:/usr/bin:/bin",
                                     XDG_CONFIG_HOME=str(self.config_home)))
        initialize(self.home)
        self.config = self.home / "config.toml"
        self.config.write_text("execution_enabled = true\ntimeout_seconds = 120\n",
                               encoding="utf-8")

    def call(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            cli(load_harness, ["--home", str(self.home), *args])
        return out.getvalue().strip()

    def calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_install_renders_unit_and_enables_service(self):
        output = self.call("service", "install")
        self.assertIn(str(self.unit), output)
        unit = self.unit.read_text(encoding="utf-8")
        self.assertTrue(unit.startswith(service.MARKER))
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("RestartSec=30", unit)
        self.assertIn("StartLimitBurst=5", unit)
        self.assertIn("StartLimitIntervalSec=600", unit)
        self.assertIn("WantedBy=default.target", unit)
        self.assertIn(f'WorkingDirectory={self.home}/workspaces', unit.splitlines())
        self.assertIn(f'"{self.home}" "work" "--execute"', unit)
        self.assertIn("Environment=\"PATH=", unit)
        self.assertEqual(self.calls(), [
            "--user daemon-reload",
            "--user enable --now vardnox.service",
        ])

    def test_unit_contains_default_resource_limits(self):
        unit = service.render_unit(self.home)
        lines = unit.splitlines()
        for directive in ("MemoryMax=512M", "CPUQuota=100%", "TasksMax=64",
                          "LimitNOFILE=1024", "LimitFSIZE=64M",
                          "LogRateLimitIntervalSec=10s", "LogRateLimitBurst=200"):
            self.assertIn(directive, lines)
        self.assertGreater(lines.index("LogRateLimitBurst=200"), lines.index("[Service]"))
        self.assertGreater(lines.index("MemoryMax=512M"), lines.index("[Service]"))
        self.assertIn("OOMPolicy=continue", lines)

    def test_install_uses_configured_limits(self):
        self.config.write_text(
            "execution_enabled = true\ntimeout_seconds = 120\n\n"
            "[limits]\nmemory_max_mb = 256\ncpu_quota_percent = 50\n"
            "tasks_max = 32\nnofile = 512\nfsize_mb = 8\n"
            "log_interval_seconds = 5\nlog_burst = 50\n",
            encoding="utf-8")
        self.call("service", "install")
        unit = self.unit.read_text(encoding="utf-8").splitlines()
        for directive in ("MemoryMax=256M", "CPUQuota=50%", "TasksMax=32",
                          "LimitNOFILE=512", "LimitFSIZE=8M",
                          "LogRateLimitIntervalSec=5s", "LogRateLimitBurst=50"):
            self.assertIn(directive, unit)

    def test_invalid_limits_are_rejected(self):
        for bad in ("[limits]\nmemory_max_mb = 1\n",
                    "[limits]\ncpu_quota_percent = true\n",
                    "[limits]\ntasks_max = -1\n",
                    "[limits]\nunknown_key = 1\n",
                    "limits = 5\n"):
            self.config.write_text("execution_enabled = true\ntimeout_seconds = 120\n\n" + bad,
                                   encoding="utf-8")
            with self.assertRaises(ValueError):
                self.call("service", "install")
            self.assertFalse(self.unit.exists())
            with self.assertRaises(ValueError):
                self.call("check")
        with self.assertRaises(ValueError):
            service.render_unit(self.home, service.load_limits({"limits": {"nofile": 1}}))

    def test_working_directory_is_a_literal_absolute_path(self):
        home = self.home / "a b%h$HOME"
        unit = service.render_unit(home)
        self.assertIn(f"WorkingDirectory={self.home}/a b%%h$HOME/workspaces", unit.splitlines())
        with self.assertRaises(ValueError):
            service.render_unit(self.home / "invalid\nname")

    @unittest.skipUnless(SYSTEMD_ANALYZE, "systemd-analyze not installed")
    def test_systemd_accepts_rendered_unit(self):
        self.call("service", "install")
        result = subprocess.run([SYSTEMD_ANALYZE, "--user", "verify", str(self.unit)],
                                env=dict(os.environ, XDG_RUNTIME_DIR=str(self.home)),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_install_requires_execution_and_systemctl(self):
        self.config.write_text("execution_enabled = false\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.config.write_text("execution_enabled = true\ntimeout_seconds = 120\n",
                               encoding="utf-8")
        codex_only = self.home.parent / "codex-only"
        codex_only.mkdir()
        (codex_only / "codex").write_bytes(self.codex.read_bytes())
        (codex_only / "codex").chmod(0o700)
        with patch.dict(os.environ, PATH=str(codex_only)):
            with self.assertRaisesRegex(RuntimeError, "systemctl not found"):
                self.call("service", "install")
        self.assertFalse(self.unit.exists())

    def test_install_requires_passing_harness_preflight(self):
        self.codex.write_text(
            '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex-cli test"; '
            'else echo "--sandbox"; fi\n', encoding="utf-8")
        self.codex.chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "missing --ephemeral"):
            self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.calls(), [])
        self.codex.unlink()
        with self.assertRaisesRegex(ValueError, "missing or not executable"):
            self.call("service", "install")
        self.assertFalse(self.unit.exists())

    def test_install_rechecks_execution_after_preflight(self):
        def disable():
            self.config.write_text("execution_enabled = false\n", encoding="utf-8")

        with patch("vardnox.editions.codex.Codex.check", side_effect=disable):
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.calls(), [])

    def test_install_rolls_back_on_systemctl_failure(self):
        self.fail_flag.write_text("1", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "simulated failure.*Rollback incomplete"):
            self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.calls(), ["--user daemon-reload", "--user daemon-reload"])

        self.fail_flag.unlink()
        self.call("service", "install")
        previous = self.unit.read_text(encoding="utf-8")
        self.unit.write_text(previous + "# old\n", encoding="utf-8")
        self.fail_flag.write_text("1", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "simulated failure"):
            self.call("service", "install")
        self.assertEqual(self.unit.read_text(encoding="utf-8"), previous + "# old\n")

    def test_install_refuses_unmanaged_unit(self):
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("[Unit]\nDescription=Other\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not managed"):
            self.call("service", "install")
        self.assertEqual(self.unit.read_text(encoding="utf-8"), "[Unit]\nDescription=Other\n")
        self.assertEqual(self.calls(), [])

    def test_start_failure_after_enable_removes_new_link(self):
        self.start_failure.touch()
        with self.assertRaisesRegex(RuntimeError, "start failed"):
            self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(self.active.exists())

    def test_timeout_after_start_undoes_new_activity_and_enablement(self):
        run = service._run

        def simulate_timeout(*args):
            run(*args)
            if args[0] == "enable":
                self.assertTrue(self.active.exists())
                raise RuntimeError("systemctl timed out")

        with patch.object(service, "_run", side_effect=simulate_timeout):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.call("service", "install")
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(self.active.exists())

    def test_reinstall_failure_restores_previous_enablement_and_activity(self):
        self.call("service", "install")
        previous = self.unit.read_bytes() + b"# previous\n"
        self.unit.write_bytes(previous)
        self.start_failure.touch()
        for enabled, active in ((True, True), (False, True), (True, False), (False, False)):
            with self.subTest(enabled=enabled, active=active):
                self.link.unlink(missing_ok=True)
                if enabled:
                    self.link.symlink_to(self.unit)
                self.active.unlink(missing_ok=True)
                if active:
                    self.active.touch()
                with self.assertRaisesRegex(RuntimeError, "start failed"):
                    self.call("service", "install")
                self.assertEqual(self.unit.read_bytes(), previous)
                self.assertEqual(self.link.is_symlink(), enabled)
                self.assertEqual(self.active.exists(), active)

    def test_status_and_uninstall_after_home_moved(self):
        self.call("service", "install")
        self.home.rename(self.home.with_name("moved"))
        self.assertIn("Active: active", self.call("service", "status"))
        self.call("service", "uninstall")
        self.assertFalse(self.home.exists())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(self.active.exists())

    def test_status_and_uninstall(self):
        self.assertIn("Installed: no", self.call("service", "status"))
        self.call("service", "install")
        status = self.call("service", "status")
        self.assertIn("Installed: yes", status)
        self.assertIn("Enabled: enabled", status)
        self.assertIn("Active: active", status)
        with patch.dict(os.environ, PATH=str(self.home.parent / "empty-bin")):
            offline = self.call("service", "status")
        self.assertIn("Installed: yes", offline)
        self.assertIn("systemctl not found", offline)

        output = self.call("service", "uninstall")
        self.assertIn("Removed", output)
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.calls()[-2:], [
            "--user disable --now vardnox.service",
            "--user daemon-reload",
        ])
        with self.assertRaisesRegex(ValueError, "not installed"):
            self.call("service", "uninstall")

    def test_exec_start_uses_console_script_when_invoked_from_one(self):
        script = self.home.parent / "venv/bin/vardnox"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o700)
        with patch.object(sys, "argv", [str(script)]):
            unit = service.render_unit(self.home)
        self.assertIn(f'ExecStart="{script}" "--home" "{self.home}" "work" "--execute"', unit)
        self.assertNotIn("PYTHONPATH", unit)

        with patch.object(sys, "argv", [sys.executable, "-m"]):
            fallback = service.render_unit(self.home)
        self.assertIn('"-m" "vardnox"', fallback)
        self.assertIn("PYTHONPATH=", fallback)
