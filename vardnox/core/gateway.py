"""Local CLI gateway."""

import argparse
import json
import os
import shutil
import time
from contextlib import closing
from pathlib import Path

from ..home import ensure_private_home, initialize
from . import service
from .browser import load_browser_config
from .governance import compose, current_timeout, execution_timeout, read_config
from .schedule import initial_due, normalize_cron, validate_every
from .policy import load_policy
from .scheduler import report_events, work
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
    try:
        browser = load_browser_config(config)
    except ValueError:
        lines.append("Browser: invalid [browser] configuration; run `vardnox check`.")
    else:
        if browser.enabled:
            lines.append("Browser: enabled in config.toml; run `vardnox check` to verify the runtime.")
        else:
            lines.append("Browser: disabled in config.toml.")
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
    schedules = commands.add_parser("schedule", help="manage recurring tasks")
    schedule_actions = schedules.add_subparsers(dest="schedule_command", required=True)
    schedule_add = schedule_actions.add_parser("add", help="add a recurring task")
    schedule_add.add_argument("task")
    timing = schedule_add.add_mutually_exclusive_group(required=True)
    timing.add_argument("--every", type=int, metavar="SECONDS",
                        help="repeat every SECONDS (minimum 60)")
    timing.add_argument("--cron", metavar="EXPR",
                        help='5-field cron in local time, for example "0 9 * * *"')
    schedule_actions.add_parser("list", help="list recurring tasks")
    for action, help_text in (("pause", "pause a recurring task"),
                              ("resume", "resume a recurring task"),
                              ("remove", "remove a recurring task")):
        schedule_actions.add_parser(action, help=help_text).add_argument("id", type=int)
    policies = commands.add_parser("policy", help="inspect durable gates and safe local events")
    policy_actions = policies.add_subparsers(dest="policy_command", required=True)
    policy_actions.add_parser("status", help="show durable counters, budget and blocked task IDs")
    policy_events = policy_actions.add_parser("events", help="list safe local policy events")
    policy_events.add_argument("--after", type=int, default=0)
    policy_events.add_argument("--limit", type=int, default=100)
    policy_actions.add_parser("resume", help="explicitly reset instance failures and a corrected clock gate")
    services = commands.add_parser("service", help="manage the systemd user service")
    service_actions = services.add_subparsers(dest="service_command", required=True)
    service_actions.add_parser("install", help="install and start the user service")
    service_actions.add_parser("status", help="show service state")
    service_actions.add_parser("uninstall", help="stop and remove the user service")
    worker = commands.add_parser("work", help="run the foreground worker")
    worker.add_argument("--execute", action="store_true", required=True,
                        help="allow real harness calls, which can consume quota")
    worker.add_argument("--once", action="store_true", help="process at most one due task")
    args = parser.parse_args(argv)
    # The user unit outlives a moved or deleted Vardnox data directory.
    if args.command == "service" and args.service_command == "status":
        print("\n".join(service.status()))
        return
    if args.command == "service" and args.service_command == "uninstall":
        print(f"Removed {service.uninstall()}")
        return
    home = args.home.expanduser().resolve()
    if args.command == "init":
        info = initialize(home, harness_executable=args.harness_executable)
        print(_init_report(home, info))
        return
    if not (home / "config.toml").is_file():
        parser.error("Run init first")
    ensure_private_home(home)
    if args.command == "check":
        config = read_config(home)
        load_policy(config)
        print(load_harness(config).check())
        return
    if args.command == "preview":
        print(compose(home, args.task))
        return
    if args.command == "service":
        config = read_config(home)
        execution_timeout(config)
        load_policy(config)
        load_harness(config).check()
        current_timeout(home, config.get("harness"), config.get("browser"))
        path = service.install(home, config)
        print(f"Installed {path}")
        print(f"Service {service.SERVICE_NAME} enabled and started.")
        print("Check status: vardnox service status")
        print("Logs: journalctl --user -u vardnox.service")
        print("For startup without an active login session: loginctl enable-linger $USER")
        return

    state = State(home)
    with closing(state.db):
        if args.command == "policy":
            if args.policy_command == "events":
                if args.after < 0 or not 1 <= args.limit <= 1000:
                    parser.error("--after must be nonnegative; --limit must be from 1 to 1000")
                print(json.dumps(state.policy.events(args.after, args.limit), indent=2))
            elif args.policy_command == "status":
                print(json.dumps(state.policy.snapshot(time.time()), indent=2))
            else:
                cursor = state.db.execute("SELECT coalesce(max(id),0) FROM policy_events").fetchone()[0]
                with state.write_transaction():
                    state.policy.resume(time.time())
                report_events(state, cursor)
                print(json.dumps(state.policy.snapshot(time.time()), indent=2))
        elif args.command == "enqueue":
            if not 0 <= args.delay <= 31536000:
                parser.error("--delay must be between 0 and 31536000 seconds")
            print(state.enqueue(args.task, time.time() + args.delay))
        elif args.command == "status":
            print(json.dumps(state.status(args.id), ensure_ascii=False, indent=2))
        elif args.command == "cancel":
            state.cancel(args.id)
        elif args.command == "schedule":
            if args.schedule_command == "add":
                if args.every is not None:
                    kind, spec = "every", str(validate_every(args.every))
                else:
                    kind, spec = "cron", normalize_cron(args.cron)
                due = initial_due(kind, spec, time.time())
                print(state.add_schedule(args.task, kind, spec, due))
            elif args.schedule_command == "list":
                print(json.dumps(state.list_schedules(), ensure_ascii=False, indent=2))
            elif args.schedule_command == "pause":
                state.pause_schedule(args.id)
            elif args.schedule_command == "resume":
                cursor = state.db.execute("SELECT coalesce(max(id),0) FROM policy_events").fetchone()[0]
                state.resume_schedule(args.id, time.time())
                report_events(state, cursor)
            elif args.schedule_command == "remove":
                state.remove_schedule(args.id)
        elif args.command == "work":
            work(home, state, load_harness, once=args.once)
