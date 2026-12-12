"""The commands `kill`, `cancel` and `clear` (design section 4.4).

They call the procedures of `quant_trading.run.kill` with the ledger and a
canceller for the configured Gateway. A run takes the run lock before it
does anything; these take it inside the procedures, since `kill` ends the
run that holds it. The last line shown says how the command ended.

`kill` and `cancel` read only the part of the configuration they need and
ask git about the paths after they have acted: nothing that can wait may
keep an order working. `clear` is as strict as a run.
"""

import contextlib
import sqlite3
from dataclasses import dataclass
from typing import Protocol
lazy from argparse import Namespace
lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.broker.port import BrokerError
from quant_trading.ledger.store import Ledger
from quant_trading.run import kill
from quant_trading.run.config import (
    ConfigError,
    check_paths_are_private,
    load_config,
    load_kill_config,
)
from quant_trading.run.lock import RunLockHeldError, lock_path
lazy from quant_trading.broker.port import Canceller
lazy from quant_trading.run.config import KillConfig

KILL = 'kill'
CANCEL = 'cancel'
CLEAR = 'clear'
COMMANDS = frozenset({KILL, CANCEL, CLEAR})
USAGE = 2
"""The exit status for wrong usage or configuration."""

TERM_SECONDS = 5.0
"""How long a run gets to end after SIGTERM before SIGKILL."""
LOCK_SECONDS = 10.0
"""How long each command waits for the run lock."""
POLL_SECONDS = 1.0
"""The pause between two lists of open orders."""
CONFIRM_SECONDS = 20.0
"""The most time given for cancels to show, beyond two acknowledgment timeouts."""
_FAILURES = (BrokerError, ValueError, OSError, sqlite3.Error)
_FALLBACK = 'cancel by hand as the manual fallback says'


@dataclass(frozen=True, slots=True)
class KillPorts:
    """What the three commands reach the outside with."""

    open_canceller: Callable[[int], Canceller]
    """Return a canceller, not yet connected, for one client id of the Gateway."""
    now: Callable[[], datetime]
    """Return the present moment in UTC, for the ledger's records."""


class KillPortsFactory(Protocol):
    """Build the ports of the three commands under one configuration."""

    def __call__(self, config: KillConfig) -> KillPorts:
        """Return the ports."""
        ...


class Screen(Protocol):
    """Where the commands show their lines."""

    def say(self, line: str) -> None:
        """Show one line."""
        ...


