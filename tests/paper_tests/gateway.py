"""Connect a paper command to the owner's IB Gateway, read-only, and check it is paper."""

import os
import sys
from contextlib import contextmanager
lazy from collections.abc import Generator

lazy from ib_async import IB

from tests.paper_tests.common import (
    ROOT,
    PaperOnlyError,
    Settings,
    check_paper,
    quiet_ib_logging,
    read_dotenv,
    settings_from,
)

_ACCOUNT_TYPE_TAG = 'AccountType'


def load_settings() -> Settings:
    """Read the settings from the environment, with a git-ignored `.env` beneath it."""
    return settings_from({**read_dotenv(ROOT / '.env'), **os.environ})


@contextmanager
def read_only_gateway(settings: Settings) -> Generator[IB]:
    """Connect read-only, make sure the account is the paper one, and disconnect at the end."""
    quiet_ib_logging()
    gateway = IB()
    gateway.connect(
        settings.host,
        settings.port,
        clientId=settings.client_id,
        readonly=True,
        account=settings.account,
    )
    try:
        types = [
            value.value
            for value in gateway.accountSummary(settings.account)
            if value.tag == _ACCOUNT_TYPE_TAG
        ]
        check_paper(settings, gateway.managedAccounts(), types[0] if types else None)
        yield gateway
    finally:
        gateway.disconnect()


def run(stages: dict[str, object], argv: list[str]) -> str:
    """Return the stage named on the command line, or stop with the list of stages."""
    if len(argv) != 2 or argv[1] not in stages:
        print(f'usage: python -m {argv[0]} <{" | ".join(stages)}>', file=sys.stderr)
        raise SystemExit(2)
    return argv[1]


def stop(error: PaperOnlyError) -> None:
    """End a command that refused to go on, without a traceback."""
    print(f'stopped: {error}', file=sys.stderr)
    raise SystemExit(1)
