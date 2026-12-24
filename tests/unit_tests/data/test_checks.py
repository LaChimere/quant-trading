"""The data checks of design section 4.6, rules 1 to 6, on synthetic series."""

import dataclasses
import decimal
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import polars as pl
import pytest

from quant_trading.common.checks import EXACT
from quant_trading.data.checks import (
    CheckLimits,
    CheckOutcome,
    Download,
    Evidence,
    Rule,
    Verdict,
    Yahoo,
    check_download,
    price_to_buy_at,
)
from quant_trading.data.snapshots import Bar, Series
from quant_trading.data.snapshots import frame as snapshot_frame

PRICE = pl.Decimal(18, 6)
START = date(2026, 1, 5)
LIMITS = CheckLimits(
    largest_daily_move=Decimal('0.25'),
    rescale_tolerance=Decimal('0.00001'),
    smallest_overlap=20,
    largest_dividend_yield=Decimal('0.02'),
    price_tolerance=Decimal('0.001'),
)


def weekdays(count: int) -> list[date]:
    """Return the first `count` Mondays to Fridays from the start day."""
    days: list[date] = []
    day = START
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def frame(days: list[date], closes: list[Decimal]) -> pl.DataFrame:
    """Build a snapshot-shaped frame with flat bars."""
    stored = [close.quantize(Decimal('0.000001')) for close in closes]
    return pl.DataFrame(
        {'day': days, 'open': stored, 'high': stored, 'low': stored, 'close': stored},
        schema={
            'day': pl.Date,
            'open': PRICE,
            'high': PRICE,
            'low': PRICE,
            'close': PRICE,
        },
    )


class Market:
    """A made-up instrument: a slowly rising price, with dividends and splits."""

    def __init__(self, count: int = 120) -> None:
        """Start with `count` sessions and no dividend."""
        self.days = weekdays(count)
        self.dividends: dict[date, Decimal] = {}
        self.split_factor = Decimal(1)

    def raw(self, upto: int) -> list[Decimal]:
        """Return the prices actually traded, before any adjustment."""
        return [Decimal(500) + Decimal(n) / 4 + (n % 7) for n in range(upto)]

    def download(self, upto: int | None = None) -> Download:
        """Return both series as IB would give them after `upto` sessions."""
        upto = len(self.days) if upto is None else upto
        days = self.days[:upto]
        trades = [price * self.split_factor for price in self.raw(upto)]
        adjusted: list[Decimal] = []
        for day, price in zip(days, trades, strict=True):
            factor = Decimal(1)
            for ex_day, dividend_yield in self.dividends.items():
                if day < ex_day <= days[-1]:
                    factor *= 1 - dividend_yield
            adjusted.append(price * factor)
        return Download(frame(days, trades), frame(days, adjusted))

    def yahoo(self, upto: int | None = None, **changes: Any) -> Yahoo:
        """Return what yfinance would answer: closes like TRADES, and the dividend dates."""
        upto = len(self.days) if upto is None else upto
        days = self.days[:upto]
        closes = dict(
            zip(days, (p * self.split_factor for p in self.raw(upto)), strict=True)
        )
        facts: dict[str, Any] = {
            'closes': closes,
            'dividend_days': frozenset(
                day for day in self.dividends if day <= days[-1]
            ),
            'split_factors': {},
        }
        return Yahoo(**(facts | changes))


def check(
    new: Download,
    market: Market,
    *,
    previous: Download | None = None,
    yahoo: Yahoo | None = None,
    upto: int | None = None,
    limits: CheckLimits = LIMITS,
) -> CheckOutcome:
    """Run the checks with the market's own sessions."""
    upto = len(market.days) if upto is None else upto
    sessions = market.days[:upto]
    return check_download(
        Evidence(new, previous, yahoo, sessions, sessions[-1]), limits
    )


def messages(outcome: CheckOutcome) -> list[str]:
    """Return the failures' messages."""
    return [finding.message for finding in outcome.failures]


def replace_close(download: Download, series: Series, n: int, factor: str) -> Download:
    """Return a download with one close of one series multiplied by a factor."""
    source = download.trades if series is Series.TRADES else download.adjusted
    closes: list[Decimal] = source.get_column('close').to_list()
    closes[n] *= Decimal(factor)
    changed = frame(source.get_column('day').to_list(), closes)
    if series is Series.TRADES:
        return Download(changed, download.adjusted)
    return Download(download.trades, changed)


# A clean download.


