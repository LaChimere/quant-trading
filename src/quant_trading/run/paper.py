"""Import Activity Flex statements and check paper evidence offline (design 7.1)."""

import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from uuid import uuid4
lazy import argparse

from quant_trading.broker.flex import (
    MAX_ACTIVITY_ROWS,
    MAX_BYTES,
    REPORT_ZONE,
    FlexError,
    activity_days,
    activity_source,
)
from quant_trading.common.checks import require_amount
from quant_trading.data.checks import Download, dividend_days
from quant_trading.data.snapshots import (
    Series,
    SnapshotError,
    read_snapshot,
    snapshots,
    write_snapshot,
)
from quant_trading.ledger.income import (
    detail_gap,
    detail_problem,
    missing_detail,
    refunds,
    tax_rows,
)
from quant_trading.ledger.instructions import (
    Overdue,
    kept_targets,
    missing_instructions,
    rotation_evenings,
    unordered_targets,
    weekly_fills,
)
from quant_trading.ledger.notes import (
    FORMAL_RULE,
    formal_text,
    read_formal_text,
)
from quant_trading.ledger.performance import (
    ASSUMED_COST,
    MissingEvidenceError,
    adjustment_flows,
    drawdown,
    executions,
    prices_for,
    replay,
)
from quant_trading.ledger.store import (
    SCHEMA_VERSION,
    BackfillError,
    Confirmation,
    Ledger,
    LedgerError,
    PaperException,
)
from quant_trading.orders.planning import MAX_FAILED_BUYS
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run.config import (
    ConfigError,
    Mode,
    check_paths_are_private,
    load_config,
    unignored_inside_a_working_copy,
)
from quant_trading.run.lock import RunLock, RunLockHeldError, lock_path
from quant_trading.run.rebalance import Context, connect
from quant_trading.run.schedule import Frequency, exchange_sessions
from quant_trading.run.scheduled import (
    RUN_AFTER_CLOSE,
    SETTLE_AFTER_OPEN,
    Job,
    waits_path,
)
from quant_trading.run.waits import WaitsFileError, read_waits, summary
lazy from quant_trading.common.records import DailyValue
lazy from quant_trading.ledger.performance import Comparison, Execution, Prices
lazy from quant_trading.ledger.store import PaperJob
lazy from quant_trading.run.config import Config
lazy from quant_trading.run.rebalance import Console, Ports
lazy from quant_trading.run.schedule import Session

BACKFILL = 'paper-backfill'
REPLAY = 'paper-replay'
READINESS = 'paper-readiness'
CONFIRM = 'paper-confirm'
CAP = 'paper-cap'
FORMAL = 'paper-formal'
COMMANDS = (BACKFILL, REPLAY, READINESS, CONFIRM, CAP, FORMAL)
FORMAL_WINDOW = 210
"""The average of the rule that goes live (D14).

Only a weekly configuration with this average can be registered as the formal
one, so the settings of a drill cannot be, whatever they are called.
"""
MAX_LAG = 3
UNKNOWN = '尚无数据'
MIN_COUNT = 2
ABSENT = '证据期内未发生'
"""A path the calendar or the market did not offer; nothing is asked of it."""
FORMAL_PHASE = '正式阶段'
DRILL_PHASE = '演练阶段'
UNREGISTERED = '正式配置未登记'
MIN_SESSIONS = 20
MAX_GAP = Decimal('0.003')
MAX_DRAWDOWN = Decimal('0.20')
WORST_DAYS = 5


def _closed(launch: date, now: datetime) -> list[Session]:
    sessions = exchange_sessions(launch, now.date())
    if not sessions or sessions[0].day != launch or sessions[0].closes > now:
        message = 'launch must be a closed exchange session'
        raise ValueError(message)
    return [session for session in sessions if session.closes <= now]


def backup_path(config: Config, version: int, lock: RunLock) -> Path | None:
    """Choose a private, exclusive destination before upgrading any legacy ledger.

    Without it no write upgrades one. Whoever asks shows the account's run
    lock, so that no other command has the ledger open meanwhile.
    """
    if lock.path != lock_path(config.paths.locks, config.account):
        message = "the upgrade needs the account's run lock"
        raise BackfillError(message)
    if version == SCHEMA_VERSION:
        return None
    path = config.paths.ledger
    backup = path.with_name(f'{path.name}.v{version}-{uuid4().hex}.bak')
    if unignored_inside_a_working_copy(backup):
        message = 'the ledger backup would be visible to git'
        raise BackfillError(message)
    return backup


def daily_prices(config: Config, ports: Ports, console: Console, today: date) -> None:
    """Capture prior final sessions after recording settlement, apart from signal data."""
    try:
        folder = config.paths.snapshots / 'paper-days'
        if config.mode is not Mode.PAPER or any(
            unignored_inside_a_working_copy(folder / name)
            for name in ('x.parquet', '.writing-x.tmp')
        ):
            console.say(
                'warning: paper price folder is not private or mode is not paper'
            )
            return
        folder.mkdir(exist_ok=True)
        with (
            RunLock.acquire(lock_path(config.paths.locks, config.account)) as lock,
            closing(Ledger.open_read_only(config.paths.ledger)) as ledger,
        ):
            connect(Context(config, ports, ledger, lock, console))
            try:
                _capture_bars(config, ports, folder, today)
            finally:
                ports.broker.disconnect()
    except SnapshotError:
        console.say(
            'warning: missing or invalid prior-session paper TRADES bars, check IB daily history'
        )
    except Exception as error:  # noqa: BLE001 - the successful settlement is already durable
        console.say(f'warning: paper TRADES download failed ({type(error).__name__})')


