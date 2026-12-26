"""Carry out the recorded instructions against IB (design section 4.11).

A pass opens a new connection, looks at everything IB knows of the orders the
ledger holds, brings the ledger up to date, and only then acts: it cancels, it
sends closing orders, and last it sends opening orders. Every order is written
down before it is sent and never sent a second time.

Where IB's records do not prove what became of an order, how much it filled or
whose shares the account holds, nothing more is sent for that stock. The
question stays open as an issue until IB or a person answers it.
"""

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
lazy from collections.abc import Callable, Collection
lazy from contextlib import AbstractContextManager

from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    PortClosedError,
)
from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import (
    InstructionBroker,
    NotSentError,
    Outcome,
    Reply,
    Request,
    SessionError,
    Timing,
    WorkingOrder,
)
from quant_trading.instructions.files import (
    CURRENCY,
    EASTERN,
    Instruction,
    auction_time,
)
from quant_trading.instructions.intake import alias, clean, describe, take_files
from quant_trading.instructions.lists import (
    Borrow,
    ListError,
    borrow_refusal,
    read_borrow,
    read_restriction,
)
from quant_trading.instructions.store import (
    ClockWentBackError,
    Commission,
    InstructionLedger,
    InstructionLedgerError,
    Kind,
    NewOrder,
    OrderRecord,
    Role,
    Step,
    Switch,
)
from quant_trading.instructions.timing import (
    closing_cutoff,
    closing_end,
    closing_start,
    closing_timing,
    looks_from,
    market_order_allowed,
    session_now,
    session_on,
)
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerOrder
lazy from quant_trading.instruction_broker.port import Execution, Stock
lazy from quant_trading.instructions.config import InstructionConfig

REF_PREFIX = 'pi-'
"""Every order reference of this command starts with this. The rule's start with
`qt-` and those of the paper tests with `qtest-`."""
PAUSE = timedelta(seconds=30)
"""Between two connections of a pass, and before a closing order takes the place of
another: the last fills of that one can take a moment to show."""
LINGER = timedelta(minutes=5)
"""An opening order still working this long after its auction is cancelled."""
QUIET = timedelta(minutes=10)
"""IB's position and the recorded fills must agree for this long before their
agreement proves how much an order filled."""
ROUNDS = 4
"""Connections in one pass at most: a cancel is confirmed on a new one."""
ANSWER_SECONDS = 2.0
"""How long to wait for the first answer to one order, cancel or tick."""
EVENING = timedelta(hours=6, minutes=30)
"""After a close, how long orders of the day are looked at. The Gateway restarts later,
and IB's API gives the executions of the current day only."""
SOUGHT_EVERY = timedelta(minutes=10)
"""How often a missing commission or price is asked for."""
RECENT = timedelta(days=5)
DATA_LOST = frozenset({504, 507, 1100, 1101, 1300, 2110})
"""IB's system messages after which the answers of a session may be stale or partial."""
MISMATCH = 'account/mismatch'
_WORKING = frozenset({'Submitted', 'PreSubmitted'})
_BY_PERSON = 'by a person: '

type OpenBroker = Callable[
    [InstructionConfig], AbstractContextManager[InstructionBroker]
]

if TYPE_CHECKING:
    type _Rows = list[WorkingOrder] | None


def opening_ref(instruction_id: str) -> str:
    """Return the reference of the one opening order."""
    return f'{REF_PREFIX}{instruction_id}-o'


def closing_ref(instruction_id: str, number: int) -> str:
    """Return the reference of a closing order; each attempt has its own."""
    return f'{REF_PREFIX}{instruction_id}-c{number}'


@dataclass(slots=True)
class PassReport:
    """What a pass found and did."""

    events: list[str] = field(default_factory=list[str])
    """What happened in this pass and a person should know."""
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
class _Book:
    """One instruction with its orders and its shares, counted as opened."""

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
        """The shares proven to be opened and not closed."""
        return self.opening.filled - sum(o.filled for o in self.closings)

    @property
    def possible(self) -> int:
        """The shares closing orders can still trade, for all that is known."""
        return sum(order.remaining for order in self.closings)

    @property
    def protecting(self) -> int:
        """The shares closing orders stand for that IB lists as they were sent."""
        return sum(o.remaining for o in self.closings if o.state is Step.LISTED)

    @property
    def open_questions(self) -> list[OrderRecord]:
        """The orders of which it is not proven what they filled or still can fill."""
        return [
            order
            for order in self.orders
            if not order.final
            and not (order.order.role is Role.CLOSE and order.state is Step.LISTED)
        ]


