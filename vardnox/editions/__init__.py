"""Resolve only the configured adapter. Never import modules by user input."""

import os
import shutil

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.supervisor import Harness


def load_harness(config: dict) -> "Harness":
    # Pre-configuration homes had no [harness] table and always used Codex.
    spec = config.get("harness", {"name": "codex"})
    if not isinstance(spec, dict) or spec.keys() - {"name", "executable"}:
        raise ValueError("Expected [harness] with name and optional executable")
    if spec.get("name") != "codex":
        raise ValueError("Unsupported or missing harness.name (supported: codex)")

    command = spec.get("executable", "codex")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("harness.executable must be a nonempty string")
    if "/" in command and not os.path.isabs(command):
        raise ValueError("Use an absolute path or a command on PATH for harness.executable")
    path = shutil.which(command)
    if not path or not os.path.isfile(path):
        raise ValueError(f"Harness executable missing or not executable: {command}")

    from .codex import Codex
    from ..core.browser import Browser, load_browser_config
    from ..core.isolation import load_isolation_config

    return Codex(os.path.abspath(path), Browser(load_browser_config(config)),
                 load_isolation_config(config))
