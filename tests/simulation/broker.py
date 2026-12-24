"""A simulated IB behind the `Broker` port (design sections 4.8 and 11, layer 2).

Its state is one JSON file, so it outlives the process that reads it and
another process can change it between two reads, as IB's records change
between two runs. Every read loads the file again. The state encodes our
reading of IB; when a paper test contradicts it, it is corrected first.
All values in it are invented.
"""

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from quant_trading.broker.hours import HoursError, TradingHours, parse_hours
from quant_trading.broker.port import (
    AccountSummary,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
    require_years,
)
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side

CONNECT = 'connect'
START_NODE = 'start_node'
STOP_NODE = 'stop_node'
LIST_ORDERS = 'listed_orders'
CANCEL = 'cancel'
"""In `failing`: the simulated submitter's node does not start."""
READS = frozenset(
    {
        'account_summary',
        'positions',
        'open_orders',
        'completed_orders',
        'executions',
        'daily_bars',
        'trading_hours',
    }
)


@dataclass(frozen=True, slots=True)
class HoursText:
    """An instrument's hours as IB writes them, read by the program's own parser."""

    time_zone: str
    liquid_hours: str
    trading_hours: str


@dataclass(slots=True)
class SimulatedIb:
    """Everything the simulated IB holds. A test or a simulated submitter edits it."""

    managed_accounts: list[str]
    summary: AccountSummary
    positions: dict[int, int] = field(default_factory=dict[int, int])
    """Per contract id; a zero stands for a closed position that IB still sends."""
    open_orders: list[BrokerOrder] = field(default_factory=list[BrokerOrder])
    completed_orders: list[BrokerOrder] = field(default_factory=list[BrokerOrder])
    executions: list[BrokerExecution] = field(default_factory=list[BrokerExecution])
    bars: dict[tuple[int, Series], list[Bar]] = field(
        default_factory=dict[tuple[int, Series], list[Bar]]
    )
    hours: dict[int, HoursText] = field(default_factory=dict[int, HoursText])
    failing: set[str] = field(default_factory=set[str])
    """What does not work: reads from `READS`, `connect`, `start_node`, `stop_node`, or the
    simulated canceller's `listed_orders` and `cancel`."""
    submissions: dict[str, str] = field(default_factory=dict[str, str])
    """Per client order id, what becomes of the order when the simulated
    submitter sends it; an order that is not named is acknowledged."""
    cancellations: dict[str, str] = field(default_factory=dict[str, str])
    """Per client order id, what becomes of a cancel the simulated canceller
    sends for it; an order that is not named is cancelled."""
    cancels_received: list[str] = field(default_factory=list[str])
    """The `orderRef` of every cancel the simulated IB was sent, in order."""


