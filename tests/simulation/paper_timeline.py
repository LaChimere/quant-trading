"""A small world whose messages reach a paper command in any order.

The world has two stocks, their positions and one or two working orders. While
a command reads, orders fill or end, the Gateway serves requests, and messages
arrive. A chooser decides what happens next, so one seed is one timeline. The
world knows the truth at the moment of sending and what the command had read.

The model has limits. It does not check the contents of the order that is sent.
Lists bring each row together with its status. A quantity that is not known does
not count as wrong.
"""

import json
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import count
from random import Random
from typing import TYPE_CHECKING, Any, Protocol, override
from unittest.mock import Mock

from ib_async import Contract, Execution, Order, OrderState

from quant_trading.instruction_broker.ib import PaperBroker
from quant_trading.instructions import journal, operator, orders
from tests.simulation.instructions import ACCOUNT
from tests.simulation.paper_commands import CONTRACT, REDUCE, Desk

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    import pytest

TARGET, OTHER = 901, 902
SIZE = 10
PART = 3
TARGET_PERM = 501
_AFTER = 'after the last list'
_BETWEEN = 'between the answers of the last read'
_MISSING = 'missing from late positions'
_REPORTED = 'missing from late positions, although reported'
COMMANDS = ('open', 'close', 'reduce', 'cancel')


class Chooser(Protocol):
    """Decide among a number of options, the first being the quiet one."""

    def pick(self, options: int) -> int:
        """Return the index of one option."""
        ...


class Seeded:
    """Choose at random, the same way for the same seed."""

    def __init__(self, seed: int) -> None:
        self._random = Random(seed)  # noqa: S311 - a repeatable test, not a secret

    def pick(self, options: int) -> int:
        """Return any option."""
        return self._random.randrange(options)


class Exhaustive:
    """Walk through every sequence of choices, one timeline after the other."""

    def __init__(self) -> None:
        self._path: list[tuple[int, int]] = []
        self._depth = 0

    def pick(self, options: int) -> int:
        """Repeat the planned path, then take first options."""
        if self._depth == len(self._path):
            self._path.append((0, options))
        choice, known = self._path[self._depth]
        assert known == options, 'the world must repeat itself'
        self._depth += 1
        return choice

    def timelines(self) -> Iterator[None]:
        """Yield once for each path until none is left."""
        while True:
            self._depth = 0
            yield
            while self._path and self._path[-1][0] + 1 == self._path[-1][1]:
                self._path.pop()
            if not self._path:
                return
            choice, options = self._path.pop()
            self._path.append((choice + 1, options))


@dataclass(frozen=True)
class Scope:
    """Bound what can happen in one timeline."""

    command: str
    layout: tuple[tuple[bool, int], ...]
    """For each working order, whether it is ours, and its stock."""
    changes: int = 2
    kinds: tuple[str, ...] = ('fill', 'part', 'cancel')
    reports: tuple[str, ...] = ('status', 'execution', 'position', 'row')
    """Messages a change can cause. Each may also stay out until after sending."""
    calm: int = 1
    """A change or an unasked list is possible at one step in so many."""
    lists: int = 1
    """Order lists that come unasked."""
    early: bool = False
    """The unasked list arrives before the first request."""
    lagging: bool = False
    """Position answers can lack a fill for a while."""


@dataclass
class _Live:
    order: Order
    contract: int
    own: bool
    filled: int = 0
    working: bool = True
    status: str = 'Submitted'


@dataclass
class _Change:
    at: int
    live: _Live
    shares: int
    ends: bool
    filled: int
    told: bool = False
    """A message that shows the change has arrived."""
    booked: int | None = None
    """When position answers start to include it."""


@dataclass
class Outcome:
    """What a command did, against the truth."""

    sent: bool
    reason: str
    changed: bool
    excused: str = ''
    """The known limits that explain why a sent command had read something else."""
    wrong: str = ''
    """How the truth differs from what was read, if no known limit explains it."""
    target: bool = False
    """The difference concerns the stock to trade, or the order to cancel."""
    log: list[str] = field(default_factory=list[str])


