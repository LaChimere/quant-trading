"""Keep IB messages before ib_async merges them with its local order state.

In ib_async 3.1 a warning can replace the status with ValidationError and a
cancel can set Cancelled locally. Neither is an orderStatus message from IB.
"""

from contextlib import contextmanager
from datetime import UTC, datetime
lazy from collections.abc import Generator
lazy from decimal import Decimal

lazy from ib_async import IB, Contract, Order, OrderState, OrderStatus, Trade

from quant_trading.instruction_broker.port import OrderEvent, Problem


class Messages:
    """Observe one dedicated connection. Each order id belongs to one client."""

    def __init__(self, client_id: int) -> None:
        self.client_id = client_id
        self.events: list[OrderEvent] = []
        self.own_ids: set[int] = set()
        self.updates: list[Trade | OrderStatus] = []
        self.system_errors: list[Problem] = []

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
            yield
        finally:
            wrapper.openOrder, wrapper.orderStatus, wrapper.error = (
                opened,
                changed,
                failed,
            )
