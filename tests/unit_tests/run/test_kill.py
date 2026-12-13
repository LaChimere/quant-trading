"""The kill switch, the single-order cancel and the clearing (design section 4.4).

The ledger is the real one and IB is the simulated one. The tests that end a
run start a real process that holds the run lock.
"""

import os
import signal
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from quant_trading.broker.port import (
    MAX_CANCELS_PER_CONNECTION,
    AccountSummary,
    BrokerError,
    BrokerOrder,
    ListedOrder,
)
from quant_trading.ledger.store import (
    MARKET_ON_OPEN,
    Ledger,
    NewBatch,
    NewOrder,
    OrderUpdate,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import BatchState, OrderState, Source
from quant_trading.run import kill
from quant_trading.run.lock import RunLock, RunLockHeldError, holder
from tests.simulation.broker import CONNECT, LIST_ORDERS, SimulatedIb, load, save
from tests.simulation.canceller import PENDING, TOO_LATE, SimulatedCanceller
from tests.simulation.submitter import fill

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from quant_trading.broker.port import Canceller

ROOT = Path(__file__).resolve().parents[3]
ACCOUNT = 'DU0000001'
SPY = 756733
CONTRACTS = (SPY, 320227571, 43645865)
BATCH = 'qt-sim-20261211-1'
CLIENT = 17
NOW = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)
SUMMARY = AccountSummary('INDIVIDUAL', 'USD', Decimal(1000), Decimal(900), Decimal(900))
TIMING = kill.Timing(
    term_seconds=5, lock_seconds=0.2, quiet_seconds=5, limit_seconds=30, poll_seconds=1
)


def listed(
    number: int,
    *,
    client_id: int = CLIENT,
    batch: str = BATCH,
    status: str = 'Submitted',
) -> BrokerOrder:
    """Return an order of the batch as the simulated IB lists it."""
    return BrokerOrder(
        f'{batch}-{number}', 900000 + number, number, client_id, SPY, Side.BUY, 1,
        'MKT', 'OPG', status, 0,
    )  # fmt: skip


BY_HAND = BrokerOrder('', 7, 0, 0, SPY, Side.SELL, 1, 'LMT', 'DAY', 'Submitted', 0)


class Clock:
    """A clock that moves only when the tool sleeps."""

    def __init__(self) -> None:
        """Start at zero with nothing to do while asleep."""
        self.at = 0.0
        self.while_asleep: list[Callable[[float], None]] = []

    def monotonic(self) -> float:
        """Return the made-up time."""
        return self.at

    def sleep(self, seconds: float) -> None:
        """Move the time on and let the test change the world."""
        self.at += seconds
        for change in self.while_asleep:
            change(self.at)