def timing(config: KillConfig) -> kill.Timing:
    """Return the waits of the tool under one configuration.

    Two lists must be the acknowledgment timeout apart (section 4.4, step 3),
    so the tool cannot confirm sooner than that. It gives up after twice the
    timeout and at most 20 seconds more: the cancels go out at the first look, and the
    rest of the time only waits for the confirmation.
    """
    quiet = config.acknowledgment_timeout.total_seconds()
    return kill.Timing(
        term_seconds=TERM_SECONDS,
        lock_seconds=LOCK_SECONDS,
        quiet_seconds=quiet,
        limit_seconds=2 * quiet + min(2 * quiet, CONFIRM_SECONDS),
        poll_seconds=POLL_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class _Work:
    """What every one of the three commands works with."""

    account: str
    client_id: int
    ledger: Ledger
    lock: Path
    timing: kill.Timing
    tools: kill.Tools
    screen: Screen


def _show(
    screen: Screen,
    still_listed: tuple[str, ...] | None,
    unsettled: tuple[str, ...],
    problem: str,
) -> None:
    """Show what could not be confirmed."""
    if still_listed is None:
        screen.say('still listed at IB: not known')
    for order in still_listed or ():
        screen.say(f'still listed at IB: {order}')
    for order in unsettled:
        screen.say(f'not settled in the ledger: {order}')
    if problem:
        screen.say(f'problem: {problem}')


def _flag(work: _Work) -> str:
    """Say whether the kill switch is set, as far as the ledger can still be read."""
    try:
        is_set = work.ledger.kill_switch_is_set(work.account)
    except _FAILURES:
        return 'it is not known whether the kill switch is set'
    return f'the kill switch is {"set" if is_set else "NOT set"}'


def _kill(arguments: Namespace, work: _Work) -> tuple[int, str]:
    try:
        report = kill.kill(
            work.account,
            work.client_id,
            arguments.reason,
            work.ledger,
            work.lock,
            work.timing,
            work.tools,
        )
    except _FAILURES as error:
        # Whatever failed, the owner must learn where the kill switch stands.
        kind = str(error) if isinstance(error, BrokerError) else type(error).__name__
        return 1, (
            f'stopped: the kill switch failed ({kind}); {_flag(work)}; what IB '
            f'lists is not known; {_FALLBACK}'
        )
    for order in report.cancels_sent:
        work.screen.say(f'cancel sent: {order}')
    _show(work.screen, report.still_listed, report.unsettled, report.problem)
    if report.confirmed:
        return 0, 'kill switch set: no program order is working'
    if report.quiet and report.still_listed == () and not report.problem:
        # IB lists nothing; only the ledger has orders that a run must settle.
        return 1, (
            'stopped: the kill switch is set and IB lists no program order, but '
            'the ledger holds orders that are not settled; run settle, then clear'
        )
    return 1, (
        'stopped: the kill switch is set, but it is not confirmed that no '
        f'program order is working; {_FALLBACK}'
    )


def _cancel(arguments: Namespace, work: _Work) -> tuple[int, str]:
    name = arguments.order
    held = {order.client_order_id for order in work.ledger.account_orders(work.account)}
    if name not in held:
        return USAGE, f'usage: order {name} is not an order of this account'
    report = kill.cancel_one(
        work.account,
        work.client_id,
        name,
        work.ledger,
        work.lock,
        work.timing,
        work.tools,
    )
    _show(work.screen, report.still_listed, (), report.problem)
    if not (report.quiet and report.still_listed == () and not report.problem):
        return 1, f'stopped: it is not confirmed that order {name} is cancelled'
    if not report.cancels_sent:
        return 0, (
            f'not listed: IB does not list order {name}, so no cancel was sent; '
            'it may have filled or been cancelled already'
        )
    return 0, f'cancel sent: IB no longer lists order {name}'


def _clear(arguments: Namespace, work: _Work) -> tuple[int, str]:
    if not work.ledger.kill_switch_is_set(work.account):
        return 0, 'the kill switch was not set; nothing was changed'
    report = kill.clear(
        work.account,
        work.client_id,
        arguments.reason,
        work.ledger,
        work.lock,
        work.timing,
        work.tools,
    )
    _show(work.screen, report.still_listed, report.unsettled, report.problem)
    if report.cleared:
        return 0, 'kill switch cleared'
    return 1, 'stopped: the kill switch stays set'


_STEPS = {KILL: _kill, CANCEL: _cancel, CLEAR: _clear}


def _under_ledger(
    arguments: Namespace, config: KillConfig, ports: KillPorts, screen: Screen
) -> tuple[int, str]:
    """Open the ledger and run the command's step."""
    path = config.paths.ledger
    try:
        if not path.exists():
            return 1, 'stopped: there is no ledger, so no order of the program is known'
        ledger = Ledger.open(path)
    except (ValueError, OSError, sqlite3.Error) as error:
        # The ledger's own message names the file, and its path is not shown.
        return 1, f'stopped: the ledger cannot be opened: {type(error).__name__}'
    tools = kill.Tools(
        open_canceller=ports.open_canceller, now=ports.now, say=screen.say
    )
    try:
        # The procedures meet the same failure at the lock and report it.
        with contextlib.suppress(OSError):
            config.paths.locks.mkdir(parents=True, exist_ok=True)
        work = _Work(
            config.account,
            config.gateway.client_id,
            ledger,
            lock_path(config.paths.locks, config.account),
            timing(config),
            tools,
            screen,
        )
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


def command(
    arguments: Namespace, build_ports: KillPortsFactory, screen: Screen
) -> tuple[int, str]:
    """Run one of the three commands; return its exit status and its last line.

    0 when the command's end is confirmed, 1 when it is not or something
    failed, 2 for wrong usage or configuration and for an order the ledger
    does not hold for the account. Without a ledger nothing is done: the
    tool cannot tell which orders are the program's, and the manual fallback
    is what is left.
    """
    file: Path = arguments.config
    try:
        if arguments.command == CLEAR:
            # Clearing lets runs send again, so it is as strict as a run.
            check_paths_are_private(file, load_config(file))
        config = load_kill_config(file)
        ports = build_ports(config)
    except ConfigError as error:
        return USAGE, f'usage: {error}'
    ending = _under_ledger(arguments, config, ports, screen)
    if arguments.command != CLEAR:
        # Asked only now: git can be missing or slow, and the orders come first.
        try:
            check_paths_are_private(file, config)
        except ConfigError as error:
            screen.say(f'warning: {error}')
    return ending
