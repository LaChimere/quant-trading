"""Read the configuration of the `instructions` command (design section 4.11).

It is a file of its own, apart from the rule's. Every value is required and
unknown keys are refused. There is no mode but paper.
"""

import re
import tomllib
from dataclasses import dataclass, fields
from datetime import timedelta
from decimal import Decimal
from itertools import permutations
from typing import Any, cast
from unicodedata import normalize
lazy from collections.abc import Mapping
lazy from pathlib import Path

from quant_trading.instructions.files import CLOSING_LEAD, OPENING_LEAD
from quant_trading.instructions.limits import Limits
from quant_trading.run.config import ConfigError, unignored_inside_a_working_copy
from quant_trading.run.lock import lock_path

PAPER_PORT = 4002
"""The paper Gateway's port. No other is accepted, whatever listens there."""
_PAPER_ACCOUNT = re.compile(r'DU[A-Z]?[0-9]{1,16}')
_AMOUNT = re.compile(r'[0-9]{1,12}(\.[0-9]{1,6})?')
_MAX_POSITIONS = 1000
_HOST = re.compile(r'[A-Za-z0-9]([A-Za-z0-9.:-]{0,252}[A-Za-z0-9])?')

_MAX_SECONDS = 60
_MAX_MINUTES = 180
_SHORTEST_SESSION = timedelta(hours=3, minutes=30)
"""An early close at 13:00."""
_LEAST_WINDOW = timedelta(minutes=30)
"""A closing order for the closing auction has at least this long to go out."""
_LEAST_START = timedelta(minutes=5)
"""One for the opening auction has at least this long."""
_ROOT = {'mode': str, 'account': dict, 'gateway': dict, 'paths': dict, 'limits': dict}
_GATEWAY = {
    'host': str,
    'port': int,
    'client_id': int,
    'connect_seconds': int,
    'request_seconds': int,
}
_PATHS = {
    'instructions': str,
    'ledger': str,
    'locks': str,
    'results': str,
    'heartbeat': str,
    'borrow_list': str,
    'restricted_list': str,
}
_LIMITS = {'per_order': str, 'total': str, 'positions': int}
_KINDS: dict[type, str] = {str: 'text', int: 'a whole number', dict: 'a table'}


@dataclass(frozen=True, slots=True)
class Gateway:
    """How to reach IB Gateway. The client id is this command's alone."""

    host: str
    port: int
    client_id: int
    connect_seconds: int
    request_seconds: int
    """How long one request may take. No opening order is begun with less time left."""


@dataclass(frozen=True, slots=True)
class ClosingTimes:
    """When closing orders are sent, as distances from that day's open and close.

    An early close moves with the day. The last moments for the two auctions
    are not here: they are those of `files`.
    """

    open_auction_from: timedelta = timedelta(minutes=25)
    """An order for the opening auction goes out from this long before the open."""
    close_auction_from: timedelta = timedelta(minutes=11)
    """An order for the closing auction goes out from this long after the open."""


@dataclass(frozen=True, slots=True)
class InstructionConfig:
    """What the command works with. All paths are absolute."""

    account: str
    gateway: Gateway
    instructions: Path
    """The folder the instruction files are in."""
    ledger: Path
    """The command's own ledger. A dry run uses `dry_run_ledger`."""
    locks: Path
    """The folder of the account's run lock, the one the rule's configuration names."""
    results: Path
    """One line of JSON for each instruction that was decided on."""
    heartbeat: Path
    """Written anew by every pass, with what needs a person."""
    borrow_list: Path
    """Shares that can be borrowed, written by something else."""
    restricted_list: Path
    """Stocks under a short-sale price restriction, written by something else."""
    limits: Limits
    closing: ClosingTimes

    @property
    def dry_run_ledger(self) -> Path:
        """Return the ledger of dry runs, so that none of them counts as sent."""
        return self.ledger.with_name(f'{self.ledger.stem}.dry-run{self.ledger.suffix}')


def require_paper(mode: str, port: int, account: str) -> None:
    """Refuse whatever is not the paper account behind the paper Gateway's port.

    The messages do not hold the account id.
    """
    if mode != 'paper':
        message = 'mode must be paper: instructions have no live mode'
        raise ConfigError(message)
    if port != PAPER_PORT:
        message = f'gateway.port must be {PAPER_PORT}, the paper port of IB Gateway'
        raise ConfigError(message)
    if not _PAPER_ACCOUNT.fullmatch(account):
        message = (
            'account.id must be a paper account id: DU, at most one capital '
            'letter, then digits'
        )
        raise ConfigError(message)


