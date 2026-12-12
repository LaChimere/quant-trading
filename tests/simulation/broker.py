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
from typing import Any

from quant_trading.broker.hours import HoursError, TradingHours, parse_hours
from quant_trading.broker.port import (
    AccountSummary,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
)
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side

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
    """The reads IB does not answer, by method name; `connect` is one of them."""


def _plain(value: object) -> object:
    """Turn a decimal, a time or a day into text that reads back exactly."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    message = f'cannot store {value!r}'
    raise TypeError(message)


def _order(kept: dict[str, Any]) -> BrokerOrder:
    """Rebuild an order from its stored form."""
    return BrokerOrder(
        order_ref=kept['order_ref'],
        perm_id=kept['perm_id'],
        order_id=kept['order_id'],
        client_id=kept['client_id'],
        contract_id=kept['contract_id'],
        side=Side(kept['side']),
        quantity=kept['quantity'],
        order_type=kept['order_type'],
        time_in_force=kept['time_in_force'],
        status=kept['status'],
        filled_quantity=kept['filled_quantity'],
    )


def _execution(kept: dict[str, Any]) -> BrokerExecution:
    """Rebuild an execution from its stored form."""
    return BrokerExecution(
        execution_id=kept['execution_id'],
        order_ref=kept['order_ref'],
        perm_id=kept['perm_id'],
        order_id=kept['order_id'],
        client_id=kept['client_id'],
        contract_id=kept['contract_id'],
        side=Side(kept['side']),
        quantity=kept['quantity'],
        cumulative_quantity=kept['cumulative_quantity'],
        price=Decimal(kept['price']),
        at=datetime.fromisoformat(kept['at']),
    )


def _bar(kept: dict[str, str]) -> Bar:
    """Rebuild a bar from its stored form."""
    return Bar(
        date.fromisoformat(kept['day']),
        Decimal(kept['open']),
        Decimal(kept['high']),
        Decimal(kept['low']),
        Decimal(kept['close']),
    )


def _summary(kept: dict[str, Any]) -> AccountSummary:
    """Rebuild the account's figures from their stored form."""
    return AccountSummary(
        account_type=kept['account_type'],
        currency=kept['currency'],
        net_liquidation=Decimal(kept['net_liquidation']),
        total_cash=Decimal(kept['total_cash']),
        settled_cash=Decimal(kept['settled_cash']),
    )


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
        'failing': sorted(state.failing),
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
        positions={int(key): shares for key, shares in kept['positions'].items()},
        open_orders=[_order(order) for order in kept['open_orders']],
        completed_orders=[_order(order) for order in kept['completed_orders']],
        executions=[_execution(execution) for execution in kept['executions']],
        bars=bars,
        hours={int(key): HoursText(**text) for key, text in kept['hours'].items()},
        failing=set(kept['failing']),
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
        if read != 'connect' and not self._connected:
            message = f'not connected to IB; cannot read {read}'
            raise BrokerError(message)
        state = load(self._path)
        if read in state.failing:
            message = f'IB did not answer the request for {read} in time'
            raise BrokerError(message)
        return state

    def connect(self) -> None:
        """Connect, and refuse unless the simulated IB manages exactly the account."""
        if self._connected:
            message = 'already connected to IB'
            raise BrokerError(message)
        managed = self._state('connect').managed_accounts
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
        """Return the whole stored series; `years` is checked and not applied."""
        if type(years) is not int or years < 1:
            message = 'years must be a whole number from 1 up'
            raise ValueError(message)
        bars = self._state('daily_bars').bars.get((contract_id, series))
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
