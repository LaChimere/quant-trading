"""The Flex report: its parser, the two requests of the service and its secrets.

Every account id, token and report here is invented (design section 4.10).
"""

import io
from datetime import date, datetime
from decimal import Decimal
from http.client import HTTPMessage, IncompleteRead, InvalidURL
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request

import pytest

from quant_trading.broker import flex
from quant_trading.broker.flex import (
    QUERY_NAME,
    REPORT_ZONE,
    SEND_URL,
    STATEMENT_URL,
    TOKEN_NAME,
    WAITS,
    FlexError,
    FlexReport,
    FlexWebService,
    NoFlex,
    fetch_from_ib,
    parse_report,
    source_from,
)
from quant_trading.orders.planning import Side

if TYPE_CHECKING:
    from pathlib import Path

ACCOUNT = 'DU0000001'
TOKEN = 'inventedtoken0123456789'  # noqa: S105 - invented
QUERY = '1234567'
REF = 'qt-paper-20261204-1-1'
ELSEWHERE = 'https://gdcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement'
ROW = {
    'accountId': ACCOUNT,
    'assetCategory': 'STK',
    'conid': '756733',
    'buySell': 'BUY',
    'quantity': '10',
    'price': '431.25',
    'dateTime': '20261207;093001',
    'tradeDate': '20261207',
    'execID': '0000e0d5.6596b4c1.01.01',
    'orderID': '5',
    'orderReference': REF,
    'levelOfDetail': 'EXECUTION',
}


def row(**changes: str | None) -> str:
    """Return one trade confirmation, with some fields changed or left out."""
    fields: dict[str, str | None] = {**ROW, **changes}
    shown = ' '.join(
        f'{name}="{value}"' for name, value in fields.items() if value is not None
    )
    return f'<TradeConfirm {shown} />'


def statement(
    *rows: str,
    account: str = ACCOUNT,
    dates: str = 'fromDate="20261201" toDate="20261207"',
    generated: str = '20261208;060000',
) -> str:
    """Return one account's statement."""
    return (
        f'<FlexStatement accountId="{account}" {dates} period="LastWeek" '
        f'whenGenerated="{generated}"><TradeConfirms>{"".join(rows)}'
        '</TradeConfirms></FlexStatement>'
    )


def response(*statements: str, kind: str = 'TCF') -> bytes:
    """Return a whole report."""
    return (
        f'<FlexQueryResponse queryName="invented" type="{kind}"><FlexStatements '
        f'count="{len(statements)}">{"".join(statements)}</FlexStatements>'
        '</FlexQueryResponse>'
    ).encode()


def read(*rows: str, **changes: str) -> FlexReport:
    """Parse a report of one statement."""
    return parse_report(response(statement(*rows, **changes)), ACCOUNT)


def test_a_report_is_read_with_its_period_and_its_trades():
    """Times are read in Eastern time; the quantity is shares whatever the side."""
    report = read(row())

    assert (report.first, report.last) == (date(2026, 12, 1), date(2026, 12, 7))
    assert report.generated == datetime(2026, 12, 8, 6, 0, tzinfo=REPORT_ZONE)
    (trade,) = report.trades
    assert trade.execution_id == '0000e0d5.6596b4c1.01.01'
    assert trade.order_ref == REF
    assert (trade.contract_id, trade.side, trade.quantity) == (756733, Side.BUY, 10)
    assert trade.price == Decimal('431.25')
    assert trade.at == datetime(2026, 12, 7, 9, 30, 1, tzinfo=REPORT_ZONE)
    assert trade.day == date(2026, 12, 7)


def test_a_sell_is_read_with_a_positive_quantity():
    """IB shows the shares of a sell below zero."""
    (trade,) = read(row(buySell='SELL', quantity='-10')).trades

    assert (trade.side, trade.quantity) == (Side.SELL, 10)


def test_rows_above_the_execution_level_are_not_trades():
    """An order row and a summary row repeat the executions."""
    report = read(
        row(), row(levelOfDetail='ORDER'), row(levelOfDetail='SYMBOL_SUMMARY')
    )

    assert len(report.trades) == 1