def test_a_clean_first_download_passes_with_a_note_that_nothing_was_compared():
    """Two dividends in the history are listed with their yields."""
    market = Market()
    market.dividends = {
        market.days[30]: Decimal('0.004'),
        market.days[90]: Decimal('0.0045'),
    }

    outcome = check(market.download(), market, yahoo=market.yahoo())

    assert outcome.failures == ()
    assert outcome.needs_owner == ()
    assert [w.message for w in outcome.warnings] == [
        'there is no previous snapshot to compare with'
    ]
    assert [step.day for step in outcome.dividend_steps] == [
        market.days[30],
        market.days[90],
    ]
    assert [round(step.implied_yield, 6) for step in outcome.dividend_steps] == [
        0.004,
        0.0045,
    ]
    assert (outcome.rescale, outcome.compared_days) == (None, 0)


def test_rounding_to_six_places_is_not_mistaken_for_a_falling_ratio():
    """The ratio wobbles by parts in a billion; no step and no failure."""
    market = Market(400)
    market.dividends = {market.days[200]: Decimal('0.003333')}

    outcome = check(market.download(), market, yahoo=market.yahoo())

    assert outcome.failures == ()
    assert len(outcome.dividend_steps) == 1


# Rule 1.


def test_a_download_that_does_not_end_on_the_evaluation_day_fails():
    """Yesterday's close must not stand in for today's."""
    market = Market()

    outcome = check(market.download(119), market)

    assert {f.rule for f in outcome.failures} == {Rule.BASIC}
    assert f'the last bar is {market.days[118]}, not {market.days[119]}' in messages(
        outcome
    )
    assert f'no bar for the session {market.days[119]}' in messages(outcome)


def test_a_missing_session_and_an_extra_day_fail():
    """The days must be exactly the exchange's sessions."""
    market = Market()
    download = market.download()
    holiday = market.days[50]
    sessions = [day for day in market.days if day != holiday]
    gap = Download(
        download.trades.filter(pl.col('day') != market.days[60]),
        download.adjusted.filter(pl.col('day') != market.days[60]),
    )

    outcome = check_download(Evidence(gap, None, None, sessions, sessions[-1]), LIMITS)

    assert f'no bar for the session {market.days[60]}' in messages(outcome)
    assert f'a bar on a day that is no session {holiday}' in messages(outcome)


def test_the_two_series_must_have_the_same_days():
    """A day in one and not in the other."""
    market = Market()
    download = market.download()
    lopsided = Download(
        download.trades, download.adjusted.filter(pl.col('day') != market.days[10])
    )

    outcome = check(lopsided, market)

    assert 'the two series do not have the same days' in messages(outcome)


def test_many_missing_days_are_summarised():
    """Five are shown and the rest counted."""
    market = Market()
    download = market.download(100)

    outcome = check(download, market)

    counted = [m for m in messages(outcome) if m.endswith('more days')]
    assert counted == ['no bar for the session: 15 more days'] * 2


def test_an_empty_series_fails_without_further_checks():
    """Nothing can be compared."""
    market = Market()
    empty = market.download().trades.clear()

    outcome = check(Download(empty, empty), market)

    assert outcome.failures
    assert all(f.rule is Rule.BASIC for f in outcome.failures)


def test_days_out_of_order_or_repeated_fail():
    """A set of days would hide both."""
    market = Market()
    download = market.download()
    swapped = pl.concat(
        [
            download.trades.slice(1, 1),
            download.trades.slice(0, 1),
            download.trades.slice(2),
        ]
    )
    doubled = pl.concat([download.trades.slice(0, 5), download.trades.slice(4)])

    for broken in (swapped, doubled):
        outcome = check(Download(broken, download.adjusted), market)
        assert 'the days are not in increasing order' in messages(outcome)


def test_a_close_of_zero_fails():
    """Nothing divides by it."""
    market = Market()
    download = replace_close(market.download(), Series.TRADES, 119, '0')

    outcome = check(
        download, market, previous=market.download(100), yahoo=market.yahoo()
    )

    assert 'a close is missing or not above zero' in messages(outcome)
    assert outcome.verdict is Verdict.STOP


# Rule 2.


@pytest.mark.parametrize('series', [Series.TRADES, Series.ADJUSTED_LAST])
def test_a_jump_beyond_the_largest_daily_move_fails_on_either_series(series: Series):
    """A close a third higher than the one before it, and the fall back."""
    market = Market()
    download = replace_close(market.download(), series, 70, '1.34')

    outcome = check(download, market)

    jumps = [f for f in outcome.failures if f.rule is Rule.JUMP]
    assert [(f.series, f.day) for f in jumps] == [
        (series, market.days[70]),
        (series, market.days[71]),
    ]


