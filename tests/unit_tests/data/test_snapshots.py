"""The snapshot store of design section 4.6."""

import decimal
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quant_trading.data import snapshots as snapshots_module
from quant_trading.data.snapshots import (
    Bar,
    Series,
    SnapshotError,
    closes,
    frame,
    parse_name,
    read_snapshot,
    snapshots,
    write_snapshot,
)

if TYPE_CHECKING:
    from pathlib import Path

SPY = 756733
NOW = datetime(2026, 6, 12, 21, 30, 5, 123456, tzinfo=UTC)
FIRST = date(2026, 6, 8)


def bar(n: int, price: str = '512.34', **changes: Any) -> Bar:
    """Describe the bar of the n-th day after Monday 8 June 2026, around one price."""
    middle = Decimal(price)
    facts: dict[str, Any] = {
        'day': FIRST + timedelta(days=n),
        'open': middle,
        'high': middle + 1,
        'low': middle - 1,
        'close': middle,
    }
    return Bar(**(facts | changes))


WEEK = [
    bar(0, '510'),
    bar(1, '511.5'),
    bar(2, '509.25'),
    bar(3, '512.34'),
    bar(4, '513.000001'),
]


def write(directory: Path, bars: Any = WEEK, **changes: Any) -> Any:
    """Write a snapshot of SPY's TRADES series."""
    arguments: dict[str, Any] = {
        'contract_id': SPY,
        'series': Series.TRADES,
        'bars': bars,
        'downloaded_at': NOW,
    }
    arguments.update(changes)
    return write_snapshot(directory, **arguments)


def test_a_snapshot_reads_back_exactly_as_written(tmp_path: Path):
    """Days as dates, prices as decimals with six places, oldest first."""
    reference = write(tmp_path)

    frame = read_snapshot(reference.path)

    assert frame.schema == {
        'day': pl.Date,
        'open': pl.Decimal(18, 6),
        'high': pl.Decimal(18, 6),
        'low': pl.Decimal(18, 6),
        'close': pl.Decimal(18, 6),
    }
    assert frame.rows() == [(b.day, b.open, b.high, b.low, b.close) for b in WEEK]
    assert str(frame.get_column('close').to_list()[-1]) == '513.000001'
    assert closes(frame) == [(b.day, b.close) for b in WEEK]


def test_a_download_as_a_frame_is_what_reading_it_back_gives(tmp_path: Path):
    """The run checks a download before storing it, on the frame it would read back."""
    reference = write(tmp_path)

    assert frame(WEEK).equals(read_snapshot(reference.path))
    with pytest.raises(SnapshotError, match='at least one bar'):
        frame([])


def test_the_file_is_named_by_instrument_series_download_time_and_hash(tmp_path: Path):
    """A batch records this name as its snapshot."""
    reference = write(
        tmp_path, downloaded_at=NOW.astimezone(ZoneInfo('Asia/Singapore'))
    )

    assert reference.name.startswith('756733-trades-20260612T213005123456Z-')
    assert reference.name.endswith(f'{reference.digest}.parquet')
    assert len(reference.digest) == 64
    assert (reference.contract_id, reference.series, reference.downloaded_at) == (
        SPY,
        Series.TRADES,
        NOW,
    )
    assert parse_name(reference.path) == reference
    assert [p.name for p in tmp_path.iterdir()] == [reference.name]


def test_the_hash_covers_the_instrument_the_series_and_every_price(tmp_path: Path):
    """The same bars under another instrument or series are other content."""
    variants: list[dict[str, Any]] = [
        {},
        {'contract_id': SPY + 1},
        {'series': Series.ADJUSTED_LAST},
        {'bars': [*WEEK[:4], bar(4, '513.000002')]},
        {'bars': [*WEEK[:4], bar(4, '513.000001', low=Decimal(1))]},
        {'bars': WEEK[:4]},
        {'bars': [*WEEK[:4], bar(5, '513.000001')]},
    ]

    digests = {
        write(tmp_path, downloaded_at=NOW + timedelta(seconds=n), **changes).digest
        for n, changes in enumerate(variants)
    }

    assert len(digests) == len(variants)


def test_the_hash_recipe_does_not_change_unnoticed(tmp_path: Path):
    """Every stored file's name depends on it; changing it needs a new format version."""
    reference = write(tmp_path, bars=[bar(0, '510')])

    assert (
        reference.digest
        == '43c3f38c49dd101af47ac1f55cb30a5b1aef8bfdac9d7ea13a324660f6a88801'
    )


def test_a_download_that_is_not_later_than_the_newest_one_is_refused(tmp_path: Path):
    """It would be stored and yet not be the current series."""
    newest = write(tmp_path)

    for when in (NOW, NOW - timedelta(hours=1)):
        with pytest.raises(
            SnapshotError, match='would therefore not become the current series'
        ):
            write(tmp_path, bars=WEEK[:4], downloaded_at=when)
    assert snapshots(tmp_path, SPY, Series.TRADES) == [newest]
    write(tmp_path, series=Series.ADJUSTED_LAST, downloaded_at=NOW - timedelta(hours=1))


