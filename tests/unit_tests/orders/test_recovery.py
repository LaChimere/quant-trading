"""The recovery table of design section 4.1, one test per rule."""

import itertools
from typing import Any

import pytest

from quant_trading.orders.recovery import (
    IbEvidence,
    OrderFacts,
    OwnerResolutionNeeded,
    Recovered,
    recover_order,
)
from quant_trading.orders.states import (
    FINAL_ORDER_STATES,
    UNFINISHED_ORDER_STATES,
    OrderState,
    Source,
    check_order_transition,
)

QUANTITY = 100
COMPLETE = {'time_in_force_ended': True, 'fill_session_covered': True}


def order(
    quantity: int = QUANTITY, *, recorded: int = 0, cancel_recorded: bool = False
) -> OrderFacts:
    """Build an order of 100 shares with nothing recorded unless told otherwise."""
    return OrderFacts(
        quantity=quantity,
        recorded_fill_quantity=recorded,
        cancel_recorded=cancel_recorded,
    )


def evidence(
    *,
    listed_open: bool = False,
    cancelled_before_fill_session: bool = False,
    time_in_force_ended: bool = False,
    fill_session_covered: bool = False,
    filled: int = 0,
) -> IbEvidence:
    """Build IB evidence that shows nothing unless told otherwise."""
    return IbEvidence(
        listed_open=listed_open,
        cancelled_before_fill_session=cancelled_before_fill_session,
        time_in_force_ended=time_in_force_ended,
        fill_session_covered=fill_session_covered,
        merged_fill_quantity=filled,
    )


def test_an_order_listed_open_without_fills_is_submitted():
    """Row 1: normal before the fill session."""
    result = recover_order(order(), evidence(listed_open=True))

    assert result == Recovered(OrderState.SUBMITTED, 0)


def test_an_order_listed_open_with_fills_is_partially_filled():
    """Row 1: the merged quantity is kept."""
    result = recover_order(order(), evidence(listed_open=True, filled=40))

    assert result == Recovered(OrderState.PARTIALLY_FILLED, 40)


def test_the_open_order_list_wins_over_a_complete_record():
    """The first matching row decides: an open order is not settled."""
    result = recover_order(order(), evidence(listed_open=True, filled=40, **COMPLETE))

    assert result == Recovered(OrderState.PARTIALLY_FILLED, 40)


def test_an_order_ib_still_lists_is_not_final_even_when_fully_filled():
    """Row 1 comes before row 3; a later run settles it once IB drops it."""
    result = recover_order(
        order(), evidence(listed_open=True, filled=QUANTITY, **COMPLETE)
    )

    assert result == Recovered(OrderState.PARTIALLY_FILLED, QUANTITY)


def test_an_order_not_open_and_not_yet_covered_is_submit_unknown():
    """Row 2: nothing is known yet."""
    result = recover_order(order(), evidence())

    assert result == Recovered(OrderState.SUBMIT_UNKNOWN, 0)


def test_an_ended_order_waits_for_a_source_that_covers_its_session():
    """Row 2: fills seen so far do not settle it."""
    result = recover_order(order(), evidence(time_in_force_ended=True, filled=QUANTITY))

    assert result == Recovered(OrderState.SUBMIT_UNKNOWN, QUANTITY)


def test_coverage_alone_does_not_settle_an_order_that_can_still_fill():
    """Row 2: the time in force has not ended."""
    result = recover_order(order(), evidence(fill_session_covered=True))

    assert result == Recovered(OrderState.SUBMIT_UNKNOWN, 0)


def test_fills_equal_to_the_quantity_make_the_order_filled():
    """Row 3."""
    result = recover_order(order(), evidence(filled=QUANTITY, **COMPLETE))

    assert result == Recovered(OrderState.FILLED, QUANTITY)


def test_a_full_fill_wins_over_a_recorded_cancel():
    """Row 3: the cancel request came too late."""
    result = recover_order(
        order(cancel_recorded=True), evidence(filled=QUANTITY, **COMPLETE)
    )

    assert result == Recovered(OrderState.FILLED, QUANTITY)


def test_a_recorded_cancel_makes_a_short_order_cancelled():
    """Row 3: the part that filled is kept."""
    result = recover_order(order(cancel_recorded=True), evidence(filled=40, **COMPLETE))

    assert result == Recovered(OrderState.CANCELLED, 40)


