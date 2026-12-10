"""The SQLite ledger of design sections 4.1 and 4.4."""

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from quant_trading.ledger import (
    SCHEMA_VERSION,
    Fill,
    Ledger,
    LedgerError,
    NewBatch,
    OrderUpdate,
)
from quant_trading.orders import Order, Side
from quant_trading.states import BatchState, InvalidTransitionError, OrderState, Source

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ACCOUNT = 'DU0000001'
OTHER_ACCOUNT = 'DU0000002'
SPY = 756733
NOW = datetime(2026, 6, 12, 22, 0, tzinfo=UTC)
BUY = Order(SPY, Side.BUY, 10)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    """Open a new ledger file."""
    opened = Ledger.open(tmp_path / 'ledger.sqlite')
    yield opened
    opened.close()


def new_batch(batch_id: str = 'b1', account: str = ACCOUNT, **changes: Any) -> NewBatch:
    """Describe a weekly batch evaluated on Friday 12 June 2026."""
    facts: dict[str, Any] = {
        'batch_id': batch_id,
        'account': account,
        'manual': False,
        'evaluation_day': date(2026, 6, 12),
        'fill_session': date(2026, 6, 15),
        'cutoff': datetime(2026, 6, 15, 13, 28, tzinfo=UTC),
    }
    return NewBatch(**(facts | changes))


def sent_batch(ledger: Ledger, batch_id: str = 'b1', account: str = ACCOUNT) -> str:
    """Create, approve and send a batch with one buy; return the order's id."""
    order_id = f'{batch_id}-1'
    ledger.create_batch(new_batch(batch_id, account), at=NOW)
    ledger.set_batch_state(batch_id, BatchState.APPROVED, at=NOW)
    ledger.plan_orders(batch_id, [(order_id, BUY)], at=NOW)
    return order_id


def update(
    state: OrderState,
    filled: int = 0,
    source: Source = Source.IB_RECORD,
    note: str = '',
) -> OrderUpdate:
    """Describe an order update."""
    return OrderUpdate(state, filled, source, note)


# Batches.


def test_a_new_batch_is_prepared_and_reads_back_as_written(ledger: Ledger):
    """Times come back as the same moments, in UTC."""
    cutoff = datetime(2026, 6, 15, 9, 28, tzinfo=ZoneInfo('America/New_York'))

    ledger.create_batch(new_batch(cutoff=cutoff, manual=True), at=NOW)

    batch = ledger.batch('b1')
    assert (batch.batch_id, batch.account, batch.state, batch.manual) == (
        'b1',
        ACCOUNT,
        BatchState.PREPARED,
        True,
    )
    assert (batch.evaluation_day, batch.fill_session) == (
        date(2026, 6, 12),
        date(2026, 6, 15),
    )
    assert batch.cutoff == cutoff
    assert batch.cutoff.utcoffset() == timedelta(0)


def test_a_batch_id_is_used_once(ledger: Ledger):
    """The id goes into each order's reference at IB."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(LedgerError, match='already exists'):
        ledger.create_batch(new_batch(), at=NOW)


def test_the_fill_session_is_after_the_evaluation_day(ledger: Ledger):
    """Orders fill at the next open."""
    with pytest.raises(LedgerError, match='after the evaluation day'):
        ledger.create_batch(new_batch(fill_session=date(2026, 6, 12)), at=NOW)


@pytest.mark.parametrize(
    'changes',
    [
        {'batch_id': ''},
        {'account': None},
        {'manual': 1},
        {'evaluation_day': '2026-06-12'},
        {'fill_session': datetime(2026, 6, 15, tzinfo=UTC)},
        {'cutoff': NOW.replace(tzinfo=None)},
        {'cutoff': '2026-06-15T13:28:00+00:00'},
    ],
)
def test_a_batch_with_a_wrong_kind_of_value_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """SQLite would store almost anything."""
    with pytest.raises(TypeError):
        ledger.create_batch(new_batch(**changes), at=NOW)


def test_an_unknown_batch_is_an_error(ledger: Ledger):
    """Not an empty answer."""
    with pytest.raises(LedgerError, match='no batch nope'):
        ledger.batch('nope')


def test_a_batch_follows_the_state_model(ledger: Ledger):
    """A rejected batch cannot be approved afterwards."""
    ledger.create_batch(new_batch(), at=NOW)
    ledger.set_batch_state('b1', BatchState.REJECTED, at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)
    assert ledger.batch('b1').state is BatchState.REJECTED


@pytest.mark.parametrize('state', [BatchState.SENT, BatchState.CLOSED])
def test_sent_and_closed_are_not_set_directly(ledger: Ledger, state: BatchState):
    """Each depends on the batch's orders."""
    ledger.create_batch(new_batch(), at=NOW)
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)

    with pytest.raises(LedgerError, match='use plan_orders or close_batch'):
        ledger.set_batch_state('b1', state, at=NOW)


