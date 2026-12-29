"""Order reports of one connection that contradict its positions or each other.

Positions and orders come from separate requests, and IB does not promise to
report a fill to both at once. These checks find positions that a fill may
have outdated, whichever of its messages has arrived.
"""

from dataclasses import dataclass
lazy from collections.abc import Iterable
lazy from decimal import Decimal

from quant_trading.instruction_broker.port import FINISHED

type Identity = tuple[int, int, int]
"""Client id, order id and permanent id."""


@dataclass(slots=True, eq=False)
class _Order:
    perm_id: int
    filled: Decimal | None = None
    """The highest cumulative quantity seen."""
    reported: bool = False
    """An order status gave a quantity. Lists of past fills repeat old ones."""
    late: bool = False
    """Its first quantity came after the positions were requested."""
    listed: bool = False
    finished: bool = False
    accounted: bool = False
    """A final order status gave the total."""


class Progress:
    """Follow every order seen on one connection. Nothing here is taken back."""

    def __init__(self) -> None:
        self.positions_requested = False
        self.moved = False
        """The positions may lack a fill."""
        self.reversed = False
        """An order was reported as working after it had finished."""
        self._orders: list[_Order] = []
        self._keys: dict[int | tuple[int, int], _Order] = {}

    @property
    def doubtful(self) -> bool:
        """Tell whether a write could rest on outdated reports."""
        return self.reversed or (self.positions_requested and self.moved)

    def _order(self, identity: Identity) -> _Order:
        client, number, perm_id = identity
        order = self._keys.get(perm_id) if perm_id else None
        if order is None and number > 0:
            same = self._keys.get((client, number))
            # The permanent id can be missing at first, but it never changes.
            if same is not None and not (perm_id and same.perm_id):
                order = same
        if order is None:
            order = _Order(perm_id)
            self._orders.append(order)
        order.perm_id = order.perm_id or perm_id
        if perm_id:
            self._keys[perm_id] = order
        if number > 0:
            self._keys[client, number] = order
        return order

    def _see(self, order: _Order, status: str) -> None:
        finished = status in FINISHED
        self.reversed |= order.finished and not finished
        order.finished |= finished

    def row(self, identity: Identity, status: str) -> None:
        """Take one row of an order list. It has no filled quantity."""
        order = self._order(identity)
        order.listed = True
        self._see(order, status)

    def past(self, identity: Identity, filled: Decimal | None) -> None:
        """Take a quantity from the completed orders or the executions."""
        order = self._order(identity)
        if filled is not None and filled.is_finite():
            self._quantity(order, filled, live=order.reported)

    def status(self, identity: Identity, status: str, filled: Decimal | None) -> None:
        """Take one order status and its cumulative quantity."""
        order = self._order(identity)
        self._see(order, status)
        if filled is None or not filled.is_finite():
            return
        self._quantity(order, filled, live=True)
        order.reported = True
        if status in FINISHED:
            order.accounted = True
            # A list has no finished orders, so this fill is news. The first
            # status of a working order can be old, and a repeat proves nothing.
            self.moved |= order.late

    def _quantity(self, order: _Order, filled: Decimal, *, live: bool) -> None:
        if order.filled is None:
            order.late = self.positions_requested and filled > 0
            order.filled = filled
        elif filled > order.filled:
            self.moved |= live
            order.filled = filled

    def settle(self, working: Iterable[Identity]) -> None:
        """Compare a complete order list with the orders seen before.

        IB does not send a status for every fill. An order that left the list
        without a final quantity may have changed the positions.
        """
        found = {id(self._order(identity)) for identity in working}
        self.moved |= any(
            order.listed and not order.accounted and id(order) not in found
            for order in self._orders
        )
