# Vardnox

> **Dot candidate · opt-in edition, not deployed to production.** [Dot product requirements](docs/dot-product.zh-CN.md) · [Harness integration and code changes](docs/dot-design.zh-CN.md) · [Acceptance tests](docs/dot-tests.zh-CN.md) · [Development plan](docs/dot-plan.zh-CN.md) · [Final candidate acceptance](docs/dot-acceptance-2027-01-01.zh-CN.md). The usage instructions below cover the existing implementation.

A lightweight, always-on personal AI system.

**Early scaffold.** One instance runs one configured harness. Vardnox owns
the queue, personal context, run history and, when `[models]` is configured,
ordered model-candidate selection and fallback. Codex owns credentials and
native tools; secrets stay in environment variables. No model calls are
enabled by default.

## Install

On macOS or Linux with Python 3.11+ and SQLite 3.35+:

```sh
./scripts/install.sh
vardnox init
```

The installer creates an isolated virtual environment under
`~/.local/share/vardnox/venv`, installs this checkout with pip, and links the
`vardnox` command into `~/.local/bin`. It never edits shell profiles, installs
Codex or touches `~/.vardnox`. Set `PYTHON=/path/to/python3` to choose the
interpreter or `VARDNOX_BIN_DIR` to change the link directory. Re-running the
script upgrades the installed command and preserves your data. The package has
no required build or runtime dependencies, so `pip install .` also works offline in a
clean virtual environment. `pipx install .` is an alternative when pipx is
already available.

## Try it offline

You can also run directly from this checkout on macOS or Linux with Python
3.11+ and SQLite 3.35+. The base runtime uses only the standard library.

```sh
python3 -m vardnox init
python3 -m vardnox preview "What are my current goals?"
python3 -m vardnox enqueue "What are my current goals?" --delay 60
python3 -m vardnox status
python3 -m unittest discover -s tests
python3 scripts/smoke_codex.py
```

The smoke test uses a temporary Vardnox home and a local stub by default.
It verifies that a separate worker process persists the expected reply.
Only `python3 scripts/smoke_codex.py --live` submits a real test task to the
Codex CLI on PATH. That option uses your native Codex settings and can consume
quota. The temporary home is removed after either run.

`init` creates missing files under `~/.vardnox`. Set `VARDNOX_HOME` or
pass `--home PATH` before the command to use another directory. On first run
it checks for `codex` on PATH: if found, that absolute path is recorded in
`config.toml`; if not, the config keeps `executable = "codex"` and `init`
prints offline guidance. Use `vardnox init --harness-executable /path/to/codex`
to choose another local executable on first setup. Re-running `init` preserves
existing files, including `config.toml`. The data directory must be owned by the
current user. Vardnox sets it to owner-only mode (`0700`) before using it.
Preview prints personal context to your terminal. Enqueue stores a task
locally. `status` lists active tasks and the latest 30 entries. Use `status ID`
to inspect a task or result, or `cancel ID` to cancel a queued task.

For a failed task, run `python3 -m vardnox status ID`. The `error` field
describes the failure, `error_code` gives its category and `hint` suggests
what to check. Older entries may have no category or hint. Inspect any
partial work before resubmitting. Vardnox never retries automatically.

## Slack direct messages and optional channel mentions

Use a dedicated Slack app to queue tasks from one trusted member in one
workspace. The foreground bridge uses Socket Mode and needs no public HTTP
endpoint. It is disabled by default. See the [setup guide / 接入说明](docs/slack.zh-CN.md)
and [Slack app manifest](docs/slack-manifest.json).

Install with `python -m pip install '.[slack]'` in the Vardnox virtual
environment. Set `enabled = true`, `app_id`, `team_id` and `user_id` under
`[slack]` in your home's `config.toml`. Supply `VARDNOX_SLACK_APP_TOKEN` and
`VARDNOX_SLACK_BOT_TOKEN` only to the bridge process.

```sh
vardnox slack check    # online credential checks, no messages
vardnox slack serve    # receive DMs and post replies to their original threads
vardnox slack status   # local delivery status, no network
```

The bridge accepts tasks even with execution disabled. Review the queue before
starting the worker separately. Each DM is a new task with the same personal
context, tools and call limits as a local job. Successful replies can include
private data and are sent to Slack. Local and scheduled jobs stay local.

