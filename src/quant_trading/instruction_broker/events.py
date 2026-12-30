"""Keep IB messages before ib_async merges them with its local order state.

In ib_async 3.1 a warning can replace the status with ValidationError and a
cancel can set Cancelled locally. Neither is an orderStatus message from IB.
"""

import re
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from typing import Any
lazy from collections.abc import Callable, Generator
lazy from decimal import Decimal

lazy from ib_async import (
    IB,
    Contract,
    Execution,
    Fill,
    Order,
    OrderState,
    OrderStatus,
    Trade,
)

from quant_trading.instruction_broker.port import OrderEvent, Problem, SessionFault
from quant_trading.instruction_broker.progress import Progress
lazy from quant_trading.instruction_broker.port import Source

_PAPER_ACCOUNT = re.compile(r'DU[A-Z]?[0-9]+')
_LOSS_CODES = {
    502: SessionFault.API_ERROR,
    504: SessionFault.API_ERROR,
    507: SessionFault.API_ERROR,
    509: SessionFault.API_ERROR,
    1100: SessionFault.SERVER_LOST,
    1101: SessionFault.SERVER_RESTORED,
    1102: SessionFault.SERVER_RESTORED,
    1300: SessionFault.API_ERROR,
    2110: SessionFault.SERVER_LOST,
}
_SOURCES: dict[int | None, tuple[Source, int]] = {1: ('live', 49), 3: ('delayed', 90)}
"""The market data types that are used, each with its halt tick."""


def _managed_fault(names: list[str], account: str) -> SessionFault | None:
    """Compare the session's accounts with the only one it may have."""
    if names == [account]:
        return None
    if not names:
        return SessionFault.NO_ACCOUNT
    if not all(_PAPER_ACCOUNT.fullmatch(name) for name in names):
        return SessionFault.NOT_PAPER
    if account not in names:
        return SessionFault.NOT_CONFIGURED
    return SessionFault.EXTRA_ACCOUNT


_TOTALS = 'All'
_LEDGER = '$LEDGER-'