def test_a_trade_without_an_order_reference_is_kept_as_such():
    """Recovery decides what it means; the parser does not drop it."""
    (trade,) = read(row(orderReference='')).trades

    assert trade.order_ref == ''


@pytest.mark.parametrize(
    ('generated', 'day', 'covers'),
    [
        ('20261208;000001', date(2026, 12, 7), True),
        ('20261207;235959', date(2026, 12, 7), False),
        ('20261208;060000', date(2026, 12, 1), True),
        ('20261208;060000', date(2026, 11, 30), False),
        ('20261209;060000', date(2026, 12, 8), False),
    ],
)
def test_a_report_covers_a_session_in_its_period_made_on_a_later_day(
    generated: str, day: date, *, covers: bool
):
    """Design section 4.1: the session inside the period, the report made later."""
    assert read(generated=generated).covers(day) is covers


@pytest.mark.parametrize(
    'rows',
    [
        row().replace('<TradeConfirm ', '<Execution '),
        row().replace('<TradeConfirm ', '<TradeConfirm xmlns="urn:invented" '),
        row() + '<Note />',
        f'<Group>{row()}</Group>',
        row().replace('/>', f'>{row(execID="0000e0d5.6596b4c2.01.01")}</TradeConfirm>'),
        row().replace(
            '/>',
            '><TradeConfirm xmlns="urn:invented" /></TradeConfirm>',
        ),
    ],
)
def test_a_row_of_another_name_or_place_refuses_the_whole_report(rows: str):
    """It could be a trade the program does not read; the section is not empty then."""
    with pytest.raises(FlexError, match='something beside the trade confirmations'):
        read(rows)


@pytest.mark.parametrize('namespace', ['', ' xmlns="urn:invented"'])
def test_a_trade_confirmation_outside_the_section_refuses_the_whole_report(
    namespace: str,
):
    """Beside an empty section it would pass for a report without trades."""
    outside = row().replace('<TradeConfirm ', f'<TradeConfirm{namespace} ')
    body = statement().replace('</FlexStatement>', f'{outside}</FlexStatement>')

    with pytest.raises(FlexError, match='something beside the trade confirmations'):
        parse_report(response(body), ACCOUNT)


@pytest.mark.parametrize(
    'body',
    [
        statement(f'<![CDATA[{row()}]]>'),
        statement(row() + 'a trade in words'),
        statement().replace('<TradeConfirms>', '<TradeConfirms execID="1.01">'),
        statement().replace(
            '</FlexStatement>',
            f'{row().replace("<TradeConfirm ", "<tradeConfirm ")}</FlexStatement>',
        ),
        statement().replace('</FlexStatement>', '<Other /></FlexStatement>'),
        statement().replace('<FlexStatement ', '<FlexStatement execID="1.01" '),
        statement() + f'<TradeConfirms>{row()}</TradeConfirms>',
        statement()
        + statement(row(), account='DU0000002').replace(
            'accountId="DU0000002" fromDate', f'accountID="{ACCOUNT}" fromDate'
        ),
    ],
)
def test_a_statement_with_more_than_its_rows_refuses_the_whole_report(body: str):
    """Text, attributes on the section and elements of any other name could hide a trade."""
    with pytest.raises(FlexError, match='something beside the trade confirmations'):
        parse_report(response(body), ACCOUNT)


def test_a_row_that_names_its_account_in_another_field_refuses_the_report():
    """In another account's statement it would not be read as this account's trade."""
    other = statement(row(accountId=None, accountID=ACCOUNT), account='DU0000002')

    with pytest.raises(FlexError, match='lacks the field accountId'):
        parse_report(response(statement(), other), ACCOUNT)


def test_a_processing_instruction_refuses_the_answer():
    """The parser would drop it, with whatever it carries."""
    carried = row().replace('<TradeConfirm ', '<?TradeConfirm ').replace('/>', '?>')

    with pytest.raises(FlexError, match='refuses to parse'):
        read(carried)


def test_a_stylesheet_instruction_is_not_the_xml_declaration():
    """Its name begins like the declaration's and it is refused like any other."""
    data = b'<?xml-stylesheet type="text/xsl" href="x.xsl"?>' + response(
        statement(row())
    )

    with pytest.raises(FlexError, match='refuses to parse'):
        parse_report(data, ACCOUNT)


