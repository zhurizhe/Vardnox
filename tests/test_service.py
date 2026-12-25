"""Systemd user service rendering and lifecycle with a fake systemctl."""

import io
import os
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
        fake = self.bin_dir / "systemctl"
        fake.write_text(f"""#!/bin/sh
echo "$@" >> "{self.log}"
if [ -f "{self.fail_flag}" ]; then
    echo "simulated failure" >&2
    exit 1
fi
case "$*" in
    *is-enabled*) echo enabled ;;
    *is-active*) echo active ;;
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
        self.unit = self.config_home / "systemd/user/vardnox.service"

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
        self.assertIn(f'WorkingDirectory="{self.home}/workspaces"', unit)
        self.assertIn(f'"{self.home}" "work" "--execute"', unit)
        self.assertIn("Environment=\"PATH=", unit)
        self.assertEqual(self.calls(), [
            "--user daemon-reload",
            "--user enable --now vardnox.service",
        ])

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

    def test_install_rolls_back_on_systemctl_failure(self):
        self.fail_flag.write_text("1", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "simulated failure"):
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
