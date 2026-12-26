"""Carry out the recorded instructions against IB (design section 4.11).

For each instruction the program does four things by itself, and nothing else:
it sends one opening order, asks to cancel that order when it must not fill any
more, sends one closing order for the shares that order is proven to have
filled, and records what IB shows. Whatever does not fit raises an alarm and
waits for a person.

A pass opens one connection, reads IB's records into the ledger, and only then
acts. Every order is checked for the last time and written down in one step
right before it leaves.
"""

import json
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
lazy from collections.abc import Callable
lazy from contextlib import AbstractContextManager

from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    PortClosedError,
)
from quant_trading.instruction_broker.port import (
    InstructionBroker,
    NotSentError,
    Request,
    SessionError,
    Timing,
)
from quant_trading.instructions.alarms import (
    Alarm,
    describe_issue,
    is_about,
    of_instruction,
    of_system,
)
from quant_trading.instructions.files import (
    CURRENCY,
    Instruction,
)
from quant_trading.instructions.intake import clean, describe, take_files
from quant_trading.instructions.judge import (
    closing_doubt,
    is_for_person,
    is_overdue,
    opening_doubt,
)
from quant_trading.instructions.lists import (
    Borrow,
    ListError,
    borrow_refusal,
    read_borrow,
    read_restriction,
)
from quant_trading.instructions.look import (
    ANSWER_SECONDS,
    REF_PREFIX,
    WATCH,
    Look,
    Orders,
    signed,
)
from quant_trading.instructions.prices import seek_prices
from quant_trading.instructions.records import Kind, NewOrder, OrderRecord, Role, Step
from quant_trading.instructions.store import (
    ClockWentBackError,
    InstructionLedger,
    Switch,
)
from quant_trading.instructions.timing import (
    closing_cutoff,
    closing_start,
    in_session,
    session_now,
)
from quant_trading.orders.planning import Side
lazy from quant_trading.instruction_broker.port import Stock
lazy from quant_trading.instructions.config import InstructionConfig

EVENING = timedelta(hours=6, minutes=30)
"""After a close, how long orders of the day are looked at. The Gateway restarts later,
and IB's API gives the executions of the current day only."""
type OpenBroker = Callable[
    [InstructionConfig], AbstractContextManager[InstructionBroker]
]


class RefusedError(Exception):
    """What a person asked for is not done; the message says why."""


@dataclass(slots=True)
class PassReport:
    """What a pass found and did."""

    failure: str = ''
    """Why there is no ledger to say what is wrong."""
    gateway: str = 'not needed'
    checked: bool = False
    """All of IB's records were read, which is more than that IB was asked."""
    clock: str = 'ok'
    sent: int = 0
    cancelled: int = 0


@dataclass(frozen=True, slots=True)
class Tools:
    """What a pass works with besides its configuration and ledger."""

    open_broker: OpenBroker
    clock: Callable[[], datetime]
    say: Callable[[str], None]


