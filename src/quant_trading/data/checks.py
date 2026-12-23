"""The checks on a price download before it is used (design section 4.6, rules 1 to 6).

Everything here is a pure decision over data frames: the new download, the
previous snapshot if there is one, yfinance's answer if there is one, the
exchange's sessions and the configured limits. Ratios and their tolerances
are computed as floats with polars; the tolerances are many orders wider than
float error. The stored prices stay exact decimals.
"""

import decimal
import itertools
import math
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
lazy from collections.abc import Mapping, Sequence
lazy from datetime import date

lazy import polars as pl

from quant_trading.common.checks import (
    EXACT,
    MAX_DECIMAL_PLACES,
    require_amount,
    require_shares,
)
from quant_trading.data.snapshots import Series

_SHOWN = 5
_ONE = Decimal(1)
_UP = decimal.Context(prec=EXACT.prec)
"""Precise enough for any price, and rounding is allowed in it."""


class Rule(StrEnum):
    """Which rule of design section 4.6 a finding belongs to."""

    BASIC = 'basic'
    JUMP = 'jump'
    LAST_SNAPSHOT = 'last_snapshot'
    DIVIDEND_STEP = 'dividend_step'
    YFINANCE = 'yfinance'


class Verdict(StrEnum):
    """What the run does with a checked download."""

    STOP = 'stop'
    """There is a failure."""
    ASK_OWNER = 'ask_owner'
    """No failure, but the owner must confirm something in the report before approving."""
    PROCEED = 'proceed'


@dataclass(frozen=True, slots=True)
class CheckLimits:
    """The limits of the checks, from versioned configuration. None has a default."""

    largest_daily_move: Decimal
    """A close may differ from the one before it by this share of it at most."""
    rescale_tolerance: Decimal
    """Ratios that differ by this share or less count as the same."""
    smallest_overlap: int
    """A comparison with the last snapshot needs this many common days."""
    largest_dividend_yield: Decimal
    """A dividend step may imply this yield at most."""
    price_tolerance: Decimal
    """A yfinance close may differ from the TRADES close by this share at most."""


@dataclass(frozen=True, slots=True)
class Download:
    """Both series of one instrument, as the snapshot store holds them."""

    trades: pl.DataFrame
    adjusted: pl.DataFrame


@dataclass(frozen=True, slots=True)
class Yahoo:
    """What yfinance answered for the instrument."""

    closes: Mapping[date, Decimal]
    """Closes adjusted for splits and not for dividends."""
    dividend_days: frozenset[date]
    split_factors: Mapping[date, Decimal]
    """For each split date, the new price over the old: 0.5 for a 2-for-1 split."""


@dataclass(frozen=True, slots=True)
class Evidence:
    """Everything the checks look at."""

    new: Download
    previous: Download | None
    """The last stored snapshot of both series, if there is one."""
    yahoo: Yahoo | None
    """None when yfinance could not be reached."""
    sessions: Sequence[date]
    """The exchange's sessions from the download's first bar to the evaluation day."""
    evaluation_day: date


@dataclass(frozen=True, slots=True)
class Finding:
    """One failure or warning, for the report."""

    rule: Rule
    series: Series | None
    day: date | None
    message: str


@dataclass(frozen=True, slots=True)
class DividendStep:
    """A rise in the ratio of ADJUSTED_LAST to TRADES: an ex-dividend date."""

    day: date
    implied_yield: float


@dataclass(frozen=True, slots=True)
class Rescale:
    """A uniform change of the TRADES history since the last snapshot: a split."""

    factor: float
    """The new price over the old."""
    confirmed_by_yfinance: bool


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """Everything the checks found. `verdict` says what the run does with it."""

    failures: tuple[Finding, ...]
    warnings: tuple[Finding, ...]
    dividend_steps: tuple[DividendStep, ...]
    rescale: Rescale | None
    needs_owner: tuple[Finding, ...]
    """What the owner must confirm in the report before approving."""
    compared_days: int
    """Common days compared with the last snapshot; zero without one."""
    adjusted_factor: float | None = None
    """What ADJUSTED_LAST's history was multiplied by since the last snapshot, if compared."""

    yahoo_dividend: bool | None = None
    """Whether Yahoo reports a dividend on the evaluation day, or None for an unusable answer."""

    yahoo_close: Decimal | None = None
    """Yahoo's close for the evaluation day, also from an answer that is not usable."""

    @property
    def verdict(self) -> Verdict:
        """Return the one thing the run does next."""
        if self.failures:
            return Verdict.STOP
        return Verdict.ASK_OWNER if self.needs_owner else Verdict.PROCEED


