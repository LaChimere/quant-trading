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
    try:
        kept = read_dotenv(ROOT / '.env')
    except (OSError, UnicodeDecodeError) as error:
        message = f'the .env file cannot be read ({type(error).__name__})'
        raise PaperOnlyError(message) from None
    return settings_from({**kept, **os.environ})


def confirm(
    settings: Settings, action: str, *, ask: Callable[[str], str] | None = None
) -> None:
    """Ask the owner before a stage that places or cancels an order; anything but yes stops.

    The question shows that the account is the paper one and the last four
    characters of its id, and nothing more of it.
    """
    question = f'Paper account ending in {settings.account[-4:]}. {action} [y/N] '
    try:
        answer = ask_at_terminal(question) if ask is None else ask(question)
    except EOFError:
        answer = ''
    if answer.strip().lower() not in {'y', 'yes'}:
        message = 'not confirmed; nothing was sent'
        raise PaperOnlyError(message)


def attended() -> bool:
    """Return whether a person is at the keyboard and sees the question."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def ask_at_terminal(question: str) -> str:
    """Put a question on the screen and read the answer; refuse without a terminal.

    The question goes to the error stream, so redirecting a command's output
    to a file does not write the question there.
    """
    if not attended():
        message = 'an order stage needs a person at a terminal'
        raise PaperOnlyError(message)
    print(question, end='', file=sys.stderr, flush=True)
    return input('')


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
    startup; it does not stop an order. For a stage that places none, the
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


def unanswered(error: TimeoutError | OSError) -> str:
    """Say that a read did not finish; only the kind of failure is shown.

    IB's own messages can carry the account id, so none of their text is used.
    """
    return (
        f'IB did not answer, or the connection failed ({type(error).__name__});'
        ' nothing is reported'
    )


def stop(reason: PaperOnlyError | str) -> None:
    """End a command that refused to go on, without a traceback."""
    print(f'stopped: {reason}', file=sys.stderr)
    raise SystemExit(1)
