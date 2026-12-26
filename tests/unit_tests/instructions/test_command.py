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
from quant_trading.instructions.store import InstructionLedger, Kind
from quant_trading.run.cli import main
from quant_trading.run.lock import lock_path
from quant_trading.run.schedule import sessions_near
from tests.simulation.instructions import ACCOUNT, CONFIG, raw, values, write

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
        with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
            return [event.kind for event in ledger.events(name)]


@pytest.fixture
def trial(tmp_path: Path) -> Trial:
    """Return a trial with nothing in its folder."""
    return Trial(tmp_path)


def test_an_instruction_goes_from_its_file_to_its_end(trial: Trial):
    """Each step is said and recorded once, however often the command runs."""
    write(trial.folder)

    orders = 'buy 10 AAAA at the open of 2026-03-03, sell at the close of 2026-03-05'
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
        f'{side} 10 AAAA at the {opening_auction} of 2026-03-03, '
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
    assert trial.at(DUE) == (0, [])
    assert trial.kinds() == [Kind.EXPIRED]


def test_a_bad_file_is_refused_on_every_pass_and_stops_no_other(trial: Trial):
    """The status stays 1 for as long as the file is there."""
    write(trial.folder, 'good')
    write(trial.folder, 'bad', shares=0)
    write(trial.folder, 'late').write_bytes(raw('other'))
    (trial.folder / 'inbox' / 'folder.json').mkdir()
    (trial.folder / 'inbox' / 'link.json').symlink_to(trial.folder / 'nothing')
    write(trial.folder, 'closed').chmod(0)
    write(trial.folder, 'sunday', reference_day='2026-03-01')
    (trial.folder / 'inbox' / 'huge.json').write_bytes(b' ' * 20_000)

    status, lines = trial.at(DUE)

    assert status == 1
    assert [line.split(': ')[1] for line in lines if line.startswith('refused')] == [
        "'bad.json'",
        "'closed.json'",
        "'folder.json'",
        "'huge.json'",
        "'late.json'",
        "'link.json'",
        "'sunday.json'",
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
    for name in ('b1', 'c1', 'd1'):
        write(trial.folder, name, symbol=f'AAAA {name[0].upper()}')
    write(trial.folder, 'z1', symbol='AAAA Z', open=first)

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
    write(trial.folder, 'e1', symbol='AAAA B', **later)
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
                symbol=f'AAAA {pick.choice("BCDEFG")}',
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
        with closing(InstructionLedger.open(config.dry_run_ledger, ACCOUNT)) as ledger:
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
    """Sending does not exist yet, so the command without `--dry-run` is refused."""
    write(trial.folder, **future())
    out = io.StringIO()

    def run(*more: str) -> int:
        arguments = ['instructions', '--config', str(trial.file), *more]
        return main(arguments, no_ports, no_kill_ports, stdin=io.StringIO(), stdout=out)

    umask = os.umask(0o077)
    try:
        assert run() == 2
        assert 'not built yet' in out.getvalue()
        assert not (trial.folder / 'state').exists()
        assert run('--dry-run') == 0
    finally:
        os.umask(umask)

    lines = out.getvalue().splitlines()
    assert lines[1].startswith('recorded: a1: buy 10 AAAA')
    assert lines[2] == (
        'dry run: would send now: 0; waiting: 1; positions: 0; '
        'files refused or changed: 0; nothing was sent'
    )
    assert ACCOUNT not in out.getvalue()
    mode = trial.config.dry_run_ledger.stat().st_mode
    assert mode & 0o077 == 0


def test_a_folder_git_could_commit_is_refused(trial: Trial):
    """Before anything is written there."""
    git = shutil.which('git')
    assert git is not None
    subprocess.run([git, 'init', '-q', str(trial.folder)], check=True)  # noqa: S603

    status, line = command(argparse.Namespace(config=trial.file, dry_run=True), print)

    assert status == 2
    assert 'inside a git working copy' in line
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
        InstructionLedger.open(trial.config.dry_run_ledger, ACCOUNT)
    ) as ledger:
        assert ledger.unfinished() == [read_instruction(path.read_bytes())]
