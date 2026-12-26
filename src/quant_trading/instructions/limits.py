"""The limits on opening orders (design section 4.11). No closing order is held to them."""

from dataclasses import dataclass
lazy from collections.abc import Sequence
lazy from decimal import Decimal

from quant_trading.common.checks import EXACT
lazy from quant_trading.instructions.files import Instruction


@dataclass(frozen=True, slots=True)
class Limits:
    """From the configuration, in US dollars at reference prices. A value equal to one passes."""

    per_order: Decimal
    total: Decimal
    """All unfinished instructions together, whichever side they open on."""
    positions: int
    """The number of unfinished instructions."""


def opening_refusal(
    instruction: Instruction, limits: Limits, unfinished: Sequence[Instruction]
) -> str:
    """Say why the opening order must not be sent, or return an empty string.

    `unfinished` are the instructions whose opening order was sent, or may have
    been, and whose position is not known to be closed.
    """
    if instruction.value > limits.per_order:
        return 'the order is worth more than limits.per_order'
    for other in unfinished:
        if other.symbol == instruction.symbol:
            return f'{other.instruction_id} in the same stock is not finished'
    if len(unfinished) >= limits.positions:
        return 'limits.positions is reached'
    total = instruction.value
    for other in unfinished:
        total = EXACT.add(total, other.value)
    if total > limits.total:
        return 'with this order the total would be more than limits.total'
    return ''