Optional channel mentions require the `app_mention` subscription,
`app_mentions:read`, app membership, and an explicit `channel_ids` allowlist.
Only the configured owner can trigger jobs. Channel replies are status-only
unless `channel_results = true` is explicitly enabled; use an isolated instance
without private context for shared channels. See the setup guide.

## Recurring tasks

Queue a task that the worker re-enqueues on a schedule:

```sh
vardnox schedule add "Summarize today's goals" --cron "0 9 * * *"
vardnox schedule add "Check the queue" --every 3600
vardnox schedule list
vardnox schedule pause ID
vardnox schedule resume ID
vardnox schedule remove ID
```

`--every` accepts 60 to 31536000 seconds and keeps its original cadence.
`--cron` accepts five fields (minute hour day month weekday) in the server's
local time with one-minute resolution; day-of-month and weekday follow standard
cron OR rules when both are restricted. Missed runs collapse into at most one
immediate task when the worker resumes. Each rule can have only one queued
task. While it waits, further triggers advance the schedule without adding
copies. Pausing or removing a rule leaves existing tasks intact. Resuming
calculates the next run from the current time. If the next run cannot be
calculated, the worker pauses that rule and reports `last_error` in
`schedule list`. Other rules and manual jobs continue normally.

Stop old workers before upgrading. On first database access Vardnox upgrades
the local schema in a transaction. Old tasks have no recorded schedule ID,
so they are preserved as-is and do not count toward the new limit.
See the [failure policy](docs/failure-policy.zh-CN.md)
for scheduling and failure behavior.

## Run as a systemd user service

On Linux with systemd, after enabling execution in `config.toml`:

```sh
vardnox service install
vardnox service status
vardnox service uninstall
```

`install` writes `~/.config/systemd/user/vardnox.service`, reloads systemd and
enables and starts the unit. The unit runs `vardnox --home <home> work --execute`
with `Restart=on-failure`, `RestartSec=30` and a start limit of 5 starts per
10 minutes. `install` requires execution to be enabled and the harness preflight
to pass and does not overwrite a unit it did not create. On systemctl failure,
it attempts to restore the previous unit, enablement and running state and
reports incomplete rollback. Status and uninstall work even after the Vardnox
data directory has moved. To start at boot
without an active login session, run `loginctl enable-linger $USER`. Logs are
available with `journalctl --user -u vardnox.service`. Service management is
systemd-only and not available on macOS.

The unit also carries host resource limits from the optional `[limits]` table
(defaults shown; missing keys use these values, out-of-range values or unknown
keys fail `check` and `service install`):

```toml
[limits]
memory_max_mb = 512          # MemoryMax=<N>M, 64..65536
cpu_quota_percent = 100      # CPUQuota=<N>%, 10..6400
tasks_max = 64               # TasksMax, 16..4096
nofile = 1024                # LimitNOFILE, 64..1048576
fsize_mb = 64                # LimitFSIZE, 1..65536
log_interval_seconds = 10    # LogRateLimitIntervalSec, 1..3600
log_burst = 200              # LogRateLimitBurst, 1..10000
```

The unit sets `OOMPolicy=continue` so a memory-capped child is killed without
tearing down the worker; the task ends as `failed`/`process_exit` and the
worker's normal failure restart applies. Limits apply to the worker and every
child process (Codex, browser MCP, scripts) in its cgroup. Changing `[limits]`
requires `vardnox service install` again (or restarting the unit) to re-render
and reload it; `systemctl --user show vardnox.service -p MemoryMax,CPUQuotaPerSecUSec,TasksMax,LimitNOFILE,LimitFSIZE` shows the effective values. Per-task
time, request, page, byte and item limits remain application-level settings
(`timeout_seconds`, `[delegation]` limits, browser limits).

### Role isolation (optional)

By default the worker runs capability steps in-process and starts Codex as its
own user. With an explicit `[isolation]` table it runs those roles through
launchers under separate unprivileged identities and fails closed when a
launcher or workspace is missing:

```toml
[isolation]
enabled = true
step_launcher = ["/opt/vardnox-isolation/run-step"]
model_launcher = ["/opt/vardnox-isolation/run-model"]
step_home = "/var/lib/vardnox-isolation/step"
model_scratch = "/var/lib/vardnox-isolation/scratch"
```

