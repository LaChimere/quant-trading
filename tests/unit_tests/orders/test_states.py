"""Order and batch transitions, checked against design section 4.1."""

from typing import Any

import pytest

from quant_trading.orders.states import (
    FINAL_ORDER_STATES,
    UNFINISHED_ORDER_STATES,
    BatchState,
    InvalidTransitionError,
    OrderState,
    Source,
    allowed_batch_states,
    allowed_order_states,
    batch_can_close,
    check_batch_transition,
    check_order_transition,
)

PLANNED = OrderState.PLANNED
DENIED = OrderState.DENIED
SUBMITTED = OrderState.SUBMITTED
PARTIALLY_FILLED = OrderState.PARTIALLY_FILLED
FILLED = OrderState.FILLED
CANCELLED = OrderState.CANCELLED
EXPIRED = OrderState.EXPIRED
SUBMIT_UNKNOWN = OrderState.SUBMIT_UNKNOWN

SETTLED_BY_IB = {FILLED, CANCELLED, EXPIRED}

# The solid arrows of the order-state diagram: events the submitting run sees.
RUN_TABLE: dict[OrderState, set[OrderState]] = {
    PLANNED: {SUBMITTED, DENIED, SUBMIT_UNKNOWN},
    SUBMITTED: {PARTIALLY_FILLED, SUBMIT_UNKNOWN},
    PARTIALLY_FILLED: {SUBMIT_UNKNOWN},
    SUBMIT_UNKNOWN: set(),
}
# The dashed arrows: states recovery sets from IB's record.
IB_TABLE: dict[OrderState, set[OrderState]] = {
    PLANNED: {SUBMITTED, PARTIALLY_FILLED, SUBMIT_UNKNOWN} | SETTLED_BY_IB,
    SUBMITTED: {PARTIALLY_FILLED, SUBMIT_UNKNOWN} | SETTLED_BY_IB,
    PARTIALLY_FILLED: {SUBMIT_UNKNOWN} | SETTLED_BY_IB,
    SUBMIT_UNKNOWN: {SUBMITTED, PARTIALLY_FILLED} | SETTLED_BY_IB,
}


def reachable(start: OrderState, source: Source) -> set[OrderState]:
    """Return every state an order can reach from `start` on one source's word."""
    seen = {start}
    frontier = [start]
    while frontier:
        for state in allowed_order_states(frontier.pop(), source) - seen:
            seen.add(state)
            frontier.append(state)
    return seen


def test_final_and_unfinished_order_states_match_the_design():
    """Final states are filled, cancelled, expired and denied; the rest block."""
    assert {FILLED, CANCELLED, EXPIRED, DENIED} == FINAL_ORDER_STATES
    assert {
        PLANNED,
        SUBMITTED,
        PARTIALLY_FILLED,
        SUBMIT_UNKNOWN,
    } == UNFINISHED_ORDER_STATES


@pytest.mark.parametrize('state', sorted(UNFINISHED_ORDER_STATES))
def test_the_submitting_run_may_make_exactly_these_changes(state: OrderState):
    """Acknowledgment, denial, fills, and a missing or unexplained outcome."""
    assert allowed_order_states(state, Source.SUBMITTING_RUN) == RUN_TABLE[state]


@pytest.mark.parametrize('state', sorted(UNFINISHED_ORDER_STATES))
def test_ib_record_may_make_exactly_these_changes(state: OrderState):
    """Recovery settles an order or moves it between unfinished states."""
    assert allowed_order_states(state, Source.IB_RECORD) == IB_TABLE[state]


@pytest.mark.parametrize('state', sorted(UNFINISHED_ORDER_STATES))
def test_the_owner_only_settles(state: OrderState):
    """An order-resolution event ends an order as filled, cancelled or expired."""
    assert allowed_order_states(state, Source.OWNER) == SETTLED_BY_IB


@pytest.mark.parametrize('state', sorted(FINAL_ORDER_STATES))
@pytest.mark.parametrize('source', list(Source))
def test_a_final_order_never_changes(state: OrderState, source: Source):
    """No source may move an order out of a final state."""
    assert allowed_order_states(state, source) == frozenset()
    for other in set(OrderState) - {state}:
        with pytest.raises(InvalidTransitionError):
            check_order_transition(state, other, source)


