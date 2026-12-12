"""The yfinance reader: Yahoo's closes, dividend dates and splits for one instrument.

Design section 4.6, rule 5, and O4. yfinance is a cross-check only, never a
source of prices, so nothing here stops a run: whatever goes wrong, a request
that fails, an answer of another shape than expected, a value that is no
number, the reader gives no answer and the checks warn. yfinance returns a
pandas frame; it is turned into plain values here and goes no further.
"""

import importlib
import logging
import math
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
lazy from collections.abc import Callable

from quant_trading.data.checks import Yahoo

REQUEST_SECONDS = 10
"""How long one request to Yahoo may take."""

_CLOSE, _DIVIDENDS, _SPLITS = 'Close', 'Dividends', 'Stock Splits'

type Fetch = Callable[[str, date, date], Any]
"""Returns yfinance's daily frame for a symbol from a first day to a last, both included."""


def fetch_from_yfinance(symbol: str, first: date, last: date) -> Any:
    """Ask yfinance for daily bars with dividends and splits.

    `auto_adjust` and `repair` are off: the defaults would return closes
    adjusted for dividends, or closes yfinance changed (design section 4.6).
    The end day is exclusive at yfinance, so one day is added.
    """
    # yfinance logs every failed request; the run reports "no answer" itself.
    logging.getLogger('yfinance').setLevel(logging.CRITICAL)
    # yfinance ships no type information, so it is loaded as a plain module;
    # loading it here also keeps pandas out of a command that asks nothing.
    yfinance: Any = importlib.import_module('yfinance')
    return yfinance.Ticker(symbol).history(
        start=first.isoformat(),
        end=(last + timedelta(days=1)).isoformat(),
        interval='1d',
        auto_adjust=False,
        repair=False,
        actions=True,
        raise_errors=True,
        timeout=REQUEST_SECONDS,
    )


def _number(value: Any) -> float:
    """Return a finite number from a cell of the frame, or refuse."""
    number = float(value)
    if not math.isfinite(number):
        message = 'a value is not a finite number'
        raise ValueError(message)
    return number


def to_yahoo(frame: Any) -> Yahoo:
    """Turn yfinance's daily frame into the checks' `Yahoo`.

    The index holds each session's day in the exchange's time zone. A split
    is reported as new shares per old, 2.0 for a 2-for-1 split, and the
    checks want the new price over the old, 0.5. Raises `ValueError` for a
    frame without rows, without the three columns, with a day twice or with
    a value that is no finite number.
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
    rows = zip(
        days,
        frame[_CLOSE].tolist(),
        frame[_DIVIDENDS].tolist(),
        frame[_SPLITS].tolist(),
        strict=True,
    )
    for day, close, dividend, split in rows:
        closes[day] = Decimal(str(_number(close)))
        if _number(dividend) != 0:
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

    def __init__(self, fetch: Fetch = fetch_from_yfinance) -> None:
        """Remember how a frame is fetched; a test hands over its own."""
        self._fetch = fetch

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Return Yahoo's answer from `first` to `last`, or None for no answer.

        Every failure is no answer: yfinance raises errors of many kinds,
        its own and those of the libraries under it, and none of them may
        stop a rebalance (O4).
        """
        try:
            return to_yahoo(self._fetch(symbol, first, last))
        except Exception:  # noqa: BLE001 - whatever yfinance or Yahoo did, it is no answer
            return None
