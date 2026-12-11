"""Settle an order from IB's record: the recovery table of design section 4.1."""

from dataclasses import dataclass

from quant_trading.orders.states import OrderState


@dataclass(frozen=True, slots=True)
class OrderFacts:
    """What the ledger holds about an order before recovery looks at IB."""

    quantity: int
    """Shares ordered; more than zero."""
    recorded_fill_quantity: int
    """Shares the ledger already holds as filled for this order; zero if none.

    These fills are part of `IbEvidence.merged_fill_quantity`, so the merged
    quantity is normally never smaller. If it is, the merge left the ledger
    out or IB revised a fill downward, and the order goes to the owner. A
    trade that IB removes altogether is not seen here, because the ledger's
    copy stays in the merge; reconciliation of positions finds it.
    """
    cancel_recorded: bool
    """The ledger holds a cancel request for this order."""


@dataclass(frozen=True, slots=True)
class IbEvidence:
    """What IB's records show about one order.

    The caller builds this from the raw open-order list, IB's completed
    orders, the API executions and the Flex query, for one account.
    """

    listed_open: bool
    """The raw open-order list holds the order, in any status including Inactive.

    False only after a successful read of that list for the order's account.
    """
    cancelled_before_fill_session: bool
    """IB's completed orders show it cancelled before its fill session."""
    time_in_force_ended: bool
    """The order can no longer fill; a MOO order's ends with its opening auction."""
    fill_session_covered: bool
    """A source holds all of the fill session's fills and they can be matched.

    The API covers the session while IB still lists the completed order and
    its executions add up to IB's filled quantity. The Flex query covers it
    when the session date lies inside the report's period and the report was
    generated on a later day. Fills that cannot be matched to the order, such
    as Flex trades without an Order Reference, are not coverage.
    """
    merged_fill_quantity: int
    """Shares filled, merged by execution id across the ledger and IB's sources.

    The API shows executions for the current day only, so a fill the ledger
    recorded earlier may be in no IB source today. It still counts.
    """


@dataclass(frozen=True, slots=True)
class Recovered:
    """The state IB's record gives an order, with the merged fill quantity."""

    state: OrderState
    filled_quantity: int


@dataclass(frozen=True, slots=True)
class OwnerResolutionNeeded:
    """IB's record cannot settle the order; the owner records the outcome."""

    reason: str


def _require_share_count(name: str, value: int, *, minimum: int) -> None:
    """Reject anything that is not a whole number of shares of at least `minimum`."""
    # A bool is an int in Python, and IB reports share counts as floats.
    if type(value) is not int:
        message = f'{name} must be a whole number of shares, got {value!r}'
        raise TypeError(message)
    if value < minimum:
        message = f'{name} must be at least {minimum}, got {value}'
        raise ValueError(message)


def _require_flags(**flags: bool) -> None:
    """Reject a flag that is not `True` or `False`.

    A failed read must not pass as "not listed": `None` is not `False`.
    """
    for name, value in flags.items():
        if type(value) is not bool:
            message = f'{name} must be True or False, got {value!r}'
            raise TypeError(message)


def recover_order(
    order: OrderFacts, evidence: IbEvidence
) -> Recovered | OwnerResolutionNeeded:
    """Apply the recovery table to one unfinished order.

    Evidence that contradicts itself or the ledger goes to the owner. After
    that the first matching row decides. An order still listed at IB is
    working, and is `partially_filled` even when its fills equal its quantity;
    a later run settles it once IB no longer lists it. An order that is not
    listed is settled only once IB's record is complete for it; until then it
    is `submit_unknown`.

    The caller sends three more cases to the owner before calling, because
    they show in how the evidence is gathered and not in the evidence: an
    unresolved order older than the Flex period, Flex data without an Order
    Reference, and more than one `permId` under one `orderRef`.
    """
    _require_share_count('order quantity', order.quantity, minimum=1)
    _require_share_count(
        'recorded fill quantity', order.recorded_fill_quantity, minimum=0
    )
    filled = evidence.merged_fill_quantity
    _require_share_count('merged fill quantity', filled, minimum=0)
    _require_flags(
        cancel_recorded=order.cancel_recorded,
        listed_open=evidence.listed_open,
        cancelled_before_fill_session=evidence.cancelled_before_fill_session,
        time_in_force_ended=evidence.time_in_force_ended,
        fill_session_covered=evidence.fill_session_covered,
    )

    if filled > order.quantity:
        return OwnerResolutionNeeded(
            f'merged fills of {filled} exceed the order quantity of {order.quantity}'
        )
    if filled < order.recorded_fill_quantity:
        return OwnerResolutionNeeded(
            f'merged fills of {filled} are fewer than the '
            f'{order.recorded_fill_quantity} the ledger already holds'
        )
    if evidence.cancelled_before_fill_session and filled:
        return OwnerResolutionNeeded(
            f'IB shows the order cancelled before its fill session, with {filled} filled'
        )

    if evidence.listed_open:
        state = OrderState.PARTIALLY_FILLED if filled else OrderState.SUBMITTED
        return Recovered(state, filled)

    record_complete = evidence.cancelled_before_fill_session or (
        evidence.time_in_force_ended and evidence.fill_session_covered
    )
    if not record_complete:
        return Recovered(OrderState.SUBMIT_UNKNOWN, filled)
    if filled == order.quantity:
        return Recovered(OrderState.FILLED, filled)
    if order.cancel_recorded:
        return Recovered(OrderState.CANCELLED, filled)
    return Recovered(OrderState.EXPIRED, filled)