def _table(name: str, value: object, kinds: Mapping[str, type]) -> dict[str, Any]:
    """Return a table that has exactly the keys named, each of its kind."""
    values = cast('dict[str, Any]', value)
    if missing := sorted(kinds.keys() - values.keys()):
        message = f'{name} lacks {", ".join(missing)}; every value is required'
        raise ConfigError(message)
    if unknown := sorted(values.keys() - kinds.keys()):
        message = f'{name} has unknown keys: {", ".join(unknown)}'
        raise ConfigError(message)
    for key, kind in kinds.items():
        # A bool is an int in Python.
        if type(values[key]) is not kind:
            message = f'{name}.{key} must be {_KINDS[kind]}'
            raise ConfigError(message)
    return values


def _amount(key: str, text: str) -> Decimal:
    if not _AMOUNT.fullmatch(text) or not Decimal(text):
        message = f'limits.{key} must be an amount above zero in plain digits'
        raise ConfigError(message)
    return Decimal(text)


def _limits(value: object) -> Limits:
    table = _table('limits', value, _LIMITS)
    limits = Limits(
        per_order=_amount('per_order', table['per_order']),
        total=_amount('total', table['total']),
        positions=table['positions'],
    )
    if not 1 <= limits.positions <= _MAX_POSITIONS:
        message = f'limits.positions must be from 1 to {_MAX_POSITIONS}'
        raise ConfigError(message)
    return limits


def _whole(name: str, value: int, *, maximum: int, minimum: int = 1) -> int:
    if not minimum <= value <= maximum:
        message = f'{name} must be from {minimum} to {maximum}'
        raise ConfigError(message)
    return value


def _gateway(value: object) -> Gateway:
    table = _table('gateway', value, _GATEWAY)
    if not _HOST.fullmatch(table['host']):
        message = 'gateway.host is not a host name or address'
        raise ConfigError(message)
    return Gateway(
        table['host'],
        table['port'],
        _whole('gateway.client_id', table['client_id'], maximum=2**31 - 1),
        *(
            _whole(f'gateway.{key}', table[key], maximum=_MAX_SECONDS)
            for key in ('connect_seconds', 'request_seconds')
        ),
    )


def _closing(value: object) -> ClosingTimes:
    """Read the closing times, in minutes. Each has a default (section 4.11)."""
    if not isinstance(value, dict):
        message = 'closing must be a table'
        raise ConfigError(message)
    given = cast('dict[str, Any]', value)
    names = {f'{field.name}_minutes': field.name for field in fields(ClosingTimes)}
    table = _table('closing', given, dict.fromkeys(given.keys() & names.keys(), int))
    times = ClosingTimes(
        **{
            names[key]: timedelta(
                minutes=_whole(f'closing.{key}', minutes, maximum=_MAX_MINUTES)
            )
            for key, minutes in table.items()
        }
    )
    _check_windows(times)
    return times


def _check_windows(times: ClosingTimes) -> None:
    """Refuse closing times that leave too little time to send an order.

    The closing auction's is checked against an early close, the shortest day.
    """
    windows = {
        'open_auction_from_minutes leaves no time before the last moment for the '
        'opening auction': times.open_auction_from - OPENING_LEAD >= _LEAST_START,
        'close_auction_from_minutes leaves too little time on an early close': (
            _SHORTEST_SESSION - CLOSING_LEAD - times.close_auction_from >= _LEAST_WINDOW
        ),
    }
    for problem, holds in windows.items():
        if not holds:
            message = f'closing: {problem}'
            raise ConfigError(message)


def _path(key: str, text: str, base: Path) -> Path:
    if not text.strip():
        message = f'paths.{key} must not be empty'
        raise ConfigError(message)
    # An absolute path replaces the base.
    return (base / text).resolve()


def load_config(path: Path) -> InstructionConfig:
    """Read and check the file; relative paths in it start at its own folder."""
    try:
        values = tomllib.loads(path.read_bytes().decode('utf-8'))
    except (OSError, ValueError) as error:
        message = f'the configuration file cannot be read: {type(error).__name__}'
        raise ConfigError(message) from error
    closing = _closing(values.pop('closing', {}))
    root = _table('configuration', values, _ROOT)
    account: str = _table('account', root['account'], {'id': str})['id']
    gateway = _gateway(root['gateway'])
    require_paper(root['mode'], gateway.port, account)
    paths = _table('paths', root['paths'], _PATHS)
    base = path.resolve().parent
    return InstructionConfig(
        account=account,
        gateway=gateway,
        **{key: _path(key, paths[key], base) for key in _PATHS},
        limits=_limits(root['limits']),
        closing=closing,
    )


