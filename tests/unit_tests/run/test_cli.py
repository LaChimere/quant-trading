"""The program's own command line, with the real ports (design section 4.7)."""

import io
import os
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from quant_trading.ledger.store import Ledger
from quant_trading.run import kill_cli
from quant_trading.run.cli import PortsFactory, PortsNotBuiltError, main
from quant_trading.run.config import load_kill_config
from quant_trading.run.kill_cli import KillPorts
from quant_trading.run.rebalance import Ports
from tests.e2e_tests.scenario import ACCOUNT, CONFIG, SPY, WINDOW
from tests.e2e_tests.sim import FileClock, FileYahoo, ScenarioSubmitter
from tests.simulation.broker import SimulatedBroker
from tests.simulation.canceller import SimulatedCanceller
from tests.simulation.flex import SimulatedFlex

if TYPE_CHECKING:
    from collections.abc import Iterator

    from quant_trading.run.config import Config, KillConfig

ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 12, 12, 17, 0, tzinfo=UTC)


def program(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run `python -m quant_trading` and return how it ended."""
    return subprocess.run(  # noqa: S603 - this interpreter and the program itself
        [sys.executable, '-m', 'quant_trading', *arguments],
        cwd=ROOT / 'src',
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def live(folder: Path, port: int) -> Path:
    """Write a live configuration with an invented account id."""
    text = CONFIG.format(account='U7654321', spy=SPY, window=WINDOW)
    text = text.replace('mode = "paper"', 'mode = "live"')
    config = folder / 'live.toml'
    config.write_text(text.replace('port = 9', f'port = {port}'))
    return config


def test_run_on_a_live_account_is_refused_and_touches_nothing(tmp_path: Path):
    """The controls before a first live run are not in place (design section 6).

    The Gateway of the configuration is a socket of this test's, which
    shows that the refused run never connected.
    """
    with socket.create_server(('127.0.0.1', 0)) as gateway:
        gateway.settimeout(0)
        config = live(tmp_path, gateway.getsockname()[1])

        ran = program('run', '--config', str(config))

        with pytest.raises(BlockingIOError):
            gateway.accept()
    assert ran.returncode == 2
    assert ran.stdout == (
        'usage: run is not enabled for a live account: the controls that design '
        'section 6 lists before the first live run are not in place; enabled '
        'there: settle\n'
    )
    assert list(tmp_path.iterdir()) == [config]


def test_resolve_on_a_live_account_is_refused_like_run(tmp_path: Path):
    """It writes the ledger only, and still is not among the commands named for live."""
    config = live(tmp_path, 9)

    ran = program(
        'resolve', '--config', str(config), '--order', 'qt-live-20261204-1-1',
        '--state', 'expired', '--filled', '0', '--evidence', 'seen',
    )  # fmt: skip

    assert ran.returncode == 2
    assert ran.stdout.startswith('usage: resolve is not enabled for a live account')
    assert list(tmp_path.iterdir()) == [config]


def test_adjust_on_a_live_account_is_refused_like_run(tmp_path: Path):
    """It writes the ledger only, and still is not among the commands named for live."""
    config = live(tmp_path, 9)

    ran = program(
        'adjust', '--config', str(config), '--kind', 'opening position',
        '--evidence', 'seen', '--change', '756733=+1',
    )  # fmt: skip

    assert ran.returncode == 2
    assert ran.stdout.startswith('usage: adjust is not enabled for a live account')
    assert list(tmp_path.iterdir()) == [config]


def test_status_runs_on_a_live_account_without_a_gateway(tmp_path: Path):
    """It reads the ledger only, so nothing about a live account is at risk."""
    ran = program('status', '--config', str(live(tmp_path, 9)))

    assert (ran.returncode, ran.stderr) == (0, '')
    assert ran.stdout.splitlines() == [
        'mode: live',
        'run lock: free',
        'ledger: none yet',
        (
            'status: nothing blocks a new batch; whether one is due, by the day and '
            'the clock, is not judged'
        ),
    ]
    assert sorted(path.name for path in tmp_path.iterdir()) == ['live.toml']


def test_a_reader_that_has_gone_does_not_change_the_exit_status(tmp_path: Path):
    """As in `status | head -1`: the lines are dropped and the status is the command's."""
    started = subprocess.Popen(  # noqa: S603 - this interpreter and the program itself
        [
            sys.executable,
            '-m',
            'quant_trading',
            'status',
            '--config',
            str(live(tmp_path, 9)),
        ],
        cwd=ROOT / 'src',
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert started.stdout is not None
    assert started.stderr is not None
    started.stdout.close()

    assert started.wait(timeout=120) == 0
    assert started.stderr.read() == ''
    started.stderr.close()


def test_settle_is_named_as_allowed_on_a_live_account(tmp_path: Path):
    """It only reads IB; here it gets as far as the Gateway, which is not there."""
    ran = program('settle', '--config', str(live(tmp_path, 9)))

    assert ran.returncode == 1
    assert ran.stdout.startswith('stopped: ')


@pytest.mark.parametrize('command', ['run', 'settle'])
def test_a_paper_command_without_a_gateway_ends_with_one_line(
    tmp_path: Path, command: str
):
    """Both commands have their real ports; with nothing listening they stop at IB."""
    text = CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW)
    config = tmp_path / 'paper.toml'
    # Port 9 is the discard service, which nothing listens on here.
    assert 'port = 9\n' in text
    config.write_text(text)

    ran = program(command, '--config', str(config))

    assert ran.returncode == 1
    assert ran.stdout.startswith('stopped: ')
    assert ran.stdout.count('\n') == 1
    assert ran.stderr == ''


def test_settle_builds_its_ports_without_loading_nautilus(tmp_path: Path):
    """Nautilus is large; only a batch that starts the submitter loads it."""
    config = tmp_path / 'paper.toml'
    config.write_text(CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW))
    code = (
        'import sys\n'
        'import quant_trading.__main__ as program\n'
        'from quant_trading.run.config import load_config\n'
        'from pathlib import Path\n'
        "ports = program._ports(load_config(Path(sys.argv[1])), 'settle')\n"
        'ports.submitter.stop()\n'
        "print(sorted(name for name in sys.modules if 'nautilus' in name))\n"
    )

    ran = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, '-c', code, str(config)],
        cwd=ROOT / 'src',
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert (ran.returncode, ran.stdout, ran.stderr) == (0, '[]\n', '')