def test_a_short_order_without_a_cancel_request_is_expired():
    """Row 3: also an order cancelled by hand in IBKR's apps."""
    result = recover_order(order(), evidence(filled=40, **COMPLETE))

    assert result == Recovered(OrderState.EXPIRED, 40)


def test_an_order_that_never_reached_ib_expires_with_nothing_filled():
    """A run that crashed before sending leaves a planned order; it is never resent."""
    result = recover_order(order(), evidence(**COMPLETE))

    assert result == Recovered(OrderState.EXPIRED, 0)


def test_a_cancel_before_the_fill_session_settles_without_coverage():
    """Row 3, first condition: IB's completed orders show the cancel."""
    cancelled_early = evidence(cancelled_before_fill_session=True)

    assert recover_order(order(cancel_recorded=True), cancelled_early) == Recovered(
        OrderState.CANCELLED, 0
    )
    assert recover_order(order(), cancelled_early) == Recovered(OrderState.EXPIRED, 0)


@pytest.mark.parametrize('filled', [1, 40, QUANTITY])
@pytest.mark.parametrize('cancel_recorded', [True, False])
@pytest.mark.parametrize('listed_open', [True, False])
def test_a_cancel_before_the_fill_session_with_fills_goes_to_the_owner(
    filled: int, *, cancel_recorded: bool, listed_open: bool
):
    """An order cancelled before its session cannot have filled, however it was cancelled."""
    result = recover_order(
        order(cancel_recorded=cancel_recorded),
        evidence(
            listed_open=listed_open, cancelled_before_fill_session=True, filled=filled
        ),
    )

    assert isinstance(result, OwnerResolutionNeeded)
    assert 'cancelled before its fill session' in result.reason
    assert str(filled) in result.reason


@pytest.mark.parametrize('listed_open', [True, False])
def test_fills_above_the_quantity_go_to_the_owner(*, listed_open: bool):
    """IB's record cannot explain more shares than were ordered."""
    result = recover_order(
        order(), evidence(listed_open=listed_open, filled=QUANTITY + 1, **COMPLETE)
    )

    assert isinstance(result, OwnerResolutionNeeded)
    assert str(QUANTITY + 1) in result.reason


@pytest.mark.parametrize('listed_open', [True, False])
@pytest.mark.parametrize('merged', [0, 30])
def test_fewer_fills_than_the_ledger_holds_go_to_the_owner(
    merged: int, *, listed_open: bool
):
    """The merge left the ledger out, or IB revised a fill downward: 40 shares must not vanish."""
    result = recover_order(
        order(recorded=40),
        evidence(listed_open=listed_open, filled=merged, **COMPLETE),
    )

    assert isinstance(result, OwnerResolutionNeeded)
    assert '40' in result.reason


def test_a_recorded_fill_still_counts_when_no_ib_source_shows_it_today():
    """The day after a partial fill: the API has moved on and Flex is not out yet."""
    result = recover_order(
        order(recorded=40), evidence(time_in_force_ended=True, filled=40)
    )

    assert result == Recovered(OrderState.SUBMIT_UNKNOWN, 40)


def test_a_one_share_order_is_recovered_like_any_other():
    """A small account buys single shares."""
    assert recover_order(order(1), evidence(filled=1, **COMPLETE)) == Recovered(
        OrderState.FILLED, 1
    )
    assert recover_order(order(1), evidence(**COMPLETE)) == Recovered(
        OrderState.EXPIRED, 0
    )


def test_recorded_fills_confirmed_by_ib_settle_normally():
    """The ledger's 40 shares are part of the merged 100."""
    result = recover_order(order(recorded=40), evidence(filled=QUANTITY, **COMPLETE))

    assert result == Recovered(OrderState.FILLED, QUANTITY)


@pytest.mark.parametrize('quantity', [0, -5])
def test_an_order_needs_a_positive_quantity(quantity: int):
    """A zero or negative quantity is a ledger error, not evidence."""
    with pytest.raises(ValueError, match='order quantity'):
        recover_order(order(quantity), evidence())


def test_a_negative_fill_quantity_is_rejected():
    """Merged fills are a count of shares."""
    with pytest.raises(ValueError, match='merged fill quantity'):
        recover_order(order(), evidence(filled=-1))


