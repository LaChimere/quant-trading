"""Single-order commands through real ib_async and an offline Gateway."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

import pytest
from ib_async import Order, OrderState

from quant_trading.instruction_broker.port import SessionFault
from quant_trading.instructions.journal import Journal, encode, locked
from tests.simulation.instructions import ACCOUNT, CONFIG
from tests.simulation.paper_commands import CONTRACT, OPEN, REDUCE, STOCK, Desk

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

LIVE = 'U' + '0' * 7
"""An invented id of the live form."""


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    """Use a fresh config and journal for each case."""
    return Desk(tmp_path, monkeypatch)


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('size', [4, 10])
def test_open_close(desk: Desk, side: str, size: int):
    """Close only the final quantity, on the other side."""
    other = 'sell' if side == 'buy' else 'buy'
    desk.data['open']['side'] = side
    desk.data['close']['side'] = other
    desk.filled(size)
    result = desk.run('close', str(desk.path), writes=1)
    opened, closed = desk.placed
    assert (opened.action, opened.orderType, opened.tif) == (side.upper(), 'MKT', 'OPG')
    assert (closed.action, closed.totalQuantity, closed.orderType, closed.tif) == (
        other.upper(),
        size,
        'MOC',
        'DAY',
    )
    assert result['result'] == 'accepted'
    desk.run('open', str(desk.path), code=1, reason='already attempted')
    desk.run('close', str(desk.path), code=1, reason='already attempted')
    assert desk.connections == 2


def test_overnight_and_repeat_record(desk: Desk):
    """An earlier day's evidence persists, with only one copy of each fill."""
    desk.data['close'].update(session='2026-03-05', send_by='2026-03-05T15:30:00-05:00')
    desk.filled()
    first = desk.run('record', str(desk.path))
    assert first['legs'][0]['fees'] == {'abc': ['0.01', 'USD']}
    second = desk.run('record', str(desk.path))
    assert second['legs'][0]['fills'] == second['legs'][0]['fees'] == {}
    desk.executions.clear()
    desk.completions.clear()
    desk.now += timedelta(days=2)
    desk.run('close', str(desk.path), writes=1)


@pytest.mark.parametrize(
    ('status', 'result', 'code'),
    [
        ('Cancelled', 'cancelled', 0),
        ('PendingCancel', 'requested', 0),
        ('', 'unknown', 3),
    ],
)
def test_cancel(desk: Desk, status: str, result: str, code: int):
    """The library's local cancel is never a broker confirmation."""
    desk.working = [desk.open()]
    desk.reply = status
    assert desk.run('cancel', OPEN, writes=1, code=code)['result'] == result
    assert desk.cancelled == [desk.placed[0].orderId]


def test_status(desk: Desk):
    """Show the whole book, borrow ticks, trades and commissions without trading."""
    desk.filled()
    desk.working = [replace(desk.placed[0], clientId=19, permId=951, orderRef='other')]
    desk.hold = 'locate'
    result = desk.run('status', STOCK)
    assert result['orders'][0]['why_held'] == 'locate'
    assert result['orders'][0]['remaining'] == '10'
    assert result['stocks'][STOCK]['shortable_shares'] == 100
    assert result['positions'] == {'901': 10}
    assert result['executions'][0]['commission_and_fees'] == '0.01'
    assert result['completed'][0]['filled_quantity'] == 10
    assert result['clock_seconds'] == 0
    assert result['stocks'][STOCK]['market_data'] == 'live'
    assert result['stocks'][STOCK]['errors'] == []
    assert desk.data_types == [1]


@pytest.mark.parametrize('halt', [0, 1, 2])
def test_status_without_live_data(desk: Desk, halt: int):
    """Complete a stock from delayed data, name the source and go back to live."""
    desk.subscribed = False
    desk.halt = halt
    result = desk.run('status', STOCK, 'YQXZ:NASDAQ', code=1)
    assert result['incomplete'] == ['YQXZ:NASDAQ']
    assert result['stocks'][STOCK] == {
        'unique': True,
        'common': True,
        'contract_id': 901,
        'primary_exchange': 'NYSE',
        'shortable': 3,
        'shortable_shares': 100,
        'bid': 1,
        'ask': 2,
        'last': 1,
        'close': 1,
        'halted': halt,
        'market_data': 'delayed',
        'errors': [10089, 10167],
    }
    assert desk.data_types == [1, 3, 1]


@pytest.mark.parametrize(
    ('subscribed', 'code'), [(True, 10197), (False, 10197), (True, 10167)]
)
def test_unexpected_quote_error(desk: Desk, subscribed: bool, code: int):  # noqa: FBT001 - parametrized
    """Only the notices that come with delayed data leave a full quote complete."""
    desk.subscribed = subscribed
    desk.warnings = [code]
    result = desk.run('status', STOCK, code=1)
    assert result['incomplete'] == [STOCK]
    assert result['stocks'][STOCK]['close'] == 1
    assert code in result['stocks'][STOCK]['errors']


@pytest.mark.parametrize('fault', ['account', 'type'])
def test_status_stops_at_a_session_fault(desk: Desk, fault: str):
    """End the whole read, not just the stock that saw the fault."""
    desk.subscribed = False

    def fail() -> None:
        wrapper: Any = desk.ib.wrapper
        if fault == 'account':
            wrapper.managedAccounts(LIVE)
            wrapper.managedAccounts(ACCOUNT)
        else:
            wrapper.updateAccountValue('AccountType', 'LIVE', '', ACCOUNT)

    desk.before_quotes.side_effect = fail
    result = desk.run('status', STOCK, 'YQXZ:NASDAQ', code=1)
    assert result['reason'] == 'paper session invalid'
    assert result['session_fault']
    assert 'stocks' not in result
    assert desk.requests == 1
    assert desk.data_types == [1]
    details: Any = desk.ib.reqContractDetails
    details.assert_called_once()


def test_status_stops_when_the_data_type_is_unknown(desk: Desk):
    """Read no further stock after live data could not be restored."""
    desk.subscribed = False

    def switch(kind: int) -> None:
        desk.data_types.append(kind)
        if kind == 1:
            raise TimeoutError

    desk.switch.side_effect = switch
    result = desk.run('status', STOCK, 'YQXZ:NASDAQ', code=1)
    assert result['reason'] == 'paper session invalid'
    assert result['session_fault'] == 'the API connection to the Gateway failed'
    assert desk.requests == 2
    assert desk.data_types == [1, 3, 1]
    details: Any = desk.ib.reqContractDetails
    details.assert_called_once()


def test_status_without_a_halt_value(desk: Desk):
    """Delayed data without a usable halt value leaves the stock incomplete."""
    desk.subscribed = False
    desk.halt = -1
    result = desk.run('status', STOCK, code=1)
    assert result['incomplete'] == [STOCK]
    assert result['stocks'][STOCK]['halted'] is None


def test_ledger_totals_do_not_change_status(desk: Desk):
    """IB's totals by currency leave every value of the report as it is."""
    desk.filled()
    assert desk.totals
    with_totals = desk.run('status', STOCK)
    desk.totals = []
    assert desk.run('status', STOCK) == with_totals


def test_reduce(desk: Desk):
    """Permit a residual reduction even above both dollar limits."""
    desk.positions = {901: 200}
    desk.now = desk.now.replace(hour=10)
    desk.run('reduce', STOCK, 'sell', '150', 'day', 'residual', 'a1', writes=1)
    assert desk.placed[0].totalQuantity == 150
    assert desk.placed[0].orderType == 'MKT'
    desk.run('reduce', STOCK, 'sell', '150', 'close', 'residual', writes=1)
    assert desk.placed[1].orderType == 'MOC'


@pytest.mark.parametrize(
    ('old', 'new', 'reason'),
    [
        ('"paper"', '"live"', 'mode must be paper'),
        ('4002', '4001', 'must be 4002'),
        (ACCOUNT, 'U0000000', 'paper account id'),
        ('1000', '499', 'per-order limit'),
    ],
)
def test_config_blocks_before_connect(desk: Desk, old: str, new: str, reason: str):
    """Only a paper configuration with enough headroom can open."""
    desk.config.write_text(CONFIG.replace(old, new))
    desk.run('open', str(desk.path), code=1, reason=reason)
    assert not desk.connections


@pytest.mark.parametrize(
    ('accounts', 'fault'),
    [
        ([], SessionFault.NO_ACCOUNT),
        ([LIVE], SessionFault.NOT_PAPER),
        ([ACCOUNT, LIVE], SessionFault.NOT_PAPER),
        ([ACCOUNT + '1'], SessionFault.NOT_CONFIGURED),
        ([ACCOUNT, ACCOUNT + '1'], SessionFault.EXTRA_ACCOUNT),
    ],
)
def test_handshake(desk: Desk, accounts: list[str], fault: SessionFault):
    """Reject any other set of managed accounts and say what is wrong with it."""
    desk.accounts = accounts
    for args in (('open', str(desk.path)), ('status',)):
        result = desk.run(*args, code=1, reason='not exactly the configured one')
        assert result['session_fault'] == fault
        assert LIVE not in str(result)


@pytest.mark.parametrize('accounts', [[], [ACCOUNT]])
def test_unanswered_handshake(desk: Desk, accounts: list[str]):
    """Keep the timeout's reason, and add that no account came if that was seen."""
    desk.accounts = accounts
    desk.unanswered = True
    result = desk.run('status', code=1, reason='cannot connect to IB (TimeoutError)')
    assert result.get('session_fault') == (
        None if accounts else SessionFault.NO_ACCOUNT
    )


