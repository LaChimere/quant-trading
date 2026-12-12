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
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_CLOSED = re.compile(r'(?P<day>[0-9]{8}):CLOSED')
_SPAN = re.compile(
    r'(?P<start_day>[0-9]{8}):(?P<start>[0-9]{4})-(?P<end_day>[0-9]{8}):(?P<end>[0-9]{4})'
)
_MOMENT = '%Y%m%d%H%M'
_DAY = '%Y%m%d'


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

    def spans_starting(self, day: date) -> tuple[Span, ...]:
        """Return the spans that start on a day, in the contract's time zone."""
        return tuple(span for span in self.spans if span.start.date() == day)

    def span_covering(self, start: datetime, end: datetime) -> Span | None:
        """Return the span that holds the whole of `start` to `end`, if one does."""
        for span in self.spans:
            if span.start <= start and end <= span.end:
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
        if closes <= opens:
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


def _moment(day: str, time: str, zone: ZoneInfo, entry: str) -> datetime:
    """Return a wall-clock time in the contract's zone, refusing one that is no time."""
    try:
        return datetime.strptime(day + time, _MOMENT).replace(tzinfo=zone)
    except ValueError:
        message = f'hours entry {entry!r} holds a date or time that does not exist'
        raise HoursError(message) from None


def _hours(text: str, zone: ZoneInfo) -> Hours:
    """Read one list of hours."""
    spans: list[Span] = []
    closed: set[date] = set()
    for entry in text.split(';'):
        if not entry:
            continue
        if match := _CLOSED.fullmatch(entry):
            closed.add(_moment(match['day'], '0000', zone, entry).date())
            continue
        for part in entry.split(','):
            match = _SPAN.fullmatch(part)
            if match is None:
                message = (
                    f'hours entry {entry!r} is neither a closed day nor a list of spans'
                )
                raise HoursError(message)
            start = _moment(match['start_day'], match['start'], zone, entry)
            end = _moment(match['end_day'], match['end'], zone, entry)
            if end <= start:
                message = f'hours entry {entry!r} ends before it starts'
                raise HoursError(message)
            spans.append(Span(start, end))
    spans.sort(key=lambda span: span.start)
    for earlier, later in itertools.pairwise(spans):
        if later.start < earlier.end:
            message = 'the hours hold two spans that overlap'
            raise HoursError(message)
    if not spans and not closed:
        message = 'the hours list no day at all'
        raise HoursError(message)
    return Hours(tuple(spans), frozenset(closed))


def parse_hours(time_zone: str, liquid_hours: str, trading_hours: str) -> TradingHours:
    """Read the hours of a contract from the three texts IB gives.

    The two lists are read separately and neither is checked against the
    other. A day may be closed in one and open in the other: IB lists a
    Sunday evening session under Sunday in the trading hours.
    """
    try:
        zone = ZoneInfo(time_zone)
    except ZoneInfoNotFoundError, ValueError, OSError:
        message = f'IB names a time zone this machine does not know: {time_zone!r}'
        raise HoursError(message) from None
    return TradingHours(
        time_zone, _hours(liquid_hours, zone), _hours(trading_hours, zone)
    )
