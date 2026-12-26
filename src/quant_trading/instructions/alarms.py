"""What can be wrong, in fixed words (design section 4.11).

The heartbeat and the results name an alarm by its kind and what it is about,
an instruction id or a number. Nothing that a person or IB wrote goes into them.
An issue's key begins with `instruction/` or `system/`, so that no instruction
id can stand for something of the system.
"""

from enum import StrEnum

from quant_trading.instructions.records import Why


class Alarm(StrEnum):
    """What the program finds wrong."""

    # About one instruction, until evidence ends it.
    NOT_OPENED = 'not-opened'
    OPENING_UNCLEAR = 'opening-unclear'
    CANCEL_UNCONFIRMED = 'cancel-unconfirmed'
    POSITION = 'position'
    CLOSE_WAITS = 'close-waits'
    CLOSE_UNVERIFIED = 'close-unverified'
    # About the system, until evidence ends it.
    GATEWAY = 'gateway'
    RECORDS = 'records'
    CLOCK = 'clock'
    FOLDER = 'folder'
    FILE = 'file'
    LISTS = 'lists'
    RESULTS = 'results'
    STOPPED = 'stopped'
    # About the system, until a person acknowledges it.
    SESSION = 'session'
    STRANGER = 'stranger'
    STOCK = 'stock'
    UNREADABLE = 'unreadable-order'


TEXTS: dict[str, str] = {
    Alarm.NOT_OPENED: 'its opening order is due and could not be prepared',
    Alarm.OPENING_UNCLEAR: 'it is not proven what became of its opening order',
    Alarm.CANCEL_UNCONFIRMED: 'its opening order is to be cancelled, and no end is proven',
    Alarm.POSITION: 'the position in its stock is not what the confirmed fills leave',
    Alarm.CLOSE_WAITS: 'its closing order is due, and a condition for it is not met',
    Alarm.CLOSE_UNVERIFIED: 'its closing order is out and not verified at IB',
    Alarm.GATEWAY: 'IB could not be asked',
    Alarm.RECORDS: "not all of IB's records could be read",
    Alarm.CLOCK: 'the clock is behind a moment that was seen; nothing is sent',
    Alarm.FOLDER: 'the instruction folder cannot be read',
    Alarm.FILE: 'a file was refused, or changed after it was recorded',
    Alarm.LISTS: 'the borrow list cannot be used',
    Alarm.RESULTS: 'the results could not be written, or not all of them',
    Alarm.STOPPED: 'a pass stopped on an error',
    Alarm.SESSION: (
        'IB named another account, or the connection was lost; '
        'nothing is sent or cancelled until a person acknowledges it'
    ),
    Alarm.STRANGER: 'IB has an order with our prefix that the ledger does not know',
    Alarm.STOCK: 'an order or a position in a stock belongs to no instruction',
    Alarm.UNREADABLE: "an open order's stock cannot be read; nothing is sent",
    Why.OTHER_ORDER: 'left to a person: its stock has an open order that is not its own',
    Why.CONTRADICTION: "left to a person: IB's records of its orders contradict each other",
    Why.LATE_RECORD: 'left to a person: IB reported something new after its end',
    Why.STRANGE_ORDER: 'left to a person: a record with its reference is of another order',
    Why.NOT_SENT: 'left to a person: its closing order was not sent in time',
    Why.NOT_VERIFIED: 'left to a person: its closing order was not verified in time',
    Why.NOT_FILLED: 'left to a person: its closing order did not fill it all',
    Why.BY_PERSON: 'left to a person: a person sent a closing order',
}
_INSTRUCTION = 'instruction'
_SYSTEM = 'system'
SYSTEM = f'{_SYSTEM}/'
"""What the key of anything but an instruction's trouble starts with."""


def of_instruction(instruction_id: str, kind: Alarm | Why) -> str:
    """Return the key of something wrong with one instruction."""
    return f'{_INSTRUCTION}/{instruction_id}/{kind}'


def of_system(kind: Alarm, about: str | int = '') -> str:
    """Return the key of something wrong with anything else."""
    return f'{_SYSTEM}/{kind}/{about}'


def kind_of(key: str) -> str:
    """Return the kind in a key."""
    scope, first, second = key.split('/', 2)
    return second if scope == _INSTRUCTION else first


def is_about(key: str, instruction_id: str) -> bool:
    """Tell whether a key is about this instruction."""
    return key.startswith(f'{_INSTRUCTION}/{instruction_id}/')


def describe_issue(key: str) -> str:
    """Return an issue's text, made of fixed words and an id."""
    scope, first, second = key.split('/', 2)
    about, kind = (first, second) if scope == _INSTRUCTION else (second, first)
    return f'{about}: {TEXTS[kind]}' if about else TEXTS[kind]
