"""The `resolve` command: the owner records how an order ended (design section 4.1).

When IB's records cannot settle an order, it stays unfinished and blocks the
account. The owner then looks at IB, in its apps or statements, and records
the outcome here with the evidence. The command first recovers from IB's
records as every run does, so that an order IB can settle is settled by IB
and not by the owner, and it refuses an order that may still fill.
"""

from collections import Counter
from dataclasses import dataclass

from quant_trading.ledger.store import OrderUpdate
from quant_trading.orders.states import (
    FINAL_ORDER_STATES,
    OrderState,
    Source,
)
from quant_trading.run.rebalance import (
    Context,
    Ending,
    RunStopError,
    connect,
    say_settled,
    settled_ending,
)
from quant_trading.run.report import append_section, eastern
from quant_trading.run.settle import can_still_fill, read_records, recover, settle
lazy from quant_trading.ledger.store import OrderRecord
lazy from quant_trading.run.settle import IbRecords

OUTCOMES = (OrderState.FILLED, OrderState.CANCELLED, OrderState.EXPIRED)
"""The states the owner may record; they are the ones IB's record gives."""
MAX_EVIDENCE = 500
"""The longest evidence text, in characters."""


@dataclass(frozen=True, slots=True)
class Resolution:
    """What the owner says became of one order."""

    client_order_id: str
    state: OrderState
    filled_quantity: int
    """All shares the order filled, those the ledger already counts included."""
    evidence: str
    """Where the owner saw it, such as a statement's date and the trade's id."""


def _order(context: Context, client_order_id: str) -> OrderRecord:
    """Return the account's order of that id, or stop."""
    for record in context.ledger.account_orders(context.account):
        if record.client_order_id == client_order_id:
            return record
    message = f'the ledger holds no order {client_order_id} of this account'
    raise RunStopError(message)


def _check(resolution: Resolution, record: OrderRecord) -> None:
    """Stop on a resolution the order cannot have, before the owner is asked."""
    quantity, held = record.order.quantity, record.filled_quantity
    filled = resolution.filled_quantity
    if resolution.state not in OUTCOMES:
        message = f'an order is resolved as one of {", ".join(OUTCOMES)}'
        raise RunStopError(message)
    evidence = resolution.evidence
    # A line break would let the evidence write a section of its own into the
    # report, and a control character would reach the owner's terminal.
    if (
        not (evidence.strip() and evidence.isprintable())
        or len(evidence) > MAX_EVIDENCE
    ):
        message = (
            f'the evidence must be 1 to {MAX_EVIDENCE} printable characters on one line'
        )
        raise RunStopError(message)
    if not held <= filled <= quantity:
        message = (
            f'the order is for {quantity} and the ledger counts {held} filled, '
            f'so it cannot have filled {filled}'
        )
        raise RunStopError(message)
    if (resolution.state is OrderState.FILLED) != (filled == quantity):
        message = (
            f'an order for {quantity} is filled with all {quantity} shares and '
            'cancelled or expired with fewer'
        )
        raise RunStopError(message)


def _confirmed(context: Context, resolution: Resolution, record: OrderRecord) -> bool:
    """Show what will be recorded and ask the owner to type the order's id."""
    order, say = record.order, context.console.say
    say(
        f'order {record.client_order_id}: {order.side} {order.quantity} of '
        f'instrument {order.contract_id}; the ledger has it as {record.state} '
        f'with {record.filled_quantity} filled'
    )
    say(
        f'to record: {resolution.state} with {resolution.filled_quantity} filled, '
        f'for good; evidence: {resolution.evidence}'
    )
    answer = context.console.ask(
        f'Type {record.client_order_id} to record it; anything else leaves it: '
    )
    return answer.strip() == record.client_order_id


