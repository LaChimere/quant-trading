"""The instructions' own ledger: rows are only added, and an opening is claimed once."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits
from quant_trading.instructions.store import (
    InstructionLedger,
    InstructionLedgerError,
    Kind,
    Offer,
)
from quant_trading.ledger.store import Ledger
from tests.simulation.instructions import ACCOUNT, raw

if TYPE_CHECKING:
    from pathlib import Path

LIMITS = Limits(per_order=Decimal(1000), total=Decimal(2500), positions=3)
START = datetime(2026, 3, 3, 14, tzinfo=UTC)
"""The good file's `not_before`; its `send_by` is 20 minutes later."""
SEND_BY = START + timedelta(minutes=20)
SECOND = timedelta(seconds=1)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """Return where the ledger is kept."""
    return tmp_path / 'instructions.sqlite'


def add(ledger: InstructionLedger, name: str = 'a1') -> Instruction:
    """Record an instruction in a stock of its own."""
    content = raw(name, symbol=f'AAAA {name[0].upper()}')
    instruction = read_instruction(content)
    assert ledger.offer(instruction, content, START - SECOND) is Offer.NEW
    return instruction


def kinds(ledger: InstructionLedger, name: str = 'a1') -> list[Kind]:
    """Return the kinds of an instruction's events."""
    return [event.kind for event in ledger.events(name)]


def test_a_ledger_keeps_its_rows_and_its_account(path: Path):
    """What was recorded is there after a restart, and for no other account."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        instruction = add(ledger)

    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        assert ledger.undecided() == [instruction]
    with pytest.raises(InstructionLedgerError, match='another account') as refusal:
        InstructionLedger.open(path, 'DU1111111')
    assert ACCOUNT not in str(refusal.value)


def test_another_file_is_refused_and_not_changed(path: Path):
    """The rule's ledger, given by mistake."""
    Ledger.create(path).close()
    before = path.read_bytes()

    with pytest.raises(InstructionLedgerError, match='not a ledger of instructions'):
        InstructionLedger.open(path, ACCOUNT)

    assert path.read_bytes() == before


def test_the_file_refuses_to_change_or_remove_a_row(path: Path):
    """Also for a caller that goes around this module."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        instruction = add(ledger)
        ledger.decide_opening(instruction, LIMITS, START, offered=True)
        ledger.refuse('b.json', b'', 'why', START)

    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        for table in ('ledger', 'instruction', 'event', 'refusal'):
            for change in (
                f'DELETE FROM {table}',  # noqa: S608 - names of this test
                f'UPDATE {table} SET rowid = 9',  # noqa: S608 - names of this test
            ):
                with pytest.raises(sqlite3.IntegrityError, match='only added'):
                    db.execute(change)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            db.execute(
                "INSERT INTO event (instruction_id, at, kind, note) VALUES ('a1', '', 'skipped', '')"
            )


def test_content_is_recorded_once_and_a_change_never_taken_over(path: Path):
    """Each new content leaves one event, however often it is seen."""
    first, second = raw(), raw(shares=11)
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        add_first = ledger.offer(read_instruction(first), first, START)
        again = ledger.offer(read_instruction(first), first, START)
        changed = [
            ledger.offer(read_instruction(second), second, START) for _ in range(2)
        ]

        assert (add_first, again) == (Offer.NEW, Offer.KNOWN)
        assert changed == [Offer.CHANGED, Offer.CHANGED]
        assert kinds(ledger) == [Kind.CHANGED]
        assert ledger.undecided() == [read_instruction(first)]


def test_a_refused_file_is_recorded_once_for_each_content(path: Path):
    """A file that stays in the folder does not fill the ledger."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        assert ledger.refuse('b.json', b'1', 'why', START)
        assert not ledger.refuse('b.json', b'1', 'why', START)
        assert ledger.refuse('b.json', b'2', 'why', START)


@pytest.mark.parametrize(
    ('now', 'expected'),
    [
        (START - SECOND, []),
        (START, [Kind.CLAIMED]),
        (SEND_BY - SECOND, [Kind.CLAIMED]),
        (SEND_BY, [Kind.EXPIRED]),
        (SEND_BY + timedelta(days=30), [Kind.EXPIRED]),
    ],
)
def test_an_opening_is_claimed_only_within_its_time(
    path: Path, now: datetime, expected: list[Kind]
):
    """At `send_by` it is too late."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, now, offered=True)

        assert kinds(ledger) == expected


def test_an_opening_is_decided_once(path: Path):
    """Neither a second look nor a restart claims it again, finished or not."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        instruction = add(ledger)
        event = ledger.decide_opening(instruction, LIMITS, START, offered=True)
        assert event is not None
        assert event.kind is Kind.CLAIMED
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        assert ledger.unfinished() == [instruction]

    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        assert ledger.undecided() == []
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        ledger.finish('a1', 'done', SEND_BY)
        assert ledger.unfinished() == []
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        assert kinds(ledger) == [Kind.CLAIMED, Kind.FINISHED]


def test_an_opening_whose_file_is_gone_waits_and_expires(path: Path):
    """Taking the file away withdraws an opening order that was not sent."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        instruction = add(ledger)
        assert ledger.decide_opening(instruction, LIMITS, START, offered=False) is None
        ledger.decide_opening(instruction, LIMITS, SEND_BY, offered=False)

        assert kinds(ledger) == [Kind.EXPIRED]


def test_a_skipped_opening_stays_skipped(path: Path):
    """Also when there would be room for it later."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        instruction = add(ledger)
        small = Limits(Decimal(1), Decimal(1), 1)
        event = ledger.decide_opening(instruction, small, START, offered=True)
        assert event is not None
        assert (event.kind, event.note) == (
            Kind.SKIPPED,
            'the order is worth more than limits.per_order',
        )

        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        assert ledger.unfinished() == []


def test_only_a_claimed_instruction_can_be_finished(path: Path):
    """Nothing was opened otherwise."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        add(ledger)

        with pytest.raises(InstructionLedgerError, match='was not claimed'):
            ledger.finish('a1', 'done', START)


def test_a_time_without_a_zone_is_refused(path: Path):
    """Nothing is recorded with it."""
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        with pytest.raises(ValueError, match='time zone'):
            ledger.refuse('b.json', b'', 'why', START.replace(tzinfo=None))

        assert ledger.refuse('b.json', b'', 'why', START)


def test_claims_made_at_the_same_time_stay_within_the_limits(path: Path):
    """The limits are read and the claim written in one step."""
    names = ['a1', 'b1', 'c1', 'd1', 'e1', 'f1']
    with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
        for name in names:
            add(ledger, name)
    limits = Limits(Decimal(1000), Decimal(100_000), 2)

    def claim(name: str) -> Kind | None:
        content = raw(name, symbol=f'AAAA {name[0].upper()}')
        with closing(InstructionLedger.open(path, ACCOUNT)) as ledger:
            event = ledger.decide_opening(
                read_instruction(content), limits, START, offered=True
            )
        return event.kind if event else None

    with ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(claim, names))

    assert sorted(filter(None, results)) == [Kind.CLAIMED] * 2 + [Kind.SKIPPED] * 4
