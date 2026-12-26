"""The command line: `run` and `settle` (design section 4.7), and the kill switch's.

`kill`, `cancel` and `clear` are in `quant_trading.run.kill_cli` (section 4.4).

`main` takes the function that builds the ports, so that
`quant_trading.__main__` hands over the real ones and a test's own command
hands over simulated ones. Nothing here chooses between them.
"""

import argparse
import contextlib
import io
import os
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Protocol, override
lazy from collections.abc import Sequence
lazy from datetime import datetime
lazy from typing import TextIO

from quant_trading.broker.port import BrokerError, PortClosedError
from quant_trading.common.checks import MAX_SHARES
from quant_trading.instructions import command as instructions
from quant_trading.ledger.store import Ledger, PaperJob
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run import kill_cli, paper, scheduled, status, waits
from quant_trading.run.adjust import Request, adjust
from quant_trading.run.config import (
    ConfigError,
    Mode,
    check_paths_are_private,
    load_config,
)
from quant_trading.run.lock import (
    RunLock,
    RunLockHeldError,
    RunLockLostError,
    lock_path,
)
from quant_trading.run.rebalance import (
    BY_SCHEDULE,
    Context,
    Ending,
    rebalance,
    settle_only,
)
from quant_trading.run.report import append_section, eastern
from quant_trading.run.resolve import OUTCOMES, Resolution, resolve
from quant_trading.run.schedule import Frequency, sessions_near
lazy from quant_trading.instructions.run import OpenBroker
lazy from quant_trading.run.config import Config
lazy from quant_trading.run.kill_cli import KillPortsFactory
lazy from quant_trading.run.rebalance import Ports

RUN = 'run'
SETTLE = 'settle'
RESOLVE = 'resolve'
ADJUST = 'adjust'
SCHEDULED = 'scheduled'
USAGE = 2
"""The exit status for wrong usage or configuration."""
_OWNER_ONLY = 0o077
_REPOSITORY = Path(__file__).resolve().parents[3]
"""The checkout this code runs from: src/quant_trading/run/cli.py is three folders down."""


_INTERRUPTED = {
    RUN: 'stopped: interrupted; the next run settles what was left',
    kill_cli.KILL: (
        'stopped: interrupted; the kill switch may be set and orders may still '
        'be working'
    ),
    kill_cli.CANCEL: 'stopped: interrupted; the order may still be working',
    kill_cli.CLEAR: 'stopped: interrupted; see whether the kill switch is still set',
    status.STATUS: 'stopped: interrupted; nothing was changed',
    SCHEDULED: (
        'stopped: interrupted; the attempt is recorded, and a later run '
        'settles what was left'
    ),
    instructions.INSTRUCTIONS: (
        'stopped: interrupted; the next pass looks at what was sent'
    ),
    ADJUST: (
        'stopped: interrupted; `status` shows whether the difference is still open'
    ),
}


class PortsNotBuiltError(RuntimeError):
    """A command needs a port that does not exist yet; the message says which."""


class PortsFactory(Protocol):
    """Build the ports for one command under one configuration."""

    def __call__(self, config: Config, command: str) -> Ports:
        """Return the ports, or raise `PortsNotBuiltError`."""
        ...


class StreamConsole:
    """The owner's terminal: lines to one stream, answers from another."""

    def __init__(self, stdin: TextIO, stdout: TextIO) -> None:
        self._stdin = stdin
        self._stdout = stdout

    @property
    def stdout(self) -> TextIO:
        """Return the stream the lines go to."""
        return self._stdout

    def say(self, line: str) -> None:
        """Show one line; a screen that is gone stops nothing.

        The kill switch reports while it cancels. A closed pipe or a closed
        stream must not keep it from cancelling, so the line is dropped.
        """
        with contextlib.suppress(OSError, ValueError):
            print(line, file=self._stdout, flush=True)

    def ask(self, question: str) -> str:
        """Show a question and return one line of answer; empty at the end of input.

        The line is ended also when the wait is interrupted, so that whatever
        is shown next starts a line of its own.
        """
        try:
            print(question, end='', file=self._stdout, flush=True)
            return self._stdin.readline()
        finally:
            print(file=self._stdout, flush=True)


def _manual_target(text: str) -> tuple[int, int]:
    """Read one `<contract id>=<shares>` argument."""
    contract, separator, shares = text.partition('=')
    if not (separator and contract.isascii() and contract.isdigit()):
        message = f'{text!r} is not <contract id>=<shares>'
        raise argparse.ArgumentTypeError(message)
    if not (shares.isascii() and shares.isdigit()) or int(shares) > MAX_SHARES:
        message = f'{text!r} does not name a whole number of shares'
        raise argparse.ArgumentTypeError(message)
    return int(contract), int(shares)


