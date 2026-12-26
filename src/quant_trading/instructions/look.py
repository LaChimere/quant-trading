"""Read IB's records over one connection into the ledger (design section 4.11).

An order is told by the permanent id IB gave it, and until then by the client id
and the order id it was sent with. A record that has the reference or the
permanent id of one of our orders and differs from it in anything else is of
another order: it is noted, and it ends, claims and cancels nothing.
"""

from dataclasses import dataclass
from datetime import timedelta
lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from decimal import Decimal

from quant_trading.broker.port import AccountMismatchError, BrokerError
from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import (
    FINISHED,
    SessionError,
    Timing,
    WorkingOrder,
)
from quant_trading.instructions.intake import alias
from quant_trading.instructions.records import (
    TOLD,
    Commission,
    OrderRecord,
    Role,
    Step,
    Why,
)
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerExecution, BrokerOrder
lazy from quant_trading.instruction_broker.port import (
    Execution,
    InstructionBroker,
    OrderEvent,
    Reply,
)
lazy from quant_trading.instructions.files import Instruction
lazy from quant_trading.instructions.store import InstructionLedger

REF_PREFIX = 'pi-'
"""Every order reference of this command starts with this. The rule's start with
`qt-` and those of the paper tests with `qtest-`."""
WATCH = timedelta(days=5)
"""How long a finished instruction is still looked at."""
ANSWER_SECONDS = 2.0
"""How long to wait for the first answer to one order, cancel or tick."""
_LOCATING = 404
_WORKING = frozenset({'Submitted', 'PreSubmitted'})
_AS_SENT = {
    Timing.OPEN: ('MKT', 'OPG'),
    Timing.CLOSE: ('MOC', 'DAY'),
    Timing.DAY: ('MKT', 'DAY'),
}
"""The order type and the time in force IB has to show for an order."""


def signed(side: Side, shares: int) -> int:
    """Return shares as they change a position."""
    return shares if side is Side.BUY else -shares


@dataclass(frozen=True, slots=True)
class Orders:
    """The orders of one instruction."""

    opening: OrderRecord
    closing: OrderRecord | None
    by_person: tuple[OrderRecord, ...]

    @classmethod
    def of(cls, orders: list[OrderRecord]) -> Orders:
        """Sort an instruction's orders by what they are for."""
        found = {order.order.role: order for order in orders}
        return cls(
            found[Role.OPEN],
            found.get(Role.CLOSE),
            tuple(order for order in orders if order.order.role is Role.PERSON),
        )

    @property
    def closings(self) -> list[OrderRecord]:
        """Return the orders that close, whoever asked for them."""
        return [*([self.closing] if self.closing else []), *self.by_person]

    @property
    def every(self) -> list[OrderRecord]:
        """Return all of them."""
        return [self.opening, *self.closings]

    @property
    def proven(self) -> bool:
        """Tell whether it is proven of each what it filled."""
        return all(order.proven is not None for order in self.every)

    @property
    def position(self) -> int:
        """Return the position they leave, as far as fills are known."""
        return sum(
            signed(o.order.side, o.possible if o.proven is None else o.proven)
            for o in self.every
        )

    @property
    def to_close(self) -> int:
        """Return the shares that are confirmed to be opened and not to be closed."""
        return self.opening.confirmed - sum(order.possible for order in self.closings)


