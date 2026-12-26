"""The configuration of the `instructions` command: paper only, every value required."""

import shutil
import subprocess
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.instructions.config import (
    check_paths,
    load_config,
    require_paper,
)
from quant_trading.instructions.limits import Limits
from quant_trading.run.config import ConfigError
from tests.simulation.instructions import ACCOUNT, CONFIG

if TYPE_CHECKING:
    from pathlib import Path


def write(folder: Path, text: str = CONFIG) -> Path:
    """Write a configuration file into a folder."""
    path = folder / 'instructions.toml'
    path.write_text(text, encoding='utf-8')
    return path


def test_a_complete_file_is_read(tmp_path: Path):
    """Relative paths start at the file's folder, and a dry run has its own ledger."""
    config = load_config(write(tmp_path))

    folder = tmp_path.resolve()
    assert config.account == ACCOUNT
    assert config.instructions == folder / 'inbox'
    assert config.ledger == folder / 'state' / 'instructions.sqlite'
    assert config.dry_run_ledger == folder / 'state' / 'instructions.dry-run.sqlite'
    assert config.locks == folder / 'locks'
    assert config.limits == Limits(Decimal(1000), Decimal(2500), 3)


@pytest.mark.parametrize('mode', ['live', 'Paper', ''])
def test_there_is_no_mode_but_paper(mode: str):
    """Not even with the paper port and a paper account."""
    with pytest.raises(ConfigError, match='no live mode'):
        require_paper(mode, 4002, ACCOUNT)


@pytest.mark.parametrize('port', [4001, 7496, 7497, 4003, 40020, 0, -4002])
def test_only_the_paper_port_is_accepted(port: int):
    """The live ports, the paper port of TWS and any other are refused."""
    with pytest.raises(ConfigError, match=r'gateway\.port must be 4002'):
        require_paper('paper', port, ACCOUNT)


@pytest.mark.parametrize(
    'account',
    [
        'U0000000',
        'DU',
        'DUAB000',
        'du0000000',
        'DU0000000\n',
        ' DU0000000',
        'DU\u0660\u0660',
        '',
    ],
)
def test_only_a_paper_account_id_is_accepted(account: str):
    """The message does not repeat the id."""
    with pytest.raises(ConfigError, match='must be a paper account id') as refusal:
        require_paper('paper', 4002, account)

    assert not account.strip() or account.strip() not in str(refusal.value).split()


@pytest.mark.parametrize('account', ['DU0000000', 'DUA0000000'])
def test_both_forms_of_a_paper_account_id_are_accepted(account: str):
    """IB puts a letter into newer ones."""
    require_paper('paper', 4002, account)


@pytest.mark.parametrize(
    ('old', 'new', 'says'),
    [
        ('mode = "paper"', 'mode = "live"', 'no live mode'),
        ('port = 4002', 'port = 4001', 'must be 4002'),
        ('port = 4002', 'port = "4002"', 'gateway.port must be a whole number'),
        ('"DU0000000"', '"U0000000"', 'must be a paper account id'),
        ('mode = "paper"', '', 'configuration lacks mode'),
        ('mode = "paper"', 'mode = "paper"\nextra = 1', 'unknown keys: extra'),
        ('positions = 3', '', 'limits lacks positions'),
        ('positions = 3', 'positions = 3\nmore = 1', 'limits has unknown keys: more'),
        ('positions = 3', 'positions = true', 'positions must be a whole number'),
        ('positions = 3', 'positions = 0', 'positions must be from 1'),
        ('per_order = "1000"', 'per_order = 1000', 'per_order must be text'),
        ('per_order = "1000"', 'per_order = "0"', 'per_order must be an amount'),
        ('total = "2500"', 'total = "-1"', 'total must be an amount'),
        ('total = "2500"', 'total = "inf"', 'total must be an amount'),
        ('instructions = "inbox"', 'instructions = " "', 'must not be empty'),
        ('[gateway]\nport = 4002', 'gateway = 4002', 'gateway must be a table'),
        ('[gateway]', '[gateway', 'cannot be read'),
    ],
)
def test_a_file_that_differs_in_one_thing_is_refused(
    tmp_path: Path, old: str, new: str, says: str
):
    """No value has a default."""
    text = CONFIG.replace(old, new)
    if new == 'gateway = 4002':
        text = f'{new}\n{CONFIG.replace(old, "")}'
    assert text != CONFIG

    with pytest.raises(ConfigError, match=says) as refusal:
        load_config(write(tmp_path, text))

    assert ACCOUNT not in str(refusal.value)


