"""The rules every paper command follows (design section 9.1), without a Gateway."""

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from quant_trading.broker.port import ListedOrder
from quant_trading.ledger.store import BATCH_PREFIX, batch_id
from tests.paper_tests import (
    cancels,
    common,
    connection,
    gateway,
    history,
    hours,
    moo,
    node,
    submit,
)
from tests.paper_tests.common import (
    ROOT,
    PaperOnlyError,
    Settings,
    check_account_type,
    check_managed,
    checked_facts,
    read_dotenv,
    settings_from,
    write_result,
)

if TYPE_CHECKING:
    from pathlib import Path

PAPER = 'DU0000001'
ENV = {'QT_IB_PORT': '4002', 'QT_IB_CLIENT_ID': '17', 'QT_IB_ACCOUNT': PAPER}
SETTINGS = Settings('127.0.0.1', 4002, 17, PAPER)
NOW = datetime(2026, 12, 11, 21, 30, tzinfo=UTC)


# Settings.


def test_settings_come_from_the_environment_and_only_the_host_has_a_default():
    """A command cannot reach a Gateway by accident."""
    assert settings_from(ENV) == SETTINGS
    assert settings_from(ENV | {'QT_IB_HOST': 'gateway.test'}).host == 'gateway.test'


@pytest.mark.parametrize('account', ['DU1234567', 'DUX000001'])
def test_a_paper_id_may_have_one_letter_after_du(account: str):
    """Both forms are accepted."""
    assert settings_from(ENV | {'QT_IB_ACCOUNT': account}).account == account


@pytest.mark.parametrize('missing', ['QT_IB_PORT', 'QT_IB_CLIENT_ID', 'QT_IB_ACCOUNT'])
def test_a_missing_setting_stops_the_command(missing: str):
    """Nothing is guessed."""
    environment = {key: value for key, value in ENV.items() if key != missing}

    with pytest.raises(PaperOnlyError, match=missing):
        settings_from(environment)


@pytest.mark.parametrize(
    'account',
    [
        'U1234567',
        'DF123456',
        'du123',
        'DU12x',
        ' DU123',
        'I123',
        'DU123\n',
        'DU',
        'DUX',
        'DUx123',
        'DUXX123',
        'UX123456',
        'DU1X23',
        'DUX12x',
        'DUX123\n',
        'DU\u00c9123',
        'DU\uff11\uff12\uff13',
    ],
)
def test_an_account_id_that_does_not_look_like_a_paper_id_stops_the_command(
    account: str,
):
    """The form is DU, at most one capital letter, then digits; the message does not repeat what was given."""
    with pytest.raises(PaperOnlyError) as refused:
        settings_from(ENV | {'QT_IB_ACCOUNT': account})

    assert 'capital letter' in str(refused.value)
    assert account == 'DU' or account.strip() not in str(refused.value)


@pytest.mark.parametrize('port', ['4001', '7496'])
def test_the_usual_live_ports_are_refused(port: str):
    """A paper id on a live port is a mix-up."""
    with pytest.raises(PaperOnlyError, match='live port'):
        settings_from(ENV | {'QT_IB_PORT': port})


@pytest.mark.parametrize(
    'bad', ['', 'four', '40.02', '-4002', '\uff14\uff10\uff10\uff12']
)
def test_a_port_that_is_not_a_whole_number_is_refused(bad: str):
    """Also digits that are not ASCII."""
    with pytest.raises(PaperOnlyError, match='QT_IB_PORT'):
        settings_from(ENV | {'QT_IB_PORT': bad})


def test_client_id_zero_is_refused():
    """With it, ib_async takes over orders that were placed by hand."""
    with pytest.raises(PaperOnlyError, match='must not be 0'):
        settings_from(ENV | {'QT_IB_CLIENT_ID': '0'})


def test_an_empty_host_means_this_machine():
    """As when it is not set at all."""
    assert settings_from(ENV | {'QT_IB_HOST': ''}).host == '127.0.0.1'


