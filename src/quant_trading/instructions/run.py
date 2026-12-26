"""Carry out the recorded instructions against IB (design section 4.11).

A pass opens a new connection, looks at everything IB knows of the orders the
ledger holds, brings the ledger up to date, and only then acts: it cancels, it
sends closing orders, and last it sends opening orders. Every order is written
down before it is sent and never sent a second time. A closing order that IB
shows nowhere is replaced by another one only after two looks a minute apart.
"""

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
lazy from collections.abc import Callable
lazy from contextlib import AbstractContextManager

from quant_trading.broker.port import BrokerError, PortClosedError
from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import (
    InstructionBroker,
    Outcome,
    Reply,
    Request,
    Timing,
    WorkingOrder,
)
from quant_trading.instructions.files import (
    CURRENCY,
    EASTERN,
    Instruction,
    auction_time,
)
from quant_trading.instructions.intake import describe, take_files
from quant_trading.instructions.lists import (
    ListError,
    borrow_refusal,
    read_borrow,
    read_restriction,
)
from quant_trading.instructions.store import (
    ClockWentBackError,
    Commission,
    InstructionLedger,
    Kind,
    NewOrder,
    OrderRecord,
    Role,
    Step,
    Switch,
)
from quant_trading.instructions.timing import (
    closing_end,
    closing_start,
    closing_timing,
    market_order_allowed,
    session_now,
)
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerOrder, ListedOrder
lazy from quant_trading.instruction_broker.port import Execution, Stock
lazy from quant_trading.instructions.config import InstructionConfig

REF_PREFIX = 'pi-'
"""Every order reference of this command starts with this. The rule's start with
`qt-` and those of the paper tests with `qtest-`."""
SETTLE = timedelta(seconds=60)
"""An order IB shows nowhere is over when a look this much later finds it nowhere again."""
PAUSE = timedelta(seconds=30)
"""What a cancelled or ended closing order still filled can take this long to show."""
LINGER = timedelta(minutes=5)
"""An opening order still working this long after its auction is cancelled."""
QUIET = timedelta(minutes=10)
"""Fills and positions are complete this long after an auction or a close."""
ROUNDS = 4
"""Connections in one pass at most: a cancel is confirmed on a new one."""
ANSWER_SECONDS = 2.0
"""How long to wait for the first answer to one order, cancel or tick."""
MORNING = timedelta(minutes=60)
EVENING = timedelta(hours=6, minutes=30)
"""Around a session, how long unsettled orders are looked at. The Gateway restarts later."""
AFTERWARDS = timedelta(hours=2)
"""After a close, how long missing commissions and prices are asked for."""
RECENT = timedelta(days=5)
_STATES = frozenset(
    {Step.ACCEPTED, Step.HELD, Step.REJECTED, Step.UNKNOWN, Step.MISSING}
)
_NOT_FOUND = 'IB shows it nowhere'
_KINDS = {
    Outcome.ACCEPTED: Step.ACCEPTED,
    Outcome.HELD: Step.HELD,
    Outcome.REJECTED: Step.REJECTED,
    Outcome.UNKNOWN: Step.UNKNOWN,
    # It counts as over once a new connection has shown what it filled.
    Outcome.ENDED: Step.UNKNOWN,
}

type OpenBroker = Callable[
    [InstructionConfig], AbstractContextManager[InstructionBroker]
]

if TYPE_CHECKING:
    type _Handle = WorkingOrder | ListedOrder


def opening_ref(instruction_id: str) -> str:
    """Return the reference of the one opening order."""
    return f'{REF_PREFIX}{instruction_id}-o'


def closing_ref(instruction_id: str, number: int) -> str:
    """Return the reference of a closing order; each attempt has its own."""
    return f'{REF_PREFIX}{instruction_id}-c{number}'


@dataclass(slots=True)
class PassReport:
    """What a pass found and did."""

    alarms: list[str] = field(default_factory=list[str])
    gateway: str = 'not needed'
    clock: str = 'ok'
    sent: int = 0
    cancelled: int = 0


