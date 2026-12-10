"""Checks on values that arrive from outside: share counts, contract ids, amounts and flags.

Each check refuses what is not exactly the expected type, because a float, a
bool or a NaN would pass a comparison it should fail. They use only operations
that ignore the decimal context.
"""

import decimal
from decimal import Decimal

MAX_SHARES = 10**12
"""Largest share count accepted; anything beyond it is an error upstream."""
MAX_CONTRACT_ID = 10**12
"""IB contract ids are far below this."""
MAX_AMOUNT = Decimal('1E+18')
"""Amounts and prices must be below this."""
MAX_DECIMAL_PLACES = 12
"""Amounts, prices and rates may have at most this many decimal places."""

EXACT = decimal.Context(prec=120, traps=[decimal.Inexact, decimal.InvalidOperation])
"""A context in which sums and products of values within the bounds are exact.

`Inexact` is trapped, so a result is never rounded without notice.
"""


_PRINTABLE_BITS = 128
_PRINTABLE_LENGTH = 80


def show(value: object) -> str:
    """Describe a refused value without printing an enormous one."""
    if isinstance(value, int) and value.bit_length() > _PRINTABLE_BITS:
        return f'a whole number of {value.bit_length()} bits'
    try:
        text = repr(value)
    except ValueError:
        # Python refuses to write out a number of several thousand digits.
        return f'a {type(value).__name__} too large to print'
    if len(text) <= _PRINTABLE_LENGTH:
        return text
    return f'{text[: _PRINTABLE_LENGTH - 3]}...'


def require_contract_id(name: str, value: object) -> int:
    """Return `value` if it is an IB contract id, and refuse anything else."""
    # A bool is an int in Python, and True would pass as contract id 1.
    if type(value) is not int:
        message = (
            f'{name} must hold IB contract ids as whole numbers, got {show(value)}'
        )
        raise TypeError(message)
    if not 1 <= value < MAX_CONTRACT_ID:
        message = f'{name} must hold IB contract ids from 1 up, got {show(value)}'
        raise ValueError(message)
    return value


def require_shares(name: str, value: object, *, minimum: int) -> int:
    """Return `value` if it is a whole number from `minimum` up to the bound."""
    # A bool is an int in Python, and IB reports share counts as floats.
    if type(value) is not int:
        message = f'{name} must be a whole number, got {show(value)}'
        raise TypeError(message)
    if not minimum <= value <= MAX_SHARES:
        message = (
            f'{name} must be between {minimum} and {MAX_SHARES}, got {show(value)}'
        )
        raise ValueError(message)
    return value


def require_amount(
    name: str,
    value: object,
    *,
    above_zero: bool = False,
    below: Decimal = MAX_AMOUNT,
    negative: bool = False,
) -> Decimal:
    """Return `value` if it is a finite `Decimal` within the bounds.

    Only operations that ignore the decimal context are used, so the caller's
    precision and traps cannot change the answer.
    """
    # A float would make a comparison with a cap inexact, and NaN passes them all.
    if type(value) is not Decimal:
        message = f'{name} must be a Decimal, got {show(value)}'
        raise TypeError(message)
    exponent = value.as_tuple().exponent
    if not value.is_finite() or not isinstance(exponent, int):
        message = f'{name} must be finite, got {show(value)}'
        raise ValueError(message)
    if exponent < -MAX_DECIMAL_PLACES or value.adjusted() >= MAX_AMOUNT.adjusted():
        message = (
            f'{name} must be below {MAX_AMOUNT:f} with at most '
            f'{MAX_DECIMAL_PLACES} decimal places, got {show(value)}'
        )
        raise ValueError(message)
    is_negative = value.is_signed() and not value.is_zero()
    if (is_negative and not negative) or (above_zero and value.is_zero()):
        bound = 'more than zero' if above_zero else 'zero or more'
        message = f'{name} must be {bound}, got {value:f}'
        raise ValueError(message)
    if value.copy_abs() >= below:
        message = f'{name} must be below {below:f}, got {value:f}'
        raise ValueError(message)
    return value


def require_flag(name: str, value: object) -> None:
    """Reject a value that is not `True` or `False`, whatever its declared type."""
    if type(value) is not bool:
        message = f'{name} must be True or False, got {show(value)}'
        raise TypeError(message)
