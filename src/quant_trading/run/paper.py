"""Offline paper evidence commands. None of them builds broker ports (design 7.1)."""

import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
lazy import argparse
lazy from pathlib import Path

from quant_trading.broker.flex import MAX_BYTES, REPORT_ZONE, FlexError, activity_days
from quant_trading.data.snapshots import SnapshotError
from quant_trading.ledger.performance import (
    MissingEvidenceError,
    drawdown,
    executions,
    replay,
)
from quant_trading.ledger.store import BackfillError, Ledger, LedgerError
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run.config import (
    ConfigError,
    Mode,
    check_paths_are_private,
    load_config,
)
from quant_trading.run.lock import RunLock, RunLockHeldError, lock_path
from quant_trading.run.schedule import Frequency, exchange_sessions
from quant_trading.run.scheduled import RUN_AFTER_CLOSE, SETTLE_AFTER_OPEN, Job
lazy from quant_trading.common.records import DailyValue
lazy from quant_trading.ledger.performance import Comparison, Execution
lazy from quant_trading.ledger.store import PaperJob
lazy from quant_trading.run.config import Config
lazy from quant_trading.run.schedule import Session

BACKFILL = 'paper-backfill'
REPLAY = 'paper-replay'
READINESS = 'paper-readiness'
COMMANDS = (BACKFILL, REPLAY, READINESS)
UNKNOWN = '尚无数据'
MIN_COUNT = 2
MAX_GAP = Decimal('0.003')
MAX_DRAWDOWN = Decimal('0.20')
WORST_DAYS = 5


def _closed(launch: date, now: datetime) -> list[Session]:
    sessions = exchange_sessions(launch, now.date())
    if not sessions or sessions[0].day != launch or sessions[0].closes > now:
        message = 'launch must be a closed exchange session'
        raise ValueError(message)
    return [session for session in sessions if session.closes <= now]


def _backfill(config: Config, since: date, paths: list[Path], now: datetime) -> str:
    expected = {session.day for session in _closed(since, now)}
    days: list[DailyValue] = []
    for path in paths:
        for file in sorted(path.glob('*.xml')) if path.is_dir() else [path]:
            with file.open('rb') as stream:
                days.extend(activity_days(stream.read(MAX_BYTES + 1), config.account))
    if not days or any(row.day not in expected for row in days):
        message = 'supply daily statements for closed sessions since launch'
        raise ValueError(message)
    config.paths.locks.mkdir(parents=True, exist_ok=True)
    with (
        RunLock.acquire(lock_path(config.paths.locks, config.account)),
        closing(Ledger.open(config.paths.ledger)) as ledger,
    ):
        inserted = ledger.backfill(config.account, since, days)
        missing = sorted(expected - ledger.daily_values(config.account).keys())
    return (
        f'Activity Flex {since}..{max(expected)} ET: added {inserted}, '
        f'covered {len(expected) - len(missing)}/{len(expected)} sessions'
        + (f', first gap {missing[0]}' if missing else '')
    )


@dataclass(frozen=True)
class Evidence:
    """One consistent account view, released before reading Parquet files."""

    sessions: list[Session]
    values: list[DailyValue]
    trades: list[Execution]
    issue: str
    jobs: list[PaperJob]
    differences: int
    failed_orders: int = 0
    pending_comparisons: int = 0

    def gap(self) -> str:
        """Describe the first reason the NAV history cannot be used."""
        if not self.sessions:
            return 'launch not recorded'
        missing = sorted(
            {session.day for session in self.sessions}
            - {row.day for row in self.values}
        )
        if missing:
            return f'first missing session {missing[0]}'
        for before, after in pairwise(self.values):
            if before.nav != after.opening:
                return f'opening NAV mismatch on {after.day}'
        return ''


def _read(config: Config, now: datetime) -> Evidence:
    if not config.paths.ledger.exists():
        return Evidence([], [], [], '', [], 0)
    account = config.account
    with (
        closing(Ledger.open_read_only(config.paths.ledger)) as ledger,
        ledger.snapshot(),
    ):
        launch = ledger.paper_launch(account)
        sessions = _closed(launch, now) if launch else []
        trades, issue = executions(
            ledger, account, sessions[-1].day if sessions else now.date()
        )
        start = now - timedelta(weeks=4)
        recent = {session.day for session in sessions if session.opens > start}
        closed = [
            batch
            for batch in ledger.batches(account, BatchState.CLOSED)
            if batch.fill_session in recent and not batch.manual
        ]
        return Evidence(
            sessions,
            list(ledger.daily_values(account).values()),
            trades,
            issue,
            ledger.paper_jobs(account),
            len(ledger.open_differences(account)),
            sum(
                order.state != OrderState.FILLED
                for batch in closed
                for order in ledger.orders(batch.batch_id)
            ),
            sum(batch.flex_compared_at is None for batch in closed),
        )


