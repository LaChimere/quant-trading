"""An in-memory paper session. Tests choose response order and fill timing."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
lazy from collections.abc import Callable
lazy from datetime import date

from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    BrokerOrder,
    StaleCompletedOrderError,
)
from quant_trading.instruction_broker.port import (
    FINISHED,
    Availability,
    OrderEvent,
    Outcome,
    Reply,
    SessionError,
    Timing,
    WorkingOrder,
    recent_bars,
    wait_budget,
)
lazy from quant_trading.instruction_broker.port import (
    DailyBar,
    Execution,
    Request,
    Stock,
)


@dataclass(frozen=True, slots=True)
class SimulatedReply:
    """Supply callbacks, a transport failure or an unseen order at the broker."""

    events: tuple[OrderEvent, ...] = ()
    transport_error: str = ''
    arrived: bool = False


def listed(
    order: BrokerOrder, why_held: str | None = '', *, deactivated: bool = False
) -> WorkingOrder:
    """Return a row of the open-order list for an order that can be read."""
    return WorkingOrder(
        order.contract_id, order.order_ref, order, why_held, deactivated
    )


def whole(row: WorkingOrder) -> BrokerOrder:
    """Return the order of a row that can be read."""
    assert row.order is not None
    return row.order


def _identity(order: BrokerOrder) -> int | tuple[int, int]:
    if order.order_id > 0:
        return order.client_id, order.order_id
    return order.perm_id


class SimulatedInstructions:
    """Expose state for a test to change between runner calls."""

    account_type = 'INDIVIDUAL'

    def __init__(self, stocks: list[Stock], client_id: int = 17) -> None:
        self.stocks = stocks
        self.client_id = client_id
        self.holdings: dict[int, int] = {}
        self.fills: list[Execution] = []
        self.working: list[WorkingOrder] = []
        self.completed: list[BrokerOrder] = []
        self.bars: dict[tuple[Stock, str], list[DailyBar]] = {}
        self.borrow: dict[Stock, Availability] = {}
        self.sent: list[Request] = []
        self.cancelled: list[WorkingOrder] = []
        self.responses: dict[str, SimulatedReply] = {}
        self.cancel_responses: dict[str, SimulatedReply] = {}
        self.received: list[OrderEvent] = []
        self.pending: list[OrderEvent] = []
        self.lost = False
        """IB says that data may be lost, or the connection is gone."""
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self.account_matches = True
        self.stale_completions = False
        self.hidden: set[str] = set()
        """References of orders that can trade although no list shows them."""
        self._closed = False
        self._listed: set[WorkingOrder] = set()
        self._qualified: set[Stock] = set()
        self._seen_open: set[int | tuple[int, int]] = set()
        self._submitted: set[str] = set()

    def reconnect(self) -> None:
        """Start a fresh session with the same broker orders and account."""
        self.received.clear()
        self.pending.clear()
        self._listed.clear()
        self._qualified.clear()
        self._seen_open.clear()
        self._submitted.clear()
        self.stale_completions = False
        self.lost = False
        self._closed = False
        self._check()

    def _check(self, wait_seconds: float | None = None) -> None:
        if self.lost:
            self._closed = True
        if self._closed:
            raise SessionError('the connection was lost')
        if not self.account_matches:
            self._closed = True
            raise AccountMismatchError('paper account check failed')
        if wait_seconds is not None:
            wait_budget(wait_seconds)

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        """Look up the exact listing."""
        self._check()
        found = [
            s
            for s in self.stocks
            if (s.symbol, s.primary_exchange, s.currency)
            == (symbol, primary_exchange, currency)
        ]
        if len(found) != 1:
            raise BrokerError(f'expected one stock contract, found {len(found)}')
        self._qualified.add(found[0])
        return found[0]

    def history(
        self, stock: Stock, series: Literal['TRADES', 'FEE_RATE']
    ) -> list[DailyBar]:
        """Return the chosen series."""
        self._check()
        if (stock, series) not in self.bars:
            raise BrokerError('no history')
        return self.bars[stock, series].copy()

    def daily_bars(
        self, stock: Stock, through: date, *, now: datetime
    ) -> list[DailyBar]:
        """Validate the same sessions as a broker read."""
        return recent_bars(self.history(stock, 'TRADES'), through, now=now)

    def availability(
        self, stock: Stock, *, wait_seconds: float | None = None
    ) -> Availability:
        """Default to missing data."""
        self._check(wait_seconds)
        return self.borrow.get(stock, Availability(None, None))

    def positions(self) -> dict[int, int]:
        """Return the current positions."""
        self._check()
        return self.holdings.copy()

    def executions(self, *, wait_seconds: float | None = None) -> list[Execution]:
        """Include corrections as separate records."""
        self._check(wait_seconds)
        return self.fills.copy()

    def open_orders(self) -> list[WorkingOrder]:
        """Remember this snapshot for cancellation and stale completion checks."""
        self._check()
        rows = [
            row
            for row in self.working
            if (row.order is None or row.order.status not in FINISHED)
            and row.order_ref not in self.hidden
        ]
        self._seen_open.update(_identity(row.order) for row in rows if row.order)
        self._listed = set(rows)
        return rows

    def completed_orders(self) -> list[BrokerOrder]:
        """Refuse stale completions until the next connection."""
        self._check()
        if self.stale_completions or any(
            _identity(order) in self._seen_open for order in self.completed
        ):
            raise StaleCompletedOrderError('read completed orders on a new connection')
        return self.completed.copy()

    def events(self) -> tuple[OrderEvent, ...]:
        """Return the history without delivering queued messages."""
        return tuple(self.received)

    def check(self) -> None:
        """Raise once the session cannot be relied on."""
        self._check()

    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        """Deliver the queued callbacks without sleeping."""
        self._check(seconds)
        events = tuple(self.pending)
        self.pending.clear()
        self.received.extend(events)
        for event in events:
            for working in self.working:
                row = working.order
                if row and (row.client_id, row.order_id) == (
                    event.client_id,
                    event.order_id,
                ):
                    self.working.remove(working)
                    self._record(working, (event,))
                    break
        return events

    def _record(self, working: WorkingOrder, events: tuple[OrderEvent, ...]) -> None:
        row, hold = whole(working), working.why_held
        for event in events:
            if event.status:
                row = replace(
                    row,
                    status=event.status,
                    perm_id=event.perm_id or row.perm_id,
                    filled_quantity=int(event.filled)
                    if event.filled is not None
                    else row.filled_quantity,
                )
                hold = event.why_held
        if row.status in FINISHED:
            self.completed.append(row)
        else:
            self.working.append(listed(row, hold))
            self._seen_open.add(_identity(row))

    def _reply(
        self, row: BrokerOrder, response: SimulatedReply, *, cancelling: bool
    ) -> Reply:
        events = tuple(
            replace(
                event,
                client_id=row.client_id,
                order_id=row.order_id,
                perm_id=row.perm_id if event.status else 0,
            )
            for event in response.events
        )
        self.received.extend(events)
        return Reply(
            row.order_ref,
            row.client_id,
            row.order_id,
            events,
            response.transport_error,
            cancelling=cancelling,
        )

    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        """Allow an order to arrive even when the caller receives no acknowledgment."""
        self._check(wait_seconds)
        if request.stock not in self._qualified:
            raise BrokerError('qualify the stock first')
        if request.order_ref in self._submitted:
            raise BrokerError('order reference already used on this connection')
        order_id = len(self.sent) + 1
        if guard is not None:
            guard(order_id)
        self._submitted.add(request.order_ref)
        self.sent.append(request)
        default = OrderEvent(self.clock(), self.client_id, order_id, 'Submitted', '')
        response = self.responses.get(request.order_ref, SimulatedReply((default,)))
        row = BrokerOrder(
            request.order_ref,
            1000 + order_id,
            order_id,
            self.client_id,
            request.stock.contract_id,
            request.side,
            request.shares,
            'MOC' if request.timing == Timing.CLOSE else 'MKT',
            'OPG' if request.timing == Timing.OPEN else 'DAY',
            'Submitted',
            0,
        )
        reply = self._reply(row, response, cancelling=False)
        if (
            response.arrived
            or reply.outcome == Outcome.HELD
            or any(event.status for event in reply.events)
        ):
            self._record(listed(row), reply.events)
        return reply

    def cancel(
        self,
        order: WorkingOrder,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        """Script silence, refusal, transport loss or a fill racing cancellation."""
        self._check(wait_seconds)
        row = order.order
        if (
            row is None
            or order not in self._listed
            or order not in self.working
            or row.client_id != self.client_id
            or row.order_id <= 0
        ):
            raise BrokerError('cannot cancel this order')
        self._listed.remove(order)
        if guard is not None:
            guard(row.order_id)
        self.cancelled.append(order)
        default = OrderEvent(
            self.clock(),
            self.client_id,
            row.order_id,
            'Cancelled',
            '',
            filled=Decimal(0),
        )
        response = self.cancel_responses.get(row.order_ref, SimulatedReply((default,)))
        reply = self._reply(row, response, cancelling=True)
        self.working.remove(order)
        self._record(order, reply.events)
        return reply