def test_a_summary_row_for_an_order_without_executions_refuses_the_report():
    """The order row has no execution id; its order has no execution row either."""
    summary = row(levelOfDetail='ORDER', execID='', orderID='6', quantity='3')

    with pytest.raises(FlexError, match='does not hold at the execution level'):
        read(row(), summary)


def test_a_refused_layout_says_what_kind_of_thing_is_there():
    """The owner must tell a setting of the query from a change the program needs."""
    extra = statement(row()).replace('<FlexStatement ', '<FlexStatement model="x" ')

    with pytest.raises(FlexError, match='the attribute model on FlexStatement'):
        parse_report(response(extra), ACCOUNT)
    with pytest.raises(FlexError, match='not the one TradeConfirms'):
        parse_report(
            response(statement().replace('</FlexStatement>', '<A /></FlexStatement>')),
            ACCOUNT,
        )


def test_a_refusal_never_shows_an_attribute_named_like_an_account():
    """Only a name of letters is shown; anything else is an unusual name."""
    extra = statement(row()).replace(
        '<FlexStatement ', f'<FlexStatement {ACCOUNT}="x" '
    )

    with pytest.raises(FlexError, match='one with an unusual name') as refused:
        parse_report(response(extra), ACCOUNT)

    assert ACCOUNT not in str(refused.value)


def test_two_byte_order_marks_refuse_the_answer():
    """One before the document is taken; a second is not part of it."""
    with pytest.raises(FlexError, match='refuses to parse'):
        parse_report(b'\xef\xbb\xbf' * 2 + response(statement(row())), ACCOUNT)


@pytest.mark.parametrize('mark', [b'', b'\xef\xbb\xbf'])
def test_a_report_may_begin_with_an_xml_declaration(mark: bytes):
    """The declaration is the one processing instruction that is taken."""
    data = mark + b'<?xml version="1.0" encoding="UTF-8"?>' + response(statement(row()))

    assert len(parse_report(data, ACCOUNT).trades) == 1


@pytest.mark.parametrize('level', ['ORDER', 'SYMBOL_SUMMARY'])
def test_a_summary_row_for_an_execution_the_report_lacks_refuses_it(level: str):
    """A second execution written at a summary level would be left unread."""
    summary = row(levelOfDetail=level, execID='0000e0d5.6596b4c2.01.01')

    with pytest.raises(FlexError, match='does not hold at the execution level'):
        read(row(), summary)


def test_a_trade_of_the_account_in_another_accounts_statement_refuses_the_report():
    """Beside the account's own empty statement it would pass for no trade at all."""
    other = statement(row(), account='DU0000002')

    with pytest.raises(FlexError, match='a trade of another account'):
        parse_report(response(statement(), other), ACCOUNT)


def test_a_second_statement_of_the_account_in_a_namespace_refuses_the_report():
    """It is a statement of the account whatever its namespace, and there must be one."""
    second = statement(row()).replace(
        '<FlexStatement ', '<FlexStatement xmlns="urn:invented" '
    )

    with pytest.raises(FlexError, match='does not hold one statement'):
        parse_report(response(statement(), second), ACCOUNT)


def test_shares_are_read_to_the_last_digit():
    """A whole number longer than the decimal context's 28 digits is not rounded."""
    shares = '12345678901234567890123456789'

    (trade,) = read(row(quantity=shares)).trades

    assert trade.quantity == int(shares)


def test_an_order_reference_is_read_as_it_is_written():
    """A space after it makes another reference, which then matches no order."""
    (trade,) = read(row(orderReference=f'{REF} ')).trades

    assert trade.order_ref == f'{REF} '