def test_a_command_never_runs_in_ci():
    """Even with every setting present."""
    with pytest.raises(PaperOnlyError, match='do not run in CI'):
        settings_from(ENV | {'CI': 'true'})


def test_a_dotenv_file_is_read_as_plain_key_value_lines(tmp_path: Path):
    """Comments, quotes, a byte-order mark and `export` are handled; a missing file is no settings."""
    file = tmp_path / '.env'
    file.write_text(
        '\ufeff# local only\nQT_IB_PORT=4002\nQT_IB_ACCOUNT = "DU0000001"\n\nnot a setting\n'
        'export QT_IB_CLIENT_ID=17\n',
        encoding='utf-8',
    )

    assert read_dotenv(file) == {
        'QT_IB_PORT': '4002',
        'QT_IB_ACCOUNT': PAPER,
        'QT_IB_CLIENT_ID': '17',
    }
    assert read_dotenv(tmp_path / 'absent') == {}


# The paper-only check.


def test_the_gateway_must_manage_exactly_the_named_paper_account():
    """One account, and that one."""
    check_managed(SETTINGS, [PAPER])

    for managed in (
        [],
        ['DU0000002'],
        [PAPER, 'DU0000002'],
        ['U7654321'],
        [PAPER, 'U7654321'],
    ):
        with pytest.raises(PaperOnlyError, match='not exactly') as refused:
            check_managed(SETTINGS, managed)
        assert all(account not in str(refused.value) for account in [PAPER, *managed])


def test_an_account_type_that_reads_as_live_stops_the_command():
    """If IB says so, believe it; a type that says nothing of the kind passes."""
    check_account_type(None)
    check_account_type('INDIVIDUAL')

    with pytest.raises(PaperOnlyError, match='reads as live'):
        check_account_type('Live Individual')


# Output.


def test_only_listed_fields_with_plain_values_are_reported():
    """A stage names what it may report ahead of time."""
    allowed = frozenset({'bars', 'same_days', 'last_day', 'note'})
    facts: dict[str, Any] = {
        'bars': 500,
        'same_days': True,
        'last_day': '2026-12-11',
        'note': None,
    }

    assert checked_facts(facts, allowed=allowed, settings=SETTINGS) == facts
    with pytest.raises(ValueError, match='order_id is not a field'):
        checked_facts({'order_id': 5}, allowed=allowed, settings=SETTINGS)


@pytest.mark.parametrize('value', [512.34, Decimal('512.34'), ['a'], {'a': 1}, b'x'])
def test_a_value_that_is_not_a_yes_a_whole_number_or_a_text_is_refused(value: Any):
    """Prices and records do not go into the output."""
    with pytest.raises(TypeError, match='must be a yes or no'):
        checked_facts({'bars': value}, allowed=frozenset({'bars'}), settings=SETTINGS)


@pytest.mark.parametrize(
    'text',
    [f'account {PAPER}', 'x' * 4001, 'line\nbreak', 'quote"', '<tag>', 'tab\there'],
)
def test_a_text_with_the_account_id_or_unusual_characters_is_refused(text: str):
    """Refused, not scrubbed."""
    with pytest.raises(ValueError, match='may not be reported'):
        checked_facts({'note': text}, allowed=frozenset({'note'}), settings=SETTINGS)


def test_a_result_is_one_json_file_named_by_test_stage_and_time(
    tmp_path: Path, capsys: Any
):
    """And the same text is printed for the owner."""
    path = write_result(
        'history', 'daily', {'bars': 500}, now=NOW, directory=tmp_path / 'out'
    )

    assert path.name == 'history-daily-20261211T213000Z.json'
    assert json.loads(path.read_text()) == {
        'test': 'history',
        'stage': 'daily',
        'at': '20261211T213000Z',
        'bars': 500,
    }
    assert json.loads(capsys.readouterr().out) == json.loads(path.read_text())


