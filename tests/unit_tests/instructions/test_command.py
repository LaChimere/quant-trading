"""The dry run of the `instructions` command, on files in a folder and a set clock."""

import argparse
import io
import os
import random
import shutil
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.instructions.command import command, dry_run
from quant_trading.instructions.config import InstructionConfig, load_config
from quant_trading.instructions.files import EASTERN, read_instruction
from quant_trading.instructions.store import InstructionLedger, Kind, Purpose
from quant_trading.run.cli import main
from quant_trading.run.lock import lock_path
from quant_trading.run.schedule import sessions_near
from tests.simulation.instructions import (
    ACCOUNT,
    CONFIG,
    raw,
    symbol,
    values,
    write,
)

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.run.config import Config, KillConfig
    from quant_trading.run.kill_cli import KillPorts
    from quant_trading.run.rebalance import Ports

DUE = datetime(2026, 3, 3, 14, 5, tzinfo=UTC)
"""Within the good file's time to send."""
EARLY = DUE - timedelta(hours=1)
LATE = DUE + timedelta(hours=1)
CLOSED = datetime(2026, 3, 5, 21, tzinfo=UTC)
"""The good file's closing auction."""


class Trial:
    """A folder with a configuration, and passes over it at chosen moments."""

    def __init__(self, folder: Path) -> None:
        """Write the configuration and an empty folder for the files."""
        self.folder = folder
        self.file = folder / 'instructions.toml'
        self.file.write_text(CONFIG, encoding='utf-8')
        (folder / 'inbox').mkdir()

    @property
    def config(self) -> InstructionConfig:
        """Return the configuration."""
        return load_config(self.file)

    def at(self, now: datetime) -> tuple[int, list[str]]:
        """Make one pass; return its status and lines without the summary."""
        lines: list[str] = []
        status, last = dry_run(self.config, lambda: now, lines.append)
        assert last.endswith('nothing was sent') or status
        return status, lines

    def kinds(self, name: str = 'a1') -> list[Kind]:
        """Return the kinds of an instruction's events."""
        path = self.config.dry_run_ledger
        with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
            return [event.kind for event in ledger.events(name)]


def options(config: Path, **given: Any) -> argparse.Namespace:
    """Return the command's options as the command line gives them."""
    names = (
        'dry_run',
        'first_run',
        'halt',
        'resume',
        'reset_clock',
        'acknowledge',
    )
    texts = dict.fromkeys(('close', 'shares', 'finish', 'reason'))
    return argparse.Namespace(
        **{
            'config': config,
            **dict.fromkeys(names, False),
            **texts,
            **given,
        }
    )


@pytest.fixture
def trial(tmp_path: Path) -> Trial:
    """Return a trial with nothing in its folder."""
    return Trial(tmp_path)


def test_an_instruction_goes_from_its_file_to_its_end(trial: Trial):
    """Each step is said and recorded once, however often the command runs."""
    write(trial.folder)

    orders = 'buy 10 FAKECO at the open of 2026-03-03, sell at the close of 2026-03-05'
    assert trial.at(EARLY) == (0, [f'recorded: a1: {orders}'])
    assert trial.at(EARLY) == (0, [])
    assert trial.at(DUE) == (0, [f'would send: a1: {orders}'])
    assert trial.at(DUE) == (0, [])
    assert trial.at(CLOSED - timedelta(seconds=1)) == (0, [])
    assert trial.at(CLOSED) == (0, ['finished: a1: the closing auction has passed'])
    assert trial.at(CLOSED) == (0, [])
    assert trial.kinds() == [Kind.CLAIMED, Kind.FINISHED]


AUCTIONS = {
    'open': ('09:00:00', '09:20:00'),
    'close': ('09:45:00', '15:30:00'),
}


