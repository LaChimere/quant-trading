"""The commands `kill`, `cancel` and `clear` (design section 4.4).

They call the procedures of `quant_trading.run.kill` with the ledger and a
canceller for the configured Gateway. A run takes the run lock before it
does anything; these take it inside the procedures, since `kill` ends the
run that holds it. The last line shown says how the command ended.
"""

import sqlite3
from dataclasses import dataclass
from typing import Protocol
lazy from argparse import Namespace
lazy from collections.abc import Callable
lazy from datetime import datetime

from quant_trading.broker.port import BrokerError
from quant_trading.ledger.store import Ledger
from quant_trading.run import kill
from quant_trading.run.lock import RunLockHeldError, lock_path
lazy from quant_trading.broker.port import Canceller
lazy from quant_trading.run.config import Config

KILL = 'kill'
CANCEL = 'cancel'
CLEAR = 'clear'
COMMANDS = frozenset({KILL, CANCEL, CLEAR})
USAGE = 2
"""The exit status for an order that cannot be named."""

TERM_SECONDS = 5.0
"""How long a run gets to end after SIGTERM before SIGKILL."""
LOCK_SECONDS = 10.0
"""How long each command waits for the run lock."""
POLL_SECONDS = 1.0
"""The pause between two lists of open orders."""
LIMIT_FACTOR = 4
"""The cancelling gives up after this many acknowledgment timeouts."""


@dataclass(frozen=True, slots=True)
class KillPorts:
    """What the three commands reach the outside with."""

    open_canceller: Callable[[int], Canceller]
    """Return a canceller, not yet connected, for one client id of the Gateway."""
    now: Callable[[], datetime]
    """Return the present moment in UTC, for the ledger's records."""


class KillPortsFactory(Protocol):
    """Build the ports of the three commands under one configuration."""

    def __call__(self, config: Config) -> KillPorts:
        """Return the ports."""
        ...


class Screen(Protocol):
    """Where the commands show their lines."""

    def say(self, line: str) -> None:
        """Show one line."""
        ...


def timing(config: Config) -> kill.Timing:
    """Return the waits of the tool under one configuration.

    Two lists must be the acknowledgment timeout apart (section 4.4, step 3).
    """
    quiet = config.timing.acknowledgment_timeout.total_seconds()
    return kill.Timing(
        term_seconds=TERM_SECONDS,
        lock_seconds=LOCK_SECONDS,
        quiet_seconds=quiet,
        limit_seconds=LIMIT_FACTOR * quiet,
        poll_seconds=POLL_SECONDS,
    )


def _show(screen: Screen, report: kill.CancelReport) -> None:
    """Show what the cancelling did and what it could not confirm."""
    for order in report.cancels_sent:
        screen.say(f'cancel sent: {order}')
    if report.still_listed is None:
        screen.say('still listed at IB: not known')
    for order in report.still_listed or ():
        screen.say(f'still listed at IB: {order}')
    for order in report.unsettled:
        screen.say(f'not settled in the ledger: {order}')
    if report.problem:
        screen.say(f'problem: {report.problem}')


def _kill(arguments: Namespace, work: _Work) -> tuple[int, str]:
    report = kill.kill(
        work.account,
        work.client_id,
        arguments.reason,
        work.ledger,
        work.lock,
        work.timing,
        work.tools,
    )
    _show(work.screen, report)
    if report.confirmed:
        return 0, 'kill switch set: no program order is working'
    return 1, (
        'stopped: the kill switch is set, but it is not confirmed that no '
        'program order is working; use the manual fallback'
    )


def _cancel(arguments: Namespace, work: _Work) -> tuple[int, str]:
    held = {order.client_order_id for order in work.ledger.account_orders(work.account)}
    if arguments.order not in held:
        return USAGE, f'usage: order {arguments.order} is not an order of this account'
    report = kill.cancel_one(
        work.account,
        work.client_id,
        arguments.order,
        work.ledger,
        work.lock,
        work.timing,
        work.tools,
    )
    _show(work.screen, report)
    if report.quiet and report.still_listed == () and not report.problem:
        return 0, f'cancelled: IB no longer lists order {arguments.order}'
    return 1, f'stopped: it is not confirmed that order {arguments.order} is cancelled'


def _clear(arguments: Namespace, work: _Work) -> tuple[int, str]:
    report = kill.clear(
        work.account,
        work.client_id,
        arguments.reason,
        work.ledger,
        work.lock,
        work.timing,
        work.tools,
    )
    if report.still_listed is None:
        work.screen.say('still listed at IB: not known')
    for order in report.still_listed or ():
        work.screen.say(f'still listed at IB: {order}')
    for order in report.unsettled:
        work.screen.say(f'not settled in the ledger: {order}')
    if report.problem:
        work.screen.say(f'problem: {report.problem}')
    if report.cleared:
        return 0, 'kill switch cleared'
    return 1, 'stopped: the kill switch stays set'


class _Work:
    """What every one of the three commands works with."""

    def __init__(
        self, config: Config, ledger: Ledger, tools: kill.Tools, screen: Screen
    ) -> None:
        self.account = config.account
        self.client_id = config.gateway.client_id
        self.ledger = ledger
        self.lock = lock_path(config.paths.locks, config.account)
        self.timing = timing(config)
        self.tools = tools
        self.screen = screen


_STEPS = {KILL: _kill, CANCEL: _cancel, CLEAR: _clear}


def command(
    arguments: Namespace,
    config: Config,
    build_ports: KillPortsFactory,
    screen: Screen,
) -> tuple[int, str]:
    """Run one of the three commands; return its exit status and its last line.

    0 when the command's end is confirmed, 1 when it is not or something
    failed, 2 for an order the ledger does not hold for the account. Without
    a ledger nothing is done: the tool cannot tell which orders are the
    program's, and the manual fallback is what is left.
    """
    path = config.paths.ledger
    try:
        if not path.exists():
            return 1, 'stopped: there is no ledger, so no order of the program is known'
        ledger = Ledger.open(path)
    except (ValueError, OSError, sqlite3.Error) as error:
        # The ledger's own message names the file, and its path is not shown.
        return 1, f'stopped: the ledger cannot be opened: {type(error).__name__}'
    ports = build_ports(config)
    tools = kill.Tools(open_canceller=ports.open_canceller, now=ports.now)
    try:
        config.paths.locks.mkdir(parents=True, exist_ok=True)
        work = _Work(config, ledger, tools, screen)
        return _STEPS[arguments.command](arguments, work)
    except RunLockHeldError as error:
        holder = 'another process' if error.pid is None else f'process {error.pid}'
        return 1, f"stopped: {holder} holds the account's run lock"
    except BrokerError as error:
        return 1, f'stopped: {error}'
    except (ValueError, OSError, sqlite3.Error) as error:
        return 1, f'stopped: {type(error).__name__}'
    finally:
        ledger.close()
