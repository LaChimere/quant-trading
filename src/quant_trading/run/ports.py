"""The ports of a run besides the `Broker` and the `Submitter`: yfinance and the time.

Design section 4.7. The run reaches the outside only through these, the
`Broker` port, the `Submitter` port of `quant_trading.submit.port` and the
`FlexSource` port of `quant_trading.broker.flex`, so that a test can
replace each. The real ones are built only
by `quant_trading.__main__`.
"""

from typing import Protocol
lazy from datetime import date, datetime

lazy from quant_trading.data.checks import Yahoo


class Clock(Protocol):
    """The time."""

    def now(self) -> datetime:
        """Return the present moment, with a time zone."""
        ...


class YahooSource(Protocol):
    """yfinance's answer for one instrument (design section 4.6, rule 5)."""

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Return closes, dividend dates and splits from `first` to `last`.

        None when yfinance could not be reached or gave nothing usable; the
        checks then warn and leave every new step to the owner (O4).
        """
        ...
