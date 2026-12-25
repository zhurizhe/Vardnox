# Vardnox

A lightweight, always-on personal AI system.

**Early scaffold.** One instance runs one configured harness. Vardnox owns
the queue, personal context and run history. Codex owns model selection,
credentials and tools. No model calls are enabled by default.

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
no build or runtime dependencies, so `pip install .` also works offline in a
clean virtual environment. `pipx install .` is an alternative when pipx is
already available.

## Try it offline

You can also run directly from this checkout on macOS or Linux with Python
3.11+ and SQLite 3.35+. The runtime uses only the standard library.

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
existing files, including `config.toml`. Preview prints personal context to
your terminal. Enqueue stores a task locally. `status` lists active tasks and
the latest 30 entries. Use `status ID` to inspect a task or result, or
`cancel ID` to cancel a queued task.

For a failed task, run `python3 -m vardnox status ID`. The `error` field
describes the failure, `error_code` gives its category and `hint` suggests
what to check. Older entries may have no category or hint. Inspect any
partial work before resubmitting. Vardnox never retries automatically.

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
after changing the harness or updating its executable. No service is installed. The included
tests substitute a local executable for Codex. One earlier scaffold revision
completed a live GPT-6 Luna / low task with the reply VARDNOX_OK in 15.25 seconds.
Changes to diagnostics, the wait helper and preflight cleanup since that run
have offline coverage. The current revision has not repeated the live test.

[Project handoff / 工作交接](docs/handoff.zh-CN.md) · [Architecture / 架构](docs/architecture.zh-CN.md)

## License

[MITNC-1.0 (MIT + No Claude)](LICENSE).
