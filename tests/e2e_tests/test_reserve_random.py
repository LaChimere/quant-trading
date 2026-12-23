"""Random weeks of the rule with a reserve, held to its invariants (design section 4.2).

Each story starts from random holdings, cash and limits and runs through two
to three weeks of sessions, over Thanksgiving, Christmas and New Year among
others. On any day orders fill in full, in part or not at all, a submit is
denied or loses its answer, someone else's order appears, fills or expires,
the owner records what happened, prices move, the sources contradict each
other or do not answer, and the configuration changes. After every tick:

1. the rule's holdings and its buys are worth no more than the cap;
2. nothing is sent beside an order or a position the program cannot explain;
3. no two batches of one rotation were decided with different configurations;
4. the buys cost no more than the cash, with the buffer;
5. a batch never sells and buys, and never sells what is not held;
6. a rotation whose buys failed on three sessions has told the owner.

The stories are data and replay exactly. One that fails is cut down to the
fewest events that still fail, and those are printed. `RESERVE_STORIES` in
the environment asks for more of them than the suite runs, and
`RESERVE_FIRST_SEED` for others.
"""

import contextlib
import dataclasses
import functools
import io
import json
import os
import random
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quant_trading.data.snapshots import Bar, Series
from quant_trading.ledger.reconcile import ledger_positions
from quant_trading.orders.planning import Side
from quant_trading.run import config
from quant_trading.run.schedule import (
    Session,
    exchange_sessions,
    weekly_evaluation_day,
)
from tests.e2e_tests import command
from tests.e2e_tests.scenario import ACCOUNT, SPY, WINDOW, Ran
from tests.e2e_tests.sim import YAHOO, run_auction, sent_orders
from tests.e2e_tests.test_reserve import SGOV, Rotation
from tests.simulation.broker import HoursText
lazy from quant_trading.ledger.store import Ledger

STORIES = int(os.environ.get('RESERVE_STORIES', '240'))
FIRST_SEED = int(os.environ.get('RESERVE_FIRST_SEED', '0'))
SHARDS = 12
ENOUGH = 20
"""Stories per shard in which every kind of batch is sure to occur."""
STARTS = (
    date(2026, 11, 13),
    date(2026, 11, 20),
    date(2026, 12, 4),
    date(2026, 12, 18),
    date(2026, 12, 24),
)
"""Weekly evaluation days: a plain week, Thanksgiving, Christmas, New Year."""
HISTORY = 30
"""Sessions of prices before the first one."""
CENT = Decimal('0.01')
CHANGES: tuple[tuple[str, str], ...] = (
    ('hold_weight = "0.90"', 'hold_weight = "0.50"'),
    ('hold_reserve_weight = "0.09"', 'hold_reserve_weight = "0.05"'),
    ('out_reserve_weight = "0.99"', 'out_reserve_weight = "0.70"'),
    ('band = "0.05"', 'band = "0.02"'),
    (f'window = {WINDOW}', f'window = {WINDOW + 3}'),
    ('minimum_trade_value = "100"', 'minimum_trade_value = "900"'),
)


@dataclass(frozen=True, slots=True)
class Event:
    """One thing that happens on one session; the day's ticks run in any case."""

    session: int
    kind: str
    value: Any = None


@dataclass(frozen=True, slots=True)
class Story:
    """Everything that is random about one story."""

    start: date
    sessions: int
    spy: int
    sgov: int
    cash: int
    cap: int
    minimum: int
    moves: tuple[int, ...]
    """SPY's daily moves in tenths of a percent, the history's included."""
    events: tuple[Event, ...]


