"""The ports of a run besides the `Broker`: submitting, yfinance and the time.

Design section 4.7. The run reaches the outside only through these and the
`Broker` port, so that a test can replace each. The real ones are built only
by `quant_trading.__main__`.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
lazy from collections.abc import Callable
lazy from datetime import date, datetime, timedelta
lazy from decimal import Decimal

lazy from quant_trading.data.checks import Yahoo
lazy from quant_trading.ledger.store import IbIds, NewOrder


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


class SubmitOutcome(StrEnum):
    """What the submitter saw for one order."""

    ACKNOWLEDGED = 'acknowledged'
    """IB acknowledged the order."""
    DENIED = 'denied'
    """The order was refused before it left the process."""
    UNKNOWN = 'unknown'
    """Anything else: a rejection, a timeout, a lost connection."""
    NOT_SENT = 'not_sent'
    """The order never left: the cutoff had passed or the kill switch was set."""


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """The outcome of one submit, with the ids an acknowledgment carries."""

    outcome: SubmitOutcome
    ids: IbIds | None = None
    note: str = ''


@dataclass(frozen=True, slots=True)
class NodeStart:
    """What the submitter is started with for one batch (design section 4.5)."""

    batch_id: str
    cutoff: datetime
    """The submitter asks the time again right before each order leaves."""
    prices: dict[int, Decimal]
    """The price per contract id that the node loads before a market order."""
    max_notional_per_order: Decimal
    """The per-order cap, raised to the batch's largest full exit (section 4.2)."""
    kill_switch_is_set: Callable[[], bool]
    """Reads the run's ledger connection: call it in the thread that called `submit`."""
    acknowledgment_timeout: timedelta


class SubmitterError(RuntimeError):
    """The submitter could not start; no order was sent."""


class Submitter(Protocol):
    """Send one batch's orders, one at a time, in the order the run gives them.

    The run, not the submitter, sends sells first, checks the cutoff and
    the kill switch before each order, and stops at the first order that is
    not acknowledged.
    """

    def start(self, start: NodeStart) -> None:
        """Start for one batch; raise `SubmitterError` if that fails."""
        ...

    def submit(self, order: NewOrder) -> SubmitResult:
        """Send one order and wait for its outcome, the timeout at most."""
        ...

    def stop(self) -> None:
        """Stop; does nothing when not started."""
        ...