def _reason(text: str) -> str:
    """Read the reason for a clearing, which must say something."""
    if not text.strip():
        message = 'the reason must not be empty'
        raise argparse.ArgumentTypeError(message)
    return text


class _Once(argparse.Action):
    """Reject ambiguous single-event arguments before opening the ledger."""

    @override
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f'{option_string} may be supplied only once')
        setattr(namespace, self.dest, values)


def _paper_arguments(command: argparse.ArgumentParser, name: str) -> None:
    if name == paper.BACKFILL:
        command.add_argument(
            '--since', type=date.fromisoformat, required=True, help='launch session'
        )
        command.add_argument(
            '--flex',
            type=Path,
            nargs='+',
            help='local XML files or directories instead of the configured Activity query',
        )
    if name == paper.CAP:
        command.add_argument(
            '--effective', type=date.fromisoformat, required=True, action=_Once
        )
        command.add_argument(
            '--replace', type=date.fromisoformat, action=_Once, metavar='OLD-DATE'
        )
        command.add_argument('--reason', type=_reason, action=_Once)
    if name == paper.FORMAL:
        command.add_argument('--reason', type=_reason, required=True, action=_Once)
    if name == paper.CONFIRM:
        command.add_argument(
            '--day', type=date.fromisoformat, required=True, action=_Once
        )
        command.add_argument('--reason', type=_reason, required=True, action=_Once)
        command.add_argument(
            '--replace', type=_difference, action=_Once, metavar='CONFIRMATION-ID'
        )
        kind = command.add_mutually_exclusive_group(required=True)
        kind.add_argument('--adjustment', type=_difference, action=_Once)
        kind.add_argument('--statement', type=Path, action=_Once)
        kind.add_argument('--refund', type=_difference, action=_Once, metavar='NUMBER')
        command.add_argument('--withholding', action=_Once, metavar='YYYY-MM-DD/NUMBER')
        command.add_argument(
            '--cash-change',
            action=_Once,
            help='signed USD impact of an adjustment (default 0)',
        )
    if name == paper.READINESS:
        command.add_argument(
            '--treasury', help='configured symbol of the short Treasury ETF'
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m quant_trading')
    commands = parser.add_subparsers(dest='command', required=True)
    for name, description in (
        (paper.BACKFILL, 'import Activity Flex reports from the service or local XML'),
        (paper.CONFIRM, 'confirm one paper position adjustment or revised statement'),
        (paper.CAP, 'date a change of the configured paper capital limit'),
        (
            paper.FORMAL,
            'register this configuration as the formal one the four weeks count for',
        ),
        (paper.REPLAY, 'compare actual and model NAV since paper launch'),
        (
            paper.READINESS,
            'show evidence for the five paper checks before live trading',
        ),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument('--config', type=Path, required=True)
        _paper_arguments(command, name)
    for name, summary in (
        (RUN, 'settle what earlier runs left, then prepare and send a rebalance'),
        (SETTLE, 'only settle what earlier runs left'),
        (RESOLVE, 'record how an order ended that IB cannot settle'),
        (ADJUST, 'record an adjustment event and close the differences it explains'),
    ):
        command = commands.add_parser(name, help=summary)
        command.add_argument('--config', required=True, type=Path)
        if name == RUN:
            command.add_argument(
                '--manual-target',
                action='append',
                type=_manual_target,
                metavar='<contract id>=<shares>',
                help="replace the rule's target with the owner's (O7)",
            )
        if name == RESOLVE:
            _resolve_arguments(command)
        if name == ADJUST:
            _adjust_arguments(command)
    timed = commands.add_parser(
        SCHEDULED,
        help='start settle or run when it is due; a timer calls this every few minutes',
    )
    timed.add_argument('--config', required=True, type=Path)
    timed.add_argument(
        '--launchd',
        action='store_true',
        help='print the launchd agent that calls this, and start nothing',
    )
    shown = commands.add_parser(
        status.STATUS, help='show what the ledger and the run lock say of the account'
    )
    shown.add_argument('--config', required=True, type=Path)
    outside = commands.add_parser(
        instructions.INSTRUCTIONS,
        help='carry out instruction files on the paper account, one pass at a time',
    )
    _instruction_arguments(outside)
    for name, summary in (
        (kill_cli.KILL, 'set the kill switch, end a run and cancel the program orders'),
        (kill_cli.CANCEL, 'cancel one order of the program'),
        (kill_cli.CLEAR, 'clear the kill switch when nothing of the program is open'),
    ):
        command = commands.add_parser(name, help=summary)
        command.add_argument('--config', required=True, type=Path)
        if name == kill_cli.CANCEL:
            command.add_argument('--order', required=True, metavar='<client order id>')
        else:
            command.add_argument(
                '--reason',
                required=name == kill_cli.CLEAR,
                default='',
                type=_reason if name == kill_cli.CLEAR else str,
                help='kept in the ledger with the kill switch',
            )
    return parser


def _instruction_arguments(command: argparse.ArgumentParser) -> None:
    """Add the options of the paper instructions; at most one of them is given."""
    command.add_argument('--config', required=True, type=Path)
    for option, summary in (
        ('--dry-run', 'check the files and keep a ledger, without a connection to IB'),
        ('--first-run', 'create the ledger for sending, and make a pass'),
        ('--halt', 'open nothing more and cancel openings; closing orders stay'),
        ('--flatten', 'cancel every order of the instructions and close at the market'),
        ('--resume', 'end --halt or --flatten, and make a pass'),
        ('--reset-clock', 'count the clock from now on, after it once ran ahead'),
        ('--acknowledge', 'end the alarms that only a person can end'),
    ):
        command.add_argument(option, action='store_true', help=summary)
    command.add_argument(
        '--settle',
        metavar='<order reference>',
        help='record that an order is over, as somebody saw at IB',
    )
    command.add_argument(
        '--filled',
        type=_shares,
        metavar='<shares>',
        help='with --settle: all shares the order filled',
    )
    command.add_argument(
        '--finish',
        metavar='<instruction id>',
        help='record that nothing of an instruction is left at IB',
    )
    command.add_argument(
        '--reason', default='', help='why; kept in the ledger with what a person says'
    )


def _resolve_arguments(command: argparse.ArgumentParser) -> None:
    """Add what the owner says of one order: its id, outcome, shares and evidence."""
    command.add_argument('--order', required=True, metavar='<client order id>')
    command.add_argument(
        '--state', required=True, choices=[state.value for state in OUTCOMES]
    )
    command.add_argument(
        '--filled',
        required=True,
        type=_shares,
        metavar='<shares>',
        help='all shares the order filled',
    )
    command.add_argument(
        '--evidence',
        required=True,
        metavar='<text>',
        help='where the owner saw it; it is stored with the order',
    )


def _adjust_arguments(command: argparse.ArgumentParser) -> None:
    """Add what the owner says happened: its kind, evidence, changes and differences."""
    command.add_argument(
        '--day',
        type=date.fromisoformat,
        action=_Once,
        help='event session in Eastern time',
    )
    command.add_argument(
        '--kind',
        required=True,
        metavar='<text>',
        help='what happened, such as an opening position, a manual trade or a split',
    )
    command.add_argument(
        '--evidence',
        required=True,
        metavar='<text>',
        help='where the owner saw it; it is stored with the event',
    )
    command.add_argument(
        '--change',
        action='append',
        default=[],
        type=_change,
        metavar='<contract id>=<+shares or -shares>',
        help='a change in the shares the ledger counts for one instrument',
    )
    command.add_argument(
        '--closes',
        action='append',
        default=[],
        type=_difference,
        metavar='<difference number>',
        help='an open difference this explains, as `status` numbers it',
    )


def _change(text: str) -> tuple[int, int]:
    """Read one `<contract id>=<signed shares>` argument; the sign is required."""
    contract, separator, shares = text.partition('=')
    digits = shares[1:]
    if not (
        separator
        and contract.isascii()
        and contract.isdigit()
        and shares[:1] in ('+', '-')
        and digits.isascii()
        and digits.isdigit()
        and 0 < int(digits) <= MAX_SHARES
    ):
        message = f'{text!r} is not <contract id>=<+shares or -shares>'
        raise argparse.ArgumentTypeError(message)
    return int(contract), int(digits) if shares[0] == '+' else -int(digits)


def _difference(text: str) -> int:
    """Read the number of a difference."""
    if not (text.isascii() and text.isdigit() and 0 < int(text) <= MAX_SHARES):
        message = f'{text!r} is not the number of a difference'
        raise argparse.ArgumentTypeError(message)
    return int(text)


def _shares(text: str) -> int:
    """Read a whole number of shares."""
    if not (text.isascii() and text.isdigit()) or int(text) > MAX_SHARES:
        message = f'{text!r} is not a whole number of shares'
        raise argparse.ArgumentTypeError(message)
    return int(text)


_ONE_MANUAL_TARGET = (
    '--manual-target may be given once: a batch that sells one instrument and '
    'buys another can borrow when only the buy fills'
)


def _manual(pairs: list[tuple[int, int]] | None) -> dict[int, int] | None:
    """Return the manual targets per contract id, refusing one named twice."""
    if pairs is None:
        return None
    manual = dict(pairs)
    if len(manual) != len(pairs):
        message = '--manual-target names one contract id twice'
        raise ConfigError(message)
    return manual


def _open_ledger(path: Path) -> Ledger:
    """Open the ledger file, creating it the first time."""
    if path.exists():
        return Ledger.open(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return Ledger.create(path)


def _failure(error: Exception) -> str:
    """Describe a failure in one line that holds no path, and so no account id."""
    if isinstance(error, OSError):
        return f'{type(error).__name__}: {error.strerror or "no detail"}'
    if isinstance(error, sqlite3.Error | subprocess.TimeoutExpired):
        return type(error).__name__
    return str(error)


_FAILURES = (
    BrokerError,
    RunLockLostError,
    ValueError,
    OSError,
    sqlite3.Error,
    subprocess.TimeoutExpired,
)


def _under_lock(
    config: Config,
    ports: Ports,
    console: StreamConsole,
    lock: RunLock,
    arguments: argparse.Namespace,
    *,
    attempt: scheduled.Attempts | None = None,
) -> Ending:
    """Open the ledger and run the command; the caller holds the run lock.

    Data seen to be late stays on the ending, whatever failed after it.
    """
    try:
        ledger = _open_ledger(config.paths.ledger)
    except (ValueError, OSError, sqlite3.Error) as error:
        # The ledger's own message names the file, and its path is not shown.
        kind = _failure(error) if isinstance(error, OSError) else type(error).__name__
        return Ending(1, f'stopped: the ledger cannot be opened: {kind}')
    try:
        context = Context(config, ports, ledger, lock, console, attempt)
        ending = _run_command(context, arguments)
        return replace(
            ending,
            late_data=context.observed.late_data,
            port_closed='' if context.observed.connected else ending.port_closed,
        )
    finally:
        ledger.close()


def _run_command(context: Context, arguments: argparse.Namespace) -> Ending:
    """Run one command that needs the ledger and turn a failure into its ending."""
    try:
        if arguments.command == SETTLE:
            return settle_only(context)
        if arguments.command == RESOLVE:
            return resolve(
                context,
                Resolution(
                    arguments.order,
                    OrderState(arguments.state),
                    arguments.filled,
                    arguments.evidence,
                ),
            )
        if arguments.command == ADJUST:
            return adjust(
                context,
                Request(
                    arguments.kind,
                    arguments.evidence,
                    tuple(arguments.change),
                    tuple(arguments.closes),
                    arguments.day,
                ),
            )
        return rebalance(context, _manual(arguments.manual_target))
    except ConfigError as error:
        return Ending(USAGE, f'usage: {error}')
    except PortClosedError as error:
        return Ending(1, f'stopped: {error}', port_closed=error.reason)
    except _FAILURES as error:
        return Ending(1, f'stopped: {_failure(error)}')


def _command(
    arguments: argparse.Namespace,
    build_ports: PortsFactory,
    build_kill_ports: KillPortsFactory,
    console: StreamConsole,
    open_broker: OpenBroker | None,
) -> Ending:
    """Load the configuration, take the run lock and run the command."""
    if arguments.command in paper.COMMANDS:
        return Ending(*paper.command(arguments))
    if arguments.command == status.STATUS:
        # It reads the ledger and asks who holds the lock; it needs no port.
        return Ending(*status.command(arguments, console))
    if arguments.command == instructions.INSTRUCTIONS:
        # It has a configuration and a ledger of its own (section 4.11).
        return Ending(*instructions.command(arguments, console.say, open_broker))
    if arguments.command in kill_cli.COMMANDS:
        # These read the configuration and take the run lock themselves:
        # `kill` ends the run that holds the lock, and waits for nothing.
        return Ending(*kill_cli.command(arguments, build_kill_ports, console))
    if arguments.command == SCHEDULED:
        return _scheduled(arguments, build_ports, console)
    try:
        config = load_config(arguments.config)
        check_paths_are_private(arguments.config, config)
        ports = build_ports(config, arguments.command)
    except (ConfigError, PortsNotBuiltError) as error:
        return Ending(USAGE, f'usage: {error}')
    return _locked(config, ports, console, arguments)


def _locked(
    config: Config,
    ports: Ports,
    console: StreamConsole,
    arguments: argparse.Namespace,
    *,
    attempt: scheduled.Attempts | None = None,
) -> Ending:
    """Take the run lock and run the command under it."""
    try:
        for folder in (
            config.paths.locks,
            config.paths.snapshots,
            config.paths.reports,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        lock = RunLock.acquire(lock_path(config.paths.locks, config.account))
    except RunLockHeldError as error:
        holder = 'another process' if error.pid is None else f'process {error.pid}'
        return Ending(1, f"stopped: {holder} holds the account's run lock")
    except OSError as error:
        return Ending(
            1,
            "stopped: a folder of the configuration or the run lock's file cannot "
            f'be used: {_failure(error)}',
        )
    try:
        return _under_lock(config, ports, console, lock, arguments, attempt=attempt)
    finally:
        lock.release()


def _scheduled(
    arguments: argparse.Namespace,
    build_ports: PortsFactory,
    console: StreamConsole,
) -> Ending:
    """Start `settle` or `run` when one is due, unattended, on a paper account.

    A tick with nothing to start shows nothing, so the log holds only what
    was started. One tick at a time holds the account's tick lock, from
    reading the attempts file to writing it; another tick that finds it held
    starts nothing.
    """
    try:
        config = _paper_config(arguments.config)
        if arguments.launchd:
            return _launch_agent(arguments.config, config)
        ports = build_ports(config, RUN)
    except (ConfigError, PortsNotBuiltError) as error:
        return Ending(USAGE, f'usage: {error}')
    now = ports.clock.now()
    if _due(config, now) is None and not _waits(config, console).needs_a_tick(now):
        return Ending(0, '')
    locks = config.paths.locks
    try:
        locks.mkdir(parents=True, exist_ok=True)
        tick = RunLock.acquire(scheduled.tick_lock_path(locks, config.account))
    except RunLockHeldError:
        return Ending(0, '')
    except OSError as error:
        return Ending(1, f'stopped: {eastern(now)}: {_failure(error)}')
    try:
        return _tick(config, ports, console)
    finally:
        tick.release()


def _due(config: Config, now: datetime) -> scheduled.Due | None:
    """Return the job due at `now` for this configuration.

    With a reserve instrument `run` is due after every session: the ledger
    says whether a follow-up batch is, and only the run opens it.
    """
    strategy = config.strategy
    return scheduled.due_job(
        now,
        sessions_near(now),
        frequency=Frequency.DAILY if strategy.reserve else strategy.frequency,
        cutoff_lead=config.timing.cutoff_lead,
    )


def _attempts(config: Config, path: Path) -> dict[scheduled.Job, scheduled.Attempts]:
    """Read what was started before.

    An earlier version kept the file with the locks; that one is moved here.
    When neither is there although the schedule has worked with this ledger,
    a folder was changed and the file left behind. Starting afresh would
    forget a retry that waits for a dividend, so the tick stops.
    """
    former = scheduled.former_attempts_path(config.paths.locks, config.account)
    if path.is_symlink() or path.exists():
        return scheduled.read_attempts(path)
    if former.is_symlink() or former.exists():
        attempts = scheduled.read_attempts(former)
        path.parent.mkdir(parents=True, exist_ok=True)
        scheduled.write_attempts(path, attempts)
        former.unlink()
        return attempts
    if _was_scheduled(config):
        message = (
            'the state of the schedule is not beside the ledger, although the '
            'schedule has worked with it; paths.locks or paths.ledger was changed. '
            'Move <account>.scheduled.json from the former locks folder to the present '
            'one, or <ledger>.<account>.scheduled.json to beside the ledger. If it is '
            'lost, see that no order is open and write {} into a new one beside the ledger'
        )
        raise scheduled.AttemptsFileError(message)
    return {}


def _was_scheduled(config: Config) -> bool:
    """Tell whether a tick has started a job with this ledger."""
    if not config.paths.ledger.exists():
        return False
    try:
        with (
            contextlib.closing(Ledger.open_read_only(config.paths.ledger)) as ledger,
            ledger.snapshot(),
        ):
            return bool(ledger.paper_jobs(config.account)) or any(
                BY_SCHEDULE in event.note
                for state in BatchState
                for batch in ledger.batches(config.account, state)
                for event in ledger.batch_events(batch.batch_id)
            )
    except ValueError, sqlite3.Error:
        # The job itself says what is wrong with the ledger.
        return False


def _waits(config: Config, console: StreamConsole) -> waits.WaitRecord:
    """Return the record of the account's waits for the Gateway."""
    path = scheduled.waits_path(config.paths.ledger, config.account)
    return waits.WaitRecord(path, console.say)


def _tick(config: Config, ports: Ports, console: StreamConsole) -> Ending:
    """Start the due job, if any; the caller holds the tick lock.

    What an earlier closed port made the schedule miss is said first and goes
    into the ledger last, so that this holds back no job.
    """
    record = _waits(config, console)
    missed = _say_missed(record, ports.clock.now(), console)
    ending = _start_due(config, ports, console, record)
    _record_misses(config, console, record, known=not missed)
    return replace(ending, status=1) if missed and not ending.status else ending


def _say_missed(
    record: waits.WaitRecord, now: datetime, console: StreamConsole
) -> bool:
    """End the waits whose last moment has passed; tell whether there were any."""
    missed = record.expire(now)
    for wait in missed:
        console.say(waits.missed_text(wait))
    return bool(missed)


def _start_due(
    config: Config, ports: Ports, console: StreamConsole, record: waits.WaitRecord
) -> Ending:
    """Start the due job if the attempts file allows it and the port is open.

    The attempt is recorded before the job starts, so a tick that crashes
    counts as one, and again with its end time once it ends. While the
    Gateway's port is closed nothing is started and no attempt is used.
    """
    path = scheduled.attempts_path(config.paths.ledger, config.account)
    now = ports.clock.now()
    try:
        # Asked again under the lock: the moment may have moved on.
        due = _due(config, now)
        if due is None:
            return Ending(0, '')
        attempts = _attempts(config, path)
        margin = config.timing.send_margin
        if not scheduled.should_start(attempts, due, now, send_margin=margin):
            return Ending(0, '')
        record.warn()
        if now < due.login_by(margin):
            looked, reason = now, ports.broker.closed_port()
            now = ports.clock.now()
            if reason:
                return _wait(config, console, record, (due, looked, now, reason))
            if _due(config, now) != due or not scheduled.should_start(
                attempts, due, now, send_margin=margin
            ):
                # The look took the rest of the time, as when the Mac slept in it.
                return Ending(int(_say_missed(record, now, console)), '')
            record.opened(now)
        # Later the connection itself is the look: another would cost the
        # time in which the job can still be done.
        before = attempts.get(due.job)
        attempt = scheduled.next_attempt(before, due, now)
        attempts[due.job] = attempt.start_record()
        path.parent.mkdir(parents=True, exist_ok=True)
        scheduled.write_attempts(path, attempts)
    except (scheduled.AttemptsFileError, OSError) as error:
        return Ending(1, f'stopped: {eastern(now)}: {_failure(error)}')
    console.say(
        f'scheduled: {eastern(now)}: {due.job} for {due.day}, '
        f'attempt {attempt.count} of {scheduled.MAX_ATTEMPTS}'
    )
    ending = _run_job(config, ports, console, (due, attempts, attempt))
    if not ending.port_closed:
        record.opened(now)
        return _keep_attempt(config, ports, console, (due, attempts, attempt), ending)
    # The connection got no further than the port: nothing was begun.
    attempts.pop(due.job)
    if before is not None:
        attempts[due.job] = before
    try:
        scheduled.write_attempts(path, attempts)
    except OSError as error:
        return Ending(
            1, f'stopped: the attempts file was not updated: {_failure(error)}'
        )
    console.say(f'the port of the Gateway {ending.port_closed}; no attempt is used')
    look = due, now, ports.clock.now(), ending.port_closed
    return _wait(config, console, record, look)


type _Started = tuple[
    scheduled.Due, dict[scheduled.Job, scheduled.Attempts], scheduled.Attempts
]


def _run_job(
    config: Config, ports: Ports, console: StreamConsole, started: _Started
) -> Ending:
    """Run a job whose attempt is recorded."""
    due, attempts, attempt = started
    # Nobody answers: an unattended run asks nothing (Context.unattended).
    quiet = StreamConsole(io.StringIO(''), console.stdout)
    job = argparse.Namespace(command=due.job.value, manual_target=None)
    try:
        return _locked(config, ports, quiet, job, attempt=attempt)
    except BaseException:
        # Interrupted (SIGINT): the gap to a retry counts from now. A SIGTERM,
        # such as from `kill` or `launchctl bootout`, ends the process without
        # this, and the gap counts from the attempt's start.
        attempts[due.job] = replace(attempts[due.job], last=ports.clock.now())
        path = scheduled.attempts_path(config.paths.ledger, config.account)
        with contextlib.suppress(Exception):
            scheduled.write_attempts(path, attempts)
        raise


def _keep_attempt(
    config: Config,
    ports: Ports,
    console: StreamConsole,
    started: _Started,
    ending: Ending,
) -> Ending:
    """Record how an attempt ended, for the next ticks and for the paper checks."""
    due, attempts, attempt = started
    ended, note = _finish_attempt(config, due, attempt, ending, ports.clock.now())
    attempts[due.job] = ended
    try:
        scheduled.write_attempts(
            scheduled.attempts_path(config.paths.ledger, config.account), attempts
        )
    except OSError as error:
        return Ending(
            1,
            f'{ending.line}; stopped: the attempts file was not updated, so a '
            f'later tick may start {due.job} again: {_failure(error)}',
        )
    evidence = PaperJob(
        due.job,
        due.day,
        attempt.last,
        ended.last,
        ended.done and (due.job is scheduled.Job.SETTLE or ending.evaluated),
        ending.late_data,
        config.trading_hash,
    )
    _record_evidence(config, console, evidence)
    if evidence.job == scheduled.Job.SETTLE and evidence.succeeded:
        paper.daily_prices(config, ports, console, evidence.day)
        if config.activity_query_id is not None:
            console.say(paper.after_settlement(config, evidence.finished))
    if note:
        console.say(note)
        if ending.check_report:
            append_section(ending.check_report, 'Scheduled run', [note])
    return ending


def _wait(
    config: Config,
    console: StreamConsole,
    record: waits.WaitRecord,
    look: tuple[scheduled.Due, datetime, datetime, str],
) -> Ending:
    """Record a look that found the port closed, and say so the first time."""
    due, began, ended, reason = look
    path = scheduled.attempts_path(config.paths.ledger, config.account)
    if not path.exists():
        # A miss goes into the ledger, and a ledger the schedule has worked
        # with is not taken without this file.
        path.parent.mkdir(parents=True, exist_ok=True)
        scheduled.write_attempts(path, {})
    login_by = due.login_by(config.timing.send_margin)
    wait = waits.Wait(
        due.job,
        due.day,
        began,
        max(began, min(ended, due.latest)),
        login_by,
        due.latest,
        reason,
        config.trading_hash,
    )
    first = record.closed(wait)
    if _say_missed(record, ended, console):
        return Ending(1, '')
    if not first:
        return Ending(0, '')
    advice = (
        f'log in before {eastern(login_by)}'
        if ended < login_by
        else 'a login may come too late by now'
    )
    return Ending(
        0,
        f'waiting: {eastern(began)}: {wait.name}: the port of the Gateway {reason}; '
        f'{advice}; the job has to be done before {eastern(due.latest)}; no attempt '
        'is used',
    )


def _record_misses(
    config: Config, console: StreamConsole, record: waits.WaitRecord, *, known: bool
) -> None:
    """Give the ledger a failed job for every miss it does not hold yet.

    The paper checks then see a miss and not a gap. A ledger that does not
    exist yet, or that is busy, is asked again by the next tick; `known` keeps
    the log from saying so every five minutes.
    """
    if not config.paths.ledger.exists():
        return
    for wait in record.unrecorded():
        evidence = PaperJob(
            wait.job,
            wait.day,
            wait.since,
            wait.latest,
            succeeded=False,
            delayed=False,
            config_hash=wait.settings,
        )
        if _record_evidence(config, console, evidence, quiet=known):
            record.recorded(wait)


def _record_evidence(
    config: Config,
    console: StreamConsole,
    evidence: PaperJob,
    *,
    quiet: bool = False,
) -> bool:
    """Persist a job; tell whether the ledger holds it, now or already.

    An old ledger is upgraded only by the holder of the account's run lock.
    The outcome of a tick that another command kept from the account is still
    recorded in a ledger that needs no upgrade.
    """
    try:
        lock = RunLock.acquire(lock_path(config.paths.locks, config.account))
    except RunLockHeldError, OSError:
        lock = None
    try:
        with contextlib.closing(Ledger.open(config.paths.ledger)) as ledger:
            backup = (
                paper.backup_path(config, ledger.version(), lock)
                if lock is not None and config.activity_query_id is not None
                else None
            )
            if any(
                (job.job, job.day, job.started)
                == (evidence.job, evidence.day, evidence.started)
                for job in ledger.paper_jobs(config.account)
            ):
                return True
            ledger.record_paper_job(config.account, evidence, backup=backup)
            if backup:
                console.say(
                    f'paper evidence: backup suffix {backup.name.removeprefix(config.paths.ledger.name)}'
                )
    except OSError, ValueError, sqlite3.Error:
        if not quiet:
            console.say('paper evidence: job outcome unavailable')
        return False
    finally:
        if lock is not None:
            lock.release()
    return True


def _finish_attempt(
    config: Config,
    due: scheduled.Due,
    attempt: scheduled.Attempts,
    ending: Ending,
    finished: datetime,
) -> tuple[scheduled.Attempts, str]:
    """Keep the evidence required on the next retry and describe its timing."""
    ended = replace(attempt, last=finished, done=ending.status == 0)
    note = ''
    if ending.status == 0 or attempt.count == scheduled.MAX_ATTEMPTS:
        ended = replace(ended, pending=None)
        if (attempt.pending or ending.missing_dividends) and ending.check_report:
            note = 'Dividend retry stopped by data checks. No attempts remain.'
    elif ending.missing_dividends and due.window:
        window = due.window
        ended = ended.failed_dividend_check(window, ending.missing_dividends)
        retry = ended.retry_at(window)
        note = f'Yahoo lacks the evaluation-day dividend. Earliest retry: {eastern(retry)}.'
        if retry >= window.cutoff - config.timing.send_margin:
            note = 'Yahoo lacks the evaluation-day dividend. No time remains before the send margin.'
    return ended, note


def _paper_config(path: Path) -> Config:
    """Load a configuration that may be scheduled: a paper account's."""
    config = load_config(path)
    check_paths_are_private(path, config, scheduled=True)
    if config.mode is not Mode.PAPER:
        message = 'only a paper account is scheduled; the owner runs a live one'
        raise ConfigError(message)
    return config


def _launch_agent(config_file: Path, config: Config) -> Ending:
    """Print the launchd agent for this configuration; start nothing."""
    uv = shutil.which('uv')
    if uv is None:
        message = 'uv is not on the PATH, and the agent starts the tick with it'
        raise ConfigError(message)
    project = Path.cwd().absolute()
    if project.resolve() != _REPOSITORY:
        message = (
            'run it from the root of the repository whose code it runs, which '
            'holds .env'
        )
        raise ConfigError(message)
    # Not resolved: Homebrew's link stays put when an upgrade moves the target.
    agent = scheduled.Agent(
        uv=Path(uv).absolute(),
        project=project,
        config=config_file.resolve(),
        account=config.account,
        log=(config.paths.reports / 'scheduled.log').resolve(),
    )
    try:
        text = scheduled.launch_agent(agent).decode()
    except ValueError as error:
        raise ConfigError(str(error)) from error
    # launchd makes the log file but not its folder.
    config.paths.reports.mkdir(parents=True, exist_ok=True)
    return Ending(0, text.rstrip('\n'))


def main(
    argv: Sequence[str],
    build_ports: PortsFactory,
    build_kill_ports: KillPortsFactory,
    *,
    stdin: TextIO,
    stdout: TextIO,
    several_manual_targets: bool = False,
    open_broker: OpenBroker | None = None,
) -> int:
    """Run one command and return its exit status.

    A manual batch names one instrument (owner, 2026-12-13): with a sell and
    a buy in one batch, the buy can fill while the sell that pays for it does
    not (design section 8.4). `several_manual_targets` lifts that for the
    end-to-end tests, which have no other way to a batch of two orders.
    `open_broker` opens a session for the paper instructions (section 4.11).

    0 for sent, for nothing to do and for a run that only settled; 1 for
    stopped by a check, a failure, a rejection, an order still resting or the
    kill switch; 2 for wrong usage or configuration. The paper instructions also
    end with 3, when another process has the account, and with 4, when an alarm
    could not be kept. The last line shown says
    how the run ended; after `kill` and `cancel` a warning about the paths
    may follow it.
    """
    arguments = _parser().parse_args(list(argv))
    console = StreamConsole(stdin, stdout)
    # The ledger, the reports and the snapshots hold cash and positions.
    os.umask(_OWNER_ONLY)
    named: list[object] = getattr(arguments, 'manual_target', None) or []
    try:
        if len(named) > 1 and not several_manual_targets:
            ending = Ending(USAGE, f'usage: {_ONE_MANUAL_TARGET}')
        else:
            ending = _command(
                arguments, build_ports, build_kill_ports, console, open_broker
            )
    except KeyboardInterrupt:
        ending = Ending(1, _INTERRUPTED.get(arguments.command, _INTERRUPTED[RUN]))
    except Exception as error:  # noqa: BLE001 - every ending has one line and a status
        ending = Ending(1, f'stopped: {type(error).__name__}')
    if ending.line:
        # Only a tick that started nothing has no line.
        console.say(ending.line)
    if arguments.command in kill_cli.COMMANDS:
        # After the ending: git can be slow, and the ending must not wait for it.
        with contextlib.suppress(Exception, KeyboardInterrupt):
            kill_cli.warn_about_paths(arguments, console)
    return ending.status
