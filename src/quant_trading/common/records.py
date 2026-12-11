"""Record types that several packages share, so that none has to import another for them."""

from dataclasses import dataclass
lazy from datetime import datetime
lazy from decimal import Decimal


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