def _same(one: float, other: float, tolerance: float) -> bool:
    """Tell whether two positive ratios differ by the tolerance's share or less."""
    usable = math.isfinite(one) and math.isfinite(other) and one > 0 and other > 0
    return usable and abs(one / other - 1) <= tolerance


def _days(frame: pl.DataFrame) -> list[date]:
    """Return a frame's days."""
    return frame.get_column('day').to_list()


def _closes(frame: pl.DataFrame) -> pl.DataFrame:
    """Return a frame's days and closes, the closes as floats."""
    return frame.select('day', pl.col('close').cast(pl.Float64))


class _Findings:
    """Collects failures, warnings and what needs the owner."""

    def __init__(self) -> None:
        self.failures: list[Finding] = []
        self.warnings: list[Finding] = []
        self.needs_owner: list[Finding] = []

    def fail(
        self, rule: Rule, series: Series | None, day: date | None, message: str
    ) -> None:
        self.failures.append(Finding(rule, series, day, message))

    def warn(
        self, rule: Rule, series: Series | None, day: date | None, message: str
    ) -> None:
        self.warnings.append(Finding(rule, series, day, message))

    def ask(
        self, rule: Rule, series: Series | None, day: date | None, message: str
    ) -> None:
        self.needs_owner.append(Finding(rule, series, day, message))


def _basic(
    found: _Findings, new: Download, sessions: Sequence[date], evaluation_day: date
) -> None:
    """Rule 1: the days of each series are the sessions up to the evaluation day."""
    expected = set(sessions)
    for series, frame in (
        (Series.TRADES, new.trades),
        (Series.ADJUSTED_LAST, new.adjusted),
    ):
        days = _days(frame)
        if any(not earlier < later for earlier, later in itertools.pairwise(days)):
            found.fail(Rule.BASIC, series, None, 'the days are not in increasing order')
        if frame.filter(pl.col('close').is_null() | (pl.col('close') <= 0)).height:
            found.fail(Rule.BASIC, series, None, 'a close is missing or not above zero')
        if not days or days[-1] != evaluation_day:
            last = days[-1] if days else None
            found.fail(
                Rule.BASIC,
                series,
                last,
                f'the last bar is {last}, not {evaluation_day}',
            )
        missing = sorted(expected - set(days))
        extra = sorted(set(days) - expected)
        for label, odd in (
            ('no bar for the session', missing),
            ('a bar on a day that is no session', extra),
        ):
            for day in odd[:_SHOWN]:
                found.fail(Rule.BASIC, series, day, f'{label} {day}')
            if len(odd) > _SHOWN:
                found.fail(
                    Rule.BASIC, series, None, f'{label}: {len(odd) - _SHOWN} more days'
                )
    if _days(new.trades) != _days(new.adjusted):
        found.fail(Rule.BASIC, None, None, 'the two series do not have the same days')


def _jumps(found: _Findings, new: Download, limit: Decimal) -> None:
    """Rule 2: no close moves from the one before it by more than the limit.

    Judged in decimals: a move of exactly the limit is allowed, and as a
    binary fraction 110 / 100 - 1 comes out above 0.10.
    """
    for series, frame in (
        (Series.TRADES, new.trades),
        (Series.ADJUSTED_LAST, new.adjusted),
    ):
        rows = [
            (day, None if close is None else Decimal(str(close)))
            for day, close in frame.select('day', 'close').rows()
        ]
        for (_, before), (day, close) in itertools.pairwise(rows):
            # A missing or zero close is rule 1's to report, with its day.
            if not before or close is None:
                continue
            # Without a division, which would round the move onto the limit.
            with decimal.localcontext(EXACT):
                within = abs(close - before) <= abs(before) * limit
            if within:
                continue
            # The prices themselves: a rounded percentage can read as the
            # limit, and a division could fail under a caller's context.
            found.fail(
                Rule.JUMP,
                series,
                day,
                f'the close moved from {before} to {close}, by more than '
                f'{float(limit):.10%}',
            )


