"""One rule: every report about an order fits both lists, or it ended without news."""

from decimal import Decimal

import pytest

from quant_trading.instruction_broker.progress import Identity, Progress

CLIENT = 17
OWN = (CLIENT, 51, 53)
FOREIGN = (18, 60, 61)
D = Decimal

type Shown = tuple[Identity, str, Decimal | None]
"""An order, its status and its filled quantity in one list."""


def show(progress: Progress, *orders: Shown) -> None:
    """Send one whole list. A row without a quantity comes without a status."""
    for identity, status, filled in orders:
        progress.row(identity, status)
        if filled is not None:
            progress.status(identity, status, filled)
    progress.end()


def read(progress: Progress, *orders: Shown) -> None:
    """Ask for one list and take it as the whole read."""
    progress.start()
    show(progress, *orders)
    progress.settle()


ROWS: list[Shown] = [(OWN, 'Submitted', D(3)), (FOREIGN, 'PreSubmitted', D(2))]


@pytest.fixture
def progress() -> Progress:
    """Stand after the first list and the request for positions."""
    seen = Progress(CLIENT)
    show(seen, ROWS[0])
    read(seen, *ROWS)
    seen.positions_requested = True
    return seen


def test_same_lists(progress: Progress):
    """Partial fills from before the command, repeated in any number, are no news."""
    progress.status(OWN, 'Submitted', D(3))
    for filled in (None, D('NaN')):
        progress.status(OWN, 'Submitted', filled)
    read(progress, *reversed(ROWS))
    assert not progress.doubtful


@pytest.mark.parametrize('missing', [0, 1])
def test_order_gone(progress: Progress, missing: int):
    """No message has to say why an order is not in the second list."""
    read(progress, ROWS[1 - missing])
    assert progress.doubtful


@pytest.mark.parametrize('identity', [(CLIENT, 70, 71), (18, 70, 71)])
def test_new_order(progress: Progress, identity: Identity):
    """An order only in the second list was not there with the positions."""
    read(progress, *ROWS, (identity, 'Submitted', D(0)))
    assert progress.doubtful


@pytest.mark.parametrize('status', ['Submitted', 'Filled', 'Cancelled'])
def test_more_filled(progress: Progress, status: str):
    """A higher quantity counts under every status, and is never taken back."""
    progress.status(OWN, status, D(4))
    assert progress.doubtful
    read(progress, *ROWS)
    assert progress.doubtful


def test_other_working_status(progress: Progress):
    """The order did something between the lists. The rest may still be coming."""
    read(progress, (OWN, 'PreSubmitted', D(3)), ROWS[1])
    assert progress.doubtful


@pytest.mark.parametrize('ended', [None, D(3)])
def test_ended_without_a_new_fill(progress: Progress, ended: Decimal | None):
    """Only a total proves that an order left the list without trading."""
    progress.status(OWN, 'Cancelled', ended)
    read(progress, ROWS[1])
    assert progress.doubtful is (ended is None)


def test_final_row_without_a_quantity(progress: Progress):
    """A final row in the second list does not say how much was filled."""
    read(progress, (OWN, 'Cancelled', None), ROWS[1])
    assert progress.doubtful


@pytest.mark.parametrize(
    'lists',
    [
        [[], [ROWS[0]]],
        [[ROWS[0]], []],
        [[ROWS[0], ROWS[0]], []],
    ],
)
def test_own_order_in_one_of_two_lists(
    lists: list[list[Shown]],
):
    """The unasked list and every answer have an own order, or it is gone."""
    progress = Progress(CLIENT)
    progress.positions_requested = True
    progress.start()
    for rows in lists:
        show(progress, *rows)
    progress.settle()
    assert progress.doubtful


def test_old_row_beside_the_second_list():
    """An unasked row in the second read does not replace the answer's own."""
    progress = Progress(CLIENT)
    read(progress, ROWS[0])
    progress.positions_requested = True
    progress.start()
    show(progress, ROWS[0])
    show(progress)
    progress.settle()
    assert progress.doubtful


def test_own_order_completed_without_a_client():
    """A completed order can lack its client id. Later rows have it."""
    progress = Progress(CLIENT)
    progress.past((0, 0, 53), D(3))
    progress.positions_requested = True
    progress.start()
    show(progress, ROWS[0])
    show(progress)
    progress.settle()
    assert progress.doubtful