def _capture_bars(config: Config, ports: Ports, folder: Path, today: date) -> None:
    previous = exchange_sessions(today - timedelta(days=14), today - timedelta(days=1))[
        -1
    ].day
    for instrument in config.instruments:
        bars = ports.broker.daily_bars(
            instrument.contract_id, Series.TRADES, years=config.history_years
        )
        final = [bar for bar in bars if bar.day < today]
        if not final or final[-1].day != previous:
            message = f'missing final TRADES bar for {previous}'
            raise SnapshotError(message)
        history = snapshots(folder, instrument.contract_id, Series.TRADES)
        if history:
            last = read_snapshot(history[-1].path).get_column('day')[-1]
            final = [bar for bar in final if bar.day > last]
            if not final:
                continue
            expected = exchange_sessions(last + timedelta(days=1), previous)
            if [bar.day for bar in final] != [session.day for session in expected]:
                message = 'missing intermediate daily TRADES bars'
                raise SnapshotError(message)
        write_snapshot(
            folder,
            contract_id=instrument.contract_id,
            series=Series.TRADES,
            bars=final,
            downloaded_at=ports.clock.now(),
        )


def _store(config: Config, since: date, days: list[DailyValue]) -> tuple[int, str]:
    """Hold the run lock only for the write, never for a web request."""
    config.paths.locks.mkdir(parents=True, exist_ok=True)
    path = config.paths.ledger
    with (
        RunLock.acquire(lock_path(config.paths.locks, config.account)) as lock,
        closing(Ledger.open(path)) as ledger,
    ):
        version = ledger.version()
        backup = backup_path(config, version, lock)
        suffix = backup.name.removeprefix(path.name) if backup else ''
        added = ledger.backfill(
            config.account, since, days, capital=config.capital_cap, backup=backup
        )
    return added, (f', version {version} backup suffix {suffix}' if backup else '')


def _download(
    config: Config, since: date, missing: list[date], *, scheduled: bool
) -> tuple[int, str]:
    """Commit each verified session. Later requests skip dates already present."""
    if config.activity_query_id is None:
        message = 'set flex.activity_query_id or supply local XML with --flex'
        raise FlexError(message)
    if not missing:
        return 0, ''
    source = activity_source(os.environ, Path('.env'), config.activity_query_id)
    inserted = 0
    note = ''
    if scheduled:
        # Prioritize the latest statement and catch up one older gap per day.
        missing = list(dict.fromkeys((missing[-1], missing[0])))
    for day in missing:
        try:
            value = source.activity(config.account, day)
        except FlexError as error:
            if not scheduled:
                message = f'Activity Flex failed on {day} after {inserted} additions{note}: {error}'
                raise FlexError(message) from error
            # A late report for yesterday must not starve an older gap.
            note += f'\nwarning: Activity Flex import failed on {day}: {error}'
            continue
        count, backup = _store(config, since, [value])
        inserted += count
        note += backup
    return inserted, note


def _local_activity(file: Path, account: str) -> list[DailyValue]:
    """Apply the project's private-path check before opening any statement."""
    if unignored_inside_a_working_copy(
        file.absolute()
    ) or unignored_inside_a_working_copy(file.resolve()):
        message = 'Activity XML is visible to git, use a private ignored location'
        raise ConfigError(message)
    with file.open('rb') as stream:
        return activity_days(stream.read(MAX_BYTES + 1), account)


def _local_days(paths: list[Path], account: str) -> list[DailyValue]:
    days: list[DailyValue] = []
    count = 0
    for path in paths:
        for file in sorted(path.glob('*.xml')) if path.is_dir() else [path]:
            rows = _local_activity(file, account)
            count += sum(1 + len(row.distributions) + len(row.fees) for row in rows)
            if count > MAX_ACTIVITY_ROWS:
                message = f'Activity import exceeds {MAX_ACTIVITY_ROWS} rows, split the files into smaller runs'
                raise BackfillError(message)
            days.extend(rows)
    return days


def _backfill(
    config: Config,
    since: date | None,
    paths: list[Path] | None,
    now: datetime,
    *,
    scheduled: bool = False,
) -> str:
    with (
        closing(Ledger.open_read_only(config.paths.ledger)) as ledger,
        ledger.snapshot(),
    ):
        launch = ledger.paper_launch(config.account)
        first = ledger.first_evaluation(config.account)
        known = {
            day
            for day, row in ledger.daily_values(config.account).items()
            if not missing_detail(row)
        }
    since = since or launch or first
    if not since:
        message = 'no launch session yet, run paper-backfill with --since'
        raise BackfillError(message)
    if (launch and since != launch) or (first and since > first):
        message = 'launch conflicts with ledger history'
        raise BackfillError(message)
    expected = {session.day for session in _closed(since, now)}
    if scheduled:
        expected.discard(now.date())
        if not expected:
            return 'Activity Flex: no prior session due'
    if paths:
        days = _local_days(paths, config.account)
        if not days or any(row.day not in expected for row in days):
            message = 'supply daily statements for closed sessions since launch'
            raise ValueError(message)
        inserted, note = _store(config, since, days)
    else:
        inserted, note = _download(
            config, since, sorted(expected - known), scheduled=scheduled
        )
    with closing(Ledger.open_read_only(config.paths.ledger)) as ledger:
        records = ledger.daily_values(config.account)
    missing = sorted(
        expected - {day for day, row in records.items() if not missing_detail(row)}
    )
    problems = [
        (day, detail_problem(row))
        for day, row in records.items()
        if missing_detail(row)
    ]
    if problems:
        day, reason = problems[0]
        note += f'\nwarning: {day}: {reason}, check Activity query fields'
    return (
        f'Activity Flex {since}..{max(expected)} ET: added {inserted}, '
        f'covered {len(expected) - len(missing)}/{len(expected)} sessions'
        + (f', first gap {missing[0]}' if missing else '')
        + note
    )


def after_settlement(config: Config, finished: datetime) -> str:
    """Only the scheduled paper settle calls this, after its outcome is durable."""
    try:
        return _backfill(
            config, None, None, finished.astimezone(REPORT_ZONE), scheduled=True
        )
    except (FlexError, BackfillError) as error:
        return f'warning: Activity Flex import failed: {error}'
    except Exception as error:  # noqa: BLE001 - evidence must never change settlement
        return f'warning: Activity Flex import failed: {type(error).__name__}'


