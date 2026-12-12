"""Start the program's own command line with simulated ports.

`python -m tests.e2e_tests.command <folder> run --config <file>` runs the
same `main` as `python -m quant_trading`, and hands it the simulated IB, the
simulated submitter, yfinance from a file and a clock from a file, all kept
in `<folder>`. Nothing in `src` selects them (design section 4.7).
"""

import sys
from pathlib import Path

from quant_trading.run.cli import main
from quant_trading.run.rebalance import Ports
from tests.e2e_tests.sim import IB_STATE, FileClock, FileYahoo, SimulatedSubmitter
from tests.simulation.broker import SimulatedBroker
lazy from quant_trading.run.config import Config


def run(argv: list[str]) -> int:
    """Run one command against the simulated ports kept in the first argument."""
    folder = Path(argv[0])

    def ports(config: Config, command: str) -> Ports:
        del command
        return Ports(
            SimulatedBroker(folder / IB_STATE, config.account),
            SimulatedSubmitter(folder, config.gateway.client_id),
            FileYahoo(folder),
            FileClock(folder),
        )

    return main(argv[1:], ports, stdin=sys.stdin, stdout=sys.stdout)


if __name__ == '__main__':
    sys.exit(run(sys.argv[1:]))
