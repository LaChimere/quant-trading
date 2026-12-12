"""Stand-ins for the submitter, yfinance and the clock, for the end-to-end tests.

They keep their state in files of one folder beside the simulated IB's, so a
test can change it between two runs of the command and a run that is ended
half-way leaves it behind. The submitter here is private to these tests; the
shared one comes with the Nautilus node (design section 4.5).
"""

import dataclasses
import json
import os
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any
lazy from pathlib import Path

from quant_trading.broker.port import BrokerExecution, BrokerOrder
from quant_trading.data.checks import Yahoo
from quant_trading.ledger.store import IbIds, NewOrder, OrderType, TimeInForce
from quant_trading.orders.planning import Side
from quant_trading.run.ports import (
    NodeStart,
    SubmitOutcome,
    SubmitResult,
    SubmitterError,
)
from tests.simulation.broker import load, save

IB_STATE = 'ib.json'
CLOCK = 'clock.txt'
YAHOO = 'yahoo.json'
CONTROL = 'control.json'
SENT = 'sent.jsonl'
CRASH_STATUS = 70
PAUSED, RESUME = 'paused', 'resume'
_PAUSE_SECONDS = 60
"""The exit status of a run that the control file ends half-way."""
_FIRST_PERM_ID = 900_000
_IB_TYPES = {
    (OrderType.MARKET, TimeInForce.OPENING_AUCTION): ('MKT', 'OPG'),
    (OrderType.MARKET, TimeInForce.DAY): ('MKT', 'DAY'),
    (OrderType.MARKET_ON_CLOSE, TimeInForce.DAY): ('MOC', 'DAY'),
}


class FileClock:
    """A clock a test sets by writing a time to a file."""

    def __init__(self, folder: Path) -> None:
        self._path = folder / CLOCK

    def now(self) -> datetime:
        """Return the time the file holds."""
        return datetime.fromisoformat(self._path.read_text(encoding='utf-8').strip())