def _compare(evidence: Evidence, folder: Path) -> tuple[list[Comparison], str]:
    gap = evidence.gap() or evidence.issue
    if gap:
        return [], gap
    try:
        return replay(evidence.values, evidence.trades, folder), ''
    except MissingEvidenceError as error:
        return [], str(error)
    except SnapshotError, OSError:
        return [], 'unreadable TRADES snapshot'


def _comparison(rows: list[Comparison]) -> str:
    lines = ['ET session   actual NAV   model NAV   daily gap   cumulative gap']
    lines.extend(
        f'{row.day}   {row.actual:.2f}   {row.model:.2f}   {row.daily:+.4%}   {row.cumulative:+.4%}'
        for row in rows
    )
    worst = sorted(rows, key=lambda row: abs(row.daily), reverse=True)[:WORST_DAYS]
    lines.append(f'cumulative gap {rows[-1].cumulative:+.4%} (one-way cost 0.02%)')
    lines.append(
        'largest daily gaps: '
        + ', '.join(f'{row.day} {row.daily:+.4%}' for row in worst)
    )
    return '\n'.join(lines)


def _status(*, passed: bool | None) -> str:
    if passed is None:
        return UNKNOWN
    return 'PASS' if passed else 'FAIL'


def _symbol(config: Config, name: str | None) -> int | None:
    matches = [
        item.contract_id for item in config.instruments if item.yahoo_symbol == name
    ]
    return matches[0] if len(matches) == 1 else None


def _rotations(
    trades: list[Execution], spy: int | None, treasury: int | None
) -> set[date]:
    """Count completed opposite legs in the same rebalance once."""
    legs: dict[tuple[date, str], dict[int, int]] = defaultdict(dict)
    for trade in trades:
        if trade.complete:
            legs[trade.day, trade.batch][trade.contract] = trade.shares
    return {
        day
        for (day, _), amounts in legs.items()
        if spy and treasury and amounts.get(spy, 0) * amounts.get(treasury, 0) < 0
    }


def _paths(evidence: Evidence, config: Config, symbol: str | None) -> str:
    spy, treasury = _symbol(config, 'SPY'), _symbol(config, symbol)
    jobs = [
        job for job in evidence.jobs if job.succeeded and job.finished >= job.started
    ]
    early = {
        s.day
        for s in evidence.sessions
        if s.closes.astimezone(REPORT_ZONE).time() < time(16)
    }
    delayed = [job for job in evidence.jobs if job.delayed and not job.succeeded]
    retries = {
        job.day
        for job in jobs
        if any(
            previous.job == job.job
            and previous.day == job.day
            and previous.finished < job.started
            and previous.config_hash == job.config_hash
            for previous in delayed
        )
    }
    counts = {
        'buy': len({t.day for t in evidence.trades if t.shares > 0 and t.complete}),
        'sell': len({t.day for t in evidence.trades if t.shares < 0 and t.complete}),
        'rotation': len(_rotations(evidence.trades, spy, treasury)),
        'SPY ex': sum(
            bool(row.ex_contracts and spy in row.ex_contracts)
            for row in evidence.values
        ),
        'Treasury ex': sum(
            bool(row.ex_contracts and treasury in row.ex_contracts)
            for row in evidence.values
        ),
        'early close': len(early & {job.day for job in jobs}),
        'delay retry': len(retries),
    }
    complete = bool(
        spy
        and treasury
        and jobs
        and evidence.values
        and not evidence.issue
        and not evidence.gap()
        and all(row.ex_contracts is not None for row in evidence.values)
    )
    passed = min(counts.values()) >= MIN_COUNT
    detail = ', '.join(f'{name} {count}' for name, count in counts.items())
    if not treasury:
        detail += ', Treasury ETF unspecified'
    if any(row.ex_contracts is None for row in evidence.values):
        detail += ', incomplete dividend accrual history'
    return f'2. paths (>=2) {_status(passed=passed if complete or passed else None)} | {detail}'