def test_a_move_inside_the_limit_is_not_a_jump():
    """A fifth is allowed when a quarter is the limit."""
    market = Market()
    download = replace_close(market.download(), Series.TRADES, 119, '1.2')

    outcome = check(download, market)

    assert [f for f in outcome.failures if f.rule is Rule.JUMP] == []


# Rule 3.


def test_an_unchanged_history_matches_the_last_snapshot():
    """Twenty more sessions and nothing rewritten; a dividend from before is old news."""
    market = Market()
    market.dividends = {market.days[30]: Decimal('0.004')}

    outcome = check(
        market.download(), market, previous=market.download(100), yahoo=market.yahoo()
    )

    assert outcome.failures == ()
    assert outcome.warnings == ()
    assert outcome.needs_owner == ()
    assert (outcome.rescale, outcome.compared_days) == (None, 99)


def test_a_new_dividend_rescales_adjusted_last_and_is_explained_by_its_step():
    """Every earlier adjusted close shrinks by the yield; TRADES does not move."""
    market = Market()
    previous = market.download(100)
    market.dividends = {market.days[110]: Decimal('0.004')}

    outcome = check(market.download(), market, previous=previous, yahoo=market.yahoo())

    assert outcome.failures == ()
    assert outcome.needs_owner == ()
    assert outcome.verdict is Verdict.PROCEED
    assert [step.day for step in outcome.dividend_steps] == [market.days[110]]
    assert outcome.adjusted_factor is not None
    assert round(outcome.adjusted_factor, 6) == 0.996


def test_a_new_dividend_that_yfinance_does_not_confirm_waits_for_the_owner():
    """A history scaled down before some day looks exactly like a dividend on that day."""
    market = Market()
    previous = market.download(100)
    market.dividends = {market.days[110]: Decimal('0.004')}

    silent = check(market.download(), market, previous=previous)
    denied = check(
        market.download(),
        market,
        previous=previous,
        yahoo=market.yahoo(dividend_days=frozenset()),
    )

    assert silent.failures == ()
    assert [(f.rule, f.day) for f in silent.needs_owner] == [
        (Rule.DIVIDEND_STEP, market.days[110])
    ]
    assert silent.verdict is Verdict.ASK_OWNER
    assert denied.verdict is Verdict.STOP


def test_an_old_dividend_needs_no_confirmation():
    """Steps from before the last snapshot were compared with it."""
    market = Market()
    market.dividends = {market.days[30]: Decimal('0.004')}

    outcome = check(market.download(), market, previous=market.download(100))

    assert outcome.needs_owner == ()
    assert outcome.verdict is Verdict.PROCEED


def test_adjusted_last_rescaled_beyond_what_the_dividend_explains_fails():
    """A real step does not excuse a history that is also 10% lower."""
    market = Market()
    previous = market.download(100)
    market.dividends = {market.days[110]: Decimal('0.004')}
    new = market.download()
    scaled = frame(
        market.days,
        [c * Decimal('0.9') for c in new.adjusted.get_column('close').to_list()],
    )
    wrong = Download(new.trades, scaled)

    outcome = check(wrong, market, previous=previous)

    assert any(
        'the split and the new dividends explain' in m for m in messages(outcome)
    )


def test_one_changed_bar_in_the_old_history_fails():
    """A tenth of a percent on one day is found."""
    market = Market()
    new = replace_close(market.download(), Series.TRADES, 40, '1.001')

    outcome = check(new, market, previous=market.download(100))

    found = [
        f
        for f in outcome.failures
        if f.rule is Rule.LAST_SNAPSHOT and f.day == market.days[40]
    ]
    assert len(found) == 1
    assert found[0].series is Series.TRADES


def test_a_bar_gone_from_the_history_fails_but_a_later_start_does_not():
    """The new download may begin later; it may not have holes."""
    market = Market()
    previous = market.download(100)
    new = market.download()
    later_start = Download(new.trades.slice(10), new.adjusted.slice(10))

    outcome = check_download(
        Evidence(later_start, previous, None, market.days[10:], market.days[-1]), LIMITS
    )

    assert outcome.failures == ()
    assert outcome.compared_days == 89


