"""The `Broker` port over ib_async (design section 4.8).

Each read asks IB Gateway again and turns ib_async's records into the
program's own. A record of another account, a share count that is not a whole
number, a side or a bar the program does not know: each stops the read with a
`BrokerError`. ib_async by default answers a refused or timed-out request with
an empty list, which would read as "no orders" or "no positions"; this module
makes it raise instead.
"""

import logging
import socket
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
lazy from collections.abc import Callable, Iterable, Sequence

lazy from ib_async import (
    IB,
    AccountValue,
    BarData,
    Contract,
    ContractDetails,
    ExecutionFilter,
    Fill,
    Order,
    Position,
    RequestError,
    StartupFetchNONE,
    Trade,
)

from quant_trading.broker.hours import HoursError, parse_hours
from quant_trading.broker.port import (
    MAX_CANCELS_PER_CONNECTION,
    AccountFigure,
    AccountSummary,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
    ListedOrder,
    PortClosedError,
    StaleCompletedOrderError,
    require_years,
)
from quant_trading.common.checks import MAX_CONTRACT_ID, MAX_SHARES
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.hours import TradingHours

_ACCOUNT_TYPE_TAG = 'AccountType'
_ORDER_SIDES = {'BUY': Side.BUY, 'SELL': Side.SELL}
_EXECUTION_SIDES = {'BOT': Side.BUY, 'SLD': Side.SELL}
_WHAT_TO_SHOW: dict[Series, Literal['TRADES', 'ADJUSTED_LAST']] = {
    Series.TRADES: 'TRADES',
    Series.ADJUSTED_LAST: 'ADJUSTED_LAST',
}
_BAR_PRICES = 4


@dataclass(frozen=True, slots=True)
class Connection:
    """Where IB Gateway is, and the one account and client id the program uses."""

    host: str
    port: int
    client_id: int
    account: str
    connect_seconds: float
    """How long to wait for the connection."""
    request_seconds: float
    """How long to wait for the answer to one request."""


def quiet_ib_logging() -> None:
    """Keep ib_async's log records, which hold whole account records, off the screen."""
    for name in ('ib_async', 'asyncio'):
        logger = logging.getLogger(name)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False


def _whole(what: str, value: object, *, minimum: int) -> int:
    """Return a share count IB sent as a decimal, refusing a fraction or a wild value."""
    if type(value) is not Decimal or not value.is_finite():
        message = f'IB reports {what} that is not a number'
        raise BrokerError(message)
    if value != value.to_integral_value() or not minimum <= value <= MAX_SHARES:
        message = f'IB reports {what} that is not a whole number of shares in range'
        raise BrokerError(message)
    return int(value)


def _id(what: str, value: object, *, minimum: int) -> int:
    """Return an id IB sent, refusing anything that is not a whole number in range."""
    if type(value) is not int or not minimum <= value < MAX_CONTRACT_ID:
        message = f'IB reports {what} that is not an id'
        raise BrokerError(message)
    return value


def _own(what: str, account: str, expected: str) -> None:
    """Refuse a record that does not name the bound account.

    The Gateway manages that account only, so any other name, an empty one
    included, means the record cannot be placed. Dropping it could hide a
    working order.
    """
    if account != expected:
        message = f'IB returned {what} that does not name the configured account'
        raise BrokerError(message)


_OPTIONAL_FIGURES = frozenset({AccountFigure.SETTLED_CASH})


def summary_from(values: Iterable[AccountValue], account: str) -> AccountSummary:
    """Build the account's figures from IB's account-summary rows.

    The net value and the cash must each be there once. IB may leave the
    settled cash out, as it did for a paper account; when it sends a row
    for it, that row must be usable like the others.
    """
    rows = [value for value in values if value.account == account]
    figures: dict[AccountFigure, Decimal] = {}
    currencies: set[str] = set()
    for figure in AccountFigure:
        found = [row for row in rows if row.tag == figure.value]
        if not found and figure in _OPTIONAL_FIGURES:
            continue
        amount = found[0].decimalValue if len(found) == 1 else None
        if amount is None or not amount.is_finite():
            message = f'IB reports no single usable {figure.value} for the account'
            raise BrokerError(message)
        figures[figure] = amount
        currencies.add(found[0].currency)
    if len(currencies) != 1 or not next(iter(currencies)):
        message = "IB reports the account's figures in more than one currency, or none"
        raise BrokerError(message)
    types = [row.value for row in rows if row.tag == _ACCOUNT_TYPE_TAG]
    if len(set(types)) > 1:
        message = 'IB reports more than one account type for the account'
        raise BrokerError(message)
    return AccountSummary(
        account_type=types[0] if types else None,
        currency=currencies.pop(),
        net_liquidation=figures[AccountFigure.NET_LIQUIDATION],
        total_cash=figures[AccountFigure.TOTAL_CASH],
        settled_cash=figures.get(AccountFigure.SETTLED_CASH),
    )


