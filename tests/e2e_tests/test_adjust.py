"""The `adjust` command as a real process against the simulated IB (design section 4.1).

The owner records an adjustment event: it changes the shares the ledger
counts and closes the differences it explains, and only when the ledger and
IB agree afterwards. The week is the one of `test_rebalance`. All values are
invented.
"""

import dataclasses
import signal
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.ledger.store import AdjustmentSource
from tests.e2e_tests.scenario import ACCOUNT, QQQ, SPY, Scene, eastern, rising
from tests.e2e_tests.sim import sent_orders
from tests.e2e_tests.test_rebalance import BATCH, FRIDAY, ORDER, SATURDAY, SHARES
from tests.e2e_tests.test_resolve import lost_from_ib, never_sent, resolve

if TYPE_CHECKING:
    from pathlib import Path

    from tests.e2e_tests.scenario import Ran

EVIDENCE = 'activity statement of 2026-12-04, invented'
FREE = 'settled: nothing is left open'
OPEN = 'stopped: a reconciliation difference is open'
LEFT = 'stopped: the ledger was left as it is'
HELD = 10


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    """Set a scene on the Saturday after a rising week: the rule says buy."""
    scene = Scene(tmp_path)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    return scene


def adjust(
    scene: Scene,
    *arguments: str,
    kind: str = 'opening position',
    evidence: str = EVIDENCE,
    answer: str = 'adjust',
) -> Ran:
    """Run `adjust` and type the answer, the word by default."""
    return scene.run(
        'adjust',
        '--day',
        str(FRIDAY),
        '--kind',
        kind,
        '--evidence',
        evidence,
        *arguments,
        answers=f'{answer}\n',
    )


def holds_at_ib(scene: Scene, contract_id: int, shares: int) -> None:
    """Give the account a position that the ledger does not know."""
    state = scene.ib
    state.positions[contract_id] = shares
    scene.change_ib(state)


def set_cash(scene: Scene, cash: str) -> None:
    """Set every cash figure of the simulated account."""
    state = scene.ib
    state.summary = dataclasses.replace(
        state.summary, net_liquidation=Decimal(cash), total_cash=Decimal(cash)
    )
    scene.change_ib(state)


def recorded(scene: Scene) -> tuple[list[tuple[str, int | None, int | None]], int]:
    """Return the adjustment events as kind, contract and shares, and the open differences."""
    ledger = scene.ledger()
    try:
        events = ledger.adjustments(ACCOUNT)
        assert all(event.source is AdjustmentSource.OWNER for event in events)
        assert all(event.evidence == EVIDENCE for event in events)
        return (
            [(event.kind, event.contract_id, event.quantity) for event in events],
            len(ledger.open_differences(ACCOUNT)),
        )
    finally:
        ledger.close()


def test_an_opening_position_is_recorded_and_the_account_is_free(scene: Scene):
    """The first run of an account that holds shares stops; `adjust` clears it."""
    holds_at_ib(scene, SPY, HELD)
    assert scene.run().last_line == OPEN

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}', '--closes', '1')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert (
        f'change: instrument {SPY}: +{HELD} shares, from 0 to {HELD} in the ledger'
        in (ran.output)
    )
    assert (
        f'closes difference 1: instrument {SPY}: the ledger holds 0 and IB holds {HELD}'
        in ran.output
    )
    assert 'recorded: adjustment 1' in ran.output
    assert 'closed difference 1' in ran.output
    assert recorded(scene) == ([('opening position', SPY, HELD)], 0)
    assert 'note:' not in ran.output
    later = scene.approve(BATCH)
    assert later.status == 0
    assert 'difference' not in later.output
    assert [(line['side'], line['quantity']) for line in sent_orders(scene.sim)] == [
        ('buy', SHARES - HELD)
    ]


def test_a_contradicted_resolution_is_corrected_without_deleting_the_ledger(
    scene: Scene,
):
    """The owner said nothing filled while IB holds the shares; an adjustment explains them."""
    lost_from_ib(scene)
    assert resolve(scene).last_line == OPEN

    ran = adjust(
        scene,
        '--change',
        f'{SPY}=+{SHARES}',
        '--closes',
        '1',
        kind='resolution corrected',
    )

    assert (ran.status, ran.last_line) == (0, FREE)
    assert recorded(scene) == ([('resolution corrected', SPY, SHARES)], 0)
    assert f'closed batch {BATCH}' in ran.output
    scene.check_rules()


