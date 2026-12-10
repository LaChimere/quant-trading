"""The run lock of design sections 4 and 4.4."""

import os
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.runlock import RunLock, RunLockHeldError, holder, lock_path

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

HOLD = (
    'import sys, time; from pathlib import Path; '
    'from quant_trading.runlock import RunLock; '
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
    """The kill switch reads it from the file."""
    with RunLock.acquire(path):
        assert path.read_text() == f'{os.getpid()}\n'
        assert holder(path) == os.getpid()


def test_a_new_holder_replaces_the_last_holders_process_id(path: Path):
    """A longer id left behind must not leave digits after the new one."""
    path.write_text('99999999999999\n')

    with RunLock.acquire(path):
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


def test_a_held_lock_without_a_process_id_is_reported_as_held(path: Path):
    """A holder caught between locking and writing its id."""
    with RunLock.acquire(path):
        path.write_text('')

        with pytest.raises(RunLockHeldError, match='another process holds') as refused:
            holder(path)
        with pytest.raises(RunLockHeldError) as again:
            RunLock.acquire(path)

    assert refused.value.pid is None
    assert again.value.pid is None


def test_a_lock_in_a_missing_folder_is_an_error(tmp_path: Path):
    """The folder is configuration; a wrong one must not pass silently."""
    with pytest.raises(FileNotFoundError):
        RunLock.acquire(tmp_path / 'missing' / 'DU0000001.lock')