def test_results_go_to_a_folder_that_git_ignores():
    """At the repository's root, wherever the command is run from."""
    git = shutil.which('git')
    if git is None or not (ROOT / '.git').exists():
        pytest.skip('needs a git checkout')
    paths = ['paper_results/x.json', 'tests/paper_tests/paper_results/x.json']

    listed = subprocess.run(  # noqa: S603 - a fixed command
        [git, 'check-ignore', *paths],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert listed.stdout.split() == paths


# What each command reports.


def test_the_connection_command_reports_no_account():
    """A count, a type and how far the clocks are apart."""
    facts = connection.observe(
        'INDIVIDUAL', datetime(2026, 12, 11, 21, 30, 4, tzinfo=UTC), NOW
    )

    assert facts == {
        'connected': True,
        'managed_accounts': 1,
        'account_type': 'INDIVIDUAL',
        'clock_difference_seconds': 4,
    }
    assert checked_facts(facts, allowed=connection.FIELDS, settings=SETTINGS) == facts


def test_the_history_command_reports_counts_dates_and_decimals_but_no_prices():
    """Two dividends in a made-up year; ADJUSTED_LAST equals TRADES on the last day."""
    days = [date(2026, 12, n) for n in (7, 8, 9, 10, 11)]
    trades = [
        Decimal('600.10'),
        Decimal('601.25'),
        Decimal('599.5'),
        Decimal('602'),
        Decimal('603.33'),
    ]
    factors = [
        Decimal('0.992'),
        Decimal('0.996'),
        Decimal('0.996'),
        Decimal(1),
        Decimal(1),
    ]
    adjusted = [
        (price * factor).quantize(Decimal('0.0001'))
        for price, factor in zip(trades, factors, strict=True)
    ]

    facts = history.describe(
        list(zip(days, trades, strict=True)),
        list(zip(days, adjusted, strict=True)),
        today_in_new_york=date(2026, 12, 11),
    )

    assert facts == {
        'trades_bars': 5,
        'adjusted_bars': 5,
        'same_days': True,
        'first_day': '2026-12-07',
        'last_day': '2026-12-11',
        'last_day_is_today_in_new_york': True,
        'trades_most_decimals': 2,
        'adjusted_most_decimals': 4,
        'last_ratio_is_one': True,
        'ratio_steps': 2,
        'ratio_falls': 0,
        'first_ratio_millionths': 992000,
        'step_threshold_millionths': 34,
    }
    assert checked_facts(facts, allowed=history.FIELDS, settings=SETTINGS) == facts


def test_the_history_command_copes_with_nothing_and_with_series_of_different_days():
    """An empty answer is reported, not a crash."""
    nothing = history.describe([], [], today_in_new_york=date(2026, 12, 11))
    lopsided = history.describe(
        [(date(2026, 12, 10), Decimal(600)), (date(2026, 12, 11), Decimal(601))],
        [(date(2026, 12, 11), Decimal(601))],
        today_in_new_york=date(2026, 12, 12),
    )

    assert (
        nothing['trades_bars'],
        nothing['last_day'],
        nothing['last_ratio_is_one'],
    ) == (0, None, False)
    assert (lopsided['same_days'], lopsided['last_day_is_today_in_new_york']) == (
        False,
        False,
    )


@pytest.mark.parametrize(
    ('price', 'places'),
    [
        ('600', 0),
        ('600.10', 1),
        ('600.1234', 4),
        ('0.000001', 6),
        ('6E+2', 0),
        ('600.120000', 2),
    ],
)
def test_decimals_counts_the_places_ib_sent_without_trailing_zeros(
    price: str, places: int
):
    """ib_async 3.1 hands prices over as decimals, as IB wrote them."""
    assert history.decimals(Decimal(price)) == places


def test_the_hours_command_reports_the_hours_as_ib_wrote_them():
    """A holiday shows as CLOSED and an early close as shorter hours."""
    liquid = '20261124:0930-20261124:1600;20261125:0930-20261125:1600;20261126:CLOSED;20261127:0930-20261127:1300'

    facts = hours.describe('US/Eastern', liquid.replace('0930', '0400'), liquid)

    assert (facts['time_zone'], facts['days_listed'], facts['closed_days']) == (
        'US/Eastern',
        4,
        1,
    )
    assert checked_facts(facts, allowed=hours.FIELDS, settings=SETTINGS) == facts


def test_prices_with_two_decimals_do_not_turn_rounding_into_dividend_steps():
    """One real step of 0.4% among 250 days of cent-rounded prices."""
    days = [date(2025, 1, 1) + timedelta(days=n) for n in range(250)]
    trades = [Decimal(600) + Decimal(n % 9) / 7 for n in range(250)]
    adjusted = [
        p * (Decimal('0.996') if n < 120 else Decimal(1)) for n, p in enumerate(trades)
    ]
    cents = Decimal('0.01')

    facts = history.describe(
        [(day, price.quantize(cents)) for day, price in zip(days, trades, strict=True)],
        [
            (day, price.quantize(cents))
            for day, price in zip(days, adjusted, strict=True)
        ],
        today_in_new_york=days[-1],
    )

    assert (facts['ratio_steps'], facts['ratio_falls']) == (1, 0)
    assert facts['step_threshold_millionths'] == 67


# The commands against a made-up Gateway.


class FakeGateway:
    """Stands in for `ib_async.IB` and records every call, in order."""

    calls: ClassVar[list[str]] = []
    managed: ClassVar[list[str]] = [PAPER]
    account_type: ClassVar[str] = 'INDIVIDUAL'
    refuse_connection: ClassVar[bool] = False
    bars: ClassVar[list[Any]] = []
    details: ClassVar[list[Any]] = []
    RequestTimeout: float = 0

    def connect(self, host: str, port: int, **options: Any) -> None:
        """Record how the connection was asked for."""
        fetch, readonly = options['fetchFields'].value, options['readonly']
        self.calls.append(f'connect {host}:{port} fetch={fetch} readonly={readonly}')
        if self.refuse_connection:
            raise ConnectionRefusedError(61, f'refused for {options["account"]}')

    def managedAccounts(self) -> list[str]:  # noqa: N802 - ib_async's name
        """Return the accounts the made-up Gateway manages."""
        self.calls.append('managedAccounts')
        return self.managed

    def accountSummary(self, account: str) -> list[Any]:  # noqa: N802 - ib_async's name
        """Return a summary with the account type in it."""
        self.calls.append('accountSummary')
        return [
            SimpleNamespace(tag='AccountType', value=self.account_type, account=account)
        ]

    def reqCurrentTime(self) -> datetime:  # noqa: N802 - ib_async's name
        """Return the server's clock."""
        self.calls.append('reqCurrentTime')
        return NOW

    def reqHistoricalData(self, contract: Any, **options: Any) -> list[Any]:  # noqa: N802 - ib_async's name
        """Return the canned bars."""
        self.calls.append(
            f'reqHistoricalData {contract.symbol} {options["whatToShow"]}'
        )
        return self.bars

    def reqContractDetails(self, contract: Any) -> list[Any]:  # noqa: N802 - ib_async's name
        """Return the canned contract details."""
        self.calls.append(f'reqContractDetails {contract.symbol}')
        return self.details

    def disconnect(self) -> None:
        """Record the disconnect."""
        self.calls.append('disconnect')


CONNECT = 'connect 127.0.0.1:4002 fetch=0 readonly=True'


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[FakeGateway]:
    """Point the commands at the made-up Gateway and a temporary output folder."""
    monkeypatch.setattr(gateway, 'IB', FakeGateway)
    monkeypatch.setattr(gateway, 'load_settings', lambda: settings_from(ENV))
    monkeypatch.setattr(common, 'RESULTS', tmp_path)
    FakeGateway.calls = []
    FakeGateway.managed = [PAPER]
    FakeGateway.account_type = 'INDIVIDUAL'
    FakeGateway.refuse_connection = False
    FakeGateway.bars = [
        SimpleNamespace(date=date(2026, 12, 10), close=Decimal('600.10')),
        SimpleNamespace(date=date(2026, 12, 11), close=Decimal('601.20')),
    ]
    FakeGateway.details = [
        SimpleNamespace(
            timeZoneId='US/Eastern',
            tradingHours='20261211:0400-20261211:2000',
            liquidHours='20261211:0930-20261211:1600',
        )
    ]
    return FakeGateway


def test_nothing_is_requested_before_the_account_is_known_to_be_the_paper_one(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str]
):
    """The connection asks for nothing at startup; the managed accounts come with the handshake."""
    connection.main(['tests.paper_tests.connection', 'check'])

    assert fake.calls == [
        CONNECT,
        'managedAccounts',
        'accountSummary',
        'reqCurrentTime',
        'disconnect',
    ]
    printed = capsys.readouterr()
    assert json.loads(printed.out)['account_type'] == 'INDIVIDUAL'
    assert PAPER not in printed.out + printed.err