class World:
    """A ledger, a simulated IB and the tools the kill switch works with."""

    def __init__(self, directory: Path) -> None:
        """Create an empty ledger and an IB without orders."""
        self.state_path = directory / 'ib.json'
        self.lock_path = directory / 'run.lock'
        self.ledger_path = directory / 'ledger.sqlite'
        self.ledger = Ledger.create(self.ledger_path)
        self.clock = Clock()
        self.connections: list[int] = []
        self.lock_holders: list[int | None] = []
        self.signals: list[tuple[int, int]] = []
        save(SimulatedIb([ACCOUNT], SUMMARY), self.state_path)
        self.tools = kill.Tools(
            open_canceller=self.open_canceller,
            now=lambda: NOW,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            send_signal=self.send_signal,
            ledger_errors=(OSError, ValueError, sqlite3.Error),
        )

    def open_canceller(self, client_id: int) -> SimulatedCanceller:
        """Hand out a simulated canceller and note the client id and the lock's holder."""
        self.connections.append(client_id)
        self.lock_holders.append(holder(self.lock_path))
        return SimulatedCanceller(self.state_path, ACCOUNT, client_id=client_id)

    def send_signal(self, pid: int, number: int) -> None:
        """Note a signal and send it."""
        self.signals.append((pid, number))
        os.kill(pid, number)

    def batch(self, orders: int, *states: OrderState, batch: str = BATCH) -> None:
        """Record a sent batch whose orders are in the given states, else submitted."""
        self.ledger.create_batch(
            NewBatch(
                batch_id=batch,
                account=ACCOUNT,
                manual=False,
                evaluation_day=date(2026, 12, 11),
                fill_session=date(2026, 12, 14),
                cutoff=datetime(2026, 12, 14, 14, 28, tzinfo=UTC),
                capital=Decimal(5000),
                config_version=1,
                config_hash='c0ffee',
                snapshots=(),
                targets=(),
                orders=tuple(
                    NewOrder(
                        f'{batch}-{n}',
                        Order(CONTRACTS[n - 1], Side.BUY, 1),
                        MARKET_ON_OPEN,
                    )
                    for n in range(1, orders + 1)
                ),
            ),
            at=NOW,
        )
        self.ledger.set_batch_state(batch, BatchState.APPROVED, at=NOW)
        self.ledger.plan_orders(batch, at=NOW)
        for number in range(1, orders + 1):
            state = states[number - 1] if number <= len(states) else None
            self.set_state(f'{batch}-{number}', state or OrderState.SUBMITTED)

    def set_state(self, client_order_id: str, state: OrderState) -> None:
        """Move a planned order on as the submitting run or IB's record would."""
        if state is OrderState.PLANNED:
            return
        by_run = state in {OrderState.SUBMITTED, OrderState.SUBMIT_UNKNOWN}
        if not by_run:
            self.set_state(client_order_id, OrderState.SUBMITTED)
        source = Source.SUBMITTING_RUN if by_run else Source.IB_RECORD
        self.ledger.set_order_state(
            client_order_id, OrderUpdate(state, 0, source), at=NOW
        )

    def ib(self, *orders: BrokerOrder, **script: str) -> None:
        """Put open orders into the simulated IB, with a script for their cancels."""
        state = load(self.state_path)
        state.open_orders.extend(orders)
        state.cancellations.update(script)
        save(state, self.state_path)

    def fail(self, *names: str) -> None:
        """Say which calls of the simulated IB fail from now on."""
        state = load(self.state_path)
        state.failing = set(names)
        save(state, self.state_path)

    def tools_with(self, open_canceller: Callable[[int], Canceller]) -> kill.Tools:
        """Return the world's tools with another way to open a canceller."""
        return kill.Tools(
            open_canceller=open_canceller,
            now=lambda: NOW,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            send_signal=self.send_signal,
        )

    def open_refs(self) -> list[str]:
        """Return the references IB still lists as open."""
        return [order.order_ref for order in load(self.state_path).open_orders]

    def cancel_requested(self) -> list[str]:
        """Return the orders the ledger holds a cancel request for."""
        return [
            order.client_order_id
            for order in self.ledger.account_orders(ACCOUNT)
            if order.cancel_requested_at is not None
        ]

    def set_switch(self) -> kill.CancelReport:
        """Set the kill switch as the command would."""
        return kill.kill(
            ACCOUNT, CLIENT, 'drill', self.ledger, self.lock_path, TIMING, self.tools
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """Return a fresh world and close its ledger afterwards."""
    made = World(tmp_path)
    yield made
    made.ledger.close()


def test_the_kill_switch_sets_the_flag_and_cancels_every_program_order(world: World):
    """The orders are gone from IB, each cancel is in the ledger, and it is confirmed."""
    world.batch(2)
    world.ib(listed(1), BY_HAND, listed(2, status='Inactive'))

    report = world.set_switch()

    assert world.ledger.kill_switch_is_set(ACCOUNT) is True
    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-2')
    assert (report.still_listed, report.unsettled, report.problem) == ((), (), '')
    assert report.quiet is True
    assert report.confirmed is True
    assert world.open_refs() == ['']
    assert world.cancel_requested() == [f'{BATCH}-1', f'{BATCH}-2']
    assert [order.status for order in load(world.state_path).completed_orders] == [
        'Cancelled',
        'Cancelled',
    ]


def test_with_nothing_open_it_confirms_after_two_looks_far_enough_apart(world: World):
    """One empty list is not enough: an order sent just before can still appear."""
    report = world.set_switch()

    assert report.confirmed is True
    assert report.cancels_sent == ()
    assert world.clock.at == TIMING.quiet_seconds
    assert len(world.connections) == TIMING.quiet_seconds + 1


def test_the_flag_is_set_and_committed_before_the_run_is_signalled(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """Another connection to the ledger, as the run has one, reads the flag by then."""
    run_holding_the_lock('polite')
    seen: list[bool] = []

    def send(pid: int, number: int) -> None:
        other = Ledger.open(world.ledger_path)
        try:
            seen.append(other.kill_switch_is_set(ACCOUNT))
        finally:
            other.close()
        os.kill(pid, number)

    timing, tools = real_time(world, term_seconds=10)
    tools = kill.Tools(tools.open_canceller, tools.now, send_signal=send)

    kill.kill(ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, timing, tools)

    assert seen == [True]


def test_a_clearing_between_the_flag_and_the_lock_does_not_undo_the_kill(world: World):
    """The flag is set before the lock is taken; a clearing in between is set again."""
    said: list[str] = []

    def say(line: str) -> None:
        said.append(line)
        if line == 'the kill switch is set':
            cleared = kill.clear(
                ACCOUNT, CLIENT, 'too early', world.ledger, world.lock_path, TIMING,
                world.tools,
            )  # fmt: skip
            assert cleared.cleared

    report = kill.kill(
        ACCOUNT,
        CLIENT,
        'drill',
        world.ledger,
        world.lock_path,
        TIMING,
        replace(world.tools, say=say),
    )

    assert report.confirmed
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True
    assert 'the kill switch was cleared meanwhile and is set again' in said


def test_a_clearing_that_began_before_a_kill_leaves_its_flag(world: World):
    """The clearing holds the lock and has looked; a kill it cannot wait for sets the flag."""
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='first', at=NOW)

    def during_the_look(client_id: int) -> SimulatedCanceller:
        world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='second', at=NOW)
        return world.open_canceller(client_id)

    report = kill.clear(
        ACCOUNT,
        CLIENT,
        'all clear',
        world.ledger,
        world.lock_path,
        TIMING,
        replace(world.tools, open_canceller=during_the_look),
    )

    assert not report.cleared
    assert report.problem == 'another kill-switch record was written while this looked'
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