@pytest.mark.parametrize(
    ('changes', 'said'),
    [
        ({'levelOfDetail': None}, 'lacks the field levelOfDetail'),
        ({'orderReference': None}, 'lacks the field orderReference'),
        ({'execID': None}, 'lacks the field execID'),
        ({'execID': ''}, 'without an execution id or a price'),
        ({'price': '0'}, 'without an execution id or a price'),
        ({'price': 'NaN'}, 'a price that is not a number'),
        ({'price': '1e2'}, 'a price that is not a number'),
        ({'price': '4_31'}, 'a price that is not a number'),
        ({'price': '431.25 USD'}, 'a price that is not a number'),
        ({'quantity': '2.5'}, 'without whole shares'),
        ({'quantity': '0'}, 'without whole shares'),
        ({'quantity': '-10'}, "without whole shares of its side's sign"),
        ({'buySell': 'SELL'}, "without whole shares of its side's sign"),
        ({'conid': '0'}, 'without a contract id'),
        ({'conid': 'SPY'}, 'a conid that is not a number'),
        ({'buySell': 'BUY (Ca.)'}, 'whose side the program does not know'),
        ({'dateTime': '07/12/2026 09:30'}, 'a trade time the program cannot read'),
        ({'dateTime': '20261307;093001'}, 'a trade time the program cannot read'),
        ({'dateTime': '2026-12-07;09:30:01'}, 'a trade time the program cannot read'),
        ({'dateTime': '2026-1207;09:3001'}, 'a trade time the program cannot read'),
        ({'dateTime': '20261207 093001'}, 'a trade time the program cannot read'),
        ({'dateTime': '20261207;093001 EST'}, 'a trade time the program cannot read'),
        ({'dateTime': '20261206;200001'}, 'whose time is not on its trade date'),
        ({'tradeDate': 'MULTI'}, 'a trade date the program cannot read'),
        (
            {'tradeDate': '20261208', 'dateTime': '20261208;093001'},
            'outside its period',
        ),
        (
            {'tradeDate': '20261130', 'dateTime': '20261130;093001'},
            'outside its period',
        ),
        ({'accountId': 'DU0000002'}, 'a trade of another account'),
        ({'accountId': None}, 'lacks the field accountId'),
        ({'assetCategory': 'OPT'}, 'not in a stock or an ETF'),
        ({'assetCategory': None}, 'lacks the field assetCategory'),
        ({'orderID': None}, 'lacks the field orderID'),
        (
            {'levelOfDetail': 'EXECUTION_DETAIL'},
            'a level of detail the program does not know',
        ),
        ({'quantity': '1.0000000000000000000000000001'}, 'without whole shares'),
    ],
)
def test_a_row_that_cannot_be_read_refuses_the_whole_report(
    changes: dict[str, str | None], said: str
):
    """A report read in part would pass for one without the missing trade."""
    with pytest.raises(FlexError, match=said) as refused:
        read(row(**changes))

    assert ACCOUNT not in str(refused.value)


