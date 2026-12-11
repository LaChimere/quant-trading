"""The market-on-open paper command against a made-up Gateway (design section 9.1)."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tests.paper_tests import common, gateway, moo
from tests.paper_tests.common import PaperOnlyError, Settings, settings_from

if TYPE_CHECKING:
    from pathlib import Path

PAPER = 'DU0000001'
ENV = {'QT_IB_PORT': '4002', 'QT_IB_CLIENT_ID': '17', 'QT_IB_ACCOUNT': PAPER}
SETTINGS = Settings('127.0.0.1', 4002, 17, PAPER)
NOW = datetime(2026, 12, 11, 21, 30, tzinfo=UTC)
REFERENCE = 'qt-paper-20261211T213000Z'


def must_not_ask(_question: str) -> str:
    """Fail the test if a question is asked."""
    pytest.fail('a question was asked')


def answer_yes(_question: str) -> str:
    """Answer yes to a confirmation."""
    return 'y'


def answer_no(_question: str) -> str:
    """Answer no to a confirmation."""
    return 'n'


def trade(reference: str, status: str = 'PreSubmitted', error: int = 0) -> Any:
    """Build what ib_async calls a trade: an order, its status and its log."""
    return SimpleNamespace(
        order=SimpleNamespace(orderRef=reference),
        orderStatus=SimpleNamespace(status=status),
        log=[SimpleNamespace(errorCode=0), SimpleNamespace(errorCode=error)],
    )


class FakeBroker:
    """A made-up Gateway that keeps open orders and records every call."""

    def __init__(self) -> None:
        """Start with nothing open."""
        self.calls: list[str] = []
        self.open: list[Any] = []
        self.completed: list[Any] = []
        self.held: list[Any] = []
        self.placed: list[tuple[Any, Any]] = []
        self.answer_status = 'PreSubmitted'
        self.answer_error = 0
        self.cancel_works = True
        self.known_contract = True

    def reqAllOpenOrders(self) -> list[Any]:  # noqa: N802 - ib_async's name
        """List the open orders."""
        self.calls.append('reqAllOpenOrders')
        return list(self.open)

    def reqCompletedOrders(self, *, apiOnly: bool) -> list[Any]:  # noqa: N802, N803 - ib_async's names
        """List the completed orders."""
        self.calls.append(f'reqCompletedOrders apiOnly={apiOnly}')
        return list(self.completed)

    def positions(self, account: str) -> list[Any]:
        """List the positions."""
        self.calls.append('positions')
        assert account == PAPER
        return list(self.held)

    def qualifyContracts(self, contract: Any) -> list[Any]:  # noqa: N802 - ib_async's name
        """Recognise the contract, or not."""
        self.calls.append(f'qualifyContracts {contract.symbol}')
        return [contract if self.known_contract else None]

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802 - ib_async's name
        """Take an order and list it as open."""
        self.calls.append('placeOrder')
        self.placed.append((contract, order))
        placed = trade(order.orderRef, self.answer_status, self.answer_error)
        placed.order = order
        if self.answer_status not in {'Cancelled', 'Inactive'}:
            self.open.append(placed)
        return placed

    def cancelOrder(self, order: Any) -> None:  # noqa: N802 - ib_async's name
        """Cancel an open order, if cancelling works."""
        self.calls.append(f'cancelOrder {order.orderRef}')
        for listed in list(self.open):
            if listed.order is order and self.cancel_works:
                listed.orderStatus.status = 'Cancelled'
                self.open.remove(listed)

    def sleep(self, seconds: float) -> None:
        """Do not really wait."""
        self.calls.append(f'sleep {seconds}')


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeBroker:
    """Send results to a temporary folder and answer yes to every question."""
    monkeypatch.setattr(common, 'RESULTS', tmp_path)
    monkeypatch.setattr('builtins.input', answer_yes)
    return FakeBroker()


def stage_file(tmp_path: Path) -> Path:
    """Return the stage file's path."""
    return tmp_path / moo.STAGE_FILE


# Confirmation.


@pytest.mark.parametrize('answer', ['y', 'Y', ' yes ', 'YES'])
def test_only_a_yes_confirms(answer: str):
    """The question shows the last four characters of the account id and no more."""
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return answer

    gateway.confirm(SETTINGS, 'Send it?', ask=ask)

    assert asked == ['Paper account ending in 0001. Send it? [y/N] ']
    assert PAPER not in asked[0]


