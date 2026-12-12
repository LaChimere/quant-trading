"""The program's own command line, with the real ports (design section 4.7)."""

import subprocess
import sys
from pathlib import Path

from tests.e2e_tests.scenario import ACCOUNT, CONFIG, SPY, WINDOW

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


def test_run_is_refused_until_its_ports_are_built(tmp_path: Path):
    """No submitter and no yfinance reader exist yet, and nothing is touched."""
    config = tmp_path / 'paper.toml'
    config.write_text(CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW))

    ran = program('run', '--config', str(config))

    assert ran.returncode == 2
    assert ran.stdout.startswith('usage: the run command waits for')
    assert list(tmp_path.iterdir()) == [config]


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
