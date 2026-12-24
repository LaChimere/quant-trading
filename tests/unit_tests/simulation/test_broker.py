"""The simulated IB behind the `Broker` port (design sections 4.8 and 11)."""

import dataclasses
import inspect
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from quant_trading.broker.ib import IbBroker
from quant_trading.broker.port import (
    AccountSummary,
    Broker,
    BrokerError,
    BrokerExecution,
    BrokerOrder,
)
from quant_trading.data.snapshots import Bar, Series
from quant_trading.orders.planning import Side
from tests.simulation.broker import (
    READS,
    HoursText,
    SimulatedBroker,
    SimulatedIb,
    StateError,
    load,
    save,
)

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[3]
ACCOUNT = 'DU0000001'
SPY = 756733
SUMMARY = AccountSummary(
    'INDIVIDUAL', 'USD', Decimal('100500.25'), Decimal('50250.75'), Decimal('50000.00')
)
ORDER = BrokerOrder(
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
    filled_quantity=None,
)
EXECUTION = BrokerExecution(
    execution_id='0000e0d5.6596b4c1.01.01',
    order_ref='qt-paper-20261211-1-1',
    perm_id=900001,
    order_id=12,
    client_id=17,
    contract_id=SPY,
    side=Side.BUY,
    quantity=3,
    cumulative_quantity=3,
    price=Decimal('512.340000'),
    at=datetime(2026, 12, 14, 14, 30, 1, 250000, tzinfo=UTC),
)
BARS = [
    Bar(date(2026, 12, 10), *(Decimal(p) for p in ('509', '511', '508.5', '510.00'))),
    Bar(date(2026, 12, 11), *(Decimal(p) for p in ('510', '513.5', '509.1', '512.34'))),
]
HOURS = HoursText(
    'US/Eastern',
    '20261212:CLOSED;20261214:0930-20261214:1600',
    '20261212:CLOSED;20261213:2100-20261214:2000',
)


def full_state() -> SimulatedIb:
    """Return a simulated IB with something in every part."""
    return SimulatedIb(
        managed_accounts=[ACCOUNT],
        summary=SUMMARY,
        positions={SPY: 10, 1: 0, 2: -4},
        open_orders=[ORDER],
        completed_orders=[
            dataclasses.replace(ORDER, status='Filled', filled_quantity=3)
        ],
        executions=[EXECUTION],
        bars={(SPY, Series.TRADES): BARS, (SPY, Series.ADJUSTED_LAST): BARS[1:]},
        hours={SPY: HOURS},
    )


def connected(path: Path, state: SimulatedIb | None = None) -> SimulatedBroker:
    """Save a state and return a broker connected to it."""
    save(full_state() if state is None else state, path)
    broker = SimulatedBroker(path, ACCOUNT)
    broker.connect()
    return broker


def test_both_brokers_have_the_ports_reads_with_the_ports_signatures():
    """Both brokers have the port's reads with the port's signatures."""
    reads = {name for name in vars(Broker) if not name.startswith('_')}

    assert reads == READS | {'closed_port', 'connect', 'disconnect'}
    for name in reads:
        port = inspect.signature(getattr(Broker, name))
        assert inspect.signature(getattr(SimulatedBroker, name)) == port, name
        assert inspect.signature(getattr(IbBroker, name)) == port, name


def test_the_state_reads_back_exactly(tmp_path: Path):
    """The state reads back exactly."""
    path = tmp_path / 'ib.json'
    state = full_state()
    state.failing = {'positions'}

    save(state, path)

    assert load(path) == state
    assert str(load(path).executions[0].price) == '512.340000'
    assert [entry.name for entry in tmp_path.iterdir()] == ['ib.json']


def test_every_read_returns_what_the_state_holds(tmp_path: Path):
    """Every read returns what the state holds."""
    broker = connected(tmp_path / 'ib.json')

    assert broker.account_summary() == SUMMARY
    assert broker.positions() == {2: -4, SPY: 10}
    assert broker.open_orders() == [ORDER]
    assert [order.status for order in broker.completed_orders()] == ['Filled']
    assert broker.executions() == [EXECUTION]
    assert broker.daily_bars(SPY, Series.TRADES, years=2) == BARS
    assert broker.daily_bars(SPY, Series.ADJUSTED_LAST, years=2) == BARS[1:]
    hours = broker.trading_hours(SPY)
    assert hours.liquid.closed_days == {date(2026, 12, 12)}
    assert len(hours.trading.spans) == 1


