"""Random weeks of the rule, held to its invariants (design section 4.2).

Each story starts from random holdings, cash and limits and runs through two
to three weeks of sessions, over Thanksgiving, Christmas and New Year among
others. On any day orders fill in full, in part or not at all, a submit is
denied or loses its answer, someone else's order appears, fills or expires,
someone trades while a run is under way, the owner records what happened,
prices move and gap at the open, the sources contradict each other or do not
answer, the configuration changes and changes back, ticks are missed, and the
last settling comes weeks later. After every tick:

1. holdings and buys fit the signal's share of the cap, at the highest price;
2. nothing is sent beside an order or a position that is not the program's;
3. a follow-up has the configuration of its weekly check;
4. the buys cost no more than the cash with the buffer, and leave no debit
   after fees when SPY opens up to 1.5% higher;
5. a batch never sells and buys, and never sells what is not held;
6. a rotation whose buys failed on three sessions tells the owner once, in a
   report and on the screen;
7. a rotation that has ended sends nothing before the next weekly check;
8. orders follow the weekly check's signal;
9. a sell goes down to the weight at the current price and no further.

One story in four starts on a ledger of the first version, which a tick
upgrades for the paper checks. One story in six has no reserve. Its orders are compared with a second
statement of the old rule, and its reads of IB with the counts of the commit
before the reserve.

What is true about the account, the week and the prices is kept here, from
what the simulated IB did, and not read from the program's ledger. The
stories are data and replay exactly. One that fails is cut down to the fewest
events that still break the same rule, and those are printed.
`RESERVE_STORIES` in the environment asks for more of them than the suite
runs, `RESERVE_FIRST_SEED` for others, and `RESERVE_WORKERS` says how many
processes live through them.
"""

import contextlib
import dataclasses
import functools
import json
import os
import random
import re
import sqlite3
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn
lazy from collections.abc import Iterator

import pytest

from quant_trading.broker.flex import FlexError
from quant_trading.data.snapshots import Bar, Series
from quant_trading.ledger.store import ORIGINAL_SCHEMA
from quant_trading.orders.planning import Side
from quant_trading.run import config, paper
from quant_trading.run.schedule import Session, exchange_sessions
from tests.e2e_tests.scenario import ACCOUNT, SPY, WINDOW, Ran, eastern
from tests.e2e_tests.sim import YAHOO, run_auction, sent_orders
from tests.e2e_tests.test_reserve import (
    INSTRUMENT,
    RESERVE,
    SGOV,
    Rotation,
    run_with,
)
from tests.e2e_tests.test_scheduled import BASELINE_READS
from tests.simulation.broker import HoursText

STORIES = int(os.environ.get('RESERVE_STORIES', '240'))
FIRST_SEED = int(os.environ.get('RESERVE_FIRST_SEED', '0'))
WORKERS = int(os.environ.get('RESERVE_WORKERS', '4'))
SHARDS = 8
ENOUGH = 30
"""Stories per shard in which every kind of happening is sure to occur."""
STARTS = (
    date(2026, 11, 13),
    date(2026, 11, 20),
    date(2026, 12, 4),
    date(2026, 12, 18),
    date(2026, 12, 24),
)
"""Weekly evaluation days: a plain week, Thanksgiving, Christmas, New Year."""
HISTORY = 50
"""Sessions of prices before the first one."""
CENT = Decimal('0.01')
BUFFER = Decimal('1.005')
SGOV_WORTH = Decimal('100.40')
AGREE = Decimal('0.001')
"""The configured price tolerance."""
SMALL_GAP = 15
"""SPY's gap, in tenths of a percent, that the cash left out pays for with fees."""
CHANGES: tuple[tuple[str, str], ...] = (
    ('hold_weight = "0.90"', 'hold_weight = "0.50"'),
    ('hold_reserve_weight = "0.09"', 'hold_reserve_weight = "0.05"'),
    ('out_reserve_weight = "0.99"', 'out_reserve_weight = "0.70"'),
    ('band = "0.05"', 'band = "0.02"'),
    (f'window = {WINDOW}', f'window = {WINDOW + 3}'),
    ('minimum_trade_value = "100"', 'minimum_trade_value = "900"'),
)
POINTS = {
    'trade': (('daily_bars', 4), ('positions', 3)),
    'order': (('daily_bars', 4), ('open_orders', 4)),
}
"""Reads of a run before which others may act and the program can still see it."""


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
    reserve: bool = True
    later: int = 0
    """Days after the end until a last `settle`; 0 for none."""
    old_ledger: bool = False
    """The ledger starts in its first version, and a tick upgrades it on the way."""
    peak: int = 0
    """How high SGOV once closed, long ago, in tenths of a percent above its usual."""


@dataclass(frozen=True, slots=True)
class Quotes:
    """What the sources say one evening, right or wrong."""

    trades: dict[int, Decimal]
    adjusted: dict[int, Decimal]
    theirs: dict[int, Decimal]
    """yfinance's closes; an instrument it does not answer for is left out."""


