"""What the schedule remembers, and who may change the ledger (design section 4.7).

The rule leaves SPY on Friday 2026-12-04 and buys SGOV with a follow-up on
Monday evening. Something changes in the configuration, or somebody else holds
the account, between two ticks.
"""

import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
lazy from pathlib import Path

import pytest

from quant_trading.broker.flex import FlexReport
from quant_trading.broker.port import BrokerError
from quant_trading.ledger.store import ORIGINAL_SCHEMA, BackfillError, Ledger
from quant_trading.orders.states import BatchState
from quant_trading.run.config import load_config
from quant_trading.run.lock import RunLock, lock_path
from quant_trading.run.paper import backup_path
from tests.e2e_tests.scenario import ACCOUNT, SPY, eastern
from tests.e2e_tests.sim import FLEX
from tests.e2e_tests.test_reserve import (
    FIRST,
    FRIDAY,
    MONDAY,
    SGOV,
    TUESDAY,
    WEDNESDAY,
    Rotation,
)
from tests.simulation.flex import as_trade, save_report


@pytest.fixture
def rotation(tmp_path: Path) -> Rotation:
    """Sell SPY on Monday morning; the buy of SGOV is due that evening."""
    rotation = Rotation(tmp_path)
    rotation.own(spy=40, sgov=18, cash='100')
    rotation.market(FRIDAY, above=False)
    assert rotation.tick(FRIDAY, '16:12').status == 0
    rotation.fill(MONDAY)
    return rotation


def awaiting(rotation: Rotation) -> None:
    """Fail Monday's first try for a dividend that Yahoo does not confirm."""
    rotation.market(MONDAY, above=False, dividend=SPY)
    first = rotation.tick(MONDAY, '16:12')
    assert first.status == 1, first.output
    rotation.market(MONDAY, above=False)


def test_a_moved_lock_folder_does_not_forget_a_dividend(rotation: Rotation):
    """The step has gone from IB's prices; the retry still wants it confirmed."""
    awaiting(rotation)
    rotation.configure('state/locks', 'state/moved-locks')

    ran = rotation.tick(MONDAY, '16:42')

    assert 'attempt 2 of 3' in ran.output
    assert ran.status == 1
    assert [order[1] for order in rotation.sent()] == ['sell']


def test_a_state_left_in_the_old_lock_folder_stops_the_tick(rotation: Rotation):
    """An earlier version kept it with the locks, and the folder was changed since."""
    awaiting(rotation)
    state = rotation.scene.folder / 'state'
    (kept,) = state.rglob('*.scheduled.json')
    former = state / 'locks' / f'{ACCOUNT}.scheduled.json'
    kept.replace(former)
    rotation.configure('state/locks', 'state/moved-locks')

    ran = rotation.tick(MONDAY, '16:42')

    assert ran.status == 1
    assert 'the state of the schedule is not beside the ledger' in ran.last_line
    assert [order[1] for order in rotation.sent()] == ['sell']

    # Moved as the message says, it is taken over and the retry goes on.
    moved = state / 'moved-locks'
    moved.mkdir(exist_ok=True)
    former.replace(moved / former.name)
    assert 'attempt 2 of 3' in rotation.tick(MONDAY, '16:42').output
    assert not (moved / former.name).exists()


def test_a_shorter_flex_period_ends_the_rotation(rotation: Rotation):
    """The sale's price differs in IB's confirmation, and one day no longer shows it."""
    trade = replace(as_trade(rotation.scene.ib.executions[0]), price=Decimal(431))
    report = FlexReport(FRIDAY, TUESDAY, eastern(WEDNESDAY, '06:00'), (trade,))
    save_report(rotation.scene.sim / FLEX, report, ACCOUNT)
    before = load_config(rotation.scene.config)
    rotation.configure('period_days = 30', 'period_days = 1')
    after = load_config(rotation.scene.config)
    rotation.market(WEDNESDAY, above=False)

    ran = rotation.tick(WEDNESDAY, '16:12')

    assert before.decision_hash != after.decision_hash
    assert before.trading_hash != after.trading_hash
    assert ran.status == 1, ran.output
    assert [order[1:3] for order in rotation.sent()] == [('sell', SPY)]
    assert SGOV in rotation.held()


@pytest.mark.parametrize('version', [1, 6])
def test_only_the_holder_of_the_account_upgrades_the_ledger(
    tmp_path: Path, version: int
):
    """Another command has the account and an open ledger while the tick is refused."""
    rotation = Rotation(tmp_path)
    path = rotation.scene.folder / 'state' / 'ledger.sqlite'
    if version == 1:
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as database:
            database.executescript(ORIGINAL_SCHEMA)
            database.execute('PRAGMA user_version = 1')
    rotation.configure('period_days = 30', 'period_days = 30\nactivity_query_id = "7"')
    rotation.market(FRIDAY, above=True)
    rotation.scene.set_clock(eastern(FRIDAY, '16:12'))
    pending = rotation.scene.start_until_asked('run')
    try:
        ran = rotation.scene.run('scheduled')
        with closing(rotation.scene.ledger()) as ledger:
            seen = ledger.version(), ledger.batch(FIRST).state
            jobs = ledger.paper_jobs(ACCOUNT)
    finally:
        answered = rotation.scene.answer(pending, 'no\n')

    assert ran.status == 1
    assert "holds the account's run lock" in ran.output
    assert seen == (version, BatchState.PREPARED)
    assert not list(path.parent.glob('*.bak'))
    assert len(jobs) == (version == 6), 'a refused run is on record where it can be'
    assert 'rejected' in answered.output or answered.status == 1

    # With the account free, the next tick upgrades it and records its outcome.
    config = load_config(rotation.scene.config)
    lock = RunLock.acquire(lock_path(config.paths.locks, config.account))
    lock.release()
    rotation.scene.set_clock(eastern(FRIDAY, '16:42'))
    rotation.scene.run('scheduled')
    with closing(Ledger.open_read_only(path)) as ledger:
        assert ledger.version() == 6
        assert ledger.paper_jobs(ACCOUNT)


@pytest.mark.parametrize('reads', [2, 3, 4])
def test_a_missing_dividend_is_on_record_whatever_fails_after_it(
    rotation: Rotation, reads: int
):
    """Yahoo lacks SPY's; the next request for prices fails. The first two are SPY's."""

    def timed_out() -> None:
        message = 'simulated timeout'
        raise BrokerError(message)

    rotation.market(MONDAY, above=False, dividend=SPY)

    ran = rotation.tick_with(MONDAY, '16:12', {('daily_bars', reads): timed_out})

    assert ran.status == 1
    assert 'simulated timeout' in ran.last_line
    with closing(rotation.scene.ledger()) as ledger:
        job = ledger.paper_jobs(ACCOUNT)[-1]
    assert (job.job, job.succeeded, job.delayed) == ('run', False, reads > 2)


def test_an_upgrade_wants_the_lock_of_the_account(rotation: Rotation):
    """Another lock of this process does not do."""
    config = load_config(rotation.scene.config)
    other = RunLock.acquire(config.paths.locks / 'other.lock')
    try:
        with pytest.raises(BackfillError, match='run lock'):
            backup_path(config, 1, other)
    finally:
        other.release()
