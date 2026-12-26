"""The `instructions` command (design section 4.11).

Without another option it makes one pass: it takes in the files, sends what is
due and looks after what is open. A timer calls it every minute. A dry run does
everything up to the point where an order would be sent, on a ledger of its own
and without a connection. The other options are for a person: they stop or
resume the openings, acknowledge an alarm, start a new count of the clock,
close shares of an instruction or end it.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
lazy import argparse
lazy from collections.abc import Callable

from quant_trading.instructions.alarms import SYSTEM, Alarm, of_system
from quant_trading.instructions.config import (
    InstructionConfig,
    check_paths,
    load_config,
)
from quant_trading.instructions.files import InstructionError, auction_time
from quant_trading.instructions.intake import clean, describe, take_files
from quant_trading.instructions.records import Kind
from quant_trading.instructions.results import (
    write_heartbeat,
    write_results,
)
from quant_trading.instructions.run import (
    Executor,
    OpenBroker,
    PassReport,
    RefusedError,
    Tools,
)
from quant_trading.instructions.store import (
    InstructionLedger,
    InstructionLedgerError,
    Purpose,
    Switch,
)
from quant_trading.run.config import ConfigError
from quant_trading.run.lock import RunLock, RunLockHeldError, lock_path
from quant_trading.run.report import eastern

INSTRUCTIONS = 'instructions'
CLOSE = 'close'
FINISH = 'finish'
_BY_PERSON = ('halt', 'resume', 'reset_clock', 'acknowledge', CLOSE, FINISH)
_STOPPED = 1
_USAGE = 2
BUSY = 3
"""Another process holds the account's run lock; nothing was done."""
UNRECORDED = 4
"""An alarm could not be kept, or no heartbeat was written. The last line says why."""
_LOCK_WAIT_SECONDS = 300.0
"""A person's command waits for the pass that is under way."""

type Say = Callable[[str], None]
type Clock = Callable[[], datetime]
type Fact = Callable[[InstructionLedger, datetime, str], str]


def _is_given(value: object) -> bool:
    """Tell whether an option was given, be its value empty or not."""
    return value is not None and value is not False


def _usage(arguments: argparse.Namespace) -> str:
    """Say what is wrong with the options, or return an empty string."""
    asked = [name for name in _BY_PERSON if _is_given(getattr(arguments, name))]
    if len(asked) + arguments.dry_run + arguments.first_run > 1:
        return 'give one option at a time'
    if any(getattr(arguments, name) == '' for name in (CLOSE, FINISH)):
        return 'name the instruction'
    if asked and not (arguments.reason or '').strip():
        return f'--{asked[0].replace("_", "-")} needs a --reason'
    if not asked and arguments.reason is not None:
        return '--reason goes with the options for a person'
    if _is_given(arguments.shares) != (asked == [CLOSE]):
        return '--shares goes with --close: the shares to close'
    if arguments.shares == 0:
        return '--shares must be at least 1'
    return ''


def command(
    arguments: argparse.Namespace, say: Say, open_broker: OpenBroker | None = None
) -> tuple[int, str]:
    """Run the command; return its exit status and last line."""
    if problem := _usage(arguments):
        return _USAGE, f'usage: {problem}'
    try:
        config = load_config(arguments.config)
        check_paths(arguments.config, config)
    except ConfigError as error:
        return _USAGE, f'usage: {error}'
    if arguments.dry_run:
        return dry_run(config, _now, say)
    if open_broker is None:
        return _USAGE, 'usage: this program was started without a broker'
    tools = Tools(open_broker, _now, say)
    if arguments.reason is None:
        return make_pass(config, tools, first_run=arguments.first_run)
    return _for_person(arguments, config, tools)


def _for_person(
    arguments: argparse.Namespace, config: InstructionConfig, tools: Tools
) -> tuple[int, str]:
    """Do the one thing a person asks for."""
    reason: str = arguments.reason
    name: str = arguments.close or arguments.finish or ''

    def close(executor: Executor) -> None:
        executor.close_for_person(name, arguments.shares, reason)

    def finish(executor: Executor) -> None:
        executor.finish_for_person(name, reason)

    if arguments.halt or arguments.resume:
        state = Switch.HALT if arguments.halt else Switch.OFF
        return set_switch(config, state, reason, tools)
    if name:
        return do_for_person(config, tools, close if arguments.close else finish)
    fact = reset_clock if arguments.reset_clock else acknowledge
    return record_fact(config, fact, reason, tools.clock)


