"""Reading IB's trading hours (design sections 4.6 and 4.8)."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from quant_trading.broker.hours import HoursError, Span, parse_hours

NEW_YORK = ZoneInfo('US/Eastern')
# The shape IB Gateway gave for SPY on Saturday 12 December 2026.
LIQUID = (
    '20261212:CLOSED;20261213:CLOSED;20261214:0930-20261214:1600;'
    '20261215:0930-20261215:1600;20261216:0930-20261216:1600;'
    '20261217:0930-20261217:1600;20261217:2100-20261218:2000'
)
TRADING = (
    '20261212:CLOSED;20261213:2100-20261214:2000;20261214:2100-20261215:2000;'
    '20261215:2100-20261216:2000;20261216:2100-20261217:2000;'
    '20261217:2100-20261218:2000'
)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """Return a time in New York in December 2026."""
    return datetime(2026, 12, day, hour, minute, tzinfo=NEW_YORK)


def test_reads_the_hours_ib_gave_for_spy():
    """Reads the hours IB gave for spy."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)

    assert hours.time_zone == 'US/Eastern'
    assert hours.liquid.closed_days == {date(2026, 12, 12), date(2026, 12, 13)}
    assert hours.liquid.spans[0] == Span(at(14, 9, 30), at(14, 16))
    assert hours.liquid.spans[-1] == Span(at(17, 21), at(18, 20))
    assert len(hours.liquid.spans) == 5
    assert hours.trading.closed_days == {date(2026, 12, 12)}
    assert hours.trading.spans[0] == Span(at(13, 21), at(14, 20))
    assert len(hours.trading.spans) == 5


def test_times_are_in_the_contracts_zone():
    """Times are in the contracts zone."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)

    opening = hours.liquid.spans[0].start

    assert opening.utcoffset() is not None
    assert opening.astimezone(ZoneInfo('UTC')).hour == 14


def test_finds_the_spans_that_start_on_a_day():
    """Finds the spans that start on a day."""
    liquid = parse_hours('US/Eastern', LIQUID, TRADING).liquid

    assert liquid.spans_starting(date(2026, 12, 14)) == (
        Span(at(14, 9, 30), at(14, 16)),
    )
    assert liquid.spans_starting(date(2026, 12, 17)) == (
        Span(at(17, 9, 30), at(17, 16)),
        Span(at(17, 21), at(18, 20)),
    )
    assert liquid.spans_starting(date(2026, 12, 13)) == ()
    assert liquid.spans_starting(date(2026, 12, 18)) == ()


def test_finds_the_span_that_covers_a_session():
    """Finds the span that covers a session."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)
    utc = ZoneInfo('UTC')

    # A session given in UTC is compared as a moment, not as a wall-clock time.
    monday = hours.liquid.span_covering(
        datetime(2026, 12, 14, 14, 30, tzinfo=utc),
        datetime(2026, 12, 14, 21, 0, tzinfo=utc),
    )
    friday = hours.liquid.span_covering(at(18, 9, 30), at(18, 16))

    assert monday == Span(at(14, 9, 30), at(14, 16))
    # IB folds Friday's regular session into one long span.
    assert friday == Span(at(17, 21), at(18, 20))
    assert hours.liquid.span_covering(at(14, 9, 30), at(14, 16, 1)) is None
    assert hours.liquid.span_covering(at(13, 9, 30), at(13, 16)) is None


def test_says_how_far_the_list_reaches():
    """Says how far the list reaches."""
    liquid = parse_hours('US/Eastern', LIQUID, TRADING).liquid

    assert liquid.reaches(date(2026, 12, 12))
    assert liquid.reaches(date(2026, 12, 18))
    assert not liquid.reaches(date(2026, 12, 11))
    assert not liquid.reaches(date(2026, 12, 19))


def test_reads_several_spans_in_one_entry_and_sorts_them():
    """Reads several spans in one entry and sorts them."""
    text = '20261215:0930-20261215:1600;20261214:0400-20261214:0930,20261214:0930-20261214:1600'

    liquid = parse_hours('US/Eastern', text, text).liquid

    assert [span.start for span in liquid.spans] == [
        at(14, 4),
        at(14, 9, 30),
        at(15, 9, 30),
    ]


