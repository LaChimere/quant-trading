"""The Flex report: IB's Trade Confirmation Flex query (design sections 4.1 and 4.10).

The API shows executions for the current day only. Older fills come from a
Flex query the owner creates once, read over IB's Flex Web Service with a
token. This module holds the port's records, the parser of the report and
the client of the service. Design section 4.10 records the paper checks.

Nothing here shows the token, the query id or an account id: every
`FlexError` message is written here, and IB's own message text is left out.
"""

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from http.client import HTTPException
from typing import NoReturn, Protocol, override
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo
lazy from collections.abc import Callable, Iterable, Mapping
lazy from pathlib import Path

from quant_trading.common.checks import EXACT, require_amount
from quant_trading.common.records import Commission, DailyValue, Distribution
from quant_trading.orders.planning import Side

_SERVICE = 'https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService'
SEND_URL = f'{_SERVICE}/SendRequest'
STATEMENT_URL = f'{_SERVICE}/GetStatement'
"""The two addresses of IB's guide. The address in IB's first answer is not used."""
IB_HOST = 'interactivebrokers.com'
TOKEN_NAME = 'QT_FLEX_TOKEN'  # noqa: S105 - the name of the variable, not a token
QUERY_NAME = 'QT_FLEX_QUERY_ID'
REPORT_ZONE = ZoneInfo('America/New_York')
"""The zone the report's times are read in; IB's reports use Eastern time (inferred)."""
REQUEST_SECONDS = 15.0
"""How long one wait for the service may take, and one whole answer twice that."""
WAITS = (2.0, 3.0, 5.0, 8.0, 12.0)
"""Seconds before each try to fetch the statement; IB allows 10 requests a minute."""
MAX_BYTES = 20_000_000
_MAX_NUMBER_LENGTH = 32
MAX_ACTIVITY_ROWS = 2000
_CONTRACT_DIGITS = 12
MAX_SECRET = 128
EXECUTION = 'EXECUTION'
_SUMMARY_LEVELS = frozenset({'ORDER', 'SYMBOL_SUMMARY'})
"""The levels of detail above an execution, whose rows repeat the executions."""
TRADE_CONFIRMATION = 'TCF'
"""The `type` of a Trade Confirmation Flex query's report; an Activity query's is `AF`."""
STOCK = 'STK'

_NOT_READY = frozenset({'1001', '1004', '1009', '1019', '1021'})
_MEANING = {
    '1003': 'the statement is not available',
    '1005': "the statement's data is not ready yet",
    '1006': "the statement's data is not ready yet",
    '1007': "the statement's data is not ready yet",
    '1008': "the statement's data is not ready yet",
    '1010': 'the query is of a kind IB no longer supports',
    '1011': 'the service account is inactive',
    '1016': 'the account is not valid',
    '1017': 'the reference is not valid',
    '1020': 'the request could not be validated',
    '1012': 'the token has expired',
    '1013': 'the token is restricted to another IP address',
    '1014': 'the query id is not valid',
    '1015': 'the token is not valid',
    '1018': 'too many requests were made with this token',
}
_SIDES = {'BUY': (Side.BUY, 1), 'SELL': (Side.SELL, -1)}
_MOMENT = re.compile(r'(\d{4})(\d{2})(\d{2});(\d{2})(\d{2})(\d{2})', re.ASCII)
_DAY = re.compile(r'(\d{4})(\d{2})(\d{2})', re.ASCII)
_DECIMAL = re.compile(r'-?\d+(\.\d+)?', re.ASCII)
_OTHER_ROWS = ('Trade', 'Order', 'SymbolSummary')
"""Rows of other sections and levels; a report with any is not the query the program needs."""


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

    def report(
        self, account: str, *, period: tuple[date, date] | None = None
    ) -> FlexReport:
        """Request inclusive dates or the saved query's default period."""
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
        message = (
            f'the Flex report has a {name} the program cannot read, expected yyyyMMdd'
        )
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
    """Read a plain decimal number of a row: digits, a point, a sign and nothing else."""
    text = _field(row, name)
    if not _DECIMAL.fullmatch(text):
        message = f'the Flex report has a {name} that is not a number in plain decimal format (no commas or exponent)'
        raise FlexError(message)
    return Decimal(text)