def positions_from(rows: Iterable[Position], account: str) -> dict[int, int]:
    """Build the shares held per contract id from IB's position rows.

    IB sends a row with zero for a position that was closed; it is left out.
    A short position is returned as it is, for the checks to stop on.
    """
    held: dict[int, int] = {}
    seen: set[int] = set()
    for row in rows:
        _own('a position', row.account, account)
        contract_id = _id("a position's contract", row.contract.conId, minimum=1)
        shares = _whole('a position', row.position, minimum=-MAX_SHARES)
        # A second row is refused also when one of the two says zero.
        if contract_id in seen:
            message = 'IB reports two positions in one contract'
            raise BrokerError(message)
        seen.add(contract_id)
        if shares:
            held[contract_id] = shares
    return dict(sorted(held.items()))


def order_from(trade: Trade, account: str, *, completed: bool) -> BrokerOrder:
    """Build one order from a row of IB's open or completed list.

    An open order must say how many shares it is for. A completed one may
    not: IB can report zero or nothing there, and the filled quantity is what
    recovery reads.
    """
    kind = 'a completed order' if completed else 'an open order'
    order, status = trade.order, trade.orderStatus
    _own(kind, order.account, account)
    side = _ORDER_SIDES.get(order.action) if type(order.action) is str else None
    if side is None:
        message = f'IB reports {kind} that is neither a buy nor a sell'
        raise BrokerError(message)
    if type(status.status) is not str or not status.status:
        message = f'IB reports {kind} without a status'
        raise BrokerError(message)
    texts = (order.orderRef, order.orderType, order.tif)
    if any(type(text) is not str for text in texts):
        message = f'IB reports {kind} with a reference, type or time in force that is not text'
        raise BrokerError(message)
    filled = order.filledQuantity if completed else status.filled
    if completed and order.totalQuantity is None:
        quantity = 0
    else:
        quantity = _whole(
            f"{kind}'s quantity", order.totalQuantity, minimum=0 if completed else 1
        )
    return BrokerOrder(
        order_ref=order.orderRef,
        perm_id=_id(f"{kind}'s permId", order.permId or status.permId, minimum=0),
        order_id=_id(f"{kind}'s order id", order.orderId, minimum=0),
        client_id=_id(f"{kind}'s client id", order.clientId, minimum=0),
        contract_id=_id(f"{kind}'s contract", trade.contract.conId, minimum=1),
        side=side,
        quantity=quantity,
        order_type=order.orderType,
        time_in_force=order.tif,
        status=status.status,
        filled_quantity=(
            None
            if filled is None
            else _whole(f"{kind}'s filled quantity", filled, minimum=0)
        ),
    )


def _usable_id(value: object) -> int | None:
    """Return an id IB sent if a cancel can name it, else None."""
    return value if type(value) is int and 0 < value < MAX_CONTRACT_ID else None


def listed_from(trade: Trade, account: str) -> ListedOrder:
    """Build what cancelling needs from a row of IB's open list.

    Nothing about quantity, side or type is read, so no order placed by hand
    can stop this read. An order of another account still stops it: it
    cannot be placed, and dropping it could hide a working order.
    """
    order, status = trade.order, trade.orderStatus
    _own('an open order', order.account, account)
    reference, word = order.orderRef, status.status
    return ListedOrder(
        order_ref=reference if type(reference) is str else '',
        perm_id=_usable_id(order.permId or status.permId),
        order_id=_usable_id(order.orderId),
        client_id=_usable_id(order.clientId),
        status=word if type(word) is str else '',
    )