def test_an_early_close_is_read_as_written():
    """An early close is read as written."""
    text = '20261224:0930-20261224:1300;20261225:CLOSED'

    liquid = parse_hours('US/Eastern', text, text).liquid

    assert liquid.spans == (Span(at(24, 9, 30), at(24, 13)),)
    assert liquid.closed_days == {date(2026, 12, 25)}


@pytest.mark.parametrize(
    'text',
    [
        '',
        ';',
        '20261214:0930-1600',
        '20261214:0930-20261214:1600,',
        '20261214:CLOSED,20261214:0930-20261214:1600',
        '20261214:closed',
        '20261214: 0930-20261214:1600',
        '20261214:1600-20261214:0930',
        '20261214:0930-20261214:0930',
        '20261232:0930-20261232:1600',
        '20261214:2500-20261214:2600',
        '20261340:CLOSED',
        '20261214:0930-20261214:1600;20261214:1500-20261214:1700',
        'CLOSED',
    ],
)
def test_refuses_hours_of_another_shape(text: str):
    """Refuses hours of another shape."""
    with pytest.raises(HoursError):
        parse_hours('US/Eastern', text, LIQUID)
    with pytest.raises(HoursError):
        parse_hours('US/Eastern', LIQUID, text)


@pytest.mark.parametrize(
    'zone',
    [
        '',
        'Mars/Olympus',
        '../etc/passwd',
        'US/Eastern ',
        'us/eastern',
        'US/EASTERN',
        'posixrules',
        'localtime',
        'Factory',
        'posix/US/Eastern',
    ],
)
def test_refuses_a_time_zone_it_does_not_know(zone: str):
    """Refuses a time zone it does not know."""
    with pytest.raises(HoursError, match='time zone'):
        parse_hours(zone, LIQUID, TRADING)


def test_a_session_inside_a_liquid_span_agrees():
    """A session inside a liquid span agrees."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)
    utc = ZoneInfo('UTC')

    assert hours.session_mismatch(date(2026, 12, 14), at(14, 9, 30), at(14, 16)) is None
    # The calendar gives its sessions in UTC.
    assert (
        hours.session_mismatch(
            date(2026, 12, 15),
            datetime(2026, 12, 15, 14, 30, tzinfo=utc),
            datetime(2026, 12, 15, 21, 0, tzinfo=utc),
        )
        is None
    )
    # Friday's session is folded into a longer span, which still holds it.
    assert hours.session_mismatch(date(2026, 12, 18), at(18, 9, 30), at(18, 16)) is None


def test_a_day_ib_calls_closed_is_a_mismatch():
    """A day IB calls closed is a mismatch."""
    text = '20261224:0930-20261224:1300;20261225:CLOSED;20261228:0930-20261228:1600'
    hours = parse_hours('US/Eastern', text, text)

    reason = hours.session_mismatch(date(2026, 12, 25), at(25, 9, 30), at(25, 16))

    assert reason == 'IB lists 2026-12-25 as closed'


def test_an_early_close_the_calendar_lacks_is_a_mismatch():
    """An early close the calendar lacks is a mismatch."""
    text = '20261224:0930-20261224:1300;20261225:CLOSED'
    hours = parse_hours('US/Eastern', text, text)

    assert hours.session_mismatch(date(2026, 12, 24), at(24, 9, 30), at(24, 13)) is None
    reason = hours.session_mismatch(date(2026, 12, 24), at(24, 9, 30), at(24, 16))

    assert reason is not None
    assert 'no span' in reason


def test_a_day_past_the_list_or_missing_from_it_is_a_mismatch():
    """A day past the list or missing from it is a mismatch."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)
    gap = '20261214:0930-20261214:1600;20261216:0930-20261216:1600'

    assert (
        hours.session_mismatch(date(2026, 12, 21), at(21, 9, 30), at(21, 16))
        == "IB's hours do not reach 2026-12-21"
    )
    assert (
        hours.session_mismatch(date(2026, 12, 11), at(11, 9, 30), at(11, 16))
        == "IB's hours do not reach 2026-12-11"
    )
    reason = parse_hours('US/Eastern', gap, gap).session_mismatch(
        date(2026, 12, 15), at(15, 9, 30), at(15, 16)
    )
    assert reason is not None
    assert 'no span' in reason


