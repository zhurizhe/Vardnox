"""Minimal CLI for the Dot-only wheel. Both builds share the same command handlers."""
import argparse
import os
from pathlib import Path

from ..core.governance import read_config
from ..home import ensure_private_home
from . import enabled, worker


def cli(_load_harness=None, argv=None):
    parser = argparse.ArgumentParser(prog="vardnox")
    parser.add_argument("--home", type=Path, default=os.getenv("VARDNOX_HOME", "~/.vardnox"))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--dot", action="store_true", help=argparse.SUPPRESS)
    init.add_argument("--harness-executable")
    for name in ("check", "health"):
        commands.add_parser(name)
    commands.add_parser("status").add_argument("id", type=int, nargs="?")
    commands.add_parser("slack").add_argument("slack_command", choices=["check", "serve", "status"])
    policy = commands.add_parser("policy")
    policy.add_argument("policy_command", choices=["status", "events", "resume"])
    policy.add_argument("--after", type=int, default=0)
    policy.add_argument("--limit", type=int, default=100)
    ask = commands.add_parser("ask")
    ask.add_argument("text")
    ask.add_argument("--scope", default="main")
    work = commands.add_parser("work")
    work.add_argument("--role", choices=["chat", "research"])
    work.add_argument("--once", action="store_true")
    for p in (ask, work):
        p.add_argument("--execute", action="store_true", required=True)
    executor = commands.add_parser("exec")
    executor.add_argument("--role", choices=["chat", "research"], required=True)
    executor.add_argument("--socket", required=True)
    executor.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "exec":
        from . import executors
        return executors.executor_main(args.role, args.socket, args.state_dir.expanduser().resolve())
    home = args.home.expanduser().resolve()
    if args.command == "init":
        return worker.init_home(home, args.harness_executable)
    ensure_private_home(home)
    if not enabled(read_config(home)):
        raise ValueError("This wheel requires a Dot home. Migrate a stopped copy first.")
    return worker.command(home, args, os.environ.pop("VARDNOX_SLACK_APP_TOKEN", ""),
                          os.environ.pop("VARDNOX_SLACK_BOT_TOKEN", ""))
