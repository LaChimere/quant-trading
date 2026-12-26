"""Exercise the actual ib_async client with a disconnected transport."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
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
    Order,
    OrderState,
    RequestError,
    StartupFetchNONE,
    util,
)

from quant_trading.broker.ib import Connection
from quant_trading.broker.port import (
    AccountMismatchError,
    BrokerError,
    StaleCompletedOrderError,
)
from quant_trading.instruction_broker.ib import paper_broker
from quant_trading.instruction_broker.port import (
    Availability,
    NotSentError,
    Outcome,
    Problem,
    ReadError,
    Request,
    SessionError,
    Stock,
    Timing,
)
from quant_trading.orders.planning import Side
from quant_trading.run.schedule import exchange_sessions
from tests.simulation.instruction_broker import whole

if TYPE_CHECKING:
    from collections.abc import Callable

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
        with pytest.raises(AccountMismatchError):
            broker.open_orders()
        gateway.types = ['INDIVIDUAL']
        with pytest.raises(AccountMismatchError):
            broker.place(REQUEST)
    gateway.place.assert_not_called()
    assert gateway.summary.call_count == 2
    gateway.disconnect.assert_called()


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
        pytest.raises(BrokerError, match=next(iter(fields), 'stockType')),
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
        gateway.status(replace(gateway.last, clientId=CLIENT), 'Submitted')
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
        assert reply.outcome == Outcome.HELD
        warning, held = reply.events
        assert warning.error == Problem(404, 'searching')
        assert (held.status, held.why_held, held.filled) == (
            'PreSubmitted',
            'locate',
            1,
        )
        gateway.status(replace(gateway.last, clientId=CLIENT), 'Submitted')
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
    assert rejected.outcome == Outcome.REJECTED
    assert accepted.outcome == Outcome.ACCEPTED
    assert accepted.order_id != rejected.order_id


def test_transport_loss_and_silence_are_unknown(gateway: Gateway):
    """Neither failure causes resubmission or a fabricated acknowledgment."""
    gateway.place.side_effect = [ConnectionError('lost'), None]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        lost = broker.place(REQUEST)
        silent = broker.place(replace(REQUEST, order_ref='other'))
    assert lost.outcome == silent.outcome == Outcome.UNKNOWN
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
        assert (whole(first).status, first.why_held, whole(first).filled_quantity) == (
            'Submitted',
            'locate',
            1,
        )
        gateway.hold = None
        (second,) = broker.open_orders()
        assert (
            whole(second).status,
            second.why_held,
            whole(second).filled_quantity,
        ) == (
            'PreSubmitted',
            None,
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
    assert gateway.cancel.call_args.args[0] == whole(own).order_id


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
        assert result.outcome == Outcome.ACCEPTED
        assert result.order_ref == whole(own).order_ref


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
        assert result.outcome == Outcome.REJECTED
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
        bars = broker.daily_bars(
            stock, through, now=datetime(2025, 2, 14, 21, tzinfo=UTC)
        )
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
            broker.daily_bars(stock, through, now=datetime(2025, 2, 14, 21, tzinfo=UTC))
        del rows[-2]
        with pytest.raises(BrokerError, match='sessions'):
            broker.daily_bars(stock, through, now=datetime(2025, 2, 14, 21, tzinfo=UTC))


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
    cancel = Mock(wraps=gateway.ib.cancelMktData)
    monkeypatch.setattr(gateway.ib, 'cancelMktData', cancel)
    monkeypatch.setattr(gateway.ib.client, 'cancelMktData', Mock())

    def refuse(timeout: float) -> bool:
        assert timeout > 0
        assert gateway.wait.call_count == 1
        gateway.ib.wrapper.error(
            subscribe.call_args.args[0], 354, 'no subscription', ''
        )
        return True

    gateway.wait.side_effect = refuse
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        quote = broker.availability(broker.resolve(*LISTING))
        assert broker.events() == ()
        broker.check()
    gateway.wait.assert_called_once()
    cancel.assert_not_called()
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


def test_fee_read_errors(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Keep broker text in the private result, away from tracebacks."""
    history = Mock(side_effect=RequestError(5, 162, 'raw response'))
    monkeypatch.setattr(gateway.ib, 'reqHistoricalData', history)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        with pytest.raises(ReadError) as caught:
            broker.history(stock, 'FEE_RATE')
    assert history.call_args.kwargs['whatToShow'] == 'FEE_RATE'
    assert caught.value.problem == Problem(162, 'raw response')
    assert 'raw response' not in str(caught.value)