@dataclass(frozen=True, slots=True)
class Decision:
    """A weekly rule batch, including decisions to keep the existing position."""

    day: date
    batch: str
    spy: int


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
    decisions: list[Decision] = field(default_factory=list[Decision])
    prices: Prices | None = None
    coverage_note: str = ''
    open_rule: bool = False
    lag: int = 0
    confirmations: tuple[PaperException, ...] = ()
    limit_history: tuple[str, ...] = ()
    adjustment_issue: str = ''
    overdue: tuple[Overdue, ...] = ()
    """Targets of a rotation that were traded late or not at all."""
    own_ex_days: frozenset[date] = frozenset()
    """The strategy instrument's ex-dividend dates by IB's prices, held or not."""
    own_checked: date | None = None
    """The last day those prices cover."""
    evenings: frozenset[date] = frozenset()
    """The evenings between a rotation's sale and its buy; the run was due on each."""
    formal: str = ''
    """The trading hash registered for the formal phase; empty before it is."""

    def gap(self) -> str:
        """Describe the first reason the NAV history cannot be used."""
        if not self.sessions:
            return self.coverage_note or 'launch not recorded'
        missing = sorted(
            {session.day for session in self.sessions}
            - {row.day for row in self.values}
        )
        if missing:
            return f'first missing session {missing[0]}'
        for row in self.values:
            if (
                row.capital is None
                or row.generated is None
                or row.interest_balance is None
                or row.dividend_balance is None
            ):
                return f'backfill {row.day} with generation time, accrual balances and verified capital'
        if self.prices is not None:
            for session in self.sessions:
                if any(session.day not in bars for bars in self.prices.values()):
                    return f'missing TRADES bar on {session.day}'
        return self._continuity()

    def _continuity(self) -> str:
        for before, after in pairwise(self.values):
            if before.nav != after.opening:
                return f'opening NAV mismatch on {after.day}, check weekend accruals'
            if (
                after.interest_balance is not None
                and after.interest_balance - after.interest_change
                != before.interest_balance
            ) or (
                after.dividend_balance is not None
                and after.dividend_balance - after.dividend_change
                != before.dividend_balance
            ):
                return f'accrual balances do not roll forward on {after.day}'
        return ''


def _decisions(ledger: Ledger, config: Config) -> list[Decision]:
    spy = config.strategy.contract_id
    result: list[Decision] = []
    for state in (BatchState.CLOSED, BatchState.NO_ORDERS):
        for batch in ledger.batches(config.account, state):
            if batch.manual:
                continue
            targets = ledger.targets(batch.batch_id)
            shares = [
                t.quantity
                for t in targets
                if t.contract_id == spy and t.strategy_id == config.strategy.strategy_id
            ]
            if shares:
                result.append(
                    Decision(batch.evaluation_day, batch.batch_id, sum(shares))
                )
    return result


def _cutoff(
    sessions: list[Session], recorded: dict[date, DailyValue], prices: Prices
) -> tuple[list[Session], str]:
    """Trim only the right edge. Gaps inside the measurement period still block."""
    common = set(recorded).intersection(*(set(bars) for bars in prices.values()))
    covered = [s.day for s in sessions if s.day in common]
    selected = [s for s in sessions if covered and s.day <= covered[-1]]
    if len(selected) == len(sessions):
        return selected, ''
    missing = sessions[len(selected)].day
    reason = (
        'missing Activity statement'
        if missing not in recorded
        else 'missing TRADES bar'
    )
    return selected, f'{reason} on {missing}, last closed session {sessions[-1].day}'


def _read(config: Config, now: datetime) -> Evidence:
    if not config.paths.ledger.exists():
        return Evidence([], [], [], '', [], 0)
    account = config.account
    with (
        closing(Ledger.open_read_only(config.paths.ledger)) as ledger,
        ledger.snapshot(),
    ):
        launch = ledger.paper_launch(account)
        values = ledger.daily_values(account)
        trades, issue = executions(ledger, account, now.date())
        jobs = [job for job in ledger.paper_jobs(account) if job.finished <= now]
        confirmations = tuple(ledger.paper_exceptions(account))
        limit_history = tuple(ledger.limit_history(account))
        adjustment_issue = ledger.adjustment_issue(
            account, now.date(), values, confirmations
        )
        goals = unordered_targets(ledger, account)
        kept = kept_targets(ledger, account)
        fills = weekly_fills(ledger, account)
        formal = _registered(ledger, account)
        evenings = (
            rotation_evenings(
                ledger,
                account,
                [session.day for session in _closed(launch, now)],
                config.limits.minimum_trade_value,
            )
            if launch
            else frozenset[date]()
        )
        differences = len(ledger.open_differences(account))
        decisions = _decisions(ledger, config)
        closed = [
            (batch, ledger.orders(batch.batch_id))
            for batch in ledger.batches(account, BatchState.CLOSED)
        ]
        open_rule = any(
            not batch.manual for batch in ledger.batches(account, BatchState.SENT)
        )
    if not launch:
        return Evidence(
            [],
            [],
            trades,
            issue,
            jobs,
            differences,
            open_rule=open_rule,
            confirmations=confirmations,
            limit_history=limit_history,
            adjustment_issue=adjustment_issue,
            formal=formal,
        )
    sessions = _closed(launch, now)
    try:
        prices = {
            instrument.contract_id: prices_for(
                config.paths.snapshots, instrument.contract_id, launch
            )
            for instrument in config.instruments
        }
        own_ex_days, own_checked = _own_ex_days(config)
    except SnapshotError, OSError:
        return Evidence(
            [],
            [],
            [],
            issue,
            jobs,
            differences,
            coverage_note='unreadable TRADES snapshot',
            confirmations=confirmations,
            limit_history=limit_history,
            adjustment_issue=adjustment_issue,
            formal=formal,
        )
    total = len(sessions)
    found = missing_instructions(
        goals, trades, [s.day for s in sessions], confirmations, kept, fills
    )
    trades = sorted([*trades, *found.model], key=lambda t: t.day)
    sessions, note = _cutoff(sessions, values, prices)
    lag = total - len(sessions)
    if not sessions:
        return Evidence(
            [],
            [],
            [],
            issue,
            jobs,
            differences,
            coverage_note=note,
            lag=lag,
            confirmations=confirmations,
            limit_history=limit_history,
            adjustment_issue=adjustment_issue,
            formal=formal,
        )
    last = sessions[-1].day
    batches = [
        (batch, orders)
        for batch, orders in closed
        if now.date() - timedelta(weeks=4) < batch.fill_session <= now.date()
    ]
    return Evidence(
        sessions,
        [values[s.day] for s in sessions if s.day in values],
        [trade for trade in trades if trade.day <= last],
        issue,
        jobs,
        differences,
        sum(
            order.state != OrderState.FILLED
            for batch, orders in batches
            if not batch.manual
            for order in orders
        ),
        sum(batch.flex_compared_at is None for batch, _ in batches),
        [decision for decision in decisions if decision.day <= last],
        prices,
        note,
        open_rule,
        lag,
        confirmations,
        limit_history,
        adjustment_issue,
        tuple(found.overdue),
        own_ex_days,
        own_checked,
        evenings,
        formal,
    )


