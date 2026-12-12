"""Paper command: every read of the program's own broker (design sections 4.8 and 9).

Run `python -m tests.paper_tests.reads all` with IB Gateway logged in to the
paper account. It sends no order. It runs each read of
`quant_trading.broker.ib.IbBroker`, the code the run will use, and reports
whether the read worked and how many records came back, never the records.

The command ends with status 0 also when `failed_reads` names a read, and
this is meant: its result is the report, as with the other paper commands,
and a status of 1 is kept for a command that could not go on at all.
"""

import re
import sys
from datetime import UTC, datetime
lazy from collections.abc import Callable

from quant_trading.broker.ib import Connection, IbBroker
from quant_trading.broker.port import BrokerError
from quant_trading.data.snapshots import Series
from tests.paper_tests import gateway
from tests.paper_tests.common import (
    Fact,
    PaperOnlyError,
    check_account_type,
    checked_facts,
    write_result,
)
lazy from quant_trading.broker.port import Broker

SPY = 756733
"""SPY's IB contract id."""
YEARS = 2
FIELDS = frozenset(
    {
        'failed_reads',
        'first_failure',
        'account_type',
        'currency',
        'figures_read',
        'settled_cash_reported',
        'positions',
        'open_orders',
        'open_orders_without_filled_quantity',
        'completed_orders',
        'completed_orders_with_zero_quantity',
        'completed_orders_without_filled_quantity',
        'executions',
        'trades_bars',
        'adjusted_bars',
        'last_day',
        'time_zone',
        'liquid_spans',
        'liquid_closed_days',
        'trading_spans',
    }
)
_NOT_REPORTABLE = re.compile(r'[^A-Za-z0-9 _.:;,/+\-]')
_CONNECT_SECONDS = 10
_REQUEST_SECONDS = 30


def observe(broker: Broker, contract_id: int) -> dict[str, Fact]:
    """Run every read on a connected broker and count what came back.

    The account summary comes first, and its failure ends the command. Any
    other read that fails is named in `failed_reads` and the rest still run,
    so one run shows everything that does not work yet.
    """
    facts: dict[str, Fact] = {}
    failures: list[str] = []

    def read(name: str, describe: Callable[[], dict[str, Fact]]) -> None:
        try:
            facts.update(describe())
        except BrokerError as error:
            if not failures:
                facts['first_failure'] = _NOT_REPORTABLE.sub(' ', str(error))
            failures.append(name)

    def summary() -> dict[str, Fact]:
        figures = broker.account_summary()
        check_account_type(figures.account_type)
        return {
            'account_type': figures.account_type,
            'currency': figures.currency,
            'figures_read': True,
            'settled_cash_reported': figures.settled_cash is not None,
        }

    def open_orders() -> dict[str, Fact]:
        orders = broker.open_orders()
        return {
            'open_orders': len(orders),
            'open_orders_without_filled_quantity': sum(
                order.filled_quantity is None for order in orders
            ),
        }

    def completed_orders() -> dict[str, Fact]:
        orders = broker.completed_orders()
        return {
            'completed_orders': len(orders),
            'completed_orders_with_zero_quantity': sum(
                order.quantity == 0 for order in orders
            ),
            'completed_orders_without_filled_quantity': sum(
                order.filled_quantity is None for order in orders
            ),
        }

    def bars() -> dict[str, Fact]:
        trades = broker.daily_bars(contract_id, Series.TRADES, years=YEARS)
        adjusted = broker.daily_bars(contract_id, Series.ADJUSTED_LAST, years=YEARS)
        return {
            'trades_bars': len(trades),
            'adjusted_bars': len(adjusted),
            'last_day': trades[-1].day.isoformat(),
        }

    def hours() -> dict[str, Fact]:
        listed = broker.trading_hours(contract_id)
        return {
            'time_zone': listed.time_zone,
            'liquid_spans': len(listed.liquid.spans),
            'liquid_closed_days': len(listed.liquid.closed_days),
            'trading_spans': len(listed.trading.spans),
        }

    # The summary comes first and is not caught: without the account type nothing
    # shows that the account is not a live one, so no other read is made.
    facts.update(summary())
    read('positions', lambda: {'positions': len(broker.positions())})
    read('open_orders', open_orders)
    read('completed_orders', completed_orders)
    read('executions', lambda: {'executions': len(broker.executions())})
    read('daily_bars', bars)
    read('trading_hours', hours)
    facts['failed_reads'] = ' '.join(failures)
    return facts


def main(argv: list[str]) -> None:
    """Run the one stage of this command."""
    gateway.stage(frozenset({'all'}), argv)
    try:
        settings = gateway.load_settings()
        broker = IbBroker(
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
            broker.connect()
            facts = observe(broker, SPY)
        finally:
            broker.disconnect()
    except (PaperOnlyError, BrokerError) as error:
        gateway.stop(_NOT_REPORTABLE.sub(' ', str(error)))
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    now = datetime.now(UTC)
    write_result(
        'reads',
        'all',
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.reads', *sys.argv[1:]])