- `step_launcher` runs one capability step per call: the worker writes a JSON
  request to stdin and reads one JSON response (`{"ok": true, "output": {...},
  "used_bytes": N}` or `{"ok": false, "code": "...", "message": "...",
  "retryable": false}`). The launcher is expected to run
  `python -m vardnox step-run` under a dedicated unprivileged UID with a clean
  environment. The worker validates the response strictly, commits the result
  itself, and rejects reserved control fields in outputs (`task_id`, `run_id`,
  `approval`, `quota`, `destination`, `delivery`, `policy`, `limits`, ...) with
  `isolation_violation`. `report.render` and publishing ledgers are written
  under `step_home` by the step role.
- `model_launcher` is prefixed to the Codex command (for example
  `run-model codex exec ...`). It should drop to a separate UID with a clean
  environment and its own credentials; the reply is written into a per-call
  scratch directory (`1733`) under `model_scratch`.
- Fail closed: with `enabled = true`, a missing or non-executable launcher,
  missing `step_home` or missing `model_scratch` makes `check` fail and refuses
  the affected capability (`isolation_unavailable`) instead of falling back to
  the worker's identity. The worker's own database, backup and home stay
  private (`0700` home and `tasks/`, `0600` SQLite files).
- Without `[isolation]` (the default) behaviour is unchanged. Restricted
  browser modes keep their own `[browser] command` launcher.

## Configure and check the harness

`init` writes these defaults to new `config.toml` files; when Codex is found
on PATH during first setup, `executable` records its absolute path instead.
Older files without this table keep using Codex on PATH. Only the Codex
adapter is available.

```toml
[harness]
name = "codex"
executable = "codex"
```

Use a trusted command on PATH or an absolute executable path without arguments.
Run `python3 -m vardnox check` to check the local CLI version and required
`exec --help` options. This works with execution disabled. It sends no task
and does not test login, model access or quota. Offline commands still work
without a harness installed. To change the executable later, edit
`[harness].executable` in `config.toml` and run `check` again.

## Enable browser capability

Vardnox can attach a browser MCP server to each harness invocation. It is
disabled by default; new `config.toml` files include these defaults:

```toml
[browser]
enabled = false
headless = true
max_concurrent_sessions = 1
navigation_timeout_seconds = 30
idle_timeout_seconds = 300
```

Set `enabled = true` and bind a Playwright MCP runtime. Install Playwright MCP
and a Chromium build yourself (for example `@playwright/mcp` and
`playwright install chromium`), then point `command` and `args` at them:

```toml
[browser]
enabled = true
headless = true
max_concurrent_sessions = 1
navigation_timeout_seconds = 30
idle_timeout_seconds = 300
command = "/path/to/node"
args = [
  "/path/to/@playwright/mcp/cli.js",
  "--executable-path", "/path/to/chromium",
]

[browser.env]
LD_LIBRARY_PATH = "/path/to/sysroot/lib"
```

`command` is required when enabled and accepts a command on PATH or an
absolute path. `args` is the launcher prefix for the Playwright MCP CLI; do not
put `--headless`, `--isolated`, `--timeout-navigation` or `--idle-timeout`
there. Optional `[browser.env]` values stay out of command-line arguments and
apply only to the browser server. Its launcher reads a private file (mode
`0600`) alongside `reply.txt` in a private `0700` directory under
`<home>/runtime/codex-runs/`. The worker removes these files when the task
ends. If the worker is killed, its lock-holding wait process keeps the files
available for MCP lazy starts/reconnects, then removes them after the foreground
Harness exits. If that whole process group is killed, the next worker reclaims
marked files after acquiring the instance lock. Recovery only touches managed
files belonging to that instance; it does not scan system temporary directories
or follow symlinks. Vardnox maps `headless` to `--headless` (omitted when false),
always adds `--isolated`, and converts `navigation_timeout_seconds` and
`idle_timeout_seconds` to milliseconds for `--timeout-navigation` and
`--idle-timeout` (`0` disables idle closing). It injects the server as
`vardnox_browser` for each Codex invocation with `-c` overrides, auto-approves
its tools for non-interactive runs, and does not edit `~/.codex/config.toml`.
Native MCP servers configured there remain Codex's own tools; remove any
duplicate browser server (for example `[mcp_servers.playwright]`) if Vardnox
should be the only browser path.

