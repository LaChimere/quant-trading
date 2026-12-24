"""Write the reports of a run as Markdown (design section 4.7, D10).

A batch gets one file named by its batch id, and a run that fails a data
check gets a run report with every finding. Reports hold amounts and are
never committed; they never hold the account id.
"""

from dataclasses import dataclass
from zoneinfo import ZoneInfo
lazy from collections.abc import Iterable, Sequence
lazy from datetime import datetime
lazy from decimal import Decimal
lazy from pathlib import Path

lazy from quant_trading.common.records import OrderTerms, Target
lazy from quant_trading.data.checks import CheckOutcome, Finding
lazy from quant_trading.orders.planning import OrderPlan, PlannedOrder
lazy from quant_trading.run.schedule import RebalanceWindow
lazy from quant_trading.strategy.signals import MovingAverageSignal

EASTERN = ZoneInfo('America/New_York')
_STAMP = '%Y-%m-%d %H:%M:%S %Z'


def eastern(moment: datetime) -> str:
    """Write a moment in US Eastern time."""
    return moment.astimezone(EASTERN).strftime(_STAMP)


@dataclass(frozen=True, slots=True)
class Account:
    """What the run read from the account before it planned."""

    positions: dict[int, int]
    cash: Decimal
    net_value: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class BatchReport:
    """Everything a batch's report shows."""

    batch_id: str
    mode: str
    manual: bool
    window: RebalanceWindow
    account: Account
    signal: MovingAverageSignal
    basis: str
    """What the targets follow besides the signal; empty when there is nothing to add."""
    capital: Decimal
    targets: Sequence[Target]
    plan: OrderPlan
    terms: OrderTerms
    """The order type and time in force every order of the batch is sent with."""
    client_order_ids: Sequence[str]
    """One per order to send, in the plan's order."""
    checks: dict[int, CheckOutcome]
    """The data checks' outcome per contract id."""
    confirmed: Sequence[str]
    """The questions of the data checks that the owner confirmed."""
    config_version: int
    config_hash: str


def _finding(finding: Finding) -> str:
    where = ', '.join(
        str(part) for part in (finding.series, finding.day) if part is not None
    )
    return f'- {finding.rule}{f" ({where})" if where else ""}: {finding.message}'


def _order_row(planned: PlannedOrder, reference: str) -> str:
    order = planned.order
    exit_mark = 'yes' if planned.full_exit else 'no'
    return (
        f'| {reference} | {order.contract_id} | {order.side} | {order.quantity} | '
        f'{planned.price:f} | {planned.value:f} | {exit_mark} |'
    )


def _orders(report: BatchReport) -> list[str]:
    lines = ['## Orders to send', '']
    if not report.plan.orders:
        return [*lines, 'None.', '']
    lines += [
        '| Order | Contract | Side | Shares | Price | Value | Full exit |',
        '|---|---|---|---|---|---|---|',
    ]
    lines += [
        _order_row(planned, reference)
        for planned, reference in zip(
            report.plan.orders, report.client_order_ids, strict=True
        )
    ]
    return [*lines, '']


def _blocked(plan: OrderPlan) -> list[str]:
    lines = ['## Blocked orders', '']
    if not plan.blocked:
        return [*lines, 'None.', '']
    for planned in plan.blocked:
        order = planned.order
        lines.append(
            f'- {order.side} {order.quantity} of contract {order.contract_id}, '
            f'value {planned.value:f}: {"; ".join(planned.reasons)}'
        )
    return [*lines, '']


def _checks(checks: dict[int, CheckOutcome], confirmed: Sequence[str]) -> list[str]:
    lines = ['## Data checks', '']
    for contract_id, outcome in sorted(checks.items()):
        lines.append(
            f'Contract {contract_id}: {outcome.compared_days} days compared with '
            'the last snapshot.'
        )
        lines += [_finding(finding) for finding in outcome.failures]
        lines += [_finding(finding) for finding in outcome.warnings]
        lines += [
            f'- dividend step on {step.day}: implied yield {step.implied_yield:.4%}'
            for step in outcome.dividend_steps
        ]
        if outcome.rescale is not None:
            by = 'yfinance' if outcome.rescale.confirmed_by_yfinance else 'the owner'
            lines.append(
                f'- TRADES rescaled by {outcome.rescale.factor:.8f}, for {by} to confirm'
            )
        lines.append('')
    if confirmed:
        lines += ['Confirmed by the owner:', *(f'- {text}' for text in confirmed), '']
    return lines


