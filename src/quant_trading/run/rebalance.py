"""One rebalance: steps a to g of design sections 4, 4.2, 4.3 and 4.7.

The run takes what earlier runs left to a settled state, finds the rebalance,
checks and stores the prices, plans the orders, asks the owner, recomputes
and sends. It reaches the outside only through the ports it is handed.
"""

import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC
from decimal import Decimal
from typing import Protocol
lazy from collections.abc import Sequence
lazy from datetime import date, datetime
lazy from pathlib import Path

from quant_trading.broker.hours import HoursError
from quant_trading.broker.port import BrokerError
from quant_trading.common.records import Target
from quant_trading.data.checks import (
    CheckOutcome,
    Download,
    Evidence,
    Rule,
    Verdict,
    check_download,
    price_to_buy_at,
)
from quant_trading.data.snapshots import (
    Series,
    closes,
    frame,
    read_snapshot,
    snapshots,
    write_snapshot,
)
from quant_trading.ledger.notes import follow_up_text, read_rule_note, rule_note
from quant_trading.ledger.reconcile import ledger_positions, position_differences
from quant_trading.ledger.store import (
    Confirmation,
    LedgerError,
    NewBatch,
    NewOrder,
    OrderTerms,
    OrderType,
    OrderUpdate,
    SnapshotUse,
    TimeInForce,
    batch_id,
)
from quant_trading.orders.planning import (
    MAX_FAILED_BUYS,
    PlanningStopError,
    Side,
    plan_orders,
)
from quant_trading.orders.states import BatchState, OrderState, Source
from quant_trading.run.lock import RunLockLostError
from quant_trading.run.report import (
    Account,
    BatchReport,
    append_section,
    batch_report,
    eastern,
    run_report,
    stop_report,
    write_report,
)
from quant_trading.run.schedule import (
    Frequency,
    current_rebalance,
    exchange_sessions,
    next_weekly_evaluation_day,
    sessions_near,
    weekly_evaluation_day,
)
from quant_trading.run.settle import FlexAccess, read_checked_records, settle
from quant_trading.strategy.signals import moving_average_signal
from quant_trading.strategy.targets import (
    Room,
    Weight,
    follow_up_goal,
    is_reached,
    needs_rebalance,
    net_targets,
    sizing_capital,
    target_shares,
    weekly_goal,
    within_room,
)
from quant_trading.submit.port import NodeStart, Outcome, SubmitResult, SubmitterError
lazy from quant_trading.broker.flex import FlexSource
lazy from quant_trading.broker.port import AccountSummary, Broker, BrokerOrder
lazy from quant_trading.data.snapshots import Bar
lazy from quant_trading.ledger.store import BatchRecord, Ledger, OrderRecord
lazy from quant_trading.orders.planning import OrderPlan, PlannedOrder
lazy from quant_trading.run.config import NOT_SENT_YET, Config, Mode, Strategy
lazy from quant_trading.run.lock import RunLock
lazy from quant_trading.run.ports import Clock, YahooSource
lazy from quant_trading.run.schedule import RebalanceWindow
lazy from quant_trading.run.scheduled import Attempts
lazy from quant_trading.run.settle import IbRecords, Settled
lazy from quant_trading.strategy.signals import MovingAverageSignal
lazy from quant_trading.submit.port import Submitter

MANUAL_STRATEGY = 'manual'
"""The strategy id of a target the owner set by hand (O7)."""
BY_SCHEDULE = 'by the schedule, unattended, on the paper account'
"""The note on a batch that a tick approved."""
_ENDED = re.compile(r'rotation ended \((?P<why>[a-z]+)\): (?P<reason>.+)')
"""A note on a weekly check's batch: its rotation is over, whatever is left of it."""
_LACKS = re.compile(r'report of batch (?P<batch>\S+) lacks: (?P<reason>.+)')
_COMPLETE = re.compile(r'report of batch (?P<batch>\S+) has: (?P<reason>.+)')
"""Notes beside that one: a report that could not be written, and that it was later."""
_SENT_STATES = frozenset({BatchState.SENT, BatchState.CLOSED})
_STAMP = '%Y%m%dT%H%M%SZ'


class Console(Protocol):
    """How the run talks to the owner: lines out, answers in."""

    def say(self, line: str) -> None:
        """Show one line."""
        ...

    def ask(self, question: str) -> str:
        """Show a question and return the answer; empty at the end of input."""
        ...


@dataclass(frozen=True, slots=True)
class Ports:
    """The five ports of a run (design section 4.7)."""

    broker: Broker
    submitter: Submitter
    yahoo: YahooSource
    clock: Clock
    flex: FlexSource


@dataclass(frozen=True, slots=True)
class Ending:
    """How a run ended: its exit status and the one line it shows."""

    status: int
    line: str
    missing_dividends: frozenset[int] = frozenset()
    check_report: Path | None = None
    late_data: bool = False
    """A bar or an event of the evaluation day was seen to be missing on the way."""
    evaluated: bool = False
    """A rule evaluation completed, as distinct from a settle-only exit."""
    port_closed: str = ''
    """What the port did to the command's first connection, when that got no further."""


@dataclass(slots=True)
class Observed:
    """What a run has seen so far; it outlives a failure further on."""

    late_data: bool = False
    connected: bool = False
    """IB answered once; before that nothing was read, written or sent."""


@dataclass(frozen=True, slots=True)
class Context:
    """What every step of one run shares."""

    config: Config
    ports: Ports
    ledger: Ledger
    lock: RunLock
    console: Console
    attempt: Attempts | None = None
    observed: Observed = field(default_factory=Observed)

    @property
    def unattended(self) -> bool:
        """Only the scheduled command supplies an attempt."""
        return self.attempt is not None

    @property
    def account(self) -> str:
        """Return the account the run is bound to."""
        return self.config.account

    def now(self) -> datetime:
        """Return the time, in UTC."""
        moment = self.ports.clock.now()
        if moment.utcoffset() is None:
            message = 'the clock gave a time without a time zone'
            raise ValueError(message)
        return moment.astimezone(UTC)

    def reading(self) -> tuple[FlexAccess, datetime]:
        """Return what one settling reads with: the Flex report and the time."""
        flex = FlexAccess(self.ports.flex, self.account, self.config.flex_period_days)
        return flex, self.now()

    def records(self) -> IbRecords:
        """Discard a stale snapshot and retry only the reads on a checked connection."""

        def reconnect() -> None:
            self.console.say(
                'note: stale completed order; reading IB again on a new connection'
            )
            connect(self)

        return read_checked_records(self.ports.broker, self.lock, reconnect)

    def settle(self) -> Settled:
        """Finish collecting the broker records before changing the ledger."""
        records = self.records()
        settled = settle(
            self.ledger,
            self.account,
            self.ports.broker,
            self.reading(),
            records=records,
        )
        return _watch_rotations(self, settled)


class RunStopError(ValueError):
    """The run stops here; the message says why, for the one line it shows."""


class OutsideActivityError(RunStopError):
    """Something in the account is not the program's; the rule sends nothing beside it."""


@dataclass(frozen=True, slots=True)
class _Downloaded:
    """One instrument's download, checked and not yet stored."""

    contract_id: int
    bars: dict[Series, list[Bar]]
    download: Download
    at: datetime
    outcome: CheckOutcome


@dataclass(frozen=True, slots=True)
class _Rotation:
    """What the rule's batches since a weekly check have left to do (section 4.2)."""

    check: str
    """The batch of the weekly check; its snapshot holds the signal."""
    last: str
    """The latest of the batches; its targets are the ones to reach."""
    targets: dict[int, int]
    partly_bought: frozenset[int]
    """Instruments of which a buy has filled in part."""
    ended: bool = False
    """It is on record as ended, so the program does not go on with it."""