def test_a_summary_without_settled_cash_reads_back(tmp_path: Path):
    """A summary without settled cash reads back."""
    state = full_state()
    state.summary = dataclasses.replace(SUMMARY, settled_cash=None)

    broker = connected(tmp_path / 'ib.json', state)

    assert broker.account_summary().settled_cash is None
    assert load(tmp_path / 'ib.json') == state


def test_a_change_to_the_file_shows_in_the_next_read(tmp_path: Path):
    """A change to the file shows in the next read."""
    path = tmp_path / 'ib.json'
    broker = connected(path)
    state = load(path)
    state.open_orders = []
    state.positions[SPY] = 13

    save(state, path)

    assert broker.open_orders() == []
    assert broker.positions() == {2: -4, SPY: 13}


def test_the_state_outlives_the_process_that_wrote_it(tmp_path: Path):
    """The state outlives the process that wrote it."""
    path = tmp_path / 'ib.json'
    save(full_state(), path)
    script = (
        'import sys; from pathlib import Path; '
        'from tests.simulation.broker import SimulatedBroker; '
        'broker = SimulatedBroker(Path(sys.argv[1]), sys.argv[2]); broker.connect(); '
        'print(broker.positions(), len(broker.open_orders()))'
    )

    result = subprocess.run(  # noqa: S603 - a fixed script and invented values
        [sys.executable, '-c', script, str(path), ACCOUNT],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
    )

    assert result.stdout.strip() == f'{{2: -4, {SPY}: 10}} 1'


@pytest.mark.parametrize('managed', [[], ['DU0000002'], [ACCOUNT, 'DU0000002']])
def test_refuses_an_ib_that_does_not_manage_exactly_the_account(
    tmp_path: Path, managed: list[str]
):
    """Refuses an IB that does not manage exactly the account."""
    path = tmp_path / 'ib.json'
    state = full_state()
    state.managed_accounts = managed
    save(state, path)
    broker = SimulatedBroker(path, ACCOUNT)

    with pytest.raises(BrokerError, match='not exactly the configured one') as raised:
        broker.connect()

    assert 'DU' not in str(raised.value)
    with pytest.raises(BrokerError, match='not connected'):
        broker.positions()


def test_connecting_twice_is_refused_and_disconnecting_ends_the_reads(tmp_path: Path):
    """Connecting twice is refused and disconnecting ends the reads."""
    broker = connected(tmp_path / 'ib.json')

    with pytest.raises(BrokerError, match='already connected'):
        broker.connect()
    broker.disconnect()
    broker.disconnect()

    with pytest.raises(BrokerError, match='not connected'):
        broker.account_summary()


def test_an_ib_that_does_not_answer_the_connection_is_a_broker_error(tmp_path: Path):
    """An IB that does not answer the connection is a broker error."""
    path = tmp_path / 'ib.json'
    state = full_state()
    state.failing = {'connect'}
    save(state, path)

    with pytest.raises(BrokerError):
        SimulatedBroker(path, ACCOUNT).connect()


@pytest.mark.parametrize('read', sorted(READS))
def test_a_read_the_state_marks_as_failing_stops_and_the_others_go_on(
    tmp_path: Path, read: str
):
    """A read the state marks as failing stops and the others go on."""
    state = full_state()
    state.failing = {read}
    broker = connected(tmp_path / 'ib.json', state)
    reads: dict[str, Callable[[], object]] = {
        'account_summary': broker.account_summary,
        'positions': broker.positions,
        'open_orders': broker.open_orders,
        'completed_orders': broker.completed_orders,
        'executions': broker.executions,
        'daily_bars': lambda: broker.daily_bars(SPY, Series.TRADES, years=2),
        'trading_hours': lambda: broker.trading_hours(SPY),
    }

    assert set(reads) == READS
    for name, ask in reads.items():
        if name == read:
            with pytest.raises(BrokerError, match='in time'):
                ask()
        else:
            ask()


