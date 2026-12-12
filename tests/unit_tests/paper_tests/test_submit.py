"""The paper command that sends one order and cancels it, against the simulated IB (design 9.1)."""

import functools
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from quant_trading.broker.port import AccountSummary, BrokerOrder
from quant_trading.common.records import OrderType, TimeInForce
from quant_trading.orders.planning import Side
from tests.paper_tests import gateway, submit
from tests.paper_tests.common import (
    PaperOnlyError,
    Settings,
    checked_facts,
    write_result,
)
from tests.simulation.broker import CANCEL, START_NODE, SimulatedIb, load, save
from tests.simulation.canceller import TOO_LATE, SimulatedCanceller
from tests.simulation.submitter import NO_ANSWER_LISTED, REJECT, SimulatedSubmitter

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

ACCOUNT = 'DU0000001'
MOO_CLIENT, OWN_CLIENT = 17, 18
SETTINGS = Settings('127.0.0.1', 4002, MOO_CLIENT, ACCOUNT)
OWN = Settings('127.0.0.1', 4002, OWN_CLIENT, ACCOUNT)
SUMMARY = AccountSummary('INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), Decimal(900))
SPY = 756733
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)
ORDER = 'qt-paper-submit-20261212T200000-1'
RESTING = BrokerOrder(
    'qt-paper-moo-1', 900001, 12, MOO_CLIENT, SPY, Side.BUY, 1, 'MKT', 'OPG',
    'PreSubmitted', 0,
)  # fmt: skip
BY_HAND = BrokerOrder('', 900003, 0, 0, SPY, Side.SELL, 1, 'LMT', 'DAY', 'Submitted', 0)


class World:
    """A simulated paper account with another command's order resting in it."""

    def __init__(self, folder: Path, **state: Any) -> None:
        """Save the account's state and start a clock that only sleeping moves."""
        self.path = folder / 'ib.json'
        self.at = 0.0
        self.now: Callable[[], datetime] = lambda: NOW
        save(
            SimulatedIb([ACCOUNT], SUMMARY, open_orders=[RESTING, BY_HAND], **state),
            self.path,
        )
        self.tools = submit.Tools(
            submitter=lambda: SimulatedSubmitter(
                self.path, ACCOUNT, client_id=OWN_CLIENT, now=lambda: self.now()
            ),
            canceller=lambda: SimulatedCanceller(
                self.path, ACCOUNT, client_id=OWN_CLIENT
            ),
            monotonic=lambda: self.at,
            sleep=self.sleep,
        )

    def sleep(self, seconds: float) -> None:
        """Move the made-up time on."""
        self.at += seconds

    def open(self) -> list[BrokerOrder]:
        """Return what the simulated IB lists as open."""
        return load(self.path).open_orders


@pytest.mark.parametrize(
    ('stage', 'order_type', 'time_in_force'),
    [
        ('limit', OrderType.LIMIT, TimeInForce.DAY),
        ('moo', OrderType.MARKET, TimeInForce.OPENING_AUCTION),
    ],
)
def test_the_order_is_acknowledged_cancelled_and_gone_and_the_rest_is_untouched(
    tmp_path: Path, stage: str, order_type: OrderType, time_in_force: TimeInForce
):
    """The facts say what the node answered and what the canceller's list showed."""
    world = World(tmp_path)
    terms = submit.TERMS[stage]

    facts = submit.round_trip(world.tools, stage, OWN_CLIENT, NOW)

    assert (terms.order_type, terms.time_in_force) == (order_type, time_in_force)
    assert facts == {
        'node_started': True,
        'node_stopped': True,
        'outcome': 'acknowledged',
        'note': '',
        'venue_order_id_form': 'PERM',
        'listed_after_sending': 1,
        'listed_reference_is_the_order_id': True,
        'listed_under_this_client_id': True,
        'listed_status': 'PreSubmitted',
        'cancel_sent': 1,
        'listed_after_cancel': 0,
        'other_orders_before': 2,
        'other_orders_after': 2,
        'other_orders_unchanged': True,
        'problem': '',
    }
    assert checked_facts(facts, allowed=submit.ROUND_FIELDS, settings=OWN) == facts
    assert world.open() == [RESTING, BY_HAND]
    assert load(world.path).cancels_received == [ORDER]


