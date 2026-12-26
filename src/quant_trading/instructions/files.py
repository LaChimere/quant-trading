"""Read an instruction file and check it against the exchange calendar (design section 4.11).

One JSON file holds one instruction: an opening order and the closing order
that ends its position. The writer gives it another name first and renames it
when it is whole, and never changes it afterwards. Whatever is not exactly of
the form below is refused; nothing is corrected or filled in.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, NoReturn, cast
from zoneinfo import ZoneInfo

from quant_trading.common.checks import EXACT, require_shares, show
from quant_trading.orders.planning import Side
from quant_trading.run.schedule import CalendarRangeError, exchange_sessions
lazy from quant_trading.run.schedule import Session

SCHEMA = 1
SUFFIX = '.json'
MAX_BYTES = 16_384
"""Many times the size of an instruction."""
PRIMARY_EXCHANGES = frozenset({'AMEX', 'ARCA', 'NASDAQ', 'NYSE'})
"""Listing exchanges, by IB's names."""
CURRENCY = 'USD'
OPENING_LEAD = timedelta(minutes=4)
"""An order for the opening auction is sent before 09:26 on a regular day."""
CLOSING_LEAD = timedelta(minutes=20)
"""An order for the closing auction is sent before 15:40, or 12:40 on an early close."""
EASTERN = ZoneInfo('America/New_York')

_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,30}[a-z0-9]')
_RULE_PREFIX = 'qt-'
"""The order references of the rule's batches start with this (section 4.1)."""
_SYMBOL = re.compile(r'[A-Z]{1,6}( [A-Z]{1,3})?')
_AMOUNT = re.compile(r'[0-9]{1,12}(\.[0-9]{1,6})?')
_DAY = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_MOMENT = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}'
)
_KEYS = frozenset(
    {
        'schema',
        'id',
        'symbol',
        'primary_exchange',
        'currency',
        'shares',
        'reference_price',
        'reference_day',
        'max_notional',
        'open',
        'close',
    }
)
_LEG_KEYS = frozenset({'side', 'session', 'auction', 'send_by'})


class InstructionError(ValueError):
    """An instruction file the program refuses; the message says why."""


class Auction(StrEnum):
    """The auction an order takes part in."""

    OPEN = 'open'
    CLOSE = 'close'


@dataclass(frozen=True, slots=True)
class Leg:
    """One of an instruction's two orders."""

    side: Side
    session: date
    auction: Auction
    send_by: datetime
    """The order is not sent for its auction at this moment or later."""


@dataclass(frozen=True, slots=True)
class Instruction:
    """One position to open and to close."""

    instruction_id: str
    symbol: str
    primary_exchange: str
    shares: int
    reference_price: Decimal
    """The price the limits are applied at."""
    reference_day: date
    max_notional: Decimal
    not_before: datetime
    """The opening order is not sent before this moment."""
    opening: Leg
    closing: Leg

    @property
    def value(self) -> Decimal:
        """Return the shares' value at the reference price."""
        return EXACT.multiply(self.reference_price, Decimal(self.shares))


def _refuse(message: str) -> NoReturn:
    raise InstructionError(message)


def _refuse_number(text: str) -> NoReturn:
    _refuse(f'{show(text)} is not a whole number; write prices and amounts as text')


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing a key given twice: Python would keep the last."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        _refuse('a key is given twice')
    return fields


def _object(name: str, value: object, keys: frozenset[str]) -> dict[str, object]:
    """Return a JSON object that has exactly the keys named."""
    if not isinstance(value, dict):
        _refuse(f'{name} must be an object')
    fields = cast('dict[str, object]', value)
    if missing := sorted(keys - fields.keys()):
        _refuse(f'{name} lacks {", ".join(missing)}')
    if unknown := sorted(fields.keys() - keys):
        _refuse(f'{name} has unknown keys: {show(", ".join(unknown))}')
    return fields


