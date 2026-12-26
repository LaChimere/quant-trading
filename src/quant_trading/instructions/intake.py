"""Take instruction files from their folder into the ledger (design section 4.11)."""

import hashlib
import re
lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.instructions.files import (
    MAX_BYTES,
    SUFFIX,
    Instruction,
    InstructionError,
    check_calendar,
    read_instruction,
)
from quant_trading.instructions.store import Offer
lazy from quant_trading.instructions.store import InstructionLedger


def _read(path: Path) -> bytes:
    """Return a file's content, refusing what cannot be an instruction."""
    if path.is_symlink() or not path.is_file():
        message = 'it is not a regular file'
        raise InstructionError(message)
    try:
        with path.open('rb') as file:
            raw = file.read(MAX_BYTES + 1)
    except OSError as error:
        message = f'it cannot be read: {type(error).__name__}'
        raise InstructionError(message) from error
    if len(raw) > MAX_BYTES:
        message = f'it is larger than {MAX_BYTES} bytes'
        raise InstructionError(message)
    return raw


def _instruction(name: str, raw: bytes) -> Instruction:
    """Return the instruction in a file of this name and content."""
    instruction = read_instruction(raw)
    if name != f'{instruction.instruction_id}{SUFFIX}':
        message = 'its name is not its id'
        raise InstructionError(message)
    check_calendar(instruction)
    return instruction


def describe(instruction: Instruction) -> str:
    """Describe both orders in one line."""
    opening, closing = instruction.opening, instruction.closing
    return (
        f'{opening.side} {instruction.shares} {instruction.symbol} at the '
        f'{opening.auction} of {opening.session}, {closing.side} at the '
        f'{closing.auction} of {closing.session}'
    )


_PLAIN = re.compile(r'[a-z0-9-]{1,40}\.json')


def alias(kind: str, text: str) -> str:
    """Name something from outside without repeating it: it can hold anything."""
    return f'{kind} #{hashlib.sha256(text.encode(errors="replace")).hexdigest()[:8]}'


def clean(text: str, account: str) -> str:
    """Take the account id out of a text, whatever brought it there."""
    return re.sub(re.escape(account), '[account]', text, flags=re.IGNORECASE)


def names_account(text: str, account: str) -> bool:
    """Tell whether a text holds the account id, in capitals or not."""
    return account.casefold() in text.casefold()


def take_files(
    folder: Path,
    account: str,
    ledger: InstructionLedger,
    now: Callable[[], datetime],
    say: Callable[[str], None],
) -> tuple[set[str], dict[str, str]]:
    """Read the folder; return the ids whose file stands, and the problems by file name.

    The rest of the pass goes by this reading: a file removed after it counts
    as there until the next pass.
    """
    offered: set[str] = set()
    problems: dict[str, str] = {}
    for path in sorted(folder.iterdir()):
        if path.suffix != SUFFIX or path.name.startswith('.'):
            continue
        raw = b''
        try:
            raw = _read(path)
            instruction = _instruction(path.name, raw)
            if names_account(instruction.instruction_id, account):
                message = 'its id names the account'
                raise InstructionError(message)  # noqa: TRY301 - refused like any other
        except InstructionError as error:
            plain = _PLAIN.fullmatch(path.name) and not names_account(
                path.name, account
            )
            name = path.name if plain else alias('file', path.name)
            ledger.refuse(name, raw, str(error), now())
            problems[name] = str(error)
            say(f'refused: {name}: {error}')
            continue
        key = instruction.instruction_id
        match ledger.offer(instruction, raw, now()):
            case Offer.NEW:
                say(f'recorded: {key}: {describe(instruction)}')
            case Offer.KNOWN:
                pass
            case Offer.CHANGED:
                problems[path.name] = 'the recorded instruction stands'
                say(f'changed: {key}: the recorded instruction stands')
                continue
        offered.add(key)
    return offered, problems
