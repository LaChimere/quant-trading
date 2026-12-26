"""Two properties of random weeks of paper instructions (design section 4.11).

One: an instruction gets at most one opening and one closing order, the closing
one is for no more than the proven fills, and at the moment any order leaves
every condition of the design holds. Two: whenever a position or an open order
is not verified to be in order the heartbeat has an alarm and the status is not
zero, also at night and after a restart, and no alarm goes away by itself.

Records come late, twice, without fields, vanish and return, other clients use
our references, sessions break, clocks go back, processes end at any step, and a
person stops, resumes, acknowledges, closes and ends things.
"""

import random
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.instruction_broker.port import OrderEvent, Problem
from quant_trading.instructions.files import read_instruction
from quant_trading.run.schedule import exchange_sessions
from tests.simulation.instruction_broker import SimulatedReply, whole
from tests.simulation.instruction_desk import (
    STOCKS,
    Crash,
    Desk,
    at,
    give,
    order_pair,
)
from tests.simulation.instruction_world import World, auction

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from quant_trading.run.schedule import Session

SESSIONS = exchange_sessions(
    at('2026-03-03 12:00').date(), at('2026-03-11 12:00').date()
)
FIRST_DAYS = 4
"""Instructions open on these; the days after them let everything end."""
TIMES = [
    '08:30',
    '09:00',
    '09:05',
    '09:06',
    '09:19',
    '09:20',
    '09:21',
    '09:25',
    '09:27',
    '09:31',
    '09:36',
    '09:41',
    '09:42',
    '09:46',
    '10:00',
    '12:00',
    '15:31',
    '15:39',
    '15:41',
    '15:55',
    '16:01',
    '16:06',
    '16:11',
    '18:00',
    '22:29',
    '23:30',
]
BY_LOOK = {
    'opening-unclear',
    'cancel-unconfirmed',
    'position',
    'close-waits',
    'close-unverified',
    'records',
}
"""The alarms that only a look at all of IB's records can end."""