@pytest.mark.parametrize(
    ('kind', 'fault'),
    [
        ('LIVE', SessionFault.TYPE_LIVE),
        (' ', SessionFault.TYPE_MISSING),
        (None, SessionFault.TYPE_MISSING),
    ],
)
@pytest.mark.parametrize('recheck', [False, True])
def test_account_type_fault(
    desk: Desk, kind: str | None, fault: SessionFault, *, recheck: bool
):
    """Tell a live account type from a missing one, blank or without a row."""

    def change(_wrapper: Any) -> None:
        desk.kind = kind

    if recheck:
        desk.inject.side_effect = change
    else:
        desk.kind = kind
    result = desk.run('open', str(desk.path), code=1)
    assert desk.inject.call_count == recheck
    assert result == {
        'result': 'not_sent',
        'reason': 'IB reports a missing or live account type',
        'new_journal': True,
        'session_fault': fault,
    }


def test_missing_type_keeps_an_earlier_fault(desk: Desk):
    """A missing row does not hide what the program saw before it."""

    def change(wrapper: Any) -> None:
        desk.kind = None
        wrapper.error(-1, 1100, ACCOUNT, '')

    desk.inject.side_effect = change
    reason = 'missing or live account type'
    result = desk.run('open', str(desk.path), code=1, reason=reason)
    desk.inject.assert_called_once()
    assert result['session_fault'] == SessionFault.SERVER_LOST


FAULTS: list[tuple[SessionFault, str, tuple[Any, ...]]] = [
    (SessionFault.NO_ACCOUNT, 'managedAccounts', ('',)),
    (SessionFault.NOT_PAPER, 'managedAccounts', (f'{ACCOUNT},{LIVE}',)),
    (SessionFault.NOT_CONFIGURED, 'managedAccounts', (f'{ACCOUNT}1',)),
    (SessionFault.EXTRA_ACCOUNT, 'managedAccounts', (f'{ACCOUNT},{ACCOUNT}1',)),
    (SessionFault.UNNAMED_RECORD, 'updateAccountValue', ('Other', '0', 'USD', '')),
    (SessionFault.OTHER_RECORD, 'updateAccountValue', ('Other', '0', 'USD', LIVE)),
    (SessionFault.TYPE_MISSING, 'updateAccountValue', ('AccountType', '', '', ACCOUNT)),
    (
        SessionFault.TYPE_LIVE,
        'updateAccountValue',
        ('AccountType', 'LIVE', '', ACCOUNT),
    ),
    (SessionFault.SERVER_LOST, 'error', (-1, 1100, ACCOUNT, '')),
    (SessionFault.SERVER_LOST, 'error', (-1, 2110, ACCOUNT, '')),
    (SessionFault.SERVER_RESTORED, 'error', (-1, 1101, ACCOUNT, '')),
    (SessionFault.SERVER_RESTORED, 'error', (-1, 1102, ACCOUNT, '')),
    (SessionFault.API_ERROR, 'error', (-1, 502, ACCOUNT, '')),
    (SessionFault.API_ERROR, 'error', (-1, 504, ACCOUNT, '')),
    (SessionFault.API_ERROR, 'error', (-1, 507, ACCOUNT, '')),
    (SessionFault.API_ERROR, 'error', (-1, 509, ACCOUNT, '')),
    (SessionFault.API_ERROR, 'error', (-1, 1300, ACCOUNT, '')),
    (SessionFault.CLOSED, 'closed', ()),
]


def test_fault_phrases():
    """The operator reads these phrases. Each fault has its own, and a case below."""
    assert {fault.name: fault.value for fault in SessionFault} == {
        'NO_ACCOUNT': 'the Gateway reports no account',
        'NOT_PAPER': 'the session has an account that is not a paper account',
        'NOT_CONFIGURED': 'the configured account is not in this session',
        'EXTRA_ACCOUNT': 'the session has more than the configured account',
        'UNNAMED_RECORD': 'IB sent a record that names no account',
        'OTHER_RECORD': (
            'IB sent a record that names something other than the configured account'
        ),
        'TYPE_MISSING': 'IB reports no account type',
        'TYPE_LIVE': 'IB reports a live account type',
        'SERVER_LOST': 'the Gateway reported that it lost its connection to IB',
        'SERVER_RESTORED': (
            'the Gateway reported that its connection to IB was restored'
        ),
        'API_ERROR': 'the API connection to the Gateway failed',
        'CLOSED': 'the API connection to the Gateway closed',
    }
    assert {fault for fault, _, _ in FAULTS} == set(SessionFault)


@pytest.mark.parametrize(('fault', 'callback', 'values'), FAULTS)
def test_session_fault(
    desk: Desk, fault: SessionFault, callback: str, values: tuple[Any, ...]
):
    """Name the first cause beside the unchanged reason, without an account id."""

    def end_session() -> None:
        wrapper: Any = desk.ib.wrapper
        if callback != 'closed':
            getattr(wrapper, callback)(*values)
        # A disconnect that follows is an effect and must not hide the cause.
        wrapper.ib.disconnectedEvent.emit()

    desk.before_end.side_effect = end_session
    result = desk.run('status', code=1)
    desk.before_end.assert_called_once()
    assert result == {
        'result': 'not_sent',
        'reason': 'paper session invalid',
        'new_journal': True,
        'leg_consumed': False,
        'session_fault': fault,
    }
    assert ACCOUNT not in str(result)
    assert LIVE not in str(result)


def test_dropped_read_has_no_session_fault(desk: Desk):
    """The field is optional: a read that fails keeps only its own reason."""

    def drop() -> None:
        wrapper: Any = desk.ib.wrapper
        wrapper.error(-1, 1100, ACCOUNT, '')
        raise ConnectionError

    desk.before_end.side_effect = drop
    result = desk.run('open', str(desk.path), code=1)
    desk.before_end.assert_called_once()
    assert result == {
        'result': 'not_sent',
        'reason': 'IB read failed (ConnectionError)',
        'new_journal': True,
    }


@pytest.mark.parametrize(
    ('status', 'hold', 'result'),
    [
        ('', None, 'held'),
        ('Submitted', '', 'accepted'),
        ('PreSubmitted', '', 'accepted'),
        ('PreSubmitted', 'locate', 'held'),
        ('PendingSubmit', '', 'unknown'),
    ],
)
def test_working_order_after_404(
    desk: Desk, status: str, hold: str | None, result: str
):
    """Only an explicitly empty hold reason ends the hold that error 404 reports."""
    desk.reply = ''

    def report(wrapper: Any) -> None:
        order = desk.placed[-1]
        wrapper.error(order.orderId, 404, 'locate', '')
        wrapper.openOrder(
            order.orderId, CONTRACT, order, OrderState(status='Submitted')
        )
        if hold is not None:
            desk.hold = hold
            desk.status(order, status)

    desk.after.side_effect = report
    code = 3 if result == 'unknown' else 0
    assert desk.run('open', str(desk.path), code=code, writes=1)['result'] == result
    desk.after.assert_called_once()


def test_session_fault_after_dispatch(desk: Desk):
    """Show the cause of an unknown result, and keep the journal's rows as they were."""

    def lose(wrapper: Any) -> None:
        wrapper.error(-1, 1100, ACCOUNT, '')

    desk.after.side_effect = lose
    result = desk.run('open', str(desk.path), code=3, writes=1)
    desk.after.assert_called_once()
    assert result['result'] == 'unknown'
    assert result['session_fault'] == SessionFault.SERVER_LOST
    assert 'session_fault' not in desk.journal.read_text()


@pytest.mark.parametrize(
    ('change', 'reason'),
    [
        ('early', 'before opening window'),
        ('late', 'outside leg window'),
        ('skew', 'clock skew'),
        ('held', 'existing position'),
        ('working', 'working order on contract'),
        ('value', 'total limit'),
        ('count', 'position limit'),
        ('unknown', 'unidentified pending order'),
        ('ambiguous', 'expected one stock'),
        ('fund', 'stockType'),
        ('live', 'live account'),
        ('over', 'max_notional'),
        ('calendar', 'not a session'),
    ],
)
def test_open_refusals(desk: Desk, change: str, reason: str):
    """Verify every opening gate and the exact refusal, including symbol aliases."""
    if change == 'early':
        desk.now -= timedelta(minutes=6)
    if change == 'late':
        desk.now = desk.now.replace(minute=20)
    if change == 'skew':
        desk.skew = timedelta(seconds=4)
    if change == 'held':
        desk.positions = {901: 1}
    if change in {'working', 'unknown'}:
        desk.working = [
            Order(
                account=ACCOUNT,
                clientId=18,
                orderId=45,
                permId=80,
                action='BUY',
                totalQuantity=Decimal(1),
            )
        ]
        if change == 'unknown':
            desk.details[0].contract = replace(CONTRACT, conId=902)
    if change == 'value':
        desk.positions = {902: 41}
    if change == 'count':
        desk.positions = {902: 1, 903: 1, 904: 1}
    _change_input(desk, change)
    desk.run('open', str(desk.path), code=1, reason=reason)


