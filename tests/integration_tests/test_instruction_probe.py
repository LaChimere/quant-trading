"""Run the read-only command against the instruction broker simulator."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from quant_trading.broker.port import BrokerError, StaleCompletedOrderError
from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    InstructionBroker,
    OrderEvent,
    Outcome,
    Problem,
    Request,
    SessionError,
    Stock,
    Timing,
)
from quant_trading.orders.planning import Side
from tests.paper_tests import instructions
from tests.paper_tests.common import Settings
from tests.simulation.instruction_broker import SimulatedInstructions, SimulatedReply

if TYPE_CHECKING:
    from pathlib import Path

    from quant_trading.broker.ib import Connection

STOCK = Stock('ZQZX', 'NYSE', 'USD', 718)


def test_probe_records_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """A missing contract or series does not hide other private observations."""
    account = 'DU' + '0' * 6
    settings = Settings('test', 4002, 17, account)
    broker = SimulatedInstructions([STOCK])
    broker.borrow[STOCK] = Availability(2, None, (Problem(354, 'private message'),))
    broker.bars[STOCK, 'TRADES'] = [
        DailyBar(date(2025, 1, 2), None, None, None, Decimal('2.10'), Decimal('711')),
    ]

    def connect(connection: Connection) -> nullcontext[InstructionBroker]:
        assert connection.account == account
        assert connection.port == 4002
        return nullcontext(broker)

    monkeypatch.setattr(instructions, 'RESULTS', tmp_path)
    monkeypatch.setattr(instructions, 'load_settings', lambda: settings)
    monkeypatch.setattr(instructions, 'paper_broker', connect)
    instructions.main(['YQXZ:NASDAQ', 'ZQZX:NYSE'])
    (path,) = tmp_path.glob('*.json')
    output = capsys.readouterr()
    assert output.out == f'Wrote paper_results/{path.name}\n'
    assert output.err == ''
    text = path.read_text(encoding='utf-8')
    assert account not in text
    facts = json.loads(text)
    assert facts['single_paper_account_verified']
    assert facts['account_type'] == 'INDIVIDUAL'
    assert set(facts) == {
        'at',
        'single_paper_account_verified',
        'account_type',
        'stocks',
    }
    assert path.stat().st_mode & 0o077 == 0
    missing, sample = facts['stocks']
    assert 'error' in missing
    assert 'error' in sample['FEE_RATE']
    assert sample['236']['shortable_shares'] is None
    assert sample['236']['errors'][0]['message'] == 'private message'
    assert sample['TRADES'][0]['volume'] == '711'
    assert sample['TRADES'][0]['close'] == '2.10'
    assert broker.sent == []
    assert broker.cancelled == []


@pytest.mark.parametrize('when', ['during', 'after'])
def test_probe_writes_nothing_after_a_session_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
):
    """A fault ends the probe, even one that no single read reports."""
    broker = SimulatedInstructions([STOCK])
    fault = Mock(side_effect=SessionError('paper session invalid'))
    history = Mock()
    monkeypatch.setattr(broker, 'history', history)
    if when == 'during':
        monkeypatch.setattr(broker, 'availability', fault)
    else:
        history.side_effect = BrokerError('no history')
        monkeypatch.setattr(broker, 'check_session', fault)
    with pytest.raises(SessionError):
        instructions.probe(broker, [('ZQZX', 'NYSE')], tmp_path)
    fault.assert_called_once()
    assert history.call_count == (0 if when == 'during' else 2)
    assert not list(tmp_path.iterdir())


def test_simulated_session():
    """The runner can inject a lost reply and a held order independently."""
    simulated = SimulatedInstructions([STOCK])
    simulated.responses['quiet'] = SimulatedReply()
    simulated.responses['held'] = SimulatedReply(
        (
            OrderEvent(
                datetime.now(UTC),
                0,
                0,
                'PreSubmitted',
                'locate',
                error=Problem(404, 'held'),
            ),
        )
    )
    broker: InstructionBroker = simulated
    stock = broker.resolve(STOCK.symbol, STOCK.primary_exchange, STOCK.currency)
    quiet = broker.place(Request(stock, Side.BUY, 7, Timing.CLOSE, 'quiet'))
    assert not quiet.events
    held = broker.place(Request(stock, Side.SELL, 3, Timing.OPEN, 'held'))
    assert held.events[0].error == Problem(404, 'held')
    (order,) = broker.open_orders()
    assert order.why_held == 'locate'
    assert order.order.order_id == held.order_id
    assert broker.cancel(order).events[0].status == 'Cancelled'
    assert not broker.open_orders()
    with pytest.raises(StaleCompletedOrderError):
        broker.completed_orders()
    simulated.reconnect()
    assert broker.completed_orders()[0].order_ref == 'held'


def test_probe_reports_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """The owner can distinguish configuration failures without seeing private data."""
    settings = Settings('test', 7497, 17, 'DU' + '0' * 6)
    monkeypatch.setattr(instructions, 'load_settings', lambda: settings)
    with pytest.raises(SystemExit) as stopped:
        instructions.main(['ZQZX:NYSE'])
    assert stopped.value.code == 1
    error = capsys.readouterr().err
    assert 'port 4002' in error
    assert settings.account not in error


def simulated_request(broker: SimulatedInstructions) -> Request:
    """Qualify a fictional stock for one session."""
    stock = broker.resolve(STOCK.symbol, STOCK.primary_exchange, STOCK.currency)
    return Request(stock, Side.BUY, 3, Timing.OPEN, 'test')


@pytest.mark.parametrize('failure', ['', 'ConnectionError'])
def test_simulated_unacknowledged_arrival(failure: str):
    """A silent order or broken connection can still leave an order at IB."""
    broker = SimulatedInstructions([STOCK])
    request = simulated_request(broker)
    broker.responses['test'] = SimulatedReply(transport_error=failure, arrived=True)
    reply = broker.place(request)
    assert reply.outcome == Outcome.UNKNOWN
    assert reply.transport_error == failure
    with pytest.raises(BrokerError, match='reference'):
        broker.place(request)
    (order,) = broker.open_orders()
    assert order.order.order_ref == 'test'
    broker.pending.append(
        OrderEvent(
            datetime.now(UTC), reply.client_id, reply.order_id, 'PreSubmitted', 'locate'
        )
    )
    assert not broker.events()
    assert broker.wait_events(0)[0].why_held == 'locate'
    assert broker.open_orders()[0].why_held == 'locate'


@pytest.mark.parametrize(
    ('response', 'outcome'),
    [
        (SimulatedReply(), Outcome.UNKNOWN),
        (SimulatedReply(transport_error='ConnectionError'), Outcome.UNKNOWN),
        (
            SimulatedReply(
                (OrderEvent(datetime.now(UTC), 0, 0, error=Problem(10148, 'refused')),)
            ),
            Outcome.REJECTED,
        ),
    ],
)
def test_simulated_cancel_can_fail(response: SimulatedReply, outcome: Outcome):
    """No response, a refusal or a failed transport can leave the order working."""
    broker = SimulatedInstructions([STOCK])
    broker.place(simulated_request(broker))
    broker.cancel_responses['test'] = response
    (listed,) = broker.listed_orders()
    reply = broker.cancel(listed)
    assert reply.outcome == outcome
    assert reply.transport_error == response.transport_error
    assert broker.open_orders()[0].order.order_ref == 'test'


def test_simulated_fill_during_cancel():
    """A fill can beat the cancel and leave a stale completion."""
    broker = SimulatedInstructions([STOCK])
    broker.place(simulated_request(broker))
    broker.cancel_responses['test'] = SimulatedReply(
        (OrderEvent(datetime.now(UTC), 0, 0, 'Filled', filled=Decimal(3)),)
    )
    broker.cancel(broker.listed_orders()[0])
    assert not broker.open_orders()
    with pytest.raises(StaleCompletedOrderError):
        broker.completed_orders()
    broker.reconnect()
    (row,) = broker.completed_orders()
    assert (row.status, row.filled_quantity) == ('Filled', 3)
    broker.stale_completions = True
    with pytest.raises(StaleCompletedOrderError):
        broker.completed_orders()


def test_simulated_account_failure_closes_session():
    """An account check failure ends the session and suppresses the cancel."""
    broker = SimulatedInstructions([STOCK])
    broker.place(simulated_request(broker))
    order = broker.open_orders()[0]
    broker.account_matches = False
    with pytest.raises(BrokerError, match='account'):
        broker.cancel(order)
    broker.account_matches = True
    with pytest.raises(BrokerError, match='connected'):
        broker.open_orders()
    assert not broker.cancelled
    broker.reconnect()
    assert broker.open_orders() == [order]