def written(seed: int) -> Story:
    """Make up one story from its seed."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible test, not cryptography
    reserve = seed % 6 != 5
    sessions = rng.randint(8, 13)
    cap = rng.choice((5_000, 20_000, 50_000, 200_000))
    # In tenths of a percent; the last ones are just inside the band.
    spy, sgov = rng.choice(
        (
            *((0, 0), (0, 900), (0, 990), (900, 90), (999, 0), (500, 500)),
            *((861, 139), (861, 139), (861, 139)),
        )
    )
    worth = int(cap * rng.choice((0.3, 0.9, 1, 1, 1, 1.2)))
    events: list[Event] = []
    for number in range(sessions):
        for kind, chance in (
            ('fill', 0.3),
            ('submit', 0.1),
            ('foreign', 0.04),
            ('foreign ends', 0.5),
            ('during', 0.12),
            ('adjust', 0.7),
            ('prices', 0.55),
            ('dividend', 0.1),
            ('config', 0.07),
            ('cap', 0.08),
            ('late', 0.1),
            ('away', 0.05),
            ('gap', 0.5),
        ):
            if rng.random() < chance:
                events.append(Event(number, kind, _value(rng, kind)))
    later = rng.choice((0, 1, 20, 31, 90))
    if rng.random() < 0.35:
        # A spell in which nothing fills and nobody interferes: without it three
        # failures in a week are rare. At the end the last one settles late.
        first = sessions - 4 if later and rng.random() < 0.6 else rng.randint(1, 5)
        spell = range(first, first + 5)
        events = [
            item
            for item in events
            if item.session not in spell or item.kind in {'prices', 'gap', 'late'}
        ]
        events += [Event(number, 'fill', 0) for number in spell]
    moves = tuple(rng.randint(-30, 31) for _ in range(HISTORY + sessions))
    price = walked(moves)[HISTORY]
    story = Story(
        start=rng.choice(STARTS),
        sessions=sessions,
        spy=int(worth * spy // (1000 * price)),
        sgov=int(worth * sgov // (1000 * SGOV_WORTH)) if reserve else 0,
        cash=rng.choice((worth // 20, worth // 20, worth, 10 * cap)),
        cap=cap,
        minimum=rng.choice((100, 100, cap // 20, cap // 10)),
        moves=moves,
        events=tuple(events),
        reserve=reserve,
        later=later,
        peak=rng.choice((0, 5, 30)),
        old_ledger=seed % 4 == 1,
    )
    kind = rng.random()
    if reserve and kind < 0.12:
        return _failing_to_the_end(rng, story)
    if reserve and kind < 0.2:
        return _quiet_at_the_edge(rng, story)
    return story


def _failing_to_the_end(rng: random.Random, story: Story) -> Story:
    """Buy from cash three times in vain, and settle the last one much later."""
    return dataclasses.replace(
        story,
        sessions=3,
        spy=0,
        sgov=0,
        cash=story.cap,
        events=tuple(Event(number, 'fill', 0) for number in range(4)),
        later=rng.choice((2, 27, 31, 60, 90)),
    )


def _quiet_at_the_edge(rng: random.Random, story: Story) -> Story:
    """Hold SPY and SGOV just inside the band, with an old peak and no yfinance."""
    moves = (*story.moves[: HISTORY - 9], *(10,) * 10, *story.moves[HISTORY + 1 :])
    return dataclasses.replace(
        story,
        spy=int(story.cap * 861 // (1000 * walked(moves)[HISTORY])),
        sgov=int(story.cap * 139 // (1000 * SGOV_WORTH)),
        cash=story.cap,
        moves=moves,
        events=(
            Event(0, 'prices', ('right', 'absent', 0, 0, False, (0, 0))),
            *(event for event in story.events if event.session),
        ),
        peak=rng.choice((10, 30)),
    )


def walked(moves: tuple[int, ...]) -> list[Decimal]:
    """Return SPY's closes after the moves."""
    closes: list[Decimal] = []
    price = Decimal(430)
    for move in moves:
        price = (price * (1000 + move) / 1000).quantize(CENT)
        closes.append(price)
    return closes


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
        case 'during':
            what = rng.choice(('trade', 'trade', 'order'))
            read, most = rng.choice(POINTS[what])
            return (
                what,
                (read, rng.randint(1, most)),
                rng.choice((SPY, SGOV)),
                rng.choice((-1, 1)) * rng.randint(1, 40),
            )
        case 'prices':
            return (
                rng.choice(('low', 'spread', 'right')),
                rng.choice(('absent', 'absent', 'absent', 'gap', 'old', 'whole')),
                rng.randint(10, 45),
                rng.randint(1, 45),
                rng.random() < 0.5,
                (rng.randint(0, 9), rng.choice((-9, -9, -5, 0, 9))),
            )
        case 'config':
            return rng.randrange(len(CHANGES)), rng.random() < 0.5
        case 'cap':
            return rng.choice((3_000, 10_000, 30_000))
        case 'gap':
            return (rng.randint(-60, 60), rng.randint(-2, 2))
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
    explained: dict[int, int]
    """The shares the program and the owner's records account for."""
    counts: Counter[str] = field(default_factory=Counter[str])
    decisions: dict[date, str] = field(default_factory=dict[date, str])
    """The configuration, without cap and version, of each weekly check."""
    over: set[date] = field(default_factory=set[date])
    """The weekly checks whose rotation a command has seen ended."""
    marks: dict[tuple[date, int], int] = field(
        default_factory=dict[tuple[date, int], int]
    )
    """What a rotation's first sell of an instrument was to leave of it."""
    said: Counter[date] = field(default_factory=Counter[date])
    """Per weekly check, how often the screen said that its buys had failed."""
    quotes: Quotes | None = None
    names: int = 0
    acted: bool = False
    """Somebody has acted during the present tick."""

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

    def week_of(self, at: datetime) -> date:
        """Return the last weekly evaluation day that had closed by a moment."""
        ends: dict[tuple[int, int], Session] = {}
        for session in self.days:
            ends[session.day.isocalendar()[:2]] = session
        return max(session.day for session in ends.values() if session.closes <= at)

    def text(self) -> str:
        """Return the configuration without its version and its cap."""
        text = self.rotation.scene.config.read_text(encoding='utf-8')
        return '\n'.join(
            line
            for line in text.splitlines()
            if not line.startswith(('version', 'cap ='))
        )

    def setting(self, key: str) -> Decimal:
        """Return one number of the configuration as it is now."""
        text = self.rotation.scene.config.read_text(encoding='utf-8')
        found = re.search(rf'^{key} = "?([0-9.]+)"?$', text, re.MULTILINE)
        assert found, key
        return Decimal(found[1])

    def above(self, week: date) -> bool:
        """Return the signal of a weekly check, from the true closes."""
        window = int(self.setting('window'))
        end = [session.day for session in self.days].index(week) + 1
        closes = self.spy[end - window : end]
        return closes[-1] * window > sum(closes)

    def weights(self, week: date) -> dict[int, Decimal]:
        """Return the weights of a weekly check's signal."""
        if not self.story.reserve:
            return {SPY: Decimal(int(self.above(week)))}
        if self.above(week):
            keys = {SPY: 'hold_weight', SGOV: 'hold_reserve_weight'}
            return {contract: self.setting(key) for contract, key in keys.items()}
        return {SPY: Decimal(0), SGOV: self.setting('out_reserve_weight')}


