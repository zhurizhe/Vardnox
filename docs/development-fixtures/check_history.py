"""Calibrate the specification against two pinned local revisions, never a candidate."""

from pathlib import Path
import subprocess
import sys
import tempfile

BASE = "10d10abc87ea8feb9e7959fa965164b72fe3a672"
FIX = "eded4df1bac028077d0af2a4b6bf991bc42101b6"
HERE = Path(__file__).resolve().parent
FILES = ("vardnox/__init__.py", "vardnox/core/__init__.py",
         "vardnox/core/capabilities.py", "vardnox/core/publish.py")


def run(root, *cases):
    command = [sys.executable, "-I", "-B", "-S", str(HERE / "preflight_cases.py"), *cases]
    result = subprocess.run(command, cwd=root, capture_output=True, text=True,
                            env={"TMPDIR": str(root.parent)}, timeout=10)
    print(result.stderr, flush=True)
    return result.returncode, result.stderr


def require(condition):
    if not condition:
        raise SystemExit("Calibration failed. Inspect revision, test identities and failure reason.")


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "source"
        for rev in (BASE, FIX):
            print("publish.py", rev, flush=True)
            for path in FILES if rev == BASE else FILES[-1:]:
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(subprocess.check_output(
                    ["git", "--no-replace-objects", "cat-file", "blob", f"{rev}:{path}"],
                    cwd=HERE, timeout=10))
            if rev == BASE:
                code, log = run(root, "Preflight.test_reproduce")
                require(code == 1 and "FAILED (failures=1)" in log and
                        "AssertionError: unexpected capability error: invalid_rules" in log)
                code, log = run(root, "Preflight.test_character_rule_unchanged")
                require(code == 0 and "Ran 1 test" in log and log.rstrip().endswith("OK"))
            else:
                code, log = run(root)
                require(code == 0 and "Ran 5 tests" in log and log.rstrip().endswith("OK"))
    print("Historical controls matched. Development executor NOT_TESTED.")


if __name__ == "__main__":
    main()
