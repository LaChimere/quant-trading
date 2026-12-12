"""The canceller over ib_async, against a made-up Gateway (design section 4.4)."""

from decimal import Decimal
from typing import Any, cast

import pytest
from ib_async import IB, RequestError, StartupFetchNONE

from quant_trading.broker.ib import (
    MAX_CANCELS_PER_CONNECTION,
    Connection,
    IbCanceller,
    listed_from,
)
from quant_trading.broker.port import BrokerError, ListedOrder
from tests.unit_tests.broker.test_ib import (
    ACCOUNT,
    CONNECTION,
    OTHER,
    FakeGateway,
    open_trade,
)

REFERENCE = 'qt-paper-20261211-1-1'
LISTED = ListedOrder(REFERENCE, 900001, 12, 17, 'PreSubmitted')


class CancellingGateway(FakeGateway):
    """The made-up Gateway with ib_async's `cancelOrder`."""

    def cancelOrder(self, order: Any) -> Any:  # noqa: N802 - ib_async's name
        """Record the cancel and give its canned answer."""
        return self._answer('cancelOrder', order)


def connected(**answers: Any) -> tuple[IbCanceller, CancellingGateway]:
    """Return a canceller connected to a made-up Gateway."""
    gateway = CancellingGateway(**answers)
    canceller = IbCanceller(CONNECTION, gateway=cast('IB', gateway))
    canceller.connect()
    return canceller, gateway


def test_connects_as_the_broker_does():
    """The same connection settings, and the same check of the managed accounts."""
    _, gateway = connected()

    ((arguments, named),) = gateway.called('connect')
    assert arguments == ('127.0.0.1', 4002)
    assert named == {
        'clientId': 17,
        'timeout': 10,
        'readonly': True,
        'account': ACCOUNT,
        'fetchFields': StartupFetchNONE,
    }
    assert gateway.RaiseRequestErrors is True


@pytest.mark.parametrize('managed', [[], [OTHER], [ACCOUNT, OTHER]])
def test_refuses_a_gateway_that_does_not_manage_exactly_the_account(
    managed: list[str],
):
    """No cancel can reach another account."""
    gateway = CancellingGateway(managedAccounts=managed)
    canceller = IbCanceller(CONNECTION, gateway=cast('IB', gateway))

    with pytest.raises(BrokerError, match='not exactly the configured one'):
        canceller.connect()

    assert gateway.connected is False


def test_client_id_zero_and_a_second_connection_are_refused():
    """Client 0 would be sent every order placed by hand, unasked."""
    zero = Connection('127.0.0.1', 4002, 0, ACCOUNT, 10, 30)
    with pytest.raises(BrokerError, match='must not be 0'):
        IbCanceller(zero, gateway=cast('IB', CancellingGateway())).connect()

    canceller, _ = connected()
    with pytest.raises(BrokerError, match='already connected'):
        canceller.connect()
    canceller.disconnect()
    canceller.disconnect()


def test_lists_what_cancelling_needs_of_every_open_order():
    """The reference, the three ids and IB's status."""
    canceller, gateway = connected()

    assert canceller.listed_orders() == [LISTED]
    assert len(gateway.called('reqAllOpenOrders')) == 1


@pytest.mark.parametrize(
    'changes',
    [
        {'totalQuantity': Decimal('0.5')},
        {'totalQuantity': None},
        {'action': 'SSHORT'},
        {'status': ''},
        {'orderType': 'odd', 'tif': 'odd'},
        {'contract_id': 0},
    ],
)
def test_an_order_the_strict_read_refuses_is_still_listed(changes: dict[str, Any]):
    """An order placed by hand cannot hide the program's orders from the kill switch."""
    by_hand = open_trade(orderRef='', orderId=0, clientId=0, permId=7, **changes)
    canceller, _ = connected(reqAllOpenOrders=[by_hand, open_trade()])

    first, second = canceller.listed_orders()

    assert (first.order_ref, first.order_id, first.client_id) == ('', None, None)
    assert first.perm_id == 7
    assert second == LISTED


@pytest.mark.parametrize(
    ('changes', 'field'),
    [
        ({'orderId': -1}, 'order_id'),
        ({'orderId': '12'}, 'order_id'),
        ({'orderId': True}, 'order_id'),
        ({'clientId': 2**40}, 'client_id'),
        ({'permId': 0}, 'perm_id'),
    ],
)
def test_an_id_a_cancel_could_not_name_is_left_out(changes: dict[str, Any], field: str):
    """The order is listed, so the tool reports it; it is just not cancellable."""
    trade = open_trade(**changes)
    if field == 'perm_id':
        trade.orderStatus.permId = 0

    listed = listed_from(trade, ACCOUNT)

    assert getattr(listed, field) is None
    assert listed.order_ref == REFERENCE


def test_an_order_of_another_account_stops_the_list():
    """It cannot be placed, and dropping it could hide a working order."""
    canceller, _ = connected(reqAllOpenOrders=[open_trade(account=OTHER)])

    with pytest.raises(BrokerError, match='does not name the configured account'):
        canceller.listed_orders()


def test_cancels_the_order_ib_listed_by_ib_asyncs_own_record():
    """The cancel goes out with the very order object the list returned."""
    trade = open_trade()
    canceller, gateway = connected(reqAllOpenOrders=[trade])
    (listed,) = canceller.listed_orders()

    canceller.cancel(listed)

    (((sent,), _),) = gateway.called('cancelOrder')
    assert sent is trade.order


