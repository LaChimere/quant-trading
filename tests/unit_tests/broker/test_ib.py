"""The ib_async broker against a made-up Gateway (design section 4.8).

Nothing here connects anywhere but to a socket of its own. ib_async's own record types are built by
hand, with invented values, in the shape ib_async 3.1 hands them over.
"""

import asyncio
import dataclasses
import inspect
import socket
import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from ib_async import (
    IB,
    AccountValue,
    BarData,
    Contract,
    ContractDetails,
    Execution,
    Fill,
    Order,
    OrderStatus,
    Position,
    RequestError,
    StartupFetchNONE,
    Trade,
)
from ib_async import connection as ib_connection
from ib_async.objects import CommissionReport
from ib_async.order import OrderState

from quant_trading.broker.ib import (
    Connection,
    IbBroker,
    IbCanceller,
    bars_from,
    completed_from,
    execution_from,
    order_from,
    positions_from,
    summary_from,
)
from quant_trading.broker.port import (
    AccountSummary,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
    PortClosedError,
)
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side

if TYPE_CHECKING:
    from collections.abc import Callable

ACCOUNT = 'DU0000001'
OTHER = 'DU0000002'
SPY = 756733
CONNECTION = Connection('127.0.0.1', 4002, 17, ACCOUNT, 10, 30)
AT = datetime(2026, 12, 14, 14, 30, 1, tzinfo=UTC)
LIQUID = '20261214:0930-20261214:1600;20261215:CLOSED'


def value(tag: str, text: str, currency: str = 'USD', account: str = ACCOUNT) -> Any:
    """Describe one row of IB's account summary."""
    return AccountValue(account, tag, text, currency, '')


SUMMARY = [
    value('AccountType', 'INDIVIDUAL', ''),
    value('NetLiquidation', '100500.25'),
    value('TotalCashValue', '50250.75'),
    value('SettledCash', '50000.00'),
    value('BuyingPower', '200000'),
]


def position(shares: str | None, contract_id: int = SPY, account: str = ACCOUNT) -> Any:
    """Describe one row of IB's positions."""
    held = None if shares is None else Decimal(shares)
    return Position(account, Contract(conId=contract_id), held, Decimal('500.1'))


def open_trade(**changes: Any) -> Trade:
    """Describe a resting market-on-open buy as IB's open-order list shows it."""
    order_facts: dict[str, Any] = {
        'orderId': 12,
        'clientId': 17,
        'permId': 900001,
        'action': 'BUY',
        'totalQuantity': Decimal(3),
        'orderType': 'MKT',
        'tif': 'OPG',
        'orderRef': 'qt-paper-20261211-1-1',
        'account': ACCOUNT,
    }
    status_facts: dict[str, Any] = {
        'orderId': 12,
        'status': 'PreSubmitted',
        'filled': Decimal(0),
        'remaining': Decimal(3),
        'permId': 900001,
        'clientId': 17,
    }
    contract_id = changes.pop('contract_id', SPY)
    for name, change in changes.items():
        (status_facts if name in {'status', 'filled'} else order_facts)[name] = change
    order = Order(**order_facts)
    # ib_async sets `serverOrder` on every trade it builds from an open-order message.
    return Trade(
        Contract(conId=contract_id),
        order,
        OrderStatus(**status_facts),
        serverOrder=dataclasses.replace(order),
    )


def completed_trade(**changes: Any) -> Trade:
    """Describe a filled order as IB's completed-order list shows it."""
    order_facts: dict[str, Any] = {
        'permId': 900001,
        'action': 'BUY',
        'totalQuantity': Decimal(0),
        'filledQuantity': Decimal(3),
        'orderType': 'MKT',
        'tif': 'OPG',
        'orderRef': 'qt-paper-20261211-1-1',
        'account': ACCOUNT,
    }
    status = changes.pop('status', 'Filled')
    return Trade(
        Contract(conId=SPY),
        Order(**(order_facts | changes)),
        OrderStatus(status=status),
    )


def fill(**changes: Any) -> Fill:
    """Describe one execution as IB's execution list shows it."""
    facts: dict[str, Any] = {
        'execId': '0000e0d5.6596b4c1.01.01',
        'time': AT,
        'acctNumber': ACCOUNT,
        'side': 'BOT',
        'shares': Decimal(3),
        'price': Decimal('512.34'),
        'permId': 900001,
        'clientId': 17,
        'orderId': 12,
        'cumQty': Decimal(3),
        'orderRef': 'qt-paper-20261211-1-1',
    }
    contract_id = changes.pop('contract_id', SPY)
    return Fill(
        Contract(conId=contract_id),
        Execution(**(facts | changes)),
        CommissionReport(),
        AT,
    )


def bar_row(day: Any = date(2026, 12, 11), **changes: Any) -> BarData:
    """Describe one daily bar as IB sends it."""
    facts: dict[str, Any] = {
        'date': day,
        'open': Decimal('510.00'),
        'high': Decimal('513.5'),
        'low': Decimal('509.123456'),
        'close': Decimal('512.34'),
        'volume': Decimal(1000),
    }
    return BarData(**(facts | changes))