@dataclass(frozen=True, slots=True)
class Tools:
    """What a pass works with besides its configuration and ledger."""

    open_broker: OpenBroker
    clock: Callable[[], datetime]
    say: Callable[[str], None]
    pause: Callable[[float], None]


@dataclass(frozen=True, slots=True)
class _Row:
    """An open order of ours as IB lists it."""

    handle: _Handle
    status: str
    held: str | None
    filled: int


@dataclass(frozen=True, slots=True)
class _Book:
    """One unfinished instruction with its orders and its shares, counted as opened."""

    instruction: Instruction
    orders: list[OrderRecord]
    held: int
    """What IB shows, positive in the direction of the opening order."""

    @property
    def opening(self) -> OrderRecord:
        return next(o for o in self.orders if o.order.role is Role.OPEN)

    @property
    def closings(self) -> list[OrderRecord]:
        return [o for o in self.orders if o.order.role is Role.CLOSE]

    @property
    def left(self) -> int:
        """The shares opened and not closed, by the recorded fills."""
        return self.opening.filled - sum(o.filled for o in self.closings)

    @property
    def pending(self) -> int:
        """The shares closing orders can still trade, also those not heard of."""
        return sum(order.remaining for order in self.closings)


def _state(order: OrderRecord) -> Step | None:
    """Return the last thing learned of whether an order is working."""
    return next((s.kind for s in reversed(order.steps) if s.kind in _STATES), None)


def _far(now: datetime, then: datetime, distance: timedelta) -> bool:
    """Tell whether two moments are this far apart, whichever way a clock was set."""
    return abs(now - then) >= distance