def _trade(row: ET.Element, account: str) -> FlexTrade | None:
    """Read one row of the report; None for a row that is not an execution."""
    level = _field(row, 'levelOfDetail').upper()
    if level in _SUMMARY_LEVELS:
        return None
    if level != EXECUTION:
        # A level IB adds later could hold executions under another name.
        message = (
            'the Flex report has a row at a level of detail the program does not know'
        )
        raise FlexError(message)
    if _field(row, 'accountId') != account:
        message = 'the Flex report holds a trade of another account'
        raise FlexError(message)
    if _field(row, 'assetCategory') != STOCK:
        message = 'the Flex report holds a trade that is not in a stock or an ETF'
        raise FlexError(message)
    side, sign = _SIDES.get(_field(row, 'buySell').upper(), (None, 0))
    if side is None:
        # A cancelled or corrected trade may carry another text here.
        message = 'the Flex report has a trade whose side the program does not know'
        raise FlexError(message)
    shares = _number(row, 'quantity')
    contract = _number(row, 'conid')
    price = _number(row, 'price')
    # Judged on the number as written: arithmetic on it rounds to 28 digits.
    whole = shares == shares.to_integral_value() and (shares > 0) == (sign > 0)
    whole = whole and shares != 0
    quantity = abs(int(shares)) if whole else 0
    if not (whole and contract == contract.to_integral_value() and contract > 0):
        # The paper report shows positive buys and negative sells.
        message = (
            "the Flex report has a trade without whole shares of its side's sign "
            'or without a contract id'
        )
        raise FlexError(message)
    execution_id = _field(row, 'execID')
    if not execution_id or price <= 0:
        message = 'the Flex report has a trade without an execution id or a price'
        raise FlexError(message)
    # Read only to hold the query to the fields of design section 4.10.
    _field(row, 'orderID')
    reference = row.get('orderReference')
    if reference is None:
        _field(row, 'orderReference')
    at = _moment(_field(row, 'dateTime'), 'trade time')
    day = _day(_field(row, 'tradeDate'), 'trade date')
    if at.date() != day:
        # A trade of an overnight session would differ; the program sends none.
        message = 'the Flex report has a trade whose time is not on its trade date'
        raise FlexError(message)
    return FlexTrade(
        execution_id=execution_id,
        # As written: a reference with a space added is another reference.
        order_ref=reference or '',
        contract_id=int(contract),
        side=side,
        quantity=quantity,
        price=price,
        at=at,
        day=day,
    )


_DECLARATION = re.compile(r'\s*<\?xml\s')
"""How an answer begins when it has the XML declaration, the one instruction taken."""


def _parse(data: bytes) -> ET.Element:
    """Parse one answer of the service, refusing what could expand or reach out.

    The answer must be UTF-8. It is parsed as text, so an encoding it
    declares for itself cannot hide a document type from the check.
    """
    refused = FlexError('the Flex service sent an answer the program refuses to parse')
    if len(data) > MAX_BYTES or b'\x00' in data:
        raise refused
    try:
        # A byte order mark before the declaration is part of neither.
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise refused from None
    if '<!DOCTYPE' in text or '<!ENTITY' in text or text.startswith('\ufeff'):
        raise refused
    # The parser drops processing instructions, so one could carry what the
    # layout check then never sees. Only the XML declaration is taken.
    if text.count('<?') > bool(_DECLARATION.match(text)):
        raise refused
    try:
        # No document type is in the text, so it declares no entity.
        return ET.fromstring(text)  # noqa: S314
    except ET.ParseError:
        message = 'the Flex service sent an answer that is not XML'
        raise FlexError(message) from None


def _one(parent: ET.Element, path: str) -> ET.Element:
    rows = parent.findall(path)
    if len(rows) != 1:
        message = f'expected one {path} per daily Activity statement'
        raise FlexError(message)
    return rows[0]