def _change_input(desk: Desk, change: str) -> None:
    if change == 'ambiguous':
        desk.details *= 2
    if change == 'fund':
        desk.details[0].stockType = 'ETF'
    if change == 'live':
        desk.kind = 'LIVE'
    if change == 'over':
        desk.data['max_notional'] = '499'
    if change == 'calendar':
        desk.data['reference_day'] = '2026-03-01'


@pytest.mark.parametrize('source', ['orders', 'fills', 'completed'])
def test_old_reference(desk: Desk, source: str):
    """Any one list suffices to prove reference reuse."""
    desk.filled()
    desk.data['id'] = 'b2'
    desk.path = desk.path.with_name('b2.json')
    desk.now = desk.now.replace(hour=9)
    desk.positions.clear()
    desk.details[0].contract = replace(CONTRACT, conId=902)
    ref = 'pi-b2-open'
    if source == 'orders':
        desk.working = [replace(desk.placed[0], orderRef=ref)]
        desk.completions.clear()
    if source == 'fills':
        desk.executions[0].orderRef = ref
    if source == 'completed':
        desk.completions[0][0].orderRef = ref
    desk.run('open', str(desk.path), code=1, reason='reference already used')


def test_limits(desk: Desk):
    """Count a known pending opening order and exempt only configured contracts."""
    desk.working = [desk.open()]
    desk.data['id'] = 'b2'
    desk.path = desk.path.with_name('b2.json')
    desk.details[0].contract = replace(CONTRACT, conId=902)
    desk.positions = {903: 31}
    desk.run('open', str(desk.path), code=1, reason='total limit')
    desk.positions = {903: 1, 904: 1}
    desk.run('open', str(desk.path), code=1, reason='position limit')
    desk.config.write_text('base_contracts = [903,904]\n' + CONFIG)
    desk.run('open', str(desk.path), writes=1)


@pytest.mark.parametrize(
    ('change', 'reason'),
    [
        ('wrong day', 'outside leg window'),
        ('late', 'outside leg window'),
        ('missing', 'unconfirmed opening fill'),
        ('working', 'working order on contract'),
        ('short', 'position mismatch'),
        ('long', 'position mismatch'),
        ('reversed', 'position mismatch'),
        ('changed', 'changed instruction'),
        ('alias', 'opening contract mismatch'),
        ('other', 'working order on contract'),
        ('unrecorded', 'missing opening record'),
    ],
)
def test_close_refusals(desk: Desk, change: str, reason: str):
    """Require a finished opening and exactly its signed position."""
    if change == 'unrecorded':
        desk.data['close'].update(
            session='2026-03-05', send_by='2026-03-05T15:30:00-05:00'
        )
    desk.filled()
    if change == 'wrong day':
        desk.now += timedelta(days=1)
    if change == 'late':
        desk.now = desk.now.replace(hour=15, minute=30)
    desk.now += timedelta(days=2 * int(change == 'unrecorded'))
    if change == 'missing':
        desk.completions.clear()
        desk.executions.clear()
    if change == 'working':
        desk.working = [desk.placed[0]]
        desk.completions.clear()
        desk.executions.clear()
    if change == 'other':
        desk.working = [
            replace(desk.placed[0], clientId=18, permId=555, orderRef='other')
        ]
    if change in {'short', 'long', 'reversed'}:
        desk.positions[901] = {'short': 9, 'long': 11, 'reversed': -10}[change]
    if change == 'alias':
        desk.details[0].contract = replace(CONTRACT, conId=902)
    if change == 'changed':
        desk.data['reference_price'] = '51'
    desk.run('close', str(desk.path), code=1, reason=reason)


@pytest.mark.parametrize(
    'fault', ['terminals', 'cumulative', 'total', 'status', 'id', 'repeat', 'too many']
)
def test_conflict_persists(desk: Desk, fault: str):
    """Keep every raw terminal and execution, including contradictory duplicates."""
    desk.filled(4)
    order = desk.completions[0][0]
    if fault == 'terminals':
        desk.completions.append(
            (replace(order, filledQuantity=Decimal(0)), 'Cancelled')
        )
    if fault == 'cumulative':
        desk.executions[0].cumQty = Decimal(8)
    if fault == 'total':
        order.filledQuantity = Decimal(5)
    if fault == 'status':
        desk.completions.append((order, 'Filled'))
    if fault == 'id':
        order.permId += 1
    if fault == 'repeat':
        desk.executions.append(replace(desk.executions[0], shares=Decimal(1)))
    if fault == 'too many':
        desk.executions.clear()
        order.filledQuantity = Decimal(11)
    desk.run('close', str(desk.path), code=1, reason='conflicting fills')
    assert desk.run('record', str(desk.path), code=1)['legs'][0]['conflict']
    desk.completions.clear()
    desk.executions.clear()
    desk.run('close', str(desk.path), code=1, reason='recorded conflict')


@pytest.mark.parametrize(
    ('position', 'hour', 'minute', 'timing', 'reason'),
    [
        (0, 10, 0, 'day', 'no position'),
        (-4, 10, 0, 'day', 'wrong reduction side'),
        (3, 10, 0, 'day', 'reduction too large'),
        (4, 9, 29, 'day', 'outside reduction window'),
        (4, 16, 0, 'day', 'outside reduction window'),
        (4, 15, 40, 'close', 'outside reduction window'),
    ],
)
def test_reduce_refusals(
    desk: Desk, position: int, hour: int, minute: int, timing: str, reason: str
):
    """Never reverse the position or queue an order for another day."""
    desk.positions = {901: position}
    desk.now = desk.now.replace(hour=hour, minute=minute)
    desk.run(*REDUCE[:4], timing, 'residual', code=1, reason=reason)


@pytest.mark.parametrize(
    'field',
    [
        'clientId',
        'orderId',
        'permId',
        'action',
        'orderRef',
        'totalQuantity',
        'missing',
        'duplicate',
    ],
)
def test_cancel_identity(desk: Desk, field: str):
    """Require one exact match to the local submission."""
    row = desk.open()
    changes: dict[str, Any] = {
        'clientId': 12,
        'orderId': 45,
        'permId': 500,
        'action': 'SELL',
        'orderRef': 'other',
        'totalQuantity': Decimal(11),
    }
    if field in changes:
        desk.working = [replace(row, **{field: changes[field]})]
    if field == 'duplicate':
        desk.working = [row, replace(row, orderId=55)]
    reason = (
        'no unique'
        if field in {'permId', 'missing', 'duplicate'}
        else 'identity mismatch'
    )
    desk.run('cancel', OPEN, code=1, reason=reason)


@pytest.mark.parametrize(
    ('action', 'result', 'code'),
    [
        ('refused', 'rejected', 0),
        ('', 'unknown', 3),
        ('held', 'held', 0),
        ('lost', 'unknown', 3),
    ],
)
def test_reply(desk: Desk, action: str, result: str, code: int):
    """Distinguish rejection, hold, silence and loss after a broker reply."""
    if action == 'held':
        desk.hold = 'locate'
    elif action == 'lost':
        desk.after.side_effect = disconnect
    else:
        desk.reply = action
    answer = desk.run('open', str(desk.path), code=code, writes=1)
    assert answer['result'] == result
    if action == 'refused':
        assert answer['events'][0]['code'] == 201
    if not action:
        desk.run('cancel', OPEN, code=1, reason='missing permanent')
    desk.run('open', str(desk.path), code=1, reason='already attempted')


def _inject(desk: Desk, change: str, wrapper: Any) -> None:
    if change == 'position':
        wrapper.position(ACCOUNT, CONTRACT, Decimal(0), Decimal(50))
    if change == 'order':
        wrapper.openOrder(
            90,
            CONTRACT,
            Order(account=ACCOUNT, clientId=919, permId=91),
            OrderState(status='Submitted'),
        )
    if change == 'account':
        wrapper.accountSummary(555, ACCOUNT + '1', 'AccountType', 'INDIVIDUAL', '')
    if change == 'value':
        wrapper.updateAccountValue('Other', '0', 'USD', ACCOUNT + '1')
    if change == 'lost':
        disconnect(wrapper)
    if change == 'disconnect':
        wrapper.ib.disconnectedEvent.emit()
    if change == 'execution':
        from ib_async import Execution

        wrapper.execDetails(
            -1, CONTRACT, Execution(acctNumber=ACCOUNT, execId='late', time=desk.now)
        )


def disconnect(wrapper: Any) -> None:
    """Lose the connection on a non-system request number."""
    wrapper.error(77, 1100, 'lost', '')


@pytest.mark.parametrize('command', ['open', 'close', 'reduce', 'cancel'])
@pytest.mark.parametrize(
    'change',
    ['position', 'order', 'account', 'value', 'lost', 'disconnect', 'execution'],
)
def test_final_read(desk: Desk, command: str, change: str):
    """Inject after all lists finish, inside the last account check."""
    if command == 'close':
        desk.filled()
    if command == 'cancel':
        desk.working = [desk.open()]
    if command == 'reduce':
        desk.positions = {901: 4}
        desk.now = desk.now.replace(hour=10)
    desk.inject.reset_mock()
    desk.inject.side_effect = partial(_inject, desk, change)
    args = (
        REDUCE
        if command == 'reduce'
        else (command, OPEN if command == 'cancel' else str(desk.path))
    )
    reason = (
        'snapshot changed'
        if change in {'position', 'order', 'execution'}
        else 'session invalid'
    )
    result = desk.run(*args, code=1, reason=reason)
    desk.inject.assert_called_once()
    assert ('session_fault' in result) == (reason == 'session invalid')