@pytest.mark.parametrize('managed', [['U7654321'], [PAPER, 'DU0000002'], []])
def test_a_gateway_that_manages_another_account_is_left_at_once(
    fake: type[FakeGateway],
    capsys: pytest.CaptureFixture[str],
    managed: list[str],
    tmp_path: Path,
):
    """No request follows the handshake, nothing is written and no id is printed."""
    fake.managed = managed

    with pytest.raises(SystemExit) as stopped:
        history.main(['tests.paper_tests.history', 'daily'])

    assert stopped.value.code == 1
    assert fake.calls == [CONNECT, 'managedAccounts', 'disconnect']
    printed = capsys.readouterr()
    assert printed.out == ''
    assert printed.err.startswith('stopped: the Gateway manages')
    assert all(account not in printed.err for account in [PAPER, *managed])
    assert list(tmp_path.iterdir()) == []


def test_an_account_type_that_reads_as_live_ends_the_command_after_one_request(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str]
):
    """The account type is the first thing asked."""
    fake.account_type = 'LIVE'

    with pytest.raises(SystemExit):
        hours.main(['tests.paper_tests.hours', 'show'])

    assert fake.calls == [CONNECT, 'managedAccounts', 'accountSummary', 'disconnect']
    assert (
        capsys.readouterr().err
        == 'stopped: IB reports an account type that reads as live\n'
    )


