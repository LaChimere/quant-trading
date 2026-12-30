"""Exercise the actual ib_async client with a disconnected transport."""

import math
from collections.abc import Callable
from dataclasses import fields, replace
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

from quant_trading.broker.ib import Connection, IbBroker
from quant_trading.broker.port import (
    AccountSummary,
    BrokerError,
    StaleCompletedOrderError,
)
from quant_trading.instruction_broker.events import Messages
from quant_trading.instruction_broker.ib import (
    PaperBroker,
    SnapshotError,
    paper_broker,
)
from quant_trading.instruction_broker.port import (
    Availability,
    OrderEvent,
    Outcome,
    Problem,
    ReadError,
    Reply,
    Request,
    SessionError,
    SessionFault,
    Stock,
    Timing,
)
from quant_trading.orders.planning import Side
from quant_trading.run.schedule import exchange_sessions

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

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
        self.extra: list[tuple[str, str]] = []
        self.connect = Mock(side_effect=self._connect)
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
        self.list = Mock(side_effect=self._list)
        patch.setattr(ib.client, 'reqAllOpenOrders', self.list)
        self.rows: list[Order] = []
        self.hold: str | None = 'locate'

    def _summary(self, request_id: int, _group: str, _tags: str) -> None:
        wrapper = self.ib.wrapper
        for tag in ('NetLiquidation', 'TotalCashValue'):
            wrapper.accountSummary(request_id, ACCOUNT, tag, '0', 'USD')
        for kind in self.types:
            wrapper.accountSummary(request_id, ACCOUNT, 'AccountType', kind, '')
        for account, tag in self.extra:
            wrapper.accountSummary(request_id, account, tag, '7', 'USD')
        wrapper.accountSummaryEnd(request_id)

    def _connect(self, *_args: object, **_options: object) -> IB:
        """List this client's orders unasked, with an end marker, if it has any."""
        own = [order for order in self.rows if order.clientId == CLIENT]
        if own:
            self._send(own)
        return self.ib

    def _list(self) -> None:
        self._send(self.rows)

    def _send(self, rows: list[Order]) -> None:
        for order in rows:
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


TOTALS = [
    ('All', '$LEDGER-CashBalance'),
    ('All', '$LEDGER-NetLiquidationByCurrency'),
]


def test_ledger_totals_are_ignored(gateway: Gateway):
    """IB's totals over all accounts end no session and change no figure."""

    def read() -> tuple[str, AccountSummary]:
        messages = Messages(CLIENT, ACCOUNT)
        reads = IbBroker(
            CONNECTION, gateway=gateway.ib, inspect_summary=messages.check_summary
        )
        reads.connect()
        figures = reads.account_summary()
        reads.disconnect()
        assert not messages.invalid
        with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
            broker.check_snapshot()
            return broker.account_type, figures

    without = read()
    gateway.extra = TOTALS
    assert read() == without


@pytest.mark.parametrize(
    ('account', 'tag'),
    [
        (ACCOUNT + '1', '$LEDGER-CashBalance'),
        ('U' + '0' * 6, '$LEDGER-CashBalance'),
        (ACCOUNT + '1', 'TotalCashValue'),
        ('All', 'TotalCashValue'),
        ('All', 'AccountType'),
        ('All', 'CashBalance'),
        ('All', '$ledger-CashBalance'),
        ('All', ' $LEDGER-CashBalance'),
        ('All', ''),
        ('all', '$LEDGER-CashBalance'),
        ('ALL', '$LEDGER-CashBalance'),
        ('ALL ', '$LEDGER-CashBalance'),
        ('All ', '$LEDGER-CashBalance'),
        (' All', '$LEDGER-CashBalance'),
        ('', '$LEDGER-CashBalance'),
        (' ', '$LEDGER-CashBalance'),
    ],
)
def test_other_summary_rows_end_session(gateway: Gateway, account: str, tag: str):
    """Only the exact name and tag prefix of IB's totals are ignored."""
    gateway.extra = [*TOTALS, (account, tag)]
    with (
        pytest.raises(BrokerError, match='session invalid'),
        paper_broker(CONNECTION, gateway=gateway.ib),
    ):
        pytest.fail('must refuse')
    gateway.disconnect.assert_called_once()
    gateway.place.assert_not_called()


