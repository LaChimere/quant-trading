"""The `instructions` command (design section 4.11).

Without another option it makes one pass: it takes in the files, sends what is
due and looks after what is open. A timer calls it every minute. A dry run does
everything up to the point where an order would be sent, on a ledger of its own
and without a connection. The other options are for a person: they stop or
resume the openings, close everything, start a new count of the clock, or record
what somebody found out at IB about an order or an instruction.
"""

import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
lazy import argparse
lazy from collections.abc import Callable

from quant_trading.instructions.config import (
    InstructionConfig,
    check_paths,
    load_config,
)
from quant_trading.instructions.files import InstructionError, auction_time
from quant_trading.instructions.intake import clean, describe, take_files
from quant_trading.instructions.results import (
    write_heartbeat,
    write_results,
)
from quant_trading.instructions.run import (
    Executor,
    OpenBroker,
    PassReport,
    Tools,
    finish_by_person,
)
from quant_trading.instructions.store import (
    InstructionLedger,
    InstructionLedgerError,
    Kind,
    Purpose,
    Switch,
)
from quant_trading.run.config import ConfigError
from quant_trading.run.lock import RunLock, RunLockHeldError, lock_path
from quant_trading.run.report import eastern

INSTRUCTIONS = 'instructions'
SWITCHES = {'halt': Switch.HALT, 'flatten': Switch.FLATTEN, 'resume': Switch.OFF}
"""The options that change what the command does until further notice."""
RESET_CLOCK = 'reset_clock'
SETTLE = 'settle'
FINISH = 'finish'
ACKNOWLEDGE = 'acknowledge'
FACTS = (RESET_CLOCK, SETTLE, FINISH, ACKNOWLEDGE)
"""The options that record what a person found out, and make no pass."""
_STOPPED = 1
_USAGE = 2
BUSY = 3
"""Another process holds the account's run lock; nothing was done."""
UNRECORDED = 4
"""An alarm could not be kept, or no heartbeat was written. The last line says why."""
_RESULTS = 'results/unwritten'
_LOCK_WAIT_SECONDS = 300.0
"""A person's command waits for the pass that is under way."""

type Say = Callable[[str], None]
type Clock = Callable[[], datetime]
type Fact = Callable[[InstructionLedger, datetime], str]


def _asked(arguments: argparse.Namespace) -> list[str]:
    """Return the options for a person that were given."""
    return [name for name in (*SWITCHES, *FACTS) if getattr(arguments, name)]


def _usage(arguments: argparse.Namespace) -> str:
    """Say what is wrong with the options, or return an empty string."""
    asked = _asked(arguments)
    if len(asked) + arguments.dry_run + arguments.first_run > 1:
        return 'give one option at a time'
    if bool(asked) != bool(arguments.reason.strip()):
        return '--reason goes with every option but --dry-run and --first-run'
    if (arguments.filled is None) != (arguments.settle is None):
        return '--filled goes with --settle: the shares the order filled in all'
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
    tools = Tools(open_broker, _now, say, time.sleep)
    asked = _asked(arguments)
    if not asked:
        return make_pass(config, tools, first_run=arguments.first_run)
    if asked[0] in SWITCHES:
        return set_switch(config, SWITCHES[asked[0]], arguments.reason, tools)
    return record_fact(config, _fact(arguments, asked[0]), _now)


def _fact(arguments: argparse.Namespace, name: str) -> Fact:
    """Return what the ledger is to be told; it answers with a line."""
    reason: str = arguments.reason

    def reset(ledger: InstructionLedger, now: datetime) -> str:
        former = ledger.reset_clock(now, reason)
        return f'the clock counts from now on; {eastern(former)} was given up'

    def settle(ledger: InstructionLedger, now: datetime) -> str:
        ledger.settle(arguments.settle, arguments.filled, reason, now)
        return f'recorded: {arguments.settle} is over with {arguments.filled} shares'

    def finish(ledger: InstructionLedger, now: datetime) -> str:
        finish_by_person(ledger, arguments.finish, reason, now)
        return f'recorded: {arguments.finish} is finished'

    def acknowledge(ledger: InstructionLedger, now: datetime) -> str:
        found = [key for key, issue in ledger.issues().items() if issue.for_person]
        for key in found:
            ledger.clear_issue(key, now)
        ledger.record_alarm(f'acknowledged: {reason}', now, quiet=timedelta(0))
        return f'recorded: {len(found)} alarms are acknowledged'

    facts = {
        RESET_CLOCK: reset,
        SETTLE: settle,
        FINISH: finish,
        ACKNOWLEDGE: acknowledge,
    }
    return facts[name]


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


def make_pass(
    config: InstructionConfig,
    tools: Tools,
    *,
    first_run: bool = False,
    wait_seconds: float = 0,
) -> tuple[int, str]:
    """Make one pass under the account's run lock and write the heartbeat.

    The status is 0 when nobody is needed, 1 while anything is wrong, `BUSY`
    when another process holds the lock and writes the heartbeat, and
    `UNRECORDED` when what went wrong could not be kept.
    """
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
            report = PassReport(events=[f'the pass stopped: {_failure(error)}'])
            return _end(config, tools, report, None, started, [])
        with closing(ledger):
            executor = Executor(config, ledger, tools)
            try:
                executor.run()
                executor.checked.add('pass')
            except Exception as error:  # noqa: BLE001 - whatever it is, a person has to know
                text = f'the pass stopped: {_failure(error)}'
                executor.is_wrong('pass/stopped', text)
            lost = _keep(executor)
            return _end(config, tools, executor.report, ledger, started, lost)


def _keep(executor: Executor) -> list[str]:
    """Keep the alarms before anything else can fail, then write the results.

    Return what could not be kept.
    """
    config, ledger = executor.config, executor.ledger
    for text, _ in executor.wrong.values():
        executor.tools.say(f'alarm: {text}')
    try:
        executor.keep_issues()
        now = executor.tools.clock()
        try:
            write_results(config.results, ledger, executor.clean)
            ledger.clear_issue(_RESULTS, now)
        except (OSError, ValueError) as error:
            text = f'the results cannot be written: {_failure(error)}'
            ledger.raise_issue(_RESULTS, text, now)
            ledger.record_alarm(text, now, quiet=timedelta(hours=1))
    except (ValueError, sqlite3.Error) as error:
        return [f'the alarms cannot be kept: {_failure(error)}']
    return []


def _end(
    config: InstructionConfig,
    tools: Tools,
    report: PassReport,
    ledger: InstructionLedger | None,
    started: datetime,
    lost: list[str],
) -> tuple[int, str]:
    """Write the heartbeat and return the status and the last line."""
    report.events += lost
    try:
        status = write_heartbeat(
            config.heartbeat,
            report,
            ledger,
            lambda text: clean(text, config.account),
            started=started,
            ended=tools.clock(),
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        return UNRECORDED, f'stopped: no heartbeat was written: {_failure(error)}'
    if lost:
        return UNRECORDED, f'stopped: {lost[0]}'
    if ledger is None:
        return status, report.events[-1]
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


def record_fact(config: InstructionConfig, fact: Fact, clock: Clock) -> tuple[int, str]:
    """Record what a person found out. This makes no pass and sends nothing."""
    try:
        with (
            RunLock.acquire(
                lock_path(config.locks, config.account),
                wait_seconds=_LOCK_WAIT_SECONDS,
            ),
            closing(_open_ledger(config)) as ledger,
        ):
            line = fact(ledger, clock())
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
