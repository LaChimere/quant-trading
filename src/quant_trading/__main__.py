"""`python -m quant_trading`: the only place that builds the real ports.

Design section 4.7. The yfinance reader is not built yet, so `run` is refused
here and `settle` works. The submitter is the Nautilus node of section 4.9,
given the same clock as the run.
"""

import sys
from datetime import UTC, datetime
lazy from datetime import date

from quant_trading.broker.ib import (
    Connection,
    IbBroker,
    IbCanceller,
    quiet_ib_logging,
)
from quant_trading.run.cli import RUN, PortsNotBuiltError, main
from quant_trading.run.kill_cli import KillPorts
from quant_trading.run.rebalance import Ports
from quant_trading.submit.port import SubmitterError
lazy from quant_trading.data.checks import Yahoo
lazy from quant_trading.run.config import Config, KillConfig
lazy from quant_trading.submit.nautilus import (
    NautilusSubmitter,
    NodeSettings,
    ib_wiring,
)
lazy from quant_trading.submit.port import NodeStart, SubmitResult, SubmittableOrder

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


def _connection(config: Config | KillConfig, client_id: int) -> Connection:
    """Return the settings of a connection to the configured Gateway."""
    gateway = config.gateway
    quiet_ib_logging()
    return Connection(
        host=gateway.host,
        port=gateway.port,
        client_id=client_id,
        account=config.account,
        connect_seconds=float(gateway.connect_seconds),
        request_seconds=float(gateway.request_seconds),
    )


def _kill_ports(config: KillConfig) -> KillPorts:
    """Build what the kill switch's commands work with (section 4.4)."""
    return KillPorts(
        open_canceller=lambda client_id: IbCanceller(_connection(config, client_id)),
        now=_SystemClock().now,
    )


def _ports(config: Config, command: str) -> Ports:
    """Build the real ports, refusing a command whose ports do not exist yet."""
    if command == RUN:
        message = (
            'the run command waits for the yfinance reader, which is not '
            'built yet; settle works'
        )
        raise PortsNotBuiltError(message)
    connection = _connection(config, config.gateway.client_id)
    clock = _SystemClock()
    submitter = _NodeOnDemand(config, connection, clock)
    return Ports(IbBroker(connection), submitter, _NoYahoo(), clock)


class _NodeOnDemand:
    """The Nautilus submitter, built when a batch starts it.

    Nautilus is large and `settle` never sends, so the module that imports
    it is loaded lazily, at the first start.
    """

    def __init__(
        self, config: Config, connection: Connection, clock: _SystemClock
    ) -> None:
        """Remember what the submitter is built from."""
        self._config = config
        self._connection = connection
        self._clock = clock
        self._built: NautilusSubmitter | None = None

    def start(self, start: NodeStart) -> None:
        """Build the submitter if this is the first batch, and start it."""
        if self._built is None:
            settings = NodeSettings(
                instruments={
                    instrument.contract_id: instrument.nautilus_instrument
                    for instrument in self._config.instruments
                },
                start_seconds=_NODE_START_SECONDS,
                stop_seconds=_NODE_STOP_SECONDS,
            )
            self._built = NautilusSubmitter(
                settings, ib_wiring(self._connection), now=self._clock.now
            )
        self._built.start(start)

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Send one order through the started submitter."""
        if self._built is None:
            message = 'the submitter is not started'
            raise SubmitterError(message)
        return self._built.submit(order)

    def stop(self) -> None:
        """Stop the submitter; does nothing when none was built."""
        if self._built is not None:
            self._built.stop()


if __name__ == '__main__':
    sys.exit(
        main(sys.argv[1:], _ports, _kill_ports, stdin=sys.stdin, stdout=sys.stdout)
    )