@pytest.mark.parametrize(
    ('dotenv', 'built'),
    [
        ('', 'NoFlex'),
        ('QT_FLEX_TOKEN=invented0123\nQT_FLEX_QUERY_ID=1234567\n', 'FlexWebService'),
    ],
)
def test_the_real_ports_take_the_flex_token_from_the_working_directory(
    tmp_path: Path, dotenv: str, built: str
):
    """Without a token the run has a source that reads nothing; no request is made here."""
    config = tmp_path / 'paper.toml'
    config.write_text(CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW))
    (tmp_path / '.env').write_text(dotenv)
    code = (
        'import sys\n'
        'import quant_trading.__main__ as program\n'
        'from quant_trading.run.config import load_config\n'
        'from pathlib import Path\n'
        "ports = program._ports(load_config(Path(sys.argv[1])), 'settle')\n"
        'print(type(ports.flex).__name__, repr(ports.flex).count("invented"))\n'
    )
    environment = {
        name: value for name, value in os.environ.items() if 'FLEX' not in name
    }

    ran = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, '-c', code, str(config)],
        cwd=tmp_path,
        env={**environment, 'PYTHONPATH': str(ROOT / 'src')},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert (ran.returncode, ran.stdout, ran.stderr) == (0, f'{built} 0\n', '')


def test_wrong_arguments_end_with_status_two(tmp_path: Path):
    """A manual target that is not a contract id and a share count, and no command."""
    bad = program(
        'run', '--config', str(tmp_path / 'x.toml'), '--manual-target', 'SPY=1'
    )
    missing = program('settle', '--config', str(tmp_path / 'absent.toml'))

    assert (bad.returncode, missing.returncode, program().returncode) == (2, 2, 2)
    assert 'is not <contract id>=<shares>' in bad.stderr
    assert (
        missing.stdout
        == 'usage: the configuration file cannot be read: FileNotFoundError\n'
    )