def test_a_change_that_does_not_agree_with_ib_is_not_recorded(scene: Scene):
    """A mistyped number, a wrong sign and a missing change are each refused."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()

    for arguments in (
        ('--change', f'{SPY}=+{HELD + 1}', '--closes', '1'),
        ('--change', f'{SPY}=-{HELD}', '--closes', '1'),
        ('--change', f'{QQQ}=+{HELD}', '--closes', '1'),
        ('--closes', '1'),
    ):
        ran = adjust(scene, *arguments)
        assert ran.status == 1
        assert ran.last_line.startswith(
            'stopped: the ledger and IB would not agree afterwards: instrument '
        )
        assert 'Type' not in ran.output

    assert recorded(scene) == ([], 1)
    assert (
        adjust(scene, '--change', f'{SPY}=+{HELD + 1}', '--closes', '1').last_line
        == 'stopped: the ledger and IB would not agree afterwards: instrument '
        f'{SPY}: the ledger would hold {HELD + 1} and IB holds {HELD}'
    )


def test_only_an_open_difference_of_the_account_is_closed(scene: Scene):
    """A number that names nothing, and one that was closed already."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()
    change = ('--change', f'{SPY}=+{HELD}')

    unknown = adjust(scene, *change, '--closes', '2')
    assert (unknown.status, unknown.last_line) == (
        1,
        'stopped: difference 2 is not an open difference of this account',
    )
    assert recorded(scene) == ([], 1)
    assert adjust(scene, *change, '--closes', '1').status == 0

    again = adjust(scene, '--closes', '1')
    assert again.last_line == (
        'stopped: difference 1 is not an open difference of this account'
    )
    assert recorded(scene) == ([('opening position', SPY, HELD)], 0)


@pytest.mark.parametrize('answer', ['', 'yes', 'ADJUST', 'adjust it'])
def test_anything_but_the_word_leaves_the_ledger(scene: Scene, answer: str):
    """Only the word itself records."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}', '--closes', '1', answer=answer)

    assert (ran.status, ran.last_line) == (1, LEFT)
    assert recorded(scene) == ([], 1)


def test_a_position_that_changed_during_the_question_leaves_the_ledger(scene: Scene):
    """IB is read again after the answer, which may have taken any time."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()
    process = scene.start_until_asked(
        'adjust',
        '--day',
        str(FRIDAY),
        '--kind',
        'opening position',
        '--evidence',
        EVIDENCE,
        '--change',
        f'{SPY}=+{HELD}',
        '--closes',
        '1',
    )
    holds_at_ib(scene, SPY, HELD + 5)

    ran = scene.answer(process, 'adjust\n')

    assert (ran.status, ran.last_line) == (
        1,
        (
            f'{LEFT}, because since the question the ledger and IB would not agree '
            f'afterwards: instrument {SPY}: the ledger would hold {HELD} and IB holds '
            f'{HELD + 5}'
        ),
    )
    assert recorded(scene) == ([], 1)


def test_nothing_is_adjusted_while_an_order_is_unfinished(scene: Scene):
    """The positions are derived only when every order is final."""
    never_sent(scene)

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}')

    assert (ran.status, ran.last_line) == (
        1,
        (
            'stopped: an order is not final, so the positions cannot be compared; '
            'settle or resolve it first'
        ),
    )
    assert ORDER not in ran.output
    assert recorded(scene) == ([], 0)
    assert sent_orders(scene.sim) == []


def test_a_trade_by_hand_is_recorded_before_any_run_finds_it(scene: Scene):
    """No difference is open yet; the event alone keeps the next run from stopping."""
    holds_at_ib(scene, SPY, HELD)

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}', kind='manual trade')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert recorded(scene) == ([('manual trade', SPY, HELD)], 0)


def test_two_changes_are_recorded_together_or_not_at_all(tmp_path: Path):
    """A change of contract id takes two events; one alone would not agree with IB."""
    scene = Scene(tmp_path, second_instrument=True)
    scene.set_closes(rising(FRIDAY))
    scene.set_clock(eastern(SATURDAY, '12:00'))
    assert scene.run('settle').last_line == FREE
    scene.hold(SPY, HELD, eastern(FRIDAY, '12:00'))
    state = scene.ib
    state.positions = {QQQ: HELD}
    scene.change_ib(state)
    assert scene.run('settle').last_line == OPEN
    ledger = scene.ledger()
    numbers = [one.difference_id for one in ledger.open_differences(ACCOUNT)]
    ledger.close()
    assert numbers == [1, 2]

    alone = adjust(scene, '--change', f'{SPY}=-{HELD}', '--closes', '1', kind='merger')
    assert alone.status == 1
    ran = scene.run(
        'adjust',
        '--day',
        str(FRIDAY),
        '--kind',
        'merger',
        '--evidence',
        'invented for the test',
        '--change',
        f'{SPY}=-{HELD}',
        '--change',
        f'{QQQ}=+{HELD}',
        '--closes',
        '1',
        '--closes',
        '2',
        answers='adjust\n',
    )

    assert (ran.status, ran.last_line) == (0, FREE)
    assert 'recorded: adjustment 2, 3' in ran.output
    ledger = scene.ledger()
    try:
        events = ledger.adjustments(ACCOUNT)[1:]
        assert [(event.contract_id, event.quantity) for event in events] == [
            (SPY, -HELD),
            (QQQ, HELD),
        ]
        assert ledger.open_differences(ACCOUNT) == []
    finally:
        ledger.close()


