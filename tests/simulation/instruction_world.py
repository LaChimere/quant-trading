"""An IB that keeps the truth apart from what it tells, and judges every order.

The lists of `Market` hold the truth. What the program reads passes through a
view: records come late, twice, without a field or not at all, vanish and come
back, and rows of somebody else carry our references. No number in the view is
false, because nothing could be done about that.

The checks here know the design and not the program: they use the instruction's
own values, times written out below and what the view has told.
"""

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, override

from quant_trading.broker.port import AccountMismatchError, BrokerError
from quant_trading.instruction_broker.port import SessionError
from quant_trading.instructions.files import EASTERN
from quant_trading.orders.planning import Side
from tests.simulation.instruction_broker import listed, whole
from tests.simulation.instruction_desk import Market

if TYPE_CHECKING:
    import random
    from collections.abc import Callable

    from quant_trading.broker.port import BrokerOrder
    from quant_trading.instruction_broker.port import (
        Execution,
        OrderEvent,
        Reply,
        Request,
        WorkingOrder,
    )
    from quant_trading.instructions.files import Instruction, Leg

ENDS = {'Filled', 'Cancelled'}
CLOCKS = {'open': ('09:30', '09:05', '09:26'), 'close': ('16:00', '09:41', '15:40')}
"""For an auction: when it is, and from when until when a closing order may leave."""


def moment(leg: Leg, clock: str) -> datetime:
    """Return a time of day in New York on an order's session."""
    hour, minute = map(int, clock.split(':'))
    day = leg.session
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=EASTERN)


def auction(leg: Leg) -> datetime:
    """Return when an order's auction is, on a regular day."""
    return moment(leg, CLOCKS[leg.auction.value][0])


def change(side: Side, shares: int) -> int:
    """Return shares as they change a position."""
    return shares if side is Side.BUY else -shares


@dataclass
class Told:
    """What the program has been told of one order."""

    shares: int
    ends: set[tuple[str, int | None]] = field(
        default_factory=set[tuple[str, int | None]]
    )
    executions: dict[str, int] = field(default_factory=dict[str, int])
    working: int = 0
    """The most shares a working row called filled."""
    returned: bool = False
    """It was listed after it was told to be over."""

    @property
    def count(self) -> int | None:
        """Return the shares it filled in all, if the records say so and agree."""
        counts = {count for _, count in self.ends if count is not None}
        executed = sum(self.executions.values())
        if self.ends and executed == self.shares:
            counts.add(executed)
        if self.returned or len(counts) != 1:
            return None
        (count,) = counts
        agrees = not self.executions or executed == count
        return count if agrees and self.working <= count else None

    @property
    def most(self) -> int:
        """Return the most shares any record has called filled."""
        counts = [count or 0 for _, count in self.ends]
        return max([self.working, sum(self.executions.values()), *counts])