@dataclass(frozen=True, slots=True)
class _Due:
    """The rebalance to prepare."""

    window: RebalanceWindow
    signal_day: date
    """The signal uses this day's close; a follow-up keeps its week's."""
    rotation: _Rotation | None = None
    """What a follow-up batch finishes; None for any other batch."""


@dataclass(frozen=True, slots=True)
class _Prepared:
    """A stored batch with what steps e to g need of it."""

    batch_id: str
    window: RebalanceWindow
    plan: OrderPlan
    report: Path
    manual: bool


def say_settled(console: Console, settled: Settled) -> None:
    """Show what step a did, one line per fact."""
    for batch in settled.stopped_batches:
        console.say(f'stopped batch {batch}: its run ended before sending')
    for batch in settled.closed_batches:
        console.say(f'closed batch {batch}')
    for line in settled.needs_owner:
        console.say(f'needs the owner: {line}')
    for line in settled.unfinished:
        console.say(f'unfinished: {line}')
    for line in settled.differences:
        console.say(f'open difference: {line}')
    for line in settled.notes:
        console.say(f'note: {line}')


def settled_ending(settled: Settled) -> Ending | None:
    """Return how a run ends on what step a left, or None when the account is free."""
    if settled.needs_owner:
        return Ending(1, 'stopped: an order needs an owner resolution')
    if settled.unfinished:
        return Ending(
            1,
            "stopped: an order is not final yet; it rests at IB or waits for IB's record",
        )
    if settled.differences:
        return Ending(1, 'stopped: a reconciliation difference is open')
    return None


def settle_only(context: Context) -> Ending:
    """Run step a alone: the `settle` command."""
    connect(context)
    try:
        settled = context.settle()
    finally:
        context.ports.broker.disconnect()
    say_settled(context.console, settled)
    return settled_ending(settled) or Ending(0, 'settled: nothing is left open')


def _changed_outside(context: Context, batch: str) -> bool:
    """Tell whether the owner recorded a trade in the rule's instruments since a batch."""
    ledger, strategy = context.ledger, context.config.strategy
    since = ledger.batch_events(batch)[0].at
    ids = _rule_instruments(strategy)
    return any(
        adjustment.contract_id in ids and adjustment.quantity and adjustment.at > since
        for adjustment in ledger.adjustments(context.account)
    )


def _concluded(context: Context, first: date, last: date) -> list[BatchRecord]:
    """Return the batches from `first` to `last` that sent orders or had none to send.

    A manual batch without orders is left out: it only looked.
    """
    return [
        batch
        for session in exchange_sessions(first, last)
        for batch in context.ledger.batches_on(context.account, session.day)
        if batch.state in _SENT_STATES
        or (batch.state is BatchState.NO_ORDERS and not batch.manual)
    ]


def _since_check(batches: list[BatchRecord], week: date) -> list[BatchRecord]:
    """Return the batches from the rule's weekly check on; none when it sent nothing."""
    checks = [
        index
        for index, batch in enumerate(batches)
        if batch.evaluation_day == week and not batch.manual
    ]
    return batches[checks[-1] :] if checks else []


def _buys(context: Context, batch: BatchRecord) -> list[OrderRecord]:
    """Return a batch's buy orders."""
    return [
        record
        for record in context.ledger.orders(batch.batch_id)
        if record.order.side is Side.BUY
    ]


def _exhausted(context: Context, batches: list[BatchRecord]) -> str:
    """Say that the buys since a weekly check have failed too often, or nothing."""
    failed = sum(
        any(
            record.filled_quantity < record.order.quantity
            for record in _buys(context, batch)
        )
        for batch in batches
        if not batch.manual
    )
    if failed < MAX_FAILED_BUYS:
        return ''
    return (
        f'the buys of the weekly batch {batches[0].batch_id} did not fill on '
        f'{failed} sessions and are not tried again before the next weekly check'
    )


def _decided_with(context: Context, batch: BatchRecord) -> str:
    """Return the decision hash a batch of the rule recorded, or an empty string."""
    note = read_rule_note(context.ledger.batch_events(batch.batch_id)[0].note)
    return note.decision if note else ''


def _notes(context: Context, batch: str, kind: re.Pattern[str]) -> list[re.Match[str]]:
    """Return the notes of one kind among a batch's events, oldest first."""
    found = [kind.match(event.note) for event in context.ledger.batch_events(batch)]
    return [match for match in found if match]


def _ends(context: Context, check: str) -> set[str]:
    """Return the causes for which the rotation of a weekly batch has ended."""
    return {match['why'] for match in _notes(context, check, _ENDED)}


def _end_rotation(
    context: Context, batches: list[BatchRecord], why: str, reason: str, *, tell: bool
) -> str:
    """Record on the weekly batch that its rotation has ended, once per cause.

    The record is what later runs go by: whatever the configuration says by
    then, nothing goes on before the next weekly check. `tell` also writes
    the reason into the latest batch's report; when that fails the ledger
    keeps what the report lacks, for `_complete_reports`. Returns the one
    line the console shows about it, or nothing when it was recorded before.
    """
    ledger, check, last = context.ledger, batches[0].batch_id, batches[-1].batch_id
    if why in _ends(context, check):
        return ''
    line = f'needs the owner: {reason}' if tell else f'the rotation ended: {reason}'
    if tell and (problem := _tell_owner(context, last, reason)):
        line += f' (its report could not be written: {problem})'
        lacks = f'report of batch {last} lacks: {reason}'
        ledger.note_on_batch(check, lacks, at=context.now())
    note = f'rotation ended ({why}): {reason}'
    ledger.note_on_batch(check, note, at=context.now())
    return line


def _complete_reports(context: Context, decided: list[BatchRecord]) -> list[str]:
    """Write what earlier runs could not write into a report, once it can be written.

    The stop does not depend on this. A report that still cannot be written
    is tried again by the next command that settles.
    """
    lines: list[str] = []
    for batch in decided:
        name = batch.batch_id
        done = {match.groups() for match in _notes(context, name, _COMPLETE)}
        for lacking in _notes(context, name, _LACKS):
            if lacking.groups() in done or _tell_owner(context, *lacking.groups()):
                continue
            note = f'report of batch {lacking["batch"]} has: {lacking["reason"]}'
            context.ledger.note_on_batch(name, note, at=context.now())
            lines.append(f'the report of batch {lacking["batch"]} is complete now')
    return lines


def _held_by_ledger(context: Context) -> dict[int, int]:
    """Return the positions the ledger implies; every order must be final."""
    ledger = context.ledger
    return ledger_positions(
        ledger.account_orders(context.account), ledger.adjustments(context.account)
    )


def _is_finished(context: Context, batch: BatchRecord, minimum: Decimal) -> bool:
    """Tell whether what is held is what a batch aimed at."""
    return is_reached(
        context.ledger.targets(batch.batch_id),
        _held_by_ledger(context),
        minimum_trade_value=minimum,
    )


def _current_week(context: Context) -> tuple[date, date]:
    """Return the latest weekly evaluation day and the latest session that closed."""
    now = context.now()
    latest = max(session.day for session in sessions_near(now) if session.closes <= now)
    return weekly_evaluation_day(latest), latest