def test_a_clearing_clears_only_the_record_its_caller_saw(world: World):
    """The command saw the first kill; a second one before the lock is kept."""
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='first', at=NOW)
    seen = world.ledger.kill_switch_mark(ACCOUNT)
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='second', at=NOW)

    report = kill.clear(
        ACCOUNT, CLIENT, 'all clear', world.ledger, world.lock_path, TIMING,
        world.tools, mark=seen,
    )  # fmt: skip

    assert not report.cleared
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


def test_a_flag_that_cannot_be_set_again_does_not_hold_the_cancels_back(world: World):
    """The ledger is busy when kill looks again: the order is cancelled, nothing confirmed."""
    world.batch(1)
    writer = sqlite3.connect(world.ledger_path)
    world.ledger._db.execute('PRAGMA busy_timeout=1')  # a short wait

    def say(line: str) -> None:
        if line == 'the kill switch is set':
            cleared = kill.clear(
                ACCOUNT, CLIENT, 'too early', world.ledger, world.lock_path, TIMING,
                world.tools,
            )  # fmt: skip
            assert cleared.cleared
            world.ib(listed(1))
            writer.execute('BEGIN IMMEDIATE')

    try:
        report = kill.kill(
            ACCOUNT,
            CLIENT,
            'drill',
            world.ledger,
            world.lock_path,
            TIMING,
            replace(world.tools, say=say),
        )
    finally:
        writer.close()

    assert report.cancels_sent == (f'{BATCH}-1',)
    assert not report.confirmed
    assert 'could not be looked at or set again' in report.problem


def test_the_tool_holds_the_run_lock_while_it_cancels_and_gives_it_back(world: World):
    """No run can start while the cancels are out."""
    world.batch(1)
    world.ib(listed(1))

    world.set_switch()

    assert set(world.lock_holders) == {os.getpid()}
    assert holder(world.lock_path) is None


def test_an_order_that_appears_late_is_cancelled_too(world: World):
    """The count of quiet looks starts again after an order showed up."""
    world.batch(2)
    world.ib(listed(1))

    def appear(at: float) -> None:
        if at == 3:
            world.ib(listed(2))

    world.clock.while_asleep.append(appear)

    report = world.set_switch()

    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-2')
    assert report.confirmed is True
    assert world.open_refs() == []
    # Quiet from the look at second 4 on, confirmed five seconds later.
    assert world.clock.at == 9


@pytest.mark.parametrize(
    ('answer', 'status'), [(TOO_LATE, 'Submitted'), (PENDING, 'PendingCancel')]
)
def test_an_order_ib_keeps_listing_is_not_confirmed_and_is_asked_for_once(
    world: World, answer: str, status: str
):
    """A cancel counts only when IB's list no longer shows the order."""
    world.batch(2)
    world.ib(listed(1), listed(2), **{f'{BATCH}-1': answer})

    report = world.set_switch()

    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-2')
    assert report.still_listed == (f'{BATCH}-1',)
    assert (report.quiet, report.confirmed) == (False, False)
    assert world.clock.at == TIMING.limit_seconds
    state = load(world.state_path)
    assert [order.status for order in state.open_orders] == [status]
    assert state.cancels_received == [f'{BATCH}-1', f'{BATCH}-2']


@pytest.mark.parametrize('state', [OrderState.PLANNED, OrderState.SUBMIT_UNKNOWN])
def test_an_order_that_may_yet_reach_ib_keeps_it_from_confirming(
    world: World, state: OrderState
):
    """IB shows nothing, and still the tool cannot say that nothing is working."""
    world.batch(2, OrderState.SUBMITTED, state)

    report = world.set_switch()

    assert report.quiet is True
    assert report.unsettled == (f'{BATCH}-2',)
    assert report.confirmed is False


def test_an_order_under_another_client_id_is_cancelled_under_that_id(world: World):
    """IB takes a cancel only from the client id that placed the order."""
    world.batch(2)
    world.ib(listed(1), listed(2, client_id=23))

    report = world.set_switch()

    assert world.connections[:2] == [CLIENT, 23]
    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-2')
    assert report.confirmed is True
    assert world.open_refs() == []


def test_an_order_without_a_usable_id_is_reported_as_still_listed(world: World):
    """It cannot be cancelled by the tool, and the tool says so."""
    world.batch(1)
    world.ib(BrokerOrder(f'{BATCH}-1', 0, 0, 0, SPY, Side.BUY, 1, 'MKT', 'OPG', 'x', 0))

    report = world.set_switch()

    assert report.cancels_sent == ()
    assert report.still_listed == (f'{BATCH}-1',)
    assert report.confirmed is False