def _steps(found: _Findings, new: Download, limits: CheckLimits) -> list[DividendStep]:
    """Rule 4: list the rises of ADJUSTED_LAST over TRADES and refuse implausible ones."""
    tolerance = float(limits.rescale_tolerance)
    largest = float(limits.largest_dividend_yield)
    joined = _closes(new.adjusted).join(
        _closes(new.trades), on='day', how='inner', suffix='_trades'
    )
    ratios = joined.sort('day').with_columns(
        ratio=pl.col('close') / pl.col('close_trades')
    )
    changes = ratios.with_columns(change=pl.col('ratio') / pl.col('ratio').shift(1) - 1)
    steps: list[DividendStep] = []
    for day, change in (
        changes.filter(pl.col('change').abs() > tolerance)
        .select('day', 'change')
        .rows()
    ):
        if change < 0:
            found.fail(
                Rule.DIVIDEND_STEP,
                None,
                day,
                f'the ratio of ADJUSTED_LAST to TRADES fell by {-change:.6%}, beyond the '
                f'tolerance of {tolerance:.6%}',
            )
            continue
        implied = change / (1 + change)
        steps.append(DividendStep(day, implied))
        if implied > largest:
            found.fail(
                Rule.DIVIDEND_STEP,
                None,
                day,
                f'the step implies a yield of {implied:.4%}, above {largest:.4%}',
            )
    return steps


def dividend_days(download: Download, limits: CheckLimits) -> frozenset[date]:
    """Return the ex-dividend dates that a checked download shows (rule 4)."""
    return frozenset(step.day for step in _steps(_Findings(), download, limits))


@dataclass(frozen=True, slots=True)
class _Compared:
    """The ratio of new to old closes of one series over the common days."""

    factor: float | None
    days: int
    old_last: date


def _compare(
    found: _Findings,
    series: Series,
    new: pl.DataFrame,
    old: pl.DataFrame,
    limits: CheckLimits,
) -> _Compared:
    """Rule 3, one series: the new closes are the old ones times one factor."""
    tolerance = float(limits.rescale_tolerance)
    old_days = _days(old)
    old_last = old_days[-1]
    new_days = _days(new)
    present = set(new_days)
    gone = [day for day in old_days[:-1] if day >= new_days[0] and day not in present]
    if len(gone) > _SHOWN:
        found.fail(
            Rule.LAST_SNAPSHOT, series, None, f'{len(gone) - _SHOWN} more bars are gone'
        )
    for day in gone[:_SHOWN]:
        found.fail(
            Rule.LAST_SNAPSHOT,
            series,
            day,
            f'the bar of {day} is gone from the history',
        )
    joined = (
        _closes(new)
        .join(_closes(old), on='day', how='inner', suffix='_old')
        .sort('day')
    )
    last_pair = joined.filter(pl.col('day') == old_last).rows()
    rest = joined.filter(pl.col('day') < old_last).with_columns(
        ratio=pl.col('close') / pl.col('close_old')
    )
    if rest.height < limits.smallest_overlap:
        found.fail(
            Rule.LAST_SNAPSHOT,
            series,
            None,
            f'only {rest.height} common days with the last snapshot, below {limits.smallest_overlap}',
        )
        return _Compared(None, rest.height, old_last)
    factor = rest.get_column('ratio').median()
    if not isinstance(factor, float) or not math.isfinite(factor) or factor <= 0:
        found.fail(
            Rule.LAST_SNAPSHOT,
            series,
            None,
            'the ratio to the last snapshot is not a number',
        )
        return _Compared(None, rest.height, old_last)
    off = (
        rest.filter((pl.col('ratio') / factor - 1).abs() > tolerance)
        .select('day', 'ratio')
        .rows()
    )
    for day, ratio in off[:_SHOWN]:
        found.fail(
            Rule.LAST_SNAPSHOT,
            series,
            day,
            f"the close is {ratio:.8f} times the last snapshot's; the other days are "
            f'{factor:.8f} times, and the tolerance is {tolerance:.8f}',
        )
    if len(off) > _SHOWN:
        found.fail(
            Rule.LAST_SNAPSHOT, series, None, f'{len(off) - _SHOWN} more days differ'
        )
    if last_pair and not _same(last_pair[0][1] / last_pair[0][2], factor, tolerance):
        found.warn(
            Rule.LAST_SNAPSHOT,
            series,
            old_last,
            f'the last bar of the last snapshot changed by a factor of '
            f'{last_pair[0][1] / last_pair[0][2]:.8f} where the history changed by {factor:.8f}',
        )
    return _Compared(factor, rest.height, old_last)