def test_overlapping_live_and_list_rows(gateway: Gateway):
    """An overlapping update and the snapshot identify the same order."""
    gateway.rows = [listed(), replace(listed(), totalQuantity=D(11))]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (row,) = broker.open_orders()
        assert whole(row).quantity == 11
        assert whole(row).filled_quantity == 1
        assert [event.filled for event in broker.events()] == [None, D(1), None, D(1)]
        broker.cancel(row)
    gateway.cancel.assert_called_once()


@pytest.mark.parametrize('number', [0, -1])
def test_manual_orders_keep_separate_statuses(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, number: int
):
    """Two manual orders can share the API id without sharing a hold."""
    first = replace(listed(0), orderId=number, permId=71)
    second = replace(first, permId=72)

    def snapshot() -> None:
        for order in (first, second, listed()):
            gateway.ib.wrapper.openOrder(
                order.orderId, CONTRACT, order, OrderState(status='PreSubmitted')
            )
        gateway.status(second, 'Submitted')
        gateway.status(first, 'PreSubmitted', 'locate')
        gateway.status(listed(), 'Submitted')
        gateway.ib.wrapper.openOrderEnd()

    monkeypatch.setattr(gateway.ib.client, 'reqAllOpenOrders', snapshot)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        manual, other, own = broker.open_orders()
        assert (whole(manual).order_id, whole(manual).perm_id, manual.why_held) == (
            number,
            71,
            'locate',
        )
        assert (whole(other).perm_id, whole(other).status, other.why_held) == (
            72,
            'Submitted',
            '',
        )
        assert whole(own).client_id == CLIENT
        broker.cancel(own)
    gateway.cancel.assert_called_once()