def test_an_open_order_of_a_program_batch_is_cancelled_whatever_the_ledger_says(
    world: World,
):
    """An order the ledger holds as final, and one it does not know, are cancelled."""
    world.batch(1, OrderState.EXPIRED)
    world.ib(listed(1), listed(9))

    report = world.set_switch()

    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-9')
    assert world.open_refs() == []
    assert world.cancel_requested() == []
    assert report.confirmed is True


def test_an_order_of_no_program_batch_is_left_alone(world: World):
    """Another batch id, the batch id without a number, and a reference that only starts alike."""
    world.batch(1)
    others = [
        listed(1, batch='qt-other-20261211-1'),
        BrokerOrder(BATCH, 5, 5, CLIENT, SPY, Side.BUY, 1, 'MKT', 'OPG', 'x', 0),
        BrokerOrder(
            f'{BATCH}1-1', 6, 6, CLIENT, SPY, Side.BUY, 1, 'MKT', 'OPG', 'x', 0
        ),
    ]
    world.ib(*others)

    report = world.set_switch()

    assert report.cancels_sent == ()
    assert report.confirmed is True
    assert len(world.open_refs()) == len(others)


@pytest.mark.parametrize('failing', [CONNECT, LIST_ORDERS])
def test_while_the_list_cannot_be_read_nothing_is_known_and_the_tool_keeps_trying(
    world: World, failing: str
):
    """The report does not say that nothing is listed; it says it is not known."""
    world.batch(1)
    world.ib(listed(1))
    world.fail(failing)

    report = world.set_switch()

    assert report.still_listed is None
    assert report.cancels_sent == ()
    assert report.problem.startswith('client id 17: ')
    assert report.confirmed is False
    assert world.clock.at == TIMING.limit_seconds
    assert len(world.connections) == TIMING.limit_seconds + 1
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True
    assert world.open_refs() == [f'{BATCH}-1']


def test_a_connection_that_fails_at_first_is_tried_again(world: World):
    """As when the Gateway still holds the client id of the run that was just ended."""
    world.batch(1)
    world.ib(listed(1))
    world.fail(CONNECT)
    world.clock.while_asleep.append(lambda at: world.fail() if at == 2 else None)

    report = world.set_switch()

    assert report.cancels_sent == (f'{BATCH}-1',)
    assert (report.still_listed, report.problem) == ((), '')
    assert report.confirmed is True
    assert world.open_refs() == []


def test_a_look_that_fails_later_starts_the_quiet_time_again(world: World):
    """Two lists without an order count only with nothing failing between them."""
    world.batch(1)
    world.ib(listed(1))

    def fail_once(at: float) -> None:
        world.fail(LIST_ORDERS) if at == 3 else world.fail()

    world.clock.while_asleep.append(fail_once)

    report = world.set_switch()

    assert report.confirmed is True
    # Quiet from second 1, lost at second 3, quiet again from 4, confirmed at 9.
    assert world.clock.at == 9


def test_a_cancel_that_fails_does_not_keep_the_others_from_being_sent(world: World):
    """Each order is tried, and the one that failed is tried again at every look."""
    world.batch(3)
    world.ib(listed(1), listed(2), listed(3))
    refused: list[str] = []

    class Refusing(SimulatedCanceller):
        @override
        def cancel(self, order: ListedOrder) -> None:
            if order.order_ref == f'{BATCH}-1':
                refused.append(order.order_ref)
                message = 'IB refused the request for the cancel (error 0)'
                raise BrokerError(message)
            super().cancel(order)

    tools = world.tools_with(
        lambda client_id: Refusing(world.state_path, ACCOUNT, client_id=client_id)
    )

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, TIMING, tools
    )

    assert report.cancels_sent == (f'{BATCH}-2', f'{BATCH}-3')
    assert report.still_listed == (f'{BATCH}-1',)
    assert report.problem == (
        f'the cancel of {BATCH}-1: IB refused the request for the cancel (error 0)'
    )
    assert report.confirmed is False
    assert len(refused) == TIMING.limit_seconds + 1
    assert world.open_refs() == [f'{BATCH}-1']
    # The cancel is in the ledger before it is sent, also when sending fails.
    assert world.cancel_requested() == [f'{BATCH}-1', f'{BATCH}-2', f'{BATCH}-3']


def test_a_client_id_that_cannot_connect_does_not_keep_the_next_from_being_tried(
    world: World,
):
    """Orders under three client ids, the second of which cannot connect."""
    world.batch(3)
    world.ib(listed(1), listed(2, client_id=23), listed(3, client_id=29))

    def open_canceller(client_id: int) -> SimulatedCanceller:
        if client_id == 23:
            raise ConnectionRefusedError(ACCOUNT)
        return SimulatedCanceller(world.state_path, ACCOUNT, client_id=client_id)

    report = kill.kill(
        ACCOUNT,
        CLIENT,
        'drill',
        world.ledger,
        world.lock_path,
        TIMING,
        world.tools_with(open_canceller),
    )

    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-3')
    assert report.still_listed == (f'{BATCH}-2',)
    assert report.problem == 'client id 23: ConnectionRefusedError'
    assert ACCOUNT not in report.problem
    assert report.confirmed is False