def test_the_program_takes_one_manual_target_before_it_reads_the_configuration(
    tmp_path: Path,
):
    """The real entry, with a file that is not there: the refusal comes first."""
    ran = program(
        'run', '--config', str(tmp_path / 'absent.toml'),
        '--manual-target', '756733=0', '--manual-target', '320227571=3',
    )  # fmt: skip

    assert ran.returncode == 2
    assert ran.stdout == (
        'usage: --manual-target may be given once: a batch that sells one '
        'instrument and buys another can borrow when only the buy fills\n'
    )


class Screen:
    """Capture what a command shows."""

    def __init__(self) -> None:
        """Start with nothing typed and nothing shown."""
        self.stdin, self.stdout = io.StringIO(), io.StringIO()
        self.command: tuple[str, ...] = ('settle',)
        self.opened: list[int] = []

    def kill_ports(self, config: KillConfig) -> KillPorts:
        """Hand over a canceller that fails as soon as it is used."""

        def open_canceller(client_id: int) -> SimulatedCanceller:
            self.opened.append(client_id)
            return SimulatedCanceller(
                Path('/nonexistent/ib.json'), config.account, client_id=client_id
            )

        return KillPorts(open_canceller, lambda: NOW)

    def run(self, config: Path, ports: PortsFactory) -> int:
        """Run `settle` in this process and return its status."""
        return main(
            [*self.command, '--config', str(config)],
            ports,
            self.kill_ports,
            stdin=self.stdin,
            stdout=self.stdout,
        )

    @property
    def shown(self) -> str:
        """Return everything the command showed."""
        return self.stdout.getvalue()


@pytest.fixture
def config(tmp_path: Path) -> Iterator[Path]:
    """Write a configuration, and put the process's umask back afterwards."""
    path = tmp_path / 'paper.toml'
    path.write_text(CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW))
    before = os.umask(0)
    os.umask(before)
    yield path
    os.umask(before)


def soon(config: Path) -> None:
    """Let `kill` give up on a broker that never answers after seconds, not 40.

    How long it waits by default has a test of its own.
    """
    text = config.read_text()
    old = 'acknowledgment_timeout_seconds = 10'
    assert text.count(old) == 1
    config.write_text(text.replace(old, 'acknowledgment_timeout_seconds = 1'))


def simulated(config: Config, command: str) -> Ports:
    """Hand over ports that fail as soon as they are used."""
    del command
    return Ports(
        SimulatedBroker(Path('/nonexistent/ib.json'), config.account),
        ScenarioSubmitter(Path('/nonexistent'), config.account, 17),
        FileYahoo(Path('/nonexistent')),
        FileClock(Path('/nonexistent')),
        SimulatedFlex(Path('/nonexistent/flex.json')),
    )


def test_a_lock_folder_that_is_a_file_ends_with_one_line(config: Path):
    """The folders are made before the lock is taken; a failure names no file."""
    (config.parent / 'state').mkdir()
    (config.parent / 'state' / 'locks').write_text('in the way')
    screen = Screen()

    assert screen.run(config, simulated) == 1

    assert screen.shown.startswith('stopped: a folder of the configuration')
    assert 'FileExistsError' in screen.shown
    assert str(config.parent) not in screen.shown


@pytest.mark.skipif(os.geteuid() == 0, reason='root may write anywhere')
def test_a_lock_folder_that_cannot_be_written_never_shows_the_account(config: Path):
    """The lock file is named after the account, so its path stays off the screen."""
    locks = config.parent / 'state' / 'locks'
    locks.mkdir(parents=True)
    locks.chmod(0o500)
    screen = Screen()

    assert screen.run(config, simulated) == 1

    assert 'PermissionError' in screen.shown
    assert ACCOUNT not in screen.shown