@pytest.mark.parametrize('bad', [40.0, float('nan'), True])
def test_a_fill_quantity_that_is_not_a_whole_number_is_rejected(bad: Any):
    """IB reports shares as floats; a value from that untyped boundary is refused."""
    with pytest.raises(TypeError, match='merged fill quantity'):
        recover_order(order(), evidence(filled=bad))


@pytest.mark.parametrize('bad', [100.0, float('nan'), True])
def test_an_order_quantity_that_is_not_a_whole_number_is_rejected(bad: Any):
    """A NaN quantity would pass every comparison and settle the order."""
    with pytest.raises(TypeError, match='order quantity'):
        recover_order(order(bad), evidence())


@pytest.mark.parametrize('bad', [-1, 40.0, True])
def test_a_recorded_fill_quantity_must_be_a_count_of_shares(bad: Any):
    """The ledger's own figure is checked like IB's."""
    with pytest.raises((TypeError, ValueError), match='recorded fill quantity'):
        recover_order(order(recorded=bad), evidence())


@pytest.mark.parametrize(
    'flag',
    [
        'listed_open',
        'cancelled_before_fill_session',
        'time_in_force_ended',
        'fill_session_covered',
    ],
)
@pytest.mark.parametrize('bad', [None, 0, 'False', []])
def test_an_evidence_flag_must_be_true_or_false(flag: str, bad: Any):
    """A failed read of IB's open orders must not pass as "not listed"."""
    flags: dict[str, Any] = {
        'listed_open': False,
        'cancelled_before_fill_session': False,
        'time_in_force_ended': True,
        'fill_session_covered': True,
        flag: bad,
    }

    with pytest.raises(TypeError, match=flag):
        recover_order(order(), IbEvidence(merged_fill_quantity=0, **flags))


@pytest.mark.parametrize('bad', [None, 'no', 1])
def test_the_cancel_record_must_be_true_or_false(bad: Any):
    """A truthy string must not turn an expired order into a cancelled one."""
    facts = OrderFacts(quantity=QUANTITY, recorded_fill_quantity=0, cancel_recorded=bad)

    with pytest.raises(TypeError, match='cancel_recorded'):
        recover_order(facts, evidence(**COMPLETE))


def recorded_quantities(current: OrderState) -> list[int]:
    """Return fill quantities the ledger can hold for an order in `current`.

    A planned or submitted order has none. A partially filled order has some,
    up to its full quantity while IB still lists it. A `submit_unknown` order
    keeps whatever was seen before its record became incomplete.
    """
    if current == OrderState.PARTIALLY_FILLED:
        return [1, QUANTITY - 1, QUANTITY]
    if current == OrderState.SUBMIT_UNKNOWN:
        return [0, 1, QUANTITY - 1, QUANTITY]
    return [0]


@pytest.mark.parametrize('current', sorted(UNFINISHED_ORDER_STATES))
def test_every_recovery_result_can_be_recorded(current: OrderState):
    """Recovery and the transition rules agree for every evidence combination."""
    flags = list(itertools.product([False, True], repeat=4))
    fills = [0, 1, QUANTITY - 1, QUANTITY, QUANTITY + 1]

    for recorded, cancel_recorded, filled, flag in itertools.product(
        recorded_quantities(current), [False, True], fills, flags
    ):
        listed_open, cancelled_early, ended, covered = flag
        result = recover_order(
            order(recorded=recorded, cancel_recorded=cancel_recorded),
            evidence(
                listed_open=listed_open,
                cancelled_before_fill_session=cancelled_early,
                time_in_force_ended=ended,
                fill_session_covered=covered,
                filled=filled,
            ),
        )
        contradictory = (
            filled > QUANTITY or filled < recorded or (cancelled_early and filled > 0)
        )
        assert isinstance(result, OwnerResolutionNeeded) == contradictory
        if isinstance(result, OwnerResolutionNeeded):
            continue

        check_order_transition(current, result.state, Source.IB_RECORD)
        assert result.state not in {OrderState.PLANNED, OrderState.DENIED}
        assert recorded <= result.filled_quantity <= QUANTITY
        if result.state == OrderState.FILLED:
            assert result.filled_quantity == QUANTITY
        if listed_open:
            assert result.state not in FINAL_ORDER_STATES