def test_a_cancel_the_ledger_cannot_record_is_sent_all_the_same(world: World):
    """Taking the order back matters more than the note of it."""
    world.batch(2)
    world.ib(listed(1), listed(2))

    class Unwritable:
        def set_kill_switch(
            self, account: str, *, is_set: bool, reason: str, at: datetime
        ) -> None:
            world.ledger.set_kill_switch(account, is_set=is_set, reason=reason, at=at)

        def kill_switch_is_set(self, account: str) -> bool:
            return world.ledger.kill_switch_is_set(account)

        def kill_switch_mark(self, account: str) -> int:
            return world.ledger.kill_switch_mark(account)

        def clear_kill_switch(
            self, account: str, *, mark: int, reason: str, at: datetime
        ) -> bool:
            return world.ledger.clear_kill_switch(
                account, mark=mark, reason=reason, at=at
            )

        def account_orders(self, account: str) -> Sequence[kill.LedgerOrder]:
            return world.ledger.account_orders(account)

        def record_cancel_request(self, client_order_id: str, *, at: datetime) -> None:
            message = f'{client_order_id} cannot be recorded at {at}'
            raise OSError(message)

    report = kill.kill(
        ACCOUNT,
        CLIENT,
        'drill',
        Unwritable(),
        world.lock_path,
        TIMING,
        world.tools,
    )

    assert report.cancels_sent == (f'{BATCH}-1', f'{BATCH}-2')
    assert world.open_refs() == []
    assert world.cancel_requested() == []
    # What the ledger does not hold is not confirmed, whatever later looks show.
    assert report.confirmed is False
    assert report.problem == (
        f'the ledger record of the cancel of {BATCH}-1: OSError; '
        f'the ledger record of the cancel of {BATCH}-2: OSError'
    )


def test_an_order_that_fills_while_its_cancel_is_on_the_way_is_simply_gone(
    world: World,
):
    """The cancel is sent and finds nothing; the next lists show no order."""
    world.batch(1)
    world.ib(listed(1))

    class Racing(SimulatedCanceller):
        @override
        def cancel(self, order: ListedOrder) -> None:
            state = load(world.state_path)
            fill(
                state,
                order.order_ref,
                price=Decimal(500),
                at=NOW,
                execution_id='e1',
            )
            save(state, world.state_path)
            super().cancel(order)

    tools = world.tools_with(
        lambda client_id: Racing(world.state_path, ACCOUNT, client_id=client_id)
    )

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, TIMING, tools
    )

    assert report.cancels_sent == (f'{BATCH}-1',)
    assert report.confirmed is True
    state = load(world.state_path)
    assert [order.status for order in state.completed_orders] == ['Filled']


def test_an_empty_reason_does_not_keep_the_switch_from_being_set(world: World):
    """A placeholder is recorded instead."""
    report = kill.kill(
        ACCOUNT, CLIENT, '', world.ledger, world.lock_path, TIMING, world.tools
    )

    assert report.confirmed is True
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


@pytest.mark.parametrize(
    'values',
    [
        (5, 900, 5, 30, 1),
        (5, 1, 5, 30, 0),
        (-1, 1, 5, 30, 1),
        (5, 1, float('nan'), 30, 1),
        (5, 1, 5, float('inf'), 1),
        (5, 1, 5, '30', 1),
    ],
)
def test_waits_the_tool_could_not_keep_are_refused_before_anything_is_done(
    values: tuple[Any, ...],
):
    """Not after the flag is set and a run was signalled."""
    with pytest.raises(ValueError, match='_seconds must be'):
        kill.Timing(*values)


_HOLD = """
import signal, sys, time
from pathlib import Path
from quant_trading.run.lock import RunLock
if sys.argv[2] == 'stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
lock = RunLock.acquire(Path(sys.argv[1]))
print('held', flush=True)
time.sleep(60)
"""