def opened(story: Story, folder: Path) -> World:
    """Lay out the account, the prices and the calendar of a story."""
    first = exchange_sessions(story.start - timedelta(days=100), story.start)
    ahead = exchange_sessions(story.start, story.start + timedelta(days=40))
    days = [*first[-HISTORY - 1 :], *ahead[1:]]
    spy = walked(story.moves)
    ex_days = {
        days[HISTORY + event.session].day
        for event in story.events
        if event.kind == 'dividend'
    }
    # The fund earns a cent or two a day and pays it out; it never passes 100.40.
    sgov: list[Decimal] = []
    worth = SGOV_WORTH
    for session in days[: len(spy)]:
        worth = min(worth + CENT, SGOV_WORTH)
        if session.day in ex_days:
            worth = Decimal('100.05')
        sgov.append(worth)
    sgov[5] = (sgov[5] * (1000 + story.peak) / 1000).quantize(CENT)

    rotation = Rotation(folder)
    scene = rotation.scene
    # The command runs in this process: a story has two dozen ticks.
    scene.run = functools.partial(_in_process, rotation, {})
    for old, new in (
        ('cap = "20000"', f'cap = "{story.cap}"'),
        ('minimum_trade_value = "100"', f'minimum_trade_value = "{story.minimum}"'),
        ('per_order_cap = "25000"', 'per_order_cap = "900000"'),
        ('precautionary_limit = "30000"', 'precautionary_limit = "900000"'),
        ('manual_buy_cap = "2000"', 'manual_buy_cap = "800000"'),
    ):
        rotation.configure(old, new)
    if not story.reserve:
        rotation.configure(RESERVE.removesuffix('[capital]'), '')
        rotation.configure(INSTRUMENT.removesuffix('[strategy]'), '')
    if story.old_ledger:
        _use_an_old_ledger(rotation)
    state = scene.ib
    state.hours = dict.fromkeys(state.hours, _hours(days))
    scene.change_ib(state)
    held = {SPY: story.spy, SGOV: story.sgov}
    world = World(story, rotation, days, spy, sgov, ex_days, held)
    scene.set_clock(world.session(0).opens)
    assert scene.run('settle').status == 0
    for contract_id, shares in held.items():
        if shares:
            scene.hold(contract_id, shares, world.session(0).opens)
    state = scene.ib
    state.summary = dataclasses.replace(state.summary, total_cash=Decimal(story.cash))
    scene.change_ib(state)
    return world


