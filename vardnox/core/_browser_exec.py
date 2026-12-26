"""Start the browser MCP with its own environment, preserving stdio and PID."""

import json
import os
import sys


def main() -> None:
    snapshot, command, *args = sys.argv[1:]
    with open(snapshot, encoding="utf-8") as source:
        env = json.load(source)
    os.execve(command, [command, *args], {**os.environ, **env})


if __name__ == "__main__":
    main()
