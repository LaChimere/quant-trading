"""Connect a paper command to the owner's IB Gateway and check that it is the paper one."""

import os
import sys
from contextlib import contextmanager
lazy from collections.abc import Callable, Generator

lazy from ib_async import IB, StartupFetchNONE

from tests.paper_tests.common import (
    ROOT,
    PaperOnlyError,
    Settings,
    check_account_type,
    check_managed,
    quiet_ib_logging,
    read_dotenv,
    settings_from,
)

_ACCOUNT_TYPE_TAG = 'AccountType'
_REQUEST_SECONDS = 30
_CONNECT_SECONDS = 10


def load_settings() -> Settings:
    """Read the settings from the environment, with a git-ignored `.env` beneath it."""
    return settings_from({**read_dotenv(ROOT / '.env'), **os.environ})


def confirm(
    settings: Settings, action: str, *, ask: Callable[[str], str] | None = None
) -> None:
    """Ask the owner before a stage that places or cancels an order; anything but yes stops.

    The question shows that the account is the paper one and the last four
    characters of its id, and nothing more of it.
    """
    question = f'Paper account ending in {settings.account[-4:]}. {action} [y/N] '
    try:
        answer = input(question) if ask is None else ask(question)
    except EOFError:
        answer = ''
    if answer.strip().lower() not in {'y', 'yes'}:
        message = 'not confirmed; nothing was sent'
        raise PaperOnlyError(message)


@contextmanager
def paper_gateway(
    settings: Settings, *, orders: bool = False
) -> Generator[tuple[IB, str | None]]:
    """Connect, make sure the account is the paper one, and disconnect at the end.

    `orders` is for a stage that places or cancels an order; such a stage
    also calls `confirm` before it sends anything.

    The connection asks for nothing at startup. The list of managed accounts
    comes with the handshake and is checked before any request is made; the
    account type is the first request. Yields the connection and that type.

    ib_async's `readonly` flag only leaves out its own order requests at
    startup; it does not stop an order. These commands place none, and the
    Gateway's own Read-Only API setting is what refuses one.
    """
    quiet_ib_logging()
    gateway = IB()
    gateway.RequestTimeout = _REQUEST_SECONDS
    try:
        gateway.connect(
            settings.host,
            settings.port,
            clientId=settings.client_id,
            timeout=_CONNECT_SECONDS,
            readonly=not orders,
            account=settings.account,
            fetchFields=StartupFetchNONE,
        )
    except (OSError, TimeoutError) as error:
        message = f'cannot connect to the Gateway ({type(error).__name__})'
        raise PaperOnlyError(message) from None
    try:
        check_managed(settings, gateway.managedAccounts())
        try:
            summary = gateway.accountSummary(settings.account)
        except TimeoutError:
            message = 'the Gateway did not answer the account summary request'
            raise PaperOnlyError(message) from None
        types = [value.value for value in summary if value.tag == _ACCOUNT_TYPE_TAG]
        account_type = types[0] if types else None
        check_account_type(account_type)
        yield gateway, account_type
    finally:
        gateway.disconnect()


def stage(stages: frozenset[str], argv: list[str]) -> str:
    """Return the stage named on the command line, or stop with the list of stages."""
    if len(argv) != 2 or argv[1] not in stages:
        print(
            f'usage: python -m {argv[0]} <{" | ".join(sorted(stages))}>',
            file=sys.stderr,
        )
        raise SystemExit(2)
    return argv[1]


def stop(reason: PaperOnlyError | str) -> None:
    """End a command that refused to go on, without a traceback."""
    print(f'stopped: {reason}', file=sys.stderr)
    raise SystemExit(1)