def test_an_instrument_the_state_lacks_is_refused_as_ib_refuses_it(tmp_path: Path):
    """An instrument the state lacks is refused as IB refuses it."""
    broker = connected(tmp_path / 'ib.json')

    with pytest.raises(BrokerError, match=f'contract {SPY + 1}'):
        broker.daily_bars(SPY + 1, Series.TRADES, years=2)
    with pytest.raises(BrokerError, match=f'contract {SPY + 1}'):
        broker.trading_hours(SPY + 1)
    for years in (0, 101, 500, True):
        with pytest.raises(ValueError, match='years'):
            broker.daily_bars(SPY, Series.TRADES, years=years)


def test_a_known_instrument_without_a_series_returns_no_bars(tmp_path: Path):
    """A known instrument without a series returns no bars."""
    state = full_state()
    del state.bars[SPY, Series.ADJUSTED_LAST]
    broker = connected(tmp_path / 'ib.json', state)

    with pytest.raises(BrokerError, match='no bars'):
        broker.daily_bars(SPY, Series.ADJUSTED_LAST, years=2)


@pytest.mark.parametrize('name', ['position', 'Positions', 'reqPositions', ''])
def test_a_failing_read_must_be_named_as_a_read(tmp_path: Path, name: str):
    """A failing read must be named as a read."""
    path = tmp_path / 'ib.json'
    state = full_state()
    state.failing = {name}

    with pytest.raises(StateError, match='failing'):
        save(state, path)

    save(full_state(), path)
    kept = json.loads(path.read_text(encoding='utf-8'))
    kept['failing'] = [name]
    path.write_text(json.dumps(kept), encoding='utf-8')
    with pytest.raises(StateError, match='failing'):
        load(path)


@pytest.mark.parametrize(
    ('part', 'name', 'value'),
    [
        ('summary', 'net_liquidation', 100500.25),
        ('summary', 'total_cash', 'NaN'),
        ('summary', 'settled_cash', 'a lot'),
        ('summary', 'currency', 840),
        ('executions', 'price', 512.34),
        ('executions', 'quantity', 3.0),
        ('executions', 'quantity', '3'),
        ('executions', 'cumulative_quantity', True),
        ('executions', 'at', '2026-12-14T14:30:01'),
        ('open_orders', 'quantity', 3.5),
        ('open_orders', 'filled_quantity', '0'),
        ('open_orders', 'perm_id', None),
        ('completed_orders', 'status', None),
    ],
)
def test_a_state_file_with_a_value_of_the_wrong_kind_is_refused(
    tmp_path: Path, part: str, name: str, value: object
):
    """A state file with a value of the wrong kind is refused."""
    path = tmp_path / 'ib.json'
    save(full_state(), path)
    kept = json.loads(path.read_text(encoding='utf-8'))
    record = kept[part] if part == 'summary' else kept[part][0]
    record[name] = value
    path.write_text(json.dumps(kept), encoding='utf-8')

    with pytest.raises(StateError, match=name):
        load(path)


@pytest.mark.parametrize(
    ('part', 'key', 'value'),
    [('positions', str(SPY), 10.0), ('positions', str(SPY), '10')],
)
def test_a_state_file_with_a_position_that_is_not_whole_is_refused(
    tmp_path: Path, part: str, key: str, value: object
):
    """A state file with a position that is not whole is refused."""
    path = tmp_path / 'ib.json'
    save(full_state(), path)
    kept = json.loads(path.read_text(encoding='utf-8'))
    kept[part][key] = value
    path.write_text(json.dumps(kept), encoding='utf-8')

    with pytest.raises(StateError):
        load(path)


def test_a_bar_stored_as_a_number_is_refused(tmp_path: Path):
    """A bar stored as a number is refused."""
    path = tmp_path / 'ib.json'
    save(full_state(), path)
    kept = json.loads(path.read_text(encoding='utf-8'))
    kept['bars'][f'{SPY}/trades'][0]['close'] = 510.0
    path.write_text(json.dumps(kept), encoding='utf-8')

    with pytest.raises(StateError, match='close'):
        load(path)


def test_hours_text_of_another_shape_is_a_broker_error(tmp_path: Path):
    """Hours text of another shape is a broker error."""
    state = full_state()
    state.hours[SPY] = HoursText('US/Eastern', '20261214:0930-1600', 'CLOSED')
    broker = connected(tmp_path / 'ib.json', state)

    with pytest.raises(BrokerError, match='trading hours'):
        broker.trading_hours(SPY)
