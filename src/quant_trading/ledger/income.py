"""Trace Activity credits and fees to their earlier paper records (design 7.1)."""

from dataclasses import dataclass
lazy from datetime import date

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


def missing_detail(row: DailyValue) -> bool:
    """Tell whether a legacy summary still needs the detailed Activity query."""
    return (
        row.capital is None
        or bool(row.commissions and not row.fees)
        or bool(
            (
                row.dividends
                or row.withholding
                or row.dividend_change
                or row.ex_contracts
            )
            and not row.distributions
        )
    )


def detail_gap(values: list[DailyValue], trades: list[Execution]) -> str:
    """Require signed payment totals and one commission row per executed fill."""
    expected = {
        (trade.day, trade.contract, execution): trade.order
        for trade in trades
        for execution in trade.executions
    }
    for row in values:
        if missing_detail(row):
            return f'missing Activity detail on {row.day}'
        cash = [item for item in row.distributions if item.kind == 'cash']
        if (
            sum(item.dividend for item in cash) != row.dividends
            or sum(item.withholding for item in cash) != row.withholding
            or (
                row.dividend_change
                and not any(item.kind == 'accrual' for item in row.distributions)
            )
        ):
            return f'incomplete income detail on {row.day}'
        if sum(fee.amount for fee in row.fees) != row.commissions:
            return f'incomplete commission detail on {row.day}'
        for fee in row.fees:
            order = expected.pop((row.day, fee.contract, fee.execution), None)
            if not order or (fee.order and fee.order != order):
                return f'unmatched commission on {row.day}'
    if expected:
        return f'missing execution commission on {min(expected)[0]}'
    for refund in refunds(values):
        if refund.original is None:
            return f'unmatched tax credit on {refund.day}'
    return ''