type _Stream = list[tuple[str, Callable[[], None]]]
type _State = tuple[dict[int, int], dict[int, int]]


@dataclass
class _World:
    """Everything that belongs to one timeline."""

    start: dict[int, int]
    lives: list[_Live]
    lists: int
    changes: list[_Change] = field(default_factory=list[_Change])
    streams: list[_Stream] = field(default_factory=list[_Stream])
    """Messages on their way. Each stream keeps its order, the rest is open."""
    requests: list[int] = field(default_factory=list[int])
    clock: Iterator[int] = field(default_factory=lambda: count(1))
    numbers: Iterator[int] = field(default_factory=lambda: count(1))
    log: list[str] = field(default_factory=list[str])
    subscribed: bool = False
    positions_read: bool = False
    ended: bool = False
    positions_at: int = 0
    served: dict[int, int] = field(default_factory=dict[int, int])
    """When each requested list was fixed."""
    answered: list[int] = field(default_factory=list[int])
    """The requested lists whose end has arrived."""
    after_positions: int = 1 << 30
    """The number of that request."""
    read_positions: dict[int, int] = field(default_factory=dict[int, int])
    read_orders: dict[int, int | None] = field(default_factory=dict[int, 'int | None'])
    sent: _State | None = None
    """The truth at the moment of sending."""


