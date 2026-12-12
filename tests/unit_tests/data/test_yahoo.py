"""The yfinance reader (design section 4.6, rule 5). All values are invented."""

import importlib
import sys
import threading
import warnings
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from quant_trading.data import yahoo
from quant_trading.data.checks import Yahoo
from quant_trading.data.yahoo import YfinanceSource, fetch_from_yfinance, to_yahoo

if TYPE_CHECKING:
    from types import ModuleType

FIRST, LAST = date(2026, 12, 1), date(2026, 12, 4)
DAYS = ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04']


def frame(**columns: list[float]) -> Any:
    """Build a daily frame as yfinance returns it: days in the exchange's zone."""
    whole: dict[str, list[float]] = {
        'Open': [1.0] * 4,
        'Close': [430.25, 431.5, 215.0, 216.125],
        'Adj Close': [400.0] * 4,
        'Dividends': [0.0, 1.75, 0.0, 0.0],
        'Stock Splits': [0.0, 0.0, 2.0, 0.0],
    } | columns
    days: Any = pd.DatetimeIndex(DAYS[: len(whole['Close'])])
    return pd.DataFrame(whole, index=days.tz_localize('America/New_York'))


def test_a_frame_becomes_closes_dividend_days_and_split_factors():
    """Closes are the unadjusted column; a 2-for-1 split is a price factor of a half."""
    assert to_yahoo(frame()) == Yahoo(
        closes={
            date(2026, 12, 1): Decimal('430.25'),
            date(2026, 12, 2): Decimal('431.5'),
            date(2026, 12, 3): Decimal('215.0'),
            date(2026, 12, 4): Decimal('216.125'),
        },
        dividend_days=frozenset({date(2026, 12, 2)}),
        split_factors={date(2026, 12, 3): Decimal('0.5')},
    )


def test_a_reverse_split_is_a_factor_above_one():
    """One new share for four old: the price is four times the old."""
    answer = to_yahoo(frame(**{'Stock Splits': [0.0, 0.25, 0.0, 0.0]}))

    assert answer.split_factors == {date(2026, 12, 2): Decimal(4)}


@pytest.mark.parametrize(
    'broken',
    [
        frame().drop(columns=['Close']),
        frame().drop(columns=['Dividends']),
        frame().drop(columns=['Stock Splits']),
        frame().iloc[0:0],
        pd.concat([frame(), frame().iloc[0:1]]),
        frame(Close=[430.25, float('nan'), 215.0, 216.125]),
        frame(Close=[430.25, float('inf'), 215.0, 216.125]),
        frame(Dividends=[0.0, float('nan'), 0.0, 0.0]),
        frame(**{'Stock Splits': [0.0, -2.0, 0.0, 0.0]}),
        frame().astype({'Close': 'object'}).replace({'Close': {431.5: 'n/a'}}),
        None,
        'not a frame',
    ],
)
def test_an_answer_of_another_shape_is_no_answer(broken: object):
    """Nothing is guessed from a frame that is not what yfinance documents."""
    with pytest.raises((ValueError, TypeError, AttributeError)):
        to_yahoo(broken)

    def fetch(symbol: str, first: date, last: date) -> object:
        del symbol, first, last
        return broken

    assert YfinanceSource(fetch).history('SPY', FIRST, LAST) is None


@pytest.mark.parametrize(
    'error',
    [
        RuntimeError('rate limited'),
        AttributeError("module 'requests.exceptions' has no attribute 'DNSError'"),
        TimeoutError(),
        KeyError('chart'),
    ],
)
def test_a_request_that_fails_is_no_answer(error: Exception):
    """Yfinance raises errors of many kinds; none of them stops a run (O4)."""

    def failing(symbol: str, first: date, last: date) -> object:
        del symbol, first, last
        raise error

    assert YfinanceSource(failing).history('SPY', FIRST, LAST) is None


def test_the_reader_hands_the_fetch_what_it_was_asked():
    """The symbol and both days reach the fetch unchanged."""
    asked: list[tuple[str, date, date]] = []

    def fetch(symbol: str, first: date, last: date) -> object:
        asked.append((symbol, first, last))
        return frame()

    answer = YfinanceSource(fetch).history('SPY', FIRST, LAST)

    assert asked == [('SPY', FIRST, LAST)]
    assert answer is not None
    assert sorted(answer.closes) == [date.fromisoformat(day) for day in DAYS]


class _Ticker:
    """Stands where `yfinance.Ticker` is, and keeps what it was asked."""

    asked: tuple[str, dict[str, object]] | None = None

    def __init__(self, symbol: str) -> None:
        self._symbol = symbol

    def history(self, **arguments: object) -> object:
        """Remember the request and return a frame."""
        type(self).asked = (self._symbol, arguments)
        return frame()


def test_yfinance_is_asked_for_unadjusted_unrepaired_daily_bars(
    monkeypatch: pytest.MonkeyPatch,
):
    """The defaults would give dividend-adjusted closes; the end day is exclusive."""
    module: ModuleType = type(sys)('yfinance')
    module.__dict__['Ticker'] = _Ticker
    module.__dict__['config'] = SimpleNamespace(debug=SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'yfinance', module)

    fetch_from_yfinance('SPY', FIRST, LAST)

    assert _Ticker.asked == (
        'SPY',
        {
            'start': '2026-12-01',
            'end': '2026-12-05',
            'interval': '1d',
            'auto_adjust': False,
            'repair': False,
            'actions': True,
            'timeout': yahoo.REQUEST_SECONDS,
        },
    )
    assert module.config.debug.hide_exceptions is False


def test_the_request_raises_no_warning_and_no_failure_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
):
    """The real yfinance, cut off before its first request, with warnings as errors.

    A ticker without a time zone is how yfinance sees a symbol it cannot
    look up; it raises only because the reader told it not to hide failures.
    """
    real: Any = importlib.import_module('yfinance')

    def no_time_zone(ticker: object, timeout: object = None) -> None:
        del ticker, timeout

    monkeypatch.setattr(real.Ticker, '_get_ticker_tz', no_time_zone)
    before = real.config.debug.hide_exceptions
    real.config.debug.hide_exceptions = True
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            with pytest.raises(real.exceptions.YFTzMissingError):
                fetch_from_yfinance('SPY', FIRST, LAST)
    finally:
        real.config.debug.hide_exceptions = before


def test_a_fund_distribution_of_capital_gains_counts_as_a_dividend_day():
    """A fund's frame has a `Capital Gains` column beside `Dividends`."""
    answer = to_yahoo(frame(**{'Capital Gains': [0.0, 0.0, 0.0, 0.5]}))

    assert answer.dividend_days == {date(2026, 12, 2), date(2026, 12, 4)}
    with pytest.raises(ValueError, match='finite'):
        to_yahoo(frame(**{'Capital Gains': [0.0, float('nan'), 0.0, 0.0]}))


def test_an_answer_that_does_not_come_in_time_is_no_answer():
    """The run holds its lock and its IB connection while it waits, so it stops waiting."""
    release = threading.Event()

    def slow(symbol: str, first: date, last: date) -> object:
        del symbol, first, last
        release.wait(30)
        return frame()

    try:
        assert YfinanceSource(slow, seconds=0.05).history('SPY', FIRST, LAST) is None
    finally:
        release.set()