class Week:
    """One random story."""

    def __init__(self, folder: Path, seed: int) -> None:
        """Start with an empty account."""
        self.pick = random.Random(seed)  # noqa: S311 - a test's story, not a secret
        self.desk = Desk(folder)
        self.world = World(self.pick)
        self.desk.market = self.world
        self.world.clock = lambda: self.desk.now
        self.desk.begin()
        self.names = 0
        self.alarms: dict[str, dict[str, Any]] = {}
        """What the last heartbeat called wrong, by key."""
        self.done: dict[str, datetime] = {}
        """When the records first said that an instruction holds nothing."""
        self.orders = 0
        self.passes = 0

    def chance(self, share: float) -> bool:
        """Decide something."""
        return self.pick.random() < share

    # What happens at IB

    def add_instructions(self, session: Session) -> None:
        """Put one or two files into the folder."""
        for _ in range(self.pick.choice([1, 1, 2])):
            self.names += 1
            name = f'i{self.names}'
            days = [s.day.isoformat() for s in SESSIONS if s.day >= session.day]
            opening = self.pick.choice(['open', 'close'])
            same_day = opening == 'open' and self.chance(0.4)
            last = days[0] if same_day else self.pick.choice(days[1:3])
            pair = order_pair(
                self.pick.choice(['buy', 'sell']),
                opening,
                'close' if same_day else self.pick.choice(['open', 'close']),
                days[0],
                last,
            )
            path = give(
                self.desk,
                name,
                symbol=self.pick.choice(STOCKS[:4]).symbol,
                shares=self.pick.randint(1, 10),
                reference_day='2026-03-02',
                **pair,
            )
            self.world.instructions[name] = read_instruction(path.read_bytes())

    def script_answers(self) -> None:
        """Choose how IB answers the next orders and cancels."""
        world, now = self.world, self.desk.now

        def event(status: str = '', why: str | None = '', code: int = 0) -> OrderEvent:
            error = Problem(code, 'x') if code else None
            return OrderEvent(now, 0, 0, status, why, error=error)

        ended = replace(event('Cancelled'), filled=Decimal(0))
        for name in world.instructions:
            for ref in (f'pi-{name}-o', f'pi-{name}-c'):
                answers = [
                    SimulatedReply((), arrived=True),
                    SimulatedReply((), 'ConnectionError', arrived=True),
                    SimulatedReply(()),
                    SimulatedReply((event('PreSubmitted', 'locate', 404),)),
                    SimulatedReply((event(code=201),)),
                    SimulatedReply((ended,)),
                ]
                world.responses.pop(ref, None)
                if world.chance(0.5):
                    world.responses[ref] = self.pick.choice(answers)
                world.cancel_responses.pop(ref, None)
                if world.chance(0.8):
                    world.cancel_responses[ref] = SimulatedReply(
                        self.pick.choice([(), (event(code=10148),)])
                    )

    def hold_auction(self, clock: str) -> None:
        """Let the orders for an auction fill, in part, late or not at all."""
        world = self.world
        for row in list(world.working):
            order = whole(row)
            kind = {'09:31': 'OPG', '16:01': 'MOC'}[clock]
            if kind not in {order.order_type, order.time_in_force}:
                continue
            if row.why_held or self.chance(0.15):
                if self.chance(0.5):
                    world.end(row.order_ref)
                continue
            part = self.chance(0.2) and order.quantity > 1
            shares = self.pick.randint(1, order.quantity - 1) if part else None
            before = world.holdings.get(order.contract_id, 0)
            world.fill(row.order_ref, self.desk.now, shares)
            if world.chance(0.4):
                world.lagging[order.contract_id] = before
            if part:
                world.end(row.order_ref)

    def stir(self) -> None:
        """Change something at IB that has nothing to do with an auction."""
        world = self.world
        if self.chance(0.6):
            world.lagging.clear()
        if self.chance(0.5):
            world.hidden.clear()
        for row in list(world.working):
            ref = row.order_ref
            if world.chance(0.1):
                world.hidden.add(ref)
            if world.chance(0.05):
                world.hold(ref, self.pick.choice(['locate', '']))
            elif world.chance(0.04):
                world.end(ref)
            elif world.chance(0.06) and ref in world.told:
                number = 8000 + self.pick.randrange(1000)
                status = self.pick.choice(['Submitted', 'Cancelled'])
                world.strange.append(
                    replace(whole(row), client_id=99, perm_id=number, status=status)
                )
        self.stir_others()

    def stir_others(self) -> None:
        """Let somebody else trade, and the Gateway or the process fail."""
        world = self.world
        if world.chance(0.04):
            world.foreign(self.pick.choice(STOCKS[:4]).contract_id)
        elif self.chance(0.3):
            world.working = [r for r in world.working if r.order_ref != 'by hand']
        if world.chance(0.03):
            contract = self.pick.choice(STOCKS[:4]).contract_id
            world.holdings[contract] = world.holdings.get(contract, 0) + 1
        world.port = 'refused the connection' if world.chance(0.1) else ''
        world.crash = self.pick.choice(['before', 'after']) if world.chance(0.1) else ''

    # What the program and a person do

    def look(self) -> None:
        """Make a pass and compare its heartbeat with what it was told."""
        world, desk = self.world, self.desk
        self.script_answers()
        world.account_matches = True
        behind = desk.now < world.latest
        self.passes += 1
        try:
            desk.run()
        except Crash:
            world.latest = max(world.latest, desk.now)
            self.after_crash()
            return
        finally:
            world.crash = ''
        world.latest = max(world.latest, desk.now)
        self.check(behind=behind)

    def after_crash(self) -> None:
        """Start again right away, as the timer does a minute later."""
        self.desk.now += timedelta(minutes=1)
        self.look()

    def check(self, *, behind: bool) -> None:
        """Compare the heartbeat with what is in order, and with the one before."""
        world, desk = self.world, self.desk
        beat = desk.beat
        found = {issue['key']: issue for issue in beat['issues']}
        assert beat['status'] == bool(found)
        if world.blocked:
            assert 'session' in desk.wrong
        if not behind:
            for name in world.instructions:
                if world.is_done(name):
                    since = self.done.setdefault(name, desk.now)
                    if desk.now > since + timedelta(days=4):
                        # It is watched for five days after the program saw it.
                        continue
                # An alarm may be about the stock and not about the instruction.
                if not world.is_in_order(name, desk.now):
                    assert found, f'{name} at {desk.now}'
        self.keep(beat, found)

    def keep(self, beat: dict[str, Any], found: dict[str, dict[str, Any]]) -> None:
        """See that no alarm has gone away by itself, and remember those there are."""
        for key, issue in self.alarms.items():
            if key in found:
                continue
            assert not issue['for_person'], f'{key} went away by itself'
            assert beat['checked'] or issue['kind'] not in BY_LOOK, key
            assert beat['gateway'] == 'connected' or issue['kind'] != 'gateway', key
        self.alarms = found

    def ask(self, *options: str) -> int:
        """Let a person give a command, and take over what it may change."""
        self.world.account_matches = True
        status = self.desk.ask(*options, '--reason', 'a test')[0]
        self.world.latest = max(self.world.latest, self.desk.now)
        return status

    def heard(self) -> None:
        """Read the heartbeat a command has written, which is one of a pass."""
        beat = self.desk.beat
        self.keep(beat, {issue['key']: issue for issue in beat['issues']})

    def person(self) -> None:
        """Do what a person might, on time or not."""
        world = self.world
        world.crash = ''
        if self.chance(0.3 if world.blocked else 0.05):
            assert self.ask('--acknowledge') == 0
            world.blocked = False
            world.excused = {stock.contract_id for stock in STOCKS}
            self.forget('system/')
        if world.halted and self.chance(0.4):
            world.halted = False
            self.ask('--resume')
            self.heard()
        elif self.chance(0.02):
            world.halted = True
            self.ask('--halt')
            self.heard()
        unfinished: list[str] = self.desk.beat.get('unfinished', [])
        if unfinished and self.chance(0.08):
            name = self.pick.choice(unfinished)
            if self.ask('--finish', name) == 0:
                self.ended(name)
            self.heard()
        if unfinished and self.chance(0.05):
            name = self.pick.choice(unfinished)
            self.ask('--close', name, '--shares', str(self.pick.randint(1, 10)))
            self.heard()

    def ended(self, name: str) -> None:
        """Take a person's word for the end of an instruction, as the program does."""
        self.forget(f'instruction/{name}/')
        self.world.spoiled.discard(name)
        self.world.by_person.discard(name)
        for ref in [r for r in self.world.told if self.world.owner(r) == name]:
            del self.world.told[ref]
        self.world.strange = [
            row for row in self.world.strange if self.world.owner(row.order_ref) != name
        ]

    def forget(self, prefix: str) -> None:
        """Expect no more that these alarms stay."""
        self.alarms = {k: v for k, v in self.alarms.items() if not k.startswith(prefix)}

    def live(self) -> None:
        """Go through the sessions, minute by chosen minute."""
        world, desk = self.world, self.desk
        for number, session in enumerate(SESSIONS):
            day = session.day.isoformat()
            quiet = number >= FIRST_DAYS
            world.noise = 0.0 if quiet else self.pick.choice([0.0, 0.2, 0.5, 1.0])
            desk.lend(f'{day} 08:50')
            if not quiet:
                self.add_instructions(session)
            for clock in TIMES:
                desk.now = max(
                    at(f'{day} {clock}') + timedelta(seconds=self.pick.randrange(50)),
                    world.latest,
                )
                if clock == '09:19':
                    desk.lend(desk.now)
                if clock in {'09:31', '16:01'}:
                    self.hold_auction(clock)
                self.stir()
                if world.chance(0.04):
                    desk.now -= timedelta(minutes=self.pick.randint(1, 30))
                self.look()
                if number + 1 < len(SESSIONS):
                    self.person()
            world.next_day()
            world.lagging.clear()
            world.strange.clear()
        self.orders = len(world.sent)
        self.check_end()

    def check_end(self) -> None:
        """Whatever is really open at the end has an alarm that waits for a person."""
        world = self.world
        for name, instruction in world.instructions.items():
            assert auction(instruction.closing) < self.desk.now
            if f'pi-{name}-o' not in world.told:
                # Nothing was sent, or a person has said that it is over.
                continue
            refs = [row.order_ref for row in world.working]
            is_open = world.net(name) or any(world.owner(r) == name for r in refs)
            if is_open:
                assert self.alarms, name


@pytest.mark.parametrize('seed', range(12))
def test_a_random_week_keeps_both_properties(tmp_path: Path, seed: int):
    """The checks are in `World`, at every order, and in `Week`, after every pass."""
    Week(tmp_path, seed).live()
