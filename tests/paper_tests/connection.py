"""Paper command: connect and make sure the account is the paper one (design section 9.1).

Run `python -m tests.paper_tests.connection check` with IB Gateway logged in
to the paper account.
"""

import sys
from datetime import UTC, datetime

from tests.paper_tests import gateway
from tests.paper_tests.common import Fact, PaperOnlyError, checked_facts, write_result

FIELDS = frozenset(
    {'connected', 'managed_accounts', 'account_type', 'clock_difference_seconds'}
)


def observe(
    account_type: str | None, server_time: datetime, now: datetime
) -> dict[str, Fact]:
    """Describe a connection that passed the paper-only check."""
    return {
        'connected': True,
        'managed_accounts': 1,
        'account_type': account_type,
        'clock_difference_seconds': round(abs((server_time - now).total_seconds())),
    }


def main(argv: list[str]) -> None:
    """Run the one stage of this command."""
    gateway.stage(frozenset({'check'}), argv)
    try:
        settings = gateway.load_settings()
        with gateway.paper_gateway(settings) as (ib, account_type):
            server_time = ib.reqCurrentTime()
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing is reported')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(gateway.unanswered(error))
        return
    now = datetime.now(UTC)
    facts = observe(account_type, server_time, now)
    write_result(
        'connection',
        'check',
        checked_facts(facts, allowed=FIELDS, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.connection', *sys.argv[1:]])