def test_an_existing_file_that_is_broken_is_not_reported_as_written(tmp_path: Path):
    """The same download cannot repair it, so the store must say so."""
    reference = write(tmp_path)
    reference.path.write_bytes(b'')

    with pytest.raises(SnapshotError, match='cannot be read as a snapshot'):
        write(tmp_path)


def test_bars_may_come_from_a_generator_and_none_at_all_is_refused(tmp_path: Path):
    """An empty history is not a snapshot."""
    reference = write(tmp_path, bars=(b for b in WEEK))

    assert read_snapshot(reference.path).height == len(WEEK)
    with pytest.raises(SnapshotError, match='at least one bar'):
        write(tmp_path, bars=iter([]), downloaded_at=NOW + timedelta(seconds=1))


def test_a_file_with_a_matching_hash_but_impossible_bars_is_refused(tmp_path: Path):
    """Someone could write such a file by hand; the bars are checked again on reading."""
    reference = write(tmp_path, bars=[bar(0, '510'), bar(1, '511')])
    crafted = [
        (FIRST + timedelta(days=1), Decimal('511.000000')),
        (FIRST, Decimal('510.000000')),
    ]
    rows = [(day, p, p + 1, p - 1, p) for day, p in crafted]
    digest = snapshots_module._digest(SPY, Series.TRADES, rows)
    forged = tmp_path / reference.name.replace(reference.digest, digest)
    columns = {
        name: [row[n] for row in rows]
        for n, name in enumerate(snapshots_module._COLUMNS)
    }
    pq.write_table(
        pa.Table.from_pydict(columns, schema=snapshots_module._schema()), forged
    )

    with pytest.raises(SnapshotError, match='not in order of day'):
        read_snapshot(forged)


def test_listing_passes_over_folders_and_links_with_a_snapshots_name(tmp_path: Path):
    """Only real files can be the current series."""
    reference = write(tmp_path)
    later = reference.name.replace('20260612T2130', '20260612T2230')
    (tmp_path / later).mkdir()
    (tmp_path / later.replace('T2230', 'T2330')).symlink_to(tmp_path / 'nowhere')

    assert snapshots(tmp_path, SPY, Series.TRADES) == [reference]


def test_the_stored_price_does_not_depend_on_the_callers_decimal_context(
    tmp_path: Path,
):
    """Six digits of precision would refuse to write 513.000001."""
    with decimal.localcontext(decimal.Context(prec=6)):
        reference = write(tmp_path)

    assert read_snapshot(reference.path).rows()[-1][-1] == Decimal('513.000001')


def test_the_hash_does_not_depend_on_when_or_how_the_prices_were_written(
    tmp_path: Path,
):
    """Trailing zeros and the download time are not content."""
    padded = [
        Bar(b.day, b.open + Decimal('0.000'), b.high, b.low, b.close) for b in WEEK
    ]

    first = write(tmp_path)
    later = write(tmp_path, bars=padded, downloaded_at=NOW + timedelta(days=7))
    assert later.path.exists()

    assert first.digest == later.digest
    assert first.name != later.name


def test_the_newest_download_is_the_current_series_and_older_ones_are_kept(
    tmp_path: Path,
):
    """Each download is a full history of its own; nothing is appended."""
    old = write(tmp_path, bars=WEEK[:4], downloaded_at=NOW - timedelta(days=7))
    new = write(tmp_path)
    write(tmp_path, series=Series.ADJUSTED_LAST)
    write(tmp_path, contract_id=SPY + 1)
    (tmp_path / 'notes.txt').write_text('not a snapshot')

    found = snapshots(tmp_path, SPY, Series.TRADES)

    assert found == [old, new]
    assert read_snapshot(old.path).height == 4
    assert snapshots(tmp_path, SPY + 2, Series.TRADES) == []


def test_writing_the_same_download_again_changes_nothing(tmp_path: Path):
    """Paper and live runs may download at the same time."""
    first = write(tmp_path)
    before = first.path.read_bytes()
    file_itself = first.path.stat().st_ino

    again = write(tmp_path)

    assert again == first
    assert first.path.read_bytes() == before
    assert first.path.stat().st_ino == file_itself
    assert len(list(tmp_path.iterdir())) == 1