def _text(name: str, value: object, form: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not form.fullmatch(value):
        _refuse(f'{name} is not of the expected form: {show(value)}')
    return value


def _amount(name: str, value: object) -> Decimal:
    amount = Decimal(_text(name, value, _AMOUNT))
    if not amount:
        _refuse(f'{name} must be more than zero')
    return amount


def _day(name: str, value: object) -> date:
    text = _text(name, value, _DAY)
    try:
        return date.fromisoformat(text)
    except ValueError:
        _refuse(f'{name} is not a date: {show(text)}')


def _moment(name: str, value: object) -> datetime:
    """Return a time in UTC that New York's clock can show as well.

    At either end of the years Python knows, a change of zone overflows.
    """
    text = _text(name, value, _MOMENT)
    try:
        return datetime.fromisoformat(text).astimezone(EASTERN).astimezone(UTC)
    except ValueError, OverflowError:
        _refuse(f'{name} is not a time: {show(text)}')


def _leg(name: str, fields: dict[str, object]) -> Leg:
    side, auction = fields['side'], fields['auction']
    if side not in tuple(Side):
        _refuse(f'{name}.side must be buy or sell')
    if auction not in tuple(Auction):
        _refuse(f'{name}.auction must be open or close')
    return Leg(
        side=Side(side),
        session=_day(f'{name}.session', fields['session']),
        auction=Auction(auction),
        send_by=_moment(f'{name}.send_by', fields['send_by']),
    )


def _build(values: object) -> Instruction:
    fields = _object('the instruction', values, _KEYS)
    # True equals 1 in Python.
    if type(fields['schema']) is not int or fields['schema'] != SCHEMA:
        _refuse(f'schema must be {SCHEMA}')
    if fields['currency'] != CURRENCY:
        _refuse(f'currency must be {CURRENCY}')
    exchange = fields['primary_exchange']
    if not isinstance(exchange, str) or exchange not in PRIMARY_EXCHANGES:
        _refuse(
            f'primary_exchange must be one of {", ".join(sorted(PRIMARY_EXCHANGES))}'
        )
    try:
        shares = require_shares('shares', fields['shares'], minimum=1)
    except (TypeError, ValueError) as error:
        raise InstructionError(str(error)) from error
    opening = _object('open', fields['open'], _LEG_KEYS | {'not_before'})
    return Instruction(
        instruction_id=_text('id', fields['id'], _ID),
        symbol=_text('symbol', fields['symbol'], _SYMBOL),
        primary_exchange=exchange,
        shares=shares,
        reference_price=_amount('reference_price', fields['reference_price']),
        reference_day=_day('reference_day', fields['reference_day']),
        max_notional=_amount('max_notional', fields['max_notional']),
        not_before=_moment('open.not_before', opening['not_before']),
        opening=_leg('open', opening),
        closing=_leg('close', _object('close', fields['close'], _LEG_KEYS)),
    )


def _check(instruction: Instruction) -> None:
    """Check what the fields of one instruction say of each other."""
    opening, closing = instruction.opening, instruction.closing
    if instruction.instruction_id.startswith(_RULE_PREFIX):
        _refuse(f"id must not start with {_RULE_PREFIX}, as the rule's orders do")
    if opening.side == closing.side:
        _refuse('the closing order must be on the other side of the opening order')
    if instruction.value > instruction.max_notional:
        _refuse('shares at the reference price are worth more than max_notional')
    if instruction.reference_day >= opening.session:
        _refuse('reference_day must be before the opening session')
    in_order = (opening.session, opening.auction is Auction.CLOSE) < (
        closing.session,
        closing.auction is Auction.CLOSE,
    )
    if not in_order:
        _refuse('the closing auction must come after the opening one')
    if instruction.not_before >= opening.send_by:
        _refuse('open.not_before must be before open.send_by')
    # A day order sent on an earlier day would take part in that day's auction.
    for name, moment, session in (
        ('open.not_before', instruction.not_before, opening.session),
        ('open.send_by', opening.send_by, opening.session),
        ('close.send_by', closing.send_by, closing.session),
    ):
        if moment.astimezone(EASTERN).date() != session:
            _refuse(f"{name} must be on its session's day in Eastern time")


def read_instruction(raw: bytes) -> Instruction:
    """Read one instruction, or raise `InstructionError`.

    The exchange calendar is not asked; `check_calendar` does that.
    """
    try:
        values = json.loads(
            raw.decode('utf-8'),
            object_pairs_hook=_unique,
            parse_float=_refuse_number,
            parse_constant=_refuse_number,
        )
    except InstructionError:
        raise
    except (ValueError, RecursionError) as error:
        message = f'the file is not JSON ({type(error).__name__})'
        raise InstructionError(message) from error
    instruction = _build(values)
    _check(instruction)
    return instruction


def _sessions(first: date, last: date) -> dict[date, Session]:
    try:
        return {session.day: session for session in exchange_sessions(first, last)}
    except CalendarRangeError as error:
        raise InstructionError(str(error)) from error


def _auction_time(leg: Leg, session: Session) -> datetime:
    return session.opens if leg.auction is Auction.OPEN else session.closes


def auction_time(leg: Leg) -> datetime:
    """Return when an order's auction takes place."""
    return _auction_time(leg, _sessions(leg.session, leg.session)[leg.session])


def check_calendar(instruction: Instruction) -> None:
    """Refuse days without a session and orders whose time to be sent cannot work.

    The closing order is sent from the opening one's fills, so its time has to
    end after the opening auction.
    """
    sessions = _sessions(instruction.reference_day, instruction.closing.session)
    if instruction.reference_day not in sessions:
        _refuse('reference_day is not a session of the exchange')
    for name, leg in (('open', instruction.opening), ('close', instruction.closing)):
        session = sessions.get(leg.session)
        if session is None:
            _refuse(f'{name}.session is not a session of the exchange')
        lead = OPENING_LEAD if leg.auction is Auction.OPEN else CLOSING_LEAD
        cutoff = _auction_time(leg, session) - lead
        if leg.send_by > cutoff:
            _refuse(
                f'{name}.send_by is after the last moment for its auction, '
                f'{cutoff.astimezone(EASTERN):%H:%M} Eastern'
            )
    opening = instruction.opening
    if instruction.closing.send_by <= _auction_time(opening, sessions[opening.session]):
        _refuse('close.send_by must be after the opening auction')