@pytest.mark.parametrize('answer', ['', 'n', 'no', 'yep', 'DU0000001', '1'])
def test_anything_else_stops_the_stage(answer: str):
    """Also an empty line, which is what pressing return gives."""
    with pytest.raises(PaperOnlyError, match='not confirmed; nothing was sent'):
        gateway.confirm(SETTINGS, 'Send it?', ask=lambda _: answer)


def test_the_end_of_input_stops_the_stage():
    """A stage never runs unattended."""

    def closed(_question: str) -> str:
        raise EOFError

    with pytest.raises(PaperOnlyError, match='not confirmed'):
        gateway.confirm(SETTINGS, 'Send it?', ask=closed)


# place.


def test_place_sends_one_share_of_spy_at_the_open_on_the_named_account(
    broker: FakeBroker, tmp_path: Path
):
    """One buy, market, for the opening auction, tagged so the commands can find it again."""
    facts = moo.place(broker, SETTINGS, now=NOW)

    ((contract, order),) = broker.placed
    assert (contract.symbol, contract.exchange, contract.currency) == (
        'SPY',
        'SMART',
        'USD',
    )
    assert (order.action, order.totalQuantity, order.orderType, order.tif) == (
        'BUY',
        Decimal(1),
        'MKT',
        'OPG',
    )
    assert (order.account, order.orderRef) == (PAPER, REFERENCE)
    assert facts == {
        'sent': True,
        'status': 'PreSubmitted',
        'error_code': None,
        'listed_open_after_sending': True,
    }
    assert json.loads(stage_file(tmp_path).read_text()) == {'reference': REFERENCE}
    assert (
        common.checked_facts(facts, allowed=moo.PLACE_FIELDS, settings=SETTINGS)
        == facts
    )


