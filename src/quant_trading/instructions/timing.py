"""When a closing order is sent, and for what (design section 4.11).

First for its auction, until the last moment for that auction. After it, a
market order during the regular session of that day, and of every later day for
as long as anything is left.
"""

from datetime import timedelta
lazy from datetime import date, datetime

from quant_trading.instruction_broker.port import Timing
from quant_trading.instructions.files import (
    CLOSING_LEAD,
    EASTERN,
    OPENING_LEAD,
    Auction,
    Leg,
)
from quant_trading.run.schedule import Session, exchange_sessions
lazy from quant_trading.instructions.config import ClosingTimes


def session_on(day: date) -> Session | None:
    """Return the exchange's session of a day, or None."""
    found = exchange_sessions(day, day)
    return found[0] if found else None


def session_now(now: datetime) -> Session | None:
    """Return the session of the day it is in New York, whether or not it is open."""
    return session_on(now.astimezone(EASTERN).date())


def market_order_allowed(now: datetime, times: ClosingTimes) -> bool:
    """Tell whether a market order can be sent to fill at once."""
    session = session_now(now)
    return (
        session is not None
        and session.opens + times.day_order_from <= now
        and now < session.closes - times.day_order_until
    )


def looks_from(session: Session, times: ClosingTimes) -> datetime:
    """Return from when on a day open business is looked at."""
    early = max(timedelta(minutes=60), times.open_auction_from + timedelta(minutes=5))
    return session.opens - early


def closing_start(leg: Leg, times: ClosingTimes) -> datetime:
    """Return from when on a position needs its closing order."""
    session = _session(leg)
    if leg.auction is Auction.OPEN:
        return session.opens - times.open_auction_from
    return session.opens + times.close_auction_from


def closing_end(leg: Leg) -> datetime:
    """Return the close of the closing session. A position after it is late."""
    return _session(leg).closes


def closing_cutoff(leg: Leg) -> datetime:
    """Return the last moment to send the order for its auction."""
    session = _session(leg)
    if leg.auction is Auction.OPEN:
        return session.opens - OPENING_LEAD
    return session.closes - CLOSING_LEAD


def closing_timing(leg: Leg, now: datetime, times: ClosingTimes) -> Timing | None:
    """Return what a closing order sent at `now` is for, or None while none is sent.

    The file's `send_by` is the plan, and the results say whether it was kept.
    It does not count here: a position that is still open after it needs an
    order all the same, for the auction as long as that is possible.
    """
    if now < closing_start(leg, times):
        return None
    if now < closing_cutoff(leg):
        return Timing.OPEN if leg.auction is Auction.OPEN else Timing.CLOSE
    return Timing.DAY if market_order_allowed(now, times) else None


def _session(leg: Leg) -> Session:
    session = session_on(leg.session)
    if session is None:
        message = f'{leg.session} is no session of the exchange'
        raise ValueError(message)
    return session


def settlement_days(first: date, last: date) -> int:
    """Return the calendar days between the settlements of trades on two days.

    A trade settles on the next session.
    """
    return (_next_session(last) - _next_session(first)).days


def _next_session(day: date) -> date:
    return next(
        session.day
        for session in exchange_sessions(
            day + timedelta(days=1), day + timedelta(days=14)
        )
    )
