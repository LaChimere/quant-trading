"""Read one account's configuration file (design section 4.7).

One TOML file per account. Only the Activity report is optional.
Amounts and rates are written as text, because a TOML number would
arrive as a float. The file's version and hash go into every batch.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from quant_trading.broker.port import require_years
from quant_trading.common.checks import (
    require_amount,
    require_contract_id,
    require_shares,
)
from quant_trading.data.checks import CheckLimits
from quant_trading.orders.planning import Limits
from quant_trading.run.lock import lock_path
from quant_trading.run.schedule import Frequency
from quant_trading.run.scheduled import (
    attempts_path,
    former_attempts_path,
    tick_lock_path,
    waits_path,
)
from quant_trading.submit.port import MAX_ACKNOWLEDGMENT_WAIT

LIVE_PORTS = frozenset({4001, 7496})
"""The usual ports of a live Gateway and a live TWS; refused in paper mode."""
_PAPER_ID = re.compile(r'DU[A-Z]?[0-9]+')
_ACCOUNT = re.compile(r'[A-Za-z0-9]{1,32}')
_LABEL = re.compile(r'[a-z0-9]{1,12}')
_AMOUNT = re.compile(r'[0-9]{1,18}(\.[0-9]{1,12})?', re.ASCII)
_HOST = re.compile(r'[A-Za-z0-9]([A-Za-z0-9.:-]{0,252}[A-Za-z0-9])?', re.ASCII)
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,31}')
_MAX_PORT = 65535
_MAX_SECONDS = 24 * 60 * 60
_MAX_WINDOW = 10_000
_GIT_SECONDS = 30
_NO_REPOSITORY = 'not a git repository'
_ORDER_TERMS = frozenset(
    {('market', 'opening_auction'), ('market', 'day'), ('market_on_close', 'day')}
)
"""The order types without a limit price, as the ledger names them (D9, D5)."""

NOT_SENT_YET = ('market', 'day')
"""D5's fallback: a plain market order for the day.

It is sent during the regular session and the run stays until it is final,
which is not built (section 4.9, reading 15). The file may still name it, so
that the commands that settle earlier orders run; `run` refuses to send it.
"""


class ConfigError(ValueError):
    """A configuration the run refuses. The message never holds the account id."""


class Mode(StrEnum):
    """Which kind of account the file is for."""

    PAPER = 'paper'
    LIVE = 'live'


@dataclass(frozen=True, slots=True)
class Gateway:
    """Where IB Gateway listens and the one client id every step uses."""

    host: str
    port: int
    client_id: int
    connect_seconds: int
    request_seconds: int


@dataclass(frozen=True, slots=True)
class Paths:
    """Where the run keeps its files; all absolute."""

    ledger: Path
    """The ledger file."""
    locks: Path
    snapshots: Path
    reports: Path


@dataclass(frozen=True, slots=True)
class Instrument:
    """One instrument the program may trade."""

    contract_id: int
    yahoo_symbol: str
    nautilus_instrument: str
    """The instrument id the Nautilus node knows it by, such as SPY.ARCA."""


@dataclass(frozen=True, slots=True)
class Reserve:
    """The instrument that holds the capital the signal keeps out of the strategy's own.

    Design section 4.2. Weights are shares of the capital.
    """

    contract_id: int
    hold_weight: Decimal
    """The strategy's instrument while the signal says hold; it is 0 otherwise."""
    hold_reserve_weight: Decimal
    """This instrument while the signal says hold."""
    out_reserve_weight: Decimal
    """This instrument while the signal says to be out."""
    band: Decimal
    """A weekly check leaves weights alone that are off by this much or less."""


@dataclass(frozen=True, slots=True)
class Strategy:
    """The one moving-average strategy of the MVP (D14)."""

    strategy_id: str
    contract_id: int
    window: int
    frequency: Frequency
    order_type: str
    time_in_force: str
    """Both as the ledger names them; the run builds the order terms from them."""
    reserve: Reserve | None
    """None holds the whole capital in the instrument, or cash."""


@dataclass(frozen=True, slots=True)
class Timing:
    """The waits and margins of sections 4.3 and 4.5."""

    cutoff_lead: timedelta
    send_margin: timedelta
    acknowledgment_timeout: timedelta