def _select(desk: Desk, instruction_id: str, contract_id: int) -> None:
    """Use another instruction, for another stock, from here on."""
    desk.data['id'] = instruction_id
    desk.path = desk.path.with_name(f'{instruction_id}.json')
    desk.details[0].contract = replace(CONTRACT, conId=contract_id)


def _work(desk: Desk, contract_id: int) -> None:
    """Keep the last order working, as an auction order is until its auction."""
    order = desk.placed[-1]
    desk.contracts[order.permId] = replace(CONTRACT, conId=contract_id)
    desk.working.append(order)


def _beside_own_orders(desk: Desk, case: str) -> tuple[str, ...]:
    """Leave orders of this client working. Return the next command to send."""
    if case == 'close':
        desk.filled()
        _select(desk, 'b2', 902)
        desk.now = desk.now.replace(hour=9)
        order = desk.open()
        desk.now = desk.now.replace(hour=10)
        desk.contracts[order.permId] = replace(CONTRACT, conId=902)
        desk.positions[902] = 10
        desk.completions.append((replace(order, filledQuantity=Decimal(10)), 'Filled'))
        desk.executions.append(
            replace(
                desk.executions[0],
                execId='xyz',
                orderId=order.orderId,
                permId=order.permId,
                orderRef=order.orderRef,
            )
        )
        desk.run('close', str(desk.path), writes=1)
        _work(desk, 902)
        _select(desk, 'a1', 901)
        return 'close', str(desk.path)
    _select(desk, 'b2', 902)
    desk.open()
    _work(desk, 902)
    if case == 'cancel':
        desk.reply = 'Cancelled'
        return 'cancel', 'pi-b2-open'
    if case == 'reduce':
        _select(desk, 'a1', 901)
        desk.positions = {901: 10}
        desk.now = desk.now.replace(hour=10)
        return REDUCE
    if case == 'open beside two':
        _select(desk, 'c3', 903)
        desk.open()
        _work(desk, 903)
    _select(desk, 'a1', 901)
    return 'open', str(desk.path)


CASES = ['open', 'open beside two', 'close', 'reduce', 'cancel']


@pytest.mark.parametrize('case', CASES)
def test_send_beside_own_orders(desk: Desk, case: str):
    """Orders of this client that only wait for their auction block no command."""
    args = _beside_own_orders(desk, case)
    waiting = [order.orderId for order in desk.working]
    placed = len(desk.placed)
    result = desk.run(*args, writes=1)
    desk.unasked.assert_called()
    if case == 'cancel':
        assert result['result'] == 'cancelled'
        assert desk.cancelled == waiting
        return
    assert result['result'] == 'accepted'
    assert not desk.cancelled
    (order,) = desk.placed[placed:]
    special: dict[str, tuple[Any, ...]] = {
        'close': ('SELL', 10, 'MOC', 'DAY', 'pi-a1-close'),
        'reduce': ('SELL', 4, 'MKT', 'DAY', result['ref']),
    }
    expected = special.get(case, ('BUY', 10, 'MKT', 'OPG', OPEN))
    assert (
        order.action,
        order.totalQuantity,
        order.orderType,
        order.tif,
        order.orderRef,
    ) == expected


@pytest.mark.parametrize('case', CASES)
@pytest.mark.parametrize(
    'change', ['status', 'filled', 'position', 'order', 'execution']
)
@pytest.mark.parametrize('when', ['with the end marker', 'at the account check'])
def test_change_beside_own_orders(desk: Desk, case: str, change: str, when: str):
    """Refuse a change after the list, then send the same command without one."""
    args = _beside_own_orders(desk, case)

    def update(_wrapper: Any = None) -> None:
        if change == 'status':
            desk.status(desk.working[0], 'PreSubmitted')
        elif change == 'filled':
            desk.status(desk.working[0], 'Filled', 10)
        else:
            _inject(desk, change, desk.ib.wrapper)

    def answer() -> None:
        desk.answer()
        update()

    reason = 'snapshot changed'
    if when == 'with the end marker':
        # The orders are read before and after the positions.
        desk.answers = [desk.answer, answer]
        if change in {'filled', 'order'}:
            # The list itself shows these two. Other checks can refuse first.
            reason = ''
    else:
        desk.inject.side_effect = update
    desk.run(*args, code=1, reason=reason)
    assert not desk.answers
    desk.inject.side_effect = None
    desk.run(*args, writes=1)


@pytest.mark.parametrize('case', CASES)
@pytest.mark.parametrize(
    'arrival',
    [
        'before the answer',
        'with the answer',
        'within the answer',
        'after both answers',
    ],
)
def test_late_unasked_list(desk: Desk, case: str, arrival: str):
    """The unasked list's marker never stands for the answer to a request."""
    args = _beside_own_orders(desk, case)
    other = Order(
        account=ACCOUNT,
        clientId=18,
        orderId=45,
        permId=80,
        action='BUY',
        totalQuantity=Decimal(1),
    )
    desk.contracts[80] = CONTRACT
    own = list(desk.working)

    def end() -> None:
        desk.ib.wrapper.openOrderEnd()

    def both() -> None:
        first, second = desk.push, desk.answer
        if arrival == 'after both answers':
            first, second = second, first
        first()
        second()

    def mixed() -> None:
        # The other client's row comes first, then the unasked list ends.
        desk.rows([*desk.working[len(own) :], *own])
        end()

    def rest() -> None:
        desk.rows(own)
        end()

    scripts: dict[str, list[Callable[[], None]]] = {
        'before the answer': [desk.push, desk.answer],
        'with the answer': [both],
        'within the answer': [mixed, rest],
        'after both answers': [desk.answer, both],
    }
    last = arrival == 'after both answers'
    desk.unasked.side_effect = None
    if case != 'cancel':
        # The unasked list lacks this order. The command must still see it.
        desk.working.append(other)
        desk.answers = scripts[arrival].copy()
        reason = 'snapshot changed' if last else 'working order on contract'
        desk.run(*args, code=1, reason=reason)
        assert not desk.answers
        desk.working.remove(other)
    desk.answers = scripts[arrival].copy()
    if last:
        desk.run(*args, code=1, reason='snapshot changed')
        assert not desk.answers
        desk.unasked.side_effect = desk.push
    desk.run(*args, writes=1)
    assert not desk.answers


def test_second_answer_after_a_late_unasked_list(desk: Desk):
    """Rows of the answer still due are refused, although nothing has changed."""
    args = _beside_own_orders(desk, 'open')
    desk.unasked.side_effect = None
    desk.answers = [desk.push, desk.answer]

    def answer(_wrapper: Any) -> None:
        desk.answer()

    desk.inject.reset_mock()
    desk.inject.side_effect = answer
    desk.run(*args, code=1, reason='snapshot changed')
    desk.inject.assert_called_once()
    desk.inject.side_effect = None
    desk.unasked.side_effect = desk.push
    desk.run(*args, writes=1)


def _selling(desk: Desk, command: str) -> tuple[str, ...]:
    """Leave one own order working that changes what the command relies on."""
    if command == 'open':
        return _beside_own_orders(desk, 'open')
    desk.filled()
    sell = (*REDUCE[:3], '10', *REDUCE[4:])
    desk.run(*sell, writes=1)
    _work(desk, 901)
    return sell if command == 'reduce' else ('close', str(desk.path))


def _refused(desk: Desk, args: tuple[str, ...], reason: str) -> None:
    """Send nothing and leave the journal as it was."""
    journal = desk.journal.read_bytes()
    desk.run(*args, code=1, reason=reason)
    assert desk.journal.read_bytes() == journal
    assert not desk.answers


STAGES = [
    'in the first list',
    'between two answers',
    'in the positions',
    'after the positions',
    'in the last list',
]


def _during(desk: Desk, stage: str, change: Callable[[], None]) -> None:
    """Let something happen while the next command reads."""

    def first() -> None:
        desk.answer()
        change()

    def last() -> None:
        desk.rows(desk.working)
        change()
        desk.ib.wrapper.openOrderEnd()

    if stage == 'in the positions':
        desk.in_positions.side_effect = change
    elif stage == 'after the positions':
        desk.after_positions.side_effect = change
    elif stage == 'in the first list':
        desk.before_end.side_effect = change
    elif stage == 'between two answers':
        desk.unasked.side_effect = None
        desk.answers = [first, desk.answer]
    else:
        desk.answers = [desk.answer, last]


@pytest.mark.parametrize('command', ['open', 'close', 'reduce'])
@pytest.mark.parametrize('stage', STAGES)
@pytest.mark.parametrize('end', ['Filled', 'Cancelled'])
def test_fill_missing_from_the_positions(
    desk: Desk, command: str, stage: str, end: str
):
    """Refuse positions that lack a fill which an order status reports."""
    args = _selling(desk, command)
    order = desk.working[0]

    def fill() -> None:
        desk.working.clear()
        desk.status(order, end, 10 if end == 'Filled' else 3)

    _during(desk, stage, fill)
    _refused(desk, args, 'snapshot changed')


