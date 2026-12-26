"""What the ledger holds of an instruction and its orders (design section 4.11).

The rules for what proves how much an order filled are here, apart from the
file that keeps the records and from the program that asks IB.
"""

from dataclasses import dataclass
from enum import StrEnum
lazy from datetime import datetime
lazy from decimal import Decimal

lazy from quant_trading.common.records import Fill
lazy from quant_trading.instruction_broker.port import Timing
lazy from quant_trading.orders.planning import Side


class Kind(StrEnum):
    """What an event says of its instruction."""

    CHANGED = 'changed'
    """The file was found with other content; the recorded one stands."""
    CHECKED = 'checked'
    """What was known of borrowing the shares when the opening was decided."""
    CLAIMED = 'claimed'
    """The one opening order leaves now."""
    SKIPPED = 'skipped'
    """The opening order is not sent, for the reason in the note."""
    EXPIRED = 'expired'
    """The opening order's time passed before it was sent."""
    LEFT = 'left'
    """It is left to a person, for the reason in the note. No order of it follows by itself."""
    PRICES = 'prices'
    """The daily open and close of a session it traded in."""
    SOUGHT = 'sought'
    """Prices that were missing were asked for."""
    FINISHED = 'finished'
    """Nothing of it is left."""


class Why(StrEnum):
    """Why an instruction is left to a person."""

    OTHER_ORDER = 'other-order'
    CONTRADICTION = 'contradiction'
    LATE_RECORD = 'late-record'
    STRANGE_ORDER = 'strange-order'
    NOT_SENT = 'close-not-sent'
    NOT_VERIFIED = 'close-not-verified'
    NOT_FILLED = 'close-not-filled'
    BY_PERSON = 'closed-by-person'


class Role(StrEnum):
    """What an order of an instruction is for."""

    OPEN = 'open'
    CLOSE = 'close'
    PERSON = 'person'
    """It closes as well, and a person asked for it."""


class Step(StrEnum):
    """What was learned of one order."""

    ANSWERED = 'answered'
    """The first message about it arrived. It does not prove a working order."""
    LISTED = 'listed'
    """IB's list shows it as it was sent, free to trade."""
    HELD = 'held'
    """IB keeps it back, as while it looks for shares to borrow."""
    ODD = 'odd'
    """IB lists it, and not as an order that is sure to trade in its auction."""
    MISSING = 'missing'
    """IB's list does not show it. That proves nothing: it may still trade."""
    CANCEL = 'cancel'
    """A cancel was requested, which is not yet a cancelled order."""
    COUNTED = 'counted'
    """IB says that so many shares are filled so far."""
    ENDED = 'ended'
    """IB says that it trades no more; with the final count, if IB gave one."""
    STRANGE = 'strange'
    """A record has its reference or permanent id and is of another order."""


STATES = frozenset({Step.LISTED, Step.HELD, Step.ODD, Step.MISSING})
"""The steps that say how IB's list shows an order; the last one counts."""
_ALIVE = STATES - {Step.MISSING}
TOLD = 'told'
"""The note of a hold that IB has put into the field for it."""


@dataclass(frozen=True, slots=True)
class Event:
    """One recorded event."""

    instruction_id: str
    at: datetime
    kind: Kind
    note: str


@dataclass(frozen=True, slots=True)
class NewOrder:
    """An order to write down right before it leaves."""

    order_ref: str
    role: Role
    side: Side
    shares: int
    timing: Timing
    contract_id: int
    client_id: int
    order_id: int


@dataclass(frozen=True, slots=True)
class StepRecord:
    """One thing learned of an order."""

    at: datetime
    kind: Step
    shares: int | None
    note: str


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """An order with everything the ledger holds of it."""

    order: NewOrder
    instruction_id: str
    at: datetime
    """When every check had passed and it was handed to the connection."""
    perm_id: int
    """IB's permanent id; zero until IB has named it."""
    steps: tuple[StepRecord, ...]
    fills: tuple[Fill, ...]
    """Each execution once, in its latest revision."""

    @property
    def executed(self) -> int:
        """Return the shares of the executions."""
        return sum(fill.quantity for fill in self.fills)

    @property
    def _ends(self) -> list[StepRecord]:
        return [step for step in self.steps if step.kind is Step.ENDED]

    @property
    def _final_counts(self) -> set[int]:
        return {step.shares for step in self._ends if step.shares is not None}

    @property
    def _counted(self) -> int:
        """Return the most shares IB called filled while the order was working."""
        return max(
            (s.shares or 0 for s in self.steps if s.kind is Step.COUNTED), default=0
        )

    @property
    def contradicted(self) -> bool:
        """Tell whether IB's records of it cannot all be true, however late they are."""
        counts, whole = self._final_counts, self.order.shares
        so_far = max(self.executed, self._counted)
        kinds = [step.kind for step in self.steps]
        returned = Step.ENDED in kinds and any(
            kind in _ALIVE for kind in kinds[kinds.index(Step.ENDED) :]
        )
        return (
            returned
            or len(counts) > 1
            or max(so_far, *counts, 0) > whole
            or any(so_far > count for count in counts)
            or any(
                s.note == 'Filled' and s.shares not in {None, whole} for s in self._ends
            )
        )

    @property
    def proven(self) -> int | None:
        """Return the shares it filled in all, or None while that is not proven.

        IB has to say that it trades no more and how many shares it filled,
        and every record there is has to agree. Executions of all its shares
        are such a count too; fewer may be only the first of them.
        """
        if not self._ends or self.contradicted:
            return None
        counts = self._final_counts
        if self.executed == self.order.shares:
            counts.add(self.executed)
        if len(counts) != 1:
            return None
        (count,) = counts
        return count if not self.fills or self.executed == count else None

    @property
    def confirmed(self) -> int:
        """Return the shares that are filled by every record there is."""
        records = [*self._final_counts, *([self.executed] if self.fills else [])]
        return min(records, default=self._counted)

    @property
    def possible(self) -> int:
        """Return the most shares any record calls filled."""
        return max(self.executed, self._counted, *self._final_counts, 0)

    @property
    def state(self) -> Step | None:
        """Return how IB's list showed it last, or that IB called it over after that."""
        kinds = STATES | {Step.ENDED}
        return next((s.kind for s in reversed(self.steps) if s.kind in kinds), None)

    @property
    def is_held(self) -> bool:
        """Tell whether IB keeps it back, unless it has said that it let it go."""
        kinds = {Step.HELD, Step.LISTED, Step.ENDED}
        found = (step.kind for step in reversed(self.steps) if step.kind in kinds)
        return next(found, None) is Step.HELD

    @property
    def was_told_held(self) -> bool:
        """Tell whether IB has ever put a reason into the field for a hold."""
        return any(s.kind is Step.HELD and s.note == TOLD for s in self.steps)

    @property
    def ended_at(self) -> datetime | None:
        """Return when it was learned that it trades no more."""
        return next((step.at for step in self._ends), None)

    def first(self, *kinds: Step) -> datetime | None:
        """Return when one of these was first learned."""
        return next((step.at for step in self.steps if step.kind in kinds), None)


@dataclass(frozen=True, slots=True)
class Issue:
    """Something that is wrong until evidence, or a person, ends it."""

    since: datetime
    detail: str
    """For the private ledger alone. It can hold what a person or IB wrote."""
    for_person: bool
    """Only a person can say that it is over."""


@dataclass(frozen=True, slots=True)
class Commission:
    """What IB charged for one execution."""

    amount: Decimal
    currency: str
