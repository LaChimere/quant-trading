"""The `Broker` port: everything the run reads from IB (design sections 3 and 4.8).

The run reaches IB's records only through this interface, so that a test can
hand it a simulated broker. Nothing here imports ib_async. Every record
belongs to the one account the broker is bound to: a broker stops on a record
of another account and does not drop it. No record carries an account id, so
one can be shown in a report or a log.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
lazy from datetime import datetime
lazy from decimal import Decimal

lazy from quant_trading.broker.hours import TradingHours
lazy from quant_trading.data.snapshots import Bar, Series
lazy from quant_trading.orders.planning import Side

MAX_YEARS = 100
"""The longest history a broker is asked for."""


def require_years(years: object) -> int:
    """Return how many years of history to ask for, refusing what is not a count."""
    if type(years) is not int or not 1 <= years <= MAX_YEARS:
        message = f'years must be a whole number from 1 to {MAX_YEARS}'
        raise ValueError(message)
    return years


class BrokerError(RuntimeError):
    """A read from IB failed or returned something the program does not accept.

    The run stops on it. A failed read never passes as an empty answer. The
    message names the read and the kind of failure, and never holds an
    account id or IB's own message text, which can hold one.
    """


class AccountMismatchError(BrokerError):
    """IB manages, or a record names, something else than the bound account."""


class PortClosedError(BrokerError):
    """The connection failed before the API was reached; nothing was asked of IB.

    Only a connection that was refused, or that got no answer in time, counts.
    A failure whose stage is not known is a plain `BrokerError`.
    """

    def __init__(self, message: str, reason: str) -> None:
        """Remember what the port did, such as `refused the connection`."""
        super().__init__(message)
        self.reason = reason


class StaleCompletedOrderError(BrokerError):
    """An open-order record obscured a completion on this connection."""


class AccountFigure(StrEnum):
    """The account figures the program reads, by IB's account-summary tag."""

    NET_LIQUIDATION = 'NetLiquidation'
    TOTAL_CASH = 'TotalCashValue'
    SETTLED_CASH = 'SettledCash'


@dataclass(frozen=True, slots=True)
class AccountSummary:
    """The account's figures in its base currency, as IB reports them now.

    The net value is taken as IB's `NetLiquidation` and the cash as its
    `TotalCashValue`. That is a recommended default the owner has not
    confirmed (design section 4.8, reading 9), kept in the two properties
    below so that it changes in one place. Nothing uses the settled cash yet.
    """

    account_type: str | None
    """IB's account type, such as INDIVIDUAL; None if IB reports none."""
    currency: str
    """The one currency every figure is in."""
    net_liquidation: Decimal
    total_cash: Decimal
    settled_cash: Decimal | None
    """None when IB sends no such row, as for the paper account of 2026-12-12."""

    @property
    def net_value(self) -> Decimal:
        """Return the account's net value, which sizes the capital (section 4.2)."""
        return self.net_liquidation

    @property
    def cash(self) -> Decimal:
        """Return the cash the pre-trade checks and reconciliation use."""
        return self.total_cash


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    """One order as IB lists it, open or completed."""

    order_ref: str
    """IB's `orderRef`; the program's orders carry their client order id here."""
    perm_id: int
    """IB's permanent id; zero while IB has assigned none."""
    order_id: int
    """The id the sending client gave the order; zero if IB reports none."""
    client_id: int
    contract_id: int
    side: Side
    quantity: int
    """Shares ordered, as IB reports them. IB may report zero on a completed order."""
    order_type: str
    """IB's own name, such as MKT or LMT."""
    time_in_force: str
    """IB's own name, such as OPG or DAY."""
    status: str
    """IB's status, such as PreSubmitted, Submitted, Inactive, Filled or Cancelled."""
    filled_quantity: int | None
    """Shares IB counts as filled; None when IB's record does not say."""