def test_a_cash_difference_closes_only_once_cash_is_back(scene: Scene):
    """A deposit is recorded with no share change, after IB shows it."""
    set_cash(scene, '-1.00')
    first = scene.run('settle')
    assert 'open difference: cash at IB is below zero' in first.output

    early = adjust(scene, '--closes', '1', kind='deposit')
    assert (early.status, early.last_line) == (
        1,
        'stopped: cash at IB is still below zero, so that difference stays open',
    )
    assert recorded(scene) == ([], 1)
    set_cash(scene, '50000.00')

    ran = adjust(scene, '--closes', '1', kind='deposit')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert recorded(scene) == ([('deposit', None, None)], 0)


def test_a_difference_left_unnamed_stays_open(scene: Scene):
    """The positions agree afterwards, and the account is still blocked."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}')

    assert (ran.status, ran.last_line) == (1, OPEN)
    assert recorded(scene) == ([('opening position', SPY, HELD)], 1)
    assert adjust(scene, '--closes', '1').last_line == FREE


def test_a_request_that_says_nothing_or_cannot_be_read_is_refused(scene: Scene):
    """Status 1 for what the ledger cannot take, 2 for what the command line cannot read."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()
    change = ('--change', f'{SPY}=+{HELD}')

    assert adjust(scene).last_line == (
        'stopped: an adjustment changes a share count or closes a difference'
    )
    assert adjust(scene, *change, *change).last_line == (
        'stopped: one instrument is changed twice'
    )
    assert adjust(scene, *change, '--closes', '1', '--closes', '1').last_line == (
        'stopped: one difference is named twice'
    )
    assert adjust(scene, *change, kind='a\nb').last_line == (
        'stopped: the kind must be 1 to 100 printable characters on one line'
    )
    assert adjust(scene, *change, evidence=' ').last_line == (
        'stopped: the evidence must be 1 to 500 printable characters on one line'
    )
    for bad in (f'{SPY}={HELD}', f'{SPY}=+0', f'{SPY}=+1.5', f'SPY=+{HELD}', f'{SPY}'):
        assert adjust(scene, '--change', bad).status == 2
    for bad in ('0', '-1', 'one'):
        assert adjust(scene, *change, '--closes', bad).status == 2
    ledger = scene.ledger()
    try:
        assert ledger.adjustments(ACCOUNT) == []
    finally:
        ledger.close()


def test_the_same_adjustment_is_not_recorded_twice(scene: Scene):
    """The second time the ledger would count the shares twice, and IB does not."""
    holds_at_ib(scene, SPY, HELD)
    assert adjust(scene, '--change', f'{SPY}=+{HELD}').status == 0

    again = adjust(scene, '--change', f'{SPY}=+{HELD}')

    assert (again.status, again.last_line) == (
        1,
        (
            'stopped: the ledger and IB would not agree afterwards: instrument '
            f'{SPY}: the ledger would hold {2 * HELD} and IB holds {HELD}'
        ),
    )
    assert recorded(scene) == ([('opening position', SPY, HELD)], 0)


def test_an_instrument_outside_the_configuration_is_recorded_with_a_warning(
    scene: Scene,
):
    """IB holds it, so the ledger must; the run will not trade it and says what to do."""
    holds_at_ib(scene, QQQ, HELD)

    ran = adjust(scene, '--change', f'{QQQ}=+{HELD}', kind='manual trade')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert (
        f"note: instrument {QQQ} is not one of the configuration's instruments; "
        'every run stops while the account holds it'
    ) in ran.output
    assert recorded(scene) == ([('manual trade', QQQ, HELD)], 0)
    later = scene.run()
    assert later.status == 1
    assert (
        f'instrument {QQQ} is held or on order and is not one of the '
        "configuration's instruments; the program does not trade it, so sell it "
        'at IB and record that with adjust, or add it to the configuration'
    ) in later.last_line
    assert 'target' not in later.last_line
    assert sent_orders(scene.sim) == []


