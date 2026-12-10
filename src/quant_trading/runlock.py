"""The run lock: one run per account at a time (design sections 4 and 4.4).

A run holds its account's lock from start to exit. The lock is a POSIX
record lock on a file. The operating system releases it when the process
ends, even after a crash or a kill, and a child process does not inherit it.
The kernel also says who holds it, so the holder's process id never comes
from what some process once wrote into the file, and asking takes no lock.
The id is written into the file as well, for a person to read.

One property of these locks needs care: a process loses its lock when it
closes any descriptor of the lock file. This module therefore remembers the
locks its process holds and never opens such a file a second time, and it
makes Python refuse any other attempt in the process to open one, with
`RunLockReopenedError`. Code that opens files without Python, such as a
compiled extension, is not stopped. A BSD `flock`
does not have this weakness, but a forked child keeps it alive, it cannot
name its holder, and on macOS the two kinds exclude each other, so they
cannot be combined.
"""

import fcntl
import math
import os
import re
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Self, cast
lazy from types import TracebackType

MAX_WAIT_SECONDS = 600.0
_ACCOUNT = re.compile(r'[A-Za-z0-9]{1,32}')
_POLL_SECONDS = 0.05
# `struct flock` differs between systems; these are the 64-bit layouts.
_FLOCK_LAYOUTS = {'darwin': 'qqihh', 'linux': 'hhqqi4x'}
_SYSTEM: str = sys.platform
_held: dict[tuple[int, int], int] = {}
_held_guard = threading.Lock()


class RunLockHeldError(RuntimeError):
    """Another holder has the account's run lock."""

    def __init__(self, path: Path, pid: int) -> None:
        """Remember the lock file and the holder's process id."""
        self.path = path
        self.pid = pid
        super().__init__(f'process {pid} holds the run lock {path}')


class RunLockReopenedError(RuntimeError):
    """The holder tried to open its own lock file, which would give the lock up."""


def _refuse_to_reopen(event: str, arguments: tuple[object, ...]) -> None:
    """Stop this process from opening a lock file it holds."""
    if event != 'open' or not _held or not arguments:
        return
    target = arguments[0]
    if isinstance(target, (str, bytes)):
        name = os.fsdecode(target)
    elif isinstance(target, os.PathLike):
        name = os.fsdecode(os.fspath(cast('os.PathLike[str]', target)))
    else:
        return
    if _identity(Path(name), follow_symlinks=True) in _held:
        message = f'{name} is a run lock this process holds; opening it would release the lock'
        raise RunLockReopenedError(message)


sys.addaudithook(_refuse_to_reopen)


def lock_path(directory: Path, account: str) -> Path:
    """Return the account's lock file in `directory`.

    The account id becomes part of a file name, so anything but 1 to 32
    letters and digits is refused.
    """
    if type(account) is not str or not _ACCOUNT.fullmatch(account):
        message = f'account must be 1 to 32 letters and digits, got {account!r}'
        raise ValueError(message)
    return directory / f'{account}.lock'


def _flock(kind: int, pid: int = 0) -> bytes:
    """Pack a whole-file `struct flock` for this system."""
    layout = _FLOCK_LAYOUTS.get(_SYSTEM)
    if layout is None:
        message = f'the run lock is not implemented for {_SYSTEM}'
        raise NotImplementedError(message)
    if _SYSTEM == 'darwin':
        return struct.pack(layout, 0, 0, pid, kind, os.SEEK_SET)
    return struct.pack(layout, kind, os.SEEK_SET, 0, 0, pid)


def _blocking_pid(descriptor: int) -> int | None:
    """Ask the kernel which other process holds a lock on the file, if any."""
    answer = fcntl.fcntl(descriptor, fcntl.F_GETLK, _flock(fcntl.F_WRLCK))
    fields = struct.unpack(_FLOCK_LAYOUTS[_SYSTEM], answer)
    kind, pid = (
        (fields[3], fields[2]) if _SYSTEM == 'darwin' else (fields[0], fields[4])
    )
    return None if kind == fcntl.F_UNLCK else int(pid)


def _identity(path: Path, *, follow_symlinks: bool = False) -> tuple[int, int] | None:
    """Return the device and inode of the file at `path`, or None if it cannot be read."""
    try:
        status = path.stat(follow_symlinks=follow_symlinks)
    except OSError:
        return None
    return status.st_dev, status.st_ino


def _require_wait(wait_seconds: object) -> float:
    """Refuse a wait that is not a number from 0 to `MAX_WAIT_SECONDS`."""
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)):
        message = f'wait_seconds must be a number, got {wait_seconds!r}'
        raise TypeError(message)
    if math.isnan(wait_seconds) or not 0 <= wait_seconds <= MAX_WAIT_SECONDS:
        message = (
            f'wait_seconds must be from 0 to {MAX_WAIT_SECONDS}, got {wait_seconds}'
        )
        raise ValueError(message)
    return float(wait_seconds)


def _lock(path: Path, descriptor: int, deadline: float) -> None:
    """Take the record lock and mark the file, retrying until the deadline."""
    while True:
        try:
            fcntl.fcntl(descriptor, fcntl.F_SETLK, _flock(fcntl.F_WRLCK))
            break
        except BlockingIOError, PermissionError:
            # The holder may have gone between the two calls; then try again at once.
            pid = _blocking_pid(descriptor)
            if pid is not None:
                if time.monotonic() >= deadline:
                    raise RunLockHeldError(path, pid) from None
                time.sleep(_POLL_SECONDS)
    status = os.fstat(descriptor)
    if _identity(path) != (status.st_dev, status.st_ino):
        message = f'the lock file {path} was replaced while it was being locked'
        raise OSError(message)
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, f'{os.getpid()}\n'.encode('ascii'), 0)


class RunLock:
    """A held run lock. Leave the `with` block or call `release` to give it up."""

    def __init__(self, path: Path, descriptor: int, identity: tuple[int, int]) -> None:
        """Wrap a descriptor that `acquire` has locked."""
        self.path = path
        self._descriptor: int | None = descriptor
        self._identity = identity

    @classmethod
    def acquire(cls, path: Path, *, wait_seconds: float = 0) -> Self:
        """Take the lock at `path`.

        If another process holds it, try again until `wait_seconds` have
        passed, then raise `RunLockHeldError` with the holder's process id. A
        run does not wait; the kill-switch tool and the clearing command do.
        A lock this process already holds is refused at once.

        The file is created if missing and is never deleted, because deleting
        it would let two processes lock two different files of one name. A
        file that was replaced while this call was opening it is refused.
        """
        path = Path(path)
        deadline = time.monotonic() + _require_wait(wait_seconds)
        with _held_guard:
            if _identity(path) in _held:
                raise RunLockHeldError(path, os.getpid())
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                _lock(path, descriptor, deadline)
            except BaseException:
                os.close(descriptor)
                raise
            status = os.fstat(descriptor)
            identity = (status.st_dev, status.st_ino)
            _held[identity] = descriptor
        return cls(path, descriptor, identity)

    def release(self) -> None:
        """Give the lock up. Releasing twice is harmless."""
        with _held_guard:
            if self._descriptor is not None:
                descriptor, self._descriptor = self._descriptor, None
                _held.pop(self._identity, None)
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

    The kernel gives the answer, and asking takes no lock, so it never gets
    in a run's way. The check and a later action are still not one step: the
    holder may end right after, so the kill switch asks again before each
    signal.
    """
    path = Path(path)
    with _held_guard:
        if _identity(path) in _held:
            return os.getpid()
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            return _blocking_pid(descriptor)
        finally:
            os.close(descriptor)