@pytest.mark.parametrize('command', ['open', 'close', 'reduce'])
@pytest.mark.parametrize('stage', ['in the positions', 'after the positions'])
def test_order_gone_without_a_status(desk: Desk, command: str, stage: str):
    """IB does not report every fill with a status. The order only disappears."""
    args = _selling(desk, command)
    _during(desk, stage, desk.working.clear)
    _refused(desk, args, 'snapshot changed')


@pytest.mark.parametrize('source', ['completed', 'executions'])
def test_known_fill_reported_again(desk: Desk, source: str):
    """A fill read before the positions is no news, whichever list had it."""
    desk.filled()
    if source == 'completed':
        desk.executions.clear()
    else:
        desk.completions.clear()
    order = desk.placed[0]
    _during(desk, 'after the positions', partial(desk.status, order, 'Filled', 10))
    desk.run('close', str(desk.path), writes=1)


@pytest.mark.parametrize('stage', STAGES)
def test_cancel_without_a_fill(desk: Desk, stage: str):
    """An order that ended without any fill leaves the positions valid."""
    args = _selling(desk, 'reduce')
    order = desk.working[0]

    def end() -> None:
        desk.working.clear()
        desk.status(order, 'Cancelled')

    _during(desk, stage, end)
    desk.run(*args, writes=1)


@pytest.mark.parametrize('case', CASES)
@pytest.mark.parametrize('late', [False, True])
def test_unchanged_partial_fill(desk: Desk, case: str, *, late: bool):
    """A fill from before the command is in the positions and stops nothing."""
    args = _beside_own_orders(desk, case)
    desk.part = 3
    if late:
        desk.unasked.side_effect = None
        desk.answers = [desk.push, desk.answer]
    desk.run(*args, writes=1)
    assert not desk.answers


@pytest.mark.parametrize('end', ['Filled', 'Cancelled'])
@pytest.mark.parametrize('replay', ['late unasked list', 'answer'])
@pytest.mark.parametrize('command', ['cancel', 'record'])
def test_old_row_after_the_end(desk: Desk, end: str, replay: str, command: str):
    """An older working row cannot bring a finished order back."""
    ref = _unanswered(desk, 'open')
    args = ('record', str(desk.path))
    if command == 'cancel':
        desk.run(*args, code=1)
        args = ('cancel', ref)
    order = desk.working[0]

    def finish() -> None:
        desk.status(order, end, 10 if end == 'Filled' else 0)

    def first() -> None:
        desk.answer()
        finish()

    if replay == 'answer':
        # The order ended after the unasked list and before the answer.
        def connect() -> None:
            desk.push()
            finish()

        desk.unasked.side_effect = connect
    else:
        desk.unasked.side_effect = None
        desk.answers = [first, desk.push]
    _refused(desk, args, 'snapshot changed')
    assert not desk.cancelled


@pytest.mark.parametrize('stage', ['after the positions', 'in the first list'])
def test_only_a_working_status(desk: Desk, stage: str):
    """A status that no list confirms is a doubt, although nothing has ended.

    The order traded 3 shares and left without a list row or a final status.
    """
    args = _selling(desk, 'reduce')
    order = desk.working[0]
    desk.unasked.side_effect = None

    def trade() -> None:
        desk.working.clear()
        desk.status(order, 'Submitted', 3)

    def first() -> None:
        trade()
        desk.answer()

    if stage == 'after the positions':
        desk.after_positions.side_effect = trade
    else:
        desk.answers = [first, desk.answer]
    _refused(desk, args, 'snapshot changed')


@pytest.mark.parametrize('together', [False, True])
def test_unasked_row_without_an_answer(desk: Desk, *, together: bool):
    """A list without the order outweighs an older row that still has it."""
    args = _beside_own_orders(desk, 'cancel')
    desk.unasked.side_effect = None

    def first() -> None:
        desk.push()
        desk.working.clear()
        if together:
            desk.answer()

    desk.answers = [first] if together else [first, desk.answer]
    _refused(desk, args, 'no unique working order')
    assert not desk.cancelled


@pytest.mark.parametrize('first', ['on connecting', 'after connecting'])
def test_two_unasked_lists(desk: Desk, first: str):
    """The second read shows another client's order that two lists had hidden."""
    args = _beside_own_orders(desk, 'open')
    other = replace(desk.working[0], clientId=18, permId=80, orderRef='other')
    desk.contracts[80] = CONTRACT
    desk.working.append(other)
    desk.answers = [desk.push]
    if first == 'after connecting':
        desk.unasked.side_effect = None
        desk.answers.append(desk.push)
    _refused(desk, args, 'snapshot changed')


@pytest.mark.parametrize('answer', ['late', 'later'])
def test_old_answer_after_two_unasked_lists(desk: Desk, answer: str):
    """Known gap: two unasked lists let an answer from before a change pass as new.

    The markers name no request. The first read takes the unasked lists for its
    answer, and the second read takes the first answer for its own. The command
    refuses if the real second answer comes before it sends (`late`). It cancels
    an order that is gone if that comes after (`later`).
    """
    args = _beside_own_orders(desk, 'cancel')
    old = list(desk.working)

    def first_answer() -> None:
        desk.rows(old)
        desk.ib.wrapper.openOrderEnd()

    def second_answer(_wrapper: Any) -> None:
        desk.answer()

    desk.after_positions.side_effect = desk.working.clear
    desk.answers = [desk.push, first_answer]
    if answer == 'late':
        desk.inject.side_effect = second_answer
        _refused(desk, args, 'snapshot changed')
        return
    desk.run(*args, code=3, writes=1)
    assert desk.cancelled == [old[0].orderId]


@pytest.mark.parametrize('source', ['none', 'live', 'late unasked list'])
def test_other_row_in_the_last_read(desk: Desk, source: str):
    """Known gap: a cancel can go to an order that filled during the last read.

    A row that is no part of the answer arrives before the empty answer ends. No
    fill or final status arrives before sending. A row names no request, so this
    one passes for a part of the answer. Without it the command refuses.
    """
    args = _beside_own_orders(desk, 'cancel')
    (order,) = desk.working

    def end(_wrapper: Any = None) -> None:
        desk.ib.wrapper.openOrderEnd()

    def last_answer() -> None:
        if source == 'live':
            # The Gateway sends no status and no quantity with it.
            state = OrderState(status=desk.listed)
            contract = desk.contracts[order.permId]
            desk.ib.wrapper.openOrder(order.orderId, contract, order, state)
        elif source == 'late unasked list':
            desk.rows([order])
        desk.working.clear()
        end()

    desk.answers = [desk.answer, last_answer]
    if source == 'late unasked list':
        # Until that list has ended, each read takes two requests. Its own end
        # comes after the read, and by then it looks like the one allowed marker.
        desk.inject.reset_mock()
        desk.inject.side_effect = end
        desk.unasked.side_effect = None
        desk.answers = [desk.answer] * 3 + [last_answer]
    if source == 'none':
        _refused(desk, args, 'no unique working order')
        return
    desk.run(*args, code=3, writes=1)
    assert desk.cancelled == [order.orderId]


@pytest.mark.parametrize('when', ['on connecting', 'before sending'])
def test_too_many_end_markers(desk: Desk, when: str):
    """More markers than one unasked list explains disprove the count."""

    def end(_wrapper: Any = None) -> None:
        desk.ib.wrapper.openOrderEnd()

    def twice() -> None:
        end()
        end()

    if when == 'on connecting':
        desk.unasked.side_effect = twice
    else:
        desk.unasked.side_effect = end
        desk.inject.side_effect = end
    desk.run('open', str(desk.path), code=1, reason='snapshot changed')
    desk.inject.side_effect = None
    desk.unasked.side_effect = end
    desk.run('open', str(desk.path), writes=1)


def _unanswered(desk: Desk, action: str) -> str:
    """Send a leg that IB takes without a callback. Return its reference."""
    if action == 'close':
        desk.filled()
    desk.reply = ''
    answer = desk.run(action, str(desk.path), writes=1, code=3)
    assert (answer['result'], answer['events'], answer['perm_id']) == ('unknown', [], 0)
    desk.listed = 'PendingSubmit'
    _work(desk, 901)
    return answer['ref']


def _records(desk: Desk) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in desk.journal.read_text().splitlines()]
    return [row for row in rows if row['event'] == 'record']


@pytest.mark.parametrize('action', ['open', 'close'])
@pytest.mark.parametrize('beside', [False, True])
@pytest.mark.parametrize('late', [False, True])
def test_record_beside_own_orders(desk: Desk, action: str, *, beside: bool, late: bool):
    """Save the permanent id of a leg that works after an unknown reply."""
    if beside:
        _select(desk, 'b2', 902)
        desk.open()
        _work(desk, 902)
        _select(desk, 'a1', 901)
    ref = _unanswered(desk, action)
    order = desk.placed[-1]
    if late:
        desk.unasked.side_effect = None
        desk.answers = [desk.push, desk.answer]
    # Exit 1 says that the working leg has no confirmed quantity yet.
    result = desk.run('record', str(desk.path), code=1)
    assert not desk.answers
    assert result['result'] == 'record'
    *earlier, leg = result['legs']
    assert (leg['ref'], leg['perm_id'], leg['perm_source']) == (
        ref,
        order.permId,
        'working',
    )
    assert not leg['conflict']
    assert leg['confirmed'] is None
    assert [row['confirmed'] for row in earlier] == [10] * (action == 'close')
    assert _records(desk)[-1]['perm_id'] == order.permId
    desk.unasked.side_effect = desk.push
    desk.reply = 'Cancelled'
    assert desk.run('cancel', ref, writes=1)['result'] == 'cancelled'
    assert desk.cancelled == [order.orderId]


