"""Exercise command recovery with ib_async's open-order cache simulated offline."""

import os
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, cast, override

import pytest

from quant_trading.broker.ib import IbBroker
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run.config import load_config
from tests.e2e_tests.scenario import Scene, eastern, rising
from tests.e2e_tests.sim import FileClock, sent_orders
from tests.e2e_tests.test_rebalance import (
    BATCH,
    FRIDAY,
    MONDAY,
    ORDER,
    SATURDAY,
    SHARES,
    open_market,
)
from tests.paper_tests.recovery import replay
from tests.unit_tests.broker.test_ib import (
    CONNECTION,
    OTHER,
    SUMMARY,
    FakeGateway,
    completed_trade,
    fill,
    open_trade,
    position,
    value,
)
from tests.unit_tests.run.test_cli import Screen, simulated

if TYPE_CHECKING:
    from pathlib import Path

    from ib_async import IB

    from quant_trading.run.config import Config
    from quant_trading.run.rebalance import Ports


class Gateway(FakeGateway):
    """The first connection sees the same order open and completed."""

    @override
    def disconnect(self) -> None:
        super().disconnect()
        self.answers.update(self.second)

    def __init__(self, outcome: str) -> None:
        shares = Decimal(SHARES)
        super().__init__(
            reqAllOpenOrders=[open_trade(orderRef=ORDER, totalQuantity=shares)],
            reqCompletedOrders=[completed_trade(orderRef=ORDER, filledQuantity=shares)],
            reqExecutions=[
                fill(
                    orderRef=ORDER,
                    shares=shares,
                    cumQty=shares,
                    time=eastern(MONDAY, '09:30'),
                )
            ],
            reqPositions=[position(str(SHARES))],
        )
        self.second: dict[str, object] = {'reqAllOpenOrders': []}
        if outcome == 'stale again':
            self.second.clear()
        if outcome == 'live':
            self.second['accountSummary'] = [
                value('AccountType', 'LIVE', ''),
                *SUMMARY[1:],
            ]
        if outcome == 'other':
            self.second['managedAccounts'] = [OTHER]
        if outcome == 'missing id':
            self.answers['reqCompletedOrders'] = [completed_trade(permId=0)]


@pytest.mark.parametrize(
    ('outcome', 'connections', 'reads', 'message'),
    [
        ('fresh', 2, 2, 'closed batch'),
        ('stale again', 2, 2, 'seen as open'),
        ('live', 2, 1, 'reads as live'),
        ('other', 2, 1, 'not exactly'),
        ('missing id', 1, 1, 'without a permanent id'),
    ],
)
def test_settle_rechecks_the_connection_before_recovery(
    tmp_path: Path, outcome: str, connections: int, reads: int, message: str
):
    """Only fresh, account-checked evidence may change the submitted order."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    assert scene.approve(BATCH).status == 0
    scene.set_clock(eastern(MONDAY, '12:00'))
    gateway = Gateway(outcome)
    broker = IbBroker(replace(CONNECTION, port=9), gateway=cast('IB', gateway))

    def ports(config: Config, command: str) -> Ports:
        return replace(
            simulated(config, command), broker=broker, clock=FileClock(scene.sim)
        )

    screen = Screen()
    before = os.umask(0o077)
    try:
        status = screen.run(scene.config, ports)
    finally:
        os.umask(before)
    assert message in screen.shown, screen.shown
    assert len(gateway.called('connect')) == connections
    assert len(gateway.called('reqAllOpenOrders')) == reads
    assert len(gateway.called('reqExecutions')) == int(outcome == 'fresh')
    assert not gateway.connected
    assert len(sent_orders(scene.sim)) == 1
    with closing(scene.ledger()) as ledger:
        if outcome == 'fresh':
            assert status == 0
            assert ledger.batch(BATCH).state is BatchState.CLOSED
            assert ledger.order(ORDER).state is OrderState.FILLED
            assert len(ledger.fills(ORDER)) == 1
        else:
            assert status == 1
            assert ledger.batch(BATCH).state is BatchState.SENT
            assert ledger.order(ORDER).state is OrderState.SUBMITTED
            assert ledger.fills(ORDER) == []


def test_replay_retries_stale_records_without_touching_the_original(tmp_path: Path):
    """A stale first read must not prevent the two independent replay settlements."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    assert scene.approve(BATCH).status == 0
    open_market(scene)
    assert scene.run('settle').status == 0
    config = load_config(scene.config)
    original = config.paths.ledger.read_bytes()
    gateway = Gateway('fresh')
    (execution,) = scene.ib.executions
    gateway.answers['reqExecutions'] = [
        fill(
            orderRef=ORDER,
            execId=execution.execution_id,
            time=execution.at,
            price=execution.price,
            shares=Decimal(SHARES),
            cumQty=Decimal(SHARES),
        )
    ]
    broker = IbBroker(replace(CONNECTION, port=9), gateway=cast('IB', gateway))
    replay(config, broker, FileClock(scene.sim))
    assert len(gateway.called('connect')) == 2
    assert len(gateway.called('reqExecutions')) == 2
    assert config.paths.ledger.read_bytes() == original
