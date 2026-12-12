"""Paper command: what IB's two daily series of SPY look like (design sections 4.6 and 9).

Run `python -m tests.paper_tests.history daily`. Run it again on a later day,
and once more after SPY's next ex-dividend date: the answers that matter are
how the series change between downloads.
"""

import itertools
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from tests.paper_tests import gateway
from tests.paper_tests.common import Fact, PaperOnlyError, checked_facts, write_result

FIELDS = frozenset(
    {
        'trades_bars',
        'adjusted_bars',
        'same_days',
        'first_day',
        'last_day',
        'last_day_is_today_in_new_york',
        'trades_most_decimals',
        'adjusted_most_decimals',
        'last_ratio_is_one',
        'ratio_steps',
        'ratio_falls',
        'first_ratio_millionths',
        'step_threshold_millionths',
    }
)
_SMALLEST_STEP = 1e-5

Bars = Sequence[tuple[date, Decimal]]


def decimals(value: Decimal) -> int:
    """Return how many decimal places a price is given with, trailing zeros left out."""
    exponent = value.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def step_threshold(trades: Bars, adjusted: Bars) -> float:
    """Return the smallest ratio change that is not rounding, given the decimals IB sent.

    A price given with d places can be off by half a unit of the last place,
    so the ratio of two prices wobbles by about that over the lowest price,
    once for each series, on each of two days.
    """
    noise = 0.0
    for bars in (trades, adjusted):
        if bars:
            unit = 10.0 ** -max(decimals(close) for _, close in bars)
            noise += unit / float(min(close for _, close in bars))
    return max(_SMALLEST_STEP, 2 * noise)


def describe(
    trades: Bars, adjusted: Bars, *, today_in_new_york: date
) -> dict[str, Fact]:
    """Describe both series: their days, their decimals and the ratio between them.

    Only counts, dates and yes-or-no answers come out; the prices themselves
    stay with the owner.
    """
    traded = dict(trades)
    ratios = [float(close / traded[day]) for day, close in adjusted if traded.get(day)]
    changes = [later / earlier - 1 for earlier, later in itertools.pairwise(ratios)]
    step = step_threshold(trades, adjusted)
    return {
        'trades_bars': len(trades),
        'adjusted_bars': len(adjusted),
        'same_days': [day for day, _ in trades] == [day for day, _ in adjusted],
        'first_day': trades[0][0].isoformat() if trades else None,
        'last_day': trades[-1][0].isoformat() if trades else None,
        'last_day_is_today_in_new_york': bool(trades)
        and trades[-1][0] == today_in_new_york,
        'trades_most_decimals': max(
            (decimals(close) for _, close in trades), default=0
        ),
        'adjusted_most_decimals': max(
            (decimals(close) for _, close in adjusted), default=0
        ),
        'last_ratio_is_one': bool(ratios) and abs(ratios[-1] - 1) <= step,
        'ratio_steps': sum(change > step for change in changes),
        'ratio_falls': sum(change < -step for change in changes),
        'step_threshold_millionths': round(step * 1_000_000),
        'first_ratio_millionths': round(ratios[0] * 1_000_000) if ratios else None,
    }


def main(argv: list[str]) -> None:
    """Run the one stage of this command."""
    gateway.stage(frozenset({'daily'}), argv)
    from zoneinfo import ZoneInfo

    from ib_async import Stock

    try:
        settings = gateway.load_settings()
        with gateway.paper_gateway(settings) as (ib, _):
            contract = Stock('SPY', 'SMART', 'USD')
            series: dict[str, Bars] = {}
            for what in ('TRADES', 'ADJUSTED_LAST'):
                bars = ib.reqHistoricalData(
                    contract,
                    endDateTime='',
                    durationStr='2 Y',
                    barSizeSetting='1 day',
                    whatToShow=what,
                    useRTH=True,
                )
                series[what] = [
                    (bar.date, bar.close)
                    for bar in bars
                    if type(bar.date) is date
                    and bar.close is not None
                    and bar.close > 0
                ]
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    if not series['TRADES'] or not series['ADJUSTED_LAST']:
        gateway.stop('IB returned no bars for at least one series; nothing is reported')
        return
    now = datetime.now(UTC)
    facts = describe(
        series['TRADES'],
        series['ADJUSTED_LAST'],
        today_in_new_york=now.astimezone(ZoneInfo('America/New_York')).date(),
    )
    write_result(
        'history',
        'daily',
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.history', *sys.argv[1:]])