@pytest.mark.parametrize('change', ['status', 'order', 'execution', 'completed'])
@pytest.mark.parametrize('when', ['with the end marker', 'at the clock check'])
def test_record_refuses_a_change(desk: Desk, change: str, when: str):
    """Record nothing from lists that changed, then record without the change."""
    _unanswered(desk, 'close')
    own = desk.working[0]
    other = replace(own, clientId=18, orderId=45, permId=80, orderRef='other')

    def update() -> None:
        wrapper: Any = desk.ib.wrapper
        if change == 'status':
            desk.status(own, 'PreSubmitted')
        elif change == 'order':
            wrapper.openOrder(45, CONTRACT, other, OrderState(status='Submitted'))
        elif change == 'completed':
            wrapper.completedOrder(CONTRACT, other, OrderState(status='Cancelled'))
        else:
            _inject(desk, change, wrapper)

    def answer() -> None:
        desk.answer()
        update()

    def clock(_zone: object) -> Any:
        update()
        return desk.now

    unchanged = desk.clock.now.side_effect
    if when == 'with the end marker':
        desk.answers = [answer]
    else:
        desk.clock.now.side_effect = clock
    desk.run('record', str(desk.path), code=1, reason='snapshot changed')
    assert not desk.answers
    assert not _records(desk)
    desk.clock.now.side_effect = unchanged
    result = desk.run('record', str(desk.path), code=1)
    assert result['legs'][-1]['perm_source'] == 'working'


def test_status_beside_a_late_unasked_list(desk: Desk):
    """Show another client's order even if the unasked list ends the first request."""
    _beside_own_orders(desk, 'open')
    desk.working.append(replace(desk.working[0], clientId=18, permId=80, orderRef='x'))
    expected = desk.run('status')
    assert len(expected['orders']) == 2
    desk.unasked.side_effect = None
    desk.answers = [desk.push, desk.answer]
    assert desk.run('status') == expected
    assert not desk.answers


@pytest.mark.parametrize('action', ['open', 'close'])
@pytest.mark.parametrize('when', ['before', 'after'])
def test_interrupted_attempt(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, action: str, when: str
):
    """A synced intent survives an interruption on either side of the call."""
    if action == 'close':
        desk.filled()
    append = Journal.append

    def crash(self: Journal, row: dict[str, Any]) -> None:
        if when == 'after' and row['event'] == 'reply':
            raise KeyboardInterrupt
        append(self, row)
        if when == 'before' and row['event'] == 'prepare':
            raise KeyboardInterrupt

    monkeypatch.setattr(Journal, 'append', crash)
    desk.run(action, str(desk.path), code=3, writes=int(when == 'after'))
    desk.run(action, str(desk.path), code=1, reason='leg already attempted')