def _registered(ledger: Ledger, account: str) -> str:
    """Return the trading hash of the formal configuration registered last."""
    found = [
        read_formal_text(item.question)
        for item in ledger.confirmations(account)
        if item.rule == FORMAL_RULE and item.confirmed
    ]
    return found[-1] if found else ''


def _register(ledger: Ledger, config: Config, reason: str, now: datetime) -> str:
    """Record this configuration's trading settings as those of the formal phase.

    What makes them formal is the rule they hold and not what they are called:
    a shorter average or a daily check is refused.
    """
    strategy = config.strategy
    if strategy.window != FORMAL_WINDOW or strategy.frequency is not Frequency.WEEKLY:
        message = (
            f'the formal rule has a weekly check and an average of {FORMAL_WINDOW} days; '
            f'this configuration has {strategy.frequency} and {strategy.window}'
        )
        raise ConfigError(message)
    settings = config.trading_hash
    summary = f'window {strategy.window}, cap {config.capital_cap}'
    if _registered(ledger, config.account) == settings:
        return f'formal settings already registered: {summary}'
    ledger.record_confirmation(
        Confirmation(
            config.account,
            now,
            FORMAL_RULE,
            None,
            None,
            formal_text(settings, f'{summary}; {reason}'),
            confirmed=True,
        )
    )
    return f'formal settings registered: {summary}, {settings[:12]}'


def _phase(evidence: Evidence, config: Config) -> str:
    """Tell which phase of the trial the loaded configuration belongs to."""
    if not evidence.formal:
        return UNREGISTERED
    return FORMAL_PHASE if evidence.formal == config.trading_hash else DRILL_PHASE


def _own_ex_days(config: Config) -> tuple[frozenset[date], date | None]:
    """Return the strategy instrument's ex dates by IB's prices, and how far they go.

    Both come from the latest pair of downloads, made when a batch is prepared.
    """
    folder, contract = config.paths.snapshots, config.strategy.contract_id
    if not folder.is_dir():
        return frozenset(), None
    pair = [
        snapshots(folder, contract, series)
        for series in (Series.TRADES, Series.ADJUSTED_LAST)
    ]
    if not all(pair):
        return frozenset(), None
    trades, adjusted = (read_snapshot(history[-1].path) for history in pair)
    found = dividend_days(Download(trades, adjusted), config.check_limits)
    return found, min(frame.get_column('day')[-1] for frame in (trades, adjusted))


def _compare(evidence: Evidence, folder: Path) -> tuple[list[Comparison], str]:
    gap = evidence.gap() or evidence.adjustment_issue or evidence.issue
    if gap:
        return [], gap
    try:
        return replay(
            evidence.values,
            evidence.trades,
            folder,
            prices=evidence.prices,
            confirmations=evidence.confirmations,
        ), ''
    except MissingEvidenceError as error:
        return [], str(error)
    except SnapshotError, OSError:
        return [], 'unreadable TRADES snapshot'


def _comparison(
    rows: list[Comparison], confirmations: tuple[PaperException, ...] = ()
) -> str:
    lines = [
        f'cutoff {rows[-1].day} ET',
        'ET session   strategy NAV   model NAV   daily gap   cumulative gap   account NAV   stock   strategy cash   idle cash   strategy interest   accruals',
    ]
    for row in rows:
        item = row.allocation
        lines.append(
            f'{row.day}   {row.actual:.2f}   {row.model:.2f}   {row.daily:+.4%}   {row.cumulative:+.4%}   '
            f'{item.statement.nav:.2f}   {item.statement.stock:.2f}   {item.cash:.2f}   {item.idle_cash:.2f}   {item.interest:.2f}   '
            f'{item.nav - item.statement.stock - item.cash:.2f}'
        )
    for refund in refunds([row.allocation.statement for row in rows], confirmations):
        original = str(refund.original[0]) if refund.original else UNKNOWN
        lines.append(
            f'{refund.day} tax credit {refund.credit.withholding:.2f}, contract {refund.credit.contract}, original withholding {original}'
        )
    worst = sorted(rows, key=lambda row: abs(row.daily), reverse=True)[:WORST_DAYS]
    peak = max(rows, key=lambda row: abs(row.cumulative))
    lines.append(
        f'maximum absolute cumulative gap {abs(peak.cumulative):.4%} on {peak.day} ({peak.cumulative:+.4%})'
    )
    lines.append(
        f'cumulative gap {rows[-1].cumulative:+.4%} (both sides pay the commissions charged)'
    )
    lines.append(
        'largest daily gaps: '
        + ', '.join(f'{row.day} {row.daily:+.4%}' for row in worst)
    )
    return '\n'.join(lines)


def _gateway(config: Config, now: datetime) -> list[str]:
    """Report how often the schedule waited for the Gateway; no check goes by it."""
    try:
        return summary(read_waits(waits_path(config.paths.ledger, config.account)), now)
    except WaitsFileError as error:
        return [f'Gateway waits: {UNKNOWN} | {error}']


def _commissions(evidence: Evidence) -> str:
    """Compare what IB charged with the one-way cost the backtests assume."""
    charged = -sum((row.commissions for row in evidence.values), Decimal(0))
    traded = sum((trade.value for trade in evidence.trades), Decimal(0))
    if not traded:
        return f'commissions {charged:.2f} USD, nothing traded yet'
    return (
        f'commissions {charged:.2f} USD on {traded:.2f} USD traded, '
        f'{charged / traded:.4%} one way; at the {ASSUMED_COST:.2%} of the backtests '
        f'it would be {traded * ASSUMED_COST:.2f} USD'
    )