def test_a_hole_where_the_last_snapshot_had_a_bar_fails():
    """Day 40 was there last time and is not now."""
    market = Market()
    new = market.download()
    holed = Download(
        new.trades.filter(pl.col('day') != market.days[40]),
        new.adjusted.filter(pl.col('day') != market.days[40]),
    )

    outcome = check(holed, market, previous=market.download(100))

    gone = [f for f in outcome.failures if f.rule is Rule.LAST_SNAPSHOT]
    assert [(f.series, f.day) for f in gone] == [
        (Series.TRADES, market.days[40]),
        (Series.ADJUSTED_LAST, market.days[40]),
    ]
    assert all('is gone from the history' in f.message for f in gone)


def test_too_few_common_days_fail():
    """A comparison over a handful of days proves little."""
    market = Market()

    outcome = check(market.download(), market, previous=market.download(15))

    assert 'only 14 common days with the last snapshot, below 20' in messages(outcome)


def test_a_change_in_the_last_snapshots_last_bar_is_only_a_warning():
    """It may not have been final when it was downloaded."""
    market = Market()
    previous = replace_close(market.download(100), Series.TRADES, 99, '1.002')

    outcome = check(market.download(), market, previous=previous, yahoo=market.yahoo())

    assert outcome.failures == ()
    assert [(w.series, w.day) for w in outcome.warnings] == [
        (Series.TRADES, market.days[99])
    ]


# Splits.


def test_a_split_that_yfinance_confirms_passes():
    """Two for one: every price halves in both series."""
    market = Market()
    previous = market.download(100)
    market.split_factor = Decimal('0.5')
    yahoo = market.yahoo(split_factors={market.days[105]: Decimal('0.5')})

    outcome = check(market.download(), market, previous=previous, yahoo=yahoo)

    assert outcome.failures == ()
    assert outcome.needs_owner == ()
    assert outcome.rescale is not None
    assert (
        round(outcome.rescale.factor, 6),
        outcome.rescale.confirmed_by_yfinance,
    ) == (0.5, True)


@pytest.mark.parametrize('answer', ['none', 'no split'])
def test_a_split_that_yfinance_does_not_confirm_waits_for_the_owner(answer: str):
    """Without check 3 a wrong rescale would double or halve the share counts."""
    market = Market()
    previous = market.download(100)
    market.split_factor = Decimal('0.5')
    yahoo = None if answer == 'none' else market.yahoo()

    outcome = check(market.download(), market, previous=previous, yahoo=yahoo)

    assert [f for f in outcome.failures if f.rule is not Rule.YFINANCE] == []
    assert [(f.rule, f.series) for f in outcome.needs_owner] == [
        (Rule.LAST_SNAPSHOT, Series.TRADES)
    ]
    assert outcome.rescale is not None
    assert not outcome.rescale.confirmed_by_yfinance


def test_a_split_that_yfinance_reports_and_the_download_lacks_fails():
    """Yahoo and IB disagree about the history."""
    market = Market()
    yahoo = market.yahoo(split_factors={market.days[105]: Decimal('0.5')})

    outcome = check(
        market.download(), market, previous=market.download(100), yahoo=yahoo
    )

    assert any('yfinance reports splits of 0.5' in m for m in messages(outcome))


def test_a_split_that_yfinance_reports_with_another_ratio_fails():
    """A disagreement is not something for the owner to wave through."""
    market = Market()
    previous = market.download(100)
    market.split_factor = Decimal('0.5')
    yahoo = market.yahoo(split_factors={market.days[105]: Decimal('0.25')})

    outcome = check(market.download(), market, previous=previous, yahoo=yahoo)

    assert outcome.needs_owner == ()
    assert any('yfinance reports splits of 0.25' in m for m in messages(outcome))


def test_a_split_before_the_last_snapshot_is_old_news():
    """Only splits since the last snapshot are looked at."""
    market = Market()
    yahoo = market.yahoo(split_factors={market.days[50]: Decimal('0.5')})

    outcome = check(
        market.download(), market, previous=market.download(100), yahoo=yahoo
    )

    assert outcome.failures == ()


# Rule 4.


def test_a_dividend_step_above_the_largest_yield_fails():
    """Three percent in one step, with a limit of two."""
    market = Market()
    market.dividends = {market.days[60]: Decimal('0.03')}

    outcome = check(market.download(), market)

    steps = [f for f in outcome.failures if f.rule is Rule.DIVIDEND_STEP]
    assert [(f.day, f.message[:35]) for f in steps] == [
        (market.days[60], 'the step implies a yield of 3.0000%')
    ]


