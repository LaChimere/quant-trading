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
    Contract,
    ContractDetails,
    ExecutionFilter,
    MarketDataType,
    Order,
    OrderStatus,
    RequestError,
    Trade,
)
lazy from ib_async import Stock as IbStock

from quant_trading.broker.ib import (
    IbBroker,
    execution_from,
    listed_from,
    order_from,
    positions_from,
)
from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import MAX_CONTRACT_ID
from quant_trading.instruction_broker.events import Messages
from quant_trading.instruction_broker.port import (
    FINISHED,
    NOT_SUBSCRIBED,
    Availability,
    DailyBar,
    Execution,
    Problem,
    ReadError,
    Reply,
    SessionError,
    SessionFault,
    Stock,
    Timing,
    WorkingOrder,
    recent_bars,
    wait_budget,
)
lazy from quant_trading.broker.ib import Connection
lazy from quant_trading.broker.port import BrokerOrder, ListedOrder
lazy from quant_trading.instruction_broker.port import (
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
) -> Generator[PaperBroker]:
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
    messages = Messages(connection.client_id, connection.account)
    reads = IbBroker(connection, gateway=ib, inspect_summary=messages.check_summary)
    with messages.observe(ib):
        try:
            reads.connect()
        except BrokerError as error:
            raise _explained(error, messages) from None
        try:
            yield PaperBroker(connection, ib, reads, messages)
        finally:
            reads.disconnect()


def _explained(error: BrokerError, messages: Messages) -> BrokerError:
    """Attach what the account check saw. A lost connection has its own message."""
    if isinstance(error, SessionError) or messages.fault in {None, SessionFault.CLOSED}:
        return error
    return SessionError(str(error), messages.fault)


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


class SnapshotError(SessionError):
    """The account or order snapshot changed before dispatch."""