def test_planning_orders_sends_the_batch(ledger: Ledger):
    """A batch is sent once its orders are planned."""
    sell = Order(SPY + 1, Side.SELL, 3)
    ledger.create_batch(new_batch(), at=NOW)
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)

    ledger.plan_orders('b1', [('b1-1', sell), ('b1-2', BUY)], at=NOW)

    assert ledger.batch('b1').state is BatchState.SENT
    records = ledger.orders('b1')
    assert [
        (r.client_order_id, r.order, r.state, r.filled_quantity) for r in records
    ] == [
        ('b1-1', sell, OrderState.PLANNED, 0),
        ('b1-2', BUY, OrderState.PLANNED, 0),
    ]
    assert (
        records[0].client_id,
        records[0].venue_order_id,
        records[0].cancel_requested_at,
    ) == (None, None, None)


def test_a_batch_is_not_sent_without_an_order(ledger: Ledger):
    """A sent batch could never close."""
    ledger.create_batch(new_batch(), at=NOW)
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)

    with pytest.raises(LedgerError, match='at least one order'):
        ledger.plan_orders('b1', [], at=NOW)
    assert ledger.batch('b1').state is BatchState.APPROVED


def test_only_an_approved_batch_is_sent(ledger: Ledger):
    """No order is planned without an approval."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.plan_orders('b1', [('b1-1', BUY)], at=NOW)
    assert ledger.orders('b1') == []


def test_a_repeated_order_id_plans_nothing_and_leaves_the_batch_approved(
    ledger: Ledger,
):
    """Orders and the batch state change together or not at all."""
    ledger.create_batch(new_batch(), at=NOW)
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.plan_orders('b1', [('b1-1', BUY), ('b1-1', BUY)], at=NOW)

    assert ledger.batch('b1').state is BatchState.APPROVED
    assert ledger.orders('b1') == []


# One unfinished batch per account.


@pytest.mark.parametrize(
    ('state', 'filled'),
    [
        (OrderState.PLANNED, 0),
        (OrderState.SUBMITTED, 0),
        (OrderState.PARTIALLY_FILLED, 4),
        (OrderState.SUBMIT_UNKNOWN, 0),
    ],
)
def test_an_unfinished_order_blocks_a_new_batch_on_its_account(
    ledger: Ledger, state: OrderState, filled: int
):
    """Until recovery settles it."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(state, filled), at=NOW)

    assert ledger.account_is_blocked(ACCOUNT)
    with pytest.raises(LedgerError, match='unfinished order or an open difference'):
        ledger.create_batch(new_batch('b2'), at=NOW)


def test_paper_and_live_do_not_block_each_other(ledger: Ledger):
    """The rule is per account."""
    sent_batch(ledger)

    assert not ledger.account_is_blocked(OTHER_ACCOUNT)
    ledger.create_batch(new_batch('b2', OTHER_ACCOUNT), at=NOW)