def batch_report(report: BatchReport) -> str:
    """Return a batch's report, without the decision."""
    window, account, signal = report.window, report.account, report.signal
    held = [
        f'- contract {contract_id}: {shares} shares'
        for contract_id, shares in sorted(account.positions.items())
    ]
    targets = [
        f'- {target.strategy_id}: {target.quantity} shares of contract '
        f'{target.contract_id} at {target.price:f}'
        for target in report.targets
    ]
    plan = report.plan
    lines = [
        f'# Batch {report.batch_id}',
        '',
        f'- Account: {report.mode}',
        f'- Target: {"manual, set by the owner" if report.manual else "from the rule"}',
        f'- Evaluation day: {window.evaluation.day}',
        f'- Fill session: {window.fill.day}, opens {eastern(window.fill.opens)}',
        f'- Submit cutoff: {eastern(window.cutoff)}',
        (f'- Order terms: {report.terms.order_type} with {report.terms.time_in_force}'),
        (
            f'- Configuration: version {report.config_version}, '
            f'hash {report.config_hash[:12]}'
        ),
        '',
        '## Account',
        '',
        f'- Cash: {account.cash:f} {account.currency}',
        f'- Net value: {account.net_value:f} {account.currency}',
        *(held or ['- No positions.']),
        '',
        '## Signal and targets',
        '',
        (
            f'- Close of {signal.evaluation_day}: {signal.close:f}; '
            f'{signal.window}-day average: {signal.average:.6f}; '
            f'{"above" if signal.above else "not above"}'
        ),
        *([f'- {report.basis}'] if report.basis else []),
        f'- Capital for share counts: {report.capital:f}',
        *(targets or ['- No targets.']),
        '',
        *_orders(report),
        *_blocked(plan),
        f'Projected cash after the batch: {plan.projected_cash:f}.',
        *(
            [
                f'Buys already working are short of cash by {plan.cash_shortfall:f}.',
            ]
            if plan.cash_shortfall
            else []
        ),
        '',
        *_checks(report.checks, report.confirmed),
    ]
    return '\n'.join(lines).rstrip('\n') + '\n'


def write_report(path: Path, text: str) -> None:
    """Write a new report; a report is never overwritten."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as file:
        file.write(text)


def append_section(path: Path, title: str, lines: Iterable[str]) -> None:
    """Append a section, such as the decision or how the batch ended, to a report."""
    with path.open('a', encoding='utf-8', newline='\n') as file:
        file.write(f'\n## {title}\n\n' + '\n'.join(lines) + '\n')


OUTSIDE_HELP = (
    'Nothing here ends by itself, and a day has three attempts at most.',
    (
        'Look at the account at IB: which order is open or which trade was made, and '
        'whose it is. Cancel an open order that is not wanted, or let it end.'
    ),
    (
        'Then run `settle`. It names a position the ledger cannot explain; record that '
        'trade with `adjust`.'
    ),
    (
        'Run `status`: its last line says whether anything still blocks a new batch. '
        'The rule goes on with the next run that is due.'
    ),
)
"""What the operator does when something in the account is not the program's."""


def stop_report(at: datetime, reasons: Iterable[str]) -> str:
    """Return the report of a run that stopped on what others did in the account."""
    return '\n'.join(
        [
            '# Run stopped by activity outside the program',
            '',
            f'- Time: {eastern(at)}',
            '- No batch was prepared and nothing was sent.',
            *(f'- {reason}' for reason in reasons),
            '',
            '## What to do',
            '',
            *(f'- {step}' for step in OUTSIDE_HELP),
            '',
        ]
    )


def run_report(evaluation_day: object, checks: dict[int, CheckOutcome]) -> str:
    """Return the report of a run that a data check stopped."""
    lines = [
        '# Run stopped by the data checks',
        '',
        f'- Evaluation day: {evaluation_day}',
        '- Nothing was stored and no batch was prepared.',
        '',
        *_checks(checks, ()),
    ]
    return '\n'.join(lines).rstrip('\n') + '\n'