@pytest.fixture
def run_holding_the_lock(
    world: World,
) -> Iterator[Callable[[str], subprocess.Popen[str]]]:
    """Start a process that holds the run lock as a run does, and end it afterwards."""
    started: list[subprocess.Popen[str]] = []

    def start(kind: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(  # noqa: S603 - this interpreter and a fixed script
            [sys.executable, '-c', _HOLD, str(world.lock_path), kind],
            cwd=ROOT / 'src',
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(process)
        assert process.stdout is not None
        assert process.stdout.readline() == 'held\n'
        return process

    yield start
    for process in started:
        process.kill()
        process.wait()
        if process.stdout is not None:
            process.stdout.close()


def real_time(world: World, *, term_seconds: float) -> tuple[kill.Timing, kill.Tools]:
    """Return timing and tools that wait in real time, for a real process."""
    timing = kill.Timing(term_seconds, 5, 0.05, 5, 0.02)
    tools = kill.Tools(
        open_canceller=world.open_canceller,
        now=lambda: NOW,
        send_signal=world.send_signal,
    )
    return timing, tools


def test_a_run_that_holds_the_lock_is_ended_with_sigterm(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """The run ends, the tool takes the lock, and the orders are cancelled."""
    run = run_holding_the_lock('polite')
    world.batch(1)
    world.ib(listed(1))
    timing, tools = real_time(world, term_seconds=10)

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, timing, tools
    )

    assert world.signals == [(run.pid, signal.SIGTERM)]
    assert run.wait(timeout=10) == -signal.SIGTERM
    assert report.confirmed is True
    assert world.open_refs() == []


def test_a_run_that_ignores_sigterm_is_ended_with_sigkill(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """After the short wait the second signal cannot be ignored."""
    run = run_holding_the_lock('stubborn')
    timing, tools = real_time(world, term_seconds=0.3)

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, timing, tools
    )

    assert world.signals == [(run.pid, signal.SIGTERM), (run.pid, signal.SIGKILL)]
    assert run.wait(timeout=10) == -signal.SIGKILL
    assert report.confirmed is True


def test_without_a_run_no_signal_is_sent(world: World):
    """A lock nobody holds is simply taken."""
    world.set_switch()

    assert world.signals == []


def test_a_run_that_may_not_be_signalled_is_reported_and_the_cancels_are_still_tried(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """The flag is set, the orders are cancelled, and nothing is confirmed."""
    run_holding_the_lock('polite')
    world.batch(1)
    world.ib(listed(1))

    def refuse(_pid: int, _number: int) -> None:
        raise PermissionError

    timing, tools = real_time(world, term_seconds=0.2)
    tools = kill.Tools(tools.open_canceller, tools.now, send_signal=refuse)

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, world.lock_path, timing, tools
    )

    assert report.problem == (
        'the run lock is held by a process that could not be ended'
    )
    assert report.confirmed is False
    assert report.cancels_sent == (f'{BATCH}-1',)
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True
    # Two records: the flag, and one more that outdates any clearing's mark.
    assert world.ledger.kill_switch_mark(ACCOUNT) == 2


def test_a_holder_that_is_gone_before_the_signal_is_fine(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """The run ended between the look and the signal; the lock is simply taken."""
    run = run_holding_the_lock('polite')

    def gone(_pid: int, _number: int) -> None:
        run.kill()
        run.wait()
        raise ProcessLookupError

    tools = kill.Tools(world.open_canceller, lambda: NOW, send_signal=gone)

    kill.end_run(world.lock_path, kill.Timing(5, 5, 0.05, 5, 0.02), tools).release()

    assert holder(world.lock_path) is None


def test_a_lock_this_process_holds_itself_is_not_signalled(world: World):
    """The tool never signals its own process; the lock is just not to be had twice."""
    with RunLock.acquire(world.lock_path), pytest.raises(RunLockHeldError):
        kill.end_run(world.lock_path, TIMING, world.tools)

    assert world.signals == []


def test_one_order_is_cancelled_without_setting_the_flag(world: World):
    """The other orders of the program stay, and so does the flag."""
    world.batch(2, OrderState.SUBMITTED, OrderState.SUBMIT_UNKNOWN)
    world.ib(listed(1), listed(2))

    report = kill.cancel_one(
        ACCOUNT,
        CLIENT,
        f'{BATCH}-1',
        world.ledger,
        world.lock_path,
        TIMING,
        world.tools,
    )

    assert report.cancels_sent == (f'{BATCH}-1',)
    assert report.unsettled == ()
    assert report.confirmed is True
    assert world.open_refs() == [f'{BATCH}-2']
    assert world.cancel_requested() == [f'{BATCH}-1']
    assert world.ledger.kill_switch_is_set(ACCOUNT) is False
    assert world.signals == []


def test_the_one_order_being_unsettled_keeps_its_cancel_from_confirming(world: World):
    """IB may yet list an order the ledger holds as planned."""
    world.batch(1, OrderState.PLANNED)

    report = kill.cancel_one(
        ACCOUNT,
        CLIENT,
        f'{BATCH}-1',
        world.ledger,
        world.lock_path,
        TIMING,
        world.tools,
    )

    assert report.unsettled == (f'{BATCH}-1',)
    assert report.confirmed is False


def test_an_order_that_is_not_the_accounts_cannot_be_named(world: World):
    """A mistyped id cancels nothing and connects to nothing."""
    world.batch(1)

    with pytest.raises(ValueError, match='not an order of this account'):
        kill.cancel_one(
            ACCOUNT,
            CLIENT,
            'nothing',
            world.ledger,
            world.lock_path,
            TIMING,
            world.tools,
        )

    assert world.connections == []


def test_the_single_cancel_and_the_clearing_wait_for_the_run_lock(
    world: World, run_holding_the_lock: Callable[[str], subprocess.Popen[str]]
):
    """Neither ends a run; when the wait is over they give up."""
    run = run_holding_the_lock('polite')
    world.batch(1)
    arguments = (world.ledger, world.lock_path, TIMING, world.tools)

    with pytest.raises(RunLockHeldError):
        kill.cancel_one(ACCOUNT, CLIENT, f'{BATCH}-1', *arguments)
    with pytest.raises(RunLockHeldError):
        kill.clear(ACCOUNT, CLIENT, 'done', *arguments)

    assert run.poll() is None
    assert world.signals == []
    assert world.connections == []


def clear(world: World) -> kill.ClearReport:
    """Clear the kill switch as the command would."""
    return kill.clear(
        ACCOUNT, CLIENT, 'checked', world.ledger, world.lock_path, TIMING, world.tools
    )


def test_the_flag_is_cleared_when_nothing_of_the_program_is_open(world: World):
    """An order placed by hand does not stand in the way."""
    world.batch(1, OrderState.CANCELLED)
    world.ib(BY_HAND)
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)

    report = clear(world)

    assert report == kill.ClearReport(True, (), (), '')  # noqa: FBT003
    assert world.ledger.kill_switch_is_set(ACCOUNT) is False
    assert world.lock_holders == [os.getpid()]
    assert holder(world.lock_path) is None


def test_the_flag_stays_while_ib_lists_a_program_order(world: World):
    """The clearing cancels nothing; it only looks."""
    world.batch(1)
    world.ib(listed(1))
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)

    report = clear(world)

    assert (report.cleared, report.still_listed) == (False, (f'{BATCH}-1',))
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True
    assert world.open_refs() == [f'{BATCH}-1']


@pytest.mark.parametrize('state', [OrderState.PLANNED, OrderState.SUBMIT_UNKNOWN])
def test_the_flag_stays_while_recovery_has_an_order_to_settle(
    world: World, state: OrderState
):
    """Such an order may yet be at IB."""
    world.batch(1, state)
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)

    report = clear(world)

    assert (report.cleared, report.unsettled) == (False, (f'{BATCH}-1',))
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


