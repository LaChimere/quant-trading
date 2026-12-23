"""Trace Activity credits and fees to their earlier paper records (design 7.1)."""

import json
from dataclasses import asdict, dataclass
from decimal import localcontext
lazy from datetime import date

from quant_trading.common.checks import EXACT
lazy from quant_trading.common.records import DailyValue, Distribution
lazy from quant_trading.ledger.performance import Execution
lazy from quant_trading.ledger.store import PaperException


@dataclass(frozen=True, slots=True)
class Refund:
    """One tax credit and its unique original debit, if the evidence identifies it."""

    day: date
    credit: Distribution
    original: tuple[date, Distribution] | None
    number: int = 0


def _source(credit: Distribution, debit: Distribution) -> bool:
    if credit.contract != debit.contract:
        return False
    if credit.original:
        return credit.original == debit.transaction
    if credit.action and debit.action:
        return credit.action == debit.action
    return credit.value_date == debit.value_date


def tax_rows(day: DailyValue, *, positive: bool) -> list[Distribution]:
    """List cash withholding entries by sign and statement order, starting at one."""
    return [
        item
        for item in day.distributions
        if item.kind == 'cash'
        and item.withholding
        and (item.withholding > 0) == positive
    ]


def tax_evidence(credit: Distribution, debit: Distribution) -> str:
    """Bind a manual link to the two reviewed rows, including original references."""
    return json.dumps([asdict(credit), asdict(debit)], default=str, sort_keys=True)


def refund_pair(
    values: list[DailyValue], item: PaperException
) -> tuple[Distribution, date, Distribution]:
    """Resolve two exact tax lines on the same instrument, with the debit first."""
    debits = {
        f'{row.day}/{n}': (row.day, debit)
        for row in values
        if row.day < item.day
        for n, debit in enumerate(tax_rows(row, positive=False), 1)
    }
    payments = [
        c for row in values if row.day == item.day for c in tax_rows(row, positive=True)
    ]
    pair = debits.get(item.withholding or '')
    if pair is None or not item.refund or not 1 <= item.refund <= len(payments):
        message = 'select an existing refund and earlier withholding by day and number'
        raise ValueError(message)
    day, debit = pair
    credit = payments[item.refund - 1]
    if credit.original and credit.original != debit.transaction:
        message = 'the specified debit contradicts the original transaction ID'
        raise ValueError(message)
    if credit.contract != debit.contract or credit.withholding > -debit.withholding:
        message = 'refund must match the instrument and fit the original debit'
        raise ValueError(message)
    return credit, day, debit


def refunds(
    values: list[DailyValue], confirmations: tuple[PaperException, ...] = ()
) -> list[Refund]:
    """Resolve automatic and explicitly reviewed links over the current statements."""
    links = {
        (item.day, item.refund): item
        for item in confirmations
        if item.refund and not item.superseded_by
    }
    debits: list[tuple[date, Distribution]] = []
    result: list[Refund] = []
    for value in values:
        for number, credit in enumerate(tax_rows(value, positive=True), 1):
            matches = [pair for pair in debits if _source(credit, pair[1])]
            original = matches[0] if len(matches) == 1 else None
            link = links.get((value.day, number))
            if link:
                original = _reviewed_pair(values, link)
            result.append(Refund(value.day, credit, original, number))
        debits.extend((value.day, item) for item in tax_rows(value, positive=False))
    return result


def _reviewed_pair(
    values: list[DailyValue], link: PaperException
) -> tuple[date, Distribution] | None:
    try:
        credit, day, debit = refund_pair(values, link)
    except ValueError:
        return None
    return (day, debit) if tax_evidence(credit, debit) == link.tax_evidence else None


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


def detail_gap(
    values: list[DailyValue],
    trades: list[Execution],
    confirmations: tuple[PaperException, ...] = (),
) -> str:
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
    for refund in refunds(values, confirmations):
        if refund.original is None:
            return f'unmatched tax credit on {refund.day}, use paper-confirm --refund {refund.number} --withholding YYYY-MM-DD/NUMBER after checking the original debit'
    return ''