def test_empty_marker_before_the_first_request():
    """An early marker without rows says nothing about the orders."""
    progress = Progress(CLIENT)
    progress.end()
    for _ in range(2):
        read(progress, ROWS[0])
        progress.positions_requested = True
    assert not progress.doubtful


@pytest.mark.parametrize('first', [0, 1])
def test_foreign_order_in_one_of_two_lists(first: int):
    """The unasked list has no orders of other clients."""
    progress = Progress(CLIENT)
    for _ in range(2):
        progress.start()
        for number in range(2):
            show(progress, *(ROWS if number == first else ROWS[:1]))
        progress.settle()
        progress.positions_requested = True
    assert not progress.doubtful


def test_rows_before_the_first_request():
    """The end of the unasked list can come after the request."""
    progress = Progress(CLIENT)
    progress.row(OWN, 'Submitted')
    progress.start()
    progress.end()
    show(progress, ROWS[0])
    progress.settle()
    progress.positions_requested = True
    assert not progress.doubtful


@pytest.mark.parametrize('status', ['Submitted', 'Filled'])
def test_status_without_a_row(progress: Progress, status: str):
    """No list explains this fill."""
    progress.status((CLIENT, 80, 81), status, D(3))
    read(progress, *ROWS)
    assert progress.doubtful


def test_final_status_during_the_first_read():
    """No list or past fill read so far explains it."""
    progress = Progress(CLIENT)
    progress.start()
    progress.status(OWN, 'Filled', D(10))
    show(progress)
    progress.settle()
    progress.positions_requested = True
    assert progress.doubtful


def test_known_order_leaves_the_list():
    """An earlier execution does not explain why a listed order is gone."""
    progress = Progress(CLIENT)
    progress.past(OWN, D(3))
    read(progress, ROWS[0])
    progress.positions_requested = True
    read(progress)
    assert progress.doubtful


@pytest.mark.parametrize('filled', [D(0), D(10)])
def test_old_final_status(filled: Decimal):
    """Before the first request it is only a repeat of something past."""
    progress = Progress(CLIENT)
    progress.status(OWN, 'Filled', filled)
    read(progress)
    progress.positions_requested = True
    read(progress)
    assert not progress.doubtful


@pytest.mark.parametrize(
    ('status', 'filled', 'doubtful'),
    [
        ('Filled', D(9), False),
        ('Filled', D(10), False),
        ('Submitted', D(10), False),
        ('Filled', D(11), True),
    ],
)
def test_known_past_fill(status: str, filled: Decimal, *, doubtful: bool):
    """The completed orders and executions explain a status, up to their total."""
    progress = Progress(CLIENT)
    for count in (D(4), D(10), None):
        progress.past((0, 0, 53), count)
    read(progress)
    progress.positions_requested = True
    progress.status(OWN, status, filled)
    read(progress)
    assert progress.doubtful is doubtful


def test_execution_beyond_the_status(progress: Progress):
    """An execution can report the fill before the status does."""
    progress.past(OWN, D(3))
    assert not progress.doubtful
    progress.past(OWN, D(5))
    assert progress.doubtful


@pytest.mark.parametrize('end', ['Filled', 'Cancelled', 'ApiCancelled'])
def test_working_after_the_end(end: str):
    """A finished order cannot work again, with or without positions."""
    progress = Progress(CLIENT)
    progress.status(OWN, end, D(0))
    progress.status(OWN, end, D(0))
    assert not progress.doubtful
    progress.row(OWN, 'Submitted')
    assert progress.doubtful


def test_fill_matters_only_with_positions():
    """A command that reads no positions can watch an order fill."""
    progress = Progress(CLIENT)
    progress.status(OWN, 'Submitted', D(3))
    progress.status(OWN, 'Filled', D(10))
    assert not progress.doubtful
    progress.positions_requested = True
    assert progress.doubtful


def test_permanent_id_comes_later(progress: Progress):
    """An order keeps its history when its permanent id arrives."""
    progress.status((CLIENT, 51, 0), 'Submitted', D(3))
    progress.status((CLIENT, 0, 53), 'Submitted', D(3))
    read(progress, *ROWS)
    assert not progress.doubtful
    progress.status((CLIENT, 51, 0), 'Submitted', D(4))
    assert progress.doubtful


def test_reused_order_id():
    """Another permanent id is another order, even under the same order id."""
    progress = Progress(CLIENT)
    progress.past((CLIENT, 51, 52), D(10))
    read(progress, (OWN, 'Submitted', D(0)))
    progress.positions_requested = True
    progress.status(OWN, 'Filled', D(10))
    assert progress.doubtful