def test_the_flag_stays_when_ib_cannot_be_asked(world: World):
    """Without the list nothing shows that no program order is open."""
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)
    state = load(world.state_path)
    state.failing = {LIST_ORDERS}
    save(state, world.state_path)

    report = clear(world)

    assert report.cleared is False
    assert report.problem == 'IB did not answer the request for listed_orders in time'
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


def test_the_ledger_fits_the_tools_view_of_it(world: World):
    """The type checkers hold the real ledger to `KillLedger` here."""
    ledger: kill.KillLedger = world.ledger

    assert ledger.account_orders(ACCOUNT) == []


def test_naming_an_order_that_is_final_cancels_nothing_unless_ib_lists_it(world: World):
    """A final order IB no longer lists is confirmed gone; a listed one is cancelled."""
    world.batch(2, OrderState.CANCELLED, OrderState.EXPIRED)
    world.ib(listed(2))
    arguments = (world.ledger, world.lock_path, TIMING, world.tools)

    gone = kill.cancel_one(ACCOUNT, CLIENT, f'{BATCH}-1', *arguments)
    listed_still = kill.cancel_one(ACCOUNT, CLIENT, f'{BATCH}-2', *arguments)

    assert (gone.cancels_sent, gone.confirmed) == ((), True)
    assert (listed_still.cancels_sent, listed_still.confirmed) == (
        (f'{BATCH}-2',),
        True,
    )
    assert world.cancel_requested() == []
    assert world.open_refs() == []


@dataclass(frozen=True)
class Held:
    """An order as a made-up ledger holds it."""

    client_order_id: str
    batch_id: str = BATCH
    state: OrderState | None = OrderState.SUBMITTED


class Recording:
    """A made-up ledger that holds many orders and notes what is recorded."""

    def __init__(self, orders: int) -> None:
        """Hold that many submitted orders of the batch."""
        self.held = [Held(f'{BATCH}-{n}') for n in range(1, orders + 1)]
        self.recorded: list[str] = []

    def set_kill_switch(
        self, account: str, *, is_set: bool, reason: str, at: datetime
    ) -> None:
        """Take the flag and keep nothing of it."""

    def kill_switch_is_set(self, account: str) -> bool:
        """Say that the flag is set, as it was just taken."""
        del account
        return True

    def kill_switch_mark(self, account: str) -> int:
        """Keep no records, so there is nothing to mark."""
        del account
        return 0

    def clear_kill_switch(
        self, account: str, *, mark: int, reason: str, at: datetime
    ) -> bool:
        """Take the clearing and keep nothing of it."""
        del account, mark, reason, at
        return True

    def account_orders(self, account: str) -> Sequence[kill.LedgerOrder]:
        """Return the held orders, whatever the account."""
        del account
        return self.held

    def record_cancel_request(self, client_order_id: str, *, at: datetime) -> None:
        """Note the order a cancel was recorded for."""
        del at
        self.recorded.append(client_order_id)


