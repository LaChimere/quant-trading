"""What is not in order with an instruction's orders at a moment (design section 4.11).

These functions look at the ledger's records and the clock alone, so they hold
whether or not IB could be asked.
"""

from datetime import timedelta
lazy from datetime import datetime

from quant_trading.instructions.alarms import Alarm
from quant_trading.instructions.files import auction_time
from quant_trading.instructions.records import OrderRecord, Step, Why
from quant_trading.instructions.timing import closing_cutoff, closing_start
lazy from quant_trading.instructions.config import ClosingTimes
lazy from quant_trading.instructions.files import Instruction
lazy from quant_trading.instructions.look import Orders

LINGER = timedelta(minutes=5)
"""An opening order still working this long after its auction is cancelled."""
SETTLED = timedelta(minutes=10)
"""This long after its auction a closing order has to be proven filled."""


def is_overdue(instruction: Instruction, order: OrderRecord, now: datetime) -> bool:
    """Tell whether an opening order without a proven end must not fill any more."""
    held = order.is_held and now >= instruction.opening.send_by
    return held or now >= auction_time(instruction.opening) + LINGER


def opening_doubt(
    instruction: Instruction, order: OrderRecord, now: datetime, *, stopped: bool
) -> Alarm | None:
    """Say what is not verified of an opening order whose end is not proven."""
    if stopped or order.first(Step.CANCEL) is not None:
        return Alarm.CANCEL_UNCONFIRMED
    if order.state in {Step.LISTED, Step.HELD} and not is_overdue(
        instruction, order, now
    ):
        return None
    return Alarm.OPENING_UNCLEAR


def closing_doubt(
    instruction: Instruction, orders: Orders, now: datetime, times: ClosingTimes
) -> Alarm | None:
    """Say what is not verified of the closing, once it is time for it."""
    leg = instruction.closing
    if orders.closing is None:
        in_window = closing_start(leg, times) <= now < closing_cutoff(leg)
        return Alarm.CLOSE_WAITS if in_window and orders.opening.proven else None
    if orders.closing.proven is None and orders.closing.state is not Step.LISTED:
        return Alarm.CLOSE_UNVERIFIED
    return None


def is_for_person(
    instruction: Instruction, orders: Orders, now: datetime
) -> Why | None:
    """Say why nothing more can come of it without a person, or None."""
    opened, closing = orders.opening.proven, orders.closing
    is_past = now >= closing_cutoff(instruction.closing)
    if closing is None:
        return Why.NOT_SENT if is_past and opened != 0 else None
    if closing.proven is not None:
        return Why.NOT_FILLED if closing.proven != opened else None
    if is_past and closing.state is not Step.LISTED:
        return Why.NOT_VERIFIED
    is_over = now >= auction_time(instruction.closing) + SETTLED
    return Why.NOT_FILLED if is_over else None