def completed_from(
    trades: Iterable[Trade], account: str, *, seen_open: frozenset[int] = frozenset()
) -> list[BrokerOrder]:
    """Build the completed orders, refusing a record that an open order left behind.

    ib_async keeps one record per permanent id for the whole connection.
    When IB reports an order as completed that ib_async already holds a
    record of, it keeps that record and copies only the final status onto
    it, so the quantities are those of the open order (`wrapper.py`,
    `completedOrder`). Only an open-order message sets a record's
    `serverOrder`, whenever it arrives: in an answer, in one that then
    failed, or unasked, also while this very request is running. A record
    made from a completed order has none. So a record with a `serverOrder`
    is refused, and so is one without a permanent id, because ib_async files
    all of those under one record. A new connection reads the order afresh.
    """
    orders: list[BrokerOrder] = []
    stale = False
    for trade in trades:
        perm_id = trade.order.permId or trade.orderStatus.permId
        if perm_id == 0:
            message = 'IB lists a completed order without a permanent id'
            raise BrokerError(message)
        orders.append(order_from(trade, account, completed=True))
        stale |= trade.serverOrder is not None or perm_id in seen_open
    if stale:
        message = (
            'IB lists a completed order that this connection has seen as open; '
            'its quantities can only be read on a new connection'
        )
        raise StaleCompletedOrderError(message)
    return orders


def execution_from(fill: Fill, account: str) -> BrokerExecution:
    """Build one execution from a row of IB's execution list."""
    execution = fill.execution
    _own('an execution', execution.acctNumber, account)
    side = _EXECUTION_SIDES.get(execution.side)
    if side is None or not execution.execId:
        message = 'IB reports an execution without an id or a known side'
        raise BrokerError(message)
    price = execution.price
    if type(price) is not Decimal or not price.is_finite() or price <= 0:
        message = 'IB reports an execution without a usable price'
        raise BrokerError(message)
    if execution.time.utcoffset() is None:
        message = 'IB reports an execution whose time has no time zone'
        raise BrokerError(message)
    return BrokerExecution(
        execution_id=execution.execId,
        order_ref=execution.orderRef,
        perm_id=_id("an execution's permId", execution.permId, minimum=0),
        order_id=_id("an execution's order id", execution.orderId, minimum=0),
        client_id=_id("an execution's client id", execution.clientId, minimum=0),
        contract_id=_id("an execution's contract", fill.contract.conId, minimum=1),
        side=side,
        quantity=_whole("an execution's shares", execution.shares, minimum=1),
        cumulative_quantity=_whole(
            "an execution's cumulative quantity", execution.cumQty, minimum=1
        ),
        price=price,
        at=execution.time,
    )


def bars_from(rows: Sequence[BarData]) -> list[Bar]:
    """Build daily bars from IB's rows, refusing an empty answer and a bar with a gap.

    Whether the prices and days make a history is for the snapshot store and
    the data checks. A timed-out history request answers with no rows.
    """
    if not rows:
        message = 'IB returned no bars'
        raise BrokerError(message)
    bars: list[Bar] = []
    for row in rows:
        prices = [
            price
            for price in (row.open, row.high, row.low, row.close)
            if type(price) is Decimal
        ]
        # A daily bar's date is a plain date; a datetime is a date too, and is refused.
        if type(row.date) is not date or len(prices) != _BAR_PRICES:
            message = 'IB returned a bar that is not a daily bar with four prices'
            raise BrokerError(message)
        bars.append(Bar(row.date, *prices))
    return bars


def hours_from(details: ContractDetails) -> TradingHours:
    """Read the hours from an instrument's contract details."""
    try:
        return parse_hours(
            details.timeZoneId, details.liquidHours, details.tradingHours
        )
    except HoursError as error:
        message = f'IB reports trading hours the program cannot read: {error}'
        raise BrokerError(message) from None


_REFUSED = 'refused the connection'


def _silent(seconds: float) -> str:
    return f'did not answer within {seconds:g} s'


def _closed_port(host: str, port: int, seconds: float) -> str:
    """Try a host's addresses as asyncio does for ib_async: in turn, in one budget."""
    deadline = time.monotonic() + seconds
    reasons: set[str] = set()
    for address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        left = deadline - time.monotonic()
        if left <= 0:
            return _silent(seconds)
        try:
            with closing(socket.socket(*address[:3])) as probe:
                probe.settimeout(left)
                probe.connect(address[4])
        except ConnectionRefusedError:
            reasons.add(_REFUSED)
        except TimeoutError:
            return _silent(seconds)
        except OSError:
            reasons.add('')
        else:
            return ''
    return _REFUSED if reasons == {_REFUSED} else ''