def _status(*, passed: bool | None) -> str:
    if passed is None:
        return UNKNOWN
    return 'PASS' if passed else 'FAIL'


def _symbol(config: Config, name: str | None) -> int | None:
    matches = [
        item.contract_id for item in config.instruments if item.yahoo_symbol == name
    ]
    return matches[0] if len(matches) == 1 else None


def _treasury(config: Config, symbol: str | None) -> int | None:
    """Prefer the strategy reserve. Older configurations can list SGOV directly."""
    reserve = config.strategy.reserve
    if reserve is not None:
        return config.instrument(reserve.contract_id).contract_id
    return _symbol(config, 'SGOV') or _symbol(config, symbol)


def _weekly_flips(decisions: list[Decision]) -> dict[str, bool]:
    """Compare only adjacent exchange weeks with an unambiguous recorded decision."""
    if not decisions:
        return {}
    by_day: dict[date, list[Decision]] = defaultdict(list)
    for decision in decisions:
        by_day[decision.day].append(decision)
    sessions = exchange_sessions(min(by_day), max(by_day) + timedelta(days=10))
    weekly = [
        s.day
        for s, following in pairwise(sessions)
        if s.day.isocalendar()[:2] != following.day.isocalendar()[:2]
    ]
    changes: dict[str, bool] = {}
    for earlier, later in pairwise(weekly):
        if len(by_day[earlier]) != 1 or len(by_day[later]) != 1:
            continue
        before, after = by_day[earlier][0], by_day[later][0]
        if bool(before.spy) != bool(after.spy):
            changes[after.batch] = bool(after.spy)
    return changes


def _rotations(
    trades: list[Execution],
    spy: int | None,
    treasury: int | None,
    decisions: list[Decision] | None = None,
    *,
    manual: bool = False,
) -> dict[date, bool]:
    """Return the day each rotation was completed and whether it went into SPY.

    Require a weekly SPY flip for rules, a program target crossing zero for drills.
    """
    if not spy or not treasury or spy == treasury:
        return {}
    flips = _weekly_flips(decisions or [])
    eligible = sorted(
        (
            trade
            for trade in trades
            if trade.complete and trade.shares and trade.contract in (spy, treasury)
        ),
        key=lambda trade: trade.day,
    )
    if not eligible:
        return {}
    sessions = {
        s.day: i
        for i, s in enumerate(exchange_sessions(eligible[0].day, eligible[-1].day))
    }
    matches: dict[date, bool] = {}
    sale: Execution | None = None
    for trade in eligible:
        if trade.manual != manual or trade.day not in sessions:
            sale = None
        elif trade.shares < 0:
            sale = trade
        elif sale:
            if 1 <= sessions[trade.day] - sessions[
                sale.day
            ] <= MAX_FAILED_BUYS and _matched(sale, trade, spy, flips):
                matches[trade.day] = trade.contract == spy
            sale = None
    return matches


def _matched(sale: Execution, buy: Execution, spy: int, flips: dict[str, bool]) -> bool:
    if (
        sale.contract == buy.contract
        or sale.batch == buy.batch
        or sale.strategies != buy.strategies
    ):
        return False
    entering = buy.contract == spy
    if sale.manual:
        return buy.target == buy.shares if entering else sale.target == 0
    signal = sale.signal_batch or sale.batch
    # A buy that needed a second try follows the batch that failed, not the sale;
    # the weekly signal they share is what makes them one rotation.
    linked = (
        buy.follows == sale.batch
        if buy.signal_batch is None
        else buy.signal_batch == signal
    )
    return flips.get(signal) is entering and linked and (entering or sale.target == 0)


@dataclass(frozen=True, slots=True)
class _Handling:
    """How the days on which something happened were handled, as of the cutoff."""

    handled: tuple[date, ...] = ()
    failed: tuple[date, ...] = ()
    open: tuple[date, ...] = ()
    """Days whose jobs can still be done after the cutoff."""

    def text(self) -> str:
        """Say what happened, or that nothing did."""
        if not (self.handled or self.failed or self.open):
            return ABSENT
        parts = [f'{len(self.handled)} handled']
        for name, days in (('FAILED', self.failed), ('not over', self.open)):
            if days:
                parts.append(f'{len(days)} {name} ({", ".join(map(str, days))})')
        return ', '.join(parts)


def _handling(
    evidence: Evidence, config: Config, days: set[date], *, retried: bool = False
) -> _Handling:
    """Judge days by the scheduled jobs that were due on them.

    A day is handled when each of its jobs succeeded within its window: the
    settling, except on the launch day, which the program did not open, and
    the rule's evaluation where the day is one. With `retried` only the runs
    are asked, whatever day it is, for one that succeeded after a delay.
    """
    if not days:
        return _Handling()
    launch, last = evidence.sessions[0].day, evidence.sessions[-1].day
    done: dict[bool | None, list[date]] = {True: [], False: [], None: []}
    windows = _windows(
        config, launch, last, every_run=retried, evenings=evidence.evenings
    )
    for day in sorted(days):
        verdicts: list[bool | None] = []
        for job, due, earliest, deadline in windows:
            if due != day or (job == Job.SETTLE and (retried or day == launch)):
                continue
            jobs = [
                item
                for item in evidence.jobs
                if (item.job, item.day) == (job, day)
                and earliest <= item.started <= item.finished < deadline
                and item.finished.astimezone(REPORT_ZONE).date() <= last
            ]
            good = any(
                item.succeeded and (not retried or _after_delay(item, jobs))
                for item in jobs
            )
            over = deadline.astimezone(REPORT_ZONE).date() <= last
            verdicts.append(True if good else False if over else None)
        worst = False if False in verdicts else None if None in verdicts else True
        done[worst].append(day)
    return _Handling(tuple(done[True]), tuple(done[False]), tuple(done[None]))


def _after_delay(job: PaperJob, jobs: list[PaperJob]) -> bool:
    """Tell whether a run made up for one that late data had stopped."""
    return any(
        prior.delayed
        and not prior.succeeded
        and prior.finished < job.started
        and prior.config_hash == job.config_hash
        for prior in jobs
    )


