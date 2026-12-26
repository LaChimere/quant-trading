"""The limits on opening orders (design section 4.11)."""

from decimal import Decimal

import pytest

from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits, opening_refusal
from tests.simulation.instructions import raw

LIMITS = Limits(per_order=Decimal(1000), total=Decimal(2500), positions=3)


def instruction(name: str, value: str) -> Instruction:
    """Return an instruction for one share of its own stock at a price."""
    content = raw(
        name,
        symbol=name.upper(),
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
        ('1000', [('aa', '1000'), ('bb', '500')], ''),
        ('1000', [('aa', '1000'), ('bb', '500.01')], 'limits.total'),
        ('1', [('aa', '1'), ('bb', '1')], ''),
        ('1', [('aa', '1'), ('bb', '1'), ('cc', '1')], 'limits.positions'),
        ('1', [('new', '1')], 'new in the same stock is not finished'),
    ],
)
def test_a_limit_may_be_reached_and_not_exceeded(
    value: str, unfinished: list[tuple[str, str]], says: str
):
    """The new order counts towards the total and the number of positions."""
    reason = opening_refusal(
        instruction('new', value),
        LIMITS,
        [instruction(name, worth) for name, worth in unfinished],
    )

    assert says in reason
    assert bool(says) == bool(reason)
