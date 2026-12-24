"""Texts the ledger keeps that the program reads back, written and read in one place.

The first event of a batch of the rule with a reserve says what it was
decided with (design section 4.2); the paper checks tell from it which weekly
decision a batch belongs to. The registration of the formal settings says
which runs count for the four weeks (section 7.1).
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


FORMAL_RULE = 'formal_settings'
"""Under which rule the ledger's confirmations hold the registrations."""
_FORMAL = re.compile(
    r'formal trading settings (?P<settings>[0-9a-f]{64})(?:; .*)?', re.DOTALL
)


def formal_text(settings: str, reason: str) -> str:
    """Return what a registration says: the trading hash of the formal configuration."""
    return f'formal trading settings {settings}; {reason}'


def read_formal_text(text: str) -> str:
    """Return the trading hash a registration names, or an empty string."""
    found = _FORMAL.fullmatch(text)
    return found['settings'] if found else ''