@pytest.mark.parametrize('state', list(OrderState))
def test_the_submitting_run_never_settles_an_order(state: OrderState):
    """Only IB's order record makes a state final, except `denied`."""
    assert reachable(state, Source.SUBMITTING_RUN).isdisjoint(SETTLED_BY_IB - {state})


def test_only_the_submitting_run_denies_and_only_before_sending():
    """Nautilus refuses an order before it leaves the process."""
    for state in OrderState:
        for source in Source:
            may_deny = DENIED in allowed_order_states(state, source)

            assert may_deny == (state == PLANNED and source == Source.SUBMITTING_RUN)


@pytest.mark.parametrize('state', list(OrderState))
@pytest.mark.parametrize('source', list(Source))
def test_no_order_is_planned_again(state: OrderState, source: Source):
    """An order is never resent."""
    assert PLANNED not in allowed_order_states(state, source)


@pytest.mark.parametrize('start', sorted(UNFINISHED_ORDER_STATES))
@pytest.mark.parametrize('source', [Source.IB_RECORD, Source.OWNER])
def test_every_unfinished_order_can_be_settled(start: OrderState, source: Source):
    """No order is left unable to end, by IB's record or by the owner."""
    assert reachable(start, source) >= SETTLED_BY_IB


@pytest.mark.parametrize('state', sorted(UNFINISHED_ORDER_STATES))
@pytest.mark.parametrize('source', list(Source))
def test_recording_an_unfinished_order_in_its_own_state_is_not_a_transition(
    state: OrderState, source: Source
):
    """Recovery finds most orders unchanged; that must not stop the run."""
    check_order_transition(state, state, source)


@pytest.mark.parametrize('state', sorted(FINAL_ORDER_STATES))
@pytest.mark.parametrize('source', list(Source))
def test_a_final_order_is_never_recorded_again(state: OrderState, source: Source):
    """Not even in the same state: its quantity could differ unseen."""
    with pytest.raises(InvalidTransitionError):
        check_order_transition(state, state, source)


@pytest.mark.parametrize(
    ('current', 'new', 'source'),
    [
        ('garbage', 'filled', 'owner'),
        ('garbage', 'garbage', 'owner'),
        ('sent', 'filled', 'owner'),
        ('planned', 'FILLED', 'ib_record'),
        ('planned', 'submitted', 'nobody'),
        ('planned', 'planned', 'nobody'),
        (None, None, None),
    ],
)
def test_an_unknown_state_or_source_is_refused(current: Any, new: Any, source: Any):
    """A value that is not a state must not pass as one, on any path."""
    with pytest.raises(ValueError, match='is not a valid'):
        check_order_transition(current, new, source)


@pytest.mark.parametrize(
    ('current', 'source'),
    [
        ('garbage', Source.OWNER),
        ('garbage', Source.IB_RECORD),
        (BatchState.SENT, Source.OWNER),
        (None, Source.SUBMITTING_RUN),
        (PLANNED, 'nobody'),
        (PLANNED, None),
        (FILLED, 'nobody'),
        (DENIED, None),
    ],
)
def test_no_allowed_states_are_given_for_an_unknown_state_or_source(
    current: Any, source: Any
):
    """Also for a final order, whose answer would otherwise be the empty set."""
    with pytest.raises(ValueError, match='is not a valid'):
        allowed_order_states(current, source)


@pytest.mark.parametrize('bad', ['garbage', 'SENT', PLANNED, None, 1])
def test_an_unknown_batch_state_is_refused(bad: Any):
    """A batch state that is not one must not read as a finished batch."""
    with pytest.raises(ValueError, match='is not a valid'):
        allowed_batch_states(bad)
    with pytest.raises(ValueError, match='is not a valid'):
        check_batch_transition(bad, BatchState.CLOSED)
    with pytest.raises(ValueError, match='is not a valid'):
        check_batch_transition(BatchState.SENT, bad)


@pytest.mark.parametrize(
    ('current', 'new'),
    [
        (SUBMITTED, DENIED),
        (SUBMIT_UNKNOWN, DENIED),
        (SUBMIT_UNKNOWN, SUBMITTED),
        (SUBMITTED, PLANNED),
        (PARTIALLY_FILLED, SUBMITTED),
        (PLANNED, PARTIALLY_FILLED),
        (PLANNED, FILLED),
    ],
)
def test_changes_the_submitting_run_may_not_make(current: OrderState, new: OrderState):
    """Denial happens only before sending; submit_unknown is left to recovery."""
    with pytest.raises(InvalidTransitionError):
        check_order_transition(current, new, Source.SUBMITTING_RUN)


