"""Take instruction files from their folder into the ledger (design section 4.11)."""

lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.common.checks import show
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


def take_files(
    folder: Path,
    ledger: InstructionLedger,
    now: Callable[[], datetime],
    say: Callable[[str], None],
) -> tuple[set[str], list[str]]:
    """Read the folder; return the ids whose file is there and unchanged, and the problems.

    The rest of the pass goes by this reading: a file removed after it counts
    as there until the next pass.
    """
    offered: set[str] = set()
    problems: list[str] = []
    for path in sorted(folder.iterdir()):
        if path.suffix != SUFFIX or path.name.startswith('.'):
            continue
        raw = b''
        try:
            raw = _read(path)
            instruction = _instruction(path.name, raw)
        except InstructionError as error:
            name = show(path.name)
            ledger.refuse(name, raw, str(error), now())
            problems.append(f'refused: {name}: {error}')
            say(problems[-1])
            continue
        key = instruction.instruction_id
        match ledger.offer(instruction, raw, now()):
            case Offer.NEW:
                say(f'recorded: {key}: {describe(instruction)}')
            case Offer.KNOWN:
                pass
            case Offer.CHANGED:
                problems.append(f'changed: {key}: the recorded instruction stands')
                say(problems[-1])
                continue
        offered.add(key)
    return offered, problems