def written(seed: int) -> Story:
    """Make up one story from its seed."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible test, not cryptography
    sessions = rng.randint(8, 13)
    cap = rng.choice((5_000, 20_000, 20_000, 50_000))
    spy, sgov = rng.choice(((0, 0), (0, 9), (0, 10), (9, 1), (10, 0), (5, 5)))
    worth = int(cap * rng.choice((0.3, 0.9, 1, 1, 1.2)))
    events: list[Event] = []
    for number in range(sessions):
        for kind, chance in (
            ('fill', 0.35),
            ('submit', 0.12),
            ('foreign', 0.05),
            ('foreign ends', 0.5),
            ('adjust', 0.6),
            ('prices', 0.45),
            ('dividend', 0.1),
            ('config', 0.05),
            ('cap', 0.08),
            ('sleep', 0.06),
            ('gap', 0.5),
        ):
            if rng.random() < chance:
                events.append(Event(number, kind, _value(rng, kind)))
    if rng.random() < 0.2:
        # A spell in which nothing fills: without it three failures are rare.
        spell = range(rng.randint(2, 5), sessions)[:5]
        events = [
            item for item in events if item.kind != 'fill' or item.session not in spell
        ]
        events += [Event(number, 'fill', 0) for number in spell]
    return Story(
        start=rng.choice(STARTS),
        sessions=sessions,
        spy=worth * spy // (10 * 430),
        sgov=worth * sgov // (10 * 100),
        cash=rng.choice((worth // 20, worth // 20, worth, 10 * cap)),
        cap=cap,
        minimum=rng.choice((100, 100, cap // 20, cap // 10)),
        moves=tuple(rng.randint(-30, 31) for _ in range(HISTORY + sessions)),
        events=tuple(events),
    )


def _value(rng: random.Random, kind: str) -> Any:
    """Return what one kind of event needs to know."""
    match kind:
        case 'fill' | 'foreign ends':
            return rng.choice((0, 0, 0.3, 0.7, 0.95, 0.95))
        case 'submit':
            return rng.choice(('deny', 'deny', 'deny', 'no_answer_listed'))
        case 'foreign':
            return (
                rng.choice((SPY, SGOV)),
                rng.choice((Side.BUY, Side.SELL)).value,
                rng.randint(1, 40),
            )
        case 'prices':
            return (
                rng.choice(('low', 'low', 'right')),
                rng.choice(('absent', 'absent', 'absent', 'gap', 'old', 'whole')),
                rng.randint(10, 45),
                rng.randint(1, 45),
                rng.random() < 0.5,
            )
        case 'config':
            return rng.randrange(len(CHANGES))
        case 'cap':
            return rng.choice((3_000, 10_000, 30_000))
        case 'gap':
            return (rng.randint(-20, 5), rng.randint(-2, 2))
        case _:
            return None


@dataclass(slots=True)
class World:
    """A story while it runs, with what is true about it apart from the program."""

    story: Story
    rotation: Rotation
    days: list[Session]
    """The history's sessions, then the story's."""
    spy: list[Decimal]
    sgov: list[Decimal]
    ex_days: set[date]
    counts: Counter[str] = field(default_factory=Counter[str])
    decisions: dict[date, str] = field(default_factory=dict[date, str])
    """The configuration, without cap and version, that each weekly check was sent with."""
    foreign: int = 0

    def session(self, number: int) -> Session:
        """Return one of the story's sessions."""
        return self.days[HISTORY + number]

    def true_prices(self, number: int) -> dict[int, Decimal]:
        """Return what the instruments closed at, whatever the sources say."""
        at = HISTORY + number
        return {SPY: self.spy[at], SGOV: self.sgov[at]}

    def on(self, number: int, kind: str) -> Any:
        """Return the day's event of a kind, or None."""
        for event in self.story.events:
            if (event.session, event.kind) == (number, kind):
                return event.value if event.value is not None else True
        return None


