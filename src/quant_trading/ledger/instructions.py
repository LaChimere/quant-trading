"""Find what approved paper targets asked for beyond the orders on record (design 7.1).

A target without an order is one that was reached already, one that waits for
a sale, or one that was missed. A rotation's buy is prepared by the run on
the evening of the sale, so every evening until it is made is part of it.
"""

from collections import defaultdict
from dataclasses import dataclass
lazy from datetime import date
lazy from decimal import Decimal

from quant_trading.broker.flex import REPORT_ZONE
from quant_trading.ledger.notes import read_rule_note
from quant_trading.ledger.performance import Execution
from quant_trading.ledger.store import MARKET_ON_OPEN
from quant_trading.orders.planning import MAX_FAILED_BUYS, Side
from quant_trading.orders.states import BatchState
from quant_trading.run.schedule import next_weekly_evaluation_day
from quant_trading.strategy.targets import is_reached, net_targets
lazy from quant_trading.ledger.store import BatchRecord, Ledger, PaperException


@dataclass(frozen=True, slots=True)
class Unordered:
    """An approved contract target omitted from its batch's order list."""

    batch: str
    fill: date
    contract: int
    target: int
    selling: bool
    at_open: bool
    check: str = ''
    """The weekly check's batch that decided it; empty for the batch itself."""

    @property
    def decision(self) -> str:
        """Return the batch whose signal this target belongs to."""
        return self.check or self.batch


@dataclass(frozen=True, slots=True)
class Overdue:
    """One contract of a rotation that was not traded by its last session."""

    deadline: date
    batch: str
    contract: int
    bought: date | None = None
    """When it was bought after all."""

    @property
    def day(self) -> date:
        """Return the day it counts for in the four weeks."""
        return self.bought or self.deadline


@dataclass(frozen=True, slots=True)
class Instructions:
    """What the model trades without an order, and what came too late or never."""

    model: list[Execution]
    overdue: list[Overdue]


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
            events = ledger.batch_events(batch.batch_id)
            if batch.manual or not any(e.state == BatchState.APPROVED for e in events):
                continue
            note = read_rule_note(events[0].note)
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
                            (note.signal if note else None) or '',
                        )
                    )
    return result


def weekly_fills(ledger: Ledger, account: str) -> dict[str, date]:
    """Return the fill session of every decision of the rule's own checks.

    A follow-up is no decision. From the fill session of the next one on,
    what an earlier one still wanted no longer counts.
    """
    fills: dict[str, date] = {}
    for state in BatchState:
        for batch in ledger.batches(account, state):
            events = ledger.batch_events(batch.batch_id)
            note = read_rule_note(events[0].note)
            if (
                not batch.manual
                and (note is None or note.signal is None)
                and (
                    state is BatchState.NO_ORDERS
                    or any(event.state == BatchState.APPROVED for event in events)
                )
            ):
                fills[batch.batch_id] = batch.fill_session
    return fills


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


def _held(
    contract: int,
    before: date,
    trades: list[Execution],
    confirmations: tuple[PaperException, ...],
) -> int:
    """Return the shares a fill session started with."""
    return sum(
        trade.shares
        for trade in trades
        if trade.contract == contract and trade.day < before
    ) + sum(
        item.quantity
        for item in confirmations
        if not item.superseded_by and item.contract == contract and item.day <= before
    )


def _belongs(trade: Execution, decision: str) -> bool:
    return not trade.manual and decision in (
        trade.batch,
        trade.signal_batch,
        trade.follows,
    )


def _waiting(
    goal: Unordered,
    trades: list[Execution],
    sessions: list[date],
    superseded: date | None,
) -> tuple[Execution | None, Overdue | None]:
    """Judge a buy that waits for a sale: from the first session after it, for three.

    The model buys on the first of them unless the rule had an order for it
    then, so a day lost costs what it cost. The third is the last on time.
    A decision of a later week takes over from its own fill session on.
    """
    own = [trade for trade in trades if _belongs(trade, goal.decision)]
    sales = [trade.day for trade in own if trade.shares < 0 and trade.complete]
    if not sales:
        return None, None
    sold = max(sales)
    offered = [
        day
        for day in sessions
        if day > sold and (superseded is None or day < superseded)
    ]
    tries = [
        trade for trade in own if trade.contract == goal.contract and trade.day > sold
    ]
    model = None
    if offered and not any(trade.day == offered[0] for trade in tries):
        model = _instruction(goal, offered[0])
    if len(offered) < MAX_FAILED_BUYS:
        return model, None
    deadline = offered[MAX_FAILED_BUYS - 1]
    bought = [trade.day for trade in tries if trade.shares > 0 and trade.complete]
    timely = [day for day in bought if day <= deadline]
    given_up = len({trade.day for trade in tries}) >= MAX_FAILED_BUYS and not bought
    if timely or given_up:
        # The orders of a buy that was given up are on record as incomplete.
        return model, None
    late = min(bought, default=None)
    return model, Overdue(deadline, goal.decision, goal.contract, late)


def _instruction(goal: Unordered, day: date) -> Execution:
    return Execution(
        day,
        goal.batch,
        goal.contract,
        0,
        goal.target,
        at_open=goal.at_open,
        complete=False,
    )


