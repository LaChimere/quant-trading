"""A simulated submitter behind the `Submitter` port (design sections 4.9 and 11, layer 2).

It takes the place of the Nautilus node and of IB behind it: an order it
acknowledges appears in the simulated IB's open orders, in the same state file
the simulated broker reads. It applies the port's own rules through `Session`,
and the node's order-value limit as the tests of the real node show it. It
differs from the real node in three ways: an acknowledgment always carries a
permanent id, never a bare order id; the cutoff is asked once, where the real
node asks again in its own thread; and nothing of Nautilus runs. What
becomes of an order is scripted in the state file, so a test can prepare a
rejection, a missing answer or a crash for a run that is a process of its own.
All values are invented.
"""

import os
import signal
from dataclasses import replace
from typing import NoReturn
lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from decimal import Decimal
lazy from pathlib import Path

from quant_trading.broker.port import BrokerExecution, BrokerOrder
from quant_trading.common.records import IbIds, OrderType, TimeInForce
from quant_trading.orders.planning import Side
from quant_trading.submit.port import (
    Outcome,
    Session,
    SubmitResult,
    SubmitterError,
)
from tests.simulation.broker import START_NODE, STOP_NODE, SimulatedIb, load, save
lazy from quant_trading.submit.port import NodeStart, SubmittableOrder

ACKNOWLEDGE = 'acknowledge'
"""IB lists the order as `PreSubmitted` and the node reports the acknowledgment."""
HOLD_INACTIVE = 'hold_inactive'
"""IB holds the order as `Inactive`; the node reports a rejection (section 4.1)."""
REJECT = 'reject'
"""IB does not take the order; the node reports a rejection."""
NO_ANSWER_LISTED = 'no_answer_listed'
"""IB took the order, and the node heard nothing within the timeout."""
NO_ANSWER_LOST = 'no_answer_lost'
"""The order never reached IB, and the node heard nothing within the timeout."""
DENY = 'deny'
"""The node's risk engine denies the order; nothing reaches IB."""
RAISE = 'raise'
"""The submitter fails with an error of its own once IB has taken the order."""
CRASH_BEFORE_SENDING = 'crash_before_sending'
"""The process is killed before the order leaves."""
CRASH_AFTER_SENDING = 'crash_after_sending'
"""The process is killed once IB has taken the order."""
ANSWERS = frozenset(
    {
        ACKNOWLEDGE,
        HOLD_INACTIVE,
        REJECT,
        NO_ANSWER_LISTED,
        NO_ANSWER_LOST,
        CRASH_BEFORE_SENDING,
        CRASH_AFTER_SENDING,
        DENY,
        RAISE,
    }
)
FIRST_PERM_ID = 900001
_LISTED = {
    ACKNOWLEDGE: 'PreSubmitted',
    NO_ANSWER_LISTED: 'PreSubmitted',
    CRASH_AFTER_SENDING: 'PreSubmitted',
    RAISE: 'PreSubmitted',
    HOLD_INACTIVE: 'Inactive',
}
"""IB's status for the answers after which IB lists the order as open."""
_IB_ORDER_TYPES = {
    OrderType.MARKET: 'MKT',
    OrderType.LIMIT: 'LMT',
    OrderType.MARKET_ON_CLOSE: 'MOC',
    OrderType.LIMIT_ON_CLOSE: 'LOC',
}
_IB_TIMES_IN_FORCE = {TimeInForce.OPENING_AUCTION: 'OPG', TimeInForce.DAY: 'DAY'}
_NO_ANSWER = 'no answer from the node within the acknowledgment timeout'
_REJECTED = 'the node reported OrderRejected before an acknowledgment'
_DENIED = 'Nautilus denied the order: NOTIONAL_EXCEEDS_MAX_PER_ORDER'


def _kill_this_process() -> NoReturn:
    """End the process as SIGKILL does: at once, with nothing cleaned up."""
    os.kill(os.getpid(), signal.SIGKILL)
    raise SystemExit(137)


