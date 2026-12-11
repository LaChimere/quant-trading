"""Types for the part of exchange_calendars this project uses.

The package ships no type information. Only the calls made in
`quant_trading.run.schedule` are declared, with the argument forms that module
passes; each was checked against exchange_calendars 4.13.4.
"""

import datetime as dt
from collections.abc import Iterator

class Timestamp:
    """A pandas Timestamp, as far as this project uses one."""

    def to_pydatetime(self) -> dt.datetime: ...
    def date(self) -> dt.date: ...

class Sessions:
    """A pandas DatetimeIndex of sessions, as far as this project uses one."""

    def __iter__(self) -> Iterator[Timestamp]: ...

class ExchangeCalendar:
    @property
    def first_session(self) -> Timestamp: ...
    @property
    def last_session(self) -> Timestamp: ...
    def sessions_in_range(self, start: dt.date, end: dt.date) -> Sessions: ...
    def session_open(self, session: dt.date) -> Timestamp: ...
    def session_close(self, session: dt.date) -> Timestamp: ...

def get_calendar(name: str, start: dt.date | None = None) -> ExchangeCalendar: ...
