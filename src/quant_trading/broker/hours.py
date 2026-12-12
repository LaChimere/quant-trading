"""Read the trading hours IB reports for an instrument (design section 4.6).

IB writes hours as text, one entry per day separated by semicolons. A closed
day is `20261212:CLOSED`. An open day is `20261214:0930-20261214:1600`, and a
span may start on the evening before the day it belongs to and end on another
day: `20261217:2100-20261218:2000`. Times are wall-clock times in the time
zone the contract names. Anything of another shape is refused, not guessed at:
the run compares these hours with the calendar before it sends an order.
"""

import itertools
import re
import zoneinfo
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_CLOSED = re.compile(r'(?P<day>[0-9]{8}):CLOSED')
_SPAN = re.compile(
    r'(?P<start_day>[0-9]{8}):(?P<start>[0-9]{4})-(?P<end_day>[0-9]{8}):(?P<end>[0-9]{4})'
)
_MOMENT = '%Y%m%d%H%M'
_DAY = '%Y%m%d'
_NOT_A_PLACE = frozenset({'Factory', 'localtime', 'posixrules'})


class HoursError(ValueError):
    """Hours text that is not of the shape the program knows."""


@dataclass(frozen=True, slots=True)
class Span:
    """One stretch of time during which IB lists the instrument as open."""

    start: datetime
    end: datetime
    """Both in the contract's time zone; the end is after the start."""


@dataclass(frozen=True, slots=True)
class Hours:
    """One of IB's two lists of hours: the spans it names and the days it calls closed."""

    spans: tuple[Span, ...]
    """In increasing order, without overlap."""
    closed_days: frozenset[date]
    """No span starts on one of them; a span may end on one."""

    def spans_starting(self, day: date) -> tuple[Span, ...]:
        """Return the spans that start on a day, in the contract's time zone."""
        return tuple(span for span in self.spans if span.start.date() == day)

    def span_covering(self, start: datetime, end: datetime) -> Span | None:
        """Return the span that holds the whole of `start` to `end`, if one does."""
        for span in self.spans:
            if _utc(span.start) <= _utc(start) and _utc(end) <= _utc(span.end):
                return span
        return None

    def reaches(self, day: date) -> bool:
        """Tell whether IB's list goes as far as a day, so that silence means something.

        A day past the last one IB lists is not known to be open or closed.
        """
        listed = {span.start.date() for span in self.spans} | self.closed_days
        listed |= {span.end.date() for span in self.spans}
        return bool(listed) and min(listed) <= day <= max(listed)


@dataclass(frozen=True, slots=True)
class TradingHours:
    """The hours IB reports for one instrument, for about a week ahead."""

    time_zone: str
    """The contract's time zone as IB names it, such as US/Eastern."""
    liquid: Hours
    """IB's liquid hours: the regular session on most days."""
    trading: Hours
    """IB's trading hours: every session, overnight and extended ones included."""

    def session_mismatch(
        self, day: date, opens: datetime, closes: datetime
    ) -> str | None:
        """Say how IB's liquid hours contradict a session of the calendar, if they do.

        The session agrees when IB's list reaches its day, does not call the
        day closed, and one liquid span holds the whole of the session. IB
        does not always list a regular session as a span of its own, so an
        equal span is not required; a close that IB has earlier than the
        calendar is caught, and one that IB folds into a longer span is not.
        Returns None when they agree, and otherwise the reason, for the run
        to stop on before it sends an order.
        """
        if opens.utcoffset() is None or closes.utcoffset() is None:
            message = 'a session needs its open and close with a time zone'
            raise ValueError(message)
        if _utc(closes) <= _utc(opens):
            message = 'a session must close after it opens'
            raise ValueError(message)
        if not self.liquid.reaches(day):
            return f"IB's hours do not reach {day}"
        if day in self.liquid.closed_days:
            return f'IB lists {day} as closed'
        if self.liquid.span_covering(opens, closes) is None:
            return (
                f"no span of IB's liquid hours holds the session of {day}, "
                f'{opens.isoformat()} to {closes.isoformat()}'
            )
        return None