def _due(
    config: Config, start: datetime, now: datetime
) -> list[tuple[Job, date, datetime, datetime]]:
    """Include a rule run once its submission deadline has passed."""
    windows: list[tuple[Job, date, datetime, datetime]] = []
    sessions = exchange_sessions(
        start.date() - timedelta(days=14), now.date() + timedelta(days=14)
    )
    for current, following in pairwise(sessions):
        if start < current.closes <= now:
            windows.append(
                (
                    Job.SETTLE,
                    current.day,
                    current.opens + SETTLE_AFTER_OPEN,
                    current.closes,
                )
            )
        weekly = current.day.isocalendar()[:2] != following.day.isocalendar()[:2]
        cutoff = following.opens - config.timing.cutoff_lead
        if (
            config.strategy.frequency is Frequency.DAILY or weekly
        ) and start < cutoff <= now:
            windows.append(
                (Job.RUN, current.day, current.closes + RUN_AFTER_CLOSE, cutoff)
            )
    return windows


def _operations(evidence: Evidence, config: Config, now: datetime) -> str:
    start = now - timedelta(weeks=4)
    due = _due(config, start, now)
    missed: list[str] = []
    absent: list[str] = []
    for job, day, earliest, deadline in due:
        attempts = [
            item
            for item in evidence.jobs
            if item.day == day
            and item.job == job
            and item.config_hash == config.file_hash
        ]
        if not attempts:
            absent.append(f'{day} {job}')
        elif not any(
            item.succeeded and earliest <= item.started <= item.finished < deadline
            for item in attempts
        ):
            missed.append(f'{day} {job}')
    enough = (
        evidence.sessions
        and evidence.sessions[0].day <= start.date()
        and not absent
        and not evidence.pending_comparisons
    )
    verdict = True if enough else None
    if missed or evidence.differences or evidence.failed_orders:
        verdict = False
    first = min(missed + absent, default='none')
    return (
        f'3. four weeks {_status(passed=verdict)} | {start.date()}..{now.date()} ET, '
        f'{len(due)} due, {len(missed)} failed, {len(absent)} unknown, '
        f'first gap {first}, incomplete orders {evidence.failed_orders}, '
        f'unexplained differences {evidence.differences}, pending Flex {evidence.pending_comparisons}'
    )


def _readiness(
    evidence: Evidence, config: Config, symbol: str | None, now: datetime
) -> str:
    gap = evidence.gap()
    coverage = f'{len(evidence.values)}/{len(evidence.sessions)} sessions'
    if evidence.sessions:
        coverage += f' {evidence.sessions[0].day}..{evidence.sessions[-1].day} ET'
    lines = [
        f'1. daily records {_status(passed=None if gap else True)} | {coverage} {gap}'.rstrip(),
        _paths(evidence, config, symbol),
        _operations(evidence, config, now),
    ]
    rows, issue = _compare(evidence, config.paths.snapshots)
    if rows and evidence.trades:
        deviation = rows[-1].cumulative
        lines.append(
            f'4. deviation {_status(passed=abs(deviation) <= MAX_GAP)} | {deviation:+.4%}, limit +/-0.3%'
        )
    else:
        lines.append(f'4. deviation {UNKNOWN} | {issue or "no executed instructions"}')
    try:
        loss = None if gap else drawdown(evidence.values)
    except MissingEvidenceError as error:
        gap, loss = str(error), None
    if loss is None:
        lines.append(f'5. drawdown {UNKNOWN} | {gap}')
    else:
        lines.append(
            f'5. drawdown {_status(passed=loss <= MAX_DRAWDOWN)} | {loss:.4%}, limit 20%'
        )
    return '\n'.join(lines)


def command(arguments: argparse.Namespace) -> tuple[int, str]:
    """Report observed evidence, keeping file paths and account ids out of errors."""
    try:
        config = load_config(arguments.config)
        if config.mode is not Mode.PAPER:
            return 2, 'usage: paper accounts only'
        now = datetime.now(REPORT_ZONE)
        if arguments.command == BACKFILL:
            check_paths_are_private(arguments.config, config)
            return 0, _backfill(config, arguments.since, arguments.flex, now)
        evidence = _read(config, now)
        if arguments.command == READINESS:
            if arguments.treasury and (
                arguments.treasury == 'SPY' or not _symbol(config, arguments.treasury)
            ):
                return 2, 'usage: designate a configured short Treasury ETF'
            return 0, _readiness(evidence, config, arguments.treasury, now)
        rows, issue = _compare(evidence, config.paths.snapshots)
        if issue:
            return 1, f'{UNKNOWN} | {issue}'
        return 0, _comparison(rows)
    except ConfigError as error:
        return 2, f'usage: {error}'
    except BackfillError as error:
        return 1, f'stopped: {error}'
    except (LedgerError, RunLockHeldError, OSError, sqlite3.Error) as error:
        return 1, f'stopped: {type(error).__name__}'
    except (FlexError, ValueError) as error:
        return 1, f'stopped: {error}'