def _passed(now: datetime, since: datetime | None, distance: timedelta) -> bool:
    """Tell whether so much time has gone by. A clock set back proves nothing."""
    return since is not None and now >= since + distance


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
        self.wrong: dict[str, tuple[str, bool]] = {}
        """What this pass finds wrong: by key the text, and whether only a person ends it."""
        self.checked: set[str] = set()
        """The scopes this pass has looked at, the first part of a key."""
        self.started = tools.clock()

    # What a person should know

    def clean(self, text: str) -> str:
        """Take the account id out of a text, whatever brought it there."""
        return clean(text, self.config.account)

    def say(self, text: str) -> None:
        """Write a line."""
        self.tools.say(self.clean(text))

    def happened(self, text: str) -> None:
        """Report something that is over, once for each pass."""
        text = self.clean(text)
        if text not in self.report.events:
            self.report.events.append(text)
            self.tools.say(f'alarm: {text}')

    def is_wrong(self, key: str, text: str, *, for_person: bool = False) -> None:
        """Report something that stays wrong until a later pass finds it in order."""
        self.wrong[key] = (self.clean(text), for_person)

    def forget(self, scope: str) -> None:
        """Drop what an earlier round of this pass found wrong; it looks again."""
        for key in [key for key in self.wrong if key.partition('/')[0] == scope]:
            del self.wrong[key]
        self.checked.discard(scope)

    def keep_issues(self) -> None:
        """Bring the ledger's open issues in line with what this pass found."""
        now = self.tools.clock()
        for key, (text, for_person) in self.wrong.items():
            self.ledger.raise_issue(key, text, now, for_person=for_person)
        for key, issue in self.ledger.issues().items():
            scope = key.partition('/')[0]
            if scope in self.checked and key not in self.wrong and not issue.for_person:
                self.ledger.clear_issue(key, now)
        texts = [text for text, _ in self.wrong.values()]
        for text in [*self.report.events, *texts]:
            self.ledger.record_alarm(text, now, quiet=timedelta(hours=1))

    # The clock

    def now(self) -> datetime:
        """Read the clock and let the ledger remember the reading."""
        now = self.tools.clock()
        try:
            self.ledger.observe(now)
        except ClockWentBackError as error:
            self.clock_went_back(error)
        return now

    def clock_went_back(self, error: ClockWentBackError) -> None:
        """Stop the openings. Closing orders and alarms go on by the clock as it is."""
        self.report.clock = 'behind'
        self.is_wrong('clock/behind', str(error))

    @property
    def may_open(self) -> bool:
        """Tell whether opening orders are allowed at all."""
        return (
            self.report.clock == 'ok'
            and self.ledger.switch() is Switch.OFF
            and MISMATCH not in self.wrong
            and MISMATCH not in self.ledger.issues()
        )

    # The pass

    def run(self) -> PassReport:
        """Make the pass. What goes wrong is reported and stops nothing it need not."""
        self.checked.add('clock')
        self.now()
        if self.report.clock == 'ok':
            try:
                self._take_files()
                self._expire()
            except ClockWentBackError as error:
                self.clock_went_back(error)
        now = self.now()
        if self._needs_gateway(now):
            self._connect()
        else:
            self.checked.add('gateway')
        self._check_late(self.now())
        return self.report

    def _take_files(self) -> None:
        folder = self.config.instructions
        self.checked.add('files')
        if not folder.is_dir():
            self.is_wrong('files/folder', 'paths.instructions is not a folder')
            return
        try:
            self.offered, problems = take_files(
                folder, self.config.account, self.ledger, self.tools.clock, self.say
            )
        except OSError as error:
            # What is open is looked after all the same.
            text = f'the folder cannot be read: {type(error).__name__}'
            self.is_wrong('files/folder', text)
            return
        for number, problem in enumerate(problems):
            self.is_wrong(f'files/{number}', problem)

    def _expire(self) -> None:
        """Record the opening orders whose time has passed; this needs no connection."""
        for instruction in self.ledger.undecided():
            event = self.ledger.decide_opening(
                instruction, self.config.limits, self.tools.clock(), offered=False
            )
            if event is not None:
                self.say(f'expired: {instruction.instruction_id}')

    def due(self, now: datetime) -> list[Instruction]:
        """Return the opening orders to send now, the most urgent first."""
        lead = timedelta(seconds=self.config.gateway.request_seconds)
        return [
            item
            for item in self.ledger.undecided()
            if item.instruction_id in self.offered
            and item.not_before <= now < item.opening.send_by - lead
        ]

    # When IB has to be asked

    def _needs_gateway(self, now: datetime) -> bool:
        if self.may_open and self.due(now):
            return True
        if any(self._wants(item, now) for item in self.ledger.unfinished()):
            return True
        session = session_now(now)
        if session is None or not (
            looks_from(session, self.config.closing) <= now <= session.closes + EVENING
        ):
            return False
        return any(
            self.ended_today(item, now) or self.may_seek(item, now)
            for item in self.ledger.decided()
        )

    def _wants(self, instruction: Instruction, now: datetime) -> bool:
        """Tell whether an unfinished instruction has something to look at or to do."""
        orders = self.ledger.orders(instruction.instruction_id)
        book = _Book(instruction, orders, 0)
        switch = self.ledger.switch()
        alive = [order for order in orders if not order.over]
        if switch is not Switch.OFF and alive:
            return True
        if any(_trading_day(order, now) for order in alive):
            return True
        if switch is Switch.FLATTEN and market_order_allowed(now, self.config.closing):
            return True
        session = session_now(now)
        return (
            session is not None
            and looks_from(session, self.config.closing)
            <= now
            <= session.closes + EVENING
            and (
                bool(book.open_questions)
                or book.left <= 0
                or any(
                    key.partition('/')[0] == instruction.instruction_id
                    for key in self.ledger.issues()
                )
                or now >= closing_start(instruction.closing, self.config.closing)
            )
        )

    def ended_today(self, instruction: Instruction, now: datetime) -> bool:
        """Tell whether it was finished on this day; fills can still come to light."""
        ends = [
            event.at
            for event in self.ledger.events(instruction.instruction_id)
            if event.kind is Kind.FINISHED
        ]
        return bool(ends) and _day(ends[-1]) == _day(now)

    def missing(self, instruction: Instruction, now: datetime) -> dict[str, set[str]]:
        """Return the days whose prices, and the orders whose commissions, are missing.

        Only what IB can still be asked for counts: commissions come with the
        executions of the current day.
        """
        key = instruction.instruction_id
        known = {
            json.loads(event.note)['day']
            for event in self.ledger.events(key)
            if event.kind is Kind.PRICES
        }
        days: set[str] = set()
        orders: set[str] = set()
        for order in self.ledger.orders(key):
            costs = self.ledger.commissions(order)
            for fill, cost in zip(order.fills, costs, strict=True):
                day = _day(fill.at)
                session = session_on(datetime.fromisoformat(day).date())
                if (
                    session is not None
                    and session.closes + QUIET <= now < fill.at + RECENT
                ):
                    days.add(day)
                if cost is None and day == _day(now):
                    orders.add(order.order.order_ref)
        return {'prices': days - known, 'commissions': orders}

    def may_seek(self, instruction: Instruction, now: datetime) -> bool:
        """Tell whether something is missing and it is time to ask for it.

        That is in the evening, when no order waits for the answer.
        """
        session = session_now(now)
        if session is None or not (
            session.closes + QUIET <= now <= session.closes + EVENING
        ):
            return False
        if not any(self.missing(instruction, now).values()):
            return False
        asked = [
            event.at
            for event in self.ledger.events(instruction.instruction_id)
            if event.kind is Kind.SOUGHT
        ]
        return not asked or _passed(now, asked[-1], SOUGHT_EVERY) or now < asked[-1]

    def _connect(self) -> None:
        """Make rounds, each on a new connection, for as long as one asks for another.

        An error that ends a round ends the pass: nothing is written again on
        another connection after an account or a session could not be trusted.
        """
        self.report.gateway = 'failed'
        self.checked.add('gateway')
        # When only a commission or a price is missing, the next pass will do.
        matters = bool(self.ledger.unfinished()) or bool(self.due(self.now()))
        try:
            for number in range(ROUNDS):
                if number:
                    self.tools.pause(PAUSE.total_seconds())
                with self.tools.open_broker(self.config) as broker:
                    again = _Round(self, broker).run(opening=number == 0)
                self.report.gateway = 'connected'
                self.checked.add('connection')
                if not again:
                    return
        except AccountMismatchError as error:
            text = f'the account at IB is not the configured one, or not alone: {error}'
            self.is_wrong(MISMATCH, text, for_person=True)
        except SessionError as error:
            self.is_wrong('connection/lost', f'the pass stopped: {error}')
        except PortClosedError as error:
            self.report.gateway = f'the port {error.reason}'
            text = f'the port of the Gateway {error.reason}'
            if matters:
                self.is_wrong('gateway/closed', self._unreachable(text))
        except BrokerError as error:
            if matters:
                self.is_wrong('gateway/failed', self._unreachable(str(error)))

    def _unreachable(self, reason: str) -> str:
        names = [item.instruction_id for item in self.ledger.unfinished()]
        left = f'; not looked after: {", ".join(names)}' if names else ''
        return f'IB could not be asked: {reason}{left}'

    def _check_late(self, now: datetime) -> None:
        """Say what is left after its session, also when nothing was asked of IB."""
        self.checked.add('late')
        for instruction in self.ledger.unfinished():
            key = instruction.instruction_id
            left = _Book(instruction, self.ledger.orders(key), 0).left
            if left == 0:
                continue
            if self.ledger.switch() is Switch.FLATTEN:
                text = f'{key}: {left} shares are still to be closed'
                self.is_wrong(f'late/{key}', text)
            if now >= closing_end(instruction.closing):
                text = f'{key}: {left} shares are left after their session'
                self.is_wrong(f'late/{key}', text)
                if all(e.kind is not Kind.LATE for e in self.ledger.events(key)):
                    self.ledger.add_event(key, Kind.LATE, '', now)