def _utc(moment: datetime) -> datetime:
    """Return a moment in UTC, so that two of them compare as moments.

    Python compares two times of one zone by their wall clocks, which is
    wrong across a change of the clocks.
    """
    return moment.astimezone(UTC)


def _moment(day: str, time: str, zone: ZoneInfo, entry: str) -> datetime:
    """Return a wall-clock time in the contract's zone, refusing one that is no time.

    A time the clocks skip in spring is refused: it names no moment. A time
    that occurs twice in autumn is read as the first of the two.
    """
    try:
        wall = datetime.strptime(day + time, _MOMENT)  # noqa: DTZ007 - zone added below
    except ValueError:
        message = f'hours entry {entry!r} holds a date or time that does not exist'
        raise HoursError(message) from None
    moment = wall.replace(tzinfo=zone)
    if _utc(moment).astimezone(zone).replace(tzinfo=None) != wall:
        message = f'hours entry {entry!r} holds a time the clocks skip in that zone'
        raise HoursError(message)
    return moment


def _day(day: str, entry: str) -> date:
    """Return a closed day, refusing a date that does not exist."""
    try:
        return date.strptime(day, _DAY)
    except ValueError:
        message = f'hours entry {entry!r} holds a date or time that does not exist'
        raise HoursError(message) from None


def _span(part: str, entry: str, zone: ZoneInfo) -> Span:
    """Read one span of an entry."""
    match = _SPAN.fullmatch(part)
    if match is None:
        message = f'hours entry {entry!r} is neither a closed day nor a list of spans'
        raise HoursError(message)
    start = _moment(match['start_day'], match['start'], zone, entry)
    end = _moment(match['end_day'], match['end'], zone, entry)
    if _utc(end) <= _utc(start):
        message = f'hours entry {entry!r} ends before it starts'
        raise HoursError(message)
    return Span(start, end)


def _hours(text: str, zone: ZoneInfo) -> Hours:
    """Read one list of hours."""
    spans: list[Span] = []
    closed: set[date] = set()
    for entry in text.split(';'):
        if match := _CLOSED.fullmatch(entry):
            closed.add(_day(match['day'], entry))
        elif entry:
            spans.extend(_span(part, entry, zone) for part in entry.split(','))
    spans.sort(key=lambda span: _utc(span.start))
    for earlier, later in itertools.pairwise(spans):
        if _utc(later.start) < _utc(earlier.end):
            message = 'the hours hold two spans that overlap'
            raise HoursError(message)
    # A span may end on a closed day: an overnight session runs into a holiday.
    contradicted = closed & {span.start.date() for span in spans}
    if contradicted:
        message = f'the hours call {min(contradicted)} closed and start a span on it'
        raise HoursError(message)
    if not spans and not closed:
        message = 'the hours list no day at all'
        raise HoursError(message)
    return Hours(tuple(spans), frozenset(closed))


def _zone(time_zone: str) -> ZoneInfo:
    """Return the zone IB names, refusing a name that is not a zone of the database.

    The name must be spelled as the time zone database spells it. A file
    system that ignores case would otherwise open `us/eastern`, and files
    such as `posixrules`, `localtime` and `Factory` are not places.
    """
    if time_zone in _NOT_A_PLACE or time_zone not in zoneinfo.available_timezones():
        message = f'IB names a time zone this machine does not know: {time_zone!r}'
        raise HoursError(message)
    try:
        return ZoneInfo(time_zone)
    except ZoneInfoNotFoundError, ValueError, OSError:
        message = f'IB names a time zone this machine does not know: {time_zone!r}'
        raise HoursError(message) from None


def parse_hours(time_zone: str, liquid_hours: str, trading_hours: str) -> TradingHours:
    """Read the hours of a contract from the three texts IB gives.

    The two lists are read separately and neither is checked against the
    other. A day may be closed in one and open in the other: IB lists a
    Sunday evening session under Sunday in the trading hours.
    """
    zone = _zone(time_zone)
    return TradingHours(
        time_zone, _hours(liquid_hours, zone), _hours(trading_hours, zone)
    )