def test_a_gateway_that_cannot_be_reached_stops_the_command_without_a_traceback(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str]
):
    """The error's own text, which could hold anything, is not printed."""
    fake.refuse_connection = True

    with pytest.raises(SystemExit):
        connection.main(['tests.paper_tests.connection', 'check'])

    assert capsys.readouterr().err == (
        'stopped: cannot connect to the Gateway (ConnectionRefusedError)\n'
    )


def test_the_history_command_asks_for_both_series_and_reports_them(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    """One file, the same text printed, and no price in either."""
    history.main(['tests.paper_tests.history', 'daily'])

    assert fake.calls[3:5] == [
        'reqHistoricalData SPY TRADES',
        'reqHistoricalData SPY ADJUSTED_LAST',
    ]
    (written,) = tmp_path.iterdir()
    report = json.loads(written.read_text())
    assert (
        report['trades_bars'],
        report['last_day'],
        report['trades_most_decimals'],
    ) == (
        2,
        '2026-12-11',
        1,
    )
    # The time of the run is left out: at 16:00 UTC it holds the digits of the price.
    facts = {name: fact for name, fact in report.items() if name != 'at'}
    assert '600' not in json.dumps(facts)
    assert json.loads(capsys.readouterr().out) == report


def test_an_answer_with_no_bars_is_not_reported_as_a_result(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    """A request that timed out returns nothing; zeros would read as facts about IB."""
    fake.bars = []

    with pytest.raises(SystemExit) as stopped:
        history.main(['tests.paper_tests.history', 'daily'])

    assert stopped.value.code == 1
    assert 'IB returned no bars' in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_the_hours_command_reports_what_ib_returned_or_says_there_was_nothing(
    fake: type[FakeGateway], capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    """Details, and then no details."""
    hours.main(['tests.paper_tests.hours', 'show'])
    assert json.loads(capsys.readouterr().out)['time_zone'] == 'US/Eastern'

    fake.details = []
    with pytest.raises(SystemExit):
        hours.main(['tests.paper_tests.hours', 'show'])
    assert 'no contract details' in capsys.readouterr().err
    assert len(list(tmp_path.iterdir())) == 1


# The commands themselves.


@pytest.mark.parametrize('module', ['connection', 'history', 'hours'])
def test_a_command_without_settings_stops_before_it_connects(module: str):
    """And prints what is missing, with no traceback."""
    stage = {'connection': 'check', 'history': 'daily', 'hours': 'show'}[module]
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith('QT_')
    }
    environment.pop('CI', None)

    done = subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, '-m', f'tests.paper_tests.{module}', stage],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    if (ROOT / '.env').exists():
        pytest.skip('a local .env supplies the settings')
    assert done.returncode == 1
    assert done.stderr.strip() == 'stopped: QT_IB_PORT must be set to a whole number'
    assert done.stdout == ''


def test_a_command_refuses_to_run_in_ci():
    """With every setting present and no Gateway anywhere."""
    done = subprocess.run(
        [sys.executable, '-m', 'tests.paper_tests.connection', 'check'],
        cwd=ROOT,
        env=os.environ | ENV | {'CI': 'true'},
        capture_output=True,
        text=True,
        check=False,
    )

    assert (done.returncode, done.stderr.strip()) == (
        1,
        'stopped: paper commands do not run in CI',
    )


def test_a_command_with_an_unknown_stage_lists_its_stages():
    """Usage, and exit status 2."""
    done = subprocess.run(
        [sys.executable, '-m', 'tests.paper_tests.history', 'everything'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 2
    assert done.stderr.strip() == 'usage: python -m tests.paper_tests.history <daily>'


def test_pytest_collects_nothing_from_the_paper_commands():
    """They are commands the owner runs, never tests."""
    done = subprocess.run(
        [sys.executable, '-m', 'pytest', '--collect-only', '-q', 'tests/paper_tests'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert 'no tests collected' in done.stdout


# References.


def test_no_reference_of_the_program_can_start_like_a_paper_commands():
    """A paper command never takes an order or a batch of the program for its own."""
    assert not common.TEST_PREFIX.startswith(f'{BATCH_PREFIX}-')
    for label in ('paper', 'p', 'qtest', 'moo', 'submit', 'a1b2c3d4e5f6'):
        made = batch_id(label, date(2026, 12, 14), 1)
        assert not made.startswith(common.TEST_PREFIX)
        assert not f'{made}-1'.startswith(common.TEST_PREFIX)
    owned = [moo.REFERENCE_PREFIX, submit.PREFIX, node.BATCH, cancels.PAPER_PREFIX]
    assert all(prefix.startswith(common.TEST_PREFIX) for prefix in owned)
    assert not moo.REFERENCE_PREFIX.startswith(submit.PREFIX)
    assert not submit.PREFIX.startswith(moo.REFERENCE_PREFIX)


def test_the_commands_filters_leave_the_programs_order_alone():
    """The order the first paper run sent, under another client id, is no command's."""
    program = 'qt-paper-20261214-1-1'
    listed = ListedOrder(program, 900001, 12, 23, 'PreSubmitted')
    resting = SimpleNamespace(order=SimpleNamespace(orderRef=program))

    assert moo.ours([resting]) == []
    assert not submit._is_own(listed, 18)
    assert not listed.order_ref.startswith(cancels.PAPER_PREFIX)
