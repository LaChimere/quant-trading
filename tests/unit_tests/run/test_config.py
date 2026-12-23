"""The configuration file of design section 4.7."""

import hashlib
import shutil
import subprocess
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.run import config as config_module
from quant_trading.run.config import (
    ConfigError,
    Mode,
    Reserve,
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
        (
            'acknowledgment_timeout_seconds = 10',
            'acknowledgment_timeout_seconds = 0',
            'timing.acknowledgment_timeout_seconds must be from 1 to 600',
        ),
        (
            'acknowledgment_timeout_seconds = 10',
            'acknowledgment_timeout_seconds = 601',
            'timing.acknowledgment_timeout_seconds must be from 1 to 600',
        ),
        ('cap = "20000"', 'cap = " 5 "', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "1_000"', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "1E+3"', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "\\u0665\\u0660"', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "-5"', 'capital.cap must be an amount'),
        ('cap = "20000"', 'cap = "0"', 'capital.cap must be more than zero'),
        ('host = "127.0.0.1"', 'host = "127.0.0.1\\nx"', 'gateway.host is not'),
        ('host = "127.0.0.1"', 'host = "a b"', 'gateway.host is not'),
        ('cap = "20000"', 'cap = "20000"\nfloor = "1"', 'unknown keys: floor'),
        ('mode = "paper"', 'mode = "demo"', 'mode must be paper or live'),
        (f'id = "{ACCOUNT}"', 'id = "U1234567"', 'must be a paper account id'),
        ('port = 9', 'port = 4001', 'must not be a live port'),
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


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """Make a git working copy that holds an unignored configuration file."""
    git = shutil.which('git')
    assert git is not None, 'these tests need git, as the run does'
    folder = tmp_path / 'copy'
    folder.mkdir()
    subprocess.run([git, 'init', '--quiet', str(folder)], check=True)  # noqa: S603 - a fixed command
    return write(folder)


def test_paths_that_git_could_commit_are_refused(tmp_path: Path, copy: Path):
    """Inside a working copy every path must be ignored; outside one nothing is asked."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    check_paths_are_private(write(outside), load_config(write(outside)))

    with pytest.raises(ConfigError, match='the configuration file, or a file'):
        check_paths_are_private(copy, load_config(copy))

    ignore = copy.parent / '.gitignore'
    ignore.write_text('paper.toml\n', encoding='utf-8')
    with pytest.raises(ConfigError, match=r'paths\.ledger, or a file'):
        check_paths_are_private(copy, load_config(copy))

    ignore.write_text('paper.toml\nstate/\n', encoding='utf-8')
    check_paths_are_private(copy, load_config(copy))


@pytest.mark.parametrize(
    ('ledger', 'says'),
    [
        ('state/ledger.sqlite', r'paths\.ledger'),
        ('state/ledger.sqlite*', r'paths\.snapshots'),
    ],
)
def test_the_files_written_beside_the_named_ones_must_be_ignored_too(
    copy: Path, ledger: str, says: str
):
    """SQLite's journal and a snapshot being written hold the same amounts."""
    (copy.parent / '.gitignore').write_text(
        f'paper.toml\n{ledger}\nstate/locks/\nstate/reports/\n*.parquet\n',
        encoding='utf-8',
    )

    with pytest.raises(ConfigError, match=says):
        check_paths_are_private(copy, load_config(copy))


def test_gits_own_variables_do_not_point_the_check_elsewhere(
    copy: Path, monkeypatch: pytest.MonkeyPatch
):
    """With GIT_DIR set, git would answer for another repository, or for none."""
    monkeypatch.setenv('GIT_DIR', '/nonexistent/.git')

    with pytest.raises(ConfigError, match='does not ignore it'):
        check_paths_are_private(copy, load_config(copy))


def test_a_check_that_cannot_run_does_not_pass(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Git missing, failing or silent: each refuses the paths rather than accept them."""
    config = load_config(copy)
    tools = tmp_path / 'tools'
    tools.mkdir()
    fake = tools / 'git'

    monkeypatch.setenv('PATH', str(tools))
    with pytest.raises(ConfigError, match='git is not on the PATH'):
        check_paths_are_private(copy, config)

    fake.write_text(
        '#!/bin/sh\necho "fatal: detected dubious ownership" >&2\nexit 128\n'
    )
    fake.chmod(0o755)
    with pytest.raises(ConfigError, match=r'could not say .* \(status 128\)'):
        check_paths_are_private(copy, config)

    fake.write_text('#!/bin/sh\nexec /bin/sleep 5\n')
    monkeypatch.setattr(config_module, '_GIT_SECONDS', 0.2)
    with pytest.raises(ConfigError, match='TimeoutExpired'):
        check_paths_are_private(copy, config)


RESERVE = """\
[strategy.reserve]
contract_id = 2
hold_weight = "0.90"
hold_reserve_weight = "0.09"
out_reserve_weight = "0.99"
band = "0.05"

[capital]"""
WITH_RESERVE = GOOD.replace('[capital]', RESERVE).replace(
    '[strategy]',
    '[[instruments]]\ncontract_id = 2\nyahoo_symbol = "SGOV"\n'
    'nautilus_instrument = "SGOV.ARCA"\n\n[strategy]',
)


def test_the_reserve_is_read_and_may_be_left_out(tmp_path: Path):
    """A file without the table keeps the rule of the whole capital or cash."""
    assert load_config(write(tmp_path)).strategy.reserve is None

    reserve = load_config(write(tmp_path, WITH_RESERVE)).strategy.reserve

    assert reserve == Reserve(
        2, Decimal('0.90'), Decimal('0.09'), Decimal('0.99'), Decimal('0.05')
    )


@pytest.mark.parametrize(
    ('old', 'new', 'says'),
    [
        ('band = "0.05"\n', '', 'strategy.reserve.band is missing'),
        ('band = "0.05"', 'band = "0"', 'band must be more than zero'),
        ('band = "0.05"', 'band = "1"', 'the band must be below 1'),
        ('hold_weight = "0.90"', 'hold_weight = "0.92"', 'add up to 1 at most'),
        ('= "0.99"', '= "1.01"', 'add up to 1 at most'),
        ('band = "0.05"', 'band = "0.05"\nx = 1', 'unknown keys: x'),
        ('reserve]\ncontract_id = 2', 'reserve]\ncontract_id = 3', 'not one of the'),
        (
            'reserve]\ncontract_id = 2',
            f'reserve]\ncontract_id = {SPY}',
            'must not be the strategy instrument',
        ),
        ('frequency = "weekly"', 'frequency = "daily"', 'needs a weekly'),
    ],
)
def test_a_reserve_that_does_not_add_up_is_refused(
    tmp_path: Path, old: str, new: str, says: str
):
    """Every value is required once the table is there."""
    assert old in WITH_RESERVE

    with pytest.raises(ConfigError, match=says):
        load_config(write(tmp_path, WITH_RESERVE.replace(old, new)))


@pytest.mark.parametrize(
    ('old', 'new', 'same'),
    [
        ('cap = "20000"', 'cap = "5000"', True),
        ('version = 1', 'version = 2', True),
        ('band = "0.05"', '# a remark\nband = "0.05"', True),
        ('band = "0.05"', 'band = "0.050"', True),
        ('period_days = 30', 'period_days = 30\nactivity_query_id = "7"', True),
        ('period_days = 30', 'period_days = 31', False),
        ('request_seconds = 5', 'request_seconds = 6', True),
        ('band = "0.05"', 'band = "0.06"', False),
        ('hold_weight = "0.90"', 'hold_weight = "0.80"', False),
        (f'window = {WINDOW}', 'window = 6', False),
        ('yahoo_symbol = "SGOV"', 'yahoo_symbol = "BIL"', False),
        ('per_order_cap = "25000"', 'per_order_cap = "26000"', False),
    ],
)
def test_the_two_hashes_cover_what_decides_on_trades_and_differ_by_the_cap(
    tmp_path: Path, old: str, new: str, *, same: bool
):
    """A rotation goes on under another cap; what decides no trade does not count.

    The four weeks of paper evidence go by the same settings and the cap.
    """
    assert WITH_RESERVE.count(old) == 1
    before = load_config(write(tmp_path, WITH_RESERVE))

    after = load_config(write(tmp_path, WITH_RESERVE.replace(old, new)))

    assert (after.decision_hash == before.decision_hash) is same
    evidence = same and not old.startswith('cap')
    assert (after.trading_hash == before.trading_hash) is evidence
    assert after.trading_hash != after.decision_hash
