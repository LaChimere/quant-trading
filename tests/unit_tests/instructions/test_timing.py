"""When closing orders go out: for the auction first, then at the market."""

from datetime import UTC, date

import pytest

from quant_trading.instruction_broker.port import Timing
from quant_trading.instructions.config import ClosingTimes
from quant_trading.instructions.files import Auction, Leg
from quant_trading.instructions.timing import (
    closing_timing,
    market_order_allowed,
    settlement_days,
)
from quant_trading.orders.planning import Side
from tests.simulation.instruction_desk import at

TIMES = ClosingTimes()


@pytest.mark.parametrize(
    ('auction', 'moment', 'expected'),
    [
        ('close', '2026-03-05 09:40:59', None),
        ('close', '2026-03-05 09:41:00', Timing.CLOSE),
        ('close', '2026-03-05 15:39:59', Timing.CLOSE),
        ('close', '2026-03-05 15:40:00', Timing.DAY),
        ('close', '2026-03-05 15:57:59', Timing.DAY),
        ('close', '2026-03-05 15:58:00', None),
        ('close', '2026-03-06 09:30:59', None),
        ('close', '2026-03-06 09:31:00', Timing.DAY),
        ('close', '2026-03-07 12:00:00', None),
        ('close', '2026-03-04 12:00:00', None),
        ('open', '2026-03-05 09:04:59', None),
        ('open', '2026-03-05 09:05:00', Timing.OPEN),
        ('open', '2026-03-05 09:25:59', Timing.OPEN),
        ('open', '2026-03-05 09:26:00', None),
        ('open', '2026-03-05 09:31:00', Timing.DAY),
        ('open', '2026-03-05 15:58:00', None),
    ],
)
def test_what_a_closing_order_is_for(
    auction: str, moment: str, expected: Timing | None
):
    """The file's `send_by` is long past in every row, and counts for nothing."""
    leg = Leg(Side.SELL, date(2026, 3, 5), Auction(auction), at('2026-03-01 08:00'))

    assert closing_timing(leg, at(moment).astimezone(UTC), TIMES) is expected


@pytest.mark.parametrize(
    ('moment', 'expected'),
    [
        ('2026-11-27 12:57:59', True),
        ('2026-11-27 12:58:00', False),
        ('2026-11-26 12:00:00', False),
        ('2026-03-09 09:31:00', True),
    ],
)
def test_a_market_order_needs_an_open_market(moment: str, *, expected: bool):
    """An early close, a holiday, and the first session of daylight saving time."""
    assert market_order_allowed(at(moment), TIMES) is expected


@pytest.mark.parametrize(
    ('first', 'last', 'days'),
    [
        ('2026-03-03', '2026-03-03', 0),
        ('2026-03-03', '2026-03-04', 1),
        # Thursday's trade settles on Friday and Friday's on Monday.
        ('2026-03-05', '2026-03-06', 3),
        # Good Friday is no session, so Wednesday and Thursday are four days apart.
        ('2026-04-01', '2026-04-02', 4),
    ],
)
def test_borrowed_shares_are_held_between_settlements(first: str, last: str, days: int):
    """Not between the trades."""
    dates = date.fromisoformat(first), date.fromisoformat(last)

    assert settlement_days(*dates) == days