def _plain(value: object) -> object:
    """Turn a decimal, a time or a day into text that reads back exactly."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    message = f'cannot store {value!r}'
    raise TypeError(message)


class StateError(ValueError):
    """A state file that does not hold what `save` writes."""


def _count(kept: dict[str, Any], name: str) -> int:
    """Return a stored whole number, refusing a fraction, a yes-or-no and text."""
    value = kept[name]
    if type(value) is not int:
        message = f'{name} must be stored as a whole number, got {value!r}'
        raise StateError(message)
    return value


def _text(kept: dict[str, Any], name: str) -> str:
    """Return a stored text."""
    value = kept[name]
    if type(value) is not str:
        message = f'{name} must be stored as text, got {value!r}'
        raise StateError(message)
    return value


def _decimal(kept: dict[str, Any], name: str) -> Decimal:
    """Return a stored decimal, which must be text: a JSON number would be a float."""
    try:
        value = Decimal(_text(kept, name))
    except ArithmeticError:
        value = Decimal('NaN')
    if not value.is_finite():
        message = f'{name} must be stored as a decimal in text, got {kept[name]!r}'
        raise StateError(message)
    return value


def _order(kept: dict[str, Any]) -> BrokerOrder:
    """Rebuild an order from its stored form."""
    filled = (
        None if kept['filled_quantity'] is None else _count(kept, 'filled_quantity')
    )
    return BrokerOrder(
        order_ref=_text(kept, 'order_ref'),
        perm_id=_count(kept, 'perm_id'),
        order_id=_count(kept, 'order_id'),
        client_id=_count(kept, 'client_id'),
        contract_id=_count(kept, 'contract_id'),
        side=Side(kept['side']),
        quantity=_count(kept, 'quantity'),
        order_type=_text(kept, 'order_type'),
        time_in_force=_text(kept, 'time_in_force'),
        status=_text(kept, 'status'),
        filled_quantity=filled,
    )


def _execution(kept: dict[str, Any]) -> BrokerExecution:
    """Rebuild an execution from its stored form."""
    at = datetime.fromisoformat(_text(kept, 'at'))
    if at.utcoffset() is None:
        message = f'at must be stored with a time zone, got {kept["at"]!r}'
        raise StateError(message)
    return BrokerExecution(
        execution_id=_text(kept, 'execution_id'),
        order_ref=_text(kept, 'order_ref'),
        perm_id=_count(kept, 'perm_id'),
        order_id=_count(kept, 'order_id'),
        client_id=_count(kept, 'client_id'),
        contract_id=_count(kept, 'contract_id'),
        side=Side(kept['side']),
        quantity=_count(kept, 'quantity'),
        cumulative_quantity=_count(kept, 'cumulative_quantity'),
        price=_decimal(kept, 'price'),
        at=at,
    )


def _bar(kept: dict[str, Any]) -> Bar:
    """Rebuild a bar from its stored form."""
    return Bar(
        date.fromisoformat(_text(kept, 'day')),
        _decimal(kept, 'open'),
        _decimal(kept, 'high'),
        _decimal(kept, 'low'),
        _decimal(kept, 'close'),
    )


def _summary(kept: dict[str, Any]) -> AccountSummary:
    """Rebuild the account's figures from their stored form."""
    account_type = None if kept['account_type'] is None else _text(kept, 'account_type')
    return AccountSummary(
        account_type=account_type,
        currency=_text(kept, 'currency'),
        net_liquidation=_decimal(kept, 'net_liquidation'),
        total_cash=_decimal(kept, 'total_cash'),
        settled_cash=(
            None if kept['settled_cash'] is None else _decimal(kept, 'settled_cash')
        ),
    )


def _failing(names: object) -> set[str]:
    """Return the reads that fail, refusing a name that is no read."""
    failing = set[str](cast('list[str]', names)) if isinstance(names, list) else None
    known = READS | {CONNECT, START_NODE, STOP_NODE, LIST_ORDERS, CANCEL}
    if failing is None or not failing <= known:
        message = f'failing must list names of {sorted(known)}, got {names!r}'
        raise StateError(message)
    return failing


def _script(name: str, kept: object) -> dict[str, str]:
    """Return scripted answers, which must be text by text."""
    answers = cast('dict[object, object]', kept) if isinstance(kept, dict) else None
    if answers is None or not all(
        type(key) is str and type(answer) is str for key, answer in answers.items()
    ):
        message = f'{name} must map client order ids to answers, got {kept!r}'
        raise StateError(message)
    return cast('dict[str, str]', answers)


def _references(kept: object) -> list[str]:
    """Return the cancels received, which must be a list of texts."""
    listed = cast('list[object]', kept) if isinstance(kept, list) else None
    if listed is None or not all(type(entry) is str for entry in listed):
        message = f'cancels_received must list order references, got {kept!r}'
        raise StateError(message)
    return cast('list[str]', listed)


def save(state: SimulatedIb, path: Path) -> None:
    """Write the state, replacing the file in one step."""
    kept: dict[str, Any] = {
        'managed_accounts': state.managed_accounts,
        'summary': asdict(state.summary),
        'positions': {str(key): shares for key, shares in state.positions.items()},
        'open_orders': [asdict(order) for order in state.open_orders],
        'completed_orders': [asdict(order) for order in state.completed_orders],
        'executions': [asdict(execution) for execution in state.executions],
        'bars': {
            f'{contract_id}/{series.value}': [asdict(bar) for bar in bars]
            for (contract_id, series), bars in state.bars.items()
        },
        'hours': {str(key): asdict(text) for key, text in state.hours.items()},
        'failing': sorted(_failing(sorted(state.failing))),
        'submissions': _script('submissions', state.submissions),
        'cancellations': _script('cancellations', state.cancellations),
        'cancels_received': _references(state.cancels_received),
    }
    text = json.dumps(kept, indent=2, default=_plain)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    with os.fdopen(handle, 'w', encoding='utf-8') as file:
        file.write(text + '\n')
    Path(temporary).replace(path)