def _connected(connection: Connection, given: IB | None) -> IB:
    """Connect without fetching anything and check the managed accounts.

    ib_async's `readonly` flag is set for every connection: it only leaves
    out ib_async's own order requests at startup and stops no cancel.
    """
    if connection.client_id == 0:
        # ib_async asks IB to send client 0 every order placed by hand, unasked.
        message = 'the client id must not be 0'
        raise BrokerError(message)
    quiet_ib_logging()
    ib = IB() if given is None else given
    ib.RequestTimeout = connection.request_seconds
    ib.RaiseRequestErrors = True
    try:
        ib.connect(
            connection.host,
            connection.port,
            clientId=connection.client_id,
            timeout=connection.connect_seconds,
            readonly=True,
            account=connection.account,
            fetchFields=StartupFetchNONE,
        )
    except (OSError, TimeoutError) as error:
        message = f'cannot connect to IB ({type(error).__name__})'
        # ib_async sends its greeting as soon as TCP is up, and waits for the
        # API only after it. Without one the failure was the port's.
        if ib.client.conn.numMsgSent == 0:
            if isinstance(error, ConnectionRefusedError):
                raise PortClosedError(message, _REFUSED) from None
            if isinstance(error, TimeoutError):
                silent = _silent(connection.connect_seconds)
                raise PortClosedError(message, silent) from None
        raise BrokerError(message) from None
    managed = ib.managedAccounts()
    if managed != [connection.account]:
        ib.disconnect()
        message = (
            f'IB manages {len(managed)} account(s) and they are not exactly '
            'the configured one'
        )
        raise BrokerError(message)
    return ib


def _asked[T](ib: IB | None, what: str, request: Callable[[IB], T]) -> T:
    """Run one request, turning every way it can fail into a `BrokerError`."""
    if ib is None or not ib.isConnected():
        message = f'not connected to IB; cannot read {what}'
        raise BrokerError(message)
    try:
        return request(ib)
    except TimeoutError:
        message = f'IB did not answer the request for {what} in time'
        raise BrokerError(message) from None
    except RequestError as error:
        # IB's own message can hold the account id; only its code is shown.
        message = f'IB refused the request for {what} (error {error.code})'
        raise BrokerError(message) from None
    except OSError as error:
        message = f'the connection failed while reading {what} ({type(error).__name__})'
        raise BrokerError(message) from None


