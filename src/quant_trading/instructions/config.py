"""Read the configuration of the `instructions` command (design section 4.11).

It is a file of its own, apart from the rule's. Every value is required and
unknown keys are refused. There is no mode but paper.
"""

import re
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast
lazy from collections.abc import Mapping
lazy from pathlib import Path

from quant_trading.common.checks import require_contract_id
from quant_trading.instructions.limits import Limits
from quant_trading.run.config import ConfigError

PAPER_PORT = 4002
"""The paper Gateway's port. No other is accepted, whatever listens there."""
_PAPER_ACCOUNT = re.compile(r'DU[A-Z]?[0-9]{1,16}')
_AMOUNT = re.compile(r'[0-9]{1,12}(\.[0-9]{1,6})?')
_MAX_POSITIONS = 1000

_ROOT = {'mode': str, 'account': dict, 'gateway': dict, 'paths': dict, 'limits': dict}
_PATHS = {'instructions': str, 'ledger': str, 'locks': str}
_LIMITS = {'per_order': str, 'total': str, 'positions': int}
_KINDS: dict[type, str] = {str: 'text', int: 'a whole number', dict: 'a table'}


@dataclass(frozen=True, slots=True)
class InstructionConfig:
    """What the command works with. All paths are absolute."""

    account: str
    instructions: Path
    """The folder the instruction files are in."""
    ledger: Path
    """The command's own ledger. A dry run uses `dry_run_ledger`."""
    locks: Path
    """The folder of the account's run lock, the one the rule's configuration names."""
    limits: Limits
    base_contracts: frozenset[int] = frozenset()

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


def _path(key: str, text: str, base: Path) -> Path:
    if not text.strip():
        message = f'paths.{key} must not be empty'
        raise ConfigError(message)
    # An absolute path replaces the base.
    return (base / text).resolve()


def _base_contracts(value: object) -> frozenset[int]:
    if not isinstance(value, list):
        raise TypeError
    items = cast('list[object]', value)
    contracts = frozenset(require_contract_id('base_contracts', item) for item in items)
    if len(contracts) != len(items):
        raise ValueError
    return contracts


def load_config(path: Path) -> InstructionConfig:
    """Read and check the file; relative paths in it start at its own folder."""
    try:
        values = tomllib.loads(path.read_bytes().decode('utf-8'))
    except (OSError, ValueError) as error:
        message = f'the configuration file cannot be read: {type(error).__name__}'
        raise ConfigError(message) from error
    try:
        contracts = _base_contracts(values.pop('base_contracts', []))
    except (TypeError, ValueError) as error:
        message = 'base_contracts must list distinct positive contract ids'
        raise ConfigError(message) from error
    root = _table('configuration', values, _ROOT)
    account: str = _table('account', root['account'], {'id': str})['id']
    port: int = _table('gateway', root['gateway'], {'port': int})['port']
    require_paper(root['mode'], port, account)
    paths = _table('paths', root['paths'], _PATHS)
    base = path.resolve().parent
    return InstructionConfig(
        account=account,
        instructions=_path('instructions', paths['instructions'], base),
        ledger=_path('ledger', paths['ledger'], base),
        locks=_path('locks', paths['locks'], base),
        limits=_limits(root['limits']),
        base_contracts=contracts,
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


def _same_file(one: Path, other: Path) -> bool:
    """Tell whether two paths lead to one file, by a link of either kind."""
    if one.resolve() == other.resolve():
        return True
    return one.exists() and other.exists() and one.samefile(other)


def check_paths(config_file: Path, config: InstructionConfig) -> None:
    """Refuse every path in a git working copy, and one file for both ledgers.

    The repository is public. What git ignores can change with one line, so
    the ignore rules are not asked.
    """
    named = {
        'the configuration file': [config_file],
        'paths.instructions': [config.instructions],
        'paths.ledger': [config.ledger, config.dry_run_ledger],
        'paths.locks': [config.locks],
    }
    for name, paths in named.items():
        if any(_in_a_working_copy(path) for path in paths):
            message = (
                f'{name} is inside a git working copy; keep it outside, also '
                'when git ignores it'
            )
            raise ConfigError(message)
    if _same_file(config.ledger, config.dry_run_ledger):
        message = 'the ledger of dry runs is the same file as paths.ledger'
        raise ConfigError(message)