class Executor:
    """One pass over the folder, the ledger and IB. The caller holds the run lock."""

    def __init__(
        self, config: InstructionConfig, ledger: InstructionLedger, tools: Tools
    ) -> None:
        """Remember what the pass works with."""
        self.config = config
        self.ledger = ledger
        self.tools = tools
        self.report = PassReport()
        self.offered: set[str] = set()
        self.open_ends: list[str] = []
        """What the latest round left in disorder; another round may still settle it."""

    def alarm(self, text: str) -> None:
        """Keep something a person has to look at, once for each pass."""
        if text not in self.report.alarms:
            self.report.alarms.append(text)
            self.tools.say(f'alarm: {text}')

    @property
    def may_open(self) -> bool:
        """Tell whether opening orders are allowed at all."""
        return self.report.clock == 'ok' and self.ledger.switch() is Switch.OFF

    def run(self) -> PassReport:
        """Make the pass. What goes wrong becomes an alarm and stops nothing else."""
        try:
            self.ledger.observe(self.tools.clock())
            self._take_files()
            self._expire()
        except ClockWentBackError as error:
            self.clock_went_back(error)
        if self._needs_gateway(self.tools.clock()):
            self._connect()
        for text in self.open_ends:
            self.alarm(text)
        self._overdue(self.tools.clock())
        return self.report

    def clock_went_back(self, error: ClockWentBackError) -> None:
        """Stop the openings. Closing orders and alarms go on by the clock as it is."""
        self.report.clock = 'behind'
        self.alarm(str(error))

    def _take_files(self) -> None:
        folder = self.config.instructions
        if not folder.is_dir():
            self.alarm('paths.instructions is not a folder')
            return
        try:
            self.offered, problems = take_files(
                folder, self.ledger, self.tools.clock, self.tools.say
            )
        except OSError as error:
            # What is open is looked after all the same.
            self.alarm(f'the folder cannot be read: {type(error).__name__}')
            return
        for problem in problems:
            self.alarm(problem)

    def _expire(self) -> None:
        """Record the opening orders whose time has passed; this needs no connection."""
        for instruction in self.ledger.undecided():
            event = self.ledger.decide_opening(
                instruction, self.config.limits, self.tools.clock(), offered=False
            )
            if event is not None:
                self.tools.say(f'expired: {instruction.instruction_id}')

    def due(self, now: datetime) -> list[Instruction]:
        """Return the opening orders to send now, the most urgent first."""
        lead = timedelta(seconds=self.config.gateway.request_seconds)
        return [
            item
            for item in self.ledger.undecided()
            if item.instruction_id in self.offered
            and item.not_before <= now < item.opening.send_by - lead
        ]

    def _needs_gateway(self, now: datetime) -> bool:
        if self.may_open and self.due(now):
            return True
        session = session_now(now)
        if session is None or not (
            session.opens - MORNING <= now <= session.closes + EVENING
        ):
            return False
        return any(self._wants(item, now) for item in self.ledger.unfinished()) or (
            session.closes + QUIET <= now <= session.closes + AFTERWARDS
            and any(self.unpriced(item, now) for item in self.ledger.decided())
        )

    def _wants(self, instruction: Instruction, now: datetime) -> bool:
        """Tell whether an unfinished instruction has something to look at or to do."""
        book = _Book(instruction, self.ledger.orders(instruction.instruction_id), 0)
        waits = (
            all(order.ended for order in book.orders)
            and book.left > 0
            and now < closing_start(instruction.closing, self.config.closing)
            and self.ledger.switch() is not Switch.FLATTEN
        )
        return not waits

    def unpriced(self, instruction: Instruction, now: datetime) -> set[str]:
        """Return the recent days it traded on whose open and close are not recorded."""
        key = instruction.instruction_id
        known = {
            json.loads(event.note)['day']
            for event in self.ledger.events(key)
            if event.kind is Kind.PRICES
        }
        traded = {
            fill.at.astimezone(EASTERN).date().isoformat()
            for order in self.ledger.orders(key)
            for fill in order.fills
            if now - fill.at < RECENT
        }
        return traded - known

    def _connect(self) -> None:
        """Make rounds, each on a new connection, for as long as one asks for another."""
        try:
            for number in range(ROUNDS):
                if number:
                    self.tools.pause(PAUSE.total_seconds())
                with self.tools.open_broker(self.config) as broker:
                    self.report.gateway = 'connected'
                    if not _Round(self, broker).run(opening=number == 0):
                        return
        except PortClosedError as error:
            self.report.gateway = f'the port {error.reason}'
            self.alarm(self._unreachable(f'the port of the Gateway {error.reason}'))
        except BrokerError as error:
            self.report.gateway = 'failed'
            self.alarm(self._unreachable(str(error)))

    def _unreachable(self, reason: str) -> str:
        return (
            f'IB could not be asked: {reason}; unfinished instructions: '
            f'{len(self.ledger.unfinished())}'
        )

    def _overdue(self, now: datetime) -> None:
        """Say what is left after its session, also when nothing was asked of IB."""
        for instruction in self.ledger.unfinished():
            key = instruction.instruction_id
            book = _Book(instruction, self.ledger.orders(key), 0)
            if book.left <= 0:
                continue
            if self.ledger.switch() is Switch.FLATTEN:
                self.alarm(f'{key}: {book.left} shares are still to be closed')
            if now >= closing_end(instruction.closing):
                self.alarm(f'{key}: {book.left} shares are left after their session')
                if all(
                    event.kind is not Kind.LATE for event in self.ledger.events(key)
                ):
                    self.ledger.add_event(key, Kind.LATE, '', now)