def _in_a_working_copy(path: Path) -> bool:
    """Tell whether a path, links followed, is at or below a folder with a `.git`.

    A linked worktree and a submodule have a file of that name.
    """
    path = path.resolve()
    return any(
        (folder / '.git').exists(follow_symlinks=False)
        for folder in (path, *path.parents)
    )


def _identity(path: Path) -> tuple[object, ...]:
    """Return what tells a file apart from every other, whether or not it exists.

    That is what the file system says of the file, or of the nearest folder
    above it that exists, with the names below that. So links of either kind
    and other spellings of one name lead to one identity. Names that do not
    exist yet are compared without regard to case or to how an accent is
    written, because a volume may do the same. This refuses two such names
    also on a volume that would tell them apart.
    """
    path = path.resolve()
    missing: list[str] = []
    while not path.exists():
        missing.append(normalize('NFD', path.name).casefold())
        path = path.parent
    found = path.stat()
    return found.st_dev, found.st_ino, *reversed(missing)


def _inside(path: Path, folder: tuple[object, ...]) -> bool:
    """Tell whether a path is a folder of this identity, or lies below it."""
    path = path.resolve()
    return any(_identity(each) == folder for each in (path, *path.parents))


def check_paths(config_file: Path, config: InstructionConfig) -> None:
    """Refuse every path in a git working copy, and one file for two purposes.

    The heartbeat and the results are replaced whole, so a path that leads to
    another file would destroy it. Nothing has been written when this is called.

    The repository is public, and what git ignores can change with one line. So a
    path in a working copy is refused whether or not git ignores it. The lock
    folder alone may be in one, because the rule's is and both must use the same
    one. Git has to ignore it there: a lock file is named after the account.
    """
    named = {
        'the configuration file': [config_file],
        'paths.instructions': [config.instructions],
        'paths.ledger': [config.ledger, config.dry_run_ledger],
        'paths.results': [config.results],
        'paths.heartbeat': [config.heartbeat],
        'paths.borrow_list': [config.borrow_list],
        'paths.restricted_list': [config.restricted_list],
    }
    for name, paths in named.items():
        if any(_in_a_working_copy(path) for path in paths):
            message = (
                f'{name} is inside a git working copy; keep it outside, also '
                'when git ignores it'
            )
            raise ConfigError(message)
    if unignored_inside_a_working_copy(lock_path(config.locks, config.account)):
        message = (
            'paths.locks is inside a git working copy that does not ignore it; a '
            'lock file is named after the account'
        )
        raise ConfigError(message)
    files = {
        'the configuration file': config_file,
        'paths.ledger': config.ledger,
        'the ledger of dry runs': config.dry_run_ledger,
        **{
            f'the journal of {name}': path.with_name(f'{path.name}-journal')
            for name, path in (
                ('paths.ledger', config.ledger),
                ('the ledger of dry runs', config.dry_run_ledger),
            )
        },
        "the account's lock file": lock_path(config.locks, config.account),
        'paths.results': config.results,
        'paths.heartbeat': config.heartbeat,
        'paths.borrow_list': config.borrow_list,
        'paths.restricted_list': config.restricted_list,
    }
    paths = files | {'paths.locks': config.locks}
    known = {name: _identity(path) for name, path in paths.items()}
    for one, other in permutations(paths, 2):
        if known[one] == known[other]:
            message = f'{other} is the same file as {one}'
            raise ConfigError(message)
        if one in files and _inside(paths[other], known[one]):
            message = f'{other} is inside {one}, which is a file'
            raise ConfigError(message)
    inbox = config.instructions
    folder = _identity(inbox)
    offered = (
        {_identity(path) for path in inbox.iterdir()}
        if inbox.is_dir()
        else set[object]()
    )
    for name, path in paths.items():
        if (
            known[name] in offered
            or _inside(path, folder)
            or _inside(inbox, known[name])
        ):
            message = (
                f'{name} is inside paths.instructions, which is for instruction '
                'files alone, or around it'
            )
            raise ConfigError(message)
