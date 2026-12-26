"""Single-order commands through real ib_async and an offline Gateway."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

import pytest
from ib_async import Order, OrderState

from quant_trading.instructions.journal import Journal, locked
from tests.simulation.instructions import ACCOUNT, CONFIG
from tests.simulation.paper_commands import CONTRACT, OPEN, REDUCE, STOCK, Desk

if TYPE_CHECKING:
    from pathlib import Path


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


@pytest.mark.parametrize('accounts', [[], [ACCOUNT + '1'], [ACCOUNT, ACCOUNT + '1']])
def test_handshake(desk: Desk, accounts: list[str]):
    """Reject any other set of managed accounts."""
    desk.accounts = accounts
    desk.run('open', str(desk.path), code=1, reason='configured')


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
    desk.run(*args, code=1, reason=reason)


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
    desk.run('open', str(desk.path), code=1, reason='snapshot changed')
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
