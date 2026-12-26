"""Direct ib_async access for paper instructions only."""

import math
import re
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from time import monotonic
from typing import Literal
lazy from collections.abc import Callable, Generator
lazy from datetime import date, datetime

lazy from ib_async import (
    IB,
    BarDataList,
    Contract,
    ExecutionFilter,
    Order,
    OrderStatus,
    RequestError,
    Trade,
)
lazy from ib_async import Stock as IbStock

from quant_trading.broker.ib import IbBroker, execution_from, order_from
from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    PortClosedError,
)
from quant_trading.common.checks import MAX_CONTRACT_ID
from quant_trading.instruction_broker.events import Messages
from quant_trading.instruction_broker.port import (
    FINISHED,
    Availability,
    DailyBar,
    Execution,
    Problem,
    ReadError,
    Reply,
    SessionError,
    Stock,
    Timing,
    WorkingOrder,
    recent_bars,
    wait_budget,
)
lazy from quant_trading.broker.ib import Connection
lazy from quant_trading.broker.port import BrokerOrder
lazy from quant_trading.instruction_broker.port import (
    InstructionBroker,
    OrderEvent,
    Request,
)

_PAPER_PORT = 4002
_ORDER_TYPES = {
    Timing.OPEN: ('MKT', 'OPG'),
    Timing.CLOSE: ('MOC', 'DAY'),
    Timing.DAY: ('MKT', 'DAY'),
}


@contextmanager
def paper_broker(
    connection: Connection, *, gateway: IB | None = None
) -> Generator[InstructionBroker]:
    """Open one checked session. A failed check ends the session without retry."""
    if connection.port != _PAPER_PORT or not re.fullmatch(
        r'DU[A-Z]?[0-9]+', connection.account
    ):
        message = 'paper instructions require port 4002 and a paper account id'
        raise BrokerError(message)
    if (
        connection.client_id <= 0
        or not math.isfinite(connection.request_seconds)
        or connection.request_seconds <= 0
    ):
        message = 'paper instructions require a positive client id and a finite positive request timeout'
        raise BrokerError(message)
    ib = IB() if gateway is None else gateway
    reads = IbBroker(connection, gateway=ib)
    messages = Messages(connection.client_id, connection.account)
    with messages.observe(ib):
        try:
            reads.connect()
        except PortClosedError:
            raise
        except BrokerError:
            # A connection that was never made cannot be lost. What IB said counts.
            _check_messages(messages)
            raise
        try:
            yield _PaperBroker(connection, ib, reads, messages)
        finally:
            reads.disconnect()


def _check_messages(messages: Messages) -> None:
    """Raise when IB has said something that ends the session."""
    if messages.mismatch:
        raise AccountMismatchError(messages.mismatch)
    if messages.lost:
        message = f'IB reported system message {messages.lost}'
        raise SessionError(message)


def _read[T](request: Callable[[], T]) -> T:
    """Keep broker error text out of tracebacks and available to the private probe."""
    try:
        return request()
    except RequestError as error:
        raise ReadError(Problem(error.code, error.message)) from None
    except OSError as error:
        message = f'IB read failed ({type(error).__name__})'
        raise BrokerError(message) from None


def _wait(ib: IB, ready: Callable[[], bool], seconds: float) -> None:
    """Give callbacks one bounded interval, even when unrelated updates arrive."""
    end = monotonic() + seconds
    while not ready():
        left = end - monotonic()
        if left <= 0 or not ib.waitOnUpdate(timeout=left):
            break