def _end_failed_buys(
    context: Context, settled: Settled, decided: list[BatchRecord]
) -> list[str]:
    """End the rotations whose buys have failed too often, as they are settled.

    Each batch says which week it belongs to, so neither the time of the
    settling nor the present configuration matters. The latest closed batch
    is looked at every time, in case an earlier run ended before it could.
    """
    closed = [batch for batch in decided if batch.state is BatchState.CLOSED]
    lines: list[str] = []
    for batch in closed:
        if batch.batch_id not in settled.closed_batches and batch is not closed[-1]:
            continue
        day = batch.evaluation_day
        week = weekly_evaluation_day(day)
        since = _since_check(_concluded(context, week, day), week)
        own = [item for item in since if not item.manual]
        reason = _exhausted(context, own) if own else ''
        if reason:
            lines.append(_end_rotation(context, own, 'buys', reason, tell=True))
    return lines


def _end_changed(context: Context, batches: list[BatchRecord], *, settled: bool) -> str:
    """End a rotation that was decided with another configuration than the present.

    One that has ended already stays as it is, and the owner is not told again.
    """
    hashes = {_decided_with(context, batch) for batch in batches}
    if hashes == {context.config.decision_hash} or _ends(context, batches[0].batch_id):
        return ''
    last = batches[-1]
    following = next_weekly_evaluation_day(batches[0].evaluation_day)
    reason = (
        f'the configuration has changed since batch {last.batch_id}; the next weekly '
        f'check, after the close of {following}, decides with the new one'
    )
    finished = settled and _is_finished(context, last, Decimal(0))
    return _end_rotation(context, batches, 'configuration', reason, tell=not finished)


def _watch_rotations(context: Context, settled: Settled) -> Settled:
    """Record the rotations that have ended, whatever command has just settled.

    What is due next does not matter here: a new weekly check may follow
    that knows nothing of the old rotation. Batches of the rule without a
    reserve have no rotation, and for them this only reads the ledger.
    """
    ledger, account = context.ledger, context.account
    decided = [
        batch
        for state in (BatchState.CLOSED, BatchState.SENT, BatchState.NO_ORDERS)
        for batch in ledger.batches(account, state)
        if not batch.manual and _decided_with(context, batch)
    ]
    if not decided:
        return settled
    lines = _complete_reports(context, decided)
    lines += _end_failed_buys(context, settled, decided)
    week, latest = _current_week(context)
    batches = _since_check(_concluded(context, week, latest), week)
    if (
        batches
        and _decided_with(context, batches[0])
        and not any(batch.manual for batch in batches)
    ):
        lines.append(_end_changed(context, batches, settled=settled.clean))
    return replace(settled, notes=(*settled.notes, *filter(None, lines)))


def _has_its_targets(context: Context, batch: BatchRecord) -> bool:
    """Tell whether a batch has exactly one target per instrument, all of the rule's.

    A row of another strategy for the same instrument is no second opinion:
    which of the two the batch traded on cannot be told.
    """
    strategy = context.config.strategy
    found = Counter(
        (target.strategy_id, target.contract_id)
        for target in context.ledger.targets(batch.batch_id)
    )
    return found == Counter(
        (strategy.strategy_id, contract_id)
        for contract_id in _rule_instruments(strategy)
    )


def _unfinished_rotation(
    context: Context, week: date, latest: date
) -> _Rotation | None:
    """Return what the rule's batches since the check of `week` left to do, if anything.

    Every order is final here and the ledger agrees with IB, so what is held
    against the last batch's targets says what did not happen. A manual batch
    that was sent and a trade the owner recorded end it: the owner took over.
    A batch that was stopped, skipped or rejected changes nothing.

    A rotation that is on record as ended is never continued, and one of
    which any batch lacks a target ends here: the owner is told instead.
    """
    ledger, config = context.ledger, context.config
    batches = _since_check(_concluded(context, week, latest), week)
    if not batches or any(batch.manual for batch in batches):
        return None
    check, last = batches[0], batches[-1]
    if _changed_outside(context, check.batch_id):
        return None
    if not _decided_with(context, check):
        # A batch of the rule before it had a reserve has nothing to go on with.
        return None
    broken = [
        batch.batch_id for batch in batches if not _has_its_targets(context, batch)
    ]
    if broken and not _ends(context, check.batch_id):
        reason = (
            f'the targets on record of batch {", ".join(broken)} are not one for each '
            'instrument of the rule, so the rotation is not continued before the next '
            f'weekly check, after the close of {next_weekly_evaluation_day(week)}'
        )
        line = _end_rotation(context, batches, 'targets', reason, tell=True)
        context.console.say(f'note: {line}')
    ends = _ends(context, check.batch_id)
    minimum = Decimal(0) if ends else config.limits.minimum_trade_value
    if not broken and _is_finished(context, last, minimum):
        return None
    return _Rotation(
        check.batch_id,
        last.batch_id,
        {
            target.contract_id: target.quantity
            for target in ledger.targets(last.batch_id)
        },
        frozenset(
            record.order.contract_id
            for batch in batches
            for record in _buys(context, batch)
            if 0 < record.filled_quantity < record.order.quantity
        ),
        bool(ends),
    )


def _tell_owner(context: Context, batch: str, reason: str) -> str:
    """Add a reason to a batch's report, unless it is there; return what went wrong."""
    path = context.config.paths.reports / f'{batch}.md'
    line = f'{reason[0].upper()}{reason[1:]}.'
    try:
        if path.exists() and line in path.read_text(encoding='utf-8', errors='replace'):
            return ''
        append_section(path, 'Needs the owner', [line])
    except OSError as error:
        return type(error).__name__
    return ''


def _first_decision(context: Context, week: date, latest: date) -> str:
    """Say from when a reserve's table decides, while no weekly check has used it."""
    config = context.config
    if config.strategy.reserve is None:
        return ''
    batches = _since_check(_concluded(context, week, latest), week)
    if batches and _decided_with(context, batches[0]) == config.decision_hash:
        return ''
    return (
        '; this configuration first decides after the close of '
        f'{next_weekly_evaluation_day(week)}'
    )


def _what_is_due(context: Context, *, manual: bool) -> _Due:
    """Return the regular rebalance, or the follow-up its week still needs."""
    config = context.config
    now, lead = context.now(), config.timing.cutoff_lead
    frequency = Frequency.DAILY if manual else config.strategy.frequency
    window = current_rebalance(now, frequency=frequency, cutoff_lead=lead)
    week = window.evaluation.day
    if window.cutoff_passed and not manual and config.strategy.reserve is not None:
        latest = current_rebalance(now, frequency=Frequency.DAILY, cutoff_lead=lead)
        rotation = _unfinished_rotation(context, week, latest.evaluation.day)
        if rotation is not None:
            return _Due(latest, week, rotation)
    return _Due(window, week)


