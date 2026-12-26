"""The borrow list and the restricted list, both written by something else."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.instructions.lists import (
    Borrow,
    ListError,
    borrow_refusal,
    read_borrow,
    read_restriction,
)

if TYPE_CHECKING:
    from pathlib import Path

NOW = datetime(2026, 3, 3, 14, tzinfo=UTC)
ROW: dict[str, Any] = {'symbol': 'FAKECO', 'shares': 300, 'fee_rate': '1.25'}


def write(folder: Path, **changes: Any) -> Path:
    """Write a good list with some keys changed."""
    values: dict[str, Any] = {'schema': 1, 'generated': NOW.isoformat(), 'rows': [ROW]}
    values |= changes
    path = folder / 'list.json'
    path.write_text(json.dumps(values), encoding='utf-8')
    return path


def test_a_row_is_found_and_a_missing_stock_is_told(tmp_path: Path):
    """What the rows of other stocks say besides their name does not matter."""
    path = write(tmp_path, rows=[{'symbol': 'odd one', 'shares': '>1'}, ROW])

    assert read_borrow(path, 'FAKECO') == Borrow(NOW, 300, Decimal('1.25'))
    assert read_borrow(path, 'FAKEXA') == Borrow(NOW, None, None)


def test_the_restricted_list_names_a_stock_or_not(tmp_path: Path):
    """When it was triggered is a moment, and nothing else is taken for one."""
    path = write(tmp_path, rows=[{'symbol': 'FAKECO', 'triggered_at': NOW.isoformat()}])

    found, other = (read_restriction(path, name, NOW) for name in ('FAKECO', 'FAKEXA'))

    assert (found.listed, found.triggered_at) == (True, NOW)
    assert (other.listed, other.triggered_at) == (False, None)


@pytest.mark.parametrize(
    'changes',
    [
        {'schema': 2},
        {'schema': True},
        {'rows': {}},
        {'generated': '2026-03-03T09:00:00'},
        {'generated': None},
        {'rows': [ROW, ROW]},
        {'rows': ['x', ROW]},
        {'rows': [ROW, {'symbo': 'FAKEXA'}]},
        {'rows': [ROW, {'symbol': 7}]},
        {'rows': [ROW | {'shares': -1}]},
        {'rows': [ROW | {'shares': True}]},
        {'rows': [ROW | {'fee_rate': 'NaN'}]},
    ],
)
def test_a_list_of_another_form_is_refused(tmp_path: Path, changes: dict[str, Any]):
    """The message names no path."""
    with pytest.raises(ListError) as refusal:
        read_borrow(write(tmp_path, **changes), 'FAKECO')

    assert str(tmp_path) not in str(refusal.value)


@pytest.mark.parametrize('content', [b'', b'[]', b'\xff', b'[' * 100_000])
def test_a_file_that_is_no_list_is_refused(tmp_path: Path, content: bytes):
    """As when it is read half written."""
    path = tmp_path / 'list.json'
    path.write_bytes(content)

    with pytest.raises(ListError):
        read_restriction(path, 'FAKECO', NOW)


@pytest.mark.parametrize(
    ('age', 'shares', 'says'),
    [
        (timedelta(minutes=30), 30, ''),
        (timedelta(minutes=30, seconds=1), 30, 'too old'),
        (timedelta(minutes=-2), 30, ''),
        (timedelta(minutes=-2, seconds=-1), 30, 'from the future'),
        (timedelta(0), 29, 'too few'),
        (timedelta(0), None, 'not on the borrow list'),
    ],
)
def test_shares_must_be_there_three_times_and_lately(
    age: timedelta, shares: int | None, says: str
):
    """For an order of ten shares."""
    refusal = borrow_refusal(Borrow(NOW - age, shares, None), 10, NOW)

    assert says in refusal
    assert bool(says) == bool(refusal)


@pytest.mark.parametrize(
    'content',
    [
        '{"schema": 1, "schema": 1, "generated": "T", "rows": []}',
        '{"schema": 1, "generated": "T", "rows": [{"symbol": "FAKECO", "a": 0, "a": 3}]}',
    ],
)
def test_a_key_given_twice_is_refused(tmp_path: Path, content: str):
    """Python would keep the last one and say nothing."""
    path = tmp_path / 'list.json'
    path.write_text(content.replace('"T"', f'"{NOW.isoformat()}"'), encoding='utf-8')

    with pytest.raises(ListError, match='a key twice'):
        read_borrow(path, 'FAKECO')


@pytest.mark.parametrize(
    'changes',
    [
        {'generated': '2000-01-01T00:00:00+00:00'},
        {'generated': (NOW + timedelta(minutes=3)).isoformat()},
        {'generated': (NOW - timedelta(hours=24, seconds=1)).isoformat()},
        {'rows': [{'symbol': 'FAKECO', 'triggered_at': 'DU0000000'}]},
        {'rows': [{'symbol': 'FAKECO', 'triggered_at': '2026-03-03T09:00:00'}]},
    ],
)
def test_a_restricted_list_that_says_nothing_about_now_is_refused(
    tmp_path: Path, changes: dict[str, Any]
):
    """The result then leaves open whether the stock was restricted."""
    with pytest.raises(ListError):
        read_restriction(write(tmp_path, **changes), 'FAKECO', NOW)
