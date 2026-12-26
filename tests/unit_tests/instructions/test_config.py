"""The configuration of the `instructions` command: paper only, every value required."""

import shutil
import subprocess
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.instructions.config import (
    ClosingTimes,
    check_paths,
    load_config,
    require_paper,
)
from quant_trading.instructions.limits import Limits
from quant_trading.run.config import ConfigError
from quant_trading.run.lock import lock_path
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
        ('[limits]\n', '[limit]\n', 'lacks limits'),
        ('client_id = 41', 'client_id = 0', 'gateway.client_id must be from 1'),
        ('request_seconds = 10', 'request_seconds = 61', 'must be from 1 to 60'),
        ('host = "127.0.0.1"', 'host = "a b"', 'gateway.host is not a host'),
        ('results = "out/results.jsonl"', '', 'paths lacks results'),
        ('[gateway]', '[gateway', 'cannot be read'),
    ],
)
def test_a_file_that_differs_in_one_thing_is_refused(
    tmp_path: Path, old: str, new: str, says: str
):
    """No value has a default."""
    text = CONFIG.replace(old, new)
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
    'out/results': 'paths.results',
    'out/heartbeat': 'paths.heartbeat',
    'lists/borrow': 'paths.borrow_list',
    'lists/restricted': 'paths.restricted_list',
    'inbox': 'paths.instructions',
    'state': 'paths.ledger',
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
    for name in list(PLACES)[1:]:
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


def test_two_other_files_cannot_be_one_either(tmp_path: Path):
    """The heartbeat would replace the results."""
    text = CONFIG.replace('out/heartbeat.json', 'out/results.jsonl')
    path = write(tmp_path, text)

    with pytest.raises(
        ConfigError, match=r'heartbeat is the same file as paths\.results'
    ):
        check_paths(path, load_config(path))


def test_the_closing_times_have_defaults_and_can_be_changed(tmp_path: Path):
    """They are minutes from the open or the close of the day."""
    assert load_config(write(tmp_path)).closing == ClosingTimes(
        timedelta(minutes=25),
        timedelta(minutes=11),
    )

    changed = f'{CONFIG}\n[closing]\nclose_auction_from_minutes = 20\n'
    times = load_config(write(tmp_path, changed)).closing
    assert times.close_auction_from == timedelta(minutes=20)
    assert times.open_auction_from == timedelta(minutes=25)


@pytest.mark.parametrize(
    ('line', 'says'),
    [
        ('close_auction_from = 20', 'unknown keys'),
        ('close_auction_from_minutes = "20"', 'must be a whole number'),
        ('close_auction_from_minutes = 0', 'must be from 1 to 180'),
        ('open_auction_from_minutes = 181', 'must be from 1 to 180'),
        ('open_auction_from_minutes = 8', 'before the last moment for the opening'),
        ('close_auction_from_minutes = 161', 'too little time on an early close'),
        ('day_order_until_minutes = 2', 'unknown keys'),
    ],
)
def test_a_wrong_closing_time_is_refused(tmp_path: Path, line: str, says: str):
    """An unknown name would otherwise leave the default in place unseen."""
    with pytest.raises(ConfigError, match=says):
        load_config(write(tmp_path, f'{CONFIG}\n[closing]\n{line}\n'))


@pytest.mark.parametrize(
    'line',
    [
        'open_auction_from_minutes = 9',
        'close_auction_from_minutes = 160',
    ],
)
def test_the_widest_closing_times_leave_a_window(tmp_path: Path, line: str):
    """They hold on an early close, which is the shortest day."""
    load_config(write(tmp_path, f'{CONFIG}\n[closing]\n{line}\n'))