def test_a_missing_file_is_refused_without_its_path(tmp_path: Path):
    """A path can hold a name."""
    with pytest.raises(ConfigError) as refusal:
        load_config(tmp_path / 'missing.toml')

    assert str(tmp_path) not in str(refusal.value)


PLACES = {
    'instructions.toml': 'the configuration file',
    'inbox': 'paths.instructions',
    'state': 'paths.ledger',
    'locks': 'paths.locks',
}


def init(folder: Path) -> None:
    """Make a folder a git working copy that ignores everything in it."""
    git = shutil.which('git')
    assert git is not None
    folder.mkdir(exist_ok=True)
    subprocess.run([git, 'init', '-q', str(folder)], check=True)  # noqa: S603
    (folder / '.gitignore').write_text('*', encoding='utf-8')


@pytest.mark.parametrize('place', PLACES)
def test_each_place_must_be_outside_a_working_copy(tmp_path: Path, place: str):
    """Ignored or not: an exception for one file is one line in `.gitignore`."""
    inside, outside = tmp_path / 'copy', tmp_path / 'private'
    init(inside)
    outside.mkdir()
    text = CONFIG
    for name in ('inbox', 'state', 'locks'):
        folder = inside if name == place else outside
        text = text.replace(f'"{name}', f'"{folder.as_posix()}/deep/{name}')
    path = write(inside if place == 'instructions.toml' else outside, text)

    with pytest.raises(ConfigError, match='inside a git working copy') as refusal:
        check_paths(path, load_config(path))

    assert PLACES[place] in str(refusal.value)
    assert str(tmp_path) not in str(refusal.value)


def test_places_outside_every_working_copy_are_accepted(tmp_path: Path):
    """The folders need not exist yet."""
    path = write(tmp_path)

    check_paths(path, load_config(path))


def test_a_linked_worktree_is_a_working_copy_too(tmp_path: Path):
    """Its `.git` is a file."""
    (tmp_path / '.git').write_text('gitdir: elsewhere', encoding='utf-8')
    path = write(tmp_path)

    with pytest.raises(ConfigError, match='inside a git working copy'):
        check_paths(path, load_config(path))


def test_a_link_into_a_working_copy_is_followed(tmp_path: Path):
    """For a folder, and for the dry run's ledger, whose name is derived."""
    inside, outside = tmp_path / 'copy', tmp_path / 'private'
    init(inside)
    (outside / 'state').mkdir(parents=True)
    path = write(outside)
    ledger = load_config(path).dry_run_ledger

    ledger.symlink_to(inside / 'ledger')
    with pytest.raises(ConfigError, match=r'paths\.ledger is inside'):
        check_paths(path, load_config(path))
    ledger.unlink()

    (outside / 'inbox').symlink_to(inside)
    with pytest.raises(ConfigError, match=r'paths\.instructions is inside'):
        check_paths(path, load_config(path))


@pytest.mark.parametrize('link', ['symbolic', 'to nothing', 'hard'])
def test_one_file_cannot_be_both_ledgers(tmp_path: Path, link: str):
    """A dry run's claims would count as sent."""
    path = write(tmp_path)
    config = load_config(path)
    config.ledger.parent.mkdir()
    if link != 'to nothing':
        config.ledger.touch()
        check_paths(path, config)
    if link == 'hard':
        config.dry_run_ledger.hardlink_to(config.ledger)
    else:
        config.dry_run_ledger.symlink_to(config.ledger)

    with pytest.raises(ConfigError, match='is the same file as'):
        check_paths(path, config)
