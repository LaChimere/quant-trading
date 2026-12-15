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
REFERENCE = 'qtest-moo-buy-20261211T213000Z'
SELL_REFERENCE = 'qtest-moo-sell-20261214T150000Z'
LATER = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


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

    def positions(self, _account: str = '') -> list[Any]:
        """Return ib_async's cache, which is empty: nothing was fetched at startup."""
        self.calls.append('positions')
        return []

    def reqPositions(self) -> list[Any]:  # noqa: N802 - ib_async's name
        """Ask for the positions."""
        self.calls.append('reqPositions')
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
        if self.answer_status in {'Cancelled', 'Inactive'}:
            self.completed.append(placed)
        else:
            self.open.append(placed)
        return placed

    def cancelOrder(self, order: Any) -> None:  # noqa: N802 - ib_async's name
        """Cancel an open order, if cancelling works."""
        self.calls.append(f'cancelOrder {order.orderRef}')
        for listed in list(self.open):
            if listed.order is order and self.cancel_works:
                listed.orderStatus.status = 'Cancelled'
                self.open.remove(listed)
                self.completed.append(listed)

    def sleep(self, seconds: float) -> None:
        """Do not really wait."""
        self.calls.append(f'sleep {seconds}')


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeBroker:
    """Send results to a temporary folder and answer yes to every question."""
    monkeypatch.setattr(common, 'RESULTS', tmp_path)
    monkeypatch.setattr('builtins.input', answer_yes)
    monkeypatch.setattr(gateway, 'attended', lambda: True)
    return FakeBroker()


def stage_file(tmp_path: Path) -> Path:
    """Return the stage file's path."""
    return tmp_path / moo.STAGE_FILE


def kept(tmp_path: Path) -> dict[str, Any]:
    """Return what the stage file holds."""
    return json.loads(stage_file(tmp_path).read_text())


def spy(shares: float, account: str = PAPER) -> Any:
    """Build a position in SPY."""
    return SimpleNamespace(
        account=account, contract=SimpleNamespace(symbol='SPY'), position=shares
    )


def fill(broker: FakeBroker, reference: str) -> None:
    """Let the exchange fill an open order."""
    (listed,) = [each for each in broker.open if each.order.orderRef == reference]
    listed.orderStatus.status = 'Filled'
    broker.open.remove(listed)
    broker.completed.append(listed)


def test_a_question_without_a_terminal_stops_the_stage(monkeypatch: pytest.MonkeyPatch):
    """A pipe that answers yes is not the owner."""
    monkeypatch.setattr(gateway, 'attended', lambda: False)
    monkeypatch.setattr('builtins.input', answer_yes)

    with pytest.raises(PaperOnlyError, match='needs a person at a terminal'):
        gateway.confirm(SETTINGS, 'Send it?')


