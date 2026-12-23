"""Find approved paper targets without a corresponding order (design 7.1)."""

from dataclasses import dataclass
lazy from datetime import date

from quant_trading.ledger.notes import read_rule_note
from quant_trading.ledger.performance import Execution
from quant_trading.ledger.store import MARKET_ON_OPEN
from quant_trading.orders.planning import MAX_FAILED_BUYS, Side
from quant_trading.orders.states import BatchState
from quant_trading.strategy.targets import net_targets
lazy from quant_trading.ledger.store import Ledger, PaperException


@dataclass(frozen=True, slots=True)
class Unordered:
    """An approved contract target omitted from its batch's order list."""

    batch: str
    fill: date
    contract: int
    target: int
    selling: bool
    at_open: bool


def unordered_targets(ledger: Ledger, account: str) -> list[Unordered]:
    """Read approval events as well as orders, including stopped or skipped batches."""
    result: list[Unordered] = []
    for state in (
        BatchState.CLOSED,
        BatchState.SKIPPED,
        BatchState.STOPPED,
        BatchState.APPROVED,
        BatchState.SENT,
    ):
        for batch in ledger.batches(account, state):
            if batch.manual or not any(
                e.state == BatchState.APPROVED
                for e in ledger.batch_events(batch.batch_id)
            ):
                continue
            orders = ledger.orders(batch.batch_id)
            ordered = {r.order.contract_id for r in orders}
            selling = any(r.order.side == Side.SELL for r in orders)
            at_open = not orders or orders[0].terms == MARKET_ON_OPEN
            for contract, target in net_targets(ledger.targets(batch.batch_id)).items():
                if contract not in ordered:
                    result.append(
                        Unordered(
                            batch.batch_id,
                            batch.fill_session,
                            contract,
                            target,
                            selling,
                            at_open,
                        )
                    )
    return result


def kept_targets(ledger: Ledger, account: str) -> frozenset[tuple[str, int, int]]:
    """Return what follow-up batches without an order decided to keep.

    Each is an earlier batch of the rotation, a contract and the shares to
    hold. Such a batch looked at a buy that was waiting and found, at that
    day's prices, nothing left to buy: the target was changed, not missed.
    """
    kept: set[tuple[str, int, int]] = set()
    for batch in ledger.batches(account, BatchState.NO_ORDERS):
        note = read_rule_note(ledger.batch_events(batch.batch_id)[0].note)
        if batch.manual or note is None or note.finishes is None:
            continue
        for target in ledger.targets(batch.batch_id):
            for earlier in (note.finishes, note.signal):
                if earlier is not None:
                    kept.add((earlier, target.contract_id, target.quantity))
    return frozenset(kept)


def _deadline(
    goal: Unordered, held: int, trades: list[Execution], sessions: list[date]
) -> date | None:
    """Return the session by which a target should have been traded, once it is past.

    A buy that waits for a sale has the sessions in which the rule tries it.
    """
    if held == goal.target or goal.fill not in sessions:
        return None
    if held > goal.target or not goal.selling:
        return goal.fill
    sales = [
        trade.day
        for trade in trades
        if trade.shares < 0
        and trade.complete
        and (trade.batch == goal.batch or trade.signal_batch == goal.batch)
    ]
    if not sales:
        return None
    sold = max(sales)
    subsequent = [day for day in sessions if day > sold]
    if len(subsequent) < MAX_FAILED_BUYS:
        return None
    deadline = subsequent[MAX_FAILED_BUYS - 1]
    if any(
        t.contract == goal.contract
        and not t.manual
        and sold < t.day <= deadline
        and (t.follows == goal.batch or t.signal_batch == goal.batch)
        for t in trades
    ):
        return None
    return deadline


def missing_instructions(
    goals: list[Unordered],
    trades: list[Execution],
    sessions: list[date],
    confirmations: tuple[PaperException, ...],
    kept: frozenset[tuple[str, int, int]] = frozenset(),
) -> list[Execution]:
    """Generate model instructions only, never a submitter order or an actual fill."""
    missing: list[Execution] = []
    for goal in goals:
        held = sum(
            t.shares
            for t in trades
            if t.contract == goal.contract and t.day < goal.fill
        )
        held += sum(
            c.quantity
            for c in confirmations
            if not c.superseded_by
            and c.contract == goal.contract
            and c.day <= goal.fill
        )
        if (goal.batch, goal.contract, held) in kept:
            continue
        deadline = _deadline(goal, held, trades, sessions)
        if deadline is not None:
            missing.append(
                Execution(
                    deadline,
                    goal.batch,
                    goal.contract,
                    0,
                    goal.target,
                    at_open=goal.at_open,
                    complete=False,
                    missing_order=True,
                )
            )
    return missing
