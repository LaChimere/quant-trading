"""The simulated submitter behind the `Submitter` port (design 4.9 and 11)."""

import inspect
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

import pytest

from quant_trading.broker.port import AccountSummary
from quant_trading.common.records import IbIds, OrderTerms, OrderType, TimeInForce
from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import NautilusSubmitter
from quant_trading.submit.port import (
    NodeStart,
    Outcome,
    SubmitResult,
    Submitter,
    SubmitterError,
)
from tests.simulation.broker import (
    START_NODE,
    STOP_NODE,
    SimulatedBroker,
    SimulatedIb,
    StateError,
    load,
    save,
)
from tests.simulation.submitter import (
    ACKNOWLEDGE,
    ANSWERS,
    CRASH_AFTER_SENDING,
    CRASH_BEFORE_SENDING,
    DENY,
    HOLD_INACTIVE,
    NO_ANSWER_LISTED,
    NO_ANSWER_LOST,
    RAISE,
    REJECT,
    SimulatedSubmitter,
    end_unfilled,
    fill,
)

ROOT = Path(__file__).resolve().parents[3]
ACCOUNT = 'DU0000001'
SPY = 756733
BND = 43645865
BATCH = 'qt-sim-20261211-1'
CUTOFF = datetime(2026, 12, 14, 14, 28, tzinfo=UTC)
BEFORE = CUTOFF - timedelta(minutes=1)
SUMMARY = AccountSummary(
    'INDIVIDUAL', 'USD', Decimal('100000.00'), Decimal('50000.00'), Decimal('50000.00')
)


class KilledError(Exception):
    """Stands for the end of the process in a test that stays in one process."""


def killed() -> NoReturn:
    """Raise instead of ending the test's own process."""
    raise KilledError


def node_start(**changes: Any) -> NodeStart:
    """Return a start for the batch, with some values replaced."""
    values: dict[str, Any] = {
        'batch_id': BATCH,
        'cutoff': CUTOFF,
        'prices': {SPY: Decimal('500.00'), BND: Decimal('70.00')},
        'max_notional_per_order': Decimal(5000),
        'kill_switch_is_set': lambda: False,
        'acknowledgment_timeout': timedelta(seconds=5),
        **changes,
    }
    return NodeStart(**values)


def order(
    number: int,
    *,
    contract_id: int = SPY,
    side: Side = Side.BUY,
    quantity: int = 3,
    terms: OrderTerms = MARKET_ON_OPEN,
) -> NewOrder:
    """Return an order of the batch."""
    return NewOrder(f'{BATCH}-{number}', Order(contract_id, side, quantity), terms)


def started(path: Path, *, now: datetime = BEFORE, **state: Any) -> SimulatedSubmitter:
    """Save a simulated IB and return a submitter started on it."""
    save(SimulatedIb([ACCOUNT], SUMMARY, **state), path)
    submitter = SimulatedSubmitter(
        path, ACCOUNT, client_id=17, now=lambda: now, kill=killed
    )
    submitter.start(node_start())
    return submitter


def test_both_submitters_have_the_ports_calls_with_the_ports_signatures():
    """The simulated and the real submitter cannot drift from the port unseen."""
    calls = {name for name in vars(Submitter) if not name.startswith('_')}

    assert calls == {'start', 'submit', 'stop'}
    for name in calls:
        port = inspect.signature(getattr(Submitter, name))
        assert inspect.signature(getattr(SimulatedSubmitter, name)) == port, name
        assert inspect.signature(getattr(NautilusSubmitter, name)) == port, name


def test_an_acknowledged_order_is_one_the_broker_then_reads(tmp_path: Path):
    """The simulated broker lists the order under the ids of the acknowledgment."""
    path = tmp_path / 'ib.json'
    submitter = started(path)

    result = submitter.submit(order(1))
    submitter.stop()

    assert result == SubmitResult(Outcome.ACKNOWLEDGED, IbIds(17, 'PERM-900001'), '')
    broker = SimulatedBroker(path, ACCOUNT)
    broker.connect()
    (listed,) = broker.open_orders()
    assert listed.order_ref == f'{BATCH}-1'
    assert (listed.perm_id, listed.order_id, listed.client_id) == (900001, 1, 17)
    assert (listed.contract_id, listed.side, listed.quantity) == (SPY, Side.BUY, 3)
    assert (listed.order_type, listed.time_in_force) == ('MKT', 'OPG')
    assert (listed.status, listed.filled_quantity) == ('PreSubmitted', 0)


def test_ids_go_on_from_the_orders_ib_already_holds(tmp_path: Path):
    """A permanent id is never reused; an order id counts within the client."""
    path = tmp_path / 'ib.json'
    submitter = started(path)
    submitter.submit(order(1))
    state = load(path)
    end_unfilled(state, f'{BATCH}-1', status='Cancelled')
    save(state, path)

    second = submitter.submit(order(2, contract_id=BND, side=Side.SELL))

    assert second.ids == IbIds(17, 'PERM-900002')
    (listed,) = load(path).open_orders
    assert (listed.order_id, listed.side, listed.contract_id) == (2, Side.SELL, BND)