def test_an_order_the_node_lost_sight_of_is_still_found_and_cancelled(tmp_path: Path):
    """Whatever the node reports, nothing of this command is left resting."""
    world = World(tmp_path, submissions={ORDER: NO_ANSWER_LISTED})

    facts = submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    assert (facts['outcome'], facts['venue_order_id_form']) == ('unknown', None)
    assert (facts['listed_after_sending'], facts['cancel_sent']) == (1, 1)
    assert facts['listed_after_cancel'] == 0
    assert world.open() == [RESTING, BY_HAND]


def test_an_order_ib_did_not_take_leaves_nothing_to_cancel(tmp_path: Path):
    """A rejection is reported as the port reports it, and no cancel is sent."""
    world = World(tmp_path, submissions={ORDER: REJECT})

    facts = submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    assert facts['outcome'] == 'unknown'
    assert (facts['listed_after_sending'], facts['cancel_sent']) == (0, 0)
    assert facts['listed_reference_is_the_order_id'] is None
    assert load(world.path).cancels_received == []


def test_a_node_that_does_not_start_sends_nothing_and_says_why(tmp_path: Path):
    """The report holds the port's own message, which names no account."""
    world = World(tmp_path, failing={START_NODE})

    facts = submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    assert (facts['node_started'], facts['outcome']) == (False, None)
    assert facts['problem'] != ''
    assert facts['listed_after_sending'] == 0
    assert world.open() == [RESTING, BY_HAND]


def test_a_cancel_that_does_not_get_through_is_reported_and_the_cancel_stage_retries(
    tmp_path: Path,
):
    """The order stays listed; a second round is refused until `cancel` took it back."""
    world = World(tmp_path, cancellations={ORDER: TOO_LATE})

    facts = submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    assert (facts['cancel_sent'], facts['listed_after_cancel']) == (1, 1)
    assert world.at >= 30
    with pytest.raises(PaperOnlyError, match='run the cancel stage first'):
        submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    state = load(world.path)
    state.cancellations = {}
    save(state, world.path)
    cleaned = submit.clean_up(world.tools, OWN_CLIENT)

    assert cleaned == {
        'found': 1,
        'cancel_sent': 1,
        'listed_after_cancel': 0,
        'other_orders_before': 2,
        'other_orders_after': 2,
        'other_orders_unchanged': True,
        'problem': '',
    }
    assert checked_facts(cleaned, allowed=submit.CANCEL_FIELDS, settings=OWN) == cleaned
    assert world.open() == [RESTING, BY_HAND]


def test_a_cancel_that_cannot_be_sent_keeps_the_report_and_points_to_the_cancel_stage(
    tmp_path: Path,
):
    """What the node said of the order is not lost when the canceller fails."""
    world = World(tmp_path, failing={CANCEL})

    facts = submit.round_trip(world.tools, 'limit', OWN_CLIENT, NOW)

    assert facts['outcome'] == 'acknowledged'
    assert str(facts['problem']).endswith('; run the cancel stage')
    assert 'cancel_sent' not in facts
    assert len(world.open()) == 3


def test_the_cancel_stage_leaves_an_order_of_this_command_under_another_client_id(
    tmp_path: Path,
):
    """It can be named only under the id that placed it, so it is found and not sent."""
    world = World(tmp_path)
    state = load(world.path)
    foreign = BrokerOrder(
        'qt-paper-submit-x-1', 900009, 5, 99, SPY, Side.BUY, 1, 'LMT', 'DAY',
        'Submitted', 0,
    )  # fmt: skip
    state.open_orders.append(foreign)
    save(state, world.path)

    cleaned = submit.clean_up(world.tools, OWN_CLIENT)

    assert (cleaned['found'], cleaned['cancel_sent']) == (1, 0)
    assert cleaned['listed_after_cancel'] == 1
    assert load(world.path).cancels_received == []


@pytest.mark.parametrize(
    ('environment', 'client_id'),
    [({}, 18), ({'QT_IB_SUBMIT_CLIENT_ID': '40'}, 40)],
)
def test_the_command_has_a_client_id_of_its_own(
    environment: dict[str, str], client_id: int
):
    """One more than the other commands' id, unless the owner names another."""
    assert submit.own_settings(SETTINGS, environment) == Settings(
        '127.0.0.1', 4002, client_id, ACCOUNT
    )