def load(path: Path) -> SimulatedIb:
    """Read the state back as it was saved."""
    kept = json.loads(path.read_text(encoding='utf-8'))
    bars: dict[tuple[int, Series], list[Bar]] = {}
    for key, rows in kept['bars'].items():
        contract_id, _, series = key.partition('/')
        bars[int(contract_id), Series(series)] = [_bar(row) for row in rows]
    return SimulatedIb(
        managed_accounts=kept['managed_accounts'],
        summary=_summary(kept['summary']),
        positions={
            int(key): _count(kept['positions'], key) for key in kept['positions']
        },
        open_orders=[_order(order) for order in kept['open_orders']],
        completed_orders=[_order(order) for order in kept['completed_orders']],
        executions=[_execution(execution) for execution in kept['executions']],
        bars=bars,
        hours={int(key): HoursText(**text) for key, text in kept['hours'].items()},
        failing=_failing(kept['failing']),
        submissions=_script('submissions', kept['submissions']),
        cancellations=_script('cancellations', kept['cancellations']),
        cancels_received=_references(kept['cancels_received']),
    )


class SimulatedBroker:
    """The `Broker` port over a state file, with the checks the real one makes."""

    def __init__(self, path: Path, account: str) -> None:
        """Remember the state file and the account the run is bound to."""
        self._path = path
        self._account = account
        self._connected = False

    def _state(self, read: str) -> SimulatedIb:
        """Load the state for one read, failing as the real broker fails."""
        if read != CONNECT and not self._connected:
            message = f'not connected to IB; cannot read {read}'
            raise BrokerError(message)
        state = load(self._path)
        if read in state.failing:
            message = f'IB did not answer the request for {read} in time'
            raise BrokerError(message)
        return state

    def closed_port(self) -> str:
        """Say what is on the simulated port; the state file is always there."""
        return ''

    def connect(self) -> None:
        """Connect, and refuse unless the simulated IB manages exactly the account."""
        if self._connected:
            message = 'already connected to IB'
            raise BrokerError(message)
        managed = self._state(CONNECT).managed_accounts
        if managed != [self._account]:
            message = (
                f'IB manages {len(managed)} account(s) and they are not exactly '
                'the configured one'
            )
            raise BrokerError(message)
        self._connected = True

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        self._connected = False

    def account_summary(self) -> AccountSummary:
        """Return the account's figures."""
        return self._state('account_summary').summary

    def positions(self) -> dict[int, int]:
        """Return the shares held per contract id, zero positions left out."""
        held = self._state('positions').positions
        return {key: shares for key, shares in sorted(held.items()) if shares}

    def open_orders(self) -> list[BrokerOrder]:
        """Return every open order, in any status."""
        return self._state('open_orders').open_orders

    def completed_orders(self) -> list[BrokerOrder]:
        """Return the completed orders the simulated IB still lists."""
        return self._state('completed_orders').completed_orders

    def executions(self) -> list[BrokerExecution]:
        """Return the executions the simulated IB reports."""
        return self._state('executions').executions

    def daily_bars(self, contract_id: int, series: Series, *, years: int) -> list[Bar]:
        """Return the whole stored series; `years` is checked and not applied.

        A contract is known when the state holds hours for it, as the real
        broker asks for the contract's details before its bars.
        """
        require_years(years)
        state = self._state('daily_bars')
        if contract_id not in state.hours:
            message = f'IB does not know contract {contract_id} as one contract'
            raise BrokerError(message)
        bars = state.bars.get((contract_id, series))
        if not bars:
            message = 'IB returned no bars'
            raise BrokerError(message)
        return bars

    def trading_hours(self, contract_id: int) -> TradingHours:
        """Read the stored hours text with the program's own parser."""
        text = self._state('trading_hours').hours.get(contract_id)
        if text is None:
            message = f'IB does not know contract {contract_id} as one contract'
            raise BrokerError(message)
        try:
            return parse_hours(text.time_zone, text.liquid_hours, text.trading_hours)
        except HoursError as error:
            message = f'IB reports trading hours the program cannot read: {error}'
            raise BrokerError(message) from None
