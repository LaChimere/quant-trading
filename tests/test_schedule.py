"""The evaluation day, the fill session and the cutoff of design sections 4, 4.3 and 4.6."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from quant_trading.schedule import (
    CalendarRangeError,
    Frequency,
    RebalanceWindow,
    Session,
    current_rebalance,
    exchange_sessions,
    rebalance_window,
)

ET = ZoneInfo('America/New_York')
TWO_MINUTES = timedelta(minutes=2)


def at(day: date, clock: str) -> datetime:
    """Return a moment on `day`, given as New York time."""
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=ET)


def session(day: date, *, closes: str = '16:00') -> Session:
    """Build a session that opens at 09:30 in New York."""
    return Session(
        day, at(day, '09:30').astimezone(UTC), at(day, closes).astimezone(UTC)
    )


def weekdays(
    first: date, last: date, *, without: tuple[date, ...] = ()
) -> list[Session]:
    """Build a session for every Monday to Friday in a range, holidays left out."""
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    return [session(d) for d in days if d.weekday() < 5 and d not in without]


# Three plain weeks in June 2026: Mondays are the 8th, 15th and 22nd.
JUNE = weekdays(date(2026, 6, 8), date(2026, 6, 26))
FRIDAY, MONDAY = date(2026, 6, 12), date(2026, 6, 15)


def weekly(now: datetime, sessions: list[Session] = JUNE) -> RebalanceWindow:
    """Find the weekly rebalance with a cutoff two minutes before the open."""
    return rebalance_window(
        now, sessions, frequency=Frequency.WEEKLY, cutoff_lead=TWO_MINUTES
    )


def daily(now: datetime, sessions: list[Session] = JUNE) -> RebalanceWindow:
    """Find the daily rebalance with a cutoff two minutes before the open."""
    return rebalance_window(
        now, sessions, frequency=Frequency.DAILY, cutoff_lead=TWO_MINUTES
    )


def test_after_fridays_close_the_week_is_evaluated_and_fills_on_monday():
    """Weekly evaluation uses the week's last trading day; orders fill at the next open."""
    window = weekly(at(FRIDAY, '18:00'))

    assert window == RebalanceWindow(
        evaluation=session(FRIDAY),
        fill=session(MONDAY),
        cutoff=at(MONDAY, '09:28'),
        missed=False,
    )


@pytest.mark.parametrize(
    ('day', 'clock'),
    [
        (FRIDAY, '16:00'),
        (date(2026, 6, 13), '03:00'),
        (date(2026, 6, 14), '23:59'),
        (MONDAY, '09:27:59'),
    ],
)
def test_a_run_may_start_any_time_from_the_close_to_the_cutoff(day: date, clock: str):
    """The close itself counts, and so does the whole weekend."""
    window = weekly(at(day, clock))

    assert (window.evaluation.day, window.fill.day, window.missed) == (
        FRIDAY,
        MONDAY,
        False,
    )


@pytest.mark.parametrize(
    ('day', 'clock'),
    [
        (MONDAY, '09:28'),
        (MONDAY, '09:30'),
        (date(2026, 6, 17), '12:00'),
        (date(2026, 6, 19), '15:59:59'),
    ],
)
def test_a_run_after_the_cutoff_has_missed_the_rebalance(day: date, clock: str):
    """A missed rebalance is skipped (O6): the cutoff moment itself is too late."""
    window = weekly(at(day, clock))

    assert (window.evaluation.day, window.fill.day, window.missed) == (
        FRIDAY,
        MONDAY,
        True,
    )


def test_the_next_fridays_close_opens_the_next_window():
    """A second before the close the old week still stands; at the close the new one does."""
    next_friday = date(2026, 6, 19)

    assert weekly(at(next_friday, '15:59:59')).evaluation.day == FRIDAY
    assert weekly(at(next_friday, '16:00')).evaluation.day == next_friday


def test_a_friday_holiday_makes_thursday_the_weeks_last_trading_day():
    """The calendar decides, not the weekday."""
    sessions = weekdays(date(2026, 6, 8), date(2026, 6, 26), without=(FRIDAY,))
    thursday = date(2026, 6, 11)

    window = weekly(at(thursday, '17:00'), sessions)

    assert (window.evaluation.day, window.fill.day, window.missed) == (
        thursday,
        MONDAY,
        False,
    )


