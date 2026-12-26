"""Write the results and the heartbeat of the `instructions` command (design section 4.11).

Both are made from the ledger. They hold numbers, ids and fixed words, and
neither an account id nor what a person or IB wrote. The results have one line
of JSON for each instruction that was decided on. The heartbeat says when the
last pass ran and what needs a person.
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
lazy from datetime import date
lazy from pathlib import Path

from quant_trading.instructions.alarms import Alarm, describe_issue, kind_of, of_system
from quant_trading.instructions.files import EASTERN, Instruction, Leg
from quant_trading.instructions.lists import BORROW_MULTIPLE
from quant_trading.instructions.records import (
    Event,
    Kind,
    OrderRecord,
    Role,
    Step,
)
from quant_trading.instructions.timing import closing_cutoff, settlement_days
from quant_trading.orders.planning import Side
from quant_trading.run.scheduled import replace_file
lazy from quant_trading.instructions.run import PassReport
lazy from quant_trading.instructions.store import InstructionLedger

SCHEMA = 2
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
    """Return how long IB kept the order back, until it was seen otherwise."""
    start = order.first(Step.HELD)
    after = (
        step.at
        for step in order.steps
        if start is not None
        and step.at >= start
        and step.kind in {Step.LISTED, Step.ENDED}
    )
    return _seconds(start, next(after, None))


def _outcome(order: OrderRecord) -> str:
    """Say in one word what became of an order, as far as that is proven."""
    if order.proven is None:
        return 'unresolved'
    if order.proven == order.order.shares:
        return 'filled'
    return 'partly filled' if order.proven else 'ended'


def _reached(order: OrderRecord) -> bool | None:
    """Tell whether the order reached IB, or None when that is not proven."""
    return True if order.perm_id or order.possible else None


def _in_time(order: OrderRecord, until: datetime) -> bool | None:
    """Tell whether the order reached IB in time, or None when that is not proven."""
    return False if order.at >= until else _reached(order)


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
                    if Decimal(known.get(name, 0)) > 0
                },
            }
        )
    return {
        'ref': order.order.order_ref,
        'role': order.order.role.value,
        'side': order.order.side.value,
        'shares': order.order.shares,
        'timing': order.order.timing.value,
        'tried_at': _time(order.at),
        'answered_at': _time(order.first(Step.ANSWERED)),
        'listed_at': _time(order.first(Step.LISTED, Step.HELD)),
        'outcome': _outcome(order),
        'held': order.first(Step.HELD) is not None,
        'held_seconds': _held_seconds(order),
        'filled': order.proven,
        'filled_so_far': order.possible,
        'over_at': _time(order.ended_at),
        'steps': [
            {
                'at': _time(s.at),
                'kind': s.kind.value,
                'shares': s.shares,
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
    closed = [f for o in orders if o.order.role is not Role.OPEN for f in o.fills]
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
    instruction: Instruction, checked: dict[str, Any], *, on_time: bool | None
) -> bool | None:
    """Judge whether a live account could have opened it, or None when not known."""
    if instruction.opening.side is not Side.SELL:
        return on_time
    shares = _part(checked, 'list').get('shares')
    restricted = _part(checked, 'restricted').get('listed')
    enough = shares is not None and shares >= BORROW_MULTIPLE * instruction.shares
    if on_time is False or not enough or restricted:
        return False
    return None if on_time is None or restricted is None else True


def _waited(ledger: InstructionLedger, first: datetime, last: datetime) -> float:
    """Return the seconds between two moments in which IB could not be asked."""
    spans = [
        (max(start, first), min(end or last, last))
        for key in (of_system(Alarm.GATEWAY), of_system(Alarm.SESSION))
        for start, end in ledger.issue_times(key)
    ]
    return sum(max((end - start).total_seconds(), 0.0) for start, end in spans)


def _missing(
    ledger: InstructionLedger, orders: list[OrderRecord], prices: set[str]
) -> list[str]:
    """Name what the record of the fills still lacks."""
    lacks: list[str] = []
    if any(order.possible > order.executed for order in orders):
        lacks.append('executions')
    if any(cost is None for order in orders for cost in ledger.commissions(order)):
        lacks.append('commissions')
    days = {
        fill.at.astimezone(EASTERN).date().isoformat()
        for order in orders
        for fill in order.fills
    }
    if days - prices:
        lacks.append('prices')
    return lacks


def _timing(
    ledger: InstructionLedger,
    instruction: Instruction,
    orders: list[OrderRecord],
    claim: Event | None,
) -> dict[str, Any]:
    """Say when each thing was meant to happen, when it did, and what was in time.

    None means that it is not proven either way.
    """
    opening = next((o for o in orders if o.order.role is Role.OPEN), None)
    closing = next((o for o in orders if o.order.role is Role.CLOSE), None)
    auction = closing_cutoff(instruction.closing)
    triggered = json.loads(claim.note)['triggered_at'] if claim and claim.note else None
    until = None if opening is None else opening.at

    return {
        'planned_at': _time(instruction.not_before),
        'triggered_at': (
            _time(datetime.fromisoformat(triggered)) if triggered else None
        ),
        'claimed_at': _time(claim.at) if claim else None,
        'waited_seconds': _seconds(instruction.not_before, until),
        'gateway_waited_seconds': (
            None if until is None else _waited(ledger, instruction.not_before, until)
        ),
        'open_in_time': (
            # Without an order it was skipped or expired.
            opening is not None and _in_time(opening, instruction.opening.send_by)
        ),
        'close_as_planned': (
            None if closing is None else _in_time(closing, instruction.closing.send_by)
        ),
        'close_in_auction_time': (
            None if closing is None else _in_time(closing, auction)
        ),
    }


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
    timing = _timing(ledger, instruction, orders, kinds.get(Kind.CLAIMED))
    reasons = ledger.reasons(key)
    finish = None if reasons else kinds.get(Kind.FINISHED)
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
        'left_to_person': [why.value for why in reasons],
        'borrow': checked,
        'borrow_fee_estimate': _borrow_fee(instruction, orders, checked),
        'orders': [_order(ledger, order, prices) for order in orders],
        'prices': prices,
        'missing': _missing(ledger, orders, set(prices)),
        'timing': timing,
        'live_possible': _live(instruction, checked, on_time=timing['open_in_time']),
    }


def write_results(path: Path, ledger: InstructionLedger) -> str:
    """Write every decided instruction, in one step, when anything changed.

    One that cannot be worked out leaves a line that says so and stops no other.
    Return which those are.
    """
    lines: list[str] = []
    failed: list[str] = []
    for instruction in ledger.decided():
        key = instruction.instruction_id
        try:
            lines.append(json.dumps(_result(ledger, instruction)))
        except (ArithmeticError, LookupError, TypeError, ValueError) as error:
            lines.append(json.dumps({'schema': SCHEMA, 'id': key, 'failed': True}))
            failed.append(f'{key}: {type(error).__name__}')
    text = '\n'.join(lines)
    try:
        same = path.read_text(encoding='utf-8') == f'{text}\n'
    except OSError, ValueError:
        same = False
    if not same:
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_file(path, text)
    return '; '.join(failed)


def write_heartbeat(
    path: Path,
    report: PassReport,
    ledger: InstructionLedger | None,
    *,
    started: datetime,
    ended: datetime,
) -> int:
    """Say that a pass ran and what is wrong; return its status.

    `alarm` is empty when nobody is needed.
    """
    issues = {} if ledger is None else ledger.issues()
    alarms = [describe_issue(key) for key in issues]
    if report.failure:
        alarms.append(report.failure)
    beat: dict[str, Any] = {
        'schema': SCHEMA,
        'at': _time(ended),
        'started_at': _time(started),
        'status': int(bool(alarms)),
        'alarm': alarms,
        'gateway': report.gateway,
        'checked': report.checked,
        'clock': report.clock,
        'sent': report.sent,
        'cancels_requested': report.cancelled,
    }
    if ledger is not None:
        beat['switch'] = ledger.switch().value
        beat['waiting'] = len(ledger.undecided())
        beat['unfinished'] = [item.instruction_id for item in ledger.unfinished()]
        beat['issues'] = [
            {
                'key': key,
                'kind': kind_of(key),
                'since': _time(issue.since),
                'text': describe_issue(key),
                'for_person': issue.for_person,
            }
            for key, issue in issues.items()
        ]
        beat['recent_alarms'] = [
            {'at': _time(at), 'text': describe_issue(key)}
            for at, key in ledger.raised_since(ended - _RECENT)
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_file(path, json.dumps(beat, indent=1))
    return int(bool(alarms))