def test_latest_row_does_not_inherit_a_previous_hold(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """An overlapping live row can have a status the later snapshot lacks."""

    def snapshot() -> None:
        wrapper = gateway.ib.wrapper
        wrapper.openOrder(51, CONTRACT, listed(), OrderState(status='PreSubmitted'))
        gateway.status(listed(), 'PreSubmitted', 'locate')
        wrapper.openOrder(51, CONTRACT, listed(), OrderState(status='Submitted'))
        wrapper.openOrderEnd()

    monkeypatch.setattr(gateway.ib.client, 'reqAllOpenOrders', snapshot)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (row,) = broker.open_orders()
        assert whole(row).status == 'Submitted'
        assert row.why_held is None
        assert whole(row).filled_quantity is None


def test_conflicting_permanent_ids_fail_the_list(gateway: Gateway):
    """The same API id must not name two distinct orders of this client."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        gateway.rows.append(replace(listed(), permId=99))
        with pytest.raises(BrokerError, match='conflicting'):
            broker.open_orders()
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(own)
    gateway.cancel.assert_not_called()


def test_open_and_status_reach_library(gateway: Gateway):
    """The adapter must preserve ib_async's openOrder and orderStatus handling."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.open_orders()
        trade = gateway.ib.wrapper.trades[CLIENT, 51]
        assert trade.serverOrder is not None
        assert trade.serverOrder.orderRef == 'listed'
        assert gateway.ib.wrapper.permId2Trade[53] is trade
        assert trade.orderStatus.whyHeld == 'locate'
        assert trade.orderStatus.filled == D(1)
        assert trade.orderStatus.status == 'Submitted'


def test_an_order_that_cannot_be_read_stays_in_the_list(gateway: Gateway):
    """Half a share ordered by hand is no missing order, and stops no cancel of ours."""
    gateway.rows = [
        replace(listed(0), orderId=0, permId=78, totalQuantity=D('0.5')),
        listed(),
    ]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        manual, own = broker.open_orders()
        assert (manual.order, manual.contract_id, manual.order_ref) == (
            None,
            901,
            'listed',
        )
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(manual)
        broker.cancel(own)
    gateway.cancel.assert_called_once()
    assert gateway.cancel.call_args.args[0] == 51


def test_a_deactivated_order_is_told_apart(gateway: Gateway):
    """IB lists it although it does not work it."""
    gateway.rows = [replace(listed(), deactivate=True)]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert broker.open_orders()[0].deactivated


@pytest.mark.parametrize('terminal', ['Filled', 'Cancelled', 'ApiCancelled'])
def test_terminal_update_during_open_read(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, terminal: str
):
    """A live completion during a read must not count as a working order."""

    def snapshot() -> None:
        gateway.ib.wrapper.openOrder(
            51, CONTRACT, listed(), OrderState(status='Submitted')
        )
        gateway.status(listed(), terminal)
        gateway.ib.wrapper.openOrderEnd()

    monkeypatch.setattr(gateway.ib.client, 'reqAllOpenOrders', snapshot)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert broker.open_orders() == []
        assert broker.events()[-1].status == terminal


def test_completion_after_cancel_needs_new_connection(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """Verify stale completion detection against the library's actual order cache."""

    def completions(_api_only: object) -> None:
        gateway.ib.wrapper.completedOrder(
            CONTRACT, listed(), OrderState(completedStatus='Cancelled')
        )
        gateway.ib.wrapper.completedOrdersEnd()

    monkeypatch.setattr(gateway.ib.client, 'reqCompletedOrders', completions)
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        broker.cancel(own)
        with pytest.raises(StaleCompletedOrderError):
            broker.completed_orders()
    gateway = Gateway(monkeypatch)
    monkeypatch.setattr(gateway.ib.client, 'reqCompletedOrders', completions)
    with paper_broker(CONNECTION, gateway=gateway.ib) as fresh:
        assert fresh.completed_orders()[0].status == 'Cancelled'


def test_wait_events_drives_late_callbacks(gateway: Gateway):
    """Run a real event loop turn after the first message has returned."""

    def first(timeout: float) -> bool:
        assert timeout > 0
        order = gateway.last
        gateway.status(order, 'PreSubmitted')
        loop = util.getLoop()
        loop.call_soon(gateway.ib.wrapper.error, order.orderId, 404, 'pending', '')
        loop.call_soon(gateway.status, order, 'PreSubmitted', 'locate')
        return True

    gateway.wait.side_effect = first
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        reply = broker.place(REQUEST)
        assert reply.outcome == Outcome.ACCEPTED
        assert broker.events() == reply.events
        error, held = broker.wait_events(0)
        assert error.error == Problem(404, 'pending')
        assert held.why_held == 'locate'
        assert broker.events() == (*reply.events, error, held)
        assert broker.wait_events(0) == ()


def test_wait_events_needs_a_connection(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """Silence after a lost connection must not read as no news."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert broker.wait_events(0) == ()
        monkeypatch.setattr(gateway.ib, 'isConnected', lambda: False)
        with pytest.raises(SessionError, match='lost'):
            broker.wait_events(0)


@pytest.mark.parametrize('last', ['Cancelled', 'ApiCancelled'])
def test_an_order_cancelled_at_once_is_not_accepted(gateway: Gateway, last: str):
    """IB can accept an order and cancel it in the same batch of messages."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        order = gateway.last
        gateway.status(order, 'PreSubmitted', 'locate')
        gateway.status(order, last)
        gateway.ib.wrapper.error(order.orderId, 202, 'cancelled', '')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        assert broker.place(REQUEST).outcome == Outcome.ENDED


def test_an_order_that_left_the_list_does_not_come_back(gateway: Gateway):
    """Each list holds only what its own request returned."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert len(broker.open_orders()) == 1
        gateway.rows = []
        assert broker.open_orders() == []


def test_a_superseded_row_of_another_account_is_refused(gateway: Gateway):
    """The later row of the same order does not hide it."""
    foreign = replace(listed(), account=ACCOUNT + '1')
    gateway.rows = [foreign, listed()]
    with (
        paper_broker(CONNECTION, gateway=gateway.ib) as broker,
        pytest.raises(BrokerError),
    ):
        broker.open_orders()


def test_a_status_before_a_transport_failure_leaves_the_outcome_unknown(
    gateway: Gateway,
):
    """The order may or may not have arrived whole."""

    def fail(*_: object) -> None:
        gateway.status(replace(gateway.last, clientId=CLIENT), 'Submitted')
        raise ConnectionError

    gateway.place.side_effect = fail
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        reply = broker.place(REQUEST)
    assert reply.events
    assert reply.outcome == Outcome.UNKNOWN


def test_a_prior_order_is_recognized_from_its_status(gateway: Gateway):
    """An error that follows is then one of that order."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        gateway.status(listed(), 'Inactive')
        gateway.ib.wrapper.error(51, 201, 'rejected', '')
        status, error = broker.events()
        assert status.status == 'Inactive'
        assert error.error == Problem(201, 'rejected')


def foreign_rows(wrapper: Any) -> dict[str, Callable[[], None]]:
    """Return messages that name another account, or a live one."""
    other = ACCOUNT + '1'
    return {
        'an open order': lambda: wrapper.openOrder(
            75, CONTRACT, replace(listed(), account=other), OrderState(status='x')
        ),
        'a completed order': lambda: wrapper.completedOrder(
            CONTRACT,
            replace(listed(), account=other),
            OrderState(completedStatus='Cancelled'),
        ),
        'a position': lambda: wrapper.position(other, CONTRACT, D(1), D(1)),
        'an execution': lambda: wrapper.execDetails(
            -1, CONTRACT, Execution(execId='x.01', acctNumber=other)
        ),
        'the account summary': lambda: wrapper.accountSummary(
            1, other, 'NetLiquidation', '1', 'USD'
        ),
        'managed accounts': lambda: wrapper.managedAccounts(f'{ACCOUNT},{other}'),
        'account type': lambda: wrapper.accountSummary(
            1, ACCOUNT, 'AccountType', 'LIVE', ''
        ),
    }


@pytest.mark.parametrize('kind', foreign_rows(None))
def test_any_row_of_another_account_ends_the_session(gateway: Gateway, kind: str):
    """Also one that nobody asked for. Nothing is written after it."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        (own,) = broker.open_orders()
        foreign_rows(gateway.ib.wrapper)[kind]()
        for attempt in (
            broker.check,
            lambda: broker.place(REQUEST),
            lambda: broker.cancel(own),
            broker.open_orders,
        ):
            with pytest.raises(AccountMismatchError):
                attempt()
    gateway.place.assert_not_called()
    gateway.cancel.assert_not_called()


@pytest.mark.parametrize('code', [504, 507, 1100, 1101, 1300, 2110])
def test_a_message_that_data_may_be_lost_ends_the_session(gateway: Gateway, code: int):
    """Whenever it comes. What follows it does not heal the session."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        gateway.ib.wrapper.error(-1, code, 'lost', '')
        gateway.ib.wrapper.error(-1, 1102, 'restored', '')
        with pytest.raises(SessionError, match=str(code)):
            broker.place(REQUEST)
        with pytest.raises(SessionError):
            broker.check()
    gateway.place.assert_not_called()


def test_a_farm_that_is_down_ends_no_session(gateway: Gateway):
    """Market data is not what orders depend on."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        gateway.ib.wrapper.error(-1, 2103, 'farm', '')
        broker.check()


@pytest.mark.parametrize('trouble', ['message', 'account'])
def test_it_listens_from_before_the_handshake(gateway: Gateway, trouble: str):
    """What IB says while the connection is made counts."""

    def connect(*_: object, **__: object) -> IB:
        if trouble == 'message':
            gateway.ib.wrapper.error(-1, 1100, 'lost', '')
        else:
            gateway.ib.wrapper.managedAccounts(ACCOUNT + '1')
            gateway.ib.wrapper.accounts = [ACCOUNT]
        return gateway.ib

    gateway.connect.side_effect = connect
    error = SessionError if trouble == 'message' else AccountMismatchError
    with (
        pytest.raises(error),
        paper_broker(CONNECTION, gateway=gateway.ib),
    ):
        pytest.fail('the session must not begin')


def test_a_connection_that_closes_ends_the_session(gateway: Gateway):
    """Also when a new one could be made by now."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        gateway.ib.wrapper.connectionClosed()
        gateway.ib.wrapper.accounts = [ACCOUNT]
        with pytest.raises(SessionError, match='lost'):
            broker.place(REQUEST)
    gateway.place.assert_not_called()


def test_a_broken_session_counts_for_more_than_a_bad_row(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """The row before the foreign one cannot be read, which must not hide it."""

    def completions(_api_only: object) -> None:
        wrapper = gateway.ib.wrapper
        state = OrderState(completedStatus='Cancelled')
        bad = replace(listed(), action='other')
        foreign = replace(listed(), permId=54, account='DU1')
        wrapper.completedOrder(CONTRACT, bad, state)
        wrapper.completedOrder(CONTRACT, foreign, state)
        wrapper.completedOrdersEnd()

    monkeypatch.setattr(gateway.ib.client, 'reqCompletedOrders', completions)
    with (
        paper_broker(CONNECTION, gateway=gateway.ib) as broker,
        pytest.raises(AccountMismatchError),
    ):
        broker.completed_orders()


def test_the_listeners_are_taken_off_again(gateway: Gateway):
    """The library's client is as it was after the session."""
    wrapper = gateway.ib.wrapper
    names = ('openOrder', 'orderStatus', 'error', 'position', 'connectionClosed')
    before = [getattr(wrapper, name) for name in names]
    with paper_broker(CONNECTION, gateway=gateway.ib):
        assert [getattr(wrapper, name) for name in names] != before
    assert [getattr(wrapper, name) for name in names] == before


def test_same_order_number_different_client(gateway: Gateway):
    """Ignore a foreign status when waiting for our own submission."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        if gateway.wait.call_count == 1:
            gateway.status(replace(gateway.last, clientId=CLIENT + 1), 'Filled')
        else:
            gateway.status(gateway.last, 'Submitted')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        reply = broker.place(REQUEST)
        assert [event.status for event in reply.events] == ['Submitted']
        assert [event.client_id for event in broker.events()] == [CLIENT + 1, CLIENT]


@pytest.mark.parametrize(
    'failure',
    [None, ValueError('invalid wire field'), ConnectionError('connection lost')],
)
def test_duplicate_reference_after_uncertain_submission(
    gateway: Gateway, failure: Exception | None
):
    """A silent or failed submission consumes its reference before the write."""
    gateway.place.side_effect = failure
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        reply = broker.place(REQUEST)
        assert reply.transport_error == (type(failure).__name__ if failure else '')
        assert reply.outcome == Outcome.UNKNOWN
        with pytest.raises(BrokerError, match='reference'):
            broker.place(REQUEST)
    gateway.place.assert_called_once()


@pytest.mark.parametrize(
    ('code', 'expected'),
    [(399, Outcome.UNKNOWN), (404, Outcome.HELD), (201, Outcome.REJECTED)],
)
def test_first_error_outcome(gateway: Gateway, code: int, expected: Outcome):
    """A warning alone never proves a rejection."""

    def respond(timeout: float) -> bool:
        assert timeout > 0
        gateway.ib.wrapper.error(gateway.last.orderId, code, 'answer', '')
        return True

    gateway.wait.side_effect = respond
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        assert broker.place(REQUEST).outcome == expected


def test_callback_wait_budgets(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """The caller can shorten callback waits without extending the connection limit."""
    monkeypatch.setattr(gateway.ib.client, 'reqMktData', Mock())
    monkeypatch.setattr(gateway.ib.client, 'cancelMktData', Mock())
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        broker.availability(STOCK, wait_seconds=0)
        broker.place(REQUEST, wait_seconds=0.25)
        (row,) = broker.open_orders()
        broker.cancel(row, wait_seconds=5)
        first, second = gateway.wait.call_args_list
        assert 0 < first.kwargs['timeout'] <= 0.25
        assert 0 < second.kwargs['timeout'] <= CONNECTION.request_seconds
        with pytest.raises(ValueError, match='wait'):
            broker.place(replace(REQUEST, order_ref='invalid'), wait_seconds=-1)
    gateway.place.assert_called_once()


@pytest.mark.parametrize(
    ('day', 'hour'), [(date(2025, 2, 14), 21), (date(2025, 7, 3), 17)]
)
def test_daily_bars_require_closed_session(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, day: date, hour: int
):
    """Observe the exchange close in winter and on an early summer close."""
    from datetime import timedelta

    close = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(
        hours=hour
    )
    sessions = exchange_sessions(day - timedelta(days=50), day)
    rows = [BarData(session.day, D(1), D(1), D(1), D(1), D(0)) for session in sessions]
    monkeypatch.setattr(gateway.ib, 'reqHistoricalData', Mock(return_value=rows))
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        with pytest.raises(BrokerError, match='closed'):
            broker.daily_bars(stock, day, now=close - timedelta(microseconds=1))
        assert broker.daily_bars(stock, day, now=close)[-1].day == day


@pytest.mark.parametrize(
    ('kind', 'error'), [('LIVE', AccountMismatchError), (None, BrokerError)]
)
def test_an_account_check_that_fails_says_whether_it_was_answered(
    gateway: Gateway, kind: str | None, error: type[BrokerError]
):
    """Another account ends the session. No answer keeps this order here."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        if kind is None:
            gateway.summary.side_effect = TimeoutError
        else:
            gateway.types = [kind]
        with pytest.raises(error) as caught:
            broker.place(REQUEST)
        assert type(caught.value) is error
    assert not gateway.place.called


def test_the_guard_runs_after_the_account_check_and_keeps_the_order(
    gateway: Gateway,
):
    """Nothing leaves when it refuses, and the reference stays free."""
    checks: list[int] = []
    ids: list[int] = []

    def refuse(order_id: int) -> None:
        checks.append(gateway.summary.call_count)
        assert order_id > 0
        message = 'too late'
        raise NotSentError(message)

    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.resolve(*LISTING)
        before = gateway.summary.call_count
        with pytest.raises(NotSentError):
            broker.place(REQUEST, guard=refuse)
        assert checks == [before + 1]
        assert not gateway.place.called
        broker.place(REQUEST, guard=ids.append)
        assert gateway.place.call_count == 1
        assert ids == [gateway.last.orderId]


def test_a_cancel_has_a_last_look_too(gateway: Gateway):
    """It runs after the account check, and what it raises keeps the request here."""
    gateway.rows = [listed()]
    ids: list[int] = []

    def refuse(_: int) -> None:
        message = 'not now'
        raise NotSentError(message)

    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        with pytest.raises(NotSentError):
            broker.cancel(own, guard=refuse)
        gateway.cancel.assert_not_called()
        (own,) = broker.open_orders()
        broker.cancel(own, guard=ids.append)
    assert ids == [51]
    gateway.cancel.assert_called_once()