class FakeGateway:
    """Stand in for ib_async's client: canned answers, and a record of what was asked."""

    def __init__(self, **answers: Any) -> None:
        self.answers: dict[str, Any] = {
            'managedAccounts': [ACCOUNT],
            'accountSummary': SUMMARY,
            'reqPositions': [position('10')],
            'reqAllOpenOrders': [open_trade()],
            'reqCompletedOrders': [completed_trade()],
            'reqExecutions': [fill()],
            'reqContractDetails': [
                ContractDetails(
                    contract=Contract(conId=SPY, symbol='SPY', exchange='SMART'),
                    timeZoneId='US/Eastern',
                    tradingHours=LIQUID,
                    liquidHours=LIQUID,
                )
            ],
            'reqHistoricalData': [bar_row()],
        } | answers
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.kept: list[Trade] = list(answers.get('trades', []))
        """The trades ib_async holds for the connection, as its `trades()` gives them."""
        self.connected = False
        self.RequestTimeout = 0.0
        self.RaiseRequestErrors = False
        self.wrapper = IB().wrapper
        """ib_async's own record of the connection, which the broker clears rows from."""

    def _answer(self, name: str, *arguments: Any, **named: Any) -> Any:
        """Record a call and give its canned answer, raising it if it is an error."""
        # A call that the real client would refuse must fail here too.
        inspect.signature(getattr(IB, name)).bind(self, *arguments, **named)
        self.calls.append((name, arguments, named))
        answer = self.answers.get(name)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def called(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        """Return the arguments of every call of one method."""
        return [(args, named) for called, args, named in self.calls if called == name]

    @property
    def client(self) -> SimpleNamespace:
        """Answer as ib_async does after a connection that got past the port."""
        return SimpleNamespace(conn=SimpleNamespace(numMsgSent=1))

    def connect(self, *arguments: Any, **named: Any) -> None:
        """Record the connection."""
        self._answer('connect', *arguments, **named)
        self.connected = True

    def disconnect(self) -> None:
        """Record the disconnection."""
        self._answer('disconnect')
        self.connected = False
        self.kept.clear()

    def isConnected(self) -> bool:  # noqa: N802 - ib_async's name
        """Answer `isConnected` from the canned answers."""
        return self.connected

    def managedAccounts(self) -> Any:  # noqa: N802 - ib_async's name
        """Answer `managedAccounts` from the canned answers."""
        return self._answer('managedAccounts')

    def reqAccountSummary(self) -> None:  # noqa: N802 - ib_async's name
        """Answer `reqAccountSummary` from the canned answers."""
        self._answer('reqAccountSummary')

    def cancelAccountSummary(self) -> None:  # noqa: N802 - ib_async's name
        """Answer `cancelAccountSummary` from the canned answers."""
        self._answer('cancelAccountSummary')

    def accountSummary(self, account: str) -> Any:  # noqa: N802 - ib_async's name
        """Answer `accountSummary` from the canned answers."""
        return self._answer('accountSummary', account)

    def reqPositions(self) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqPositions` from the canned answers."""
        return self._answer('reqPositions')

    def trades(self) -> list[Trade]:
        """Return every trade the connection holds."""
        return list(self.kept)

    def reqAllOpenOrders(self) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqAllOpenOrders`, keeping each trade as ib_async does on arrival."""
        trades = self._answer('reqAllOpenOrders')
        self.kept.extend(trade for trade in trades if trade not in self.kept)
        return trades

    def reqCompletedOrders(self, **named: Any) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqCompletedOrders` as ib_async 3.1 does.

        For an order it already holds a trade of, by permanent id, ib_async
        returns that trade with only its status brought up to date
        (`wrapper.py`, `completedOrder`). Any other order gets a new trade,
        which it keeps.
        """
        answer: list[Trade] = []
        for trade in self._answer('reqCompletedOrders', **named):
            held = next(
                (k for k in self.kept if k.order.permId == trade.order.permId), None
            )
            if held is None:
                self.kept.append(trade)
            else:
                held.orderStatus.status = trade.orderStatus.status
            answer.append(trade if held is None else held)
        return answer

    def reqExecutions(self, execution_filter: Any) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqExecutions` from the canned answers."""
        return self._answer('reqExecutions', execution_filter)

    def reqContractDetails(self, contract: Any) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqContractDetails` from the canned answers."""
        return self._answer('reqContractDetails', contract)

    def reqHistoricalData(self, contract: Any, **named: Any) -> Any:  # noqa: N802 - ib_async's name
        """Answer `reqHistoricalData` from the canned answers."""
        return self._answer('reqHistoricalData', contract, **named)


def connected(**answers: Any) -> tuple[IbBroker, FakeGateway]:
    """Return a broker connected to a made-up Gateway."""
    gateway = FakeGateway(**answers)
    broker = IbBroker(CONNECTION, gateway=cast('IB', gateway))
    broker.connect()
    return broker, gateway


READS: dict[str, Callable[[IbBroker], object]] = {
    'account_summary': lambda broker: broker.account_summary(),
    'positions': lambda broker: broker.positions(),
    'open_orders': lambda broker: broker.open_orders(),
    'completed_orders': lambda broker: broker.completed_orders(),
    'executions': lambda broker: broker.executions(),
    'daily_bars': lambda broker: broker.daily_bars(SPY, Series.TRADES, years=2),
    'trading_hours': lambda broker: broker.trading_hours(SPY),
}
REQUESTS = {
    'account_summary': 'reqAccountSummary',
    'positions': 'reqPositions',
    'open_orders': 'reqAllOpenOrders',
    'completed_orders': 'reqCompletedOrders',
    'executions': 'reqExecutions',
    'daily_bars': 'reqHistoricalData',
    'trading_hours': 'reqContractDetails',
}


# --- connecting ---


def test_connects_without_fetching_and_makes_failed_requests_raise():
    """Connects without fetching and makes failed requests raise."""
    broker, gateway = connected()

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
    assert gateway.RequestTimeout == 30
    assert broker.positions() == {SPY: 10}


@pytest.mark.parametrize('managed', [[], [OTHER], [ACCOUNT, OTHER], [OTHER, ACCOUNT]])
def test_refuses_a_gateway_that_does_not_manage_exactly_the_account(
    managed: list[str],
):
    """Refuses a gateway that does not manage exactly the account."""
    gateway = FakeGateway(managedAccounts=managed)
    broker = IbBroker(CONNECTION, gateway=cast('IB', gateway))

    with pytest.raises(BrokerError, match='not exactly the configured one') as raised:
        broker.connect()

    assert 'DU' not in str(raised.value)
    assert gateway.called('disconnect')
    with pytest.raises(BrokerError, match='not connected'):
        broker.positions()


@pytest.mark.parametrize('error', [ConnectionRefusedError(), TimeoutError()])
def test_a_gateway_that_is_not_there_is_a_broker_error(error: Exception):
    """A gateway that is not there is a broker error."""
    broker = IbBroker(CONNECTION, gateway=cast('IB', FakeGateway(connect=error)))

    with pytest.raises(BrokerError, match='cannot connect') as raised:
        broker.connect()

    assert raised.value.__suppress_context__


def test_connecting_twice_is_refused_and_disconnecting_twice_is_not():
    """Connecting twice is refused and disconnecting twice is not."""
    broker, gateway = connected()

    with pytest.raises(BrokerError, match='already connected'):
        broker.connect()
    broker.disconnect()
    broker.disconnect()

    assert len(gateway.called('disconnect')) == 1
    with pytest.raises(BrokerError, match='not connected'):
        broker.open_orders()


@pytest.mark.parametrize('read', sorted(READS))
def test_no_read_works_before_connecting(read: str):
    """No read works before connecting."""
    broker = IbBroker(CONNECTION, gateway=cast('IB', FakeGateway()))

    with pytest.raises(BrokerError, match='not connected'):
        READS[read](broker)


@pytest.mark.parametrize('read', sorted(READS))
def test_a_dropped_connection_stops_every_read(read: str):
    """A dropped connection stops every read."""
    broker, gateway = connected()
    gateway.connected = False

    with pytest.raises(BrokerError, match='not connected'):
        READS[read](broker)


# --- failures never read as an empty answer ---


@pytest.mark.parametrize('read', sorted(READS))
@pytest.mark.parametrize(
    ('error', 'says'),
    [
        (TimeoutError(), 'in time'),
        (RequestError(7, 321, f'no such account {ACCOUNT}'), r'error 321'),
        (ConnectionResetError(), 'ConnectionResetError'),
    ],
)
def test_a_failed_request_is_a_broker_error_without_ibs_text(
    read: str, error: Exception, says: str
):
    """A failed request is a broker error without IB's text."""
    broker, _ = connected(**{REQUESTS[read]: error})

    with pytest.raises(BrokerError, match=says) as raised:
        READS[read](broker)

    assert ACCOUNT not in str(raised.value)
    assert raised.value.__suppress_context__


def test_another_kind_of_error_is_not_swallowed():
    """Another kind of error is not swallowed."""
    broker, _ = connected(reqPositions=KeyError('a bug'))

    with pytest.raises(KeyError):
        broker.positions()


def test_a_filled_quantity_of_an_earlier_read_is_not_kept():
    """ib_async's own wrapper, offline: the second list has no status message for the order."""
    ib = IB()
    order = open_trade(totalQuantity=Decimal(10)).order
    with_status = iter([True, False])

    def answer() -> list[Trade]:
        ib.wrapper.openOrder(
            order.orderId, Contract(conId=SPY), order, OrderState(status='Submitted')
        )
        if next(with_status):
            ib.wrapper.orderStatus(
                order.orderId,
                'Submitted',
                Decimal(3),
                Decimal(7),
                Decimal(1),
                order.permId,
                0,
                Decimal(1),
                order.clientId,
                '',
            )
        return list(ib.wrapper.trades.values())

    class Replaying(FakeGateway):
        @override
        def reqAllOpenOrders(self) -> Any:
            return answer()

    gateway = Replaying()
    gateway.wrapper = ib.wrapper
    broker = IbBroker(CONNECTION, gateway=cast('IB', gateway))
    broker.connect()

    first, second = broker.open_orders(), broker.open_orders()

    assert [order.filled_quantity for order in first + second] == [3, None]


# --- account summary ---


@pytest.mark.parametrize('late', [False, True])
def test_a_figure_ib_leaves_out_is_not_taken_from_an_earlier_request(
    monkeypatch: pytest.MonkeyPatch, *, late: bool
):
    """ib_async's own client, offline: the second answer has no cash, and none is read.

    Not from the rows the first request left, and not from a row of the
    first request that arrives late, while the second is being answered.
    """
    answers = iter(
        [
            {'NetLiquidation': '1000', 'TotalCashValue': '500'},
            {'NetLiquidation': '800'},
        ]
    )

    def respond(request_id: int, group: str, tags: str) -> None:
        del group, tags
        for tag, amount in next(answers).items():
            ib.wrapper.accountSummary(request_id, ACCOUNT, tag, amount, 'USD')
        if late:
            ib.wrapper.accountSummary(1, ACCOUNT, 'TotalCashValue', '500', 'USD')
        ib.wrapper.accountSummaryEnd(request_id)

    ib = offline_client(monkeypatch, respond)
    broker = IbBroker(CONNECTION, gateway=ib)
    broker.connect()

    assert broker.account_summary().cash == Decimal(500)
    with pytest.raises(BrokerError, match='no single usable TotalCashValue'):
        broker.account_summary()


@pytest.mark.parametrize('kinds', [('LIVE', 'INDIVIDUAL'), ('INDIVIDUAL', 'LIVE')])
def test_two_account_types_in_one_answer_are_refused(
    monkeypatch: pytest.MonkeyPatch, kinds: tuple[str, str]
):
    """ib_async keeps the last row of a tag, so the read must see both as they arrive."""

    def respond(request_id: int, group: str, tags: str) -> None:
        del group, tags
        rows = [('AccountType', kind, '') for kind in kinds]
        rows += [('NetLiquidation', '100', 'USD'), ('TotalCashValue', '100', 'USD')]
        for tag, amount, currency in rows:
            ib.wrapper.accountSummary(request_id, ACCOUNT, tag, amount, currency)
        ib.wrapper.accountSummaryEnd(request_id)

    ib = offline_client(monkeypatch, respond)
    broker = IbBroker(CONNECTION, gateway=ib)
    broker.connect()

    with pytest.raises(BrokerError, match='more than one account type'):
        broker.account_summary()


def test_a_completed_order_read_again_has_the_quantities_of_the_second_answer():
    """ib_async's own wrapper, offline: it would keep the first answer's record."""
    wrapper = IB().wrapper
    filled = iter([Decimal(0), Decimal(3)])

    class Replaying(FakeGateway):
        @override
        def reqCompletedOrders(self, **named: Any) -> Any:
            del named
            order = completed_trade(filledQuantity=next(filled)).order
            wrapper.completedOrder(
                Contract(conId=SPY), order, OrderState(completedStatus='Filled')
            )
            return [wrapper.permId2Trade[order.permId]]

    gateway = Replaying()
    gateway.wrapper = wrapper
    broker = IbBroker(CONNECTION, gateway=cast('IB', gateway))
    broker.connect()

    first, second = broker.completed_orders(), broker.completed_orders()

    assert [order.filled_quantity for order in first + second] == [0, 3]


def test_an_open_order_message_during_the_completed_request_refuses_the_order():
    """ib_async's own wrapper, offline: the open-order message comes after the completed one."""
    wrapper = IB().wrapper

    class Replaying(FakeGateway):
        @override
        def reqCompletedOrders(self, **named: Any) -> Any:
            del named
            order = completed_trade().order
            wrapper.completedOrder(
                Contract(conId=SPY), order, OrderState(completedStatus='Filled')
            )
            resting = open_trade().order
            wrapper.openOrder(
                resting.orderId,
                Contract(conId=SPY),
                resting,
                OrderState(status='Submitted'),
            )
            return [wrapper.permId2Trade[order.permId]]

    gateway = Replaying()
    gateway.wrapper = wrapper
    broker = IbBroker(CONNECTION, gateway=cast('IB', gateway))
    broker.connect()

    with pytest.raises(BrokerError, match='seen as open'):
        broker.completed_orders()


@pytest.mark.parametrize('shares', [('0', '8'), ('8', '0'), ('0', '0')])
def test_two_position_rows_in_one_contract_are_refused_also_with_a_zero(
    shares: tuple[str, str],
):
    """Whichever comes first: a zero row and a row with shares contradict each other."""
    with pytest.raises(BrokerError, match='two positions in one contract'):
        positions_from([position(count) for count in shares], ACCOUNT)


@pytest.mark.parametrize(
    'changes',
    [
        {'action': []},
        {'orderRef': ['qt-paper-1-1']},
        {'orderRef': None},
        {'orderType': 5},
        {'tif': 5},
        {'status': ['Submitted']},
    ],
)
def test_an_open_order_with_a_field_that_is_not_text_stops_the_list(
    changes: dict[str, Any],
):
    """A broker error like any unreadable value, not a bare error of Python's."""
    with pytest.raises(BrokerError):
        order_from(open_trade(**changes), ACCOUNT, completed=False)


def test_a_completed_order_with_a_field_that_is_not_text_stops_the_list():
    """The same rule as for an open order: recovery stops on it."""
    with pytest.raises(BrokerError, match='not text'):
        completed_from([completed_trade(orderRef=['qt-paper-1-1'])], ACCOUNT)


def test_two_open_orders_under_one_order_id_cannot_be_told_apart_for_a_cancel():
    """A cancel names an order by its id, so the list is refused."""
    gateway = FakeGateway(
        reqAllOpenOrders=[open_trade(), open_trade(contract_id=SPY + 1)]
    )
    canceller = IbCanceller(CONNECTION, gateway=cast('IB', gateway))
    canceller.connect()

    with pytest.raises(BrokerError, match='under one order id'):
        canceller.listed_orders()


def test_two_account_types_for_one_account_are_refused():
    """A paper check that read the first of them could pass a live account."""
    rows = [*SUMMARY, value('AccountType', 'LIVE', 'BASE')]

    with pytest.raises(BrokerError, match='more than one account type'):
        summary_from(rows, ACCOUNT)


def offline_client(monkeypatch: pytest.MonkeyPatch, respond: Any) -> IB:
    """Return ib_async's own client with its sending replaced, connected to nothing."""
    ib = IB()

    def connect(*arguments: object, **named: object) -> IB:
        del arguments, named
        return ib

    def cancel(request_id: int) -> None:
        del request_id

    monkeypatch.setattr(ib, 'connect', connect)
    monkeypatch.setattr(ib, 'isConnected', lambda: True)
    monkeypatch.setattr(ib, 'managedAccounts', lambda: [ACCOUNT])
    monkeypatch.setattr(ib.client, 'getReqId', iter(range(1, 9)).__next__)
    monkeypatch.setattr(ib.client, 'reqAccountSummary', respond)
    monkeypatch.setattr(ib.client, 'cancelAccountSummary', cancel)
    return ib


@pytest.mark.parametrize('second', [{'NetLiquidation': '800'}, {}])
def test_figures_of_an_earlier_subscription_of_the_same_read_are_not_taken(
    monkeypatch: pytest.MonkeyPatch, second: dict[str, str]
):
    """ib_async subscribes again by itself after lost data; only the last answer counts.

    The first subscription answers in full, the second with the net value
    alone or with nothing: the cash of the first is not read.
    """
    answers = iter([{'NetLiquidation': '1000', 'TotalCashValue': '500'}, second])

    def respond(request_id: int, group: str, tags: str) -> None:
        del group, tags
        rows = next(answers)
        for tag, amount in rows.items():
            ib.wrapper.accountSummary(request_id, ACCOUNT, tag, amount, 'USD')
        ib.wrapper.accountSummaryEnd(request_id)
        if len(rows) > 1:
            ib.reqAccountSummary()

    ib = offline_client(monkeypatch, respond)
    broker = IbBroker(CONNECTION, gateway=ib)
    broker.connect()

    with pytest.raises(BrokerError, match='asked for again'):
        broker.account_summary()
    assert ib.wrapper.accountSummary.__name__ == 'accountSummary'


def test_a_summary_that_fails_puts_ib_asyncs_callback_back(
    monkeypatch: pytest.MonkeyPatch,
):
    """Also when the cancel fails too; the request's own failure is the one reported."""
    cancelled: list[int] = []

    def respond(request_id: int, group: str, tags: str) -> None:
        del request_id, group, tags

    def cancel(request_id: int) -> None:
        cancelled.append(request_id)
        raise BrokenPipeError

    ib = offline_client(monkeypatch, respond)
    monkeypatch.setattr(ib.client, 'cancelAccountSummary', cancel)
    connection = dataclasses.replace(CONNECTION, request_seconds=0.05)
    broker = IbBroker(connection, gateway=ib)
    broker.connect()

    with pytest.raises(BrokerError, match='did not answer'):
        broker.account_summary()
    assert cancelled == [1]
    assert ib.wrapper.accountSummary.__name__ == 'accountSummary'


def test_reads_the_account_figures_afresh_each_time():
    """Reads the account figures afresh each time."""
    broker, gateway = connected()

    first = broker.account_summary()
    broker.account_summary()

    assert first == AccountSummary(
        account_type='INDIVIDUAL',
        currency='USD',
        net_liquidation=Decimal('100500.25'),
        total_cash=Decimal('50250.75'),
        settled_cash=Decimal('50000.00'),
    )
    assert (first.net_value, first.cash) == (Decimal('100500.25'), Decimal('50250.75'))
    assert len(gateway.called('reqAccountSummary')) == 2
    assert len(gateway.called('cancelAccountSummary')) == 2
    assert gateway.called('accountSummary')[0] == ((ACCOUNT,), {})


def test_the_summary_ignores_rows_of_another_account():
    """The summary ignores rows of another account."""
    rows = [*SUMMARY, value('NetLiquidation', '1', account=OTHER)]

    assert summary_from(rows, ACCOUNT).net_liquidation == Decimal('100500.25')


def test_a_summary_without_settled_cash_is_read():
    """A summary without settled cash is read."""
    # The paper account of 2026-12-12 sent 21 tags, and SettledCash was not one.
    rows = [row for row in SUMMARY if row.tag != 'SettledCash']

    summary = summary_from(rows, ACCOUNT)

    assert summary.settled_cash is None
    assert (summary.net_value, summary.cash, summary.currency) == (
        Decimal('100500.25'),
        Decimal('50250.75'),
        'USD',
    )


@pytest.mark.parametrize(
    'extra',
    [
        [value('SettledCash', '1')],
        [value('SettledCash', '1', 'EUR')],
    ],
)
def test_settled_cash_that_is_there_twice_is_refused(extra: list[Any]):
    """Settled cash that is there twice is refused."""
    with pytest.raises(BrokerError, match='SettledCash'):
        summary_from([*SUMMARY, *extra], ACCOUNT)


@pytest.mark.parametrize('text', ['', 'NaN', 'Infinity', 'soon'])
def test_settled_cash_that_is_no_number_is_refused(text: str):
    """Settled cash that is no number is refused."""
    rows = [row for row in SUMMARY if row.tag != 'SettledCash']

    with pytest.raises(BrokerError, match='SettledCash'):
        summary_from([*rows, value('SettledCash', text)], ACCOUNT)


def test_settled_cash_in_another_currency_is_refused():
    """Settled cash in another currency is refused."""
    rows = [row for row in SUMMARY if row.tag != 'SettledCash']

    with pytest.raises(BrokerError, match='currency'):
        summary_from([*rows, value('SettledCash', '1', 'EUR')], ACCOUNT)


@pytest.mark.parametrize('tag', ['NetLiquidation', 'TotalCashValue'])
def test_the_net_value_and_the_cash_are_still_required(tag: str):
    """The net value and the cash are still required."""
    rows = [row for row in SUMMARY if row.tag != tag]

    with pytest.raises(BrokerError, match=tag):
        summary_from(rows, ACCOUNT)


def test_an_account_type_is_optional():
    """An account type is optional."""
    assert summary_from(SUMMARY[1:], ACCOUNT).account_type is None


@pytest.mark.parametrize(
    'rows',
    [
        [],
        SUMMARY[:2] + SUMMARY[3:],
        [*SUMMARY, value('TotalCashValue', '1')],
        [*SUMMARY[:1], value('NetLiquidation', ''), *SUMMARY[2:]],
        [*SUMMARY[:1], value('NetLiquidation', 'NaN'), *SUMMARY[2:]],
        [*SUMMARY[:1], value('NetLiquidation', '1.7976931348623157E308'), *SUMMARY[2:]],
        [*SUMMARY[:1], value('NetLiquidation', '100', 'EUR'), *SUMMARY[2:]],
        [
            value('NetLiquidation', '1', ''),
            value('TotalCashValue', '1', ''),
            value('SettledCash', '1', ''),
        ],
    ],
)
def test_refuses_a_summary_without_one_usable_value_per_figure(rows: list[Any]):
    """Refuses a summary without one usable value per figure."""
    with pytest.raises(BrokerError):
        summary_from(rows, ACCOUNT)


def test_a_summary_of_another_account_only_is_refused():
    """A summary of another account only is refused."""
    rows = [value(row.tag, row.value, row.currency, OTHER) for row in SUMMARY]

    with pytest.raises(BrokerError, match='NetLiquidation'):
        summary_from(rows, ACCOUNT)


# --- positions ---


def test_positions_leave_out_closed_ones_and_keep_short_ones():
    """Positions leave out closed ones and keep short ones."""
    rows = [position('0', 3), position('-5', 2), position('10', SPY), position('7', 1)]

    assert positions_from(rows, ACCOUNT) == {1: 7, 2: -5, SPY: 10}
    assert list(positions_from(rows, ACCOUNT)) == [1, 2, SPY]


def test_no_position_is_an_empty_answer():
    """No position is an empty answer."""
    assert positions_from([], ACCOUNT) == {}


@pytest.mark.parametrize(
    'rows',
    [
        [position('10', account=OTHER)],
        [position('10', account='')],
        [position('1.5')],
        [position(None)],
        [position('NaN')],
        [position('Infinity')],
        [position('1E+13')],
        [position('10', contract_id=0)],
        [position('10'), position('3')],
        [position('10'), position('0')],
    ],
)
def test_refuses_positions_it_cannot_place(rows: list[Any]):
    """Refuses positions it cannot place."""
    with pytest.raises(BrokerError, match='position'):
        positions_from(rows, ACCOUNT)


def test_a_position_error_shows_no_share_count_or_account():
    """A position error shows no share count or account."""
    with pytest.raises(BrokerError) as raised:
        positions_from([position('123456.5', account=ACCOUNT)], ACCOUNT)

    assert '123456' not in str(raised.value)
    assert ACCOUNT not in str(raised.value)


# --- orders ---


def test_reads_an_open_order():
    """Reads an open order."""
    assert order_from(open_trade(), ACCOUNT, completed=False) == BrokerOrder(
        order_ref='qt-paper-20261211-1-1',
        perm_id=900001,
        order_id=12,
        client_id=17,
        contract_id=SPY,
        side=Side.BUY,
        quantity=3,
        order_type='MKT',
        time_in_force='OPG',
        status='PreSubmitted',
        filled_quantity=0,
    )


def test_an_inactive_order_is_listed_like_any_other():
    """An inactive order is listed like any other."""
    broker, _ = connected(
        reqAllOpenOrders=[open_trade(status='Inactive', action='SELL', filled=None)]
    )

    (order,) = broker.open_orders()

    assert (order.status, order.side, order.filled_quantity) == (
        'Inactive',
        Side.SELL,
        None,
    )


def test_an_order_without_a_perm_id_or_reference_is_read():
    """An order without a perm id or reference is read."""
    order = order_from(
        open_trade(permId=0, orderRef='', status='PendingSubmit'),
        ACCOUNT,
        completed=False,
    )

    assert (order.perm_id, order.order_ref) == (900001, '')


def test_reads_a_completed_order_whose_quantity_ib_reports_as_zero():
    """Reads a completed order whose quantity IB reports as zero."""
    broker, gateway = connected()

    (order,) = broker.completed_orders()

    assert gateway.called('reqCompletedOrders') == [((), {'apiOnly': False})]
    assert (order.status, order.quantity, order.filled_quantity) == ('Filled', 0, 3)
    assert (order.perm_id, order.order_id) == (900001, 0)


def test_a_completed_order_may_say_nothing_about_quantities():
    """A completed order may say nothing about quantities."""
    order = order_from(
        completed_trade(totalQuantity=None, filledQuantity=None, status='Cancelled'),
        ACCOUNT,
        completed=True,
    )

    assert (order.quantity, order.filled_quantity) == (0, None)


@pytest.mark.parametrize(
    'changes',
    [
        {'account': OTHER},
        {'account': ''},
        {'action': 'SSHORT'},
        {'action': ''},
        {'status': ''},
        {'totalQuantity': None},
        {'totalQuantity': Decimal(0)},
        {'totalQuantity': Decimal('0.5')},
        {'totalQuantity': Decimal('NaN')},
        {'filled': Decimal('0.5')},
        {'filled': Decimal(-1)},
        {'contract_id': 0},
        {'permId': -1},
        {'clientId': -1},
    ],
)
def test_refuses_an_open_order_it_cannot_place(changes: dict[str, Any]):
    """Refuses an open order it cannot place."""
    with pytest.raises(BrokerError, match='open order'):
        order_from(open_trade(**changes), ACCOUNT, completed=False)


@pytest.mark.parametrize(
    'changes',
    [
        {'account': OTHER},
        {'action': 'SSHORT'},
        {'status': ''},
        {'totalQuantity': Decimal('0.5')},
        {'filledQuantity': Decimal('2.5')},
    ],
)
def test_refuses_a_completed_order_it_cannot_place(changes: dict[str, Any]):
    """Refuses a completed order it cannot place."""
    with pytest.raises(BrokerError, match='completed order'):
        order_from(completed_trade(**changes), ACCOUNT, completed=True)


def test_one_bad_order_stops_the_whole_list():
    """One bad order stops the whole list."""
    broker, _ = connected(reqAllOpenOrders=[open_trade(), open_trade(account=OTHER)])

    with pytest.raises(BrokerError):
        broker.open_orders()


def test_no_open_order_is_an_empty_answer():
    """No open order is an empty answer."""
    broker, _ = connected(reqAllOpenOrders=[], reqCompletedOrders=[], reqExecutions=[])

    assert broker.open_orders() == []
    assert broker.completed_orders() == []
    assert broker.executions() == []


def test_an_order_read_as_open_cannot_be_read_as_completed_on_the_same_connection():
    """An order read as open cannot be read as completed on the same connection."""
    resting = open_trade()
    broker, gateway = connected(reqAllOpenOrders=[resting])
    broker.open_orders()

    with pytest.raises(BrokerError, match='new connection'):
        broker.completed_orders()

    # What ib_async handed over: the open order's own record, with a new status only.
    assert gateway.kept == [resting]
    assert (resting.orderStatus.status, resting.order.totalQuantity) == ('Filled', 3)
    assert resting.order.filledQuantity is None
    broker.disconnect()
    broker.connect()
    assert [order.filled_quantity for order in broker.completed_orders()] == [3]


def test_an_open_order_list_that_failed_still_marks_its_orders_as_known():
    """An open order list that failed still marks its orders as known."""
    # One row cannot be read, so open_orders raises; ib_async kept both trades.
    broker, _ = connected(reqAllOpenOrders=[open_trade(), open_trade(account=OTHER)])
    with pytest.raises(BrokerError, match='open order'):
        broker.open_orders()

    with pytest.raises(BrokerError, match='new connection'):
        broker.completed_orders()


def test_an_open_order_request_that_timed_out_still_marks_its_orders_as_known():
    """An open order request that timed out still marks its orders as known."""
    # The rows arrived and ib_async kept them; the end of the list never came.
    broker, _ = connected(trades=[open_trade()], reqAllOpenOrders=TimeoutError())
    with pytest.raises(BrokerError, match='in time'):
        broker.open_orders()

    with pytest.raises(BrokerError, match='new connection'):
        broker.completed_orders()


def test_an_order_ib_announced_unasked_cannot_be_read_as_completed():
    """An order IB announced unasked cannot be read as completed."""
    # No open-order request was made: the trade came in through an order event.
    broker, _ = connected(trades=[open_trade()])

    with pytest.raises(BrokerError, match='new connection'):
        broker.completed_orders()


def wrapper_trade(*, open_first: bool) -> Trade:
    """Drive ib_async's own wrapper, offline, and return the trade it keeps for an order.

    IB reports the order as completed with a quantity of 0 and 3 filled,
    after an open-order message for 5 shares or without one.
    """
    wrapper = IB().wrapper
    contract = Contract(conId=SPY)
    if open_first:
        resting = open_trade(totalQuantity=Decimal(5)).order
        wrapper.openOrder(12, contract, resting, OrderState(status='PreSubmitted'))
    wrapper.completedOrder(
        contract,
        completed_trade().order,
        OrderState(completedStatus='Filled Size: 3'),
    )
    return wrapper.permId2Trade[900001]


def test_ib_asyncs_own_record_of_a_completed_order_is_read():
    """ib_async's own record of a completed order is read."""
    trade = wrapper_trade(open_first=False)

    (order,) = completed_from([trade], ACCOUNT)

    assert trade.serverOrder is None
    assert (order.status, order.quantity, order.filled_quantity) == ('Filled', 0, 3)


def test_ib_asyncs_record_is_refused_when_an_open_order_message_came_first():
    """ib_async's record is refused when an open order message came first."""
    # This also happens inside one request: the open-order message can arrive
    # while the completed orders are being collected.
    trade = wrapper_trade(open_first=True)

    assert (trade.order.totalQuantity, trade.order.filledQuantity) == (5, None)
    assert trade.orderStatus.status == 'Filled'
    with pytest.raises(BrokerError, match='new connection'):
        completed_from([trade], ACCOUNT)


def test_an_open_order_message_during_the_request_is_caught():
    """An open order message during the request is caught."""
    # Nothing was known before the request; the answer holds a reused record.
    stale = open_trade(status='Filled')
    broker, gateway = connected(reqCompletedOrders=[stale])
    assert gateway.kept == []

    with pytest.raises(BrokerError, match='new connection'):
        broker.completed_orders()


def test_one_stale_record_stops_the_whole_list():
    """One stale record stops the whole list."""
    trades = [completed_trade(permId=900002), wrapper_trade(open_first=True)]

    with pytest.raises(BrokerError, match='new connection'):
        completed_from(trades, ACCOUNT)


def test_a_completed_order_without_a_permanent_id_is_refused():
    """A completed order without a permanent id is refused."""
    broker, _ = connected(
        reqAllOpenOrders=[], reqCompletedOrders=[completed_trade(permId=0)]
    )

    with pytest.raises(BrokerError, match='without a permanent id'):
        broker.completed_orders()


def test_completed_orders_can_be_read_again_and_after_other_open_ones():
    """Completed orders can be read again and after other open ones."""
    broker, gateway = connected(reqCompletedOrders=[completed_trade(permId=900002)])
    broker.open_orders()

    assert [order.perm_id for order in broker.completed_orders()] == [900002]
    assert [order.perm_id for order in broker.completed_orders()] == [900002]
    assert [order.filled_quantity for order in broker.completed_orders()] == [3]
    assert len(gateway.kept) == 2


def test_a_completed_read_that_failed_can_be_tried_again():
    """A completed read that failed can be tried again."""
    # The record came from the completed orders, so no open order left it behind.
    broker, gateway = connected(reqCompletedOrders=TimeoutError())
    with pytest.raises(BrokerError, match='in time'):
        broker.completed_orders()
    gateway.answers['reqCompletedOrders'] = [completed_trade(permId=900002)]

    assert [order.filled_quantity for order in broker.completed_orders()] == [3]
    assert [order.filled_quantity for order in broker.completed_orders()] == [3]


def test_client_id_zero_is_refused_before_connecting():
    """Client id zero is refused before connecting."""
    gateway = FakeGateway()
    broker = IbBroker(
        Connection('127.0.0.1', 4002, 0, ACCOUNT, 10, 30), gateway=cast('IB', gateway)
    )

    with pytest.raises(BrokerError, match='client id'):
        broker.connect()

    assert gateway.calls == []


def test_the_fake_gateway_refuses_a_call_the_real_client_would_refuse():
    """The fake gateway refuses a call the real client would refuse."""
    gateway = FakeGateway()

    with pytest.raises(TypeError):
        gateway._answer('reqCompletedOrders', api_only=False)
    with pytest.raises(TypeError):
        gateway._answer('reqHistoricalData', Contract(conId=SPY))


# --- executions ---


def test_reads_an_execution_and_asks_for_the_account_only():
    """Reads an execution and asks for the account only."""
    broker, gateway = connected()

    (execution,) = broker.executions()

    ((arguments, _),) = gateway.called('reqExecutions')
    assert arguments[0].acctCode == ACCOUNT
    assert execution == BrokerExecution(
        execution_id='0000e0d5.6596b4c1.01.01',
        order_ref='qt-paper-20261211-1-1',
        perm_id=900001,
        order_id=12,
        client_id=17,
        contract_id=SPY,
        side=Side.BUY,
        quantity=3,
        cumulative_quantity=3,
        price=Decimal('512.34'),
        at=AT,
    )


def test_every_revision_of_an_execution_is_returned():
    """Every revision of an execution is returned."""
    broker, _ = connected(
        reqExecutions=[fill(), fill(execId='0000e0d5.6596b4c1.01.02', side='SLD')]
    )

    assert [(e.execution_id, e.side) for e in broker.executions()] == [
        ('0000e0d5.6596b4c1.01.01', Side.BUY),
        ('0000e0d5.6596b4c1.01.02', Side.SELL),
    ]


@pytest.mark.parametrize(
    'changes',
    [
        {'acctNumber': OTHER},
        {'acctNumber': ''},
        {'execId': ''},
        {'side': 'BUY'},
        {'side': ''},
        {'shares': None},
        {'shares': Decimal(0)},
        {'shares': Decimal('1.5')},
        {'cumQty': None},
        {'cumQty': Decimal('2.5')},
        {'price': None},
        {'price': Decimal(0)},
        {'price': Decimal('NaN')},
        {'price': Decimal(-1)},
        {'time': datetime(2026, 12, 14, 14, 30)},  # noqa: DTZ001 - the refused case
        {'contract_id': 0},
    ],
)
def test_refuses_an_execution_it_cannot_place(changes: dict[str, Any]):
    """Refuses an execution it cannot place."""
    with pytest.raises(BrokerError, match='execution'):
        execution_from(fill(**changes), ACCOUNT)


# --- daily bars ---


def test_downloads_a_series_up_to_now_for_the_contract_ib_names():
    """Downloads a series up to now for the contract IB names."""
    broker, gateway = connected()

    bars = broker.daily_bars(SPY, Series.ADJUSTED_LAST, years=30)

    ((asked,), _) = gateway.called('reqContractDetails')[0]
    assert (asked.conId, asked.symbol) == (SPY, '')
    ((contract,), named) = gateway.called('reqHistoricalData')[0]
    assert (contract.conId, contract.exchange) == (SPY, 'SMART')
    assert named == {
        'endDateTime': '',
        'durationStr': '30 Y',
        'barSizeSetting': '1 day',
        'whatToShow': 'ADJUSTED_LAST',
        'useRTH': True,
        'formatDate': 1,
        'timeout': 30,
    }
    assert bars == [
        Bar(
            date(2026, 12, 11),
            Decimal('510.00'),
            Decimal('513.5'),
            Decimal('509.123456'),
            Decimal('512.34'),
        )
    ]


def test_the_trades_series_is_asked_for_by_its_own_name():
    """The trades series is asked for by its own name."""
    broker, gateway = connected()

    broker.daily_bars(SPY, Series.TRADES, years=1)

    assert gateway.called('reqHistoricalData')[0][1]['whatToShow'] == 'TRADES'
    assert gateway.called('reqHistoricalData')[0][1]['durationStr'] == '1 Y'


def test_bars_keep_ibs_order_and_decimals():
    """Bars keep IB's order and decimals."""
    rows = [bar_row(date(2026, 12, 11)), bar_row(date(2026, 12, 10))]

    bars = bars_from(rows)

    assert [bar.day for bar in bars] == [date(2026, 12, 11), date(2026, 12, 10)]
    assert str(bars[0].open) == '510.00'


@pytest.mark.parametrize(
    'rows',
    [
        [],
        [bar_row(datetime(2026, 12, 11, 9, 30, tzinfo=UTC))],
        [bar_row('20261211')],
        [bar_row(close=None)],
        [bar_row(open=None)],
        [bar_row(high=512.5)],
        [bar_row(), bar_row(low=None)],
    ],
)
def test_refuses_an_empty_history_and_a_bar_with_a_gap(rows: list[Any]):
    """Refuses an empty history and a bar with a gap."""
    with pytest.raises(BrokerError, match='bar'):
        bars_from(rows)


def test_a_history_request_that_timed_out_inside_ib_async_is_not_an_empty_series():
    """A history request that timed out inside IB async is not an empty series."""
    broker, _ = connected(reqHistoricalData=[])

    with pytest.raises(BrokerError, match='no bars'):
        broker.daily_bars(SPY, Series.TRADES, years=2)


@pytest.mark.parametrize('years', [0, -1, 101, 500, 1.5, True, '2'])
def test_refuses_a_number_of_years_that_is_not_one(years: Any):
    """Refuses a number of years that is not one."""
    broker, gateway = connected()

    with pytest.raises(ValueError, match='years'):
        broker.daily_bars(SPY, Series.TRADES, years=years)

    assert gateway.called('reqContractDetails') == []


@pytest.mark.parametrize(
    'details',
    [
        [],
        [ContractDetails(contract=Contract(conId=SPY))] * 2,
        [ContractDetails(contract=None)],
        [ContractDetails(contract=Contract(conId=SPY + 1))],
    ],
)
def test_refuses_a_contract_id_that_is_not_one_contract(details: list[Any]):
    """Refuses a contract id that is not one contract."""
    broker, gateway = connected(reqContractDetails=details)

    with pytest.raises(BrokerError, match=f'contract {SPY}'):
        broker.daily_bars(SPY, Series.TRADES, years=2)
    with pytest.raises(BrokerError, match=f'contract {SPY}'):
        broker.trading_hours(SPY)

    assert gateway.called('reqHistoricalData') == []


# --- trading hours ---


def test_reads_the_hours_from_the_contract_details():
    """Reads the hours from the contract details."""
    broker, _ = connected()

    hours = broker.trading_hours(SPY)

    assert hours.time_zone == 'US/Eastern'
    assert hours.liquid.closed_days == {date(2026, 12, 15)}
    assert len(hours.liquid.spans) == 1


@pytest.mark.parametrize(
    'changes',
    [
        {'timeZoneId': ''},
        {'liquidHours': ''},
        {'tradingHours': '20261214:0930-1600'},
    ],
)
def test_hours_it_cannot_read_are_a_broker_error(changes: dict[str, Any]):
    """Hours it cannot read are a broker error."""
    facts: dict[str, Any] = {
        'contract': Contract(conId=SPY),
        'timeZoneId': 'US/Eastern',
        'tradingHours': LIQUID,
        'liquidHours': LIQUID,
    }
    broker, _ = connected(reqContractDetails=[ContractDetails(**(facts | changes))])

    with pytest.raises(BrokerError, match='trading hours'):
        broker.trading_hours(SPY)


def test_the_port_is_looked_at_without_a_connection_to_the_api():
    """A server that never speaks counts as open; the port after it is closed."""
    with socket.create_server(('127.0.0.1', 0)) as server:
        port = server.getsockname()[1]
        broker = IbBroker(Connection('127.0.0.1', port, 17, ACCOUNT, 1, 1))
        assert broker.closed_port() == ''
        accepted, _ = server.accept()
        with accepted:
            accepted.settimeout(1)
            assert accepted.recv(1) == b'', 'nothing is sent, and it is closed'

    assert broker.closed_port() == 'refused the connection'


class Addresses:
    """Hosts and sockets that behave as a test says, one address after another."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *does: object) -> None:
        """Take what each address does: an error, seconds of silence, both, or nothing."""
        self.now, self._left, self._does = 0.0, 0.0, list(does)
        monkeypatch.setattr(socket, 'getaddrinfo', self._found)
        monkeypatch.setattr(socket, 'socket', self._made)
        monkeypatch.setattr(time, 'monotonic', lambda: self.now)

    def _made(self, *_kind: object) -> Addresses:
        return self

    def _found(self, *_asked: object, **_kind: object) -> list[tuple[object, ...]]:
        return [(0, 0, 0, '', (str(index), 1)) for index in range(len(self._does))]

    def close(self) -> None:
        """Close."""

    def settimeout(self, seconds: float) -> None:
        """Remember the budget."""
        self._left = seconds

    def connect(self, address: tuple[str, int]) -> None:
        """Do what this address does."""
        does = self._does[int(address[0])]
        parts = cast('tuple[object, ...]', does if isinstance(does, tuple) else (does,))
        for part in parts:
            if isinstance(part, float):
                self.now += min(part, self._left)
                if part > self._left:
                    raise TimeoutError
            elif isinstance(part, BaseException):
                raise part


@pytest.mark.parametrize(
    ('does', 'said'),
    [
        ((ConnectionRefusedError(),), 'refused the connection'),
        (
            (ConnectionRefusedError(), ConnectionRefusedError()),
            'refused the connection',
        ),
        ((ConnectionRefusedError(), None), ''),
        ((99.0,), 'did not answer within 10 s'),
        ((99.0, None), 'did not answer within 10 s'),
        ((6.0, None), ''),
        (((6.0, ConnectionRefusedError()), 6.0), 'did not answer within 10 s'),
        ((OSError(65, 'No route to host'),), ''),
        ((ConnectionRefusedError(), OSError(65, 'No route to host')), ''),
    ],
)
def test_only_a_refusal_and_silence_are_a_closed_port(
    monkeypatch: pytest.MonkeyPatch, does: tuple[object, ...], said: str
):
    """The addresses share one budget, as they do for ib_async's connection."""
    Addresses(monkeypatch, *does)

    assert IbBroker(CONNECTION).closed_port() == said


def attempt(port: int) -> BrokerError:
    """Connect with ib_async itself and return how that failed."""
    with pytest.raises(BrokerError) as raised:
        IbBroker(Connection('127.0.0.1', port, 17, ACCOUNT, 1, 1)).connect()
    return raised.value


def test_a_refused_connection_is_told_from_a_silent_api():
    """Real sockets: nothing listens; a server says nothing; a server hangs up."""
    with socket.create_server(('127.0.0.1', 0)) as server:
        port = server.getsockname()[1]
        silent = attempt(port)
        assert 'TimeoutError' in str(silent)
        assert not isinstance(silent, PortClosedError)

        def hang_up() -> None:
            for _ in range(2):
                server.accept()[0].close()

        ends = threading.Thread(target=hang_up)
        ends.start()
        dropped = attempt(port)
        ends.join()
        assert not isinstance(dropped, PortClosedError)

    refused = attempt(port)
    assert isinstance(refused, PortClosedError)
    assert refused.reason == 'refused the connection'


@pytest.mark.parametrize(
    ('error', 'reason'),
    [
        (None, 'did not answer within 1 s'),
        (ConnectionRefusedError(), 'refused the connection'),
        (ConnectionResetError(), None),
        (OSError('Multiple exceptions: refused, refused'), None),
    ],
)
def test_the_stage_of_a_failed_connection_is_the_librarys(
    monkeypatch: pytest.MonkeyPatch, error: OSError | None, reason: str | None
):
    """What fails before TCP is up is the port's only when it says so clearly."""

    async def connect(*_arguments: object) -> None:
        if error is not None:
            raise error
        await asyncio.sleep(9)

    monkeypatch.setattr(ib_connection.Connection, 'connectAsync', connect)

    failed = attempt(1)

    assert isinstance(failed, PortClosedError) is (reason is not None)
    if isinstance(failed, PortClosedError):
        assert failed.reason == reason
