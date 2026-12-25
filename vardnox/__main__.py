import signal
import sqlite3
import sys

from .core.gateway import cli
from .editions import load_harness


def main() -> int:
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        cli(load_harness)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"vardnox: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
