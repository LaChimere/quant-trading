"""Find the evaluation day, the fill session and the submit cutoff of a rebalance.

Design sections 4, 4.3 and 4.6. A run starts between the evaluation day's
close and the fill session's submit cutoff. Sessions, holidays and early closes
come from an exchange calendar. All times are timezone-aware.
"""

import itertools
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from enum import StrEnum
from functools import cache
lazy from collections.abc import Sequence
lazy from datetime import datetime

lazy import exchange_calendars

CALENDAR = 'XNYS'
"""The New York Stock Exchange calendar; US-listed ETFs trade on its sessions."""
FIRST_DAY = date(1990, 1, 1)
"""The calendar is built from here, before the first bar of any instrument the design names."""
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
    cutoff_passed: bool
    """The cutoff has passed, so no batch may be prepared for this rebalance.

    It stays true until the next evaluation day closes, whether or not a batch
    was sent in time; the ledger knows which.
    """


def _week(day: date) -> tuple[int, int]:
    """Return the ISO year and week of a day."""
    year, week, _weekday = day.isocalendar()
    return year, week


def _in_utc(sessions: Sequence[Session]) -> list[Session]:
    """Return the sessions with their times in UTC, refusing a list that is not usable.

    Sessions must have aware times, open before they close, fall on
    increasing days and not overlap. Times are moved to UTC because Python
    compares and shifts two times of one zone by their clock readings, which
    is wrong across a daylight-saving change.
    """
    result: list[Session] = []
    for session in sessions:
        if session.opens.utcoffset() is None or session.closes.utcoffset() is None:
            message = f'session {session.day} has a time without a time zone'
            raise ValueError(message)
        opens, closes = session.opens.astimezone(UTC), session.closes.astimezone(UTC)
        if not opens < closes:
            message = f'session {session.day} does not open before it closes'
            raise ValueError(message)
        if result and not (result[-1].day < session.day and result[-1].closes <= opens):
            message = f'sessions are not in order at {session.day}'
            raise ValueError(message)
        result.append(Session(session.day, opens, closes))
    return result


def _require_frequency(frequency: object) -> Frequency:
    """Refuse anything that is not a `Frequency`, such as a mistyped name."""
    if not isinstance(frequency, Frequency):
        message = f'frequency must be a Frequency, got {frequency!r}'
        raise TypeError(message)
    return frequency


def _require_lead(cutoff_lead: object) -> timedelta:
    """Refuse a lead that is not a non-negative length of time."""
    if not isinstance(cutoff_lead, timedelta):
        message = f'cutoff_lead must be a timedelta, got {cutoff_lead!r}'
        raise TypeError(message)
    if cutoff_lead < timedelta(0):
        message = f'cutoff_lead must not be negative, got {cutoff_lead}'
        raise ValueError(message)
    return cutoff_lead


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
    counts as after it; at a moment equal to the cutoff, the cutoff has passed.
    The times returned are in UTC. A lead so long that the cutoff is not
    after the evaluation day's close is refused: no run could ever start.
    """
    if now.utcoffset() is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    frequency = _require_frequency(frequency)
    cutoff_lead = _require_lead(cutoff_lead)
    sessions = _in_utc(sessions)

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
        if frequency is Frequency.DAILY or ends_its_week:
            cutoff = following.opens - cutoff_lead
            if cutoff <= evaluation.closes:
                message = (
                    f'a cutoff_lead of {cutoff_lead} puts the cutoff at or before '
                    f'the close of {evaluation.day}'
                )
                raise ValueError(message)
            return RebalanceWindow(
                evaluation, following, cutoff, cutoff_passed=now >= cutoff
            )

    message = f'the sessions given start at {sessions[0].day}, after the evaluation day'
    raise CalendarRangeError(message)


@cache
def _calendar() -> exchange_calendars.ExchangeCalendar:
    """Build the exchange calendar once; it takes a moment."""
    return exchange_calendars.get_calendar(CALENDAR, start=FIRST_DAY)


def exchange_sessions(start: date, end: date) -> list[Session]:
    """Return the exchange's sessions from `start` to `end`, both included.

    The calendar covers the first session of 1990 to one year after today, so that the data checks
    can ask for every session since an instrument's first bar. A range that
    reaches outside it raises `CalendarRangeError`. What an old release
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
    if now.utcoffset() is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    return rebalance_window(
        now, sessions_near(now), frequency=frequency, cutoff_lead=cutoff_lead
    )


def weekly_evaluation_day(day: date) -> date:
    """Return the latest weekly evaluation day at or before a session's day."""
    sessions = exchange_sessions(day - _LOOK_BACK, day + _LOOK_AHEAD)
    return max(
        session.day
        for session, following in itertools.pairwise(sessions)
        if session.day <= day and _week(following.day) != _week(session.day)
    )


def next_weekly_evaluation_day(day: date) -> date:
    """Return the first weekly evaluation day after a session's day."""
    sessions = exchange_sessions(day, day + _LOOK_AHEAD + _LOOK_AHEAD)
    return min(
        session.day
        for session, following in itertools.pairwise(sessions)
        if session.day > day and _week(following.day) != _week(session.day)
    )


def sessions_near(now: datetime) -> list[Session]:
    """Return the exchange's sessions from three weeks before `now` to two weeks after.

    That reaches back past any week's evaluation day and forward past the
    session after it, which is what `rebalance_window` needs.
    """
    if now.utcoffset() is None:
        message = 'now must have a time zone'
        raise ValueError(message)
    today = now.astimezone(UTC).date()
    return exchange_sessions(today - _LOOK_BACK, today + _LOOK_AHEAD)
