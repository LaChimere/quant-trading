"""Trace Activity credits and fees to their earlier paper records (design 7.1)."""

from dataclasses import dataclass
from decimal import localcontext
lazy from datetime import date

from quant_trading.common.checks import EXACT
lazy from quant_trading.common.records import DailyValue, Distribution
lazy from quant_trading.ledger.performance import Execution


@dataclass(frozen=True, slots=True)
class Refund:
    """One tax credit and its unique original debit, if the evidence identifies it."""

    day: date
    credit: Distribution
    original: tuple[date, Distribution] | None


def _source(credit: Distribution, debit: Distribution) -> bool:
    if credit.contract != debit.contract:
        return False
    if credit.original:
        return credit.original == debit.transaction
    if credit.action and debit.action:
        return credit.action == debit.action
    return credit.value_date == debit.value_date


def refunds(values: list[DailyValue]) -> list[Refund]:
    """Resolve references over the whole history, even after out-of-order imports."""
    debits: list[tuple[date, Distribution]] = []
    result: list[Refund] = []
    for value in values:
        for item in value.distributions:
            if item.kind != 'cash' or not item.withholding:
                continue
            if item.withholding < 0:
                debits.append((value.day, item))
                continue
            matches = [pair for pair in debits if _source(item, pair[1])]
            result.append(
                Refund(value.day, item, matches[0] if len(matches) == 1 else None)
            )
    return result


def detail_problem(row: DailyValue) -> str:
    """Use exact signed totals for both automatic refill and readiness."""
    with localcontext(EXACT):
        return _check_totals(row)


def _check_totals(row: DailyValue) -> str:
    if (
        row.capital is None
        or row.generated is None
        or row.interest_balance is None
        or row.dividend_balance is None
    ):
        return 'backfill the final statement with both accrual balances'
    if row.ex_contracts is None:
        return 'missing Change in Dividend Accruals section'
    if not row.cash_section:
        return 'missing Cash Transactions section'
    if not row.trades_section:
        return 'missing Trades section'
    cash = [item for item in row.distributions if item.kind == 'cash']
    if sum(item.dividend for item in cash) != row.dividends:
        return 'dividend detail differs from Change in NAV (check payment in lieu)'
    if sum(item.withholding for item in cash) != row.withholding:
        return 'withholding detail differs from Change in NAV (debit negative, refund positive)'
    accruals = [item for item in row.distributions if item.kind == 'accrual']
    if row.ex_contracts and not accruals:
        return 'missing dividend accrual detail'
    if (
        sum(item.dividend - item.withholding for item in accruals)
        != row.dividend_change
    ):
        return 'net dividend accrual detail differs from Change in NAV'
    if sum(fee.amount for fee in row.fees) != row.commissions:
        return (
            'commission detail differs from Change in NAV (expected negative USD fees)'
        )
    return ''


def missing_detail(row: DailyValue) -> bool:
    """Tell whether another Activity download could complete the statement."""
    return bool(detail_problem(row))


def detail_gap(values: list[DailyValue], trades: list[Execution]) -> str:
    """Require signed payment totals and one commission row per executed fill."""
    expected = {
        (trade.day, trade.contract, execution): trade.order
        for trade in trades
        for execution in trade.executions
    }
    for row in values:
        problem = detail_problem(row)
        if problem:
            return f'{problem} on {row.day}'
        for fee in row.fees:
            order = expected.pop((row.day, fee.contract, fee.execution), None)
            if not order or fee.order != order:
                return f'unmatched commission on {row.day}, check IB Execution ID and Order Reference'
    if expected:
        return f'missing execution commission on {min(expected)[0]}, check IB Execution ID and Order Reference'
    for refund in refunds(values):
        if refund.original is None:
            return f'unmatched tax credit on {refund.day}, check sign, originalTransactionID, actionID or value date'
    return ''
