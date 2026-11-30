#!/usr/bin/python3
"""Open the deployment lock without following links, then exec the transaction.

This helper intentionally stays compatible with Python 3.9 because it runs
before the release virtual environment is trusted.  The lock descriptor is
kept as fd 9 so the maintenance controller can validate and reuse the same
open file description without self-deadlocking.
"""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import sys


class LockError(RuntimeError):
    pass


def _validate_parent(lock_path: str) -> None:
    parent = os.path.dirname(lock_path)
    try:
        info = os.lstat(parent)
    except OSError as exc:
        raise LockError("deployment lock parent cannot be inspected") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise LockError("deployment lock parent type is unsafe")
    if info.st_uid != os.geteuid():
        raise LockError("deployment lock parent owner is unsafe")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise LockError("deployment lock parent permissions are unsafe")


def _validate_descriptor(lock_path: str, descriptor: int) -> None:
    try:
        opened = os.fstat(descriptor)
        path_info = os.lstat(lock_path)
    except OSError as exc:
        raise LockError("deployment lock cannot be validated") from exc
    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
        raise LockError("deployment lock file type is unsafe")
    if opened.st_uid != os.geteuid():
        raise LockError("deployment lock owner is unsafe")
    if opened.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise LockError("deployment lock permissions are unsafe")
    if stat.S_ISLNK(path_info.st_mode):
        raise LockError("deployment lock path is unsafe")
    if (opened.st_dev, opened.st_ino) != (path_info.st_dev, path_info.st_ino):
        raise LockError("deployment lock changed while it was opened")


def _acquire(lock_path: str) -> int:
    _validate_parent(lock_path)
    flags = os.O_RDWR | os.O_CREAT | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        descriptor = os.open(lock_path, flags, 0o640)
    except OSError as exc:
        raise LockError("deployment lock cannot be opened safely") from exc
    try:
        _validate_descriptor(lock_path, descriptor)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise LockError("another deployment transaction is active") from exc
            raise LockError("deployment lock cannot be acquired") from exc
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _validate_inherited(lock_path: str, descriptor: int) -> None:
    _validate_parent(lock_path)
    _validate_descriptor(lock_path, descriptor)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            raise LockError("another deployment transaction is active") from exc
        raise LockError("inherited deployment lock cannot be acquired") from exc


def _fixed_lock_path(value: str) -> str:
    if not value.startswith("/") or ".." in value.split(os.sep):
        raise LockError("deployment lock path is unsafe")
    return value


def main() -> int:
    try:
        if len(sys.argv) >= 4 and sys.argv[1] == "validate":
            lock_path = _fixed_lock_path(sys.argv[2])
            descriptor = int(sys.argv[3])
            if descriptor != 9:
                raise LockError("inherited deployment lock descriptor is unsafe")
            _validate_inherited(lock_path, descriptor)
            return 0

        if len(sys.argv) >= 5 and sys.argv[1] == "run":
            lock_path = _fixed_lock_path(sys.argv[2])
            descriptor_number = int(sys.argv[3])
            command = sys.argv[4:]
            if descriptor_number != 9 or not os.path.isabs(command[0]):
                raise LockError("deployment lock execution request is unsafe")
            descriptor = _acquire(lock_path)
            if descriptor != descriptor_number:
                os.dup2(descriptor, descriptor_number, inheritable=True)
                os.close(descriptor)
            else:
                os.set_inheritable(descriptor_number, True)
            environment = os.environ.copy()
            environment["PORTAL_DEPLOY_LOCK_INHERITED"] = "9"
            os.execve(command[0], command, environment)
            raise AssertionError("os.execve returned unexpectedly")

        raise LockError("invalid secure deployment lock invocation")
    except (LockError, OSError, ValueError):
        print("secure deployment lock refused", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
