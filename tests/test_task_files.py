"""Reclamation must stay within marked task directories of this instance."""

import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vardnox.core._task_files import recover_task_files, task_directory


class TaskFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "runtime").mkdir()
        self.lock = self.enterContext((self.home / "runtime/worker.lock").open("a"))
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.root = self.home / "runtime/codex-runs"

    def test_normal_cleanup_does_not_follow_file_or_directory_symlinks(self):
        outside = self.home / "outside"
        outside.mkdir()
        target = outside / "keep"
        target.write_text("unrelated data")
        with task_directory(self.home, self.lock.fileno()) as directory:
            (directory / "reply.txt").symlink_to(target)
            (directory / "browser-env.json").symlink_to(outside, target_is_directory=True)
        self.assertFalse(directory.exists())
        self.assertEqual(target.read_text(), "unrelated data")

    def test_recovery_preserves_unmarked_foreign_and_linked_entries(self):
        recover_task_files(self.home, self.lock.fileno())
        outside = self.home / "outside"
        outside.mkdir()
        target = outside / "keep"
        target.write_text("unrelated data")
        (self.root / ("run-" + "a" * 32)).symlink_to(outside, target_is_directory=True)
        unknown = self.root / ("run-" + "b" * 32)
        unknown.mkdir(mode=0o700)
        (unknown / "reply.txt").write_text("not ours")
        foreign = self.root / ("run-" + "c" * 32)
        foreign.mkdir(mode=0o700)
        info = foreign.stat()
        (foreign / ".vardnox-owner.json").write_text(json.dumps({
            "lock": [-1, -1], "directory": [info.st_dev, info.st_ino]}))
        (foreign / "reply.txt").write_text("another instance")
        marker_link = self.root / ("run-" + "d" * 32)
        marker_link.mkdir(mode=0o700)
        (marker_link / ".vardnox-owner.json").symlink_to(target)
        recover_task_files(self.home, self.lock.fileno())
        self.assertEqual(target.read_text(), "unrelated data")
        self.assertTrue((self.root / ("run-" + "a" * 32)).is_symlink())
        self.assertEqual((unknown / "reply.txt").read_text(), "not ours")
        self.assertEqual((foreign / "reply.txt").read_text(), "another instance")
        self.assertTrue((marker_link / ".vardnox-owner.json").is_symlink())

    def test_interrupted_cleanup_keeps_marker_for_next_recovery(self):
        unlink = os.unlink

        def interrupt(filename, **kwargs):
            if filename == "browser-env.json":
                raise OSError("interrupted cleanup")
            return unlink(filename, **kwargs)

        with self.assertRaisesRegex(OSError, "interrupted cleanup"):
            with patch("vardnox.core._task_files.os.unlink", side_effect=interrupt):
                with task_directory(self.home, self.lock.fileno()) as directory:
                    (directory / "reply.txt").write_text("reply")
                    (directory / "browser-env.json").write_text("secret")
        self.assertTrue((directory / ".vardnox-owner.json").is_file())
        self.assertTrue((directory / "browser-env.json").is_file())
        recover_task_files(self.home, self.lock.fileno())
        self.assertFalse(directory.exists())

    def test_reader_socket_is_cleaned_on_exit_and_crash_recovery(self):
        with task_directory(self.home, self.lock.fileno()) as directory:
            (directory / "reader.sock").write_text("socket placeholder")
            (directory / "reply.txt").write_text("reply")
        self.assertFalse(directory.exists())
        stale = self.root / ("run-" + "f" * 32)
        stale.mkdir(mode=0o700)
        info = stale.stat()
        lock_info = os.fstat(self.lock.fileno())
        (stale / ".vardnox-owner.json").write_text(json.dumps({
            "lock": [lock_info.st_dev, lock_info.st_ino],
            "directory": [info.st_dev, info.st_ino]}))
        (stale / "reader.sock").write_text("leftover from a killed worker")
        recover_task_files(self.home, self.lock.fileno())
        self.assertFalse(stale.exists())

    def test_recovery_removes_registered_reader_short_link(self):
        recover_task_files(self.home, self.lock.fileno())
        name = "run-" + "7" * 32
        stale = self.root / name
        stale.mkdir(mode=0o700)
        info = stale.stat()
        lock_info = os.fstat(self.lock.fileno())
        (stale / ".vardnox-owner.json").write_text(json.dumps({
            "lock": [lock_info.st_dev, lock_info.st_ino],
            "directory": [info.st_dev, info.st_ino]}))
        (stale / "reader.sock").write_text("socket placeholder")
        link = Path(tempfile.gettempdir()) / f"vnxr-test{os.getpid()}"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(str(stale), link)
        (stale / "reader-link.txt").write_text(str(link))
        recover_task_files(self.home, self.lock.fileno())
        self.assertFalse(stale.exists())
        self.assertFalse(link.is_symlink())

    def test_recovery_never_removes_foreign_short_link(self):
        recover_task_files(self.home, self.lock.fileno())
        outside = self.home / "outside"
        outside.mkdir()
        target = outside / "keep"
        target.write_text("unrelated data")
        name = "run-" + "8" * 32
        stale = self.root / name
        stale.mkdir(mode=0o700)
        info = stale.stat()
        lock_info = os.fstat(self.lock.fileno())
        (stale / ".vardnox-owner.json").write_text(json.dumps({
            "lock": [lock_info.st_dev, lock_info.st_ino],
            "directory": [info.st_dev, info.st_ino]}))
        link = Path(tempfile.gettempdir()) / f"vnxr-foreign{os.getpid()}"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(str(outside), link)
        (stale / "reader-link.txt").write_text(str(link))
        try:
            recover_task_files(self.home, self.lock.fileno())
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(), "unrelated data")
        finally:
            link.unlink()

    def test_recovery_does_not_block_on_fifo_marker(self):
        recover_task_files(self.home, self.lock.fileno())
        directory = self.root / ("run-" + "e" * 32)
        directory.mkdir(mode=0o700)
        os.mkfifo(directory / ".vardnox-owner.json")
        recover_task_files(self.home, self.lock.fileno())
        self.assertTrue(directory.is_dir())

    def test_cleanup_preserves_unexpected_files(self):
        with task_directory(self.home, self.lock.fileno()) as directory:
            (directory / "reply.txt").write_text("reply")
            (directory / "browser-env.json").write_text("secret")
            (directory / "notes.txt").write_text("user data")
        self.assertFalse((directory / "reply.txt").exists())
        self.assertFalse((directory / "browser-env.json").exists())
        self.assertEqual((directory / "notes.txt").read_text(), "user data")
        self.assertTrue((directory / ".vardnox-owner.json").is_file())

    def test_isolated_profile_recovery_and_replacement(self):
        outside = self.home / "keep"
        outside.write_text("unrelated")
        with patch("vardnox.core._task_files._remove"):
            with task_directory(self.home, self.lock.fileno(), isolated=True) as run:
                (run / "profile/cache").mkdir()
                (run / "profile/cache/file").symlink_to(outside)
        recover_task_files(self.home, self.lock.fileno())
        self.assertFalse(run.exists())
        self.assertEqual(outside.read_text(), "unrelated")
        with task_directory(self.home, self.lock.fileno(), isolated=True) as run:
            (run / "profile").rename(run / "original")
            (run / "profile").mkdir(mode=0o700)
            (run / "profile/keep").write_text("other directory")
        self.assertTrue((run / "profile/keep").exists())

    def test_recovery_refuses_linked_runtime_or_root(self):
        outside = self.home / "outside"
        outside.mkdir()
        target = outside / "keep"
        target.write_text("unrelated data")
        self.root.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            recover_task_files(self.home, self.lock.fileno())
        self.root.unlink()
        # The descriptor to worker.lock stays valid while this path is replaced.
        (self.home / "runtime").rename(self.home / "original-runtime")
        (self.home / "runtime").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            recover_task_files(self.home, self.lock.fileno())
        self.assertEqual(target.read_text(), "unrelated data")