def _activity_amount(row: ET.Element, name: str) -> Decimal:
    """Apply the project's bounded decimal contract before summing Activity fields."""
    raw = _field(row, name)
    if len(raw) <= _MAX_NUMBER_LENGTH and _DECIMAL.fullmatch(raw):
        try:
            return require_amount(name, Decimal(raw), negative=True)
        except ValueError:
            pass
    message = f'invalid Activity amount in {name}: expected fewer than 19 integer digits and at most 12 decimals'
    raise FlexError(message)


def _contract(row: ET.Element) -> int:
    text = _field(row, 'conid')
    if not (
        text.isascii()
        and text.isdigit()
        and len(text) <= _CONTRACT_DIGITS
        and int(text) > 0
    ):
        message = 'invalid Activity instrument'
        raise FlexError(message)
    return int(text)


def _currency(row: ET.Element) -> None:
    if _field(row, 'currency') != 'USD':
        message = 'expected USD in Activity detail'
        raise FlexError(message)


def _accruals(
    statement: ET.Element, day: date
) -> tuple[frozenset[int] | None, list[Distribution]]:
    if statement.find('ChangeInDividendAccruals') is None:
        return None, []
    contracts: set[int] = set()
    accruals: list[Distribution] = []
    for row in _one(statement, 'ChangeInDividendAccruals'):
        if row.tag != 'ChangeInDividendAccrual':
            message = 'unexpected dividend accrual row'
            raise FlexError(message)
        ex = _day(_field(row, 'exDate'), 'ex date')
        contract = _contract(row)
        if _field(row, 'code') not in {'Po', 'Re'}:
            message = 'expected Po or Re in Change in Dividend Accruals'
            raise FlexError(message)
        quantity = _activity_amount(row, 'quantity')
        if quantity > 0 and row.get('code') != 'Re':
            contracts.add(contract)
        _currency(row)
        if row.get('fee') and _activity_amount(row, 'fee'):
            message = 'unsupported dividend accrual fee'
            raise FlexError(message)
        if not quantity:
            if _activity_amount(row, 'grossAmount') or _activity_amount(row, 'tax'):
                message = 'nonzero accrual on zero shares'
                raise FlexError(message)
            continue
        accruals.append(
            Distribution(
                contract,
                'accrual',
                day,
                _activity_amount(row, 'grossAmount'),
                _activity_amount(row, 'tax'),
                ex_date=ex,
                pay_date=_day(_field(row, 'payDate'), 'pay date'),
                action=row.get('actionID', ''),
                transaction=row.get('transactionID', ''),
                code=_field(row, 'code'),
            )
        )
    return frozenset(contracts), accruals


def _payments(statement: ET.Element) -> list[Distribution]:
    payments: list[Distribution] = []
    for row in statement.findall('CashTransactions/CashTransaction'):
        kind = _field(row, 'type')
        if kind not in {'Dividends', 'Withholding Tax'}:
            message = 'unsupported cash transaction (check payment in lieu, fees or transfers). Select dividends and withholding only'
            raise FlexError(message)
        _currency(row)
        amount = _activity_amount(row, 'amount')
        paid = _day(_field(row, 'dateTime').partition(';')[0], 'payment date')
        payments.append(
            Distribution(
                _contract(row),
                'cash',
                paid,
                amount if kind == 'Dividends' else Decimal(0),
                amount if kind == 'Withholding Tax' else Decimal(0),
                action=row.get('actionID', ''),
                transaction=row.get('transactionID', ''),
                original=row.get('originalTransactionID')
                or row.get('origTransactionID', ''),
                code=row.get('code', ''),
            )
        )
    return payments


def _commissions(statement: ET.Element) -> tuple[Commission, ...]:
    charges: list[Commission] = []
    for row in statement.findall('Trades/Trade'):
        if _field(row, 'levelOfDetail') != EXECUTION:
            message = 'select executions only in Activity Trades'
            raise FlexError(message)
        _currency(row)
        if (
            _field(row, 'ibCommissionCurrency') != 'USD'
            or _activity_amount(row, 'ibCommission') > 0
        ):
            message = 'Activity Trades requires non-positive IB Commission in USD'
            raise FlexError(message)
        if not _field(row, 'ibExecID') or not _field(row, 'orderReference'):
            message = 'empty IB Execution ID or Order Reference in Activity Trades'
            raise FlexError(message)
        charges.append(
            Commission(
                _contract(row),
                _field(row, 'ibExecID'),
                _field(row, 'orderReference'),
                _activity_amount(row, 'ibCommission'),
            )
        )
    return tuple(charges)


