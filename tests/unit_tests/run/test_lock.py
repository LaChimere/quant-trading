"""The run lock of design sections 4 and 4.4."""

import fcntl
import gc
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.run.lock import (
    RunLock,
    RunLockHeldError,
    RunLockLostError,
    RunLockReopenedError,
    holder,
    lock_path,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ASK = (
    'import sys; from pathlib import Path; '
    'from quant_trading.run.lock import holder; '
    "print('asking', flush=True)\n"
    'while True: holder(Path(sys.argv[1]))'
)
HOLD = (
    'import sys, time; from pathlib import Path; '
    'from quant_trading.run.lock import RunLock; '
    'lock = RunLock.acquire(Path(sys.argv[1])); '
    "print('held', flush=True); time.sleep(120)"
)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """Return a lock file path for one account."""
    return lock_path(tmp_path, 'DU0000001')


@pytest.fixture
def other_process(path: Path) -> Iterator[subprocess.Popen[str]]:
    """Run another process that holds the lock until it is killed."""
    process = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', HOLD, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == 'held'
    yield process
    process.kill()
    process.wait()


def test_the_lock_file_is_named_after_the_account(tmp_path: Path):
    """One lock per account, so paper and live do not block each other."""
    assert lock_path(tmp_path, 'DU0000001') == tmp_path / 'DU0000001.lock'
    assert lock_path(tmp_path, 'U7654321') != lock_path(tmp_path, 'DU0000001')


@pytest.mark.parametrize(
    'bad', ['', '../x', 'a/b', 'a b', 'x' * 33, 'DU1.lock', None, 7]
)
def test_an_account_that_is_not_letters_and_digits_is_refused(tmp_path: Path, bad: Any):
    """The account id becomes part of a file name."""
    with pytest.raises(ValueError, match='account must be'):
        lock_path(tmp_path, bad)


def test_a_held_lock_carries_the_holders_process_id(path: Path):
    """In the file for a person to read, and from the kernel for the program."""
    with RunLock.acquire(path):
        assert holder(path) == os.getpid()

    assert path.read_text() == f'{os.getpid()}\n'


def test_the_holder_cannot_open_its_own_lock_file(path: Path):
    """Closing any descriptor of the file would release the lock without notice."""
    with RunLock.acquire(path):
        with pytest.raises(
            RunLockReopenedError, match='opening it would release the lock'
        ):
            path.read_text()
        with pytest.raises(RunLockReopenedError):
            os.open(path, os.O_RDONLY)
        (path.parent / 'other.txt').write_text('other files open as usual')

        other = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
            [sys.executable, '-c', HOLD, str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert f'process {os.getpid()} holds the run lock' in other.stderr

    assert path.read_text() == f'{os.getpid()}\n'


def test_a_new_holder_replaces_the_last_holders_process_id(path: Path):
    """A longer id left behind must not leave digits after the new one."""
    path.write_text('99999999999999\n')

    RunLock.acquire(path).release()

    assert path.read_text() == f'{os.getpid()}\n'


def test_a_second_holder_is_refused_and_told_who_holds_the_lock(path: Path):
    """Without this, two runs started minutes apart could both send the same order."""
    with (
        RunLock.acquire(path),
        pytest.raises(
            RunLockHeldError, match=f'process {os.getpid()} holds'
        ) as refused,
    ):
        RunLock.acquire(path)

    assert refused.value.pid == os.getpid()
    assert refused.value.path == path


def test_a_released_lock_can_be_taken_again(path: Path):
    """Leaving the block releases it; releasing twice is harmless."""
    first = RunLock.acquire(path)
    first.release()
    first.release()

    assert holder(path) is None
    with RunLock.acquire(path):
        pass
    assert path.exists()


def test_an_error_inside_the_block_still_releases_the_lock(path: Path):
    """A run that stops on an error must not block the next one."""
    with pytest.raises(ZeroDivisionError), RunLock.acquire(path):
        raise ZeroDivisionError

    assert holder(path) is None


def test_a_lock_that_nobody_ever_took_has_no_holder(path: Path):
    """The file need not exist, and asking does not create it."""
    assert holder(path) is None
    assert not path.exists()


def test_asking_for_the_holder_does_not_change_the_file(path: Path):
    """A stale process id stays as the last holder left it."""
    RunLock.acquire(path).release()
    before = path.read_text()

    assert holder(path) is None
    assert path.read_text() == before


def test_another_process_holds_the_lock(
    path: Path, other_process: subprocess.Popen[str]
):
    """The lock works between processes, which is what it is for."""
    assert holder(path) == other_process.pid
    with pytest.raises(RunLockHeldError) as refused:
        RunLock.acquire(path)
    assert refused.value.pid == other_process.pid


def test_killing_the_holder_releases_the_lock(
    path: Path, other_process: subprocess.Popen[str]
):
    """The operating system releases it, even after SIGKILL."""
    other_process.send_signal(signal.SIGKILL)
    other_process.wait()

    assert holder(path) is None
    with RunLock.acquire(path):
        assert holder(path) == os.getpid()


def test_waiting_gets_the_lock_once_the_holder_ends(
    path: Path, other_process: subprocess.Popen[str]
):
    """The kill-switch tool ends the run and then holds the lock itself."""
    other_process.terminate()

    with RunLock.acquire(path, wait_seconds=30):
        assert holder(path) == os.getpid()


def test_waiting_gives_up_after_the_time_given(
    path: Path, other_process: subprocess.Popen[str]
):
    """And still says who holds the lock."""
    started = time.monotonic()

    with pytest.raises(RunLockHeldError) as refused:
        RunLock.acquire(path, wait_seconds=0.3)

    assert refused.value.pid == other_process.pid
    assert 0.3 <= time.monotonic() - started < 5


def test_a_negative_wait_is_refused(path: Path):
    """It would never try."""
    with pytest.raises(ValueError, match='wait_seconds'):
        RunLock.acquire(path, wait_seconds=-1)
    assert not path.exists()


def test_the_holder_comes_from_the_kernel_not_from_the_file(
    path: Path, other_process: subprocess.Popen[str]
):
    """A stale or wrong id in the file is never reported, so it is never signalled."""
    for content in ('', '1\n', '424242\n', 'not a number'):
        _overwrite(path, content)

        assert holder(path) == other_process.pid
        with pytest.raises(RunLockHeldError) as refused:
            RunLock.acquire(path)
        assert refused.value.pid == other_process.pid


def _overwrite(path: Path, content: str) -> None:
    """Change a lock file's content the way another program might, keeping the file."""
    descriptor = os.open(path, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(descriptor, content.encode())
    finally:
        os.close(descriptor)


def test_asking_for_the_holder_never_gets_in_a_runs_way(path: Path):
    """The question takes no lock: a run that starts meanwhile is not refused."""
    asking = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', ASK, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert asking.stdout is not None
    assert asking.stdout.readline().strip() == 'asking'
    try:
        for _ in range(2000):
            RunLock.acquire(path).release()
    finally:
        asking.kill()
        asking.wait()


FORK = (
    'import os, sys, time; from pathlib import Path; '
    'from quant_trading.run.lock import RunLock; '
    'lock = RunLock.acquire(Path(sys.argv[1])); '
    'child = os.fork(); '
    "print(child or 'child', flush=True) if child else None; time.sleep(120)"
)


def test_a_forked_child_does_not_keep_the_lock(path: Path):
    """A run that is killed frees the lock even if a child process lives on."""
    parent = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', FORK, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert parent.stdout is not None
    child = int(parent.stdout.readline())
    try:
        assert holder(path) == parent.pid

        parent.kill()
        parent.wait()

        assert holder(path) is None
        RunLock.acquire(path).release()
    finally:
        os.kill(child, signal.SIGKILL)


def test_this_process_cannot_take_its_own_lock_twice(path: Path):
    """Also not from another thread: the second attempt names this process."""
    with RunLock.acquire(path):
        with pytest.raises(RunLockHeldError) as refused:
            RunLock.acquire(path)
        assert refused.value.pid == os.getpid()
        assert holder(path) == os.getpid()

        other = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
            [sys.executable, '-c', HOLD, str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert f'process {os.getpid()} holds the run lock' in other.stderr


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), 1e308, 601])
def test_a_wait_that_would_never_end_is_refused(path: Path, bad: float):
    """The longest wait is ten minutes."""
    with pytest.raises(ValueError, match='wait_seconds must be from 0 to'):
        RunLock.acquire(path, wait_seconds=bad)


@pytest.mark.parametrize('bad', [True, '1', None])
def test_a_wait_that_is_not_a_number_is_refused(path: Path, bad: Any):
    """True would be read as one second."""
    with pytest.raises(TypeError, match='wait_seconds must be a number'):
        RunLock.acquire(path, wait_seconds=bad)


def test_a_lock_file_that_is_a_symbolic_link_is_refused(path: Path, tmp_path: Path):
    """The lock must be the file itself, wherever a link points."""
    target = tmp_path / 'elsewhere'
    target.touch()
    path.symlink_to(target)

    with pytest.raises(OSError, match=r'symbolic link|Too many levels'):
        RunLock.acquire(path)


def test_a_lock_file_replaced_while_it_is_being_locked_is_refused(
    path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The lock would be on a file that no longer has the account's name."""
    real = fcntl.fcntl

    def lock_then_replace(descriptor: int, command: int, argument: bytes) -> bytes:
        answer = real(descriptor, command, argument)
        if command == fcntl.F_SETLK:
            path.rename(path.with_suffix('.moved'))
            path.touch()
        return answer

    monkeypatch.setattr(fcntl, 'fcntl', lock_then_replace)

    with pytest.raises(OSError, match='was replaced while it was being locked'):
        RunLock.acquire(path)

    monkeypatch.undo()
    RunLock.acquire(path).release()


def _open_files() -> int:
    """Count this process's open descriptors."""
    return len(list(Path('/dev/fd').iterdir()))


FLOCK = (
    'import fcntl, os, sys, time; '
    'fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_EX); '
    "print('held', flush=True); time.sleep(120)"
)


@pytest.mark.skipif(
    sys.platform != 'darwin', reason='only macOS reports a flock to F_GETLK'
)
def test_a_holder_the_kernel_does_not_name_is_never_given_a_process_id(path: Path):
    """An older version of this program held a flock; the kernel reports -1 for it."""
    old = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', FLOCK, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert old.stdout is not None
    assert old.stdout.readline().strip() == 'held'
    try:
        with pytest.raises(
            RunLockHeldError, match='a holder the kernel does not name'
        ) as asked:
            holder(path)
        with pytest.raises(RunLockHeldError) as refused:
            RunLock.acquire(path)
    finally:
        old.kill()
        old.wait()

    assert asked.value.pid is None
    assert refused.value.pid is None


def test_confirming_asks_the_kernel_that_the_lock_is_still_held(path: Path):
    """A run does this before it sends orders."""
    with RunLock.acquire(path) as lock:
        lock.confirm()
        lock.confirm()

    with pytest.raises(RunLockLostError, match='was released') as lost:
        lock.confirm()
    # The file is named after the account, so its path is not shown.
    assert str(lock.path) not in str(lost.value)


def test_a_lock_lost_behind_pythons_back_is_found_by_confirming(path: Path):
    """Opening the file relative to its folder gets past the guard and drops the lock."""
    lock = RunLock.acquire(path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.close(os.open(path.name, os.O_RDONLY, dir_fd=folder))
    finally:
        os.close(folder)

    with pytest.raises(RunLockLostError, match='no longer holds its run lock'):
        lock.confirm()

    assert holder(path) is None
    lock.release()
    RunLock.acquire(path).release()


def test_a_released_lock_is_free_for_another_process(path: Path):
    """Releasing closes the file; forgetting it would keep others out until exit."""
    RunLock.acquire(path).release()

    other = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', HOLD, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert other.stdout is not None
    try:
        assert other.stdout.readline().strip() == 'held'
        assert holder(path) == other.pid
    finally:
        other.kill()
        other.wait()


def test_the_holder_cannot_open_its_lock_file_through_a_link_either(
    path: Path, tmp_path: Path
):
    """Another name for the same file is the same file."""
    link = tmp_path / 'link-to-lock'
    with RunLock.acquire(path):
        link.symlink_to(path)

        with pytest.raises(RunLockReopenedError):
            link.read_text()
        with pytest.raises(RunLockReopenedError):
            os.open(os.fsencode(path), os.O_RDONLY)


def test_refused_attempts_leave_no_open_files(
    path: Path, other_process: subprocess.Popen[str]
):
    """A tool that asks and waits many times must not run out of descriptors."""
    assert other_process.pid
    # Earlier tests may have left descriptors for the collector to close.
    gc.collect()
    before = _open_files()

    for _ in range(50):
        with pytest.raises(RunLockHeldError):
            RunLock.acquire(path)
        holder(path)

    gc.collect()
    assert _open_files() <= before


def test_waiting_sleeps_between_attempts(
    path: Path, other_process: subprocess.Popen[str], monkeypatch: pytest.MonkeyPatch
):
    """It must not spin at full speed for ten minutes."""
    assert other_process.pid
    naps: list[float] = []
    real_sleep = time.sleep

    def nap(seconds: float) -> None:
        naps.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(time, 'sleep', nap)

    with pytest.raises(RunLockHeldError):
        RunLock.acquire(path, wait_seconds=0.3)

    assert 3 <= len(naps) <= 8
    assert set(naps) == {0.05}


CHILD_ASKS = (
    'import os, sys; from pathlib import Path; '
    'from quant_trading.run.lock import RunLock, holder; '
    'path = Path(sys.argv[1]); lock = RunLock.acquire(path); '
    'child = os.fork()\n'
    'if child == 0:\n'
    '    print(holder(path), flush=True); os._exit(0)\n'
    'os.waitpid(child, 0); print(os.getpid(), holder(path), flush=True)'
)


def test_a_forked_child_does_not_think_it_holds_the_lock(path: Path):
    """The child names its parent as the holder, and the parent keeps the lock."""
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, '-c', CHILD_ASKS, str(path)],
        capture_output=True,
        text=True,
        check=True,
    )

    from_child, from_parent = done.stdout.splitlines()
    parent, still_held_by = from_parent.split()
    assert from_child == parent
    assert still_held_by == parent


def test_a_lock_in_a_missing_folder_is_an_error(tmp_path: Path):
    """The folder is configuration; a wrong one must not pass silently."""
    with pytest.raises(FileNotFoundError):
        RunLock.acquire(tmp_path / 'missing' / 'DU0000001.lock')
