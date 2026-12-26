"""Exercise the actual ib_async client with a disconnected transport."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import Mock

import pytest
from ib_async import (
    IB,
    BarData,
    CommissionReport,
    Contract,
    ContractDetails,
    Execution,
    ExecutionFilter,
    NewsProvider,
    Order,
    OrderState,
    RequestError,
    StartupFetchNONE,
)

from quant_trading.broker.ib import Connection
from quant_trading.broker.port import BrokerError
from quant_trading.instruction_broker.ib import paper_broker
from quant_trading.instruction_broker.port import (
    Availability,
    Problem,
    ReadError,
    Request,
    Stock,
    Timing,
)
from quant_trading.orders.planning import Side
from quant_trading.run.schedule import exchange_sessions

ACCOUNT = 'DU' + '0' * 6
CLIENT = 17
CONNECTION = Connection('within-test', 4002, CLIENT, ACCOUNT, 1, 1)
LISTING = ('XQZX', 'NYSE', 'USD')
STOCK = Stock(*LISTING, 901)
CONTRACT = Contract(
    secType='STK',
    conId=901,
    symbol='XQZX',
    primaryExchange='NYSE',
    currency='USD',
    exchange='SMART',
)
REQUEST = Request(STOCK, Side.BUY, 7, Timing.OPEN, 'test-ref')
D = Decimal


class Gateway:
    """Send callback sequences into ib_async with its socket entry points replaced."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        ib = self.ib = IB()
        ib.wrapper.clientId = CLIENT
        ib.wrapper.accounts = [ACCOUNT]
        self.types = ['INDIVIDUAL']
        self.connect = Mock(return_value=ib)
        self.disconnect = Mock()
        self.wait = Mock(return_value=False)
        self.place = Mock()
        self.cancel = Mock()
        self.summary = Mock(side_effect=self._summary)
        self.details = Mock(
            return_value=[ContractDetails(contract=CONTRACT, stockType='COMMON')]
        )
        patch.setattr(ib, 'connect', self.connect)
        patch.setattr(ib, 'disconnect', self.disconnect)
        patch.setattr(ib, 'waitOnUpdate', self.wait)
        patch.setattr(ib, 'reqContractDetails', self.details)
        patch.setattr(ib.client, 'isReady', lambda: True)
        patch.setattr(ib.client, 'getReqId', iter(range(10, 100)).__next__)
        patch.setattr(ib.client, 'reqAccountSummary', self.summary)
        patch.setattr(ib.client, 'cancelAccountSummary', Mock())
        patch.setattr(ib.client, 'placeOrder', self.place)
        patch.setattr(ib.client, 'cancelOrder', self.cancel)
        patch.setattr(ib.client, 'reqAllOpenOrders', self._list)
        self.rows: list[Order] = []
        self.hold: str | None = 'locate'

    def _summary(self, request_id: int, _group: str, _tags: str) -> None:
        wrapper = self.ib.wrapper
        for tag in ('NetLiquidation', 'TotalCashValue'):
            wrapper.accountSummary(request_id, ACCOUNT, tag, '0', 'USD')
        for kind in self.types:
            wrapper.accountSummary(request_id, ACCOUNT, 'AccountType', kind, '')
        wrapper.accountSummaryEnd(request_id)

    def _list(self) -> None:
        for order in self.rows:
            self.ib.wrapper.openOrder(
                order.orderId, CONTRACT, order, OrderState(status='PreSubmitted')
            )
            if self.hold is not None:
                self.status(order, 'Submitted', self.hold)
        self.ib.wrapper.openOrderEnd()

    def status(self, order: Order, status: str, hold: str = '') -> None:
        """Send a status under the id actually assigned to this order."""
        self.ib.wrapper.orderStatus(
            order.orderId,
            status,
            D(1),
            D(6),
            None,
            order.permId,
            0,
            None,
            order.clientId,
            hold,
        )

    @property
    def last(self) -> Order:
        """Return the latest order given to the transport."""
        return self.place.call_args.args[2]


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Gateway:
    """Provide a fresh offline client per test."""
    return Gateway(monkeypatch)


@pytest.mark.parametrize(
    'change',
    [
        {'port': 4001},
        {'port': 7497},
        {'port': 5000},
        {'client_id': 0},
        {'account': 'U' + '0' * 6},
        {'account': 'DU'},
        {'account': 'DUAB0'},
    ],
)
def test_configuration_stops_before_connect(gateway: Gateway, change: dict[str, Any]):
    """Even other paper ports are refused."""
    with (
        pytest.raises(BrokerError),
        paper_broker(replace(CONNECTION, **change), gateway=gateway.ib),
    ):
        pytest.fail('must refuse')
    gateway.connect.assert_not_called()