def test_the_lock_folder_may_be_in_a_working_copy_that_ignores_it(tmp_path: Path):
    """It is the rule's, and both need the same. A lock file is named after the account."""
    inside, outside = tmp_path / 'copy', tmp_path / 'private'
    init(inside)
    outside.mkdir()
    path = write(outside, CONFIG.replace('"locks"', f'"{inside.as_posix()}/locks"'))

    check_paths(path, load_config(path))

    (inside / '.gitignore').write_text('other', encoding='utf-8')
    with pytest.raises(ConfigError, match=r'paths\.locks .* does not ignore it'):
        check_paths(path, load_config(path))


@pytest.mark.parametrize(
    ('old', 'new'),
    [
        ('out/heartbeat.json', 'inbox/a1.json'),
        ('out/results.jsonl', 'inbox/deep/results.jsonl'),
        ('lists/borrow.json', 'inbox/borrow.json'),
        ('state/instructions.sqlite', 'inbox/instructions.sqlite'),
        ('"locks"', '"inbox"'),
        ('out/heartbeat.json', 'state/instructions.sqlite-journal'),
        ('out/results.jsonl', f'locks/{ACCOUNT}.lock'),
        ('out/heartbeat.json', 'instructions.toml'),
        ('out/heartbeat.json', 'lists/borrow.json'),
        ('"locks"', '"out/heartbeat.json"'),
        ('"locks"', '"state/instructions.sqlite"'),
        ('out/heartbeat.json', 'out/RESULTS.jsonl'),
        ('out/heartbeat.json', 'Out/re\u0301sults.jsonl'),
        ('out/heartbeat.json', 'out/results.jsonl/heartbeat.json'),
        ('"inbox"', '"out"'),
        ('"inbox"', '"locks/inbox"'),
        ('out/heartbeat.json', 'inbox'),
    ],
)
def test_a_file_written_whole_never_replaces_another(
    tmp_path: Path, old: str, new: str
):
    """The check comes before anything is written, so the files are as they were."""
    text = CONFIG.replace('out/results.jsonl', 'out/r\u00e9sults.jsonl')
    text = CONFIG if 're\u0301' not in new else text
    path = write(tmp_path, text.replace(old, new))
    (tmp_path / 'inbox').mkdir()
    instruction = tmp_path / 'inbox' / 'a1.json'
    instruction.write_bytes(b'an instruction')
    before = path.read_bytes()

    with pytest.raises(
        ConfigError, match=r'inside paths\.instructions|the same file as|is a file'
    ):
        check_paths(path, load_config(path))

    assert instruction.read_bytes() == b'an instruction'
    assert path.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        'inbox',
        'instructions.toml',
    ]


def test_a_name_in_other_letters_is_the_same_file_where_the_volume_says_so(
    tmp_path: Path,
):
    """On a volume that takes `INBOX` for `inbox` the heartbeat would replace a file."""
    (tmp_path / 'inbox').mkdir()
    (tmp_path / 'inbox' / 'a1.json').write_bytes(b'an instruction')
    path = write(tmp_path, CONFIG.replace('out/heartbeat.json', 'INBOX/a1.json'))
    if not (tmp_path / 'INBOX').exists():
        # Two folders here, so nothing is in danger.
        check_paths(path, load_config(path))
        return
    with pytest.raises(ConfigError, match=r'inside paths\.instructions'):
        check_paths(path, load_config(path))


@pytest.mark.parametrize('what', ['lock', 'heartbeat', 'results'])
def test_a_hard_link_to_an_instruction_is_refused(tmp_path: Path, what: str):
    """The two names are one file, wherever they are."""
    path = write(tmp_path)
    config = load_config(path)
    config.instructions.mkdir()
    instruction = config.instructions / 'a1.json'
    instruction.write_bytes(b'an instruction')
    check_paths(path, config)
    place = {
        'lock': lock_path(config.locks, ACCOUNT),
        'heartbeat': config.heartbeat,
        'results': config.results,
    }[what]
    place.parent.mkdir()
    place.hardlink_to(instruction)

    with pytest.raises(ConfigError, match=r'inside paths\.instructions'):
        check_paths(path, config)