def test_a_monday_holiday_moves_the_fill_and_its_cutoff_to_tuesday():
    """Orders fill at the next session's open, whichever day that is."""
    sessions = weekdays(date(2026, 6, 8), date(2026, 6, 26), without=(MONDAY,))
    tuesday = date(2026, 6, 16)

    window = weekly(at(MONDAY, '12:00'), sessions)

    assert (window.fill.day, window.cutoff, window.missed) == (
        tuesday,
        at(tuesday, '09:28'),
        False,
    )


def test_a_week_that_ends_across_the_new_year_is_still_one_week():
    """Thursday 31 December 2026 is the last session before Monday 4 January."""
    sessions = weekdays(
        date(2026, 12, 21),
        date(2027, 1, 8),
        without=(date(2026, 12, 25), date(2027, 1, 1)),
    )

    window = weekly(at(date(2027, 1, 2), '10:00'), sessions)

    assert (window.evaluation.day, window.fill.day) == (
        date(2026, 12, 31),
        date(2027, 1, 4),
    )


def test_days_in_one_week_across_the_new_year_are_one_week():
    """Wednesday 31 December 2025 and Friday 2 January 2026 share a week."""
    sessions = weekdays(
        date(2025, 12, 22),
        date(2026, 1, 9),
        without=(date(2025, 12, 25), date(2026, 1, 1)),
    )

    window = weekly(at(date(2025, 12, 31), '18:00'), sessions)
    assert (window.evaluation.day, window.missed) == (date(2025, 12, 26), True)

    window = weekly(at(date(2026, 1, 2), '18:00'), sessions)
    assert (window.evaluation.day, window.fill.day) == (
        date(2026, 1, 2),
        date(2026, 1, 5),
    )


def test_a_weeks_only_session_is_its_last_trading_day():
    """The next session is in a later week, even on a later weekday."""
    tuesday_after = date(2026, 6, 23)
    sessions = [
        *JUNE[:5],
        session(MONDAY),
        session(tuesday_after),
        session(date(2026, 6, 24)),
    ]

    window = weekly(at(MONDAY, '18:00'), sessions)

    assert (window.evaluation.day, window.fill.day, window.missed) == (
        MONDAY,
        tuesday_after,
        False,
    )


def test_an_early_close_opens_the_window_early():
    """The window starts at the evaluation day's own close."""
    week_before = weekdays(date(2026, 6, 1), date(2026, 6, 5))
    sessions = [*week_before, *JUNE[:4], session(FRIDAY, closes='13:00'), *JUNE[5:]]

    just_before = weekly(at(FRIDAY, '12:59:59'), sessions)
    assert (just_before.evaluation.day, just_before.missed) == (date(2026, 6, 5), True)

    at_the_close = weekly(at(FRIDAY, '13:00'), sessions)
    assert at_the_close.evaluation == session(FRIDAY, closes='13:00')
    assert not at_the_close.missed


def test_every_session_is_a_daily_evaluation_day():
    """A manual run uses the latest close as its evaluation day."""
    tuesday, wednesday = date(2026, 6, 16), date(2026, 6, 17)

    window = daily(at(tuesday, '20:00'))

    assert window == RebalanceWindow(
        session(tuesday), session(wednesday), at(wednesday, '09:28'), missed=False
    )


def test_a_daily_run_during_the_fill_session_has_missed_it():
    """Until today closes, yesterday is the latest evaluation day."""
    tuesday, wednesday = date(2026, 6, 16), date(2026, 6, 17)

    window = daily(at(wednesday, '11:00'))

    assert (window.evaluation.day, window.fill.day, window.missed) == (
        tuesday,
        wednesday,
        True,
    )


def test_the_cutoff_is_the_open_less_the_lead():
    """With no lead the cutoff is the open itself."""
    window = rebalance_window(
        at(FRIDAY, '18:00'), JUNE, frequency=Frequency.WEEKLY, cutoff_lead=timedelta(0)
    )

    assert window.cutoff == at(MONDAY, '09:30')


