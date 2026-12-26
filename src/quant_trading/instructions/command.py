"""The `instructions` command (design section 4.11). This entry point handles dry runs.

A dry run does everything up to the point where an order would be sent: it
checks the files, applies the times and the limits, and keeps a ledger. It
opens no connection.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
lazy import argparse
lazy from collections.abc import Callable
lazy from pathlib import Path

from quant_trading.common.checks import show
from quant_trading.instructions.config import (
    InstructionConfig,
    check_paths,
    load_config,
)
from quant_trading.instructions.files import (
    MAX_BYTES,
    SUFFIX,
    Instruction,
    InstructionError,
    auction_time,
    check_calendar,
    read_instruction,
)
from quant_trading.instructions.store import (
    InstructionLedger,
    InstructionLedgerError,
    Kind,
    Offer,
    Purpose,
)
from quant_trading.run.config import ConfigError
from quant_trading.run.lock import RunLock, RunLockHeldError, lock_path
from quant_trading.run.report import eastern

INSTRUCTIONS = 'instructions'
_STOPPED = 1
_USAGE = 2

type Say = Callable[[str], None]
type Clock = Callable[[], datetime]


def command(arguments: argparse.Namespace, say: Say) -> tuple[int, str]:
    """Run the command; return its exit status and last line."""
    if not arguments.dry_run:
        return (
            _USAGE,
            'usage: use --dry-run here or python -m quant_trading.instructions for one paper command',
        )
    try:
        config = load_config(arguments.config)
        check_paths(arguments.config, config)
    except ConfigError as error:
        return _USAGE, f'usage: {error}'
    return dry_run(config, lambda: datetime.now(UTC), say)


def dry_run(config: InstructionConfig, clock: Clock, say: Say) -> tuple[int, str]:
    """Go through the instruction files once, under the account's run lock.

    The status is 1 when a file was refused or changed, so that whoever calls
    this every minute sees it for as long as the file is there. It is also 1
    when the clock is behind a moment the ledger has seen; the pass ends there.
    """
    if not config.instructions.is_dir():
        return _STOPPED, 'stopped: paths.instructions is not a folder'
    try:
        for folder in (config.locks, config.ledger.parent):
            folder.mkdir(parents=True, exist_ok=True)
        with (
            RunLock.acquire(lock_path(config.locks, config.account)),
            closing(
                InstructionLedger.open(
                    config.dry_run_ledger, config.account, Purpose.DRY_RUN
                )
            ) as ledger,
        ):
            return _Pass(config, ledger, clock, say).run()
    except RunLockHeldError:
        return _STOPPED, "stopped: another process holds the account's run lock"
    except (InstructionLedgerError, InstructionError) as error:
        return _STOPPED, f'stopped: {error}'
    except OSError as error:
        # Its text can hold a path, and the lock file is named after the account.
        return _STOPPED, f'stopped: {type(error).__name__}: {error.strerror}'
    except sqlite3.Error as error:
        return _STOPPED, f'stopped: the ledger cannot be used: {type(error).__name__}'


def load_instruction(path: Path) -> Instruction:
    """Read one named instruction and check its exchange sessions."""
    return _instruction(path.name, _read(path))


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


class _Pass:
    """One pass of a dry run over the folder and the ledger."""

    def __init__(
        self,
        config: InstructionConfig,
        ledger: InstructionLedger,
        clock: Clock,
        say: Say,
    ) -> None:
        self._config = config
        self._ledger = ledger
        self._clock = clock
        self._say = say
        self._problems = 0
        self._claims = 0

    def run(self) -> tuple[int, str]:
        self._now()
        offered = self._take_files()
        self._finish()
        self._decide(offered)
        line = (
            f'dry run: would send now: {self._claims}; waiting: '
            f'{len(self._ledger.undecided())}; positions: '
            f'{len(self._ledger.unfinished())}; files refused or changed: '
            f'{self._problems}; nothing was sent'
        )
        return int(self._problems > 0), line

    def _now(self) -> datetime:
        """Read the clock, and stop if it is behind what the ledger has seen."""
        now = self._clock()
        self._ledger.observe(now)
        return now

    def _take_files(self) -> set[str]:
        """Read the folder; return the ids whose file is there and unchanged.

        The rest of the pass goes by this reading: a file removed after it
        counts as there until the next pass.
        """
        offered: set[str] = set()
        for path in sorted(self._config.instructions.iterdir()):
            if path.suffix != SUFFIX or path.name.startswith('.'):
                continue
            raw = b''
            try:
                raw = _read(path)
                instruction = _instruction(path.name, raw)
            except InstructionError as error:
                self._refuse(path.name, raw, str(error))
                continue
            if self._offer(instruction, raw):
                offered.add(instruction.instruction_id)
        return offered

    def _refuse(self, name: str, raw: bytes, reason: str) -> None:
        self._problems += 1
        name = show(name)
        self._ledger.refuse(name, raw, reason, self._now())
        self._say(f'refused: {name}: {reason}')

    def _offer(self, instruction: Instruction, raw: bytes) -> bool:
        key = instruction.instruction_id
        match self._ledger.offer(instruction, raw, self._now()):
            case Offer.NEW:
                self._say(f'recorded: {key}: {describe(instruction)}')
            case Offer.KNOWN:
                pass
            case Offer.CHANGED:
                self._problems += 1
                self._say(f'changed: {key}: the recorded instruction stands')
                return False
        return True

    def _finish(self) -> None:
        """End the instructions whose closing auction has passed.

        A dry run has no fills; it takes every order as filled in its auction.
        """
        for instruction in self._ledger.unfinished():
            now = self._now()
            if now >= auction_time(instruction.closing):
                key = instruction.instruction_id
                self._ledger.finish(key, 'the closing auction has passed', now)
                self._say(f'finished: {key}: the closing auction has passed')

    def _decide(self, offered: set[str]) -> None:
        """Decide on every opening order that is due or too late."""
        for instruction in self._ledger.undecided():
            key, now = instruction.instruction_id, self._now()
            event = self._ledger.decide_opening(
                instruction, self._config.limits, now, offered=key in offered
            )
            if event is None:
                continue
            match event.kind:
                case Kind.CLAIMED:
                    self._claims += 1
                    self._say(f'would send: {key}: {describe(instruction)}')
                case Kind.EXPIRED:
                    late = eastern(instruction.opening.send_by)
                    self._say(f'expired: {key}: it had to be sent before {late}')
                case _:
                    self._say(f'skipped: {key}: {event.note}')
