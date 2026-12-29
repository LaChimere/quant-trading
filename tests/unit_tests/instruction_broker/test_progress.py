"""When positions can lack a fill, and when order reports contradict each other."""

from decimal import Decimal

import pytest

from quant_trading.instruction_broker.progress import Progress

ORDER = (17, 51, 53)
D = Decimal


@pytest.fixture
def progress() -> Progress:
    """Start after the positions were requested, with one order seen before."""
    seen = Progress()
    seen.row(ORDER, 'Submitted')
    seen.status(ORDER, 'Submitted', D(3))
    seen.positions_requested = True
    return seen


def test_repeats_are_not_fills(progress: Progress):
    """The same or an older quantity says nothing new."""
    for filled in (D(3), D(0), None, D('NaN')):
        progress.status(ORDER, 'Submitted', filled)
    progress.row(ORDER, 'Submitted')
    progress.settle([ORDER])
    progress.status(ORDER, 'Cancelled', D(3))
    progress.settle([])
    assert not progress.doubtful


@pytest.mark.parametrize('status', ['Submitted', 'Filled', 'Cancelled', 'Inactive'])
def test_more_filled(progress: Progress, status: str):
    """A higher quantity counts under every status, and is never taken back."""
    progress.status(ORDER, status, D(4))
    assert progress.doubtful
    progress.status(ORDER, status, D(4))
    progress.settle([ORDER])
    assert progress.doubtful


def test_fill_matters_only_with_positions():
    """A command that reads no positions can watch an order fill."""
    progress = Progress()
    progress.status(ORDER, 'Submitted', D(3))
    progress.status(ORDER, 'Filled', D(10))
    assert not progress.doubtful
    progress.positions_requested = True
    assert progress.doubtful


def test_first_report_after_the_request(progress: Progress):
    """A working order can show an old fill. A finished one is news."""
    other = (18, 60, 61)
    progress.row(other, 'Submitted')
    progress.status(other, 'Submitted', D(2))
    progress.status(other, 'Submitted', D(2))
    assert not progress.doubtful
    progress.status(other, 'Cancelled', D(2))
    assert progress.doubtful


@pytest.mark.parametrize('filled', [D(9), D(10)])
def test_known_past_fill(filled: Decimal):
    """The completed orders and executions read before explain a final status."""
    progress = Progress()
    other = (17, 60, 61)
    for count in (D(4), D(10), None):
        progress.past((0, 0, 61), count)
    progress.positions_requested = True
    progress.status(other, 'Filled', filled)
    assert not progress.doubtful


def test_execution_beyond_the_status(progress: Progress):
    """An execution can report the fill before the status does."""
    progress.past(ORDER, D(3))
    assert not progress.doubtful
    progress.past(ORDER, D(5))
    assert progress.doubtful


def test_order_leaves_the_list(progress: Progress):
    """IB sends no status for some fills, so a missing order is one."""
    progress.settle([ORDER])
    assert not progress.doubtful
    progress.settle([])
    assert progress.doubtful


def test_finished_row_without_a_quantity(progress: Progress):
    """A final row does not say how much was filled."""
    progress.row(ORDER, 'Cancelled')
    progress.settle([])
    assert progress.doubtful


@pytest.mark.parametrize('end', ['Filled', 'Cancelled', 'ApiCancelled'])
def test_working_after_the_end(end: str):
    """A finished order cannot work again, with or without positions."""
    progress = Progress()
    progress.status(ORDER, end, D(0))
    progress.status(ORDER, end, D(0))
    progress.settle([])
    assert not progress.doubtful
    progress.row(ORDER, 'Submitted')
    assert progress.doubtful


def test_permanent_id_comes_later(progress: Progress):
    """An order keeps its history when its permanent id arrives."""
    progress.status((17, 70, 0), 'PendingSubmit', D(0))
    progress.status((17, 70, 71), 'Submitted', D(0))
    progress.status((17, 0, 71), 'Submitted', D(0))
    assert not progress.doubtful
    progress.status((17, 70, 0), 'Submitted', D(1))
    assert progress.doubtful


def test_reused_order_id():
    """Another permanent id is another order, even under the same order id."""
    progress = Progress()
    progress.past((17, 80, 81), D(10))
    progress.positions_requested = True
    progress.status((17, 80, 82), 'Submitted', D(0))
    assert not progress.doubtful
    progress.status((17, 80, 82), 'Filled', D(10))
    assert progress.doubtful


def test_orders_without_any_id(progress: Progress):
    """Two unidentified orders are never taken for one."""
    progress.status((0, 0, 0), 'Cancelled', D(0))
    progress.status((0, 0, 0), 'Submitted', D(0))
    assert not progress.doubtful
