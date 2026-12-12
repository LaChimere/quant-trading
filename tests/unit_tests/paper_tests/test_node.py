"""The paper command that starts the node, against simulated clients (design 9.1)."""

import functools
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NoReturn, override

import pytest

from quant_trading.broker.port import AccountSummary
from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import NautilusSubmitter, NodeSettings
from quant_trading.submit.port import Outcome, SubmitterError
from tests.paper_tests import gateway, node
from tests.paper_tests.common import (
    RESULTS,
    PaperOnlyError,
    Settings,
    checked_facts,
    write_result,
)
from tests.simulation.broker import START_NODE, SimulatedIb, save
from tests.simulation.nautilus import SimulatedVenue, simulated_wiring
from tests.simulation.submitter import SimulatedSubmitter

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from quant_trading.broker.ib import Connection
    from quant_trading.submit.port import NodeStart, SubmitResult

ACCOUNT = 'DU0000001'
SETTINGS = Settings('127.0.0.1', 4002, 17, ACCOUNT)
NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
SUMMARY = AccountSummary('INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), Decimal(900))
STARTED: dict[str, node.Fact] = {
    'instrument': 'SPY.ARCA',
    'node_started': True,
    'node_stopped': True,
    'problem': '',
}


def simulated(path: Path, **state: Any) -> SimulatedSubmitter:
    """Return a simulated submitter over a paper account saved at the path."""
    save(SimulatedIb([ACCOUNT], SUMMARY, **state), path)
    return SimulatedSubmitter(path, ACCOUNT, client_id=17, now=lambda: NOW)


def real_node(venue: SimulatedVenue) -> NautilusSubmitter:
    """Return the real node with simulated clients, configured as the command does."""
    return NautilusSubmitter(
        NodeSettings({node.SPY: node.INSTRUMENT}, 10, 10), simulated_wiring(venue)
    )


def test_a_node_that_starts_and_stops_is_reported_so(tmp_path: Path):
    """The report holds two yeses and no problem."""
    facts = node.observe(simulated(tmp_path / 'ib.json'), node.node_start(NOW))

    assert facts == STARTED
    assert checked_facts(facts, allowed=node.FIELDS, settings=SETTINGS) == facts


def test_a_node_that_does_not_start_is_reported_with_its_problem(tmp_path: Path):
    """The problem is reportable text; the submitter is still stopped."""
    submitter = simulated(tmp_path / 'ib.json', failing={START_NODE})

    facts = node.observe(submitter, node.node_start(NOW))

    assert facts == {
        'instrument': 'SPY.ARCA',
        'node_started': False,
        'node_stopped': True,
        'problem': 'the node did not start: running it failed  RuntimeError ',
    }
    assert checked_facts(facts, allowed=node.FIELDS, settings=SETTINGS) == facts


def test_the_real_node_starts_on_the_commands_own_start():
    """The command's batch id, price and limit are ones a node can be built from."""
    venue = SimulatedVenue({node.SPY: node.INSTRUMENT})

    facts = node.observe(real_node(venue), node.node_start(datetime.now(UTC)))

    assert facts == STARTED
    assert venue.received == []
    assert venue.cancels == []


def test_an_instrument_id_that_is_another_contract_is_the_problem_reported():
    """The command is run on the paper Gateway to find exactly this."""
    venue = SimulatedVenue({4391: node.INSTRUMENT})

    facts = node.observe(real_node(venue), node.node_start(datetime.now(UTC)))

    assert facts['node_started'] is False
    assert facts['node_stopped'] is True
    assert facts['problem'] == (
        'the node did not start: instrument SPY.ARCA is not contract 756733'
    )


def test_nothing_could_be_sent_under_the_commands_start():
    """The kill switch reads as set, so an order handed over would not leave."""
    venue = SimulatedVenue({node.SPY: node.INSTRUMENT})
    submitter = real_node(venue)
    submitter.start(node.node_start(datetime.now(UTC)))
    order = NewOrder(f'{node.BATCH}-1', Order(node.SPY, Side.BUY, 1), MARKET_ON_OPEN)

    try:
        result = submitter.submit(order)
    finally:
        submitter.stop()

    assert (result.outcome, result.note) == (Outcome.NOT_SENT, 'the kill switch is set')
    assert venue.received == []


class _Stuck:
    """A submitter whose node starts and then does not end."""

    def start(self, start: NodeStart) -> None:
        """Start as asked."""

    def submit(self, order: object) -> SubmitResult:
        """Take no order."""
        raise AssertionError(order)

    def stop(self) -> None:
        """Fail as a node that hangs does."""
        message = 'the node did not stop in time'
        raise SubmitterError(message)


def test_a_node_that_does_not_stop_is_reported():
    """Both halves are reported, whatever the other did."""
    facts = node.observe(_Stuck(), node.node_start(NOW))

    assert facts['node_started'] is True
    assert facts['node_stopped'] is False
    assert facts['problem'] == 'the node did not stop in time'


class _Recording(SimulatedSubmitter):
    """A simulated submitter that remembers what the command built it from."""

    built: tuple[Connection, NodeSettings] | None = None

    @override
    def start(self, start: NodeStart) -> None:
        assert start.kill_switch_is_set() is True
        super().start(start)


@pytest.mark.parametrize('stage', ['start', 'start_logged'])
def test_the_command_checks_the_account_then_starts_the_node_and_writes_the_report(
    stage: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """The account check's connection is closed before the node is built."""
    events: list[str] = []
    save(SimulatedIb([ACCOUNT], SUMMARY), tmp_path / 'ib.json')
    submitter = _Recording(tmp_path / 'ib.json', ACCOUNT, client_id=17, now=lambda: NOW)

    @contextmanager
    def connected(_: Settings) -> Generator[tuple[Any, str | None]]:
        events.append('connected')
        yield None, 'INDIVIDUAL'
        events.append('disconnected')

    def build(connection: Connection, settings: NodeSettings) -> SimulatedSubmitter:
        events.append('node built')
        submitter.built = (connection, settings)
        return submitter

    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', connected)
    monkeypatch.setattr(node, 'ib_submitter', build)
    monkeypatch.setattr(
        node,
        'write_result',
        functools.partial(write_result, directory=tmp_path / 'out'),
    )
    (tmp_path / 'out').mkdir()

    node.main(['tests.paper_tests.node', stage])

    assert events == ['connected', 'disconnected', 'node built']
    assert submitter.built is not None
    connection, settings = submitter.built
    assert (connection.host, connection.port, connection.client_id) == (
        '127.0.0.1',
        4002,
        17,
    )
    assert connection.account == ACCOUNT
    assert settings.instruments == {756733: 'SPY.ARCA'}
    assert settings.log_directory == (
        RESULTS / 'node_logs' if stage == 'start_logged' else None
    )
    printed = capsys.readouterr()
    (written,) = (tmp_path / 'out').iterdir()
    report = json.loads(written.read_text(encoding='utf-8'))
    assert {name: report[name] for name in STARTED} == STARTED
    assert (report['test'], report['stage']) == ('node', stage)
    assert ACCOUNT not in printed.out + printed.err


def test_an_account_that_is_not_the_paper_one_ends_the_command_before_any_node(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """No node is built when the account check refuses."""

    def refused(_: Settings) -> NoReturn:
        message = 'IB reports an account type that reads as live'
        raise PaperOnlyError(message)

    def build(*_: object) -> SimulatedSubmitter:
        raise AssertionError

    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', refused)
    monkeypatch.setattr(node, 'ib_submitter', build)

    with pytest.raises(SystemExit) as stopped:
        node.main(['tests.paper_tests.node', 'start'])

    assert stopped.value.code == 1
    assert capsys.readouterr().err == (
        'stopped: IB reports an account type that reads as live\n'
    )


def test_an_unknown_stage_is_refused():
    """The command has two stages and no order stage."""
    with pytest.raises(SystemExit) as stopped:
        node.main(['tests.paper_tests.node', 'submit'])

    assert stopped.value.code == 2


UNANSWERED = (
    'stopped: IB did not answer, or the connection failed ({}); nothing is reported\n'
)


@pytest.mark.parametrize(
    ('failure', 'line'),
    [
        (KeyboardInterrupt(), 'stopped: interrupted; nothing is reported\n'),
        (ConnectionResetError(ACCOUNT), UNANSWERED.format('ConnectionResetError')),
        (TimeoutError(ACCOUNT), UNANSWERED.format('TimeoutError')),
    ],
)
@pytest.mark.parametrize('where', ['account check', 'node'])
def test_a_command_that_is_interrupted_or_unanswered_stops_with_one_line(
    failure: BaseException,
    line: str,
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """No traceback and no result; a node that was started is stopped."""
    stopped_nodes: list[str] = []

    @contextmanager
    def checked(_: Settings) -> Generator[tuple[Any, str | None]]:
        if where == 'account check':
            raise failure
        yield None, 'INDIVIDUAL'

    class Interrupted:
        def start(self, _start: NodeStart) -> None:
            raise failure

        def submit(self, order: object) -> SubmitResult:
            raise AssertionError(order)

        def stop(self) -> None:
            stopped_nodes.append('stopped')

    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', checked)

    def build(_connection: Connection, _settings: NodeSettings) -> Interrupted:
        return Interrupted()

    monkeypatch.setattr(node, 'ib_submitter', build)

    with pytest.raises(SystemExit) as stopped:
        node.main(['tests.paper_tests.node', 'start'])

    printed = capsys.readouterr()
    assert stopped.value.code == 1
    assert (printed.out, printed.err) == ('', line)
    assert stopped_nodes == (['stopped'] if where == 'node' else [])