def test_a_ratio_that_falls_fails():
    """Adjusted prices only ever approach the traded ones."""
    market = Market()
    download = market.download()
    closes: list[Decimal] = download.adjusted.get_column('close').to_list()
    lowered = frame(
        market.days,
        [c * Decimal('0.999') if n >= 80 else c for n, c in enumerate(closes)],
    )

    outcome = check(Download(download.trades, lowered), market)

    falls = [f for f in outcome.failures if f.rule is Rule.DIVIDEND_STEP]
    assert [f.day for f in falls] == [market.days[80]]
    assert 'fell by' in falls[0].message


def test_a_step_on_the_evaluation_day_needs_confirming():
    """A wrong TRADES close on that day looks the same, and it sets the share counts."""
    market = Market()
    market.dividends = {market.days[-1]: Decimal('0.004')}

    unconfirmed = check(market.download(), market)
    confirmed = check(market.download(), market, yahoo=market.yahoo())
    denied = check(
        market.download(), market, yahoo=market.yahoo(dividend_days=frozenset())
    )

    assert [(f.rule, f.day) for f in unconfirmed.needs_owner] == [
        (Rule.DIVIDEND_STEP, market.days[-1])
    ]
    assert confirmed.needs_owner == ()
    assert confirmed.failures == ()
    assert [f.rule for f in denied.needs_owner] == [Rule.DIVIDEND_STEP]
    assert any('is in the download but not yfinance' in m for m in messages(denied))


def test_a_wrong_trades_close_on_the_evaluation_day_does_not_pass_quietly():
    """Two percent too low: it reads as a dividend, which nobody confirms."""
    market = Market()
    download = replace_close(market.download(), Series.TRADES, 119, '0.98')

    outcome = check(
        download, market, previous=market.download(100), yahoo=market.yahoo()
    )

    assert [f.rule for f in outcome.needs_owner] == [Rule.DIVIDEND_STEP]
    assert any(f.rule is Rule.YFINANCE for f in outcome.failures)


# Rule 5.


def test_no_answer_from_yfinance_is_a_warning():
    """The run continues (O4)."""
    market = Market()

    outcome = check(market.download(), market, previous=market.download(100))

    assert outcome.failures == ()
    assert [w.message for w in outcome.warnings] == ['yfinance gave no answer']


def test_a_yfinance_answer_without_the_evaluation_day_is_not_used():
    """It could not confirm the close that sets the share counts."""
    market = Market()
    stale = market.yahoo(110, closes={day: Decimal(1) for day in market.days[:110]})

    outcome = check(
        market.download(), market, previous=market.download(100), yahoo=stale
    )

    assert outcome.failures == ()
    assert [w.rule for w in outcome.warnings] == [Rule.YFINANCE]
    assert 'lacks 10 of the days needed' in outcome.warnings[0].message


def test_a_close_that_differs_from_yfinance_fails():
    """Beyond the price tolerance, on the evaluation day."""
    market = Market()
    yahoo = market.yahoo()
    closes = dict(yahoo.closes)
    closes[market.days[-1]] *= Decimal('1.002')
    within = dict(yahoo.closes)
    within[market.days[-1]] *= Decimal('1.0005')

    outcome = check(market.download(), market, yahoo=market.yahoo(closes=closes))

    assert [(f.rule, f.day) for f in outcome.failures] == [
        (Rule.YFINANCE, market.days[-1])
    ]
    assert (
        check(market.download(), market, yahoo=market.yahoo(closes=within)).failures
        == ()
    )


@pytest.mark.parametrize('bad', ['NaN', '0', '-5', 'Infinity'])
def test_a_yfinance_close_that_is_not_a_positive_number_fails(bad: str):
    """NaN compares false with everything and must not slip through."""
    market = Market()
    closes = dict(market.yahoo().closes)
    closes[market.days[-1]] = Decimal(bad)

    outcome = check(market.download(), market, yahoo=market.yahoo(closes=closes))

    assert [(f.rule, f.day) for f in outcome.failures] == [
        (Rule.YFINANCE, market.days[-1])
    ]


def test_a_yfinance_split_factor_of_zero_fails_and_does_not_crash():
    """A broken answer is a difference, not an exception."""
    market = Market()
    yahoo = market.yahoo(split_factors={market.days[105]: Decimal(0)})

    outcome = check(
        market.download(), market, previous=market.download(100), yahoo=yahoo
    )

    assert any('yfinance reports splits of' in m for m in messages(outcome))


def test_dividend_dates_must_agree_with_yfinance():
    """One that only yfinance has, and one that only the download has."""
    market = Market()
    market.dividends = {market.days[30]: Decimal('0.004')}
    yahoo = market.yahoo(dividend_days=frozenset({market.days[45]}))

    outcome = check(market.download(), market, yahoo=yahoo)

    assert sorted(messages(outcome)) == sorted(
        [
            f'a dividend on {market.days[30]} is in the download but not yfinance',
            f'a dividend on {market.days[45]} is in yfinance but not the download',
        ]
    )