def _check_activity_fields(statement: ET.Element, change: ET.Element) -> None:
    for section, entry in (
        ('Trades', 'Trade'),
        ('CashTransactions', 'CashTransaction'),
    ):
        if statement.find(section) is not None and any(
            row.tag != entry for row in _one(statement, section)
        ):
            message = f'expected only {entry} detail rows in {section}'
            raise FlexError(message)
    if _activity_amount(change, 'commissions') > 0:
        message = 'positive Change in NAV commissions, verify commission signs'
        raise FlexError(message)
    included = {
        'accountId',
        'currency',
        'model',
        'acctAlias',
        'fromDate',
        'toDate',
        'reportDate',
        'startingValue',
        'endingValue',
        'commissions',
        'dividends',
        'withholdingTax',
        'depositsWithdrawals',
        'interest',
        'changeInDividendAccruals',
        'changeInInterestAccruals',
        'mtm',
        'assetTransfers',
        'twr',
        'realized',
        'changeInUnrealized',
    }
    for name in change.attrib.keys() - included:
        if not re.fullmatch('[A-Za-z][A-Za-z0-9]{0,49}', name):
            message = 'unexpected Change in NAV attribute'
            raise FlexError(message)
        if change.get(name) and _activity_amount(change, name):
            message = f'unsupported Change in NAV field {name} is nonzero'
            raise FlexError(message)


def _daily_value(statement: ET.Element, account: str) -> DailyValue:
    day = _day(_field(statement, 'fromDate'), 'first day')
    if _day(_field(statement, 'toDate'), 'last day') != day:
        message = 'Activity Flex requires one statement per day'
        raise FlexError(message)
    if any(row.get('accountId', account) != account for row in statement.iter()) or (
        _field(statement, 'accountId') != account
        or _field(_one(statement, 'AccountInformation'), 'currency') != 'USD'
    ):
        message = 'expected the configured paper account in USD'
        raise FlexError(message)
    generated = _moment(
        _field(statement, 'whenGenerated'), 'Activity generation time (yyyyMMdd;HHmmss)'
    )
    if generated.date() <= day:
        message = (
            f'Activity statement for {day} must be generated on a later Eastern date'
        )
        raise FlexError(message)
    equity = _one(statement, 'EquitySummaryInBase/EquitySummaryByReportDateInBase')
    change = _one(statement, 'ChangeInNAV')
    nav = _activity_amount(equity, 'total')
    if _day(_field(equity, 'reportDate'), 'report date') != day or (
        nav != _activity_amount(change, 'endingValue')
    ):
        message = f'Activity date or NAV mismatch on {day}'
        raise FlexError(message)
    _check_activity_fields(statement, change)
    interest = _activity_amount(equity, 'interestAccruals')
    dividends = _activity_amount(equity, 'dividendAccruals')
    if (
        _activity_amount(equity, 'cash')
        + _activity_amount(equity, 'stock')
        + interest
        + dividends
        != nav
    ):
        message = f'cash + stock + interestAccruals + dividendAccruals differs from NAV on {day}'
        raise FlexError(message)
    contracts, accruals = _accruals(statement, day)
    return DailyValue(
        day,
        _activity_amount(change, 'startingValue'),
        nav,
        _activity_amount(equity, 'cash'),
        _activity_amount(equity, 'stock'),
        _activity_amount(change, 'commissions'),
        _activity_amount(change, 'dividends'),
        _activity_amount(change, 'withholdingTax'),
        _activity_amount(change, 'depositsWithdrawals'),
        _activity_amount(change, 'interest'),
        _activity_amount(change, 'changeInDividendAccruals'),
        _activity_amount(change, 'changeInInterestAccruals'),
        contracts,
        tuple(accruals + _payments(statement)),
        _commissions(statement),
        asset_transfer=_activity_amount(change, 'assetTransfers')
        if change.get('assetTransfers')
        else None,
        generated=generated,
        interest_balance=interest,
        dividend_balance=dividends,
        cash_section=statement.find('CashTransactions') is not None,
        trades_section=statement.find('Trades') is not None,
    )