def test_the_owners_time_zone_does_not_matter():
    """The owner travels; the same moment gives the same answer."""
    moment = at(date(2026, 6, 13), '03:00')

    assert weekly(moment.astimezone(ZoneInfo('Asia/Singapore'))) == weekly(moment)
    assert weekly(moment.astimezone(UTC)) == weekly(moment)


def test_a_moment_without_a_time_zone_is_refused():
    """No step may assume a local time zone."""
    with pytest.raises(ValueError, match='now must have a time zone'):
        weekly(at(date(2026, 6, 13), '03:00').replace(tzinfo=None))


def test_a_negative_lead_is_refused():
    """The cutoff cannot be after the open."""
    with pytest.raises(ValueError, match='cutoff_lead'):
        rebalance_window(
            at(FRIDAY, '18:00'),
            JUNE,
            frequency=Frequency.WEEKLY,
            cutoff_lead=timedelta(minutes=-1),
        )


def test_sessions_without_a_time_zone_are_refused():
    """A session's times are moments, not clock readings."""
    naive = Session(
        FRIDAY,
        at(FRIDAY, '09:30').replace(tzinfo=None),
        at(FRIDAY, '16:00').replace(tzinfo=None),
    )

    with pytest.raises(ValueError, match='without a time zone'):
        weekly(at(FRIDAY, '18:00'), [naive, session(MONDAY)])


def test_sessions_out_of_order_are_refused():
    """The search relies on their order."""
    with pytest.raises(ValueError, match='not in order'):
        weekly(at(FRIDAY, '18:00'), [session(MONDAY), session(FRIDAY)])
    with pytest.raises(ValueError, match='not in order'):
        weekly(at(FRIDAY, '18:00'), [session(FRIDAY), session(FRIDAY)])


def test_two_sessions_on_one_day_are_refused():
    """Even when their times do not overlap."""
    morning = Session(FRIDAY, at(FRIDAY, '09:30'), at(FRIDAY, '12:00'))
    afternoon = Session(FRIDAY, at(FRIDAY, '13:00'), at(FRIDAY, '16:00'))

    with pytest.raises(ValueError, match='not in order'):
        weekly(at(FRIDAY, '18:00'), [morning, afternoon, session(MONDAY)])


def test_sessions_that_overlap_are_refused():
    """A session cannot open before the one before it has closed."""
    long_friday = Session(FRIDAY, at(FRIDAY, '09:30'), at(MONDAY, '10:00'))

    with pytest.raises(ValueError, match='not in order'):
        weekly(
            at(MONDAY, '18:00'),
            [long_friday, session(MONDAY), session(date(2026, 6, 16))],
        )


def test_a_session_with_no_length_is_refused():
    """It opens and closes at the same moment."""
    empty = Session(FRIDAY, at(FRIDAY, '09:30'), at(FRIDAY, '09:30'))

    with pytest.raises(ValueError, match='does not open before it closes'):
        weekly(at(FRIDAY, '18:00'), [empty, session(MONDAY)])


def test_a_session_that_closes_before_it_opens_is_refused():
    """Such a session is a data error."""
    backwards = Session(FRIDAY, at(FRIDAY, '16:00'), at(FRIDAY, '09:30'))

    with pytest.raises(ValueError, match='does not open before it closes'):
        weekly(at(FRIDAY, '18:00'), [backwards, session(MONDAY)])


def test_sessions_that_start_after_now_are_refused():
    """Nothing has closed yet, so there is no evaluation day to find."""
    with pytest.raises(CalendarRangeError, match='no session has closed'):
        weekly(at(date(2026, 6, 8), '08:00'))
    with pytest.raises(CalendarRangeError, match='no session has closed'):
        weekly(at(FRIDAY, '18:00'), [])


def test_sessions_that_end_at_the_latest_close_are_refused():
    """The fill session, and whether the week has ended, are not known."""
    with pytest.raises(CalendarRangeError, match='end at 2026-06-26'):
        weekly(at(date(2026, 6, 26), '18:00'))


def test_sessions_that_start_inside_the_week_are_refused_for_a_weekly_rule():
    """The week's last trading day lies before the sessions given."""
    this_week = weekdays(MONDAY, date(2026, 6, 19))

    with pytest.raises(CalendarRangeError, match='start at 2026-06-15'):
        weekly(at(date(2026, 6, 17), '18:00'), this_week)