@dataclass(slots=True)
class _Found:
    """What a pass finds wrong, and what it has evidence to be in order."""

    wrong: dict[str, tuple[str, bool]] = field(
        default_factory=dict[str, tuple[str, bool]]
    )
    """By key the private detail, and whether only a person ends it."""
    right: set[str] = field(default_factory=set[str])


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
        self._offered: set[str] = set()
        self._found = _Found()
        self._latest = self._started = tools.clock()

    # What is wrong

    def say(self, text: str) -> None:
        """Write a line, without the account id."""
        self.tools.say(clean(text, self.config.account))

    def wrong(self, key: str, detail: str = '', *, for_person: bool = False) -> None:
        """Report something that stays wrong until evidence, or a person, ends it.

        What waits for a person is written down at once, so that not even the
        end of the process makes the next pass forget it.
        """
        if for_person:
            self.ledger.raise_issue(key, self.now(), detail, for_person=True)
        self._found.wrong.setdefault(key, (detail, for_person))
        self._found.right.discard(key)

    def right(self, key: str) -> None:
        """Say that there is evidence that something is in order."""
        if key not in self._found.wrong:
            self._found.right.add(key)

    def keep_issues(self) -> None:
        """Write down what this pass found wrong, and end what it found in order."""
        now = self.now()
        with suppress(ClockWentBackError):
            self.ledger.observe(self._latest)
        for key, (detail, for_person) in self._found.wrong.items():
            self.say(
                f'alarm: {describe_issue(key)}' + (f' ({detail})' if detail else '')
            )
            self.ledger.raise_issue(key, now, detail, for_person=for_person)
        for key in self._found.right & self.ledger.issues().keys():
            self.ledger.clear_issue(key, now)
        self._found = _Found()

    # The clock and the files

    def now(self) -> datetime:
        """Read the clock. Every reading counts, whatever it was for."""
        now = self.tools.clock()
        if now < self._latest:
            self.report.clock = 'behind'
            self.wrong(of_system(Alarm.CLOCK))
        self._latest = max(self._latest, now)
        return now

    def _is_clock_right(self) -> bool:
        """Read the clock; tell whether it is at or after all that was seen."""
        try:
            self.ledger.observe(self.now())
        except ClockWentBackError as error:
            self._clock_went_back(error)
        else:
            if self.report.clock == 'ok':
                self.right(of_system(Alarm.CLOCK))
        return self.report.clock == 'ok'

    def _clock_went_back(self, error: ClockWentBackError) -> None:
        self.report.clock = 'behind'
        self.wrong(of_system(Alarm.CLOCK), str(error))

    def _take_files(self) -> None:
        folder, ledger = self.config.instructions, self.ledger
        try:
            self._offered, problems = take_files(
                folder, self.config.account, ledger, self.now, self.say
            )
        except OSError as error:
            # What is open is looked after all the same.
            self.wrong(of_system(Alarm.FOLDER), type(error).__name__)
            return
        self.right(of_system(Alarm.FOLDER))
        for name, problem in problems.items():
            self.wrong(of_system(Alarm.FILE, name), problem)
        for key in ledger.issues():
            # The folder was read, and the file is gone or in order.
            if key.startswith(of_system(Alarm.FILE)):
                self.right(key)

    def _read_list_again(self) -> None:
        """End the alarm about the borrow list only when it can be read."""
        if of_system(Alarm.LISTS) not in self.ledger.issues():
            return
        try:
            read_borrow(self.config.borrow_list, '')
        except ListError:
            return
        self.right(of_system(Alarm.LISTS))

    def _expire(self) -> None:
        """Record the opening orders whose time has passed; this needs no connection."""
        for instruction in self.ledger.undecided():
            event = self.ledger.decide_opening(
                instruction, self.config.limits, self.now(), offered=False
            )
            if event is not None:
                self.say(f'expired: {instruction.instruction_id}')

    # The pass

    def run(self) -> None:
        """Make an ordinary pass."""
        if self._is_clock_right():
            try:
                self._take_files()
                self._expire()
            except ClockWentBackError as error:
                self._clock_went_back(error)
        self._read_list_again()
        if self._needs_connection(self.now()):
            self._connect(self._ordinary)
        self._judge_by_time()

    @property
    def _is_blocked(self) -> bool:
        """Tell whether a person has to acknowledge a session first."""
        key = of_system(Alarm.SESSION)
        return key in self._found.wrong or key in self.ledger.issues()

    @property
    def _may_send(self) -> bool:
        """Tell whether any order may leave in this pass."""
        return self.report.clock == 'ok' and not self._is_blocked

    def _due(self, now: datetime) -> list[Instruction]:
        """Return the opening orders to send now, the most urgent first."""
        lead = timedelta(seconds=self.config.gateway.request_seconds)
        if not self._may_send or self.ledger.switch() is not Switch.OFF:
            return []
        return [
            item
            for item in self.ledger.undecided()
            if item.instruction_id in self._offered
            and item.not_before <= now < item.opening.send_by - lead
        ]

    def _orders(self, instruction: Instruction) -> Orders:
        return Orders.of(self.ledger.orders(instruction.instruction_id))

    def _watched(self, now: datetime) -> list[Instruction]:
        """Return the instructions that finished a short while ago."""
        ended = {
            item.instruction_id
            for item in self.ledger.decided()
            for event in self.ledger.events(item.instruction_id)
            if event.kind is Kind.FINISHED and now <= event.at + WATCH
        }
        unfinished = {item.instruction_id for item in self.ledger.unfinished()}
        return [
            item
            for item in self.ledger.decided()
            if item.instruction_id in ended - unfinished
        ]

    def _needs_connection(self, now: datetime) -> bool:
        """Tell whether IB has something to be asked.

        On a session's day until late in the evening that is every pass, for as
        long as an instruction is not finished or an answer is owed. After a
        stop it is any time an opening order can still fill.
        """
        if self._due(now):
            return True
        unfinished = self.ledger.unfinished()
        if self.ledger.switch() is Switch.HALT and any(
            self._orders(item).opening.proven is None for item in unfinished
        ):
            return True
        session = session_now(now)
        if session is None or now > session.closes + EVENING:
            return False
        owed = {of_system(Alarm.GATEWAY), of_system(Alarm.RECORDS)}
        return bool(
            unfinished or self._watched(now) or owed & self.ledger.issues().keys()
        )

    def _connect(self, work: Callable[[InstructionBroker, Look], None]) -> Look | None:
        """Look at everything on one new connection, then do some work on it.

        Return what was seen if it is all there. An error that puts the account
        or the session in doubt ends the pass here, and nothing is written to IB
        until a person has acknowledged it.
        """
        self.report.gateway = 'failed'
        matters = bool(self.ledger.unfinished() or self._due(self.now()))
        try:
            with self.tools.open_broker(self.config) as broker:
                look = Look(broker, self.ledger, self.now)
                look.read()
                self._note(look)
                work(broker, look)
                broker.check()
        except (AccountMismatchError, SessionError) as error:
            self.wrong(of_system(Alarm.SESSION), str(error), for_person=True)
            return None
        except BrokerError as error:
            if isinstance(error, PortClosedError):
                self.report.gateway = f'the port {error.reason}'
            if matters:
                self.wrong(of_system(Alarm.GATEWAY), str(error))
            return None
        self.report.gateway = 'connected'
        self.right(of_system(Alarm.GATEWAY))
        if not look.complete:
            self.wrong(of_system(Alarm.RECORDS), '; '.join(look.failures))
            return None
        self.report.checked = True
        self.right(of_system(Alarm.RECORDS))
        self._judge(look)
        return look

    def _note(self, look: Look) -> None:
        """Report what is at IB and belongs to no instruction."""
        for code, is_open in look.strangers.items():
            key = of_system(Alarm.STRANGER, code)
            # One that is over stays on IB's list of the day after it was seen to.
            if is_open or not self.ledger.was_raised(key):
                self.wrong(key, for_person=True)
        if look.unreadable:
            self.wrong(of_system(Alarm.UNREADABLE), for_person=True)
        busy = self._busy_stocks()
        for item in self._watched(self.now()):
            orders = self.ledger.orders(item.instruction_id)
            if orders and (contract := orders[0].order.contract_id) not in busy:
                self._check_stock(look, contract)

    def _busy_stocks(self) -> set[int]:
        """Return the stocks of the instructions that are not finished."""
        return {
            self._orders(item).opening.order.contract_id
            for item in self.ledger.unfinished()
        }

    def _check_stock(self, look: Look, contract: int) -> bool:
        """Report a position or an order in a stock that should have none."""
        clear = not look.positions.get(contract, 0) and not look.rows_in(contract)
        if not clear:
            self.wrong(of_system(Alarm.STOCK, contract), for_person=True)
        return clear

    def _ordinary(self, broker: InstructionBroker, look: Look) -> None:
        """Cancel, close and open, in this order, and look at the outcome."""
        if self._is_blocked:
            return
        self._cancel_openings(broker, look)
        if look.complete and self._may_send:
            for instruction in self.ledger.unfinished():
                self._close(broker, look, instruction)
            for instruction in self._due(self.now()):
                self._open(broker, look, instruction)
        if self.report.sent or self.report.cancelled:
            broker.wait_events(ANSWER_SECONDS)
            look.refresh()
            self._note(look)
        now = self.now()
        seek_prices(
            broker,
            self.ledger,
            [*self.ledger.unfinished(), *self._watched(now)],
            lambda item: self._stock(broker, item),
            now,
        )

    # Cancelling

    def _cancel_openings(self, broker: InstructionBroker, look: Look) -> None:
        """Ask to take back the openings that must not fill any more.

        Only a record of the order's end proves that it is over.
        """
        stopped = self.ledger.switch() is Switch.HALT
        for instruction in self.ledger.unfinished():
            orders = self._orders(instruction)
            order = orders.opening
            overdue = self.report.clock == 'ok' and is_overdue(
                instruction, order, self.now()
            )
            ref = order.order.order_ref
            rows = [row for row in look.own_rows(orders) if row.order_ref == ref]
            if order.proven is not None or not rows or not (stopped or overdue):
                continue

            def note(_: int, order: OrderRecord = order) -> None:
                self.ledger.learn(order, Step.CANCEL, self.now())

            try:
                broker.cancel(rows[0], wait_seconds=ANSWER_SECONDS, guard=note)
            except AccountMismatchError, SessionError:
                raise
            except BrokerError as error:
                # The alarm stays until the order's end is proven.
                self.say(f'cancel not requested: {ref}: {error}')
                continue
            self.report.cancelled += 1
            self.say(f'cancel requested: {ref}')
            look.take_messages(self.now())

    # Sending

    def _stock(self, broker: InstructionBroker, instruction: Instruction) -> Stock:
        return broker.resolve(
            instruction.symbol, instruction.primary_exchange, CURRENCY
        )

    def _place(
        self,
        broker: InstructionBroker,
        look: Look,
        request: Request,
        role: Role,
        claim: Callable[[NewOrder, datetime], str],
    ) -> bool:
        """Send an order once; tell whether it was handed to the connection.

        `claim` is the last look. It runs after the account check, with one
        reading of the clock, and writes the order down or says why it must
        not leave. Nothing is looked at between it and the sending.
        """

        def guard(order_id: int) -> None:
            look.take_last_messages(self.now())
            # From here on this one reading decides, and is the one recorded.
            now = self.now()
            if self.report.clock != 'ok':
                message = 'the clock went back'
                raise NotSentError(message)
            order = NewOrder(
                request.order_ref,
                role,
                request.side,
                request.shares,
                request.timing,
                request.stock.contract_id,
                self.config.gateway.client_id,
                order_id,
            )
            try:
                reason = claim(order, now)
            except ClockWentBackError as error:
                self._clock_went_back(error)
                reason = str(error)
            if reason:
                raise NotSentError(reason)

        try:
            reply = broker.place(request, wait_seconds=ANSWER_SECONDS, guard=guard)
        except NotSentError as error:
            self.say(f'not sent: {request.order_ref}: {error}')
            return False
        self.report.sent += 1
        look.sent(reply)
        self.say(
            f'sent: {request.order_ref}: {request.side} {request.shares} '
            f'{request.stock.symbol}, {request.timing}: {reply.outcome}'
        )
        return True

    def _close(
        self, broker: InstructionBroker, look: Look, instruction: Instruction
    ) -> None:
        """Send the one closing order, if every condition for it is met."""
        key, leg = instruction.instruction_id, instruction.closing
        start, cutoff = closing_start(leg, self.config.closing), closing_cutoff(leg)

        def wanted() -> int:
            """Return the shares to close, or zero when it is not for the program."""
            orders = self._orders(instruction)
            automatic = orders.closing is None and not self.ledger.reasons(key)
            return (orders.opening.proven or 0) if automatic else 0

        if not wanted() or not start <= self.now() < cutoff:
            return
        try:
            stock = self._stock(broker, instruction)
        except AccountMismatchError, SessionError:
            raise
        except BrokerError as error:
            self.wrong(of_instruction(key, Alarm.CLOSE_WAITS), str(error))
            return
        # The last look at the stock. What it finds is in the ledger afterwards.
        look.refresh()
        self._note(look)
        shares = wanted()
        reason = look.why_not_close(instruction)
        if stock.contract_id != self._orders(instruction).opening.order.contract_id:
            reason = 'the stock is another one now'
        if reason or not shares:
            self.wrong(of_instruction(key, Alarm.CLOSE_WAITS), reason)
            return

        def refusal(now: datetime) -> str:
            if not start <= now < cutoff:
                return 'it is not the time for it'
            return '' if wanted() == shares else 'the records of its orders changed'

        timing = Timing(leg.auction.value)
        request = Request(stock, leg.side, shares, timing, f'{REF_PREFIX}{key}-c')
        self._place(
            broker,
            look,
            request,
            Role.CLOSE,
            lambda order, now: self.ledger.add_closing(key, order, now, refusal),
        )

    def _open(
        self, broker: InstructionBroker, look: Look, instruction: Instruction
    ) -> None:
        """Send one opening order that is due, after its own checks."""
        key, leg = instruction.instruction_id, instruction.opening
        alarm = of_instruction(key, Alarm.NOT_OPENED)
        try:
            stock = self._stock(broker, instruction)
            borrow, objection, checked = self._check_borrow(broker, instruction, stock)
        except AccountMismatchError, SessionError:
            raise
        except BrokerError as error:
            self.wrong(alarm, str(error))
            return
        look.refresh()
        self._note(look)
        issues = {*self.ledger.issues(), *self._found.wrong}
        if (
            not look.complete
            or look.unreadable
            or any(name.startswith(of_system(Alarm.STRANGER)) for name in issues)
        ):
            self.wrong(alarm, "IB's records are not all read or not all known")
            return
        contract = stock.contract_id
        # The limits refuse a stock that another instruction still holds.
        if contract not in self._busy_stocks() and (
            not self._check_stock(look, contract)
            or of_system(Alarm.STOCK, contract) in issues
        ):
            objection = 'the account already holds or trades this stock'

        def claim(order: NewOrder, now: datetime) -> str:
            unlent = (
                ''
                if borrow is None
                else borrow_refusal(borrow, instruction.shares, now)
            )
            event = self.ledger.decide_opening(
                instruction,
                self.config.limits,
                now,
                offered=True,
                order=order,
                objection=objection or unlent,
                checked=checked,
                claim=json.dumps({'triggered_at': self._started.isoformat()}),
            )
            if event is None:
                return 'it is not the time for it, or the openings are stopped'
            return '' if event.kind is Kind.CLAIMED else f'{event.kind}: {event.note}'

        request = Request(
            stock,
            leg.side,
            instruction.shares,
            Timing(leg.auction.value),
            f'{REF_PREFIX}{key}-o',
        )
        if self._place(broker, look, request, Role.OPEN, claim):
            self.say(f'claimed: {key}: {describe(instruction)}')

    def _check_borrow(
        self, broker: InstructionBroker, instruction: Instruction, stock: Stock
    ) -> tuple[Borrow | None, str, str]:
        """Return the borrow list's row, why it cannot be used, and all that is known.

        What IB's ticks and the restricted list say is recorded and decides
        nothing.
        """
        if instruction.opening.side is not Side.SELL:
            return None, '', ''
        known: dict[str, object] = {}
        borrow, objection = None, ''
        try:
            borrow = read_borrow(self.config.borrow_list, instruction.symbol)
            known['list'] = {
                'generated': borrow.generated.isoformat(),
                'shares': borrow.shares,
                'fee_rate': None if borrow.fee_rate is None else str(borrow.fee_rate),
            }
        except ListError as error:
            objection = f'the borrow list cannot be used: {error}'
            self.wrong(of_system(Alarm.LISTS), objection)
        try:
            found = read_restriction(
                self.config.restricted_list, instruction.symbol, self.now()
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
            ticks = broker.availability(stock, wait_seconds=ANSWER_SECONDS)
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

    def _judge_by_time(self) -> None:
        """Say what is not in order by the ledger and the clock alone.

        This runs in every pass, whether or not IB was asked, and ends no alarm
        but that of an opening order that was decided on.
        """
        if self.report.clock == 'ok':
            now = self.now()
            for instruction in self.ledger.unfinished():
                for kind in self._not_in_order(instruction, now):
                    self.wrong(of_instruction(instruction.instruction_id, kind))
        for item in self.ledger.decided():
            self.right(of_instruction(item.instruction_id, Alarm.NOT_OPENED))
        for item in self.ledger.unfinished():
            for why in self.ledger.reasons(item.instruction_id):
                key = of_instruction(item.instruction_id, why)
                self.wrong(key, for_person=True)

    def _judge(self, look: Look) -> None:
        """Compare the ledger with IB, end what is over, and end the alarms that are.

        With a clock that went back nothing is ended: what was late would seem
        to be in time again.
        """
        now, is_sure = self.now(), self.report.clock == 'ok'
        for instruction in self.ledger.unfinished():
            key, orders = instruction.instruction_id, self._orders(instruction)
            found = self._not_in_order(instruction, now)
            if not look.position_agrees(orders.opening.order.contract_id):
                found.add(Alarm.POSITION)
            for kind in found:
                self.wrong(of_instruction(key, kind))
            if not is_sure:
                continue
            for kind in (
                Alarm.OPENING_UNCLEAR,
                Alarm.CANCEL_UNCONFIRMED,
                Alarm.POSITION,
                Alarm.CLOSE_WAITS,
                Alarm.CLOSE_UNVERIFIED,
            ):
                self.right(of_instruction(key, kind))
            if (
                not found
                and orders.proven
                and orders.position == 0
                and not self.ledger.reasons(key)
            ):
                note = 'closed' if orders.opening.proven else 'nothing was opened'
                self.ledger.finish(key, note, now)
                self.say(f'finished: {key}: {note}')

    def _not_in_order(self, instruction: Instruction, now: datetime) -> set[Alarm]:
        """Say what is not verified; what is past its last moment goes to a person."""
        key, orders = instruction.instruction_id, self._orders(instruction)
        if orders.opening.proven is None:
            stopped = self.ledger.switch() is Switch.HALT
            doubt = opening_doubt(instruction, orders.opening, now, stopped=stopped)
        else:
            doubt = closing_doubt(instruction, orders, now, self.config.closing)
        why = is_for_person(instruction, orders, now)
        if why is not None and not self.ledger.reasons(key):
            self.ledger.leave(key, why, now)
        return set() if doubt is None else {doubt}

    # What a person asks for

    def _find(self, instruction_id: str) -> Instruction:
        for item in self.ledger.unfinished():
            if item.instruction_id == instruction_id:
                return item
        message = 'no unfinished instruction has that id'
        raise RefusedError(message)

    def _connect_for_person(
        self, work: Callable[[InstructionBroker, Look], None]
    ) -> None:
        look = self._connect(work)
        self._judge_by_time()
        if look is None:
            message = 'IB could not be asked, or not all of its records could be read'
            if self.report.sent:
                message = (
                    'the order has left, and what became of it could not be read; '
                    'look at IB before anything else is sent'
                )
            raise RefusedError(message)

    def finish_for_person(self, instruction_id: str, reason: str) -> None:
        """End an instruction, if IB shows neither an order nor a share of it."""
        instruction = self._find(instruction_id)
        if not self._is_clock_right():
            message = 'the clock is behind a moment that was seen'
            raise RefusedError(message)
        seen: list[str] = []

        def check(_: InstructionBroker, look: Look) -> None:
            orders = self._orders(instruction)
            contract = orders.opening.order.contract_id
            refs = {order.order.order_ref for order in orders.every}
            names = {order.perm_id for order in orders.every} - {0}
            rows = [
                row
                for row in look.rows
                if row.order_ref in refs
                or (row.order is not None and row.order.perm_id in names)
                or (row.order is None and row.contract_id in {0, contract})
            ]
            if rows:
                seen.append('IB lists an order of it, or one that cannot be read')
            if look.positions.get(contract, 0) != look.expected(
                contract, instruction_id
            ):
                seen.append(
                    'IB shows a position in its stock that is not accounted for'
                )
            if look.complete and not seen:
                now = self.now()
                self.ledger.say('finish', instruction_id, reason, now)
                self.ledger.finish(instruction_id, 'by a person', now)
                for key in self.ledger.issues():
                    if is_about(key, instruction_id):
                        self.right(key)

        self._connect_for_person(check)
        if seen:
            raise RefusedError('; '.join(seen))

    def close_for_person(self, instruction_id: str, shares: int, reason: str) -> None:
        """Send one closing order that a person asks for, at the market."""
        instruction = self._find(instruction_id)
        self._is_clock_right()
        if not self._may_send:
            message = 'a session was not acknowledged, or the clock is behind'
            raise RefusedError(message)
        refused: list[str] = []

        def refusal(now: datetime) -> str:
            left = self._orders(instruction).to_close
            if shares > left:
                return f'at most {max(left, 0)} shares are confirmed to be left'
            return '' if in_session(now) else 'the regular session is not under way'

        def claim(order: NewOrder, now: datetime) -> str:
            refused.append(self.ledger.add_closing(instruction_id, order, now, refusal))
            return refused[-1]

        def send(broker: InstructionBroker, look: Look) -> None:
            stock = self._stock(broker, instruction)
            look.refresh()
            if objection := refusal(self.now()) or self._why_not_for_person(
                look, instruction, stock, shares
            ):
                refused.append(objection)
                return
            number = 1 + len(self._orders(instruction).by_person)
            ref = f'{REF_PREFIX}{instruction_id}-p{number}'
            request = Request(stock, instruction.closing.side, shares, Timing.DAY, ref)
            if self._place(broker, look, request, Role.PERSON, claim):
                self.ledger.say('close', ref, reason, self.now())
                broker.wait_events(ANSWER_SECONDS)
                look.refresh()

        self._connect_for_person(send)
        if any(refused) or not self.report.sent:
            raise RefusedError('; '.join(filter(None, refused)) or 'nothing was sent')

    def _why_not_for_person(
        self, look: Look, instruction: Instruction, stock: Stock, shares: int
    ) -> str:
        """Say why a person's closing order would not only close, or nothing."""
        contract = self._orders(instruction).opening.order.contract_id
        held = look.positions.get(contract, 0)
        opened = signed(instruction.opening.side, 1)
        reasons = {
            "not all of IB's records could be read": not look.complete,
            'the stock has an open order, or one that cannot be read': (
                look.unreadable or bool(look.rows_in(contract))
            ),
            'the stock is another one now': stock.contract_id != contract,
            f'IB shows a position of {held}': opened * held < shares,
        }
        return '; '.join(reason for reason, holds in reasons.items() if holds)