def _find_rebalance(context: Context, *, manual: bool) -> _Due | Ending:
    """Return the rebalance to prepare, or how the run ends without one."""
    config = context.config
    due = _what_is_due(context, manual=manual)
    window = due.window
    day = window.evaluation.day
    if window.cutoff_passed:
        first = '' if manual else _first_decision(context, *_current_week(context))
        return Ending(
            0,
            f'settled: the cutoff of {eastern(window.cutoff)} for the evaluation '
            f'day {day} has passed, so no batch is prepared{first}',
        )
    if context.attempt and context.attempt.day != day:
        return Ending(1, 'stopped: the scheduled evaluation day changed')
    batches = context.ledger.batches_on(context.account, day)
    if context.attempt and context.attempt.pending:
        if context.attempt.pending.deferred and batches:
            return Ending(1, f'stopped: a batch already exists for {day}')
        if not context.attempt.allows(window, context.now(), config.timing.send_margin):
            return Ending(1, 'stopped: outside the dividend retry window')
    sent = [batch.batch_id for batch in batches if batch.state in _SENT_STATES]
    if sent:
        return Ending(
            0,
            f'settled: batch {sent[-1]} was already sent for the evaluation day {day}',
        )
    rejected = [b.batch_id for b in batches if b.state is BatchState.REJECTED]
    if context.unattended and rejected:
        return Ending(
            1,
            f'stopped: the owner rejected batch {rejected[-1]} for the evaluation '
            f'day {day}; the schedule approves no other',
        )
    if due.rotation is not None and due.rotation.ended:
        # Why was said when it ended, and stands in the report.
        return Ending(
            1,
            f'stopped: the rotation of weekly batch {due.rotation.check} has ended and '
            'nothing is sent before the next weekly check, after the close of '
            f'{next_weekly_evaluation_day(due.signal_day)}; the reason is in the '
            f'report of batch {due.rotation.last}',
        )
    return due


def _dividends_used(config: Config, contract_id: int) -> bool:
    """Tell whether an instrument's dividends matter: the reserve gives no signal."""
    reserve = config.strategy.reserve
    return reserve is None or contract_id != reserve.contract_id


def _download_one(
    context: Context, contract_id: int, evaluation_day: date
) -> _Downloaded:
    """Download both series of one instrument and check them.

    A series that ends before the evaluation day is noted as soon as it is
    seen, and so is a dividend that Yahoo does not know: the next request may fail.
    """
    config, broker = context.config, context.ports.broker
    bars: dict[Series, list[Bar]] = {}
    for series in (Series.TRADES, Series.ADJUSTED_LAST):
        received = broker.daily_bars(contract_id, series, years=config.history_years)
        if received and received[-1].day < evaluation_day:
            context.observed.late_data = True
        bars[series] = received
    at = context.now()
    if not all(bars.values()):
        message = f'IB returned an empty series for instrument {contract_id}'
        raise RunStopError(message)
    new = Download(frame(bars[Series.TRADES]), frame(bars[Series.ADJUSTED_LAST]))
    stored = {
        series: snapshots(config.paths.snapshots, contract_id, series)
        for series in bars
    }
    previous = None
    if all(stored.values()):
        previous = Download(
            read_snapshot(stored[Series.TRADES][-1].path),
            read_snapshot(stored[Series.ADJUSTED_LAST][-1].path),
        )
    first = min(series_bars[0].day for series_bars in bars.values())
    sessions = (
        [session.day for session in exchange_sessions(first, evaluation_day)]
        if first <= evaluation_day
        else []
    )
    yahoo = context.ports.yahoo.history(
        config.instrument(contract_id).yahoo_symbol, first, evaluation_day
    )
    outcome = check_download(
        Evidence(new, previous, yahoo, sessions, evaluation_day),
        config.check_limits,
        dividends_used=_dividends_used(config, contract_id),
    )
    if _dividends_used(config, contract_id) and _missing_dividends(
        {contract_id: outcome}, evaluation_day
    ):
        context.observed.late_data = True
    return _Downloaded(contract_id, bars, new, at, outcome)


def _confirm(context: Context, downloads: list[_Downloaded]) -> list[str]:
    """Ask the owner each question of the data checks; a no stops the run."""
    confirmed: list[str] = []
    if context.unattended and any(item.outcome.needs_owner for item in downloads):
        message = 'a question of the data checks needs the owner; run it by hand'
        raise RunStopError(message)
    for downloaded in downloads:
        for finding in downloaded.outcome.needs_owner:
            question = f'contract {downloaded.contract_id}: {finding.message}'
            answer = context.console.ask(f'{question}. Type yes to confirm: ')
            agreed = answer.strip() == 'yes'
            context.ledger.record_confirmation(
                Confirmation(
                    context.account,
                    context.now(),
                    finding.rule,
                    finding.series,
                    finding.day,
                    question,
                    agreed,
                )
            )
            if not agreed:
                message = 'a question of the data checks was not confirmed'
                raise RunStopError(message)
            confirmed.append(question)
    return confirmed


def _missing_dividends(checks: dict[int, CheckOutcome], day: date) -> frozenset[int]:
    """Identify only IB steps missing from a complete Yahoo answer on this day."""
    missing: set[int] = set()
    for contract, check in checks.items():
        if check.yahoo_dividend is None:
            return frozenset()
        if check.verdict is Verdict.PROCEED:
            continue
        if (
            check.yahoo_dividend
            or not any(step.day == day for step in check.dividend_steps)
            or len(check.failures) != 1
            or len(check.needs_owner) != 1
        ):
            return frozenset()
        failure, question = check.failures[0], check.needs_owner[0]
        if (
            failure.rule is not Rule.YFINANCE
            or failure.series is not None
            or failure.day != day
            or question.rule is not Rule.DIVIDEND_STEP
            or question.day != day
        ):
            return frozenset()
        missing.add(contract)
    return frozenset(missing)


def _dividends_confirmed(
    checks: dict[int, CheckOutcome], day: date, pending: frozenset[int]
) -> bool:
    """Require both the IB step and Yahoo event for every pending contract."""
    if any(check.yahoo_dividend is None for check in checks.values()):
        return False
    return pending.issubset(
        contract
        for contract, check in checks.items()
        if check.yahoo_dividend
        and any(step.day == day for step in check.dividend_steps)
    )


def _check_and_store(
    context: Context, evaluation_day: date
) -> tuple[list[_Downloaded], list[SnapshotUse], list[str]] | Ending:
    """Step b: download, check, ask, and only then store the snapshots."""
    config = context.config
    downloads = [
        _download_one(context, instrument.contract_id, evaluation_day)
        for instrument in config.instruments
    ]
    checks = {item.contract_id: item.outcome for item in downloads}
    # A late dividend of the reserve neither waits for a retry nor spoils one.
    with_dividends = {
        contract_id: outcome
        for contract_id, outcome in checks.items()
        if _dividends_used(config, contract_id)
    }
    pending = context.attempt.pending if context.attempt else None
    # The reserve's own event is not waited for; any other one is, also when
    # its instrument has left the configuration since.
    awaited = frozenset(
        contract_id
        for contract_id in (pending.contracts if pending is not None else ())
        if _dividends_used(config, contract_id)
    )
    unconfirmed = bool(awaited) and not _dividends_confirmed(
        with_dividends, evaluation_day, awaited
    )
    if unconfirmed or any(check.verdict is Verdict.STOP for check in checks.values()):
        path = config.paths.reports / f'run-{context.now().strftime(_STAMP)}.md'
        report = run_report(evaluation_day, checks)
        if unconfirmed:
            report += '\nThe two sources still do not confirm the pending dividend.\n'
        missing = frozenset[int]()
        if context.unattended and not context.ledger.batches_on(
            context.account, evaluation_day
        ):
            missing = _missing_dividends(with_dividends, evaluation_day)
        try:
            write_report(path, report)
        except OSError as error:
            if not missing:
                raise
            return Ending(
                1,
                'stopped: a data check failed; the report could not be written '
                f'({type(error).__name__})',
                missing,
            )
        return Ending(
            1,
            f'stopped: a data check failed; the findings are in {path}',
            missing,
            path,
        )
    confirmed = _confirm(context, downloads)
    used = [
        SnapshotUse(
            item.contract_id,
            series,
            write_snapshot(
                config.paths.snapshots,
                contract_id=item.contract_id,
                series=series,
                bars=bars,
                downloaded_at=item.at,
            ).name,
        )
        for item in downloads
        for series, bars in item.bars.items()
    ]
    return downloads, used, confirmed


