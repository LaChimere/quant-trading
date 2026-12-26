"""When closing orders may go out."""

from datetime import UTC, date

import pytest

from quant_trading.instructions.config import ClosingTimes
from quant_trading.instructions.files import Auction, Leg
from quant_trading.instructions.timing import (
    closing_cutoff,
    closing_start,
    in_session,
    settlement_days,
)
from quant_trading.orders.planning import Side
from tests.simulation.instruction_desk import at


@pytest.mark.parametrize(
    ('day', 'auction', 'start', 'cutoff'),
    [
        ('2026-03-05', 'close', '09:41', '15:40'),
        ('2026-03-05', 'open', '09:05', '09:26'),
        ('2026-11-27', 'close', '09:41', '12:40'),
    ],
)
def test_a_closing_order_has_one_window(
    day: str, auction: str, start: str, cutoff: str
):
    """It is the auction's. The file's `send_by` is the plan and does not count here."""
    leg = Leg(
        Side.SELL, date.fromisoformat(day), Auction(auction), at('2026-03-01 08:00')
    )

    assert closing_start(leg, ClosingTimes()) == at(f'{day} {start}')
    assert closing_cutoff(leg) == at(f'{day} {cutoff}')


@pytest.mark.parametrize(
    ('moment', 'expected'),
    [
        ('2026-11-27 12:59:59', True),
        ('2026-11-27 13:00:00', False),
        ('2026-11-26 12:00:00', False),
        ('2026-03-07 12:00:00', False),
        ('2026-03-09 09:29:59', False),
        ('2026-03-09 09:30:00', True),
    ],
)
def test_a_persons_order_needs_an_open_market(moment: str, *, expected: bool):
    """An early close, a holiday, a weekend, and daylight saving time."""
    assert in_session(at(moment).astimezone(UTC)) is expected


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