def test_an_earlier_open_than_ib_lists_is_a_mismatch():
    """An earlier open than IB lists is a mismatch."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)

    assert hours.session_mismatch(date(2026, 12, 14), at(14, 9), at(14, 16)) is not None


def test_a_session_that_is_not_one_is_refused():
    """A session that is not one is refused."""
    hours = parse_hours('US/Eastern', LIQUID, TRADING)
    naive = datetime(2026, 12, 14, 9, 30)  # noqa: DTZ001 - the refused case

    with pytest.raises(ValueError, match='time zone'):
        hours.session_mismatch(date(2026, 12, 14), naive, at(14, 16))
    with pytest.raises(ValueError, match='close after'):
        hours.session_mismatch(date(2026, 12, 14), at(14, 16), at(14, 9, 30))


@pytest.mark.parametrize('zone', ['US/Eastern', 'America/New_York', 'UTC', 'Japan'])
def test_reads_a_zone_spelled_as_the_database_spells_it(zone: str):
    """Reads a zone spelled as the database spells it."""
    assert parse_hours(zone, LIQUID, TRADING).time_zone == zone


@pytest.mark.parametrize(
    'text',
    [
        '20261214:CLOSED;20261214:0930-20261214:1600',
        '20261214:0930-20261214:1600;20261214:CLOSED',
        '20261213:2100-20261214:2000;20261214:CLOSED;20261214:2100-20261215:2000',
    ],
)
def test_refuses_a_day_that_is_closed_and_starts_a_span(text: str):
    """Refuses a day that is closed and starts a span."""
    with pytest.raises(HoursError, match='2026-12-14 closed'):
        parse_hours('US/Eastern', text, LIQUID)
    with pytest.raises(HoursError, match='2026-12-14 closed'):
        parse_hours('US/Eastern', LIQUID, text)


def test_a_span_may_end_on_a_closed_day():
    """A span may end on a closed day."""
    text = '20261224:2100-20261225:0350;20261225:CLOSED'

    hours = parse_hours('US/Eastern', text, text)

    assert hours.liquid.closed_days == {date(2026, 12, 25)}
    assert hours.liquid.spans == (Span(at(24, 21), at(25, 3, 50)),)
    assert hours.session_mismatch(date(2026, 12, 25), at(25, 2), at(25, 3)) == (
        'IB lists 2026-12-25 as closed'
    )


@pytest.mark.parametrize(
    'text',
    [
        # The clocks in New York go from 02:00 to 03:00 on 8 March 2026.
        '20260308:0230-20260308:0930',
        '20260307:2100-20260308:0200',
        '20260308:0259-20260308:0400',
    ],
)
def test_refuses_a_time_the_clocks_skip(text: str):
    """Refuses a time the clocks skip."""
    with pytest.raises(HoursError, match='clocks skip'):
        parse_hours('US/Eastern', text, LIQUID)


def test_a_closed_day_needs_no_midnight():
    """A closed day needs no midnight."""
    # Havana's clocks went from 00:00 to 01:00 on 8 March 2026: that day has no midnight.
    text = '20260308:CLOSED'

    assert parse_hours('America/Havana', text, text).liquid.closed_days == {
        date(2026, 3, 8)
    }


def test_spans_are_compared_as_moments_when_the_clocks_change():
    """Spans are compared as moments when the clocks change."""
    # New York repeats 01:00 to 02:00 on 1 November 2026. A time read from IB is
    # the first of the two, so this span ends at 05:30 UTC.
    text = '20261101:0000-20261101:0130;20261101:0930-20261101:1600'
    liquid = parse_hours('US/Eastern', text, text).liquid
    first_pass = datetime(2026, 11, 1, 1, 15, tzinfo=NEW_YORK)
    second_pass = first_pass.replace(fold=1)
    midnight = datetime(2026, 11, 1, 0, 0, tzinfo=NEW_YORK)

    assert liquid.span_covering(midnight, first_pass) == liquid.spans[0]
    assert liquid.span_covering(midnight, second_pass) is None
