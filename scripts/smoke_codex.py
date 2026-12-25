"""Exercise one isolated CLI task. A real Codex call requires --live."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TASK = "Use no tools. Reply with exactly VARDNOX_OK and nothing else."


def smoke(live: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="vardnox-smoke-") as tmp:
        home = Path(tmp).resolve() / "home"
        env = dict(os.environ, VARDNOX_HOME=str(home))
        if not live:
            # Replace PATH entirely. Even a broken stub cannot fall through to Codex.
            env["PATH"] = tmp
            stub = Path(tmp) / "codex"
            stub.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli offline")
elif args == ["exec", "--help"]:
    print("--ephemeral --sandbox --skip-git-repo-check --output-last-message")
elif args[0] == "exec" and sys.stdin.read().endswith({TASK!r}):
    Path(args[args.index("--output-last-message") + 1]).write_text("VARDNOX_OK")
else:
    sys.exit(2)
""", encoding="utf-8")
            stub.chmod(0o700)

        def cli(*args: str) -> str:
            return subprocess.check_output(
                [sys.executable, "-m", "vardnox", "--home", str(home), *args],
                cwd=ROOT, env=env, text=True,
            ).strip()

        cli("init")
        print(cli("check"), flush=True)
        task_id = cli("enqueue", TASK)
        config = home / "config.toml"
        config.write_text(config.read_text().replace(
            "execution_enabled = false", "execution_enabled = true"
        ))
        started = time.monotonic()
        cli("work", "--execute", "--once")
        elapsed = time.monotonic() - started
        task = json.loads(cli("status", task_id))
        if task["status"] != "succeeded" or task["result"] != "VARDNOX_OK":
            raise SystemExit(f"Unexpected task status or reply (status={task['status']})")
        print(f"PASS mode={'live' if live else 'offline'} task={task_id} worker={elapsed:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="use Codex on PATH and consume quota")
    try:
        smoke(parser.parse_args().live)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Vardnox CLI failed (exit {exc.returncode})")
