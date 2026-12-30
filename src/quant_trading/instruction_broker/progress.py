"""Decide whether every order report of one connection describes the same moment.

A write rests on positions and on a list of working orders. They come from
separate requests, and nothing in the messages says which of them is newer. So
the orders are read twice, before and after the positions. The command may write
only if every report about every order fits both lists unchanged:

- Another client's order is in both reads. An order of this client is in every
  list since the first request, because the unasked list has these as well.
- Its status is the same in all reports, and its filled quantity never grows.
- Or it is in no list because it ended, with a total that adds no fill to what
  was known before the first read.

If a listed order had traded or ended between the two reads, the second list
would lack it or show another quantity, in whatever order the messages arrive.
So the positions between two equal lists already include every fill of the
listed orders. A report that fits neither list proves that something changed.
Which message was late does not matter, and no case needs a rule of its own.
"""

from dataclasses import dataclass
lazy from decimal import Decimal

from quant_trading.instruction_broker.port import FINISHED

type Identity = tuple[int, int, int]
"""Client id, order id and permanent id."""


@dataclass(slots=True, eq=False)
class _Order:
    own: bool
    perm_id: int
    row_status: str = ''
    """The status in its last list row. Empty if no row came."""
    status: str = ''
    """The status in its last order status. Empty if none came."""
    filled: Decimal | None = None
    """The highest cumulative quantity seen."""
    known: bool = False
    """The completed orders or the executions had it."""
    worked: bool = False
    """Some report showed it as working."""
    finished: bool = False
    accounted: bool = False
    """A final order status gave the total."""
    lists: int = 0
    """How many lists had it since the first request."""
    reads: int = 0
    last_read: int = 0


class Progress:
    """Compare all order reports of one connection. No doubt is ever taken back."""

    def __init__(self, client_id: int) -> None:
        self.client_id = client_id
        self.positions_requested = False
        self.moved = False
        """Some report does not fit the others, so the positions may be old."""
        self.reversed = False
        """An order was reported as working after it had finished."""
        self._reads = 0
        self._lists = 0
        self._list: set[_Order] = set()
        """The orders with a row since the last end marker."""
        self._orders: list[_Order] = []
        self._keys: dict[int | tuple[int, int], _Order] = {}

    @property
    def doubtful(self) -> bool:
        """Tell whether a command must not act. Only writes read the positions."""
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
            order = _Order(client == self.client_id, perm_id)
            self._orders.append(order)
        order.perm_id = order.perm_id or perm_id
        # A completed order can come without its client id.
        order.own |= client == self.client_id
        if perm_id:
            self._keys[perm_id] = order
        if number > 0:
            self._keys[client, number] = order
        return order

    def _compare(self, order: _Order, before: str, status: str) -> None:
        final = status in FINISHED
        self.reversed |= order.finished and not final
        # A final status needs no equal. Its quantity decides.
        self.moved |= not final and before not in {'', status}
        order.worked |= not final
        order.finished |= final

    def start(self) -> None:
        """Begin one read of the working orders, which can take several lists."""
        self._reads += 1

    def row(self, identity: Identity, status: str) -> None:
        """Take one row of an order list. It has no filled quantity."""
        order = self._order(identity)
        self._compare(order, order.row_status, status)
        order.row_status = status
        self._list.add(order)
        if order.last_read != self._reads:
            order.last_read = self._reads
            order.reads += 1

    def end(self) -> None:
        """Take the end marker of a list, asked for or not."""
        if self._reads:
            self._lists += 1
            for order in self._list:
                order.lists += 1
        self._list.clear()

    def past(self, identity: Identity, filled: Decimal | None) -> None:
        """Take a quantity from the completed orders or the executions."""
        order = self._order(identity)
        order.known = True
        if filled is not None and filled.is_finite():
            # These lists repeat earlier fills of the same order.
            self.moved |= bool(
                order.status and order.filled is not None and filled > order.filled
            )
            order.filled = max(filled, order.filled or filled)

    def status(self, identity: Identity, status: str, filled: Decimal | None) -> None:
        """Take one order status and its cumulative quantity."""
        order = self._order(identity)
        self._compare(order, order.status, status)
        order.status = status
        if filled is None or not filled.is_finite():
            return
        final = status in FINISHED
        if order.filled is None:
            # Nothing read so far can explain this fill. Before the first read
            # it is only old news, and in it a working order can have one.
            late = self.positions_requested or (final and self._reads > 0)
            self.moved |= late and filled > 0
            order.filled = filled
        elif filled > order.filled:
            self.moved = True
            order.filled = filled
        order.accounted |= final

    def settle(self) -> None:
        """Compare every order seen so far with the lists, after a complete read."""
        self.moved |= not all(self._explained(order) for order in self._orders)

    def _explained(self, order: _Order) -> bool:
        if order.accounted or not (order.row_status or order.status):
            return True
        if order.worked and order.finished:
            # It ended while this connection watched, and no total came.
            return False
        if not order.row_status and order.known:
            # Its past quantity explains the status, or it would have grown.
            return True
        if order.own:
            return order.lists == self._lists
        return order.reads == self._reads