def test_a_short_position_is_recorded_with_a_warning(scene: Scene):
    """The ledger agrees with IB, and every run still stops on the short position."""
    holds_at_ib(scene, SPY, -HELD)

    ran = adjust(scene, '--change', f'{SPY}=-{HELD}', kind='manual trade')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert (
        f'note: instrument {SPY} is short by {HELD}; every run stops while the '
        'account is short'
    ) in ran.output
    later = scene.run()
    assert later.status == 1
    assert f'instrument {SPY} has a short position of {-HELD}' in later.last_line
    assert sent_orders(scene.sim) == []


def test_adjust_runs_while_the_kill_switch_is_set(scene: Scene):
    """It sends nothing, so the kill switch does not stop it."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()
    assert scene.run('kill', '--reason', 'looking into it').status == 0

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}', '--closes', '1')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert recorded(scene) == ([('opening position', SPY, HELD)], 0)
    assert scene.run().last_line == 'stopped: the kill switch is set'


def test_an_input_that_ends_records_nothing(scene: Scene):
    """No answer at all, as from a closed pipe, leaves the ledger."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()

    ran = scene.run(
        'adjust', '--day', str(FRIDAY), '--kind', 'opening position', '--evidence', EVIDENCE,
        '--change', f'{SPY}=+{HELD}', '--closes', '1',
    )  # fmt: skip

    assert (ran.status, ran.last_line) == (1, LEFT)
    assert recorded(scene) == ([], 1)


def test_a_difference_from_the_flex_comparison_is_closed_on_the_owners_word(
    scene: Scene,
):
    """Nothing can check it against IB's positions; the evidence is the record."""
    assert scene.run('settle').status == 0
    ledger = scene.ledger()
    ledger.open_difference(
        ACCOUNT,
        f'order {ORDER}: execution 0001.01 differs between the ledger and the '
        'Flex report',
        at=eastern(SATURDAY, '11:00'),
    )
    ledger.close()
    assert scene.run('settle').last_line == OPEN

    ran = adjust(scene, '--closes', '1', kind='price correction')

    assert (ran.status, ran.last_line) == (0, FREE)
    assert recorded(scene) == ([('price correction', None, None)], 0)


def test_an_interrupt_at_the_question_records_nothing(scene: Scene):
    """Control-C ends the command with one line of its own."""
    holds_at_ib(scene, SPY, HELD)
    scene.run()
    waiting = scene.start_until_asked(
        'adjust', '--day', str(FRIDAY), '--kind', 'opening position', '--evidence', EVIDENCE,
        '--change', f'{SPY}=+{HELD}', '--closes', '1',
    )  # fmt: skip
    waiting.send_signal(signal.SIGINT)

    ran = scene.answer(waiting, '')

    assert ran.status == 1
    assert ran.output == (
        '\nstopped: interrupted; `status` shows whether the difference is still open\n'
    )
    assert recorded(scene) == ([], 1)


def test_positions_that_cannot_be_read_stop_the_adjustment(scene: Scene):
    """Without IB's positions nothing can be compared, so nothing is recorded."""
    assert scene.run('settle').status == 0
    state = scene.ib
    state.positions[SPY] = HELD
    state.failing.add('positions')
    scene.change_ib(state)

    ran = adjust(scene, '--change', f'{SPY}=+{HELD}')

    assert ran.status == 1
    assert ran.last_line.startswith('stopped: ')
    assert 'Type' not in ran.output
    assert recorded(scene) == ([], 0)


def test_status_counts_the_adjustment_events(scene: Scene):
    """The number of events and the last one's kind and time."""
    holds_at_ib(scene, SPY, HELD)
    assert adjust(scene, '--change', f'{SPY}=+{HELD}').status == 0

    shown = scene.run('status')

    assert (
        'adjustment events: 1, the last on 2026-12-05 12:00 EST: opening position'
        in shown.output.splitlines()
    )
    assert shown.last_line.startswith('status: nothing blocks a new batch')


def test_weekend_requires_an_explicit_session_and_keeps_the_entry_time(scene: Scene):
    """Saturday entry must name the actual trading session."""
    holds_at_ib(scene, SPY, 1)
    scene.run()
    args = (
        'adjust',
        '--kind',
        'transfer',
        '--evidence',
        EVIDENCE,
        '--change',
        f'{SPY}=+1',
        '--closes',
        '1',
    )
    missing = scene.run(*args, answers='adjust\n')
    assert missing.status != 0
    assert '--day' in missing.output
    assert scene.run(*args, '--day', str(SATURDAY), answers='adjust\n').status != 0
    assert scene.run(*args, '--day', str(FRIDAY), answers='adjust\n').status == 0
    ledger = scene.ledger()
    try:
        (event,) = ledger.adjustments(ACCOUNT)
        assert event.at == eastern(SATURDAY, '12:00')
        assert str(FRIDAY) in event.note
    finally:
        ledger.close()