@pytest.mark.parametrize(
    ('error', 'line'),
    [
        (RuntimeError(f'with {ACCOUNT} in it'), 'stopped: RuntimeError\n'),
        (
            KeyboardInterrupt(),
            'stopped: interrupted; the next run settles what was left\n',
        ),
        (PortsNotBuiltError('not built'), None),
    ],
)
def test_every_ending_has_one_line_and_a_status(
    config: Path, error: BaseException, line: str | None
):
    """Nothing leaves `main` as a traceback, and an unknown error shows only its kind."""

    def failing(config: Config, command: str) -> Ports:
        del config, command
        raise error

    screen = Screen()

    assert screen.run(config, failing) == (1 if line else 2)
    assert line is None or screen.shown == line
    assert screen.shown.count('\n') == 1


def test_a_read_that_fails_under_the_lock_ends_with_one_line(config: Path):
    """The simulated IB's file is missing; the ending shows no path."""
    screen = Screen()

    assert screen.run(config, simulated) == 1

    assert screen.shown.startswith('stopped: ')
    assert screen.shown.count('\n') == 1
    assert '/nonexistent' not in screen.shown


def test_the_kill_switchs_commands_take_their_arguments(tmp_path: Path):
    """`clear` needs a reason and `cancel` an order; `kill` needs neither."""
    config = str(tmp_path / 'absent.toml')

    no_reason = program('clear', '--config', config)
    no_order = program('cancel', '--config', config)
    kill = program('kill', '--config', config)

    assert (no_reason.returncode, no_order.returncode, kill.returncode) == (2, 2, 2)
    assert '--reason' in no_reason.stderr
    assert '--order' in no_order.stderr
    assert kill.stdout == (
        'usage: the configuration file cannot be read: FileNotFoundError; the '
        'kill switch is NOT set and no cancel was tried; cancel by hand as the '
        'manual fallback says\n'
    )


def test_the_real_kill_ports_build_a_canceller_per_client_id(config: Path):
    """The program's own canceller is ib_async's, on the configured Gateway."""
    code = (
        'import sys\n'
        'import quant_trading.__main__ as program\n'
        'from quant_trading.run.config import load_kill_config\n'
        'from pathlib import Path\n'
        'ports = program._kill_ports(load_kill_config(Path(sys.argv[1])))\n'
        'canceller = ports.open_canceller(23)\n'
        'print(type(canceller).__name__, ports.now().tzinfo)\n'
        "print(sorted(name for name in sys.modules if 'nautilus' in name))\n"
    )

    ran = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, '-c', code, str(config)],
        cwd=ROOT / 'src',
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert (ran.returncode, ran.stdout, ran.stderr) == (
        0,
        'IbCanceller UTC\n[]\n',
        '',
    )


def test_the_waits_of_the_kill_switch_follow_the_acknowledgment_timeout(config: Path):
    """Two lists are that far apart; the tool gives up after two of them and 20 s more."""
    timing = kill_cli.timing(load_kill_config(config))

    assert (timing.quiet_seconds, timing.limit_seconds) == (10, 40)
    assert (timing.term_seconds, timing.lock_seconds, timing.poll_seconds) == (5, 10, 1)


def test_a_ledger_that_is_not_one_ends_the_kill_with_one_line(config: Path):
    """Nothing is signalled or cancelled, and the file's path is not shown."""
    ledger = config.parent / 'state' / 'ledger.sqlite'
    ledger.parent.mkdir()
    ledger.write_text('not a database')
    screen = Screen()
    screen.command = ('kill',)

    assert screen.run(config, simulated) == 1

    assert screen.shown.startswith('stopped: the ledger cannot be opened: ')
    assert screen.shown.count('\n') == 1
    assert str(config.parent) not in screen.shown
    assert screen.opened == []


def test_clear_reports_a_gateway_it_cannot_reach_and_keeps_the_flag(config: Path):
    """The simulated IB's file is missing; the flag stays and one status ends it."""
    path = config.parent / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    ledger = Ledger.create(path)
    ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)
    ledger.close()
    screen = Screen()
    screen.command = ('clear', '--reason', 'checked')

    assert screen.run(config, simulated) == 1

    assert screen.shown.splitlines()[-1].startswith('stopped: ')
    assert '/nonexistent' not in screen.shown
    ledger = Ledger.open(path)
    assert ledger.kill_switch_is_set(ACCOUNT) is True
    ledger.close()