def test_disk_failure_and_lock(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    """Refuse before connecting under contention, before submission on sync failure."""
    with locked(desk.journal.parent, ACCOUNT):
        desk.run('open', str(desk.path), code=1, reason='already running')
    assert not desk.connections
    import os

    saved = os.fsync

    def failing(number: int) -> None:
        if 'prepare' in desk.journal.read_text():
            raise OSError
        saved(number)

    monkeypatch.setattr(os, 'fsync', failing)
    desk.run('open', str(desk.path), code=1, reason='journal failure')
    monkeypatch.setattr(os, 'fsync', saved)
    desk.run('open', str(desk.path), code=1, reason='already attempted')


@pytest.mark.parametrize(
    'args',
    [
        ('open', '', 'open', 'a1'),
        ('open', 'a1', 'a1'),
        ('status', STOCK, STOCK),
        ('record', ' '),
        ('close', '--config', 'hello'),
        ('cancel', ''),
        ('reduce', STOCK, 'buy', '2', 'day', ''),
        ('reduce', STOCK, 'buy', '0', 'day', 'test'),
        ('reduce', STOCK, 'buy', '3', 'open', 'test'),
        ('reduce', STOCK, 'sell', '1', 'day', 'test', 'a1', 'a1'),
        ('--config', ACCOUNT, 'status'),
    ],
)
def test_usage(desk: Desk, args: tuple[str, ...]):
    """Reject duplicates and empty values before even opening a journal."""
    desk.run(*args, code=2)
    assert not desk.connections
    assert not desk.journal.exists()


def test_private_and_partial(desk: Desk):
    """Untrusted fields cannot leak other accounts through stdout or disk."""
    desk.filled()
    foreign = 'DUX0000000'
    desk.fees = foreign
    desk.details.clear()
    status = desk.run('status', STOCK, code=1)
    assert 'commissions' in status['incomplete']
    assert status['stocks'][STOCK]['unique'] is False
    record = desk.run('record', str(desk.path), code=1)
    assert foreign not in json.dumps([status, record])
    assert foreign not in desk.journal.read_text()
    desk.run(
        'reduce',
        STOCK,
        'sell',
        '1',
        'day',
        foreign,
        code=1,
        reason='expected one stock',
    )


def test_status_failures_are_not_empty(desk: Desk):
    """Distinguish an unreadable position list from a successful empty book."""
    desk.positions[0] = 1
    result = desk.run('status', code=1)
    assert result['positions'] is None
    assert result['incomplete'] == ['positions']
    assert result['orders'] == []
    desk.run('open', str(desk.path), code=1, reason='contract')


def test_same_contract_with_another_symbol(desk: Desk):
    """Changing the display symbol cannot bypass a conId collision."""
    order = desk.open()
    desk.data.update(id='b2', symbol='YQZX')
    desk.path = desk.path.with_name('b2.json')
    desk.details[0].contract = replace(CONTRACT, symbol='YQZX')
    desk.working = [order]
    desk.run('open', str(desk.path), code=1, reason='working order on contract')
    desk.positions = {901: 4}
    desk.run(
        'reduce', 'YQZX:NYSE', *REDUCE[2:], code=1, reason='working order on contract'
    )
    desk.working.clear()
    desk.run('open', str(desk.path), code=1, reason='existing position')


def test_cancel_other_contract(desk: Desk):
    """A matching permanent number is insufficient."""
    desk.run('cancel', OPEN, code=1, reason='unknown order')
    desk.working = [desk.open()]
    desk.working_contract = replace(CONTRACT, conId=902)
    desk.run('cancel', OPEN, code=1, reason='identity mismatch')


def test_reverse_auction_pair(desk: Desk):
    """Open at a close, record that day, then close at the next open."""
    desk.data['open'].update(auction='close', send_by='2026-03-03T15:30:00-05:00')
    desk.data['close'].update(
        auction='open', session='2026-03-04', send_by='2026-03-04T09:20:00-05:00'
    )
    desk.filled()
    assert desk.placed[0].orderType == 'MOC'
    desk.run('record', str(desk.path))
    desk.now = desk.now.replace(day=4, hour=9)
    desk.executions.clear()
    desk.completions.clear()
    desk.run('close', str(desk.path), writes=1)
    assert desk.placed[-1].tif == 'OPG'


def test_status_disagrees(desk: Desk):
    """The opening order's third source must agree even without a working row."""
    desk.filled()
    desk.before_end.side_effect = partial(desk.status, desk.placed[0], 'Filled', 9)
    desk.run('close', str(desk.path), code=1, reason='conflicting fills')


def test_old_execution_changes(desk: Desk):
    """A later record cannot replace confirmed fills, even with the same total."""
    desk.filled()
    desk.run('record', str(desk.path))
    desk.executions[0].execId = 'changed'
    result = desk.run('record', str(desk.path), code=1)
    assert result['legs'][0]['conflict']
    desk.run('close', str(desk.path), code=1, reason='recorded conflict')


def test_late_hold_and_foreign_reply(desk: Desk):
    """Wait for a delayed locate notice and refuse a foreign row after cancel."""

    def delayed(_timeout: float = 0, **_args: object) -> bool:
        desk.status(desk.placed[0], 'PreSubmitted')
        desk.ib.wrapper.error(desk.placed[0].orderId, 404, 'locate', '')
        return False

    desk.wait.side_effect = delayed
    answer = desk.run('open', str(desk.path), writes=1)
    assert answer['result'] == 'held'
    assert answer['events'][-1]['code'] == 404
    desk.wait.side_effect = None
    desk.working = [desk.placed[0]]
    desk.reply = 'Cancelled'
    desk.after.side_effect = partial(_inject, desk, 'account')
    assert desk.run('cancel', OPEN, writes=1, code=3)['result'] == 'unknown'


@pytest.mark.parametrize(('day', 'hour', 'minute'), [(27, 12, 40), (28, 11, 0)])
def test_short_session_and_weekend(desk: Desk, day: int, hour: int, minute: int):
    """Respect the calendar on the day after Thanksgiving and on Saturday."""
    desk.now = desk.now.replace(month=11, day=day, hour=hour, minute=minute)
    desk.positions = {901: -10}
    desk.run(
        'reduce',
        STOCK,
        'buy',
        '4',
        'close',
        'residual',
        code=1,
        reason='outside reduction window',
    )


def test_both_legs_and_late_commission(desk: Desk):
    """Keep both sides and attach a late fee without duplicating a fill."""
    desk.filled()
    desk.run('close', str(desk.path), writes=1)
    order = desk.placed[-1]
    desk.completions.append((replace(order, filledQuantity=Decimal(10)), 'Filled'))
    desk.executions.append(
        replace(
            desk.executions[0],
            execId='xyz',
            orderRef=order.orderRef,
            orderId=order.orderId,
            permId=order.permId,
            side='SLD',
        )
    )
    desk.fees = ''
    result = desk.run('record', str(desk.path), code=1)
    assert result['missing_fees']
    assert [row['confirmed'] for row in result['legs']] == [10, 10]
    desk.fees = 'USD'
    result = desk.run('record', str(desk.path))
    assert all(not row['fills'] and row['fees'] for row in result['legs'])


def test_unusable_journal(desk: Desk):
    """Refuse a truncated file and a torn final line without modifying either."""
    desk.journal.parent.mkdir()
    for raw in (b'', b'{"event":"prepare"'):
        desk.journal.write_bytes(raw)
        desk.run('open', str(desk.path), code=1, reason='journal')
        assert desk.journal.read_bytes() == raw
    assert not desk.connections


def test_during_sync(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    """A callback at the last guard consumes the attempt but sends nothing."""
    append = Journal.append

    def changed(self: Journal, row: dict[str, Any]) -> None:
        append(self, row)
        if row['event'] == 'prepare':
            desk.ib.wrapper.position(ACCOUNT, CONTRACT, Decimal(1), Decimal(50))

    monkeypatch.setattr(Journal, 'append', changed)
    result = desk.run('open', str(desk.path), code=1, reason='snapshot changed')
    assert result['leg_consumed'] is True
    desk.run('open', str(desk.path), code=1, reason='already attempted')


def test_no_opening(desk: Desk):
    """A position alone never establishes an opening execution."""
    desk.positions = {901: 10}
    desk.run('close', str(desk.path), code=1, reason='missing opening attempt')
    desk.run('record', str(desk.path), code=1, reason='missing opening attempt')
    assert not desk.connections


def test_bad_reduction_and_private_reason(desk: Desk):
    """Require one stock even to reduce and keep the operator's account private."""
    desk.now = desk.now.replace(hour=10)
    desk.positions = {901: 4}
    desk.details *= 2
    desk.run(*REDUCE, code=1, reason='expected one stock')
    desk.details.pop()
    desk.run(*REDUCE[:-1], ACCOUNT.lower(), writes=1)
    assert '[private]' in desk.journal.read_text()


def test_no_partial_evidence(desk: Desk):
    """A missing cumulative amount cannot prove the size of a cancelled order."""
    desk.filled(4)
    desk.executions.clear()
    desk.completions[0][0].filledQuantity = None
    desk.run('close', str(desk.path), code=1, reason='unconfirmed opening fill')


def test_terminal_in_last_list(desk: Desk):
    """A reference remains used even when the working list omits a terminal row."""

    def terminal() -> None:
        row = Order(account=ACCOUNT, clientId=20, orderId=90, permId=92, orderRef=OPEN)
        desk.ib.wrapper.openOrder(90, CONTRACT, row, OrderState(status='Filled'))

    desk.before_end.side_effect = terminal
    desk.run('open', str(desk.path), code=1, reason='reference already used')


def test_unlisted_active_status(desk: Desk):
    """A working status for the opening id prevents an apparent close."""
    desk.filled()
    desk.before_end.side_effect = partial(desk.status, desk.placed[0], 'Submitted', 10)
    desk.run('close', str(desk.path), code=1, reason='opening still working')


def test_reply_write_failure(desk: Desk, monkeypatch: pytest.MonkeyPatch):
    """A storage failure after dispatch cannot produce a not-sent result."""
    append = Journal.append

    def failing(self: Journal, row: dict[str, Any]) -> None:
        if row['event'] == 'reply':
            raise OSError
        append(self, row)

    monkeypatch.setattr(Journal, 'append', failing)
    assert desk.run('open', str(desk.path), code=3, writes=1)['result'] == 'unknown'
    desk.run('open', str(desk.path), code=1, reason='already attempted')


@pytest.mark.parametrize(
    ('last', 'code', 'expected'),
    [
        ('Cancelled', 202, 'cancelled'),
        ('Cancelled', None, 'cancelled'),
        ('ApiCancelled', None, 'cancelled'),
        ('Inactive', 387, 'inactive'),
        ('Inactive', 201, 'rejected'),
        ('Submitted', 201, 'rejected'),
    ],
)
def test_last_placement_status(desk: Desk, last: str, code: int | None, expected: str):
    """A provisional acknowledgement cannot hide the final broker response."""
    desk.reply = 'PreSubmitted'

    def change(wrapper: Any) -> None:
        order = desk.placed[-1]
        if code:
            wrapper.error(order.orderId, code, 'test', '')
        desk.status(order, last)

    desk.after.side_effect = change
    result = desk.run('open', str(desk.path), writes=1)
    assert result['result'] == expected
    assert result['events'][-1]['status'] == last
    assert json.loads(desk.journal.read_text().splitlines()[-1])['result'] == expected


def test_locate_released(desk: Desk):
    """A later explicit empty hold reason supersedes the locate message."""
    desk.reply = 'PreSubmitted'
    desk.hold = 'locate'

    def release(wrapper: Any) -> None:
        wrapper.error(desk.placed[-1].orderId, 404, 'locate', '')
        desk.hold = ''
        desk.status(desk.placed[-1], 'Submitted')

    desk.after.side_effect = release
    assert desk.run('open', str(desk.path), writes=1)['result'] == 'accepted'


def test_fill_beats_cancel(desk: Desk):
    """Report the fill even after an acknowledgement of the cancel request."""
    desk.working = [desk.open()]
    desk.reply = 'PendingCancel'

    def fill(_wrapper: Any) -> None:
        desk.status(desk.placed[-1], 'Filled', 10)

    desk.after.side_effect = fill
    assert desk.run('cancel', OPEN, writes=1)['result'] == 'filled'


@pytest.mark.parametrize(
    'reason', ['bad\x1binput', 'bad\ninput', 'bad\x7finput', 'bad\x85input']
)
def test_control_in_reason(desk: Desk, reason: str):
    """Reject control characters before creating a journal or connecting."""
    desk.run(*REDUCE[:-1], reason, code=2)
    assert not desk.connections
    assert not desk.journal.exists()


def test_broker_controls_and_accounts(desk: Desk):
    """Escape broker control text only after redaction. The next command can read it."""
    desk.hold = 'locate\x1b\n\x85 DUZ1234567'
    result = desk.run('open', str(desk.path), writes=1)
    assert result['new_journal']
    assert result['events'][0]['why_held'] == 'locate\x1b\n\x85 [private]'
    assert not desk.run('status')['new_journal']
    assert all(json.loads(line) for line in desk.journal.read_text().splitlines())


@pytest.mark.parametrize('key', ['aug3-x', 'jul07'])
def test_short_digits_in_id(desk: Desk, key: str):
    """Ordinary instruction ids survive redaction and can be cancelled."""
    desk.data['id'] = key
    desk.path = desk.path.with_name(key + '.json')
    desk.working = [desk.open()]
    desk.reply = 'Cancelled'
    desk.run('cancel', f'pi-{key}-open', writes=1)


def test_configured_short_id_is_always_redacted(desk: Desk):
    """The configured account takes precedence over the general length rule."""
    desk.config.write_text(CONFIG.replace(ACCOUNT, 'DU01'))
    desk.data['id'] = 'du01'
    desk.path = desk.path.with_name('du01.json')
    desk.run('open', str(desk.path), code=1, reason='private instruction id')
    assert not desk.connections

    assert json.loads(encode({'nested': ['du01 and u123456']}, 'DU01')) == {
        'nested': ['[private] and [private]']
    }


@pytest.mark.parametrize('status', ['Inactive', 'Unrecognized'])
@pytest.mark.parametrize('size', [0, 4])
def test_unconfirmed_completion(desk: Desk, status: str, size: int):
    """A nonterminal completion is uncertain, not a durable contradiction."""
    desk.filled(size)
    order, _ = desk.completions[0]
    desk.completions = [(order, status)]
    if not size:
        desk.executions.clear()
    row = desk.run('record', str(desk.path), code=1)['legs'][0]
    assert not row['conflict']
    assert row['confirmed'] is None
    assert not row['terminal']
    if size:
        desk.run('close', str(desk.path), code=1, reason='unconfirmed opening fill')
        desk.completions = [(order, 'Cancelled')]
        desk.run('close', str(desk.path), writes=1)


@pytest.mark.parametrize(
    ('counts', 'bad'), [([4, 7], False), ([7, 4], True), ([4, 11], True)]
)
def test_inflight_counts(desk: Desk, counts: list[int], *, bad: bool):
    """Increasing working totals can temporarily exceed the execution list."""
    desk.filled(4)
    desk.completions.clear()

    def progress() -> None:
        for count in counts:
            desk.status(desk.placed[0], 'Submitted', count)

    desk.before_end.side_effect = progress
    row = desk.run('record', str(desk.path), code=1)['legs'][0]
    assert row['confirmed'] is None
    assert row['conflict'] is bad


def test_progress_cannot_exceed_later_terminal(desk: Desk):
    """A later terminal cannot reduce an already observed cumulative quantity."""
    desk.filled(4)
    completed = desk.completions
    desk.completions = []
    desk.before_end.side_effect = partial(desk.status, desk.placed[0], 'Submitted', 7)
    assert not desk.run('record', str(desk.path), code=1)['legs'][0]['conflict']
    desk.before_end.side_effect = None
    desk.completions = completed
    assert desk.run('record', str(desk.path), code=1)['legs'][0]['conflict']


@pytest.mark.parametrize('action', ['open', 'close'])
def test_record_recovers_working_id(desk: Desk, action: str):
    """Recover exactly one working permanent id and cancel only on a new call."""
    if action == 'close':
        desk.filled()
    desk.reply = ''
    answer = desk.run(action, str(desk.path), writes=1, code=3)
    ref = answer['ref']
    desk.working = [desk.placed[-1]]
    desk.run('cancel', ref, code=1, reason='missing permanent id')
    row = desk.run('record', str(desk.path), code=1)['legs'][-1]
    assert row['perm_id'] == desk.working[0].permId
    assert row['perm_source'] == 'working'
    assert row['confirmed'] is None
    desk.reply = 'Cancelled'
    assert desk.run('cancel', ref, writes=1)['result'] == 'cancelled'


@pytest.mark.parametrize(
    'fault',
    [
        'missing',
        'duplicate',
        'orderId',
        'clientId',
        'orderRef',
        'contract',
        'action',
        'totalQuantity',
        'permId',
    ],
)
def test_record_rejects_ambiguous_identity(desk: Desk, fault: str):
    """A near match cannot supply a permanent id for cancel."""
    desk.reply = ''
    desk.run('open', str(desk.path), writes=1, code=3)
    order = desk.placed[-1]
    fields: dict[str, Any] = {
        'orderId': 555,
        'clientId': 19,
        'orderRef': 'other',
        'action': 'SELL',
        'totalQuantity': Decimal(8),
        'permId': 0,
    }
    desk.working = [order]
    if fault in fields:
        desk.working = [replace(order, **{fault: fields[fault]})]
    if fault == 'contract':
        desk.working_contract = replace(CONTRACT, conId=902)
    if fault == 'missing':
        desk.working.clear()
    if fault == 'duplicate':
        desk.working.append(replace(order, orderId=99, permId=456))
    row = desk.run('record', str(desk.path), code=1)['legs'][0]
    assert row['perm_id'] == 0
    assert row['perm_source'] in {
        'not listed',
        'working order mismatch',
        'ambiguous working orders',
    }
    desk.run('cancel', OPEN, code=1, reason='missing permanent id')


def test_linked_reduction(desk: Desk):
    """Record today's linked reduction, its fee and the opening separately."""
    desk.filled()
    desk.run(*REDUCE, 'a1', writes=1)
    order = desk.placed[-1]
    desk.executions.append(
        replace(
            desk.executions[0],
            execId='reduced',
            orderRef=order.orderRef,
            orderId=order.orderId,
            permId=order.permId,
            side='SLD',
            shares=Decimal(4),
            cumQty=Decimal(4),
        )
    )
    answer = desk.run('record', str(desk.path))
    assert [entry['confirmed'] for entry in answer['legs']] == [10, 4]
    row = answer['legs'][-1]
    assert row['ref'] == order.orderRef
    assert row['fills']['reduced']['quantity'] == 4
    assert row['fees']['reduced'] == ['0.01', 'USD']
    assert not desk.run('record', str(desk.path))['legs'][-1]['fills']


def test_latest_execution_revision(desk: Desk):
    """Count the highest numeric version once across records and out-of-order reports."""
    desk.filled()
    fill = desk.executions[0]
    fill.execId = 'example.01.9'
    desk.run('record', str(desk.path))
    new = replace(fill, execId='example.01.10', price=Decimal(52))
    desk.executions.insert(0, new)
    row = desk.run('record', str(desk.path))['legs'][0]
    assert row['confirmed'] == 10
    assert list(row['fills']) == list(row['fees']) == [new.execId]
    assert row['fills'][new.execId]['price'] == '52'
    assert len(desk.run('status')['executions']) == 1
    assert not desk.run('record', str(desk.path))['legs'][0]['fills']
    desk.run('close', str(desk.path), writes=1)


def test_foreign_journal(desk: Desk):
    """Opening another account's journal must stop before connection."""
    with locked(desk.journal.parent, ACCOUNT + '1'):
        pass
    desk.run('open', str(desk.path), code=1, reason='wrong journal')
    assert not desk.connections


def test_wrong_instruction_folder(desk: Desk):
    """Even a valid file with the right name must come from the configured folder."""
    desk.path = desk.path.parent.parent / desk.path.name
    desk.run('open', str(desk.path), code=1, reason='wrong instruction folder')
    assert not desk.connections


def test_record_from_wrong_day(desk: Desk):
    """An overnight close needs the opening session's own fill evidence."""
    desk.data['close'].update(session='2026-03-05', send_by='2026-03-05T15:30:00-05:00')
    desk.filled()
    with locked(desk.journal.parent, ACCOUNT) as journal:
        journal.append(
            {
                'event': 'record',
                'ref': OPEN,
                'day': '2026-03-04',
                'confirmed': 10,
                'conflict': False,
            }
        )
    desk.now += timedelta(days=2)
    desk.completions.clear()
    desk.executions.clear()
    desk.run('close', str(desk.path), code=1, reason='missing opening record')


def test_different_terminals_with_equal_totals(desk: Desk):
    """A filled and a cancelled terminal disagree even with the same share count."""
    desk.filled()
    desk.completions.append((replace(desk.completions[0][0]), 'Cancelled'))
    desk.run('close', str(desk.path), code=1, reason='conflicting fills')
    assert desk.run('record', str(desk.path), code=1)['legs'][0]['conflict']


def test_total_equality(desk: Desk):
    """Existing cost plus the proposed reference amount can equal the limit."""
    desk.positions = {902: 40}
    desk.open()


@pytest.mark.parametrize('lost', [502, 504, 507, 509, 1101, 1102, 1300, 2110])
def test_loss_codes(desk: Desk, lost: int):
    """A connectivity error invalidates the session with any request number."""

    def interrupt(wrapper: Any) -> None:
        wrapper.error(0, lost, 'lost', '')

    desk.inject.side_effect = interrupt
    desk.run('open', str(desk.path), code=1, reason='session invalid')
    desk.inject.assert_called_once()


def test_not_before_is_inclusive(desk: Desk):
    """Allow submission at the first second of the window."""
    desk.now = desk.now.replace(minute=0)
    desk.open()


@pytest.mark.parametrize(('second', 'writes'), [(29, 1), (30, 0)])
def test_day_reduction_cutoff(desk: Desk, second: int, writes: int):
    """Stop exactly thirty seconds before the close."""
    desk.now = desk.now.replace(hour=15, minute=59, second=second)
    desk.positions = {901: 5}
    desk.run(
        *REDUCE,
        code=1 - writes,
        writes=writes,
        reason='' if writes else 'outside reduction window',
    )


def test_base_contract_refused_even_when_flat(desk: Desk):
    """An instruction cannot open a position exempt from future limits."""
    desk.config.write_text('base_contracts = [901]\n' + CONFIG)
    desk.run('open', str(desk.path), code=1, reason='base contract')


def test_base_working_order_exempt(desk: Desk):
    """An unrelated order on a base contract does not consume a slot."""
    desk.config.write_text('base_contracts = [902]\n' + CONFIG)
    desk.working_contract = replace(CONTRACT, conId=902)
    desk.working = [
        Order(
            account=ACCOUNT,
            clientId=22,
            orderId=90,
            permId=99,
            action='BUY',
            totalQuantity=Decimal(1),
        )
    ]
    desk.open()


@pytest.mark.parametrize('code', [387, 203, 10052])
def test_error_without_status(desk: Desk, code: int):
    """Keep the broker code available when no conclusive status follows."""
    desk.reply = ''

    def report(wrapper: Any) -> None:
        wrapper.error(desk.placed[-1].orderId, code, 'declined', '')

    desk.after.side_effect = report
    result = desk.run('open', str(desk.path), writes=1, code=3)
    assert result['result'] == 'unknown'
    assert result['events'][0]['code'] == code


def test_only_linked_reductions_are_recorded(desk: Desk):
    """The operator can associate an unscheduled reduction without an opening attempt."""
    desk.positions = {901: 8}
    desk.now = desk.now.replace(hour=10)
    desk.run(*REDUCE, 'a1', writes=1)
    desk.run(*REDUCE, writes=1)
    desk.run(*REDUCE, 'b2', writes=1)
    desk.completions = [
        (replace(row, filledQuantity=Decimal(4)), 'Filled') for row in desk.placed
    ]
    result = desk.run('record', str(desk.path))
    assert [row['ref'] for row in result['legs']] == [desk.placed[0].orderRef]


def test_progress_then_final(desk: Desk):
    """A proven terminal can follow intermediate totals during the same read."""
    desk.filled()

    def progress() -> None:
        desk.status(desk.placed[0], 'Submitted', 4)
        desk.status(desk.placed[0], 'Submitted', 7)
        desk.status(desk.placed[0], 'Filled', 10)

    desk.before_end.side_effect = progress
    row = desk.run('record', str(desk.path))['legs'][0]
    assert row['confirmed'] == 10
    assert not row['conflict']
    desk.run('close', str(desk.path), writes=1)