@pytest.mark.parametrize('accounts', [[], [ACCOUNT + '1'], [ACCOUNT, ACCOUNT + '1']])
def test_only_configured_account(gateway: Gateway, accounts: list[str]):
    """A mismatched handshake must precede even the account read."""
    gateway.ib.wrapper.accounts = accounts
    with (
        pytest.raises(BrokerError, match='configured'),
        paper_broker(CONNECTION, gateway=gateway.ib),
    ):
        pytest.fail('must refuse')
    gateway.connect.assert_called_once()
    gateway.summary.assert_not_called()
    gateway.disconnect.assert_called_once()


@pytest.mark.parametrize('types', [[], [' '], ['Live margin'], ['LIVE', 'INDIVIDUAL']])
def test_account_type_required(gateway: Gateway, types: list[str]):
    """Fail closed on missing, live or conflicting account types."""
    gateway.types = types
    with (
        pytest.raises(BrokerError, match='account type'),
        paper_broker(CONNECTION, gateway=gateway.ib),
    ):
        pytest.fail('must refuse')
    gateway.summary.assert_called_once()
    gateway.disconnect.assert_called_once()
    gateway.place.assert_not_called()


def test_changed_account_ends_session(gateway: Gateway):
    """Do not trade on the strength of an earlier successful check."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        gateway.types = ['Live']
        with pytest.raises(BrokerError, match='live'):
            broker.place(REQUEST)
        with pytest.raises(BrokerError, match='not connected'):
            broker.place(REQUEST)
    gateway.place.assert_not_called()
    assert gateway.summary.call_count == 2
    gateway.disconnect.assert_called_once()


@pytest.mark.parametrize('count', [0, 2])
def test_contract_cardinality(gateway: Gateway, count: int):
    """Report both missing and ambiguous contract results."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        gateway.details.return_value *= count
        with pytest.raises(BrokerError, match=f'returned {count}'):
            broker.resolve(*LISTING)
        with pytest.raises(BrokerError, match='qualify'):
            broker.place(REQUEST)
    gateway.place.assert_not_called()


@pytest.mark.parametrize(
    ('kind', 'fields'),
    [
        ('ETF', {}),
        ('', {}),
        ('PREFERRED', {}),
        ('COMMON', {'secType': 'OPT'}),
        ('COMMON', {'symbol': 'QQXZ'}),
        ('COMMON', {'currency': 'CAD'}),
        ('COMMON', {'primaryExchange': 'NASDAQ'}),
        ('COMMON', {'conId': 0}),
    ],
)
def test_contract_must_match(gateway: Gateway, kind: str, fields: dict[str, Any]):
    """A single STK response alone cannot establish common stock identity."""
    gateway.details.return_value = [
        ContractDetails(contract=replace(CONTRACT, **fields), stockType=kind)
    ]
    with (
        paper_broker(CONNECTION, gateway=gateway.ib) as broker,
        pytest.raises(BrokerError, match='common stock'),
    ):
        broker.resolve(*LISTING)


@pytest.mark.parametrize(
    ('timing', 'kind', 'tif'),
    [
        (Timing.OPEN, 'MKT', 'OPG'),
        (Timing.CLOSE, 'MOC', 'DAY'),
        (Timing.DAY, 'MKT', 'DAY'),
    ],
)
@pytest.mark.parametrize('side', [Side.BUY, Side.SELL])
def test_wire_order(gateway: Gateway, timing: Timing, kind: str, tif: str, side: Side):
    """Check both sides for both auctions and an ordinary day order."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        gateway.status(gateway.last, 'Submitted')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert broker.resolve(*LISTING) == STOCK
        query = gateway.details.call_args.args[0]
        assert (query.symbol, query.primaryExchange, query.currency) == LISTING
        reply = broker.place(replace(REQUEST, side=side, timing=timing))
    gateway.connect.assert_called_once_with(
        CONNECTION.host,
        4002,
        clientId=CLIENT,
        timeout=1,
        readonly=True,
        account=ACCOUNT,
        fetchFields=StartupFetchNONE,
    )
    gateway.place.assert_called_once()
    order_id, contract, order = gateway.place.call_args.args
    assert (contract.conId, contract.exchange) == (STOCK.contract_id, 'SMART')
    assert (order.orderType, order.tif, order.action) == (kind, tif, side.value.upper())
    assert order.account == ACCOUNT
    assert order.orderRef == REQUEST.order_ref == reply.order_ref
    assert order.totalQuantity == D(7)
    assert order_id == reply.order_id
    assert [event.status for event in reply.events] == ['Submitted']
    gateway.disconnect.assert_called_once()


def test_error_hold_and_late_status(gateway: Gateway):
    """ib_async rewrites 404 as ValidationError. Preserve the original callbacks."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        order = gateway.last
        gateway.ib.wrapper.error(order.orderId, 404, 'searching', '')
        gateway.status(order, 'PreSubmitted', 'locate')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        reply = broker.place(replace(REQUEST, side=Side.SELL))
        warning, held = reply.events
        assert warning.error == Problem(404, 'searching')
        assert (held.status, held.why_held, held.filled) == (
            'PreSubmitted',
            'locate',
            1,
        )
        gateway.status(gateway.last, 'Submitted')
        assert broker.events()[-1].why_held == ''
        assert broker.events()[-1].status == 'Submitted'