def _use_an_old_ledger(rotation: Rotation) -> None:
    """Begin with a ledger of the first version and the paper checks turned on."""
    path = rotation.scene.folder / 'state' / 'ledger.sqlite'
    path.parent.mkdir()
    with contextlib.closing(sqlite3.connect(path)) as database:
        database.executescript(ORIGINAL_SCHEMA)
        database.execute('PRAGMA user_version = 1')
    rotation.configure('period_days = 30', 'period_days = 30\nactivity_query_id = "7"')


def _in_process(
    rotation: Rotation,
    happenings: dict[tuple[str, int], Any],
    *arguments: str,
    answers: str = '',
    seen: Counter[str] | None = None,
) -> Ran:
    """Run the command in this process, with the scene's own folder and answers.

    Asking git whether the scene's folder could be committed takes longer than
    all the rest, and other tests cover it.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, 'unignored_inside_a_working_copy', _private)
        patch.setattr(paper, 'unignored_inside_a_working_copy', _private)
        patch.setattr(paper, 'activity_source', _offline)
        return run_with(
            rotation.scene, happenings, *arguments, answers=answers, seen=seen
        )


def _private(_path: Path) -> bool:
    return False


def _offline(*_arguments: object) -> NoReturn:
    message = 'a story has no Activity service'
    raise FlexError(message)


def _hours(sessions: list[Session]) -> HoursText:
    """Write the sessions as IB lists them."""
    text = ';'.join(
        f'{session.day:%Y%m%d}:0930-{session.day:%Y%m%d}:'
        f'{"1300" if session.closes.hour < 20 else "1600"}'
        for session in sessions
    )
    return HoursText('US/Eastern', text, text)


def quote(world: World, number: int) -> None:
    """Give both sources their closes up to a session, wrong where the story says so."""
    at = HISTORY + number
    days = [session.day for session in world.days[: at + 1]]
    true = {SPY: world.spy[: at + 1], SGOV: world.sgov[: at + 1]}
    wrong = world.on(number, 'prices')
    mode, feed, low, lasts, anchored, spread = wrong or (
        *('right', 'whole', 0, 0, False),
        (0, 0),
    )
    trades = {key: list(prices) for key, prices in true.items()}
    if mode == 'low':
        for back in range(1, min(lasts, at) + 1):
            less = trades[SGOV][-back] * (1000 - low) / 1000
            trades[SGOV][-back] = less.quantize(CENT)
    adjusted = {SPY: trades[SPY], SGOV: _adjusted(world, days)}
    if mode == 'low' and anchored:
        # As IB does it: the series ends at the last TRADES close, right or wrong.
        scale = trades[SGOV][-1] / true[SGOV][-1]
        adjusted[SGOV] = [
            (close * scale).quantize(Decimal('0.000001')) for close in adjusted[SGOV]
        ]
    theirs = {key: list(prices) for key, prices in true.items()}
    if mode == 'spread':
        world.counts['prices around the tolerance'] += 1
        feed = 'whole'
        adjusted[SGOV][-1] = _off(true[SGOV][-1], spread[0])
        # yfinance hands floats over, whose decimals can be long.
        theirs[SGOV][-1] = Decimal(repr(float(true[SGOV][-1]) * (1 + spread[1] / 1e4)))
    state = world.rotation.scene.ib
    for kind, series in ((Series.TRADES, trades), (Series.ADJUSTED_LAST, adjusted)):
        for contract_id, prices in series.items():
            state.bars[contract_id, kind] = [
                Bar(day, close, close, close, close)
                for day, close in zip(days, prices, strict=True)
            ]
    state.summary = dataclasses.replace(
        state.summary,
        net_liquidation=state.summary.total_cash
        + sum(shares * true[key][-1] for key, shares in state.positions.items()),
    )
    world.rotation.scene.change_ib(state)

    world.quotes = Quotes(
        {key: prices[-1] for key, prices in trades.items()},
        {key: prices[-1] for key, prices in adjusted.items()},
        _answer(world, days, theirs, feed),
    )


def _answer(
    world: World, days: list[date], theirs: dict[int, list[Decimal]], feed: str
) -> dict[int, Decimal]:
    """Write yfinance's answer, and return the closes it has for the last day."""
    answer: dict[str, Any] = {}
    seen: dict[int, Decimal] = {}
    for symbol, contract_id in (('SPY', SPY), ('SGOV', SGOV)):
        lacking: list[date] = []
        if contract_id == SGOV:
            if feed == 'absent':
                continue
            lacking = {'gap': days[-6:-1], 'old': days[-1:]}.get(feed, [])
        closes = {
            str(day): str(close)
            for day, close in zip(days, theirs[contract_id], strict=True)
            if day not in lacking
        }
        if str(days[-1]) in closes:
            seen[contract_id] = theirs[contract_id][-1]
        paid = [str(day) for day in days if day in world.ex_days and day != days[-1]]
        answer[symbol] = {
            'closes': closes,
            'dividend_days': paid if contract_id == SGOV else [],
            'split_factors': {},
        }
    (world.rotation.scene.sim / YAHOO).write_text(json.dumps(answer))
    return seen


