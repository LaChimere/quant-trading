"""Ask for the daily prices the results lack (design section 4.11)."""

import json
from datetime import timedelta
lazy from collections.abc import Callable, Iterable
lazy from datetime import datetime
lazy from decimal import Decimal

from quant_trading.broker.port import AccountMismatchError, BrokerError
from quant_trading.instruction_broker.port import SessionError
from quant_trading.instructions.files import EASTERN
from quant_trading.instructions.judge import SETTLED
from quant_trading.instructions.records import Kind
from quant_trading.instructions.timing import session_now, session_on
lazy from quant_trading.instruction_broker.port import InstructionBroker, Stock
lazy from quant_trading.instructions.files import Instruction
lazy from quant_trading.instructions.store import InstructionLedger

SOUGHT_EVERY = timedelta(minutes=10)
"""How often a missing price is asked for."""


def seek_prices(
    broker: InstructionBroker,
    ledger: InstructionLedger,
    instructions: Iterable[Instruction],
    stock: Callable[[Instruction], Stock],
    now: datetime,
) -> None:
    """Record the open and close of the days with fills, in the evening."""
    session = session_now(now)
    if session is None or now < session.closes + SETTLED:
        return
    for instruction in instructions:
        key = instruction.instruction_id
        asked = [e.at for e in ledger.events(key) if e.kind is Kind.SOUGHT]
        days = _days_without_price(ledger, key, now)
        if not days or (asked and asked[-1] <= now < asked[-1] + SOUGHT_EVERY):
            continue
        ledger.add_event(key, Kind.SOUGHT, '', now)
        try:
            bars = broker.history(stock(instruction), 'TRADES')
        except AccountMismatchError, SessionError:
            raise
        except BrokerError:
            # The next stock may do better; this one is asked for again later.
            continue
        for bar in bars:
            day = bar.day.isoformat()
            if day in days and _is_price(bar.open) and _is_price(bar.close):
                note = {'day': day, 'open': str(bar.open), 'close': str(bar.close)}
                ledger.add_event(key, Kind.PRICES, json.dumps(note), now)


def _days_without_price(ledger: InstructionLedger, key: str, now: datetime) -> set[str]:
    known = {
        json.loads(event.note)['day']
        for event in ledger.events(key)
        if event.kind is Kind.PRICES
    }
    days = {
        fill.at.astimezone(EASTERN).date()
        for order in ledger.orders(key)
        for fill in order.fills
    }
    return {
        day.isoformat()
        for day in days
        if (session := session_on(day)) and now >= session.closes + SETTLED
    } - known


def _is_price(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0