@dataclass(frozen=True, slots=True)
class Config:
    """One account's configuration."""

    version: int
    file_hash: str
    """The SHA-256 of the file's bytes."""
    mode: Mode
    account: str
    label: str
    gateway: Gateway
    paths: Paths
    instruments: tuple[Instrument, ...]
    strategy: Strategy
    capital_cap: Decimal
    limits: Limits
    timing: Timing
    history_years: int
    check_limits: CheckLimits
    flex_period_days: int
    activity_query_id: str | None = field(default=None, repr=False)

    @property
    def trading_hash(self) -> str:
        """Identify the trading settings, the capital cap included.

        The four weeks of paper evidence start again when they change
        (section 7.1): results under another cap are results of another size.
        """
        return self._settings_hash(cap=True)

    @property
    def decision_hash(self) -> str:
        """Identify the same settings without the capital cap.

        The batches of one rotation share it (section 4.2). A new cap is a new
        limit for the same decision, so a rotation goes on under it.
        """
        return self._settings_hash(cap=False)

    def _settings_hash(self, *, cap: bool) -> str:
        """Hash what decides on trades: not the version, reports, paths or connection.

        How far back the Trade Confirmation query reaches does count: a
        shorter reach skips comparisons that would have stopped a run.
        """
        limits = asdict(self.limits)
        limits.pop('instruments')  # Already represented by the sorted instrument list.
        fields = (
            asdict(self.strategy),
            [
                asdict(item)
                for item in sorted(self.instruments, key=lambda item: item.contract_id)
            ],
            *([self.capital_cap] if cap else []),
            limits,
            asdict(self.timing),
            asdict(self.check_limits),
            self.history_years,
            self.flex_period_days,
        )
        data = json.dumps(fields, sort_keys=True, default=_setting)
        return hashlib.sha256(data.encode()).hexdigest()

    def instrument(self, contract_id: int) -> Instrument:
        """Return a configured instrument."""
        for instrument in self.instruments:
            if instrument.contract_id == contract_id:
                return instrument
        message = f'instrument {contract_id} is not in the configuration'
        raise ConfigError(message)


def _setting(value: object) -> str:
    """Compare numeric settings by value, independent of TOML decimal spelling."""
    return str(value.normalize()) if isinstance(value, Decimal) else str(value)


class _Table:
    """One table of the file; reading a key removes it, so leftovers can be refused."""

    def __init__(self, name: str, values: object) -> None:
        if not isinstance(values, dict):
            message = f'[{name}] must be a table'
            raise ConfigError(message)
        self._name = name
        self._values = dict(cast('dict[str, Any]', values))

    def value(self, key: str, kind: type) -> Any:
        if key not in self._values:
            message = f'{self._name}.{key} is missing; every value is required'
            raise ConfigError(message)
        value = self._values.pop(key)
        if type(value) is not kind:
            message = f'{self._name}.{key} must be {_KINDS[kind]}'
            raise ConfigError(message)
        return value

    def text(self, key: str, pattern: re.Pattern[str] | None = None) -> str:
        value: str = self.value(key, str)
        if not value or (pattern is not None and not pattern.fullmatch(value)):
            message = f'{self._name}.{key} is not of the expected form'
            raise ConfigError(message)
        return value

    def whole(self, key: str, *, minimum: int, maximum: int) -> int:
        value: int = self.value(key, int)
        if not minimum <= value <= maximum:
            message = f'{self._name}.{key} must be from {minimum} to {maximum}'
            raise ConfigError(message)
        return value

    def amount(self, key: str, *, above_zero: bool = False) -> Decimal:
        text: str = self.value(key, str)
        message = (
            f'{self._name}.{key} must be an amount written as text in plain '
            'digits, such as "100000" or "0.005"'
        )
        if not _AMOUNT.fullmatch(text):
            raise ConfigError(message)
        try:
            amount = require_amount(f'{self._name}.{key}', Decimal(text))
        except (ArithmeticError, ValueError) as error:
            raise ConfigError(message) from error
        if above_zero and amount == 0:
            message = f'{self._name}.{key} must be more than zero'
            raise ConfigError(message)
        return amount

    def has(self, key: str) -> bool:
        return key in self._values

    def table(self, key: str) -> _Table:
        return _Table(f'{self._name}.{key}', self.value(key, dict))

    def tables(self, key: str) -> list[_Table]:
        rows: list[Any] = self.value(key, list)
        if not rows:
            message = f'{self._name}.{key} needs at least one entry'
            raise ConfigError(message)
        return [_Table(f'{self._name}.{key}', row) for row in rows]

    def done(self) -> None:
        if self._values:
            message = (
                f'{self._name} has unknown keys: {", ".join(sorted(self._values))}'
            )
            raise ConfigError(message)

    def optional_query_id(self) -> str | None:
        """Defer a bad Activity ID to the importer so it cannot block trading."""
        value = self._values.pop('activity_query_id', None)
        if value is None:
            return None
        return str(value) if type(value) in (str, int) else ''


