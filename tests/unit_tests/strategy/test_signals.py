"""The moving-average signal of design D14."""

import decimal
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.strategy.signals import MovingAverageSignal, moving_average_signal

START = date(2026, 1, 5)


def series(*closes: Any) -> list[tuple[date, Any]]:
    """Give closes consecutive days from the start day."""
    return [(START + timedelta(days=n), close) for n, close in enumerate(closes)]


def signal(*closes: Any, window: int) -> MovingAverageSignal:
    """Compute the signal with the last close as the evaluation day's."""
    data = series(*closes)
    return moving_average_signal(data, evaluation_day=data[-1][0], window=window)


def test_a_close_above_its_average_is_a_signal_to_hold():
    """Hold SPY while its close is above the average."""
    result = signal(
        Decimal(10), Decimal(11), Decimal(12), Decimal(13), Decimal(14), window=3
    )

    assert result == MovingAverageSignal(
        evaluation_day=START + timedelta(days=4),
        close=Decimal(14),
        average=Decimal(13),
        window=3,
        above=True,
    )


def test_a_close_below_its_average_is_not():
    """Otherwise cash."""
    assert not signal(Decimal(14), Decimal(13), Decimal(12), window=3).above


def test_a_close_equal_to_its_average_is_not_above_it():
    """The rule is strictly above."""
    assert not signal(Decimal(10), Decimal(10), Decimal(10), window=3).above


def test_the_average_includes_the_evaluation_days_close():
    """Over the last three closes 9, 9, 12 the average is 10; without the last it would be 9."""
    result = signal(Decimal(50), Decimal(9), Decimal(9), Decimal(12), window=3)

    assert result.average == Decimal(10)
    assert result.above


def test_only_the_last_window_of_closes_counts():
    """Older closes do not move the average."""
    assert signal(Decimal(1000), Decimal(10), Decimal(11), window=2).above
    assert not signal(Decimal(1), Decimal(11), Decimal(10), window=2).above


def test_the_decision_is_exact_where_the_rounded_average_is_not():
    """Three closes whose mean is 0.333...: the last one is above it by one part in 10^12."""
    below, last = Decimal('0.333333333333'), Decimal('0.333333333334')

    result = signal(below, below, last, window=3)

    assert result.above
    assert not signal(last, last, below, window=3).above


def test_the_decision_does_not_depend_on_the_callers_decimal_context():
    """With two digits of precision the sum of these closes would be rounded."""
    closes = [Decimal('100.01'), Decimal('100.02'), Decimal('100.02')]
    normal = signal(*closes, window=3)

    with decimal.localcontext(decimal.Context(prec=2, traps=[])):
        rounded = signal(*closes, window=3)

    assert normal.above
    assert rounded == normal


def test_a_window_of_one_is_never_above_itself():
    """A close is its own average."""
    assert not signal(Decimal(5), window=1).above


def test_the_210_day_rule_needs_210_closes():
    """Before that the signal is undefined."""
    closes = [Decimal(100)] * 209

    with pytest.raises(ValueError, match='210-day average needs 210 closes, got 209'):
        signal(*closes, window=210)

    assert not signal(*closes, Decimal(100), window=210).above
    assert signal(*closes, Decimal(101), window=210).above


def test_a_series_that_ends_before_the_evaluation_day_is_refused():
    """Yesterday's close must not stand in for today's."""
    data = series(Decimal(10), Decimal(11), Decimal(12))

    with pytest.raises(
        ValueError,
        match='series ends on 2026-01-07, not on the evaluation day 2026-01-08',
    ):
        moving_average_signal(data, evaluation_day=date(2026, 1, 8), window=3)


def test_a_series_that_runs_past_the_evaluation_day_is_refused():
    """A close from after the evaluation day must not be used."""
    data = series(Decimal(10), Decimal(11), Decimal(12))

    with pytest.raises(ValueError, match='not on the evaluation day 2026-01-06'):
        moving_average_signal(data, evaluation_day=date(2026, 1, 6), window=3)


def test_closes_out_of_order_are_refused():
    """Also a day given twice."""
    a, b, c = START, START + timedelta(days=1), START + timedelta(days=2)

    with pytest.raises(ValueError, match='not in order of day'):
        moving_average_signal(
            [(b, Decimal(10)), (a, Decimal(11)), (c, Decimal(12))],
            evaluation_day=c,
            window=3,
        )
    with pytest.raises(ValueError, match='not in order of day'):
        moving_average_signal(
            [(a, Decimal(10)), (c, Decimal(11)), (c, Decimal(12))],
            evaluation_day=c,
            window=3,
        )


@pytest.mark.parametrize(
    'bad',
    [
        100.0,
        100,
        '100',
        None,
        Decimal(0),
        Decimal(-1),
        Decimal('NaN'),
        Decimal('Infinity'),
        Decimal('1E+18'),
    ],
)
def test_a_close_must_be_a_usable_price(bad: Any):
    """IB reports prices as floats; they are converted before the signal sees them."""
    with pytest.raises((TypeError, ValueError), match='close for'):
        signal(Decimal(10), bad, Decimal(12), window=3)


@pytest.mark.parametrize(
    'bad', ['2026-01-06', 20260106, None, datetime(2026, 1, 6, 16, 0, tzinfo=UTC)]
)
def test_a_day_must_be_a_date(bad: Any):
    """A datetime is refused too: two of them on one day would pass as two sessions."""
    data: list[tuple[Any, Decimal]] = [
        (START, Decimal(10)),
        (bad, Decimal(11)),
        (date(2026, 1, 7), Decimal(12)),
    ]

    with pytest.raises(TypeError, match='a day must be a date'):
        moving_average_signal(data, evaluation_day=date(2026, 1, 7), window=3)
    with pytest.raises(TypeError, match='a day must be a date'):
        moving_average_signal(
            series(Decimal(10), Decimal(11)), evaluation_day=bad, window=2
        )


def test_a_bad_close_outside_the_window_is_not_read():
    """Only the closes that enter the average are checked."""
    assert signal(None, Decimal(10), Decimal(12), window=2).above


@pytest.mark.parametrize('bad', [0, -1, 2.0, True, None])
def test_the_window_must_be_a_whole_number_of_at_least_one(bad: Any):
    """A window is a count of sessions."""
    with pytest.raises((TypeError, ValueError), match='window'):
        signal(Decimal(10), Decimal(11), window=bad)
