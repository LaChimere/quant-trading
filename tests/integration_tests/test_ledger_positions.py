"""Positions derived from a real ledger file."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from quant_trading.ledger.reconcile import ledger_positions
from quant_trading.ledger.store import (
    MARKET_ON_OPEN,
    Adjustment,
    AdjustmentSource,
    Ledger,
    NewBatch,
    NewOrder,
    OrderUpdate,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import BatchState, OrderState, Source

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
SPY, QQQ = 756733, 320227571
NOW = datetime(2026, 6, 12, 22, 0, tzinfo=UTC)


def test_positions_agree_with_a_real_ledger(tmp_path: Path):
    """The ledger's own listings feed the comparison."""
    ledger = Ledger.create(tmp_path / 'ledger.sqlite')
    ledger.record_adjustment(
        Adjustment(
            ACCOUNT,
            NOW,
            AdjustmentSource.OWNER,
            'opening position',
            QQQ,
            5,
            'statement',
        )
    )
    ledger.create_batch(
        NewBatch(
            batch_id='b1',
            account=ACCOUNT,
            manual=False,
            evaluation_day=date(2026, 6, 12),
            fill_session=date(2026, 6, 15),
            cutoff=datetime(2026, 6, 15, 13, 28, tzinfo=UTC),
            capital=Decimal(5000),
            config_version=1,
            config_hash='c0ffee',
            snapshots=(),
            targets=(),
            orders=(
                NewOrder('b1-1', Order(SPY, Side.BUY, 10), MARKET_ON_OPEN),
                NewOrder('b1-2', Order(QQQ, Side.SELL, 5), MARKET_ON_OPEN),
            ),
        ),
        at=NOW,
    )
    ledger.set_batch_state('b1', BatchState.APPROVED, at=NOW)
    ledger.plan_orders('b1', at=NOW)
    ledger.set_order_state(
        'b1-1', OrderUpdate(OrderState.FILLED, 10, Source.IB_RECORD), at=NOW
    )
    ledger.set_order_state(
        'b1-2', OrderUpdate(OrderState.EXPIRED, 3, Source.IB_RECORD), at=NOW
    )

    positions = ledger_positions(
        ledger.account_orders(ACCOUNT), ledger.adjustments(ACCOUNT)
    )

    assert positions == {SPY: 10, QQQ: 2}
    assert [r.client_order_id for r in ledger.account_orders(ACCOUNT)] == [
        'b1-1',
        'b1-2',
    ]
    assert ledger.account_orders('DU0000002') == []
    ledger.close()
