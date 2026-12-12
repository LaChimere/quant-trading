"""`python -m quant_trading`: the only place that builds the real ports.

Design section 4.7. The order submitter (section 4.5) and the yfinance
reader are not built yet, so `run` is refused here and `settle` works.
"""

import sys
from datetime import UTC, datetime
lazy from datetime import date

from quant_trading.broker.ib import Connection, IbBroker, quiet_ib_logging
from quant_trading.run.cli import RUN, PortsNotBuiltError, main
from quant_trading.run.ports import SubmitterError
from quant_trading.run.rebalance import Ports
lazy from quant_trading.data.checks import Yahoo
lazy from quant_trading.ledger.store import NewOrder
lazy from quant_trading.run.config import Config
lazy from quant_trading.run.ports import NodeStart, SubmitResult


class _SystemClock:
    """The machine's clock."""

    def now(self) -> datetime:
        """Return the present moment in UTC."""
        return datetime.now(UTC)


class _NoSubmitter:
    """Stands where the Nautilus node will; `settle` never calls it."""

    def start(self, start: NodeStart) -> None:
        """Refuse: there is nothing to start."""
        message = f'no submitter is built to send batch {start.batch_id}'
        raise SubmitterError(message)

    def submit(self, order: NewOrder) -> SubmitResult:
        """Refuse: there is nothing to send with."""
        message = f'no submitter is built to send order {order.client_order_id}'
        raise SubmitterError(message)

    def stop(self) -> None:
        """Do nothing."""


class _NoYahoo:
    """Stands where the yfinance reader will; `settle` never calls it."""

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Give no answer."""
        del symbol, first, last
        return None


def _ports(config: Config, command: str) -> Ports:
    """Build the real ports, refusing a command whose ports do not exist yet."""
    if command == RUN:
        message = (
            'the run command waits for the order submitter and the yfinance '
            'reader, which are not built yet; settle works'
        )
        raise PortsNotBuiltError(message)
    gateway = config.gateway
    quiet_ib_logging()
    broker = IbBroker(
        Connection(
            host=gateway.host,
            port=gateway.port,
            client_id=gateway.client_id,
            account=config.account,
            connect_seconds=float(gateway.connect_seconds),
            request_seconds=float(gateway.request_seconds),
        )
    )
    return Ports(broker, _NoSubmitter(), _NoYahoo(), _SystemClock())


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], _ports, stdin=sys.stdin, stdout=sys.stdout))