def _yahoo_usable(
    found: _Findings, yahoo: Yahoo | None, required: Sequence[date]
) -> Yahoo | None:
    """Rule 5: yfinance counts only if it covers the days that matter."""
    if yahoo is None:
        found.warn(Rule.YFINANCE, None, None, 'yfinance gave no answer')
        return None
    lacking = [day for day in required if day not in yahoo.closes]
    if lacking:
        found.warn(
            Rule.YFINANCE,
            None,
            lacking[0],
            f'yfinance lacks {len(lacking)} of the days needed; its answer is not used',
        )
        return None
    return yahoo


def _closes_against_yahoo(
    found: _Findings, new: Download, yahoo: Yahoo, limit: float
) -> None:
    """Rule 5: yfinance's closes agree with the download on the days both have."""
    closes = dict(_closes(new.trades).rows())
    common = sorted(day for day in closes if day in yahoo.closes)
    shown = 0
    for day in common:
        theirs = float(yahoo.closes[day])
        if not (math.isfinite(theirs) and theirs > 0):
            shown += 1
            if shown <= _SHOWN:
                found.fail(
                    Rule.YFINANCE,
                    Series.TRADES,
                    day,
                    f'yfinance has {yahoo.closes[day]}, which is no usable price; that '
                    'is a fault of the answer and not a different price',
                )
        elif not _same(theirs, closes[day], limit):
            shown += 1
            if shown <= _SHOWN:
                found.fail(
                    Rule.YFINANCE,
                    Series.TRADES,
                    day,
                    f'yfinance has {theirs:.6f} where TRADES has {closes[day]:.6f}; the '
                    f'tolerance is {limit:.4%}',
                )
    if shown > _SHOWN:
        found.fail(
            Rule.YFINANCE, Series.TRADES, None, f'{shown - _SHOWN} more closes differ'
        )


def _dividends_against_yahoo(
    found: _Findings, new: Download, steps: Sequence[DividendStep], yahoo: Yahoo
) -> None:
    """Rule 5: yfinance's dividend dates agree with the download's steps."""
    closes = dict(_closes(new.trades).rows())
    common = sorted(day for day in closes if day in yahoo.closes)
    if not common:
        return
    # A step shows against the close before it. So the first common day
    # counts only when the download has a bar before it; without one, the
    # download could not show a dividend of that day.
    # Only days both have are compared: a day yfinance lacks says nothing
    # about a dividend on it.
    first = common[0]
    comparable = set(common)
    if not any(day < first for day in closes):
        comparable.discard(first)
    ours = {step.day for step in steps if step.day in comparable}
    theirs_days = {day for day in yahoo.dividend_days if day in comparable}
    for day in sorted(ours ^ theirs_days):
        where = (
            'the download but not yfinance'
            if day in ours
            else 'yfinance but not the download'
        )
        found.fail(Rule.YFINANCE, None, day, f'a dividend on {day} is in {where}')


