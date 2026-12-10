"""The run lock: one run per account at a time (design sections 4 and 4.4).

A run holds its account's lock from start to exit. The lock is an
operating-system file lock, so it is released when the process ends, even
after a crash or a kill. The lock file carries the holder's process id, which
the kill switch needs to end a run.

The lock belongs to the open file, not to the process. A child made by
forking shares it and keeps it held after the parent ends, so a run must not
leave forked children behind.
"""

import fcntl
import os
import re
import time
from typing import Self
lazy from pathlib import Path
lazy from types import TracebackType

_ACCOUNT = re.compile(r'[A-Za-z0-9]{1,32}')
_POLL_SECONDS = 0.05


class RunLockHeldError(RuntimeError):
    """Another process holds the account's run lock."""

    def __init__(self, path: Path, pid: int | None) -> None:
        """Remember the lock file and the holder's process id, if it could be read."""
        self.path = path
        self.pid = pid
        holder = 'another process' if pid is None else f'process {pid}'
        super().__init__(f'{holder} holds the run lock {path}')


def lock_path(directory: Path, account: str) -> Path:
    """Return the account's lock file in `directory`.

    The account id becomes part of a file name, so anything but letters and
    digits is refused.
    """
    if type(account) is not str or not _ACCOUNT.fullmatch(account):
        message = f'account must be 1 to 32 letters and digits, got {account!r}'
        raise ValueError(message)
    return directory / f'{account}.lock'


def _read_pid(descriptor: int) -> int | None:
    """Return the process id written in a lock file, or None if it holds none yet."""
    text = os.pread(descriptor, 32, 0).decode('ascii', errors='replace').strip()
    return int(text) if text.isascii() and text.isdigit() else None


class RunLock:
    """A held run lock. Leave the `with` block or call `release` to give it up."""

    def __init__(self, path: Path, descriptor: int) -> None:
        """Wrap a descriptor that `acquire` has locked."""
        self.path = path
        self._descriptor: int | None = descriptor

    @classmethod
    def acquire(cls, path: Path, *, wait_seconds: float = 0) -> Self:
        """Take the lock at `path` and write this process's id into the file.

        If another process holds it, try again until `wait_seconds` have
        passed, then raise `RunLockHeldError` with the holder's process id. A
        run does not wait; the kill-switch tool and the clearing command do.
        The file is created if missing and is never deleted, because deleting
        it would let two processes lock two different files of one name.
        """
        if wait_seconds < 0:
            message = f'wait_seconds must not be negative, got {wait_seconds}'
            raise ValueError(message)
        deadline = time.monotonic() + wait_seconds
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RunLockHeldError(path, _read_pid(descriptor)) from None
                    time.sleep(_POLL_SECONDS)
            os.ftruncate(descriptor, 0)
            os.pwrite(descriptor, f'{os.getpid()}\n'.encode('ascii'), 0)
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        return cls(path, descriptor)

    def release(self) -> None:
        """Give the lock up. Releasing twice is harmless."""
        if self._descriptor is not None:
            descriptor, self._descriptor = self._descriptor, None
            os.close(descriptor)

    def __enter__(self) -> Self:
        """Enter a block that releases the lock when it ends."""
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Release the lock."""
        self.release()


def holder(path: Path) -> int | None:
    """Return the process id of the lock's holder, or None if nobody holds it.

    The file is only probed, never written. The check and a later action are
    not one step: the holder may end right after, so the kill switch checks
    again before each signal. During the probe, which takes microseconds, a
    run that starts at that instant finds the lock held and stops.
    A holder that has not written its id yet raises `RunLockHeldError` with
    no process id.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pid = _read_pid(descriptor)
            if pid is None:
                raise RunLockHeldError(path, None) from None
            return pid
        return None
    finally:
        os.close(descriptor)