class Messages:
    """Observe one dedicated connection. Each order id belongs to one client."""

    def __init__(self, client_id: int, account: str) -> None:
        self.client_id = client_id
        self.account = account
        self.fault: SessionFault | None = None
        self.finished: set[str] = set()
        self.updated: set[str] = set()
        self.order_requests = 0
        self._order_ends = 0
        self._other_ends = 1
        self._extra_list = False
        self.progress = Progress(client_id)
        self.references: set[str] = set()
        self.completed: list[Trade] = []
        self.fills: list[Fill] = []
        self.events: list[OrderEvent] = []
        self.own_ids: set[int] = set()
        self.updates: list[Trade | OrderStatus] = []
        self.system_errors: list[Problem] = []
        self._data_types: dict[int, int | None] = {}
        self._generics: dict[tuple[int, int], float | None] = {}

    @property
    def invalid(self) -> bool:
        """Tell whether anything has ended the session."""
        return self.fault is not None

    @property
    def changed(self) -> bool:
        """Tell whether what was read may be outdated or incomplete."""
        return bool(self.updated) or self._extra_list or self.progress.doubtful

    def _fail(self, fault: SessionFault) -> None:
        """Keep the first cause. What follows it, such as a disconnect, is an effect."""
        if self.fault is None:
            self.fault = fault

    def check(self, account: str, tag: str = '', value: str = '') -> None:
        """Check every account row before any subscription filters."""
        if account != self.account:
            self._fail(
                SessionFault.OTHER_RECORD
                if account.strip()
                else SessionFault.UNNAMED_RECORD
            )
        elif tag == 'AccountType' and not value.strip():
            self._fail(SessionFault.TYPE_MISSING)
        elif tag == 'AccountType' and 'LIVE' in value.upper():
            self._fail(SessionFault.TYPE_LIVE)

    def check_summary(self, account: str, tag: str, value: str) -> None:
        """Check one account-summary row, ignoring IB's totals by currency.

        ib_async always asks for `$LEDGER:ALL`, and IB answers with totals over
        the session's accounts under the name `All`. They belong to no account.
        Reads take only rows that name the configured account, so nothing uses
        these. The managed accounts are checked separately.
        """
        if account == _TOTALS and tag.startswith(_LEDGER):
            return
        self.check(account, tag, value)

    def lost(self) -> None:
        """Remember the loss even after a reconnect."""
        self._fail(SessionFault.CLOSED)

    def request_failed(self) -> None:
        """End the session after a failed send left its state unknown."""
        self._fail(SessionFault.API_ERROR)

    def check_managed(self, names: list[str]) -> None:
        """Compare the accounts the session manages now with the only one allowed."""
        fault = _managed_fault(names, self.account)
        if fault is not None:
            self._fail(fault)

    def halt(self, request: int) -> tuple[Source | None, int | None]:
        """Return a market data stream's type and its halt code of 0, 1 or 2.

        Both are None unless IB reported exactly one usable type for the
        stream. The Ticker cannot show that the type changed, and it turns a
        fractional halt value into a whole one.
        """
        source, tick = _SOURCES.get(self._data_types.get(request), (None, 0))
        value = self._generics.get((request, tick))
        return source, int(value) if value in {0, 1, 2} else None

    def ask(self, section: str) -> None:
        """Expect a new answer. Its rows are not updates of an earlier one."""
        self.finished.discard(section)
        self.updated.discard(section)
        if section == 'positions':
            self.progress.positions_requested = True

    def ask_orders(self) -> None:
        """Expect a list of every client's orders, which can take two requests.

        Unasked, the Gateway sends this client's orders after connecting, with an
        end marker. That marker names no request, so a late one looks like the end
        of the answer. The list is taken as complete after more markers than the
        earlier requests and one unasked list can account for. Nothing in the
        protocol confirms that there is only one.
        """
        self.ask('orders')
        self.progress.start()
        self.updates.clear()
        self._other_ends = self.order_requests + 1

    def _orders_end(self) -> None:
        self._order_ends += 1
        self.progress.end()
        # More than one marker came unasked, so counting them proves nothing.
        self._extra_list |= self._order_ends > self.order_requests + 1
        if self._order_ends > self._other_ends:
            self.finished.add('orders')

    def _update(self, section: str) -> None:
        # End callbacks can share a network packet with the next live update.
        if section in self.finished:
            self.updated.add(section)

    def _watch(self, ib: IB, stack: ExitStack) -> None:
        wrapper = ib.wrapper

        def watch(name: str, inspect: Callable[..., None]) -> None:
            original = getattr(wrapper, name)

            def observed(*args: Any) -> None:
                inspect(*args)
                original(*args)

            setattr(wrapper, name, observed)
            stack.callback(setattr, wrapper, name, original)

        def managed(names: str) -> None:
            self.check_managed(list(filter(None, names.split(','))))

        def data_type(request: int, kind: int | None) -> None:
            same = self._data_types.setdefault(request, kind) == kind
            self._data_types[request] = kind if same else None

        def generic(request: int, tick: int, value: float | None) -> None:
            self._generics[request, tick] = value

        def position(account: str, *_: object) -> None:
            self.check(account)
            self._update('positions')

        def completed(contract: Contract, order: Order, state: OrderState) -> None:
            self.check(order.account)
            self.references.add(order.orderRef)
            self._update('completed')
            self.progress.past(
                (order.clientId, order.orderId, order.permId), order.filledQuantity
            )
            raw = state.completedStatus or state.status
            status = OrderStatus.terminalFromCompleted(raw) or raw
            self.completed.append(Trade(contract, order, OrderStatus(status=status)))

        def execution_row(
            reqId: int,  # noqa: N803 - ib_async callback name
            contract: Contract,
            execution: Execution,
        ) -> None:
            row = execution
            self.check(row.acctNumber)
            self.references.add(row.orderRef)
            self._update('executions')
            self.progress.past((row.clientId, row.orderId, row.permId), row.cumQty)
            # The library reuses the first fill for a repeated execution id.
            wrapper_exec(reqId, contract, row)
            fill = wrapper.fills[row.execId]
            self.fills.append(Fill(contract, row, fill.commissionReport, row.time))

        def execution_end(_request: int) -> None:
            self.finished.add('executions')

        wrapper_exec = wrapper.execDetails
        wrapper.execDetails = execution_row
        stack.callback(setattr, wrapper, 'execDetails', wrapper_exec)
        watch('managedAccounts', managed)
        watch('marketDataType', data_type)
        watch('tickGeneric', generic)
        watch('position', position)
        self._watch_accounts(watch, position)
        watch('completedOrder', completed)
        watch('positionEnd', lambda: self.finished.add('positions'))
        watch('openOrderEnd', self._orders_end)
        watch('completedOrdersEnd', lambda: self.finished.add('completed'))
        watch('execDetailsEnd', execution_end)

    def _watch_accounts(
        self,
        watch: Callable[[str, Callable[..., None]], None],
        position: Callable[[str], None],
    ) -> None:
        def multi_position(_request: int, account: str, *_: object) -> None:
            position(account)

        def summary(_request: int, account: str, tag: str, val: str, _cur: str) -> None:
            self.check_summary(account, tag, val)

        def value(tag: str, val: str, _cur: str, account: str) -> None:
            self.check(account, tag, val)

        def multi(
            _request: int, account: str, _model: str, tag: str, val: str, _cur: str
        ) -> None:
            self.check(account, tag, val)

        watch('positionMulti', multi_position)
        watch('updatePortfolio', lambda *args: position(args[-1]))
        watch('accountDownloadEnd', self.check)
        watch('accountSummary', summary)
        watch('updateAccountValue', value)
        watch('accountUpdateMulti', multi)

    def since(self, start: int, order_id: int) -> tuple[OrderEvent, ...]:
        """Select responses to one call, even if another order changed meanwhile."""
        return tuple(
            event
            for event in self.events[start:]
            if event.client_id == self.client_id and event.order_id == order_id
        )

    @contextmanager
    def observe(self, ib: IB) -> Generator[None]:
        """Copy incoming records while preserving the library's own callbacks."""
        wrapper = ib.wrapper
        opened, changed, failed = wrapper.openOrder, wrapper.orderStatus, wrapper.error

        def open_order(
            orderId: int,  # noqa: N803 - ib_async callback name
            contract: Contract,
            order: Order,
            orderState: OrderState,  # noqa: N803 - ib_async callback name
        ) -> None:
            self.check(order.account)
            self.references.add(order.orderRef)
            self._update('orders')
            if 'orders' in self.finished:
                # Outside a read, a row could stand in for one the next list lacks.
                self.progress.moved = True
            self.progress.row(
                (order.clientId, orderId, order.permId), orderState.status
            )
            if order.clientId == self.client_id:
                self.own_ids.add(orderId)
            self.updates.append(
                Trade(
                    contract,
                    order,
                    OrderStatus(orderId=orderId, status=orderState.status),
                )
            )
            self.events.append(
                OrderEvent(
                    datetime.now(UTC),
                    order.clientId,
                    orderId,
                    orderState.status,
                    perm_id=order.permId,
                    warning=orderState.warningText,
                    reject_reason=orderState.rejectReason,
                )
            )
            opened(orderId, contract, order, orderState)

        def order_status(
            orderId: int,  # noqa: N803 - ib_async callback name
            status: str,
            filled: Decimal | None,
            remaining: Decimal | None,
            avgFillPrice: Decimal | None,  # noqa: N803 - ib_async callback name
            permId: int,  # noqa: N803 - ib_async callback name
            parentId: int,  # noqa: N803 - ib_async callback name
            lastFillPrice: Decimal | None,  # noqa: N803 - ib_async callback name
            clientId: int,  # noqa: N803 - ib_async callback name
            whyHeld: str,  # noqa: N803 - ib_async callback name
            mktCapPrice: Decimal | None = None,  # noqa: N803 - ib_async callback name
        ) -> None:
            values = (
                orderId,
                status,
                filled,
                remaining,
                avgFillPrice,
                permId,
                parentId,
                lastFillPrice,
                clientId,
                whyHeld,
                mktCapPrice,
            )
            self._update('orders')
            self.progress.status((clientId, orderId, permId), status, filled)
            if clientId == self.client_id:
                self.own_ids.add(orderId)
            self.updates.append(OrderStatus(*values))
            self.events.append(
                OrderEvent(
                    datetime.now(UTC),
                    clientId,
                    orderId,
                    status,
                    whyHeld,
                    permId,
                    filled,
                )
            )
            changed(*values)

        def error(
            reqId: int,  # noqa: N803 - ib_async callback name
            errorCode: int,  # noqa: N803 - ib_async callback name
            errorString: str,  # noqa: N803 - ib_async callback name
            advancedOrderRejectJson: str,  # noqa: N803 - ib_async callback name
            errorTime: int = 0,  # noqa: N803 - ib_async callback name
        ) -> None:
            if errorCode in _LOSS_CODES:
                self._fail(_LOSS_CODES[errorCode])
            if reqId == -1:
                self.system_errors.append(
                    Problem(errorCode, errorString, advancedOrderRejectJson)
                )
            elif reqId in self.own_ids:
                self.events.append(
                    OrderEvent(
                        datetime.now(UTC),
                        self.client_id,
                        reqId,
                        error=Problem(errorCode, errorString, advancedOrderRejectJson),
                    )
                )
            failed(reqId, errorCode, errorString, advancedOrderRejectJson, errorTime)

        wrapper.openOrder = open_order
        wrapper.orderStatus = order_status
        wrapper.error = error
        try:
            with ExitStack() as stack:
                self._watch(ib, stack)
                ib.disconnectedEvent += self.lost
                try:
                    yield
                finally:
                    ib.disconnectedEvent -= self.lost
        finally:
            wrapper.openOrder, wrapper.orderStatus, wrapper.error = (
                opened,
                changed,
                failed,
            )