@dataclass(frozen=True, slots=True)
class BrokerExecution:
    """One execution as the API reports it; the API covers the current day only."""

    execution_id: str
    order_ref: str
    """Empty for an order that was not sent with a reference, such as a manual one."""
    perm_id: int
    order_id: int
    client_id: int
    contract_id: int
    side: Side
    quantity: int
    cumulative_quantity: int
    """Shares of the order filled up to and including this execution."""
    price: Decimal
    at: datetime
    """When IB executed it, with a time zone."""


@dataclass(frozen=True, slots=True)
class ListedOrder:
    """An open order as far as cancelling needs it (design section 4.4).

    The strict read of `Broker.open_orders` stops on any order it cannot read
    whole. This record asks for less, so that an order placed by hand with a
    quantity or a side the program does not know cannot keep the kill switch
    from seeing the program's own orders. An id IB sent in a form the program
    cannot use is None.
    """

    order_ref: str
    perm_id: int | None
    order_id: int | None
    """IB's order id, which a cancel names; valid under `client_id` only."""
    client_id: int | None
    status: str
    """IB's own word, or an empty text when IB sent none."""


MAX_CANCELS_PER_CONNECTION = 20
"""How many cancels one connection sends; the rest need a new connection.

ib_async queues what exceeds its pacing, and a disconnect drops the queue
unseen, so a connection must stay well below it."""


class Canceller(Protocol):
    """Cancel open orders of one account, under one client id (design section 4.4).

    IB takes a cancel by order id, and an order id belongs to the client id
    that placed the order (design section 4.5, [R7]; b), so one canceller
    serves the orders of one client id. A cancel is a request: IB refuses
    one with an error message and no failed call, so it counts only when a
    later list, read on a new connection, no longer shows the order.
    """

    def connect(self) -> None:
        """Connect to IB; raise `BrokerError` unless it manages exactly the account."""
        ...

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        ...

    def listed_orders(self) -> list[ListedOrder]:
        """Return every open order IB lists for the account, of every client."""
        ...

    def cancel(self, order: ListedOrder) -> None:
        """Ask IB to cancel one order of the last list.

        Raise `BrokerError` when the order was placed under another client
        id, has no usable order id, or was not in the last list.
        """
        ...


class Broker(Protocol):
    """Read IB's records for one account over one connection.

    Every method but `connect` needs an open connection and raises
    `BrokerError` when the read fails, times out, or returns a record the
    program does not accept. Each call asks IB again; nothing is cached.
    """

    def closed_port(self) -> str:
        """Say what the Gateway's port did when it takes no connection, or nothing.

        Only a refused connection and one without an answer count: a Gateway
        that is logged out or not running. Anything else is for `connect` to
        report. Nothing is sent, and no connection stays open. It describes
        the port now, and never what an earlier connection failed on.
        """
        ...

    def connect(self) -> None:
        """Connect, and refuse unless IB manages exactly the bound account.

        Raises `PortClosedError` when the API was not reached.
        """
        ...

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        ...

    def account_summary(self) -> AccountSummary:
        """Return the account's net value and cash figures."""
        ...

    def positions(self) -> dict[int, int]:
        """Return the shares held per contract id; instruments at zero are left out."""
        ...

    def open_orders(self) -> list[BrokerOrder]:
        """Return IB's raw open-order list of every client, in any status.

        An order that IB holds as `Inactive` is in it (design section 4.1).
        """
        ...

    def completed_orders(self) -> list[BrokerOrder]:
        """Return the completed orders IB still lists, placed by the API or by hand.

        A broker raises `BrokerError` when it cannot vouch for an order's
        quantities. The ib_async broker does so for an order that ib_async
        has seen in an open-order message at any time on this connection,
        and for one without a permanent id: ib_async then repeats what it
        read while the order was open. A new connection reads it afresh.
        """
        ...

    def executions(self) -> list[BrokerExecution]:
        """Return the executions the API reports, every revision of each."""
        ...

    def daily_bars(self, contract_id: int, series: Series, *, years: int) -> list[Bar]:
        """Return an instrument's daily bars up to now, oldest first, never empty."""
        ...

    def trading_hours(self, contract_id: int) -> TradingHours:
        """Return the hours IB lists for an instrument over the coming days."""
        ...