# The outcome and the limits.


def test_every_failure_is_reported_together():
    """A jump, a gap and a yfinance difference in one download."""
    market = Market()
    download = replace_close(market.download(), Series.ADJUSTED_LAST, 70, '1.5')
    gap = Download(
        download.trades.filter(pl.col('day') != market.days[20]),
        download.adjusted.filter(pl.col('day') != market.days[20]),
    )
    closes = dict(market.yahoo().closes)
    closes[market.days[5]] *= 2

    outcome = check(gap, market, yahoo=market.yahoo(closes=closes))

    assert {Rule.BASIC, Rule.JUMP, Rule.YFINANCE} <= {f.rule for f in outcome.failures}


@pytest.mark.parametrize(
    'changes',
    [
        {'largest_daily_move': Decimal(0)},
        {'largest_daily_move': 0.25},
        {'largest_daily_move': Decimal(1)},
        {'rescale_tolerance': Decimal(1)},
        {'rescale_tolerance': Decimal(0)},
        {'smallest_overlap': 0},
        {'smallest_overlap': 20.0},
        {'largest_dividend_yield': Decimal('-0.01')},
        {'price_tolerance': None},
    ],
)
def test_limits_must_be_usable(changes: dict[str, Any]):
    """No limit has a default, and none may be zero."""
    facts: dict[str, Any] = {
        'largest_daily_move': Decimal('0.25'),
        'rescale_tolerance': Decimal('0.00001'),
        'smallest_overlap': 20,
        'largest_dividend_yield': Decimal('0.02'),
        'price_tolerance': Decimal('0.001'),
    }
    facts.update(changes)
    market = Market()

    with pytest.raises((TypeError, ValueError)):
        check(market.download(), market, limits=CheckLimits(**facts))


def flat(days: list[date], prices: list[str]) -> Download:
    """Return a download whose two series are the same closes."""
    bars = [
        Bar(day, *([Decimal(price)] * 4))
        for day, price in zip(days, prices, strict=True)
    ]
    return Download(snapshot_frame(bars), snapshot_frame(bars))


THREE_DAYS = [date(2020, 12, day) for day in (28, 29, 30)]


def test_a_move_of_exactly_the_limit_is_allowed():
    """Rule 2 refuses a move above the limit; 100 to 110 is 10%, not more."""
    limits = dataclasses.replace(LIMITS, largest_daily_move=Decimal('0.10'))
    evidence = Evidence(
        flat(THREE_DAYS, ['100', '100', '110']), None, None, THREE_DAYS, THREE_DAYS[-1]
    )

    assert [
        failure.message
        for failure in check_download(evidence, limits).failures
        if failure.rule is Rule.JUMP
    ] == []


def test_a_move_a_hair_above_the_limit_is_refused():
    """The comparison is exact on the other side too."""
    limits = dataclasses.replace(LIMITS, largest_daily_move=Decimal('0.10'))
    evidence = Evidence(
        flat(THREE_DAYS, ['100', '100', '110.01']),
        None,
        None,
        THREE_DAYS,
        THREE_DAYS[-1],
    )

    assert any(
        failure.rule is Rule.JUMP
        for failure in check_download(evidence, limits).failures
    )


def test_a_dividend_yfinance_reports_on_the_only_new_day_is_not_passed_over():
    """Yahoo covers the one day that matters; the download shows no step on it."""
    limits = dataclasses.replace(LIMITS, smallest_overlap=1)
    last = THREE_DAYS[-1]
    yahoo = Yahoo({last: Decimal(100)}, frozenset([last]), {})
    evidence = Evidence(
        flat(THREE_DAYS, ['100'] * 3),
        flat(THREE_DAYS[:2], ['100'] * 2),
        yahoo,
        THREE_DAYS,
        last,
    )

    assert f'a dividend on {last} is in yfinance but not the download' in [
        failure.message for failure in check_download(evidence, limits).failures
    ]


def test_a_move_above_the_limit_by_less_than_a_division_keeps_is_refused():
    """The quotient rounds onto the limit; the move is above it all the same."""
    limits = dataclasses.replace(LIMITS, largest_daily_move=Decimal('0.100000000001'))
    before, after = '3000099999.999999', '3300110000.002999'
    evidence = Evidence(
        flat(THREE_DAYS, [before, before, after]),
        None,
        None,
        THREE_DAYS,
        THREE_DAYS[-1],
    )

    assert any(
        failure.rule is Rule.JUMP
        for failure in check_download(evidence, limits).failures
    )


