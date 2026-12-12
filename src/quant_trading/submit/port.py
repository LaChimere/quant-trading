"""The `Submitter` port: how the run hands a batch's orders to IB (design 4.5, 4.7, 4.9).

The run reaches the Nautilus node only through this interface, so that a test
can hand it a simulated submitter. Nothing here imports Nautilus. The run
decides the order of sending; a submitter takes one order at a time and says
what became of it. `Session` holds the rules every submitter applies before an
order leaves the process, so the simulated one refuses exactly what the real
one refuses.
"""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Protocol
lazy from collections.abc import Callable, Mapping
lazy from datetime import datetime
lazy from decimal import Decimal

from quant_trading.common.checks import require_amount, require_contract_id
from quant_trading.common.records import OrderTerms, OrderType, TimeInForce
lazy from quant_trading.common.records import IbIds
lazy from quant_trading.orders.planning import Order

MAX_ACKNOWLEDGMENT_WAIT = timedelta(minutes=10)
"""The longest a submitter is asked to wait for one acknowledgment."""
MAX_ID_LENGTH = 64
"""The longest batch or client order id the port takes; the program's own are shorter."""

_LIMIT_TYPES = frozenset({OrderType.LIMIT, OrderType.LIMIT_ON_CLOSE})
_CLOSE_TYPES = frozenset({OrderType.MARKET_ON_CLOSE, OrderType.LIMIT_ON_CLOSE})


class SubmitterError(RuntimeError):
    """The node did not start, or did not stop.

    Before any order is planned the run stops the batch on it. The message
    names the step that failed and never holds an account id or text that
    IB or Nautilus wrote.
    """


class Outcome(StrEnum):
    """What became of one order handed to a submitter."""

    ACKNOWLEDGED = 'acknowledged'
    """IB's acknowledgment arrived; the result carries the order's IB ids."""
    DENIED = 'denied'
    """Nautilus denied the order before it left the process; this is final."""
    UNKNOWN = 'unknown'
    """Anything else once the order was handed to the node: a rejection, a
    cancel, no answer in time, a node that ended. IB may hold the order, so
    recovery settles it."""
    NOT_SENT = 'not_sent'
    """The order did not leave the process: the cutoff has passed, the kill
    switch is set, or an earlier order of the batch was not acknowledged or
    not sent. The order stays as the ledger has it, and nothing after it is
    sent by this submitter."""


@dataclass(frozen=True, slots=True)
class NodeStart:
    """What a submitter needs to start for one batch."""

    batch_id: str
    """Every order handed over must carry it at the start of its id."""
    cutoff: datetime
    """The batch's submit cutoff; at this moment it has passed."""
    prices: Mapping[int, Decimal]
    """Per contract id, the price the share counts were computed at. The
    node needs one for each instrument it is to send an order in."""
    max_notional_per_order: Decimal
    """The per-order limit of design section 4.2, already raised to the
    batch's largest full exit."""
    kill_switch_is_set: Callable[[], bool]
    """Reads the account's kill switch; called in the caller's thread."""
    acknowledgment_timeout: timedelta
    """How long to wait for IB's answer to one order."""


class SubmittableOrder(Protocol):
    """An order as the ledger holds it; `NewOrder` and `OrderRecord` both fit."""

    @property
    def client_order_id(self) -> str:
        """Return the id that travels in IB's `orderRef`."""
        ...

    @property
    def order(self) -> Order:
        """Return the instrument, side and quantity."""
        ...

    @property
    def terms(self) -> OrderTerms:
        """Return the order type, time in force and limit price."""
        ...


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """What a submitter reports for one order."""

    outcome: Outcome
    ids: IbIds | None
    """Set on an acknowledgment and on no other outcome."""
    note: str
    """Why, for the ledger's event; empty on an acknowledgment. It names a
    kind of event or a reason code, never text that IB wrote."""