@pytest.mark.parametrize(
    ('state', 'filled'),
    [(OrderState.FILLED, 10), (OrderState.CANCELLED, 0), (OrderState.EXPIRED, 3)],
)
def test_a_final_order_no_longer_blocks(ledger: Ledger, state: OrderState, filled: int):
    """The next batch may start."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(state, filled), at=NOW)

    assert not ledger.account_is_blocked(ACCOUNT)
    ledger.create_batch(new_batch('b2'), at=NOW)


def test_a_second_approved_batch_is_not_sent_while_the_first_is_unfinished(
    ledger: Ledger,
):
    """Two batches prepared before either was sent."""
    ledger.create_batch(new_batch('b1'), at=NOW)
    ledger.create_batch(new_batch('b2'), at=NOW)
    for batch_id in ('b1', 'b2'):
        ledger.set_batch_state(batch_id, BatchState.APPROVED, at=NOW)
    ledger.plan_orders('b1', [('b1-1', BUY)], at=NOW)

    with pytest.raises(LedgerError, match='unfinished order'):
        ledger.plan_orders('b2', [('b2-1', BUY)], at=NOW)
    assert ledger.batch('b2').state is BatchState.APPROVED


def test_an_open_difference_blocks_a_new_batch_until_it_is_explained(ledger: Ledger):
    """A difference stops new batches until the owner explains it."""
    number = ledger.open_difference(
        ACCOUNT, 'IB holds 3 shares more than the ledger', at=NOW
    )

    assert ledger.has_open_difference(ACCOUNT)
    assert not ledger.has_open_difference(OTHER_ACCOUNT)
    with pytest.raises(LedgerError, match='open difference'):
        ledger.create_batch(new_batch(), at=NOW)

    ledger.close_difference(number, 'manual trade on 2026-06-11', at=NOW)

    assert not ledger.has_open_difference(ACCOUNT)
    ledger.create_batch(new_batch(), at=NOW)


def test_a_difference_is_closed_once_and_with_an_explanation(ledger: Ledger):
    """An unexplained close would hide it."""
    number = ledger.open_difference(ACCOUNT, 'cash below zero', at=NOW)

    with pytest.raises(TypeError, match='explanation'):
        ledger.close_difference(number, ' ', at=NOW)
    assert ledger.has_open_difference(ACCOUNT)

    ledger.close_difference(number, 'deposit recorded', at=NOW)
    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number, 'again', at=NOW)
    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number + 1, 'never opened', at=NOW)


# Closing a batch.


def test_a_batch_closes_when_every_order_is_final(ledger: Ledger):
    """Not before."""
    order_id = sent_batch(ledger)

    assert not ledger.close_batch('b1', at=NOW)
    assert ledger.batch('b1').state is BatchState.SENT

    ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)

    assert ledger.close_batch('b1', at=NOW)
    assert ledger.batch('b1').state is BatchState.CLOSED


def test_a_batch_does_not_close_over_an_open_difference(ledger: Ledger):
    """Reconciliation comes first."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)
    number = ledger.open_difference(ACCOUNT, 'position differs', at=NOW)

    assert not ledger.close_batch('b1', at=NOW)

    ledger.close_difference(number, 'split recorded', at=NOW)
    assert ledger.close_batch('b1', at=NOW)


def test_only_a_sent_batch_closes(ledger: Ledger):
    """A prepared batch is stopped or skipped instead."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.close_batch('b1', at=NOW)


# Orders.


def test_an_order_follows_the_state_model(ledger: Ledger):
    """The submitting run cannot make an order final by a fill."""
    order_id = sent_batch(ledger)

    with pytest.raises(InvalidTransitionError):
        ledger.set_order_state(
            order_id, update(OrderState.FILLED, 10, Source.SUBMITTING_RUN), at=NOW
        )

    assert ledger.order(order_id).state is OrderState.PLANNED


def test_a_final_order_never_changes(ledger: Ledger):
    """Not even to the state it has."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.EXPIRED), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.set_order_state(order_id, update(OrderState.EXPIRED), at=NOW)
    with pytest.raises(InvalidTransitionError):
        ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)


@pytest.mark.parametrize(
    ('state', 'filled'),
    [
        (OrderState.FILLED, 9),
        (OrderState.FILLED, 0),
        (OrderState.EXPIRED, 10),
        (OrderState.CANCELLED, 10),
        (OrderState.SUBMITTED, 10),
        (OrderState.PARTIALLY_FILLED, 0),
        (OrderState.PARTIALLY_FILLED, 10),
        (OrderState.SUBMITTED, 11),
    ],
)
def test_the_filled_quantity_must_fit_the_state(
    ledger: Ledger, state: OrderState, filled: int
):
    """Filled means all of it; anything else means less."""
    order_id = sent_batch(ledger)

    with pytest.raises(LedgerError, match='filled'):
        ledger.set_order_state(order_id, update(state, filled), at=NOW)
    assert ledger.order(order_id).state is OrderState.PLANNED


def test_the_filled_quantity_never_goes_down(ledger: Ledger):
    """A fill recorded earlier still counts."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.PARTIALLY_FILLED, 6), at=NOW)

    with pytest.raises(LedgerError, match='6 of 10 filled; 5 is not possible'):
        ledger.set_order_state(order_id, update(OrderState.EXPIRED, 5), at=NOW)

    ledger.set_order_state(order_id, update(OrderState.EXPIRED, 6), at=NOW)
    assert (ledger.order(order_id).state, ledger.order(order_id).filled_quantity) == (
        OrderState.EXPIRED,
        6,
    )


@pytest.mark.parametrize('bad', [-1, 1.0, True, None, '3'])
def test_a_filled_quantity_must_be_a_whole_number(ledger: Ledger, bad: Any):
    """Shares are counted."""
    order_id = sent_batch(ledger)

    with pytest.raises((TypeError, ValueError), match='filled_quantity'):
        ledger.set_order_state(order_id, update(OrderState.SUBMITTED, bad), at=NOW)


def test_an_owner_resolution_needs_evidence(ledger: Ledger):
    """The owner records the state, the quantity and the evidence."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.SUBMIT_UNKNOWN), at=NOW)

    with pytest.raises(LedgerError, match='needs its evidence'):
        ledger.set_order_state(
            order_id, update(OrderState.EXPIRED, 0, Source.OWNER), at=NOW
        )

    ledger.set_order_state(
        order_id,
        update(OrderState.EXPIRED, 0, Source.OWNER, 'IBKR statement of 2026-06-16'),
        at=NOW,
    )
    assert ledger.order(order_id).state is OrderState.EXPIRED