@pytest.mark.parametrize(
    ('terms', 'ib_names'),
    [
        (OrderTerms(OrderType.MARKET, TimeInForce.DAY), ('MKT', 'DAY')),
        (
            OrderTerms(OrderType.LIMIT, TimeInForce.OPENING_AUCTION, Decimal(499)),
            ('LMT', 'OPG'),
        ),
        (OrderTerms(OrderType.MARKET_ON_CLOSE, TimeInForce.DAY), ('MOC', 'DAY')),
        (
            OrderTerms(OrderType.LIMIT_ON_CLOSE, TimeInForce.DAY, Decimal(499)),
            ('LOC', 'DAY'),
        ),
    ],
)
def test_ib_lists_the_order_under_its_own_names(
    tmp_path: Path, terms: OrderTerms, ib_names: tuple[str, str]
):
    """The names are the ones the program's own reads of IB understand."""
    path = tmp_path / 'ib.json'

    started(path).submit(order(1, terms=terms))

    (listed,) = load(path).open_orders
    assert (listed.order_type, listed.time_in_force) == ib_names


@pytest.mark.parametrize(
    ('answer', 'note', 'status'),
    [
        (REJECT, 'the node reported OrderRejected before an acknowledgment', None),
        (
            HOLD_INACTIVE,
            'the node reported OrderRejected before an acknowledgment',
            'Inactive',
        ),
        (
            NO_ANSWER_LISTED,
            'no answer from the node within the acknowledgment timeout',
            'PreSubmitted',
        ),
        (
            NO_ANSWER_LOST,
            'no answer from the node within the acknowledgment timeout',
            None,
        ),
    ],
)
def test_an_order_without_an_acknowledgment_is_unknown_and_ends_the_sending(
    tmp_path: Path, answer: str, note: str, status: str | None
):
    """Only IB's record says what became of it; nothing goes after it."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': answer})

    first = submitter.submit(order(1))
    second = submitter.submit(order(2))

    assert first == SubmitResult(Outcome.UNKNOWN, None, note)
    assert second == SubmitResult(
        Outcome.NOT_SENT, None, f'order {BATCH}-1 was not acknowledged'
    )
    assert [held.status for held in load(path).open_orders] == (
        [] if status is None else [status]
    )


def test_an_order_above_the_limit_is_denied_and_never_reaches_ib(tmp_path: Path):
    """The node's own limit holds here as in the real node, whatever the script."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': CRASH_AFTER_SENDING})

    exact = submitter.submit(order(2, quantity=10))
    above = submitter.submit(order(1, quantity=11))
    after = submitter.submit(order(3))

    assert exact.outcome is Outcome.ACKNOWLEDGED
    assert above == SubmitResult(
        Outcome.DENIED,
        None,
        'Nautilus denied the order: NOTIONAL_EXCEEDS_MAX_PER_ORDER',
    )
    assert after.outcome is Outcome.NOT_SENT
    assert [held.order_ref for held in load(path).open_orders] == [f'{BATCH}-2']


def test_a_limit_order_is_valued_at_its_limit_price(tmp_path: Path):
    """As the real node values it."""
    submitter = started(tmp_path / 'ib.json')
    cheap = OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal(400))
    dear = OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal(501))

    assert submitter.submit(order(1, quantity=12, terms=cheap)).outcome is (
        Outcome.ACKNOWLEDGED
    )
    assert submitter.submit(order(2, quantity=10, terms=dear)).outcome is Outcome.DENIED


def test_a_crash_before_sending_leaves_nothing_at_ib(tmp_path: Path):
    """The process ends with the order still unsent."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': CRASH_BEFORE_SENDING})

    with pytest.raises(KilledError):
        submitter.submit(order(1))

    assert load(path).open_orders == []


def test_a_crash_after_sending_leaves_the_order_at_ib(tmp_path: Path):
    """The process ends before it could note the acknowledgment."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': CRASH_AFTER_SENDING})

    with pytest.raises(KilledError):
        submitter.submit(order(1))

    assert [held.order_ref for held in load(path).open_orders] == [f'{BATCH}-1']


_CRASHING_RUN = """
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.port import NodeStart
from tests.simulation.submitter import SimulatedSubmitter

submitter = SimulatedSubmitter(
    Path(sys.argv[1]), 'DU0000001', client_id=17, now=lambda: datetime.now(UTC)
)
submitter.start(
    NodeStart(
        'qt-sim-20261211-1',
        datetime.now(UTC) + timedelta(hours=1),
        {756733: Decimal(500)},
        Decimal(5000),
        lambda: False,
        timedelta(seconds=5),
    )
)
submitter.submit(
    NewOrder('qt-sim-20261211-1-1', Order(756733, Side.BUY, 3), MARKET_ON_OPEN)
)
print('still alive')
"""