class World(Market):
    """The simulated IB of a random story."""

    def __init__(self, pick: random.Random) -> None:
        """Start with an empty account and everything told as it is."""
        super().__init__()
        self.pick = pick
        self.noise = 0.0
        """How likely each distortion of a record is."""
        self.instructions: dict[str, Instruction] = {}
        self.told: dict[str, Told] = {}
        self.names: dict[int, str] = {}
        """Our references by the permanent id of the real order."""
        self.sent_refs: Counter[str] = Counter()
        self.blocked = False
        """A session failed, and no person has acknowledged it."""
        self.halted = False
        self.latest = datetime.min.replace(tzinfo=EASTERN)
        """The latest moment the program has read off its clock."""
        self.seen_positions: dict[int, int] = {}
        self.seen_rows: list[WorkingOrder] = []
        self.shown: dict[str, list[WorkingOrder]] = {}
        """Our own rows in the latest list, by reference."""
        self.held: set[str] = set()
        self.cancelling: set[str] = set()
        self.spoiled: set[str] = set()
        """Instructions of which the view has shown something that is not theirs."""
        self.loose: set[int] = set()
        """Stocks in which the latest list has an order that is no instruction's."""
        self.excused: set[int] = set()
        """Stocks whose trouble a person acknowledged after the latest look."""
        self.by_person: set[str] = set()
        self.strange: list[BrokerOrder] = []
        """Orders of another client with one of our references."""
        self.lagging: dict[int, int] = {}
        """What the view still shows of a position that has changed."""
        self.changed_at = self.latest
        """When the truth last changed."""

    def chance(self, share: float = 1.0) -> bool:
        """Decide whether a distortion happens."""
        return self.pick.random() < self.noise * share

    # The truth

    def really_filled(self, ref: str) -> int:
        """Return the shares an order has filled."""
        return self.truth.get(ref, 0)

    def net(self, name: str) -> int:
        """Return the shares an instruction really holds, with their sign."""
        legs = self.instructions[name]
        opened = change(legs.opening.side, self.really_filled(f'pi-{name}-o'))
        closed = [
            r for r in self.truth if r.startswith((f'pi-{name}-c', f'pi-{name}-p'))
        ]
        return opened + sum(
            change(legs.closing.side, self.truth[ref]) for ref in closed
        )

    def really_works(self, ref: str) -> bool:
        """Tell whether the real order with a reference can still trade."""
        return any(row.order_ref == ref for row in self.working)

    # The view

    def _fail(self) -> None:
        """Break the session, or one request, now and then."""
        if self.chance(0.02):
            if self.pick.random() < 0.5:
                self.lost = True
            else:
                self.account_matches = False
        elif self.chance(0.03):
            self._check()
            raise BrokerError('IB did not answer in time')

    @override
    def _check(self, wait_seconds: float | None = None) -> None:
        try:
            super()._check(wait_seconds)
        except AccountMismatchError, SessionError:
            self.blocked = True
            raise

    def owner(self, ref: str) -> str:
        """Return the instruction of one of our references."""
        return ref.removeprefix('pi-').rpartition('-')[0]

    @override
    def completed_orders(self) -> list[BrokerOrder]:
        self._fail()
        rows: list[BrokerOrder] = []
        for row in super().completed_orders():
            if self.chance(0.3):
                continue
            shown = row
            if self.chance(0.3):
                shown = replace(row, filled_quantity=None)
            if self.chance(0.3):
                shown = replace(shown, client_id=0, order_id=0, quantity=0)
            rows += [shown] * (1 + self.chance(0.2))
            if row.order_ref in self.told:
                self.told[row.order_ref].ends.add((row.status, shown.filled_quantity))
        for row in self.strange:
            if row.status in ENDS:
                rows.append(row)
                self.spoiled.add(self.owner(row.order_ref))
        self.pick.shuffle(rows)
        return rows

    @override
    def executions(self, *, wait_seconds: float | None = None) -> list[Execution]:
        self._fail()
        rows: list[Execution] = []
        for fill in super().executions(wait_seconds=wait_seconds):
            if self.chance(0.3):
                continue
            row = fill.execution
            shown = replace(row, perm_id=0) if self.chance(0.2) else row
            rows += [replace(fill, execution=shown)] * (1 + self.chance(0.2))
            if row.order_ref in self.told:
                self.told[row.order_ref].executions[row.execution_id] = row.quantity
        self.pick.shuffle(rows)
        return rows

    @override
    def positions(self) -> dict[int, int]:
        self._fail()
        self.seen_positions = super().positions() | self.lagging
        return self.seen_positions.copy()

    @override
    def open_orders(self) -> list[WorkingOrder]:
        self._fail()
        rows: list[WorkingOrder] = []
        self.shown = {}
        for row in super().open_orders():
            if self.chance(0.2):
                continue
            shown = replace(row, why_held=None) if self.chance(0.3) else row
            rows.append(shown)
            if row.order_ref in self.told and whole(row).client_id == self.client_id:
                self._show(row.order_ref, shown)
        rows += [listed(row) for row in self.strange if row.status not in ENDS]
        self.pick.shuffle(rows)
        self._listed = set(rows)
        self.seen_rows = rows
        ours = [row for shown in self.shown.values() for row in shown]
        self.loose.clear()
        self.excused.clear()
        for row in rows:
            if row not in ours:
                self._spoil(row)
        return rows

    def _spoil(self, row: WorkingOrder) -> None:
        """Remember a row that belongs to nobody the program knows."""
        for name, instruction in self.instructions.items():
            in_stock = row.contract_id == self.contract(instruction)
            if self.owner(row.order_ref) == name:
                self.spoiled.add(name)
            elif in_stock and self.is_done(name):
                self.loose.add(row.contract_id)
            elif in_stock and f'pi-{name}-o' in self.told:
                self.spoiled.add(name)

    def is_done(self, name: str) -> bool:
        """Tell whether the records say that an instruction holds nothing any more."""
        opening = self.told.get(f'pi-{name}-o')
        closing = self.told.get(f'pi-{name}-c')
        if opening is None or opening.count is None or name in self.by_person:
            return False
        return opening.count == (0 if closing is None else closing.count)

    def _show(self, ref: str, row: WorkingOrder) -> None:
        self.shown.setdefault(ref, []).append(row)
        told = self.told[ref]
        told.working = max(told.working, whole(row).filled_quantity or 0)
        told.returned |= bool(told.ends)
        if row.why_held:
            self.held.add(ref)
        elif row.why_held == '':
            self.held.discard(ref)

    @override
    def wait_events(self, seconds: float) -> tuple[OrderEvent, ...]:
        self._fail()
        return super().wait_events(seconds)

    def contract(self, instruction: Instruction) -> int:
        """Return the contract of an instruction's stock."""
        return next(
            s.contract_id for s in self.stocks if s.symbol == instruction.symbol
        )

    # Judging what leaves

    @override
    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        self._fail()

        def judged(order_id: int) -> None:
            assert guard is not None
            guard(order_id)
            self._judge(request)
            self.told[request.order_ref] = Told(request.shares)

        reply = super().place(request, wait_seconds=wait_seconds, guard=judged)
        self._hear(request.order_ref, reply)
        return reply

    def _hear(self, ref: str, reply: Reply) -> None:
        for event in reply.events:
            if event.status in ENDS and event.filled is not None:
                self.told[ref].ends.add((event.status, int(event.filled)))
            if event.why_held:
                self.held.add(ref)

    @override
    def cancel(
        self,
        order: WorkingOrder,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        self._fail()
        reply = super().cancel(order, wait_seconds=wait_seconds, guard=guard)
        ref = order.order_ref
        instruction = self.instructions[self.owner(ref)]
        assert not self.blocked, 'a cancel in a session that is in doubt'
        assert ref.endswith('-o'), 'a cancel of an order that closes'
        assert whole(order).client_id == self.client_id
        now, leg = self.clock(), instruction.opening
        assert (
            self.halted
            or (ref in self.held and now >= leg.send_by)
            or now >= auction(leg) + timedelta(minutes=5)
        ), 'a cancel without a reason'
        self.cancelling.add(ref)
        self._hear(ref, reply)
        return reply

    def _judge(self, request: Request) -> None:
        """Check every condition of the design at the moment an order leaves."""
        ref, now = request.order_ref, self.clock()
        self.sent_refs[ref] += 1
        assert self.sent_refs[ref] == 1, 'an order was sent twice'
        name, kind = self.owner(ref), ref.rpartition('-')[2]
        instruction = self.instructions[name]
        contract = request.stock.contract_id
        assert contract == self.contract(instruction)
        assert not self.blocked, 'an order in a session that is in doubt'
        assert now >= self.latest, 'an order while the clock is behind'
        rows = [row for row in self.seen_rows if row.contract_id == contract]
        assert not rows, 'the stock had an open order'
        if kind == 'o':
            assert not self.halted, 'an opening after a stop'
            assert instruction.not_before <= now < instruction.opening.send_by
            assert self.seen_positions.get(contract, 0) == 0
            assert request.side is instruction.opening.side
            assert request.shares == instruction.shares
            return
        assert request.side is instruction.closing.side
        opening = self.told[f'pi-{name}-o']
        if kind == 'c':
            auction_name = instruction.closing.auction.value
            _, start, cutoff = CLOCKS[auction_name]
            leg = instruction.closing
            assert moment(leg, start) <= now < moment(leg, cutoff)
            assert request.timing.value == auction_name
            assert opening.count == request.shares, 'the count was not proven'
            assert self.really_filled(f'pi-{name}-o') == request.shares
            assert not self.really_works(f'pi-{name}-o')
            assert name not in self.spoiled, 'it was for a person already'
            assert name not in self.by_person, 'a person had closed shares of it'
            assert self.seen_positions.get(contract, 0) == change(
                instruction.opening.side, request.shares
            )
            return
        closed = sum(
            told.most
            for other, told in self.told.items()
            if self.owner(other) == name and not other.endswith('-o')
        )
        assert request.shares <= opening.most - closed
        self.by_person.add(name)

    # What must not go unseen

    def _told_net(self, name: str) -> int:
        """Return the shares the records say an instruction holds, with their sign."""
        legs = self.instructions[name]
        return sum(
            change(
                legs.opening.side if ref.endswith('-o') else legs.closing.side,
                told.most if told.count is None else told.count,
            )
            for ref, told in self.told.items()
            if self.owner(ref) == name
        )

    def is_in_order(self, name: str, now: datetime) -> bool:
        """Tell whether the last look showed an instruction to be in order.

        Only four things are: an opening order that waits for its auction, a
        proven position before its closing time, a closing order that IB lists
        as it was sent, and nothing at all.
        """
        instruction = self.instructions[name]
        opening, closing = f'pi-{name}-o', f'pi-{name}-c'
        if opening not in self.told:
            return True
        contract = self.contract(instruction)
        known = sum(
            self._told_net(other)
            for other, its in self.instructions.items()
            if its.symbol == instruction.symbol
        )
        is_done, excused = self.is_done(name), contract in self.excused
        agrees = self.seen_positions.get(contract, 0) == known
        if is_done and not excused and (contract in self.loose or not agrees):
            return False
        if not is_done and not agrees:
            return False
        if name in self.spoiled or name in self.by_person:
            return False
        count = self.told[opening].count
        if count is None:
            waits = opening in self.held and now < instruction.opening.send_by
            return (
                not self.halted
                and opening not in self.cancelling
                and len(self.shown.get(opening, [])) == 1
                and (
                    waits
                    or (
                        opening not in self.held
                        and now < auction(instruction.opening) + timedelta(minutes=5)
                    )
                )
            )
        if closing not in self.told:
            start = CLOCKS[instruction.closing.auction.value][1]
            return count == 0 or now < moment(instruction.closing, start)
        if self.told[closing].count is None:
            rows = self.shown.get(closing, [])
            return (
                len(rows) == 1
                and rows[0].why_held == ''
                and now < auction(instruction.closing) + timedelta(minutes=10)
            )
        return self.told[closing].count == count