class FileYahoo:
    """yfinance's answers from a file; a symbol the file lacks is no answer."""

    def __init__(self, folder: Path) -> None:
        self._path = folder / YAHOO

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Return what the file holds for a symbol between two days."""
        if not self._path.exists():
            return None
        kept = json.loads(self._path.read_text(encoding='utf-8')).get(symbol)
        if kept is None:
            return None
        closes = {
            date.fromisoformat(day): Decimal(text)
            for day, text in kept['closes'].items()
        }
        return Yahoo(
            closes={
                day: close for day, close in closes.items() if first <= day <= last
            },
            dividend_days=frozenset(
                date.fromisoformat(day) for day in kept['dividend_days']
            ),
            split_factors={
                date.fromisoformat(day): Decimal(text)
                for day, text in kept['split_factors'].items()
            },
        )


def read_control(folder: Path) -> dict[str, Any]:
    """Return what a test asked the submitter to do, if anything."""
    path = folder / CONTROL
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def sent_orders(folder: Path) -> list[dict[str, Any]]:
    """Return every order that reached the simulated IB, in the order sent."""
    path = folder / SENT
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


class SimulatedSubmitter:
    """Put orders into the simulated IB's open-order list, as the node would.

    The control file can make it fail to start, deny or lose an order, or
    end the process just before or just after an order reaches IB.
    """

    def __init__(self, folder: Path, client_id: int) -> None:
        self._folder = folder
        self._client_id = client_id
        self._start: NodeStart | None = None
        self._calls = 0

    def start(self, start: NodeStart) -> None:
        """Start for one batch, unless the control file says the node fails."""
        if read_control(self._folder).get('start_fails'):
            message = 'the node did not start'
            raise SubmitterError(message)
        self._start = start

    def _asked(self, key: str) -> object:
        """Return a control value if it applies to this call."""
        control = read_control(self._folder)
        if control.get('on_call', self._calls) != self._calls:
            return None
        return control.get(key)

    def _reach_ib(self, order: NewOrder) -> IbIds:
        """Add the order to IB's open orders and note that it was sent."""
        path = self._folder / IB_STATE
        state = load(path)
        known = [*state.open_orders, *state.completed_orders]
        perm_id = _FIRST_PERM_ID + len(known) + 1
        order_type, time_in_force = _IB_TYPES[
            order.terms.order_type, order.terms.time_in_force
        ]
        state.open_orders.append(
            BrokerOrder(
                order_ref=order.client_order_id,
                perm_id=perm_id,
                order_id=len(known) + 1,
                client_id=self._client_id,
                contract_id=order.order.contract_id,
                side=order.order.side,
                quantity=order.order.quantity,
                order_type=order_type,
                time_in_force=time_in_force,
                status='PreSubmitted',
                filled_quantity=0,
            )
        )
        save(state, path)
        line: dict[str, object] = {
            'ref': order.client_order_id,
            'side': order.order.side.value,
            'contract': order.order.contract_id,
            'quantity': order.order.quantity,
            'at': FileClock(self._folder).now().isoformat(),
            'held': state.positions.get(order.order.contract_id, 0),
        }
        with (self._folder / SENT).open('a', encoding='utf-8') as file:
            file.write(json.dumps(line) + '\n')
        return IbIds(self._client_id, f'PERM-{perm_id}')

    def _instead(self, outcome: object) -> SubmitResult | None:
        """Return what the control file asks for in place of sending, if anything."""
        if outcome == 'raises':
            message = 'the node lost its connection'
            raise SubmitterError(message)
        if outcome == 'breaks':
            message = 'an error the port does not name'
            raise RuntimeError(message)
        answers = {
            'not_sent': SubmitResult(SubmitOutcome.NOT_SENT, note='held back'),
            'denied': SubmitResult(SubmitOutcome.DENIED, note='denied by the node'),
            'rejected': SubmitResult(SubmitOutcome.UNKNOWN, note='rejected, no code'),
        }
        return answers.get(str(outcome))

    def _refused(self, order: NewOrder, start: NodeStart) -> SubmitResult | None:
        """Return the node's own refusal of an order, if it refuses."""
        if start.kill_switch_is_set() or FileClock(self._folder).now() >= start.cutoff:
            return SubmitResult(SubmitOutcome.NOT_SENT, note='not sent')
        price = start.prices.get(order.order.contract_id)
        if price is None:
            return SubmitResult(SubmitOutcome.DENIED, note='no price for the order')
        if order.order.quantity * price > start.max_notional_per_order:
            return SubmitResult(SubmitOutcome.DENIED, note='above the notional limit')
        return None

    def submit(self, order: NewOrder) -> SubmitResult:
        """Send one order, or do what the control file asks instead."""
        start = self._start
        if start is None:
            message = 'the node is not started'
            raise SubmitterError(message)
        self._calls += 1
        if self._asked('crash') == 'before_send':
            os._exit(CRASH_STATUS)
        outcome = self._asked('outcome')
        instead = self._refused(order, start) or self._instead(outcome)
        if instead is not None:
            return instead
        ids = self._reach_ib(order)
        if self._asked('crash') == 'after_send':
            os._exit(CRASH_STATUS)
        if outcome == 'lost':
            return SubmitResult(SubmitOutcome.UNKNOWN, note='no acknowledgment in time')
        if self._asked('pause'):
            self._pause()
        return SubmitResult(SubmitOutcome.ACKNOWLEDGED, ids)

    def _pause(self) -> None:
        """Wait, after an order was acknowledged, until the test says to go on."""
        (self._folder / PAUSED).touch()
        deadline = time.monotonic() + _PAUSE_SECONDS
        while not (self._folder / RESUME).exists():
            if time.monotonic() > deadline:
                os._exit(CRASH_STATUS)
            time.sleep(0.02)

    def stop(self) -> None:
        """Forget the batch, unless the control file says stopping fails."""
        self._start = None
        if read_control(self._folder).get('stop_fails'):
            message = 'the node did not stop'
            raise SubmitterError(message)


def run_auction(
    folder: Path,
    *,
    at: datetime,
    price: Decimal,
    fills: dict[str, int] | None = None,
) -> None:
    """Let the simulated IB finish every open order, as an opening auction does.

    An order fills in full unless `fills` names fewer shares for its
    reference; what does not fill is cancelled by IB. Positions and cash
    follow the fills. A completed order carries no client id, which is the
    less helpful of the two things IB may do (design section 4.7).
    """
    path = folder / IB_STATE
    state = load(path)
    cash = state.summary.total_cash
    for order in state.open_orders:
        filled = (fills or {}).get(order.order_ref, order.quantity)
        sign = 1 if order.side is Side.BUY else -1
        if filled:
            state.executions.append(
                BrokerExecution(
                    execution_id=f'0000e0d5.{order.perm_id:08x}.01.01',
                    order_ref=order.order_ref,
                    perm_id=order.perm_id,
                    order_id=order.order_id,
                    client_id=order.client_id,
                    contract_id=order.contract_id,
                    side=order.side,
                    quantity=filled,
                    cumulative_quantity=filled,
                    price=price,
                    at=at,
                )
            )
            held = state.positions.get(order.contract_id, 0) + sign * filled
            state.positions[order.contract_id] = held
            cash -= sign * filled * price
        status = 'Filled' if filled == order.quantity else 'Cancelled'
        state.completed_orders.append(
            dataclasses.replace(
                order, status=status, filled_quantity=filled, client_id=0
            )
        )
    state.open_orders = []
    state.summary = dataclasses.replace(state.summary, total_cash=cash)
    save(state, path)
