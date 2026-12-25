"""Local CLI gateway."""

import argparse
import json
import os
import time
from contextlib import closing
from pathlib import Path

from ..home import initialize
from .governance import compose, read_config
from .scheduler import work
from .state import State
from .supervisor import HarnessLoader


def cli(load_harness: HarnessLoader, argv=None) -> None:
    parser = argparse.ArgumentParser(prog="vardnox")
    parser.add_argument("--home", type=Path, default=os.getenv("VARDNOX_HOME", "~/.vardnox"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create missing user files")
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
        initialize(home)
        print(home)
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