def test_an_unknown_order_is_an_error(ledger: Ledger):
    """For reading and for writing."""
    with pytest.raises(LedgerError, match='no order nope'):
        ledger.order('nope')
    with pytest.raises(LedgerError, match='no order nope'):
        ledger.set_order_state('nope', update(OrderState.SUBMITTED), at=NOW)


def test_ib_ids_are_stored_and_the_venue_id_may_become_the_perm_id(ledger: Ledger):
    """IB's order id gives way to PERM-<permId>."""
    order_id = sent_batch(ledger)

    ledger.record_ib_ids(order_id, client_id=7, venue_order_id='41')
    ledger.record_ib_ids(order_id, client_id=7, venue_order_id='PERM-123456789')

    record = ledger.order(order_id)
    assert (record.client_id, record.venue_order_id) == (7, 'PERM-123456789')


def test_an_order_keeps_its_client_id(ledger: Ledger):
    """Only that client id can cancel it."""
    order_id = sent_batch(ledger)
    ledger.record_ib_ids(order_id, client_id=7, venue_order_id='41')

    with pytest.raises(LedgerError, match='client id 7, not 8'):
        ledger.record_ib_ids(order_id, client_id=8, venue_order_id='41')
    assert ledger.order(order_id).client_id == 7


def test_a_cancel_request_is_recorded_once_with_its_first_time(ledger: Ledger):
    """It is what tells cancelled from expired."""
    order_id = sent_batch(ledger)
    later = NOW + timedelta(minutes=5)

    ledger.record_cancel_request(order_id, at=NOW)
    ledger.record_cancel_request(order_id, at=later)

    assert ledger.order(order_id).cancel_requested_at == NOW


def test_a_final_order_takes_no_cancel_request(ledger: Ledger):
    """There is nothing left to cancel."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)

    with pytest.raises(LedgerError, match='already filled'):
        ledger.record_cancel_request(order_id, at=NOW)


# Fills.


def fill(
    order_id: str, execution_id: str = '0000e0d5.6596b4c1.01.01', **changes: Any
) -> Fill:
    """Describe an execution of four shares."""
    facts: dict[str, Any] = {
        'execution_id': execution_id,
        'client_order_id': order_id,
        'quantity': 4,
        'price': Decimal('512.34'),
        'at': NOW,
        'origin': 'api',
    }
    return Fill(**(facts | changes))


def test_a_fill_is_stored_once_under_its_execution_id(ledger: Ledger):
    """The same execution arrives from the API and later from the Flex query."""
    order_id = sent_batch(ledger)

    assert ledger.record_fill(fill(order_id))
    assert not ledger.record_fill(fill(order_id, origin='flex'))

    assert ledger.fills(order_id) == [fill(order_id)]


def test_fills_come_back_oldest_first_with_exact_prices(ledger: Ledger):
    """Prices are stored as decimal text."""
    order_id = sent_batch(ledger)
    second = fill(
        order_id, 'x.02', price=Decimal('512.3400'), at=NOW + timedelta(seconds=1)
    )
    first = fill(order_id, 'x.03', price=Decimal('0.0001'))
    ledger.record_fill(second)
    ledger.record_fill(first)

    assert ledger.fills(order_id) == [first, second]
    assert str(ledger.fills(order_id)[1].price) == '512.3400'


@pytest.mark.parametrize(
    'changes',
    [{'quantity': 5}, {'price': Decimal('512.35')}, {'at': NOW + timedelta(seconds=1)}],
)
def test_an_execution_id_with_other_contents_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """IB sends a correction under a new execution id."""
    order_id = sent_batch(ledger)
    ledger.record_fill(fill(order_id))

    with pytest.raises(LedgerError, match='stored with other contents'):
        ledger.record_fill(fill(order_id, **changes))
    assert ledger.fills(order_id) == [fill(order_id)]


def test_an_execution_id_belongs_to_one_order(ledger: Ledger):
    """The same id under another order is a contradiction."""
    order_id = sent_batch(ledger)
    other = sent_batch(ledger, 'b2', OTHER_ACCOUNT)
    ledger.record_fill(fill(order_id))

    with pytest.raises(LedgerError, match='stored with other contents'):
        ledger.record_fill(fill(other))


@pytest.mark.parametrize(
    'changes',
    [
        {'quantity': 0},
        {'quantity': 2.0},
        {'price': 512.34},
        {'price': Decimal(0)},
        {'price': Decimal('NaN')},
        {'at': '2026-06-15'},
        {'execution_id': ''},
        {'origin': None},
    ],
)
def test_a_fill_with_a_wrong_kind_of_value_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """IB reports prices as floats; they are converted before they reach the ledger."""
    order_id = sent_batch(ledger)

    with pytest.raises((TypeError, ValueError)):
        ledger.record_fill(fill(order_id, **changes))
    assert ledger.fills(order_id) == []


def test_a_fill_needs_its_order(ledger: Ledger):
    """An execution of an unknown order is not the program's."""
    with pytest.raises(LedgerError, match='no order nope'):
        ledger.record_fill(fill('nope'))