def test_a_failed_write_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Not a half-written snapshot, and not a temporary file either."""

    def fail(*_: object, **__: object) -> None:
        message = 'disk full'
        raise OSError(message)

    monkeypatch.setattr('pyarrow.parquet.write_table', fail)

    with pytest.raises(OSError, match='disk full'):
        write(tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_a_snapshot_whose_content_was_changed_is_refused(tmp_path: Path):
    """The name carries the hash of what the file must hold."""
    reference = write(tmp_path)
    other = write(tmp_path, bars=WEEK[:4], downloaded_at=NOW + timedelta(seconds=1))
    reference.path.write_bytes(other.path.read_bytes())

    with pytest.raises(SnapshotError, match='does not match the hash in its name'):
        read_snapshot(reference.path)


def test_a_snapshot_under_another_instruments_name_is_refused(tmp_path: Path):
    """Renaming a file does not make it another instrument's history."""
    reference = write(tmp_path)
    renamed = tmp_path / reference.name.replace('756733-', '756734-')
    reference.path.rename(renamed)

    with pytest.raises(SnapshotError, match='does not match the hash in its name'):
        read_snapshot(renamed)


def test_a_file_that_is_cut_short_or_not_parquet_is_refused(tmp_path: Path):
    """With the store's own error."""
    reference = write(tmp_path)
    reference.path.write_bytes(reference.path.read_bytes()[:200])

    with pytest.raises(SnapshotError, match='cannot be read as a snapshot'):
        read_snapshot(reference.path)
    with pytest.raises(SnapshotError, match='cannot be read as a snapshot'):
        read_snapshot(tmp_path / reference.name.replace('756733-', '999-'))
    reference.path.write_text('these are notes, not a table ' * 40)
    with pytest.raises(SnapshotError, match='cannot be read as a snapshot'):
        read_snapshot(reference.path)


def test_a_parquet_file_with_another_schema_is_refused(tmp_path: Path):
    """Floats in place of decimals, as a careless tool would write them."""
    reference = write(tmp_path)
    reference.path.unlink()
    pl.DataFrame({'day': [FIRST], 'close': [512.34]}).write_parquet(reference.path)

    with pytest.raises(SnapshotError, match='does not have the snapshot schema'):
        read_snapshot(reference.path)


@pytest.mark.parametrize(
    'name',
    [
        'notes.txt',
        '756733-trades-20260612T213005123456Z-abc.parquet',
        '756733-volume-20260612T213005123456Z-' + 'a' * 64 + '.parquet',
        '756733-trades-20261340T213005123456Z-' + 'a' * 64 + '.parquet',
        '0-trades-20260612T213005123456Z-' + 'a' * 64 + '.parquet',
        '756733-trades-20260612T213005123456Z-' + 'A' * 64 + '.parquet',
    ],
)
def test_a_name_of_another_shape_is_not_a_snapshot(tmp_path: Path, name: str):
    """Reading refuses it, and listing passes over it."""
    (tmp_path / name).write_text('x')

    with pytest.raises(SnapshotError, match='is not a snapshot file name'):
        read_snapshot(tmp_path / name)
    assert snapshots(tmp_path, SPY, Series.TRADES) == []


@pytest.mark.parametrize(
    'bars',
    [
        [],
        [bar(1), bar(0)],
        [bar(0), bar(0)],
        [bar(0, high=Decimal(1))],
        [bar(0, low=Decimal(900))],
        [bar(0, open=Decimal(600))],
        [bar(0, close=Decimal('512.3400001'), high=Decimal(600))],
        [bar(0, close=Decimal(0), low=Decimal(0))],
        [bar(0, close=Decimal(-5), low=Decimal(-6))],
        [bar(0, high=Decimal(10**12))],
    ],
)
def test_bars_that_cannot_be_a_price_history_are_refused(tmp_path: Path, bars: Any):
    """Out of order, outside their own range, or changed by storing six places."""
    with pytest.raises(SnapshotError):
        write(tmp_path, bars=bars)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    'changes',
    [
        {'bars': [bar(0, close=512.34)]},
        {'bars': [bar(0, close=Decimal('NaN'))]},
        {'bars': [bar(0, day=datetime(2026, 6, 8, tzinfo=UTC))]},
        {'bars': [bar(0, day='2026-06-08')]},
        {'downloaded_at': NOW.replace(tzinfo=None)},
        {'downloaded_at': '2026-06-12'},
        {'contract_id': '756733'},
    ],
)
def test_wrong_kinds_of_values_are_refused(tmp_path: Path, changes: dict[str, Any]):
    """IB reports prices as floats; they are converted before they reach the store."""
    with pytest.raises(TypeError):
        write(tmp_path, **changes)
    assert list(tmp_path.iterdir()) == []


def test_an_unknown_series_is_refused(tmp_path: Path):
    """Only the two the design names."""
    with pytest.raises(ValueError, match='is not a valid Series'):
        write(tmp_path, series='midpoint')


def test_importing_the_store_does_not_load_the_data_libraries():
    """Pyarrow and polars are large; only reading or writing a snapshot should pay for them."""
    code = (
        'import sys, quant_trading.data.snapshots; '
        "print(sorted({'pyarrow', 'polars'} & set(sys.modules)))"
    )

    done = subprocess.run(  # noqa: S603 - a fixed command, this interpreter
        [sys.executable, '-c', code], capture_output=True, text=True, check=True
    )

    assert done.stdout.strip() == '[]'