class IbBroker:
    """Read one account's records from IB Gateway through ib_async."""

    def __init__(
        self,
        connection: Connection,
        *,
        gateway: IB | None = None,
        inspect_summary: Callable[[str, str, str], None] | None = None,
    ) -> None:
        """Remember where to connect; `gateway` replaces ib_async's client in a test."""
        self._connection = connection
        self._given = gateway
        self._inspect_summary = inspect_summary
        self._ib: IB | None = None

    def closed_port(self) -> str:
        """Open a plain connection to the port and close it again."""
        asked = self._connection
        try:
            return _closed_port(asked.host, asked.port, asked.connect_seconds)
        except OSError:
            return ''

    def connect(self) -> None:
        """Connect without fetching anything, then check the managed accounts."""
        if self._ib is not None:
            message = 'already connected to IB'
            raise BrokerError(message)
        self._ib = _connected(self._connection, self._given)

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        ib, self._ib = self._ib, None
        if ib is not None:
            ib.disconnect()

    def _ask[T](self, what: str, request: Callable[[IB], T]) -> T:
        """Run one request on this broker's connection."""
        return _asked(self._ib, what, request)

    def account_summary(self) -> AccountSummary:
        """Subscribe to the account summary anew, so that the figures are current.

        ib_async keeps every summary row of the connection under its account,
        tag and currency, without the request it answered, and returns them
        all. So the kept rows are dropped first, and while this request runs
        a row is kept only when it names this request. A figure that IB
        leaves out this time is then missing: it is neither the one an
        earlier request was given nor a late row of that request. ib_async
        subscribes again by itself after IB reports lost data; a read that
        kept a row of any subscription but the last is refused.
        """

        def request(ib: IB) -> list[AccountValue]:
            wrapper = ib.wrapper
            keep = wrapper.accountSummary
            answered: set[int] = set()
            types: set[str] = set()

            def keep_own(
                reqId: int,  # noqa: N803 - ib_async's name
                account: str,
                tag: str,
                value: str,
                currency: str,
            ) -> None:
                if self._inspect_summary is not None:
                    self._inspect_summary(account, tag, value)
                live = wrapper.subscriptions.account_summary()
                if live is not None and live.reqId == reqId:
                    answered.add(reqId)
                    if tag == _ACCOUNT_TYPE_TAG and account == self._connection.account:
                        types.add(value)
                    keep(reqId, account, tag, value, currency)

            wrapper.acctSummary.clear()
            wrapper.accountSummary = keep_own
            try:
                try:
                    ib.reqAccountSummary()
                    rows = ib.accountSummary(self._connection.account)
                    live = wrapper.subscriptions.account_summary()
                finally:
                    wrapper.accountSummary = keep
            except BaseException:
                # The request's own failure is the one to report.
                with suppress(OSError):
                    ib.cancelAccountSummary()
                raise
            ib.cancelAccountSummary()
            if answered - ({live.reqId} if live is not None else set()):
                # ib_async subscribes again by itself when IB says data was
                # lost; the rows it kept are then not the last answer alone.
                message = (
                    'the account summary was asked for again while it was read, '
                    'so its figures are not from one answer'
                )
                raise BrokerError(message)
            if len(types) > 1:
                # ib_async keeps one row per tag and currency: the last one.
                message = 'IB reports more than one account type for the account'
                raise BrokerError(message)
            return rows

        return summary_from(
            self._ask('the account summary', request), self._connection.account
        )

    def positions(self) -> dict[int, int]:
        """Ask IB for the positions and return the bound account's."""
        rows = self._ask('the positions', lambda ib: ib.reqPositions())
        return positions_from(rows, self._connection.account)

    def open_orders(self) -> list[BrokerOrder]:
        """Ask IB for the raw open-order list of every client.

        ib_async keeps a trade per order for the connection, with the status
        of the last status message. The filled quantities it kept are dropped
        first, so an order that comes without a status message this time has
        none, instead of the one an earlier read was given.
        """

        def request(ib: IB) -> list[Trade]:
            for kept in ib.wrapper.trades.values():
                kept.orderStatus.filled = None
                kept.orderStatus.remaining = None
            return ib.reqAllOpenOrders()

        trades = self._ask('the open orders', request)
        return [
            order_from(trade, self._connection.account, completed=False)
            for trade in trades
        ]

    def completed_orders(self) -> list[BrokerOrder]:
        """Ask IB for the completed orders it still lists, manual ones included.

        ib_async keeps a record per permanent id and, for an order it has a
        record of, copies only the status of a later answer onto it. The
        records that earlier completed-order answers left are dropped first,
        so the quantities are those of this answer.
        """

        def request(ib: IB) -> list[BrokerOrder]:
            wrapper = ib.wrapper

            def seen_open() -> set[int]:
                return {
                    kept.order.permId
                    for kept in wrapper.trades.values()
                    if kept.serverOrder is not None
                }

            before = seen_open()
            for perm_id, kept in list(wrapper.permId2Trade.items()):
                if kept.serverOrder is None:
                    del wrapper.permId2Trade[perm_id]
                    wrapper.trades.pop(perm_id, None)
            trades = ib.reqCompletedOrders(apiOnly=False)
            # An open-order message can also arrive while the request runs.
            return completed_from(
                trades,
                self._connection.account,
                seen_open=frozenset(before | seen_open()),
            )

        return self._ask('the completed orders', request)

    def executions(self) -> list[BrokerExecution]:
        """Ask IB for the account's executions, every revision of each."""
        account = self._connection.account
        fills = self._ask(
            'the executions',
            lambda ib: ib.reqExecutions(ExecutionFilter(acctCode=account)),
        )
        return [execution_from(fill, account) for fill in fills]

    def _details(self, contract_id: int) -> tuple[Contract, ContractDetails]:
        """Ask IB for the one contract a contract id names, with its details."""
        found = self._ask(
            'the contract details',
            lambda ib: ib.reqContractDetails(Contract(conId=contract_id)),
        )
        contract = found[0].contract if len(found) == 1 else None
        if contract is None or contract.conId != contract_id:
            message = f'IB does not know contract {contract_id} as one contract'
            raise BrokerError(message)
        return contract, found[0]

    def daily_bars(self, contract_id: int, series: Series, *, years: int) -> list[Bar]:
        """Download one daily series of an instrument, from `years` back up to now."""
        require_years(years)
        contract, _ = self._details(contract_id)
        rows = self._ask(
            f'the {series.value} bars',
            lambda ib: ib.reqHistoricalData(
                contract,
                # ADJUSTED_LAST is served only up to now, which an empty end asks for.
                endDateTime='',
                durationStr=f'{years} Y',
                barSizeSetting='1 day',
                whatToShow=_WHAT_TO_SHOW[series],
                useRTH=True,
                formatDate=1,
                timeout=self._connection.request_seconds,
            ),
        )
        return bars_from(rows)

    def trading_hours(self, contract_id: int) -> TradingHours:
        """Ask IB for an instrument's contract details and read its hours."""
        return hours_from(self._details(contract_id)[1])


