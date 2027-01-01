"""Local CLI gateway."""

import argparse
import json
import os
import re
import shutil
import time
from contextlib import closing
from pathlib import Path

from ..home import ensure_private_home, initialize
from . import service
from .governance import compose, current_timeout, execution_timeout, read_config
from .schedule import initial_due, normalize_cron, validate_every
from .policy import load_policy
from .state import State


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
        from .browser import load_browser_config
        browser = load_browser_config(config)
    except ValueError:
        lines.append("Browser: invalid [browser] configuration; run `vardnox check`.")
    else:
        if browser.enabled:
            lines.append("Browser: enabled in config.toml; run `vardnox check` to verify the runtime.")
        else:
            lines.append("Browser: disabled in config.toml.")
    return "\n".join(lines)


def cli(load_harness, argv=None) -> None:
    parser = argparse.ArgumentParser(prog="vardnox")
    parser.add_argument("--home", type=Path, default=os.getenv("VARDNOX_HOME", "~/.vardnox"))
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create missing user files and detect the local harness")
    init.add_argument("--dot", action="store_true", help="create a new isolated Dot home")
    ask = commands.add_parser("ask", help="send verbatim input to the Dot session in this home")
    ask.add_argument("text")
    ask.add_argument("--scope", default="main")
    ask.add_argument("--execute", action="store_true", required=True)
    init.add_argument("--harness-executable", metavar="PATH",
                      help="absolute path or command on PATH for the Codex CLI; new config only")
    commands.add_parser("check", help="check the configured CLI without sending a task")
    commands.add_parser("preview", help="print local context only").add_argument("task")
    queue = commands.add_parser("enqueue", help="store a task for the worker")
    queue.add_argument("task")
    queue.add_argument("--delay", type=int, default=0, help="seconds before eligible")
    commands.add_parser("status").add_argument("id", type=int, nargs="?")
    commands.add_parser("health", help="read-only runtime status without a model or worker")
    commands.add_parser("cancel").add_argument("id", type=int)
    slack = commands.add_parser("slack", help="manage the optional Slack DM bridge")
    slack_actions = slack.add_subparsers(dest="slack_command", required=True)
    slack_actions.add_parser("check", help="check Slack credentials online without sending messages")
    slack_actions.add_parser("serve", help="receive Slack DMs and return results in the foreground")
    slack_actions.add_parser("status", help="show local Slack delivery status without connecting")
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
    models = commands.add_parser("models", help="inspect ordered model candidates and cooldowns")
    model_actions = models.add_subparsers(dest="models_command", required=True)
    model_actions.add_parser("check", help="validate [models] references and credentials without calling")
    model_reset = model_actions.add_parser("reset", help="clear a candidate pool cooldown (or all)")
    model_reset.add_argument("alias", nargs="?")
    approvals = commands.add_parser("approval", help="inspect and decide local paid-fallback approvals")
    approval_actions = approvals.add_subparsers(dest="approval_command", required=True)
    approval_actions.add_parser("list", help="list pending and recent approvals")
    for action, help_text in (("approve", "approve a local task's paid fallback"),
                              ("reject", "reject a local task's paid fallback")):
        approval_actions.add_parser(action, help=help_text).add_argument("task_id", type=int)
    services = commands.add_parser("service", help="manage the systemd user service")
    service_actions = services.add_subparsers(dest="service_command", required=True)
    service_actions.add_parser("install", help="install and start the user service")
    service_actions.add_parser("status", help="show service state")
    service_actions.add_parser("uninstall", help="stop and remove the user service")
    delegate = commands.add_parser("delegate", help="submit a local delegation goal")
    delegate.add_argument("goal")
    delegate.add_argument("--input", action="append", default=[], metavar="NAME=PATH")
    delegate.add_argument("--plan-only", action="store_true")
    delegate.add_argument("--plan-file", metavar="PATH")
    delegate.add_argument("--saved-plan", type=int)
    delegate.add_argument("--window-start", type=float)
    delegate.add_argument("--window-end", type=float)
    delegate.add_argument("--data-class", choices=["personal", "public"], default="personal")
    delegate.add_argument("--request-id")
    delegate.add_argument("--max-steps", type=int)
    delegate.add_argument("--max-revisions", type=int)
    delegate.add_argument("--max-model-calls", type=int)
    delegate.add_argument("--max-requests", type=int)
    delegate.add_argument("--max-bytes", type=int)
    delegate.add_argument("--max-items", type=int)
    delegate.add_argument("--max-amount", type=int)
    delegate.add_argument("--timeout", type=int, dest="total_timeout")
    runs = commands.add_parser("run", help="inspect delegation runs")
    run_actions = runs.add_subparsers(dest="run_command", required=True)
    run_show = run_actions.add_parser("show")
    run_show.add_argument("id", type=int)
    plans = commands.add_parser("plan", help="saved delegation plans")
    plan_actions = plans.add_subparsers(dest="plan_command", required=True)
    plan_actions.add_parser("list")
    plan_save = plan_actions.add_parser("save")
    plan_save.add_argument("run_id", type=int)
    plan_save.add_argument("--name")
    rules = commands.add_parser("rule", help="manage delegation periodic rules")
    rule_actions = rules.add_subparsers(dest="rule_command", required=True)
    rule_actions.add_parser("list")
    for action in ("pause", "resume", "remove"):
        rule_actions.add_parser(action).add_argument("id", type=int)
    worker = commands.add_parser("work", help="run the foreground worker")
    worker.add_argument("--role", choices=("chat", "research"), help="Dot role (default both)")
    worker.add_argument("--execute", action="store_true", required=True,
                        help="allow real harness calls, which can consume quota")
    worker.add_argument("--once", action="store_true", help="process at most one due task")
    commands.add_parser("step-run", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command == "step-run":
        from . import isolation
        return isolation.cli_step_run()
    # These credentials belong only to the standalone bridge, never child processes.
    app_token = os.environ.pop("VARDNOX_SLACK_APP_TOKEN", "")
    bot_token = os.environ.pop("VARDNOX_SLACK_BOT_TOKEN", "")
    # The user unit outlives a moved or deleted Vardnox data directory.
    if args.command == "service" and args.service_command == "status":
        print("\n".join(service.status()))
        return
    if args.command == "service" and args.service_command == "uninstall":
        print(f"Removed {service.uninstall()}")
        return
    home = args.home.expanduser().resolve()
    if args.command == "init":
        if args.dot or ((home / "config.toml").is_file() and read_config(home).get("dot", {}).get("enabled")):
            from ..dot.worker import init_home
            return init_home(home, args.harness_executable)
        info = initialize(home, harness_executable=args.harness_executable)
        print(_init_report(home, info))
        return
    if not (home / "config.toml").is_file():
        parser.error("Run init first")
    ensure_private_home(home)
    from ..dot import enabled
    if enabled(read_config(home)):
        from ..dot.worker import command
        return command(home, args, app_token, bot_token)
    if args.command == "ask" or getattr(args, "role", None):
        raise ValueError("Requires a Dot home")
    from .models import check_models, load_models_config
    from .scheduler import report_events, work
    if args.command == "slack":
        from ..slack import run
        run(home, args.slack_command, app_token, bot_token)
        return
    if args.command == "check":
        from ..slack import load_slack_config
        from .limits import load_limits
        from .isolation import load_isolation_config
        config = read_config(home)
        load_slack_config(config)
        load_policy(config)
        load_models_config(config)
        load_limits(config)
        load_isolation_config(config)
        print(load_harness(config).check())
        return
    if args.command == "preview":
        print(compose(home, args.task))
        return
    if args.command == "service":
        config = read_config(home)
        execution_timeout(config)
        load_policy(config)
        from .limits import load_limits
        from .isolation import load_isolation_config
        load_limits(config)
        load_isolation_config(config)
        load_harness(config).check()
        current_timeout(home, config.get("harness"), config.get("browser"))
        path = service.install(home, config)
        print(f"Installed {path}")
        print(f"Service {service.SERVICE_NAME} enabled and started.")
        print("Check status: vardnox service status")
        print("Logs: journalctl --user -u vardnox.service")
        print("For startup without an active login session: loginctl enable-linger $USER")
        return

    # `status` and `health` are read-only views: opening an existing home must
    # not upgrade it.
    state = State(home, migrate=args.command not in ("status", "health"))
    with closing(state.db):
        if args.command == "health":
            from . import service_state
            now = time.time()
            try:
                config = read_config(home)
            except (OSError, ValueError):
                config = {}
            try:
                policy = state.policy.snapshot(now)
            except Exception:
                policy = None
            try:
                counts = {row["status"]: row["count"] for row in state.db.execute(
                    "SELECT status,count(*) AS count FROM tasks GROUP BY status")}
            except Exception:
                counts = {}
            try:
                unconfirmed = state.db.execute(
                    "SELECT count(*) FROM deliveries WHERE state IN ('unconfirmed','failed')"
                ).fetchone()[0]
            except Exception:
                unconfirmed = None
            print(json.dumps({
                "worker": service_state.worker_snapshot(state.db, now, role=state.role),
                "bridge": service_state.bridge_snapshot(state.db, now),
                "execution_enabled": config.get("execution_enabled") is True,
                "tasks": counts, "policy": policy, "unconfirmed_deliveries": unconfirmed,
            }, ensure_ascii=False, indent=2))
            return
        if args.command == "policy":
            if args.policy_command == "events":
                if args.after < 0 or not 1 <= args.limit <= 1000:
                    parser.error("--after must be nonnegative; --limit must be from 1 to 1000")
                print(json.dumps(state.policy.events(args.after, args.limit), indent=2))
            elif args.policy_command == "status":
                print(json.dumps(state.policy.snapshot(time.time()), indent=2))
            else:
                cursor = state.policy.cursor()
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
                cursor = state.policy.cursor()
                state.resume_schedule(args.id, time.time())
                report_events(state, cursor)
            elif args.schedule_command == "remove":
                state.remove_schedule(args.id)
        elif args.command == "models":
            if args.models_command == "check":
                config = read_config(home)
                print(json.dumps(check_models(load_models_config(config)), ensure_ascii=False, indent=2))
            else:
                config = read_config(home)
                catalog = load_models_config(config)
                with state.write_transaction():
                    if args.alias is None:
                        state.policy.db.execute("DELETE FROM model_cooldowns")
                        cleared = [c.alias for c in catalog.candidates]
                    else:
                        candidate = catalog.by_alias(args.alias)
                        if candidate is None:
                            parser.error("Unknown candidate alias")
                        state.policy.clear_cooldown(candidate.pool_key)
                        cleared = [candidate.alias]
                print(json.dumps({"cleared": cleared}, ensure_ascii=False, indent=2))
        elif args.command == "approval":
            if args.approval_command == "list":
                rows = state.db.execute("""SELECT id,task_id,channel,candidate_alias,candidate_model,
                    reason,fee_info,status,created_at,expires_at,decided_at,consumed_at
                    FROM approvals ORDER BY id DESC LIMIT 50""")
                print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
            else:
                approval = state.approval_for_task(args.task_id, statuses=("pending",))
                if approval is None:
                    raise ValueError("No pending approval for this task")
                if approval["channel"] != "local":
                    raise ValueError("Slack tasks must be approved in the matching Slack DM thread")
                now = time.time()
                if args.approval_command == "reject":
                    state.decide_approval(approval["id"], "denied", now)
                elif now >= approval["expires_at"]:
                    with state.write_transaction():
                        state.db.execute("UPDATE approvals SET status='expired', decided_at=? WHERE id=?",
                                         (now, approval["id"]))
                        state.finish(args.task_id, "cancelled", error="Paid approval expired.",
                                     error_code="approval_expired")
                else:
                    state.decide_approval(approval["id"], "approved", now)
                row = state.db.execute("SELECT status FROM approvals WHERE id=?",
                                       (approval["id"],)).fetchone()
                print(json.dumps({"task_id": args.task_id, "approval": row["status"]}))
        elif args.command == "delegate":
            from . import delegation
            config = read_config(home)
            try:
                dcfg = delegation.load_delegation_config(config, home)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
            if not dcfg.enabled:
                raise ValueError("Delegation disabled. Enable [delegation] in config.toml")
            goal_text, inline_inputs = delegation.parse_input_lines(args.goal)
            inputs = dict(inline_inputs)
            for item in args.input:
                name, sep, value = item.partition("=")
                if not sep or not name.strip() or not value.strip():
                    parser.error("--input must be NAME=PATH")
                inputs[name.strip()] = value.strip()
            intent = "execute"
            periodic = None
            explicit_plan = None
            if args.saved_plan is not None:
                intent = "execute"
            elif args.plan_file:
                try:
                    explicit_plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    parser.error("--plan-file must contain valid JSON")
            elif args.plan_only:
                intent = "plan_only"
            else:
                classified = delegation.classify_intent(goal_text, direct=True, enabled=True)
                candidate = classified["intent"] if classified else "execute"
                if candidate in ("quoted", "discussion", "negated"):
                    print(json.dumps({"intent": candidate, "created": False},
                                     ensure_ascii=False))
                    return
                if candidate == "periodic":
                    intent = "periodic"
                    try:
                        periodic = delegation.parse_periodic(goal_text, "UTC")
                    except delegation.DelegationError as exc:
                        raise ValueError(f"Periodic goal invalid: {exc.code}") from None
                elif candidate == "plan_only" or args.plan_only:
                    intent = "plan_only"
            if intent == "execute" and not args.plan_only and args.saved_plan is None \
                    and explicit_plan is None and not inputs and re.search(
                        r"(两份|日程|文件|表格|附件|文档|清单|数据源|材料)", goal_text):
                intent = "needs_input"
            overrides = {
                "max_steps": args.max_steps, "max_revisions": args.max_revisions,
                "max_model_calls": args.max_model_calls, "max_requests": args.max_requests,
                "max_bytes": args.max_bytes, "max_items": args.max_items,
                "max_amount": args.max_amount, "total_timeout_seconds": args.total_timeout,
            }
            owner = "local"
            try:
                from ..slack import load_slack_config
                slack_cfg = load_slack_config(config)
            except ValueError:
                slack_cfg = None
            if slack_cfg is not None:
                owner = slack_cfg.user_id
            result = delegation.submit_goal(
                state, config, home, owner=owner, binding="local", channel=None,
                thread_ts=None, request_text=args.goal, goal_text=goal_text or args.goal,
                intent=intent, inputs=inputs, data_class=args.data_class,
                request_id=args.request_id, window_start=args.window_start,
                window_end=args.window_end, saved_plan_id=args.saved_plan,
                explicit_plan=explicit_plan, plan_only=args.plan_only,
                limits_overrides=overrides, now=time.time())
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "run":
            from . import delegation
            row = state.db.execute("SELECT * FROM runs WHERE id=?", (args.id,)).fetchone()
            if row is None:
                raise ValueError("Unknown run")
            run = dict(row)
            plan = state.db.execute("""SELECT revision,plan,status FROM plans
                WHERE goal_id=? ORDER BY revision DESC LIMIT 1""", (run["goal_id"],)).fetchone()
            steps = [dict(r) for r in state.db.execute(
                "SELECT * FROM run_steps WHERE run_id=? ORDER BY id", (args.id,))]
            adjustments = [dict(r) for r in state.db.execute(
                "SELECT * FROM run_adjustments WHERE run_id=? ORDER BY id", (args.id,))]
            requests = [dict(r) for r in state.db.execute(
                "SELECT request_id,candidate_alias,model,phase,status,error_code,reserved_amount,settled_amount,provider_receipt FROM transport_requests WHERE run_id=? ORDER BY id",
                (args.id,))]
            result = json.loads(run["result"]) if run["result"] else None
            print(json.dumps({
                "run": {k: run[k] for k in ("id", "goal_id", "status", "goal_text",
                                            "plan_revision", "window_start", "window_end",
                                            "error_code", "created", "updated")},
                "plan": json.loads(plan["plan"]) if plan else None,
                "steps": steps, "adjustments": adjustments, "requests": requests,
                "result": result,
            }, ensure_ascii=False, indent=2))
        elif args.command == "plan":
            from . import delegation
            if args.plan_command == "list":
                rows = state.db.execute("""SELECT id,owner,name,goal_text,params,version,
                    created,updated FROM saved_plans ORDER BY id DESC LIMIT 50""")
                print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
            else:
                owner = "local"
                try:
                    from ..slack import load_slack_config
                    slack_cfg = load_slack_config(read_config(home))
                except ValueError:
                    slack_cfg = None
                if slack_cfg is not None:
                    owner = slack_cfg.user_id
                print(json.dumps(delegation.save_run_as_plan(
                    state, args.run_id, owner, args.name), ensure_ascii=False, indent=2))
        elif args.command == "rule":
            from . import delegation
            if args.rule_command == "list":
                rows = state.db.execute("""SELECT id,owner,binding,saved_plan_id,goal_text,
                    timezone,kind,spec,enabled,notify_conditions,version,next_due,last_window
                    FROM delegation_rules ORDER BY id""")
                print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
            else:
                print(json.dumps(delegation.rule_action(state, args.id, args.rule_command),
                                 ensure_ascii=False, indent=2))
        elif args.command == "work":
            work(home, state, load_harness, once=args.once)