@pytest.mark.parametrize('closing_auction', ['open', 'close'])
@pytest.mark.parametrize('opening_auction', ['open', 'close'])
@pytest.mark.parametrize(('side', 'other'), [('buy', 'sell'), ('sell', 'buy')])
def test_either_side_can_open_and_close_in_either_auction(
    trial: Trial, side: str, other: str, opening_auction: str, closing_auction: str
):
    """Every order is of either side and for either auction, so there are eight pairs."""
    not_before, send_by = AUCTIONS[opening_auction]
    opening = {
        'side': side,
        'session': '2026-03-03',
        'auction': opening_auction,
        'not_before': f'2026-03-03T{not_before}-05:00',
        'send_by': f'2026-03-03T{send_by}-05:00',
    }
    ending = {
        'side': other,
        'session': '2026-03-05',
        'auction': closing_auction,
        'send_by': f'2026-03-05T{AUCTIONS[closing_auction][1]}-05:00',
    }
    write(trial.folder, open=opening, close=ending)
    start = datetime.fromisoformat(f'2026-03-03T{not_before}-05:00')
    end = (
        CLOSED
        if closing_auction == 'close'
        else datetime(2026, 3, 5, 14, 30, tzinfo=UTC)
    )

    trial.at(start - timedelta(seconds=1))
    assert trial.kinds() == []
    _, lines = trial.at(start)
    orders = (
        f'{side} 10 FAKECO at the {opening_auction} of 2026-03-03, '
        f'{other} at the {closing_auction} of 2026-03-05'
    )
    assert lines == [f'would send: a1: {orders}']
    trial.at(end - timedelta(seconds=1))
    assert trial.kinds() == [Kind.CLAIMED]
    trial.at(end)
    assert trial.kinds() == [Kind.CLAIMED, Kind.FINISHED]


def test_an_opening_that_comes_too_late_is_never_made_up_for(trial: Trial):
    """It is recorded as expired, also when the file itself came too late."""
    write(trial.folder)

    status, lines = trial.at(LATE)

    assert status == 0
    assert lines[1] == 'expired: a1: it had to be sent before 2026-03-03 09:20:00 EST'
    assert trial.at(LATE) == (0, [])
    assert trial.kinds() == [Kind.EXPIRED]


def test_a_time_that_overflows_stops_no_other_file(trial: Trial):
    """Both files are read in one pass; the bad one comes first."""
    far = values()['close'] | {
        'session': '9999-12-31',
        'send_by': '9999-12-31T23:59:59-12:00',
    }
    write(trial.folder, 'a1', close=far)
    write(trial.folder, 'z1', symbol=symbol(0))

    status, lines = trial.at(DUE)

    assert status == 1
    assert lines[0].startswith('refused: a1.json: close.send_by is not a time')
    assert trial.kinds('z1') == [Kind.CLAIMED]


def test_an_order_that_could_only_be_closed_before_it_opens_is_refused(trial: Trial):
    """The closing order could never be sent, so nothing is opened."""
    ending = values()['close'] | {
        'session': '2026-03-03',
        'send_by': '2026-03-03T08:00:00-05:00',
    }
    write(trial.folder, close=ending)

    status, (line,) = trial.at(DUE)

    assert status == 1
    assert line == ('refused: a1.json: close.send_by must be after the opening auction')


def run_at(trial: Trial, *readings: datetime) -> tuple[int, str, list[str]]:
    """Make one pass whose clock gives these readings, the last one for ever."""
    left = list(readings)
    lines: list[str] = []
    status, last = dry_run(
        trial.config, lambda: left.pop(0) if len(left) > 1 else left[0], lines.append
    )
    return status, last, lines


def test_a_clock_that_went_back_opens_nothing_new(trial: Trial):
    """The next pass, with another instruction, knows what the one before saw."""
    send_by = datetime(2026, 3, 3, 14, 20, tzinfo=UTC)
    second = timedelta(seconds=1)
    write(trial.folder)
    trial.at(send_by + second)
    write(trial.folder, 'b1', symbol=symbol(0))

    status, last, lines = run_at(trial, send_by - second)

    assert (status, lines) == (1, [])
    assert last == (
        'stopped: the clock says 2026-03-03 09:19:59 EST, which is before '
        '2026-03-03 09:20:01 EST, a moment this ledger has seen; no opening order '
        'is decided until the clock has caught up'
    )
    assert trial.at(send_by + second)[0] == 0
    assert trial.kinds('b1') == [Kind.EXPIRED]