def activity_days(data: bytes, account: str) -> list[DailyValue]:
    """Read daily Activity statements. A period's cash totals cannot fill daily rows."""
    root = _parse(data)
    statements = root.findall('FlexStatements/FlexStatement')
    if root.tag != 'FlexQueryResponse' or root.get('type') != 'AF' or not statements:
        message = 'expected Activity Flex XML with daily statements'
        raise FlexError(message)
    if sum(1 for _ in root.iter()) > MAX_ACTIVITY_ROWS:
        message = f'Activity XML exceeds {MAX_ACTIVITY_ROWS} elements, split the export'
        raise FlexError(message)
    with localcontext(EXACT):
        return [_daily_value(statement, account) for statement in statements]


def _local(element: ET.Element) -> str:
    """Return an element's name without its namespace, in lower case."""
    return element.tag.rpartition('}')[2].lower()


_ROOT_FIELDS = frozenset({'queryName', 'type'})
_CONTAINER_FIELDS = frozenset({'count'})
_STATEMENT_FIELDS = frozenset(
    {'accountId', 'fromDate', 'toDate', 'period', 'whenGenerated'}
)


def _require_layout(root: ET.Element) -> None:
    """Refuse a report that holds anything beside the rows the program reads.

    The report is the root, one `FlexStatements` in it, a `FlexStatement`
    per account, one `TradeConfirms` in each and `TradeConfirm` rows in
    that, each of its statement's account. Every element has only the
    attributes the program knows, apart from the rows, and there is no text
    between them. Anything else could be a trade the program does not read:
    an element of another name, spelling or namespace, a row inside another
    or outside its section, a trade's fields written on a section or a
    statement, a statement that names its account in another attribute, or
    text. The report would then pass for one with fewer trades than it has.
    """
    containers = list(root)
    if len(containers) != 1 or containers[0].tag != 'FlexStatements':
        _refuse_beside('an element in the report that is not the one FlexStatements')
    _only(root, _ROOT_FIELDS)
    _only(containers[0], _CONTAINER_FIELDS)
    seen = [root, containers[0]]
    for statement in containers[0]:
        if statement.tag != 'FlexStatement':
            _refuse_beside(
                'an element among the statements that is not a FlexStatement'
            )
        sections = list(statement)
        if len(sections) != 1 or sections[0].tag != 'TradeConfirms':
            _refuse_beside(
                'an element in a statement that is not the one TradeConfirms'
            )
        _only(statement, _STATEMENT_FIELDS)
        _only(sections[0], frozenset())
        owner = statement.get('accountId', '').strip()
        if not owner:
            _refuse_beside('a statement without an accountId')
        rows = list(sections[0])
        for row in rows:
            if row.tag != 'TradeConfirm' or len(row):
                _refuse_beside(
                    'an element in a section that is not a TradeConfirm, or one '
                    'inside a TradeConfirm'
                )
            # Every row names its account, in every statement: one that
            # named it in another field could be this account's trade.
            if _field(row, 'accountId') != owner:
                message = 'the Flex report holds a trade of another account'
                raise FlexError(message)
        seen += [statement, sections[0], *rows]
    if any((part or '').strip() for one in seen for part in (one.text, one.tail)):
        _refuse_beside('text between the elements')


_NAME = re.compile(r'[A-Za-z]{1,40}')
"""An attribute name that may be shown: letters only, so never an account id."""


def _refuse_beside(what: str) -> NoReturn:
    """Refuse a report that is not laid out as the program reads it.

    The message says what kind of thing is there, so that the owner can tell
    a setting of the query from a change the program needs; never a value.
    """
    message = (
        'the Flex report holds something beside the trade confirmations of '
        f'its statements: {what}'
    )
    raise FlexError(message)


