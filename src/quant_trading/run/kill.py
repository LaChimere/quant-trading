"""The kill switch, the single-order cancel and the clearing (design section 4.4).

The kill switch sets the account's flag, ends a run that holds the run lock,
and cancels every order of the program that IB lists as open, through
ib_async and not through Nautilus. A cancel is only a request: an order
counts as gone when IB's list no longer shows it, and the tool says so only
after two lists, some time apart, both without a program order.

Nothing here imports the ledger. The callers hand over the ledger, which
fits `KillLedger`, and a way to open a canceller for a client id.
"""

import math
import os
import signal
import time
from dataclasses import dataclass
from typing import Protocol
lazy from collections.abc import Callable, Sequence
lazy from datetime import datetime
lazy from pathlib import Path

from quant_trading.broker.port import MAX_CANCELS_PER_CONNECTION, BrokerError
from quant_trading.orders.states import UNFINISHED_ORDER_STATES, OrderState
from quant_trading.run.lock import (
    MAX_WAIT_SECONDS,
    RunLock,
    RunLockHeldError,
    holder,
)
lazy from quant_trading.broker.port import Canceller, ListedOrder

_UNSETTLED = frozenset({OrderState.PLANNED, OrderState.SUBMIT_UNKNOWN})
_NO_LOCK = 'the run lock is held by a process that could not be ended'
NO_REASON = 'no reason given'
"""Recorded when the owner gave no reason; an empty one must not stop the tool."""


class LedgerOrder(Protocol):
    """What the kill switch reads of an order in the ledger."""

    @property
    def client_order_id(self) -> str:
        """Return the id that travels in IB's `orderRef`."""
        ...

    @property
    def batch_id(self) -> str:
        """Return the batch the order belongs to."""
        ...

    @property
    def state(self) -> OrderState | None:
        """Return the order's state, or None while its batch is not sent."""
        ...


class KillLedger(Protocol):
    """The ledger's calls the kill switch uses; the ledger itself fits."""

    def set_kill_switch(
        self, account: str, *, is_set: bool, reason: str, at: datetime
    ) -> None:
        """Set or clear the account's kill switch, with the reason."""
        ...

    def kill_switch_is_set(self, account: str) -> bool:
        """Tell whether the account's kill switch is set."""
        ...

    def kill_switch_mark(self, account: str) -> int:
        """Return a mark of the account's last kill-switch record."""
        ...

    def clear_kill_switch(
        self, account: str, *, mark: int, reason: str, at: datetime
    ) -> bool:
        """Clear the kill switch unless a record was written since the mark."""
        ...

    def account_orders(self, account: str) -> Sequence[LedgerOrder]:
        """Return every order of the account."""
        ...

    def record_cancel_request(self, client_order_id: str, *, at: datetime) -> None:
        """Record that a cancel is about to be sent for an unfinished order."""
        ...


@dataclass(frozen=True, slots=True)
class Timing:
    """How long each step of the tool waits."""

    term_seconds: float
    """After SIGTERM, how long the run gets to end before SIGKILL."""
    lock_seconds: float
    """How long to wait for the run lock."""
    quiet_seconds: float
    """How far apart the two lists without a program order must be; the
    acknowledgment timeout, since an order sent just before the kill can
    take that long to appear."""
    limit_seconds: float
    """When the cancelling gives up."""
    poll_seconds: float
    """The pause between two lists."""

    def __post_init__(self) -> None:
        """Refuse a wait that is not a number of seconds the tool can keep.

        A bad value is found here, before the flag is set or a run is
        signalled, and not in the middle of the tool.
        """
        for name in (
            'term_seconds',
            'lock_seconds',
            'quiet_seconds',
            'limit_seconds',
            'poll_seconds',
        ):
            value = getattr(self, name)
            if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
                message = f'{name} must be a number of seconds, zero or more'
                raise ValueError(message)
        if self.lock_seconds > MAX_WAIT_SECONDS:
            message = f'lock_seconds must be at most {MAX_WAIT_SECONDS:g}'
            raise ValueError(message)
        if self.poll_seconds <= 0:
            message = 'poll_seconds must be more than zero'
            raise ValueError(message)
        if self.limit_seconds < self.quiet_seconds:
            # Two lists that far apart could never both be read.
            message = 'limit_seconds must be at least quiet_seconds'
            raise ValueError(message)


