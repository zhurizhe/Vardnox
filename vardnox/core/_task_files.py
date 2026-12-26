"""Private per-call files, reclaimed only while holding the instance worker lock."""

import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

_ROOT = "codex-runs"
_MARKER = ".vardnox-owner.json"
_RUN = re.compile(r"run-[0-9a-f]{32}")
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _identity(info):
    return [info.st_dev, info.st_ino]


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


def _remove(root: int, name: str, lock_fd: int) -> None:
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
        if owner != {"lock": _identity(os.fstat(lock_fd)), "directory": _identity(info)}:
            return
        # Recheck the entry before removing only the files owned by this run.
        if _identity(os.stat(name, dir_fd=root, follow_symlinks=False)) != _identity(info):
            return
        # Only remove the two managed files. unlink never follows a symlink,
        # and the marker remains until all sensitive files have been removed.
        for filename in ("reply.txt", "browser-env.json"):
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
            _remove(root, name, lock_fd)
    finally:
        os.close(root)


def remove_task_files(home: Path, name: str, lock_fd: int) -> None:
    root = _open_root(home)
    try:
        _remove(root, name, lock_fd)
    finally:
        os.close(root)


@contextmanager
def task_directory(home: Path, lock_fd: int):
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
                json.dump({"lock": _identity(os.fstat(lock_fd)),
                           "directory": _identity(info)}, target)
        finally:
            os.close(directory)
        yield home / "runtime" / _ROOT / name
    finally:
        try:
            _remove(root, name, lock_fd)
        finally:
            os.close(root)