def test_a_clock_that_goes_back_within_a_pass_ends_it(trial: Trial):
    """While the files are read or between two decisions, nothing is claimed after it."""
    for late in range(1, 4):
        folder = trial.folder / f'again{late}'
        folder.mkdir()
        other = Trial(folder)
        write(folder)
        write(folder, 'b1', symbol=symbol(0))

        status, last, _ = run_at(other, *[EARLY] * late, LATE, DUE)

        assert status == 1
        assert last.startswith('stopped: the clock says')
        assert Kind.CLAIMED not in other.kinds('a1') + other.kinds('b1')


def test_a_look_at_a_position_counts_as_a_reading_too(trial: Trial):
    """The time passes while a position is looked at, and the clock then goes back."""
    write(trial.folder)
    trial.at(DUE)
    write(trial.folder, 'b1', symbol=symbol(0))

    # At the start, for each of the two files, for the position, and after it.
    status, last, _ = run_at(trial, DUE, DUE, DUE, LATE, DUE)

    assert status == 1
    assert last.startswith('stopped: the clock says')
    assert trial.kinds('b1') == []


def test_a_clock_that_went_back_ends_no_position(trial: Trial):
    """It is ended once the clock has caught up."""
    write(trial.folder)
    trial.at(DUE)
    now = CLOSED + timedelta(hours=1)

    assert run_at(trial, now - timedelta(hours=2), now, CLOSED)[0] == 1
    assert trial.kinds() == [Kind.CLAIMED]
    trial.at(now)
    assert trial.kinds() == [Kind.CLAIMED, Kind.FINISHED]


def test_a_bad_file_is_refused_on_every_pass_and_stops_no_other(trial: Trial):
    """The status stays 1 for as long as the file is there."""
    write(trial.folder, 'good')
    write(trial.folder, 'bad', shares=0)
    write(trial.folder, 'late').write_bytes(raw('other'))
    (trial.folder / 'inbox' / 'folder.json').mkdir()
    (trial.folder / 'elsewhere').write_bytes(raw('link', symbol=symbol(0)))
    (trial.folder / 'inbox' / 'link.json').symlink_to(trial.folder / 'elsewhere')
    write(trial.folder, 'closed').chmod(0)
    write(trial.folder, 'sunday', reference_day='2026-03-01')
    (trial.folder / 'inbox' / 'huge.json').write_bytes(b' ' * 20_000)

    status, lines = trial.at(DUE)

    assert status == 1
    assert [line.split(': ')[1] for line in lines if line.startswith('refused')] == [
        'bad.json',
        'closed.json',
        'folder.json',
        'huge.json',
        'late.json',
        'link.json',
        'sunday.json',
    ]
    assert trial.kinds('good') == [Kind.CLAIMED]
    assert trial.at(DUE)[0] == 1

    for name in ('bad', 'closed', 'huge', 'late', 'link', 'sunday'):
        (trial.folder / 'inbox' / f'{name}.json').unlink()
    (trial.folder / 'inbox' / 'folder.json').rmdir()
    assert trial.at(DUE) == (0, [])


def test_a_file_that_is_still_being_written_is_not_read(trial: Trial):
    """The writer gives it another name until it is whole."""
    for name in ('a1.json.tmp', '.a1.json', 'a1'):
        (trial.folder / 'inbox' / name).write_bytes(raw()[:20])

    assert trial.at(DUE) == (0, [])


def test_a_changed_file_is_not_acted_on(trial: Trial):
    """The opening waits for the recorded content to return, and then expires."""
    path = write(trial.folder)
    trial.at(EARLY)
    path.write_bytes(raw(shares=11))

    assert trial.at(DUE) == (1, ['changed: a1: the recorded instruction stands'])
    assert trial.kinds() == [Kind.CHANGED]
    trial.at(LATE)
    assert trial.kinds() == [Kind.CHANGED, Kind.EXPIRED]