def test_recovery_does_not_undo_a_partial_fill():
    """A partly filled order does not go back to submitted."""
    with pytest.raises(InvalidTransitionError):
        check_order_transition(PARTIALLY_FILLED, SUBMITTED, Source.IB_RECORD)


def test_batch_life_cycle():
    """Prepared, approved, sent, closed; with the four ways to end early."""
    assert allowed_batch_states(BatchState.PREPARED) == {
        BatchState.APPROVED,
        BatchState.REJECTED,
        BatchState.SKIPPED,
        BatchState.STOPPED,
        BatchState.NO_ORDERS,
    }
    assert allowed_batch_states(BatchState.APPROVED) == {
        BatchState.SENT,
        BatchState.SKIPPED,
        BatchState.STOPPED,
    }
    assert allowed_batch_states(BatchState.SENT) == {BatchState.CLOSED}


@pytest.mark.parametrize(
    'state',
    [
        BatchState.REJECTED,
        BatchState.CLOSED,
        BatchState.SKIPPED,
        BatchState.STOPPED,
        BatchState.NO_ORDERS,
    ],
)
def test_a_finished_batch_never_changes(state: BatchState):
    """A rejected, closed, skipped, stopped or order-less batch stays as it is."""
    assert allowed_batch_states(state) == frozenset()


@pytest.mark.parametrize(
    ('current', 'new'),
    [
        (BatchState.PREPARED, BatchState.SENT),
        (BatchState.SENT, BatchState.STOPPED),
        (BatchState.SENT, BatchState.SKIPPED),
        (BatchState.APPROVED, BatchState.REJECTED),
        (BatchState.CLOSED, BatchState.SENT),
        (BatchState.APPROVED, BatchState.NO_ORDERS),
        (BatchState.SENT, BatchState.NO_ORDERS),
        (BatchState.SENT, BatchState.SENT),
        (BatchState.PREPARED, BatchState.PREPARED),
    ],
)
def test_batch_changes_the_design_rules_out(current: BatchState, new: BatchState):
    """A batch is sent only after approval, and a sent batch can only close."""
    with pytest.raises(InvalidTransitionError):
        check_batch_transition(current, new)


def test_a_batch_closes_when_every_order_is_final_and_nothing_is_open():
    """Filled, cancelled, expired and denied orders let the batch close."""
    final = [FILLED, CANCELLED, EXPIRED, DENIED]

    assert batch_can_close(final, open_difference=False)
    assert not batch_can_close(final, open_difference=True)


@pytest.mark.parametrize('unfinished', sorted(UNFINISHED_ORDER_STATES))
def test_one_unfinished_order_keeps_the_batch_open(unfinished: OrderState):
    """The batch waits for its last order."""
    assert not batch_can_close([FILLED, unfinished], open_difference=False)


@pytest.mark.parametrize(
    'no_orders',
    [[], (), iter([]), (state for state in ()), map(OrderState, [])],
    ids=['list', 'tuple', 'iterator', 'generator', 'map'],
)
def test_a_batch_without_orders_is_an_error_not_a_finished_batch(no_orders: Any):
    """A sent batch always has orders; nothing at all must not close it."""
    with pytest.raises(ValueError, match='at least one order'):
        batch_can_close(no_orders, open_difference=False)


@pytest.mark.parametrize('bad', [None, 0, 1, [], 'no'])
def test_the_open_difference_must_be_true_or_false(bad: Any):
    """A failed reconciliation read must not pass as "no difference"."""
    with pytest.raises(TypeError, match='open_difference'):
        batch_can_close([FILLED], open_difference=bad)


@pytest.mark.parametrize('bad', ['garbage', 'FILLED', BatchState.CLOSED, None])
def test_a_batch_with_a_value_that_is_not_an_order_state_is_an_error(bad: Any):
    """An unknown value is neither finished nor unfinished."""
    with pytest.raises(ValueError, match='is not a valid'):
        batch_can_close([FILLED, bad], open_difference=False)


def test_a_batch_is_judged_from_a_one_shot_iterator():
    """Order states may arrive as a generator over ledger rows."""
    assert batch_can_close(iter([FILLED, DENIED]), open_difference=False)
    assert not batch_can_close(iter([FILLED, PLANNED]), open_difference=False)