def test_rejection_does_not_stop_another_order(gateway: Gateway):
    """Keep server reasons and exclude a different order's late reply."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        order = gateway.last
        if gateway.place.call_count == 1:
            gateway.ib.wrapper.openOrder(
                order.orderId,
                CONTRACT,
                order,
                OrderState(
                    status='Inactive', warningText='warning', rejectReason='reason'
                ),
            )
            gateway.ib.wrapper.error(order.orderId, 201, 'refused', '{"detail":"x"}')
        else:
            gateway.status(gateway.place.call_args_list[0].args[2], 'Cancelled')
            gateway.status(order, 'Submitted')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        rejected = broker.place(REQUEST)
        accepted = broker.place(replace(REQUEST, order_ref='another'))
    state, error = rejected.events
    assert (state.status, state.warning, state.reject_reason) == (
        'Inactive',
        'warning',
        'reason',
    )
    assert error.error == Problem(201, 'refused', '{"detail":"x"}')
    assert [event.status for event in accepted.events] == ['Submitted']
    assert accepted.order_id != rejected.order_id


def test_transport_loss_and_silence_are_unknown(gateway: Gateway):
    """Neither failure causes resubmission or a fabricated acknowledgment."""
    gateway.place.side_effect = [ConnectionError('lost'), None]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        lost = broker.place(REQUEST)
        silent = broker.place(replace(REQUEST, order_ref='other'))
    assert lost.transport_error == 'ConnectionError'
    assert not lost.events
    assert not silent.events
    assert gateway.place.call_count == 2


def listed(client: int = CLIENT) -> Order:
    """Return an open order attributed to one particular client."""
    return Order(
        orderId=51,
        clientId=client,
        account=ACCOUNT,
        permId=53,
        orderRef='listed',
        action='SELL',
        totalQuantity=D(7),
        orderType='MKT',
        tif='DAY',
    )


def test_hold_and_fill_are_fresh(gateway: Gateway):
    """A missing status does not repeat a previous hold or filled quantity."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (first,) = broker.open_orders()
        assert (first.order.status, first.why_held, first.order.filled_quantity) == (
            'Submitted',
            'locate',
            1,
        )
        gateway.hold = None
        (second,) = broker.open_orders()
        assert (second.order.status, second.why_held, second.order.filled_quantity) == (
            'PreSubmitted',
            '',
            None,
        )
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(first)
    gateway.cancel.assert_not_called()


def test_cancel_needs_own_listed_order_and_real_result(gateway: Gateway):
    """The client's PendingCancel cannot count as confirmation."""
    gateway.rows = [listed(), listed(CLIENT + 1)]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        own, other = broker.open_orders()
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(other)
        result = broker.cancel(own)
        assert result.events == ()
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(own)
    gateway.cancel.assert_called_once()
    assert gateway.cancel.call_args.args[0] == own.order.order_id


def test_cancel_returns_the_broker_status(gateway: Gateway):
    """The broker can confirm a cancellation after the local request."""
    gateway.rows = [listed()]

    def confirm(timeout: float) -> bool:
        assert timeout > 0
        gateway.status(gateway.rows[0], 'Cancelled')
        return True

    gateway.wait.side_effect = confirm
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        result = broker.cancel(own)
        assert [event.status for event in result.events] == ['Cancelled']
        assert result.order_ref == own.order.order_ref