def opened(story: Story, folder: Path) -> World:
    """Lay out the account, the prices and the calendar of a story."""
    first = exchange_sessions(story.start - timedelta(days=70), story.start)
    ahead = exchange_sessions(story.start, story.start + timedelta(days=40))
    days = [*first[-HISTORY - 1 :], *ahead[1:]]
    spy: list[Decimal] = []
    price = Decimal(430)
    for move in story.moves:
        price = (price * (1000 + move) / 1000).quantize(CENT)
        spy.append(price)
    ex_days = {
        days[HISTORY + event.session].day
        for event in story.events
        if event.kind == 'dividend'
    }
    # The fund earns a cent or two a day and pays it out; it never passes 100.40.
    sgov: list[Decimal] = []
    worth = Decimal('100.40')
    for session in days[: len(spy)]:
        worth = min(worth + CENT, Decimal('100.40'))
        if session.day in ex_days:
            worth = Decimal('100.05')
        sgov.append(worth)

    rotation = Rotation(folder)
    scene = rotation.scene
    # The command runs in this process: a story has two dozen ticks.
    scene.run = functools.partial(_in_process, rotation)
    for old, new in (
        ('cap = "20000"', f'cap = "{story.cap}"'),
        ('minimum_trade_value = "100"', f'minimum_trade_value = "{story.minimum}"'),
        ('per_order_cap = "25000"', 'per_order_cap = "900000"'),
        ('precautionary_limit = "30000"', 'precautionary_limit = "900000"'),
        ('manual_buy_cap = "2000"', 'manual_buy_cap = "800000"'),
    ):
        rotation.configure(old, new)
    state = scene.ib
    hours = _hours([*days, *ahead])
    state.hours = dict.fromkeys(state.hours, hours)
    scene.change_ib(state)
    world = World(story, rotation, days, spy, sgov, ex_days)
    scene.set_clock(world.session(0).opens)
    assert scene.run('settle').status == 0
    for contract_id, shares in ((SPY, story.spy), (SGOV, story.sgov)):
        if shares:
            scene.hold(contract_id, shares, world.session(0).opens)
    state = scene.ib
    state.summary = dataclasses.replace(state.summary, total_cash=Decimal(story.cash))
    scene.change_ib(state)
    return world