def test_the_crash_really_kills_the_process(tmp_path: Path):
    """Left to itself the submitter ends its process as SIGKILL does."""
    path = tmp_path / 'ib.json'
    save(
        SimulatedIb(
            [ACCOUNT], SUMMARY, submissions={f'{BATCH}-1': CRASH_AFTER_SENDING}
        ),
        path,
    )

    done = subprocess.run(  # noqa: S603
        [sys.executable, '-c', _CRASHING_RUN, str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert done.returncode == -9
    assert done.stdout == ''
    assert [held.order_ref for held in load(path).open_orders] == [f'{BATCH}-1']


def test_the_ports_rules_hold_in_the_simulation_too(tmp_path: Path):
    """Cutoff, kill switch and the batch's ids come from the shared session."""
    path = tmp_path / 'ib.json'
    late = started(path, now=CUTOFF)

    assert late.submit(order(1)) == SubmitResult(
        Outcome.NOT_SENT, None, 'the cutoff has passed'
    )
    other = NewOrder('qt-sim-20261211-2-1', Order(SPY, Side.BUY, 1), MARKET_ON_OPEN)
    with pytest.raises(ValueError, match='not of batch'):
        late.submit(other)
    assert load(path).open_orders == []


def test_the_kill_switch_stops_an_order_in_the_simulation(tmp_path: Path):
    """The flag is asked before each order."""
    path = tmp_path / 'ib.json'
    save(SimulatedIb([ACCOUNT], SUMMARY), path)
    flag = iter([False, True])
    submitter = SimulatedSubmitter(path, ACCOUNT, client_id=17, now=lambda: BEFORE)
    submitter.start(node_start(kill_switch_is_set=lambda: next(flag)))

    assert submitter.submit(order(1)).outcome is Outcome.ACKNOWLEDGED
    assert submitter.submit(order(2)) == SubmitResult(
        Outcome.NOT_SENT, None, 'the kill switch is set'
    )


@pytest.mark.parametrize(
    'state',
    [
        SimulatedIb([ACCOUNT], SUMMARY, failing={START_NODE}),
        SimulatedIb(['DU0000002'], SUMMARY),
        SimulatedIb([ACCOUNT, 'DU0000002'], SUMMARY),
    ],
)
def test_a_node_that_cannot_start_says_what_the_real_one_says(
    tmp_path: Path, state: SimulatedIb
):
    """The message names no account, as the real node's does not."""
    path = tmp_path / 'ib.json'
    save(state, path)
    submitter = SimulatedSubmitter(path, ACCOUNT, client_id=17, now=lambda: BEFORE)

    with pytest.raises(SubmitterError) as raised:
        submitter.start(node_start())

    assert str(raised.value) == (
        'the node did not start: running it failed (RuntimeError)'
    )
    with pytest.raises(SubmitterError, match='not started'):
        submitter.submit(order(1))
    # As with the real node, a start that failed can be tried again.
    save(SimulatedIb([ACCOUNT], SUMMARY), path)
    submitter.start(node_start())
    assert submitter.submit(order(1)).outcome is Outcome.ACKNOWLEDGED


def test_a_submitter_takes_nothing_while_stopped_and_starts_again_like_the_real_one(
    tmp_path: Path,
):
    """Started twice it refuses; stopped, it can serve again, with a new session."""
    path = tmp_path / 'ib.json'
    save(SimulatedIb([ACCOUNT], SUMMARY), path)
    submitter = SimulatedSubmitter(path, ACCOUNT, client_id=17, now=lambda: BEFORE)

    with pytest.raises(SubmitterError, match='not started'):
        submitter.submit(order(1))
    submitter.start(node_start())
    with pytest.raises(SubmitterError, match='already started'):
        submitter.start(node_start())
    submitter.submit(order(1))
    submitter.stop()
    submitter.stop()
    with pytest.raises(SubmitterError, match='not started'):
        submitter.submit(order(2))
    submitter.start(node_start())

    assert submitter.submit(order(2)).outcome is Outcome.ACKNOWLEDGED


def test_stopping_cancels_nothing(tmp_path: Path):
    """An acknowledged order stays open at IB when the node ends (design 4.5)."""
    path = tmp_path / 'ib.json'
    submitter = started(path)
    submitter.submit(order(1))

    submitter.stop()

    assert [held.status for held in load(path).open_orders] == ['PreSubmitted']


def test_a_fill_shows_in_every_record_the_broker_reads(tmp_path: Path):
    """The order completes, an execution appears, position and cash move."""
    path = tmp_path / 'ib.json'
    submitter = started(path, positions={SPY: 2})
    submitter.submit(order(1))
    submitter.submit(order(2, contract_id=BND, side=Side.SELL, quantity=4))
    state = load(path)
    at = datetime(2026, 12, 14, 14, 30, 1, tzinfo=UTC)

    fill(state, f'{BATCH}-1', price=Decimal('501.25'), at=at, execution_id='e1')
    fill(state, f'{BATCH}-2', price=Decimal('70.50'), at=at, execution_id='e2')
    save(state, path)

    state = load(path)
    assert state.open_orders == []
    assert [(held.status, held.filled_quantity) for held in state.completed_orders] == [
        ('Filled', 3),
        ('Filled', 4),
    ]
    first, second = state.executions
    assert (first.execution_id, first.order_ref, first.perm_id) == (
        'e1',
        f'{BATCH}-1',
        900001,
    )
    assert (first.quantity, first.cumulative_quantity, first.price) == (
        3,
        3,
        Decimal('501.25'),
    )
    assert (second.side, second.contract_id, second.at) == (Side.SELL, BND, at)
    assert state.positions == {SPY: 5, BND: -4}
    assert state.summary.total_cash == Decimal('50000.00') - Decimal(
        '1503.75'
    ) + Decimal('282.00')


def test_an_order_ended_unfilled_is_completed_with_nothing_filled(tmp_path: Path):
    """As an opening-auction order that found no match ends."""
    path = tmp_path / 'ib.json'
    started(path).submit(order(1))
    state = load(path)

    end_unfilled(state, f'{BATCH}-1', status='Cancelled')

    assert state.open_orders == []
    assert [(held.status, held.filled_quantity) for held in state.completed_orders] == [
        ('Cancelled', 0)
    ]
    assert state.executions == []


def test_an_order_ib_does_not_hold_cannot_be_filled_or_ended():
    """A test that names the wrong order hears of it."""
    state = SimulatedIb([ACCOUNT], SUMMARY)
    at = datetime(2026, 12, 14, 14, 30, tzinfo=UTC)

    with pytest.raises(ValueError, match='not enough values'):
        fill(state, 'nothing', price=Decimal(1), at=at, execution_id='e')
    with pytest.raises(ValueError, match='not enough values'):
        end_unfilled(state, 'nothing', status='Cancelled')


def test_the_script_reads_back_and_a_bad_one_is_refused(tmp_path: Path):
    """The state file keeps the script; what is not text is refused on load."""
    path = tmp_path / 'ib.json'
    script = {f'{BATCH}-{n}': answer for n, answer in enumerate(sorted(ANSWERS))}
    save(SimulatedIb([ACCOUNT], SUMMARY, submissions=script), path)

    assert load(path).submissions == script
    assert ACKNOWLEDGE in ANSWERS

    path.write_text(path.read_text('utf-8').replace('"acknowledge"', '7'), 'utf-8')
    with pytest.raises(StateError):
        load(path)


def test_an_answer_the_submitter_does_not_know_is_a_mistake(tmp_path: Path):
    """A misspelt script does not pass as an acknowledgment."""
    submitter = started(tmp_path / 'ib.json', submissions={f'{BATCH}-1': 'acknowlege'})

    with pytest.raises(ValueError, match='not an answer'):
        submitter.submit(order(1))


def test_a_scripted_denial_reaches_no_ib_and_ends_the_sending(tmp_path: Path):
    """A test can have the node deny an order that is within the limit."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': DENY})

    assert submitter.submit(order(1)).outcome is Outcome.DENIED
    assert submitter.submit(order(2)).outcome is Outcome.NOT_SENT
    assert load(path).open_orders == []


def test_a_submitter_that_raises_after_sending_leaves_the_order_at_ib(tmp_path: Path):
    """The error is passed on, and the session sends nothing more."""
    path = tmp_path / 'ib.json'
    submitter = started(path, submissions={f'{BATCH}-1': RAISE})

    with pytest.raises(RuntimeError, match='failed after sending'):
        submitter.submit(order(1))

    assert [held.order_ref for held in load(path).open_orders] == [f'{BATCH}-1']
    assert submitter.submit(order(2)) == SubmitResult(
        Outcome.NOT_SENT, None, f'the hand-over of order {BATCH}-1 failed'
    )


def test_a_stop_that_is_told_to_fail_raises_once_and_leaves_the_submitter_stopped(
    tmp_path: Path,
):
    """As a node that does not end in time; a stop without a start fails nothing."""
    path = tmp_path / 'ib.json'
    submitter = started(path, failing={STOP_NODE})

    with pytest.raises(SubmitterError, match='did not stop in time'):
        submitter.stop()

    submitter.stop()
    with pytest.raises(SubmitterError, match='not started'):
        submitter.submit(order(1))
