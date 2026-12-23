"""Reprice the paper ledger's executions with IB daily bars (design 7.1)."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
lazy from datetime import date
lazy from pathlib import Path

from quant_trading.broker.flex import REPORT_ZONE
from quant_trading.common.records import OrderType
from quant_trading.data.snapshots import Series, read_snapshot, snapshots
from quant_trading.ledger.notes import read_rule_note
from quant_trading.ledger.store import MARKET_ON_OPEN
from quant_trading.orders.fills import FillConflictError, merge_fills
from quant_trading.orders.planning import Side
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.strategy.targets import net_targets
lazy from quant_trading.common.records import DailyValue
lazy from quant_trading.ledger.store import Ledger, OrderRecord, PaperException

ASSUMED_COST = Decimal('0.0002')
"""What the backtests charge one way (design D7), for comparison with IB's commissions."""
MARK_TOLERANCE = Decimal('0.0005')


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
    order: str = ''
    executions: tuple[str, ...] = ()
    signal_batch: str | None = None
    value: Decimal = Decimal(0)
    """What the shares cost or brought, without the commission."""


@dataclass(frozen=True, slots=True)
class Comparison:
    """One session's actual and model NAV, daily gap and cumulative gap."""

    day: date
    actual: Decimal
    model: Decimal
    daily: Decimal
    cumulative: Decimal
    allocation: StrategyDay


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
    note = read_rule_note(ledger.batch_events(record.batch_id)[0].note)
    return Execution(
        day,
        record.batch_id,
        contract,
        sign * record.filled_quantity,
        targets[contract],
        record.terms == MARKET_ON_OPEN,
        record.state is OrderState.FILLED,
        order=record.client_order_id,
        executions=tuple(fill.execution_id for fill in fills),
        manual=manual,
        follows=note.finishes if note else None,
        signal_batch=note.signal if note else None,
        value=sum((fill.quantity * fill.price for fill in fills), Decimal(0)),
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
        if batch.fill_session > through:
            continue
        if record.state is None:
            if batch.manual or not any(
                event.state is BatchState.APPROVED
                for event in ledger.batch_events(record.batch_id)
            ):
                continue
        elif batch.state is not BatchState.CLOSED:
            issue = f'unsettled batch for {batch.fill_session}'
            continue
        if (
            batch.manual
            and not record.filled_quantity
            and not ledger.fills(record.client_order_id)
        ):
            continue
        try:
            result.append(
                _execution(ledger, record, batch.fill_session, manual=batch.manual)
            )
        except MissingEvidenceError as error:
            issue = str(error)
    return result, issue


def prices_for(
    folder: Path, contract: int, first: date
) -> dict[date, tuple[Decimal, Decimal]]:
    """Prefer the earliest available final download for each day across rolling histories."""
    prices: dict[date, tuple[Decimal, Decimal]] = {}
    history = [
        ref
        for directory in (folder, folder / 'paper-days')
        if directory.is_dir()
        for ref in snapshots(directory, contract, Series.TRADES)
    ]
    history.sort(key=lambda ref: ref.downloaded_at)
    for ref in history:
        if ref.downloaded_at.astimezone(REPORT_ZONE).date() < first:
            continue
        frame = read_snapshot(ref.path)
        for day, opened, close in frame.select('day', 'open', 'close').iter_rows():
            if day >= first:
                prices.setdefault(day, (opened, close))
    return prices


@dataclass(frozen=True, slots=True)
class StrategyDay:
    """Daily balances attributable to the strategy, including its accruals."""

    statement: DailyValue
    opening: Decimal
    nav: Decimal
    cash: Decimal
    interest: Decimal
    transfer: Decimal

    @property
    def idle_cash(self) -> Decimal:
        """Return the residual cash outside the strategy."""
        return self.statement.cash - self.cash


def strategy_days(values: list[DailyValue]) -> list[StrategyDay]:
    """Strip external flows and idle interest. Allocate a cap change before returns."""
    result: list[StrategyDay] = []
    first = values[0]
    if first.interest_balance is None or first.dividend_balance is None:
        message = 'opening cash requires interestAccruals and dividendAccruals'
        raise MissingEvidenceError(message)
    total_cash = (
        first.opening
        - (first.interest_balance - first.interest_change)
        - (first.dividend_balance - first.dividend_change)
    )
    cash = nav = cap = accrued = Decimal(0)
    prior_limit = None
    for value in values:
        if value.capital is None:
            message = f'missing recorded cap on {value.day}, backfill this session'
            raise MissingEvidenceError(message)
        limit = value.limit if value.limit is not None else value.capital
        available = min(value.capital, value.opening)
        transfer = available - cap if limit != prior_limit else Decimal(0)
        cap += transfer
        prior_limit = limit
        opening = nav + transfer
        cash += transfer
        fraction = (
            min(max(cash, Decimal(0)), total_cash) / total_cash
            if total_cash > 0
            else Decimal(0)
        )
        total_interest = value.interest + value.interest_change
        interest = fraction * total_interest
        # Flex cash already includes trade proceeds, fees and paid income.
        cash += value.cash - total_cash - value.flows - value.interest * (1 - fraction)
        accrued += value.dividend_change + value.interest_change * fraction
        nav = cash + value.stock + accrued
        total_cash = value.cash
        if opening <= 0:
            message = f'non-positive opening strategy capital on {value.day}'
            raise MissingEvidenceError(message)
        result.append(StrategyDay(value, opening, nav, cash, interest, transfer))
    return result


def adjustment_flows(
    values: list[DailyValue], confirmations: tuple[PaperException, ...], prices: Prices
) -> dict[date, Decimal]:
    """Exclude end-of-session contributions from returns, keeping invested NAV intact."""
    changes = _position_changes(confirmations)
    flows: dict[date, Decimal] = {}
    for row in values:
        items = changes[row.day]
        if row.asset_transfer and not items:
            message = (
                f'assetTransfers on {row.day} needs a confirmed position adjustment'
            )
            raise MissingEvidenceError(message)
        if not items:
            continue
        try:
            market = sum(
                (
                    item.quantity * prices[item.contract][row.day][1]
                    for item in items
                    if item.contract is not None
                ),
                Decimal(0),
            )
        except KeyError:
            message = f'missing adjustment valuation on {row.day}'
            raise MissingEvidenceError(message) from None
        if row.asset_transfer and market * row.asset_transfer <= 0:
            message = f'assetTransfers and confirmed shares disagree on {row.day}'
            raise MissingEvidenceError(message)
        flows[row.day] = (row.asset_transfer or market) + sum(
            item.cash for item in items
        )
    return flows


def drawdown(
    values: list[DailyValue], *, flows: dict[date, Decimal] | None = None
) -> Decimal:
    """Include the launch peak and remove transfers from strategy returns."""
    peak = growth = Decimal(1)
    worst = Decimal(0)
    for item in strategy_days(values):
        net = item.nav - (flows or {}).get(item.statement.day, Decimal(0))
        if net <= 0:
            return Decimal(1)
        growth *= net / item.opening
        peak = max(peak, growth)
        worst = max(worst, 1 - growth / peak)
    return worst


type Prices = dict[int, dict[date, tuple[Decimal, Decimal]]]


def _trade_cash(
    trade: Execution, actual: Counter[int], model: Counter[int], prices: Prices
) -> Decimal:
    """Rebalance the model independently of partial, expired or cancelled fills."""
    contract = trade.contract
    delta = trade.target - actual[contract]
    if trade.shares and (delta * trade.shares <= 0 or abs(trade.shares) > abs(delta)):
        message = f'fill inconsistent with target on {trade.day}'
        raise MissingEvidenceError(message)
    actual[contract] += trade.shares
    quantity = trade.shares if trade.manual else trade.target - model[contract]
    model[contract] += quantity
    opened, close = prices[contract][trade.day]
    return -quantity * (opened if trade.at_open else close)


def _position_changes(
    confirmations: tuple[PaperException, ...],
) -> dict[date, list[PaperException]]:
    changes: dict[date, list[PaperException]] = defaultdict(list)
    for item in confirmations:
        if item.contract is not None and not item.superseded_by:
            changes[item.day].append(item)
    return changes


def replay(
    values: list[DailyValue],
    trades: list[Execution],
    folder: Path,
    *,
    prices: Prices | None = None,
    confirmations: tuple[PaperException, ...] = (),
) -> list[Comparison]:
    """Mark two distinct portfolios, one at actual fills and one at rule targets.

    Both pay the commissions IB charged, so the gap holds none of the
    difference between those and what a backtest assumes.
    """
    if prices is None:
        prices = {
            contract: prices_for(folder, contract, values[0].day)
            for contract in {trade.contract for trade in trades}
        }
    changes = _position_changes(confirmations)
    flows = adjustment_flows(values, confirmations, prices)
    by_day: dict[date, list[Execution]] = defaultdict(list)
    for trade in trades:
        by_day[trade.day].append(trade)
    positions: Counter[int] = Counter()
    model_positions: Counter[int] = Counter()
    cash = previous = Decimal(0)
    relative = Decimal(1)
    result: list[Comparison] = []
    for allocation in strategy_days(values):
        value = allocation.statement
        day = value.day
        previous += allocation.transfer
        cash += (
            allocation.transfer
            + value.dividends
            + value.withholding
            + value.commissions
            + value.dividend_change
            + allocation.interest
        )
        for item in changes[day]:
            if item.contract is not None:
                positions[item.contract] += item.quantity
                model_positions[item.contract] += item.quantity
                cash += item.cash
        try:
            for trade in by_day[day]:
                cash += _trade_cash(trade, positions, model_positions, prices)
            model = cash + sum(
                shares * prices[contract][day][1]
                for contract, shares in model_positions.items()
                if shares
            )
            actual_stock = sum(
                shares * prices[contract][day][1]
                for contract, shares in positions.items()
                if shares
            )
        except KeyError:
            message = f'missing TRADES bar on {day}'
            raise MissingEvidenceError(message) from None
        if (
            bool(value.stock) != any(positions.values())
            or abs(value.stock - actual_stock) > abs(value.stock) * MARK_TOLERANCE
        ):
            message = f'position value inconsistent with actual fills and TRADES close on {day}'
            raise MissingEvidenceError(message)
        flow = flows.get(day, Decimal(0))
        if previous <= 0 or model - flow <= 0:
            message = f'non-positive model capital on {day}'
            raise MissingEvidenceError(message)
        actual_growth = (allocation.nav - flow) / allocation.opening
        model_growth = (model - flow) / previous
        relative *= actual_growth / model_growth
        result.append(
            Comparison(
                day,
                allocation.nav,
                model,
                actual_growth - model_growth,
                relative - 1,
                allocation,
            )
        )
        previous = model
    return result