class IbCanceller:
    """Cancel one account's open orders through ib_async, under one client id.

    A cancel changes ib_async's own record of the order at once, before IB
    has answered. So a canceller is connected, asked for the list once, used
    for its cancels and disconnected; after a cancel it refuses to list
    again, and the next list is read on a new connection.

    IB answers a cancel it refuses with an error message, not with a failed
    request, so `cancel` returning says only that the cancel was written to
    the connection. Whether it worked shows in a later list.
    """

    def __init__(self, connection: Connection, *, gateway: IB | None = None) -> None:
        """Remember where to connect; `gateway` replaces ib_async's client in a test."""
        self._connection = connection
        self._given = gateway
        self._ib: IB | None = None
        self._listed: dict[int, tuple[ListedOrder, Order]] = {}
        self._cancels = 0

    def connect(self) -> None:
        """Connect without fetching anything, then check the managed accounts."""
        if self._ib is not None:
            message = 'already connected to IB'
            raise BrokerError(message)
        self._ib = _connected(self._connection, self._given)

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        ib, self._ib = self._ib, None
        self._listed = {}
        self._cancels = 0
        if ib is not None:
            ib.disconnect()

    def listed_orders(self) -> list[ListedOrder]:
        """Ask IB for the raw open-order list of every client."""
        if self._cancels:
            message = (
                'a cancel was sent on this connection; the open orders can '
                'be read again only on a new one'
            )
            raise BrokerError(message)
        # A list that fails must not leave the one before it cancellable.
        self._listed = {}
        trades = _asked(self._ib, 'the open orders', lambda ib: ib.reqAllOpenOrders())
        listed: list[ListedOrder] = []
        held: dict[int, tuple[ListedOrder, Order]] = {}
        for trade in trades:
            order = listed_from(trade, self._connection.account)
            listed.append(order)
            if (
                order.client_id == self._connection.client_id
                and order.order_id is not None
            ):
                if order.order_id in held:
                    # A cancel names an order by this id: which of the two?
                    message = (
                        'IB lists two open orders of this client under one order id'
                    )
                    raise BrokerError(message)
                held[order.order_id] = (order, trade.order)
        self._listed = held
        return listed

    def cancel(self, order: ListedOrder) -> None:
        """Send IB a cancel for one order of the last list, placed under this client id."""
        if order.order_id is None or order.client_id != self._connection.client_id:
            message = (
                'an order can be cancelled only under the client id it was '
                'placed with, by its order id'
            )
            raise BrokerError(message)
        # The whole record must be the listed one: an order id alone could be
        # one that IB has since given to another order.
        known, held = self._listed.get(order.order_id, (None, None))
        if held is None or known != order:
            message = 'the order to cancel was not in the last list of open orders'
            raise BrokerError(message)
        if self._cancels >= MAX_CANCELS_PER_CONNECTION:
            message = (
                f'{MAX_CANCELS_PER_CONNECTION} cancels were sent on this '
                'connection; the rest need a new one'
            )
            raise BrokerError(message)
        self._cancels += 1
        _asked(self._ib, 'the cancel', lambda ib: ib.cancelOrder(held))
