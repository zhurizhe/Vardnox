"""Private per-call files, reclaimed only while holding the instance worker lock."""

import json
import os
import re
import shutil
import signal
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

_ROOT = "codex-runs"
_MARKER = ".vardnox-owner.json"
_RUN = re.compile(r"run-[0-9a-f]{32}")
_SHORT_LINK = re.compile(r"vnxr-[A-Za-z0-9_]+")
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _short_link_dirs() -> set[str]:
    base = tempfile.gettempdir()
    return {"/tmp", base, os.path.realpath(base)}


def _remove_short_link(directory: int, name: str) -> None:
    """Remove a reader socket symlink in the temp directory, if this run made it."""
    try:
        fd = os.open("reader-link.txt", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
    except OSError:
        return
    try:
        with os.fdopen(fd, encoding="utf-8") as record:
            info = os.fstat(record.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 512:
                return
            link = record.read(512).strip()
    except (OSError, UnicodeError):
        return
    if os.path.dirname(link) not in _short_link_dirs() or not _SHORT_LINK.fullmatch(os.path.basename(link)):
        return
    try:
        if not stat.S_ISLNK(os.lstat(link).st_mode):
            return
        target = os.readlink(link)
        if not os.path.isabs(target) or not target.endswith(f"/runtime/codex-runs/{name}"):
            return
        os.unlink(link)
    except OSError:
        return


def _identity(info):
    return [info.st_dev, info.st_ino]


def _proc_start_time(pid: int):
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(stat_text.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _reap_reader(directory: int) -> None:
    """Kill the MCP group registered by an orphaned worker and remove its output.

    Only resources whose registration file is inside this managed task
    directory, whose leader identity still matches, and whose output directory
    is our own temporary directory are touched. Anything else is preserved.
    """
    try:
        fd = os.open("reader-process.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
    except OSError:
        return
    try:
        with os.fdopen(fd, encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return
            try:
                record = json.load(source)
            except (ValueError, UnicodeError):
                return
    except OSError:
        return
    if not isinstance(record, dict):
        return
    pid = record.get("pid")
    pgid = record.get("pgid")
    start_time = record.get("start_time")
    output_dir = record.get("output_dir")
    if (type(pid) is not int or type(pgid) is not int or pid <= 1 or pid != pgid):
        return
    # Verify the registered process is still the same one before signalling.
    verified = False
    if _proc_start_time(pid) is not None and start_time is not None:
        if _proc_start_time(pid) == start_time:
            verified = True
        else:
            pid = None
    else:
        # Without a verifiable identity, do not signal anything.
        pid = None
    if pid is not None and _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + 5.0
        while _group_alive(pgid) and time.monotonic() < deadline:
            time.sleep(0.05)
    # Output is removed only for a registration whose leader identity matched:
    # an unverified record may belong to another process or user.
    if verified and isinstance(output_dir, str) and output_dir:
        try:
            path = Path(output_dir)
            parent = os.path.realpath(path.parent)
            expected = os.path.realpath(tempfile.gettempdir())
            info = os.lstat(path)
            managed = ("vardnox-reader-", "vardnox-web-")
            if (parent == expected and path.name.startswith(managed)
                    and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o1733):
                for entry in os.scandir(path):
                    if entry.is_symlink() or entry.is_file(follow_symlinks=False):
                        os.unlink(entry.path)
                    elif entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                os.rmdir(path)
        except OSError:
            pass


def _open_root(home: Path) -> int:
    # Refuse runtime/root symlinks instead of following them during reclamation.
    with _runtime(home) as runtime:
        try:
            os.mkdir(_ROOT, mode=0o700, dir_fd=runtime)
        except FileExistsError:
            pass
        root = os.open(_ROOT, _FLAGS, dir_fd=runtime)
    info = os.fstat(root)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(root)
        raise RuntimeError("Task file directory must be owned by this user with mode 0700")
    return root


@contextmanager
def _runtime(home):
    fd = os.open(home / "runtime", _FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _remove(root: int, name: str, lock_fd: int, *, reap_reader: bool = False) -> None:
    if not _RUN.fullmatch(name):
        return
    try:
        directory = os.open(name, _FLAGS, dir_fd=root)
    except OSError:
        return
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return
        try:
            marker = os.open(_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except OSError:
            return
        with os.fdopen(marker, encoding="utf-8") as source:
            marker_info = os.fstat(source.fileno())
            if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_size > 1024:
                return
            try:
                owner = json.load(source)
            except (ValueError, UnicodeError):
                return
        if not isinstance(owner, dict):
            return
        profile = owner.pop("profile", None)
        if owner != {"lock": _identity(os.fstat(lock_fd)), "directory": _identity(info)}:
            return
        # Recheck the entry before removing only the files owned by this run.
        if _identity(os.stat(name, dir_fd=root, follow_symlinks=False)) != _identity(info):
            return
        if reap_reader:
            _reap_reader(directory)
        # A private Codex home contains caches with CLI-defined names. Never
        # recurse into a replacement, an unregistered directory or a symlink.
        # Python 3.13 removed the ``shutil.rmtree.avoids_symlink_attacks``
        # platform flag; on POSIX rmtree uses fd-based traversal unconditionally.
        if profile is not None and getattr(shutil.rmtree, "avoids_symlink_attacks", os.name == "posix"):
            try:
                entry = os.stat("profile", dir_fd=directory, follow_symlinks=False)
                if (stat.S_ISDIR(entry.st_mode) and _identity(entry) == profile
                        and entry.st_uid == os.getuid() and stat.S_IMODE(entry.st_mode) == 0o700):
                    shutil.rmtree("profile", dir_fd=directory)
            except FileNotFoundError:
                pass
        # Only remove managed files. unlink never follows a symlink,
        # and the marker remains until all sensitive files have been removed.
        _remove_short_link(directory, name)
        for filename in ("reply.txt", "browser-env.json", "reader.sock", "reader-link.txt",
                         "reader-process.json"):
            try:
                os.unlink(filename, dir_fd=directory)
            except FileNotFoundError:
                pass
        if os.listdir(directory) != [_MARKER]:
            return  # Preserve any unexpected files instead of deleting user data.
        os.unlink(_MARKER, dir_fd=directory)
        os.rmdir(name, dir_fd=root)
    finally:
        os.close(directory)


def recover_task_files(home: Path, lock_fd: int) -> None:
    """Caller must already own worker.lock; old foreground calls then cannot be live."""
    root = _open_root(home)
    try:
        for name in os.listdir(root):
            _remove(root, name, lock_fd, reap_reader=True)
    finally:
        os.close(root)


def remove_task_files(home: Path, name: str, lock_fd: int, *, reap_reader: bool = False) -> None:
    root = _open_root(home)
    try:
        _remove(root, name, lock_fd, reap_reader=reap_reader)
    finally:
        os.close(root)


@contextmanager
def task_directory(home: Path, lock_fd: int, *, isolated: bool = False):
    root = _open_root(home)
    name = "run-" + uuid.uuid4().hex
    try:
        os.mkdir(name, mode=0o700, dir_fd=root)
        info = os.stat(name, dir_fd=root, follow_symlinks=False)
        directory = os.open(name, _FLAGS, dir_fd=root)
        try:
            marker = os.open(_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600, dir_fd=directory)
            with os.fdopen(marker, "w", encoding="utf-8") as target:
                owner = {"lock": _identity(os.fstat(lock_fd)), "directory": _identity(info)}
                if isolated:
                    os.mkdir("profile", mode=0o700, dir_fd=directory)
                    owner["profile"] = _identity(os.stat("profile", dir_fd=directory, follow_symlinks=False))
                json.dump(owner, target)
        finally:
            os.close(directory)
        yield home / "runtime" / _ROOT / name
    finally:
        try:
            _remove(root, name, lock_fd)
        finally:
            os.close(root)