def _silent(line: str) -> None:
    """Show nothing."""
    del line


@dataclass(frozen=True, slots=True)
class Tools:
    """What the tool works with; a test replaces each."""

    open_canceller: Callable[[int], Canceller]
    """Return a canceller, not yet connected, for one client id."""
    now: Callable[[], datetime]
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    send_signal: Callable[[int, int], None] = os.kill
    say: Callable[[str], None] = _silent
    """Show one line of progress; the tool can run for minutes."""
    ledger_errors: tuple[type[Exception], ...] = (OSError, ValueError)
    """How a write to the ledger can fail; the caller adds its database's
    own error, which this module does not import."""


@dataclass(frozen=True, slots=True)
class CancelReport:
    """What the cancelling did and what it could not confirm."""

    cancels_sent: tuple[str, ...]
    """The `orderRef` of each order a cancel was sent for, in order."""
    still_listed: tuple[str, ...] | None
    """Program orders IB listed at the last look, or None when that look
    failed and it is not known what IB lists."""
    unsettled: tuple[str, ...]
    """Orders the ledger holds as `planned` or `submit_unknown`: IB may yet
    list one of them."""
    quiet: bool
    """Whether two lists, far enough apart, both showed no program order."""
    problem: str
    """What failed at the last look, or kept the tool from the run lock; an
    empty text when nothing did. A failure that a later look got past is
    not kept."""

    @property
    def confirmed(self) -> bool:
        """Tell whether no program order is working, as far as IB and the ledger say."""
        return (
            self.quiet
            and self.still_listed == ()
            and not self.unsettled
            and not self.problem
        )


def end_run(lock_path: Path, timing: Timing, tools: Tools) -> RunLock:
    """End the run that holds the lock, if one does, and take the lock (step 1).

    The holder is asked again before each signal, so a process id that was
    reused in between is never signalled. Raises `RunLockHeldError` when the
    lock cannot be had: the kernel does not name the holder, a signal is not
    allowed, or the holder outlives SIGKILL.
    """
    pid = holder(lock_path)
    if pid is not None and pid != os.getpid():
        _signal(tools, lock_path, pid, signal.SIGTERM)
        deadline = tools.monotonic() + timing.term_seconds
        while holder(lock_path) == pid and tools.monotonic() < deadline:
            tools.sleep(min(timing.poll_seconds, 0.05))
        if holder(lock_path) == pid:
            _signal(tools, lock_path, pid, signal.SIGKILL)
    return RunLock.acquire(lock_path, wait_seconds=timing.lock_seconds)


def _signal(tools: Tools, lock_path: Path, pid: int, number: int) -> None:
    """Send one signal to the lock's holder; a holder that is gone is fine."""
    try:
        tools.send_signal(pid, number)
    except ProcessLookupError:
        return
    except PermissionError:
        raise RunLockHeldError(lock_path, pid) from None


def _program_refs(orders: Sequence[LedgerOrder]) -> Callable[[str], bool]:
    """Return the test for an `orderRef` that carries one of the account's batch ids."""
    known = {order.client_order_id for order in orders}
    prefixes = tuple({f'{order.batch_id}-' for order in orders})

    def is_program_order(order_ref: str) -> bool:
        return order_ref in known or order_ref.startswith(prefixes)

    return is_program_order


