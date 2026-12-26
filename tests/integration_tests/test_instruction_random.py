"""Random weeks of paper instructions: never the other side, never unattended.

Orders fill whole, in part or not at all, answers and orders get lost, the
Gateway goes away, processes end around a send, clocks jump and a person stops
and resumes. Orders that can trade vanish from IB's lists and come back. The
simulated IB keeps the truth apart from what it tells the program, and after
every pass the truth is checked: whatever can still trade there must not be able
to turn a position around.
"""

import contextlib
import random
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from quant_trading.instruction_broker.port import OrderEvent, Problem
from quant_trading.instructions.files import EASTERN, read_instruction
from quant_trading.instructions.store import Switch
from quant_trading.run.schedule import exchange_sessions
from tests.simulation.instruction_broker import SimulatedReply
from tests.simulation.instruction_desk import (
    STOCKS,
    Crash,
    Desk,
    at,
    give,
    order_pair,
)
from tests.simulation.instructions import symbol

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.instruction_broker.port import WorkingOrder
    from quant_trading.instructions.files import Instruction
    from quant_trading.run.schedule import Session

SESSIONS = exchange_sessions(
    at('2026-03-03 12:00').date(), at('2026-03-12 12:00').date()
)
FIRST_DAYS = 5
"""Instructions open on these; the days after them let everything end."""


