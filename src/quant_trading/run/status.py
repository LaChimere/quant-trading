"""The `status` command: what the ledger and the run lock say of an account.

Design section 4.7. It reads and changes nothing: it takes no lock, makes no
folder, opens the ledger read-only, connects to nothing and sends nothing,
so it runs beside a run and on a live account as on a paper one. What it
shows is the ledger's view; IB is not asked, and `settle` is what brings
the ledger in line with IB. It does not judge the day or the clock either:
whether a rebalance is due is the run's to say.
"""

import sqlite3
from typing import Protocol
from zoneinfo import ZoneInfo
lazy from argparse import Namespace
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.ledger.store import Ledger, LedgerBusyError, is_busy
from quant_trading.orders.states import BatchState
from quant_trading.run.config import ConfigError, load_status_config
from quant_trading.run.lock import RunLockHeldError, holder, lock_path
from quant_trading.run.scheduled import waits_path
from quant_trading.run.waits import WaitsFileError, read_waits, under_way
lazy from quant_trading.run.config import StatusConfig

STATUS = 'status'
USAGE = 2
EASTERN = ZoneInfo('America/New_York')
FREE = (
    'status: nothing blocks a new batch; whether one is due, by the day and the '
    'clock, is not judged'
)
BLOCKED = 'status: blocked: '
"""The two ways the last line begins when the state was read; a script may rely on them."""
BUSY = 'stopped: the ledger is busy: another command is writing to it; try again'
_WAITING = (BatchState.PREPARED, BatchState.APPROVED, BatchState.SENT)


class Screen(Protocol):
    """Where the command's lines go."""

    def say(self, line: str) -> None:
        """Show one line."""
        ...


def plain(text: object) -> str:
    """Return stored text as one line of printable characters.

    What the ledger holds was written by earlier commands, from the owner's
    words and IB's. A line break or a control sequence in it must not be
    able to draw a line of its own, such as a last line.
    """
    kept = ''.join(
        character if character.isprintable() else ' ' for character in str(text)
    )
    return ' '.join(kept.split())


def _eastern(moment: datetime) -> str:
    """Write a time as the owner reads it, in US Eastern time."""
    return moment.astimezone(EASTERN).strftime('%Y-%m-%d %H:%M %Z')


def _lock(config: StatusConfig) -> tuple[str, str]:
    """Say who holds the account's run lock, and how that blocks; asking takes no lock."""
    try:
        pid = holder(lock_path(config.locks, config.account))
    except RunLockHeldError:
        return (
            'run lock: held by a process the system does not name',
            'a process holds the run lock',
        )
    except OSError as error:
        return (
            f'run lock: cannot be read: {type(error).__name__}',
            'the run lock cannot be read',
        )
    if pid is None:
        return 'run lock: free', ''
    return f'run lock: held by process {pid}', f'process {pid} holds the run lock'


def _gateway(config: StatusConfig, screen: Screen) -> None:
    """Show the scheduled jobs that wait for the Gateway's port, by their record."""
    try:
        waiting = under_way(read_waits(waits_path(config.ledger, config.account)))
    except WaitsFileError as error:
        screen.say(str(error))
        return
    for wait in waiting:
        screen.say(
            f'waiting for the Gateway: {wait.name}, since {_eastern(wait.since)}: its '
            f'port {plain(wait.reason)}; log in before {_eastern(wait.login_by)}; the '
            f'job has to be done before {_eastern(wait.latest)}, and the first tick '
            'after that records it as missed'
        )


def _orders(ledger: Ledger, account: str, screen: Screen) -> None:
    """Show every unfinished order."""
    for record in ledger.unfinished_orders(account):
        batch = ledger.batch(record.batch_id)
        screen.say(
            f'unfinished: {plain(record.client_order_id)} is {record.state}, '
            f'{record.filled_quantity} of {record.order.quantity} filled, '
            f'{record.order.side} of contract {record.order.contract_id}, '
            f'fill session {batch.fill_session}'
        )