def test_a_change_after_the_claim_does_not_touch_the_position(trial: Trial):
    """The recorded closing order still ends it, also when the file is gone."""
    path = write(trial.folder)
    trial.at(DUE)
    path.unlink()

    assert trial.at(CLOSED)[0] == 0
    assert trial.kinds() == [Kind.CLAIMED, Kind.FINISHED]


def test_the_limits_hold_across_passes_until_a_position_ends(trial: Trial):
    """Three positions are allowed; the earliest order that must be sent goes first."""
    first = values()['open'] | {'send_by': '2026-03-03T09:10:00-05:00'}
    for number, name in enumerate(('b1', 'c1', 'd1')):
        write(trial.folder, name, symbol=symbol(number))
    write(trial.folder, 'z1', symbol=symbol(25), open=first)

    _, lines = trial.at(DUE)

    decided = [line.split(': ')[1] for line in lines if 'recorded' not in line]
    assert decided == ['z1', 'b1', 'c1', 'd1']
    assert lines[-1] == 'skipped: d1: limits.positions is reached'
    later = {
        'open': values()['open']
        | {
            'session': '2026-03-06',
            'not_before': '2026-03-06T09:00:00-05:00',
            'send_by': '2026-03-06T09:20:00-05:00',
        },
        'close': values()['close']
        | {'session': '2026-03-06', 'send_by': '2026-03-06T15:30:00-05:00'},
    }
    write(trial.folder, 'e1', symbol=symbol(0), **later)
    trial.at(datetime(2026, 3, 6, 14, 5, tzinfo=UTC))
    assert trial.kinds('e1') == [Kind.CLAIMED]


def test_two_instructions_in_one_stock_do_not_overlap(trial: Trial):
    """The second is skipped, not kept for later."""
    write(trial.folder, 'a1')
    write(trial.folder, 'a2')

    _, lines = trial.at(DUE)

    assert lines[-1] == 'skipped: a2: a1 in the same stock is not finished'


def test_a_dry_run_leaves_the_real_ledger_alone(trial: Trial):
    """Nothing it claims can count as sent later."""
    write(trial.folder)
    trial.at(DUE)

    assert trial.config.dry_run_ledger.exists()
    assert not trial.config.ledger.exists()


def test_a_file_removed_during_a_pass_counts_until_the_next(trial: Trial):
    """To withdraw an order, its file has to go before the pass reads the folder."""
    path = write(trial.folder)

    dry_run(trial.config, lambda: DUE, lambda _: path.unlink(missing_ok=True))

    assert trial.kinds() == [Kind.CLAIMED]


def test_a_ledger_that_became_empty_stops_the_command(trial: Trial):
    """Otherwise the same order would be claimed a second time."""
    write(trial.folder)
    trial.at(DUE)
    trial.config.dry_run_ledger.write_bytes(b'')

    status, last, lines = run_at(trial, DUE)

    assert (status, lines) == (1, [])
    assert last.startswith('stopped: the ledger file is empty')


def test_the_first_dry_run_keeps_a_configuration_of_any_name(tmp_path: Path):
    """It once had the name of a draft of the ledger, and was removed."""
    (tmp_path / 'inbox').mkdir()
    file = tmp_path / '.book.dry-run.sqlite.new'
    text = CONFIG.replace('state/instructions.sqlite', 'book.sqlite')
    file.write_text(text, encoding='utf-8')

    status, _ = command(options(file, dry_run=True), print)

    assert status == 0
    assert file.read_text(encoding='utf-8') == text
    assert (tmp_path / 'book.dry-run.sqlite').is_file()


def test_a_missing_folder_is_not_an_empty_one(trial: Trial):
    """A mistyped path would otherwise look like a day without instructions."""
    (trial.folder / 'inbox').rmdir()

    status, _ = trial.at(DUE)

    assert status == 1
    assert not trial.config.dry_run_ledger.exists()


def test_a_ledger_that_cannot_be_used_stops_the_command(trial: Trial):
    """The line names neither a path nor the account."""
    path = trial.config.dry_run_ledger
    path.parent.mkdir()
    path.write_bytes(b'not a database' * 100)

    status, line = dry_run(trial.config, lambda: DUE, print)

    assert (status, line) == (1, 'stopped: the ledger cannot be used: DatabaseError')