def test_failed_read_invalidates_the_previous_cancel_list(gateway: Gateway):
    """A foreign row fails the read before any of its orders can be cancelled."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        gateway.rows[0].account = ACCOUNT + '1'
        with pytest.raises(BrokerError, match='account'):
            broker.open_orders()
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(own)
    gateway.cancel.assert_not_called()


def test_cancel_reports_server_error_and_checks_account(gateway: Gateway):
    """Refused cancels remain observable and an account change stops the next one."""
    gateway.rows = [listed()]

    def refuse(timeout: float) -> bool:
        assert timeout > 0
        gateway.ib.wrapper.error(51, 10148, 'cannot cancel', '')
        return False

    gateway.wait.side_effect = refuse
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        result = broker.cancel(own)
        assert result.events[0].error == Problem(10148, 'cannot cancel')
        (own,) = broker.open_orders()
        gateway.ib.wrapper.accounts.append(ACCOUNT + '1')
        with pytest.raises(BrokerError, match='manage'):
            broker.cancel(own)
    gateway.cancel.assert_called_once()


def test_bars_are_for_exact_sessions(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Keep decimal volume and exclude both older and still open sessions."""
    through = date(2025, 2, 14)
    days = [s.day for s in exchange_sessions(date(2024, 12, 30), date(2025, 2, 18))]
    rows = [BarData(day, D(2), D(3), D(1), D(2), D('123.75')) for day in days]
    history = Mock(return_value=rows)
    monkeypatch.setattr(gateway.ib, 'reqHistoricalData', history)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        bars = broker.daily_bars(stock, through)
        assert [row.day for row in bars] == days[-22:-1]
        assert bars[-1].volume == D('123.75')
        args = history.call_args.kwargs
        assert (args['whatToShow'], args['barSizeSetting'], args['useRTH']) == (
            'TRADES',
            '1 day',
            True,
        )
        rows[-2].volume = None
        with pytest.raises(BrokerError, match='volume'):
            broker.daily_bars(stock, through)
        del rows[-2]
        with pytest.raises(BrokerError, match='sessions'):
            broker.daily_bars(stock, through)


def test_ticks_and_unsubscribe(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Wait across updates for both ticks. Zero available is different from missing."""
    subscribe, cancel = Mock(), Mock()
    monkeypatch.setattr(gateway.ib.client, 'reqMktData', subscribe)
    monkeypatch.setattr(gateway.ib.client, 'cancelMktData', cancel)

    def respond(timeout: float) -> bool:
        assert timeout > 0
        request_id = subscribe.call_args.args[0]
        if gateway.wait.call_count == 1:
            gateway.ib.wrapper.tickGeneric(request_id, 46, 1.0)
        elif gateway.wait.call_count == 2:
            gateway.ib.wrapper.tickSize(request_id, 89, 0)
        else:
            return False
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        assert broker.availability(stock) == Availability(1.0, 0.0)
        assert subscribe.call_args.args[2:5] == ('236', False, False)
        assert broker.availability(stock) == Availability(None, None)
    assert cancel.call_count == 2


def test_market_data_refusal(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Record stream errors even when ib_async removes the subscription."""
    subscribe = Mock()
    monkeypatch.setattr(gateway.ib.client, 'reqMktData', subscribe)
    monkeypatch.setattr(gateway.ib.client, 'cancelMktData', Mock())

    def refuse(timeout: float) -> bool:
        assert timeout > 0
        gateway.ib.wrapper.error(
            subscribe.call_args.args[0], 354, 'no subscription', ''
        )
        return False

    gateway.wait.side_effect = refuse
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        quote = broker.availability(broker.resolve(*LISTING))
    assert quote.errors == (Problem(354, 'no subscription'),)


def test_commission_pairing(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Handle reports before and after the execution, plus a missing report."""
    wrapper = gateway.ib.wrapper

    def respond(request_id: int, query: ExecutionFilter) -> None:
        assert query.acctCode == ACCOUNT
        wrapper.commissionReport(CommissionReport('a', D('0.07'), 'USD'))
        for key in ('a', 'b', 'c'):
            wrapper.execDetails(
                request_id,
                CONTRACT,
                Execution(
                    execId=key,
                    time=datetime.now(UTC),
                    acctNumber=ACCOUNT,
                    side='BOT',
                    shares=D(1),
                    cumQty=D(1),
                    price=D(2),
                ),
            )
        wrapper.execDetailsEnd(request_id)

    monkeypatch.setattr(gateway.ib.client, 'reqExecutions', respond)

    def late_report(timeout: float) -> bool:
        assert timeout > 0
        wrapper.commissionReport(CommissionReport('b', D(0), 'USD'))
        return False

    gateway.wait.side_effect = late_report
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        fills = broker.executions()
    assert [
        (f.execution.execution_id, f.commission_and_fees, f.currency) for f in fills
    ] == [
        ('a', D('0.07'), 'USD'),
        ('b', D(0), 'USD'),
        ('c', None, ''),
    ]


def test_news_and_fee_read_errors(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Keep broker text in the private result, away from tracebacks."""
    monkeypatch.setattr(
        gateway.ib, 'reqNewsProviders', lambda: [NewsProvider('TEST', 'Test provider')]
    )
    history = Mock(side_effect=RequestError(5, 162, 'raw response'))
    monkeypatch.setattr(gateway.ib, 'reqHistoricalData', history)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert broker.news_providers() == {'TEST': 'Test provider'}
        stock = broker.resolve(*LISTING)
        with pytest.raises(ReadError) as caught:
            broker.history(stock, 'FEE_RATE')
    assert history.call_args.kwargs['whatToShow'] == 'FEE_RATE'
    assert caught.value.problem == Problem(162, 'raw response')
    assert 'raw response' not in str(caught.value)