def test_a_cancel_is_recorded_only_when_this_connection_can_send_it(world: World):
    """The orders past a connection's cap wait, unrecorded, for the next look."""
    count = MAX_CANCELS_PER_CONNECTION + 5
    world.ib(*(listed(n) for n in range(1, count + 1)))
    ledger = Recording(count)
    at_once = kill.Timing(
        term_seconds=5, lock_seconds=0.2, quiet_seconds=0, limit_seconds=0,
        poll_seconds=1,
    )  # fmt: skip

    first = kill.cancel_orders(ACCOUNT, CLIENT, ledger, at_once, world.tools)

    assert len(first.cancels_sent) == MAX_CANCELS_PER_CONNECTION
    assert ledger.recorded == list(first.cancels_sent)
    assert first.problem == ''
    assert len(world.open_refs()) == 5

    second = kill.cancel_orders(ACCOUNT, CLIENT, ledger, TIMING, world.tools)

    assert len(ledger.recorded) == count
    assert world.open_refs() == []
    assert second.quiet is True


def test_the_cancelling_goes_on_until_the_time_limit_however_many_looks(world: World):
    """No count of looks ends it early; the limit does."""
    world.batch(1)
    world.ib(listed(1), **{f'{BATCH}-1': TOO_LATE})
    fine = kill.Timing(
        term_seconds=5, lock_seconds=0.2, quiet_seconds=5, limit_seconds=30,
        poll_seconds=0.01,
    )  # fmt: skip

    report = kill.cancel_orders(ACCOUNT, CLIENT, world.ledger, fine, world.tools)

    assert world.clock.at >= 30
    assert len(world.connections) > 1000
    assert report.still_listed == (f'{BATCH}-1',)


def test_the_last_wait_is_cut_to_the_time_that_is_left(world: World):
    """A long poll does not carry the tool past its limit."""
    world.batch(1)
    world.ib(listed(1), **{f'{BATCH}-1': TOO_LATE})
    slow = kill.Timing(
        term_seconds=5, lock_seconds=0.2, quiet_seconds=5, limit_seconds=30,
        poll_seconds=29,
    )  # fmt: skip

    kill.cancel_orders(ACCOUNT, CLIENT, world.ledger, slow, world.tools)

    assert world.clock.at == 30


def test_a_disconnect_that_fails_does_not_end_the_kill(world: World):
    """It is noted, and the look after it goes on as usual."""
    world.batch(1)
    world.ib(listed(1))
    failed: list[int] = []

    class Clinging(SimulatedCanceller):
        @override
        def disconnect(self) -> None:
            super().disconnect()
            if not failed:
                failed.append(1)
                message = 'the socket was already gone'
                raise RuntimeError(message)

    def open_canceller(client_id: int) -> Canceller:
        return Clinging(world.state_path, ACCOUNT, client_id=client_id)

    report = kill.cancel_orders(
        ACCOUNT, CLIENT, world.ledger, TIMING, world.tools_with(open_canceller)
    )

    assert failed == [1]
    assert report.cancels_sent == (f'{BATCH}-1',)
    assert report.confirmed is True


def test_the_flag_stays_when_no_canceller_can_be_opened(world: World):
    """An error from the socket is reported, not raised, and the list is not known."""
    world.ledger.set_kill_switch(ACCOUNT, is_set=True, reason='drill', at=NOW)

    def open_canceller(client_id: int) -> Canceller:
        raise ConnectionRefusedError(client_id)

    report = kill.clear(
        ACCOUNT, CLIENT, 'checked', world.ledger, world.lock_path, TIMING,
        world.tools_with(open_canceller),
    )  # fmt: skip

    assert report == kill.ClearReport(False, None, (), 'ConnectionRefusedError')  # noqa: FBT003
    assert world.ledger.kill_switch_is_set(ACCOUNT) is True


def test_a_time_limit_shorter_than_the_quiet_time_is_refused():
    """Two lists that far apart could never both be read."""
    with pytest.raises(ValueError, match='limit_seconds must be at least'):
        kill.Timing(
            term_seconds=5, lock_seconds=0.2, quiet_seconds=5, limit_seconds=4,
            poll_seconds=1,
        )  # fmt: skip


def test_kill_cancels_when_the_lock_file_cannot_be_opened(world: World):
    """An error from the file system is treated like a lock that cannot be had."""
    world.batch(1)
    world.ib(listed(1))
    in_the_way = world.lock_path.parent / 'file'
    in_the_way.write_text('not a folder')
    said: list[str] = []
    tools = kill.Tools(
        open_canceller=world.open_canceller,
        now=lambda: NOW,
        monotonic=world.clock.monotonic,
        sleep=world.clock.sleep,
        send_signal=world.send_signal,
        say=said.append,
    )

    report = kill.kill(
        ACCOUNT, CLIENT, 'drill', world.ledger, in_the_way / 'run.lock', TIMING, tools
    )

    assert report.cancels_sent == (f'{BATCH}-1',)
    assert world.open_refs() == []
    assert report.confirmed is False
    assert report.problem == 'the run lock could not be used: NotADirectoryError'
    assert said[:2] == [
        'the kill switch is set',
        'the run lock could not be used: NotADirectoryError; cancelling all the same',
    ]
    assert said[2] == 'look 1: IB lists 1 program orders; 1 cancels sent so far'
