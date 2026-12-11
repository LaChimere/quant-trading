"""The rules every paper command follows (design section 9.1), without a Gateway."""

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from tests.paper_tests import connection, history, hours
from tests.paper_tests.common import (
    ROOT,
    PaperOnlyError,
    Settings,
    check_paper,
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


@pytest.mark.parametrize('missing', ['QT_IB_PORT', 'QT_IB_CLIENT_ID', 'QT_IB_ACCOUNT'])
def test_a_missing_setting_stops_the_command(missing: str):
    """Nothing is guessed."""
    environment = {key: value for key, value in ENV.items() if key != missing}

    with pytest.raises(PaperOnlyError, match=missing):
        settings_from(environment)


@pytest.mark.parametrize(
    'account',
    ['U1234567', 'DF123456', 'du123', 'DU12x', ' DU123', 'I123', 'DU123\n', 'DU'],
)
def test_an_account_id_that_does_not_look_like_a_paper_id_stops_the_command(
    account: str,
):
    """The form is DU and digits; the message does not repeat what was given."""
    with pytest.raises(PaperOnlyError) as refused:
        settings_from(ENV | {'QT_IB_ACCOUNT': account})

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


def test_a_command_never_runs_in_ci():
    """Even with every setting present."""
    with pytest.raises(PaperOnlyError, match='do not run in CI'):
        settings_from(ENV | {'CI': 'true'})


def test_a_dotenv_file_is_read_as_plain_key_value_lines(tmp_path: Path):
    """Comments and quotes are handled; a missing file is no settings."""
    file = tmp_path / '.env'
    file.write_text(
        '# local only\nQT_IB_PORT=4002\nQT_IB_ACCOUNT = "DU0000001"\n\nnot a setting\n'
    )

    assert read_dotenv(file) == {'QT_IB_PORT': '4002', 'QT_IB_ACCOUNT': PAPER}
    assert read_dotenv(tmp_path / 'absent') == {}


# The paper-only check.


def test_the_gateway_must_manage_exactly_the_named_paper_account():
    """One account, and that one."""
    check_paper(SETTINGS, [PAPER], None)
    check_paper(SETTINGS, [PAPER], 'INDIVIDUAL')

    for managed in (
        [],
        ['DU0000002'],
        [PAPER, 'DU0000002'],
        ['U7654321'],
        [PAPER, 'U7654321'],
    ):
        with pytest.raises(PaperOnlyError, match='not exactly') as refused:
            check_paper(SETTINGS, managed, None)
        assert all(account not in str(refused.value) for account in [PAPER, *managed])


def test_an_account_type_that_reads_as_live_stops_the_command():
    """If IB says so, believe it."""
    with pytest.raises(PaperOnlyError, match='reads as live'):
        check_paper(SETTINGS, [PAPER], 'Live Individual')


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