class PaperBroker:
    """One checked paper session. Guard writes at the last synchronous step."""

    def __init__(
        self, connection: Connection, ib: IB, reads: IbBroker, messages: Messages
    ) -> None:
        self._connection = connection
        self._ib = ib
        self._reads = reads
        self._messages = messages
        self._contracts: dict[tuple[str, str, str], Contract] = {}
        self._listed: dict[WorkingOrder | ListedOrder, Order] = {}
        self._submitted: set[str] = set()
        self.account_type = self._check_account()

    def _budget(self, seconds: float | None) -> float:
        limit = self._connection.request_seconds
        return limit if seconds is None else min(limit, wait_budget(seconds))

    def _check_account(self) -> str:
        """Recheck before each write. A mismatch invalidates the session."""
        try:
            return self._verified_type()
        except BrokerError as error:
            explained = _explained(error, self._messages)
            self._reads.disconnect()
            raise explained from None

    def _verified_type(self) -> str:
        kind = self._reads.account_summary().account_type
        if self._ib.managedAccounts() != [self._connection.account]:
            message = 'IB must manage only the configured paper account'
            raise BrokerError(message)
        if not kind or not kind.strip() or 'LIVE' in kind.upper():
            message = 'IB reports a missing or live account type'
            if kind is None:
                # No row came, so no callback could note that the type is missing.
                fault = self._messages.fault or SessionFault.TYPE_MISSING
                raise SessionError(message, fault)
            raise BrokerError(message)
        self.check_session()
        return kind

    def check_session(self) -> None:
        """Refuse even transient foreign rows or a recovered connection."""
        if self._messages.invalid or not self._ib.isConnected():
            message = 'paper session invalid'
            raise SnapshotError(message, self._messages.fault or SessionFault.CLOSED)

    def check_snapshot(self) -> None:
        """Reject reads that later or contradictory reports may have outdated."""
        self.check_session()
        if self._messages.changed:
            message = 'snapshot changed'
            raise SnapshotError(message)

    def saw_reference(self, ref: str) -> bool:
        """Include superseded or terminal rows omitted from the working list."""
        return ref in self._messages.references

    def current_time(self) -> datetime:
        """Read the Gateway clock."""
        return _read(self._ib.reqCurrentTime)

    def listings(
        self, symbol: str, exchange: str, currency: str
    ) -> list[ContractDetails]:
        """Keep ambiguity and stock type visible to the operator."""
        query = IbStock(symbol, 'SMART', currency, primaryExchange=exchange)
        return _read(lambda: self._ib.reqContractDetails(query))

    def resolve(self, symbol: str, primary_exchange: str, currency: str) -> Stock:
        """Qualify exactly one common stock."""
        if not all(field.strip() for field in (symbol, primary_exchange, currency)):
            message = 'a stock needs a symbol, primary exchange and currency'
            raise BrokerError(message)
        self._contracts.pop((symbol, primary_exchange, currency), None)
        return self.qualify(
            symbol,
            primary_exchange,
            currency,
            self.listings(symbol, primary_exchange, currency),
        )

    def qualify(
        self,
        symbol: str,
        primary_exchange: str,
        currency: str,
        found: list[ContractDetails],
    ) -> Stock:
        """Use a stock from the current lookup only if all fields match."""
        listing = (symbol, primary_exchange, currency)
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
        query = IbStock(symbol, 'SMART', currency, primaryExchange=primary_exchange)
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
        """Get signed whole shares."""
        self._messages.ask('positions')
        return self._reads.positions()

    def holdings(self) -> dict[int, tuple[int, Decimal | None]]:
        """Get signed shares and USD stock cost on the same read.

        The orders are read first. A command that then calls `open_orders` has
        one list before the positions and one after them. `check_snapshot`
        accepts the positions only if the two agree.
        """
        # Reduce and cancel have no execution request. Invalidate on a live
        # fill just as for a fill after the execution list's end marker.
        self._messages.finished.add('executions')
        self._snapshot()
        self._messages.ask('positions')
        rows = _read(self._ib.reqPositions)
        positions = positions_from(rows, self._connection.account)
        return {
            row.contract.conId: (
                positions[row.contract.conId],
                row.avgCost
                if row.contract.secType == 'STK' and row.contract.currency == 'USD'
                else None,
            )
            for row in rows
            if row.contract.conId in positions
        }

    def completed_orders(self) -> list[BrokerOrder]:
        """Preserve every completion before the library merges repeated ids."""
        self._messages.ask('completed')
        start = len(self._messages.completed)
        self._reads.completed_orders()
        return [
            order_from(row, self._connection.account, completed=True)
            for row in self._messages.completed[start:]
        ]

    def executions(self, *, wait_seconds: float | None = None) -> list[Execution]:
        """Pair raw executions with their commission reports."""
        budget = self._budget(wait_seconds)
        account = self._connection.account
        self._messages.ask('executions')
        start = len(self._messages.fills)
        _read(lambda: self._ib.reqExecutions(ExecutionFilter(acctCode=account)))
        fills = self._messages.fills[start:]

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
                    report.currency
                    if re.fullmatch(r'[A-Z]{3}', report.currency)
                    else '',
                )
            )
        return result

    def history(
        self, stock: Stock, series: Literal['TRADES', 'FEE_RATE']
    ) -> list[DailyBar]:
        """Read daily observations."""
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

    def daily_bars(
        self, stock: Stock, through: date, *, now: datetime
    ) -> list[DailyBar]:
        """Require a complete sequence of daily bars."""
        return recent_bars(self.history(stock, 'TRADES'), through, now=now)

    def availability(
        self, stock: Stock, *, wait_seconds: float | None = None
    ) -> Availability:
        """Read borrow ticks and quotes, delayed if there is no live subscription.

        The wait applies to each of the two requests. A session fault ends the
        read with SessionError, before any further request.
        """
        budget = self._budget(wait_seconds)
        contract = self._contract(stock)
        live = self._quote(contract, budget)
        refused = any(error.code in NOT_SUBSCRIBED for error in live.errors)
        if live.halted or not refused:
            return live
        # Sessions here are always paper. A live account must have live data.
        self._request_type(MarketDataType.DELAYED)
        try:
            delayed = self._quote(contract, budget)
        finally:
            if not self._messages.invalid:
                self._request_type(MarketDataType.LIVE)
        return replace(delayed, live_errors=live.errors)

    def _request_type(self, kind: MarketDataType) -> None:
        """End the session if the type of the next stream would be unknown."""
        try:
            self._ib.reqMarketDataType(kind)
        except Exception:
            self._messages.request_failed()
            self.check_session()
            raise

    def _quote(self, contract: Contract, budget: float) -> Availability:
        """Read one subscription of the type last requested."""
        ib, messages = self._ib, self._messages
        messages.check_managed(ib.managedAccounts())
        self.check_session()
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
        (request,) = ib.streams(contract)

        def quote() -> Availability:
            source, halted = messages.halt(request)
            bid, ask, last, close = (
                price if ticker.defaults.isPrice(price) else None
                for price in (ticker.bid, ticker.ask, ticker.last, ticker.close)
            )
            return Availability(
                _tick(ticker.shortable),
                _tick(ticker.shortableShares),
                tuple(errors),
                bid,
                ask,
                last,
                close,
                # IB can refuse a stream just after a 0. A halt still counts.
                None if ended and halted == 0 else halted,
                source,
            )

        def ready() -> bool:
            return messages.invalid or ended or quote().arrived

        ib.streamErrorEvent += on_error
        try:
            _read(lambda: _wait(ib, ready, budget))
            self.check_session()
            return quote()
        finally:
            ib.streamErrorEvent -= on_error
            if not ended:
                _read(lambda: ib.cancelMktData(contract))

    def _snapshot(self) -> list[tuple[Trade, str | None]]:
        """Join only this read's callbacks, including overlapping live updates."""
        self._listed.clear()
        messages = self._messages
        messages.ask_orders()
        while 'orders' not in messages.finished:
            # Each request returns after at least one end marker, or raises.
            messages.order_requests += 1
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
            # Even a superseded row must belong to this account.
            listed_from(update, self._connection.account)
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
        messages.progress.settle()
        return result

    def open_orders(self) -> list[WorkingOrder]:
        """List working orders from all clients."""
        result: list[WorkingOrder] = []
        listed: dict[WorkingOrder | ListedOrder, Order] = {}
        for trade, hold in self._snapshot():
            # The shared converter expects an unsigned id. A manual order can
            # have a negative id, which cannot be used to cancel it here.
            number = trade.order.orderId
            source = trade
            if number < 0:
                source = replace(trade, order=replace(trade.order, orderId=0))
            row = order_from(source, self._connection.account, completed=False)
            working = WorkingOrder(
                replace(row, order_id=number),
                hold,
                trade.orderStatus.remaining if hold is not None else None,
            )
            result.append(working)
            listed[working] = trade.order
        self._listed = listed
        return result

    def listed_orders(self) -> list[ListedOrder]:
        """Read minimal identities for cancellation."""
        rows = [
            (listed_from(trade, self._connection.account), trade.order)
            for trade, _ in self._snapshot()
        ]
        self._listed = dict(rows)
        return [row for row, _ in rows]

    def events(self) -> tuple[OrderEvent, ...]:
        """Return all observed order callbacks."""
        return tuple(self._messages.events)

    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        """Wait for further order callbacks."""
        start = len(self._messages.events)
        _read(lambda: self._ib.sleep(wait_budget(seconds)))
        return tuple(self._messages.events[start:])

    def system_errors(self) -> tuple[Problem, ...]:
        """Return system errors for this connection."""
        return tuple(self._messages.system_errors)

    def _send(
        self,
        order: Order,
        send: Callable[[], object],
        budget: float,
        *,
        cancelling: bool,
        prepare: Callable[[int], None] | None,
    ) -> Reply:
        messages = self._messages
        if prepare is not None:
            self.check_snapshot()
            prepare(order.orderId)
            self.check_snapshot()
        start = len(messages.events)
        messages.own_ids.add(order.orderId)
        failure, fault = '', None
        try:
            send()
            # The operator exits after this call. Allow a hold or rejection
            # to follow the first acknowledgement during the same short wait.
            _wait(
                self._ib,
                lambda: (
                    messages.invalid
                    or (prepare is None and bool(messages.since(start, order.orderId)))
                ),
                budget,
            )
        except (OSError, ValueError) as error:
            failure = type(error).__name__
        if messages.invalid or not self._ib.isConnected():
            failure = 'paper session invalid'
            fault = messages.fault or SessionFault.CLOSED
        return Reply(
            order.orderRef,
            self._connection.client_id,
            order.orderId,
            messages.since(start, order.orderId),
            failure,
            cancelling=cancelling,
            session_fault=fault,
        )

    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        prepare: Callable[[int], None] | None = None,
    ) -> Reply:
        """Submit once, after the caller persists its intent."""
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
        self._submitted.add(request.order_ref)
        return self._send(
            order,
            lambda: self._ib.placeOrder(contract, order),
            budget,
            cancelling=False,
            prepare=prepare,
        )

    def cancel(
        self,
        order: WorkingOrder | ListedOrder,
        *,
        wait_seconds: float | None = None,
        prepare: Callable[[int], None] | None = None,
    ) -> Reply:
        """Request cancellation of an order from the last list."""
        budget = self._budget(wait_seconds)
        row = order.order if isinstance(order, WorkingOrder) else order
        if (
            row.client_id != self._connection.client_id
            or row.order_id is None
            or row.order_id <= 0
            or order not in self._listed
        ):
            message = 'cancel needs an order listed under this client id'
            raise BrokerError(message)
        self._check_account()
        original = self._listed.pop(order)
        return self._send(
            original,
            lambda: self._ib.cancelOrder(original),
            budget,
            cancelling=True,
            prepare=prepare,
        )