def _only(element: ET.Element, known: frozenset[str]) -> None:
    """Refuse an element that has an attribute the program does not know."""
    for name in element.attrib:
        if name not in known:
            shown = name if _NAME.fullmatch(name) else 'one with an unusual name'
            where = element.tag.rpartition('}')[2]
            _refuse_beside(f'the attribute {shown} on {where}')


def _statement(root: ET.Element, account: str) -> ET.Element:
    """Return the account's statement of a Trade Confirmation report.

    A report of another kind of query, or of a query without the Trade
    Confirmation section, holds no row the program reads and would pass
    for a report without trades; so would one with order rows only.
    """
    if root.tag != 'FlexQueryResponse':
        message = 'the Flex service sent something that is not a report'
        raise FlexError(message)
    if root.get('type', '').strip() != TRADE_CONFIRMATION:
        message = 'the Flex report is not that of a Trade Confirmation Flex query'
        raise FlexError(message)
    statements = [
        statement
        for statement in root.iter()
        if _local(statement) == 'flexstatement'
        and statement.get('accountId', '').strip() == account
    ]
    if len(statements) != 1 or statements[0].tag != 'FlexStatement':
        message = 'the Flex report does not hold one statement for the account'
        raise FlexError(message)
    statement = statements[0]
    if len(statement.findall('TradeConfirms')) != 1 or any(
        True for name in _OTHER_ROWS for _ in statement.iter(name)
    ):
        message = (
            'the Flex report does not hold the one section of trade '
            'confirmations the program reads'
        )
        raise FlexError(message)
    _require_layout(root)
    return statement


def _trades(statement: ET.Element, account: str) -> tuple[FlexTrade, ...]:
    """Read the statement's executions, each once and inside the period."""
    (section,) = statement.findall('TradeConfirms')
    rows = list(section)
    read = [_trade(row, account) for row in rows]
    trades = tuple(trade for trade in read if trade is not None)
    if rows and not trades:
        message = (
            'the Flex report holds rows and none at the execution level; the '
            'query must include executions (design section 4.10)'
        )
        raise FlexError(message)
    if len({trade.execution_id for trade in trades}) != len(trades):
        message = 'the Flex report holds an execution id twice'
        raise FlexError(message)
    pairs = list(zip(rows, read, strict=True))
    executions = {trade.execution_id for trade in trades} | {''}
    orders = {_field(row, 'orderID') for row, trade in pairs if trade is not None}
    if any(
        (row.get('execID') or '').strip() not in executions
        or (row.get('orderID') or '').strip() not in orders | {''}
        for row, trade in pairs
        if trade is None
    ):
        # A row above the execution level repeats executions; one that names
        # an execution or an order that no execution row has would be a
        # trade left unread.
        message = (
            'the Flex report has a summary row for an execution or an order '
            'that it does not hold at the execution level'
        )
        raise FlexError(message)
    return trades


def parse_report(data: bytes, account: str) -> FlexReport:
    """Read the account's statement out of a Flex report.

    Only rows at the execution level are trades; order rows repeat them. A
    report that is not one Trade Confirmation statement of the account, or
    that has a row the program cannot read, is refused whole.
    """
    statement = _statement(_parse(data), account)
    first = _day(_field(statement, 'fromDate'), 'first day')
    last = _day(_field(statement, 'toDate'), 'last day')
    if first > last:
        message = 'the Flex report ends before it begins'
        raise FlexError(message)
    trades = _trades(statement, account)
    if not all(first <= trade.day <= last for trade in trades):
        message = 'the Flex report holds a trade outside its period'
        raise FlexError(message)
    return FlexReport(
        first=first,
        last=last,
        generated=_moment(_field(statement, 'whenGenerated'), 'generation time'),
        trades=trades,
    )


class _NoRedirect(HTTPRedirectHandler):
    """Follow no redirect: the token goes to the address asked and no other."""

    @override
    def redirect_request(self, *arguments: object, **named: object) -> None:
        del arguments, named


