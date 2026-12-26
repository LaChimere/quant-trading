"""Write the results and the heartbeat of the `instructions` command (design section 4.11).

Both are made from the ledger and hold no account id. The results have one line
of JSON for each instruction that was decided on. The heartbeat says when the
last pass ran and what needs a person.
"""

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any
lazy from datetime import date, datetime
lazy from pathlib import Path

from quant_trading.instructions.files import EASTERN, Auction, Instruction, Leg
from quant_trading.instructions.lists import BORROW_MULTIPLE
from quant_trading.instructions.store import (
    InstructionLedger,
    Kind,
    OrderRecord,
    Role,
    Step,
)
from quant_trading.instructions.timing import closing_cutoff, settlement_days
from quant_trading.orders.planning import Side
from quant_trading.run.scheduled import replace_file
lazy from quant_trading.instructions.run import PassReport

SCHEMA = 1
_BASIS = 10_000
_YEAR_DAYS = 360
"""Borrow fees are charged for calendar days of a 360-day year."""
_CENT = Decimal('0.01')
_RECENT = timedelta(hours=24)


def _time(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(EASTERN).isoformat()


def _seconds(first: datetime | None, last: datetime | None) -> float | None:
    return None if first is None or last is None else (last - first).total_seconds()


def _slippage(price: Decimal, reference: Decimal, side: Side) -> str:
    """Return the distance from a reference price in basis points; more is worse."""
    worse = price - reference if side is Side.BUY else reference - price
    return str((worse / reference * _BASIS).quantize(_CENT))


def _held_seconds(order: OrderRecord) -> float | None:
    """Return how long IB kept the order back before anything else was learned."""
    start = order.first(Step.HELD)
    after = (
        step.at
        for step in order.steps
        if start is not None
        and step.at >= start
        and step.kind in {Step.ACCEPTED, Step.REJECTED, Step.ENDED}
    )
    return _seconds(start, next(after, None))


def _order(
    ledger: InstructionLedger, order: OrderRecord, prices: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """Describe one order with its fills, each beside that day's open and close."""
    fills: list[dict[str, Any]] = []
    for fill, commission in zip(order.fills, ledger.commissions(order), strict=True):
        day = fill.at.astimezone(EASTERN).date().isoformat()
        known = prices.get(day, {})
        fills.append(
            {
                'at': _time(fill.at),
                'shares': fill.quantity,
                'price': str(fill.price),
                'commission': None if commission is None else str(commission.amount),
                'currency': None if commission is None else commission.currency,
                'slippage_bps': {
                    name: _slippage(fill.price, Decimal(known[name]), order.order.side)
                    for name in ('open', 'close')
                    if name in known
                },
            }
        )
    return {
        'ref': order.order.order_ref,
        'role': order.order.role.value,
        'side': order.order.side.value,
        'shares': order.order.shares,
        'timing': order.order.timing.value,
        'sent_at': _time(order.at),
        'answered_at': _time(
            order.first(Step.ACCEPTED, Step.HELD, Step.REJECTED, Step.ENDED)
        ),
        'held': order.first(Step.HELD) is not None,
        'held_seconds': _held_seconds(order),
        'filled': order.filled,
        'ended_at': _time(order.ended),
        'steps': [
            {
                'at': _time(s.at),
                'kind': s.kind.value,
                'shares': s.shares,
                'note': s.note,
            }
            for s in order.steps
        ],
        'fills': fills,
    }


def _part(checked: dict[str, Any], name: str) -> dict[str, Any]:
    """Return one part of what was recorded about borrowing, empty when it is missing."""
    part: dict[str, Any] | None = checked.get(name)
    return part or {}


def _borrow_fee(
    instruction: Instruction, orders: list[OrderRecord], checked: dict[str, Any]
) -> str | None:
    """Estimate the fee for borrowed shares; an actual one is only in IB's statement."""
    rate = _part(checked, 'list').get('fee_rate')
    opened = [f for o in orders if o.order.role is Role.OPEN for f in o.fills]
    closed = [f for o in orders if o.order.role is Role.CLOSE for f in o.fills]
    if instruction.opening.side is not Side.SELL or rate is None or not opened:
        return None
    if sum(f.quantity for f in opened) != sum(f.quantity for f in closed):
        return None

    def day(moment: datetime) -> date:
        return moment.astimezone(EASTERN).date()

    first = day(min(fill.at for fill in opened))
    value = sum((fill.price * fill.quantity for fill in opened), Decimal(0))
    weighted = sum(
        fill.quantity * settlement_days(first, day(fill.at)) for fill in closed
    )
    days = Decimal(weighted) / sum(fill.quantity for fill in closed)
    return str((value * Decimal(rate) / 100 * days / _YEAR_DAYS).quantize(_CENT))


def _live(
    instruction: Instruction, checked: dict[str, Any], *, on_time: bool
) -> bool | None:
    """Judge whether a live account could have opened it, or None when not known."""
    if instruction.opening.side is not Side.SELL:
        return on_time
    shares = _part(checked, 'list').get('shares')
    restricted = _part(checked, 'restricted').get('listed')
    enough = shares is not None and shares >= BORROW_MULTIPLE * instruction.shares
    if not on_time or not enough:
        return False
    return None if restricted is None else not restricted


def _leg(leg: Leg) -> dict[str, str]:
    return {
        'side': leg.side.value,
        'session': leg.session.isoformat(),
        'auction': leg.auction.value,
        'send_by': leg.send_by.astimezone(EASTERN).isoformat(),
    }


def _result(ledger: InstructionLedger, instruction: Instruction) -> dict[str, Any]:
    key = instruction.instruction_id
    events, orders = ledger.events(key), ledger.orders(key)
    kinds = {event.kind: event for event in events}
    checked: dict[str, Any] = (
        json.loads(kinds[Kind.CHECKED].note) if Kind.CHECKED in kinds else {}
    )
    prices: dict[str, dict[str, str]] = {}
    for event in events:
        if event.kind is Kind.PRICES:
            note = json.loads(event.note)
            prices[note['day']] = note
    opened = [order for order in orders if order.order.role is Role.OPEN]
    closing = [order for order in orders if order.order.role is Role.CLOSE]
    sent = opened[0] if opened else None
    in_time = sent is not None and sent.at < instruction.opening.send_by
    wanted = 'open' if instruction.closing.auction is Auction.OPEN else 'close'
    closed_in_time = bool(closing) and all(
        order.order.timing.value == wanted
        and order.at < closing_cutoff(instruction.closing)
        for order in closing
    )
    finish = kinds.get(Kind.FINISHED)
    return {
        'schema': SCHEMA,
        'id': key,
        'symbol': instruction.symbol,
        'shares': instruction.shares,
        'reference_price': str(instruction.reference_price),
        'open': _leg(instruction.opening),
        'close': _leg(instruction.closing),
        'decision': next(
            event.kind.value
            for event in events
            if event.kind in {Kind.CLAIMED, Kind.SKIPPED, Kind.EXPIRED}
        ),
        'reason': kinds[Kind.SKIPPED].note if Kind.SKIPPED in kinds else '',
        'finished': None if finish is None else finish.note,
        'finished_at': None if finish is None else _time(finish.at),
        'borrow': checked,
        'borrow_fee_estimate': _borrow_fee(instruction, orders, checked),
        'orders': [_order(ledger, order, prices) for order in orders],
        'prices': prices,
        'timing': {
            'not_before': _time(instruction.not_before),
            'waited_seconds': _seconds(
                instruction.not_before, sent.at if sent else None
            ),
            'open_in_time': in_time,
            'close_in_time': closed_in_time if closing else None,
            'late': Kind.LATE in kinds,
        },
        'live_possible': _live(instruction, checked, on_time=in_time),
    }


def write_results(path: Path, ledger: InstructionLedger) -> None:
    """Write every decided instruction, in one step, when anything changed."""
    lines = [json.dumps(_result(ledger, item)) for item in ledger.decided()]
    text = '\n'.join(lines)
    try:
        same = path.read_text(encoding='utf-8') == f'{text}\n'
    except OSError, ValueError:
        same = False
    if not same:
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_file(path, text)


def write_heartbeat(
    path: Path,
    report: PassReport,
    ledger: InstructionLedger | None,
    *,
    started: datetime,
    ended: datetime,
    status: int,
) -> None:
    """Say that a pass ran and what it found. `alarm` is empty when nobody is needed."""
    beat: dict[str, Any] = {
        'schema': SCHEMA,
        'at': _time(ended),
        'started_at': _time(started),
        'status': status,
        'alarm': report.alarms,
        'gateway': report.gateway,
        'clock': report.clock,
        'sent': report.sent,
        'cancelled': report.cancelled,
    }
    if ledger is not None:
        beat['switch'] = ledger.switch().value
        beat['waiting'] = len(ledger.undecided())
        beat['unfinished'] = [item.instruction_id for item in ledger.unfinished()]
        beat['recent_alarms'] = [
            {'at': _time(at), 'text': text}
            for at, text in ledger.alarms(ended - _RECENT)
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps(beat, indent=1))