def _in_process(rotation: Rotation, *arguments: str, answers: str = '') -> Ran:
    """Run the command in this process, with the scene's own folder and answers.

    Asking git whether the scene's folder could be committed takes longer than
    all the rest, and other tests cover it.
    """
    scene, shown = rotation.scene, io.StringIO()
    with (
        contextlib.redirect_stdout(shown),
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr('sys.stdin', io.StringIO(answers))
        patch.setattr(config, 'unignored_inside_a_working_copy', _private)
        status = command.run(
            [str(scene.sim), *arguments, '--config', str(scene.config)]
        )
    return Ran(status, shown.getvalue())


def _private(_path: Path) -> bool:
    return False


def _hours(sessions: list[Session]) -> HoursText:
    """Write the sessions as IB lists them."""
    text = ';'.join(
        f'{session.day:%Y%m%d}:0930-{session.day:%Y%m%d}:'
        f'{"1300" if session.closes.hour < 20 else "1600"}'
        for session in {session.day: session for session in sessions}.values()
    )
    return HoursText('US/Eastern', text, text)


def quote(world: World, number: int) -> None:
    """Give both sources their closes up to a session, wrong where the story says so."""
    at = HISTORY + number
    days = [session.day for session in world.days[: at + 1]]
    trades = {SPY: world.spy[: at + 1], SGOV: world.sgov[: at + 1]}
    wrong = world.on(number, 'prices')
    seen = {key: list(prices) for key, prices in trades.items()}
    if wrong and wrong[0] == 'low':
        for back in range(1, min(wrong[3], at) + 1):
            low = seen[SGOV][-back] * (1000 - wrong[2]) / 1000
            seen[SGOV][-back] = low.quantize(CENT)
    state = world.rotation.scene.ib
    for contract_id, prices in seen.items():
        state.bars[contract_id, Series.TRADES] = [
            Bar(day, close, close, close, close)
            for day, close in zip(days, prices, strict=True)
        ]
    adjusted = _adjusted(world, days)
    if wrong and wrong[4]:
        # As IB does it: the series ends at the last TRADES close, right or wrong.
        scale = seen[SGOV][-1] / trades[SGOV][-1]
        adjusted = [(close * scale).quantize(Decimal('0.000001')) for close in adjusted]
    state.bars[SPY, Series.ADJUSTED_LAST] = state.bars[SPY, Series.TRADES]
    state.bars[SGOV, Series.ADJUSTED_LAST] = [
        Bar(day, close, close, close, close)
        for day, close in zip(days, adjusted, strict=True)
    ]
    worth = state.summary.total_cash + sum(
        shares * trades[key][-1]
        for key, shares in state.positions.items()
        if key in trades
    )
    state.summary = dataclasses.replace(state.summary, net_liquidation=worth)
    world.rotation.scene.change_ib(state)

    answer: dict[str, Any] = {}
    for symbol, contract_id in (('SPY', SPY), ('SGOV', SGOV)):
        if contract_id == SGOV and wrong and wrong[1] == 'absent':
            continue
        closes = {
            str(day): str(close)
            for day, close in zip(days, trades[contract_id], strict=True)
        }
        if contract_id == SGOV and wrong and wrong[1] == 'gap':
            for day in days[-6:-1]:
                del closes[str(day)]
        if contract_id == SGOV and wrong and wrong[1] == 'old':
            del closes[str(days[-1])]
        paid = [str(day) for day in days if day in world.ex_days and day != days[-1]]
        answer[symbol] = {
            'closes': closes,
            'dividend_days': paid if contract_id == SGOV else [],
            'split_factors': {},
        }
    (world.rotation.scene.sim / YAHOO).write_text(json.dumps(answer))


def _adjusted(world: World, days: list[date]) -> list[Decimal]:
    """Return SGOV's true closes with every dividend taken out of what came before."""
    closes = world.sgov[: len(days)]
    factor, result = Decimal(1), list[Decimal]()
    for index in range(len(days) - 1, -1, -1):
        result.append((closes[index] * factor).quantize(Decimal('0.000001')))
        if days[index] in world.ex_days and index:
            factor *= closes[index] / closes[index - 1]
    return result[::-1]


def open_market(world: World, number: int) -> None:
    """Fill what the program sent, and whatever of the others' orders ends today."""
    scene = world.rotation.scene
    state = scene.ib
    share = world.on(number, 'fill')
    ends = world.on(number, 'foreign ends')
    gap = world.on(number, 'gap') or (0, 0)
    before = world.true_prices(number - 1) if number else world.true_prices(0)
    prices = {
        SPY: (before[SPY] * (1000 + gap[0]) / 1000).quantize(CENT),
        SGOV: before[SGOV] + gap[1] * CENT,
    }
    waiting = [
        order
        for order in state.open_orders
        if order.order_ref.startswith('other') and ends is None
    ]
    state.open_orders = [order for order in state.open_orders if order not in waiting]
    fills: dict[str, int] = {}
    for order in state.open_orders:
        part = ends if order.order_ref.startswith('other') else share
        part = 1 if part is None or part is True else part
        fills[order.order_ref] = int(order.quantity * part)
        if order.order_ref.startswith('other') and order.side is Side.SELL:
            held = state.positions.get(order.contract_id, 0)
            fills[order.order_ref] = min(fills[order.order_ref], held)
    scene.change_ib(state)
    run_auction(scene.sim, at=world.session(number).opens, price=prices, fills=fills)
    state = scene.ib
    state.open_orders = waiting
    scene.change_ib(state)


def unexplained(world: World) -> bool:
    """Tell whether IB shows an order or a position that is not the program's."""
    state = world.rotation.scene.ib
    if any(order.order_ref.startswith('other') for order in state.open_orders):
        return True
    ledger = world.rotation.scene.ledger()
    try:
        orders = ledger.account_orders(ACCOUNT)
        held = ledger_positions(
            [record for record in orders if record.state is not None],
            ledger.adjustments(ACCOUNT),
        )
    except ValueError:
        # An order is not final yet; the tick is held to the rest.
        return False
    finally:
        ledger.close()
    return held != {key: shares for key, shares in state.positions.items() if shares}


def tick(world: World, number: int, at: datetime) -> None:
    """Run one tick and hold what it sent to the invariants."""
    scene = world.rotation.scene
    scene.set_clock(at)
    foreign = unexplained(world)
    state = scene.ib
    held, cash = dict(state.positions), state.summary.total_cash
    before = len(sent_orders(scene.sim))
    ran = scene.run('scheduled')
    sent = sent_orders(scene.sim)[before:]
    for line in ran.output.splitlines():
        for word in ('needs the owner', 'configuration has changed', 'did not send'):
            world.counts[word] += word in line
    _check_notice(world, ran)
    _note_decision(world, number)
    if not sent:
        return
    text = f'{world.session(number).day}: {ran.output}{sent}'
    assert not foreign, f'2: sent beside outside activity; {text}'
    sides = {order['side'] for order in sent}
    assert len(sides) == 1, f'5: sold and bought in one batch; {text}'
    world.counts[f'batches that {sides.pop()}'] += 1
    for order in sent:
        if order['side'] == 'sell':
            assert order['quantity'] <= held.get(order['contract'], 0), f'5: {text}'
    _check_decision(world, number, text)
    prices = world.true_prices(number)
    cost = sum(
        order['quantity'] * prices[order['contract']]
        for order in sent
        if order['side'] == 'buy'
    )
    if cost:
        worth = sum(shares * prices[key] for key, shares in held.items())
        cap = _cap(world)
        assert worth + cost <= cap, (
            f'1: {worth} held and {cost} bought of {cap}; {text}'
        )
        dear = cost * Decimal('1.005')
        assert dear <= cash, f'4: {dear} to pay with {cash}; {text}'


def _cap(world: World) -> Decimal:
    """Return the cap the configuration holds now."""
    text = world.rotation.scene.config.read_text(encoding='utf-8')
    return Decimal(text.split('cap = "')[1].split('"')[0])


def _decision(world: World) -> str:
    """Return the configuration without its version and its cap."""
    text = world.rotation.scene.config.read_text(encoding='utf-8')
    return '\n'.join(
        line for line in text.splitlines() if not line.startswith(('version', 'cap ='))
    )


def _note_decision(world: World, number: int) -> None:
    """Remember what a weekly check was decided with, once it has a batch."""
    day = world.session(number).day
    if weekly_evaluation_day(day) != day or day in world.decisions:
        return
    ledger = world.rotation.scene.ledger()
    try:
        states = {str(batch.state) for batch in ledger.batches_on(ACCOUNT, day)}
    finally:
        ledger.close()
    if states & {'sent', 'closed', 'no_orders'}:
        world.decisions[day] = _decision(world)


def _check_decision(world: World, number: int, text: str) -> None:
    """Hold a follow-up batch to the configuration of its weekly check."""
    day = world.session(number).day
    week = weekly_evaluation_day(day)
    if week == day:
        return
    world.counts['follow-up batches'] += 1
    assert week in world.decisions, f'3: a follow-up without a weekly check; {text}'
    assert world.decisions[week] == _decision(world), (
        f'3: decided with another configuration; {text}'
    )


def _check_notice(world: World, ran: Ran) -> None:
    """Look for the word to the owner once a third failed buy is settled."""
    ledger = world.rotation.scene.ledger()
    try:
        if ledger.blocks(ACCOUNT) or 'stopped:' in ran.output:
            return
        failed = _failed_buys(ledger, world)
    finally:
        ledger.close()
    for batches in failed.values():
        if len(batches) >= 3:
            report = world.rotation.scene.report(batches[2])
            assert '## Needs the owner' in report, f'6: {batches} told nobody'
            world.counts['exhausted rotations'] += 1


def _failed_buys(ledger: Ledger, world: World) -> dict[date, list[str]]:
    """Return per week the closed batches whose buys did not fill in full."""
    failed: dict[date, list[str]] = {}
    for session in world.days[HISTORY:]:
        for batch in ledger.batches_on(ACCOUNT, session.day):
            if batch.state == 'closed' and any(
                order.order.side is Side.BUY
                and order.filled_quantity < order.order.quantity
                for order in ledger.orders(batch.batch_id)
            ):
                week = weekly_evaluation_day(session.day)
                failed.setdefault(week, []).append(batch.batch_id)
    return failed


def owner_explains(world: World, at: datetime) -> None:
    """Record with `adjust` what others traded, once it is over, as the owner would."""
    scene = world.rotation.scene
    ledger = scene.ledger()
    try:
        numbers = [item.difference_id for item in ledger.open_differences(ACCOUNT)]
        if not numbers or ledger.unfinished_orders(ACCOUNT):
            return
        held = ledger_positions(
            ledger.account_orders(ACCOUNT), ledger.adjustments(ACCOUNT)
        )
    finally:
        ledger.close()
    state = scene.ib
    changes = [
        f'{key}={state.positions.get(key, 0) - held.get(key, 0):+d}'
        for key in (SPY, SGOV)
        if state.positions.get(key, 0) != held.get(key, 0)
    ]
    scene.set_clock(at)
    ran = scene.run(
        'adjust',
        *('--kind', 'a trade by hand', '--evidence', 'invented'),
        *(part for change in changes for part in ('--change', change)),
        *(part for item in numbers for part in ('--closes', str(item))),
        answers='adjust\n',
    )
    world.counts['adjustments'] += ran.status == 0


def live_through(world: World) -> None:
    """Run a story from its first session to its last."""
    rotation = world.rotation
    for number in range(world.story.sessions):
        session = world.session(number)
        open_market(world, number)
        if number:
            tick(world, number, session.opens + timedelta(minutes=11))
        if world.on(number, 'adjust'):
            owner_explains(world, session.opens + timedelta(hours=1))
        placed = world.on(number, 'foreign')
        if placed:
            world.foreign += 1
            _place(world, *placed)
            world.counts['foreign orders'] += 1
        changed = world.on(number, 'config')
        if changed is not None:
            _configure(world, *CHANGES[0 if changed is True else changed])
        cap = world.on(number, 'cap')
        if cap:
            rotation.configure(f'cap = "{_cap(world)}"', f'cap = "{cap}"')
        quote(world, number)
        answer = world.on(number, 'submit')
        rotation.scene.control(**({'answer': answer} if answer else {}))
        if not world.on(number, 'sleep'):
            tick(world, number, session.closes + timedelta(minutes=12))
            rotation.scene.control()
            tick(world, number, session.closes + timedelta(minutes=45))
        rotation.scene.control()


def _place(world: World, contract_id: int, side: str, shares: int) -> None:
    """List an order of somebody else, never one that would sell short."""
    held = world.rotation.scene.ib.positions.get(contract_id, 0)
    if side == 'sell':
        shares = min(shares, held)
    if shares:
        world.rotation.place(
            contract_id, Side(side), shares, name=f'other-{world.foreign}'
        )


def _configure(world: World, old: str, new: str) -> None:
    """Change a value of the configuration, or change it back."""
    text = world.rotation.scene.config.read_text(encoding='utf-8')
    if text.count(old) == 1:
        world.rotation.configure(old, new)
    elif text.count(new) == 1:
        world.rotation.configure(new, old)


def told(story: Story) -> tuple[str, Counter[str]]:
    """Run a story; return what broke, or nothing, and what happened in it."""
    with tempfile.TemporaryDirectory() as folder:
        world = opened(story, Path(folder))
        try:
            live_through(world)
        except AssertionError as error:
            return str(error) or 'an assertion without a message', world.counts
        return '', world.counts


def smallest(story: Story, broken: str) -> tuple[Story, str]:
    """Leave out events, and sessions at the end, while the same rule still breaks."""
    rule = broken[:2]
    shorter = True
    while shorter:
        shorter = False
        fewer = [
            dataclasses.replace(
                story, events=(*story.events[:index], *story.events[index + 1 :])
            )
            for index in range(len(story.events))
        ]
        if story.sessions > 1:
            fewer.insert(0, dataclasses.replace(story, sessions=story.sessions - 1))
        for candidate in fewer:
            result, _ = told(candidate)
            if result.startswith(rule):
                story, broken, shorter = candidate, result, True
                break
    return story, broken


@pytest.mark.parametrize('shard', range(SHARDS))
def test_random_stories_keep_the_invariants(shard: int):
    """See the module's text for the invariants and for what the stories hold."""
    counts: Counter[str] = Counter()
    for seed in range(FIRST_SEED + shard, FIRST_SEED + STORIES, SHARDS):
        broken, happened = told(written(seed))
        counts += happened
        if broken:
            story, reason = smallest(written(seed), broken)
            lines = '\n'.join(f'  {event}' for event in story.events)
            start = dataclasses.replace(story, events=())
            pytest.fail(f'seed {seed}: {reason}\n{start}\n{lines}', pytrace=False)
    print(dict(sorted(counts.items())))
    if STORIES // SHARDS < ENOUGH:
        return
    # Stories in which nothing happens would keep any rule.
    for kind in ('batches that buy', 'batches that sell', 'follow-up batches'):
        assert counts[kind], f'no {kind} in this shard'
