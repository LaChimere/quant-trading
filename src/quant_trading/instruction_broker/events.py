"""Keep IB messages before ib_async merges them with its local order state.

In ib_async 3.1 a warning can replace the status with ValidationError and a
cancel can set Cancelled locally. Neither is an orderStatus message from IB.
"""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
lazy from collections.abc import Callable, Generator
lazy from decimal import Decimal

lazy from ib_async import (
    IB,
    Contract,
    Execution,
    Order,
    OrderState,
    OrderStatus,
    Trade,
)

from quant_trading.instruction_broker.port import OrderEvent, Problem

DATA_LOST = frozenset({504, 507, 1100, 1101, 1300, 2110})
"""IB's system messages after which the answers of a session may be stale or partial."""


class Messages:
    """Observe one dedicated connection. Each order id belongs to one client.

    It listens from before the handshake to the end. What ends a session,
    another account in any row, a live account type, a system message that data
    may be lost or a closed connection, is kept for good.
    """

    def __init__(self, client_id: int, account: str) -> None:
        self.client_id = client_id
        self.account = account
        self.mismatch = ''
        """What did not name the configured paper account."""
        self.lost = 0
        """IB's system message that data may be lost."""
        self.closed = False
        self._types: set[str] = set()
        self.events: list[OrderEvent] = []
        self.own_ids: set[int] = set()
        self.updates: list[Trade | OrderStatus] = []

    def _named(self, what: str, account: str) -> None:
        """Keep it when a row names anything but the configured account."""
        if account != self.account:
            self.mismatch = self.mismatch or f'{what} names another account'

    def _typed(self, kind: str) -> None:
        self._types.add(kind)
        if 'LIVE' in kind.upper() or len(self._types) > 1:
            self.mismatch = (
                self.mismatch or 'IB reports a live or a second account type'
            )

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
        with self._accounts(ib), self._orders(ib):
            yield

    def _managed(self, accounts: str) -> None:
        for account in filter(None, accounts.split(',')):
            self._named('the list of managed accounts', account)

    def _summary(self, _: int, account: str, tag: str, value: str, *_rest: str) -> None:
        self._named('the account summary', account)
        if tag == 'AccountType':
            self._typed(value)

    def _position(self, account: str, *_: object) -> None:
        self._named('a position', account)

    def _completed(self, _: Contract, order: Order, _state: OrderState) -> None:
        self._named('a completed order', order.account)

    def _executed(self, _: int, _contract: Contract, execution: Execution) -> None:
        self._named('an execution', execution.acctNumber)

    def _close(self) -> None:
        self.closed = True

    @contextmanager
    def _accounts(self, ib: IB) -> Generator[None]:
        """Watch the rows that name an account, and the end of the connection."""
        wrapper = ib.wrapper
        watches: dict[str, Callable[..., None]] = {
            'managedAccounts': self._managed,
            'accountSummary': self._summary,
            'position': self._position,
            'completedOrder': self._completed,
            'execDetails': self._executed,
            'connectionClosed': self._close,
        }
        former = {name: getattr(wrapper, name) for name in watches}

        def watched(name: str) -> Callable[..., None]:
            def callback(*values: Any) -> None:
                watches[name](*values)
                former[name](*values)

            return callback

        for name in watches:
            setattr(wrapper, name, watched(name))
        try:
            yield
        finally:
            for name, own in former.items():
                setattr(wrapper, name, own)

    @contextmanager
    def _orders(self, ib: IB) -> Generator[None]:
        """Watch the messages about orders."""
        wrapper = ib.wrapper
        opened, changed, failed = wrapper.openOrder, wrapper.orderStatus, wrapper.error

        def open_order(
            orderId: int,  # noqa: N803 - ib_async callback name
            contract: Contract,
            order: Order,
            orderState: OrderState,  # noqa: N803 - ib_async callback name
        ) -> None:
            self._named('an open order', order.account)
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
            if reqId == -1:
                if errorCode in DATA_LOST:
                    self.lost = self.lost or errorCode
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
            yield
        finally:
            wrapper.openOrder, wrapper.orderStatus, wrapper.error = (
                opened,
                changed,
                failed,
            )