@pytest.mark.parametrize('text', ['17', '0', 'x', '-1'])
def test_the_other_commands_client_id_is_refused(text: str):
    """An order of theirs may rest under it; so is 0, which takes over manual orders."""
    with pytest.raises(PaperOnlyError, match='QT_IB_SUBMIT_CLIENT_ID must be'):
        submit.own_settings(SETTINGS, {'QT_IB_SUBMIT_CLIENT_ID': text})


@pytest.mark.parametrize(
    ('moment', 'refused'),
    [
        (datetime(2026, 12, 14, 14, 0, tzinfo=UTC), True),
        (datetime(2026, 12, 14, 14, 34, tzinfo=UTC), True),
        (datetime(2026, 12, 14, 13, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 14, 14, 35, tzinfo=UTC), False),
        (datetime(2026, 12, 12, 14, 10, tzinfo=UTC), False),
    ],
)
def test_the_moo_stage_is_refused_around_a_weekdays_open(
    moment: datetime, *, refused: bool
):
    """From 09:00 to 09:35 Eastern the order could fill before its cancel arrives."""
    if refused:
        with pytest.raises(PaperOnlyError, match='use the limit stage'):
            submit.check_moo_time(moment)
    else:
        submit.check_moo_time(moment)


def no_dotenv(path: Path) -> dict[str, str]:
    """Stand in for the owner's `.env`, which a test must not read."""
    del path
    return {}


def run_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, answer: str
) -> list[str]:
    """Run the `limit` stage with the account check, the question and the tools replaced."""
    events: list[str] = []

    @contextmanager
    def checked(settings: Settings) -> Generator[tuple[Any, str | None]]:
        events.append(f'account checked under client {settings.client_id}')
        yield None, 'INDIVIDUAL'
        events.append('check closed')

    real_confirm = gateway.confirm

    def confirm(settings: Settings, action: str) -> None:
        events.append(f'asked: {action}')
        real_confirm(settings, action, ask=lambda _: answer)

    def tools(settings: Settings) -> submit.Tools:
        events.append(f'tools for client {settings.client_id}')
        return world.tools

    (tmp_path / 'out').mkdir()
    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', checked)
    monkeypatch.setattr(gateway, 'confirm', confirm)
    monkeypatch.setattr(submit, '_tools', tools)
    monkeypatch.setattr(submit, 'read_dotenv', no_dotenv)
    monkeypatch.delenv('QT_IB_SUBMIT_CLIENT_ID', raising=False)
    monkeypatch.setattr(
        submit,
        'write_result',
        functools.partial(write_result, directory=tmp_path / 'out'),
    )
    submit.main(['tests.paper_tests.submit', 'limit'])
    return events


def test_the_command_checks_the_account_asks_and_then_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Everything happens under the command's own client id, after a yes."""
    world = World(tmp_path)
    # The command reads the machine's clock for the cutoff, so the node does too.
    world.now = lambda: datetime.now(UTC)

    events = run_command(tmp_path, monkeypatch, world, 'y')

    assert events == [
        'account checked under client 18',
        'check closed',
        f'asked: {submit.QUESTIONS["limit"]}',
        'tools for client 18',
    ]
    (written,) = (tmp_path / 'out').iterdir()
    report = json.loads(written.read_text(encoding='utf-8'))
    assert (report['test'], report['stage']) == ('submit', 'limit')
    assert (report['outcome'], report['listed_after_cancel']) == ('acknowledged', 0)
    assert ACCOUNT not in capsys.readouterr().out
    assert world.open() == [RESTING, BY_HAND]


def test_anything_but_yes_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """The question comes before the node is built."""
    world = World(tmp_path)

    with pytest.raises(SystemExit) as stopped:
        run_command(tmp_path, monkeypatch, world, 'n')

    assert stopped.value.code == 1
    assert capsys.readouterr().err == 'stopped: not confirmed; nothing was sent\n'
    assert list((tmp_path / 'out').iterdir()) == []
    assert world.open() == [RESTING, BY_HAND]
    assert load(world.path).cancels_received == []
