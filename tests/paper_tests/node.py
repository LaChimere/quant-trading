"""Paper command: start the Nautilus node on the paper Gateway and stop it (design 4.9, 9).

Run `python -m tests.paper_tests.node start` with IB Gateway logged in to the
paper account. It sends no order: it starts the program's own submitter,
`quant_trading.submit.nautilus.ib_submitter`, with the kill switch reported
as set, hands it nothing, and stops it. A node that starts has connected
under the configured client id, loaded SPY by its contract id under the
instrument id the command names, and taken the batch's price for it.

`start_logged` does the same and keeps Nautilus's own log in the git-ignored
`paper_results/node_logs/`. That log names the account, and so can the error
lines Nautilus then writes to the screen; neither goes into a commit, a pull
request or a message.

As with `reads all`, the command ends with status 0 when the node did not
start: the result is the report.
"""

import re
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from quant_trading.broker.ib import Connection
from quant_trading.submit.nautilus import NodeSettings, ib_submitter
from quant_trading.submit.port import NodeStart, SubmitterError
from tests.paper_tests import gateway
from tests.paper_tests.common import (
    RESULTS,
    TEST_PREFIX,
    Fact,
    PaperOnlyError,
    checked_facts,
    write_result,
)
lazy from quant_trading.submit.port import Submitter

SPY = 756733
"""SPY's IB contract id."""
INSTRUMENT = 'SPY.ARCA'
"""The Nautilus instrument id the command expects the IB adapter to give SPY."""
BATCH = f'{TEST_PREFIX}node'
FIELDS = frozenset({'instrument', 'node_started', 'node_stopped', 'problem'})
_NOT_REPORTABLE = re.compile(r'[^A-Za-z0-9 _.:;,/+\-]')
_CONNECT_SECONDS = 10
_REQUEST_SECONDS = 30
_START_SECONDS = 60
_STOP_SECONDS = 30


def node_start(now: datetime) -> NodeStart:
    """Return a start under which nothing could be sent, were an order handed over."""
    return NodeStart(
        batch_id=BATCH,
        cutoff=now + timedelta(minutes=5),
        prices={SPY: Decimal('1.00')},
        max_notional_per_order=Decimal(1),
        kill_switch_is_set=lambda: True,
        acknowledgment_timeout=timedelta(seconds=1),
    )


def observe(submitter: Submitter, start: NodeStart) -> dict[str, Fact]:
    """Start the submitter, stop it, and say how both went."""
    facts: dict[str, Fact] = {'instrument': INSTRUMENT, 'problem': ''}
    problems: list[str] = []
    try:
        submitter.start(start)
        facts['node_started'] = True
    except SubmitterError as error:
        facts['node_started'] = False
        problems.append(str(error))
    try:
        submitter.stop()
        facts['node_stopped'] = True
    except SubmitterError as error:
        facts['node_stopped'] = False
        problems.append(str(error))
    facts['problem'] = _NOT_REPORTABLE.sub(' ', '; '.join(problems))
    return facts


def main(argv: list[str]) -> None:
    """Run the stage named on the command line."""
    stage = gateway.stage(frozenset({'start', 'start_logged'}), argv)
    now = datetime.now(UTC)
    try:
        settings = gateway.load_settings()
        # The account is checked over a connection of its own, which is closed
        # before the node connects under the same client id (design 4.5).
        with gateway.paper_gateway(settings):
            pass
        submitter = ib_submitter(
            Connection(
                settings.host,
                settings.port,
                settings.client_id,
                settings.account,
                _CONNECT_SECONDS,
                _REQUEST_SECONDS,
            ),
            NodeSettings(
                instruments={SPY: INSTRUMENT},
                start_seconds=_START_SECONDS,
                stop_seconds=_STOP_SECONDS,
                log_directory=(
                    RESULTS / 'node_logs' if stage == 'start_logged' else None
                ),
            ),
        )
        try:
            facts = observe(submitter, node_start(now))
        except BaseException:
            _stop_quietly(submitter)
            raise
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    write_result(
        'node',
        stage,
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=now,
    )


def _stop_quietly(submitter: Submitter) -> None:
    """End the node after an interruption, so that no connection is left behind."""
    try:
        submitter.stop()
    except SubmitterError:
        return


if __name__ == '__main__':
    main(['tests.paper_tests.node', *sys.argv[1:]])