def test_the_question_goes_to_the_error_stream(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Redirecting the output to a file must not write the four characters there."""
    monkeypatch.setattr(gateway, 'attended', lambda: True)
    monkeypatch.setattr('builtins.input', answer_yes)

    gateway.confirm(SETTINGS, 'Send it?')

    printed = capsys.readouterr()
    assert printed.out == ''
    assert printed.err == 'Paper account ending in 0001. Send it? [y/N] '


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
    assert (order.account, order.orderRef, order.transmit) == (PAPER, REFERENCE, True)
    assert facts == {
        'sent': True,
        'status': 'PreSubmitted',
        'error_code': None,
        'listed_open_after_sending': True,
    }
    assert kept(tmp_path) == {
        'reference': REFERENCE,
        'bought': False,
        'sell_reference': None,
    }
    assert (
        common.checked_facts(facts, allowed=moo.SEND_FIELDS, settings=SETTINGS) == facts
    )


def test_place_asks_before_it_sends_and_sends_nothing_on_a_no(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Nothing reaches the Gateway but the listings of open orders and positions."""
    monkeypatch.setattr('builtins.input', answer_no)

    with pytest.raises(PaperOnlyError, match='not confirmed'):
        moo.place(broker, SETTINGS, now=NOW)

    assert broker.calls == ['reqAllOpenOrders', 'reqPositions']
    assert broker.placed == []
    assert not stage_file(tmp_path).exists()


@pytest.mark.parametrize(
    ('held', 'told'),
    [([], 'no'), ([spy(3)], 'yes'), ([spy(0)], 'no'), ([spy(3, 'DU0000002')], 'no')],
)
def test_the_question_says_when_the_account_already_holds_spy(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, held: list[Any], told: str
):
    """The owner sees the position before agreeing; the cache is not what is read."""
    broker.held = held
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return 'y'

    monkeypatch.setattr(gateway, 'ask_at_terminal', ask)

    moo.place(broker, SETTINGS, now=NOW)

    (question,) = asked
    assert ('already holds SPY' in question) is (told == 'yes')
    assert 'positions' not in broker.calls


def test_place_refuses_while_an_order_of_these_commands_is_open(broker: FakeBroker):
    """A rerun must not add a second share."""
    broker.open = [trade('qtest-moo-buy-20261204T213000Z')]

    with pytest.raises(PaperOnlyError, match='is open; run `moo cancel` first'):
        moo.place(broker, SETTINGS, now=NOW)

    assert broker.placed == []


def test_place_refuses_while_an_earlier_stage_is_on_record(broker: FakeBroker):
    """An earlier order may have filled; the owner looks first."""
    moo.write_stage(moo.Stage('qtest-moo-buy-old'))

    with pytest.raises(PaperOnlyError, match='an earlier `moo place` is on record'):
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
        assert kept(tmp_path)['reference'] == REFERENCE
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


def test_check_finds_the_order_after_a_disconnect(broker: FakeBroker, tmp_path: Path):
    """Still listed, with its status, and nothing held yet."""
    moo.place(broker, SETTINGS, now=NOW)

    facts = moo.check(broker, SETTINGS)

    assert facts == {
        'listed_open': True,
        'open_status': 'PreSubmitted',
        'listed_completed': False,
        'completed_status': None,
        'holds_spy': False,
        'share_recorded': False,
        'sell_status': None,
    }
    assert kept(tmp_path)['bought'] is False
    assert (
        common.checked_facts(facts, allowed=moo.CHECK_FIELDS, settings=SETTINGS)
        == facts
    )


def test_check_records_the_share_a_filled_order_bought(
    broker: FakeBroker, tmp_path: Path
):
    """After the open: listed as completed, one share held, and the share on record."""
    moo.place(broker, SETTINGS, now=NOW)
    fill(broker, REFERENCE)
    broker.completed.append(trade('by hand', 'Cancelled'))
    broker.held = [spy(1)]

    facts = moo.check(broker, SETTINGS)

    assert facts == {
        'listed_open': False,
        'open_status': None,
        'listed_completed': True,
        'completed_status': 'Filled',
        'holds_spy': True,
        'share_recorded': True,
        'sell_status': None,
    }
    assert kept(tmp_path) == {
        'reference': REFERENCE,
        'bought': True,
        'sell_reference': None,
    }
    assert 'reqPositions' in broker.calls
    assert 'positions' not in broker.calls


def test_a_fill_of_another_order_records_nothing(broker: FakeBroker, tmp_path: Path):
    """Only the order on record counts."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.completed = [
        trade('qtest-moo-buy-other', 'Filled'),
        trade('by hand', 'Filled'),
    ]

    assert moo.check(broker, SETTINGS)['share_recorded'] is False
    assert kept(tmp_path)['bought'] is False


def test_check_reports_an_order_that_has_vanished(broker: FakeBroker):
    """Neither open nor completed: the answer the design most needs to know about."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []

    facts = moo.check(broker, SETTINGS)

    assert (facts['listed_open'], facts['listed_completed']) == (False, False)


def test_check_needs_an_order_that_place_sent(broker: FakeBroker):
    """Without a stage file there is nothing to look for."""
    with pytest.raises(PaperOnlyError, match='no order of `moo place` is on record'):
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
        'cancelled': 1,
        'still_open_after_cancel': 0,
        'share_recorded': False,
        'stage_kept': False,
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
    broker.open = [trade('qtest-moo-a'), by_hand, trade('qtest-moo-b')]

    facts = moo.cancel(broker, SETTINGS)

    assert (facts['open_orders'], facts['cancelled']) == (2, 2)
    assert broker.open == [by_hand]
    assert [call for call in broker.calls if call.startswith('cancelOrder')] == [
        'cancelOrder qtest-moo-a',
        'cancelOrder qtest-moo-b',
    ]


def test_cancel_with_nothing_open_asks_nothing_and_forgets_an_unfilled_stage(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """A rejected or interrupted order leaves a stage file; cancel clears it without a question."""
    moo.write_stage(moo.Stage(REFERENCE))
    monkeypatch.setattr('builtins.input', must_not_ask)

    facts = moo.cancel(broker, SETTINGS)

    assert facts == {
        'open_orders': 0,
        'cancelled': 0,
        'still_open_after_cancel': 0,
        'share_recorded': False,
        'stage_kept': False,
    }
    assert not stage_file(tmp_path).exists()


def test_cancel_keeps_the_record_of_a_bought_share(broker: FakeBroker, tmp_path: Path):
    """Shares must not pile up: after a fill, cancel does not free the way for another buy."""
    moo.place(broker, SETTINGS, now=NOW)
    fill(broker, REFERENCE)
    broker.held = [spy(1)]

    facts = moo.cancel(broker, SETTINGS)

    assert (facts['share_recorded'], facts['stage_kept']) == (True, True)
    assert kept(tmp_path)['bought'] is True
    with pytest.raises(PaperOnlyError, match='an earlier `moo place` is on record'):
        moo.place(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1


def test_cancel_that_does_not_take_keeps_the_stage(broker: FakeBroker, tmp_path: Path):
    """After the exchange's cancel cutoff an auction order cannot be taken back."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.cancel_works = False

    facts = moo.cancel(broker, SETTINGS)

    assert (facts['cancelled'], facts['still_open_after_cancel']) == (0, 1)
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


# sell.


def bought(broker: FakeBroker) -> None:
    """Place the order, let it fill and let check record the share."""
    moo.place(broker, SETTINGS, now=NOW)
    fill(broker, REFERENCE)
    broker.held = [spy(1)]
    moo.check(broker, SETTINGS)


def test_sell_sells_the_one_recorded_share(broker: FakeBroker, tmp_path: Path):
    """One sell, market, for the day, on the named account."""
    bought(broker)

    facts = moo.sell(broker, SETTINGS, now=LATER)

    (_, (_, order)) = broker.placed
    assert (order.action, order.totalQuantity, order.orderType, order.tif) == (
        'SELL',
        Decimal(1),
        'MKT',
        'DAY',
    )
    assert (order.account, order.orderRef) == (PAPER, SELL_REFERENCE)
    assert facts['sent'] is True
    assert kept(tmp_path) == {
        'reference': REFERENCE,
        'bought': True,
        'sell_reference': SELL_REFERENCE,
    }


def test_nothing_is_sold_without_a_record(broker: FakeBroker):
    """Whatever the account holds."""
    broker.held = [spy(5)]

    with pytest.raises(PaperOnlyError, match='no order of `moo place` is on record'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert broker.placed == []


def test_nothing_is_sold_before_a_fill_is_on_record(broker: FakeBroker):
    """A resting buy is not a share."""
    moo.place(broker, SETTINGS, now=NOW)

    with pytest.raises(PaperOnlyError, match='no bought share is on record'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1


def test_the_share_is_sold_only_once(broker: FakeBroker):
    """A second sell would open a short position."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)

    with pytest.raises(PaperOnlyError, match='a sell was already sent'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 2


def test_sell_asks_first(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """A no sends nothing and records no sell."""
    bought(broker)
    monkeypatch.setattr('builtins.input', answer_no)

    with pytest.raises(PaperOnlyError, match='not confirmed'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1
    assert kept(tmp_path)['sell_reference'] is None


def test_check_after_the_sell_filled_forgets_the_stage(
    broker: FakeBroker, tmp_path: Path
):
    """The round trip is over and place may run again."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)
    fill(broker, SELL_REFERENCE)
    broker.held = []

    facts = moo.check(broker, SETTINGS)

    assert (facts['sell_status'], facts['share_recorded'], facts['holds_spy']) == (
        'Filled',
        False,
        False,
    )
    assert not stage_file(tmp_path).exists()


def test_a_cancelled_sell_leaves_the_share_on_record_to_sell_again(
    broker: FakeBroker, tmp_path: Path
):
    """The share is still there, so the record is too, and a new sell may go."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)

    facts = moo.cancel(broker, SETTINGS)

    assert (facts['cancelled'], facts['share_recorded']) == (1, True)
    assert kept(tmp_path) == {
        'reference': REFERENCE,
        'bought': True,
        'sell_reference': None,
    }
    moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 3


def test_a_resting_sell_is_not_forgotten_by_check(broker: FakeBroker, tmp_path: Path):
    """While the sell is open its reference stays."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)

    facts = moo.check(broker, SETTINGS)

    assert facts['sell_status'] == 'PreSubmitted'
    assert kept(tmp_path)['sell_reference'] == SELL_REFERENCE


# What IB no longer lists.


def test_a_sell_that_ib_lists_nowhere_is_not_sent_again(
    broker: FakeBroker, tmp_path: Path
):
    """IB may drop a filled order from its lists; a second sell would open a short position."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)
    fill(broker, SELL_REFERENCE)
    broker.completed = []
    broker.held = [spy(2)]

    moo.check(broker, SETTINGS)
    moo.cancel(broker, SETTINGS)

    assert kept(tmp_path)['sell_reference'] == SELL_REFERENCE
    with pytest.raises(PaperOnlyError, match='a sell was already sent'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 2


@pytest.mark.parametrize('stage', ['check', 'cancel'])
def test_a_sell_listed_nowhere_with_no_spy_left_ends_the_round_trip(
    broker: FakeBroker, tmp_path: Path, stage: str
):
    """The account is the evidence that the share was sold."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)
    fill(broker, SELL_REFERENCE)
    broker.completed = []
    broker.held = []

    moo.run(stage, broker, SETTINGS, LATER)

    assert not stage_file(tmp_path).exists()


@pytest.mark.parametrize('stage', ['check', 'cancel'])
def test_a_resting_sell_stays_on_record_after_the_share_was_closed_by_hand(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str
):
    """The sell could still fill; forgetting it would hide a short position."""
    bought(broker)
    moo.sell(broker, SETTINGS, now=LATER)
    broker.held = []
    broker.cancel_works = False

    moo.run(stage, broker, SETTINGS, LATER)

    assert kept(tmp_path)['sell_reference'] == SELL_REFERENCE
    monkeypatch.setattr('builtins.input', must_not_ask)
    with pytest.raises(PaperOnlyError):
        moo.place(broker, SETTINGS, now=LATER)


@pytest.mark.parametrize('held', [[], [spy(0)], [spy(-1)], [spy(1, 'DU0000002')]])
def test_nothing_is_sold_unless_the_account_holds_a_share(
    broker: FakeBroker, tmp_path: Path, held: list[Any]
):
    """Not on the record alone: the owner may have closed the share by hand."""
    bought(broker)
    broker.held = held

    with pytest.raises(PaperOnlyError, match='holds no share of SPY to sell'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1
    assert kept(tmp_path)['sell_reference'] is None


def test_a_position_in_another_symbol_is_not_spy(broker: FakeBroker):
    """Only SPY counts as the share."""
    bought(broker)
    broker.held = [
        SimpleNamespace(
            account=PAPER, contract=SimpleNamespace(symbol='QQQ'), position=4.0
        )
    ]

    with pytest.raises(PaperOnlyError, match='holds no share of SPY'):
        moo.sell(broker, SETTINGS, now=LATER)


def test_sell_refuses_while_an_order_of_these_commands_is_open(broker: FakeBroker):
    """Also one the record does not know."""
    bought(broker)
    broker.open = [trade('qtest-moo-buy-unknown')]

    with pytest.raises(PaperOnlyError, match='an order is open'):
        moo.sell(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1


def test_a_buy_that_ib_no_longer_lists_stays_on_record_while_spy_is_held(
    broker: FakeBroker, tmp_path: Path
):
    """It may have filled; forgetting it would let a second share be bought."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []
    broker.held = [spy(1)]

    facts = moo.cancel(broker, SETTINGS)

    assert (facts['stage_kept'], facts['share_recorded']) == (True, False)
    with pytest.raises(PaperOnlyError, match='an earlier `moo place` is on record'):
        moo.place(broker, SETTINGS, now=LATER)
    assert len(broker.placed) == 1
    assert stage_file(tmp_path).exists()


def test_a_cancelled_buy_is_forgotten_even_if_the_account_holds_spy(
    broker: FakeBroker, tmp_path: Path
):
    """IB shows the cancel, so the owner's own SPY does not keep the stage."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.held = [spy(10)]

    moo.cancel(broker, SETTINGS)

    assert not stage_file(tmp_path).exists()


def test_a_share_closed_by_hand_lets_cancel_forget_the_stage(
    broker: FakeBroker, tmp_path: Path
):
    """The way out when the owner sold the share in TWS."""
    bought(broker)
    broker.held = []

    facts = moo.cancel(broker, SETTINGS)

    assert facts['stage_kept'] is False
    assert not stage_file(tmp_path).exists()


def test_check_never_forgets_a_buy_it_cannot_see(broker: FakeBroker, tmp_path: Path):
    """After a restart IB may list nothing for a while; that is what the stage tests."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []

    moo.check(broker, SETTINGS)

    assert stage_file(tmp_path).exists()


def test_a_fill_shown_only_in_the_open_list_counts(broker: FakeBroker, tmp_path: Path):
    """Right after the fill IB may still list the order as open, with status Filled."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open[0].orderStatus.status = 'Filled'

    assert moo.check(broker, SETTINGS)['share_recorded'] is True
    assert kept(tmp_path)['bought'] is True


def test_check_asks_for_all_completed_orders_not_only_the_apis(broker: FakeBroker):
    """An order sent in an earlier session must still be found."""
    moo.place(broker, SETTINGS, now=NOW)

    moo.check(broker, SETTINGS)

    assert 'reqCompletedOrders apiOnly=False' in broker.calls


@pytest.mark.parametrize(
    'text',
    [
        '',
        '[]',
        '{"reference": "qtest-moo-buy-x"}',
        '{"reference": "qtest-moo-buy-x", "bought": "false", "sell_reference": null}',
        '{"reference": 7, "bought": false, "sell_reference": null}',
        '{"reference": "qtest-moo-buy-x", "bought": true, "sell_reference": 3}',
        '{"reference": "qt-paper-buy-x", "bought": false, "sell_reference": null}',
        '{"reference": "qtest-moo-buy-x", "bought": true, "sell_reference": "qt-paper-sell-x"}',
    ],
)
@pytest.mark.parametrize('stage', ['place', 'check', 'cancel', 'sell'])
def test_a_stage_file_that_cannot_be_read_stops_every_stage_before_anything_is_sent(
    broker: FakeBroker, tmp_path: Path, text: str, stage: str
):
    """Nothing is guessed from a damaged record, and no cancel goes out first."""
    stage_file(tmp_path).write_text(text)
    broker.open = [trade('qtest-moo-buy-x')]
    broker.held = [spy(1)]

    with pytest.raises(PaperOnlyError, match='cannot be read'):
        moo.run(stage, broker, SETTINGS, LATER)

    assert broker.placed == []
    assert not [call for call in broker.calls if call.startswith('cancelOrder')]
    assert stage_file(tmp_path).read_text() == text


def test_the_stage_file_is_replaced_whole(broker: FakeBroker, tmp_path: Path):
    """No draft is left beside it."""
    moo.place(broker, SETTINGS, now=NOW)

    assert [path.name for path in tmp_path.iterdir()] == [moo.STAGE_FILE]


@pytest.mark.parametrize('missing', ['screen', 'keyboard', 'keyboard and screen'])
def test_a_question_needs_both_the_keyboard_and_the_screen(
    monkeypatch: pytest.MonkeyPatch, missing: str
):
    """With the error stream sent to a file the owner would not see the question."""
    monkeypatch.setattr(
        'sys.stdin', SimpleNamespace(isatty=lambda: 'keyboard' not in missing)
    )
    monkeypatch.setattr(
        'sys.stderr', SimpleNamespace(isatty=lambda: 'screen' not in missing)
    )

    assert gateway.attended() is False


def test_a_fill_outweighs_a_cancel_shown_for_the_same_order(
    broker: FakeBroker, tmp_path: Path
):
    """IB may show an order twice; a share that was bought must be recorded."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []
    broker.completed = [trade(REFERENCE, 'Cancelled'), trade(REFERENCE, 'Filled')]
    broker.held = [spy(1)]

    assert moo.cancel(broker, SETTINGS)['share_recorded'] is True
    assert kept(tmp_path)['bought'] is True


def test_a_cancel_made_through_the_api_counts_as_cancelled(
    broker: FakeBroker, tmp_path: Path
):
    """IB's status for it is ApiCancelled."""
    moo.place(broker, SETTINGS, now=NOW)
    broker.open = []
    broker.completed = [trade(REFERENCE, 'ApiCancelled')]
    broker.held = [spy(5)]

    moo.cancel(broker, SETTINGS)

    assert not stage_file(tmp_path).exists()


@pytest.mark.parametrize('stage', ['place', 'sell'])
def test_nothing_is_recorded_if_the_contract_lookup_fails(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str
):
    """The record is written only when the order is about to leave."""
    if stage == 'sell':
        bought(broker)
    before = stage_file(tmp_path).read_text() if stage == 'sell' else None

    def silent(_contract: Any) -> list[Any]:
        raise TimeoutError

    monkeypatch.setattr(broker, 'qualifyContracts', silent)

    with pytest.raises(TimeoutError):
        moo.run(stage, broker, SETTINGS, LATER)

    after = stage_file(tmp_path).read_text() if stage_file(tmp_path).exists() else None
    assert after == before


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
    monkeypatch.setattr(gateway, 'attended', lambda: True)
    FakeGateway.instances = []
    FakeGateway.managed = [PAPER]
    return FakeGateway


def test_the_place_stage_checks_the_account_before_it_lists_or_sends_anything(
    command: type[FakeGateway], capsys: pytest.CaptureFixture[str]
):
    """Connect for orders, account checks, listing, question, contract, order."""
    moo.main(['tests.paper_tests.moo', 'place'])

    (connection,) = command.instances
    assert connection.calls[:8] == [
        'connect readonly=False fetch=0',
        'managedAccounts',
        'accountSummary',
        'reqAllOpenOrders',
        'reqPositions',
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


def test_the_check_stage_connects_read_only(command: type[FakeGateway]):
    """Looking sends nothing."""
    moo.write_stage(moo.Stage(REFERENCE))

    moo.main(['tests.paper_tests.moo', 'check'])

    (connection,) = command.instances
    assert connection.calls[0] == 'connect readonly=True fetch=0'
    assert not any(
        call.startswith(('placeOrder', 'cancelOrder')) for call in connection.calls
    )


def test_an_unknown_stage_lists_the_four(capsys: pytest.CaptureFixture[str]):
    """Usage, and exit status 2."""
    with pytest.raises(SystemExit) as stopped:
        moo.main(['tests.paper_tests.moo', 'buy'])

    assert stopped.value.code == 2
    assert (
        capsys.readouterr().err.strip()
        == 'usage: python -m tests.paper_tests.moo <cancel | check | place | sell>'
    )


@pytest.mark.parametrize(
    'failure', [TimeoutError('no answer for DU0000001'), ConnectionError()]
)
def test_a_gateway_that_stops_answering_ends_the_stage_without_a_traceback(
    command: type[FakeGateway],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
):
    """Only the kind of failure is shown: IB's messages can carry the account id."""

    def silent(_self: FakeGateway) -> list[Any]:
        raise failure

    monkeypatch.setattr(command, 'reqAllOpenOrders', silent)

    with pytest.raises(SystemExit):
        moo.main(['tests.paper_tests.moo', 'place'])

    printed = capsys.readouterr()
    assert printed.err.startswith('stopped: the stage did not finish')
    assert PAPER not in printed.out + printed.err
    assert command.instances[0].calls[-1] == 'disconnect'


def test_an_interrupt_ends_the_stage_without_a_traceback(
    command: type[FakeGateway],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Ctrl-C at the question or while waiting."""

    def interrupted(_question: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr('builtins.input', interrupted)

    with pytest.raises(SystemExit):
        moo.main(['tests.paper_tests.moo', 'place'])

    assert 'stopped: interrupted' in capsys.readouterr().err
    assert command.instances[0].placed == []


def test_the_command_refuses_to_print_a_fact_outside_the_allowed_list(
    command: type[FakeGateway],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """The list of allowed fields is applied to what a stage returns."""
    assert command.instances == []

    def leaky(_ib: Any, _settings: Settings, *, now: datetime) -> dict[str, Any]:
        return {'account': PAPER, 'at': now.isoformat()}

    monkeypatch.setattr(moo, 'place', leaky)

    with pytest.raises(ValueError, match='not a field this stage may report'):
        moo.main(['tests.paper_tests.moo', 'place'])

    assert PAPER not in capsys.readouterr().out