@pytest.mark.parametrize(
    ('data', 'said'),
    [
        (response(statement(account='DU0000002')), 'one statement for the account'),
        (response(statement(), statement()), 'one statement for the account'),
        (response(), 'one statement for the account'),
        (
            response(statement(dates='fromDate="20261207" toDate="20261201"')),
            'ends before it begins',
        ),
        (response(statement(dates='toDate="20261207"')), 'lacks the field fromDate'),
        (response(statement(generated='soon')), 'a generation time'),
        (b'<html>busy</html>', 'not a report'),
        (b'not xml', 'not XML'),
        (b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>', 'refuses to parse'),
        (
            '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'.encode('utf-16'),
            'refuses to parse',
        ),
        (
            '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'.encode('utf-16-le'),
            'refuses to parse',
        ),
        (
            (
                b'<?xml version="1.0" encoding="utf-7"?>'
                b'+ADwAIQ-DOCTYPE a +AFsAPAAh-ENTITY b +ACI-c+ACIAPgBdAD4APA-a+AD4AJg-b;+ADw-/a+AD4-'
            ),
            'not XML|not a report',
        ),
        (response(statement(row()), kind='AF'), 'not that of a Trade Confirmation'),
        (response(statement(row()), kind=''), 'not that of a Trade Confirmation'),
        (
            response(statement().replace('TradeConfirms', 'Trades')),
            'the one section of trade confirmations',
        ),
        (
            response(
                statement().replace(
                    '<TradeConfirms>',
                    '<Trades><Trade conid="1" /></Trades><TradeConfirms>',
                )
            ),
            'the one section of trade confirmations',
        ),
        (
            response(statement(row().replace('TradeConfirm ', 'Order '))),
            'the one section of trade confirmations',
        ),
        (
            response(statement(row(levelOfDetail='ORDER'))),
            'none at the execution level',
        ),
        (response(statement(row(), row())), 'an execution id twice'),
    ],
)
def test_a_report_that_is_not_the_accounts_is_refused(data: bytes, said: str):
    """Nothing is taken from a report that is not one statement of this account."""
    with pytest.raises(FlexError, match=said):
        parse_report(data, ACCOUNT)


def answer(status: str, **fields: str) -> bytes:
    """Return what the service says to a request, besides a report."""
    body = ''.join(f'<{name}>{value}</{name}>' for name, value in fields.items())
    return (
        f'<FlexStatementResponse timestamp="08 December, 2026 06:00 AM EST">'
        f'<Status>{status}</Status>{body}</FlexStatementResponse>'
    ).encode()


ACCEPTED = answer('Success', ReferenceCode='987654321', Url=f'{ELSEWHERE}?x=1')


class Service:
    """IB's service, answering from a list and keeping what it was asked."""

    def __init__(self, *answers: bytes) -> None:
        """Take the answers in the order they are given."""
        self.answers = list(answers)
        self.asked: list[str] = []
        self.waited: list[float] = []

    def fetch(self, url: str) -> bytes:
        """Answer one request."""
        self.asked.append(url)
        return self.answers.pop(0)

    def source(self) -> FlexWebService:
        """Return the client bound to this service."""
        return FlexWebService(TOKEN, QUERY, fetch=self.fetch, sleep=self.waited.append)


def test_the_report_is_asked_for_and_then_fetched_with_the_reference():
    """Two requests: the query id, then IB's reference, each at the guide's address.

    The address in IB's first answer is not used, whatever it holds.
    """
    service = Service(ACCEPTED, response(statement(row())))

    report = service.source().report(ACCOUNT)

    assert len(report.trades) == 1
    first, second = (urlsplit(url) for url in service.asked)
    assert service.asked[0].startswith(f'{SEND_URL}?')
    assert parse_qs(first.query) == {'t': [TOKEN], 'q': [QUERY], 'v': ['3']}
    assert service.asked[1].startswith(f'{STATEMENT_URL}?')
    assert parse_qs(second.query) == {'t': [TOKEN], 'q': ['987654321'], 'v': ['3']}
    assert service.waited == [WAITS[0]]


def test_only_the_generation_request_overrides_the_saved_period():
    """Use inclusive calendar dates even for a one-day report."""
    service = Service(ACCEPTED, response(statement()))
    day = date(2026, 12, 7)
    service.source().report(ACCOUNT, period=(day, day))
    generation, retrieval = (parse_qs(urlsplit(url).query) for url in service.asked)
    assert generation == {
        't': [TOKEN],
        'q': [QUERY],
        'v': ['3'],
        'fd': ['20261207'],
        'td': ['20261207'],
    }
    assert retrieval == {'t': [TOKEN], 'q': ['987654321'], 'v': ['3']}


def test_reversed_dates_are_refused_before_contacting_ib():
    """A reversed period cannot fall back to the saved query."""
    service = Service()
    with pytest.raises(FlexError, match='ends before'):
        service.source().report(ACCOUNT, period=(date(2026, 12, 8), date(2026, 12, 7)))
    assert service.asked == []


def test_a_statement_that_is_not_ready_is_asked_for_again():
    """Code 1019 means IB is still generating it."""
    busy = answer('Warn', ErrorCode='1019', ErrorMessage='in progress')
    service = Service(ACCEPTED, busy, busy, response(statement()))

    service.source().report(ACCOUNT)

    assert service.waited == list(WAITS[:3])


def test_a_statement_that_never_gets_ready_is_given_up():
    """The waits are bounded, so the run is not held."""
    busy = answer('Warn', ErrorCode='1019', ErrorMessage='in progress')
    service = Service(ACCEPTED, *[busy] * len(WAITS))

    with pytest.raises(FlexError, match='did not have the report ready in time'):
        service.source().report(ACCOUNT)

    assert len(service.asked) == 1 + len(WAITS)


@pytest.mark.parametrize(
    ('answers', 'said'),
    [
        (
            [answer('Fail', ErrorCode='1012', ErrorMessage=f'Token {TOKEN} expired')],
            'refused with code 1012: the token has expired',
        ),
        (
            [answer('Fail', ErrorCode='1015', ErrorMessage='Token is invalid.')],
            'refused with code 1015: the token is not valid',
        ),
        (
            [answer('Fail', ErrorCode=TOKEN, ErrorMessage='?')],
            'refused with code unknown',
        ),
        ([answer('Success', Url=ELSEWHERE)], 'gave no reference'),
        ([answer('Success', ReferenceCode='9 8;t=1')], 'gave no reference'),
        (
            [ACCEPTED, answer('Fail', ErrorCode='1018', ErrorMessage='slow down')],
            'refused with code 1018: too many requests',
        ),
        ([ACCEPTED, b'<html>busy</html>'], 'refused with code unknown'),
        ([b'gateway timeout'], 'not XML'),
    ],
)
def test_a_refusal_names_ibs_code_and_none_of_its_text(answers: list[bytes], said: str):
    """IB's own message is left out; it is not ours to vouch for."""
    service = Service(*answers)

    with pytest.raises(FlexError, match=said) as refused:
        service.source().report(ACCOUNT)

    assert TOKEN not in str(refused.value)
    assert QUERY not in str(refused.value)


def test_the_client_does_not_show_its_secrets():
    """A traceback or a log line that shows the object shows no token."""
    shown = repr(FlexWebService(TOKEN, QUERY))

    assert TOKEN not in shown
    assert QUERY not in shown


class Opener:
    """What stands in for the network: it answers, fails, or must not be reached."""

    def __init__(self, outcome: bytes | BaseException | None) -> None:
        """Take the answer's bytes, the error to raise, or None for no request at all."""
        self.outcome = outcome
        self.handlers: tuple[object, ...] = ()

    def build(self, *handlers: object) -> Opener:
        """Stand in for `build_opener`."""
        self.handlers = handlers
        return self

    def open(self, request: object, timeout: float) -> io.BytesIO:
        """Stand in for the opener's `open`."""
        del request, timeout
        if self.outcome is None:
            pytest.fail('a request was made')
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return io.BytesIO(self.outcome)


@pytest.mark.parametrize(
    'url',
    [
        'http://ndcdyn.interactivebrokers.com/x',
        'https://interactivebrokers.com.example.org/x',
        'https://example.org/interactivebrokers.com',
        'file:///etc/hosts',
        'https://notinteractivebrokers.com/x',
        'https://[interactivebrokers.com/x',
    ],
)
def test_the_token_goes_to_no_address_but_ibs_over_https(
    url: str, monkeypatch: pytest.MonkeyPatch
):
    """The address is checked before any request, also one that is no address."""
    monkeypatch.setattr(flex, 'build_opener', Opener(None).build)

    with pytest.raises(FlexError, match='not IB over HTTPS') as refused:
        fetch_from_ib(f'{url}?t={TOKEN}')

    assert TOKEN not in str(refused.value)


@pytest.mark.parametrize(
    'error',
    [
        OSError(f'cannot open {SEND_URL}?t={TOKEN}'),
        IncompleteRead(b'', 10),
        InvalidURL(f"URL can't contain control characters. '/x?t={TOKEN} '"),
        ValueError(f'unknown url type: {TOKEN}'),
        TimeoutError(),
    ],
)
def test_a_failed_request_shows_the_kind_of_failure_and_no_address(
    error: Exception, monkeypatch: pytest.MonkeyPatch
):
    """The address holds the token, and an error's own text may hold the address."""
    monkeypatch.setattr(flex, 'build_opener', Opener(error).build)

    with pytest.raises(FlexError) as refused:
        fetch_from_ib(f'{SEND_URL}?t={TOKEN}')

    assert str(refused.value) == (
        f'the Flex service could not be reached: {type(error).__name__}'
    )
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__


def test_an_address_with_a_space_is_not_requested_and_not_shown():
    """`http.client` would name the whole path, token included, in its error."""
    with pytest.raises(FlexError) as refused:
        fetch_from_ib(f'{SEND_URL}?t={TOKEN} x')

    assert TOKEN not in str(refused.value)
    assert refused.value.__suppress_context__


def test_an_answer_is_read_whole_and_no_redirect_is_followed(
    monkeypatch: pytest.MonkeyPatch,
):
    """The opener is built with the handler that follows no redirect."""
    opener = Opener(b'<a/>')
    monkeypatch.setattr(flex, 'build_opener', opener.build)

    assert fetch_from_ib(f'{SEND_URL}?t={TOKEN}') == b'<a/>'

    (handler,) = opener.handlers
    assert isinstance(handler, type)
    assert issubclass(handler, HTTPRedirectHandler)
    request = Request(SEND_URL)  # noqa: S310 - never opened
    followed = handler().redirect_request(
        request, io.BytesIO(), 302, 'Found', HTTPMessage(), ELSEWHERE
    )
    assert followed is None


def test_an_answer_that_drips_is_given_up(monkeypatch: pytest.MonkeyPatch):
    """Each read is bounded by the socket; the whole answer is bounded by the clock."""

    class Drip:
        def __enter__(self) -> Drip:
            return self

        def __exit__(self, *raised: object) -> None:
            del raised

        def read1(self, size: int) -> bytes:
            del size
            return b'x'

    def dripping(request: object, timeout: float) -> Drip:
        del request, timeout
        return Drip()

    ticks = iter(range(0, 10_000, 7))
    opener = Opener(b'')
    monkeypatch.setattr(opener, 'open', dripping)
    monkeypatch.setattr(flex, 'build_opener', opener.build)
    monkeypatch.setattr(flex.time, 'monotonic', lambda: float(next(ticks)))

    with pytest.raises(FlexError, match='could not be reached: TimeoutError'):
        fetch_from_ib(f'{SEND_URL}?t={TOKEN}')


def reason(source: object) -> str:
    """Return why a source without a query reads nothing."""
    assert isinstance(source, NoFlex)
    with pytest.raises(FlexError) as refused:
        source.report(ACCOUNT)
    return str(refused.value)


def test_without_a_token_the_source_says_what_is_not_set(tmp_path: Path):
    """An installation without a Flex query runs, and says so when it matters."""
    assert reason(source_from({}, tmp_path / '.env')) == (
        f'{TOKEN_NAME} and {QUERY_NAME} are not set'
    )
    assert reason(source_from({TOKEN_NAME: TOKEN}, tmp_path / '.env')) == (
        f'{TOKEN_NAME} and {QUERY_NAME} are not set'
    )


def test_the_token_is_read_from_the_environment_and_then_from_the_file(tmp_path: Path):
    """The environment wins; the file is the git-ignored `.env`."""
    dotenv = tmp_path / '.env'
    dotenv.write_text(f'# invented\nexport {TOKEN_NAME}="{TOKEN}"\n{QUERY_NAME}=7\n')
    service = Service(answer('Fail', ErrorCode='1014', ErrorMessage='?'))

    for environment, query in (({}, '7'), ({QUERY_NAME: QUERY}, QUERY)):
        source = source_from(environment, dotenv)
        assert isinstance(source, FlexWebService)
        monkey = pytest.MonkeyPatch()
        monkey.setattr(source, '_fetch', service.fetch)
        service.answers = [answer('Fail', ErrorCode='1014', ErrorMessage='?')]
        with pytest.raises(FlexError, match='the query id is not valid'):
            source.report(ACCOUNT)
        monkey.undo()
        assert parse_qs(urlsplit(service.asked[-1]).query)['q'] == [query]


@pytest.mark.parametrize('token', ['two words', 'a&q=1', 'x' * 129, 'tök'])
def test_a_token_that_is_not_letters_and_digits_is_not_sent(token: str, tmp_path: Path):
    """Nothing but what IB issues is put in an address."""
    source = source_from({TOKEN_NAME: token, QUERY_NAME: QUERY}, tmp_path / '.env')

    said = reason(source)

    assert said == f'{TOKEN_NAME} or {QUERY_NAME} is not letters and digits'
    assert token not in said