def _market_paths(
    evidence: Evidence, config: Config, spy: int | None, treasury: int | None
) -> dict[str, _Handling]:
    """Return what the calendar and the market brought, and how it was handled."""
    if not evidence.sessions:
        return dict.fromkeys(
            ('SPY ex', 'Treasury ex', 'early close', 'delay retry'), _Handling()
        )
    days = {session.day for session in evidence.sessions}
    posted = {
        (event.contract, event.ex_date)
        for row in evidence.values
        for event in row.distributions
        if event.kind == 'accrual'
        and event.code == 'Po'
        and event.dividend > 0
        and event.ex_date in days
        and event.contract in (row.ex_contracts or ())
    }
    ex_days = {
        contract: {day for key, day in posted if key == contract and day is not None}
        for contract in (spy, treasury)
    }
    early = {
        s.day
        for s in evidence.sessions
        if s.closes.astimezone(REPORT_ZONE).time() < time(16)
    }
    delayed = {
        job.day
        for job in evidence.jobs
        if job.job == Job.RUN
        and job.day in days
        and job.delayed
        and not job.succeeded
        and job.finished.astimezone(REPORT_ZONE).date() <= evidence.sessions[-1].day
    }
    # SPY is not held while the rule is out, and the ex date still tests the data.
    own = ex_days[spy] | (evidence.own_ex_days & days)
    return {
        'SPY ex': _handling(evidence, config, own),
        'Treasury ex': _handling(evidence, config, ex_days[treasury]),
        'early close': _handling(evidence, config, early),
        'delay retry': _handling(evidence, config, delayed, retried=True),
    }


def _paths(evidence: Evidence, config: Config, symbol: str | None) -> str:
    """Report check 2: what the rule must do often, and what may not happen at all.

    Buys and sells count from the rule and from manual targets. Rotations must
    be the rule's, in both directions. The Treasury ETF pays every month, so its
    ex dates are asked for. SPY's ex dates, early closes and late data come when
    they come: each that came must have been handled (design section 7.1).
    """
    spy, treasury = config.strategy.contract_id, _treasury(config, symbol)

    def days(sign: int, *, manual: bool) -> int:
        return len(
            {
                t.day
                for t in evidence.trades
                if t.complete and t.manual == manual and t.shares * sign > 0
            }
        )

    found = {
        name: (days(sign, manual=False), days(sign, manual=True))
        for name, sign in (('buy', 1), ('sell', -1))
    }
    rule = _rotations(evidence.trades, spy, treasury, evidence.decisions)
    drills = _rotations(evidence.trades, spy, treasury, manual=True)
    into = sum(rule.values())
    market = _market_paths(evidence, config, spy, treasury)
    reserve = market['Treasury ex']
    asked = [
        *((name, sum(counts), MIN_COUNT) for name, counts in found.items()),
        ('rule rotation', len(rule), MIN_COUNT),
        ('rotation out of SPY', len(rule) - into, 1),
        ('rotation into SPY', into, 1),
        ('Treasury ex', len(reserve.handled), MIN_COUNT),
    ]
    short = [f'{name} {count}/{least}' for name, count, least in asked if count < least]
    offered = [market[name] for name in ('SPY ex', 'early close', 'delay retry')]
    complete = bool(
        spy
        and treasury
        and evidence.jobs
        and not evidence.issue
        and not evidence.adjustment_issue
        and not evidence.gap()
        and all(row.ex_contracts is not None for row in evidence.values)
    )
    unseen = _unseen(evidence, spy)
    passed: bool | None = not short and not any(item.failed for item in offered)
    if not complete or (passed and (unseen or any(item.open for item in offered))):
        passed = None
    texts = {name: item.text() for name, item in market.items()}
    if unseen:
        looked = f'尚未核对到 {unseen}'
        seen = '' if texts['SPY ex'] == ABSENT else f'{texts["SPY ex"]}, '
        texts['SPY ex'] = f'{seen}{looked}'
    parts = [
        *(
            f'{name} {sum(counts)} (rule {counts[0]}, manual {counts[1]})'
            for name, counts in found.items()
        ),
        (
            f'rule rotation {len(rule)} (out of SPY {len(rule) - into}, into SPY {into}), '
            f'manual rotation {len(drills)}'
        ),
        *(f'{name}: {text}' for name, text in texts.items()),
    ]
    if short:
        parts.append('still needed: ' + ', '.join(short))
    if not treasury:
        parts.append('Treasury ETF unspecified')
    if any(row.ex_contracts is None for row in evidence.values):
        parts.append('missing Change in Dividend Accruals section')
    if any(
        item.kind == 'accrual' and item.code == 'Po' and item.ex_date != row.day
        for row in evidence.values
        for item in row.distributions
    ):
        parts.append('posting date differs from ex date, counted by ex date')
    return f'2. paths {_status(passed=passed)} | ' + ' | '.join(parts)


def _unseen(evidence: Evidence, spy: int | None) -> date | None:
    """Return the last session on which an ex date of SPY could have gone unnoticed.

    A statement shows it when shares are held. Otherwise only the prices do,
    and they are downloaded when a batch is prepared.
    """
    checked = evidence.own_checked
    unseen = [
        session.day
        for session in evidence.sessions
        if (checked is None or session.day > checked)
        and not sum(
            trade.shares
            for trade in evidence.trades
            if trade.contract == spy and trade.day < session.day
        )
    ]
    return max(unseen, default=None)


def _windows(
    config: Config,
    first: date,
    last: date,
    *,
    every_run: bool = False,
    evenings: frozenset[date] = frozenset(),
) -> list[tuple[Job, date, datetime, datetime]]:
    """Return when each session's jobs may run: its settling and the rule's evaluation.

    Evaluations are due on the rule's evaluation days and on the `evenings`
    on which a rotation waits for its buy, or with `every_run` after each
    session, as the schedule starts them for a reserve.
    """
    windows: list[tuple[Job, date, datetime, datetime]] = []
    sessions = exchange_sessions(first, last + timedelta(days=10))
    for current, following in pairwise(sessions):
        opened, closed = current.opens + SETTLE_AFTER_OPEN, current.closes
        windows.append((Job.SETTLE, current.day, opened, closed))
        weekly = current.day.isocalendar()[:2] != following.day.isocalendar()[:2]
        if (
            every_run
            or weekly
            or config.strategy.frequency is Frequency.DAILY
            or current.day in evenings
        ):
            cutoff = following.opens - config.timing.cutoff_lead
            windows.append((Job.RUN, current.day, closed + RUN_AFTER_CLOSE, cutoff))
    return windows