class Week:
    """One random story."""

    def __init__(self, folder: Path, seed: int) -> None:
        """Start with an empty account."""
        self.pick = random.Random(seed)  # noqa: S311 - a test's story, not a secret
        self.desk = Desk(folder)
        self.desk.begin()
        self.signs: dict[int, int] = {}
        """The side each stock was last opened on."""
        self.sent = 0
        self.lag: list[tuple[int, int]] = []
        """Changes of positions that IB shows a little after the fill."""
        self.desk.on_pause = self.catch_up

    def catch_up(self) -> None:
        """Let the positions show every fill."""
        holdings = self.desk.market.holdings
        for contract, change in self.lag:
            holdings[contract] = holdings.get(contract, 0) + change
        self.lag.clear()

    def fill(self, ref: str, shares: int | None = None) -> None:
        """Fill an order; its execution may stay unseen, its position show later."""
        market = self.desk.market
        order = market.row(ref).order
        done = order.filled_quantity or 0
        moved = self.chance(0.9)
        market.fill(ref, self.desk.now, shares, told=self.chance(0.95), moved=moved)
        if not moved:
            count = order.quantity - done if shares is None else shares
            sign = 1 if order.side == 'buy' else -1
            self.lag.append((order.contract_id, sign * count))

    def chance(self, share: float) -> bool:
        """Tell whether something happens this time."""
        return self.pick.random() < share

    def give(self, number: int, days: list[Session]) -> None:
        """Put an instruction into the folder, for this or a later day."""
        first = self.pick.randrange(len(days))
        last = first + self.pick.randrange(3)
        opening, ending = self.pick.choice(['open', 'close']), 'close'
        if last > first:
            ending = self.pick.choice(['open', 'close'])
        elif opening == 'close':
            last += 1
        every = SESSIONS[SESSIONS.index(days[0]) :]
        give(
            self.desk,
            f'n{number}',
            symbol=symbol(self.pick.randrange(6)),
            shares=self.pick.choice([1, 5, 10]),
            **order_pair(
                self.pick.choice(['buy', 'sell']),
                opening,
                ending,
                every[first].day.isoformat(),
                every[min(last, len(every) - 1)].day.isoformat(),
            ),
        )

    def answer(self) -> None:
        """Choose what happens to the next orders."""
        market = self.desk.market
        market.responses = {}
        for name in range(40):
            for ref in (f'pi-n{name}-o', *(f'pi-n{name}-c{n}' for n in range(1, 60))):
                if self.chance(0.15):
                    rejected = OrderEvent(
                        datetime.now(UTC), 41, 1, error=Problem(201, 'x')
                    )
                    held = OrderEvent(
                        datetime.now(UTC), 41, 1, 'PreSubmitted', 'locate'
                    )
                    market.responses[ref] = self.pick.choice(
                        [
                            SimulatedReply((rejected,)),
                            SimulatedReply((held,)),
                            SimulatedReply(),
                            SimulatedReply(transport_error='OSError', arrived=True),
                        ]
                    )
        market.crash = self.pick.choice(['', '', '', '', '', '', 'before', 'after'])

    def trade(self, session: Session) -> None:
        """Fill what can trade, shown or not, as the time of day allows."""
        market, now = self.desk.market, self.desk.now
        self.catch_up()
        for row in list(market.working):
            order = row.order
            auction = {'OPG': session.opens, 'MOC': session.closes}.get(
                order.time_in_force if order.order_type == 'MKT' else 'MOC'
            )
            if auction is None:
                if not session.opens <= now < session.closes:
                    continue
            elif now < auction:
                continue
            ref = order.order_ref
            if row.why_held:
                self.end(ref)
            elif self.chance(0.8):
                self.fill(ref)
            elif self.chance(0.6) and order.quantity > 1 and not order.filled_quantity:
                self.fill(ref, 1)
                if self.chance(0.5):
                    self.end(ref)
            elif self.chance(0.5):
                self.end(ref)

    def end(self, ref: str) -> None:
        """End an order. IB may not say how many shares it filled."""
        market = self.desk.market
        if self.chance(0.3):
            row = market.row(ref)
            market.working.remove(row)
            blank = replace(row.order, filled_quantity=None)
            market.working.append(replace(row, order=blank))
        market.end(ref)

    def hide(self) -> None:
        """Leave orders that can still trade out of IB's lists, or show them again."""
        market = self.desk.market
        for ref in market.refs:
            if ref in market.hidden:
                if self.chance(0.4):
                    market.hidden.discard(ref)
            elif self.chance(0.06):
                market.hidden.add(ref)

    def step(self) -> None:
        """Make a pass, which may end in the middle, and check the account."""
        market = self.desk.market
        market.port = 'refused the connection' if self.chance(0.08) else ''
        whole = False
        with contextlib.suppress(Crash):
            self.desk.run()
            whole = True
        market.crash = ''
        self.check(attended=whole)

    def true_position(self, contract: int) -> int:
        """Return the shares really held, positive on the side they were opened."""
        held = self.desk.market.holdings.get(contract, 0)
        held += sum(shares for number, shares in self.lag if number == contract)
        return held * self.signs.get(contract, 1)

    def check(self, *, attended: bool = True) -> None:
        """Compare what can happen at the simulated IB with what may."""
        market = self.desk.market
        for request in market.sent[self.sent :]:
            if request.order_ref.endswith('-o'):
                contract = request.stock.contract_id
                assert not market.holdings.get(contract), 'opened on top of a position'
                self.signs[contract] = 1 if request.side == 'buy' else -1
        self.sent = len(market.sent)
        refs = [request.order_ref for request in market.sent]
        assert len(refs) == len(set(refs)), 'an order was sent twice'
        for contract in self.signs:
            held = self.true_position(contract)
            closing = [
                row
                for row in market.working
                if row.order.contract_id == contract and '-c' in row.order.order_ref
            ]
            can_trade = sum(
                row.order.quantity - market.truth.get(row.order.order_ref, 0)
                for row in closing
            )
            assert held >= can_trade, 'orders at IB can turn the position around'
            if attended and (held or closing):
                shown = [r for r in closing if r.order.order_ref not in market.hidden]
                self.check_attended(contract, held, shown)

    def check_attended(
        self, contract: int, held: int, shown: list[WorkingOrder]
    ) -> None:
        """Require that a position waits for its time, is being closed, or is an alarm.

        Only an alarm that names one of the stock's own instructions counts.
        """
        protected = sum(
            row.order.quantity - (row.order.filled_quantity or 0)
            for row in shown
            if not row.why_held and row.order.status == 'Submitted'
        )
        if held and protected == held:
            return
        name = next(stock.symbol for stock in STOCKS if stock.contract_id == contract)
        own = [
            item
            for item in map(
                read_instruction,
                (p.read_bytes() for p in (self.desk.folder / 'inbox').iterdir()),
            )
            if item.symbol == name
        ]
        beat = self.desk.beat
        named = set(re.findall(r'\bn\d+\b', ' '.join(beat['alarm'])))
        if named & {item.instruction_id for item in own}:
            return
        waiting = [
            item
            for item in own
            if item.instruction_id in beat['unfinished']
            and self.desk.now < self.closing_begins(item)
        ]
        assert waiting, f'{name}: {held} shares are unattended'

    @staticmethod
    def closing_begins(item: Instruction) -> datetime:
        """Return when a closing order should be out, counted here on its own."""
        opens = next(s.opens for s in SESSIONS if s.day == item.closing.session)
        early = item.closing.auction == 'open'
        return opens + timedelta(minutes=-25 if early else 11)

    def answer_questions(self) -> None:
        """Look every open question up at IB, as a person would, and record it."""
        market = self.desk.market
        with self.desk.ledger() as ledger:
            orders = [
                order
                for item in ledger.unfinished()
                for order in ledger.orders(item.instruction_id)
            ]
        for order in orders:
            ref = order.order.order_ref
            if not order.final and ref not in market.refs:
                filled = market.truth.get(ref, 0)
                assert self.desk.tell('settle', ref, filled=filled)[0] == 0

    def times(self, session: Session) -> list[datetime]:
        """Return the moments of a day's passes: often around the auctions."""
        opens, closes = session.opens, session.closes
        minute = timedelta(minutes=1)
        early = [opens - minute * n for n in (31, 27, 20, 9, 5, 3)]
        middle = [opens + minute * n for n in (0, 1, 2, 5, 6, 11, 12, 13, 16, 40, 200)]
        late = [closes - minute * n for n in (40, 29, 21, 19, 18, 17, 10, 3, 2, 1)]
        after = [closes + minute * n for n in (0, 1, 2, 12, 60, 300)]
        return [
            moment for moment in (*early, *middle, *late, *after) if self.chance(0.75)
        ]

    def tell(self) -> None:
        """Live through the days, and let the last ones pass without mishaps."""
        number = 0
        for index, session in enumerate(SESSIONS):
            quiet = index >= FIRST_DAYS
            days = SESSIONS[index:FIRST_DAYS]
            for _ in range(0 if quiet else self.pick.randrange(4)):
                self.give(number, days)
                number += 1
            for moment in self.times(session):
                self.desk.now = moment.astimezone(EASTERN)
                self.trade(session)
                self.desk.lend(self.desk.now)
                if quiet:
                    self.desk.market.responses = {}
                    self.desk.market.port = ''
                    self.desk.market.hidden.clear()
                    self.answer_questions()
                    self.desk.run()
                    self.check()
                    continue
                self.hide()
                self.answer()
                if self.chance(0.02):
                    self.desk.now -= timedelta(minutes=self.pick.choice([1, 45]))
                if self.chance(0.02):
                    with contextlib.suppress(Crash):
                        self.desk.switch(
                            self.pick.choice([Switch.HALT, Switch.FLATTEN]),
                            self.desk.now.isoformat(' ')[:16],
                        )
                        self.check()
                elif self.desk.beat.get('switch', 'off') != 'off' and self.chance(0.3):
                    with self.desk.ledger() as ledger:
                        ledger.set_switch(Switch.OFF, 'a test', self.desk.now)
                self.step()
            self.end_day(session)

    def end_day(self, session: Session) -> None:
        """Let every order end with its day; one pass may still see that."""
        self.catch_up()
        for ref in self.desk.market.refs:
            self.end(ref)
        if self.chance(0.7):
            self.desk.now = session.closes + timedelta(hours=6)
            self.desk.run()
            self.check()
        self.desk.market.hidden.clear()
        self.desk.market.next_day()


@pytest.mark.parametrize('seed', range(12))
def test_no_position_turns_around_or_is_left_unattended(tmp_path: Path, seed: int):
    """In the end every position is closed."""
    week = Week(tmp_path, seed)

    week.tell()

    assert week.sent
    assert not any(week.desk.market.holdings.values())
    assert week.desk.beat['unfinished'] == []
