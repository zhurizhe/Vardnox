"""Offline installation from a checkout and the installed CLI entry point."""

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install.sh"


class InstallTests(unittest.TestCase):
    def test_wheel_contains_package_entry_point_and_record(self):
        spec = importlib.util.spec_from_file_location("_build_backend", ROOT / "_build_backend.py")
        backend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backend)
        with tempfile.TemporaryDirectory() as tmp:
            name = backend.build_wheel(tmp)
            self.assertEqual(name, "vardnox-0.1.0.dev0-py3-none-any.whl")
            with zipfile.ZipFile(Path(tmp) / name) as wheel:
                names = wheel.namelist()
                dist_info = "vardnox-0.1.0.dev0.dist-info"
                self.assertIn("vardnox/__main__.py", names)
                self.assertIn("vardnox/editions/_wait.py", names)
                self.assertIn("vardnox/core/_browser_exec.py", names)
                self.assertIn("vardnox/core/_task_files.py", names)
                self.assertIn("vardnox/core/browser_reader.py", names)
                self.assertIn("vardnox/slack.py", names)
                metadata = wheel.read(f"{dist_info}/METADATA").decode().split("\n\n", 1)[0]
                self.assertIn("Provides-Extra: slack", metadata)
                self.assertIn('Requires-Dist: slack-sdk>=3.53,<4; extra == "slack"', metadata)
                self.assertIn('Requires-Dist: websocket-client>=1.9,<2; extra == "slack"', metadata)
                self.assertIn(f"{dist_info}/entry_points.txt", names)
                self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))
                record = wheel.read(f"{dist_info}/RECORD").decode("utf-8").splitlines()
                lines = {line.split(",", 1)[0]: line for line in record}
                self.assertEqual(set(lines), set(names))
                for path, line in lines.items():
                    if path.endswith("/RECORD"):
                        self.assertEqual(line, f"{path},,")
                        continue
                    data = wheel.read(path)
                    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                    self.assertIn(f"sha256={digest.rstrip(b'=').decode()},{len(data)}", line)
                entry = wheel.read(f"{dist_info}/entry_points.txt").decode("utf-8")
                self.assertIn("vardnox = vardnox.__main__:main", entry)

    def test_install_script_installs_offline_and_preserves_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            bin_dir = root / "bin"
            env = {
                "HOME": str(home),
                "PATH": "/usr/bin:/bin",
                "XDG_DATA_HOME": str(root / "share"),
                "VARDNOX_BIN_DIR": str(bin_dir),
                "PYTHON": sys.executable,
                "PIP_NO_INDEX": "1",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            }
            install = subprocess.run(["sh", str(INSTALL)], env=env, capture_output=True,
                                     text=True, timeout=120)
            self.assertEqual(install.returncode, 0, install.stderr)
            command = bin_dir / "vardnox"
            self.assertTrue(command.is_symlink())
            self.assertTrue(command.exists())

            data = root / "data"
            clean = {"HOME": str(home), "PATH": "/usr/bin:/bin"}

            def cli(*args, extra_env=None):
                return subprocess.check_output(
                    [str(command), "--home", str(data), *args],
                    cwd=root, env=extra_env or clean, text=True, timeout=10,
                ).strip()

            self.assertIn("Harness: codex not found", cli("init"))
            self.assertEqual(json.loads(cli("slack", "status")), [])
            self.assertIn("data task", cli("preview", "data task"))
            key = cli("enqueue", "offline")
            self.assertEqual(json.loads(cli("status", key))["status"], "queued")
            (data / "memory/MEMORY.md").write_text("keep", encoding="utf-8")

            again = subprocess.run(["sh", str(INSTALL)], env=env, capture_output=True,
                                   text=True, timeout=120)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((data / "memory/MEMORY.md").read_text(encoding="utf-8"), "keep")
            self.assertEqual(json.loads(cli("status", key))["status"], "queued")

            stub_dir = root / "stub"
            stub_dir.mkdir()
            stub = stub_dir / "codex"
            stub.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli offline")
elif args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message")
else:
    Path(args[args.index("--output-last-message") + 1]).write_text("VARDNOX_OK")
""", encoding="utf-8")
            stub.chmod(0o700)
            with_stub = {"HOME": str(home), "PATH": f"{stub_dir}:/usr/bin:/bin"}
            work_home = root / "work-home"
            subprocess.check_output(
                [str(command), "--home", str(work_home), "init"],
                cwd=root, env=with_stub, text=True, timeout=10,
            )
            subprocess.check_output(
                [str(command), "--home", str(work_home), "enqueue", "ping"],
                cwd=root, env=with_stub, text=True, timeout=10,
            )
            config = work_home / "config.toml"
            config.write_text(config.read_text(encoding="utf-8").replace(
                "execution_enabled = false", "execution_enabled = true"), encoding="utf-8")
            subprocess.check_output(
                [str(command), "--home", str(work_home), "work", "--execute", "--once"],
                cwd=root, env=with_stub, text=True, timeout=15,
            )
            task = json.loads(subprocess.check_output(
                [str(command), "--home", str(work_home), "status", "1"],
                cwd=root, env=with_stub, text=True, timeout=10,
            ))
            self.assertEqual(task["status"], "succeeded")
            self.assertEqual(task["result"], "VARDNOX_OK")
