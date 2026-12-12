"""Paper command: the trading hours IB reports for SPY (design sections 4.6 and 9).

Run `python -m tests.paper_tests.hours show`, best in a week with a holiday
or an early close, so that the answer shows how IB writes one.
"""

import sys
from datetime import UTC, datetime

from tests.paper_tests import gateway
from tests.paper_tests.common import Fact, PaperOnlyError, checked_facts, write_result

FIELDS = frozenset(
    {'time_zone', 'days_listed', 'closed_days', 'liquid_hours', 'trading_hours'}
)


def describe(time_zone: str, trading_hours: str, liquid_hours: str) -> dict[str, Fact]:
    """Describe the hours as IB wrote them: `day:hours` entries separated by semicolons."""
    entries = [entry for entry in liquid_hours.split(';') if entry]
    return {
        'time_zone': time_zone,
        'days_listed': len(entries),
        'closed_days': sum(entry.endswith('CLOSED') for entry in entries),
        'liquid_hours': liquid_hours,
        'trading_hours': trading_hours,
    }


def main(argv: list[str]) -> None:
    """Run the one stage of this command."""
    gateway.stage(frozenset({'show'}), argv)
    from ib_async import Stock

    try:
        settings = gateway.load_settings()
        with gateway.paper_gateway(settings) as (ib, _):
            details = ib.reqContractDetails(Stock('SPY', 'SMART', 'USD'))
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    if not details:
        gateway.stop('IB returned no contract details for SPY')
        return
    first = details[0]
    facts = describe(first.timeZoneId, first.tradingHours, first.liquidHours)
    now = datetime.now(UTC)
    write_result(
        'hours',
        'show',
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.hours', *sys.argv[1:]])