def _last_close(item: _Downloaded) -> Decimal:
    """Return the latest `TRADES` close."""
    return closes(item.download.trades)[-1][1]


@dataclass(frozen=True, slots=True)
class _Prices:
    """The two prices of each instrument; without a reserve they are the same."""

    now: dict[int, Decimal]
    """The latest `TRADES` close: what is held is worth, and is sold by, this."""
    to_buy: dict[int, Decimal]
    """What shares to buy are counted at: the same, or the highest while in doubt."""

    def of(self, contract_id: int, *, buys: bool) -> Decimal:
        """Return the price for one instrument, by what is done with it."""
        return (self.to_buy if buys else self.now)[contract_id]


def _price_to_buy(config: Config, item: _Downloaded) -> Decimal:
    """Return the price that shares to buy are counted at (section 4.6)."""
    if config.strategy.reserve is None:
        return _last_close(item)
    return price_to_buy_at(
        item.download,
        item.outcome,
        config.check_limits.price_tolerance,
        dividends_used=_dividends_used(config, item.contract_id),
    )


def _working(orders: list[BrokerOrder]) -> tuple[dict[int, int], dict[int, int]]:
    """Return the shares still working at IB, buys and sells, per contract id.

    An order whose filled quantity IB does not give, or gives above the
    order's quantity, stops the run: counting it as unfilled could buy or
    sell the filled part a second time.
    """
    buys: Counter[int] = Counter()
    sells: Counter[int] = Counter()
    for order in orders:
        filled = order.filled_quantity
        if filled is None or filled > order.quantity:
            message = (
                f'IB lists an open order in instrument {order.contract_id} '
                'without a usable filled quantity, so what is still working '
                'is not known'
            )
            raise RunStopError(message)
        remaining = order.quantity - filled
        if remaining > 0:
            (buys if order.side is Side.BUY else sells)[order.contract_id] += remaining
    return dict(buys), dict(sells)


@dataclass(frozen=True, slots=True)
class _AccountRead:
    """One reading of the account: step c's, or step f's second one."""

    account: Account
    working_buys: dict[int, int]
    working_sells: dict[int, int]
    listed_orders: frozenset[int]
    """The instruments in which IB lists an open order, whatever is left of it."""


_LIVE_TYPE_WORD = 'LIVE'
_CURRENCY = 'USD'
"""The currency of every price and limit: the instruments are US ETFs (section 1)."""


def _require_paper_type(context: Context, summary: AccountSummary) -> None:
    """Stop when the configuration says paper and IB's account type reads as live."""
    kind = summary.account_type
    if (
        context.config.mode is Mode.PAPER
        and kind is not None
        and _LIVE_TYPE_WORD in kind.upper()
    ):
        message = (
            'the configuration says paper and IB reports an account type that '
            'reads as live'
        )
        raise RunStopError(message)


def connect(context: Context) -> None:
    """Connect to IB and make the paper check before anything is read or written.

    Every command that settles calls this, so a paper configuration whose
    Gateway is logged in to a live account changes nothing in the ledger:
    not a recovered order, not a closed batch. A live configuration is not
    asked for its type.
    """
    broker = context.ports.broker
    broker.connect()
    context.observed.connected = True
    if context.config.mode is Mode.PAPER:
        try:
            _require_paper_type(context, broker.account_summary())
        except BaseException:
            broker.disconnect()
            raise


def _read_account(context: Context) -> _AccountRead:
    """Read positions, open orders, cash and net value.

    In paper mode an account type that reads as live stops the run, the
    last of the paper checks of design section 9.1. IB reports a type such
    as INDIVIDUAL for a paper account too, or none, so only a type that
    says live is refused.

    Cash and net value are compared with prices in US dollars and nothing
    converts, so figures in another currency stop the run as well.
    """
    broker = context.ports.broker
    positions = broker.positions()
    orders = broker.open_orders()
    buys, sells = _working(orders)
    summary = broker.account_summary()
    _require_paper_type(context, summary)
    if summary.currency != _CURRENCY:
        message = (
            f"IB reports the account's figures in {summary.currency}; the prices "
            f'and limits are in {_CURRENCY}, and the program does not convert'
        )
        raise RunStopError(message)
    account = Account(positions, summary.cash, summary.net_value, summary.currency)
    listed = frozenset(order.contract_id for order in orders)
    return _AccountRead(account, buys, sells, listed)


def _require_no_other_order(listed: frozenset[int]) -> None:
    """Stop the rule while IB lists an order; every order of the program is final.

    The other order may fill or not, and either guess can sell or buy too much.
    """
    if listed:
        message = (
            'an order the program did not send is open at IB in instrument '
            f'{", ".join(map(str, sorted(listed)))}; look at it at IB, end it or let '
            'it end, and then run settle'
        )
        raise OutsideActivityError(message)


def _require_undisturbed(context: Context, read: _AccountRead) -> None:
    """Stop the rule unless the account is as the program left it.

    The run has settled, so the ledger agreed with IB a moment ago. A trade
    of somebody else since then shows as an open order or, once complete,
    only as a position the ledger does not know. The rule without a reserve
    and the owner's own batches go by what is read, as they always did
    (section 4.2).
    """
    _require_no_other_order(read.listed_orders)
    held = {key: shares for key, shares in read.account.positions.items() if shares}
    differences = position_differences(_held_by_ledger(context), held)
    if differences:
        told = '; '.join(
            f'instrument {one.contract_id}: the ledger holds {one.ledger} and IB '
            f'holds {one.ib}'
            for one in differences
        )
        message = f'the positions changed during the run: {told}'
        raise OutsideActivityError(message)


def _plan(
    context: Context,
    read: _AccountRead,
    targets: list[Target],
    capital: Decimal,
    *,
    manual: bool,
) -> OrderPlan:
    """Apply the order formula and the pre-trade checks to one reading.

    A position or a working buy in an instrument the configuration does not
    list stops the run here: no target can be given for it, by the rule or
    by hand, so the order formula's advice to give one would lead nowhere.
    """
    listed = {instrument.contract_id for instrument in context.config.instruments}
    positions = read.account.positions
    held = {contract for contract, shares in positions.items() if shares}
    for contract_id in sorted((held | read.working_buys.keys()) - listed):
        message = (
            f'instrument {contract_id} is held or on order and is not one of the '
            "configuration's instruments; the program does not trade it, so sell "
            'it at IB and record that with adjust, or add it to the configuration'
        )
        raise RunStopError(message)
    prices = {target.contract_id: target.price for target in targets}
    plan = plan_orders(
        targets=net_targets(targets),
        positions=positions,
        working_buys=read.working_buys,
        working_sells=read.working_sells,
        prices=prices,
        cash=read.account.cash,
        limits=context.config.limits,
        manual=manual,
        # A batch of the rule never sells and buys (section 4.2).
        sells_first=not manual,
    )
    if not manual and context.config.strategy.reserve is not None:
        _require_within_capital(plan, positions, prices, capital)
    return plan


def _require_within_capital(
    plan: OrderPlan,
    positions: dict[int, int],
    prices: dict[int, Decimal],
    capital: Decimal,
) -> None:
    """Refuse buys that with all that is held would be worth more than the capital.

    The targets are made to fit. This asks the orders themselves, when they
    are planned and again before they are sent.
    """
    buys = [item.value for item in plan.orders if item.order.side is Side.BUY]
    held = sum((shares * prices[key] for key, shares in positions.items()), Decimal(0))
    if buys and held + sum(buys) > capital:
        message = (
            f'the holdings and the buys would be worth {held + sum(buys):f}, more '
            f'than the capital of {capital:f}'
        )
        raise RunStopError(message)


