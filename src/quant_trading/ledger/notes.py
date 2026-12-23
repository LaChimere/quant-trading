"""What the first event of a rule batch says, written and read in one place.

The run writes it when it prepares a batch of the rule with a reserve
(design section 4.2). The paper checks read it back to tell which weekly
decision a batch belongs to (section 7.1).
"""

import re
from dataclasses import dataclass

_NOTE = re.compile(
    r'decided with (?P<decision>[0-9a-f]{64})'
    r'(?:; Finishes batch (?P<finishes>\S+), with the signal of batch (?P<signal>\S+))?'
)


@dataclass(frozen=True, slots=True)
class RuleNote:
    """The decision a batch belongs to."""

    decision: str
    """The configuration's decision hash."""
    finishes: str | None = None
    """The batch before it in its rotation; None for a weekly check's own batch."""
    signal: str | None = None
    """The weekly check's batch; None for that batch itself."""


def follow_up_text(finishes: str, signal: str) -> str:
    """Say what a follow-up batch finishes; the report shows it too."""
    return f'Finishes batch {finishes}, with the signal of batch {signal}'


def rule_note(decision: str, basis: str = '') -> str:
    """Return the note for a batch; `basis` is a follow-up's text or a remark."""
    return '; '.join(filter(None, (f'decided with {decision}', basis)))


def read_rule_note(note: str) -> RuleNote | None:
    """Read a note back; None when it is not one of a rule with a reserve."""
    found = _NOTE.match(note)
    return RuleNote(**found.groupdict()) if found else None
