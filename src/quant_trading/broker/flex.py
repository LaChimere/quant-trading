"""The Flex report: IB's Trade Confirmation Flex query (design sections 4.1 and 4.10).

The API shows executions for the current day only. Older fills come from a
Flex query the owner creates once, read over IB's Flex Web Service with a
token. This module holds the port's records, the parser of the report and
the client of the service. The field names and formats are inferred from
IB's reference and are not yet tested against a real report (section 9).

Nothing here shows the token, the query id or an account id: every
`FlexError` message is written here, and IB's own message text is left out.
"""

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Protocol, override
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo
lazy from collections.abc import Callable, Iterable, Mapping
lazy from pathlib import Path

from quant_trading.orders.planning import Side

SEND_URL = (
    'https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/SendRequest'
)
IB_HOST = 'interactivebrokers.com'
TOKEN_NAME = 'QT_FLEX_TOKEN'  # noqa: S105 - the name of the variable, not a token
QUERY_NAME = 'QT_FLEX_QUERY_ID'
REPORT_ZONE = ZoneInfo('America/New_York')
"""The zone the report's times are read in; IB's reports use Eastern time (inferred)."""
REQUEST_SECONDS = 15.0
WAITS = (2.0, 3.0, 5.0, 8.0, 12.0)
"""Seconds before each try to fetch the statement; IB allows 10 requests a minute."""
MAX_BYTES = 20_000_000
MAX_SECRET = 128
EXECUTION = 'EXECUTION'

_NOT_READY = frozenset({'1001', '1004', '1009', '1019', '1021'})
_MEANING = {
    '1003': 'the statement is not available',
    '1012': 'the token has expired',
    '1013': 'the token is restricted to another IP address',
    '1014': 'the query id is not valid',
    '1015': 'the token is not valid',
    '1018': 'too many requests were made with this token',
}
_SIDES = {'BUY': Side.BUY, 'SELL': Side.SELL}
_MOMENT = re.compile(
    r'(\d{4})-?(\d{2})-?(\d{2})[; ,T](\d{2}):?(\d{2}):?(\d{2})(?: (?:EST|EDT))?'
)
_DAY = re.compile(r'(\d{4})-?(\d{2})-?(\d{2})')


class FlexError(RuntimeError):
    """The Flex report could not be read, or holds something the program refuses.

    A report that cannot be read is never taken as a report without trades.
    The message can be shown: it holds no token, query id or account id.
    """


@dataclass(frozen=True, slots=True)
class FlexTrade:
    """One execution as the Flex report shows it."""

    execution_id: str
    order_ref: str
    """Empty when the report shows no Order Reference for the trade."""
    contract_id: int
    side: Side
    quantity: int
    """Shares, more than zero whatever the side."""
    price: Decimal
    at: datetime
    day: date
    """The trade date, which is the session the execution belongs to."""


@dataclass(frozen=True, slots=True)
class FlexReport:
    """One account's statement in a Flex report."""

    first: date
    last: date
    """The report's period, both days included."""
    generated: datetime
    trades: tuple[FlexTrade, ...]

    def covers(self, day: date) -> bool:
        """Tell whether the report holds all of one session's trades.

        It does when the session lies in the report's period and the report
        was generated on a later day (design section 4.1).
        """
        made = self.generated.astimezone(REPORT_ZONE).date()
        return self.first <= day <= self.last and made > day


class FlexSource(Protocol):
    """Where the run gets the Flex report from (design section 4.7)."""

    def report(self, account: str) -> FlexReport:
        """Return the account's statement, or raise `FlexError`."""
        ...


def _numbers(pattern: re.Pattern[str], text: str) -> tuple[int, ...]:
    """Return the numbers a date or time is written with; none if it is not one."""
    found = pattern.fullmatch(text.strip())
    return tuple(int(part) for part in found.groups()) if found else ()


def _moment(text: str, name: str) -> datetime:
    """Read a date and time of the report, in the report's zone."""
    try:
        return datetime(*_numbers(_MOMENT, text), tzinfo=REPORT_ZONE)
    except TypeError, ValueError:
        message = f'the Flex report has a {name} the program cannot read'
        raise FlexError(message) from None


def _day(text: str, name: str) -> date:
    """Read a day of the report."""
    try:
        return date(*_numbers(_DAY, text))
    except TypeError, ValueError:
        message = f'the Flex report has a {name} the program cannot read'
        raise FlexError(message) from None


