"""Instruction files and a configuration with invented values, for the tests of section 4.11."""

import json
from typing import Any
lazy from pathlib import Path

ACCOUNT = 'DU0000000'
CONFIG = """
mode = "paper"

[account]
id = "DU0000000"

[gateway]
host = "127.0.0.1"
port = 4002
client_id = 41
connect_seconds = 5
request_seconds = 10

[paths]
instructions = "inbox"
ledger = "state/instructions.sqlite"
locks = "locks"
results = "out/results.jsonl"
heartbeat = "out/heartbeat.json"
borrow_list = "lists/borrow.json"
restricted_list = "lists/restricted.json"

[limits]
per_order = "1000"
total = "2500"
positions = 3
"""


SYMBOL = 'FAKECO'
"""Invented, as every symbol here: no US stock has a symbol of six letters."""


def symbol(number: int) -> str:
    """Return one of 26 other invented symbols."""
    return f'FAKEX{"ABCDEFGHIJKLMNOPQRSTUVWXYZ"[number]}'


def values(instruction_id: str = 'a1', **changes: Any) -> dict[str, Any]:
    """Return a file's content: buy at an open, sell at a close two sessions later.

    2026-03-02 to 03-06 are regular sessions, all in Eastern Standard Time.
    """
    return {
        'schema': 1,
        'id': instruction_id,
        'symbol': SYMBOL,
        'primary_exchange': 'NYSE',
        'currency': 'USD',
        'shares': 10,
        'reference_price': '50.00',
        'reference_day': '2026-03-02',
        'max_notional': '900',
        'open': {
            'side': 'buy',
            'session': '2026-03-03',
            'auction': 'open',
            'not_before': '2026-03-03T09:00:00-05:00',
            'send_by': '2026-03-03T09:20:00-05:00',
        },
        'close': {
            'side': 'sell',
            'session': '2026-03-05',
            'auction': 'close',
            'send_by': '2026-03-05T15:30:00-05:00',
        },
        **changes,
    }


def raw(instruction_id: str = 'a1', **changes: Any) -> bytes:
    """Return a file's bytes."""
    return json.dumps(values(instruction_id, **changes)).encode()


def write(folder: Path, instruction_id: str = 'a1', **changes: Any) -> Path:
    """Write an instruction file into the folder the configuration names."""
    path = folder / 'inbox' / f'{instruction_id}.json'
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw(instruction_id, **changes))
    return path
