"""Run the read-only command against the instruction broker simulator."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

lazy import pytest

from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    InstructionBroker,
    OrderEvent,
    Problem,
    Request,
    Stock,
    Timing,
)
from quant_trading.orders.planning import Side
from tests.paper_tests import instructions
from tests.paper_tests.common import Settings
from tests.simulation.instruction_broker import SimulatedInstructions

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
    broker.providers['TEST'] = 'Private test provider'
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
    assert facts['news_providers'] == broker.providers
    missing, sample = facts['stocks']
    assert 'error' in missing
    assert 'error' in sample['FEE_RATE']
    assert sample['236']['shortable_shares'] is None
    assert sample['236']['errors'][0]['message'] == 'private message'
    assert sample['TRADES'][0]['volume'] == '711'
    assert sample['TRADES'][0]['close'] == '2.10'
    assert broker.sent == []
    assert broker.cancelled == []


def test_simulated_session():
    """The runner can inject a lost reply and a held order independently."""
    simulated = SimulatedInstructions([STOCK])
    simulated.responses['quiet'] = []
    simulated.responses['held'] = [
        OrderEvent(
            datetime.now(UTC),
            0,
            0,
            'PreSubmitted',
            'locate',
            error=Problem(404, 'held'),
        )
    ]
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
    assert broker.completed_orders()[0].order_ref == 'held'