def _due(
    config: Config,
    start: datetime,
    now: datetime,
    evenings: frozenset[date] = frozenset(),
) -> list[tuple[Job, date, datetime, datetime]]:
    """Return the jobs whose deadline has passed, a run's being its submission cutoff."""
    first, last = start.date() - timedelta(days=14), now.date() + timedelta(days=4)
    windows = _windows(config, first, last, evenings=evenings)
    return [due for due in windows if start < due[3] <= now]


def _operations(evidence: Evidence, config: Config, now: datetime) -> str:
    """Report check 3 for the loaded settings; only the registered ones can pass it."""
    start = now - timedelta(weeks=4)
    due = _due(config, start, now, evidence.evenings)
    phase = _phase(evidence, config)
    recent = [item for item in evidence.overdue if item.day > start.date()]
    late = sum(item.bought is not None for item in recent)
    missed: list[str] = []
    absent: list[str] = []
    hashes = (config.trading_hash, config.file_hash)
    for job, day, earliest, deadline in due:
        attempts = [
            item
            for item in evidence.jobs
            if item.day == day and item.job == job and item.config_hash in hashes
        ]
        if not attempts:
            absent.append(f'{day} {job}')
        elif not any(
            item.succeeded and earliest <= item.started <= item.finished < deadline
            for item in attempts
        ):
            missed.append(f'{day} {job}')
    enough = (
        phase == FORMAL_PHASE
        and evidence.sessions
        and evidence.sessions[0].day <= start.date()
        and not absent
        and not evidence.pending_comparisons
        and not any(
            start < job.started <= now and job.config_hash not in hashes
            for job in evidence.jobs
        )
    )
    verdict = True if enough else None
    if missed or evidence.differences or evidence.failed_orders or recent:
        verdict = False
    if evidence.lag > MAX_LAG:
        verdict = None
    first = min(missed + absent, default='none')
    return (
        f'3. four weeks {_status(passed=verdict)} | {phase} (window {config.strategy.window}) | '
        f'{start.date()}..{now.date()} ET, '
        f'{len(due)} due, {len(missed)} failed, {len(absent)} unknown, '
        f'first gap {first}, incomplete orders {evidence.failed_orders}, missing targets {len(recent) - late}, late purchases {late}, '
        f'unexplained differences {evidence.differences}, pending Flex {evidence.pending_comparisons}'
    )


def _confirmation_lines(evidence: Evidence) -> list[str]:
    lines = list(evidence.limit_history)
    lines.extend(
        f'{item.deadline} ET: '
        + (
            f'late purchase for the rotation of {item.batch}, contract {item.contract}: '
            f'due by {item.deadline}, bought on {item.bought}'
            if item.bought
            else f'missing order for approved target in {item.batch}, contract {item.contract}'
        )
        for item in evidence.overdue
    )
    for item in evidence.confirmations:
        if item.adjustment_id:
            kind = f'adjustment {item.adjustment_id}, cash {item.cash:+f}'
        elif item.refund:
            kind = f'refund {item.refund} matched to {item.withholding}'
        else:
            kind = 'statement revision'
        state = (
            f'superseded by #{item.superseded_by}' if item.superseded_by else 'active'
        )
        lines.append(
            f'#{item.number} {item.day} {kind} ({state}), confirmed {item.at.astimezone(REPORT_ZONE):%Y-%m-%d %H:%M:%S} ET: {item.reason}'
        )
    unknown = [
        r for r in refunds(evidence.values, evidence.confirmations) if not r.original
    ]
    for refund in unknown:
        lines.append(
            f'unmatched refund {refund.day}/{refund.number}, contract {refund.credit.contract}, amount {refund.credit.withholding}'
        )
        lines.extend(
            f'withholding {row.day}/{n}, amount {debit.withholding}'
            for row in evidence.values
            if row.day < refund.day
            for n, debit in enumerate(tax_rows(row, positive=False), 1)
            if debit.contract == refund.credit.contract
        )
    return lines


def _readiness(
    evidence: Evidence, config: Config, symbol: str | None, now: datetime
) -> str:
    cutoff = evidence.sessions[-1].day if evidence.sessions else None
    header = (
        f'{_phase(evidence, config)} | cutoff {cutoff or "unavailable"} ET, '
        f'lag {evidence.lag} sessions {evidence.coverage_note}'
    ).rstrip()
    operations = _operations(evidence, config, now)
    if evidence.lag > MAX_LAG:
        header += f', evidence exceeds {MAX_LAG}-session limit'
        lines = [
            f'1. daily records {UNKNOWN}',
            f'2. paths {UNKNOWN}',
            operations,
            f'4. strategy deviation {UNKNOWN}',
            f'5. strategy drawdown {UNKNOWN}',
        ]
    else:
        record_gap = (
            evidence.gap()
            or detail_gap(evidence.values, evidence.trades, evidence.confirmations)
            or evidence.adjustment_issue
            or evidence.issue
        )
        coverage = f'{len(evidence.values)}/{len(evidence.sessions)} sessions'
        lines = [
            f'1. daily records {_status(passed=None if record_gap else True)} | {coverage} {record_gap}'.rstrip(),
            _paths(evidence, config, symbol),
            operations,
            *_financial_checks(evidence, config),
        ]
    relevant = [
        item
        for item in evidence.confirmations
        if cutoff and item.day <= cutoff and not item.superseded_by
    ]
    paths = sum(item.refund is None for item in relevant)
    for index, count in enumerate(
        (len(relevant), paths, 0, len(relevant), len(relevant))
    ):
        if count:
            lines[index] += f' | 含人工确认 {count} 项'
    lines.append(_commissions(evidence))
    lines.extend(_gateway(config, now))
    return '\n'.join([header, *lines, *_confirmation_lines(evidence)])


