"""A simulated Flex source: the report is whatever a test stored in a file.

A folder without the file stands for an installation without a Flex query,
and a file that names a failure for a service that refuses (design section
4.10). The report is stored whole, so a test decides its period, when it
was generated and which trades it holds.
"""

import json
from datetime import date, datetime
from decimal import Decimal
lazy from pathlib import Path

from quant_trading.broker.flex import FlexError, FlexReport, FlexTrade
from quant_trading.orders.planning import Side
lazy from quant_trading.broker.port import BrokerExecution

NOT_SET_UP = 'no Flex query is set up'


def as_trade(execution: BrokerExecution, *, order_ref: str | None = None) -> FlexTrade:
    """Return an execution of the simulated IB as the Flex report would show it."""
    return FlexTrade(
        execution_id=execution.execution_id,
        order_ref=execution.order_ref if order_ref is None else order_ref,
        contract_id=execution.contract_id,
        side=execution.side,
        quantity=execution.quantity,
        price=execution.price,
        at=execution.at,
        day=execution.at.date(),
    )


def save_report(path: Path, report: FlexReport) -> None:
    """Store the report the simulated source returns from now on."""
    kept: dict[str, object] = {
        'first': report.first.isoformat(),
        'last': report.last.isoformat(),
        'generated': report.generated.isoformat(),
        'trades': [
            {
                'execution_id': trade.execution_id,
                'order_ref': trade.order_ref,
                'contract_id': trade.contract_id,
                'side': trade.side.value,
                'quantity': trade.quantity,
                'price': str(trade.price),
                'at': trade.at.isoformat(),
                'day': trade.day.isoformat(),
            }
            for trade in report.trades
        ],
    }
    path.write_text(json.dumps(kept, indent=1), encoding='utf-8')


def save_failure(path: Path, reason: str) -> None:
    """Make the simulated source fail with a reason from now on."""
    path.write_text(json.dumps({'fails': reason}), encoding='utf-8')


class SimulatedFlex:
    """The Flex source of a test, which also counts how often it was asked."""

    def __init__(self, path: Path) -> None:
        """Remember the file that holds the report."""
        self._path = path

    def report(self, account: str) -> FlexReport:
        """Return the stored report, or raise as a service without one would."""
        del account
        asked = self._path.with_suffix('.asked')
        count = int(asked.read_text(encoding='utf-8')) if asked.exists() else 0
        asked.write_text(str(count + 1), encoding='utf-8')
        if not self._path.exists():
            raise FlexError(NOT_SET_UP)
        kept = json.loads(self._path.read_text(encoding='utf-8'))
        if 'fails' in kept:
            raise FlexError(kept['fails'])
        return FlexReport(
            first=date.fromisoformat(kept['first']),
            last=date.fromisoformat(kept['last']),
            generated=datetime.fromisoformat(kept['generated']),
            trades=tuple(
                FlexTrade(
                    execution_id=trade['execution_id'],
                    order_ref=trade['order_ref'],
                    contract_id=trade['contract_id'],
                    side=Side(trade['side']),
                    quantity=trade['quantity'],
                    price=Decimal(trade['price']),
                    at=datetime.fromisoformat(trade['at']),
                    day=date.fromisoformat(trade['day']),
                )
                for trade in kept['trades']
            ),
        )


def times_asked(path: Path) -> int:
    """Return how often the simulated source was asked for the report."""
    asked = path.with_suffix('.asked')
    return int(asked.read_text(encoding='utf-8')) if asked.exists() else 0
