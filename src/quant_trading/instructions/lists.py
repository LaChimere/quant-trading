"""Read the two lists something outside this repository writes (design section 4.11).

The borrow list says how many shares of a stock can be borrowed and at what
rate, the restricted list which stocks are under a short-sale price
restriction. Each says when it was generated. Whoever writes them replaces the
file in one step.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, NoReturn, cast
lazy from pathlib import Path

from quant_trading.common.checks import MAX_SHARES

SCHEMA = 1
MAX_BYTES = 16 * 1024 * 1024
BORROW_MULTIPLE = 3
"""The list has to show this many times the shares of the order."""
BORROW_AGE = timedelta(minutes=30)
"""An older borrow list says nothing about now."""
RESTRICTED_AGE = timedelta(hours=24)
"""An older restricted list leaves it unknown whether a stock is on it."""
AHEAD = timedelta(minutes=2)
"""Two clocks may differ by this much. A list from later than that is wrong."""
_RATE = re.compile(r'[0-9]{1,6}(\.[0-9]{1,6})?')


class ListError(ValueError):
    """A list that cannot be used; the message says why, without a path."""


@dataclass(frozen=True, slots=True)
class Borrow:
    """What the borrow list says of one stock."""

    generated: datetime
    shares: int | None
    """None when the stock is not on the list."""
    fee_rate: Decimal | None
    """The yearly rate in percent."""


@dataclass(frozen=True, slots=True)
class Restriction:
    """Whether the restricted list names a stock."""

    generated: datetime
    listed: bool
    triggered_at: datetime | None


def _refuse(message: str) -> NoReturn:
    raise ListError(message)


def _moment(value: object) -> datetime:
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            moment = None
        if moment is not None and moment.utcoffset() is not None:
            return moment
    _refuse('its time is not a time with a UTC offset')


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing a key given twice: Python would keep the last."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        _refuse('it gives a key twice')
    return fields


def _read(path: Path, symbol: str) -> tuple[datetime, dict[str, Any] | None]:
    """Return when a list was generated and its row for a stock."""
    try:
        with path.open('rb') as file:
            raw = file.read(MAX_BYTES + 1)
        values = (
            json.loads(raw, object_pairs_hook=_unique)
            if len(raw) <= MAX_BYTES
            else None
        )
    except ListError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        message = f'it cannot be read ({type(error).__name__})'
        raise ListError(message) from error
    if not isinstance(values, dict):
        _refuse('it is not a list of this kind')
    table = cast('dict[str, Any]', values)
    rows = table.get('rows')
    schema = table.get('schema')
    # True equals 1 in Python.
    if type(schema) is not int or schema != SCHEMA or not isinstance(rows, list):
        _refuse('it is not a list of this kind')
    named: list[dict[str, Any]] = []
    for row in cast('list[Any]', rows):
        # A row for an unknown stock could be the one for this stock.
        if not isinstance(row, dict) or not isinstance(
            cast('dict[str, Any]', row).get('symbol'), str
        ):
            _refuse('a row does not name its stock')
        named.append(cast('dict[str, Any]', row))
    found = [row for row in named if row['symbol'] == symbol]
    if len(found) > 1:
        _refuse('it names the stock twice')
    return _moment(table.get('generated')), found[0] if found else None


def read_borrow(path: Path, symbol: str) -> Borrow:
    """Return the borrow list's row for a stock, or raise `ListError`."""
    generated, row = _read(path, symbol)
    if row is None:
        return Borrow(generated, None, None)
    shares, rate = row.get('shares'), row.get('fee_rate')
    if type(shares) is not int or not 0 <= shares <= MAX_SHARES:
        _refuse('its shares are not a whole number')
    if rate is not None and not (isinstance(rate, str) and _RATE.fullmatch(rate)):
        _refuse('its fee rate is not a percentage written as text')
    return Borrow(generated, shares, None if rate is None else Decimal(rate))


def borrow_refusal(borrow: Borrow, shares: int, now: datetime) -> str:
    """Say why an order that sells first must not be sent, or return an empty string."""
    age = now - borrow.generated
    if age > BORROW_AGE:
        return 'the borrow list is too old'
    if age < -AHEAD:
        return 'the borrow list is from the future'
    if borrow.shares is None:
        return 'the stock is not on the borrow list'
    if borrow.shares < BORROW_MULTIPLE * shares:
        return 'too few shares can be borrowed'
    return ''


def read_restriction(path: Path, symbol: str, now: datetime) -> Restriction:
    """Return whether the restricted list names a stock, or raise `ListError`.

    A list that is too old, or from the future, does not say.
    """
    generated, row = _read(path, symbol)
    if not -AHEAD <= now - generated <= RESTRICTED_AGE:
        _refuse('it is too old, or from the future')
    triggered = None if row is None else row.get('triggered_at')
    moment = None if triggered is None else _moment(triggered)
    if moment is not None and moment - now > AHEAD:
        _refuse('it names a restriction from the future')
    return Restriction(generated, listed=row is not None, triggered_at=moment)