class _Cancelling:
    """Steps 2 and 3 over an account's open orders, one look at a time."""

    def __init__(
        self,
        account: str,
        client_id: int,
        ledger: KillLedger,
        tools: Tools,
        only: str | None,
    ) -> None:
        self._account = account
        self._client_id = client_id
        self._ledger = ledger
        self._tools = tools
        self._only = only
        self.sent: list[str] = []
        self.problems: list[str] = []
        """What failed during the last look."""
        self.unrecorded: list[str] = []
        """Cancels the ledger could not record; kept over every look."""
        self._asked: set[tuple[str, int | None, int | None]] = set()

    def _wanted(self) -> Callable[[str], bool]:
        """Return the test for the orders this pass is to cancel."""
        only = self._only
        if only is not None:
            return lambda order_ref: order_ref == only
        return _program_refs(self._ledger.account_orders(self._account))

    def look(self) -> list[ListedOrder] | None:
        """List the open orders and cancel the wanted ones not yet asked for.

        Returns the wanted orders IB lists, or None when the list could not
        be read. The list is read under the configured client id. Orders
        placed under another client id are cancelled over a connection under
        that one, one connection at a time. A connection or a cancel that
        fails is noted in `problems` and the rest goes on.
        """
        self.problems = []
        wanted = self._wanted()
        waiting = [self._client_id]
        tried: set[int] = set()
        listed: list[ListedOrder] | None = None
        while waiting:
            client_id = waiting.pop(0)
            tried.add(client_id)
            orders = self._look_as(client_id, wanted)
            if client_id == self._client_id:
                listed = orders
            for order in orders or []:
                other = order.client_id
                if other is not None and other not in tried | set(waiting):
                    waiting.append(other)
        return listed

    def _look_as(
        self, client_id: int, wanted: Callable[[str], bool]
    ) -> list[ListedOrder] | None:
        """Connect under one client id, list, and cancel that client's wanted orders."""
        try:
            canceller = self._tools.open_canceller(client_id)
            canceller.connect()
        except (BrokerError, OSError) as error:
            self._problem(f'client id {client_id}', error)
            return None
        orders: list[ListedOrder] | None = None
        try:
            orders = [o for o in canceller.listed_orders() if wanted(o.order_ref)]
            # A connection sends only so many cancels; the orders beyond are
            # neither recorded nor sent now and wait for the next look.
            left = MAX_CANCELS_PER_CONNECTION
            for order in orders:
                if left and order.client_id == client_id:
                    left -= self._cancel(canceller, order)
        except (BrokerError, OSError) as error:
            self._problem(f'client id {client_id}', error)
            orders = None
        try:
            canceller.disconnect()
        except Exception as error:  # noqa: BLE001 - a failed goodbye must not end the kill
            self._problem(f'the disconnect of client id {client_id}', error)
        return orders

    def _problem(self, where: str, error: Exception) -> None:
        """Note a failure; an error that is not the broker's own shows only its kind."""
        text = str(error) if isinstance(error, BrokerError) else type(error).__name__
        self.problems.append(f'{where}: {text}')

    def _cancel(self, canceller: Canceller, order: ListedOrder) -> int:
        """Record a cancel in the ledger, then send it; return how many were tried.

        An order is asked for once; a cancel that could not be sent is tried
        again at the next look.
        """
        key = (order.order_ref, order.client_id, order.order_id)
        if key in self._asked or order.order_id is None:
            return 0
        try:
            states = {
                held.client_order_id: held.state
                for held in self._ledger.account_orders(self._account)
            }
            # An order the ledger does not know, or holds as final, is cancelled
            # all the same: IB lists it as open under one of the program's ids.
            if states.get(order.order_ref) in UNFINISHED_ORDER_STATES:
                self._ledger.record_cancel_request(
                    order.order_ref, at=self._tools.now()
                )
        except Exception as error:  # noqa: BLE001 - the cancel matters more than its record
            note = (
                f'the ledger record of the cancel of {order.order_ref}: '
                f'{type(error).__name__}'
            )
            if note not in self.unrecorded:
                self.unrecorded.append(note)
        try:
            canceller.cancel(order)
        except BrokerError as error:
            self._problem(f'the cancel of {order.order_ref}', error)
            return 1
        self._asked.add(key)
        self.sent.append(order.order_ref)
        return 1


