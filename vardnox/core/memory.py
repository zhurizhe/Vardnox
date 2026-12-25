"""Only the owner-curated memory file is included in a request."""

from pathlib import Path


def recall(home: Path) -> str:
    return (home / "memory/MEMORY.md").read_text(encoding="utf-8").strip()
