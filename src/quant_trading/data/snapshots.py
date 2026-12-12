"""Store each price download as a full-history snapshot (design section 4.6).

IB rewrites a series after a split, and `ADJUSTED_LAST` after every dividend,
so a download is never appended to an older one. Each download is kept as its
own file, named by its download time and the hash of its content. The newest
is the current series, and the older ones stay. pyarrow reads and writes the
files against one fixed schema; polars is what the checks compute with.
"""

import decimal
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import cast
lazy from collections.abc import Mapping, Sequence

lazy import polars as pl
lazy import pyarrow as pa
lazy import pyarrow.parquet as pq

from quant_trading.common.checks import require_contract_id

FORMAT_VERSION = '1'
PRICE_PLACES = 6
"""Prices are stored as decimals with this many places."""
_PRICE_DIGITS = 18
_MAX_PRICE = Decimal(10) ** (_PRICE_DIGITS - PRICE_PLACES)
_COLUMNS = ('day', 'open', 'high', 'low', 'close')
_WIDE = decimal.Context(prec=40)
_STAMP = '%Y%m%dT%H%M%S%fZ'
_NAME = re.compile(
    r'(?P<contract_id>[1-9][0-9]*)-(?P<series>[a-z_]+)-(?P<stamp>[0-9]{8}T[0-9]{12}Z)-'
    r'(?P<digest>[0-9a-f]{64})\.parquet'
)


class Series(StrEnum):
    """Which of IB's daily series a snapshot holds."""

    TRADES = 'trades'
    """Adjusted for splits only; share counts use its latest close."""
    ADJUSTED_LAST = 'adjusted_last'
    """Adjusted for splits and dividends; signals and backtests use it."""


class SnapshotError(ValueError):
    """A snapshot that cannot be written, or a file that is not the snapshot it claims to be."""


@dataclass(frozen=True, slots=True)
class Bar:
    """One session's prices."""

    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class SnapshotRef:
    """What a snapshot file's name says about it."""

    path: Path
    contract_id: int
    series: Series
    downloaded_at: datetime
    digest: str
    """The SHA-256 of the content, in hexadecimal."""

    @property
    def name(self) -> str:
        """Return the file's name, which a batch records as its snapshot."""
        return self.path.name


def _schema() -> pa.Schema:
    """Return the one schema every snapshot file has."""
    price = pa.decimal128(_PRICE_DIGITS, PRICE_PLACES)
    return pa.schema(
        [
            pa.field('day', pa.date32(), nullable=False),
            *(pa.field(name, price, nullable=False) for name in _COLUMNS[1:]),
        ]
    )


def _price(name: str, day: date, value: object) -> Decimal:
    """Return a price as it will be stored, refusing one that storing would change."""
    if type(value) is not Decimal or not value.is_finite():
        message = f'the {name} of {day} must be a finite Decimal, got {value!r}'
        raise TypeError(message)
    exponent = value.as_tuple().exponent
    if not 0 < value < _MAX_PRICE or (
        isinstance(exponent, int) and exponent < -PRICE_PLACES
    ):
        message = (
            f'the {name} of {day} must be above zero, below {_MAX_PRICE} and have '
            f'at most {PRICE_PLACES} decimal places, got {value}'
        )
        raise SnapshotError(message)
    return value.quantize(Decimal(1).scaleb(-PRICE_PLACES), context=_WIDE)


def _rows(bars: Sequence[Bar]) -> list[tuple[date, Decimal, Decimal, Decimal, Decimal]]:
    """Return the bars as stored rows, refusing bars that cannot be a price history."""
    if not bars:
        message = 'a snapshot needs at least one bar'
        raise SnapshotError(message)
    rows: list[tuple[date, Decimal, Decimal, Decimal, Decimal]] = []
    for bar in bars:
        if type(bar.day) is not date:
            message = f'a bar needs a date for its day, got {bar.day!r}'
            raise TypeError(message)
        if rows and not rows[-1][0] < bar.day:
            message = f'bars are not in order of day at {bar.day}'
            raise SnapshotError(message)
        opened, high, low, close = (
            _price(name, bar.day, getattr(bar, name)) for name in _COLUMNS[1:]
        )
        if not low <= min(opened, close) <= max(opened, close) <= high:
            message = (
                f'the bar of {bar.day} has its open or close outside its low and high'
            )
            raise SnapshotError(message)
        rows.append((bar.day, opened, high, low, close))
    return rows


def _digest(
    contract_id: int, series: Series, rows: Sequence[tuple[object, ...]]
) -> str:
    """Return the hash of a snapshot's content: its instrument, its series and its rows."""
    lines = [f'{FORMAT_VERSION}|{contract_id}|{series}']
    lines += ['|'.join(str(value) for value in row) for row in rows]
    return hashlib.sha256('\n'.join(lines).encode('ascii')).hexdigest()


def _is_moment(value: object) -> bool:
    """Tell whether a value is a time with a time zone."""
    return isinstance(value, datetime) and value.utcoffset() is not None


def _stamp(downloaded_at: datetime) -> str:
    """Return a download time as it appears in a file name, in UTC."""
    if not _is_moment(downloaded_at):
        message = (
            f'downloaded_at must be a time with a time zone, got {downloaded_at!r}'
        )
        raise TypeError(message)
    return downloaded_at.astimezone(UTC).strftime(_STAMP)