@pytest.mark.parametrize(
    'order',
    [
        ListedOrder(REFERENCE, 900001, 12, 18, 'PreSubmitted'),
        ListedOrder(REFERENCE, 900001, 12, None, 'PreSubmitted'),
        ListedOrder(REFERENCE, 900001, None, 17, 'PreSubmitted'),
    ],
)
def test_an_order_of_another_client_id_or_without_an_order_id_is_not_cancelled(
    order: ListedOrder,
):
    """IB would apply the order id to this client's own orders."""
    canceller, gateway = connected()
    canceller.listed_orders()

    with pytest.raises(BrokerError, match='only under the client id'):
        canceller.cancel(order)

    assert gateway.called('cancelOrder') == []


def test_an_order_that_was_not_in_the_last_list_is_not_cancelled():
    """Not before a list, not after a new connection, not an order id never seen."""
    canceller, gateway = connected()

    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(LISTED)
    canceller.listed_orders()
    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(ListedOrder(REFERENCE, 900001, 13, 17, 'PreSubmitted'))
    canceller.disconnect()
    canceller.connect()
    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(LISTED)

    assert gateway.called('cancelOrder') == []


@pytest.mark.parametrize(
    ('failure', 'problem'),
    [
        (TimeoutError(), 'did not answer the request for the open orders in time'),
        (RequestError(1, 321, ACCOUNT), r'refused the request .* \(error 321\)'),
        (ConnectionResetError(), r'connection failed .* \(ConnectionResetError\)'),
    ],
)
def test_a_list_that_fails_is_a_broker_error_without_ibs_text(
    failure: Exception, problem: str
):
    """An empty answer would read as no order to cancel."""
    canceller, _ = connected(reqAllOpenOrders=failure)

    with pytest.raises(BrokerError, match=problem) as raised:
        canceller.listed_orders()

    assert ACCOUNT not in str(raised.value)


def test_a_cancel_that_cannot_be_sent_is_a_broker_error():
    """A lost connection while cancelling is reported, not swallowed."""
    canceller, _ = connected(cancelOrder=ConnectionResetError())
    (listed,) = canceller.listed_orders()

    with pytest.raises(BrokerError, match='ConnectionResetError'):
        canceller.cancel(listed)


def test_nothing_works_without_a_connection():
    """A canceller that was never connected, or was disconnected, asks nothing."""
    gateway = CancellingGateway()
    canceller = IbCanceller(CONNECTION, gateway=cast('IB', gateway))

    with pytest.raises(BrokerError, match='not connected'):
        canceller.listed_orders()
    canceller.connect()
    (listed,) = canceller.listed_orders()
    canceller.disconnect()
    with pytest.raises(BrokerError):
        canceller.cancel(listed)

    assert gateway.called('cancelOrder') == []


def test_after_a_cancel_the_list_is_read_only_on_a_new_connection():
    """ib_async has changed its own record of the order by then."""
    canceller, gateway = connected()
    (listed,) = canceller.listed_orders()
    canceller.cancel(listed)

    with pytest.raises(BrokerError, match='only on a new one'):
        canceller.listed_orders()

    assert len(gateway.called('reqAllOpenOrders')) == 1
    canceller.disconnect()
    canceller.connect()
    assert canceller.listed_orders() == [LISTED]


def test_a_list_that_fails_leaves_nothing_of_the_list_before_it_cancellable():
    """A cancel names an order of the last list that was read, not of an older one."""
    canceller, gateway = connected()
    (listed,) = canceller.listed_orders()
    gateway.answers['reqAllOpenOrders'] = TimeoutError()
    with pytest.raises(BrokerError):
        canceller.listed_orders()

    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(listed)

    assert gateway.called('cancelOrder') == []


@pytest.mark.parametrize(
    'other',
    [
        ListedOrder('qt-paper-20261211-1-2', 900001, 12, 17, 'PreSubmitted'),
        ListedOrder(REFERENCE, 900002, 12, 17, 'PreSubmitted'),
    ],
)
def test_an_order_id_that_now_names_another_order_is_not_cancelled(
    other: ListedOrder,
):
    """The reference and the permanent id must be the listed ones as well."""
    canceller, gateway = connected()
    canceller.listed_orders()

    with pytest.raises(BrokerError, match='not in the last list'):
        canceller.cancel(other)

    assert gateway.called('cancelOrder') == []


def test_one_connection_sends_only_so_many_cancels():
    """Beyond ib_async's pacing a disconnect would drop queued cancels unseen."""
    count = MAX_CANCELS_PER_CONNECTION + 1
    trades = [
        open_trade(orderId=number, permId=900000 + number, orderRef=f'qt-x-1-{number}')
        for number in range(1, count + 1)
    ]
    for trade in trades:
        trade.orderStatus.permId = trade.order.permId
    canceller, gateway = connected(reqAllOpenOrders=trades)
    listed = canceller.listed_orders()

    for order in listed[:-1]:
        canceller.cancel(order)
    with pytest.raises(BrokerError, match='the rest need a new one'):
        canceller.cancel(listed[-1])

    assert len(gateway.called('cancelOrder')) == MAX_CANCELS_PER_CONNECTION
