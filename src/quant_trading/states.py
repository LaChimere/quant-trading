"""Order and batch states and the transitions the design allows (section 4.1)."""

from enum import StrEnum
lazy from collections.abc import Iterable


class OrderState(StrEnum):
    """State of one order in the ledger."""

    PLANNED = 'planned'
    DENIED = 'denied'
    SUBMITTED = 'submitted'
    PARTIALLY_FILLED = 'partially_filled'
    FILLED = 'filled'
    CANCELLED = 'cancelled'
    EXPIRED = 'expired'
    SUBMIT_UNKNOWN = 'submit_unknown'


class BatchState(StrEnum):
    """State of one batch of orders in the ledger."""

    PREPARED = 'prepared'
    APPROVED = 'approved'
    REJECTED = 'rejected'
    SENT = 'sent'
    CLOSED = 'closed'
    SKIPPED = 'skipped'
    STOPPED = 'stopped'
    NO_ORDERS = 'no_orders'
    """The evaluation needed no order: the batch ended when it was prepared."""


class Source(StrEnum):
    """Who asks for an order state change."""

    SUBMITTING_RUN = 'submitting_run'
    """The run that submits the order, from the events it sees."""
    IB_RECORD = 'ib_record'
    """IB's order record, read by recovery or by a run that is still connected."""
    OWNER = 'owner'
    """An order-resolution event recorded by the owner."""


class InvalidTransitionError(ValueError):
    """A state change that the design does not allow."""


FINAL_ORDER_STATES = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.EXPIRED,
        OrderState.DENIED,
    }
)
UNFINISHED_ORDER_STATES = frozenset(OrderState) - FINAL_ORDER_STATES

_SETTLED_BY_IB = frozenset(
    {OrderState.FILLED, OrderState.CANCELLED, OrderState.EXPIRED}
)
_WORKING = frozenset({OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED})

_RUN_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.PLANNED: frozenset(
        {OrderState.SUBMITTED, OrderState.DENIED, OrderState.SUBMIT_UNKNOWN}
    ),
    OrderState.SUBMITTED: frozenset(
        {OrderState.PARTIALLY_FILLED, OrderState.SUBMIT_UNKNOWN}
    ),
    OrderState.PARTIALLY_FILLED: frozenset({OrderState.SUBMIT_UNKNOWN}),
}
_IB_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.PLANNED: _WORKING | _SETTLED_BY_IB | {OrderState.SUBMIT_UNKNOWN},
    OrderState.SUBMITTED: _SETTLED_BY_IB
    | {OrderState.PARTIALLY_FILLED, OrderState.SUBMIT_UNKNOWN},
    OrderState.PARTIALLY_FILLED: _SETTLED_BY_IB | {OrderState.SUBMIT_UNKNOWN},
    OrderState.SUBMIT_UNKNOWN: _WORKING | _SETTLED_BY_IB,
}
_BATCH_TRANSITIONS: dict[BatchState, frozenset[BatchState]] = {
    BatchState.PREPARED: frozenset(
        {
            BatchState.APPROVED,
            BatchState.REJECTED,
            BatchState.SKIPPED,
            BatchState.STOPPED,
            BatchState.NO_ORDERS,
        }
    ),
    BatchState.APPROVED: frozenset(
        {BatchState.SENT, BatchState.SKIPPED, BatchState.STOPPED}
    ),
    BatchState.SENT: frozenset({BatchState.CLOSED}),
}


def allowed_order_states(current: OrderState, source: Source) -> frozenset[OrderState]:
    """Return the other states an order may move to from `current`.

    A value that is not a state or a source raises `ValueError`; it never
    passes as one.

    Only IB's order record makes a state final. The exception is `denied`,
    which the submitting run sets before the order leaves the process. A final
    state never changes.

    The owner may end any unfinished order as filled, cancelled or expired.
    The design allows that only when IB's record cannot settle the order; the
    command that records the resolution checks this, because it needs IB's
    current evidence.
    """
    current, source = OrderState(current), Source(source)
    if current in FINAL_ORDER_STATES:
        return frozenset()
    match source:
        case Source.SUBMITTING_RUN:
            return _RUN_TRANSITIONS.get(current, frozenset())
        case Source.IB_RECORD:
            return _IB_TRANSITIONS[current]
        case Source.OWNER:
            return _SETTLED_BY_IB


def check_order_transition(
    current: OrderState, new: OrderState, source: Source
) -> None:
    """Raise `InvalidTransitionError` unless the order may be recorded as `new`.

    Recording the state an unfinished order already has is not a transition
    and is accepted. Recovery finds most orders unchanged: still resting at IB
    before the fill session, or still `submit_unknown` until a source covers
    it. A final order is never recorded again, not even in the same state.
    """
    current, new, source = OrderState(current), OrderState(new), Source(source)
    if new == current and current not in FINAL_ORDER_STATES:
        return
    if new not in allowed_order_states(current, source):
        message = f'order may not go from {current} to {new} on {source}'
        raise InvalidTransitionError(message)


def allowed_batch_states(current: BatchState) -> frozenset[BatchState]:
    """Return the states a batch may move to from `current`."""
    return _BATCH_TRANSITIONS.get(BatchState(current), frozenset())


def check_batch_transition(current: BatchState, new: BatchState) -> None:
    """Raise `InvalidTransitionError` unless the batch may move to `new`.

    Unlike an order, a batch is never recorded again in the state it has.
    """
    current, new = BatchState(current), BatchState(new)
    if new not in allowed_batch_states(current):
        message = f'batch may not go from {current} to {new}'
        raise InvalidTransitionError(message)


def _require_bool(name: str, value: object) -> None:
    """Reject a value that is not `True` or `False`, whatever its declared type."""
    if type(value) is not bool:
        message = f'{name} must be True or False, got {value!r}'
        raise TypeError(message)


def batch_can_close(
    order_states: Iterable[OrderState], *, open_difference: bool
) -> bool:
    """Tell whether a sent batch is finished.

    A batch closes when every order is final and no reconciliation difference
    is open on its account. A sent batch always has orders, so no orders at
    all is an error and not a finished batch. A value that is not an order
    state raises `ValueError`, and `open_difference` must be `True` or
    `False`: a failed reconciliation read is not "no difference".
    """
    _require_bool('open_difference', open_difference)
    states = tuple(OrderState(state) for state in order_states)
    if not states:
        message = 'a sent batch has at least one order'
        raise ValueError(message)
    return not open_difference and FINAL_ORDER_STATES.issuperset(states)
