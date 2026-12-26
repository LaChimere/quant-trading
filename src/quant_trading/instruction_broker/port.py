"""The account and order records available to the paper instruction runner."""

import math
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Literal, Protocol
lazy from collections.abc import Callable
lazy from datetime import date, datetime
lazy from decimal import Decimal

from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import require_shares
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerExecution, BrokerOrder
lazy from quant_trading.run.schedule import exchange_sessions

_SESSIONS = 21
_REJECTED = 201
_LOCATING = 404
_CANCELLED = frozenset({'Cancelled', 'ApiCancelled'})
FINISHED = _CANCELLED | {'Filled'}


def wait_budget(seconds: float) -> float:
    """Bound event processing. Zero asks for an immediate result."""
    if not math.isfinite(seconds) or seconds < 0:
        message = 'wait time must be finite and nonnegative'
        raise ValueError(message)
    return seconds


@dataclass(frozen=True, slots=True)
class Stock:
    """One common stock qualified by the broker on this connection."""

    symbol: str
    primary_exchange: str
    currency: str
    contract_id: int


@dataclass(frozen=True, slots=True)
class DailyBar:
    """A daily IB observation. A fee series can have missing fields."""

    day: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal | None
    """Raw Gateway units, which may be shares or lots. No conversion is applied."""


def recent_bars(
    history: list[DailyBar], through: date, *, now: datetime
) -> list[DailyBar]:
    """Require one complete trade bar for each recent exchange session."""
    sessions = exchange_sessions(through - timedelta(days=60), through)
    if now.utcoffset() is None:
        message = 'the current time needs a time zone'
        raise BrokerError(message)
    if not sessions or sessions[-1].day != through or now < sessions[-1].closes:
        message = 'the requested day must be a closed trading session'
        raise BrokerError(message)
    days = [session.day for session in sessions[-_SESSIONS:]]
    bars = [bar for bar in history if days[0] <= bar.day <= through]
    if [bar.day for bar in bars] != days or len(days) != _SESSIONS:
        message = 'IB did not return the last 21 trading sessions'
        raise BrokerError(message)
    for bar in bars:
        if (
            bar.volume is None
            or not bar.volume.is_finite()
            or bar.volume < 0
            or any(
                value is None or not value.is_finite() or value <= 0
                for value in (bar.open, bar.high, bar.low, bar.close)
            )
        ):
            message = 'IB returned unusable daily prices or volume'
            raise BrokerError(message)
    return bars


@dataclass(frozen=True, slots=True)
class Problem:
    """IB's original message and optional rejection details. Keep these private."""

    code: int
    message: str
    advanced: str = ''


class SessionError(BrokerError):
    """The connection was lost, or IB said that its data may be. End the pass."""


class NotSentError(BrokerError):
    """The last check refused an order. It is certain that it did not leave."""


class ReadError(BrokerError):
    """A request IB refused. Only the code is safe to print."""

    def __init__(self, problem: Problem) -> None:
        super().__init__(f'IB refused the request (error {problem.code})')
        self.problem = problem


@dataclass(frozen=True, slots=True)
class Availability:
    """Generic tick 236. None means the tick did not arrive."""

    shortable: float | None
    shortable_shares: float | None
    errors: tuple[Problem, ...] = ()


@dataclass(frozen=True, slots=True)
class Execution:
    """One revision with the commission report paired by execution id."""

    execution: BrokerExecution
    commission_and_fees: Decimal | None
    currency: str


class Timing(StrEnum):
    """When a market order should trade."""

    OPEN = 'open'
    CLOSE = 'close'
    DAY = 'day'


@dataclass(frozen=True, slots=True)
class Request:
    """A single new order. The caller supplies its reference."""

    stock: Stock
    side: Side
    shares: int
    timing: Timing
    order_ref: str

    def __post_init__(self) -> None:
        """Refuse ambiguous orders before handing them to a client."""
        require_shares('shares', self.shares, minimum=1)
        if type(self.side) is not Side or type(self.timing) is not Timing:
            message = 'an order needs a known side and timing'
            raise TypeError(message)
        if not self.order_ref.strip() or '\x00' in self.order_ref:
            message = 'an order needs a usable reference'
            raise ValueError(message)


@dataclass(frozen=True, slots=True)
class OrderEvent:
    """One broker callback. Raw text can contain private account information."""

    at: datetime
    client_id: int
    order_id: int
    status: str = ''
    why_held: str | None = None
    perm_id: int = 0
    filled: Decimal | None = None
    """Cumulative shares. Repeated statuses are common. Count fills by execution id."""
    warning: str = ''
    reject_reason: str = ''
    error: Problem | None = None


class Outcome(StrEnum):
    """Provisional evidence for this request, never permission to resend."""

    UNKNOWN = 'unknown'
    ACCEPTED = 'accepted'
    HELD = 'held'
    REJECTED = 'rejected'
    ENDED = 'ended'
    """IB cancelled the order. Shares it filled before that still count."""