def missing_instructions(
    goals: list[Unordered],
    trades: list[Execution],
    sessions: list[date],
    confirmations: tuple[PaperException, ...],
    kept: frozenset[tuple[str, int, int]] = frozenset(),
    decisions: dict[str, date] | None = None,
) -> Instructions:
    """Generate model instructions only, never a submitter order or an actual fill.

    Every approved batch brings the model to its targets, also where the
    account was there already and needed no order: the model may hold what a
    buy that never filled should have bought.
    """
    fills = sorted((decisions or {}).values())
    model: list[Execution] = []
    overdue: dict[tuple[str, int], Overdue] = {}
    waiting: dict[tuple[str, int], Unordered] = {}
    for goal in sorted(goals, key=lambda item: item.fill):
        held = _held(goal.contract, goal.fill, trades, confirmations)
        key = goal.decision, goal.contract
        if goal.fill not in sessions or (goal.batch, goal.contract, held) in kept:
            continue
        if held < goal.target and goal.selling:
            waiting[key] = goal
            continue
        model.append(_instruction(goal, goal.fill))
        if held != goal.target:
            overdue.setdefault(key, Overdue(goal.fill, goal.decision, goal.contract))
    for key, goal in waiting.items():
        began = (decisions or {}).get(goal.decision, goal.fill)
        later = next((day for day in fills if day > began), None)
        instruction, late = _waiting(goal, trades, sessions, later)
        if instruction is not None:
            model.append(instruction)
        if late is not None:
            overdue.setdefault(key, late)
    return Instructions(model, sorted(overdue.values(), key=lambda item: item.day))


def _taken_over(ledger: Ledger, account: str, check: BatchRecord) -> date | None:
    """Return the first day on which the owner traded after a weekly check, if any."""
    since = ledger.batch_events(check.batch_id)[0].at
    days = [
        batch.evaluation_day
        for state in (BatchState.SENT, BatchState.CLOSED)
        for batch in ledger.batches(account, state)
        if batch.manual and batch.evaluation_day >= check.evaluation_day
    ]
    traded = {target.contract_id for target in ledger.targets(check.batch_id)}
    days.extend(
        item.at.astimezone(REPORT_ZONE).date()
        for item in ledger.adjustments(account)
        if item.contract_id in traded and item.quantity and item.at > since
    )
    return min(days, default=None)


def _bought_in_part(ledger: Ledger, batch: BatchRecord) -> bool:
    return any(
        record.order.side is Side.BUY and record.filled_quantity < record.order.quantity
        for record in ledger.orders(batch.batch_id)
    )


def _shares_by_day(
    ledger: Ledger, account: str, closed: list[BatchRecord]
) -> dict[int, list[tuple[date, int]]]:
    """Return every recorded change of the positions, per contract."""
    changes: dict[int, list[tuple[date, int]]] = defaultdict(list)
    for batch in closed:
        for record in ledger.orders(batch.batch_id):
            sign = 1 if record.order.side is Side.BUY else -1
            changes[record.order.contract_id].append(
                (batch.fill_session, sign * record.filled_quantity)
            )
    for item in ledger.adjustments(account):
        if item.contract_id is not None and item.quantity:
            day = item.at.astimezone(REPORT_ZONE).date()
            changes[item.contract_id].append((day, item.quantity))
    return changes


def _by_check(
    ledger: Ledger, batches: list[BatchRecord]
) -> dict[str, list[BatchRecord]]:
    """Group the batches of the rule with a reserve by the weekly check they belong to."""
    groups: dict[str, list[BatchRecord]] = defaultdict(list)
    for batch in sorted(batches, key=lambda item: item.fill_session):
        note = read_rule_note(ledger.batch_events(batch.batch_id)[0].note)
        if not batch.manual and note is not None:
            groups[note.signal or batch.batch_id].append(batch)
    return {
        check: group for check, group in groups.items() if group[0].batch_id == check
    }


def rotation_evenings(
    ledger: Ledger, account: str, sessions: list[date], minimum: Decimal
) -> frozenset[date]:
    """Return the evenings on which the rule had a rotation to go on with.

    They run from the session of the weekly batch's fill to the last one
    before what it aimed at was held, under the conditions by which the run
    itself goes on (section 4.2): the week is not over, the owner has not
    taken over and the buys have not failed too often. `minimum` is the
    smallest trade it makes.
    """
    closed = ledger.batches(account, BatchState.CLOSED)
    idle = ledger.batches(account, BatchState.NO_ORDERS)
    changes = _shares_by_day(ledger, account, closed)
    evenings: set[date] = set()
    for group in _by_check(ledger, [*closed, *idle]).values():
        check = group[0]
        until = next_weekly_evaluation_day(check.evaluation_day)
        owner = _taken_over(ledger, account, check) or until
        for day in sessions:
            if not check.fill_session <= day < min(until, owner):
                continue
            past = [batch for batch in group if batch.fill_session <= day]
            held = {
                contract: sum(shares for at, shares in moves if at <= day)
                for contract, moves in changes.items()
            }
            failed = sum(_bought_in_part(ledger, batch) for batch in past)
            targets = ledger.targets(past[-1].batch_id)
            if failed >= MAX_FAILED_BUYS or is_reached(
                targets, held, minimum_trade_value=minimum
            ):
                break
            evenings.add(day)
    return frozenset(evenings)
