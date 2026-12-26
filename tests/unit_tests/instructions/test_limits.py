"""The limits on opening orders (design section 4.11)."""

from decimal import Decimal

import pytest

from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal
from tests.simulation.instructions import raw, symbol

LIMITS = Limits(per_order=Decimal(1000), total=Decimal(2500), positions=3)


def instruction(number: int, value: str) -> Instruction:
    """Return an instruction for one share at a price; each number is its own stock."""
    content = raw(
        f'n{number}',
        symbol=symbol(number),
        shares=1,
        reference_price=value,
        max_notional='900000',
    )
    return read_instruction(content)


@pytest.mark.parametrize(
    ('value', 'unfinished', 'says'),
    [
        ('1000', [], ''),
        ('1000.01', [], 'limits.per_order'),
        ('1000', [(1, '1000'), (2, '500')], ''),
        ('1000', [(1, '1000'), (2, '500.01')], 'limits.total'),
        ('1', [(1, '1'), (2, '1')], ''),
        ('1', [(1, '1'), (2, '1'), (3, '1')], 'limits.positions'),
        ('1', [(0, '1')], 'n0 in the same stock is not finished'),
    ],
)
def test_a_limit_may_be_reached_and_not_exceeded(
    value: str, unfinished: list[tuple[int, str]], says: str
):
    """The new order counts towards the total and the number of positions."""
    reason = opening_refusal(
        instruction(0, value),
        LIMITS,
        [instruction(number, worth) for number, worth in unfinished],
    )

    assert says in reason
    assert bool(says) == bool(reason)
