"""Keep the inherited worker lock until the foreground harness exits.

Launched by absolute script path so an uninstalled checkout works from any cwd.
The harness gets normal stdio but cannot close this process's lock descriptor.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

# This file is also launched directly from an uninstalled checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from _task_files import remove_task_files


def main() -> int:
    lock_fd = int(sys.argv[1])
    os.fstat(lock_fd)  # Fail before launch if the inherited descriptor is missing.
    watch_fd = int(sys.argv[2])
    home, task_name = Path(sys.argv[3]), sys.argv[4]
    os.set_blocking(watch_fd, False)
    # Keep lock_fd open here. The native CLI need not understand or inherit it.
    try:
        with subprocess.Popen(sys.argv[5:]) as harness:
            code = harness.wait()
    except OSError:
        print("ERROR: unable to start configured harness", file=sys.stderr)
        code = 127
    finally:
        try:
            orphaned = os.read(watch_fd, 1) == b""
        except BlockingIOError:
            orphaned = False
        os.close(watch_fd)
        if orphaned:
            remove_task_files(home, task_name, lock_fd, reap_reader=True)
    if code < 0:
        if -code not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(main())