Run `python3 -m vardnox check` to verify the browser runtime (`--version` and
required `--help` flags) without starting a task. Browser-enabled workers check
the runtime before claiming tasks and fail closed if it is missing or changes.
Restart the worker after changing `[browser]`; a running worker stops before
the next claim when the table changes. `max_concurrent_sessions` (1 to 16)
caps active browser sessions with local slot locks; because the worker runs one
task at a time, effective concurrency is at most 1, and a task fails with
`browser_busy` if no slot is free. Sessions are isolated (`--isolated`,
in-memory profile, no cookies persisted across tasks) and run with the
worker's user and network privileges outside the Codex sandbox. Headed mode
(`headless = false`) requires a display. Only enable browser access for tasks
and pages you trust.

### Restricted single-page mode for Slack DMs

An instance with `[slack].enabled = true` cannot use the full browser injection
above: `check` and the worker reject that combination. To let the configured
owner read one approved page per direct message, opt in explicitly:

```toml
[browser]
enabled = true
mode = "slack_dm"
allowed_origins = ["https://example.com"]
headless = true
# command / args / [browser.env] as above
```

In this mode a DM whose first word is `浏览` followed by a single HTTPS URL on
an allowed origin (no query, fragment, credentials or non-443 port) becomes a
browsing task; the worker re-checks the persisted Slack binding and current
origin list before reserving quota. Ordinary chat, channel mentions, CLI,
scheduled and older queued tasks never inherit browser tools. The single-page adapter
provides one argument-less business tool, `read_page()`. Navigation,
origin/redirect checks, HTTP errors, login walls, truncation and the structured
read record stay in the worker. The browser runs with a minimal environment
allowlist, and the browsing prompt omits identity, profile, goals and memory.
A page that cannot be read ends as `cancelled` with a fixed notice, keeps any
reserved attempt and does not change the failure counter; a model that never
calls `read_page()` fails with `browser_no_read`. See the
[setup guide](docs/slack.zh-CN.md) for message syntax, notices and rollback.

Both restricted modes require the task's `vardnox_browser` service to start
before the first model request. Codex may include its three native resource
helpers. Both readers reject listing resources, listing templates and reading
a URI. Configured model candidates use a private per-attempt Codex home.
For native login, keep the original provider configuration free of other MCP
services. A failed inventory check stops the attempt.

## Next development features (offline)

These features are implemented and covered by offline tests; real Slack/model/
browser acceptance is still pending. See [requirements](docs/requirements-next.zh-CN.md),
[Slack product guide](docs/slack.zh-CN.md) and [validation notes](docs/next-development-validation.zh-CN.md).

- **Continuous Slack conversations**: DM main window keeps recent confirmed
  turns; thread replies inherit the root branch without crossing branches;
  `新对话` resets the branch without deleting records. Only delivered,
  succeeded turns enter the prompt; truncation and delivery gaps are marked.
- **Multiple model candidates**: configure `[models]` and `[[models.candidates]]`
  with `[providers.<name>]`; `vardnox models check` validates duplicate aliases,
  references and missing credentials; `vardnox models reset [alias]` clears
  cooldowns. Without `[models]` the old single-interface behaviour is unchanged.
- **Quota / 429 fallback**: only provider-confirmed quota exhaustion or HTTP 429
  switches to the next automatic candidate (once per candidate per task).
  Every attempt is charged and recorded; the local daily budget is never
  bypassed; paid candidates are never auto-called.
- **Per-request paid approval**: when automatic candidates are exhausted, the
  task pauses as `awaiting_approval` and asks the authorised user in a Slack DM
  approval thread. Exact `允许 #ID` / `拒绝 #ID` replies are bound to the user,
  task, thread, candidate fingerprint and expiry; one approval starts one call.
  Local tasks use `vardnox approval list|approve|reject`.
- **Public web search and read-only interaction**: `[browser] mode = "public_web"`
  adds controlled `search_web`, `open_page` and `web_action` tools with
  per-hop public-address checks, site/page/action limits, no login, no external
  writes, source provenance and cached progress across 429 fallback. The
  single-page `slack_dm` mode remains available.

## Delegation and read-only publishing assistance (offline)

These features are implemented and covered by offline tests; real Slack and
real-provider acceptance passed in the isolated Linux acceptance instance on
2026-12-31, while real-platform acceptance is still pending. See the
[product requirements](docs/delegation-product.zh-CN.md),
[design](docs/delegation-design.zh-CN.md),
[test cases](docs/delegation-tests.zh-CN.md) and
[validation notes](docs/delegation-validation.zh-CN.md).

