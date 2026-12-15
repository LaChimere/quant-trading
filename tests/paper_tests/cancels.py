"""Paper command: the open-order list the kill switch works from (design 4.4, 9).

Run `python -m tests.paper_tests.cancels list` with IB Gateway logged in to
the paper account. It sends no cancel and no order. It reads the open orders
through `quant_trading.broker.ib.IbCanceller`, the code the kill switch will
use, and reports how many orders IB lists and how many of them a cancel could
name, never the orders.
"""

import re
import sys
from datetime import UTC, datetime

from quant_trading.broker.ib import Connection, IbCanceller
from quant_trading.broker.port import BrokerError
from tests.paper_tests import gateway
from tests.paper_tests.common import (
    TEST_PREFIX,
    Fact,
    PaperOnlyError,
    checked_facts,
    write_result,
)
lazy from quant_trading.broker.port import Canceller

PAPER_PREFIX = TEST_PREFIX
"""What the reference of every order of the paper commands starts with."""
FIELDS = frozenset(
    {
        'listed_orders',
        'orders_of_these_commands',
        'orders_a_cancel_could_name',
        'orders_under_this_client_id',
        'statuses',
    }
)
_NOT_REPORTABLE = re.compile(r'[^A-Za-z0-9 _.:;,/+\-]')
_CONNECT_SECONDS = 10
_REQUEST_SECONDS = 30


def observe(canceller: Canceller, client_id: int) -> dict[str, Fact]:
    """Read the list on a connected canceller and count what it holds."""
    orders = canceller.listed_orders()
    statuses = sorted({order.status for order in orders})
    return {
        'listed_orders': len(orders),
        'orders_of_these_commands': sum(
            order.order_ref.startswith(PAPER_PREFIX) for order in orders
        ),
        'orders_a_cancel_could_name': sum(
            order.order_id is not None and order.client_id is not None
            for order in orders
        ),
        'orders_under_this_client_id': sum(
            order.client_id == client_id for order in orders
        ),
        'statuses': _NOT_REPORTABLE.sub(' ', ' '.join(statuses)),
    }


def main(argv: list[str]) -> None:
    """Run the one stage of this command."""
    gateway.stage(frozenset({'list'}), argv)
    try:
        settings = gateway.load_settings()
        # The account is checked over a connection of its own, which is closed
        # before the canceller connects under the same client id.
        with gateway.paper_gateway(settings):
            pass
        canceller = IbCanceller(
            Connection(
                settings.host,
                settings.port,
                settings.client_id,
                settings.account,
                _CONNECT_SECONDS,
                _REQUEST_SECONDS,
            )
        )
        try:
            canceller.connect()
            facts = observe(canceller, settings.client_id)
        finally:
            canceller.disconnect()
    except (PaperOnlyError, BrokerError) as error:
        gateway.stop(_NOT_REPORTABLE.sub(' ', str(error)))
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    write_result(
        'cancels',
        'list',
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=datetime.now(UTC),
    )


if __name__ == '__main__':
    main(['tests.paper_tests.cancels', *sys.argv[1:]])
