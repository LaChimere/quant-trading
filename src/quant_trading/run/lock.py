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
makes Python refuse to open one by its path, with `RunLockReopenedError`.
That stops the likely accidents, not every way: an open relative to a
directory descriptor, a duplicated descriptor that is closed, or a compiled
extension still gives the lock up without notice. `RunLock.confirm` asks the
kernel, through a second process, whether the lock is still held; a run calls
it before it sends orders. A BSD `flock`
does not have this weakness, but a forked child keeps it alive, it cannot
name its holder, and on macOS the two kinds exclude each other, so they
cannot be combined.
"""

import fcntl
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Self
lazy from types import TracebackType

MAX_WAIT_SECONDS = 600.0
_ACCOUNT = re.compile(r'[A-Za-z0-9]{1,32}')
_POLL_SECONDS = 0.05
# `struct flock` differs between systems; these are the 64-bit layouts.
_FLOCK_LAYOUTS = {'darwin': 'qqihh', 'linux': 'hhqqi4x'}
_SYSTEM: str = sys.platform
_held: dict[tuple[int, int], int] = {}
_pending: set[str] = set()
_guard = threading.RLock()
_ASK = (
    'import sys; from pathlib import Path; from quant_trading.run.lock import holder; '
    'print(holder(Path(sys.argv[1])))'
)
_CONFIRM_SECONDS = 30


class RunLockHeldError(RuntimeError):
    """Another holder has the account's run lock."""

    def __init__(self, path: Path, pid: int | None) -> None:
        """Remember the lock file and the holder's process id, if the kernel names it."""
        self.path = path
        self.pid = pid
        who = 'a holder the kernel does not name' if pid is None else f'process {pid}'
        super().__init__(f'{who} holds the run lock {path}')


class RunLockLostError(RuntimeError):
    """The process no longer holds a run lock it took."""


class RunLockReopenedError(RuntimeError):
    """The holder tried to open its own lock file, which would give the lock up."""


def _refuse_to_reopen(event: str, arguments: tuple[object, ...]) -> None:
    """Stop this process from opening a lock file it holds."""
    if event != 'open' or not _held or not arguments:
        return
    target = arguments[0]
    if not isinstance(target, (str, bytes)):
        return
    name = os.fsdecode(target)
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


def _blocker(descriptor: int) -> tuple[bool, int | None]:
    """Ask the kernel whether another process holds a lock on the file, and which.

    The id is None when the kernel names none that can be signalled: it
    reports -1 for a BSD `flock` on macOS, and 0 or 1 would mean a process
    group or the system's first process.
    """
    answer = fcntl.fcntl(descriptor, fcntl.F_GETLK, _flock(fcntl.F_WRLCK))
    fields = struct.unpack(_FLOCK_LAYOUTS[_SYSTEM], answer)
    kind, pid = (
        (fields[3], fields[2]) if _SYSTEM == 'darwin' else (fields[0], fields[4])
    )
    if kind == fcntl.F_UNLCK:
        return False, None
    return True, int(pid) if pid > 1 else None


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
    retried_at_once = False
    while True:
        try:
            fcntl.fcntl(descriptor, fcntl.F_SETLK, _flock(fcntl.F_WRLCK))
            break
        except BlockingIOError, PermissionError:
            held, pid = _blocker(descriptor)
            if not held and not retried_at_once:
                # The holder went away between the two calls.
                retried_at_once = True
                continue
            if time.monotonic() >= deadline:
                raise RunLockHeldError(path, pid) from None
            retried_at_once = False
            time.sleep(_POLL_SECONDS)
    status = os.fstat(descriptor)
    if _identity(path) != (status.st_dev, status.st_ino):
        message = f'the lock file {path} was replaced while it was being locked'
        raise OSError(message)
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, f'{os.getpid()}\n'.encode('ascii'), 0)


def _forget_in_child() -> None:
    """Make a forked child forget the parent's locks, which it does not hold."""
    _held.clear()
    _pending.clear()


os.register_at_fork(after_in_child=_forget_in_child)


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
        passed, then raise `RunLockHeldError` with the holder's process id,
        or with none if the kernel does not name the holder. A run does not
        wait; the kill-switch tool and the clearing command do. A lock this
        process already holds, or is taking in another thread, is refused at
        once.

        The file is created if missing and is never deleted, because deleting
        it would let two processes lock two different files of one name. A
        file that was replaced while this call was opening it is refused.
        """
        path = Path(path)
        deadline = time.monotonic() + _require_wait(wait_seconds)
        key = str(path.absolute())
        with _guard:
            if _identity(path) in _held or key in _pending:
                raise RunLockHeldError(path, os.getpid())
            _pending.add(key)
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                _lock(path, descriptor, deadline)
                status = os.fstat(descriptor)
                identity = (status.st_dev, status.st_ino)
                with _guard:
                    _held[identity] = descriptor
            except BaseException:
                os.close(descriptor)
                raise
        finally:
            with _guard:
                _pending.discard(key)
        return cls(path, descriptor, identity)

    def confirm(self) -> None:
        """Ask the kernel, through a second process, that this process still holds the lock.

        Raise `RunLockLostError` if it does not: the lock was released, or
        something in the process closed a descriptor of the lock file. A run
        calls this before it sends orders. It takes about as long as
        starting Python.
        """
        if self._descriptor is None:
            # Without the path: its file is named after the account.
            message = 'the run lock was released'
            raise RunLockLostError(message)
        asked = subprocess.run(  # noqa: S603 - this interpreter, a fixed script, the lock's own path
            [sys.executable, '-c', _ASK, str(self.path)],
            capture_output=True,
            text=True,
            timeout=_CONFIRM_SECONDS,
            check=False,
        )
        if asked.stdout.strip() != str(os.getpid()):
            with _guard:
                _held.pop(self._identity, None)
            # The probe's own error text can hold the path, so only a plain
            # answer is repeated.
            said = asked.stdout.strip()
            answer = said if said.isascii() and said.isalnum() else 'nothing usable'
            message = (
                'this process no longer holds its run lock: the kernel '
                f'answers {answer}'
            )
            raise RunLockLostError(message)

    def release(self) -> None:
        """Give the lock up. Releasing twice is harmless."""
        with _guard:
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
    signal. A lock that is held by a holder the kernel does not name raises
    `RunLockHeldError` with no process id; nothing may be signalled then.
    """
    path = Path(path)
    with _guard:
        if _identity(path) in _held:
            return os.getpid()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        held, pid = _blocker(descriptor)
    finally:
        os.close(descriptor)
    if held and pid is None:
        raise RunLockHeldError(path, None)
    return pid