@pytest.mark.parametrize(
    ('callback', 'values'),
    [
        ('updateAccountValue', ('$LEDGER-CashBalance', '7', 'USD', 'All')),
        ('accountUpdateMulti', (9, 'All', '', '$LEDGER-CashBalance', '7', 'USD')),
        ('position', ('All', CONTRACT, D(1), D(1))),
        ('managedAccounts', (f'{ACCOUNT},{ACCOUNT}1',)),
        ('managedAccounts', (f'{ACCOUNT},All',)),
    ],
)
def test_totals_are_ignored_only_in_the_summary(
    gateway: Gateway, callback: str, values: tuple[Any, ...]
):
    """No other record may name anything but the configured account."""
    gateway.extra = TOTALS
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.check_session()
        getattr(gateway.ib.wrapper, callback)(*values)
        with pytest.raises(BrokerError, match='session invalid'):
            broker.check_session()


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
        assert reply.outcome == Outcome.HELD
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


def test_reply_keeps_its_positional_arguments():
    """The session fault is named, so older positional calls keep their meaning."""
    event = OrderEvent(datetime.now(UTC), CLIENT, 1, 'PendingCancel')
    reply = Reply('ref', CLIENT, 1, (event,), '', True)  # noqa: FBT003 - the order is the point
    assert reply.outcome == Outcome.REQUESTED
    assert reply.session_fault is None
    assert [field.name for field in fields(Reply) if field.kw_only] == ['session_fault']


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
        assert result.outcome == Outcome.ACCEPTED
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
        gateway.ib.wrapper.error(subscribe.call_args.args[0], 200, 'no stock', '')
        return True

    gateway.wait.side_effect = refuse
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        quote = broker.availability(broker.resolve(*LISTING))
        assert broker.events() == ()
        assert broker.system_errors() == ()
    gateway.wait.assert_called_once()
    cancel.assert_not_called()
    subscribe.assert_called_once()
    assert quote == Availability(None, None, (Problem(200, 'no stock'),))


type Callback = tuple[str, *tuple[str | float, ...]]
type Step = Callback | list[Callback]
"""One callback, or several that arrive in one network packet."""
BORROW: list[Callback] = [('tickGeneric', 46, 3.0), ('tickSize', 89, 500)]
DELAYED_PRICES: list[Callback] = [
    ('priceSizeTick', 66, 10.0, 1),
    ('priceSizeTick', 67, 11.0, 1),
    ('priceSizeTick', 68, 10.5, 1),
    ('priceSizeTick', 75, 9.0, 0),
]
LIVE_PRICES: list[Callback] = [
    ('priceSizeTick', 1, 10.0, 1),
    ('priceSizeTick', 2, 11.0, 1),
    ('priceSizeTick', 4, 10.5, 1),
    ('priceSizeTick', 9, 9.0, 0),
]
DELAYED: Callback = ('marketDataType', 3)
LIVE: Callback = ('marketDataType', 1)
REFUSED: Callback = ('error', 10089, 'refused', '')
NOTICE: Callback = ('error', 10167, 'delayed', '')
UNHALTED: Callback = ('tickGeneric', 90, 0.0)
FELL_BACK = ['request 1', 'type 3', 'request 3', 'cancel', 'type 1']
FULL = Availability(
    3.0, 500, (Problem(10167, 'delayed'),), 10.0, 11.0, 10.5, 9.0, 0, 'delayed'
)
FULL_LIVE = Availability(3.0, 500, (), 10.0, 11.0, 10.5, 9.0, 0, 'live')


class Quotes:
    """Send scripted callbacks for each requested market data type."""

    def __init__(
        self,
        gateway: Gateway,
        patch: pytest.MonkeyPatch,
        answers: Mapping[int, Sequence[Step]],
    ) -> None:
        self.log: list[str] = []
        self.failing: int | None = None
        self.unread: list[Step] = []
        self._gateway = gateway
        self._answers = answers
        self._number = 0
        self._kind = 1
        client = gateway.ib.client
        patch.setattr(client, 'reqMarketDataType', self._switch)
        patch.setattr(client, 'reqMktData', self._request)
        patch.setattr(client, 'cancelMktData', self._cancel)
        gateway.wait.side_effect = self._deliver

    def read(self) -> Availability:
        """Read the stock in a session of its own."""
        with paper_broker(CONNECTION, gateway=self._gateway.ib) as broker:
            return broker.availability(broker.resolve(*LISTING))

    def _switch(self, kind: int) -> None:
        self.log.append(f'type {kind:d}')
        if kind == self.failing:
            raise TimeoutError
        self._kind = kind

    def _cancel(self, _number: int) -> None:
        self.log.append('cancel')

    def _request(self, number: int, *_args: object) -> None:
        self.log.append(f'request {self._kind:d}')
        self._number = number
        self.unread = list(self._answers[self._kind])

    def _deliver(self, timeout: float) -> bool:
        assert timeout > 0
        if not self.unread:
            return False
        step = self.unread.pop(0)
        for name, *values in step if isinstance(step, list) else [step]:
            callback = getattr(self._gateway.ib.wrapper, name)
            if name in {'managedAccounts', 'updateAccountValue'}:
                callback(*values)
            else:
                callback(self._number, *values)
        return True