def _weights(strategy: Strategy, *, above: bool) -> list[Weight]:
    """Return the share of the capital each instrument should hold."""
    name, reserve = strategy.strategy_id, strategy.reserve
    if reserve is None:
        return [Weight(name, strategy.contract_id, Decimal(1 if above else 0))]
    own = reserve.hold_weight if above else Decimal(0)
    rest = reserve.hold_reserve_weight if above else reserve.out_reserve_weight
    return [
        Weight(name, strategy.contract_id, own),
        Weight(name, reserve.contract_id, rest),
    ]


def _rule_instruments(strategy: Strategy) -> tuple[int, ...]:
    """Return the instruments the rule trades."""
    if strategy.reserve is None:
        return (strategy.contract_id,)
    return strategy.contract_id, strategy.reserve.contract_id


def _held(strategy: Strategy, read: _AccountRead) -> dict[int, int]:
    """Return the shares the rule's instruments will have once open orders fill."""
    return {
        contract_id: read.account.positions.get(contract_id, 0)
        + read.working_buys.get(contract_id, 0)
        - read.working_sells.get(contract_id, 0)
        for contract_id in _rule_instruments(strategy)
    }


def _capital(config: Config, read: _AccountRead, prices: dict[int, Decimal]) -> Decimal:
    """Return the capital that weights apply to.

    With a reserve the weights can add up to the whole capital, so it is
    also held to cash plus holdings at the prices used for share counts.
    IB's net value counts dividends and interest not paid yet, and buys
    sized from those would fail the cash check.
    """
    net_value = read.account.net_value
    if config.strategy.reserve:
        holdings = sum(
            (
                shares * prices[contract_id]
                for contract_id, shares in read.account.positions.items()
                if contract_id in prices
            ),
            read.account.cash,
        )
        net_value = min(net_value, holdings)
    return sizing_capital(configured_cap=config.capital_cap, net_value=net_value)


def _targets(
    context: Context,
    read: _AccountRead,
    prices: _Prices,
    capital: Decimal,
    signal: MovingAverageSignal,
    due: _Due,
) -> tuple[list[Target], str]:
    """Return the rule's targets, and what they follow besides the signal."""
    config = context.config
    strategy, reserve = config.strategy, config.strategy.reserve
    weights = _weights(strategy, above=signal.above)

    def sized(at: dict[int, Decimal]) -> list[Target]:
        rate = config.limits.cash_buffer_rate
        return target_shares(weights, at, capital=capital, cash_buffer_rate=rate)

    now = sized(prices.now)
    if reserve is None:
        return now, ''
    to_buy = sized(prices.to_buy)
    held = {
        contract_id: read.account.positions.get(contract_id, 0)
        for contract_id in _rule_instruments(strategy)
    }
    rotation = due.rotation
    if rotation is not None:
        goal = follow_up_goal(
            now, to_buy, held, rotation.targets, partly_bought=rotation.partly_bought
        )
        basis = follow_up_text(rotation.last, rotation.check)
    elif needs_rebalance(weights, held, prices.now, capital=capital, band=reserve.band):
        goal, basis = weekly_goal(now, to_buy, held), ''
    else:
        kept = [replace(target, quantity=held[target.contract_id]) for target in now]
        band = f'{reserve.band:f}'
        return kept, f'Weights are within the band of {band}: nothing to trade'
    room = Room(
        capital * sum(weight.weight for weight in weights),
        prices.to_buy,
        config.limits.cash_buffer_rate,
        config.limits.minimum_trade_value,
    )
    return within_room(goal, held, room), basis


def _terms(config: Config) -> OrderTerms:
    """Return the order terms the strategy's configuration names."""
    return OrderTerms(
        OrderType(config.strategy.order_type),
        TimeInForce(config.strategy.time_in_force),
    )


def _note(config: Config, basis: str, *, manual: bool) -> str:
    """Return what a batch's first event says: who set it, or what it was decided with."""
    if manual:
        return 'manual target'
    if config.strategy.reserve is None:
        return basis
    return rule_note(config.decision_hash, basis)


def _recorded_signal(
    context: Context, rotation: _Rotation, day: date
) -> MovingAverageSignal:
    """Return the signal of a weekly check from the snapshot its batch recorded.

    IB can correct a close afterwards, and a rotation that sold on one signal
    must not buy on another. A snapshot that cannot be read, or a signal that
    does not fit the batch's own targets, stops the run.
    """
    ledger, config, name = context.ledger, context.config, rotation.check
    own = config.strategy.contract_id
    try:
        (used,) = [
            use.name
            for use in ledger.snapshots(name)
            if (use.contract_id, use.series) == (own, Series.ADJUSTED_LAST)
        ]
        recorded = closes(read_snapshot(config.paths.snapshots / used))
    except ValueError as error:
        message = f'the prices batch {name} was decided on cannot be read'
        raise RunStopError(message) from error
    signal = moving_average_signal(
        recorded, evaluation_day=day, window=config.strategy.window
    )
    aimed = {target.contract_id: target.quantity for target in ledger.targets(name)}
    if bool(aimed.get(own)) != signal.above:
        message = (
            f'the recorded prices of batch {name} and its targets give different '
            'signals; the rule may have been changed since'
        )
        raise RunStopError(message)
    return signal


def _prepare(
    context: Context, due: _Due, manual: dict[int, int] | None
) -> _Prepared | Ending:
    """Run steps b to d: store the batch as prepared and write its report."""
    config, ledger, window = context.config, context.ledger, due.window
    day = window.evaluation.day
    checked = _check_and_store(context, day)
    if isinstance(checked, Ending):
        return checked
    downloads, used, confirmed = checked
    by_contract = {item.contract_id: item for item in downloads}
    prices = _Prices(
        {key: _last_close(item) for key, item in by_contract.items()},
        {key: _price_to_buy(config, item) for key, item in by_contract.items()},
    )
    signal = (
        _recorded_signal(context, due.rotation, due.signal_day)
        if due.rotation is not None
        else moving_average_signal(
            closes(by_contract[config.strategy.contract_id].download.adjusted),
            evaluation_day=day,
            window=config.strategy.window,
        )
    )
    read = _read_account(context)
    if manual is None and config.strategy.reserve is not None:
        _require_undisturbed(context, read)
    account = read.account
    capital = _capital(config, read, prices.now)
    if manual is None:
        targets, basis = _targets(context, read, prices, capital, signal, due)
    else:
        # The owner's targets replace the rule's (O7). They may name one
        # instrument, so with a reserve the other one stays as it is held.
        basis, positions = '', account.positions
        if config.strategy.reserve is not None:
            manual = _held(config.strategy, read) | manual
        targets = [
            Target(
                MANUAL_STRATEGY,
                contract_id,
                shares,
                prices.of(contract_id, buys=shares > positions.get(contract_id, 0)),
            )
            for contract_id, shares in sorted(manual.items())
        ]
    plan = _plan(context, read, targets, capital, manual=manual is not None)
    new_id = batch_id(config.label, day, ledger.next_batch_number(context.account, day))
    terms = _terms(config)
    orders = tuple(
        NewOrder(f'{new_id}-{number}', planned.order, terms)
        for number, planned in enumerate(plan.orders, start=1)
    )
    ledger.create_batch(
        NewBatch(
            batch_id=new_id,
            account=context.account,
            manual=manual is not None,
            evaluation_day=day,
            fill_session=window.fill.day,
            cutoff=window.cutoff,
            capital=capital,
            config_version=config.version,
            config_hash=config.file_hash,
            snapshots=tuple(used),
            targets=tuple(targets),
            orders=orders,
            note=_note(config, basis, manual=manual is not None),
        ),
        at=context.now(),
    )
    path = config.paths.reports / f'{new_id}.md'
    write_report(
        path,
        batch_report(
            BatchReport(
                batch_id=new_id,
                mode=config.mode,
                manual=manual is not None,
                window=window,
                account=account,
                signal=signal,
                basis=basis,
                capital=capital,
                targets=targets,
                plan=plan,
                terms=_terms(config),
                client_order_ids=[order.client_order_id for order in orders],
                checks={item.contract_id: item.outcome for item in downloads},
                confirmed=confirmed,
                config_version=config.version,
                config_hash=config.file_hash,
            )
        ),
    )
    return _Prepared(new_id, window, plan, path, manual is not None)