- **Read-only runtime status**: `vardnox health` prints entry and worker
  heartbeats, execution switch, queue counts, pause reasons, remaining daily
  attempts, candidate summary and unconfirmed deliveries without a model or a
  running worker. In Slack DMs the owner can send `状态` or `状态 #ID`; the
  bridge answers with the same read-only facts and never starts tasks, executes
  old ones or changes approvals.
- **Receipts and delivery outbox**: Slack receipts, progress, terminal results
  and reconciliation notices are persisted separately and delivered in order;
  only explicit platform rate limits (HTTP 429 with `Retry-After`) are retried,
  and sends whose outcome is unknown are marked `unconfirmed` instead of resent.
- **Delegation**: with `[delegation] enabled = true` (plus `allowed_roots` and
  step/revision/model-call/request/byte/item/amount/timeout limits),
  `vardnox delegate "<goal>" [--input NAME=PATH] [--plan-only] [--plan-file PATH]
  [--saved-plan ID]` records a run, its plan and steps. The worker executes only
  approved capabilities (read-only files under allowed roots, controlled public
  web access, local reports) and stores results, evidence and gaps.
  `vardnox run show ID`, `vardnox plan list|save RUN_ID` and
  `vardnox rule list|pause|resume|remove ID` inspect runs, saved plans and
  periodic delegation rules. Plans cannot grant new tools, external writes or
  paid calls.
- **Read-only publishing assistance**: the `publish.time@1`, `publish.media@1`,
  `publish.package@1`, `publish.preflight@1` and `publish.reconcile@1`
  capabilities prepare local draft packages, check files, time zones and DST,
  and reconcile remote records without uploading, scheduling or publishing.
  Verification and observation records are kept in
  `home/runtime/publish/ledger.json`. `publish.reconcile@1` network queries stay
  off unless `[delegation] allow_network = true` and `publish_endpoints` lists
  the allowed origins; requests are GET-only, follow no redirects and carry no
  credentials.
- **Read-only web collection**: two delegation capabilities share
  `[delegation] allow_network = true` and the same target rules — public HTTPS
  on port 443 (no IP literal, credentials or private/metadata host) unless the
  origin is explicitly listed in `[delegation] web_endpoints`:
  - `web.fetch@1` performs one bounded static HTTP(S) GET (no JavaScript) for
    pages and APIs. Redirects are followed up to 3 hops with the same
    validation per hop; the result carries `status`, `url`/`source_ref`,
    `title`, plain `text` (HTML tags and scripts stripped; JSON/text kept),
    `sha256`, `fetched_at`, `truncated`, `bytes` and `redirects`; raw size is
    capped at 512 KB, text at 100,000 characters, and bytes count against the
    run budget. No credentials, cookies or request bodies are sent.
  - `web.browse@1` opens one page in the controlled browser (Playwright MCP +
    Chromium through the configured `[browser]` command, e.g. `mode =
    "public_web"` with the `run-browser` launcher) so JavaScript-rendered
    content is captured. It uses the same URL validation, waits for late
    rendering, stops at login walls, returns rendered `text`, `title`,
    `url`/`source_ref`, `truncated`, `sha256`, `fetched_at` and up to 40
    links, and runs the browser process under its configured isolated role.
    It is executed by the trusted worker (like `model.analyze@1`) rather than
    the `[isolation]` step launcher.
- **Deterministic data and check capabilities**: `list.merge@1` (concatenate
  lists), `list.filter@1` (field conditions equals/not_equals/exists/
  not_exists/in/not_in/contains), `list.sort@1` and `list.limit@1`,
  `number.threshold@1` (batch le/lt/ge/gt/eq/ne comparison; missing or
  non-numeric values stay unknown; optional `baseline_field` diff),
  `content.check@1` (must_contain / must_not_contain), `links.screen@1`
  (external and write-like keyword screening for review) and
  `state.models@1` (read-only snapshot of configured model candidates,
  cooldowns and last attempts, executed by the trusted worker). `web.fetch@1`
  also returns extracted `links`, a `login_wall` hint and `duration_ms`;
  `data.dedupe@1` accepts `key_fields` to merge by chosen fields (e.g. title)
  and marks differing dates with `date_uncertain`/`dates`.

## Failure gates and daily call limits

Each home defaults to three consecutive failures and ten Harness call attempts
per UTC calendar day. Existing homes receive the same defaults when `[policy]`
is absent. To change them, add a separate table in `config.toml`:

```toml
[policy]
failure_threshold = 3
daily_call_limit = 10
```

