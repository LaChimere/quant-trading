"""The configuration file of design section 4.7."""

import hashlib
import shutil
import subprocess
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.run.config import (
    ConfigError,
    Mode,
    check_paths_are_private,
    load_config,
)
from quant_trading.run.schedule import Frequency
from tests.e2e_tests.scenario import ACCOUNT, CONFIG, SPY, WINDOW

if TYPE_CHECKING:
    from pathlib import Path

GOOD = CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW)


def write(folder: Path, text: str = GOOD) -> Path:
    """Write a configuration file into a folder."""
    path = folder / 'paper.toml'
    path.write_text(text, encoding='utf-8')
    return path


def test_a_complete_file_is_read_with_its_hash_and_its_paths(tmp_path: Path):
    """Relative paths start at the file's own folder; amounts are exact decimals."""
    path = write(tmp_path)

    config = load_config(path)

    assert (config.version, config.mode, config.label) == (1, Mode.PAPER, 'paper')
    assert config.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()
    assert config.paths.ledger == tmp_path.resolve() / 'state' / 'ledger.sqlite'
    assert config.limits.cash_buffer_rate == Decimal('0.005')
    assert config.limits.instruments == frozenset({SPY})
    assert config.strategy.frequency is Frequency.WEEKLY
    assert config.instrument(SPY).yahoo_symbol == 'SPY'
    assert config.timing.cutoff_lead.total_seconds() == 120


@pytest.mark.parametrize(
    ('old', 'new', 'says'),
    [
        ('version = 1\n', '', 'configuration.version is missing'),
        ('cap = "20000"', 'cap = 20000', 'capital.cap must be text'),
        ('cap = "20000"', 'cap = "a lot"', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "20000"\nfloor = "1"', 'unknown keys: floor'),
        ('mode = "paper"', 'mode = "demo"', 'mode must be paper or live'),
        (f'id = "{ACCOUNT}"', 'id = "U1234567"', 'must be a paper account id'),
        ('port = 4002', 'port = 4001', 'must not be a live port'),
        (
            'label = "paper"',
            f'label = "{ACCOUNT.lower()}"',
            'must not be the account id',
        ),
        ('client_id = 17', 'client_id = 2000', 'must not be a multiple of 1000'),
        ('client_id = 17', 'client_id = 0', 'gateway.client_id must be from 1'),
        (
            f'window = {WINDOW}',
            'window = 5.5',
            'strategy.window must be a whole number',
        ),
        ('frequency = "weekly"', 'frequency = "monthly"', 'must be daily or weekly'),
        ('order_type = "market"', 'order_type = "limit"', 'must be one of'),
        (
            f'[strategy]\nid = "spy-ma"\ncontract_id = {SPY}',
            '[strategy]\nid = "spy-ma"\ncontract_id = 5',
            'is not one of the instruments',
        ),
        ('per_order_cap = "25000"', 'per_order_cap = "50"', 'limits must satisfy'),
        ('history_years = 2', 'history_years = 0', 'years must be a whole number'),
        ('yahoo_symbol = "SPY"', 'yahoo_symbol = ""', 'not of the expected form'),
    ],
)
def test_a_file_that_is_not_complete_and_consistent_is_refused(
    tmp_path: Path, old: str, new: str, says: str
):
    """Every value is required, of its kind, and nothing unknown is passed over."""
    assert old in GOOD

    with pytest.raises(ConfigError, match=says):
        load_config(write(tmp_path, GOOD.replace(old, new)))


def test_a_refusal_never_shows_the_account_id(tmp_path: Path):
    """The message may end up in a log; the id must not."""
    text = GOOD.replace(f'id = "{ACCOUNT}"', 'id = "U7654321"')

    with pytest.raises(ConfigError) as refused:
        load_config(write(tmp_path, text))

    assert 'U7654321' not in str(refused.value)


def test_a_live_file_is_not_held_to_the_paper_checks(tmp_path: Path):
    """The paper checks of section 9.1 apply in paper mode only."""
    text = GOOD.replace('mode = "paper"', 'mode = "live"')
    text = text.replace(f'id = "{ACCOUNT}"', 'id = "U7654321"')

    assert load_config(write(tmp_path, text)).mode is Mode.LIVE


def test_a_file_that_is_missing_or_not_toml_is_refused(tmp_path: Path):
    """Both end as a configuration error and not as a traceback."""
    with pytest.raises(ConfigError, match='cannot be read'):
        load_config(tmp_path / 'absent.toml')
    with pytest.raises(ConfigError, match='cannot be read'):
        load_config(write(tmp_path, 'version = = 1'))


def test_paths_that_git_could_commit_are_refused(tmp_path: Path):
    """Inside a working copy every path must be ignored; outside one nothing is asked."""
    git = shutil.which('git')
    if git is None:
        pytest.skip('needs git')
    outside = tmp_path / 'outside'
    outside.mkdir()
    check_paths_are_private(write(outside), load_config(write(outside)))

    copy = tmp_path / 'copy'
    copy.mkdir()
    subprocess.run([git, 'init', '--quiet', str(copy)], check=True)  # noqa: S603 - a fixed command
    path = write(copy)
    with pytest.raises(ConfigError, match='the configuration file is inside a git'):
        check_paths_are_private(path, load_config(path))

    (copy / '.gitignore').write_text('paper.toml\n', encoding='utf-8')
    with pytest.raises(ConfigError, match=r'paths\.ledger is inside a git'):
        check_paths_are_private(path, load_config(path))

    (copy / '.gitignore').write_text('paper.toml\nstate/\n', encoding='utf-8')
    check_paths_are_private(path, load_config(path))
