"""The isolated wheel must work with no old planner, browser or direct transport."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


class WheelTests(unittest.TestCase):
    def test_minimal_wheel(self):
        spec = importlib.util.spec_from_file_location("_build_backend", ROOT / "_build_backend.py")
        backend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backend)
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            name = backend.build_wheel(tmp, config_settings={"edition": "dot"})
            with zipfile.ZipFile(tmp / name) as z:
                for module in ("slack_legacy", "core/delegation", "core/browser", "core/transport",
                               "core/models", "core/capabilities", "core/dataops", "core/scheduler"):
                    self.assertNotIn("vardnox/" + module + ".py", z.namelist())
                z.extractall(tmp)
            def run(*args):
                result = subprocess.run([sys.executable, "-B", "-S", "-m", "vardnox", "--home",
                    str(tmp / "test-home"), *args], env={"PATH": os.defpath, "HOME": str(tmp)},
                    cwd=tmp, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout
            run("init")
            self.assertTrue(json.loads(run("health"))["dot_enabled"])
            self.assertIn("execution_disabled", run("ask", "--execute", "状态"))
            run("work", "--execute", "--once")
            self.assertEqual(json.loads(run("slack", "status")), [])