def test_an_interrupted_kill_says_what_may_be_left(config: Path):
    """Ctrl-C ends with one line that does not claim the orders are cancelled."""
    path = config.parent / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    Ledger.create(path).close()
    screen = Screen()
    screen.command = ('kill',)

    def interrupted(config: KillConfig) -> KillPorts:
        del config
        raise KeyboardInterrupt

    screen.kill_ports = interrupted

    assert screen.run(config, simulated) == 1
    assert screen.shown == (
        'stopped: interrupted; the kill switch may be set and orders may still '
        'be working\n'
    )


@pytest.mark.parametrize(
    'command',
    [
        ('kill',),
        ('cancel', '--order', 'qt-live-20261204-1'),
        ('clear', '--reason', 'checked'),
    ],
)
def test_the_kill_switchs_commands_are_never_refused_for_a_live_account(
    tmp_path: Path, command: tuple[str, ...]
):
    """They only cancel. Each gets as far as the ledger, which this account has none of."""
    # Port 9, where nothing listens: 4002 could be a real Gateway on the owner's machine.
    config = live(tmp_path, 9)

    ran = program(*command, '--config', str(config))

    assert (ran.returncode, ran.stderr) == (1, '')
    assert ran.stdout == (
        'stopped: there is no ledger, so no order of the program is known\n'
    )


def test_clear_refuses_a_reason_that_says_nothing(tmp_path: Path):
    """The reason is kept with the clearing, so it must be one."""
    ran = program('clear', '--config', str(tmp_path / 'x.toml'), '--reason', '  ')

    assert ran.returncode == 2
    assert 'the reason must not be empty' in ran.stderr


def test_kill_acts_before_git_is_asked_and_only_warns_when_git_is_missing(
    config: Path, monkeypatch: pytest.MonkeyPatch
):
    """The flag is set although the path check cannot be made; clear would refuse."""
    path = config.parent / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    Ledger.create(path).close()
    monkeypatch.setenv('PATH', str(config.parent / 'empty'))
    soon(config)
    screen = Screen()
    screen.command = ('kill',)

    assert screen.run(config, simulated) == 1

    lines = screen.shown.splitlines()
    assert lines[0] == 'the kill switch is set'
    # The ending comes first, so a slow git cannot hold it back.
    assert lines[-2].startswith('stopped: the kill switch is set, but')
    assert lines[-1].startswith('warning: git is not on the PATH')
    ledger = Ledger.open(path)
    assert ledger.kill_switch_is_set(ACCOUNT) is True
    ledger.close()

    strict = Screen()
    strict.command = ('clear', '--reason', 'checked')
    assert strict.run(config, simulated) == 2
    assert strict.shown.startswith('usage: git is not on the PATH')


def test_a_kill_that_fails_late_says_where_the_flag_stands(
    config: Path, monkeypatch: pytest.MonkeyPatch
):
    """Whatever breaks, the last line names the flag and that IB's list is not known."""
    path = config.parent / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    Ledger.create(path).close()

    def broken(*arguments: object) -> None:
        del arguments
        message = f'disk I/O error on {path}'
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(kill_cli.kill, 'kill', broken)
    screen = Screen()
    screen.command = ('kill',)

    assert screen.run(config, simulated) == 1
    assert screen.shown.splitlines()[0] == (
        'stopped: the kill switch failed (OperationalError); the kill switch is '
        'NOT set; the lines above show the cancels that went out, and what IB '
        'lists now is not known; cancel by hand as the manual fallback says'
    )
    assert str(config.parent) not in screen.shown


def test_a_screen_that_is_gone_does_not_raise(config: Path):
    """A line that cannot be shown is dropped; the command's status still stands."""
    path = config.parent / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    Ledger.create(path).close()
    soon(config)
    screen = Screen()
    screen.command = ('kill',)
    screen.stdout.close()

    assert screen.run(config, simulated) == 1

    ledger = Ledger.open(path)
    assert ledger.kill_switch_is_set(ACCOUNT) is True
    ledger.close()
    assert screen.opened != []