def cancel_orders(
    account: str,
    client_id: int,
    ledger: KillLedger,
    timing: Timing,
    tools: Tools,
    *,
    only: str | None = None,
) -> CancelReport:
    """Cancel the account's program orders IB lists, or the one named (steps 2 to 4).

    It reads the list, cancels, and reads again until two lists at least
    `quiet_seconds` apart show none of them, or `limit_seconds` have passed.
    A look that fails does not end it: the next look tries again, and the
    report holds what the last look could not do.
    """
    cancelling = _Cancelling(account, client_id, ledger, tools, only)
    started = tools.monotonic()
    quiet_since: float | None = None
    listed: list[ListedOrder] | None = None
    quiet = False
    looks = 0
    while True:
        listed = cancelling.look()
        looks += 1
        count = 'an unknown number of' if listed is None else str(len(listed))
        tools.say(
            f'look {looks}: IB lists {count} program orders; '
            f'{len(cancelling.sent)} cancels sent so far'
        )
        moment = tools.monotonic()
        if listed or listed is None or cancelling.problems:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = moment
        elif moment - quiet_since >= timing.quiet_seconds:
            quiet = True
            break
        left = timing.limit_seconds - (moment - started)
        if left <= 0:
            break
        tools.sleep(min(timing.poll_seconds, left))
    unsettled = tuple(
        order.client_order_id
        for order in ledger.account_orders(account)
        if order.state in _UNSETTLED and only in {None, order.client_order_id}
    )
    return CancelReport(
        cancels_sent=tuple(cancelling.sent),
        still_listed=(
            None if listed is None else tuple(order.order_ref for order in listed)
        ),
        unsettled=unsettled,
        quiet=quiet,
        problem='; '.join([*cancelling.unrecorded, *cancelling.problems]),
    )


def kill(
    account: str,
    client_id: int,
    reason: str,
    ledger: KillLedger,
    lock_path: Path,
    timing: Timing,
    tools: Tools,
) -> CancelReport:
    """Set the account's kill switch and cancel its program orders (steps 1 to 4).

    The flag is set first, so a run that cannot be ended still sends nothing
    more. When the run lock cannot be had, the cancelling is tried all the
    same and the report says that nothing is confirmed.
    """
    ledger.set_kill_switch(
        account, is_set=True, reason=reason or NO_REASON, at=tools.now()
    )
    tools.say('the kill switch is set')
    try:
        lock = end_run(lock_path, timing, tools)
    except (RunLockHeldError, OSError) as error:
        # A lock file that cannot be opened is no reason to leave orders working.
        no_lock = (
            _NO_LOCK
            if isinstance(error, RunLockHeldError)
            else f'the run lock could not be used: {type(error).__name__}'
        )
        tools.say(f'{no_lock}; cancelling all the same')
        report = cancel_orders(account, client_id, ledger, timing, tools)
        # Without the lock a clearing may be anywhere. One more record undoes
        # a clearing that finished and outdates the mark of one that has not.
        failed = _set_again(account, reason, ledger, tools, always=True)
        return _noting(_noting(report, no_lock), failed)
    with lock:
        # A clearing that held the run lock when the flag was set may have
        # cleared it since. Under the lock no clearing can follow. When the
        # flag cannot be set again, the cancels are sent all the same.
        failed = _set_again(account, reason, ledger, tools)
        return _noting(cancel_orders(account, client_id, ledger, timing, tools), failed)


def _noting(report: CancelReport, note: str) -> CancelReport:
    """Return the report with one more thing that failed, so that it is not confirmed."""
    if not note:
        return report
    return CancelReport(
        report.cancels_sent,
        report.still_listed,
        report.unsettled,
        report.quiet,
        f'{note}; {report.problem}' if report.problem else note,
    )