def reset_clock(ledger: InstructionLedger, now: datetime, reason: str) -> str:
    """Start a new count of the clock."""
    former = ledger.reset_clock(now, reason)
    return f'the clock counts from now on; {eastern(former)} was given up'


def acknowledge(ledger: InstructionLedger, now: datetime, reason: str) -> str:
    """End the alarms about the system that a person has seen to."""
    found = [
        key
        for key, issue in ledger.issues().items()
        if issue.for_person and key.startswith(SYSTEM)
    ]
    for key in found:
        ledger.clear_issue(key, now)
    ledger.say('acknowledge', ', '.join(found), reason, now)
    return f'recorded: {len(found)} alarms are acknowledged'


def _now() -> datetime:
    return datetime.now(UTC)


def _failure(error: Exception) -> str:
    """Describe a failure without a path: a lock file is named after the account."""
    if isinstance(error, OSError):
        return f'{type(error).__name__}: {error.strerror}'
    if isinstance(error, InstructionLedgerError | InstructionError):
        return str(error)
    return type(error).__name__


def _open_ledger(
    config: InstructionConfig, *, first_run: bool = False
) -> InstructionLedger:
    if first_run and config.ledger.exists():
        message = '--first-run is only for an account without a ledger; there is one'
        raise InstructionLedgerError(message)
    config.ledger.parent.mkdir(parents=True, exist_ok=True)
    return InstructionLedger.open(
        config.ledger, config.account, Purpose.SEND, create=first_run
    )


def _with_executor(
    config: InstructionConfig,
    tools: Tools,
    work: Callable[[Executor], object],
    *,
    first_run: bool = False,
    wait_seconds: float = 0,
) -> tuple[int, str]:
    """Do some work under the account's run lock and write the heartbeat."""
    started = tools.clock()
    try:
        config.locks.mkdir(parents=True, exist_ok=True)
        lock = RunLock.acquire(
            lock_path(config.locks, config.account), wait_seconds=wait_seconds
        )
    except RunLockHeldError:
        return BUSY, "another process holds the account's run lock; nothing was done"
    except OSError as error:
        return UNRECORDED, f'stopped: {_failure(error)}'
    with lock:
        try:
            ledger = _open_ledger(config, first_run=first_run)
        except (InstructionLedgerError, OSError, sqlite3.Error) as error:
            report = PassReport(failure=f'the pass stopped: {_failure(error)}')
            return _end(config, tools, report, None, started, '')
        with closing(ledger):
            executor = Executor(config, ledger, tools)
            try:
                work(executor)
                executor.right(of_system(Alarm.STOPPED))
            except Exception as error:  # noqa: BLE001 - whatever it is, a person has to know
                executor.wrong(of_system(Alarm.STOPPED), _failure(error))
            lost = _keep(executor)
            return _end(config, tools, executor.report, ledger, started, lost)


def make_pass(
    config: InstructionConfig,
    tools: Tools,
    *,
    first_run: bool = False,
    wait_seconds: float = 0,
) -> tuple[int, str]:
    """Make one pass.

    The status is 0 when nobody is needed, 1 while anything is wrong, `BUSY`
    when another process holds the lock and writes the heartbeat, and
    `UNRECORDED` when what went wrong could not be kept.
    """
    return _with_executor(
        config, tools, Executor.run, first_run=first_run, wait_seconds=wait_seconds
    )


def do_for_person(
    config: InstructionConfig, tools: Tools, work: Callable[[Executor], None]
) -> tuple[int, str]:
    """Do what a person asks for: 0 when it is done, 1 when it is refused.

    The heartbeat is written as by a pass and has a status of its own, because
    an alarm can be open either way.
    """
    outcome = ['stopped: it is not known whether it was done']

    def tried(executor: Executor) -> None:
        try:
            work(executor)
            outcome[0] = ''
        except RefusedError as error:
            what = 'stopped' if executor.report.sent else 'refused'
            outcome[0] = f'{what}: {error}'

    status, line = _with_executor(config, tools, tried, wait_seconds=_LOCK_WAIT_SECONDS)
    if status in {BUSY, UNRECORDED}:
        return status, line
    if outcome[0]:
        return _STOPPED, clean(outcome[0], config.account)
    return 0, f'done; {line}'


