"""The program's own command line, with the real ports (design section 4.7)."""

import io
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from quant_trading.run.cli import PortsFactory, PortsNotBuiltError, main
from quant_trading.run.rebalance import Ports
from tests.e2e_tests.scenario import ACCOUNT, CONFIG, SPY, WINDOW
from tests.e2e_tests.sim import FileClock, FileYahoo, ScenarioSubmitter
from tests.simulation.broker import SimulatedBroker

if TYPE_CHECKING:
    from collections.abc import Iterator

    from quant_trading.run.config import Config

ROOT = Path(__file__).resolve().parents[3]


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
    config.write_text(text.replace('port = 4002', f'port = {port}'))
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
    config.write_text(text.replace('port = 4002', 'port = 9'))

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


class Screen:
    """Capture what a command shows."""

    def __init__(self) -> None:
        """Start with nothing typed and nothing shown."""
        self.stdin, self.stdout = io.StringIO(), io.StringIO()

    def run(self, config: Path, ports: PortsFactory) -> int:
        """Run `settle` in this process and return its status."""
        return main(
            ['settle', '--config', str(config)],
            ports,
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


def simulated(config: Config, command: str) -> Ports:
    """Hand over ports that fail as soon as they are used."""
    del command
    return Ports(
        SimulatedBroker(Path('/nonexistent/ib.json'), config.account),
        ScenarioSubmitter(Path('/nonexistent'), config.account, 17),
        FileYahoo(Path('/nonexistent')),
        FileClock(Path('/nonexistent')),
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
