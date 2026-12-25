"""Local CLI gateway."""

import argparse
import json
import os
import shutil
import time
from contextlib import closing
from pathlib import Path

from ..home import initialize
from .governance import compose, read_config
from .scheduler import work
from .state import State
from .supervisor import HarnessLoader


def _init_report(home: Path, info: dict) -> str:
    lines = [str(home)]
    if info["created"]:
        lines.append("Created: " + ", ".join(info["created"]))
    if not info["config_created"]:
        lines.append("Existing files preserved.")
    try:
        config = read_config(home)
    except (OSError, ValueError) as exc:
        lines.append(f"Config needs attention: {exc}")
        return "\n".join(lines)
    spec = config.get("harness", {"name": "codex"})
    executable = spec.get("executable", "codex") if isinstance(spec, dict) else None
    if not isinstance(spec, dict) or spec.get("name", "codex") != "codex":
        lines.append("Harness: unsupported [harness] configuration; run `vardnox check`.")
    elif not isinstance(executable, str) or not executable.strip():
        lines.append("Harness: invalid harness.executable; run `vardnox check`.")
    else:
        found = shutil.which(executable)
        if found and os.path.isfile(found):
            lines.append(f"Harness: codex at {os.path.abspath(found)}")
            lines.append("Run `vardnox check` to verify the local Codex CLI.")
        else:
            lines.append(f"Harness: {executable} not found on this machine.")
            lines.append("Offline commands still work. Install Codex CLI yourself, or set "
                         "[harness].executable in config.toml, then run `vardnox check`.")
    if config.get("execution_enabled") is True:
        lines.append("Execution is enabled in config.toml.")
    else:
        lines.append("Execution is disabled by default; review config.toml before enabling it.")
    return "\n".join(lines)


def cli(load_harness: HarnessLoader, argv=None) -> None:
    parser = argparse.ArgumentParser(prog="vardnox")
    parser.add_argument("--home", type=Path, default=os.getenv("VARDNOX_HOME", "~/.vardnox"))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create missing user files and detect the local harness")
    init.add_argument("--harness-executable", metavar="PATH",
                      help="absolute path or command on PATH for the Codex CLI; new config only")
    commands.add_parser("check", help="check the configured CLI without sending a task")
    commands.add_parser("preview", help="print local context only").add_argument("task")
    queue = commands.add_parser("enqueue", help="store a task for the worker")
    queue.add_argument("task")
    queue.add_argument("--delay", type=int, default=0, help="seconds before eligible")
    commands.add_parser("status").add_argument("id", type=int, nargs="?")
    commands.add_parser("cancel").add_argument("id", type=int)
    worker = commands.add_parser("work", help="run the foreground worker")
    worker.add_argument("--execute", action="store_true", required=True,
                        help="allow real harness calls, which can consume quota")
    worker.add_argument("--once", action="store_true", help="process at most one due task")
    args = parser.parse_args(argv)
    home = args.home.expanduser().resolve()
    if args.command == "init":
        info = initialize(home, harness_executable=args.harness_executable)
        print(_init_report(home, info))
        return
    if not (home / "config.toml").is_file():
        parser.error("Run init first")
    if args.command == "check":
        print(load_harness(read_config(home)).check())
        return
    if args.command == "preview":
        print(compose(home, args.task))
        return

    state = State(home)
    with closing(state.db):
        if args.command == "enqueue":
            if not 0 <= args.delay <= 31536000:
                parser.error("--delay must be between 0 and 31536000 seconds")
            print(state.enqueue(args.task, time.time() + args.delay))
        elif args.command == "status":
            print(json.dumps(state.status(args.id), ensure_ascii=False, indent=2))
        elif args.command == "cancel":
            state.cancel(args.id)
        elif args.command == "work":
            work(home, state, load_harness, once=args.once)