class Look:
    """What one connection has shown so far."""

    def __init__(
        self,
        broker: InstructionBroker,
        ledger: InstructionLedger,
        clock: Callable[[], datetime],
    ) -> None:
        """Remember what to read, and where to write it down."""
        self._broker = broker
        self._ledger = ledger
        self._clock = clock
        self._sent: dict[int, str] = {}
        """The references of the orders sent on this connection, by order id."""
        self._taken = 0
        """How many of the connection's order messages were taken in."""
        self._news: set[str] = set()
        """The instructions of which something new was learned."""
        self._own: dict[str, WorkingOrder] = {}
        """The listed orders that are exactly ours, by reference."""
        self.positions: dict[int, int] = {}
        self.rows: list[WorkingOrder] = []
        self.strangers: dict[str, bool] = {}
        """Orders with our prefix that the ledger does not know, by a short code;
        whether they are still open."""
        self.failures: list[str] = []
        """What could not be read. Nothing is sent or cleared on part of the records."""
        self._failed_before: list[str] = []
        """What could not be read of the completed orders, which are read only once."""

    @property
    def complete(self) -> bool:
        """Tell whether all of IB's records were read the last time."""
        return not self.failures

    def read(self) -> None:
        """Read everything, completed orders first: later the connection hides them."""
        self.failures = []
        for row in self._try('completed orders', self._broker.completed_orders):
            self._take_completed(row)
        self._failed_before = self.failures
        self.refresh()

    def refresh(self) -> None:
        """Read what can change while the connection is open."""
        self.failures = [*self._failed_before]
        for execution in self._try(
            'executions',
            lambda: self._broker.executions(wait_seconds=ANSWER_SECONDS),
        ):
            self._take_execution(execution)
        self.positions = dict(
            self._try('positions', lambda: list(self._broker.positions().items()))
        )
        before = len(self.failures)
        self.rows = self._try('open orders', self._broker.open_orders)
        self.take_messages(self._clock())
        if len(self.failures) == before:
            self._take_rows()
        self._leave_to_person()

    def _try[T](self, what: str, request: Callable[[], list[T]]) -> list[T]:
        """Go on without one of the records, unless the session itself is in doubt."""
        try:
            return request()
        except AccountMismatchError, SessionError:
            raise
        except BrokerError as error:
            self.failures.append(f'{what}: {error}')
            return []

    # Telling the orders apart

    def _find(self, ref: str, perm_id: int, *, is_open: bool) -> OrderRecord | None:
        """Return the order a record is or claims to be of, by either of its names."""
        orders = self._ledger.orders()
        found = next((o for o in orders if o.order.order_ref == ref), None) or next(
            (o for o in orders if perm_id and o.perm_id == perm_id), None
        )
        if found is None and ref.startswith(REF_PREFIX):
            code = alias('order', f'{ref}/{perm_id}')
            self.strangers[code] = self.strangers.get(code, False) or is_open
        return found

    def _is_ours(
        self, order: OrderRecord, row: BrokerOrder | BrokerExecution, *, shares: bool
    ) -> bool:
        """Tell whether a record is of this order, and keep the permanent id it gives.

        Where the permanent id agrees, IB may leave out the client id and the
        order id. Where there is none to compare, both have to be there.
        """
        sent = order.order
        ids = [(row.client_id, sent.client_id), (row.order_id, sent.order_id)]
        if order.perm_id and row.perm_id:
            same = order.perm_id == row.perm_id and all(
                found in {0, own} for found, own in ids
            )
        else:
            same = all(found == own for found, own in ids)
        same = (
            same
            and (row.order_ref, row.contract_id, row.side)
            == (sent.order_ref, sent.contract_id, sent.side)
            and (not shares or row.quantity == sent.shares)
        )
        if same and row.perm_id and not order.perm_id:
            return self._name(order, row.perm_id)
        return same

    def _name(self, order: OrderRecord, perm_id: int) -> bool:
        if any(other.perm_id == perm_id for other in self._ledger.orders()):
            return False
        self._ledger.name(order.order.order_ref, perm_id)
        return True

    def _differs(
        self,
        order: OrderRecord,
        what: str,
        number: int | str,
        why: Why = Why.STRANGE_ORDER,
    ) -> None:
        """Note a record that is not of the order it names, or cannot be true."""
        note = alias(what, str(number))
        if self._ledger.learn(order, Step.STRANGE, self._clock(), note=note):
            self._leave(order.instruction_id, why)

    def _leave(self, instruction_id: str, why: Why) -> None:
        self._ledger.leave(instruction_id, why, self._clock())

    def _learn(
        self, order: OrderRecord, kind: Step, shares: int | None = None, note: str = ''
    ) -> None:
        if self._ledger.learn(order, kind, self._clock(), shares=shares, note=note):
            self._news.add(order.instruction_id)

    # Taking the records in

    def _take_completed(self, row: BrokerOrder) -> None:
        order = self._find(row.order_ref, row.perm_id, is_open=False)
        if order is None:
            return
        # IB can leave the quantity out of a completed order.
        if not self._is_ours(order, row, shares=row.quantity != 0):
            self._differs(order, 'completed order', row.perm_id)
        elif row.status in FINISHED:
            self._learn(order, Step.ENDED, row.filled_quantity, row.status)

    def _take_execution(self, execution: Execution) -> None:
        row = execution.execution
        order = self._find(row.order_ref, row.perm_id, is_open=False)
        if order is None:
            return
        if not self._is_ours(order, row, shares=False):
            self._differs(order, 'execution', row.perm_id)
            return
        cost = execution.commission_and_fees
        fill = Fill(
            row.execution_id,
            order.order.order_ref,
            row.contract_id,
            row.quantity,
            row.price,
            row.at,
            'api',
        )
        try:
            new = self._ledger.add_fill(
                fill, None if cost is None else Commission(cost, execution.currency)
            )
        except ValueError:
            # It was corrected in its shares, or reported in two ways.
            self._differs(order, 'fill', row.execution_id, Why.CONTRADICTION)
            return
        if new:
            self._news.add(order.instruction_id)

    def _take_rows(self) -> None:
        """Say of each order whether IB's list shows it as it was sent."""
        listed: dict[str, list[WorkingOrder]] = {}
        for row in self.rows:
            perm_id = row.order.perm_id if row.order else 0
            order = self._find(row.order_ref, perm_id, is_open=True)
            if order is None:
                continue
            if row.order and self._is_ours(order, row.order, shares=True):
                listed.setdefault(order.order.order_ref, []).append(row)
            else:
                self._differs(order, 'open order', perm_id)
        self._own = {ref: rows[0] for ref, rows in listed.items() if len(rows) == 1}
        for order in self._ledger.orders():
            rows = listed.get(order.order.order_ref, [])
            if rows:
                self._take_state(order, rows)
            elif order.first(Step.ENDED) is None:
                self._ledger.learn(order, Step.MISSING, self._clock())

    def _take_state(self, order: OrderRecord, rows: list[WorkingOrder]) -> None:
        row, found = rows[0], rows[0].order
        assert found is not None  # noqa: S101 - narrows for the type checker
        if found.filled_quantity:
            self._learn(order, Step.COUNTED, found.filled_quantity)
        if row.why_held:
            self._learn(order, Step.HELD, note=TOLD)
        elif order.is_held and (row.why_held is None or not order.was_told_held):
            # A row that says nothing of a hold does not end one. An empty field
            # does so only when IB has used it for this order before: the library
            # shows a field that IB left out as an empty one.
            pass
        elif (
            len(rows) == 1
            and row.why_held == ''
            and not row.deactivated
            and found.perm_id
            and found.status in _WORKING
            and (found.order_type, found.time_in_force) == _AS_SENT[order.order.timing]
        ):
            self._learn(order, Step.LISTED)
        else:
            self._learn(order, Step.ODD)

    def sent(self, reply: Reply) -> None:
        """Remember an order that has just left on this connection."""
        self._sent[reply.order_id] = reply.order_ref
        self.take_messages(self._clock())

    def take_last_messages(self, now: datetime) -> None:
        """Take in what came during the account check, and what it means."""
        self.take_messages(now)
        self._leave_to_person()

    def take_messages(self, now: datetime) -> None:
        """Take in what IB has said of the orders since the last time."""
        messages = self._broker.events()
        for event in messages[self._taken :]:
            self._take_message(event, now)
        self._taken = len(messages)

    def _take_message(self, event: OrderEvent, now: datetime) -> None:
        """Take one message in, if it is of an order of ours beyond doubt."""
        ref = self._sent.get(event.order_id)
        order = next(
            (
                order
                for order in self._ledger.orders()
                if event.client_id == order.order.client_id
                and event.order_id == order.order.order_id
                and (
                    order.perm_id == event.perm_id > 0
                    or (
                        ref == order.order.order_ref
                        and 0 in {order.perm_id, event.perm_id}
                    )
                )
            ),
            None,
        )
        if order is None:
            return
        if event.perm_id and not order.perm_id:
            self._name(order, event.perm_id)
        if order.first(Step.ANSWERED) is None and ref is not None:
            code = f'error {event.error.code}' if event.error else event.status
            self._ledger.learn(order, Step.ANSWERED, event.at, note=code)
        count = _whole(event.filled)
        if event.status in FINISHED:
            if event.filled is not None:
                self._learn(order, Step.ENDED, count, event.status)
        elif count:
            self._learn(order, Step.COUNTED, count)
        if event.why_held:
            self._ledger.learn(order, Step.HELD, now, note=TOLD)
        elif event.error and event.error.code == _LOCATING and not order.is_held:
            self._ledger.learn(order, Step.HELD, now)

    # What it means

    def _leave_to_person(self) -> None:
        """Leave to a person what the records do not explain, for good."""
        unfinished = {item.instruction_id for item in self._ledger.unfinished()}
        orders = self._ledger.orders()
        for key in {order.instruction_id for order in orders}:
            own = Orders.of([order for order in orders if order.instruction_id == key])
            if key not in unfinished:
                if key in self._news and (not own.proven or own.position):
                    self._leave(key, Why.LATE_RECORD)
                continue
            if any(order.contradicted for order in own.every):
                self._leave(key, Why.CONTRADICTION)
            if any(
                row not in self.own_rows(own)
                for row in self.rows_in(own.opening.order.contract_id)
            ):
                self._leave(key, Why.OTHER_ORDER)
        self._news.clear()

    def own_rows(self, orders: Orders) -> list[WorkingOrder]:
        """Return the listed orders that are exactly those of an instruction."""
        refs = [order.order.order_ref for order in orders.every]
        return [self._own[ref] for ref in refs if ref in self._own]

    def rows_in(self, contract_id: int) -> list[WorkingOrder]:
        """Return every open order in a stock, whoever placed it."""
        return [row for row in self.rows if row.contract_id == contract_id]

    @property
    def unreadable(self) -> bool:
        """Tell whether an open order could be in any stock."""
        return any(row.contract_id == 0 for row in self.rows)

    def expected(self, contract_id: int, but: str = '') -> int:
        """Return the position the unfinished instructions in a stock leave."""
        return sum(
            Orders.of(orders).position
            for item in self._ledger.unfinished()
            if item.instruction_id != but
            and (orders := self._ledger.orders(item.instruction_id))[
                0
            ].order.contract_id
            == contract_id
        )

    def position_agrees(self, contract_id: int) -> bool:
        """Tell whether IB shows the position the confirmed fills leave."""
        return self.positions.get(contract_id, 0) == self.expected(contract_id)

    def why_not_close(self, instruction: Instruction) -> str:
        """Say which condition for the closing order is not met, or nothing."""
        orders = Orders.of(self._ledger.orders(instruction.instruction_id))
        contract = orders.opening.order.contract_id
        others = [
            Orders.of(self._ledger.orders(item.instruction_id))
            for item in self._ledger.unfinished()
        ]
        checks = {
            "not all of IB's records could be read": self.complete,
            "an open order's stock cannot be read": not self.unreadable,
            'the opening order is not proven to be over with a count': (
                orders.opening.proven is not None
            ),
            'the stock has an open order': not self.rows_in(contract),
            'another instruction in the stock is not proven': all(
                own.proven
                for own in others
                if own.opening.order.contract_id == contract
            ),
            'the position is not what the confirmed fills leave': (
                self.position_agrees(contract)
            ),
        }
        return next((reason for reason, holds in checks.items() if not holds), '')


def _whole(value: Decimal | None) -> int | None:
    """Return a count of shares, or None when IB sent none that can be used."""
    if value is None or not value.is_finite() or value != value.to_integral_value():
        return None
    return int(value)