def _check_limits(limits: CheckLimits) -> None:
    """Refuse limits that are not usable amounts."""
    for name in (
        'largest_daily_move',
        'rescale_tolerance',
        'largest_dividend_yield',
        'price_tolerance',
    ):
        require_amount(name, getattr(limits, name), above_zero=True, below=_ONE)
    require_shares('smallest_overlap', limits.smallest_overlap, minimum=1)


def _split(
    found: _Findings,
    trades: _Compared,
    usable: Yahoo | None,
    evidence: Evidence,
    tolerance: float,
) -> Rescale | None:
    """Rules 3 and 5: a change of the whole TRADES history is a split to be confirmed."""
    if trades.factor is None:
        return None
    changed = not _same(trades.factor, 1.0, tolerance)
    if usable is None:
        if changed:
            found.ask(
                Rule.LAST_SNAPSHOT,
                Series.TRADES,
                None,
                f'TRADES was rescaled by {trades.factor:.8f} and yfinance did not answer',
            )
        return Rescale(trades.factor, confirmed_by_yfinance=False) if changed else None
    reported = math.prod(
        float(factor)
        for day, factor in usable.split_factors.items()
        if trades.old_last < day <= evidence.evaluation_day
    )
    agrees = _same(trades.factor, reported, tolerance)
    if not agrees and changed and _same(reported, 1.0, tolerance):
        found.ask(
            Rule.LAST_SNAPSHOT,
            Series.TRADES,
            None,
            f'TRADES was rescaled by {trades.factor:.8f} and yfinance reports no split',
        )
    elif not agrees:
        found.fail(
            Rule.YFINANCE,
            Series.TRADES,
            None,
            f'yfinance reports splits of {reported:.8f}; TRADES changed by {trades.factor:.8f}',
        )
    return Rescale(trades.factor, confirmed_by_yfinance=agrees) if changed else None


def _adjusted_explained(
    found: _Findings,
    trades: _Compared,
    adjusted: _Compared,
    steps: Sequence[DividendStep],
    tolerance: float,
) -> None:
    """Rule 3: ADJUSTED_LAST changed by the split and the new dividend steps, and no more."""
    if trades.factor is None or adjusted.factor is None:
        return
    expected = trades.factor * math.prod(
        1 - step.implied_yield for step in steps if step.day > trades.old_last
    )
    if not _same(adjusted.factor, expected, tolerance):
        found.fail(
            Rule.LAST_SNAPSHOT,
            Series.ADJUSTED_LAST,
            None,
            f'ADJUSTED_LAST changed by {adjusted.factor:.8f}; the split and the new '
            f'dividends explain {expected:.8f}',
        )


def price_to_buy_at(
    new: Download, outcome: CheckOutcome, tolerance: Decimal, *, dividends_used: bool
) -> Decimal:
    """Return the price that shares to buy are counted at.

    It is the latest `TRADES` close while the highest and the lowest price
    of that day agree. Otherwise it is the highest of them, so that a
    price that is too low cannot buy too much. An instrument whose
    dividends are not used can carry a step nobody confirmed, which may be
    such a price however long ago it began. Unless yfinance has the day's
    close, its highest close in the whole download counts as well.

    yfinance hands over floats, whose decimals can be longer than the program
    counts with. The price is rounded up to the places it has, so that it
    stays the higher bound.
    """
    trades = [row[0] for row in new.trades.select('close').rows()]
    last: Decimal = trades[-1]
    day = [last, new.adjusted.select('close').rows()[-1][0]]
    theirs = outcome.yahoo_close
    if theirs is not None and theirs.is_finite() and theirs > 0:
        day.append(theirs)
    with decimal.localcontext(EXACT):
        agree = max(day) - min(day) <= tolerance * min(day)
    if agree and (dividends_used or theirs is not None):
        return last
    highest = max(day) if dividends_used else max(*trades, *day)
    places = Decimal(1).scaleb(-MAX_DECIMAL_PLACES)
    return highest.quantize(places, rounding=decimal.ROUND_CEILING, context=_UP)


