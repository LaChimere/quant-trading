"""The yfinance reader: Yahoo's closes, dividend dates and splits for one instrument.

Design section 4.6, rule 5, and O4. yfinance is a cross-check only, never a
source of prices, so nothing here stops a run: whatever goes wrong, a request
that fails or takes too long, an answer of another shape than expected, a
value that is no number, the reader gives no answer and the checks warn.
yfinance returns a pandas frame; it is turned into plain values here and goes
no further.
"""

import contextlib
import importlib
import logging
import math
import threading
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
lazy from collections.abc import Callable

from quant_trading.data.checks import Yahoo

REQUEST_SECONDS = 10
"""The timeout yfinance is given for its price request.

yfinance makes other requests around that one, for the time zone and for
Yahoo's cookie, with timeouts of its own, so one answer can take longer.
"""
ANSWER_SECONDS = 30.0
"""How long the run waits for one instrument's whole answer."""

_CLOSE, _DIVIDENDS, _SPLITS = 'Close', 'Dividends', 'Stock Splits'
_CAPITAL_GAINS = 'Capital Gains'

type Fetch = Callable[[str, date, date], Any]
"""Returns yfinance's daily frame for a symbol from a first day to a last, both included."""


def fetch_from_yfinance(symbol: str, first: date, last: date) -> Any:
    """Ask yfinance for daily bars with dividends and splits.

    `auto_adjust` and `repair` are off: the defaults would return closes
    adjusted for dividends, or closes yfinance changed (design section 4.6).
    The end day is exclusive at yfinance, so one day is added.
    """
    # yfinance ships no type information, so it is loaded as a plain module;
    # loading it here also keeps pandas out of a command that asks nothing.
    yfinance: Any = importlib.import_module('yfinance')
    # yfinance logs every failed request; the run reports "no answer" itself.
    logging.getLogger('yfinance').setLevel(logging.CRITICAL)
    # By default yfinance hides a failure behind an empty frame.
    yfinance.config.debug.hide_exceptions = False
    return yfinance.Ticker(symbol).history(
        start=first.isoformat(),
        end=(last + timedelta(days=1)).isoformat(),
        interval='1d',
        auto_adjust=False,
        repair=False,
        actions=True,
        timeout=REQUEST_SECONDS,
    )


def _number(value: Any) -> float:
    """Return a finite number from a cell of the frame, or refuse."""
    number = float(value)
    if not math.isfinite(number):
        message = 'a value is not a finite number'
        raise ValueError(message)
    return number


def _paid(frame: Any, row: int) -> bool:
    """Tell whether a row holds a dividend or, for a fund, a capital-gains distribution."""
    columns = [
        _DIVIDENDS,
        *([_CAPITAL_GAINS] if _CAPITAL_GAINS in frame.columns else []),
    ]
    amounts = [_number(frame[column].iloc[row]) for column in columns]
    return any(amount != 0 for amount in amounts)


def to_yahoo(frame: Any) -> Yahoo:
    """Turn yfinance's daily frame into the checks' `Yahoo`.

    The index holds each session's day in the exchange's time zone. A split
    is reported as new shares per old, 2.0 for a 2-for-1 split, and the
    checks want the new price over the old, 0.5. A fund's frame may carry
    a `Capital Gains` column; a distribution there lowers the adjusted
    series as a dividend does, so its day counts as a dividend day. Raises
    `ValueError` for a frame without rows, without the three columns, with
    a day twice or with a value that is no finite number.
    """
    missing = {_CLOSE, _DIVIDENDS, _SPLITS} - set(frame.columns)
    if missing:
        message = f'the answer lacks {sorted(missing)}'
        raise ValueError(message)
    days: list[date] = [stamp.date() for stamp in frame.index]
    if not days or len(set(days)) != len(days):
        message = 'the answer has no day, or a day twice'
        raise ValueError(message)
    closes: dict[date, Decimal] = {}
    dividend_days: set[date] = set()
    split_factors: dict[date, Decimal] = {}
    rows = zip(days, frame[_CLOSE].tolist(), frame[_SPLITS].tolist(), strict=True)
    for row, (day, close, split) in enumerate(rows):
        closes[day] = Decimal(str(_number(close)))
        if _paid(frame, row):
            dividend_days.add(day)
        ratio = _number(split)
        if ratio < 0:
            message = 'a split ratio is below zero'
            raise ValueError(message)
        if ratio != 0:
            split_factors[day] = 1 / Decimal(str(ratio))
    return Yahoo(closes, frozenset(dividend_days), split_factors)


class YfinanceSource:
    """The run's `YahooSource` port over yfinance."""

    def __init__(
        self, fetch: Fetch = fetch_from_yfinance, *, seconds: float = ANSWER_SECONDS
    ) -> None:
        """Remember how a frame is fetched and how long an answer may take."""
        self._fetch = fetch
        self._seconds = seconds

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Return Yahoo's answer from `first` to `last`, or None for no answer.

        Every failure is no answer: yfinance raises errors of many kinds,
        its own and those of the libraries under it, and none of them may
        stop a rebalance (O4). The request runs in a thread of its own, so
        that an answer that does not come in time is no answer either; the
        run holds its lock and its IB connection while it waits. A thread
        left waiting ends with the process.
        """
        answers: list[Yahoo] = []

        def ask() -> None:
            # Whatever yfinance or Yahoo did, it is no answer.
            with contextlib.suppress(Exception):
                answers.append(to_yahoo(self._fetch(symbol, first, last)))

        thread = threading.Thread(target=ask, name='yfinance', daemon=True)
        thread.start()
        thread.join(self._seconds)
        return answers[0] if answers else None