# Kill switch.


def test_the_kill_switch_is_per_account_and_the_latest_record_decides(ledger: Ledger):
    """Set, then cleared with a reason."""
    assert not ledger.kill_switch_is_set(ACCOUNT)

    ledger.set_kill_switch(ACCOUNT, is_set=True, reason='unexpected order', at=NOW)

    assert ledger.kill_switch_is_set(ACCOUNT)
    assert not ledger.kill_switch_is_set(OTHER_ACCOUNT)

    ledger.set_kill_switch(ACCOUNT, is_set=False, reason='checked with IBKR', at=NOW)

    assert not ledger.kill_switch_is_set(ACCOUNT)


def test_the_kill_switch_needs_a_reason(ledger: Ledger):
    """Clearing records the owner's reason."""
    with pytest.raises(TypeError, match='reason'):
        ledger.set_kill_switch(ACCOUNT, is_set=True, reason='', at=NOW)
    one: Any = 1
    with pytest.raises(TypeError, match='is_set'):
        ledger.set_kill_switch(ACCOUNT, is_set=one, reason='x', at=NOW)


# The file.


def test_the_ledger_survives_being_closed_and_reopened(tmp_path: Path):
    """A later run reads what an earlier run wrote."""
    path = tmp_path / 'ledger.sqlite'
    first = Ledger.open(path)
    order_id = sent_batch(first)
    first.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)
    first.close()

    second = Ledger.open(path)

    assert second.order(order_id).state is OrderState.PLANNED
    assert second.batch('b1').state is BatchState.SENT
    assert second.kill_switch_is_set(ACCOUNT)
    second.close()


def test_a_ledger_of_another_schema_version_is_refused(tmp_path: Path):
    """It is never changed in place."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.open(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f'PRAGMA user_version = {SCHEMA_VERSION + 1}')
    raw.close()

    with pytest.raises(LedgerError, match='schema version'):
        Ledger.open(path)


def test_a_file_that_is_not_a_ledger_is_refused(tmp_path: Path):
    """Some other database with tables and no version."""
    path = tmp_path / 'other.sqlite'
    raw = sqlite3.connect(path)
    raw.execute('CREATE TABLE something (x)')
    raw.commit()
    raw.close()

    with pytest.raises(LedgerError, match='schema version 0'):
        Ledger.open(path)


def test_the_database_itself_refuses_an_order_without_its_batch(tmp_path: Path):
    """Foreign keys are on, so a bug elsewhere cannot leave an orphan."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.open(path).close()
    raw = sqlite3.connect(path)
    raw.execute('PRAGMA foreign_keys = ON')

    with pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            'INSERT INTO "order" VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL)',
            ('o1', 'no-such-batch', SPY, 'buy', 1, 'planned'),
        )
    raw.close()


def test_two_connections_see_each_others_writes(tmp_path: Path):
    """The kill-switch tool and a run use the same file."""
    path = tmp_path / 'ledger.sqlite'
    run, tool = Ledger.open(path), Ledger.open(path)
    sent_batch(run)

    tool.set_kill_switch(ACCOUNT, is_set=True, reason='stop', at=NOW)

    assert run.kill_switch_is_set(ACCOUNT)
    assert tool.account_is_blocked(ACCOUNT)
    run.close()
    tool.close()