def _keep(executor: Executor) -> str:
    """Keep the alarms before anything else can fail, then write the results.

    Return what could not be kept.
    """
    config, ledger = executor.config, executor.ledger
    try:
        executor.keep_issues()
        try:
            problems = write_results(config.results, ledger)
        except (OSError, ValueError) as error:
            problems = _failure(error)
        key = of_system(Alarm.RESULTS)
        if problems:
            executor.wrong(key, problems)
        else:
            executor.right(key)
        executor.keep_issues()
    except (ValueError, sqlite3.Error) as error:
        return f'the alarms cannot be kept: {_failure(error)}'
    return ''


def _end(
    config: InstructionConfig,
    tools: Tools,
    report: PassReport,
    ledger: InstructionLedger | None,
    started: datetime,
    lost: str,
) -> tuple[int, str]:
    """Write the heartbeat and return the status and the last line."""
    report.failure = report.failure or lost
    try:
        status = write_heartbeat(
            config.heartbeat,
            report,
            ledger,
            started=started,
            ended=tools.clock(),
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        return UNRECORDED, f'stopped: no heartbeat was written: {_failure(error)}'
    if lost:
        return UNRECORDED, f'stopped: {lost}'
    if ledger is None:
        return status, report.failure
    return status, (
        f'pass: sent: {report.sent}; cancels requested: {report.cancelled}; waiting: '
        f'{len(ledger.undecided())}; unfinished: {len(ledger.unfinished())}; '
        f'gateway: {report.gateway}; wrong: {len(ledger.issues())}'
    )


def set_switch(
    config: InstructionConfig, state: Switch, reason: str, tools: Tools
) -> tuple[int, str]:
    """Record what a person decided, then make a pass that carries it out.

    It is recorded before the lock is taken, so that a pass under way stops
    opening at its next order.
    """
    try:
        with closing(_open_ledger(config)) as ledger:
            ledger.set_switch(state, reason, tools.clock())
    except (InstructionLedgerError, OSError, sqlite3.Error) as error:
        return _STOPPED, f'stopped: nothing was changed: {_failure(error)}'
    tools.say(f'recorded: {state}')
    return make_pass(config, tools, wait_seconds=_LOCK_WAIT_SECONDS)


def record_fact(
    config: InstructionConfig, fact: Fact, reason: str, clock: Clock
) -> tuple[int, str]:
    """Record what a person found out. This makes no pass and sends nothing."""
    try:
        with (
            RunLock.acquire(
                lock_path(config.locks, config.account),
                wait_seconds=_LOCK_WAIT_SECONDS,
            ),
            closing(_open_ledger(config)) as ledger,
        ):
            line = fact(ledger, clock(), reason)
    except RunLockHeldError:
        return BUSY, "another process holds the account's run lock; nothing was done"
    except (InstructionLedgerError, OSError, sqlite3.Error) as error:
        return _STOPPED, f'stopped: nothing was changed: {_failure(error)}'
    return 0, clean(line, config.account)


def dry_run(config: InstructionConfig, clock: Clock, say: Say) -> tuple[int, str]:
    """Go through the instruction files once, under the account's run lock.

    The status is 1 when a file was refused or changed, so that whoever calls
    this every minute sees it for as long as the file is there. It is also 1
    when the clock is behind a moment the ledger has seen; the pass ends there.
    """

    def tidy(text: str) -> None:
        say(clean(text, config.account))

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
            return _Pass(config, ledger, clock, tidy).run()
    except RunLockHeldError:
        return _STOPPED, "stopped: another process holds the account's run lock"
    except (InstructionLedgerError, InstructionError) as error:
        return _STOPPED, f'stopped: {error}'
    except OSError as error:
        # Its text can hold a path, and the lock file is named after the account.
        return _STOPPED, f'stopped: {type(error).__name__}: {error.strerror}'
    except sqlite3.Error as error:
        return _STOPPED, f'stopped: the ledger cannot be used: {type(error).__name__}'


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
        self._claims = 0

    def run(self) -> tuple[int, str]:
        self._now()
        offered, problems = take_files(
            self._config.instructions,
            self._config.account,
            self._ledger,
            self._now,
            self._say,
        )
        self._finish()
        self._decide(offered)
        line = (
            f'dry run: would send now: {self._claims}; waiting: '
            f'{len(self._ledger.undecided())}; positions: '
            f'{len(self._ledger.unfinished())}; files refused or changed: '
            f'{len(problems)}; nothing was sent'
        )
        return int(bool(problems)), line

    def _now(self) -> datetime:
        """Read the clock, and stop if it is behind what the ledger has seen."""
        now = self._clock()
        self._ledger.observe(now)
        return now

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
