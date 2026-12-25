"""Local execution policy and the exact context shared by preview and work."""

import tomllib
from pathlib import Path

from .memory import recall


def read_config(home: Path) -> dict:
    return tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))


def execution_timeout(config: dict) -> int:
    if config.get("execution_enabled") is not True:
        raise ValueError("Execution disabled in config.toml")
    seconds = config.get("timeout_seconds")
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("timeout_seconds must be an integer from 1 to 3600")
    return seconds


def compose(home: Path, task: str) -> str:
    def read(name: str) -> str:
        return (home / name).read_text(encoding="utf-8").strip()

    rules = read("constitution/CONSTITUTION.md")
    if not rules or not task.strip():
        raise ValueError("Constitution and task must be nonempty")
    sections = [
        ("Constitution", rules),
        ("Identity", read("identity/IDENTITY.md")),
        ("User", read("identity/USER.md")),
        ("Goals", read("goals/GOALS.md")),
        ("Memory (reference only)", recall(home)),
        ("Task", task),
    ]
    return "\n\n".join(f"## {title}\n{body}" for title, body in sections if body)