def _approve(context: Context, prepared: _Prepared) -> bool:
    """Step e: ask the owner and record the decision with its time."""
    console, name = context.console, prepared.batch_id
    console.say(f'the report of batch {name} is at {prepared.report}')
    note = ''
    if context.unattended:
        if context.config.mode is not Mode.PAPER or prepared.manual:
            message = 'only a scheduled paper batch of the rule approves itself'
            raise RunStopError(message)
        approved, note = True, BY_SCHEDULE
        console.say(f'approved {name} {note}')
    else:
        answer = console.ask(f'Type {name} to approve it; anything else rejects it: ')
        approved = answer.strip() == name
    now = context.now()
    state = BatchState.APPROVED if approved else BatchState.REJECTED
    context.ledger.set_batch_state(name, state, at=now, note=note)
    decision = f'{state} at {eastern(now)}' + (f' {note}' if note else '')
    append_section(prepared.report, 'Decision', [decision])
    return approved


def _key(planned: PlannedOrder) -> tuple[int, Side, int]:
    """Return what the recompute compares of an order."""
    return planned.order.contract_id, planned.order.side, planned.order.quantity


def _recompute(context: Context, prepared: _Prepared) -> OrderPlan:
    """Step f: plan again from the stored targets and refuse any difference."""
    ledger, name = context.ledger, prepared.batch_id
    read = _read_account(context)
    if not prepared.manual and context.config.strategy.reserve is not None:
        _require_undisturbed(context, read)
    capital = ledger.batch(name).capital
    plan = _plan(context, read, ledger.targets(name), capital, manual=prepared.manual)
    terms = _terms(context.config)
    stored = [
        (record.order.contract_id, record.order.side, record.order.quantity)
        for record in ledger.orders(name)
    ]
    if stored != [_key(planned) for planned in plan.orders] or any(
        record.terms != terms for record in ledger.orders(name)
    ):
        message = 'the orders recomputed before sending differ from the approved ones'
        raise RunStopError(message)
    if sorted(map(_key, plan.blocked)) != sorted(map(_key, prepared.plan.blocked)):
        message = 'the blocked orders recomputed before sending differ from the report'
        raise RunStopError(message)
    fill = prepared.window.fill
    for contract_id in sorted({planned.order.contract_id for planned in plan.orders}):
        hours = context.ports.broker.trading_hours(contract_id)
        mismatch = hours.session_mismatch(fill.day, fill.opens, fill.closes)
        if mismatch is not None:
            message = (
                f'the fill session disagrees with IB for {contract_id}: {mismatch}'
            )
            raise RunStopError(message)
    context.lock.confirm()
    return plan


def _node_start(context: Context, prepared: _Prepared, plan: OrderPlan) -> NodeStart:
    """Return what the submitter is started with for this batch."""
    config, ledger = context.config, context.ledger
    account = context.account
    exits = [planned.value for planned in plan.orders if planned.full_exit]
    return NodeStart(
        batch_id=prepared.batch_id,
        cutoff=prepared.window.cutoff,
        prices={planned.order.contract_id: planned.price for planned in plan.orders},
        max_notional_per_order=max([config.limits.per_order_cap, *exits]),
        kill_switch_is_set=lambda: ledger.kill_switch_is_set(account),
        acknowledgment_timeout=config.timing.acknowledgment_timeout,
    )


_RECORDED_AS = {
    Outcome.ACKNOWLEDGED: OrderState.SUBMITTED,
    Outcome.DENIED: OrderState.DENIED,
    Outcome.UNKNOWN: OrderState.SUBMIT_UNKNOWN,
}


def _record(context: Context, client_order_id: str, result: SubmitResult) -> None:
    """Write one submit's outcome to the ledger as it arrives.

    An order that was not sent stays planned (section 4.3). An outcome this
    code does not know is recorded as `submit_unknown`, like the port's own
    unknown: the order may be at IB.
    """
    if result.outcome is Outcome.NOT_SENT:
        return
    state = _RECORDED_AS.get(result.outcome, OrderState.SUBMIT_UNKNOWN)
    update = OrderUpdate(
        state, 0, Source.SUBMITTING_RUN, note=result.note, ids=result.ids
    )
    context.ledger.set_order_state(client_order_id, update, at=context.now())


def _submit_one(context: Context, record: OrderRecord) -> Outcome:
    """Send one order and write its outcome to the ledger.

    Whatever goes wrong between handing the order over and recording the
    answer, the order may be at IB, so it is recorded as `submit_unknown`
    and recovery settles it. That holds for every error a submitter raises,
    its `SubmitterError` and the port's `ValueError` for an order it will
    not take included: the run cannot tell from the error whether the order
    left.
    """
    try:
        result = context.ports.submitter.submit(record)
        _record(context, record.client_order_id, result)
    except Exception as error:  # noqa: BLE001 - any failure here leaves the order's fate unknown
        note = f'the submit failed: {type(error).__name__}'
        unknown = SubmitResult(Outcome.UNKNOWN, None, note)
        _record(context, record.client_order_id, unknown)
        return Outcome.UNKNOWN
    return result.outcome


def _send(context: Context, prepared: _Prepared) -> Ending:
    """Send the planned orders, sells first, until one is not acknowledged.

    The run asks the cutoff and the kill switch before each order and ends
    with what it found. The submitter asks both again, with the same clock,
    right before the order leaves, and answers `not_sent`.
    """
    ledger = context.ledger
    name = prepared.batch_id
    cutoff = ledger.batch(name).cutoff
    records = ledger.orders(name)
    sent = 0
    for record in records:
        if context.now() >= cutoff:
            return Ending(
                1, f'stopped: the cutoff passed after {sent} orders of {name}'
            )
        if ledger.kill_switch_is_set(context.account):
            return Ending(1, f'stopped: the kill switch was set after {sent} orders')
        outcome = _submit_one(context, record)
        if outcome is not Outcome.ACKNOWLEDGED:
            return Ending(
                1,
                f'stopped: order {record.client_order_id} was {outcome}; '
                f'{sent} of {len(records)} orders were acknowledged',
            )
        sent += 1
    return Ending(0, f'sent: batch {name}, {sent} orders acknowledged', evaluated=True)