_KINDS: dict[type, str] = {
    str: 'text',
    int: 'a whole number',
    dict: 'a table',
    list: 'a list of tables',
}


def _seconds(table: _Table, key: str) -> timedelta:
    return timedelta(seconds=table.whole(key, minimum=0, maximum=_MAX_SECONDS))


def _path(table: _Table, key: str, base: Path) -> Path:
    path = Path(table.text(key)).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def _gateway(table: _Table) -> Gateway:
    gateway = Gateway(
        host=table.text('host', _HOST),
        port=table.whole('port', minimum=1, maximum=_MAX_PORT),
        # Client id 0 receives every manual order unasked, and Nautilus refuses
        # a multiple of 1000 (design sections 4.5 and 4.8).
        client_id=table.whole('client_id', minimum=1, maximum=2**31 - 1),
        connect_seconds=table.whole('connect_seconds', minimum=1, maximum=600),
        request_seconds=table.whole('request_seconds', minimum=1, maximum=600),
    )
    table.done()
    if gateway.client_id % 1000 == 0:
        message = 'gateway.client_id must not be a multiple of 1000'
        raise ConfigError(message)
    return gateway


def _reserve(table: _Table) -> Reserve:
    reserve = Reserve(
        contract_id=require_contract_id(
            'strategy.reserve.contract_id', table.value('contract_id', int)
        ),
        hold_weight=table.amount('hold_weight', above_zero=True),
        hold_reserve_weight=table.amount('hold_reserve_weight', above_zero=True),
        out_reserve_weight=table.amount('out_reserve_weight', above_zero=True),
        band=table.amount('band', above_zero=True),
    )
    table.done()
    if (
        reserve.hold_weight + reserve.hold_reserve_weight > 1
        or reserve.out_reserve_weight > 1
        or reserve.band >= 1
    ):
        message = (
            'strategy.reserve: the weights of one signal must add up to 1 at most, '
            'and the band must be below 1'
        )
        raise ConfigError(message)
    return reserve


def _strategy(table: _Table) -> Strategy:
    try:
        frequency = Frequency(table.text('frequency'))
    except ValueError as error:
        message = 'strategy.frequency must be daily or weekly'
        raise ConfigError(message) from error
    strategy = Strategy(
        strategy_id=table.text('id', _NAME),
        contract_id=require_contract_id(
            'strategy.contract_id', table.value('contract_id', int)
        ),
        window=table.whole('window', minimum=1, maximum=_MAX_WINDOW),
        frequency=frequency,
        order_type=table.text('order_type'),
        time_in_force=table.text('time_in_force'),
        reserve=_reserve(table.table('reserve')) if table.has('reserve') else None,
    )
    table.done()
    if strategy.reserve is not None:
        if strategy.reserve.contract_id == strategy.contract_id:
            message = 'strategy.reserve.contract_id must not be the strategy instrument'
            raise ConfigError(message)
        if strategy.frequency is not Frequency.WEEKLY:
            # The days between two weekly checks belong to the follow-up batch.
            message = 'strategy.reserve needs a weekly strategy.frequency'
            raise ConfigError(message)
    if (strategy.order_type, strategy.time_in_force) not in _ORDER_TERMS:
        message = (
            'strategy.order_type and strategy.time_in_force must be one of: '
            + ', '.join(f'{kind} with {force}' for kind, force in sorted(_ORDER_TERMS))
        )
        raise ConfigError(message)
    return strategy


