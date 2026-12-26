"""When a closing order may be sent (design section 4.11)."""

from datetime import timedelta
lazy from datetime import date, datetime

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


def in_session(now: datetime) -> bool:
    """Tell whether the regular session is under way."""
    session = session_now(now)
    return session is not None and session.opens <= now < session.closes


def closing_start(leg: Leg, times: ClosingTimes) -> datetime:
    """Return from when on a position needs its closing order."""
    session = _session(leg)
    if leg.auction is Auction.OPEN:
        return session.opens - times.open_auction_from
    return session.opens + times.close_auction_from


def closing_cutoff(leg: Leg) -> datetime:
    """Return the last moment to send the order for its auction."""
    session = _session(leg)
    if leg.auction is Auction.OPEN:
        return session.opens - OPENING_LEAD
    return session.closes - CLOSING_LEAD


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
