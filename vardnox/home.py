"""Portable user data. Native harness settings and credentials stay outside."""

from pathlib import Path


def initialize(home: Path) -> None:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("constitution/domains", "identity", "memory", "goals", "tasks",
                 "workspaces", "skills", "runtime"):
        (home / name).mkdir(parents=True, exist_ok=True)

    defaults = {
        "config.toml": (
            'execution_enabled = false\ntimeout_seconds = 120\n\n'
            '[harness]\nname = "codex"\nexecutable = "codex"\n'
        ),
        "constitution/CONSTITUTION.md": "Work only on the requested task. Report uncertainty.\n",
        "identity/IDENTITY.md": "You are my personal assistant.\n",
        "identity/USER.md": "",
        "goals/GOALS.md": "",
        "memory/MEMORY.md": "",
    }
    for name, content in defaults.items():
        try:
            with (home / name).open("x", encoding="utf-8") as file:
                file.write(content)
        except FileExistsError:
            pass  # Re-initializing must preserve user edits.