class Submitter(Protocol):
    """Hand one batch's orders to IB, one at a time.

    `start` is called once, after the run has closed its own connection to
    IB: every step shares one client id, one connection at a time. `submit`
    blocks until the order's outcome is known or the acknowledgment timeout
    has passed. `stop` ends the node and leaves resting orders alone.
    """

    def start(self, start: NodeStart) -> None:
        """Start for one batch; raise `SubmitterError` if the node is not ready."""
        ...

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Send one order and report what became of it."""
        ...

    def stop(self) -> None:
        """End the node; does nothing when it is not running."""
        ...


def _require_id(name: str, value: object) -> str:
    """Return an id that can travel in IB's `orderRef` and come back whole.

    Nautilus drops what follows the last colon when it reads the reference
    back (design section 3), and its own ids are printable ASCII without a
    space.
    """
    if (
        type(value) is not str
        or not value
        or len(value) > MAX_ID_LENGTH
        or not value.isascii()
        or not value.isprintable()
        or ':' in value
        or ' ' in value
    ):
        message = (
            f'{name} must be 1 to {MAX_ID_LENGTH} printable ASCII characters '
            'without a colon or a space'
        )
        raise ValueError(message)
    return value


def check_terms(terms: OrderTerms) -> None:
    """Refuse order terms that no order can have (design section 4.1, reading 5)."""
    order_type, time_in_force = (
        OrderType(terms.order_type),
        TimeInForce(terms.time_in_force),
    )
    if order_type in _CLOSE_TYPES and time_in_force is not TimeInForce.DAY:
        message = f'a {order_type} order is a day order, not {time_in_force}'
        raise ValueError(message)
    if (order_type in _LIMIT_TYPES) != (terms.limit_price is not None):
        wants = 'needs a' if order_type in _LIMIT_TYPES else 'takes no'
        message = f'a {order_type} order {wants} limit price'
        raise ValueError(message)
    if terms.limit_price is not None:
        require_amount('limit_price', terms.limit_price, above_zero=True)


def check_start(start: NodeStart) -> None:
    """Refuse a start that a node could not be built from."""
    _require_id('batch_id', start.batch_id)
    if start.cutoff.utcoffset() is None:
        message = 'cutoff must carry a time zone'
        raise ValueError(message)
    if not start.prices:
        message = 'prices must name at least one instrument'
        raise ValueError(message)
    for contract_id, price in start.prices.items():
        require_contract_id('prices', contract_id)
        require_amount(f'the price of {contract_id}', price, above_zero=True)
    require_amount(
        'max_notional_per_order', start.max_notional_per_order, above_zero=True
    )
    wait = start.acknowledgment_timeout
    if (
        type(wait) is not timedelta
        or not timedelta(0) < wait <= MAX_ACKNOWLEDGMENT_WAIT
    ):
        message = (
            'acknowledgment_timeout must be more than zero and at most '
            f'{MAX_ACKNOWLEDGMENT_WAIT}'
        )
        raise ValueError(message)


class Session:
    """The rules for one started batch that hold whoever submits.

    A submitter passes every order through `send`, with the call that hands
    the order to its node. After the first order that was not acknowledged,
    for whatever reason, nothing more is sent (design section 4.2), also if
    the caller asks: a denial, an unknown outcome, an order held back by the
    cutoff or the kill switch, and a hand-over that raised all end the
    sending. A kill switch that is cleared, or a clock that is set back,
    therefore cannot let a later order out.
    """

    def __init__(self, start: NodeStart) -> None:
        """Check the start and remember it."""
        check_start(start)
        self._start = start
        self._seen: set[str] = set()
        self._stopped: str | None = None

    @property
    def start(self) -> NodeStart:
        """Return what the batch was started with."""
        return self._start

    def send(
        self,
        order: SubmittableOrder,
        *,
        now: datetime,
        hand_over: Callable[[], SubmitResult],
    ) -> SubmitResult:
        """Apply the rules to one order and hand it over if it may go.

        `hand_over` is called at most once, and only for an order that may
        go. Whatever it raises ends the sending before it is passed on,
        since the order may have left.
        """
        refusal = self.refusal(order, now=now)
        if refusal is not None:
            return refusal
        try:
            result = hand_over()
        except BaseException:
            self._stop(f'the hand-over of order {order.client_order_id} failed')
            raise
        return self.record(order, result)

    def refusal(self, order: SubmittableOrder, *, now: datetime) -> SubmitResult | None:
        """Return why an order is not sent, or None when it may go.

        An order that is not this batch's, is handed over twice, names an
        instrument without a price or has impossible terms is the caller's
        mistake and raises `ValueError`; nothing is sent for it either.
        """
        client_order_id = _require_id('client_order_id', order.client_order_id)
        if not client_order_id.startswith(f'{self._start.batch_id}-'):
            message = f'order {client_order_id} is not of batch {self._start.batch_id}'
            raise ValueError(message)
        if client_order_id in self._seen:
            message = f'order {client_order_id} was already handed over'
            raise ValueError(message)
        if order.order.contract_id not in self._start.prices:
            message = (
                f'order {client_order_id} is in contract '
                f'{order.order.contract_id}, which the batch has no price for'
            )
            raise ValueError(message)
        check_terms(order.terms)
        if self._stopped is not None:
            return not_sent(self._stopped)
        reason = None
        if self._start.kill_switch_is_set():
            reason = 'the kill switch is set'
        elif now >= self._start.cutoff:
            reason = 'the cutoff has passed'
        if reason is not None:
            self._stop(f'order {client_order_id} was not sent: {reason}')
            return not_sent(reason)
        self._seen.add(client_order_id)
        return None

    def record(self, order: SubmittableOrder, result: SubmitResult) -> SubmitResult:
        """Note a result, so that nothing follows an order that was not acknowledged."""
        if result.outcome is Outcome.NOT_SENT:
            self._stop(f'order {order.client_order_id} was not sent: {result.note}')
        elif result.outcome is not Outcome.ACKNOWLEDGED:
            self._stop(f'order {order.client_order_id} was not acknowledged')
        return result

    def _stop(self, reason: str) -> None:
        """End the sending; the first reason is the one later orders are told."""
        self._stopped = self._stopped or reason


def not_sent(reason: str) -> SubmitResult:
    """Build the result for an order that did not leave the process."""
    return SubmitResult(Outcome.NOT_SENT, None, reason)
