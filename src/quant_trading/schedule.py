"""Find the evaluation day, the fill session and the submit cutoff of a rebalance.

Design sections 4, 4.3 and 4.6. A run starts between the evaluation day's
close and the fill session's submit cutoff. Sessions, holidays and early closes
come from an exchange calendar. All times are timezone-aware.
"""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import cache
lazy from collections.abc import Sequence
lazy from datetime import date, datetime

import exchange_calendars

CALENDAR = 'XNYS'
"""The New York Stock Exchange calendar; US-listed ETFs trade on its sessions."""
_LOOK_BACK = timedelta(days=21)
_LOOK_AHEAD = timedelta(days=14)


class Frequency(StrEnum):
    """How often a strategy is evaluated."""

    DAILY = 'daily'
    """Every session is an evaluation day; also what a manual run uses."""
    WEEKLY = 'weekly'
    """The last session of each Monday-to-Sunday week is an evaluation day."""


class CalendarRangeError(ValueError):
    """The calendar does not cover the dates asked for."""


@dataclass(frozen=True, slots=True)
class Session:
    """One exchange session."""

    day: date
    opens: datetime
    closes: datetime


@dataclass(frozen=True, slots=True)
class RebalanceWindow:
    """The latest evaluation day that has closed, and the session its orders fill in."""

    evaluation: Session
    """Signals use this session's close."""
    fill: Session
    """The next session; orders fill at its open."""
    cutoff: datetime
    """Orders must be sent before this moment."""
    missed: bool
    """The cutoff has passed: the rebalance is skipped and no batch is prepared."""


def _week(day: date) -> tuple[int, int]:
    """Return the ISO year and week of a day."""
    year, week, _weekday = day.isocalendar()
    return year, week


def _check_sessions(sessions: Sequence[Session]) -> None:
    """Refuse sessions that are not aware, ordered and non-overlapping."""
    previous: Session | None = None
    for session in sessions:
        if session.opens.tzinfo is None or session.closes.tzinfo is None:
            message = f'session {session.day} has a time without a time zone'
            raise ValueError(message)
        if not session.opens < session.closes:
            message = f'session {session.day} does not open before it closes'
            raise ValueError(message)
        if previous is not None and not (
            previous.day < session.day and previous.closes <= session.opens
        ):
            message = f'sessions are not in order at {session.day}'
            raise ValueError(message)
        previous = session


def rebalance_window(
    now: datetime,
    sessions: Sequence[Session],
    *,
    frequency: Frequency,
    cutoff_lead: timedelta,
) -> RebalanceWindow:
    """Return the rebalance that `now` belongs to.

    The evaluation day is the latest session that has closed and that is an
    evaluation day for `frequency`. Its orders fill at the open of the next
    session and must be sent `cutoff_lead` before that open. With the regular
    09:30 open in New York, a lead of two minutes is a cutoff of 09:28.

    `sessions` must be in order and reach from the evaluation day to the
    session after the latest one that has closed. A moment equal to a close
    counts as after it; a moment equal to the cutoff counts as missed.
    """
    if now.tzinfo is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    if cutoff_lead < timedelta(0):
        message = f'cutoff_lead must not be negative, got {cutoff_lead}'
        raise ValueError(message)
    _check_sessions(sessions)

    closed = [index for index, session in enumerate(sessions) if session.closes <= now]
    if not closed:
        message = f'no session has closed by {now.isoformat()} in the sessions given'
        raise CalendarRangeError(message)
    if closed[-1] + 1 >= len(sessions):
        message = (
            f'the sessions given end at {sessions[-1].day}, '
            'before the session after the latest close'
        )
        raise CalendarRangeError(message)

    for index in reversed(closed):
        evaluation, following = sessions[index], sessions[index + 1]
        ends_its_week = _week(following.day) != _week(evaluation.day)
        if frequency == Frequency.DAILY or ends_its_week:
            cutoff = following.opens - cutoff_lead
            return RebalanceWindow(evaluation, following, cutoff, missed=now >= cutoff)

    message = f'the sessions given start at {sessions[0].day}, after the evaluation day'
    raise CalendarRangeError(message)


@cache
def _calendar() -> exchange_calendars.ExchangeCalendar:
    """Build the exchange calendar once; it takes a moment."""
    return exchange_calendars.get_calendar(CALENDAR)


def exchange_sessions(start: date, end: date) -> list[Session]:
    """Return the exchange's sessions from `start` to `end`, both included.

    The calendar covers twenty years before today to one year after. A range
    that reaches outside it raises `CalendarRangeError`. What an old release
    of the library lacks is not dates but closures announced after it, so the
    pinned version is upgraded deliberately and its special closures checked.
    """
    calendar = _calendar()
    first, last = calendar.first_session.date(), calendar.last_session.date()
    if not first <= start <= end <= last:
        message = (
            f'the {CALENDAR} calendar covers {first} to {last}, not {start} to {end}'
        )
        raise CalendarRangeError(message)
    return [
        Session(
            day=session.date(),
            opens=calendar.session_open(session.date()).to_pydatetime(),
            closes=calendar.session_close(session.date()).to_pydatetime(),
        )
        for session in calendar.sessions_in_range(start, end)
    ]


def current_rebalance(
    now: datetime, *, frequency: Frequency, cutoff_lead: timedelta
) -> RebalanceWindow:
    """Return the rebalance that `now` belongs to, on the exchange's calendar."""
    if now.tzinfo is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    today = now.date()
    sessions = exchange_sessions(today - _LOOK_BACK, today + _LOOK_AHEAD)
    return rebalance_window(now, sessions, frequency=frequency, cutoff_lead=cutoff_lead)