def _off(price: Decimal, by: int) -> Decimal:
    """Return a price that is off by hundredths of a percent."""
    return (price * (10_000 + by) / 10_000).quantize(Decimal('0.000001'))


def _adjusted(world: World, days: list[date]) -> list[Decimal]:
    """Return SGOV's true closes with every dividend taken out of what came before."""
    closes = world.sgov[: len(days)]
    factor, result = Decimal(1), list[Decimal]()
    for index in range(len(days) - 1, -1, -1):
        result.append((closes[index] * factor).quantize(Decimal('0.000001')))
        if days[index] in world.ex_days and index:
            factor *= closes[index] / closes[index - 1]
    return result[::-1]


def buying_price(world: World, number: int, contract: int) -> Decimal:
    """Return the least that a share to buy may be counted at that evening."""
    quotes = world.quotes
    assert quotes is not None
    said = [quotes.trades[contract], quotes.adjusted[contract]]
    if contract in quotes.theirs:
        said.append(quotes.theirs[contract])
    agree = max(said) - min(said) <= AGREE * min(said)
    if agree and contract in quotes.theirs:
        return quotes.trades[contract]
    return max(*said, world.true_prices(number)[contract])


def _is_other(order: Any) -> bool:
    return order.order_ref.startswith('other')


def open_market(world: World, number: int) -> None:
    """Fill what the program sent, and whatever of the others' orders ends today."""
    scene = world.rotation.scene
    state = scene.ib
    share = world.on(number, 'fill')
    ends = world.on(number, 'foreign ends')
    gap = world.on(number, 'gap') or (0, 0)
    before = world.true_prices(max(number - 1, 0))
    prices = {
        SPY: (before[SPY] * (1000 + gap[0]) / 1000).quantize(CENT),
        SGOV: before[SGOV] + gap[1] * CENT,
    }
    waiting = [
        order for order in state.open_orders if _is_other(order) and ends is None
    ]
    state.open_orders = [order for order in state.open_orders if order not in waiting]
    fills: dict[str, int] = {}
    fees = 0
    for order in state.open_orders:
        part = ends if _is_other(order) else share
        filled = int(order.quantity * (1 if part is None or part is True else part))
        if order.side is Side.SELL:
            filled = min(filled, state.positions.get(order.contract_id, 0))
        fills[order.order_ref] = filled
        fees += bool(filled)
        if not _is_other(order):
            signed = filled if order.side is Side.BUY else -filled
            held = world.explained.get(order.contract_id, 0)
            world.explained[order.contract_id] = held + signed
    others = any(_is_other(order) for order in state.open_orders)
    solvent = state.summary.total_cash >= 0
    scene.change_ib(state)
    run_auction(scene.sim, at=world.session(number).opens, price=prices, fills=fills)
    state = scene.ib
    state.open_orders = waiting
    cash = state.summary.total_cash - fees
    state.summary = dataclasses.replace(state.summary, total_cash=cash)
    scene.change_ib(state)
    if cash >= 0 or not solvent or not fees:
        return
    world.counts['debits after a large gap'] += 1
    if world.story.reserve and not others:
        assert gap[0] > SMALL_GAP, (
            f'4: {cash} in cash after a gap of {gap[0] / 10}% and {fees} in fees'
        )


def undisturbed(world: World) -> bool:
    """Tell whether the account holds only what is explained, and no debit."""
    state = world.rotation.scene.ib
    contracts = state.positions.keys() | world.explained.keys()
    return (
        not any(_is_other(order) for order in state.open_orders)
        and state.summary.total_cash >= 0
        and all(
            state.positions.get(key, 0) == world.explained.get(key, 0)
            for key in contracts
        )
    )


def during(world: World, number: int) -> dict[tuple[str, int], Any]:
    """Return what others do while the day's first evening tick is under way."""
    event = world.on(number, 'during')
    if not event or not world.story.reserve:
        return {}
    what, point, contract, shares = event

    def act() -> None:
        state = world.rotation.scene.ib
        held = state.positions.get(contract, 0)
        change = max(shares, -held)
        if not change:
            return
        world.acted = True
        world.counts[
            f'an {what} during a run' if what == 'order' else 'a trade during a run'
        ] += 1
        if what == 'order':
            _place(world, contract, change)
            return
        state.positions[contract] = held + change
        paid = change * world.true_prices(number)[contract]
        state.summary = dataclasses.replace(
            state.summary, total_cash=state.summary.total_cash - paid
        )
        world.rotation.scene.change_ib(state)

    return {point: act}