def _submit(context: Context, prepared: _Prepared, plan: OrderPlan) -> Ending:
    """Step g: start the submitter, mark the orders planned, send, stop."""
    ledger, submitter = context.ledger, context.ports.submitter
    name, timing = prepared.batch_id, context.config.timing
    # Every step uses one client id, one connection at a time (section 4.5).
    context.ports.broker.disconnect()
    try:
        _start(submitter, _node_start(context, prepared, plan))
        now = context.now()
        if now >= prepared.window.cutoff - timing.send_margin:
            ledger.set_batch_state(
                name, BatchState.SKIPPED, at=now, note='the cutoff was too near'
            )
            ending = Ending(
                1, f'skipped: batch {name} was not sent before its cutoff (O6)'
            )
        else:
            ledger.plan_orders(name, at=now)
            ending = _send(context, prepared)
    except BaseException:
        _stop_quietly(submitter)
        raise
    # What was sent stays sent: a submitter that fails to stop changes no status.
    # It is stopped before the report is written, which may fail as well.
    failures = [_stop_quietly(submitter)]
    if ending.status and context.config.strategy.reserve is not None:
        try:
            _report_sending(context, prepared, ending)
        except OSError as error:
            failures.append(
                'how it ended could not be written to its report '
                f'({type(error).__name__}); see `status`'
            )
    return replace(ending, line='; '.join(filter(None, (ending.line, *failures))))


_SENDING = {
    OrderState.SUBMITTED: 'acknowledged by IB',
    OrderState.DENIED: 'denied, and final; it never left the program',
    OrderState.SUBMIT_UNKNOWN: 'without an answer; it may be at IB',
    OrderState.PLANNED: 'not sent',
}


def _report_sending(context: Context, prepared: _Prepared, ending: Ending) -> None:
    """Add to a batch's report how its sending ended, and what the operator does.

    An order that was not sent stays `planned`. The next settling cannot tell
    it from one whose run died while sending, so it blocks the account until
    IB's records or the owner settle it (section 4.1).
    """
    records = context.ledger.orders(prepared.batch_id)
    lines = [f'- {ending.line}']
    lines += [
        f'- {record.client_order_id}: {_SENDING.get(record.state, record.state)}'
        for record in records
        if record.state is not None
    ]
    open_ones = [
        record.client_order_id
        for record in records
        if record.state in {OrderState.PLANNED, OrderState.SUBMIT_UNKNOWN}
    ]
    if open_ones:
        lines += [
            '',
            (
                'An order that was not sent, or has no answer, blocks new batches as '
                '`submit_unknown`. `status` lists it with its shares and its fill '
                'session. Look for it at IB, among the open orders and the trades. Only '
                'once it can no longer fill, after its fill session, record how it ended:'
            ),
            '',
            *(
                f'- `resolve --order {name} --state expired --filled 0 --evidence '
                '"<where you saw it>"`, if IB shows no such order and no fill'
                for name in open_ones
            ),
        ]
    append_section(prepared.report, 'Sending', lines)


def _start(submitter: Submitter, start: NodeStart) -> None:
    """Start the submitter; a start it refuses stops the batch like one that fails."""
    try:
        submitter.start(start)
    except ValueError as error:
        message = f'the submitter refused the batch: {error}'
        raise RunStopError(message) from error


def _stop_quietly(submitter: Submitter) -> str:
    """Stop the submitter and return what went wrong, if anything did."""
    try:
        submitter.stop()
    except Exception as error:  # noqa: BLE001 - a failed stop must not hide how the sending ended
        return f'the submitter did not stop cleanly ({type(error).__name__})'
    return ''


def _stop_batch(context: Context, prepared: _Prepared, reason: str) -> Ending:
    """Stop a batch whose orders were not planned, and say why."""
    ledger, name = context.ledger, prepared.batch_id
    if ledger.batch(name).state in {BatchState.PREPARED, BatchState.APPROVED}:
        ledger.set_batch_state(name, BatchState.STOPPED, at=context.now(), note=reason)
        append_section(prepared.report, 'Stopped', [reason])
        return Ending(1, f'stopped: batch {name}: {reason}')
    return Ending(1, f'stopped: batch {name} is {ledger.batch(name).state}: {reason}')


_STOPS = (
    RunStopError,
    BrokerError,
    HoursError,
    LedgerError,
    PlanningStopError,
    RunLockLostError,
    SubmitterError,
    subprocess.TimeoutExpired,
)


def _decide_and_send(context: Context, prepared: _Prepared) -> Ending:
    """Run steps e to g for a batch that has orders."""
    name = prepared.batch_id
    try:
        if not _approve(context, prepared):
            return Ending(1, f'rejected: batch {name}')
        plan = _recompute(context, prepared)
        return _submit(context, prepared, plan)
    except subprocess.TimeoutExpired:
        return _stop_batch(context, prepared, 'a check did not answer in time')
    except _STOPS as error:
        return _stop_batch(context, prepared, str(error))
    except KeyboardInterrupt:
        return _stop_batch(context, prepared, 'the run was interrupted')


def _stop_outside(context: Context, line: str, reasons: Sequence[str]) -> Ending:
    """End a run of the rule beside activity that is not its own, with a report."""
    now = context.now()
    path = context.config.paths.reports / f'run-{now.strftime(_STAMP)}.md'
    write_report(path, stop_report(now, reasons))
    return Ending(1, f'{line}; the reasons are in {path}')


def _prepare_alone(
    context: Context, due: _Due, manual: dict[int, int] | None
) -> _Prepared | Ending:
    """Prepare the batch; the rule with a reserve stops beside others' activity."""
    try:
        if manual is None and context.config.strategy.reserve is not None:
            # Asked before anything is downloaded, and again with the positions.
            orders = context.ports.broker.open_orders()
            _require_no_other_order(frozenset(order.contract_id for order in orders))
        return _prepare(context, due, manual)
    except OutsideActivityError as error:
        return _stop_outside(context, f'stopped: {error}', [str(error)])


def _rebalance(context: Context, manual: dict[int, int] | None) -> Ending:
    """Run steps a to g over an open connection."""
    ledger = context.ledger
    settled = context.settle()
    say_settled(context.console, settled)
    ending = settled_ending(settled)
    rule = manual is None and context.config.strategy.reserve is not None
    if ending is not None:
        if rule and settled.differences:
            return _stop_outside(context, ending.line, settled.differences)
        return ending
    blocks = ledger.blocks(context.account)
    if blocks.kill_switch:
        return Ending(1, 'stopped: the kill switch is set')
    if blocks:
        # Step a found the account clean; the ledger is asked all the same.
        return Ending(
            1, 'stopped: the ledger holds an unfinished order or an open difference'
        )
    strategy = context.config.strategy
    if (strategy.order_type, strategy.time_in_force) == NOT_SENT_YET:
        # Step a has run: what was sent earlier is settled all the same.
        return Ending(
            2,
            'usage: a market order for the day is not sent yet, because the run '
            'cannot stay until it is final; set strategy.time_in_force to '
            'opening_auction',
        )
    due = _find_rebalance(context, manual=manual is not None)
    if isinstance(due, Ending):
        return due
    prepared = _prepare_alone(context, due, manual)
    if isinstance(prepared, Ending):
        return prepared
    if ledger.batch(prepared.batch_id).state is BatchState.NO_ORDERS:
        return Ending(
            0,
            f'nothing to do: batch {prepared.batch_id} has no order to send; '
            f'its report is at {prepared.report}',
            evaluated=True,
        )
    return _decide_and_send(context, prepared)


def rebalance(context: Context, manual: dict[int, int] | None = None) -> Ending:
    """Run one rebalance: the `run` command.

    `manual` replaces the rule's target with the owner's, per contract id
    (O7). The caller holds the account's run lock and has opened the ledger.
    """
    for contract_id in manual or {}:
        context.config.instrument(contract_id)
    connect(context)
    try:
        return _rebalance(context, manual)
    finally:
        context.ports.broker.disconnect()