def _limits(table: _Table, instruments: frozenset[int]) -> Limits:
    limits = Limits(
        instruments=instruments,
        per_order_cap=table.amount('per_order_cap'),
        precautionary_limit=table.amount('precautionary_limit'),
        max_orders=require_shares(
            'limits.max_orders', table.value('max_orders', int), minimum=1
        ),
        minimum_trade_value=table.amount('minimum_trade_value'),
        cash_buffer_rate=table.amount('cash_buffer_rate'),
        manual_buy_cap=table.amount('manual_buy_cap'),
    )
    table.done()
    return limits


def _data(table: _Table) -> tuple[int, CheckLimits]:
    years = require_years(table.value('history_years', int))
    limits = CheckLimits(
        largest_daily_move=table.amount('largest_daily_move'),
        rescale_tolerance=table.amount('rescale_tolerance'),
        smallest_overlap=table.whole('smallest_overlap', minimum=1, maximum=10**6),
        largest_dividend_yield=table.amount('largest_dividend_yield'),
        price_tolerance=table.amount('price_tolerance'),
    )
    table.done()
    return years, limits


def _instruments(rows: list[_Table]) -> tuple[Instrument, ...]:
    instruments: list[Instrument] = []
    for row in rows:
        contract_id = require_contract_id(
            'instruments.contract_id', row.value('contract_id', int)
        )
        instruments.append(
            Instrument(
                contract_id,
                row.text('yahoo_symbol', _NAME),
                row.text('nautilus_instrument', _NAME),
            )
        )
        row.done()
    if len({instrument.contract_id for instrument in instruments}) != len(instruments):
        message = 'instruments names one contract id twice'
        raise ConfigError(message)
    return tuple(instruments)


def _check_paper(account: str, gateway: Gateway) -> None:
    """Apply the checks of design section 9.1 that the file alone can answer."""
    if not _PAPER_ID.fullmatch(account):
        message = (
            'in paper mode account.id must be a paper account id: '
            'DU, at most one capital letter, then digits'
        )
        raise ConfigError(message)
    if gateway.port in LIVE_PORTS:
        message = f'in paper mode gateway.port must not be a live port, {gateway.port}'
        raise ConfigError(message)


def _build(root: _Table, base: Path, file_hash: str) -> Config:
    version = root.whole('version', minimum=1, maximum=2**31 - 1)
    try:
        mode = Mode(root.text('mode'))
    except ValueError as error:
        message = 'mode must be paper or live'
        raise ConfigError(message) from error
    account_table = root.table('account')
    account = account_table.text('id', _ACCOUNT)
    label = account_table.text('label', _LABEL)
    account_table.done()
    if label == account.lower():
        message = 'account.label must not be the account id'
        raise ConfigError(message)
    gateway = _gateway(root.table('gateway'))
    if mode is Mode.PAPER:
        _check_paper(account, gateway)
    paths_table = root.table('paths')
    paths = Paths(
        ledger=_path(paths_table, 'ledger', base),
        locks=_path(paths_table, 'locks', base),
        snapshots=_path(paths_table, 'snapshots', base),
        reports=_path(paths_table, 'reports', base),
    )
    paths_table.done()
    instruments = _instruments(root.tables('instruments'))
    strategy = _strategy(root.table('strategy'))
    listed = frozenset(instrument.contract_id for instrument in instruments)
    if strategy.contract_id not in listed:
        message = 'strategy.contract_id is not one of the instruments'
        raise ConfigError(message)
    if strategy.reserve is not None and strategy.reserve.contract_id not in listed:
        message = 'strategy.reserve.contract_id is not one of the instruments'
        raise ConfigError(message)
    capital = root.table('capital')
    capital_cap = capital.amount('cap', above_zero=True)
    capital.done()
    limits = _limits(root.table('limits'), listed)
    timing_table = root.table('timing')
    timing = Timing(
        cutoff_lead=_seconds(timing_table, 'cutoff_lead_seconds'),
        send_margin=_seconds(timing_table, 'send_margin_seconds'),
        # The submitter's port takes a wait of one second to ten minutes.
        acknowledgment_timeout=timedelta(
            seconds=timing_table.whole(
                'acknowledgment_timeout_seconds',
                minimum=1,
                maximum=int(MAX_ACKNOWLEDGMENT_WAIT.total_seconds()),
            )
        ),
    )
    timing_table.done()
    history_years, check_limits = _data(root.table('data'))
    flex = root.table('flex')
    flex_period_days = flex.whole('period_days', minimum=1, maximum=366)
    activity_query_id = flex.optional_query_id()
    flex.done()
    root.done()
    return Config(
        version=version,
        file_hash=file_hash,
        mode=mode,
        account=account,
        label=label,
        gateway=gateway,
        paths=paths,
        instruments=instruments,
        strategy=strategy,
        capital_cap=capital_cap,
        limits=limits,
        timing=timing,
        history_years=history_years,
        check_limits=check_limits,
        flex_period_days=flex_period_days,
        activity_query_id=activity_query_id,
    )