def _set_again(
    account: str,
    reason: str,
    ledger: KillLedger,
    tools: Tools,
    *,
    always: bool = False,
) -> str:
    """Set the kill switch once more if a clearing took it back; say what failed.

    With `always` a record is written also when the flag is still set.
    """
    try:
        was_set = ledger.kill_switch_is_set(account)
        if was_set and not always:
            return ''
        ledger.set_kill_switch(
            account, is_set=True, reason=reason or NO_REASON, at=tools.now()
        )
    except tools.ledger_errors as error:
        failed = (
            'the kill switch may have been cleared meanwhile and could not be '
            f'looked at or set again ({type(error).__name__})'
        )
        tools.say(failed)
        return failed
    if not was_set:
        tools.say('the kill switch was cleared meanwhile and is set again')
    return ''


def cancel_one(
    account: str,
    client_id: int,
    client_order_id: str,
    ledger: KillLedger,
    lock_path: Path,
    timing: Timing,
    tools: Tools,
) -> CancelReport:
    """Cancel one named order without setting the flag.

    It waits for the run lock instead of ending a run, and raises
    `RunLockHeldError` when the wait is over. An order the ledger does not
    hold for the account is refused with `ValueError`.
    """
    known = {order.client_order_id for order in ledger.account_orders(account)}
    if client_order_id not in known:
        message = f'order {client_order_id} is not an order of this account'
        raise ValueError(message)
    with RunLock.acquire(lock_path, wait_seconds=timing.lock_seconds):
        return cancel_orders(
            account, client_id, ledger, timing, tools, only=client_order_id
        )


@dataclass(frozen=True, slots=True)
class ClearReport:
    """Whether the kill switch was cleared, and what stood in the way."""

    cleared: bool
    still_listed: tuple[str, ...] | None
    """The program orders IB listed, or None when IB could not be asked."""
    unsettled: tuple[str, ...]
    problem: str


def clear(
    account: str,
    client_id: int,
    reason: str,
    ledger: KillLedger,
    lock_path: Path,
    timing: Timing,
    tools: Tools,
    *,
    mark: int | None = None,
) -> ClearReport:
    """Clear the account's kill switch, if nothing of the program is open.

    `mark` is the kill-switch record the caller saw set and means to clear;
    without it the last record is taken once the lock is held. A record
    written after the mark keeps the flag.

    It waits for the run lock and raises `RunLockHeldError` when the wait is
    over. It clears only when IB lists no program order and the ledger holds
    no order as `planned` or `submit_unknown`, and records the reason.
    """
    with RunLock.acquire(lock_path, wait_seconds=timing.lock_seconds):
        if mark is None:
            mark = ledger.kill_switch_mark(account)
        orders = ledger.account_orders(account)
        is_program_order = _program_refs(orders)
        unsettled = tuple(
            order.client_order_id for order in orders if order.state in _UNSETTLED
        )
        listed: tuple[str, ...] | None = None
        problem = ''
        try:
            canceller = tools.open_canceller(client_id)
            canceller.connect()
            try:
                listed = tuple(
                    order.order_ref
                    for order in canceller.listed_orders()
                    if is_program_order(order.order_ref)
                )
            finally:
                canceller.disconnect()
        except BrokerError as error:
            listed = None
            problem = str(error)
        except OSError as error:
            listed = None
            problem = type(error).__name__
        cleared = listed == () and not unsettled
        if cleared and not ledger.clear_kill_switch(
            account, mark=mark, reason=reason or NO_REASON, at=tools.now()
        ):
            # A kill came in while this looked, since it does not wait for
            # the lock; or another clearing did, and the flag is off already.
            cleared = False
            problem = 'another kill-switch record was written while this looked'
        return ClearReport(cleared, listed, unsettled, problem)
