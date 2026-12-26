"""The account and order records available to the paper instruction runner."""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Literal, Protocol
lazy from datetime import date, datetime
lazy from decimal import Decimal

from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import require_shares
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerExecution, BrokerOrder
lazy from quant_trading.run.schedule import exchange_sessions

_SESSIONS = 21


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


def recent_bars(history: list[DailyBar], through: date) -> list[DailyBar]:
    """Require one complete trade bar for each recent exchange session."""
    sessions = exchange_sessions(through - timedelta(days=60), through)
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
    why_held: str = ''
    perm_id: int = 0
    filled: Decimal | None = None
    warning: str = ''
    reject_reason: str = ''
    error: Problem | None = None


@dataclass(frozen=True, slots=True)
class Reply:
    """Events received by return time. Silence leaves the outcome unknown.

    A warning can precede a status. A cancel request needs separate confirmation.
    Never resend on silence or a transport failure.
    """

    order_ref: str
    client_id: int
    order_id: int
    events: tuple[OrderEvent, ...]
    transport_error: str = ''


@dataclass(frozen=True, slots=True)
class WorkingOrder:
    """One row from the latest open-order request and its hold reason."""

    order: BrokerOrder
    why_held: str


class ProbeReader(Protocol):
    """Only the reads needed by the paper probe."""

    @property
    def account_type(self) -> str:
        """Return the checked account type."""
        ...

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        """Require exactly one matching common stock."""
        ...

    def availability(self, stock: Stock) -> Availability:
        """Read both borrow ticks within the request timeout."""
        ...

    def history(
        self, stock: Stock, series: Literal['TRADES', 'FEE_RATE']
    ) -> list[DailyBar]:
        """Return raw daily observations for the probe, including incomplete rows."""
        ...

    def news_providers(self) -> dict[str, str]:
        """Return the provider codes and names available on this connection."""
        ...


class InstructionBroker(ProbeReader, Protocol):
    """One checked paper session. The caller serializes requests under its run lock."""

    def daily_bars(self, stock: Stock, through: date) -> list[DailyBar]:
        """Require the last 21 exchange sessions through the given closed day."""
        ...

    def positions(self) -> dict[int, int]:
        """Return signed quantities by contract id."""
        ...

    def executions(self) -> list[Execution]:
        """Return each execution, commission and fees, and currency. None means missing."""
        ...

    def open_orders(self) -> list[WorkingOrder]:
        """Read orders of all clients."""
        ...

    def completed_orders(self) -> list[BrokerOrder]:
        """Read completions, subject to the broker's stale-record checks."""
        ...

    def place(self, request: Request) -> Reply:
        """Submit once and report the first responses for this order only."""
        ...

    def cancel(self, order: WorkingOrder) -> Reply:
        """Request cancellation of an order from this client's latest list."""
        ...

    def events(self) -> tuple[OrderEvent, ...]:
        """Return the connection's event history, including late replies."""
        ...