def _is_about_dividends(finding: Finding) -> bool:
    """Tell whether a finding says only that sources disagree about dividends.

    An implausible step or a fall of the ratio is not one: a wrong `TRADES`
    close looks like that, and share counts use it.
    """
    return (finding.rule is Rule.YFINANCE and finding.series is None) or (
        finding.rule is Rule.LAST_SNAPSHOT and finding.series is Series.ADJUSTED_LAST
    )


def _set_dividends_aside(found: _Findings) -> None:
    """Turn what is only about dividends into warnings."""
    about = [item for item in found.failures if _is_about_dividends(item)]
    asked = [item for item in found.needs_owner if item.rule is Rule.DIVIDEND_STEP]
    found.failures = [item for item in found.failures if item not in about]
    found.needs_owner = [item for item in found.needs_owner if item not in asked]
    found.warnings += [*about, *asked]


def check_download(
    evidence: Evidence, limits: CheckLimits, *, dividends_used: bool = True
) -> CheckOutcome:
    """Apply rules 1 to 5 to a download and return everything they found.

    The checks do not stop at the first failure, so the report can show all
    of them. The run stops if the outcome has any failure. An instrument
    that gives no signal has no use for its dividends: with `dividends_used`
    false, sources that disagree about them only warn (section 4.6).
    """
    _check_limits(limits)
    found = _Findings()
    new, evaluation_day = evidence.new, evidence.evaluation_day
    _basic(found, new, evidence.sessions, evaluation_day)
    if new.trades.is_empty() or new.adjusted.is_empty():
        return CheckOutcome(tuple(found.failures), (), (), None, (), 0)
    _jumps(found, new, limits.largest_daily_move)
    steps = _steps(found, new, limits)
    tolerance = float(limits.rescale_tolerance)

    previous = evidence.previous
    trades = adjusted = None
    required = [evaluation_day]
    if previous is None or previous.trades.is_empty() or previous.adjusted.is_empty():
        found.warn(
            Rule.LAST_SNAPSHOT,
            None,
            None,
            'there is no previous snapshot to compare with',
        )
    else:
        trades = _compare(found, Series.TRADES, new.trades, previous.trades, limits)
        adjusted = _compare(
            found, Series.ADJUSTED_LAST, new.adjusted, previous.adjusted, limits
        )
        required += [
            day for day in evidence.sessions if trades.old_last < day < evaluation_day
        ]

    usable = _yahoo_usable(found, evidence.yahoo, sorted(required))
    # Without its dividends an instrument needs no complete answer, so what
    # an incomplete one says of the closes still counts.
    prices = usable if dividends_used else evidence.yahoo
    if prices is not None:
        _closes_against_yahoo(found, new, prices, float(limits.price_tolerance))
    if usable is not None:
        _dividends_against_yahoo(found, new, steps, usable)
    rescale = None
    if trades is not None and adjusted is not None:
        rescale = _split(found, trades, usable, evidence, tolerance)
        _adjusted_explained(found, trades, adjusted, steps, tolerance)
    since = trades.old_last if trades is not None else None
    for step in steps:
        new_step = step.day == evaluation_day or (
            since is not None and step.day > since
        )
        if new_step and (usable is None or step.day not in usable.dividend_days):
            found.ask(
                Rule.DIVIDEND_STEP,
                None,
                step.day,
                f'a new dividend step of {step.implied_yield:.4%} on {step.day}, '
                'which yfinance does not confirm',
            )
    if not dividends_used:
        _set_dividends_aside(found)
    return CheckOutcome(
        yahoo_dividend=evaluation_day in usable.dividend_days
        if usable is not None
        else None,
        yahoo_close=evidence.yahoo.closes.get(evaluation_day)
        if evidence.yahoo is not None
        else None,
        failures=tuple(found.failures),
        warnings=tuple(found.warnings),
        dividend_steps=tuple(steps),
        rescale=rescale,
        needs_owner=tuple(found.needs_owner),
        compared_days=trades.days if trades is not None else 0,
        adjusted_factor=adjusted.factor if adjusted is not None else None,
    )