class _Round:
    """One connection: look, settle, cancel, close, open, and judge what is left."""

    def __init__(self, executor: Executor, broker: InstructionBroker) -> None:
        self._executor = executor
        self._config = executor.config
        self._ledger = executor.ledger
        self._tools = executor.tools
        self._broker = broker
        self._alarm = executor.alarm
        self._again = False
        self._strange = False
        """Something at IB carries our references and is not in the ledger."""
        self._replies: list[Reply] = []
        self._completed: dict[str, BrokerOrder] = {}
        self._sees_all = True
        """An order that is shown nowhere is really missing."""
        self._positions: dict[int, int] = {}
        self._rows: dict[str, list[_Row]] = {}
        self._traded: set[int] | None = None
        """The contracts with any open order, or None when the list is not whole."""

    def run(self, *, opening: bool) -> bool:
        """Make the round; tell whether another one is needed."""
        self._look()
        self._executor.open_ends.clear()
        for instruction in self._ledger.unfinished():
            for order in self._ledger.orders(instruction.instruction_id):
                self._settle(order)
        self._check_strays()
        self._cancel_openings()
        for instruction in self._ledger.unfinished():
            self._close(instruction)
        if opening:
            self._open()
        self._listen()
        for instruction in self._ledger.unfinished():
            self._judge(instruction)
        self._record_prices()
        return self._again

    # Looking

    def _look(self) -> None:
        """Read IB's records, completed orders first: later the connection hides them."""
        try:
            self._completed = {
                order.order_ref: order
                for order in self._broker.completed_orders()
                if order.order_ref.startswith(REF_PREFIX)
            }
        except BrokerError as error:
            self._alarm(f'the completed orders cannot be read: {error}')
            self._sees_all = False
        try:
            executions = self._broker.executions(wait_seconds=ANSWER_SECONDS)
        except BrokerError as error:
            # One of somebody else may be unreadable. IB's own counts still serve.
            self._alarm(f'the executions cannot be read: {error}')
            self._sees_all = False
        else:
            for execution in executions:
                self._record_fill(execution)
        self._positions = self._broker.positions()
        rows: dict[str, list[_Row]] = defaultdict(list)
        try:
            whole = self._broker.open_orders()
        except BrokerError as error:
            # An order placed by hand may be unreadable. Ours can still be seen.
            self._alarm(f'the open orders cannot be read whole: {error}')
            for listed in self._broker.listed_orders():
                rows[listed.order_ref].append(_Row(listed, listed.status, None, 0))
        else:
            self._traded = {row.order.contract_id for row in whole}
            for row in whole:
                order = row.order
                filled = order.filled_quantity or 0
                rows[order.order_ref].append(
                    _Row(row, order.status, row.why_held, filled)
                )
        self._rows = {
            ref: found for ref, found in rows.items() if ref.startswith(REF_PREFIX)
        }

    def _record_fill(self, execution: Execution) -> None:
        row = execution.execution
        ref = row.order_ref
        if not ref.startswith(REF_PREFIX):
            return
        if ref not in self._ledger.order_refs():
            self._stranger(ref)
            return
        orders = self._ledger.orders(self._ledger.order_refs()[ref])
        order = next(item.order for item in orders if item.order.order_ref == ref)
        if (row.contract_id, row.side) != (order.contract_id, order.side):
            self._alarm(f'{ref}: IB reports an execution of another stock or side')
            return
        cost = execution.commission_and_fees
        try:
            self._ledger.add_fill(
                Fill(
                    row.execution_id,
                    ref,
                    row.contract_id,
                    row.quantity,
                    row.price,
                    row.at,
                    'api',
                ),
                None if cost is None else Commission(cost, execution.currency),
            )
        except ValueError as error:
            self._alarm(f'{ref}: {error}')

    def _stranger(self, ref: str) -> None:
        self._strange = True
        self._alarm(
            f'{ref}: IB has this order and the ledger does not; nothing is opened'
        )

    # Settling

    def _step(self, order: OrderRecord, kind: Step, note: str = '') -> None:
        """Record a state, unless it is the one recorded last."""
        if _state(order) is not kind:
            self._add(order, kind, note)

    def _add(
        self, order: OrderRecord, kind: Step, note: str = '', shares: int | None = None
    ) -> None:
        ref = order.order.order_ref
        self._ledger.add_step(ref, kind, self._tools.clock(), shares=shares, note=note)

    def _count(self, order: OrderRecord, shares: int, note: str) -> None:
        if shares > order.filled:
            self._add(order, Step.COUNTED, note, min(shares, order.order.shares))

    def _settle(self, order: OrderRecord) -> None:
        """Bring one order in line with what IB shows on this new connection."""
        if order.ended:
            return
        ref = order.order.order_ref
        rows = self._rows.get(ref, [])
        done = self._completed.get(ref)
        if rows:
            self._settle_listed(order, rows)
        elif done is not None:
            whole = done.status == 'Filled'
            filled = order.order.shares if whole else done.filled_quantity or 0
            self._count(order, filled, 'by the completed order')
            self._add(order, Step.ENDED, done.status)
            asked = order.first(Step.CANCEL) is not None
            if not whole and not asked and order.order.role is Role.CLOSE:
                self._alarm(f'{ref}: the closing order ended as {done.status}')
        elif order.filled >= order.order.shares:
            self._add(order, Step.ENDED, 'Filled')
        elif _state(order) is Step.REJECTED:
            self._add(order, Step.ENDED, 'rejected')
        elif self._sees_all:
            self._settle_missing(order)

    def _settle_listed(self, order: OrderRecord, rows: list[_Row]) -> None:
        ref, row = order.order.order_ref, rows[0]
        if len(rows) > 1:
            self._alarm(f'{ref}: IB lists {len(rows)} orders with this reference')
        self._count(order, max(row.filled for row in rows), 'by the open order')
        if row.status == 'Inactive':
            self._alarm(f'{ref}: IB lists the order as inactive')
            self._step(order, Step.UNKNOWN, row.status)
        elif row.held:
            self._step(order, Step.HELD, row.held)
        elif row.held is not None or _state(order) is not Step.HELD:
            self._step(order, Step.ACCEPTED)

    def _settle_missing(self, order: OrderRecord) -> None:
        """Take an order IB shows nowhere for over only when a later look agrees."""
        ref = order.order.order_ref
        if _state(order) is not Step.MISSING:
            if order.first(Step.ACCEPTED, Step.HELD) is None:
                self._alarm(f'{ref}: {_NOT_FOUND}; it may not have arrived')
            self._add(order, Step.MISSING)
            return
        since = next(s.at for s in reversed(order.steps) if s.kind is Step.MISSING)
        if _far(self._tools.clock(), since, SETTLE):
            self._add(order, Step.ENDED, _NOT_FOUND)

    def _check_strays(self) -> None:
        """Look for orders and positions that no unfinished instruction explains."""
        refs = self._ledger.order_refs()
        for ref in [*self._rows, *self._completed]:
            if ref not in refs:
                self._stranger(ref)
        unfinished = self._ledger.unfinished()
        working = {
            order.order.order_ref
            for item in unfinished
            for order in self._ledger.orders(item.instruction_id)
            if not order.ended
        }
        for ref in self._rows:
            if ref in refs and ref not in working:
                self._alarm(f'{ref}: IB still lists an order that was over')
                self._cancel(ref)
        busy = {item.symbol for item in unfinished}
        now = self._tools.clock()
        for item in self._ledger.decided():
            key = item.instruction_id
            ends = [e.at for e in self._ledger.events(key) if e.kind is Kind.FINISHED]
            if item.symbol in busy or not ends or now - ends[0] > RECENT:
                continue
            contract = self._ledger.orders(key)[0].order.contract_id
            if self._positions.get(contract, 0):
                self._alarm(f'{key}: it is finished, and IB shows a position again')

    # Cancelling

    def _cancel(self, ref: str) -> None:
        """Ask for a cancel. Only a later connection can show that it happened."""
        for row in self._rows.get(ref, []):
            self._ledger.add_step(ref, Step.CANCEL, self._tools.clock())
            self._again = True
            try:
                reply = self._broker.cancel(row.handle, wait_seconds=ANSWER_SECONDS)
            except BrokerError as error:
                self._alarm(f'{ref}: it cannot be cancelled: {error}')
                continue
            self._executor.report.cancelled += 1
            self._tools.say(f'cancel requested: {ref}')
            if reply.outcome is Outcome.REJECTED:
                self._alarm(f'{ref}: IB refuses to cancel it')

    def _cancel_openings(self) -> None:
        """Take back what must not fill: stopped, held at its last moment, or left over."""
        switch, now = self._ledger.switch(), self._tools.clock()
        for instruction in self._ledger.unfinished():
            order = self._book(instruction).opening
            leg = instruction.opening
            if order.ended or order.order.order_ref not in self._rows:
                continue
            held = _state(order) is Step.HELD and now >= leg.send_by
            if switch is not Switch.OFF or held or now >= auction_time(leg) + LINGER:
                self._cancel(order.order.order_ref)

    # Closing

    def _book(self, instruction: Instruction) -> _Book:
        orders = self._ledger.orders(instruction.instruction_id)
        contract = orders[0].order.contract_id
        sign = 1 if instruction.opening.side is Side.BUY else -1
        return _Book(instruction, orders, sign * self._positions.get(contract, 0))

    def _close(self, instruction: Instruction) -> None:
        """Send what is missing of the closing order, and take back what is too much."""
        book = self._book(instruction)
        flatten = self._ledger.switch() is Switch.FLATTEN
        for order in book.closings:
            inactive = any(
                row.status == 'Inactive'
                for row in self._rows.get(order.order.order_ref, [])
            )
            at_market = order.order.timing is Timing.DAY
            if not order.ended and (inactive or (flatten and not at_market)):
                self._cancel(order.order.order_ref)
        if self._too_much(book):
            return
        shares = min(book.left, book.held) - book.pending
        timing = self._closing_timing(instruction)
        if shares <= 0 or timing is None:
            return
        now = self._tools.clock()
        if any(o.ended and not _far(now, o.ended, PAUSE) for o in book.closings):
            # Its last fills may not have reached the executions and positions.
            self._again = True
            return
        try:
            self._send_closing(book, shares)
        except BrokerError as error:
            self._alarm(f'{instruction.instruction_id}: no closing order: {error}')

    def _closing_timing(self, instruction: Instruction) -> Timing | None:
        now, times = self._tools.clock(), self._config.closing
        if self._ledger.switch() is Switch.FLATTEN:
            return Timing.DAY if market_order_allowed(now, times) else None
        return closing_timing(instruction.closing, now, times)

    def _too_much(self, book: _Book) -> bool:
        """Cancel closing orders for more than IB holds, once two looks agree."""
        over = book.pending > max(book.held, 0)
        now = self._tools.clock()
        for order in book.closings:
            if order.ended or order.last is None:
                continue
            seen = order.last.kind is Step.EXCESS
            if not over and seen:
                # It is in order again; a later excess starts a new count.
                self._ledger.add_step(order.order.order_ref, Step.ACCEPTED, now)
            elif over and not seen and order.last.kind is not Step.CANCEL:
                self._add(order, Step.EXCESS)
            elif over and (not seen or _far(now, order.last.at, SETTLE)):
                self._cancel(order.order.order_ref)
        if over:
            self._disorder(
                f'{book.instruction.instruction_id}: closing orders for '
                f'{book.pending} shares are out, and IB shows {book.held}'
            )
        return over

    def _send_closing(self, book: _Book, shares: int) -> None:
        """Send one closing order, for no more than IB shows at the last moment."""
        instruction = book.instruction
        key = instruction.instruction_id
        stock = self._stock(instruction)
        if stock.contract_id != book.opening.order.contract_id:
            message = 'IB names another contract than when it was opened'
            raise BrokerError(message)
        self._positions = self._broker.positions()
        shares = min(shares, self._book(instruction).held - book.pending)
        timing = self._closing_timing(instruction)
        if shares <= 0 or timing is None:
            return
        order = NewOrder(
            closing_ref(key, len(book.closings) + 1),
            Role.CLOSE,
            instruction.closing.side,
            shares,
            timing,
            stock.contract_id,
        )
        self._ledger.add_closing(key, order, self._tools.clock())
        self._place(stock, order)
        if self._ledger.switch() is Switch.FLATTEN:
            # A person is waiting to see that it filled.
            self._again = True
        elif timing is Timing.DAY:
            planned = instruction.closing.auction
            self._alarm(f'{key}: closing at the market and not at the {planned}')

    def _stock(self, instruction: Instruction) -> Stock:
        return self._broker.resolve(
            instruction.symbol, instruction.primary_exchange, CURRENCY
        )

    def _place(self, stock: Stock, order: NewOrder) -> None:
        """Send an order that is in the ledger, once."""
        ref = order.order_ref
        request = Request(stock, order.side, order.shares, order.timing, ref)
        try:
            reply = self._broker.place(request, wait_seconds=ANSWER_SECONDS)
        except BrokerError:
            self._ledger.add_step(
                ref, Step.UNKNOWN, self._tools.clock(), note='it was not sent'
            )
            raise
        self._executor.report.sent += 1
        self._replies.append(reply)
        self._tools.say(
            f'sent: {ref}: {order.side} {order.shares} {stock.symbol}, '
            f'{order.timing}: {reply.outcome}'
        )
        self._ledger.add_step(
            ref, _KINDS[reply.outcome], self._tools.clock(), note=_codes(reply)
        )

    # Opening

    def _open(self) -> None:
        """Send the opening orders that are due, each after its own checks."""
        for instruction in self._executor.due(self._tools.clock()):
            if not self._executor.may_open or self._strange or self._traded is None:
                return
            key = instruction.instruction_id
            try:
                stock = self._stock(instruction)
            except BrokerError as error:
                self._alarm(f'{key}: it is not opened yet: {error}')
                continue
            try:
                self._open_one(instruction, stock)
            except ClockWentBackError as error:
                self._executor.clock_went_back(error)
                return

    def _open_one(self, instruction: Instruction, stock: Stock) -> None:
        key, opening = instruction.instruction_id, instruction.opening
        objection, checked = self._check_borrow(instruction, stock)
        if self._positions.get(stock.contract_id, 0) or (
            self._traded and stock.contract_id in self._traded
        ):
            objection = 'the account already holds or trades this stock'
        order = NewOrder(
            opening_ref(key),
            Role.OPEN,
            opening.side,
            instruction.shares,
            Timing(opening.auction.value),
            stock.contract_id,
        )
        event = self._ledger.decide_opening(
            instruction,
            self._config.limits,
            self._tools.clock(),
            offered=True,
            order=order,
            objection=objection,
            checked=checked,
            lead=timedelta(seconds=self._config.gateway.request_seconds),
        )
        if event is None:
            return
        if event.kind is Kind.CLAIMED:
            self._tools.say(f'claimed: {key}: {describe(instruction)}')
            self._place(stock, order)
        else:
            self._tools.say(f'{event.kind}: {key}: {event.note}')

    def _check_borrow(self, instruction: Instruction, stock: Stock) -> tuple[str, str]:
        """Return the objection of the borrow list, and everything known as JSON.

        What IB's ticks and the restricted list say is recorded and decides
        nothing.
        """
        if instruction.opening.side is not Side.SELL:
            return '', ''
        known: dict[str, object] = {}
        try:
            borrow = read_borrow(self._config.borrow_list, instruction.symbol)
            now = self._tools.clock()
            objection = borrow_refusal(borrow, instruction.shares, now)
            known['list'] = {
                'generated': borrow.generated.isoformat(),
                'shares': borrow.shares,
                'fee_rate': None if borrow.fee_rate is None else str(borrow.fee_rate),
            }
        except ListError as error:
            objection = f'the borrow list cannot be used: {error}'
            self._alarm(objection)
        try:
            found = read_restriction(self._config.restricted_list, instruction.symbol)
            known['restricted'] = {
                'generated': found.generated.isoformat(),
                'listed': found.listed,
                'triggered_at': found.triggered_at,
            }
        except ListError as error:
            known['restricted'] = {'problem': str(error)}
        try:
            ticks = self._broker.availability(stock, wait_seconds=ANSWER_SECONDS)
            known['ticks'] = {
                'shortable': ticks.shortable,
                'shares': ticks.shortable_shares,
                'errors': [problem.code for problem in ticks.errors],
            }
        except BrokerError:
            known['ticks'] = None
        return objection, json.dumps(known, sort_keys=True)

    # Judging

    def _disorder(self, text: str) -> None:
        """Note something a further round of this pass may put in order."""
        self._executor.open_ends.append(text)

    def _listen(self) -> None:
        """Take in what IB says of the new orders shortly after they were sent."""
        if not self._replies:
            return
        self._broker.wait_events(ANSWER_SECONDS)
        events = self._broker.events()
        listed = {row.order_ref for row in self._broker.listed_orders()}
        for reply in self._replies:
            later = Reply(
                reply.order_ref,
                reply.client_id,
                reply.order_id,
                tuple(
                    event
                    for event in events
                    if (event.client_id, event.order_id)
                    == (reply.client_id, reply.order_id)
                ),
                reply.transport_error,
            )
            ref = reply.order_ref
            outcome = later.outcome
            if outcome is Outcome.UNKNOWN and ref in listed:
                outcome = Outcome.ACCEPTED
            if outcome is not reply.outcome:
                self._ledger.add_step(
                    ref, _KINDS[outcome], self._tools.clock(), note=_codes(later)
                )
            if outcome in {Outcome.REJECTED, Outcome.UNKNOWN, Outcome.ENDED}:
                self._alarm(f'{ref}: the order is {outcome} ({_codes(later)})')

    def _judge(self, instruction: Instruction) -> None:
        """Compare the ledger with IB, end what is over, and raise what is not covered."""
        key, book = instruction.instruction_id, self._book(instruction)
        now = self._tools.clock()
        over = all(order.ended for order in book.orders)
        settled = now >= auction_time(instruction.opening) + QUIET
        if book.left != book.held:
            self._disorder(
                f'{key}: the ledger counts {book.left} shares, IB shows {book.held}'
            )
            if over and settled:
                self._adopt(book, now)
        elif book.left == 0 and over:
            lost = any(s.note == _NOT_FOUND for s in book.opening.steps)
            if settled or not lost:
                opened = book.opening.filled
                note = 'closed' if opened else 'nothing was opened'
                self._ledger.finish(key, note, now)
                self._tools.say(f'finished: {key}: {note}')
        self._check_cover(book, now)

    def _adopt(self, book: _Book, now: datetime) -> None:
        """Believe IB's position where the executions can no longer be read.

        IB's API returns the executions of the current day only. A position
        that fits the opening order is taken for its fill. A position that has
        been gone for a while ends the instruction.
        """
        key = book.instruction.instruction_id
        closed = sum(order.filled for order in book.closings)
        opened = book.held + closed
        if book.held > book.left and opened <= book.opening.order.shares:
            self._count(book.opening, opened, 'by the position')
            self._again = True
        elif book.held == 0:
            seen = [e.at for e in self._ledger.events(key) if e.kind is Kind.GONE]
            if not seen:
                self._ledger.add_event(key, Kind.GONE, '', now)
            elif _far(now, seen[0], QUIET):
                note = 'the position is gone at IB, and its fills are missing'
                self._ledger.finish(key, note, now)
                self._tools.say(f'finished: {key}: {note}')

    def _check_cover(self, book: _Book, now: datetime) -> None:
        """Raise an alarm for shares that should have a working closing order."""
        shares = max(book.left, book.held)
        begun = now >= closing_start(book.instruction.closing, self._config.closing)
        if shares <= 0 or not begun:
            return
        working = sum(
            order.remaining
            for order in book.closings
            if _state(order) in {Step.ACCEPTED, Step.HELD}
        )
        if working < shares:
            self._disorder(
                f'{book.instruction.instruction_id}: {shares} shares are open, '
                f'and closing orders are working for {working}'
            )

    def _record_prices(self) -> None:
        """Record the day's open and close of what was traded, once they are final."""
        now = self._tools.clock()
        session = session_now(now)
        if session is None or now < session.closes + QUIET:
            return
        for instruction in self._ledger.decided():
            days = self._executor.unpriced(instruction, now)
            if not days:
                continue
            try:
                bars = self._broker.history(self._stock(instruction), 'TRADES')
            except BrokerError:
                # The next pass asks again; nothing depends on it.
                return
            for bar in bars:
                day = bar.day.isoformat()
                if day in days and bar.open is not None and bar.close is not None:
                    note = {'day': day, 'open': str(bar.open), 'close': str(bar.close)}
                    self._ledger.add_event(
                        instruction.instruction_id, Kind.PRICES, json.dumps(note), now
                    )


def _codes(reply: Reply) -> str:
    """Describe a reply without IB's own text, which can name the account."""
    codes = sorted({event.error.code for event in reply.events if event.error})
    said = [f'errors {", ".join(map(str, codes))}'] if codes else []
    if reply.transport_error:
        said.append(reply.transport_error)
    return '; '.join(said) or 'no error'


def record_alarms(ledger: InstructionLedger, report: PassReport, now: datetime) -> None:
    """Keep the alarms of a pass in the ledger, each once an hour."""
    for text in report.alarms:
        ledger.record_alarm(text, now, quiet=timedelta(hours=1))