Both values must be positive SQLite integers. Workers validate changes before
claiming and, after acquiring the final database write lock, again before
reserving a call. Invalid values stop execution. Changes do not erase usage or
resume an existing failure pause. Raising the daily limit records a local event.

```sh
vardnox policy status
vardnox policy events --after 0 --limit 100
vardnox schedule list
```

`policy status` is the **last applied database snapshot**, including UTC day,
used attempts, effective limits, consecutive failures, pause reasons, trigger
task ID, blocked queued task IDs and rule counters. It does not apply unread
file configuration, clear a pause or generate alerts. A worker applies valid
file changes on its next poll; `check` validates configuration without charging
a call. `policy events` reads durable safe metadata in event-ID order; use
`--after` to continue after the last event seen. Events contain no task text,
reply, native output, URLs, paths, environment values or credentials. They also
print to the terminal/systemd journal on a best-effort basis; the database is
the durable record. Policy events stay local, including when Slack is enabled.

Failures count only on the first `running` → `failed` transition, regardless of
error category. Success resets the instance counter and the task's rule counter;
interruption, cancellation and preflight failure neither increment nor reset
counts. By default three consecutive failures across all tasks pause the
instance. Each rule also pauses after three consecutive failures of its own,
even if other tasks succeeded in between. Automatically paused rules retain queued tasks but
skip claiming them, allowing other eligible work to continue. Ordinary manual
`pause` and `remove` retain their previous behavior: already queued work remains
eligible. An automatically paused rule with queued work cannot be removed until
that work is cancelled or the rule is explicitly resumed.

Review diagnostics and possible partial work, fix the cause, run `check`, and
review or cancel queued tasks before explicitly resuming:

```sh
vardnox cancel TASK_ID              # only if that queued task should not run
vardnox policy resume               # instance failures / corrected clock gate
vardnox schedule resume RULE_ID     # that rule's counter and automatic pause
```

Instance and rule recovery are separate. Neither command retries old failed or
interrupted jobs, refunds calls, nor bypasses the daily limit. Existing queued
work can run after its gates are cleared. If systemd has hit its startup limit,
its separate `reset-failed`/`start` procedure is still required.

A call is charged transactionally **before entering `Harness.run`**, after
context preparation. Context/preflight failures cost no attempts. Once charged,
a failure, timeout, interrupted call, failed child launch or crash before the
actual launch never refunds the attempt. This conservative limit can allow
fewer actual executions; it does not bound tokens, provider requests or money.
Manual and scheduled work share the same ledger. UTC midnight opens a new day
without releasing failure pauses; a call finishing after midnight belongs to
its reservation day. A clock rollback before the last charged UTC day latches
a separate gate: correct the clock, review the ledger, then use `policy resume`.

Paused or budget-exhausted workers keep the queue and wait locally without
Harness preflight or repeated failure exits. `work --execute --once` returns
normally with **Blocked, not executed** when gated; that message is not task
success. State and safe events survive restarts. Existing SQLite databases are
upgraded without replaying tasks or inventing historical calls; the migration
day therefore has incomplete historical budget evidence. Accounting covers
only this home, not direct Harness usage or another home/machine.

## Run a real task

Review **all** queued tasks and the context first. Use a trusted, configured
[Codex CLI](https://developers.openai.com/codex/noninteractive/).
The worker sends personal context to the configured harness and can consume
model quota. Review native tools, hooks and credentials before enabling it.
Set `execution_enabled = true` **above** `[harness]` in your home's `config.toml`, then run:

```sh
python3 -m vardnox work --execute --once
```

This processes **at most one due task**. Omit `--once` for a serial foreground
worker. A failed preflight leaves queued tasks untouched. Restart the worker
after changing the harness or updating its executable. On Linux, a systemd user
service can keep the worker running. The included
tests substitute a local executable for Codex. One earlier scaffold revision
completed a live GPT-6 Luna / low task with the reply VARDNOX_OK in 15.25 seconds.
Changes to diagnostics, the wait helper and preflight cleanup since that run
have offline coverage. The current revision has not repeated the live test.

[Project handoff / 工作交接](docs/handoff.zh-CN.md) · [Architecture / 架构](docs/architecture.zh-CN.md) · [Failure policy / 失败策略](docs/failure-policy.zh-CN.md)

## License

[MITNC-1.0 (MIT + No Claude)](LICENSE).
