"""`python -m quant_trading`: the only place that builds the real ports.

Design section 4.7. The submitter is the Nautilus node of section 4.9, given
the same clock as the run. A `run` on a live account is refused here until
the controls that design section 6 lists before the first live run are in
place; `settle`, which sends nothing, works on both, and so do the kill
switch's `kill`, `cancel` and `clear` (section 4.4), which only cancel.
"""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
lazy from contextlib import AbstractContextManager

from quant_trading.broker.flex import source_from
from quant_trading.broker.ib import (
    Connection,
    IbBroker,
    IbCanceller,
    quiet_ib_logging,
)
from quant_trading.data.yahoo import YfinanceSource
from quant_trading.instruction_broker.ib import paper_broker
from quant_trading.run.cli import SETTLE, PortsNotBuiltError, main
from quant_trading.run.config import Mode
from quant_trading.run.kill_cli import KillPorts
from quant_trading.run.rebalance import Ports
from quant_trading.submit.port import SubmitterError
lazy from quant_trading.instruction_broker.port import InstructionBroker
lazy from quant_trading.instructions.config import InstructionConfig
lazy from quant_trading.run.config import Config, KillConfig
lazy from quant_trading.submit.nautilus import (
    NautilusSubmitter,
    NodeSettings,
    ib_wiring,
)
lazy from quant_trading.submit.port import NodeStart, SubmitResult, SubmittableOrder

LIVE_COMMANDS = frozenset({SETTLE})
"""The commands that may run on a live account: each is named here on purpose.

Whatever is not listed is refused there, so a new command that can send an
order is refused until someone decides otherwise. `settle` only reads IB.

The kill switch's `kill`, `cancel` and `clear` are not in this list and need
not be: they only cancel, they have a factory of their own, `_kill_ports`,
which asks no mode, and so this gate never sees them. The emergency stop
must never be refused on a live account.
"""

DOTENV = '.env'
"""The git-ignored file, in the working directory, that may hold the Flex token."""
_NODE_START_SECONDS = 60.0
_NODE_STOP_SECONDS = 30.0
"""How long the node may take to start and to end, as in the paper tests (section 9.1)."""


class _SystemClock:
    """The machine's clock."""

    def now(self) -> datetime:
        """Return the present moment in UTC."""
        return datetime.now(UTC)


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
    """Build what the kill switch's commands work with (section 4.4).

    Paper or live alike: these commands send no order.
    """
    return KillPorts(
        open_canceller=lambda client_id: IbCanceller(_connection(config, client_id)),
        now=_SystemClock().now,
    )


def _open_broker(
    config: InstructionConfig,
) -> AbstractContextManager[InstructionBroker]:
    """Open a session for the paper instructions (section 4.11), a paper account only."""
    gateway = config.gateway
    quiet_ib_logging()
    return paper_broker(
        Connection(
            host=gateway.host,
            port=gateway.port,
            client_id=gateway.client_id,
            account=config.account,
            connect_seconds=float(gateway.connect_seconds),
            request_seconds=float(gateway.request_seconds),
        )
    )


def _ports(config: Config, command: str) -> Ports:
    """Build the real ports, refusing in a live account all but the named commands."""
    if config.mode is Mode.LIVE and command not in LIVE_COMMANDS:
        message = (
            f'{command} is not enabled for a live account: the controls that '
            'design section 6 lists before the first live run are not in '
            f'place; enabled there: {", ".join(sorted(LIVE_COMMANDS))}'
        )
        raise PortsNotBuiltError(message)
    connection = _connection(config, config.gateway.client_id)
    clock = _SystemClock()
    submitter = _NodeOnDemand(config, connection, clock)
    flex = source_from(os.environ, Path(DOTENV))
    return Ports(IbBroker(connection), submitter, YfinanceSource(), clock, flex)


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


def _leave(status: int) -> None:
    """End the process with the command's status, also when nobody reads its lines.

    A reader that has gone, as in `... | head -1`, would otherwise make the
    interpreter's last flush fail and end the process with a status of its
    own. What is left unwritten is dropped instead.
    """
    try:
        sys.stdout.flush()
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    sys.exit(status)


if __name__ == '__main__':
    _leave(
        main(
            sys.argv[1:],
            _ports,
            _kill_ports,
            stdin=sys.stdin,
            stdout=sys.stdout,
            open_broker=_open_broker,
        )
    )