def test_a_close_that_is_missing_is_reported_and_does_not_end_the_check():
    """Rule 1 names the missing price; the jump rule passes over its two pairs."""
    whole = flat(THREE_DAYS, ['100'] * 3).trades
    holed = whole.with_columns(
        pl.when(pl.col('day') == THREE_DAYS[1])
        .then(None)
        .otherwise(pl.col('close'))
        .alias('close')
    )
    evidence = Evidence(Download(holed, whole), None, None, THREE_DAYS, THREE_DAYS[-1])

    assert check_download(evidence, LIMITS).verdict is Verdict.STOP


def test_a_day_yfinance_lacks_says_nothing_about_a_dividend_on_it():
    """The download shows a step on the middle day; yfinance has the two around it."""
    closes = flat(THREE_DAYS, ['100'] * 3).trades
    adjusted = flat(THREE_DAYS, ['99', '100', '100']).trades
    yahoo = Yahoo(
        {THREE_DAYS[0]: Decimal(100), THREE_DAYS[2]: Decimal(100)}, frozenset(), {}
    )
    evidence = Evidence(
        Download(closes, adjusted), None, yahoo, THREE_DAYS, THREE_DAYS[-1]
    )

    assert not [
        failure
        for failure in check_download(evidence, LIMITS).failures
        if failure.rule is Rule.YFINANCE
    ]


def test_a_jump_is_reported_under_a_callers_exact_context():
    """3 to 4 is no finite decimal fraction; the finding needs no division."""
    limits = dataclasses.replace(LIMITS, largest_daily_move=Decimal('0.25'))
    evidence = Evidence(
        flat(THREE_DAYS, ['3', '3', '4']), None, None, THREE_DAYS, THREE_DAYS[-1]
    )

    with decimal.localcontext(EXACT):
        outcome = check_download(evidence, limits)

    assert any(
        failure.rule is Rule.JUMP and 'from 3.000000 to 4.000000' in failure.message
        for failure in outcome.failures
    )


# An instrument whose dividends nothing uses.


def without_dividends(
    new: Download, market: Market, *, previous: Download | None, yahoo: Yahoo | None
) -> CheckOutcome:
    """Run the checks for an instrument that gives no signal."""
    return check_download(
        Evidence(new, previous, yahoo, market.days, market.days[-1]),
        LIMITS,
        dividends_used=False,
    )


@pytest.mark.parametrize('answered', [True, False])
def test_a_dividend_yfinance_lacks_only_warns_when_dividends_are_not_used(
    answered: bool,  # noqa: FBT001 - a parameter of the test
):
    """The same evidence stops an instrument that gives the signal, or asks the owner."""
    market = Market()
    market.dividends = {market.days[-1]: Decimal('0.004')}
    new, previous = market.download(), market.download(119)
    yahoo = market.yahoo(dividend_days=frozenset()) if answered else None

    strict = check(new, market, previous=previous, yahoo=yahoo)
    assert strict.verdict is (Verdict.STOP if answered else Verdict.ASK_OWNER)

    outcome = without_dividends(new, market, previous=previous, yahoo=yahoo)
    assert outcome.verdict is Verdict.PROCEED
    assert any('dividend' in warning.message for warning in outcome.warnings)


def test_a_dividend_ib_applies_late_only_warns_when_dividends_are_not_used():
    """The step shows up on a day the last snapshot already had, without one."""
    market = Market()
    previous = market.download(118)
    market.dividends = {market.days[115]: Decimal('0.004')}
    new = market.download()

    strict = check(new, market, previous=previous, yahoo=market.yahoo())
    assert strict.verdict is Verdict.STOP

    outcome = without_dividends(new, market, previous=previous, yahoo=market.yahoo())
    assert outcome.verdict is Verdict.PROCEED


@pytest.mark.parametrize('series', [Series.TRADES, Series.ADJUSTED_LAST])
def test_a_wrong_close_stops_the_run_whether_or_not_dividends_are_used(series: Series):
    """A close too high makes the ratio fall, or differs from yfinance's."""
    market = Market()
    factor = '1.01' if series is Series.TRADES else '0.99'
    new = replace_close(market.download(), series, -1, factor)

    outcome = without_dividends(new, market, previous=None, yahoo=market.yahoo())

    assert outcome.verdict is Verdict.STOP