def test_the_runs_lock_keeps_the_command_out(trial: Trial):
    """It is the same lock file as the rule's, held here by another process."""
    write(trial.folder)
    trial.config.locks.mkdir()
    hold = (
        'import sys; from pathlib import Path; '
        'from quant_trading.run.lock import RunLock; '
        'lock = RunLock.acquire(Path(sys.argv[1])); print("held", flush=True); '
        'sys.stdin.read()'
    )
    path = lock_path(trial.config.locks, ACCOUNT)
    with subprocess.Popen(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, '-c', hold, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == 'held\n'
        status, line = dry_run(trial.config, lambda: DUE, print)
        holder.communicate('')

    assert (status, line) == (
        1,
        "stopped: another process holds the account's run lock",
    )
    assert not trial.config.dry_run_ledger.exists()
    assert trial.at(DUE)[0] == 0


@pytest.mark.parametrize('seed', range(8))
def test_random_weeks_keep_the_limits_and_open_nothing_twice(tmp_path: Path, seed: int):
    """Files come, change and go while the clock moves on by random steps."""
    pick = random.Random(seed)  # noqa: S311 - a test's story, not a secret
    trial = Trial(tmp_path)
    config = trial.config
    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    claimed: list[str] = []
    number = 0
    while now < datetime(2026, 3, 7, tzinfo=UTC):
        if pick.random() < 0.7:
            number += 1
            day = pick.choice([3, 4, 5])
            write(
                tmp_path,
                f'n{number}',
                symbol=symbol(pick.randrange(6)),
                shares=pick.choice([1, 10, 17, 25]),
                max_notional='2000',
                open=values()['open']
                | {
                    'session': f'2026-03-0{day}',
                    'not_before': f'2026-03-0{day}T08:00:00-05:00',
                    'send_by': f'2026-03-0{day}T09:20:00-05:00',
                },
                close=values()['close']
                | {
                    'session': f'2026-03-0{day + 1}',
                    'send_by': f'2026-03-0{day + 1}T15:30:00-05:00',
                },
            )
        files = sorted((tmp_path / 'inbox').iterdir())
        if files and pick.random() < 0.2:
            pick.choice(files).unlink()
        if files and pick.random() < 0.1:
            path = pick.choice(files)
            path.write_bytes(raw(path.stem, shares=3))
        _, lines = trial.at(now)
        new = [line.split(': ')[1] for line in lines if line.startswith('would send')]
        claimed += new
        with closing(
            InstructionLedger.open(config.dry_run_ledger, ACCOUNT, Purpose.DRY_RUN)
        ) as ledger:
            held = ledger.unfinished()
        assert len(held) <= config.limits.positions
        assert sum((item.value for item in held), Decimal(0)) <= config.limits.total
        assert len({item.symbol for item in held}) == len(held)
        for item in held:
            assert item.value <= config.limits.per_order
            if item.instruction_id in new:
                assert item.not_before <= now < item.opening.send_by
        # Small steps in the morning, when orders are due, and longer ones after.
        morning = now.astimezone(EASTERN).hour in {7, 8, 9}
        now += timedelta(minutes=pick.choice([10, 25] if morning else [60, 110]))

    assert len(claimed) == len(set(claimed))
    assert claimed


def future() -> dict[str, Any]:
    """Return changes that move the good file to sessions ahead of the real clock."""
    now = datetime.now(UTC)
    ahead = [item.day for item in sessions_near(now) if item.opens > now][1:4]
    reference, opens, closes = (day.isoformat() for day in ahead)

    def eastern(day: str, clock: str) -> str:
        local = datetime.fromisoformat(f'{day}T{clock}').replace(tzinfo=EASTERN)
        return local.isoformat()

    return {
        'reference_day': reference,
        'open': values()['open']
        | {
            'session': opens,
            'not_before': eastern(opens, '09:00:00'),
            'send_by': eastern(opens, '09:20:00'),
        },
        'close': values()['close']
        | {'session': closes, 'send_by': eastern(closes, '12:30:00')},
    }


def no_ports(config: Config, command: str) -> Ports:
    """Fail when the command asks for a connection."""
    pytest.fail(f'{command} needs no ports for {config.label}')


def no_kill_ports(config: KillConfig) -> KillPorts:
    """Fail in the same way."""
    pytest.fail(f'no ports are needed on port {config.gateway.port}')


def test_the_command_line_makes_a_dry_run_and_nothing_else(trial: Trial):
    """It asks for no connection of any kind."""
    write(trial.folder, **future())
    out = io.StringIO()

    def run(*more: str) -> int:
        arguments = ['instructions', '--config', str(trial.file), *more]
        return main(arguments, no_ports, no_kill_ports, stdin=io.StringIO(), stdout=out)

    umask = os.umask(0o077)
    try:
        assert run('--dry-run') == 0
    finally:
        os.umask(umask)

    lines = out.getvalue().splitlines()
    assert lines[0].startswith('recorded: a1: buy 10 FAKECO')
    assert lines[1] == (
        'dry run: would send now: 0; waiting: 1; positions: 0; '
        'files refused or changed: 0; nothing was sent'
    )
    assert ACCOUNT not in out.getvalue()
    mode = trial.config.dry_run_ledger.stat().st_mode
    assert mode & 0o077 == 0


def test_a_folder_in_a_working_copy_is_refused(trial: Trial):
    """Before anything is written there."""
    git = shutil.which('git')
    assert git is not None
    subprocess.run([git, 'init', '-q', str(trial.folder)], check=True)  # noqa: S603

    status, line = command(options(trial.file, dry_run=True), print)

    assert status == 2
    assert 'inside a git working copy' in line
    assert not (trial.folder / 'state').exists()


@pytest.mark.parametrize(
    ('given', 'says'),
    [
        ({'halt': True, 'resume': True, 'reason': 'x'}, 'one option at a time'),
        ({'dry_run': True, 'first_run': True}, 'one option at a time'),
        ({'halt': True}, '--halt needs a --reason'),
        ({'reset_clock': True, 'reason': ' '}, '--reset-clock needs a --reason'),
        ({'reason': 'x'}, '--reason goes with'),
        ({'close': 'a1', 'reason': 'x'}, '--shares goes with'),
        ({'close': 'a1', 'shares': 0, 'reason': 'x'}, 'at least 1'),
        ({'finish': 'a1', 'shares': 3, 'reason': 'x'}, '--shares goes with'),
        ({'close': 'a1', 'shares': 3}, '--close needs a --reason'),
        ({'finish': '', 'reason': 'x'}, 'name the instruction'),
        ({}, 'without a broker'),
    ],
)
def test_options_that_do_not_fit_are_refused(
    trial: Trial, given: dict[str, Any], says: str
):
    """Nothing is written for them."""
    status, line = command(options(trial.file, **given), print)

    assert status == 2
    assert says in line
    assert not (trial.folder / 'state').exists()


def test_a_live_configuration_is_refused_as_wrong_usage(trial: Trial):
    """As a real process, started the way a timer would start it."""
    trial.file.write_text(CONFIG.replace('"paper"', '"live"'), encoding='utf-8')

    done = subprocess.run(  # noqa: S603 - this interpreter and the program
        [
            sys.executable,
            '-m',
            'quant_trading',
            'instructions',
            '--config',
            str(trial.file),
            '--dry-run',
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 2
    assert done.stdout == 'usage: mode must be paper: instructions have no live mode\n'
    assert not (trial.folder / 'state').exists()


def test_recorded_content_can_be_read_again(trial: Trial):
    """The closing order comes from the ledger, not from the file."""
    path = write(trial.folder)
    trial.at(DUE)

    with closing(
        InstructionLedger.open(trial.config.dry_run_ledger, ACCOUNT, Purpose.DRY_RUN)
    ) as ledger:
        assert ledger.unfinished() == [read_instruction(path.read_bytes())]