def _outcome(events: tuple[OrderEvent, ...], *, cancelling: bool) -> Outcome:
    codes = {event.error.code for event in events if event.error}
    if cancelling:
        if codes & {10147, 10148}:
            return Outcome.REJECTED
        if any(event.status in _CANCELLED for event in events):
            return Outcome.ACCEPTED
        return Outcome.UNKNOWN
    if _REJECTED in codes or any(event.reject_reason for event in events):
        return Outcome.REJECTED
    if any(event.status in _CANCELLED for event in events):
        return Outcome.ENDED
    if _LOCATING in codes or any(event.why_held for event in events):
        return Outcome.HELD
    if any(event.status in {'Submitted', 'PreSubmitted', 'Filled'} for event in events):
        return Outcome.ACCEPTED
    return Outcome.UNKNOWN


@dataclass(frozen=True, slots=True)
class Reply:
    """The first message can end the wait, even if it is only a warning.

    The outcome describes this request at return time. A rejected cancel
    can leave a working order. Use wait_events for later messages and a new
    connection to confirm the final state. Never resend on silence or a
    transport failure.
    """

    order_ref: str
    client_id: int
    order_id: int
    events: tuple[OrderEvent, ...]
    transport_error: str = ''
    cancelling: bool = False
    outcome: Outcome = field(init=False, default=Outcome.UNKNOWN)

    def __post_init__(self) -> None:
        """Leave a transport failure unknown even when a callback raced it."""
        if not self.transport_error:
            object.__setattr__(
                self, 'outcome', _outcome(self.events, cancelling=self.cancelling)
            )


@dataclass(frozen=True, slots=True)
class WorkingOrder:
    """One row from the latest open-order request, placed by anybody."""

    contract_id: int
    """Zero when IB's row names no usable contract."""
    order_ref: str
    order: BrokerOrder | None
    """None when the row cannot be read whole."""
    why_held: str | None
    """None means no status message. An empty string means IB reported no hold."""
    deactivated: bool = False
    """IB keeps the order and does not work it."""


class ProbeReader(Protocol):
    """Only the reads needed by the paper probe."""

    @property
    def account_type(self) -> str:
        """Return the checked account type."""
        ...

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        """Require exactly one matching common stock."""
        ...

    def availability(
        self, stock: Stock, *, wait_seconds: float | None = None
    ) -> Availability:
        """Read both borrow ticks within the request timeout."""
        ...

    def history(
        self, stock: Stock, series: Literal['TRADES', 'FEE_RATE']
    ) -> list[DailyBar]:
        """Return raw daily observations for the probe, including incomplete rows."""
        ...


class InstructionBroker(ProbeReader, Protocol):
    """One checked session. Serialize requests under the run lock.

    Set the connection's request timeout to fit the remaining deadline,
    including the account check before each write. The optional wait_seconds
    limits individual callback waits for orders, borrow ticks and commissions.
    """

    def daily_bars(
        self, stock: Stock, through: date, *, now: datetime
    ) -> list[DailyBar]:
        """Require the last 21 exchange sessions through the given closed day."""
        ...

    def positions(self) -> dict[int, int]:
        """Return signed quantities by contract id."""
        ...

    def executions(self, *, wait_seconds: float | None = None) -> list[Execution]:
        """Return each execution, commission and fees, and currency. None means missing."""
        ...

    def open_orders(self) -> list[WorkingOrder]:
        """Return every open order in the account. Check each row before acting.

        A row that cannot be read is in the list without its order, so it is
        never taken for no order. Filled and cancelled orders can arrive during
        a request and are excluded. An Inactive row alone cannot prove rejection.
        """
        ...

    def completed_orders(self) -> list[BrokerOrder]:
        """Use a new connection after cancellation to confirm the terminal state.

        A completion seen open on this connection raises StaleCompletedOrderError.
        Reconnect and read completions before requesting open orders.
        """
        ...

    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        """Reject repeated references in this session. The ledger guards across sessions.

        `guard` runs last, after the account check, and is given the order id.
        The order leaves right after it, without another look at anything.
        Whatever it raises keeps the order here. Every error raised by this
        method means that nothing was sent.
        """
        ...

    def cancel(
        self,
        order: WorkingOrder,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        """Use this client's latest list and confirm on a new connection.

        `guard` runs as in `place`.
        """
        ...

    def events(self) -> tuple[OrderEvent, ...]:
        """Read the history so far. A reply may contain just the first message.

        Only requests and wait_events drive the event loop. Calling events or
        sleeping outside the broker cannot receive more messages.
        """
        ...

    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        """Run the event loop for this interval and return new order messages.

        Raise `BrokerError` when the session has ended: no message can come
        then, and an empty answer would read as silence.
        """
        ...

    def check(self) -> None:
        """Raise unless the session has been sound from its first message on.

        `AccountMismatchError` when IB named another account or a live one,
        `SessionError` when the connection was lost or IB said that data may
        be. Neither ever passes, and every other method raises them as well.
        """
        ...
