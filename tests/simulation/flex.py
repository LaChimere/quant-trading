"""A simulated Flex source: the report is whatever a test stored in a file.

A folder without the file stands for an installation without a Flex query,
and a file that names a failure for a service that refuses (design section
4.10). The report is stored as the XML IB's service would send, with the
field names the program infers, and read back through the program's own
parser; a test decides its period, when it was generated and its trades.
"""

import json
from xml.sax.saxutils import quoteattr
lazy from datetime import date
lazy from pathlib import Path

from quant_trading.broker.flex import (
    REPORT_ZONE,
    FlexError,
    FlexReport,
    FlexTrade,
    parse_report,
)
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
        day=execution.at.astimezone(REPORT_ZONE).date(),
    )


def _row(trade: FlexTrade, account: str) -> str:
    """Write one execution as a row of a Trade Confirmation report."""
    at = trade.at.astimezone(REPORT_ZONE)
    sign = '' if trade.side is Side.BUY else '-'
    fields = {
        'accountId': account,
        'assetCategory': 'STK',
        'conid': str(trade.contract_id),
        'buySell': 'BUY' if trade.side is Side.BUY else 'SELL',
        'quantity': f'{sign}{trade.quantity}',
        'price': str(trade.price),
        'dateTime': at.strftime('%Y%m%d;%H%M%S'),
        'tradeDate': trade.day.strftime('%Y%m%d'),
        'execID': trade.execution_id,
        'orderID': '0',
        'orderReference': trade.order_ref,
        'levelOfDetail': 'EXECUTION',
    }
    shown = ' '.join(f'{name}={quoteattr(value)}' for name, value in fields.items())
    return f'<TradeConfirm {shown} />'


def render(report: FlexReport, account: str) -> bytes:
    """Write a report as IB's service would send it, as far as the program reads it."""
    made = report.generated.astimezone(REPORT_ZONE).strftime('%Y%m%d;%H%M%S')
    rows = ''.join(_row(trade, account) for trade in report.trades)
    return (
        '<FlexQueryResponse queryName="simulated" type="TCF"><FlexStatements '
        f'count="1"><FlexStatement accountId="{account}" '
        f'fromDate="{report.first:%Y%m%d}" toDate="{report.last:%Y%m%d}" '
        f'period="simulated" whenGenerated="{made}"><TradeConfirms>{rows}'
        '</TradeConfirms></FlexStatement></FlexStatements></FlexQueryResponse>'
    ).encode()


def save_report(path: Path, report: FlexReport, account: str) -> None:
    """Store the report the simulated source returns from now on, as IB would send it."""
    path.write_bytes(render(report, account))


def save_failure(path: Path, reason: str) -> None:
    """Make the simulated source fail with a reason from now on."""
    path.write_text(json.dumps({'fails': reason}), encoding='utf-8')


class SimulatedFlex:
    """The Flex source of a test: the stored report goes through the program's parser."""

    def __init__(self, path: Path) -> None:
        """Remember the file that holds the report."""
        self._path = path

    def report(
        self, account: str, *, period: tuple[date, date] | None = None
    ) -> FlexReport:
        """Parse the stored report, or raise as a service without one would."""
        del period  # Fixtures can represent IB returning a different period.
        asked = self._path.with_suffix('.asked')
        count = int(asked.read_text(encoding='utf-8')) if asked.exists() else 0
        asked.write_text(str(count + 1), encoding='utf-8')
        if not self._path.exists():
            raise FlexError(NOT_SET_UP)
        data = self._path.read_bytes()
        if data.startswith(b'{'):
            raise FlexError(json.loads(data)['fails'])
        return parse_report(data, account)


def times_asked(path: Path) -> int:
    """Return how often the simulated source was asked for the report."""
    asked = path.with_suffix('.asked')
    return int(asked.read_text(encoding='utf-8')) if asked.exists() else 0
