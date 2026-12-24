"""Start the program's own command line with simulated ports.

`python -m tests.e2e_tests.command <folder> run --config <file>` runs the
same `main` as `python -m quant_trading`, and hands it the simulated IB, the
simulated submitter, yfinance, a clock and the Flex report from files, all kept
in `<folder>`. Nothing in `src` selects them (design section 4.7).
"""

import os
import sys
from pathlib import Path
from typing import override

from quant_trading.broker.port import PortClosedError
from quant_trading.run.cli import main
from quant_trading.run.kill_cli import KillPorts
from quant_trading.run.rebalance import Ports
from tests.e2e_tests.sim import (
    CRASH_STATUS,
    FLEX,
    IB_STATE,
    SEVERAL_TARGETS,
    FileClock,
    FileYahoo,
    ScenarioSubmitter,
    read_control,
)
from tests.simulation.broker import SimulatedBroker, SimulatedIb
from tests.simulation.canceller import SimulatedCanceller
from tests.simulation.flex import SimulatedFlex
lazy from quant_trading.data.snapshots import Bar, Series
lazy from quant_trading.run.config import Config, KillConfig


class EndingBroker(SimulatedBroker):
    """The simulated IB, able to end the process at a read the control file names."""

    def __init__(self, folder: Path, account: str) -> None:
        """Remember the folder that holds the control file."""
        super().__init__(folder / IB_STATE, account)
        self._folder = folder
        self._looks = 0

    @override
    def closed_port(self) -> str:
        """Say what the control file says the Gateway's port does.

        `gateway` is what it does; `gateway_first` is what it does to the
        first looks and connections of this process, one for each, and
        `gateway_after` lets it be open for as many.
        """
        control = read_control(self._folder)
        first: list[str] = control.get('gateway_first', [])
        first = first or [''] * control.get('gateway_after', 0)
        self._looks += 1
        if self._looks <= len(first):
            return first[self._looks - 1]
        return control.get('gateway', '')

    @override
    def connect(self) -> None:
        """Fail as the real broker does while the port is closed."""
        if reason := self.closed_port():
            message = 'cannot connect to IB (ConnectionRefusedError)'
            raise PortClosedError(message, reason)
        super().connect()

    @override
    def _state(self, read: str) -> SimulatedIb:
        control = read_control(self._folder)
        if control.get('crash_on_read') == read:
            os._exit(CRASH_STATUS)
        if read == 'trading_hours' and 'lose_lock' in control:
            _lose_lock(Path(control['lose_lock']))
        return super()._state(read)

    @override
    def daily_bars(self, contract_id: int, series: Series, *, years: int) -> list[Bar]:
        """Return the bars, or none at all when the control file says so.

        The simulated IB refuses an empty series as the real one does, so this
        is how a test reaches the run's own check of what a broker hands it.
        """
        if read_control(self._folder).get('empty_bars'):
            return []
        return super().daily_bars(contract_id, series, years=years)


def _lose_lock(path: Path) -> None:
    """Close a copy of the lock file's descriptor, which gives a POSIX lock up."""
    wanted = path.stat()
    for descriptor in range(3, 256):
        try:
            status = os.fstat(descriptor)
        except OSError:
            continue
        if (status.st_dev, status.st_ino) == (wanted.st_dev, wanted.st_ino):
            os.close(os.dup(descriptor))
            return


def run(argv: list[str]) -> int:
    """Run one command against the simulated ports kept in the first argument."""
    folder = Path(argv[0])

    def ports(config: Config, command: str) -> Ports:
        del command
        return Ports(
            EndingBroker(folder, config.account),
            ScenarioSubmitter(folder, config.account, config.gateway.client_id),
            FileYahoo(folder),
            FileClock(folder),
            SimulatedFlex(folder / FLEX),
        )

    def kill_ports(config: KillConfig) -> KillPorts:
        return KillPorts(
            open_canceller=lambda client_id: SimulatedCanceller(
                folder / IB_STATE, config.account, client_id=client_id
            ),
            now=FileClock(folder).now,
        )

    if not (folder / SEVERAL_TARGETS).exists():
        # As the program calls it, so that its default is what is tested.
        return main(argv[1:], ports, kill_ports, stdin=sys.stdin, stdout=sys.stdout)
    # A scene with two instruments stands for a later strategy that trades
    # several: the command itself takes one manual target (section 4.2).
    return main(
        argv[1:],
        ports,
        kill_ports,
        stdin=sys.stdin,
        stdout=sys.stdout,
        several_manual_targets=True,
    )


if __name__ == '__main__':
    sys.exit(run(sys.argv[1:]))
