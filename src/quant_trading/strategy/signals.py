"""Signals computed from closing prices.

Design D14: the MVP holds SPY while its close is above its 210-day moving
average, and cash otherwise. It is there to exercise the system, not as a
recommendation.
"""

import decimal
import itertools
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
lazy from collections.abc import Sequence

from quant_trading.common.checks import EXACT, require_amount, require_shares

_REPORT = decimal.Context(prec=28)


@dataclass(frozen=True, slots=True)
class MovingAverageSignal:
    """Whether a close is above its simple moving average."""

    evaluation_day: date
    close: Decimal
    """The evaluation day's close."""
    average: Decimal
    """The mean of the last `window` closes, the evaluation day's included.

    Rounded to 28 digits for the report. The decision does not use it.
    """
    window: int
    above: bool
    """The close is strictly above the average, decided without rounding."""


def moving_average_signal(
    closes: Sequence[tuple[date, Decimal]], *, evaluation_day: date, window: int
) -> MovingAverageSignal:
    """Compare the evaluation day's close with its simple moving average.

    `closes` holds one `(day, close)` per session, in order. The last one
    must be the evaluation day's, so that a series that is a day behind, or
    ahead, is refused. The average is over the last `window` closes; with
    fewer the signal is undefined and the call is refused. A close equal to
    the average is not above it.

    Whether a session is missing from the series is for the data checks, which
    know the calendar.
    """
    require_shares('window', window, minimum=1)
    if len(closes) < window:
        message = f'a {window}-day average needs {window} closes, got {len(closes)}'
        raise ValueError(message)
    recent = closes[-window:]
    for day in (evaluation_day, *(day for day, _ in recent)):
        if type(day) is not date:
            message = f'a day must be a date, got {day!r}'
            raise TypeError(message)
    for (earlier, _), (later, _) in itertools.pairwise(recent):
        if not earlier < later:
            message = f'closes are not in order of day at {later}'
            raise ValueError(message)
    last_day, close = recent[-1]
    if last_day != evaluation_day:
        message = (
            f'the series ends on {last_day}, not on the evaluation day {evaluation_day}'
        )
        raise ValueError(message)
    prices = [
        require_amount(f'close for {day}', price, above_zero=True)
        for day, price in recent
    ]

    with decimal.localcontext(EXACT):
        total = sum(prices, Decimal(0))
        above = close * window > total
    return MovingAverageSignal(
        evaluation_day=evaluation_day,
        close=close,
        average=_REPORT.divide(total, Decimal(window)),
        window=window,
        above=above,
    )
