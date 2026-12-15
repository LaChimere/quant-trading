"""What every paper command shares: its settings, the paper-only check and its output.

Design section 9.1. Nothing here imports ib_async, so the rules can be tested
without a Gateway.
"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
lazy from collections.abc import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / 'paper_results'
TEST_PREFIX = 'qtest-'
"""What every order reference and batch id of the paper commands starts with.

The program's own references are `qt-<label>-<day>-<batch>-<order>`, so a
reference that starts with `qtest-` can never be one of the program's, and the
program's can never be taken by a paper command for its own.
"""
LIVE_PORTS = frozenset({4001, 7496})
"""The usual ports of a live IB Gateway and a live TWS."""
_PAPER_ID = re.compile(r'DU[A-Z]?[0-9]+')
_LIVE_TYPE_WORDS = ('LIVE',)
_ALLOWED_TEXT = re.compile(r'[A-Za-z0-9 _.:;,/+\-]*')
_MAX_TEXT = 4000

Fact = bool | int | str | None


class PaperOnlyError(RuntimeError):
    """A command refuses to go on: the setup is not provably a paper account."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Where the Gateway is and which account the owner means."""

    host: str
    port: int
    client_id: int
    account: str


def read_dotenv(path: Path) -> dict[str, str]:
    """Read `KEY=VALUE` lines from a git-ignored `.env` file, if it exists."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        key, separator, value = line.removeprefix('export ').partition('=')
        if separator and key.strip() and not key.lstrip().startswith('#'):
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _number(name: str, environment: Mapping[str, str]) -> int:
    """Return a required whole-number setting."""
    text = environment.get(name, '')
    if not (text.isascii() and text.isdigit()):
        message = f'{name} must be set to a whole number'
        raise PaperOnlyError(message)
    return int(text)


def settings_from(environment: Mapping[str, str]) -> Settings:
    """Read the connection settings; refuse anything that is not a paper setup.

    Nothing has a default except the host. The account id must have the form
    of a paper id, and the port must not be one of the usual live ports.
    A command never runs in CI.
    """
    if environment.get('CI'):
        message = 'paper commands do not run in CI'
        raise PaperOnlyError(message)
    port = _number('QT_IB_PORT', environment)
    client_id = _number('QT_IB_CLIENT_ID', environment)
    if client_id == 0:
        message = (
            'QT_IB_CLIENT_ID must not be 0, which takes over orders placed by hand'
        )
        raise PaperOnlyError(message)
    account = environment.get('QT_IB_ACCOUNT', '')
    if not _PAPER_ID.fullmatch(account):
        message = 'QT_IB_ACCOUNT must be a paper account id: DU, at most one capital letter, then digits'
        raise PaperOnlyError(message)
    if port in LIVE_PORTS:
        message = f'port {port} is a usual live port; paper commands refuse it'
        raise PaperOnlyError(message)
    return Settings(
        environment.get('QT_IB_HOST') or '127.0.0.1', port, client_id, account
    )


def check_managed(settings: Settings, managed: Sequence[str]) -> None:
    """Refuse unless the Gateway manages exactly the paper account that was named.

    The message never contains an account id.
    """
    if list(managed) != [settings.account]:
        message = (
            f'the Gateway manages {len(managed)} account(s) and they are not exactly '
            'the one named in QT_IB_ACCOUNT'
        )
        raise PaperOnlyError(message)


def check_account_type(account_type: str | None) -> None:
    """Refuse an account type that reads as live, if IB reports a type at all."""
    if account_type is not None and any(
        word in account_type.upper() for word in _LIVE_TYPE_WORDS
    ):
        message = 'IB reports an account type that reads as live'
        raise PaperOnlyError(message)


def quiet_ib_logging() -> None:
    """Keep ib_async's log records, which hold whole account records, off the screen."""
    for name in ('ib_async', 'asyncio'):
        logger = logging.getLogger(name)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False


def checked_facts(
    facts: Mapping[str, Fact], *, allowed: frozenset[str], settings: Settings
) -> dict[str, Fact]:
    """Return the facts a stage may report, refusing anything outside its list.

    A stage names the fields it reports ahead of time. A field outside that
    list, a value that is not a plain yes, number or short text, and any text
    that holds the account id or unusual characters are errors, not something
    to scrub.
    """
    checked: dict[str, Fact] = {}
    for name, value in facts.items():
        if name not in allowed:
            message = f'{name} is not a field this stage may report'
            raise ValueError(message)
        if value is not None and type(value) not in {bool, int, str}:
            message = f'{name} must be a yes or no, a whole number or a text'
            raise TypeError(message)
        if isinstance(value, str) and (
            settings.account in value
            or len(value) > _MAX_TEXT
            or not _ALLOWED_TEXT.fullmatch(value)
        ):
            message = f'{name} holds text that may not be reported'
            raise ValueError(message)
        checked[name] = value
    return checked


def write_result(
    name: str,
    stage: str,
    facts: Mapping[str, Fact],
    *,
    now: datetime,
    directory: Path | None = None,
) -> Path:
    """Write a stage's checked facts as one JSON file and print them; return the file."""
    directory = RESULTS if directory is None else directory
    directory.mkdir(exist_ok=True)
    stamp = now.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')
    path = directory / f'{name}-{stage}-{stamp}.json'
    text = json.dumps(
        {'test': name, 'stage': stage, 'at': stamp, **facts}, indent=2, sort_keys=True
    )
    path.write_text(text + '\n', encoding='utf-8')
    print(text)
    return path
