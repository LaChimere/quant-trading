"""The simulated canceller behind the `Canceller` port (design 4.4 and 11)."""

import inspect
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import pytest

from quant_trading.broker.ib import IbCanceller
from quant_trading.broker.port import (
    MAX_CANCELS_PER_CONNECTION,
    AccountSummary,
    BrokerError,
    BrokerOrder,
    Canceller,
    ListedOrder,
)
from quant_trading.orders.planning import Side
from tests.simulation.broker import (
    CANCEL,
    CONNECT,
    LIST_ORDERS,
    SimulatedBroker,
    SimulatedIb,
    StateError,
    load,
    save,
)
from tests.simulation.canceller import (
    ANSWERS,
    PENDING,
    TAKE_BACK,
    TOO_LATE,
    SimulatedCanceller,
)

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SPY = 756733
SUMMARY = AccountSummary('INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), Decimal(900))
OURS = BrokerOrder(
    'qt-sim-1-1', 900001, 12, 17, SPY, Side.BUY, 3, 'MKT', 'OPG', 'Submitted', 1
)
THEIRS = BrokerOrder(
    'qt-sim-1-2', 900002, 12, 23, SPY, Side.BUY, 1, 'MKT', 'OPG', 'Submitted', 0
)
BY_HAND = BrokerOrder('', 0, 0, 0, SPY, Side.SELL, 1, 'LMT', 'DAY', 'Submitted', 0)
LISTED = ListedOrder('qt-sim-1-1', 900001, 12, 17, 'Submitted')


def connected(path: Path, **state: Any) -> SimulatedCanceller:
    """Save a simulated IB with the three open orders and connect a canceller to it."""
    orders = [OURS, THEIRS, BY_HAND]
    save(SimulatedIb([ACCOUNT], SUMMARY, open_orders=orders, **state), path)
    canceller = SimulatedCanceller(path, ACCOUNT, client_id=17)
    canceller.connect()
    return canceller


def test_both_cancellers_have_the_ports_calls_with_the_ports_signatures():
    """The simulated and the real canceller cannot drift from the port unseen."""
    calls = {name for name in vars(Canceller) if not name.startswith('_')}

    assert calls == {'connect', 'disconnect', 'listed_orders', 'cancel'}
    for name in calls:
        port = inspect.signature(getattr(Canceller, name))
        assert inspect.signature(getattr(SimulatedCanceller, name)) == port, name
        assert inspect.signature(getattr(IbCanceller, name)) == port, name


def test_lists_every_open_order_with_unusable_ids_left_out(tmp_path: Path):
    """An id of zero is one a cancel could not name, as with the real canceller."""
    canceller = connected(tmp_path / 'ib.json')

    assert canceller.listed_orders() == [
        LISTED,
        ListedOrder('qt-sim-1-2', 900002, 12, 23, 'Submitted'),
        ListedOrder('', None, None, None, 'Submitted'),
    ]


def test_a_cancelled_order_is_one_the_broker_then_reads_as_completed(tmp_path: Path):
    """It leaves the open list and keeps what was filled before."""
    path = tmp_path / 'ib.json'
    canceller = connected(path)
    canceller.listed_orders()

    canceller.cancel(LISTED)

    broker = SimulatedBroker(path, ACCOUNT)
    broker.connect()
    assert [order.order_ref for order in broker.open_orders()] == ['qt-sim-1-2', '']
    (done,) = broker.completed_orders()
    assert (done.order_ref, done.status, done.filled_quantity) == (
        'qt-sim-1-1',
        'Cancelled',
        1,
    )
    assert load(path).cancels_received == ['qt-sim-1-1']


@pytest.mark.parametrize(
    ('answer', 'status'), [(TOO_LATE, 'Submitted'), (PENDING, 'PendingCancel')]
)
def test_a_cancel_ib_does_not_carry_out_leaves_the_order_listed(
    tmp_path: Path, answer: str, status: str
):
    """The cancel was received all the same."""
    path = tmp_path / 'ib.json'
    canceller = connected(path, cancellations={'qt-sim-1-1': answer})
    canceller.listed_orders()

    canceller.cancel(LISTED)

    state = load(path)
    assert state.open_orders[0] == BrokerOrder(
        'qt-sim-1-1', 900001, 12, 17, SPY, Side.BUY, 3, 'MKT', 'OPG', status, 1
    )
    assert state.completed_orders == []
    assert state.cancels_received == ['qt-sim-1-1']


def test_only_an_order_of_this_client_id_from_the_last_list_is_cancelled(
    tmp_path: Path,
):
    """The order id of another client's order would name this client's own order."""
    path = tmp_path / 'ib.json'
    canceller = connected(path)

    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(LISTED)
    theirs, by_hand = canceller.listed_orders()[1:]
    with pytest.raises(BrokerError, match='only under the client id'):
        canceller.cancel(theirs)
    with pytest.raises(BrokerError, match='only under the client id'):
        canceller.cancel(by_hand)
    canceller.disconnect()
    canceller.connect()
    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(LISTED)

    assert load(path).cancels_received == []
    assert len(load(path).open_orders) == 3


def test_an_order_that_left_the_list_meanwhile_is_cancelled_without_effect(
    tmp_path: Path,
):
    """As when the order filled between the list and the cancel."""
    path = tmp_path / 'ib.json'
    canceller = connected(path)
    canceller.listed_orders()
    state = load(path)
    del state.open_orders[0]
    save(state, path)

    canceller.cancel(LISTED)

    state = load(path)
    assert state.completed_orders == []
    assert state.cancels_received == ['qt-sim-1-1']


@pytest.mark.parametrize('failing', [LIST_ORDERS, CANCEL])
def test_a_call_that_is_told_to_fail_raises_as_the_real_one_would(
    tmp_path: Path, failing: str
):
    """A test can take the list or the cancel away."""
    path = tmp_path / 'ib.json'
    canceller = connected(path)
    canceller.listed_orders()
    state = load(path)
    state.failing = {failing}
    save(state, path)

    with pytest.raises(BrokerError, match=f'did not answer the request for {failing}'):
        canceller.listed_orders() if failing == LIST_ORDERS else canceller.cancel(
            LISTED
        )

    assert load(path).cancels_received == []


def test_connecting_is_checked_as_the_real_canceller_checks_it(tmp_path: Path):
    """The managed accounts, client id 0, a second connection, a Gateway that is not there."""
    path = tmp_path / 'ib.json'
    save(SimulatedIb(['DU0000002'], SUMMARY), path)
    with pytest.raises(BrokerError, match='not exactly the configured one'):
        SimulatedCanceller(path, ACCOUNT, client_id=17).connect()
    save(SimulatedIb([ACCOUNT], SUMMARY, failing={CONNECT}), path)
    with pytest.raises(BrokerError):
        SimulatedCanceller(path, ACCOUNT, client_id=17).connect()
    save(SimulatedIb([ACCOUNT], SUMMARY), path)
    with pytest.raises(BrokerError, match='must not be 0'):
        SimulatedCanceller(path, ACCOUNT, client_id=0).connect()
    canceller = SimulatedCanceller(path, ACCOUNT, client_id=17)
    with pytest.raises(BrokerError, match='not connected'):
        canceller.listed_orders()
    canceller.connect()
    with pytest.raises(BrokerError, match='already connected'):
        canceller.connect()


def test_the_script_reads_back_and_a_bad_one_is_refused(tmp_path: Path):
    """The state file keeps the script and the cancels received."""
    path = tmp_path / 'ib.json'
    script = {f'qt-sim-1-{n}': answer for n, answer in enumerate(sorted(ANSWERS))}
    state = SimulatedIb(
        [ACCOUNT], SUMMARY, cancellations=script, cancels_received=['a']
    )
    save(state, path)

    assert load(path) == state
    assert TAKE_BACK in ANSWERS

    path.write_text(path.read_text('utf-8').replace('"too_late"', '7'), 'utf-8')
    with pytest.raises(StateError, match='cancellations'):
        load(path)
    state.cancels_received = cast('list[str]', [7])
    with pytest.raises(StateError, match='cancels_received'):
        save(state, path)


def test_an_answer_the_canceller_does_not_know_is_a_mistake(tmp_path: Path):
    """A misspelt script does not pass as a cancel."""
    canceller = connected(tmp_path / 'ib.json', cancellations={'qt-sim-1-1': 'to_late'})
    canceller.listed_orders()

    with pytest.raises(ValueError, match='not an answer'):
        canceller.cancel(LISTED)


def test_after_a_cancel_the_list_is_read_only_on_a_new_connection(tmp_path: Path):
    """As with the real canceller, whose own records a cancel has changed."""
    canceller = connected(tmp_path / 'ib.json')
    canceller.listed_orders()
    canceller.cancel(LISTED)

    with pytest.raises(BrokerError, match='only on a new one'):
        canceller.listed_orders()

    canceller.disconnect()
    canceller.connect()
    assert len(canceller.listed_orders()) == 2


def test_a_cancel_must_name_the_whole_listed_record(tmp_path: Path):
    """As with the real canceller, an order id alone is not enough."""
    path = tmp_path / 'ib.json'
    canceller = connected(path)
    canceller.listed_orders()

    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(ListedOrder('qt-sim-1-1', 900009, 12, 17, 'Submitted'))

    assert load(path).cancels_received == []


def test_one_connection_takes_only_so_many_cancels(tmp_path: Path):
    """The cap is the port's, so the simulated canceller holds it too."""
    path = tmp_path / 'ib.json'
    count = MAX_CANCELS_PER_CONNECTION + 1
    orders = [
        BrokerOrder(f'qt-sim-1-{n}', 900000 + n, n, 17, SPY, Side.BUY, 1,
                    'MKT', 'OPG', 'Submitted', 0)
        for n in range(1, count + 1)
    ]  # fmt: skip
    save(SimulatedIb([ACCOUNT], SUMMARY, open_orders=orders), path)
    canceller = SimulatedCanceller(path, ACCOUNT, client_id=17)
    canceller.connect()
    listed = canceller.listed_orders()

    for order in listed[:-1]:
        canceller.cancel(order)
    with pytest.raises(BrokerError, match='the rest need a new one'):
        canceller.cancel(listed[-1])

    assert len(load(path).cancels_received) == MAX_CANCELS_PER_CONNECTION