def parse_name(path: Path) -> SnapshotRef:
    """Read a snapshot file's name; refuse a name of another shape."""
    match = _NAME.fullmatch(path.name)
    if match is None or match['series'] not in set(Series):
        message = f'{path.name} is not a snapshot file name'
        raise SnapshotError(message)
    try:
        downloaded_at = datetime.strptime(match['stamp'], _STAMP).replace(tzinfo=UTC)
    except ValueError as error:
        message = f'{path.name} is not a snapshot file name'
        raise SnapshotError(message) from error
    return SnapshotRef(
        path,
        int(match['contract_id']),
        Series(match['series']),
        downloaded_at,
        match['digest'],
    )


def write_snapshot(
    directory: Path,
    *,
    contract_id: int,
    series: Series,
    bars: Sequence[Bar],
    downloaded_at: datetime,
) -> SnapshotRef:
    """Write a full-history download as a new snapshot file and return its reference.

    The file is written under a temporary name and renamed, so another run
    never sees half a file. An existing file of the same name is read back
    and left alone: it holds the same content, since the name carries the
    hash. A download that is not later than the newest stored one is
    refused, because it would not become the current series.
    """
    require_contract_id('contract_id', contract_id)
    series = Series(series)
    rows = _rows(list(bars))
    digest = _digest(contract_id, series, rows)
    path = (
        directory / f'{contract_id}-{series}-{_stamp(downloaded_at)}-{digest}.parquet'
    )
    reference = parse_name(path)
    if path.exists():
        read_snapshot(path)
        return reference
    earlier = snapshots(directory, contract_id, series)
    if earlier and earlier[-1].downloaded_at >= reference.downloaded_at:
        message = (
            f'{earlier[-1].name} was downloaded at or after this one, '
            'which would therefore not become the current series'
        )
        raise SnapshotError(message)
    columns = {
        name: [row[index] for row in rows] for index, name in enumerate(_COLUMNS)
    }
    table = pa.Table.from_pydict(columns, schema=_schema())
    descriptor, temporary = tempfile.mkstemp(
        dir=directory, prefix='.writing-', suffix='.tmp'
    )
    os.close(descriptor)
    try:
        pq.write_table(table, Path(temporary), compression='zstd')
        with Path(temporary).open('rb') as written:
            os.fsync(written.fileno())
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return reference


def read_snapshot(path: Path) -> pl.DataFrame:
    """Read a snapshot file and return its bars, oldest first.

    The file must have exactly the snapshot schema, its content must hash
    to the digest in its name, and its bars must pass the checks they passed
    when written. A file that was changed, cut short or renamed is refused.
    """
    reference = parse_name(path)
    try:
        table = pq.read_table(path)
        matches = table.schema.equals(_schema())
        columns = table.to_pydict() if matches else {}
    except (OSError, ValueError, OverflowError) as error:
        message = f'{path.name} cannot be read as a snapshot: {error}'
        raise SnapshotError(message) from error
    if not matches:
        message = f'{path.name} does not have the snapshot schema'
        raise SnapshotError(message)
    rows = list(zip(*(columns[name] for name in _COLUMNS), strict=True))
    if _digest(reference.contract_id, reference.series, rows) != reference.digest:
        message = f'the content of {path.name} does not match the hash in its name'
        raise SnapshotError(message)
    try:
        _rows(
            [
                Bar(*cast('tuple[date, Decimal, Decimal, Decimal, Decimal]', row))
                for row in rows
            ]
        )
    except TypeError as error:
        raise SnapshotError(str(error)) from error
    return _frame(columns)


def _frame(columns: Mapping[str, Sequence[object]]) -> pl.DataFrame:
    """Return checked columns as the one frame every reader of a series takes."""
    price = pl.Decimal(_PRICE_DIGITS, PRICE_PLACES)
    return pl.DataFrame(
        dict(columns), schema={'day': pl.Date, **dict.fromkeys(_COLUMNS[1:], price)}
    )


def frame(bars: Sequence[Bar]) -> pl.DataFrame:
    """Return a download as `read_snapshot` would return it once stored.

    The run checks a download before it stores it, and a download that fails
    is never stored. The bars pass the checks they would pass when written.
    """
    rows = _rows(list(bars))
    return _frame(
        {name: [row[index] for row in rows] for index, name in enumerate(_COLUMNS)}
    )


def snapshots(directory: Path, contract_id: int, series: Series) -> list[SnapshotRef]:
    """Return the snapshots of one series of one instrument, oldest download first.

    The last one is the current series; the one before it is what the
    snapshot comparison uses. Files with other names are ignored.
    """
    require_contract_id('contract_id', contract_id)
    series = Series(series)
    found: list[SnapshotRef] = []
    for path in directory.iterdir():
        try:
            reference = parse_name(path)
        except SnapshotError:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        if (reference.contract_id, reference.series) == (contract_id, series):
            found.append(reference)
    return sorted(
        found, key=lambda reference: (reference.downloaded_at, reference.digest)
    )


def closes(frame: pl.DataFrame) -> list[tuple[date, Decimal]]:
    """Return a snapshot's closes as the signal takes them."""
    days = frame.get_column('day').to_list()
    prices = frame.get_column('close').to_list()
    return list(zip(days, prices, strict=True))