def _financial_checks(evidence: Evidence, config: Config) -> list[str]:
    count = sum(
        trade.complete and not trade.manual and bool(trade.shares)
        for trade in evidence.trades
    )
    minimum = ''
    if len(evidence.values) < MIN_SESSIONS or count < MIN_COUNT:
        minimum = f'{len(evidence.values)}/{MIN_SESSIONS} sessions, {count}/{MIN_COUNT} filled rule orders'
    rows, issue = _compare(evidence, config.paths.snapshots)
    pending = evidence.open_rule
    integrity = evidence.gap() or detail_gap(
        evidence.values, evidence.trades, evidence.confirmations
    )
    reasons = [
        reason
        for reason in (
            minimum,
            integrity,
            issue if issue != integrity else '',
            'unsettled rule order' if pending else '',
        )
        if reason
    ]
    gap = ' | '.join(reasons)
    if rows:
        peak = max(rows, key=lambda row: abs(row.cumulative))
        verdict = _status(passed=None if gap else abs(peak.cumulative) <= MAX_GAP)
        gap = (
            f'{verdict} | max {abs(peak.cumulative):.4%} on {peak.day} ({peak.cumulative:+.4%}), limit 0.3% {gap}'
        ).rstrip()
    else:
        gap = f'{UNKNOWN} | {gap}'
    lines = [f'4. strategy deviation {gap}']
    reason = integrity or minimum or evidence.adjustment_issue
    try:
        loss = (
            None
            if reason
            else drawdown(
                evidence.values,
                flows=adjustment_flows(
                    evidence.values, evidence.confirmations, evidence.prices or {}
                ),
            )
        )
    except MissingEvidenceError as error:
        reason, loss = str(error), None
    if loss is None:
        lines.append(f'5. strategy drawdown {UNKNOWN} | {reason}')
    else:
        lines.append(
            f'5. strategy drawdown {_status(passed=loss <= MAX_DRAWDOWN)} | {loss:.4%}, limit 20%'
        )
    return lines


def _exception(
    args: argparse.Namespace, config: Config, now: datetime
) -> tuple[PaperException, DailyValue | None]:
    if args.day > now.astimezone(REPORT_ZONE).date() or not exchange_sessions(
        args.day, args.day
    ):
        message = '--day must be a non-future exchange session'
        raise BackfillError(message)
    if bool(args.refund) != bool(args.withholding) or (
        args.cash_change is not None and not args.adjustment
    ):
        message = 'pair --refund with --withholding, and use --cash-change only with --adjustment'
        raise ConfigError(message)
    statement = None
    if args.statement:
        rows = _local_activity(args.statement, config.account)
        if len(rows) != 1 or rows[0].day != args.day or args.cash_change is not None:
            message = (
                'supply just the revised statement for --day without --cash-change'
            )
            raise ConfigError(message)
        statement = rows[0]
    raw = args.cash_change if args.cash_change is not None else '0'
    if not re.fullmatch(r'[+-]?[0-9]{1,18}(?:\.[0-9]{1,12})?', raw):
        message = 'expected a signed decimal cash change'
        raise ConfigError(message)
    cash = require_amount('cash change', Decimal(raw), negative=True)
    item = PaperException(
        args.day,
        args.reason,
        now,
        args.adjustment,
        cash=cash,
        replaces=args.replace,
        refund=args.refund,
        withholding=args.withholding,
    )
    return item, statement


def _record(args: argparse.Namespace, config: Config, now: datetime) -> tuple[int, str]:
    """Acknowledge one dated event or record a limit without placing any order."""
    check_paths_are_private(args.config, config)
    if args.command == BACKFILL:
        return 0, _backfill(config, args.since, args.flex, now)
    exception = _exception(args, config, now) if args.command == CONFIRM else None
    config.paths.locks.mkdir(parents=True, exist_ok=True)
    with (
        RunLock.acquire(lock_path(config.paths.locks, config.account)) as lock,
        closing(Ledger.open(config.paths.ledger)) as ledger,
    ):
        if args.command == FORMAL:
            return 0, _register(ledger, config, args.reason, now)
        backup = backup_path(config, ledger.version(), lock)
        if exception is None:
            ledger.set_paper_limit(
                config.account,
                args.effective,
                config.capital_cap,
                backup=backup,
                previous=args.replace,
                reason=args.reason or '',
                at=now,
            )
            return 0, f'paper limit effective {args.effective} ET'
        item, statement = exception
        changed = ledger.confirm_paper(
            config.account, item, statement=statement, backup=backup
        )
        return 0, f'{item.day} ET: ' + (
            'confirmation recorded' if changed else 'already recorded'
        )


def command(arguments: argparse.Namespace) -> tuple[int, str]:
    """Report observed evidence, keeping file paths and account ids out of errors."""
    try:
        config = load_config(arguments.config)
        if config.mode is not Mode.PAPER:
            return 2, 'usage: paper accounts only'
        now = datetime.now(REPORT_ZONE)
        if arguments.command in (BACKFILL, CONFIRM, CAP, FORMAL):
            return _record(arguments, config, now)
        evidence = _read(config, now)
        if arguments.command == READINESS:
            if arguments.treasury and _treasury(config, arguments.treasury) in (
                None,
                config.strategy.contract_id,
            ):
                return 2, 'usage: designate a configured short Treasury ETF'
            return 0, _readiness(evidence, config, arguments.treasury, now)
        rows, issue = _compare(evidence, config.paths.snapshots)
        summary = (
            f'{UNKNOWN} | {issue}'
            if issue
            else _comparison(rows, evidence.confirmations)
        )
        return int(bool(issue)), '\n'.join(
            filter(
                None,
                [
                    summary,
                    evidence.coverage_note,
                    _commissions(evidence),
                    *_confirmation_lines(evidence),
                ],
            )
        )
    except ConfigError as error:
        return 2, f'usage: {error}'
    except BackfillError as error:
        return 1, f'stopped: {error}'
    except (LedgerError, RunLockHeldError, OSError, sqlite3.Error) as error:
        return 1, f'stopped: {type(error).__name__}'
    except (FlexError, ValueError) as error:
        return 1, f'stopped: {error}'