def _field(row: ET.Element, name: str) -> str:
    """Return one field of a row, which the query must include."""
    value = row.get(name)
    if value is None:
        message = (
            f'the Flex report lacks the field {name}; the query must include it '
            '(design section 4.10)'
        )
        raise FlexError(message)
    return value.strip()


def _number(row: ET.Element, name: str) -> Decimal:
    """Read a finite number of a row."""
    try:
        number = Decimal(_field(row, name))
    except InvalidOperation:
        number = Decimal('NaN')
    if not number.is_finite():
        message = f'the Flex report has a {name} that is not a number'
        raise FlexError(message)
    return number


def _trade(row: ET.Element, account: str) -> FlexTrade | None:
    """Read one row of the report; None for a row that is not an execution."""
    if _field(row, 'levelOfDetail').upper() != EXECUTION:
        return None
    if row.get('accountId', account).strip() != account:
        message = 'the Flex report holds a trade of another account'
        raise FlexError(message)
    side = _SIDES.get(_field(row, 'buySell').upper())
    if side is None:
        # A cancelled or corrected trade may carry another text here.
        message = 'the Flex report has a trade whose side the program does not know'
        raise FlexError(message)
    quantity = abs(_number(row, 'quantity'))
    contract = _number(row, 'conid')
    price = _number(row, 'price')
    whole = quantity == quantity.to_integral_value() and quantity > 0
    if not (whole and contract == contract.to_integral_value() and contract > 0):
        message = 'the Flex report has a trade without whole shares or a contract id'
        raise FlexError(message)
    execution_id = _field(row, 'execID')
    if not execution_id or price <= 0:
        message = 'the Flex report has a trade without an execution id or a price'
        raise FlexError(message)
    return FlexTrade(
        execution_id=execution_id,
        order_ref=_field(row, 'orderReference'),
        contract_id=int(contract),
        side=side,
        quantity=int(quantity),
        price=price,
        at=_moment(_field(row, 'dateTime'), 'trade time'),
        day=_day(_field(row, 'tradeDate'), 'trade date'),
    )


def _parse(data: bytes) -> ET.Element:
    """Parse one answer of the service, refusing what could expand or reach out."""
    if len(data) > MAX_BYTES or b'<!DOCTYPE' in data or b'<!ENTITY' in data:
        message = 'the Flex service sent an answer the program refuses to parse'
        raise FlexError(message)
    try:
        # No document type is in the data, so it declares no entity.
        return ET.fromstring(data)  # noqa: S314
    except ET.ParseError:
        message = 'the Flex service sent an answer that is not XML'
        raise FlexError(message) from None


def parse_report(data: bytes, account: str) -> FlexReport:
    """Read the account's statement out of a Flex report.

    Only rows at the execution level are trades; order and summary rows
    repeat them. A report without a statement for the account, with two of
    them, or with a row that cannot be read is refused whole.
    """
    root = _parse(data)
    if root.tag != 'FlexQueryResponse':
        message = 'the Flex service sent something that is not a report'
        raise FlexError(message)
    statements = [
        statement
        for statement in root.iter('FlexStatement')
        if statement.get('accountId', '').strip() == account
    ]
    if len(statements) != 1:
        message = 'the Flex report does not hold one statement for the account'
        raise FlexError(message)
    statement = statements[0]
    first = _day(_field(statement, 'fromDate'), 'first day')
    last = _day(_field(statement, 'toDate'), 'last day')
    if first > last:
        message = 'the Flex report ends before it begins'
        raise FlexError(message)
    trades = [_trade(row, account) for row in statement.iter('TradeConfirm')]
    return FlexReport(
        first=first,
        last=last,
        generated=_moment(_field(statement, 'whenGenerated'), 'generation time'),
        trades=tuple(trade for trade in trades if trade is not None),
    )


def fetch_from_ib(url: str) -> bytes:
    """Fetch one address of IB's Flex Web Service over HTTPS.

    The second address comes from IB's first answer. The token goes to no
    host but IB's, whatever that answer says.
    """
    parts = urlsplit(url)
    host = parts.hostname or ''
    if parts.scheme != 'https' or not (host == IB_HOST or host.endswith(f'.{IB_HOST}')):
        message = 'the Flex service named an address that is not IB over HTTPS'
        raise FlexError(message)
    # IB refuses a request without a User-Agent; any value does.
    request = Request(url, headers={'User-Agent': 'python-urllib'})  # noqa: S310 - HTTPS to IB only, checked above
    try:
        with urlopen(request, timeout=REQUEST_SECONDS) as answer:  # noqa: S310 - as above
            return answer.read(MAX_BYTES + 1)
    except (URLError, TimeoutError, OSError) as error:
        # The error's own text can hold the address, and the address the token.
        message = f'the Flex service could not be reached: {type(error).__name__}'
        raise FlexError(message) from None


