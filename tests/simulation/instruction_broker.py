"""An in-memory paper session. Tests choose response order and fill timing."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
lazy from datetime import date

from quant_trading.broker.port import BrokerError, BrokerOrder
from quant_trading.instruction_broker.port import (
    Availability,
    OrderEvent,
    Reply,
    Timing,
    WorkingOrder,
    recent_bars,
)
lazy from quant_trading.instruction_broker.port import (
    DailyBar,
    Execution,
    Request,
    Stock,
)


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
        self.providers: dict[str, str] = {}
        self.sent: list[Request] = []
        self.cancelled: list[WorkingOrder] = []
        self.responses: dict[str, list[OrderEvent]] = {}
        self.received: list[OrderEvent] = []
        self._listed: set[WorkingOrder] = set()
        self._qualified: set[Stock] = set()

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        """Look up the exact listing."""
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
        if (stock, series) not in self.bars:
            raise BrokerError('no history')
        return self.bars[stock, series].copy()

    def daily_bars(self, stock: Stock, through: date) -> list[DailyBar]:
        """Validate the same sessions as a broker read."""
        return recent_bars(self.history(stock, 'TRADES'), through)

    def news_providers(self) -> dict[str, str]:
        """Return the configured providers."""
        return self.providers.copy()

    def availability(self, stock: Stock) -> Availability:
        """Default to missing data."""
        return self.borrow.get(stock, Availability(None, None))

    def positions(self) -> dict[int, int]:
        """Return the current positions."""
        return self.holdings.copy()

    def executions(self) -> list[Execution]:
        """Include corrections as separate records."""
        return self.fills.copy()

    def open_orders(self) -> list[WorkingOrder]:
        """Remember this snapshot for cancellation."""
        self._listed = set(self.working)
        return self.working.copy()

    def completed_orders(self) -> list[BrokerOrder]:
        """Return the recorded completions."""
        return self.completed.copy()

    def events(self) -> tuple[OrderEvent, ...]:
        """Return all responses, including any the test delivered later."""
        return tuple(self.received)

    def place(self, request: Request) -> Reply:
        """Use scripted events, an empty list for silence, or a normal acknowledgment."""
        if request.stock not in self._qualified:
            raise BrokerError('qualify the stock first')
        self.sent.append(request)
        order_id = len(self.sent)
        default = OrderEvent(datetime.now(UTC), self.client_id, order_id, 'Submitted')
        events = tuple(
            replace(event, client_id=self.client_id, order_id=order_id)
            for event in self.responses.get(request.order_ref, [default])
        )
        self.received.extend(events)
        for event in reversed(events):
            if event.status:
                order = BrokerOrder(
                    request.order_ref,
                    event.perm_id,
                    order_id,
                    self.client_id,
                    request.stock.contract_id,
                    request.side,
                    request.shares,
                    'MOC' if request.timing == Timing.CLOSE else 'MKT',
                    'OPG' if request.timing == Timing.OPEN else 'DAY',
                    event.status,
                    int(event.filled or Decimal(0)),
                )
                if event.status in {'Filled', 'Cancelled', 'ApiCancelled'}:
                    self.completed.append(order)
                else:
                    self.working.append(WorkingOrder(order, event.why_held))
                break
        return Reply(request.order_ref, self.client_id, order_id, events)

    def cancel(self, order: WorkingOrder) -> Reply:
        """Acknowledge a cancel only for a listed order of this client."""
        row = order.order
        if (
            row.client_id != self.client_id
            or order not in self._listed
            or order not in self.working
        ):
            raise BrokerError('cannot cancel this order')
        self._listed.remove(order)
        self.cancelled.append(order)
        self.working.remove(order)
        self.completed.append(replace(row, status='Cancelled'))
        event = OrderEvent(datetime.now(UTC), self.client_id, row.order_id, 'Cancelled')
        self.received.append(event)
        return Reply(row.order_ref, self.client_id, row.order_id, (event,))