def finish_by_person(
    ledger: InstructionLedger, instruction_id: str, reason: str, now: datetime
) -> None:
    """End an instruction on a person's word that nothing of it is left at IB."""
    if instruction_id not in {item.instruction_id for item in ledger.unfinished()}:
        message = 'no unfinished instruction has that id'
        raise InstructionLedgerError(message)
    ledger.finish(instruction_id, f'{_BY_PERSON}{reason}', now)
    for key in ledger.issues():
        if instruction_id in key.split('/'):
            ledger.clear_issue(key, now)


def _day(moment: datetime) -> str:
    return moment.astimezone(EASTERN).date().isoformat()


def _trading_day(order: OrderRecord, now: datetime) -> bool:
    """Tell whether it is the day the order was sent on, until late that evening."""
    session = session_now(order.at)
    return session is not None and order.at <= now <= session.closes + EVENING


class _Round:
    """One connection: look, settle, cancel, close, open, and judge what is left."""

    def __init__(self, executor: Executor, broker: InstructionBroker) -> None:
        self._executor = executor
        self._config = executor.config
        self._ledger = executor.ledger
        self._broker = broker
        self._now = executor.now
        self._again = False
        self._strange = False
        """Something at IB carries our references and is not in the ledger."""
        self._replies: list[Reply] = []
        self._completed: dict[str, BrokerOrder] = {}
        self._sees_all = True
        """Every record of IB could be read."""
        self._positions: dict[int, int] = {}
        self._refs: Counter[str] = Counter()
        """How often each of our references is in IB's list, on any contract."""
        self._inactive: set[str] = set()
        self._rows: dict[int, _Rows] = {}
        """The open orders of a contract, by anybody; None when they cannot be read."""

    def run(self, *, opening: bool) -> bool:
        """Make the round; tell whether another one is needed."""
        self._look()
        self._look_after_ended()
        for instruction in self._ledger.unfinished():
            self._settle_all(instruction)
        self._cancel_openings()
        for instruction in self._ledger.unfinished():
            self._reduce(instruction)
            self._close(instruction)
        if opening:
            self._open()
        self._listen()
        for instruction in self._ledger.unfinished():
            self._judge(instruction)
        self._seek_missing()
        self._trust()
        return self._again

    # Looking

    def _trust(self) -> None:
        """Stop when IB has said that its answers may be stale or partial."""
        codes = {problem.code for problem in self._broker.system_errors()} & DATA_LOST
        if codes:
            message = f'IB reported system message {min(codes)}'
            raise SessionError(message)

    def _tolerate(self, what: str, error: BrokerError) -> None:
        """Go on without one of IB's records, unless the session itself is in doubt."""
        if isinstance(error, AccountMismatchError | SessionError):
            raise error
        self._sees_all = False
        self._executor.is_wrong(f'records/{what}', f'{what} cannot be read: {error}')

    def _look(self) -> None:
        """Read IB's records, completed orders first: later the connection hides them."""
        self._executor.forget('records')
        self._executor.checked.add('records')
        try:
            self._completed = {
                order.order_ref: order
                for order in self._broker.completed_orders()
                if order.order_ref.startswith(REF_PREFIX)
            }
        except BrokerError as error:
            self._tolerate('the completed orders', error)
        contracts = {
            self._ledger.orders(item.instruction_id)[0].order.contract_id
            for item in self._ledger.decided()
            if self._ledger.orders(item.instruction_id)
        }
        self._look_again(contracts)
        self._check_strangers()

    def _look_again(self, contracts: Collection[int]) -> None:
        """Read what can change while the connection is open."""
        try:
            for execution in self._broker.executions(wait_seconds=ANSWER_SECONDS):
                self._record_fill(execution)
        except BrokerError as error:
            # One of somebody else may be unreadable. IB's own counts still serve.
            self._tolerate('the executions', error)
        self._positions = self._broker.positions()
        self._refs = Counter(
            row.order_ref
            for row in self._broker.listed_orders()
            if row.order_ref.startswith(REF_PREFIX)
        )
        self._read_rows(contracts)
        self._trust()

    def _read_rows(self, contracts: Collection[int]) -> None:
        """Read the open orders of some contracts, those of others placed by hand too."""
        if not contracts:
            return
        try:
            rows = self._broker.open_orders(contracts)
        except AccountMismatchError, SessionError:
            raise
        except BrokerError:
            if len(contracts) == 1:
                self._rows[next(iter(contracts))] = None
                return
            for contract in contracts:
                self._read_rows([contract])
            return
        for contract in contracts:
            self._rows[contract] = [r for r in rows if r.order.contract_id == contract]

    def _survey(self, contract: int) -> None:
        """Look at one stock again, right before something is done about it."""
        self._positions = self._broker.positions()
        self._read_rows([contract])
        self._trust()

    def _record_fill(self, execution: Execution) -> None:
        row = execution.execution
        ref = row.order_ref
        if not ref.startswith(REF_PREFIX):
            return
        owner = self._ledger.order_refs().get(ref)
        if owner is None:
            self._stranger(ref)
            return
        order = next(
            o.order for o in self._ledger.orders(owner) if o.order.order_ref == ref
        )
        if (row.contract_id, row.side) != (order.contract_id, order.side):
            text = f'{ref}: IB reports an execution of another stock or side'
            self._executor.is_wrong(f'records/{ref}', text)
            return
        cost = execution.commission_and_fees
        fill = Fill(
            row.execution_id,
            ref,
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
            text = f'{ref}: IB reports executions that contradict each other'
            self._executor.is_wrong(f'records/{ref}', text)
            return
        if new:
            self._reopen(owner, 'an execution came to light')

    def _stranger(self, ref: str) -> None:
        self._strange = True
        name = alias('an order', ref)
        text = f'{name} has a reference of ours and is not in the ledger; nothing is opened'
        self._executor.is_wrong(f'records/{name}', text)

    def _check_strangers(self) -> None:
        known = self._ledger.order_refs()
        for ref in [*self._refs, *self._completed]:
            if ref not in known:
                self._stranger(ref)

    # After the end

    def _reopen(self, instruction_id: str, why: str) -> None:
        """Look after a finished instruction again."""
        unfinished = {item.instruction_id for item in self._ledger.unfinished()}
        if instruction_id in unfinished:
            return
        self._ledger.add_event(instruction_id, Kind.REOPENED, why, self._now())
        self._executor.happened(f'{instruction_id}: it was finished, and {why}')

    def _look_after_ended(self) -> None:
        """Take an instruction up again when IB shows an order or a position of it."""
        busy = {item.symbol for item in self._ledger.unfinished()}
        now = self._now()
        for item in self._ledger.decided():
            key = item.instruction_id
            ends = [e for e in self._ledger.events(key) if e.kind is Kind.FINISHED]
            if not ends or now > ends[-1].at + RECENT:
                continue
            orders = self._ledger.orders(key)
            if any(self._refs[order.order.order_ref] for order in orders):
                self._reopen(key, 'IB lists an order of it')
            elif (
                item.symbol not in busy
                and self._positions.get(orders[0].order.contract_id, 0)
                and not ends[-1].note.startswith(_BY_PERSON)
            ):
                self._reopen(key, 'IB shows a position in its stock')

    # Settling

    def _add(
        self, order: OrderRecord, kind: Step, note: str = '', shares: int | None = None
    ) -> None:
        ref = order.order.order_ref
        self._ledger.add_step(ref, kind, self._now(), shares=shares, note=note)

    def _state(self, order: OrderRecord, kind: Step, note: str = '') -> None:
        """Record a state, unless it is the one recorded last."""
        if order.state is not kind:
            self._add(order, kind, note)

    def _settle_all(self, instruction: Instruction) -> None:
        self._executor.forget(instruction.instruction_id)
        for order in self._ledger.orders(instruction.instruction_id):
            self._settle(order)

    def _settle(self, order: OrderRecord) -> None:
        """Bring one order in line with what IB shows, and with nothing else."""
        ref = order.order.order_ref
        done = self._completed.get(ref)
        if self._refs[ref]:
            self._settle_listed(order)
        elif done is not None:
            self._settle_done(order, done)
        elif not order.over:
            self._state(order, Step.MISSING)

    def _settle_listed(self, order: OrderRecord) -> None:
        """Take a listed order for a working one only when all of it is as it was sent."""
        sent, rows = order.order, self._rows.get(order.order.contract_id)
        if rows is None:
            self._state(order, Step.ODD, 'the list cannot be read')
            return
        found = [row for row in rows if row.order.order_ref == sent.order_ref]
        if len(found) != 1 or self._refs[sent.order_ref] != 1:
            self._state(order, Step.ODD, 'not listed exactly once for its stock')
            return
        row, held = found[0].order, found[0].why_held
        if (row.side, row.quantity, row.client_id) != (
            sent.side,
            sent.shares,
            self._config.gateway.client_id,
        ):
            self._state(order, Step.ODD, 'listed with another side, size or client')
            return
        if (row.filled_quantity or 0) > order.filled:
            self._add(order, Step.COUNTED, 'by the open order', row.filled_quantity)
        if held:
            self._state(order, Step.HELD, 'held')
        elif row.status in _WORKING:
            self._state(order, Step.LISTED)
        else:
            if row.status == 'Inactive':
                self._inactive.add(sent.order_ref)
            self._state(order, Step.ODD, 'in a state that is not working')

    def _settle_done(self, order: OrderRecord, done: BrokerOrder) -> None:
        """Believe IB's completed order: it trades no more, and filled what it says."""
        sent = order.order
        if (done.contract_id, done.side) != (sent.contract_id, sent.side):
            text = f'{sent.order_ref}: IB completed another order with this reference'
            self._executor.is_wrong(f'records/{sent.order_ref}', text)
            return
        whole = done.status == 'Filled'
        count = sent.shares if whole else done.filled_quantity
        if order.over and (order.final or count is None):
            if count is not None and count > order.filled:
                self._add(order, Step.COUNTED, 'by the completed order', count)
            return
        self._add(order, Step.ENDED, done.status, count)
        if not whole and sent.role is Role.CLOSE and order.first(Step.CANCEL) is None:
            text = f'{sent.order_ref}: the closing order ended as {done.status}'
            self._executor.happened(text)

    # Cancelling

    def _cancel(self, order: OrderRecord) -> None:
        """Ask for a cancel. Only a later connection can show that it happened."""
        ref = order.order.order_ref
        self._again = True
        self._trust()
        try:
            rows = [
                row
                for row in self._broker.open_orders([order.order.contract_id])
                if row.order.order_ref == ref
            ]
            for row in rows:
                self._add(order, Step.CANCEL)
                reply = self._broker.cancel(row, wait_seconds=ANSWER_SECONDS)
                self._executor.report.cancelled += 1
                self._executor.say(f'cancel requested: {ref}')
                if reply.outcome is Outcome.REJECTED:
                    self._executor.happened(f'{ref}: IB refuses to cancel it')
        except AccountMismatchError, SessionError:
            raise
        except BrokerError as error:
            self._executor.happened(f'{ref}: it could not be cancelled: {error}')

    def _cancel_openings(self) -> None:
        """Take back what must not fill: stopped, held at its last moment, or left over."""
        switch, now = self._ledger.switch(), self._now()
        for instruction in self._ledger.unfinished():
            order, leg = self._book(instruction).opening, instruction.opening
            held = order.state is Step.HELD and now >= leg.send_by
            late = now >= auction_time(leg) + LINGER
            if self._refs[order.order.order_ref] and (
                switch is not Switch.OFF or held or late
            ):
                self._cancel(order)

    # Closing

    def _book(self, instruction: Instruction) -> _Book:
        orders = self._ledger.orders(instruction.instruction_id)
        contract = orders[0].order.contract_id
        sign = 1 if instruction.opening.side is Side.BUY else -1
        return _Book(instruction, orders, sign * self._positions.get(contract, 0))

    def _others(self, contract: int) -> bool | None:
        """Tell whether anybody else has an open order in a stock, or None if unknown."""
        rows = self._rows.get(contract)
        if rows is None:
            return None
        known = self._ledger.order_refs()
        return any(row.order.order_ref not in known for row in rows)

    def _reduce(self, instruction: Instruction) -> None:
        """Take back closing orders that cannot work or are too many, at once."""
        book, now = self._book(instruction), self._now()
        flatten = self._ledger.switch() is Switch.FLATTEN
        room = max(min(book.left, book.held), 0)
        for order in book.closings:
            if order.over or not self._refs[order.order.order_ref]:
                continue
            at_market = order.order.timing is Timing.DAY
            stuck = order.order.order_ref in self._inactive or (
                order.state is Step.HELD and now >= closing_cutoff(instruction.closing)
            )
            if stuck or order.remaining > room or (flatten and not at_market):
                self._cancel(order)
            else:
                room -= order.remaining

    def _doubt(self, book: _Book) -> str:
        """Say why no closing order may be sent now, or return an empty string."""
        contract = book.opening.order.contract_id
        others = self._others(contract)
        if others is None:
            return "the stock's open orders cannot be read"
        if others:
            return 'somebody else has an open order in the stock'
        if book.open_questions:
            return f'it is not known what became of {book.open_questions[0].order.order_ref}'
        if book.held > book.left:
            return 'IB shows more shares than the recorded fills explain'
        if book.held < 0 or book.left < 0:
            return 'the position has turned around'
        return ''

    def _closing_timing(self, instruction: Instruction, now: datetime) -> Timing | None:
        times = self._config.closing
        if self._ledger.switch() is Switch.FLATTEN:
            return Timing.DAY if market_order_allowed(now, times) else None
        return closing_timing(instruction.closing, now, times)

    def _missing_cover(self, book: _Book) -> int:
        """Return the shares to send a closing order for, as far as nothing is in doubt."""
        if self._doubt(book):
            return 0
        return min(book.left, book.held) - book.possible

    def _close(self, instruction: Instruction) -> None:
        """Send what is missing of the closing order."""
        book, now = self._book(instruction), self._now()
        timing = self._closing_timing(instruction, now)
        if self._missing_cover(book) <= 0 or timing is None:
            return
        fresh = [
            order
            for order in book.closings
            if order.over_since is not None
            and not _passed(now, order.over_since, PAUSE)
        ]
        if fresh:
            # What IB has just refused is tried again by the next pass.
            self._again |= any(o.state is not Step.REJECTED for o in fresh)
            return
        try:
            self._send_closing(instruction, timing)
        except AccountMismatchError, SessionError:
            raise
        except BrokerError as error:
            text = f'{instruction.instruction_id}: no closing order: {error}'
            self._executor.happened(text)

    def _send_closing(self, instruction: Instruction, timing: Timing) -> None:
        """Look at the stock once more, and send one order for what is still missing."""
        key = instruction.instruction_id
        contract = self._book(instruction).opening.order.contract_id
        stock = self._stock(instruction)
        if stock.contract_id != contract:
            message = 'IB names another contract than when it was opened'
            raise BrokerError(message)
        self._survey(contract)
        book = self._book(instruction)
        shares = self._missing_cover(book)
        if shares <= 0:
            return
        order = NewOrder(
            closing_ref(key, len(book.closings) + 1),
            Role.CLOSE,
            instruction.closing.side,
            shares,
            timing,
            contract,
        )
        self._ledger.add_closing(key, order, self._now())

        def guard() -> None:
            if self._closing_timing(instruction, self._now()) is not timing:
                message = 'the time for this kind of order has passed'
                raise NotSentError(message)

        self._again |= self._ledger.switch() is Switch.FLATTEN
        if self._place(stock, order, guard):
            if timing is Timing.DAY and self._ledger.switch() is not Switch.FLATTEN:
                planned = instruction.closing.auction
                text = f'{key}: closing at the market and not at the {planned}'
                self._executor.happened(text)
        else:
            self._again = True

    def _stock(self, instruction: Instruction) -> Stock:
        return self._broker.resolve(
            instruction.symbol, instruction.primary_exchange, CURRENCY
        )

    def _place(self, stock: Stock, order: NewOrder, guard: Callable[[], None]) -> bool:
        """Send an order that is in the ledger, once; tell whether it left.

        `guard` looks at the clock, the switch and the lists for the last
        time, after the account was checked. An error means that the order
        stayed here, and that is recorded.
        """
        ref = order.order_ref

        def last_look() -> None:
            self._trust()
            guard()
            self._ledger.add_step(ref, Step.TRIED, self._now())

        request = Request(stock, order.side, order.shares, order.timing, ref)
        try:
            reply = self._broker.place(
                request, wait_seconds=ANSWER_SECONDS, guard=last_look
            )
        except BrokerError as error:
            self._ledger.add_step(
                ref, Step.NOT_SENT, self._now(), shares=0, note=str(error)
            )
            self._executor.happened(f'{ref}: it was not sent: {error}')
            if isinstance(error, NotSentError):
                return False
            raise
        self._executor.report.sent += 1
        self._replies.append(reply)
        self._executor.say(
            f'sent: {ref}: {order.side} {order.shares} {stock.symbol}, '
            f'{order.timing}: {reply.outcome}'
        )
        return True

    # Opening

    def _open(self) -> None:
        """Send the opening orders that are due, each after its own checks."""
        for instruction in self._executor.due(self._now()):
            if not self._executor.may_open or self._strange:
                return
            key = instruction.instruction_id
            self._executor.checked.add(key)
            try:
                self._open_one(instruction, self._stock(instruction))
            except AccountMismatchError, SessionError:
                raise
            except ClockWentBackError as error:
                self._executor.clock_went_back(error)
                return
            except BrokerError as error:
                text = f'{key}: it is not opened yet: {error}'
                self._executor.is_wrong(f'{key}/open', text)

    def _open_one(self, instruction: Instruction, stock: Stock) -> None:
        key, opening = instruction.instruction_id, instruction.opening
        borrow, objection, checked = self._check_borrow(instruction, stock)
        self._survey(stock.contract_id)
        rows = self._rows[stock.contract_id]
        if rows is None:
            message = "the stock's open orders cannot be read"
            raise BrokerError(message)
        if self._positions.get(stock.contract_id, 0) or rows:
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
            self._executor.tools.clock(),
            offered=True,
            order=order,
            objection=objection,
            checked=checked,
            claim=json.dumps({'triggered_at': self._executor.started.isoformat()}),
            lead=timedelta(seconds=self._config.gateway.request_seconds),
        )
        if event is None:
            return
        if event.kind is not Kind.CLAIMED:
            self._executor.say(f'{event.kind}: {key}: {event.note}')
            return
        self._executor.say(f'claimed: {key}: {describe(instruction)}')

        def guard() -> None:
            now = self._executor.tools.clock()
            try:
                reason = self._ledger.check_opening(instruction, now)
            except ClockWentBackError as error:
                self._executor.clock_went_back(error)
                reason = 'the clock went back'
            if not reason and borrow is not None:
                reason = borrow_refusal(borrow, instruction.shares, now)
            if reason:
                raise NotSentError(reason)

        self._place(stock, order, guard)

    def _check_borrow(
        self, instruction: Instruction, stock: Stock
    ) -> tuple[Borrow | None, str, str]:
        """Return the borrow list's row, what it speaks against, and all that is known.

        What IB's ticks and the restricted list say is recorded and decides
        nothing.
        """
        if instruction.opening.side is not Side.SELL:
            return None, '', ''
        known: dict[str, object] = {}
        borrow, now = None, self._now()
        self._executor.checked.add('lists')
        try:
            borrow = read_borrow(self._config.borrow_list, instruction.symbol)
            objection = borrow_refusal(borrow, instruction.shares, now)
            known['list'] = {
                'generated': borrow.generated.isoformat(),
                'shares': borrow.shares,
                'fee_rate': None if borrow.fee_rate is None else str(borrow.fee_rate),
            }
        except ListError as error:
            objection = f'the borrow list cannot be used: {error}'
            self._executor.is_wrong('lists/borrow', objection)
        try:
            found = read_restriction(
                self._config.restricted_list, instruction.symbol, now
            )
            triggered = found.triggered_at
            known['restricted'] = {
                'generated': found.generated.isoformat(),
                'listed': found.listed,
                'triggered_at': None if triggered is None else triggered.isoformat(),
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
        except AccountMismatchError, SessionError:
            raise
        except BrokerError:
            known['ticks'] = None
        return borrow, objection, json.dumps(known, sort_keys=True)

    # Judging

    def _listen(self) -> None:
        """Take in what IB says of the new orders, and look whether it lists them."""
        if not self._replies:
            return
        self._broker.wait_events(ANSWER_SECONDS)
        events = self._broker.events()
        contracts: set[int] = set()
        for reply in self._replies:
            order = self._order(reply.order_ref)
            contracts.add(order.order.contract_id)
            whole = Reply(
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
            said = f'{whole.outcome} ({_codes(whole)})'
            if whole.outcome is Outcome.REJECTED:
                self._add(order, Step.REJECTED, said, 0)
            else:
                self._add(order, Step.ANSWERED, said)
            if whole.outcome is Outcome.ENDED:
                # A new connection can say what it filled before.
                self._again = True
            if whole.outcome not in {Outcome.ACCEPTED, Outcome.HELD}:
                self._executor.happened(f'{reply.order_ref}: the order is {said}')
        self._look_again({*self._rows, *contracts})
        for instruction in self._ledger.unfinished():
            self._settle_all(instruction)

    def _order(self, ref: str) -> OrderRecord:
        key = self._ledger.order_refs()[ref]
        return next(o for o in self._ledger.orders(key) if o.order.order_ref == ref)

    def _judge(self, instruction: Instruction) -> None:
        """Compare the ledger with IB, end what is over, and say what is not in order."""
        key, now = instruction.instruction_id, self._now()
        self._executor.checked.add(key)
        self._believe_agreement(instruction, now)
        book = self._book(instruction)
        if (
            book.left == 0
            and book.held == 0
            and all(order.final for order in book.orders)
        ):
            note = 'closed' if book.opening.filled else 'nothing was opened'
            self._ledger.finish(key, note, now)
            self._executor.say(f'finished: {key}: {note}')
            return
        for order in book.orders:
            self._question(instruction, order, now)
        wrong = self._executor.is_wrong
        if book.left < 0 or book.held < 0:
            text = (
                f'{key}: the position has turned around: the fills leave {book.left} '
                f'shares, IB shows {book.held}; nothing is sent for it'
            )
            wrong(f'{key}/turned', text)
        elif book.left != book.held:
            text = f'{key}: the fills leave {book.left} shares, IB shows {book.held}'
            wrong(f'{key}/position', text)
        if book.possible > max(book.held, 0):
            text = (
                f'{key}: closing orders can still trade {book.possible} shares, and '
                f'IB shows {book.held}'
            )
            wrong(f'{key}/excess', text)
        doubt = self._doubt(book)
        if doubt and self._others(book.opening.order.contract_id) is not False:
            wrong(f'{key}/others', f'{key}: {doubt}; nothing is sent for the stock')
        begun = now >= closing_start(instruction.closing, self._config.closing)
        if begun and book.protecting < book.left:
            text = (
                f'{key}: {book.left} shares are open, and IB lists closing orders '
                f'for {book.protecting}'
            )
            wrong(f'{key}/cover', text + (f'; {doubt}' if doubt else ''))

    def _question(
        self, instruction: Instruction, order: OrderRecord, now: datetime
    ) -> None:
        """Say what is not known or not done about one order."""
        if order.final:
            return
        ref, key = order.order.order_ref, instruction.instruction_id
        closing = order.order.role is Role.CLOSE
        text = ''
        if order.over:
            text = 'it is over, and IB has not said how many shares it filled'
        elif order.first(Step.CANCEL) is not None:
            text = (
                f'its cancel is not confirmed; {order.remaining} shares can still trade'
            )
        elif order.state is Step.HELD and (
            closing or now >= instruction.opening.send_by
        ):
            text = 'IB holds it back'
        elif order.state in {Step.MISSING, Step.ODD, Step.ANSWERED, None}:
            where = {
                Step.MISSING: 'IB shows it nowhere',
                Step.ODD: 'IB lists it otherwise than it was sent, or not working',
            }.get(order.state or Step.ANSWERED, 'IB does not list it')
            text = f'{where}; {order.remaining} shares may still trade'
        if text:
            self._executor.is_wrong(f'{key}/{ref}', f'{ref}: {text}')

    def _believe_agreement(self, instruction: Instruction, now: datetime) -> None:
        """Let two of IB's records prove how much an order filled that is over.

        The executions and the position are kept apart by IB. When they have
        agreed for a while after the order was over, nothing is still on its
        way. Any look at which they differ starts the while anew.
        """
        key, book = instruction.instruction_id, self._book(instruction)
        agree = (
            book.left == book.held
            and self._sees_all
            and self._others(book.opening.order.contract_id) is False
        )
        marks = [
            event
            for event in self._ledger.events(key)
            if event.kind in {Kind.AGREED, Kind.DIFFERED}
        ]
        kind = Kind.AGREED if agree else Kind.DIFFERED
        if not marks or marks[-1].kind is not kind:
            self._ledger.add_event(key, kind, '', now)
            return
        if not agree or not _passed(now, auction_time(instruction.opening), QUIET):
            return
        for order in book.orders:
            since = order.over_since
            if (
                order.over
                and not order.final
                and since is not None
                and _passed(now, max(since, marks[-1].at), QUIET)
            ):
                note = 'the executions and the position agree'
                self._add(order, Step.ENDED, note, order.filled)

    def _seek_missing(self) -> None:
        """Ask for prices that are missing. Commissions came with the executions."""
        now = self._now()
        for instruction in self._ledger.decided():
            if not self._executor.may_seek(instruction, now):
                continue
            missing = self._executor.missing(instruction, now)
            key = instruction.instruction_id
            self._ledger.add_event(key, Kind.SOUGHT, '', now)
            if not missing['prices']:
                continue
            try:
                bars = self._broker.history(self._stock(instruction), 'TRADES')
            except AccountMismatchError, SessionError:
                raise
            except BrokerError:
                # The next stock may do better; this one is asked for again later.
                continue
            for bar in bars:
                day = bar.day.isoformat()
                if (
                    day in missing['prices']
                    and bar.open is not None
                    and bar.close is not None
                ):
                    note = {'day': day, 'open': str(bar.open), 'close': str(bar.close)}
                    self._ledger.add_event(key, Kind.PRICES, json.dumps(note), now)


def _codes(reply: Reply) -> str:
    """Describe a reply without IB's own text, which can name the account."""
    codes = sorted({event.error.code for event in reply.events if event.error})
    said = [f'errors {", ".join(map(str, codes))}'] if codes else []
    if reply.transport_error:
        said.append(reply.transport_error)
    return '; '.join(said) or 'no error'
