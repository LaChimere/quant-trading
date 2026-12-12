"""The `status` command: what the ledger and the run lock say of an account.

Design section 4.7. It reads and changes nothing: it takes no lock, makes no
folder, connects to nothing and sends nothing, so it runs beside a run and
on a live account as on a paper one. What it shows is the ledger's view;
IB is not asked, and `settle` is what brings the ledger in line with IB.
"""

import sqlite3
from typing import Protocol
from zoneinfo import ZoneInfo
lazy from argparse import Namespace
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.ledger.store import Ledger
from quant_trading.orders.states import BatchState
from quant_trading.run.config import ConfigError, load_kill_config
from quant_trading.run.lock import RunLockHeldError, holder, lock_path
lazy from quant_trading.run.config import KillConfig

STATUS = 'status'
USAGE = 2
EASTERN = ZoneInfo('America/New_York')
_WAITING = (BatchState.PREPARED, BatchState.APPROVED, BatchState.SENT)


class Screen(Protocol):
    """Where the command's lines go."""

    def say(self, line: str) -> None:
        """Show one line."""
        ...


def _eastern(moment: datetime) -> str:
    """Write a time as the owner reads it, in US Eastern time."""
    return moment.astimezone(EASTERN).strftime('%Y-%m-%d %H:%M %Z')


def _lock(config: KillConfig) -> str:
    """Say who holds the account's run lock; asking takes no lock."""
    try:
        pid = holder(lock_path(config.paths.locks, config.account))
    except RunLockHeldError:
        return 'run lock: held by a process the system does not name'
    except OSError as error:
        return f'run lock: cannot be read: {type(error).__name__}'
    return 'run lock: free' if pid is None else f'run lock: held by process {pid}'


def _orders(ledger: Ledger, account: str, screen: Screen) -> int:
    """Show every unfinished order and return how many there are."""
    unfinished = ledger.unfinished_orders(account)
    for record in unfinished:
        batch = ledger.batch(record.batch_id)
        screen.say(
            f'unfinished: {record.client_order_id} is {record.state}, '
            f'{record.filled_quantity} of {record.order.quantity} filled, '
            f'{record.order.side} of contract {record.order.contract_id}, '
            f'fill session {batch.fill_session}'
        )
    return len(unfinished)


def _batches(ledger: Ledger, account: str, screen: Screen) -> None:
    """Show the batches that are under way and those that owe their Flex comparison."""
    for state in _WAITING:
        for batch in ledger.batches(account, state):
            screen.say(
                f'batch {batch.batch_id} is {state}, fill session {batch.fill_session}'
            )
    for batch in ledger.batches_owing_flex(account):
        screen.say(
            f'owes its Flex comparison: batch {batch.batch_id}, '
            f'fill session {batch.fill_session}'
        )


def _differences(ledger: Ledger, account: str, screen: Screen) -> int:
    """Show every open reconciliation difference and return how many there are."""
    differences = ledger.open_differences(account)
    for difference in differences:
        screen.say(
            f'open difference {difference.difference_id}, since '
            f'{_eastern(difference.opened_at)}: {difference.description}'
        )
    return len(differences)


def _ending(orders: int, differences: int, *, killed: bool) -> str:
    """Say in one line whether a run could start a batch, by the ledger."""
    blocks = [
        f'{count} {name}'
        for count, name in (
            (orders, 'unfinished orders'),
            (differences, 'open differences'),
        )
        if count
    ]
    if killed:
        blocks.append('the kill switch')
    if not blocks:
        return 'status: the ledger holds nothing that blocks a new batch'
    return f'status: a new batch is blocked by {", ".join(blocks)}'


def _read(ledger: Ledger, account: str, screen: Screen) -> str:
    """Show what the ledger holds for the account and return the last line."""
    killed = ledger.kill_switch_is_set(account)
    screen.say(f'kill switch: {"set" if killed else "not set"}')
    orders = _orders(ledger, account, screen)
    _batches(ledger, account, screen)
    differences = _differences(ledger, account, screen)
    return _ending(orders, differences, killed=killed)


def command(arguments: Namespace, screen: Screen) -> tuple[int, str]:
    """Show the account's state; return the exit status and the last line.

    0 when the state could be read, whatever it is; 1 when the ledger could
    not be read; 2 for wrong usage or configuration. Only the part of the
    configuration the kill switch reads is read, so a mistake elsewhere in
    the file does not hide the account's state.
    """
    file: Path = arguments.config
    try:
        config = load_kill_config(file)
    except ConfigError as error:
        return USAGE, f'usage: {error}'
    screen.say(f'mode: {config.mode}')
    screen.say(_lock(config))
    path = config.paths.ledger
    try:
        if not path.exists():
            return 0, 'status: there is no ledger yet, so nothing blocks a new batch'
        ledger = Ledger.open(path)
    except (ValueError, OSError, sqlite3.Error) as error:
        # The ledger's own message names the file, and its path is not shown.
        return 1, f'stopped: the ledger cannot be opened: {type(error).__name__}'
    try:
        return 0, _read(ledger, config.account, screen)
    except (ValueError, sqlite3.Error) as error:
        return 1, f'stopped: the ledger could not be read: {type(error).__name__}'
    finally:
        ledger.close()
