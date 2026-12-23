"""Reprice the paper ledger's executions with IB daily bars (design 7.1)."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
lazy from datetime import date
lazy from pathlib import Path

from quant_trading.broker.flex import REPORT_ZONE
from quant_trading.common.records import OrderType
from quant_trading.data.snapshots import Series, read_snapshot, snapshots
from quant_trading.ledger.store import MARKET_ON_OPEN
from quant_trading.orders.fills import FillConflictError, merge_fills
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.strategy.targets import net_targets
lazy from quant_trading.common.records import DailyValue
lazy from quant_trading.ledger.store import Ledger, OrderRecord

COST = Decimal('0.0002')


@dataclass(frozen=True, slots=True)
class Execution:
    """Shares to replay against one batch target, after merging corrections."""

    day: date
    batch: str
    contract: int
    shares: int
    target: int
    at_open: bool
    complete: bool
    manual: bool = False
    follows: str | None = None
    strategies: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Comparison:
    """One session's actual and model NAV, daily gap and cumulative gap."""

    day: date
    actual: Decimal
    model: Decimal
    daily: Decimal
    cumulative: Decimal


class MissingEvidenceError(ValueError):
    """The records cannot support this comparison."""


def _execution(
    ledger: Ledger, record: OrderRecord, day: date, *, manual: bool
) -> Execution:
    contract = record.order.contract_id
    approved = ledger.targets(record.batch_id)
    targets = net_targets(approved)
    try:
        fills = merge_fills(ledger.fills(record.client_order_id))
    except FillConflictError:
        message = f'conflicting fills on {day}'
        raise MissingEvidenceError(message) from None
    if (
        contract not in targets
        or sum(item.quantity for item in fills) != record.filled_quantity
        or any(
            item.contract_id != contract
            or item.at.astimezone(REPORT_ZONE).date() != day
            for item in fills
        )
    ):
        message = f'incomplete target or fill evidence on {day}'
        raise MissingEvidenceError(message)
    if (
        record.terms != MARKET_ON_OPEN
        and record.terms.order_type != OrderType.MARKET_ON_CLOSE
    ):
        message = f'unsupported order terms on {day}'
        raise MissingEvidenceError(message)
    sign = 1 if record.order.side is Side.BUY else -1
    note = ledger.batch_events(record.batch_id)[0].note
    follows = (
        note.removeprefix('Follows batch ').removesuffix(', which sold first')
        if note.startswith('Follows batch ')
        else None
    )
    return Execution(
        day,
        record.batch_id,
        contract,
        sign * record.filled_quantity,
        targets[contract],
        record.terms == MARKET_ON_OPEN,
        record.state is OrderState.FILLED,
        manual=manual,
        follows=follows,
        strategies=frozenset(
            t.strategy_id for t in approved if t.contract_id == contract
        ),
    )


def executions(
    ledger: Ledger, account: str, through: date
) -> tuple[list[Execution], str]:
    """Keep independently supported paths even if another order prevents replay."""
    result: list[Execution] = []
    issue = ''
    for record in ledger.account_orders(account):
        batch = ledger.batch(record.batch_id)
        if batch.fill_session > through or record.state is None:
            continue
        if batch.state is not BatchState.CLOSED:
            issue = f'unsettled batch for {batch.fill_session}'
            continue
        if not record.filled_quantity and not ledger.fills(record.client_order_id):
            continue
        try:
            result.append(
                _execution(ledger, record, batch.fill_session, manual=batch.manual)
            )
        except MissingEvidenceError as error:
            issue = str(error)
    if any(
        event.quantity and event.at.astimezone(REPORT_ZONE).date() <= through
        for event in ledger.adjustments(account)
    ):
        issue = 'position adjustment requires independent valuation'
    return result, issue


def _prices(
    folder: Path, contract: int, first: date
) -> dict[date, tuple[Decimal, Decimal]]:
    """Prefer the earliest available final download for each day across rolling histories."""
    prices: dict[date, tuple[Decimal, Decimal]] = {}
    history = snapshots(folder, contract, Series.TRADES) if folder.is_dir() else []
    for ref in history:
        if ref.downloaded_at.astimezone(REPORT_ZONE).date() < first:
            continue
        frame = read_snapshot(ref.path)
        for day, opened, close in frame.select('day', 'open', 'close').iter_rows():
            if day >= first:
                prices.setdefault(day, (opened, close))
    return prices


def _growth(ending: Decimal, previous: Decimal, flow: Decimal, day: date) -> Decimal:
    if previous <= 0 or ending - flow <= 0:
        message = f'non-positive capital on {day}'
        raise MissingEvidenceError(message)
    return (ending - flow) / previous


def drawdown(values: list[DailyValue]) -> Decimal:
    """Measure the largest fall from a daily peak, excluding end-of-day flows."""
    peak = growth = Decimal(1)
    worst = Decimal(0)
    previous = values[0].opening
    for value in values:
        growth *= _growth(value.nav, previous, value.flows, value.day)
        peak = max(peak, growth)
        worst = max(worst, 1 - growth / peak)
        previous = value.nav
    return worst


def replay(
    values: list[DailyValue], trades: list[Execution], folder: Path
) -> list[Comparison]:
    """Start in cash, reprice each fill and mark every open position at the close."""
    prices = {
        contract: _prices(folder, contract, values[0].day)
        for contract in {trade.contract for trade in trades}
    }
    by_day: dict[date, list[Execution]] = defaultdict(list)
    for trade in trades:
        by_day[trade.day].append(trade)
    positions: Counter[int] = Counter()
    cash = previous = values[0].opening
    relative = Decimal(1)
    result: list[Comparison] = []
    for value in values:
        day = value.day
        cash += (
            value.flows
            + value.dividends
            + value.withholding
            + value.interest
            + value.dividend_change
            + value.interest_change
        )
        try:
            for trade in by_day[day]:
                contract = trade.contract
                delta = trade.target - positions[contract]
                if delta * trade.shares <= 0 or abs(trade.shares) > abs(delta):
                    message = f'fill inconsistent with target on {day}'
                    raise MissingEvidenceError(message)
                opened, close = prices[contract][day]
                amount = trade.shares * (opened if trade.at_open else close)
                cash -= amount + abs(amount) * COST
                positions[contract] += trade.shares
            model = cash + sum(
                shares * prices[contract][day][1]
                for contract, shares in positions.items()
                if shares
            )
        except KeyError:
            message = f'missing TRADES bar on {day}'
            raise MissingEvidenceError(message) from None
        if bool(value.stock) != any(positions.values()):
            message = f'position history incomplete on {day}'
            raise MissingEvidenceError(message)
        actual_growth = _growth(value.nav, value.opening, value.flows, day)
        model_growth = _growth(model, previous, value.flows, day)
        relative *= actual_growth / model_growth
        result.append(
            Comparison(
                day, value.nav, model, actual_growth - model_growth, relative - 1
            )
        )
        previous = model
    return result
