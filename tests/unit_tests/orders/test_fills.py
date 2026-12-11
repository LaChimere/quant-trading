"""The fill merge of design section 4.1."""

import itertools
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.common.records import Fill
from quant_trading.orders.fills import (
    ExecutionId,
    FillConflictError,
    merge_fills,
    merged_quantity,
    split_execution_id,
)

SPY = 756733
NOW = datetime(2026, 6, 15, 13, 30, tzinfo=UTC)


def fill(execution_id: str, **changes: Any) -> Fill:
    """Describe an execution of four shares of one order."""
    facts: dict[str, Any] = {
        'execution_id': execution_id,
        'client_order_id': 'b1-1',
        'contract_id': SPY,
        'quantity': 4,
        'price': Decimal('512.34'),
        'at': NOW,
        'origin': 'api',
    }
    return Fill(**(facts | changes))


def test_an_execution_id_splits_at_its_final_period():
    """What comes after it is the revision."""
    assert split_execution_id('0000e0d5.6596b4c1.01.01') == ExecutionId(
        '0000e0d5.6596b4c1.01', 1
    )
    assert split_execution_id('0000e0d5.6596b4c1.01.12') == ExecutionId(
        '0000e0d5.6596b4c1.01', 12
    )
    assert split_execution_id('a.02') == ExecutionId('a', 2)


@pytest.mark.parametrize(
    'bad',
    ['', 'abc', 'abc.', '.01', 'abc.x1', 'abc.1a', 'abc.-1', 'abc. 1', 'abc.\u0661'],
)
def test_an_execution_id_of_another_shape_is_refused(bad: str):
    """A guess could count a correction as a second fill."""
    with pytest.raises(
        FillConflictError, match='does not end in a period and a number'
    ):
        split_execution_id(bad)
    with pytest.raises(FillConflictError):
        merge_fills([fill(bad)])


def test_the_same_execution_from_two_sources_counts_once():
    """The API today and the Flex query tomorrow; which copy is kept follows a rule."""
    from_api, from_flex = fill('a.01'), fill('a.01', origin='flex')

    assert merge_fills([from_api, from_flex]) == [from_api]
    assert merge_fills([from_flex, from_api]) == [from_api]


def test_leading_zeros_do_not_make_a_new_revision():
    """`.01` and `.1` are one revision, whichever comes first."""
    padded, bare = fill('a.01'), fill('a.1')

    assert merge_fills([padded, bare]) == [padded]
    assert merge_fills([bare, padded]) == [padded]
    with pytest.raises(
        FillConflictError, match='one revision with different contents'
    ) as conflict:
        merge_fills([padded, fill('a.1', price=Decimal(1))])
    assert conflict.value.execution_ids == ('a.01', 'a.1')


@pytest.mark.parametrize(
    'bad',
    [' a.1', 'a .1', 'a\t.1', 'a\x00.1', 'a\n.1', 'a.' + '9' * 10, 'a.' + '9' * 5000],
)
def test_an_execution_id_with_spaces_or_an_endless_number_is_refused(bad: str):
    """With the merge's own error, which names the id."""
    with pytest.raises(FillConflictError) as conflict:
        merge_fills([fill(bad)])
    assert conflict.value.execution_ids == (bad,)


@pytest.mark.parametrize(
    'changes',
    [
        {'quantity': 4.0},
        {'quantity': 0},
        {'quantity': True},
        {'price': 512.34},
        {'price': Decimal('NaN')},
        {'at': NOW.replace(tzinfo=None)},
        {'at': '2026-06-15'},
        {'contract_id': '756733'},
        {'client_order_id': None},
    ],
)
def test_a_fill_read_from_ib_must_have_usable_values(changes: dict[str, Any]):
    """Fills from the API have not passed the ledger's checks yet."""
    with pytest.raises(TypeError, match='not a usable fill'):
        merge_fills([fill('a.01'), fill('b.01', **changes)])


def test_a_conflict_names_the_executions_involved():
    """The owner-resolution event needs the evidence."""
    with pytest.raises(FillConflictError) as conflict:
        merge_fills([fill('a.01'), fill('b.01'), fill('a.02', quantity=5)])

    assert conflict.value.execution_ids == ('a.01', 'a.02')


def test_a_correction_replaces_the_execution_it_corrects():
    """Only the highest revision is kept, wherever it comes in the input."""
    first = fill('a.01')
    corrected = fill('a.02', price=Decimal('512.30'))
    again = fill('a.03', price=Decimal('512.31'), at=NOW + timedelta(seconds=5))

    for order in itertools.permutations([first, corrected, again]):
        assert merge_fills(order) == [again]


