"""`python -m quant_trading`: the only place that builds the real ports.

Design section 4.7. The yfinance reader is not built yet, so `run` is refused
here and `settle` works. The submitter is the Nautilus node of section 4.9,
given the same clock as the run.
"""

import sys
from datetime import UTC, datetime
lazy from datetime import date

from quant_trading.broker.ib import Connection, IbBroker, quiet_ib_logging
from quant_trading.run.cli import RUN, PortsNotBuiltError, main
from quant_trading.run.rebalance import Ports
lazy from quant_trading.data.checks import Yahoo
lazy from quant_trading.run.config import Config
lazy from quant_trading.submit.nautilus import (
    NautilusSubmitter,
    NodeSettings,
    ib_wiring,
)

_NODE_START_SECONDS = 60.0
_NODE_STOP_SECONDS = 30.0
"""How long the node may take to start and to end, as in the paper tests (section 9.1)."""


class _SystemClock:
    """The machine's clock."""

    def now(self) -> datetime:
        """Return the present moment in UTC."""
        return datetime.now(UTC)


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
            'the run command waits for the yfinance reader, which is not '
            'built yet; settle works'
        )
        raise PortsNotBuiltError(message)
    gateway = config.gateway
    quiet_ib_logging()
    connection = Connection(
        host=gateway.host,
        port=gateway.port,
        client_id=gateway.client_id,
        account=config.account,
        connect_seconds=float(gateway.connect_seconds),
        request_seconds=float(gateway.request_seconds),
    )
    clock = _SystemClock()
    return Ports(
        IbBroker(connection), _submitter(config, connection, clock), _NoYahoo(), clock
    )


def _submitter(
    config: Config, connection: Connection, clock: _SystemClock
) -> NautilusSubmitter:
    """Build the Nautilus submitter; no node exists until a batch starts it.

    The module is imported lazily, so Nautilus loads only once a node is built.
    """
    settings = NodeSettings(
        instruments={
            instrument.contract_id: instrument.nautilus_instrument
            for instrument in config.instruments
        },
        start_seconds=_NODE_START_SECONDS,
        stop_seconds=_NODE_STOP_SECONDS,
    )
    return NautilusSubmitter(settings, ib_wiring(connection), now=clock.now)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], _ports, stdin=sys.stdin, stdout=sys.stdout))
