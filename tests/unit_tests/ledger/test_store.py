"""The SQLite ledger of design sections 4.1 and 4.4."""

import hashlib
import multiprocessing
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from quant_trading.common.records import Fill, Target
from quant_trading.ledger import store as ledger_module
from quant_trading.ledger.store import (
    MARKET_ON_OPEN,
    SCHEMA_VERSION,
    Adjustment,
    AdjustmentSource,
    BatchEvent,
    Confirmation,
    IbIds,
    Ledger,
    LedgerBusyError,
    LedgerError,
    NewBatch,
    NewOrder,
    OrderEvent,
    OrderTerms,
    OrderType,
    OrderUpdate,
    SnapshotUse,
    TimeInForce,
    batch_id,
    check_label,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import (
    BatchState,
    InvalidTransitionError,
    OrderState,
    Source,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ACCOUNT = 'DU0000001'
OTHER_ACCOUNT = 'DU0000002'
SPY = 756733
NOW = datetime(2026, 6, 12, 22, 0, tzinfo=UTC)
BUY = Order(SPY, Side.BUY, 10)
SNAPSHOTS = (
    SnapshotUse(SPY, 'trades', '756733-trades-20260612T213005000000Z-aa.parquet'),
    SnapshotUse(
        SPY, 'adjusted_last', '756733-adjusted_last-20260612T213006000000Z-bb.parquet'
    ),
)
NOT_TERMS: Any = ('market', 'day', None)
CUTOFF = datetime(2026, 6, 15, 13, 28, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    """Open a new ledger file."""
    opened = Ledger.create(tmp_path / 'ledger.sqlite')
    yield opened
    opened.close()


def new_batch(batch_id: str = 'b1', account: str = ACCOUNT, **changes: Any) -> NewBatch:
    """Describe a weekly batch evaluated on Friday 12 June 2026, with one buy."""
    facts: dict[str, Any] = {
        'batch_id': batch_id,
        'account': account,
        'manual': False,
        'evaluation_day': date(2026, 6, 12),
        'fill_session': date(2026, 6, 15),
        'cutoff': CUTOFF,
        'capital': Decimal(5000),
        'config_version': 3,
        'config_hash': 'c0ffee',
        'snapshots': SNAPSHOTS,
        'targets': (Target('sma210', SPY, 10, Decimal('498.10')),),
        'orders': (NewOrder(f'{batch_id}-1', BUY, MARKET_ON_OPEN),),
    }
    return NewBatch(**(facts | changes))


def approved_batch(
    ledger: Ledger, batch_id: str = 'b1', account: str = ACCOUNT, **changes: Any
) -> None:
    """Create and approve a batch."""
    ledger.create_batch(new_batch(batch_id, account, **changes), at=NOW)
    ledger.set_batch_state(batch_id, BatchState.APPROVED, at=NOW)


def sent_batch(ledger: Ledger, batch_id: str = 'b1', account: str = ACCOUNT) -> str:
    """Create, approve and send a batch with one buy; return the order's id."""
    approved_batch(ledger, batch_id, account)
    ledger.plan_orders(batch_id, at=NOW)
    return f'{batch_id}-1'


def update(
    state: OrderState,
    filled: Any = 0,
    source: Source = Source.IB_RECORD,
    note: Any = '',
    ids: IbIds | None = None,
) -> OrderUpdate:
    """Describe an order update."""
    return OrderUpdate(state, filled, source, note, ids)


# Batches.


def test_a_new_batch_is_prepared_and_reads_back_as_written(ledger: Ledger):
    """Times come back as the same moments, in UTC; amounts exactly."""
    cutoff = datetime(2026, 6, 15, 9, 28, tzinfo=ZoneInfo('America/New_York'))
    targets = (
        Target('sma210', SPY, 10, Decimal('498.10')),
        Target('manual', SPY, 0, Decimal('498.1000')),
        Target('sma210', SPY + 1, 3, Decimal(71)),
    )

    ledger.create_batch(
        new_batch(
            cutoff=cutoff, manual=True, capital=Decimal('5000.50'), targets=targets
        ),
        at=NOW,
    )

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
    assert (str(batch.capital), batch.config_version, batch.config_hash) == (
        '5000.50',
        3,
        'c0ffee',
    )
    assert batch.flex_compared_at is None
    assert ledger.snapshots('b1') == list(SNAPSHOTS)
    assert ledger.targets('b1') == list(targets)
    assert str(ledger.targets('b1')[1].price) == '498.1000'


def test_a_prepared_batch_holds_its_orders_before_any_is_sent(ledger: Ledger):
    """Step f compares the recomputed orders with these."""
    limit = OrderTerms(OrderType.LIMIT, TimeInForce.OPENING_AUCTION, Decimal('71.25'))
    sell = NewOrder('b1-1', Order(SPY + 1, Side.SELL, 3), limit)
    buy = NewOrder('b1-2', BUY, MARKET_ON_OPEN)

    ledger.create_batch(new_batch(orders=(sell, buy)), at=NOW)

    records = ledger.orders('b1')
    assert [
        (r.client_order_id, r.order, r.terms, r.state, r.filled_quantity)
        for r in records
    ] == [
        ('b1-1', sell.order, limit, None, 0),
        ('b1-2', BUY, MARKET_ON_OPEN, None, 0),
    ]
    assert not ledger.account_is_blocked(ACCOUNT)
    assert ledger.unfinished_orders(ACCOUNT) == []


def test_a_batch_with_no_order_ends_when_it_is_prepared(ledger: Ledger):
    """The evaluation is on record, and nothing is asked of the owner."""
    ledger.create_batch(new_batch(orders=()), at=NOW)

    assert ledger.batch('b1').state is BatchState.NO_ORDERS
    assert ledger.batch_events('b1') == [
        BatchEvent(NOW, BatchState.PREPARED, ''),
        BatchEvent(NOW, BatchState.NO_ORDERS, ''),
    ]
    assert ledger.targets('b1') == list(new_batch().targets)
    assert ledger.orders('b1') == []
    assert not ledger.account_is_blocked(ACCOUNT)


@pytest.mark.parametrize(
    'state',
    [BatchState.APPROVED, BatchState.REJECTED, BatchState.SKIPPED, BatchState.STOPPED],
)
def test_a_batch_with_no_order_is_final(ledger: Ledger, state: BatchState):
    """It can be neither approved nor sent nor closed."""
    ledger.create_batch(new_batch(orders=()), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.set_batch_state('b1', state, at=NOW)
    with pytest.raises(InvalidTransitionError):
        ledger.plan_orders('b1', at=NOW)
    with pytest.raises(InvalidTransitionError):
        ledger.close_batch('b1', at=NOW)
    assert ledger.batch('b1').state is BatchState.NO_ORDERS


def test_an_approved_batch_that_lost_its_orders_is_not_sent(tmp_path: Path):
    """No method leads here; a sent batch without orders could never close."""
    path = tmp_path / 'ledger.sqlite'
    ledger = Ledger.create(path)
    approved_batch(ledger)
    raw = sqlite3.connect(path)
    raw.execute('DELETE FROM "order"')
    raw.commit()
    raw.close()

    with pytest.raises(LedgerError, match='has no order to send'):
        ledger.plan_orders('b1', at=NOW)
    assert ledger.batch('b1').state is BatchState.APPROVED
    ledger.close()


def test_a_batch_with_an_order_is_prepared_and_waits_for_approval(ledger: Ledger):
    """Only an order-less batch ends by itself, and no call can end one that has orders so."""
    ledger.create_batch(new_batch(), at=NOW)

    assert ledger.batch('b1').state is BatchState.PREPARED
    with pytest.raises(
        LedgerError, match='through create_batch, plan_orders or close_batch'
    ):
        ledger.set_batch_state('b1', BatchState.NO_ORDERS, at=NOW)


def test_a_week_without_orders_does_not_hold_up_the_next_batch(ledger: Ledger):
    """Most weekly evaluations of the MVP rule need no order."""
    for week in range(3):
        ledger.create_batch(new_batch(f'quiet-{week}', orders=()), at=NOW)

    sent_batch(ledger)

    assert len(ledger.batches(ACCOUNT, BatchState.NO_ORDERS)) == 3
    assert ledger.batch('b1').state is BatchState.SENT


def test_a_batch_id_is_used_once(ledger: Ledger):
    """The id goes into each order's reference at IB."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.create_batch(new_batch(orders=()), at=NOW)


def test_an_order_id_is_used_once_and_a_refused_batch_leaves_nothing(ledger: Ledger):
    """The batch, its targets and its orders are stored together or not at all."""
    ledger.create_batch(new_batch('b1'), at=NOW)
    clash = NewOrder('b1-1', BUY, MARKET_ON_OPEN)

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.create_batch(new_batch('b2', orders=(clash,)), at=NOW)
    with pytest.raises(LedgerError, match='no batch b2'):
        ledger.batch('b2')

    ledger.create_batch(new_batch('b2'), at=NOW)
    assert ledger.targets('b2') == list(new_batch().targets)


def test_a_strategy_has_one_target_per_instrument(ledger: Ledger):
    """Two targets for the same strategy and instrument contradict each other."""
    twice = (
        Target('sma210', SPY, 10, Decimal(498)),
        Target('sma210', SPY, 11, Decimal(498)),
    )

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.create_batch(new_batch(targets=twice), at=NOW)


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
        {'capital': 5000},
        {'capital': 5000.0},
        {'capital': Decimal(0)},
        {'capital': Decimal('NaN')},
        {'capital': Decimal('1E+18')},
        {'config_version': 0},
        {'config_version': '3'},
        {'config_hash': ' '},
        {'snapshots': (SnapshotUse(SPY, '', 'name'),)},
        {'snapshots': (SnapshotUse(0, 'trades', 'name'),)},
        {'snapshots': (SnapshotUse(SPY, 'trades', ''),)},
        {'note': None},
        {'targets': (Target('', SPY, 1, Decimal(1)),)},
        {'targets': (Target('s', SPY, -1, Decimal(1)),)},
        {'targets': (Target('s', SPY, 1, Decimal(0)),)},
        {'targets': (Target('s', 0, 1, Decimal(1)),)},
        {'orders': (NewOrder('', BUY, MARKET_ON_OPEN),)},
        {'orders': (NewOrder('o', BUY, NOT_TERMS),)},
    ],
)
def test_a_batch_with_a_wrong_kind_of_value_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """SQLite would store almost anything."""
    with pytest.raises((TypeError, ValueError)):
        ledger.create_batch(new_batch(**changes), at=NOW)
    with pytest.raises(LedgerError, match='no batch'):
        ledger.batch('b1')


@pytest.mark.parametrize(
    ('terms', 'problem'),
    [
        (OrderTerms(OrderType.LIMIT, TimeInForce.DAY), 'needs a limit price'),
        (OrderTerms(OrderType.LIMIT_ON_CLOSE, TimeInForce.DAY), 'needs a limit price'),
        (
            OrderTerms(OrderType.MARKET, TimeInForce.DAY, Decimal(5)),
            'takes no limit price',
        ),
        (
            OrderTerms(OrderType.MARKET_ON_CLOSE, TimeInForce.DAY, Decimal(5)),
            'takes no limit price',
        ),
    ],
)
def test_a_limit_price_goes_with_a_limit_order_only(
    ledger: Ledger, terms: OrderTerms, problem: str
):
    """A market order with a limit price would be ambiguous."""
    with pytest.raises(LedgerError, match=problem):
        ledger.create_batch(new_batch(orders=(NewOrder('b1-1', BUY, terms),)), at=NOW)


def test_an_unknown_batch_is_an_error(ledger: Ledger):
    """Not an empty answer, for the batch or for what belongs to it."""
    for read in (ledger.batch, ledger.orders, ledger.targets):
        with pytest.raises(LedgerError, match='no batch nope'):
            read('nope')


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
    approved_batch(ledger)

    with pytest.raises(
        LedgerError, match='through create_batch, plan_orders or close_batch'
    ):
        ledger.set_batch_state('b1', state, at=NOW)


def test_batches_are_listed_by_account_and_state(ledger: Ledger):
    """Recovery stops the prepared and approved batches of runs that have ended."""
    ledger.create_batch(new_batch('b1'), at=NOW)
    approved_batch(ledger, 'b2')
    ledger.create_batch(new_batch('b3'), at=NOW)
    ledger.create_batch(new_batch('b4', OTHER_ACCOUNT), at=NOW)

    assert [b.batch_id for b in ledger.batches(ACCOUNT, BatchState.PREPARED)] == [
        'b1',
        'b3',
    ]
    assert [b.batch_id for b in ledger.batches(ACCOUNT, BatchState.APPROVED)] == ['b2']
    assert ledger.batches(ACCOUNT, BatchState.SENT) == []


def test_planning_orders_sends_the_batch(ledger: Ledger):
    """A batch is sent once its orders are planned."""
    approved_batch(ledger)

    ledger.plan_orders('b1', at=NOW)

    assert ledger.batch('b1').state is BatchState.SENT
    (record,) = ledger.orders('b1')
    assert (record.state, record.filled_quantity) == (OrderState.PLANNED, 0)
    assert (record.client_id, record.venue_order_id, record.cancel_requested_at) == (
        None,
        None,
        None,
    )
    assert ledger.unfinished_orders(ACCOUNT) == [record]
    assert ledger.order_events('b1-1') == [
        OrderEvent(NOW, Source.SUBMITTING_RUN, OrderState.PLANNED, 0, '')
    ]


def test_only_an_approved_batch_is_sent(ledger: Ledger):
    """No order is planned without an approval."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.plan_orders('b1', at=NOW)
    assert ledger.orders('b1')[0].state is None


def test_a_batch_is_not_sent_at_or_after_its_cutoff(ledger: Ledger):
    """An approval is valid only until the submit cutoff."""
    approved_batch(ledger)

    for late in (CUTOFF, CUTOFF + timedelta(days=200)):
        with pytest.raises(LedgerError, match='past its cutoff'):
            ledger.plan_orders('b1', at=late)
    assert ledger.batch('b1').state is BatchState.APPROVED

    ledger.plan_orders('b1', at=CUTOFF - timedelta(microseconds=1))
    assert ledger.batch('b1').state is BatchState.SENT


def test_a_batch_is_not_sent_while_the_kill_switch_is_set(ledger: Ledger):
    """The flag is checked before every submit; here before the first."""
    approved_batch(ledger)
    ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)

    with pytest.raises(LedgerError, match='kill switch of account'):
        ledger.plan_orders('b1', at=NOW)
    assert ledger.orders('b1')[0].state is None

    ledger.set_kill_switch(ACCOUNT, is_set=False, reason='drill over', at=NOW)
    ledger.plan_orders('b1', at=NOW)


def test_a_batchs_states_are_recorded_with_their_times_and_notes(ledger: Ledger):
    """The approval's time is here and nowhere else."""
    later = NOW + timedelta(minutes=3)
    ledger.create_batch(new_batch('b1'), at=NOW)
    ledger.create_batch(new_batch('b2'), at=NOW)

    ledger.set_batch_state(
        'b1', BatchState.APPROVED, at=later, note='approved at the prompt'
    )
    ledger.plan_orders('b1', at=later)

    assert ledger.batch_events('b1') == [
        BatchEvent(NOW, BatchState.PREPARED, ''),
        BatchEvent(later, BatchState.APPROVED, 'approved at the prompt'),
        BatchEvent(later, BatchState.SENT, ''),
    ]
    assert ledger.batch_events('b2') == [BatchEvent(NOW, BatchState.PREPARED, '')]
    with pytest.raises(LedgerError, match='no batch nope'):
        ledger.batch_events('nope')


def test_a_batch_has_one_order_per_instrument(ledger: Ledger):
    """The order formula nets everything into one order per instrument."""
    two = (
        NewOrder('b1-1', BUY, MARKET_ON_OPEN),
        NewOrder('b1-2', Order(SPY, Side.SELL, 1), MARKET_ON_OPEN),
    )

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.create_batch(new_batch(orders=two), at=NOW)


@pytest.mark.parametrize(
    'order_type', [OrderType.MARKET_ON_CLOSE, OrderType.LIMIT_ON_CLOSE]
)
def test_an_order_for_the_close_is_a_day_order(ledger: Ledger, order_type: OrderType):
    """It cannot also be for the opening auction."""
    limit = Decimal(5) if order_type is OrderType.LIMIT_ON_CLOSE else None
    terms = OrderTerms(order_type, TimeInForce.OPENING_AUCTION, limit)

    with pytest.raises(LedgerError, match='is a day order'):
        ledger.create_batch(new_batch(orders=(NewOrder('b1-1', BUY, terms),)), at=NOW)

    day = OrderTerms(order_type, TimeInForce.DAY, limit)
    ledger.create_batch(new_batch(orders=(NewOrder('b1-1', BUY, day),)), at=NOW)
    assert ledger.orders('b1')[0].terms == day


def test_a_batch_names_one_snapshot_per_instrument_and_series_once(ledger: Ledger):
    """The same series twice would leave it unclear what the batch was computed from."""
    twice = (*SNAPSHOTS, SnapshotUse(SPY, 'trades', 'another.parquet'))

    with pytest.raises(LedgerError, match='cannot be stored'):
        ledger.create_batch(new_batch(snapshots=twice), at=NOW)
    ledger.create_batch(new_batch(snapshots=()), at=NOW)
    assert ledger.snapshots('b1') == []


def test_a_batchs_first_event_may_carry_a_note(ledger: Ledger):
    """Such as why a manual target was set."""
    ledger.create_batch(
        new_batch(note='manual target for the first live order'), at=NOW
    )

    assert ledger.batch_events('b1') == [
        BatchEvent(NOW, BatchState.PREPARED, 'manual target for the first live order')
    ]


def test_batch_ids_carry_a_label_the_evaluation_day_and_a_number():
    """Never the account id: the id travels in order references and file names."""
    assert batch_id('paper', date(2026, 6, 12), 1) == 'qt-paper-20260612-1'
    assert batch_id('live2', date(2026, 12, 31), 12) == 'qt-live2-20261231-12'


@pytest.mark.parametrize(
    'label', ['', 'Paper', 'DU0000001', 'pa per', 'p-1', 'x' * 13, None]
)
def test_a_label_that_is_not_short_lowercase_letters_and_digits_is_refused(label: Any):
    """An account id as IB writes it, in capitals, does not fit the form."""
    with pytest.raises(ValueError, match='label must be'):
        batch_id(label, date(2026, 6, 12), 1)


@pytest.mark.parametrize('number', [0, -1, 1.0, True])
def test_a_batch_number_starts_at_one(number: Any):
    """And is a whole number."""
    with pytest.raises((TypeError, ValueError)):
        batch_id('paper', date(2026, 6, 12), number)


def test_the_ledger_gives_out_the_next_batch_number_for_an_account_and_day(
    ledger: Ledger,
):
    """A rerun before the cutoff prepares a new batch for the same evaluation day."""
    friday, next_friday = date(2026, 6, 12), date(2026, 6, 19)

    assert ledger.next_batch_number(ACCOUNT, friday) == 1
    ledger.create_batch(new_batch('b1'), at=NOW)
    ledger.create_batch(new_batch('b2'), at=NOW)
    ledger.create_batch(new_batch('b3', OTHER_ACCOUNT), at=NOW)

    assert ledger.next_batch_number(ACCOUNT, friday) == 3
    assert ledger.next_batch_number(OTHER_ACCOUNT, friday) == 2
    assert ledger.next_batch_number(ACCOUNT, next_friday) == 1
    assert [b.batch_id for b in ledger.batches_on(ACCOUNT, friday)] == ['b1', 'b2']
    assert ledger.batches_on(ACCOUNT, next_friday) == []


def test_a_closed_batch_owes_its_flex_comparison_until_it_is_recorded(ledger: Ledger):
    """A batch closed from API data is compared with the Flex trades at a later run."""
    order_id = sent_batch(ledger)
    later = NOW + timedelta(days=3)

    assert ledger.batches_owing_flex(ACCOUNT) == []
    with pytest.raises(LedgerError, match='is sent or was already compared'):
        ledger.mark_flex_compared('b1', 'compared', at=later)

    ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)
    ledger.close_batch('b1', at=NOW)
    assert [b.batch_id for b in ledger.batches_owing_flex(ACCOUNT)] == ['b1']
    assert ledger.batches_owing_flex(OTHER_ACCOUNT) == []

    ledger.mark_flex_compared('b1', 'compared: 1 fill, no difference', at=later)

    assert ledger.batches_owing_flex(ACCOUNT) == []
    assert ledger.batch('b1').flex_compared_at == later
    assert ledger.batch_events('b1')[-1] == BatchEvent(
        later, BatchState.CLOSED, 'flex: compared: 1 fill, no difference'
    )
    with pytest.raises(LedgerError, match='was already compared'):
        ledger.mark_flex_compared('b1', 'again', at=later)


def test_marking_one_batch_leaves_the_others_owing(ledger: Ledger):
    """Two closed batches; one has nothing to compare, and the reason is recorded."""
    for name, state, filled in (
        ('b1', OrderState.FILLED, 10),
        ('b2', OrderState.EXPIRED, 0),
    ):
        order_id = sent_batch(ledger, name)
        ledger.set_order_state(order_id, update(state, filled), at=NOW)
        ledger.close_batch(name, at=NOW)

    ledger.mark_flex_compared('b2', 'nothing to compare: no fill', at=NOW)

    assert [b.batch_id for b in ledger.batches_owing_flex(ACCOUNT)] == ['b1']
    assert ledger.batch('b1').flex_compared_at is None


def test_a_comparison_cannot_be_dated_before_the_batch_closed_or_lack_an_outcome(
    ledger: Ledger,
):
    """The outcome says whether fills were compared, absent or waived."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.FILLED, 10), at=NOW)
    ledger.close_batch('b1', at=NOW)

    with pytest.raises(LedgerError, match='before it closed'):
        ledger.mark_flex_compared('b1', 'compared', at=NOW - timedelta(seconds=1))
    with pytest.raises(TypeError, match='outcome'):
        ledger.mark_flex_compared('b1', ' ', at=NOW)
    assert ledger.batches_owing_flex(ACCOUNT)


class Kind(StrEnum):
    """A text enumeration, as the data package uses for series and rules."""

    TRADES = 'trades'
    LAST_SNAPSHOT = 'last_snapshot'


def test_series_and_rules_may_be_given_as_text_enumerations(ledger: Ledger):
    """The snapshot store and the data checks hand them over that way; plain text is stored."""
    ledger.create_batch(
        new_batch(snapshots=(SnapshotUse(SPY, Kind.TRADES, 'a.parquet'),)), at=NOW
    )
    ledger.record_confirmation(
        Confirmation(
            ACCOUNT,
            NOW,
            Kind.LAST_SNAPSHOT,
            Kind.TRADES,
            None,
            'a split',
            confirmed=True,
        )
    )

    (used,) = ledger.snapshots('b1')
    (answer,) = ledger.confirmations(ACCOUNT)
    assert (type(used.series), used.series) == (str, 'trades')
    assert (type(answer.rule), answer.rule, answer.series) == (
        str,
        'last_snapshot',
        'trades',
    )


def test_a_label_must_not_be_the_account_id_in_lower_case():
    """Its form alone would let `du0000001` through."""
    check_label('paper', ACCOUNT)

    with pytest.raises(ValueError, match='must not be the account id'):
        check_label(ACCOUNT.lower(), ACCOUNT)
    with pytest.raises(ValueError, match='label must be'):
        check_label(ACCOUNT, ACCOUNT)


def test_a_batch_id_that_exists_points_at_a_shared_label(ledger: Ledger):
    """Two accounts with one label get the same id on the same day."""
    shared = batch_id('paper', date(2026, 6, 12), 1)
    ledger.create_batch(new_batch(shared), at=NOW)

    with pytest.raises(
        LedgerError, match='another account may be using the same label'
    ):
        ledger.create_batch(new_batch(shared, OTHER_ACCOUNT, orders=()), at=NOW)


def test_the_owners_answers_to_data_check_questions_are_stored(ledger: Ledger):
    """A yes to a split, a no to a dividend step, each with its time."""
    split = Confirmation(
        ACCOUNT,
        NOW,
        'last_snapshot',
        'trades',
        None,
        'TRADES was rescaled by 0.5',
        confirmed=True,
    )
    step = Confirmation(
        ACCOUNT,
        NOW + timedelta(minutes=1),
        'dividend_step',
        None,
        date(2026, 6, 12),
        'a new step of 0.40%',
        confirmed=False,
    )

    ledger.record_confirmation(split)
    ledger.record_confirmation(step)

    assert ledger.confirmations(ACCOUNT) == [split, step]
    assert ledger.confirmations(OTHER_ACCOUNT) == []


@pytest.mark.parametrize(
    'changes',
    [
        {'rule': ''},
        {'question': ' '},
        {'confirmed': 1},
        {'day': '2026-06-12'},
        {'series': ''},
        {'at': None},
    ],
)
def test_a_confirmation_with_a_wrong_kind_of_value_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """An answer is a yes or a no, to a question that was asked."""
    facts: dict[str, Any] = {
        'account': ACCOUNT,
        'at': NOW,
        'rule': 'last_snapshot',
        'series': 'trades',
        'day': None,
        'question': 'TRADES was rescaled by 0.5',
        'confirmed': True,
    }
    facts.update(changes)

    with pytest.raises(TypeError):
        ledger.record_confirmation(Confirmation(**facts))
    assert ledger.confirmations(ACCOUNT) == []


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
    assert [r.client_order_id for r in ledger.unfinished_orders(ACCOUNT)] == [order_id]
    with pytest.raises(LedgerError, match='unfinished order or an open difference'):
        ledger.create_batch(new_batch('b2'), at=NOW)


def test_paper_and_live_do_not_block_each_other(ledger: Ledger):
    """The rule is per account."""
    sent_batch(ledger)

    assert not ledger.account_is_blocked(OTHER_ACCOUNT)
    assert ledger.unfinished_orders(OTHER_ACCOUNT) == []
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
    approved_batch(ledger, 'b1')
    approved_batch(ledger, 'b2')
    ledger.plan_orders('b1', at=NOW)

    with pytest.raises(LedgerError, match='unfinished order'):
        ledger.plan_orders('b2', at=NOW)
    assert ledger.batch('b2').state is BatchState.APPROVED
    assert ledger.orders('b2')[0].state is None


def test_an_open_difference_blocks_a_new_batch_until_an_adjustment_explains_it(
    ledger: Ledger,
):
    """A difference stops new batches until the owner records an adjustment event."""
    number = ledger.open_difference(
        ACCOUNT, 'IB holds 3 shares more than the ledger', at=NOW
    )

    (difference,) = ledger.open_differences(ACCOUNT)
    assert (difference.difference_id, difference.opened_at, difference.description) == (
        number,
        NOW,
        'IB holds 3 shares more than the ledger',
    )
    assert ledger.open_differences(OTHER_ACCOUNT) == []
    with pytest.raises(LedgerError, match='open difference'):
        ledger.create_batch(new_batch(), at=NOW)

    explained_by = ledger.record_adjustment(adjustment(kind='manual trade', quantity=3))
    ledger.close_difference(number, explained_by, at=NOW)

    assert ledger.open_differences(ACCOUNT) == []
    ledger.create_batch(new_batch(), at=NOW)


def test_a_difference_is_closed_once_by_an_adjustment_of_its_account(ledger: Ledger):
    """An unexplained close would hide it."""
    number = ledger.open_difference(ACCOUNT, 'cash below zero', at=NOW)
    elsewhere = ledger.record_adjustment(adjustment(account=OTHER_ACCOUNT))
    deposit = ledger.record_adjustment(
        adjustment(kind='deposit', contract_id=None, quantity=None)
    )
    as_text: Any = str(number)

    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number, elsewhere, at=NOW)
    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number, deposit + 5, at=NOW)
    with pytest.raises(TypeError, match='difference_id'):
        ledger.close_difference(as_text, deposit, at=NOW)
    with pytest.raises(TypeError, match='adjustment_id'):
        ledger.close_difference(number, as_text, at=NOW)
    assert ledger.open_differences(ACCOUNT)

    ledger.close_difference(number, deposit, at=NOW)
    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number, deposit, at=NOW)
    with pytest.raises(LedgerError, match='no open difference'):
        ledger.close_difference(number + 1, deposit, at=NOW)


def test_a_finished_batch_lets_the_next_approved_batch_be_sent(ledger: Ledger):
    """Several batches may wait approved; they are sent one after another."""
    approved_batch(ledger, 'b1')
    approved_batch(ledger, 'b2')
    ledger.plan_orders('b1', at=NOW)
    ledger.set_order_state(
        'b1-1', update(OrderState.DENIED, 0, Source.SUBMITTING_RUN), at=NOW
    )

    ledger.plan_orders('b2', at=NOW)

    assert [b.batch_id for b in ledger.batches(ACCOUNT, BatchState.SENT)] == [
        'b1',
        'b2',
    ]
    assert [r.client_order_id for r in ledger.unfinished_orders(ACCOUNT)] == ['b2-1']


def test_an_open_difference_stops_sending_too(ledger: Ledger):
    """Not only preparing."""
    approved_batch(ledger)
    ledger.open_difference(ACCOUNT, 'position differs', at=NOW)

    with pytest.raises(LedgerError, match='open difference'):
        ledger.plan_orders('b1', at=NOW)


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

    ledger.close_difference(
        number, ledger.record_adjustment(adjustment(kind='split')), at=NOW
    )
    assert ledger.close_batch('b1', at=NOW)


def test_only_a_sent_batch_closes(ledger: Ledger):
    """A prepared batch is stopped or skipped instead."""
    ledger.create_batch(new_batch(), at=NOW)

    with pytest.raises(InvalidTransitionError):
        ledger.close_batch('b1', at=NOW)


# Orders.


def test_an_order_that_was_not_sent_takes_no_state_fill_ids_or_cancel(ledger: Ledger):
    """Nothing can have happened to it at IB."""
    approved_batch(ledger)

    with pytest.raises(LedgerError, match='has not been sent'):
        ledger.set_order_state('b1-1', update(OrderState.SUBMITTED), at=NOW)
    with pytest.raises(LedgerError, match='has not been sent'):
        ledger.record_ib_ids('b1-1', IbIds(7, '41'), at=NOW)
    with pytest.raises(LedgerError, match='has not been sent'):
        ledger.record_fill(fill('b1-1'))
    with pytest.raises(LedgerError, match='is not working'):
        ledger.record_cancel_request('b1-1', at=NOW)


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
        (OrderState.PLANNED, 4),
        (OrderState.DENIED, 3),
        (OrderState.SUBMITTED, 5),
        (OrderState.SUBMITTED, 10),
        (OrderState.PARTIALLY_FILLED, 0),
        (OrderState.FILLED, 9),
        (OrderState.FILLED, 0),
        (OrderState.EXPIRED, 10),
        (OrderState.CANCELLED, 10),
        (OrderState.SUBMIT_UNKNOWN, 11),
    ],
)
def test_the_filled_quantity_must_fit_the_state(
    ledger: Ledger, state: OrderState, filled: int
):
    """None before an order works, all of it exactly when filled."""
    order_id = sent_batch(ledger)
    source = Source.SUBMITTING_RUN if state is OrderState.DENIED else Source.IB_RECORD

    with pytest.raises(LedgerError, match='it cannot be'):
        ledger.set_order_state(order_id, update(state, filled, source), at=NOW)
    assert (ledger.order(order_id).state, ledger.order(order_id).filled_quantity) == (
        OrderState.PLANNED,
        0,
    )


@pytest.mark.parametrize(
    ('state', 'filled'),
    [
        (OrderState.SUBMITTED, 0),
        (OrderState.PARTIALLY_FILLED, 1),
        (OrderState.PARTIALLY_FILLED, 9),
        (OrderState.PARTIALLY_FILLED, 10),
        (OrderState.FILLED, 10),
        (OrderState.CANCELLED, 9),
        (OrderState.EXPIRED, 0),
        (OrderState.SUBMIT_UNKNOWN, 10),
    ],
)
def test_a_filled_quantity_that_fits_is_recorded_with_its_event(
    ledger: Ledger, state: OrderState, filled: int
):
    """The order row and its event agree."""
    order_id = sent_batch(ledger)
    later = NOW + timedelta(hours=1)

    ledger.set_order_state(order_id, update(state, filled, note='from IB'), at=later)

    record = ledger.order(order_id)
    assert (record.state, record.filled_quantity) == (state, filled)
    assert ledger.order_events(order_id)[-1] == OrderEvent(
        later, Source.IB_RECORD, state, filled, 'from IB'
    )


def test_the_filled_quantity_never_goes_down(ledger: Ledger):
    """A fill recorded earlier still counts."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(order_id, update(OrderState.PARTIALLY_FILLED, 6), at=NOW)

    with pytest.raises(
        LedgerError, match='has 6 of 10 filled; it cannot be expired with 5'
    ):
        ledger.set_order_state(order_id, update(OrderState.EXPIRED, 5), at=NOW)

    ledger.set_order_state(order_id, update(OrderState.EXPIRED, 6), at=NOW)
    assert (ledger.order(order_id).state, ledger.order(order_id).filled_quantity) == (
        OrderState.EXPIRED,
        6,
    )


@pytest.mark.parametrize('bad', [-1, 1.0, True, None, '3', 2**70])
def test_a_filled_quantity_must_be_a_whole_number(ledger: Ledger, bad: Any):
    """Shares are counted."""
    order_id = sent_batch(ledger)

    with pytest.raises((TypeError, ValueError), match='filled_quantity'):
        ledger.set_order_state(order_id, update(OrderState.SUBMITTED, bad), at=NOW)


@pytest.mark.parametrize('bad', [5, None, b'text'])
def test_a_note_must_be_text(ledger: Ledger, bad: Any):
    """Also for an owner's evidence."""
    order_id = sent_batch(ledger)

    with pytest.raises(TypeError, match='note must be a string'):
        ledger.set_order_state(order_id, update(OrderState.SUBMITTED, note=bad), at=NOW)
    with pytest.raises(TypeError, match='note must be a string'):
        ledger.set_order_state(
            order_id, update(OrderState.EXPIRED, 0, Source.OWNER, bad), at=NOW
        )
    with pytest.raises(TypeError, match='note must be a string'):
        ledger.set_batch_state('b1', BatchState.STOPPED, at=NOW, note=bad)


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
    for read in (ledger.order, ledger.fills, ledger.order_events):
        with pytest.raises(LedgerError, match='no order nope'):
            read('nope')
    with pytest.raises(LedgerError, match='no order nope'):
        ledger.set_order_state('nope', update(OrderState.SUBMITTED), at=NOW)


def test_an_acknowledgment_stores_state_and_ids_together(ledger: Ledger):
    """One transaction, so a crash cannot leave half of it."""
    order_id = sent_batch(ledger)

    ledger.set_order_state(
        order_id,
        update(OrderState.SUBMITTED, 0, Source.SUBMITTING_RUN, ids=IbIds(7, '41')),
        at=NOW,
    )

    record = ledger.order(order_id)
    assert (record.state, record.client_id, record.venue_order_id) == (
        OrderState.SUBMITTED,
        7,
        '41',
    )


def test_a_refused_update_stores_no_ids(ledger: Ledger):
    """The ids and the state are one change."""
    order_id = sent_batch(ledger)
    ledger.set_order_state(
        order_id, update(OrderState.SUBMITTED, ids=IbIds(7, '41')), at=NOW
    )

    with pytest.raises(LedgerError, match='client id 7, not 8'):
        ledger.set_order_state(
            order_id, update(OrderState.PARTIALLY_FILLED, 2, ids=IbIds(8, '41')), at=NOW
        )

    record = ledger.order(order_id)
    assert (record.state, record.filled_quantity, record.client_id) == (
        OrderState.SUBMITTED,
        0,
        7,
    )


def test_the_venue_id_becomes_the_perm_id_and_then_stays(ledger: Ledger):
    """A second permId under one order is a case for the owner."""
    order_id = sent_batch(ledger)
    other = sent_batch(ledger, 'b2', OTHER_ACCOUNT)

    ledger.record_ib_ids(order_id, IbIds(7, '41'), at=NOW)
    with pytest.raises(LedgerError, match='needs an owner resolution'):
        ledger.record_ib_ids(order_id, IbIds(7, '42'), at=NOW)
    ledger.record_ib_ids(order_id, IbIds(7, 'PERM-123456789'), at=NOW)
    ledger.record_ib_ids(order_id, IbIds(7, 'PERM-123456789'), at=NOW)

    for another in ('PERM-999', '41'):
        with pytest.raises(LedgerError, match='needs an owner resolution'):
            ledger.record_ib_ids(order_id, IbIds(7, another), at=NOW)
    record = ledger.order(order_id)
    assert (record.client_id, record.venue_order_id) == (7, 'PERM-123456789')
    notes = [event.note for event in ledger.order_events(order_id)]
    assert notes == [
        '',
        'ids: client 7, venue 41',
        'ids: client 7, venue PERM-123456789',
        'ids: client 7, venue PERM-123456789',
    ]
    assert [event.note for event in ledger.order_events(other)] == ['']


def test_an_acknowledgments_ids_are_in_its_event(ledger: Ledger):
    """With the note, if there is one."""
    order_id = sent_batch(ledger)

    ledger.set_order_state(
        order_id, update(OrderState.SUBMITTED, ids=IbIds(7, '41')), at=NOW
    )
    ledger.set_order_state(
        order_id,
        update(
            OrderState.PARTIALLY_FILLED, 2, note='seen live', ids=IbIds(7, 'PERM-5')
        ),
        at=NOW,
    )

    assert [event.note for event in ledger.order_events(order_id)][1:] == [
        'ids: client 7, venue 41',
        'ids: client 7, venue PERM-5 seen live',
    ]


@pytest.mark.parametrize('bad', [IbIds(-1, '41'), IbIds(2**70, '41'), IbIds(7, '')])
def test_ib_ids_must_be_usable(ledger: Ledger, bad: IbIds):
    """A client id is a small whole number and a venue id is text."""
    order_id = sent_batch(ledger)

    with pytest.raises((TypeError, ValueError)):
        ledger.record_ib_ids(order_id, bad, at=NOW)
    assert ledger.order(order_id).client_id is None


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

    with pytest.raises(LedgerError, match='is not working: filled'):
        ledger.record_cancel_request(order_id, at=NOW)


# Fills.


def fill(
    order_id: str, execution_id: str = '0000e0d5.6596b4c1.01.01', **changes: Any
) -> Fill:
    """Describe an execution of four shares."""
    facts: dict[str, Any] = {
        'execution_id': execution_id,
        'client_order_id': order_id,
        'contract_id': SPY,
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
    assert not ledger.record_fill(fill(order_id, price=Decimal('512.340')))

    assert ledger.fills(order_id) == [fill(order_id)]


def test_fills_come_back_oldest_first_with_exact_prices(ledger: Ledger):
    """Prices are stored as decimal text, times as UTC text of one width."""
    order_id = sent_batch(ledger)
    singapore = ZoneInfo('Asia/Singapore')
    third = fill(
        order_id, 'x.01', at=(NOW + timedelta(seconds=1)).astimezone(singapore)
    )
    second = fill(
        order_id, 'x.02', price=Decimal('512.3400'), at=NOW + timedelta(microseconds=1)
    )
    first = fill(order_id, 'x.03', price=Decimal('0.0001'))
    for item in (third, second, first):
        ledger.record_fill(item)

    assert ledger.fills(order_id) == [first, second, third]
    assert str(ledger.fills(order_id)[1].price) == '512.3400'


def test_a_fill_keeps_its_own_instrument(ledger: Ledger):
    """A combo order fills per leg."""
    order_id = sent_batch(ledger)

    ledger.record_fill(fill(order_id, contract_id=SPY + 5))

    assert ledger.fills(order_id)[0].contract_id == SPY + 5


def test_fills_are_stored_as_evidence_even_beyond_the_order(ledger: Ledger):
    """Recovery sends fills above the order quantity to the owner; the ledger keeps them."""
    order_id = sent_batch(ledger)

    ledger.record_fill(fill(order_id, 'a.01', quantity=8))
    ledger.record_fill(fill(order_id, 'b.01', quantity=8))

    assert sum(item.quantity for item in ledger.fills(order_id)) == 16
    assert ledger.order(order_id).filled_quantity == 0


@pytest.mark.parametrize(
    'changes',
    [
        {'quantity': 5},
        {'price': Decimal('512.35')},
        {'at': NOW + timedelta(seconds=1)},
        {'contract_id': SPY + 1},
    ],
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
        {'quantity': 2**70},
        {'contract_id': None},
        {'price': 512.34},
        {'price': Decimal(0)},
        {'price': Decimal('NaN')},
        {'price': Decimal('1E+999999')},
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


# Adjustment events.


def adjustment(**changes: Any) -> Adjustment:
    """Describe an opening position recorded by the owner."""
    facts: dict[str, Any] = {
        'account': ACCOUNT,
        'at': NOW,
        'source': AdjustmentSource.OWNER,
        'kind': 'opening position',
        'contract_id': SPY,
        'quantity': 12,
        'evidence': 'IBKR statement of 2026-06-12',
        'note': '',
    }
    return Adjustment(**(facts | changes))


def test_adjustments_read_back_in_the_order_recorded(ledger: Ledger):
    """A share change, a sale by hand, and a deposit that changes no position."""
    events = [
        adjustment(),
        adjustment(kind='manual trade', quantity=-2, note='sold by phone'),
        adjustment(
            kind='deposit',
            contract_id=None,
            quantity=None,
            source=AdjustmentSource.IB_RECORD,
        ),
    ]

    numbers = [ledger.record_adjustment(event) for event in events]

    assert numbers == [1, 2, 3]
    assert ledger.adjustments(ACCOUNT) == events
    assert ledger.adjustments(OTHER_ACCOUNT) == []


@pytest.mark.parametrize(
    'changes',
    [{'contract_id': None}, {'quantity': None}],
)
def test_a_share_change_and_its_instrument_go_together(
    ledger: Ledger, changes: dict[str, Any]
):
    """Shares of nothing, or an instrument with no change, explain nothing."""
    with pytest.raises(LedgerError, match='both an instrument and a share change'):
        ledger.record_adjustment(adjustment(**changes))


@pytest.mark.parametrize(
    'changes',
    [
        {'evidence': ''},
        {'kind': ' '},
        {'source': 'broker'},
        {'quantity': 1.5},
        {'contract_id': 0},
        {'at': NOW.replace(tzinfo=None)},
        {'note': None},
    ],
)
def test_an_adjustment_with_a_wrong_kind_of_value_is_refused(
    ledger: Ledger, changes: dict[str, Any]
):
    """Every adjustment has a source and an evidence reference."""
    with pytest.raises((TypeError, ValueError)):
        ledger.record_adjustment(adjustment(**changes))
    assert ledger.adjustments(ACCOUNT) == []


# Kill switch.


def test_the_kill_switch_is_per_account_and_the_last_record_decides(ledger: Ledger):
    """Set, then cleared with a reason."""
    assert not ledger.kill_switch_is_set(ACCOUNT)

    ledger.set_kill_switch(ACCOUNT, is_set=True, reason='unexpected order', at=NOW)

    assert ledger.kill_switch_is_set(ACCOUNT)
    assert not ledger.kill_switch_is_set(OTHER_ACCOUNT)

    ledger.set_kill_switch(ACCOUNT, is_set=False, reason='checked with IBKR', at=NOW)

    assert not ledger.kill_switch_is_set(ACCOUNT)


def test_the_kill_switch_needs_a_reason(ledger: Ledger):
    """Clearing records the owner's reason."""
    one: Any = 1
    with pytest.raises(TypeError, match='reason'):
        ledger.set_kill_switch(ACCOUNT, is_set=True, reason='', at=NOW)
    with pytest.raises(TypeError, match='is_set'):
        ledger.set_kill_switch(ACCOUNT, is_set=one, reason='x', at=NOW)


# The file.


def test_the_ledger_survives_being_closed_and_reopened(tmp_path: Path):
    """A later run reads what an earlier run wrote."""
    path = tmp_path / 'ledger.sqlite'
    first = Ledger.create(path)
    order_id = sent_batch(first)
    first.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)
    first.close()

    second = Ledger.open(path)

    assert second.order(order_id).state is OrderState.PLANNED
    assert second.batch('b1').state is BatchState.SENT
    assert second.kill_switch_is_set(ACCOUNT)
    second.close()


def test_a_ledger_is_created_once(tmp_path: Path):
    """Creating over an existing ledger would hide its orders."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()

    with pytest.raises(LedgerError, match='cannot create a ledger'):
        Ledger.create(path)
    Ledger.open(path).close()


def test_a_mistyped_path_does_not_give_an_empty_ledger(tmp_path: Path):
    """An empty ledger has no unfinished order and no kill switch."""
    missing = tmp_path / 'ledgr.sqlite'

    with pytest.raises(LedgerError, match='cannot open a ledger'):
        Ledger.open(missing)
    assert not missing.exists()


def test_a_ledger_of_another_schema_version_is_refused(tmp_path: Path):
    """It is never changed in place."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f'PRAGMA user_version = {SCHEMA_VERSION + 1}')
    raw.close()

    with pytest.raises(LedgerError, match=f'schema version {SCHEMA_VERSION + 1}'):
        Ledger.open(path)


@pytest.mark.parametrize('version', [0, SCHEMA_VERSION])
def test_another_database_is_refused_whatever_its_version(tmp_path: Path, version: int):
    """Some other SQLite file, even one that claims the ledger's version."""
    path = tmp_path / 'other.sqlite'
    raw = sqlite3.connect(path)
    raw.execute('CREATE TABLE batch (x)')
    raw.execute(f'PRAGMA user_version = {version}')
    raw.commit()
    raw.close()

    with pytest.raises(LedgerError, match='is not a usable ledger'):
        Ledger.open(path)


def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path):
    """With the ledger's own error, not SQLite's."""
    path = tmp_path / 'notes.txt'
    path.write_text(
        'this is not a database, and it is long enough to have a header ' * 4
    )

    with pytest.raises(LedgerError, match='ledger'):
        Ledger.open(path)


def test_the_database_itself_refuses_what_the_code_should_never_write(tmp_path: Path):
    """An orphan order, an unknown state and an unknown side are refused by the schema."""
    path = tmp_path / 'ledger.sqlite'
    ledger = Ledger.create(path)
    ledger.create_batch(new_batch(orders=()), at=NOW)
    ledger.close()
    raw = sqlite3.connect(path)
    raw.execute('PRAGMA foreign_keys = ON')
    insert = (
        'INSERT INTO "order" VALUES (?, ?, ?, ?, 1, ?, ?, NULL, ?, 0, NULL, NULL, NULL)'
    )

    for row in (
        ('o1', 'no-such-batch', SPY, 'buy', 'market', 'day', 'planned'),
        ('o1', 'b1', SPY, 'buy', 'market', 'day', 'sent'),
        ('o1', 'b1', SPY, 'hold', 'market', 'day', 'planned'),
        ('o1', 'b1', SPY, 'buy', 'stop', 'day', 'planned'),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(insert, row)
    raw.execute(insert, ('o1', 'b1', SPY, 'buy', 'market', 'day', 'planned'))
    raw.close()


@pytest.mark.parametrize(
    'change',
    [
        'ALTER TABLE fill ADD COLUMN extra TEXT',
        'ALTER TABLE batch DROP COLUMN config_hash',
        'CREATE TABLE extra (x)',
        'DROP TABLE kill_switch_event',
        'CREATE UNIQUE INDEX one_venue_id ON "order" (venue_order_id)',
        'CREATE TRIGGER t AFTER INSERT ON fill BEGIN DELETE FROM fill; END',
        'PRAGMA journal_mode = WAL',
    ],
)
def test_a_ledger_that_another_program_changed_is_refused(tmp_path: Path, change: str):
    """Its tables, indexes and journal mode must be exactly the ledger's."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()
    raw = sqlite3.connect(path)
    raw.execute(change)
    raw.commit()
    raw.close()

    with pytest.raises(LedgerError, match='is not a usable ledger'):
        Ledger.open(path)


@pytest.mark.parametrize(
    'maintenance', ['ANALYZE', 'PRAGMA optimize', 'VACUUM', 'REINDEX']
)
def test_a_ledger_still_opens_after_ordinary_maintenance(
    tmp_path: Path, maintenance: str
):
    """A false refusal would block every run and the kill switch."""
    path = tmp_path / 'ledger.sqlite'
    ledger = Ledger.create(path)
    order_id = sent_batch(ledger)
    ledger.close()
    raw = sqlite3.connect(path)
    raw.execute(maintenance)
    raw.commit()
    raw.close()

    reopened = Ledger.open(path)

    assert reopened.order(order_id).state is OrderState.PLANNED
    reopened.close()


def test_the_tables_do_not_change_without_a_new_schema_version():
    """Any edit to the tables makes every existing ledger file unusable.

    If this fails, raise SCHEMA_VERSION and write a migration, then update the digest.
    Until a real ledger file exists, updating the digest alone is enough.
    """
    digest = hashlib.sha256(ledger_module.SCHEMA.encode()).hexdigest()

    assert hashlib.sha256(ledger_module.ORIGINAL_SCHEMA.encode()).hexdigest() == (
        '30ff18a2c6675a10be3d9aede438b79941dce23caf09374c9ed23520771f4572'
    )
    assert hashlib.sha256(ledger_module.SUMMARY_SCHEMA.encode()).hexdigest() == (
        '2f63435753d10fdf4187de7ef176d9c1e9fbcd3d1823a6d4660dda151eac0b77'
    )
    assert hashlib.sha256(ledger_module.DETAIL_SCHEMA.encode()).hexdigest() == (
        '4496c40a5ae2815e3f7c4a96f08bc17147c97db9f02aeafacee5ce88f63eb544'
    )
    assert hashlib.sha256(ledger_module.VALIDATED_SCHEMA.encode()).hexdigest() == (
        '266d6fa8bda20f3a6a8ecd61a86a3da064b642747fec0b818fd8b666c96b3b30'
    )
    assert hashlib.sha256(ledger_module.AUDITED_SCHEMA.encode()).hexdigest() == (
        '12318e539c48963b7fbdbb685627ea4ad63b6f9b9e97f9314eb9189db3f7f655'
    )
    assert (SCHEMA_VERSION, digest) == (
        6,
        '0d5e9568ca444629478f5888a7ce23a85beab143ba5afd2a59b4d0f1f952b988',
    )


def test_a_ledger_that_cannot_be_written_is_refused_when_opened(tmp_path: Path):
    """Not at the first write, in the middle of a run."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()
    path.chmod(0o400)

    with pytest.raises(LedgerError, match='read-only'):
        Ledger.open(path)


def test_a_ledger_that_fails_to_be_created_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An empty file would be refused for ever by both create and open."""
    path = tmp_path / 'ledger.sqlite'
    monkeypatch.setattr(ledger_module, 'SCHEMA', 'CREATE TABLE broken (')

    with pytest.raises(sqlite3.OperationalError):
        Ledger.create(path)

    assert not path.exists()


def test_a_ledger_is_not_created_in_a_missing_directory(tmp_path: Path):
    """With the ledger's own error."""
    with pytest.raises(LedgerError, match='cannot create a ledger'):
        Ledger.create(tmp_path / 'missing' / 'ledger.sqlite')


def test_an_interrupt_inside_a_write_undoes_it_and_the_ledger_stays_usable(
    ledger: Ledger,
):
    """Ctrl-C between two statements of one change."""
    approved_batch(ledger)
    interrupted = new_batch('b2', orders=(NewOrder('b2-1', BUY, MARKET_ON_OPEN),))

    def interrupt(*_: object) -> str:
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger_module, '_text', interrupt)
        with pytest.raises(KeyboardInterrupt):
            ledger.targets('b1')
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger_module, 'check_batch_transition', interrupt)
        with pytest.raises(KeyboardInterrupt):
            ledger.plan_orders('b1', at=NOW)

    assert ledger.batch('b1').state is BatchState.APPROVED
    ledger.create_batch(interrupted, at=NOW)
    ledger.plan_orders('b1', at=NOW)


def test_two_connections_see_each_others_writes(tmp_path: Path):
    """The kill-switch tool and a run use the same file."""
    path = tmp_path / 'ledger.sqlite'
    run = Ledger.create(path)
    tool = Ledger.open(path)
    sent_batch(run)

    tool.set_kill_switch(ACCOUNT, is_set=True, reason='stop', at=NOW)

    assert run.kill_switch_is_set(ACCOUNT)
    assert tool.account_is_blocked(ACCOUNT)
    run.close()
    tool.close()


def test_a_write_that_cannot_commit_is_undone_and_the_ledger_stays_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Another program holds the file open for reading, as a database browser would."""
    monkeypatch.setattr(ledger_module, 'BUSY_SECONDS', 0.05)
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()
    ledger = Ledger.open(path)
    approved_batch(ledger)
    reader = sqlite3.connect(path)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM batch').fetchone()

    with pytest.raises(sqlite3.OperationalError, match='locked'):
        ledger.plan_orders('b1', at=NOW)

    assert ledger.batch('b1').state is BatchState.APPROVED
    assert ledger.orders('b1')[0].state is None
    reader.close()
    ledger.plan_orders('b1', at=NOW)
    assert ledger.batch('b1').state is BatchState.SENT
    ledger.close()


def _send(path: Path, batch_id: str, start: Any, results: Any) -> None:
    """Send one batch from another process once the start signal comes."""
    ledger = Ledger.open(path)
    start.wait()
    try:
        ledger.plan_orders(batch_id, at=NOW)
    except LedgerError as error:
        results.put(str(error))
    else:
        results.put('sent')
    ledger.close()


def test_two_processes_cannot_both_send_a_batch_on_one_account(tmp_path: Path):
    """Without this, two runs started together could both send the same order."""
    path = tmp_path / 'ledger.sqlite'
    ledger = Ledger.create(path)
    ids = [f'b{n}' for n in range(4)]
    for one_id in ids:
        approved_batch(ledger, one_id)
    context = multiprocessing.get_context('spawn')
    start, results = context.Event(), context.Queue()
    workers = [
        context.Process(target=_send, args=(path, b, start, results)) for b in ids
    ]
    for worker in workers:
        worker.start()

    start.set()
    outcomes = sorted(results.get(timeout=60) for _ in workers)
    for worker in workers:
        worker.join(timeout=60)

    assert outcomes.count('sent') == 1
    assert all(
        'unfinished order' in outcome for outcome in outcomes if outcome != 'sent'
    )
    assert len(ledger.batches(ACCOUNT, BatchState.SENT)) == 1
    assert len(ledger.unfinished_orders(ACCOUNT)) == 1
    ledger.close()


def test_a_ledger_opened_read_only_reads_and_refuses_every_write(tmp_path: Path):
    """The `status` command reads this way; SQLite itself refuses a change."""
    path = tmp_path / 'ledger.sqlite'
    writable = Ledger.create(path)
    writable.create_batch(new_batch(), at=NOW)
    writable.close()

    reader = Ledger.open_read_only(path)
    try:
        with reader.snapshot():
            assert reader.batch('b1').state is BatchState.PREPARED
            assert not reader.blocks(ACCOUNT)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            reader.open_difference(ACCOUNT, 'invented', at=NOW)
    finally:
        reader.close()


def test_a_missing_or_foreign_file_is_refused_read_only_too(tmp_path: Path):
    """As `open` refuses them, and no file is made."""
    missing = tmp_path / 'ledger.sqlite'
    foreign = tmp_path / 'other.sqlite'
    sqlite3.connect(foreign).close()

    for path in (missing, foreign):
        with pytest.raises(LedgerError):
            Ledger.open_read_only(path)

    assert not missing.exists()


def test_a_ledger_held_by_a_writer_is_busy_to_a_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Busy is not broken: the reader says which of the two it met."""
    path = tmp_path / 'ledger.sqlite'
    Ledger.create(path).close()
    monkeypatch.setattr(ledger_module, 'BUSY_SECONDS', 0.1)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute('BEGIN EXCLUSIVE')
        with pytest.raises(LedgerBusyError):
            Ledger.open_read_only(path)
    finally:
        writer.close()


def test_what_blocks_an_account_is_counted_in_one_place(ledger: Ledger):
    """An unfinished order, an open difference and the kill switch, each by itself."""
    assert not ledger.blocks(ACCOUNT)
    ledger.open_difference(ACCOUNT, 'invented', at=NOW)

    blocks = ledger.blocks(ACCOUNT)

    assert (blocks.unfinished_orders, blocks.open_differences, blocks.kill_switch) == (
        0,
        1,
        False,
    )
    assert blocks
    assert ledger.account_is_blocked(ACCOUNT)
    assert not ledger.blocks(OTHER_ACCOUNT)


def owner_event(
    contract_id: int | None, quantity: int | None, account: str = ACCOUNT
) -> Adjustment:
    """Return an owner's adjustment event with invented words."""
    return Adjustment(
        account, NOW, AdjustmentSource.OWNER, 'invented', contract_id, quantity, 'seen'
    )


def test_adjustments_and_closings_are_recorded_together(ledger: Ledger):
    """Each event gets its number, and the differences name the first."""
    first = ledger.open_difference(ACCOUNT, 'one', at=NOW)
    second = ledger.open_difference(ACCOUNT, 'two', at=NOW)

    numbers = ledger.record_adjustments(
        [owner_event(1, 5), owner_event(2, -5)], [first, second], at=NOW
    )

    assert numbers == [1, 2]
    assert [(one.contract_id, one.quantity) for one in ledger.adjustments(ACCOUNT)] == [
        (1, 5),
        (2, -5),
    ]
    assert ledger.open_differences(ACCOUNT) == []


@pytest.mark.parametrize(
    ('events', 'closes'),
    [
        ([], [1]),
        ([owner_event(1, 5), owner_event(2, 5, OTHER_ACCOUNT)], []),
        ([owner_event(1, 5)], [1, 1]),
        ([owner_event(1, 5)], [1, 2]),
        ([owner_event(1, 5), owner_event(2, None)], [1]),
        ([owner_event(1, 5, OTHER_ACCOUNT)], [1]),
    ],
)
def test_a_refused_adjustment_leaves_nothing_behind(
    ledger: Ledger, events: list[Adjustment], closes: list[int]
):
    """No event, two accounts, a difference twice, unknown or of another account."""
    ledger.open_difference(ACCOUNT, 'one', at=NOW)

    with pytest.raises(LedgerError):
        ledger.record_adjustments(events, closes, at=NOW)

    assert ledger.adjustments(ACCOUNT) == []
    assert ledger.adjustments(OTHER_ACCOUNT) == []
    assert len(ledger.open_differences(ACCOUNT)) == 1


def test_a_note_on_a_batch_is_an_event_that_changes_no_state(ledger: Ledger):
    """A clock that went back does not put it before what it is about."""
    ledger.create_batch(new_batch(), at=NOW)

    ledger.note_on_batch('b1', 'something to remember', at=NOW - timedelta(days=1))

    first, noted = ledger.batch_events('b1')
    assert (noted.at, noted.state, noted.note) == (
        first.at,
        first.state,
        'something to remember',
    )
    assert ledger.batch('b1').state is BatchState.PREPARED
    with pytest.raises(LedgerError):
        ledger.note_on_batch('unknown', 'x', at=NOW)