def _batches(ledger: Ledger, account: str, screen: Screen) -> None:
    """Show the batches that are under way and those that owe their Flex comparison."""
    for state in _WAITING:
        for batch in ledger.batches(account, state):
            screen.say(
                f'batch {plain(batch.batch_id)} is {state}, '
                f'fill session {batch.fill_session}'
            )
    for batch in ledger.batches_owing_flex(account):
        screen.say(
            f'owes its Flex comparison: batch {plain(batch.batch_id)}, '
            f'fill session {batch.fill_session}'
        )


def _differences(ledger: Ledger, account: str, screen: Screen) -> None:
    """Show every open reconciliation difference."""
    for difference in ledger.open_differences(account):
        screen.say(
            f'open difference {difference.difference_id}, since '
            f'{_eastern(difference.opened_at)}: {plain(difference.description)}'
        )


def _adjustments(ledger: Ledger, account: str, screen: Screen) -> None:
    """Show how many adjustment events the account has, and the last one."""
    events = ledger.adjustments(account)
    if not events:
        return
    last = events[-1]
    screen.say(
        f'adjustment events: {len(events)}, the last on {_eastern(last.at)}: '
        f'{plain(last.kind)}'
    )


def _read(ledger: Ledger, account: str, screen: Screen) -> list[str]:
    """Show what the ledger holds for the account and return what blocks a new batch.

    The count is the ledger's own, which a run judges by too.
    """
    with ledger.snapshot():
        blocks = ledger.blocks(account)
        screen.say(f'kill switch: {"set" if blocks.kill_switch else "not set"}')
        _orders(ledger, account, screen)
        _batches(ledger, account, screen)
        _differences(ledger, account, screen)
        _adjustments(ledger, account, screen)
    reasons = [
        f'{count} {name}'
        for count, name in (
            (blocks.unfinished_orders, 'unfinished orders'),
            (blocks.open_differences, 'open differences'),
        )
        if count
    ]
    if blocks.kill_switch:
        reasons.append('the kill switch is set')
    return reasons


def _ledger(config: StatusConfig, screen: Screen) -> tuple[int, list[str]] | str:
    """Read the ledger; return what blocks, or the last line of a failed read."""
    path = config.ledger
    try:
        try:
            # Not `exists`, which also says no when the folder cannot be read.
            path.stat()
        except FileNotFoundError:
            screen.say('ledger: none yet')
            return 0, []
        ledger = Ledger.open_read_only(path)
    except LedgerBusyError:
        return BUSY
    except (ValueError, OSError, sqlite3.Error) as error:
        # The ledger's own message names the file, and its path is not shown.
        return f'stopped: the ledger cannot be opened: {type(error).__name__}'
    try:
        return 0, _read(ledger, config.account, screen)
    except sqlite3.Error as error:
        if is_busy(error):
            return BUSY
        return f'stopped: the ledger could not be read: {type(error).__name__}'
    except ValueError as error:
        return f'stopped: the ledger could not be read: {type(error).__name__}'
    finally:
        ledger.close()


def command(arguments: Namespace, screen: Screen) -> tuple[int, str]:
    """Show the account's state; return the exit status and the last line.

    0 when the state could be read, whatever it is; 1 when the ledger could
    not be read; 2 for wrong usage or configuration. After a status of 0 the
    last line begins with `FREE` or with `BLOCKED`, and what blocks includes
    a process that holds the run lock, as a run started now would stop on it.
    """
    file: Path = arguments.config
    try:
        config = load_status_config(file)
    except ConfigError as error:
        return USAGE, f'usage: {error}'
    screen.say(f'mode: {config.mode}')
    line, held = _lock(config)
    screen.say(line)
    _gateway(config, screen)
    read = _ledger(config, screen)
    if isinstance(read, str):
        return 1, read
    reasons = [held, *read[1]] if held else read[1]
    return 0, f'{BLOCKED}{", ".join(reasons)}' if reasons else FREE