def _read(request: Request) -> bytes:
    """Read one whole answer, within a bound on the time it may take."""
    ends = time.monotonic() + 2 * REQUEST_SECONDS
    parts: list[bytes] = []
    size = 0
    with build_opener(_NoRedirect).open(request, timeout=REQUEST_SECONDS) as answer:
        while size <= MAX_BYTES:
            part = answer.read1(65536)
            if not part:
                break
            parts.append(part)
            size += len(part)
            if time.monotonic() > ends:
                raise TimeoutError
    return b''.join(parts)


def fetch_from_ib(url: str) -> bytes:
    """Fetch one address of IB's Flex Web Service over HTTPS.

    The token goes to no host but IB's, and a redirect is not followed.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
    except ValueError:
        parts, host = None, ''
    if (
        parts is None
        or parts.scheme != 'https'
        or not (host == IB_HOST or host.endswith(f'.{IB_HOST}'))
    ):
        message = 'the address of the Flex service is not IB over HTTPS'
        raise FlexError(message)
    try:
        # IB refuses a request without a User-Agent; any value does.
        request = Request(url, headers={'User-Agent': 'python-urllib'})  # noqa: S310 - HTTPS to IB only, checked above
        return _read(request)
    except (OSError, HTTPException, ValueError) as error:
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
        self._next_activity = 0.0

    @override
    def __repr__(self) -> str:
        """Show nothing of the token or the query."""
        return 'FlexWebService()'

    def _address(self, base: str, query: str) -> str:
        return f'{base}?{urlencode({"t": self._token, "q": query, "v": "3"})}'

    def report(
        self, account: str, *, period: tuple[date, date] | None = None
    ) -> FlexReport:
        """Read the Trade Confirmation report."""
        return parse_report(self._download(period), account)

    def activity(self, account: str, day: date) -> DailyValue:
        """Fetch one session per request. IB permits ten requests a minute."""
        wait = self._next_activity - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._next_activity = time.monotonic() + 6.1
        rows = activity_days(self._download((day, day)), account)
        if len(rows) != 1 or rows[0].day != day:
            message = f'expected one Activity Flex statement for {day}'
            raise FlexError(message)
        return rows[0]

    def _download(self, period: tuple[date, date] | None) -> bytes:
        """Ask IB to generate a report and fetch the XML.

        IB answers the first request with a reference; the statement is
        ready a little later, so the second request is tried a few times,
        with longer waits, and then given up.
        """
        address = self._address(SEND_URL, self._query_id)
        if period is not None:
            first, last = period
            if first > last:
                message = 'the requested Flex period ends before it begins'
                raise FlexError(message)
            address += f'&fd={first:%Y%m%d}&td={last:%Y%m%d}'
        asked = _parse(self._fetch(address))
        if _text(asked, 'Status') != 'Success':
            raise _refusal(asked)
        reference = _text(asked, 'ReferenceCode')
        if not (reference.isascii() and reference.isalnum()):
            message = 'the Flex service gave no reference for the report'
            raise FlexError(message)
        for wait in WAITS:
            self._sleep(wait)
            data = self._fetch(self._address(STATEMENT_URL, reference))
            root = _parse(data)
            if root.tag == 'FlexQueryResponse':
                return data
            if _text(root, 'ErrorCode') not in _NOT_READY:
                raise _refusal(root)
        message = 'the Flex service did not have the report ready in time'
        raise FlexError(message)


class NoFlex:
    """The Flex source of an installation that has no query or token."""

    def __init__(self, reason: str) -> None:
        """Remember why no report can be read."""
        self._reason = reason

    def report(
        self, account: str, *, period: tuple[date, date] | None = None
    ) -> FlexReport:
        """Raise `FlexError` with the reason."""
        del account, period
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


def activity_source(
    environment: Mapping[str, str], dotenv: Path, query_id: str
) -> FlexWebService:
    """Use the existing Flex token with the paper configuration's Activity query."""
    token = environment.get(TOKEN_NAME) or _dotenv(dotenv).get(TOKEN_NAME, '')
    if not query_id.isdigit() or not _usable((query_id,)):
        message = 'flex.activity_query_id must be the numeric Activity query ID'
        raise FlexError(message)
    if not _usable((token,)):
        message = f'{TOKEN_NAME} is missing or invalid'
        raise FlexError(message)
    return FlexWebService(token, query_id)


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