def _record(context: Context, resolution: Resolution, record: OrderRecord) -> str:
    """Write the resolution to the ledger, then to the batch's report.

    The ledger is the record. Return what to tell the owner when the report
    did not get its section, or an empty text.
    """
    now = context.now()
    update = OrderUpdate(
        resolution.state,
        resolution.filled_quantity,
        Source.OWNER,
        note=resolution.evidence,
    )
    context.ledger.set_order_state(record.client_order_id, update, at=now)
    report = context.config.paths.reports / f'{record.batch_id}.md'
    recorded = (
        f'{resolution.state} with {resolution.filled_quantity} of '
        f'{record.order.quantity} filled'
    )
    lines = [
        f'- Order: {record.client_order_id}',
        f'- Recorded: {recorded}',
        f'- At: {eastern(now)}',
        f'- Evidence: {resolution.evidence}',
    ]
    if not report.exists():
        return f'batch {record.batch_id} has no report, so only the ledger holds it'
    try:
        append_section(report, 'Owner resolution', lines)
    except OSError as error:
        return (
            f'the report of batch {record.batch_id} could not be written '
            f'({type(error).__name__}), so only the ledger holds it'
        )
    return ''


def _reason(needs_owner: list[str], name: str) -> str:
    """Return why recovery sent one order to the owner, or an empty text."""
    for line in needs_owner:
        order, _, reason = line.partition(': ')
        if order == name:
            return reason
    return ''


def _shown(records: IbRecords, name: str) -> tuple[object, ...]:
    """Return what IB's completed orders and executions show under one reference.

    Counted and without their order: one more copy of a row is a change, a
    reordering is not. The open list is left out: an order that appears
    there is judged by `can_still_fill`, with a line of its own.
    """
    completed = Counter(
        order for order in records.completed_orders if order.order_ref == name
    )
    executions = Counter(
        execution for execution in records.executions if execution.order_ref == name
    )
    return completed, executions


def _resolve(context: Context, resolution: Resolution) -> Ending:
    """Recover, check that only the owner can settle the order, ask and record."""
    ledger, broker, name = (
        context.ledger,
        context.ports.broker,
        resolution.client_order_id,
    )
    _order(context, name)
    records = read_records(broker)
    asked_with = (
        _reason(recover(ledger, context.account, records, context.reading())[0], name),
        _shown(records, name),
    )
    record = _order(context, name)
    if record.state is None:
        return Ending(1, f'stopped: order {name} was never planned for sending')
    if record.state in FINAL_ORDER_STATES:
        return Ending(
            0,
            f'nothing to resolve: order {name} is {record.state} with '
            f'{record.filled_quantity} filled',
        )
    reason = can_still_fill(ledger, record, records, context.now())
    if reason:
        return Ending(
            1,
            f'stopped: order {name} may still fill, because {reason}; cancel it '
            'at IB first, or wait',
        )
    _check(resolution, record)
    if not _confirmed(context, resolution, record):
        return Ending(1, f'stopped: order {name} was left as it is')
    # The owner may have taken any time to answer: the lock and IB are asked again.
    context.lock.confirm()
    records = read_records(broker)
    since = (
        _reason(recover(ledger, context.account, records, context.reading())[0], name),
        _shown(records, name),
    )
    record = _order(context, name)
    if record.state in FINAL_ORDER_STATES:
        context.console.say(
            f'nothing to resolve: since the question IB settled order {name} as '
            f'{record.state} with {record.filled_quantity} filled'
        )
        return _settled(context)
    if since != asked_with:
        # The owner answered without this evidence; the answer is not recorded.
        says = f' and say: {since[0]}' if since[0] else ''
        return Ending(
            1,
            f'stopped: order {name} was left as it is, because since the '
            f"question IB's records of it changed{says}; look at them and "
            'resolve again',
        )
    reason = can_still_fill(ledger, record, records, context.now())
    if reason:
        return Ending(
            1,
            f'stopped: order {name} was left as it is, because since the '
            f'question {reason}',
        )
    unwritten = _record(context, resolution, record)
    context.console.say(
        f'recorded: order {name} is {resolution.state} with '
        f'{resolution.filled_quantity} filled'
    )
    if unwritten:
        context.console.say(f'note: {unwritten}')
    return _settled(context)


def _settled(context: Context) -> Ending:
    """Settle as `settle` does: reconcile and close what is finished."""
    settled = settle(
        context.ledger, context.account, context.ports.broker, context.reading()
    )
    say_settled(context.console, settled)
    return settled_ending(settled) or Ending(0, 'settled: nothing is left open')


def resolve(context: Context, resolution: Resolution) -> Ending:
    """Run the `resolve` command for one order."""
    connect(context)
    try:
        return _resolve(context, resolution)
    finally:
        context.ports.broker.disconnect()