class Timeline(Desk):
    """Replace the prompt answers of the desk by a schedule."""

    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, patch)
        patch.setattr(journal.os, 'fsync', Mock())
        self.scheduled = False
        self.world = _World({}, [], 0)
        self.pending = Order()
        self.chooser: Chooser = Seeded(0)
        self.scope = Scope('reduce', ())
        self.unasked.side_effect = self._connected
        self._saved: dict[str, bytes] = {}
        self._past = self.completions, self.executions
        self._prepare(patch)

    def _prepare(self, patch: pytest.MonkeyPatch) -> None:
        """Send the earlier orders once, and keep the journal for each command."""
        self.perm = TARGET_PERM
        self._saved['reduce'] = b''
        own = self.path
        self.path = own.with_name('b2.json')
        self.data['id'] = 'b2'
        self.details[0].contract = replace(CONTRACT, conId=OTHER)
        self.pending = self.open()
        self._saved['cancel'] = self._saved['open'] = self.journal.read_bytes()
        self.journal.unlink()
        self.path = own
        self.data['id'] = 'a1'
        self.details[0].contract = CONTRACT
        self.filled(SIZE)
        self._saved['close'] = self.journal.read_bytes()
        self._past = self.completions, self.executions
        holdings, listing = PaperBroker.holdings, PaperBroker.open_orders

        def positions(broker: PaperBroker) -> Any:
            rows = holdings(broker)
            self.world.read_positions = {
                key: shares for key, (shares, _) in rows.items()
            }
            self.world.positions_read = True
            return rows

        def working(broker: PaperBroker) -> Any:
            rows = listing(broker)
            self.world.read_orders = {
                row.order.perm_id: row.order.filled_quantity for row in rows
            }
            return rows

        patch.setattr(PaperBroker, 'holdings', positions)
        patch.setattr(PaperBroker, 'open_orders', working)

    def play(self, scope: Scope, chooser: Chooser) -> Outcome:
        """Run one command through one timeline."""
        self.scope, self.chooser = scope, chooser
        self.ids = iter(range(5000, 6000))
        self.now = self.now.replace(hour=9 if scope.command == 'open' else 10)
        self.journal.unlink(missing_ok=True)
        if self._saved[scope.command]:
            self.journal.write_bytes(self._saved[scope.command])
        self.completions, self.executions = (
            self._past if scope.command == 'close' else ([], [])
        )
        self.world = _World(
            {TARGET: 0 if scope.command == 'open' else SIZE, OTHER: SIZE},
            [self._live(number, *kind) for number, kind in enumerate(scope.layout)],
            scope.lists,
        )
        self.scheduled = True
        special: dict[str, tuple[str, ...]] = {
            'reduce': (*REDUCE[:3], str(SIZE), *REDUCE[4:]),
            'cancel': ('cancel', self.pending.orderRef),
        }
        args = special.get(scope.command, (scope.command, str(self.path)))
        try:
            _, line = operator.main(['--config', str(self.config), *args])
        finally:
            self.scheduled = False
        return self._judge(line)

    def _live(self, number: int, own: bool, contract: int) -> _Live:  # noqa: FBT001 - a layout row
        """Describe one order. Those that sell only exist to change a position."""
        buys = self.scope.command == 'open' or contract == OTHER
        order = replace(
            self.pending,
            orderId=300 + number,
            permId=600 + number,
            orderRef=f'other-{number}',
            clientId=orders.CLIENT if own else 18,
            action='BUY' if buys else 'SELL',
        )
        if own and contract == OTHER and self.scope.command in {'open', 'cancel'}:
            # The journal must know this order.
            order = replace(self.pending)
        self.contracts[order.permId] = replace(CONTRACT, conId=contract)
        return _Live(order, contract, own)

    # What the world does.

    def _note(self, text: str) -> int:
        now = next(self.world.clock)
        self.world.log.append(f'{now:3} {text}')
        return now

    def _open(self) -> list[_Live]:
        return [live for live in self.world.lives if live.working]

    def _change(self) -> None:
        live = self._open()[self.chooser.pick(len(self._open()))]
        kind = self.scope.kinds[self.chooser.pick(len(self.scope.kinds))]
        shares = {'fill': SIZE - live.filled, 'part': PART, 'cancel': 0}[kind]
        if live.filled + shares >= SIZE:
            shares, kind = SIZE - live.filled, 'fill'
        live.filled += shares
        live.working = kind == 'part'
        live.status = {'fill': 'Filled', 'cancel': 'Cancelled'}.get(kind, live.status)
        at = self._note(f'CHANGE {live.order.permId} {kind} filled={live.filled}')
        change = _Change(at, live, shares, not live.working, live.filled)
        if not shares:
            change.booked = at
        elif self.scope.lagging and self.chooser.pick(2):
            self.world.streams.append(
                [(f'book {live.order.permId}', self._booking(change))]
            )
        else:
            change.booked = at
        self.world.changes.append(change)
        for report in self.scope.reports:
            if self._can_report(report, change) and self.chooser.pick(2):
                self.world.streams.append([self._report(report, change)])

    def _booking(self, change: _Change) -> Callable[[], None]:
        def book() -> None:
            change.booked = next(self.world.clock)

        return book

    def _can_report(self, report: str, change: _Change) -> bool:
        if report == 'position':
            return self.world.subscribed and change.shares > 0
        if report == 'execution':
            return change.live.own and change.shares > 0
        return change.live.own

    def _report(self, report: str, change: _Change) -> tuple[str, Callable[[], None]]:
        """Fix a message at the time of the change. It can arrive much later."""
        live, order = change.live, change.live.order
        status, filled = live.status, live.filled
        shares = self._booked()[live.contract]

        def send() -> None:
            wrapper = self.ib.wrapper
            contract = self.contracts[order.permId]
            # A row says nothing about a partial fill.
            change.told |= report != 'row' or change.ends
            if report == 'status':
                self.status(order, status, filled)
            elif report == 'row':
                state = OrderState(status=status)
                wrapper.openOrder(order.orderId, contract, order, state)
            elif report == 'position':
                held = Decimal(shares)
                wrapper.position(ACCOUNT, contract, held, Decimal(50))
            else:
                row = Execution(
                    execId=f'{order.permId}.{filled}',
                    time=self.now,
                    acctNumber=ACCOUNT,
                    side='BOT' if order.action == 'BUY' else 'SLD',
                    shares=Decimal(change.shares),
                    cumQty=Decimal(filled),
                    price=Decimal(51),
                    clientId=order.clientId,
                    orderId=order.orderId,
                    permId=order.permId,
                    orderRef=order.orderRef,
                )
                wrapper.execDetails(-1, contract, row)

        return f'{report} {order.permId} {status} filled={filled}', send

    def _booked(self, changes: Sequence[_Change] | None = None) -> dict[int, int]:
        shares = dict(self.world.start)
        for change in self.world.changes if changes is None else changes:
            if changes is not None or change.booked is not None:
                sign = 1 if change.live.order.action == 'BUY' else -1
                shares[change.live.contract] += sign * change.shares
        return shares

    def _rows(self, name: str, *, own: bool) -> _Stream:
        """Fix a list now. Its rows and its end arrive one by one."""
        rows: _Stream = []
        for live in self._open():
            if own and not live.own:
                continue
            order, status, filled = live.order, live.status, live.filled

            def send(
                order: Order = order, status: str = status, filled: int = filled
            ) -> None:
                state = OrderState(status=status)
                contract = self.contracts[order.permId]
                self.ib.wrapper.openOrder(order.orderId, contract, order, state)
                self.status(order, status, filled)

            rows.append((f'{name} row {order.permId} filled={filled}', send))
        rows.append((f'{name} end', self._end))
        return rows

    def _end(self) -> None:
        self.world.ended = True
        self.ib.wrapper.openOrderEnd()

    # What the Gateway does.

    def _serve(self) -> None:
        number = self.world.requests.pop(0)
        now = self._note(f'serve list {number}')
        self.world.served[number] = now
        rows = self._rows(f'list {number}', own=False)
        name, end = rows.pop()

        def answered() -> None:
            self.world.answered.append(number)
            end()

        self.world.streams.append([*rows, (name, answered)])

    def _push(self) -> None:
        self.world.lists -= 1
        self._note('unasked list')
        rows = self._rows('unasked', own=True)
        # No list came when this client had no order.
        if len(rows) > 1:
            self.world.streams.append(rows)

    def _pump(self, waiting: Callable[[], bool]) -> None:
        """Let things happen until nothing is awaited and the chooser stops."""
        while True:
            steps: list[Callable[[], None]] = []
            if self.world.requests:
                steps.append(self._serve)
            steps.extend(self._delivery(stream) for stream in self.world.streams)
            if self.world.lists and not self.scope.early and self._stirs():
                steps.append(self._push)
            if (
                len(self.world.changes) < self.scope.changes
                and self._open()
                and self._stirs()
            ):
                steps.append(self._change)
            if not waiting():
                steps.insert(0, lambda: None)
            if not steps:
                continue
            choice = self.chooser.pick(len(steps))
            if not choice and not waiting():
                return
            steps[choice]()

    def _stirs(self) -> bool:
        return not self.chooser.pick(self.scope.calm)

    def _delivery(self, stream: _Stream) -> Callable[[], None]:
        def deliver() -> None:
            name, send = stream.pop(0)
            if not stream:
                self.world.streams.remove(stream)
            self._note(f'  -> {name}')
            send()

        return deliver

    def _connected(self) -> None:
        if not self.scheduled:
            self.push()
            return
        if self.scope.early:
            while self.world.lists:
                self._push()
            while self.world.streams:
                self._delivery(self.world.streams[0])()
        self._pump(lambda: False)

    @override
    def _list(self) -> None:
        if not self.scheduled:
            super()._list()
            return
        number = next(self.world.numbers)
        if self.world.positions_read and self.world.after_positions > number:
            self.world.after_positions = number
        self._note(f'ask list {number}')
        self.world.requests.append(number)
        self.world.ended = False
        self._pump(lambda: not self.world.ended)

    @override
    def _positions(self) -> None:
        if not self.scheduled:
            super()._positions()
            return
        self._pump(lambda: False)
        self.world.subscribed = True
        self.world.positions_at = self._note('serve positions')
        for key, shares in self._booked().items():
            self.ib.wrapper.position(
                ACCOUNT, replace(CONTRACT, conId=key), Decimal(shares), Decimal(50)
            )
            self._pump(lambda: False)
        self.ib.wrapper.positionEnd()
        self._pump(lambda: False)

    @override
    def _summary(self, number: int, _group: str, _tags: str) -> None:
        if self.scheduled:
            self._pump(lambda: False)
        super()._summary(number, _group, _tags)

    @override
    def _place(self, number: int, _contract: Contract, order: Order) -> None:
        self._sending()
        super()._place(number, _contract, order)

    @override
    def _cancel(self, number: int, _request: object) -> None:
        self._sending()
        if self.scheduled:
            self.cancelled.append(number)
        else:
            super()._cancel(number, _request)

    # Who was right.

    def _state(self, booked: Sequence[_Change], listed: Sequence[_Change]) -> _State:
        """Return the positions and the working orders after these changes alone."""
        filled = {live.order.permId: 0 for live in self.world.lives}
        for change in listed:
            filled[change.live.order.permId] = change.filled
            if change.ends:
                del filled[change.live.order.permId]
        held = {key: value for key, value in self._booked(booked).items() if value}
        return held, filled

    def _sending(self) -> None:
        if self.scheduled:
            self._note('SEND')
            self.world.sent = self._state(self.world.changes, self.world.changes)

    def _hidden(self, change: _Change) -> str:
        """Name the limit that hides a change, or return an empty text.

        A name is no proof that a command had to miss the change. It says which
        limit of the design applies, so that a test can expect or refuse it.
        """
        world = self.world
        told = any(
            other.told and other.live is change.live and other.at >= change.at
            for other in world.changes
        )
        last = [
            world.served[number]
            for number in world.answered
            if number >= world.after_positions
        ]
        if not told and change.at > max(last):
            return _AFTER
        if not told and change.at > min(last) and not change.live.own:
            # The read joins its answers, so the order still counts as working.
            return _BETWEEN
        late = change.booked is None or change.booked > world.positions_at
        # The fill came first, and still the positions lacked it.
        if late and change.at < min(world.positions_at, *world.served.values()):
            return _REPORTED if told else _MISSING
        return ''

    def _agrees(self, state: _State) -> bool:
        """Compare with what was read. A quantity can be unknown, but not wrong."""
        held, filled = state
        return self.world.read_positions == held and self.world.read_orders == {
            perm: None if self.world.read_orders.get(perm, 0) is None else count
            for perm, count in filled.items()
        }

    def _misses_target(self, held: dict[int, int], filled: dict[int, int]) -> bool:
        """Tell whether the command acted on something that was not so."""
        world = self.world
        if self.scope.command == 'cancel':
            return self.pending.permId not in filled
        there = {live.order.permId for live in world.lives if live.contract == TARGET}
        return (
            held.get(TARGET, 0) != world.read_positions.get(TARGET, 0)
            or there & filled.keys() != there & world.read_orders.keys()
        )

    def _judge(self, line: str) -> Outcome:
        reason = json.loads(line).get('reason', '') if self.world.sent is None else ''
        result = Outcome(self.world.sent is not None, reason, bool(self.world.changes))
        result.log = self.world.log
        if self.world.sent is None:
            return result
        if self._agrees(self.world.sent):
            return result
        result.target = self._misses_target(*self.world.sent)
        limits = [(change, self._hidden(change)) for change in self.world.changes]
        booked = [change for change, limit in limits if not limit]
        listed = [change for change, limit in limits if limit not in {_AFTER, _BETWEEN}]
        hidden = {limit for _, limit in limits} - {''}
        if self._agrees(self._state(booked, listed)):
            result.excused = ', '.join(sorted(hidden))
        else:
            read = self.world.read_positions, self.world.read_orders
            result.wrong = f'read {read}, true {self.world.sent}'
        return result