def _read(path: Path) -> tuple[bytes, dict[str, Any]]:
    """Return a configuration file's bytes and its values."""
    try:
        raw = path.read_bytes()
        return raw, tomllib.loads(raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        message = f'the configuration file cannot be read: {type(error).__name__}'
        raise ConfigError(message) from error


@dataclass(frozen=True, slots=True)
class KillConfig:
    """The part of a configuration the kill switch's commands work with."""

    mode: Mode
    account: str
    gateway: Gateway
    paths: Paths
    acknowledgment_timeout: timedelta


def _kill_config(root: _Table, base: Path) -> KillConfig:
    try:
        mode = Mode(root.text('mode'))
    except ValueError as error:
        message = 'mode must be paper or live'
        raise ConfigError(message) from error
    account = root.table('account').text('id', _ACCOUNT)
    gateway = _gateway(root.table('gateway'))
    if mode is Mode.PAPER:
        _check_paper(account, gateway)
    paths_table = root.table('paths')
    paths = Paths(
        ledger=_path(paths_table, 'ledger', base),
        locks=_path(paths_table, 'locks', base),
        snapshots=_path(paths_table, 'snapshots', base),
        reports=_path(paths_table, 'reports', base),
    )
    timeout = root.table('timing').whole(
        'acknowledgment_timeout_seconds',
        minimum=1,
        maximum=int(MAX_ACKNOWLEDGMENT_WAIT.total_seconds()),
    )
    return KillConfig(mode, account, gateway, paths, timedelta(seconds=timeout))


def load_flag_config(path: Path) -> tuple[str, Path]:
    """Read only the account id and the ledger's path.

    This is all it takes to set the kill switch, when the rest of what the
    kill switch needs cannot be read.
    """
    _, values = _read(path)
    try:
        root = _Table('configuration', values)
        account = root.table('account').text('id', _ACCOUNT)
        return account, _path(root.table('paths'), 'ledger', path.resolve().parent)
    except ConfigError:
        raise
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from error


@dataclass(frozen=True, slots=True)
class StatusConfig:
    """The part of a configuration the `status` command reads."""

    mode: Mode
    account: str
    ledger: Path
    locks: Path


def load_status_config(path: Path) -> StatusConfig:
    """Read only the mode, the account id and the paths of the ledger and the locks.

    The Gateway, the timing and everything else are left unread, so a
    mistake there does not hide the account's state.
    """
    _, values = _read(path)
    try:
        root = _Table('configuration', values)
        try:
            mode = Mode(root.text('mode'))
        except ValueError as error:
            message = 'mode must be paper or live'
            raise ConfigError(message) from error
        account = root.table('account').text('id', _ACCOUNT)
        base = path.resolve().parent
        paths = root.table('paths')
        return StatusConfig(
            mode, account, _path(paths, 'ledger', base), _path(paths, 'locks', base)
        )
    except ConfigError:
        raise
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from error


def load_kill_config(path: Path) -> KillConfig:
    """Read from a configuration file only what the kill switch needs.

    The account, the Gateway, the paths and the acknowledgment timeout are
    checked as `load_config` checks them. Everything else in the file is
    left unread, so a mistake in the strategy, the limits or the data
    checks cannot keep the kill switch from being set.
    """
    _, values = _read(path)
    try:
        return _kill_config(_Table('configuration', values), path.resolve().parent)
    except ConfigError:
        raise
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from error


def load_config(path: Path) -> Config:
    """Read and check a configuration file.

    Relative paths in it are taken from the file's own folder. A missing or
    unknown key, a value of the wrong kind and limits that contradict each
    other all raise `ConfigError`.
    """
    raw, values = _read(path)
    try:
        return _build(
            _Table('configuration', values),
            path.resolve().parent,
            hashlib.sha256(raw).hexdigest(),
        )
    except ConfigError:
        raise
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from error


def _git(*arguments: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run git in a folder, in English and without the caller's git variables.

    A `GIT_DIR` or `GIT_WORK_TREE` in the environment would make git answer
    for another repository than the folder's own.
    """
    git = shutil.which('git')
    if git is None:
        message = (
            'git is not on the PATH, so the run cannot tell whether its files '
            'could be committed'
        )
        raise ConfigError(message)
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith('GIT_')
    }
    environment['LC_ALL'] = 'C'
    try:
        return subprocess.run(  # noqa: S603 - git itself, with paths from the owner's configuration
            [git, *arguments],
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=_GIT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f'git could not be asked about a path: {type(error).__name__}'
        raise ConfigError(message) from error


def _existing(path: Path) -> Path:
    """Return the nearest folder that exists at or above a path."""
    folder = path
    while not folder.is_dir():
        if folder.parent == folder:
            break
        folder = folder.parent
    return folder


def unignored_inside_a_working_copy(path: Path) -> bool:
    """Tell whether a path lies in a git working copy that would commit it.

    That is a path the rules do not ignore, or one that is in the index:
    `check-ignore` says of a tracked file that it is not ignored.

    Such a file could be committed, and the repository is public. Only git
    saying that the folder is in no repository gives False for a path
    outside one. Git missing, failing for another reason or not answering
    in time raises `ConfigError`: a check that cannot run does not pass.
    """
    folder = _existing(path)
    inside = _git('rev-parse', '--is-inside-work-tree', cwd=folder)
    answer = inside.stdout.strip()
    if inside.returncode != 0:
        if _NO_REPOSITORY in inside.stderr:
            return False
        message = f'git could not say whether a path is in a working copy (status {inside.returncode})'
        raise ConfigError(message)
    if answer != 'true':
        # Inside a repository's own `.git` folder: nothing there is committed.
        return False
    ignored = _git('check-ignore', '--quiet', '--', str(path), cwd=folder)
    if ignored.returncode not in {0, 1}:
        message = (
            f'git could not say whether a path is ignored (status {ignored.returncode})'
        )
        raise ConfigError(message)
    return ignored.returncode == 1


def check_paths_are_private(
    config_file: Path, config: Config | KillConfig, *, scheduled: bool = False
) -> None:
    """Refuse a configuration, ledger, lock, snapshot or report path git could commit.

    The files the run writes beside the named ones are asked about too:
    SQLite's journal, and a snapshot while it is being written. `scheduled`
    adds the files of the scheduled tick, which only that tick writes, so
    that no other command refuses a configuration for them. The files whose
    names hold the account id are asked about by those names: git calls a file
    in its index not ignored, whatever the rules say of its kind.
    """
    paths, account = config.paths, config.account
    ticks = (
        [
            tick_lock_path(paths.locks, account),
            former_attempts_path(paths.locks, account),
        ]
        if scheduled
        else []
    )
    state = attempts_path(paths.ledger, account)
    waits = waits_path(paths.ledger, account)
    states = (
        [
            candidate
            for file in (state, waits)
            for candidate in (file, file.with_name(f'.{file.name}.y.partial'))
        ]
        if scheduled
        else []
    )
    log = [paths.reports / 'scheduled.log'] if scheduled else []
    named = {
        'the configuration file': [config_file.resolve()],
        'paths.ledger': [
            paths.ledger,
            paths.ledger.with_name(f'{paths.ledger.name}-journal'),
            *states,
        ],
        'paths.locks': [lock_path(paths.locks, account), *ticks],
        'paths.snapshots': [
            paths.snapshots / 'x.parquet',
            paths.snapshots / '.writing-x.tmp',
        ],
        'paths.reports': [paths.reports / 'x.md', *log],
    }
    for name, candidates in named.items():
        if any(unignored_inside_a_working_copy(path) for path in candidates):
            message = (
                f'{name}, or a file the run writes beside it, is inside a git '
                'working copy that does not ignore it or already tracks it; move '
                'it, add its folder to .gitignore, or take it out of the index '
                'with `git rm --cached`'
            )
            raise ConfigError(message)
