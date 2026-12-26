"""Direct ib_async access for paper instructions only."""

import math
import re
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from time import monotonic
from typing import Literal
lazy from collections.abc import Callable, Generator

lazy from ib_async import IB, Contract, ExecutionFilter, Order, RequestError
lazy from ib_async import Stock as IbStock

from quant_trading.broker.ib import IbBroker, execution_from, order_from
from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import MAX_CONTRACT_ID
from quant_trading.instruction_broker.events import Messages
from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    Execution,
    OrderEvent,
    Problem,
    ReadError,
    Reply,
    Stock,
    Timing,
    WorkingOrder,
    recent_bars,
)
lazy from quant_trading.broker.ib import Connection
lazy from quant_trading.broker.port import BrokerOrder
lazy from quant_trading.instruction_broker.port import (
    InstructionBroker,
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
    reads.connect()
    try:
        messages = Messages(connection.client_id)
        with messages.observe(ib):
            broker = _PaperBroker(connection, ib, reads, messages)
            yield broker
    finally:
        reads.disconnect()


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
        self.account_type = self._check_account()

    def _check_account(self) -> str:
        """Recheck before each write. A mismatch invalidates the session."""
        try:
            return self._verified_type()
        except BrokerError:
            self._reads.disconnect()
            raise

    def _verified_type(self) -> str:
        kind = self._reads.account_summary().account_type
        if self._ib.managedAccounts() != [self._connection.account]:
            message = 'IB must manage only the configured paper account'
            raise BrokerError(message)
        if not kind or not kind.strip() or 'LIVE' in kind.upper():
            message = 'IB reports a missing or live account type'
            raise BrokerError(message)
        return kind

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        if not all(field.strip() for field in (symbol, primary_exchange, currency)):
            message = 'a stock needs a symbol, primary exchange and currency'
            raise BrokerError(message)
        listing = (symbol, primary_exchange, currency)
        # A failed refresh must invalidate an earlier qualification.
        self._contracts.pop(listing, None)
        query = IbStock(symbol, 'SMART', currency, primaryExchange=primary_exchange)
        found = _read(lambda: self._ib.reqContractDetails(query))
        if len(found) != 1:
            message = f'expected one stock contract, IB returned {len(found)}'
            raise BrokerError(message)
        contract = found[0].contract
        if (
            contract is None
            or (contract.symbol, contract.primaryExchange, contract.currency) != listing
            or contract.secType != 'STK'
            or found[0].stockType != 'COMMON'
            or type(contract.conId) is not int
            or not 0 < contract.conId < MAX_CONTRACT_ID
        ):
            message = f'IB did not return the requested common stock (stockType={found[0].stockType!r})'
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
        return self._reads.positions()

    def completed_orders(self) -> list[BrokerOrder]:
        return self._reads.completed_orders()

    def executions(self) -> list[Execution]:
        account = self._connection.account
        fills = _read(lambda: self._ib.reqExecutions(ExecutionFilter(acctCode=account)))

        def reported() -> bool:
            return all(fill.commissionReport.execId for fill in fills)

        _read(lambda: _wait(self._ib, reported, self._connection.request_seconds))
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
        rows = _read(
            lambda: self._ib.reqHistoricalData(
                contract,
                endDateTime='',
                durationStr='2 M',
                barSizeSetting='1 day',
                whatToShow=series,
                useRTH=True,
                formatDate=1,
                timeout=self._connection.request_seconds,
            )
        )
        if not rows or any(type(row.date) is not date for row in rows):
            message = 'IB returned no daily history or an invalid day'
            raise BrokerError(message)
        return [
            DailyBar(row.date, row.open, row.high, row.low, row.close, row.volume)
            for row in rows
        ]

    def daily_bars(self, stock: Stock, through: date) -> list[DailyBar]:
        return recent_bars(self.history(stock, 'TRADES'), through)

    def news_providers(self) -> dict[str, str]:
        return {row.code: row.name for row in _read(self._ib.reqNewsProviders)}

    def availability(self, stock: Stock) -> Availability:
        ib = self._ib
        contract = self._contract(stock)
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
            _read(lambda: _wait(ib, ready, self._connection.request_seconds))
            return Availability(
                _tick(ticker.shortable), _tick(ticker.shortableShares), tuple(errors)
            )
        finally:
            ib.streamErrorEvent -= on_error
            if not ended:
                _read(lambda: ib.cancelMktData(contract))

    def open_orders(self) -> list[WorkingOrder]:
        # Use only callbacks from this request. A Trade in ib_async's result can
        # still carry the previous answer's status, filled quantity or hold.
        self._listed.clear()
        messages = self._messages
        messages.open_rows.clear()
        messages.statuses.clear()
        _read(self._ib.reqAllOpenOrders)
        result: dict[WorkingOrder, Order] = {}
        seen: set[tuple[int, int]] = set()
        for trade in messages.open_rows:
            order = trade.order
            key = (order.clientId, order.orderId)
            if key in seen:
                message = 'IB returned duplicate open order ids for one client'
                raise BrokerError(message)
            seen.add(key)
            if key in messages.statuses:
                trade.orderStatus = messages.statuses[key]
            row = order_from(trade, self._connection.account, completed=False)
            result[WorkingOrder(row, trade.orderStatus.whyHeld)] = order
        self._listed = result
        return list(result)

    def events(self) -> tuple[OrderEvent, ...]:
        return tuple(self._messages.events)

    def _send(self, order: Order, send: Callable[[], object]) -> Reply:
        messages = self._messages
        start = len(messages.events)
        messages.own_ids.add(order.orderId)
        failure = ''
        try:
            send()
            _wait(
                self._ib,
                lambda: bool(messages.since(start, order.orderId)),
                self._connection.request_seconds,
            )
        except RequestError as error:
            messages.events.append(
                OrderEvent(
                    datetime.now(UTC),
                    self._connection.client_id,
                    order.orderId,
                    error=Problem(error.code, error.message),
                )
            )
        except (OSError, ValueError) as error:
            failure = type(error).__name__
        return Reply(
            order.orderRef,
            self._connection.client_id,
            order.orderId,
            messages.since(start, order.orderId),
            failure,
        )

    def place(self, request: Request) -> Reply:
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
        return self._send(order, lambda: self._ib.placeOrder(contract, order))

    def cancel(self, order: WorkingOrder) -> Reply:
        row = order.order
        if (
            row.client_id != self._connection.client_id
            or row.order_id <= 0
            or order not in self._listed
        ):
            message = 'cancel needs an order listed under this client id'
            raise BrokerError(message)
        self._check_account()
        original = self._listed.pop(order)
        return self._send(original, lambda: self._ib.cancelOrder(original))
