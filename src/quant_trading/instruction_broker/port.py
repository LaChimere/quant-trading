"""The account and order records available to the paper instruction runner."""

import math
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum, unique
from typing import Literal, Protocol
lazy from datetime import date, datetime
lazy from decimal import Decimal

from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import require_shares
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerExecution, BrokerOrder, ListedOrder
lazy from quant_trading.run.schedule import exchange_sessions

_SESSIONS = 21
_REJECTED = 201
_LOCATING = 404
FINISHED = frozenset({'Filled', 'Cancelled', 'ApiCancelled'})
NOT_SUBSCRIBED = frozenset({354, 10089, 10186})
"""Errors that refuse live market data for want of a subscription."""
_DELAYED_NOTICE = 10167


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


@unique
class SessionFault(StrEnum):
    """What made a paper session invalid. Fixed phrases, safe to print."""

    NO_ACCOUNT = 'the Gateway reports no account'
    NOT_PAPER = 'the session has an account that is not a paper account'
    NOT_CONFIGURED = 'the configured account is not in this session'
    EXTRA_ACCOUNT = 'the session has more than the configured account'
    UNNAMED_RECORD = 'IB sent a record that names no account'
    OTHER_RECORD = (
        'IB sent a record that names something other than the configured account'
    )
    TYPE_MISSING = 'IB reports no account type'
    TYPE_LIVE = 'IB reports a live account type'
    SERVER_LOST = 'the Gateway reported that it lost its connection to IB'
    SERVER_RESTORED = 'the Gateway reported that its connection to IB was restored'
    API_ERROR = 'the API connection to the Gateway failed'
    CLOSED = 'the API connection to the Gateway closed'


class SessionError(BrokerError):
    """A session check failed. The fault is there when the program saw a cause."""

    def __init__(self, message: str, fault: SessionFault | None = None) -> None:
        super().__init__(message)
        self.fault = fault


class ReadError(BrokerError):
    """A request IB refused. Only the code is safe to print."""

    def __init__(self, problem: Problem) -> None:
        super().__init__(f'IB refused the request (error {problem.code})')
        self.problem = problem


type Source = Literal['live', 'delayed']


@dataclass(frozen=True, slots=True)
class Availability:
    """Generic tick 236 and quotes. None means the tick did not arrive."""

    shortable: float | None
    shortable_shares: float | None
    errors: tuple[Problem, ...] = ()
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None
    halted: int | None = None
    market_data: Source | None = None
    live_errors: tuple[Problem, ...] = ()
    """Errors of the refused live request, if this is the answer to a second one."""

    @property
    def arrived(self) -> bool:
        """Tell whether every field came from a stream of one known type."""
        return None not in {
            self.shortable,
            self.shortable_shares,
            self.bid,
            self.ask,
            self.last,
            self.close,
            self.halted,
            self.market_data,
        }

    @property
    def complete(self) -> bool:
        """Allow only the errors that delayed data always brings.

        They are the refusal of the live request and the notice on a stream
        that IB confirmed as delayed. Any other error can mean that the data
        stopped, even if every field arrived.
        """
        notices = {_DELAYED_NOTICE} if self.market_data == 'delayed' else set[int]()
        return (
            self.arrived
            and NOT_SUBSCRIBED.issuperset(error.code for error in self.live_errors)
            and notices.issuperset(error.code for error in self.errors)
        )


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
    CANCELLED = 'cancelled'
    INACTIVE = 'inactive'
    REQUESTED = 'requested'
    FILLED = 'filled'


def _outcome(events: tuple[OrderEvent, ...], *, cancelling: bool) -> Outcome:
    codes = {event.error.code for event in events if event.error}
    if _REJECTED in codes or any(event.reject_reason for event in events):
        return Outcome.REJECTED
    if cancelling and codes & {10147, 10148}:
        return Outcome.REJECTED
    status = next((event.status for event in reversed(events) if event.status), '')
    if status in {'Cancelled', 'ApiCancelled'}:
        return Outcome.ACCEPTED if cancelling else Outcome.CANCELLED
    if status == 'Filled':
        return Outcome.FILLED
    if status == 'Inactive':
        return Outcome.INACTIVE
    if cancelling:
        return Outcome.REQUESTED if status == 'PendingCancel' else Outcome.UNKNOWN
    if _held(events):
        return Outcome.HELD
    if status in {'Submitted', 'PreSubmitted'}:
        return Outcome.ACCEPTED
    return Outcome.UNKNOWN


def _held(events: tuple[OrderEvent, ...]) -> bool:
    for event in reversed(events):
        if event.why_held is not None:
            return bool(event.why_held)
        if event.error and event.error.code == _LOCATING:
            return True
    return False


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
    session_fault: SessionFault | None = field(default=None, kw_only=True)
    outcome: Outcome = field(init=False, default=Outcome.UNKNOWN)

    def __post_init__(self) -> None:
        """Leave a transport failure unknown even when a callback raced it."""
        if not self.transport_error:
            object.__setattr__(
                self, 'outcome', _outcome(self.events, cancelling=self.cancelling)
            )


@dataclass(frozen=True, slots=True)
class WorkingOrder:
    """One row from the latest open-order request and its hold reason."""

    order: BrokerOrder
    why_held: str | None
    """None means no status message. An empty string means IB reported no hold."""
    remaining: Decimal | None = None


class ProbeReader(Protocol):
    """Only the reads needed by the paper probe."""

    @property
    def account_type(self) -> str:
        """Return the checked account type."""
        ...

    def check_session(self) -> None:
        """Raise SessionError once anything has gone wrong with the session."""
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
        """Read strict rows for reconciliation. Check status before acting.

        Filled and cancelled orders can arrive during a request and are excluded.
        An Inactive row alone cannot prove rejection.
        """
        ...

    def listed_orders(self) -> list[ListedOrder]:
        """Read minimal cancel identities even when an unrelated quantity is unusable."""
        ...

    def completed_orders(self) -> list[BrokerOrder]:
        """Use a new connection after cancellation to confirm the terminal state.

        A completion seen open on this connection raises StaleCompletedOrderError.
        Reconnect and read completions before requesting open orders.
        """
        ...

    def place(self, request: Request, *, wait_seconds: float | None = None) -> Reply:
        """Reject repeated references in this session. The ledger guards across sessions."""
        ...

    def cancel(
        self, order: WorkingOrder | ListedOrder, *, wait_seconds: float | None = None
    ) -> Reply:
        """Use this client's latest list and confirm on a new connection."""
        ...

    def events(self) -> tuple[OrderEvent, ...]:
        """Read the history so far. A reply may contain just the first message.

        Only requests and wait_events drive the event loop. Calling events or
        sleeping outside the broker cannot receive more messages.
        """
        ...

    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        """Run the event loop for this interval and return new order messages."""
        ...

    def system_errors(self) -> tuple[Problem, ...]:
        """Return session-wide IB messages separately from order callbacks."""
        ...