def test_place_asks_before_it_sends_and_sends_nothing_on_a_no(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Nothing reaches the Gateway but the first listing of open orders."""
    monkeypatch.setattr('builtins.input', answer_no)

    with pytest.raises(PaperOnlyError, match='not confirmed'):
        moo.place(broker, SETTINGS, now=NOW)

    assert broker.calls == ['reqAllOpenOrders']
    assert broker.placed == []
    assert not stage_file(tmp_path).exists()


def test_place_refuses_while_an_order_of_these_commands_is_open(broker: FakeBroker):
    """A rerun must not add a second share."""
    broker.open = [trade('qt-paper-20261204T213000Z')]

    with pytest.raises(PaperOnlyError, match='still open; run `moo cancel` first'):
        moo.place(broker, SETTINGS, now=NOW)

    assert broker.placed == []


def test_place_refuses_while_a_stage_file_is_left(broker: FakeBroker, tmp_path: Path):
    """An earlier order may have filled; the owner looks first."""
    stage_file(tmp_path).write_text(json.dumps({'reference': 'qt-paper-old'}))

    with pytest.raises(PaperOnlyError, match='still open'):
        moo.place(broker, SETTINGS, now=NOW)
    assert broker.placed == []


def test_place_leaves_other_peoples_orders_alone(broker: FakeBroker):
    """An order placed by hand in the paper account does not block the stage."""
    broker.open = [trade('by hand'), trade('')]

    moo.place(broker, SETTINGS, now=NOW)

    assert len(broker.placed) == 1


def test_the_reference_is_written_down_before_the_order_leaves(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """A crash right after sending must not lose track of the order."""

    def crash(_contract: Any, _order: Any) -> Any:
        assert json.loads(stage_file(tmp_path).read_text()) == {'reference': REFERENCE}
        raise KeyboardInterrupt

    monkeypatch.setattr(broker, 'placeOrder', crash)

    with pytest.raises(KeyboardInterrupt):
        moo.place(broker, SETTINGS, now=NOW)
    assert stage_file(tmp_path).exists()


def test_place_reports_a_rejection_with_its_error_code(broker: FakeBroker):
    """Paper accounts may not take auction orders at all; that is what this stage finds out."""
    broker.answer_status, broker.answer_error = 'Cancelled', 201

    facts = moo.place(broker, SETTINGS, now=NOW)

    assert facts == {
        'sent': True,
        'status': 'Cancelled',
        'error_code': 201,
        'listed_open_after_sending': False,
    }


def test_place_waits_a_bounded_time_for_ibs_first_answer(broker: FakeBroker):
    """An order that stays pending is reported as pending, not waited on for ever."""
    broker.answer_status = 'PendingSubmit'

    facts = moo.place(broker, SETTINGS, now=NOW)

    assert facts['status'] == 'PendingSubmit'
    assert broker.calls.count('sleep 0.5') == 20


def test_place_stops_if_ib_does_not_know_the_contract(broker: FakeBroker):
    """Nothing is sent on a guess."""
    broker.known_contract = False

    with pytest.raises(PaperOnlyError, match='did not recognise the SPY contract'):
        moo.place(broker, SETTINGS, now=NOW)
    assert broker.placed == []


# check.


def test_check_finds_the_order_after_a_disconnect(broker: FakeBroker):
    """Still listed, with its status, and nothing held yet."""
    moo.place(broker, SETTINGS, now=NOW)

    facts = moo.check(broker, SETTINGS)

    assert facts == {
        'listed_open': True,
        'open_status': 'PreSubmitted',
        'listed_completed': False,
        'completed_status': None,
        'holds_spy': False,
    }
    assert (
        common.checked_facts(facts, allowed=moo.CHECK_FIELDS, settings=SETTINGS)
        == facts
    )


def test_check_reports_a_filled_order_and_the_position(broker: FakeBroker):
    """After the open: no longer open, listed as completed, one share held."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.completed = [trade(REFERENCE, 'Filled'), trade('by hand', 'Cancelled')]
    broker.open = []
    broker.held = [
        SimpleNamespace(contract=SimpleNamespace(symbol='SPY'), position=1.0)
    ]

    facts = moo.check(broker, SETTINGS)

    assert facts == {
        'listed_open': False,
        'open_status': None,
        'listed_completed': True,
        'completed_status': 'Filled',
        'holds_spy': True,
    }


def test_check_reports_an_order_that_has_vanished(broker: FakeBroker):
    """Neither open nor completed: the answer the design most needs to know about."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []

    facts = moo.check(broker, SETTINGS)

    assert (facts['listed_open'], facts['listed_completed']) == (False, False)


def test_check_needs_an_order_that_place_sent(broker: FakeBroker):
    """Without a stage file there is nothing to look for."""
    with pytest.raises(PaperOnlyError, match='no order was placed'):
        moo.check(broker, SETTINGS)


# cancel.


def test_cancel_takes_the_order_back_and_forgets_the_stage(
    broker: FakeBroker, tmp_path: Path
):
    """After that, place may run again."""
    moo.place(broker, SETTINGS, now=NOW)

    facts = moo.cancel(broker, SETTINGS)

    assert facts == {
        'open_orders': 1,
        'status_after_cancel': 'Cancelled',
        'still_open_after_cancel': 0,
    }
    assert f'cancelOrder {REFERENCE}' in broker.calls
    assert not stage_file(tmp_path).exists()
    assert (
        common.checked_facts(facts, allowed=moo.CANCEL_FIELDS, settings=SETTINGS)
        == facts
    )


def test_cancel_cleans_up_without_a_stage_file_and_leaves_other_orders(
    broker: FakeBroker,
):
    """Two leftovers of these commands and one order placed by hand."""
    by_hand = trade('by hand')
    broker.open = [trade('qt-paper-a'), by_hand, trade('qt-paper-b')]

    facts = moo.cancel(broker, SETTINGS)

    assert facts['open_orders'] == 2
    assert broker.open == [by_hand]
    assert [call for call in broker.calls if call.startswith('cancelOrder')] == [
        'cancelOrder qt-paper-a',
        'cancelOrder qt-paper-b',
    ]


def test_cancel_with_nothing_open_asks_nothing_and_forgets_a_stale_stage(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """A filled order leaves a stage file; cancel clears it without a question."""
    stage_file(tmp_path).write_text(json.dumps({'reference': REFERENCE}))
    monkeypatch.setattr('builtins.input', must_not_ask)

    facts = moo.cancel(broker, SETTINGS)

    assert facts == {
        'open_orders': 0,
        'status_after_cancel': None,
        'still_open_after_cancel': 0,
    }
    assert not stage_file(tmp_path).exists()


def test_cancel_that_does_not_take_keeps_the_stage(broker: FakeBroker, tmp_path: Path):
    """After the exchange's cancel cutoff an auction order cannot be taken back."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.cancel_works = False

    facts = moo.cancel(broker, SETTINGS)

    assert facts['still_open_after_cancel'] == 1
    assert stage_file(tmp_path).exists()


def test_cancel_sends_nothing_on_a_no(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
):
    """The order stays as it was."""
    moo.place(broker, SETTINGS, now=NOW)
    monkeypatch.setattr('builtins.input', answer_no)

    with pytest.raises(PaperOnlyError, match='not confirmed'):
        moo.cancel(broker, SETTINGS)
    assert not [call for call in broker.calls if call.startswith('cancelOrder')]


# The command.


class FakeGateway(FakeBroker):
    """The made-up Gateway as `ib_async.IB`, with the connection calls added."""

    instances: list[FakeGateway] = []  # noqa: RUF012 - shared on purpose, reset by the fixture
    managed: list[str] = [PAPER]  # noqa: RUF012 - shared on purpose, reset by the fixture
    RequestTimeout: float = 0

    def __init__(self) -> None:
        """Remember each connection the command makes."""
        super().__init__()
        FakeGateway.instances.append(self)

    def connect(self, host: str, port: int, **options: Any) -> None:
        """Record how the connection was asked for."""
        self.calls.append(
            f'connect readonly={options["readonly"]} fetch={options["fetchFields"].value}'
        )
        assert (host, port) == ('127.0.0.1', 4002)

    def managedAccounts(self) -> list[str]:  # noqa: N802 - ib_async's name
        """Return the accounts the made-up Gateway manages."""
        self.calls.append('managedAccounts')
        return self.managed

    def accountSummary(self, account: str) -> list[Any]:  # noqa: N802 - ib_async's name
        """Return a summary with the account type in it."""
        self.calls.append('accountSummary')
        return [SimpleNamespace(tag='AccountType', value='INDIVIDUAL', account=account)]

    def disconnect(self) -> None:
        """Record the disconnect."""
        self.calls.append('disconnect')


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[FakeGateway]:
    """Point the command at the made-up Gateway."""
    monkeypatch.setattr(gateway, 'IB', FakeGateway)
    monkeypatch.setattr(gateway, 'load_settings', lambda: settings_from(ENV))
    monkeypatch.setattr(common, 'RESULTS', tmp_path)
    monkeypatch.setattr('builtins.input', answer_yes)
    FakeGateway.instances = []
    FakeGateway.managed = [PAPER]
    return FakeGateway


def test_the_place_stage_checks_the_account_before_it_lists_or_sends_anything(
    command: type[FakeGateway], capsys: pytest.CaptureFixture[str]
):
    """Connect for orders, account checks, listing, question, contract, order."""
    moo.main(['tests.paper_tests.moo', 'place'])

    (connection,) = command.instances
    assert connection.calls[:7] == [
        'connect readonly=False fetch=0',
        'managedAccounts',
        'accountSummary',
        'reqAllOpenOrders',
        'qualifyContracts SPY',
        'placeOrder',
        'reqAllOpenOrders',
    ]
    assert connection.calls[-1] == 'disconnect'
    printed = capsys.readouterr()
    assert json.loads(printed.out)['sent'] is True
    assert PAPER not in printed.out + printed.err


def test_a_gateway_that_manages_another_account_gets_no_order(
    command: type[FakeGateway], capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    """Whatever the owner answers: the question is never reached."""
    command.managed = ['U7654321']

    with pytest.raises(SystemExit):
        moo.main(['tests.paper_tests.moo', 'place'])

    (connection,) = command.instances
    assert connection.calls == [
        'connect readonly=False fetch=0',
        'managedAccounts',
        'disconnect',
    ]
    assert connection.placed == []
    assert capsys.readouterr().err.startswith('stopped: the Gateway manages')
    assert list(tmp_path.iterdir()) == []


def test_the_check_stage_connects_read_only(command: type[FakeGateway], tmp_path: Path):
    """Looking sends nothing."""
    (tmp_path / moo.STAGE_FILE).write_text(json.dumps({'reference': REFERENCE}))

    moo.main(['tests.paper_tests.moo', 'check'])

    (connection,) = command.instances
    assert connection.calls[0] == 'connect readonly=True fetch=0'
    assert not any(
        call.startswith(('placeOrder', 'cancelOrder')) for call in connection.calls
    )


def test_an_unknown_stage_lists_the_three(capsys: pytest.CaptureFixture[str]):
    """Usage, and exit status 2."""
    with pytest.raises(SystemExit) as stopped:
        moo.main(['tests.paper_tests.moo', 'sell'])

    assert stopped.value.code == 2
    assert (
        capsys.readouterr().err.strip()
        == 'usage: python -m tests.paper_tests.moo <cancel | check | place>'
    )