@pytest.mark.parametrize('code', [354, 10089, 10186])
def test_delayed_data_without_a_subscription(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, code: int
):
    """Wait for every delayed field, keep both errors and go back to live."""
    delayed = [DELAYED, NOTICE, *BORROW, UNHALTED, *DELAYED_PRICES]
    refusal: list[Step] = [('error', code, 'refused', '')]
    quotes = Quotes(gateway, monkeypatch, {1: refusal, 3: delayed})
    quote = quotes.read()
    assert quote == replace(FULL, live_errors=(Problem(code, 'refused'),))
    assert quote.complete
    assert quotes.log == FELL_BACK


@pytest.mark.parametrize('halt', [0, 1, 2])
def test_live_data_stays_live(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, halt: int
):
    """Never ask for delayed data when IB serves live data."""
    code: Callback = ('tickGeneric', 49, float(halt))
    quotes = Quotes(gateway, monkeypatch, {1: [LIVE, code, *BORROW, *LIVE_PRICES]})
    quote = quotes.read()
    assert quote == replace(FULL_LIVE, halted=halt)
    assert quote.complete
    assert quotes.log == ['request 1', 'cancel']


@pytest.mark.parametrize('halt', [None, -1.0, 3.0, 0.5, 1.5, math.nan])
@pytest.mark.parametrize('kind', [1, 3])
def test_unusable_halt(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, kind: int, halt: float | None
):
    """Accept exactly 0, 1 and 2, although ib_async cuts a fraction off."""
    tick = 49 if kind == 1 else 90
    prices = LIVE_PRICES if kind == 1 else DELAYED_PRICES
    answer: list[Step] = [('marketDataType', kind), *BORROW, *prices]
    if halt is not None:
        answer.append(('tickGeneric', tick, halt))
    quotes = Quotes(
        gateway, monkeypatch, {1: answer if kind == 1 else [REFUSED], 3: answer}
    )
    quote = quotes.read()
    assert quote.halted is None
    assert quote.market_data == ('live' if kind == 1 else 'delayed')
    assert not quote.complete


@pytest.mark.parametrize('code', [354, 200])
@pytest.mark.parametrize(('halt', 'shown'), [(0, None), (1, 1), (2, 2)])
def test_refusal_of_the_delayed_stream(
    gateway: Gateway,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    halt: float,
    shown: int | None,
):
    """A stream that IB ends in the same packet cannot show an unhalted stock."""
    answer: list[Callback] = [
        DELAYED,
        NOTICE,
        *BORROW,
        *DELAYED_PRICES,
        ('tickGeneric', 90, halt),
        ('error', code, 'ended', ''),
    ]
    quotes = Quotes(gateway, monkeypatch, {1: [REFUSED], 3: [answer]})
    quote = quotes.read()
    assert quote.halted == shown
    assert [error.code for error in quote.errors] == [10167, code]
    assert not quote.complete
    assert quotes.log == ['request 1', 'type 3', 'request 3', 'type 1']