def _tick(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


class _PaperBroker:
    def __init__(
        self, connection: Connection, ib: IB, reads: IbBroker, messages: Messages
    ) -> None:
        self._connection = connection
        self._ib = ib
        self._reads = reads
        self._messages = messages
        self._contracts: dict[tuple[str, str, str], Contract] = {}
        self._listed: dict[WorkingOrder, Order] = {}
        self._submitted: set[str] = set()
        self.account_type = self._check_account()

    def check(self) -> None:
        try:
            _check_messages(self._messages)
            if self._messages.closed or not self._ib.isConnected():
                message = 'the connection was lost'
                raise SessionError(message)
        except BrokerError:
            self._reads.disconnect()
            raise

    def _sound[T](self, request: Callable[[], T]) -> T:
        """Run a request. What ends the session counts for more than how it failed."""
        self.check()
        try:
            result = request()
        except BrokerError:
            self.check()
            raise
        self.check()
        return result

    def _budget(self, seconds: float | None) -> float:
        limit = self._connection.request_seconds
        return limit if seconds is None else min(limit, wait_budget(seconds))

    def _check_account(self) -> str:
        """Recheck before each write. A mismatch invalidates the session."""
        kind = self._sound(self._reads.account_summary).account_type
        if self._ib.managedAccounts() != [self._connection.account]:
            self._messages.mismatch = 'IB must manage only the configured paper account'
        elif not kind or not kind.strip():
            self._messages.mismatch = 'IB reports no account type'
        self.check()
        return kind or ''

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        if not all(field.strip() for field in (symbol, primary_exchange, currency)):
            message = 'a stock needs a symbol, primary exchange and currency'
            raise BrokerError(message)
        listing = (symbol, primary_exchange, currency)
        # A failed refresh must invalidate an earlier qualification.
        self._contracts.pop(listing, None)
        query = IbStock(symbol, 'SMART', currency, primaryExchange=primary_exchange)
        found = self._sound(lambda: _read(lambda: self._ib.reqContractDetails(query)))
        if len(found) != 1:
            message = f'expected one stock contract, IB returned {len(found)}'
            raise BrokerError(message)
        contract = found[0].contract
        if contract is None:
            message = 'IB returned no common stock contract'
            raise BrokerError(message)
        checks = {
            'symbol': contract.symbol == symbol,
            'primaryExchange': contract.primaryExchange == primary_exchange,
            'currency': contract.currency == currency,
            'secType': contract.secType == 'STK',
            'stockType': found[0].stockType == 'COMMON',
            'conId': type(contract.conId) is int
            and 0 < contract.conId < MAX_CONTRACT_ID,
        }
        mismatches = [name for name, matches in checks.items() if not matches]
        if mismatches:
            message = f'IB common stock mismatch in {", ".join(mismatches)}'
            raise BrokerError(message)
        stock = Stock(symbol, primary_exchange, currency, contract.conId)
        query.conId = stock.contract_id
        self._contracts[listing] = query
        return stock

    def _contract(self, stock: Stock) -> Contract:
        contract = self._contracts.get(
            (stock.symbol, stock.primary_exchange, stock.currency)
        )
        if contract is None or contract.conId != stock.contract_id:
            message = 'qualify the stock on this connection first'
            raise BrokerError(message)
        return contract

    def positions(self) -> dict[int, int]:
        return self._sound(self._reads.positions)

    def completed_orders(self) -> list[BrokerOrder]:
        return self._sound(self._reads.completed_orders)

    def executions(self, *, wait_seconds: float | None = None) -> list[Execution]:
        budget = self._budget(wait_seconds)
        return self._sound(lambda: self._executions(budget))

    def _executions(self, budget: float) -> list[Execution]:
        account = self._connection.account
        fills = _read(lambda: self._ib.reqExecutions(ExecutionFilter(acctCode=account)))

        def reported() -> bool:
            return all(fill.commissionReport.execId for fill in fills)

        _read(lambda: _wait(self._ib, reported, budget))
        result: list[Execution] = []
        for fill in fills:
            execution = execution_from(fill, account)
            report = fill.commissionReport
            if report.execId and report.execId != execution.execution_id:
                message = 'IB commission does not match the execution'
                raise BrokerError(message)
            result.append(
                Execution(
                    execution,
                    report.commissionAndFees if report.execId else None,
                    report.currency,
                )
            )
        return result

    def history(
        self, stock: Stock, series: Literal['TRADES', 'FEE_RATE']
    ) -> list[DailyBar]:
        contract = self._contract(stock)

        def request() -> BarDataList:
            return self._ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='2 M',
                barSizeSetting='1 day',
                whatToShow=series,
                useRTH=True,
                formatDate=1,
                timeout=self._connection.request_seconds,
            )

        rows = self._sound(lambda: _read(request))
        if not rows or any(type(row.date) is not date for row in rows):
            message = 'IB returned no daily history or an invalid day'
            raise BrokerError(message)
        return [
            DailyBar(row.date, row.open, row.high, row.low, row.close, row.volume)
            for row in rows
        ]

    def daily_bars(
        self, stock: Stock, through: date, *, now: datetime
    ) -> list[DailyBar]:
        return recent_bars(self.history(stock, 'TRADES'), through, now=now)

    def availability(
        self, stock: Stock, *, wait_seconds: float | None = None
    ) -> Availability:
        budget = self._budget(wait_seconds)
        contract = self._contract(stock)
        return self._sound(lambda: self._availability(contract, budget))

    def _availability(self, contract: Contract, budget: float) -> Availability:
        ib = self._ib
        errors: list[Problem] = []
        ended = False

        def on_error(
            stream: object,
            code: int,
            text: str,
            stopped: bool,  # noqa: FBT001 - positional streamErrorEvent flag
        ) -> None:
            nonlocal ended
            if getattr(stream, 'contract', None) == contract:
                errors.append(Problem(code, text))
                ended = stopped

        ticker = _read(lambda: ib.reqMktData(contract, genericTickList='236'))

        def ready() -> bool:
            return ended or (
                _tick(ticker.shortable) is not None
                and _tick(ticker.shortableShares) is not None
            )

        ib.streamErrorEvent += on_error
        try:
            _read(lambda: _wait(ib, ready, budget))
            return Availability(
                _tick(ticker.shortable), _tick(ticker.shortableShares), tuple(errors)
            )
        finally:
            ib.streamErrorEvent -= on_error
            if not ended:
                _read(lambda: ib.cancelMktData(contract))

    def _snapshot(self) -> list[tuple[Trade, str | None]]:
        """Join only this request's callbacks, including overlapping live updates."""
        self._listed.clear()
        messages = self._messages
        messages.updates.clear()
        _read(self._ib.reqAllOpenOrders)
        permanent: dict[tuple[int, int] | int, int] = {}

        def identity(client: int, number: int, perm_id: int) -> tuple[int, int] | int:
            key = self._ib.wrapper.orderKey(client, number, perm_id)
            if perm_id and permanent.setdefault(key, perm_id) != perm_id:
                message = 'IB returned conflicting permanent ids for one order'
                raise BrokerError(message)
            return key

        latest: dict[tuple[int, int] | int, Trade] = {}
        statuses: dict[tuple[int, int] | int, OrderStatus] = {}
        for update in messages.updates:
            if isinstance(update, OrderStatus):
                key = identity(update.clientId, update.orderId, update.permId)
                statuses[key] = update
                continue
            order = update.order
            key = identity(order.clientId, order.orderId, order.permId)
            if key in latest:
                statuses.pop(key, None)
            latest[key] = update
        result: list[tuple[Trade, str | None]] = []
        for key, trade in latest.items():
            status = statuses.get(key)
            if status is not None and trade.orderStatus.status not in FINISHED:
                trade.orderStatus = status
            if trade.orderStatus.status not in FINISHED:
                result.append((trade, status.whyHeld if status is not None else None))
        return result

    def _whole_row(self, trade: Trade) -> BrokerOrder | None:
        # The shared converter expects an unsigned id. A manual order can
        # have a negative id, which cannot be used to cancel it here.
        number = trade.order.orderId
        source = trade
        if number < 0:
            source = replace(trade, order=replace(trade.order, orderId=0))
        try:
            row = order_from(source, self._connection.account, completed=False)
        except AccountMismatchError:
            raise
        except BrokerError:
            return None
        return replace(row, order_id=number)

    def open_orders(self) -> list[WorkingOrder]:
        rows: list[WorkingOrder] = []
        listed: dict[WorkingOrder, Order] = {}
        for trade, hold in self._sound(self._snapshot):
            number, ref = trade.contract.conId, trade.order.orderRef
            row = WorkingOrder(
                number if type(number) is int and 0 < number < MAX_CONTRACT_ID else 0,
                ref if type(ref) is str else '',
                self._whole_row(trade),
                hold,
                trade.order.deactivate,
            )
            rows.append(row)
            listed[row] = trade.order
        self._listed = listed
        return rows

    def events(self) -> tuple[OrderEvent, ...]:
        return tuple(self._messages.events)

    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        budget = wait_budget(seconds)
        start = len(self._messages.events)
        self._sound(lambda: _read(lambda: self._ib.sleep(budget)))
        return tuple(self._messages.events[start:])

    def _send(
        self,
        order: Order,
        send: Callable[[], object],
        budget: float,
        *,
        cancelling: bool,
    ) -> Reply:
        messages = self._messages
        start = len(messages.events)
        messages.own_ids.add(order.orderId)
        failure = ''
        try:
            send()
            _wait(self._ib, lambda: bool(messages.since(start, order.orderId)), budget)
        except (OSError, ValueError) as error:
            failure = type(error).__name__
        return Reply(
            order.orderRef,
            self._connection.client_id,
            order.orderId,
            messages.since(start, order.orderId),
            failure,
            cancelling=cancelling,
        )

    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        budget = self._budget(wait_seconds)
        if request.order_ref in self._submitted:
            message = 'order reference already used on this connection'
            raise BrokerError(message)
        contract = self._contract(request.stock)
        self._check_account()
        kind, tif = _ORDER_TYPES[request.timing]
        order = Order(
            orderId=self._ib.client.getReqId(),
            account=self._connection.account,
            orderRef=request.order_ref,
            action=request.side.value.upper(),
            totalQuantity=Decimal(request.shares),
            orderType=kind,
            tif=tif,
        )
        if guard is not None:
            guard(order.orderId)
        self._submitted.add(request.order_ref)
        return self._send(
            order,
            lambda: self._ib.placeOrder(contract, order),
            budget,
            cancelling=False,
        )

    def cancel(
        self,
        order: WorkingOrder,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        budget = self._budget(wait_seconds)
        row = order.order
        if (
            row is None
            or row.client_id != self._connection.client_id
            or row.order_id <= 0
            or order not in self._listed
        ):
            message = 'cancel needs an order listed under this client id'
            raise BrokerError(message)
        self._check_account()
        original = self._listed.pop(order)
        if guard is not None:
            guard(original.orderId)
        return self._send(
            original, lambda: self._ib.cancelOrder(original), budget, cancelling=True
        )
