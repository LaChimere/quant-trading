"""Record types that several packages share, so that none has to import another for them."""

from dataclasses import dataclass
from enum import StrEnum
lazy from datetime import date, datetime
lazy from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Distribution:
    """An accrual or cash booking. A refund keeps the reference IB supplied."""

    contract: int
    kind: str
    value_date: date
    dividend: Decimal
    withholding: Decimal
    ex_date: date | None = None
    pay_date: date | None = None
    action: str = ''
    transaction: str = ''
    original: str = ''
    code: str = ''


@dataclass(frozen=True, slots=True)
class Commission:
    """One Activity execution's signed USD charge and link to its order."""

    contract: int
    execution: str
    order: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class DailyValue:
    """One paper session in USD. Retain Flex signs, including tax refunds."""

    day: date
    opening: Decimal
    nav: Decimal
    cash: Decimal
    stock: Decimal
    commissions: Decimal
    dividends: Decimal
    withholding: Decimal
    flows: Decimal
    interest: Decimal
    dividend_change: Decimal
    interest_change: Decimal
    ex_contracts: frozenset[int] | None
    """Held contracts going ex-dividend, or None if the section was omitted."""
    distributions: tuple[Distribution, ...] = ()
    fees: tuple[Commission, ...] = ()
    capital: Decimal | None = None
    """The configured cap when the statement was first attributed."""
    generated: datetime | None = None
    interest_balance: Decimal | None = None
    dividend_balance: Decimal | None = None
    cash_section: bool = False
    trades_section: bool = False
    asset_transfer: Decimal | None = None
    limit: Decimal | None = None
    """Dated configured limit. Capital holds the actual available amount."""


@dataclass(frozen=True, slots=True)
class Target:
    """One strategy's target position in one instrument, fixed at approval."""

    strategy_id: str
    contract_id: int
    quantity: int
    price: Decimal
    """The price used for the share count."""


@dataclass(frozen=True, slots=True)
class Fill:
    """One execution, stored under IB's execution id."""

    execution_id: str
    client_order_id: str
    contract_id: int
    """The fill's own instrument; a combo order fills per leg."""
    quantity: int
    price: Decimal
    at: datetime
    origin: str
    """Where the fill was read from, such as the API or the Flex query."""


class OrderType(StrEnum):
    """How an order is priced and where it fills."""

    MARKET = 'market'
    LIMIT = 'limit'
    MARKET_ON_CLOSE = 'market_on_close'
    LIMIT_ON_CLOSE = 'limit_on_close'


class TimeInForce(StrEnum):
    """How long an order stays at the exchange."""

    OPENING_AUCTION = 'opening_auction'
    """IB's `OPG`: with a market order this is market-on-open."""
    DAY = 'day'


@dataclass(frozen=True, slots=True)
class OrderTerms:
    """An order's type, time in force and limit price (design 8.4)."""

    order_type: OrderType
    time_in_force: TimeInForce
    limit_price: Decimal | None = None
    """Set for the two limit types and for no other."""


@dataclass(frozen=True, slots=True)
class IbIds:
    """The ids an acknowledgment carries."""

    client_id: int
    venue_order_id: str
    """`PERM-<permId>` once IB has assigned one, IB's order id before that."""