def tick(
    world: World, number: int, at: datetime, happenings: dict[Any, Any] | None = None
) -> None:
    """Run one tick and hold what it sent to the invariants."""
    scene = world.rotation.scene
    scene.set_clock(at)
    calm = undisturbed(world)
    state = scene.ib
    busy = any(not _is_other(order) for order in state.open_orders)
    held, cash = dict(state.positions), state.summary.total_cash
    before = len(sent_orders(scene.sim))
    world.acted = False
    seen: Counter[str] = Counter()
    ran = _in_process(world.rotation, happenings or {}, 'scheduled', seen=seen)
    sent = sent_orders(scene.sim)[before:]
    note_ends(world, at, ran)
    check_notices(world)
    text = f'{world.session(number).day}: {ran.output}{sent}'
    assert not sent or not busy, f'2: sent beside an order of its own; {text}'
    if not world.story.reserve:
        if at > world.session(number).closes:
            check_old_rule(world, number, sent, text, at=at, seen=seen)
        return
    if not calm or world.acted:
        world.counts['ticks beside activity of others'] += 1
        assert not sent, f'2: sent beside outside activity; {text}'
    _note_decision(world, number, ran)
    if not sent:
        return
    sides = {order['side'] for order in sent}
    assert len(sides) == 1, f'5: sold and bought in one batch; {text}'
    world.counts[f'batches that {min(sides)}'] += 1
    week = world.week_of(at)
    follows = week != world.session(number).day
    if follows:
        world.counts['follow-up batches'] += 1
        assert week in world.decisions, f'3: no weekly check before it; {text}'
        assert world.decisions[week] == world.text(), f'3: changed since; {text}'
        assert week not in world.over, f'7: the rotation had ended; {text}'
    if sides == {'sell'}:
        check_sells(world, sent, held, cash, week, text, follows=follows)
    else:
        check_buys(world, number, sent, held, cash, week, text)


def check_buys(
    world: World,
    number: int,
    sent: list[dict[str, Any]],
    held: dict[int, int],
    cash: Decimal,
    week: date,
    text: str,
) -> None:
    """Hold buys to the signal, the weights, the capital and the cash."""
    weights, cap = world.weights(week), world.setting('cap')
    prices = {key: buying_price(world, number, key) for key in weights}
    cost = Decimal(0)
    for order in sent:
        key, shares = order['contract'], order['quantity']
        assert weights[key], f'8: bought against the signal; {text}'
        most = cap * weights[key] // (prices[key] * BUFFER)
        assert held.get(key, 0) + shares <= most, (
            f'1: {held.get(key, 0)} and {shares} of {key}, {most} at most; {text}'
        )
        cost += shares * prices[key] * BUFFER
    stays = sum(shares * prices[key] for key, shares in held.items() if shares)
    share = cap * sum(weights.values())
    assert stays + cost <= share, f'1: {stays} held, {cost} bought of {share}; {text}'
    assert cost <= cash, f'4: {cost} to pay with {cash}; {text}'


def check_sells(
    world: World,
    sent: list[dict[str, Any]],
    held: dict[int, int],
    cash: Decimal,
    week: date,
    text: str,
    *,
    follows: bool,
) -> None:
    """Hold sells to what is held, and to the weight at the current price."""
    quotes, net_value = world.quotes, world.rotation.scene.ib.summary.net_liquidation
    assert quotes is not None
    worth = {key: held.get(key, 0) * price for key, price in quotes.trades.items()}
    net = min(net_value, cash + sum(worth.values()))
    capital = min(world.setting('cap'), net)
    weights = world.weights(week)
    for order in sent:
        key, shares = order['contract'], order['quantity']
        left = held.get(key, 0) - shares
        assert left >= 0, f'5: sold more than is held; {text}'
        # A sell that was denied is unknown here; the next one then sets the mark.
        mark = world.marks.setdefault((week, key), left)
        if follows:
            assert left == mark, f'9: {mark} should be left; {text}'
        else:
            aim = capital * weights[key] // (quotes.trades[key] * BUFFER)
            assert left == aim, f'9: {aim} should be left; {text}'
    if not follows:
        band = world.setting('band') * capital
        wrong = any(bool(held.get(key, 0)) != bool(weights[key]) for key in weights)
        off = max(abs(worth[key] - weights[key] * capital) for key in weights)
        assert wrong or off > band, f'9: sold within the band; {text}'


