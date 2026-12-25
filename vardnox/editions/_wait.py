"""Keep the inherited worker lock until the foreground harness exits.

Launched by absolute script path so an uninstalled checkout works from any cwd.
The harness gets normal stdio but cannot close this process's lock descriptor.
"""

import os
import signal
import subprocess
import sys


def main() -> int:
    lock_fd = int(sys.argv[1])
    os.fstat(lock_fd)  # Fail before launch if the inherited descriptor is missing.
    # Keep lock_fd open here. The native CLI need not understand or inherit it.
    try:
        with subprocess.Popen(sys.argv[2:]) as harness:
            code = harness.wait()
    except OSError:
        print("ERROR: unable to start configured harness", file=sys.stderr)
        return 127
    if code < 0:
        if -code not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(main())