def test_an_implausible_step_stops_the_run_whether_or_not_dividends_are_used():
    """A TRADES close far too low looks like a large dividend."""
    market = Market()
    new = replace_close(market.download(), Series.TRADES, -1, '0.9')

    outcome = without_dividends(new, market, previous=None, yahoo=None)

    assert outcome.verdict is Verdict.STOP


@pytest.mark.parametrize('factor', ['1', '0.97'])
def test_an_incomplete_answer_still_confirms_or_refutes_the_last_close(factor: str):
    """An answer lacks a day in between, so its dividends do not count; its prices do.

    A `TRADES` close 3% too low otherwise looks like a dividend nobody confirmed.
    """
    market = Market()
    previous = market.download(118)
    new = market.download()
    for n in (-2, -1):
        new = replace_close(new, Series.TRADES, n, factor)
    whole = market.yahoo()
    partial = market.yahoo(
        closes={day: c for day, c in whole.closes.items() if day != market.days[-2]}
    )
    limits = dataclasses.replace(LIMITS, largest_dividend_yield=Decimal('0.05'))

    outcome = check_download(
        Evidence(new, previous, partial, market.days, market.days[-1]),
        limits,
        dividends_used=False,
    )

    assert outcome.yahoo_close == whole.closes[market.days[-1]]
    assert outcome.verdict is (Verdict.PROCEED if factor == '1' else Verdict.STOP)

    unanswered = check_download(
        Evidence(new, previous, None, market.days, market.days[-1]),
        limits,
        dividends_used=False,
    )
    assert unanswered.verdict is Verdict.PROCEED
    assert unanswered.yahoo_close is None
    price = price_to_buy_at(new, unanswered, Decimal('0.001'), dividends_used=False)
    assert price == max(row[0] for row in new.trades.select('close').rows())
    assert price >= market.raw(118)[-1]


@pytest.mark.parametrize('dividends_used', [True, False])
@pytest.mark.parametrize(
    ('adjusted', 'theirs', 'expected'),
    [
        ('1', '1', '1'),
        ('1.0005', '0.9996', '1'),
        ('1.0009', '0.9991', '1.0009'),
        ('1.02', '1', '1.02'),
        ('1', '1.03', '1.03'),
        ('0.98', '1', '1'),
    ],
)
def test_a_contradicted_price_buys_at_the_highest(
    adjusted: str, theirs: str, expected: str, *, dividends_used: bool
):
    """The highest and the lowest agree or not; if not, the highest is safe to buy at."""
    market = Market()
    new = replace_close(market.download(), Series.ADJUSTED_LAST, -1, adjusted)
    last = market.raw(120)[-1]
    outcome = dataclasses.replace(
        check(market.download(), market), yahoo_close=last * Decimal(theirs)
    )

    price = price_to_buy_at(
        new, outcome, Decimal('0.001'), dividends_used=dividends_used
    )

    # The series rises to its end but for a wobble of a few dollars.
    highest = max(market.raw(120))
    if expected != '1' and not dividends_used:
        assert price == max(highest, last * Decimal(expected))
    elif adjusted == '0.98' and not dividends_used:
        assert price == highest
    else:
        assert price == last * Decimal(expected)


@pytest.mark.parametrize('dividends_used', [True, False])
def test_a_long_price_is_rounded_up_to_the_places_the_program_has(
    *, dividends_used: bool
):
    """Rounded down it would be below what the source said, and buy too much."""
    market = Market()
    new = market.download()
    theirs = Decimal('600.12345678901234')
    outcome = dataclasses.replace(check(new, market), yahoo_close=theirs)

    price = price_to_buy_at(
        new, outcome, Decimal('0.001'), dividends_used=dividends_used
    )

    assert price == Decimal('600.123456789013')
    assert price > theirs


@pytest.mark.parametrize('theirs', ['0', '-1', 'NaN', 'Infinity'])
def test_an_unusable_price_is_told_from_a_different_one(theirs: str):
    """Both stop the run; one asks to look at the feed, the other at the price."""
    market = Market()
    closes = dict(market.yahoo().closes)
    day = market.days[-1]

    for bad, unusable in ((Decimal(theirs), True), (Decimal(1), False)):
        outcome = without_dividends(
            market.download(),
            market,
            previous=None,
            yahoo=market.yahoo(closes=closes | {day: bad}),
        )
        assert outcome.verdict is Verdict.STOP
        (message,) = messages(outcome)
        assert ('no usable price' in message) is unusable
        assert ('the tolerance is' in message) is not unusable