def test_refusal_with_live_data(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """A refusal outweighs a live 0 in the same packet, but not a halt."""
    delayed = [DELAYED, NOTICE, *BORROW, UNHALTED, *DELAYED_PRICES]
    live = [LIVE, *BORROW, *LIVE_PRICES]
    answers: dict[int, list[Step]] = {
        1: [[*live, ('tickGeneric', 49, 0.0), REFUSED]],
        3: [delayed],
    }
    quotes = Quotes(gateway, monkeypatch, answers)
    assert quotes.read() == replace(FULL, live_errors=(Problem(10089, 'refused'),))
    assert quotes.log == FELL_BACK
    answers[1] = [[*live, ('tickGeneric', 49, 1.0), REFUSED]]
    halted = quotes.read()
    assert (halted.halted, halted.market_data) == (1, 'live')
    assert not halted.complete


def test_other_error_before_the_refusal(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """Only the refusal itself is excused on the first stream."""
    delayed = [DELAYED, NOTICE, *BORROW, UNHALTED, *DELAYED_PRICES]
    refusal: list[Step] = [('error', 10197, 'competing', ''), REFUSED]
    quote = Quotes(gateway, monkeypatch, {1: refusal, 3: delayed}).read()
    assert quote.arrived
    assert not quote.complete


@pytest.mark.parametrize('types', [[], [2], [4], [3, 1], [1, 3], [3, 1, 3]])
def test_unconfirmed_source(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, types: list[int]
):
    """Without one known type for the whole stream, show no source or halt value."""
    answer: list[Callback] = [
        *BORROW,
        *DELAYED_PRICES,
        ('tickGeneric', 49, 0.0),
        UNHALTED,
        *(('marketDataType', kind) for kind in types),
    ]
    quotes = Quotes(gateway, monkeypatch, {1: [answer]})
    quote = quotes.read()
    assert (quote.market_data, quote.halted) == (None, None)
    assert not quote.complete
    assert quotes.log == ['request 1', 'cancel']


@pytest.mark.parametrize('field', ['bid', 'ask', 'last'])
@pytest.mark.parametrize('kind', [1, 3])
def test_empty_price(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, kind: int, field: str
):
    """IB's mark for no price is a missing field, until a price arrives."""
    index = ['bid', 'ask', 'last'].index(field)
    prices = LIVE_PRICES if kind == 1 else DELAYED_PRICES
    full = FULL_LIVE
    if kind == 3:
        full = replace(FULL, live_errors=(Problem(10089, 'refused'),))
    empty: Callback = ('priceSizeTick', prices[index][1], -1.0, 0)
    halt: Callback = ('tickGeneric', 49 if kind == 1 else 90, 0.0)
    first: list[Callback] = [
        ('marketDataType', kind),
        *([NOTICE] if kind == 3 else []),
        *BORROW,
        halt,
        *(empty if row == prices[index] else row for row in prices),
    ]
    answers: dict[int, list[Step]] = {1: [REFUSED], kind: [first]}
    quotes = Quotes(gateway, monkeypatch, answers)
    quote = quotes.read()
    assert getattr(quote, field) is None
    assert not quote.complete
    answers[kind].append(prices[index])
    quote = quotes.read()
    assert quote == full
    assert quote.complete


def test_no_shares_is_a_value(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Zero shares to borrow is an answer, unlike a price without a size."""
    borrow: list[Callback] = [('tickGeneric', 46, 1.0), ('tickSize', 89, 0)]
    unhalted: Callback = ('tickGeneric', 49, 0.0)
    answer: list[Step] = [LIVE, unhalted, *LIVE_PRICES, *borrow]
    quote = Quotes(gateway, monkeypatch, {1: answer}).read()
    assert quote.shortable_shares == 0
    assert quote.complete


def test_complete_needs_a_source():
    """A full quote of unknown origin is not complete."""
    assert FULL_LIVE.complete
    assert not replace(FULL_LIVE, market_data=None).complete


def test_borrow_ticks_first(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Borrow ticks do not end either wait before IB names the source."""
    quotes = Quotes(
        gateway,
        monkeypatch,
        {
            1: [[*BORROW], REFUSED],
            3: [[NOTICE, *BORROW], [DELAYED, UNHALTED, *DELAYED_PRICES]],
        },
    )
    assert quotes.read().complete
    assert quotes.log == FELL_BACK
    assert not quotes.unread


@pytest.mark.parametrize(
    ('events', 'fault'),
    [
        ([('managedAccounts', 'U0000000')], SessionFault.NOT_PAPER),
        (
            [('managedAccounts', 'U0000000'), ('managedAccounts', ACCOUNT)],
            SessionFault.NOT_PAPER,
        ),
        (
            [('updateAccountValue', 'AccountType', 'LIVE', '', ACCOUNT)],
            SessionFault.TYPE_LIVE,
        ),
    ],
    ids=['account', 'recovered', 'liveType'],
)
def test_no_request_after_a_session_fault(
    gateway: Gateway,
    monkeypatch: pytest.MonkeyPatch,
    events: list[Callback],
    fault: SessionFault,
):
    """A session that fails while waiting sends nothing more, now or later."""
    quotes = Quotes(gateway, monkeypatch, {1: [[*events, REFUSED]], 3: []})
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        for _ in range(2):
            with pytest.raises(SessionError, match='paper session invalid') as raised:
                broker.availability(stock)
            assert raised.value.fault == fault
            assert quotes.log == ['request 1']


def test_changed_account_list(gateway: Gateway, monkeypatch: pytest.MonkeyPatch):
    """Compare the managed accounts again before the first request."""
    quotes = Quotes(gateway, monkeypatch, {1: []})
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        gateway.ib.wrapper.accounts = [ACCOUNT, f'{ACCOUNT}1']
        with pytest.raises(SessionError) as raised:
            broker.availability(stock)
    assert raised.value.fault == SessionFault.EXTRA_ACCOUNT
    assert quotes.log == []


@pytest.mark.parametrize(
    ('failing', 'log'), [(3, FELL_BACK[:2]), (1, FELL_BACK)], ids=['switch', 'restore']
)
def test_failed_type_request(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, failing: int, log: list[str]
):
    """Never use the connection again once its market data type is unknown."""
    delayed = [DELAYED, NOTICE, *BORROW, UNHALTED, *DELAYED_PRICES]
    quotes = Quotes(gateway, monkeypatch, {1: [REFUSED], 3: delayed})
    quotes.failing = failing
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        stock = broker.resolve(*LISTING)
        for _ in range(2):
            with pytest.raises(SessionError) as raised:
                broker.availability(stock)
            assert raised.value.fault == SessionFault.API_ERROR
            assert quotes.log == log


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
        unasked = len(broker.events())
        (row,) = broker.open_orders()
        assert row.order.quantity == 11
        assert row.order.filled_quantity == 1
        events = broker.events()[unasked:]
        assert [event.filled for event in events] == [None, D(1), None, D(1)]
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
        assert (manual.order.order_id, manual.order.perm_id, manual.why_held) == (
            number,
            71,
            'locate',
        )
        assert (other.order.perm_id, other.order.status, other.why_held) == (
            72,
            'Submitted',
            '',
        )
        assert own.order.client_id == CLIENT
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
        assert row.order.status == 'Submitted'
        assert row.why_held is None
        assert row.order.filled_quantity is None


Read = Callable[[PaperBroker], object]
READS: dict[str, tuple[Read, str, tuple[object, ...]]] = {
    'positions': (
        PaperBroker.positions,
        'position',
        (ACCOUNT, CONTRACT, D(3), D(50)),
    ),
    'holdings': (
        PaperBroker.holdings,
        'position',
        (ACCOUNT, CONTRACT, D(3), D(50)),
    ),
    'executions': (
        lambda broker: broker.executions(wait_seconds=0),
        'execDetails',
        (-1, CONTRACT, Execution(acctNumber=ACCOUNT, execId='late')),
    ),
    'completed': (
        PaperBroker.completed_orders,
        'completedOrder',
        (
            CONTRACT,
            Order(account=ACCOUNT, clientId=CLIENT, orderId=52, permId=54),
            OrderState(completedStatus='Cancelled'),
        ),
    ),
    'orders': (
        PaperBroker.open_orders,
        'orderStatus',
        (51, 'Submitted', D(2), D(5), None, 53, 0, None, CLIENT, ''),
    ),
    'listed': (
        PaperBroker.listed_orders,
        'orderStatus',
        (51, 'Submitted', D(2), D(5), None, 53, 0, None, CLIENT, ''),
    ),
}


def _answer_everything(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every section one row, so that a second answer has something to repeat."""
    wrapper = gateway.ib.wrapper
    done = Order(
        account=ACCOUNT,
        clientId=CLIENT + 1,
        orderId=7,
        permId=8,
        action='BUY',
        totalQuantity=D(1),
        orderType='MKT',
        filledQuantity=D(1),
    )
    fill = Execution(
        execId='first',
        acctNumber=ACCOUNT,
        side='BOT',
        shares=D(1),
        cumQty=D(1),
        price=D(9),
        time=datetime(2026, 3, 3, 15, tzinfo=UTC),
    )

    def positions() -> None:
        wrapper.position(ACCOUNT, CONTRACT, D(1), D(50))
        wrapper.positionEnd()

    def executions(number: int, _query: object) -> None:
        wrapper.execDetails(number, CONTRACT, replace(fill))
        wrapper.execDetailsEnd(number)

    def completed(_api: object) -> None:
        state = OrderState(completedStatus='Filled')
        wrapper.completedOrder(CONTRACT, replace(done), state)
        wrapper.completedOrdersEnd()

    client = gateway.ib.client
    monkeypatch.setattr(client, 'reqPositions', positions)
    monkeypatch.setattr(client, 'reqExecutions', executions)
    monkeypatch.setattr(client, 'reqCompletedOrders', completed)
    gateway.rows = [listed()]


@pytest.mark.parametrize('section', READS)
def test_only_rows_after_the_last_answer_are_updates(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, section: str
):
    """A second answer replaces the first, and what follows it is a change."""
    _answer_everything(gateway, monkeypatch)
    read, callback, values = READS[section]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        for _ in range(3):
            read(broker)
            broker.check_snapshot()
        getattr(gateway.ib.wrapper, callback)(*values)
        with pytest.raises(SnapshotError, match='snapshot changed'):
            broker.check_snapshot()


def test_all_sections_can_follow_each_other(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """No answer counts as an update of another section, in either order."""
    _answer_everything(gateway, monkeypatch)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        for section in ('completed', 'holdings', 'executions', 'orders', 'positions'):
            READS[section][0](broker)
            broker.check_snapshot()


def test_a_new_answer_settles_only_its_own_section(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
):
    """A fill seen since the last execution list still counts after other reads."""
    _answer_everything(gateway, monkeypatch)
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        broker.executions(wait_seconds=0)
        _, callback, values = READS['executions']
        getattr(gateway.ib.wrapper, callback)(*values)
        for section in ('holdings', 'orders'):
            READS[section][0](broker)
        with pytest.raises(SnapshotError, match='snapshot changed'):
            broker.check_snapshot()
        broker.executions(wait_seconds=0)
        broker.check_snapshot()


@pytest.mark.parametrize('own', [False, True])
def test_requests_for_one_order_list(gateway: Gateway, *, own: bool):
    """Ask twice until the unasked list is known to have come, then once."""
    gateway.rows = [listed() if own else listed(CLIENT + 1)]
    first = 1 if own else 2
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        assert len(broker.open_orders()) == 1
        assert gateway.list.call_count == first
        broker.check_snapshot()
        assert len(broker.open_orders()) == 1
        assert gateway.list.call_count == 2 * first
        broker.check_snapshot()


def test_conflicting_permanent_ids_fail_both_lists(gateway: Gateway):
    """The same API id must not name two distinct orders of this client."""
    gateway.rows = [listed()]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        (own,) = broker.open_orders()
        gateway.rows.append(replace(listed(), permId=99))
        with pytest.raises(BrokerError, match='conflicting'):
            broker.open_orders()
        with pytest.raises(BrokerError, match='conflicting'):
            broker.listed_orders()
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


def test_cancel_list_tolerates_fractional_manual_order(gateway: Gateway):
    """Reconciliation remains strict while the cancel path can reach a held order."""
    gateway.rows = [
        replace(listed(0), orderId=0, permId=78, totalQuantity=D('0.5')),
        listed(),
    ]
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        with pytest.raises(BrokerError, match='whole number'):
            broker.open_orders()
        manual, own = broker.listed_orders()
        with pytest.raises(BrokerError, match='cancel'):
            broker.cancel(manual)
        broker.cancel(own)
        gateway.rows[0].account = ACCOUNT + '1'
        with pytest.raises(BrokerError, match='account'):
            broker.listed_orders()
    gateway.cancel.assert_called_once()
    assert gateway.cancel.call_args.args[0] == 51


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
        assert broker.listed_orders() == []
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
        (own,) = broker.listed_orders()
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


def test_system_errors_and_reconnected_order(gateway: Gateway):
    """Separate session messages and recognize a prior order from its status."""
    with paper_broker(CONNECTION, gateway=gateway.ib) as broker:
        gateway.ib.wrapper.error(-1, 1100, 'lost', '')
        gateway.status(listed(), 'Inactive')
        gateway.ib.wrapper.error(51, 201, 'rejected', '')
        assert broker.system_errors() == (Problem(1100, 'lost'),)
        status, error = broker.events()
        assert status.status == 'Inactive'
        assert error.error == Problem(201, 'rejected')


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
        (row,) = broker.listed_orders()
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