def test_ib_async_would_count_both_revisions_and_the_merge_does_not():
    """Two partial fills, the first corrected once: eight shares, not twelve."""
    fills = [fill('a.01'), fill('a.02', price=Decimal('512.30')), fill('b.01')]

    assert sum(item.quantity for item in fills) == 12
    assert merged_quantity(fills, 'b1-1') == 8


def test_different_executions_are_all_kept_oldest_first():
    """A different number before the final period is a different execution."""
    late = fill('a.02.01', at=NOW + timedelta(seconds=2))
    early = fill('a.01.01')
    middle = fill('b.01', at=NOW + timedelta(seconds=1))

    assert merge_fills([late, early, middle]) == [early, middle, late]


def test_revision_numbers_compare_as_numbers():
    """Revision 10 is later than revision 9."""
    ninth, tenth = fill('a.9'), fill('a.10', price=Decimal(500))

    assert merge_fills([tenth, ninth]) == [tenth]
    assert merge_fills([fill('a.01'), fill('a.1')]) == [fill('a.01')]


@pytest.mark.parametrize(
    'changes',
    [
        {'quantity': 5},
        {'price': Decimal('512.35')},
        {'at': NOW + timedelta(seconds=1)},
        {'contract_id': SPY + 1},
        {'client_order_id': 'b1-2'},
    ],
)
def test_one_execution_id_with_two_contents_is_a_contradiction(changes: dict[str, Any]):
    """Whichever came first, and even when a later revision exists."""
    one, other = fill('a.01'), fill('a.01', **changes)
    later = fill('a.02', quantity=4)

    for order in itertools.permutations([one, other]):
        with pytest.raises(FillConflictError):
            merge_fills(order)
    with pytest.raises(FillConflictError):
        merge_fills([later, fill('a.01'), fill('a.01', price=Decimal(1))])


@pytest.mark.parametrize(
    'changes', [{'quantity': 5}, {'contract_id': SPY + 1}, {'client_order_id': 'b1-2'}]
)
def test_a_correction_keeps_the_order_the_contract_and_the_shares(
    changes: dict[str, Any],
):
    """Otherwise it is not the same execution, and the owner decides."""
    first, odd = fill('a.01'), fill('a.02', **changes)

    for order in itertools.permutations([first, odd]):
        with pytest.raises(FillConflictError, match='is not a correction of the other'):
            merge_fills(order)


def test_a_correction_may_change_price_and_time():
    """That is what a correction is for."""
    corrected = fill(
        'a.02', price=Decimal('1.00'), at=NOW - timedelta(hours=1), origin='flex'
    )

    assert merge_fills([fill('a.01'), corrected]) == [corrected]


def test_the_merged_quantity_counts_one_orders_executions():
    """Other orders' fills are checked and left out."""
    fills = [
        fill('a.01'),
        fill('a.02'),
        fill('b.01', quantity=6),
        fill('c.01', client_order_id='b1-2', quantity=100),
    ]

    assert merged_quantity(fills, 'b1-1') == 10
    assert merged_quantity(fills, 'b1-2') == 100
    assert merged_quantity(fills, 'b9-9') == 0
    assert merged_quantity([], 'b1-1') == 0


def test_a_contradiction_in_another_orders_fills_still_stops_the_merge():
    """The evidence as a whole must make sense."""
    fills = [
        fill('a.01'),
        fill('c.01', client_order_id='b1-2'),
        fill('c.01', client_order_id='b1-3'),
    ]

    with pytest.raises(FillConflictError):
        merged_quantity(fills, 'b1-1')


def test_the_merge_does_not_depend_on_the_order_of_its_input():
    """Random executions with random revisions, shuffled."""
    rng = random.Random(20261211)  # noqa: S311 - a reproducible test, not cryptography
    for _ in range(300):
        fills = [
            fill(
                f'e{execution}.{revision:02d}',
                quantity=execution + 1,
                price=Decimal(500 + revision),
                at=NOW + timedelta(seconds=execution),
            )
            for execution in range(rng.randint(1, 5))
            for revision in rng.sample(range(1, 6), rng.randint(1, 4))
        ]
        expected: dict[int, Fill] = {}
        for item in fills:
            execution = item.quantity - 1
            if execution not in expected or item.price > expected[execution].price:
                expected[execution] = item
        shuffled = fills + rng.sample(fills, len(fills) // 2)
        rng.shuffle(shuffled)

        assert merge_fills(shuffled) == [expected[key] for key in sorted(expected)]