# The exchange calendar itself, pinned to one release of exchange-calendars.


def test_the_exchange_calendar_leaves_out_weekends_and_holidays():
    """Friday 3 July 2026 is the Independence Day holiday."""
    days = [s.day for s in exchange_sessions(date(2026, 7, 1), date(2026, 7, 7))]

    assert days == [
        date(2026, 7, 1),
        date(2026, 7, 2),
        date(2026, 7, 6),
        date(2026, 7, 7),
    ]
    assert exchange_sessions(date(2026, 7, 4), date(2026, 7, 5)) == []


@pytest.mark.parametrize(
    'day',
    [date(2012, 10, 29), date(2012, 10, 30), date(2018, 12, 5), date(2025, 1, 9)],
)
def test_the_exchange_calendar_knows_the_special_closures(day: date):
    """Hurricane Sandy and two national days of mourning; checked again at each upgrade."""
    assert exchange_sessions(day, day) == []


@pytest.mark.parametrize(
    ('day', 'opens', 'closes'),
    [
        (date(2026, 1, 15), '09:30', '16:00'),
        (date(2026, 7, 15), '09:30', '16:00'),
        (date(2026, 11, 27), '09:30', '13:00'),
        (date(2026, 12, 24), '09:30', '13:00'),
    ],
)
def test_the_exchange_calendar_gives_new_york_hours_and_early_closes(
    day: date, opens: str, closes: str
):
    """Winter, summer, and the two early closes of 2026."""
    (found,) = exchange_sessions(day, day)

    assert found == Session(day, at(day, opens), at(day, closes))
    assert found.opens.tzinfo is not None
    assert found.opens.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ('start', 'end'),
    [
        (date(1990, 1, 2), date(1990, 1, 5)),
        (date(2060, 1, 2), date(2060, 1, 5)),
        (date(2026, 7, 7), date(2026, 7, 1)),
    ],
)
def test_a_range_the_calendar_does_not_cover_is_refused(start: date, end: date):
    """Too early, too late, or backwards."""
    with pytest.raises(CalendarRangeError, match='calendar covers'):
        exchange_sessions(start, end)


def test_the_current_rebalance_follows_the_real_calendar_around_a_holiday():
    """Thursday 2 July 2026 ends its week; the fill is Monday 6 July."""
    thursday, monday = date(2026, 7, 2), date(2026, 7, 6)

    def current(moment: datetime) -> tuple[date, date, datetime, bool]:
        window = current_rebalance(
            moment, frequency=Frequency.WEEKLY, cutoff_lead=TWO_MINUTES
        )
        return window.evaluation.day, window.fill.day, window.cutoff, window.missed

    assert current(at(thursday, '16:30')) == (
        thursday,
        monday,
        at(monday, '09:28'),
        False,
    )
    assert current(at(monday, '09:27')) == (
        thursday,
        monday,
        at(monday, '09:28'),
        False,
    )
    assert current(at(monday, '09:28')) == (thursday, monday, at(monday, '09:28'), True)
    assert current(at(date(2026, 7, 8), '12:00')) == (
        thursday,
        monday,
        at(monday, '09:28'),
        True,
    )


def test_the_current_rebalance_follows_an_early_close():
    """The day after Thanksgiving 2026 closes at 13:00."""
    friday = date(2026, 11, 27)

    early = current_rebalance(
        at(friday, '13:00'), frequency=Frequency.WEEKLY, cutoff_lead=TWO_MINUTES
    )
    before = current_rebalance(
        at(friday, '12:59'), frequency=Frequency.WEEKLY, cutoff_lead=TWO_MINUTES
    )

    assert (early.evaluation.day, early.fill.day, early.missed) == (
        friday,
        date(2026, 11, 30),
        False,
    )
    assert (before.evaluation.day, before.missed) == (date(2026, 11, 20), True)


def test_the_current_rebalance_needs_a_time_zone():
    """As for the pure search."""
    with pytest.raises(ValueError, match='now must have a time zone'):
        current_rebalance(
            at(date(2026, 7, 2), '16:30').replace(tzinfo=None),
            frequency=Frequency.DAILY,
            cutoff_lead=TWO_MINUTES,
        )