class SimulatedSubmitter:
    """The `Submitter` port over the simulated IB's state file."""

    def __init__(
        self,
        path: Path,
        account: str,
        *,
        client_id: int,
        now: Callable[[], datetime],
        kill: Callable[[], NoReturn] = _kill_this_process,
    ) -> None:
        """Remember the state file, the account and the client id orders go under."""
        self._path = path
        self._account = account
        self._client_id = client_id
        self._now = now
        self._kill = kill
        self._session: Session | None = None

    def start(self, start: NodeStart) -> None:
        """Start for one batch, as the node connects, and refuse as it would."""
        if self._session is not None:
            message = 'the submitter was already started'
            raise SubmitterError(message)
        session = Session(start)
        state = load(self._path)
        if START_NODE in state.failing or state.managed_accounts != [self._account]:
            message = 'the node did not start: running it failed (RuntimeError)'
            raise SubmitterError(message)
        self._session = session

    def stop(self) -> None:
        """End the simulated node; open orders stay as they are.

        As with the real submitter, a stopped one can be started again. It
        fails as the real one does when the state file says `stop_node`.
        """
        was_started, self._session = self._session is not None, None
        if was_started and STOP_NODE in load(self._path).failing:
            message = 'the node did not stop in time'
            raise SubmitterError(message)

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Send one order to the simulated IB and report as the node would."""
        session = self._session
        if session is None:
            message = 'the submitter is not started'
            raise SubmitterError(message)
        return session.send(
            order,
            now=self._now(),
            hand_over=lambda: self._send(order, session.start),
        )

    def _send(self, order: SubmittableOrder, start: NodeStart) -> SubmitResult:
        """Do what the script says for one order that passed the port's rules."""
        placed = order.order
        price = order.terms.limit_price or start.prices[placed.contract_id]
        value = placed.quantity * price
        if value > start.max_notional_per_order:
            return SubmitResult(Outcome.DENIED, None, _DENIED)
        state = load(self._path)
        answer = state.submissions.get(order.client_order_id, ACKNOWLEDGE)
        if answer not in ANSWERS:
            message = f'{answer!r} is not an answer of the simulated submitter'
            raise ValueError(message)
        if answer == CRASH_BEFORE_SENDING:
            self._kill()
        if answer == DENY:
            return SubmitResult(Outcome.DENIED, None, _DENIED)
        ids: IbIds | None = None
        if answer in _LISTED:
            listed = self._listed(state, order, _LISTED[answer])
            state.open_orders.append(listed)
            save(state, self._path)
            ids = IbIds(self._client_id, f'PERM-{listed.perm_id}')
        if answer == CRASH_AFTER_SENDING:
            self._kill()
        if answer == RAISE:
            message = 'the simulated submitter failed after sending'
            raise RuntimeError(message)
        if answer == ACKNOWLEDGE:
            return SubmitResult(Outcome.ACKNOWLEDGED, ids, '')
        note = _REJECTED if answer in {REJECT, HOLD_INACTIVE} else _NO_ANSWER
        return SubmitResult(Outcome.UNKNOWN, None, note)

    def _listed(
        self, state: SimulatedIb, order: SubmittableOrder, status: str
    ) -> BrokerOrder:
        """Build the order as the simulated IB lists it, under ids not used before."""
        known = [*state.open_orders, *state.completed_orders]
        return BrokerOrder(
            order_ref=order.client_order_id,
            perm_id=max([FIRST_PERM_ID - 1, *(held.perm_id for held in known)]) + 1,
            order_id=max(
                [
                    0,
                    *(
                        held.order_id
                        for held in known
                        if held.client_id == self._client_id
                    ),
                ]
            )
            + 1,
            client_id=self._client_id,
            contract_id=order.order.contract_id,
            side=order.order.side,
            quantity=order.order.quantity,
            order_type=_IB_ORDER_TYPES[OrderType(order.terms.order_type)],
            time_in_force=_IB_TIMES_IN_FORCE[TimeInForce(order.terms.time_in_force)],
            status=status,
            filled_quantity=0,
        )


def fill(
    state: SimulatedIb,
    order_ref: str,
    *,
    price: Decimal,
    at: datetime,
    execution_id: str,
) -> None:
    """Fill an open order whole, as the simulated IB's records would then show it.

    The order moves to the completed orders, one execution is added, and the
    position and the cash change by it. The net value is left alone.
    """
    (order,) = [held for held in state.open_orders if held.order_ref == order_ref]
    state.open_orders.remove(order)
    state.completed_orders.append(
        replace(order, status='Filled', filled_quantity=order.quantity)
    )
    state.executions.append(
        BrokerExecution(
            execution_id=execution_id,
            order_ref=order_ref,
            perm_id=order.perm_id,
            order_id=order.order_id,
            client_id=order.client_id,
            contract_id=order.contract_id,
            side=order.side,
            quantity=order.quantity,
            cumulative_quantity=order.quantity,
            price=price,
            at=at,
        )
    )
    signed = order.quantity if order.side is Side.BUY else -order.quantity
    held = state.positions.get(order.contract_id, 0)
    state.positions[order.contract_id] = held + signed
    state.summary = replace(
        state.summary, total_cash=state.summary.total_cash - signed * price
    )


def end_unfilled(state: SimulatedIb, order_ref: str, *, status: str) -> None:
    """Move an open order to the completed ones with nothing filled.

    `status` is IB's own word, such as `Cancelled` for an order whose time in
    force ended or that was taken back.
    """
    (order,) = [held for held in state.open_orders if held.order_ref == order_ref]
    state.open_orders.remove(order)
    state.completed_orders.append(replace(order, status=status, filled_quantity=0))