def check_old_rule(
    world: World,
    number: int,
    sent: list[dict[str, Any]],
    text: str,
    *,
    at: datetime,
    seen: Counter[str],
) -> None:
    """Hold the rule without a reserve to a second statement of what it did before.

    It is stated for the state after the tick has settled, which sends at most
    once an evaluation day: an order that was refused is not made up for.
    """
    day = world.session(number).day
    if day in world.decisions:
        assert not sent, f'old rule: sent twice for one day; {text}'
        return
    expected = _old_orders(world, at)
    if expected is None:
        assert not sent, f'old rule: nothing was to be sent; {text}'
        return
    world.decisions[day] = world.text()
    if world.on(number, 'submit') == 'deny':
        assert not sent, f'old rule: a denied order was sent; {text}'
        return
    found = [(order['side'], order['quantity']) for order in sent]
    assert found == expected, f'old rule: {expected} expected; {text}'
    if sent:
        world.counts['batches of the old rule'] += 1
        assert seen == BASELINE_READS, f'old rule: IB was read {dict(seen)}; {text}'


def _old_orders(world: World, at: datetime) -> list[tuple[str, int]] | None:
    """Return what the old rule sends now, or None when it prepares nothing."""
    state, day = world.rotation.scene.ib, at.date()
    quotes, week = world.quotes, world.week_of(at)
    explained = {key: shares for key, shares in world.explained.items() if shares}
    found = {key: shares for key, shares in state.positions.items() if shares}
    if week != day or found != explained or state.summary.total_cash < 0:
        return None
    assert quotes is not None
    price, minimum = quotes.trades[SPY], world.setting('minimum_trade_value')
    working = {
        side: sum(
            order.quantity
            for order in state.open_orders
            if _is_other(order) and (order.contract_id, order.side) == (SPY, side)
        )
        for side in Side
    }
    capital = min(world.setting('cap'), state.summary.net_liquidation)
    aim = int(capital * world.weights(week)[SPY] // (price * BUFFER))
    held = found.get(SPY, 0)
    wanted = aim - (held + working[Side.BUY] - working[Side.SELL])
    value = abs(wanted) * price
    if wanted < 0:
        fits = -wanted + working[Side.SELL] <= held
        return [('sell', -wanted)] if fits and (not aim or value >= minimum) else []
    paid = (wanted + working[Side.BUY]) * price * BUFFER
    if wanted and value >= minimum and paid <= state.summary.total_cash:
        return [('buy', wanted)]
    return []


def _note_decision(world: World, number: int, ran: Ran) -> None:
    """Remember what a weekly check was decided with, once it has a batch."""
    day = world.session(number).day
    if day in world.decisions or world.week_of(world.session(number).closes) != day:
        return
    if re.search(
        r'^(sent: batch|nothing to do: batch|stopped: order) ', ran.output, re.M
    ):
        world.decisions[day] = world.text()


def note_ends(world: World, at: datetime, ran: Ran) -> None:
    """Take in what a command said, and a rotation it saw under another file."""
    for told_of in re.findall(
        r'the buys of the weekly batch qt-paper-(\d+)-', ran.output
    ):
        world.said[date.fromisoformat(told_of)] += 1
    week = world.week_of(at)
    decided = world.decisions.get(week)
    if ran.output and decided is not None and decided != world.text():
        if week not in world.over:
            world.counts['rotations ended by a change'] += 1
        world.over.add(week)


def check_notices(world: World) -> None:
    """Three settled failures tell the owner once; nothing else says so."""
    failed: Counter[date] = Counter()
    ledger = world.rotation.scene.ledger()
    try:
        for session in world.days[HISTORY:]:
            for batch in ledger.batches_on(ACCOUNT, session.day):
                buys = [
                    order
                    for order in ledger.orders(batch.batch_id)
                    if order.order.side is Side.BUY
                ]
                if batch.state == 'closed' and any(
                    order.filled_quantity < order.order.quantity for order in buys
                ):
                    failed[world.week_of(session.closes)] += 1
    finally:
        ledger.close()
    if not world.story.reserve:
        failed.clear()
    reports = world.rotation.scene.folder / 'state' / 'reports'
    texts = [path.read_text(encoding='utf-8') for path in reports.glob('qt-*.md')]
    for week in world.decisions.keys() | failed.keys():
        line = f'The buys of the weekly batch qt-paper-{week:%Y%m%d}-'
        told_owner = sum(text.count(line) for text in texts)
        assert told_owner == (failed[week] >= 3), (
            f'6: {failed[week]} failures of the week of {week}, told {told_owner} times'
        )
        assert world.said[week] == told_owner, (
            f'6: the screen told of the week of {week} {world.said[week]} times'
        )
        if told_owner and week not in world.over:
            world.counts['rotations whose buys failed three times'] += 1
            world.over.add(week)


def owner_explains(world: World, at: datetime) -> None:
    """Record with `adjust` what others traded, once it is over, as the owner would."""
    scene = world.rotation.scene
    state = scene.ib
    if undisturbed(world) or state.open_orders:
        return
    if state.summary.total_cash < 0:
        state.summary = dataclasses.replace(state.summary, total_cash=Decimal(1000))
        scene.change_ib(state)
    scene.set_clock(at)
    note_ends(world, at, scene.run('settle'))
    check_notices(world)
    ledger = scene.ledger()
    try:
        numbers = [item.difference_id for item in ledger.open_differences(ACCOUNT)]
    finally:
        ledger.close()
    if not numbers:
        return
    changes = [
        f'{key}={state.positions.get(key, 0) - world.explained.get(key, 0):+d}'
        for key in (SPY, SGOV)
        if state.positions.get(key, 0) != world.explained.get(key, 0)
    ]
    ran = scene.run(
        'adjust',
        *('--kind', 'what others did', '--evidence', 'invented'),
        *(part for change in changes for part in ('--change', change)),
        *(part for item in numbers for part in ('--closes', str(item))),
        answers='adjust\n',
    )
    assert ran.status == 0, f'the owner could not explain it; {ran.output}'
    world.explained = dict(state.positions)
    world.counts['records of the owner'] += 1


def change_things(world: World, number: int) -> tuple[int, bool] | None:
    """Let others place an order and the owner edit the file; return which edit."""
    placed = world.on(number, 'foreign')
    if placed:
        contract, side, shares = placed
        _place(world, contract, shares if side == 'buy' else -shares)
    changed: tuple[int, bool] | None = world.on(number, 'config')
    if changed is not None:
        old, new = CHANGES[changed[0]]
        _configure(world, old, new)
    cap = world.on(number, 'cap')
    if cap:
        world.rotation.configure(f'cap = "{world.setting("cap")}"', f'cap = "{cap}"')
    return changed


def live_through(world: World) -> None:
    """Run a story from its first session to its last, and settle once more later."""
    rotation, story = world.rotation, world.story
    for number in range(story.sessions):
        session = world.session(number)
        away = world.on(number, 'away')
        open_market(world, number)
        if number and not away and not world.on(number, 'late'):
            tick(world, number, session.opens + timedelta(minutes=11))
        if world.on(number, 'adjust'):
            owner_explains(world, session.opens + timedelta(hours=1))
        changed = change_things(world, number)
        quote(world, number)
        answer = world.on(number, 'submit')
        rotation.scene.control(**({'answer': answer} if answer else {}))
        if not away:
            tick(
                world,
                number,
                session.closes + timedelta(minutes=12),
                during(world, number),
            )
            rotation.scene.control()
            if changed is not None and changed[1]:
                old, new = CHANGES[changed[0]]
                _configure(world, old, new)
                world.counts['changes taken back the same evening'] += 1
            tick(world, number, session.closes + timedelta(minutes=45))
        rotation.scene.control()
    if story.later:
        open_market(world, story.sessions)
        last = world.session(story.sessions).day + timedelta(days=story.later)
        for clock in ('10:00', '10:05'):
            at = eastern(last, clock)
            rotation.scene.set_clock(at)
            note_ends(world, at, rotation.scene.run('settle'))
            check_notices(world)
    if story.old_ledger:
        with contextlib.closing(rotation.scene.ledger()) as ledger:
            world.counts['ledgers upgraded'] += ledger.version() > 1


def _place(world: World, contract_id: int, shares: int) -> None:
    """List an order of somebody else, never one that would sell short."""
    held = world.rotation.scene.ib.positions.get(contract_id, 0)
    if not world.story.reserve:
        contract_id = SPY
    shares = max(shares, -held)
    if shares:
        world.names += 1
        side = Side.BUY if shares > 0 else Side.SELL
        name = f'other-{world.names}'
        world.rotation.place(contract_id, side, abs(shares), name=name)
        world.counts['orders of others'] += 1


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
    rule = broken.partition(':')[0]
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
            if result.partition(':')[0] == rule:
                story, broken, shorter = candidate, result, True
                break
    return story, broken


REQUIRED = (
    'batches that buy',
    'batches that sell',
    'follow-up batches',
    'ticks beside activity of others',
    'a trade during a run',
    'prices around the tolerance',
    'rotations ended by a change',
    'batches of the old rule',
    'ledgers upgraded',
)


def _live(seed: int) -> tuple[str, Counter[str]]:
    """Live through one story, in a process of the pool."""
    return told(written(seed))


@pytest.fixture(scope='module')
def pool() -> Iterator[ProcessPoolExecutor]:
    """Keep the processes for all the shards; stories share nothing."""
    with ProcessPoolExecutor(WORKERS) as processes:
        yield processes


@pytest.mark.parametrize('shard', range(SHARDS))
def test_random_stories_keep_the_invariants(shard: int, pool: ProcessPoolExecutor):
    """See the module's text for the invariants and for what the stories hold."""
    counts: Counter[str] = Counter()
    first, end = (STORIES * part // SHARDS for part in (shard, shard + 1))
    seeds = range(FIRST_SEED + first, FIRST_SEED + end)
    for seed, (broken, happened) in zip(seeds, pool.map(_live, seeds), strict=True):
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
    for kind in REQUIRED:
        assert counts[kind], f'nothing of this in the shard: {kind}'