def _text(root: ET.Element, name: str) -> str:
    """Return the text of one element of the service's answer, or an empty text."""
    found = root.find(name)
    return (found.text or '').strip() if found is not None else ''


def _refusal(root: ET.Element) -> FlexError:
    """Turn the service's refusal into an error that names its code."""
    code = _text(root, 'ErrorCode')
    code = code if code.isascii() and code.isdigit() else 'unknown'
    meaning = _MEANING.get(code, "see the list of codes in IB's Flex Web Service guide")
    return FlexError(f'the Flex service refused with code {code}: {meaning}')


class FlexWebService:
    """IB's Flex Web Service, version 3: ask for the report, then fetch it."""

    def __init__(
        self,
        token: str,
        query_id: str,
        *,
        fetch: Callable[[str], bytes] = fetch_from_ib,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Remember the token and the query; nothing is requested yet."""
        self._token = token
        self._query_id = query_id
        self._fetch = fetch
        self._sleep = sleep

    @override
    def __repr__(self) -> str:
        """Show nothing of the token or the query."""
        return 'FlexWebService()'

    def _address(self, base: str, query: str) -> str:
        return f'{base}?{urlencode({"t": self._token, "q": query, "v": "3"})}'

    def report(self, account: str) -> FlexReport:
        """Ask IB to generate the report and read the account's statement.

        IB answers the first request with a reference and an address; the
        statement is ready there a little later, so the second request is
        tried a few times, with longer waits, and then given up.
        """
        asked = _parse(self._fetch(self._address(SEND_URL, self._query_id)))
        if _text(asked, 'Status') != 'Success':
            raise _refusal(asked)
        reference, base = _text(asked, 'ReferenceCode'), _text(asked, 'Url')
        if not (reference and base):
            message = 'the Flex service gave no reference for the report'
            raise FlexError(message)
        for wait in WAITS:
            self._sleep(wait)
            data = self._fetch(self._address(base, reference))
            root = _parse(data)
            if root.tag == 'FlexQueryResponse':
                return parse_report(data, account)
            if _text(root, 'ErrorCode') not in _NOT_READY:
                raise _refusal(root)
        message = 'the Flex service did not have the report ready in time'
        raise FlexError(message)


class NoFlex:
    """The Flex source of an installation that has no query or token."""

    def __init__(self, reason: str) -> None:
        """Remember why no report can be read."""
        self._reason = reason

    def report(self, account: str) -> FlexReport:
        """Raise `FlexError` with the reason."""
        del account
        raise FlexError(self._reason)


def _dotenv(path: Path) -> dict[str, str]:
    """Read `KEY=VALUE` lines from a git-ignored `.env` file, if it exists."""
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines()
    except OSError, UnicodeDecodeError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.removeprefix('export ').partition('=')
        if separator and key.strip() and not key.lstrip().startswith('#'):
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _usable(values: Iterable[str]) -> bool:
    """Tell whether a token and a query id are plain text that fits an address."""
    return all(
        value and value.isascii() and value.isalnum() and len(value) <= MAX_SECRET
        for value in values
    )


def source_from(environment: Mapping[str, str], dotenv: Path) -> FlexSource:
    """Build the Flex source from the environment, then from a `.env` file.

    The token and the query id are secrets of the owner's and are read from
    nowhere else (AGENTS.md). Without them the run works as before the Flex
    report existed and says that it was not read.
    """
    kept = _dotenv(dotenv)
    token = environment.get(TOKEN_NAME) or kept.get(TOKEN_NAME, '')
    query_id = environment.get(QUERY_NAME) or kept.get(QUERY_NAME, '')
    if not (token and query_id):
        return NoFlex(f'{TOKEN_NAME} and {QUERY_NAME} are not set')
    if not _usable((token, query_id)):
        return NoFlex(f'{TOKEN_NAME} or {QUERY_NAME} is not letters and digits')
    return FlexWebService(token, query_id)
