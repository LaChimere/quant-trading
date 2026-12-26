"""The instructions' own ledger: rows are only added, and an opening is claimed once."""

import hashlib
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from quant_trading.common.records import Fill
from quant_trading.instruction_broker.port import Timing
from quant_trading.instructions.files import Instruction, read_instruction
from quant_trading.instructions.limits import Limits
from quant_trading.instructions.records import (
    Commission,
    Issue,
    Kind,
    NewOrder,
    OrderRecord,
    Role,
    Step,
    Why,
)
from quant_trading.instructions.store import (
    ClockWentBackError,
    InstructionLedger,
    InstructionLedgerError,
    MissingLedgerError,
    Offer,
    Purpose,
    Switch,
)
from quant_trading.ledger.store import Ledger
from quant_trading.orders.planning import Side
from tests.simulation.instructions import ACCOUNT, raw, symbol

LIMITS = Limits(per_order=Decimal(1000), total=Decimal(2500), positions=3)
START = datetime(2026, 3, 3, 14, tzinfo=UTC)
"""The good file's `not_before`; its `send_by` is 20 minutes later."""
SEND_BY = START + timedelta(minutes=20)
SECOND = timedelta(seconds=1)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """Return where the ledger is kept."""
    return tmp_path / 'instructions.sqlite'


def fill(key: str, ref: str = 'pi-a1-o', shares: int = 10, price: str = '50') -> Fill:
    """Return an execution of an order."""
    return Fill(key, ref, 901, shares, Decimal(price), START, 'api')


def add(ledger: InstructionLedger, name: str = 'a1') -> Instruction:
    """Record an instruction in a stock of its own."""
    content = raw(name, symbol=symbol(ord(name[0]) - ord('a')))
    instruction = read_instruction(content)
    assert ledger.offer(instruction, content, START - SECOND) is Offer.NEW
    return instruction


def kinds(ledger: InstructionLedger, name: str = 'a1') -> list[Kind]:
    """Return the kinds of an instruction's events."""
    return [event.kind for event in ledger.events(name)]


def test_a_ledger_keeps_its_rows_and_its_account(path: Path):
    """What was recorded is there after a restart, and for no other account."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        instruction = add(ledger)

    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        assert ledger.undecided() == [instruction]
    with pytest.raises(InstructionLedgerError, match='another account') as refusal:
        InstructionLedger.open(path, 'DU1111111', Purpose.DRY_RUN)
    assert ACCOUNT not in str(refusal.value)


def test_a_ledger_serves_one_purpose(path: Path):
    """What a dry run claimed never counts as sent, whatever the file is called."""
    InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN).close()
    before = path.read_bytes()

    with pytest.raises(InstructionLedgerError, match='dry run, not send'):
        InstructionLedger.open(path, ACCOUNT, Purpose.SEND)

    assert path.read_bytes() == before


def test_an_empty_file_is_not_a_new_ledger(path: Path):
    """The claims it held are gone, so starting afresh could repeat them."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True)
    path.write_bytes(b'')

    with pytest.raises(InstructionLedgerError, match='restore it from a backup'):
        InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)

    assert path.read_bytes() == b''


def test_creating_a_ledger_touches_no_other_file(path: Path):
    """Whatever their names, files beside it belong to somebody else."""
    others = {
        path.with_name(name): name.encode()
        for name in (
            f'.{path.name}.new',
            f'.{path.name}.new-journal',
            f'{path.name}.new',
            '.new-ledger-',
        )
    }
    for file, content in others.items():
        file.write_bytes(content)

    InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN).close()

    assert {file: file.read_bytes() for file in others} == others
    assert set(path.parent.iterdir()) == {path, *others}


CRASH = """
import os, sys
from pathlib import Path
from quant_trading.instructions.store import InstructionLedger, Purpose
Path.hardlink_to = lambda *_: os._exit(17)
InstructionLedger.open(Path(sys.argv[1]), sys.argv[2], Purpose.DRY_RUN)
"""


def test_a_creation_that_was_cut_short_is_begun_again(path: Path):
    """A process that ends before the ledger has its name leaves only its own folder."""
    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, '-c', CRASH, str(path), ACCOUNT], check=False
    )
    (left,) = path.parent.iterdir()

    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        add(ledger)

    assert done.returncode == 17
    assert set(path.parent.iterdir()) == {path, left}


def test_a_ledger_that_appears_during_the_creation_is_not_replaced(
    path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Another process was faster; its file stays, and nothing else is left."""
    link = Path.hardlink_to

    def appear_first(self: Path, target: Path) -> None:
        self.write_bytes(b'from another process')
        link(self, target)

    monkeypatch.setattr(Path, 'hardlink_to', appear_first)

    with pytest.raises(FileExistsError):
        InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)

    assert path.read_bytes() == b'from another process'
    assert list(path.parent.iterdir()) == [path]


def test_another_file_is_refused_and_not_changed(path: Path):
    """The rule's ledger, given by mistake."""
    Ledger.create(path).close()
    before = path.read_bytes()

    with pytest.raises(InstructionLedgerError, match='not a ledger of instructions'):
        InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)

    assert path.read_bytes() == before


TABLES = (
    'ledger',
    'clock',
    'switch',
    'issue',
    'said',
    'instruction',
    'event',
    'sent',
    'permanent',
    'step',
    'fill',
    'commission',
    'refusal',
)
OPENING = NewOrder('pi-a1-o', Role.OPEN, Side.BUY, 10, Timing.OPEN, 901, 41, 5)
"""The opening order of the good file."""
CLOSING = NewOrder('pi-a1-c', Role.CLOSE, Side.SELL, 10, Timing.CLOSE, 901, 41, 6)


def rows(path: Path) -> dict[str, list[object]]:
    """Return every row of every table, read by a connection of its own."""
    with closing(sqlite3.connect(path)) as db:
        return {
            table: db.execute(f'SELECT * FROM {table}').fetchall()  # noqa: S608 - names below
            for table in TABLES
        }


@pytest.mark.parametrize(
    'statement',
    [
        *(f'DELETE FROM {name}' for name in TABLES),  # noqa: S608 - names above
        "UPDATE switch SET state = 'off'",
        "UPDATE said SET reason = ''",
        'UPDATE permanent SET perm_id = 2',
        'UPDATE issue SET open = 0',
        "INSERT {how} INTO issue VALUES (1, '', 'k', '', 0, 0)",
        'UPDATE sent SET shares = 1',
        "UPDATE step SET kind = 'ended'",
        'UPDATE fill SET shares = 1',
        "UPDATE commission SET amount = '0'",
        'UPDATE clock SET era = 2',
        "UPDATE clock SET reason = 'x'",
        "INSERT {how} INTO clock VALUES (0, '2027', '')",
        "INSERT {how} INTO switch VALUES (1, '', 'off', '')",
        "INSERT {how} INTO said VALUES (1, '', '', '', '')",
        "INSERT {how} INTO sent VALUES ('pi-b1-o', 'b1', 'person', 'buy', 1, 'day', 1, 1, 1, '')",
        "INSERT {how} INTO sent VALUES ('other', 'b1', 'open', 'buy', 1, 'day', 1, 1, 1, '')",
        "INSERT {how} INTO sent VALUES ('other', 'b1', 'close', 'buy', 1, 'day', 1, 1, 1, '')",
        "INSERT {how} INTO permanent VALUES ('pi-b1-o', 8)",
        "INSERT {how} INTO permanent VALUES ('pi-b1-c', 7)",
        "INSERT {how} INTO step VALUES (1, 'pi-b1-o', '', 'ended', 0, '')",
        "INSERT {how} INTO fill VALUES ('x.01', 'pi-b1-o', 1, '1', '')",
        "INSERT {how} INTO commission VALUES ('x.01', '0', 'USD')",
        "UPDATE ledger SET purpose = 'send'",
        "UPDATE instruction SET content = ''",
        "UPDATE event SET kind = 'claimed'",
        "UPDATE refusal SET reason = ''",
        "UPDATE clock SET latest = '2026-03-03T13:00:00.000000+00:00'",
        "INSERT {how} INTO ledger VALUES ('DU0000000', 'send')",
        "INSERT {how} INTO ledger VALUES ('DU1111111', 'send')",
        "INSERT {how} INTO clock VALUES (1, '2026-03-03T13:00:00.000000+00:00', '')",
        "INSERT {how} INTO instruction VALUES ('a1', '', '', '')",
        "INSERT {how} INTO refusal VALUES ('b.json', '{digest}', '', '')",
        "INSERT {how} INTO event VALUES (1, 'b1', '', 'changed', '')",
        "INSERT {how} INTO event VALUES (NULL, 'a1', '', 'claimed', '')",
        "INSERT {how} INTO event VALUES (NULL, 'a1', '', 'skipped', '')",
        "INSERT {how} INTO event VALUES (NULL, 'b1', '', 'finished', '')",
        "INSERT {how} INTO event VALUES (-1, 'a1', '', 'changed', '')",
    ],
)
@pytest.mark.parametrize('how', ['', 'OR REPLACE'])
def test_the_file_refuses_to_change_remove_or_replace_a_row(
    path: Path, statement: str, how: str
):
    """Also for another program's connection, which has SQLite's own settings."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        first, second = add(ledger), add(ledger, 'b1')
        ledger.refuse('b.json', b'', 'why', START)
        order = replace(OPENING, order_ref='pi-b1-o')
        ledger.decide_opening(second, LIMITS, START, offered=True, order=order)
        closing_order = replace(CLOSING, order_ref='pi-b1-c')
        assert not ledger.add_closing('b1', closing_order, START, lambda _: '')
        ledger.name('pi-b1-o', 7)
        ledger.learn(ledger.orders('b1')[0], Step.LISTED, START)
        ledger.add_fill(fill('x.01', 'pi-b1-o'), Commission(Decimal(1), 'USD'))
        ledger.set_switch(Switch.HALT, 'why', START)
        ledger.say('close', 'b1', 'why', START)
        ledger.raise_issue('k', START, 'look')
        ledger.finish('b1', 'done', START)
        ledger.decide_opening(first, LIMITS, SEND_BY, offered=True)
    before = rows(path)
    digest = hashlib.sha256(b'').hexdigest()

    with (
        closing(sqlite3.connect(path, isolation_level=None)) as db,
        pytest.raises(sqlite3.IntegrityError),
    ):
        db.execute(statement.replace('{how}', how).replace('{digest}', digest))

    assert rows(path) == before
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        assert kinds(ledger) == [Kind.EXPIRED]
        assert ledger.unfinished() == []


def test_content_is_recorded_once_and_a_change_never_taken_over(path: Path):
    """Each new content leaves one event, however often it is seen."""
    first, second = raw(), raw(shares=11)
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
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
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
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
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, now, offered=True)

        assert kinds(ledger) == expected


def test_an_opening_is_decided_once(path: Path):
    """Neither a second look nor a restart claims it again, finished or not."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        instruction = add(ledger)
        event = ledger.decide_opening(instruction, LIMITS, START, offered=True)
        assert event is not None
        assert event.kind is Kind.CLAIMED
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        assert ledger.unfinished() == [instruction]

    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        assert ledger.undecided() == []
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        ledger.finish('a1', 'done', START)
        assert ledger.unfinished() == []
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None
        assert kinds(ledger) == [Kind.CLAIMED, Kind.FINISHED]


def test_an_opening_whose_file_is_gone_waits_and_expires(path: Path):
    """Taking the file away withdraws an opening order that was not sent."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        instruction = add(ledger)
        assert ledger.decide_opening(instruction, LIMITS, START, offered=False) is None
        ledger.decide_opening(instruction, LIMITS, SEND_BY, offered=False)

        assert kinds(ledger) == [Kind.EXPIRED]


def test_a_skipped_opening_stays_skipped(path: Path):
    """Also when there would be room for it later."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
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


def test_a_clock_that_went_back_decides_nothing_in_a_later_process(path: Path):
    """A new instruction is not claimed at a time the ledger has seen pass."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, SEND_BY + SECOND, offered=True)
        assert kinds(ledger) == [Kind.EXPIRED]

    back = SEND_BY - SECOND
    content = raw('b1', symbol=symbol(1))
    instruction = read_instruction(content)
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        with pytest.raises(ClockWentBackError, match='before 2026-03-03 09:20:01 EST'):
            ledger.observe(back)
        with pytest.raises(ClockWentBackError):
            ledger.offer(instruction, content, back)
        ledger.offer(instruction, content, SEND_BY + SECOND)
        with pytest.raises(ClockWentBackError):
            ledger.decide_opening(instruction, LIMITS, back, offered=True)
        assert kinds(ledger, 'b1') == []

        ledger.decide_opening(instruction, LIMITS, SEND_BY + SECOND, offered=True)
        assert kinds(ledger, 'b1') == [Kind.EXPIRED]


def test_only_a_claimed_instruction_can_be_finished(path: Path):
    """Nothing was opened otherwise."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        add(ledger)

        with pytest.raises(InstructionLedgerError, match='was not claimed'):
            ledger.finish('a1', 'done', START)


def test_a_time_without_a_zone_is_refused(path: Path):
    """Nothing is recorded with it."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        with pytest.raises(ValueError, match='time zone'):
            ledger.refuse('b.json', b'', 'why', START.replace(tzinfo=None))

        assert ledger.refuse('b.json', b'', 'why', START)


def test_claims_made_at_the_same_time_stay_within_the_limits(path: Path):
    """The limits are read and the claim written in one step."""
    names = ['a1', 'b1', 'c1', 'd1', 'e1', 'f1']
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
        for name in names:
            add(ledger, name)
    limits = Limits(Decimal(1000), Decimal(100_000), 2)

    def claim(name: str) -> Kind | None:
        content = raw(name, symbol=symbol(ord(name[0]) - ord('a')))
        with closing(InstructionLedger.open(path, ACCOUNT, Purpose.DRY_RUN)) as ledger:
            event = ledger.decide_opening(
                read_instruction(content), limits, START, offered=True
            )
        return event.kind if event else None

    with ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(claim, names))

    assert sorted(filter(None, results)) == [Kind.CLAIMED] * 2 + [Kind.SKIPPED] * 4


def test_a_missing_ledger_is_created_only_when_asked(path: Path):
    """The message says what to do first."""
    with pytest.raises(MissingLedgerError, match='--first-run'):
        InstructionLedger.open(path, ACCOUNT, Purpose.SEND, create=False)
    assert not path.exists()

    InstructionLedger.open(path, ACCOUNT, Purpose.SEND).close()
    InstructionLedger.open(path, ACCOUNT, Purpose.SEND, create=False).close()


def test_the_opening_order_is_stored_with_its_claim(path: Path):
    """A claim without its order would leave a sent order unknown."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        instruction = add(ledger)
        event = ledger.decide_opening(
            instruction, LIMITS, SEND_BY - SECOND, offered=True, order=OPENING
        )

        assert event is not None
        (order,) = ledger.orders('a1')
        assert (order.order, order.at) == (OPENING, SEND_BY - SECOND)


def test_a_switch_stops_a_decision_that_is_under_way(path: Path):
    """A person sets it while another process goes through the files."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        instruction = add(ledger)
        with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as person:
            person.set_switch(Switch.HALT, 'why', START)
        assert ledger.decide_opening(instruction, LIMITS, START, offered=True) is None

        ledger.set_switch(Switch.OFF, 'why', START)
        event = ledger.decide_opening(instruction, LIMITS, START, offered=True)
        assert event is not None


def learned(path: Path, *facts: tuple[Step, int | None, str]) -> OrderRecord:
    """Return the good file's opening order after these facts."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True, order=OPENING)
        for number, (kind, shares, note) in enumerate(facts):
            order = ledger.orders('a1')[0]
            if kind is Step.CANCEL:
                # Stands for an execution here.
                ledger.add_fill(fill(f'x{number}.01', shares=shares or 0), None)
            else:
                ledger.learn(order, kind, START, shares=shares, note=note)
        return ledger.orders('a1')[0]


ENDED, FILLED = (Step.ENDED, 4, 'Cancelled'), (Step.ENDED, 10, 'Filled')
TRADED = (Step.CANCEL, 4, '')
LISTED = (Step.LISTED, None, '')


@pytest.mark.parametrize(
    ('facts', 'proven', 'contradicted', 'confirmed', 'possible'),
    [
        ([], None, False, 0, 0),
        ([LISTED], None, False, 0, 0),
        ([(Step.MISSING, None, '')], None, False, 0, 0),
        ([(Step.CANCEL, 10, '')], None, False, 10, 10),
        ([(Step.ENDED, 0, 'Cancelled')], 0, False, 0, 0),
        ([ENDED], 4, False, 4, 4),
        ([ENDED, TRADED], 4, False, 4, 4),
        ([FILLED], 10, False, 10, 10),
        ([(Step.ENDED, None, 'Cancelled')], None, False, 0, 0),
        ([(Step.ENDED, None, 'Cancelled'), TRADED], None, False, 4, 4),
        ([(Step.ENDED, None, 'Filled')], None, False, 0, 0),
        ([(Step.ENDED, None, 'Filled'), (Step.CANCEL, 10, '')], 10, False, 10, 10),
        ([(Step.ENDED, None, 'Cancelled'), ENDED], 4, False, 4, 4),
        ([FILLED, TRADED], None, False, 4, 10),
        ([(Step.COUNTED, 3, ''), LISTED], None, False, 3, 3),
        ([ENDED, (Step.CANCEL, 5, '')], None, True, 4, 5),
        ([ENDED, FILLED], None, True, 4, 10),
        ([(Step.ENDED, 11, 'Cancelled')], None, True, 11, 11),
        ([(Step.ENDED, 9, 'Filled')], None, True, 9, 9),
        ([(Step.COUNTED, 5, ''), ENDED], None, True, 4, 5),
        ([ENDED, LISTED], None, True, 4, 4),
        ([LISTED, ENDED], 4, False, 4, 4),
    ],
)
def test_only_records_that_agree_prove_what_an_order_filled(
    path: Path,
    facts: list[tuple[Step, int | None, str]],
    proven: int | None,
    contradicted: bool,  # noqa: FBT001 - one table row
    confirmed: int,
    possible: int,
):
    """IB calls it over and gives a count, and nothing else speaks against it."""
    order = learned(path, *facts)

    assert (order.proven, order.contradicted) == (proven, contradicted)
    assert (order.confirmed, order.possible) == (confirmed, possible)


def test_a_fact_is_recorded_once(path: Path):
    """A pass a minute would otherwise fill the ledger. A cancel counts each time."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True, order=OPENING)
        news = [
            ledger.learn(ledger.orders('a1')[0], kind, START, shares=shares)
            for kind, shares in (
                (Step.LISTED, None),
                (Step.LISTED, None),
                (Step.HELD, None),
                (Step.LISTED, None),
                (Step.COUNTED, 3),
                (Step.COUNTED, 3),
                (Step.CANCEL, None),
                (Step.CANCEL, None),
                (Step.ENDED, 3),
                (Step.ENDED, 3),
                (Step.LISTED, None),
            )
        ]
        assert news == [
            True, False, True, True, True, False, True, True, True, False, True
        ]  # fmt: skip


def test_fills_count_once(path: Path):
    """The same execution with other contents is refused."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True, order=OPENING)
        news = [ledger.add_fill(fill('x.01', shares=4), None) for _ in range(2)]
        assert news == [True, False]
        ledger.add_fill(fill('x.02', shares=4, price='49'), None)
        (order,) = ledger.orders('a1')
        assert order.executed == 4
        assert ledger.commissions(order) == [None]

        with pytest.raises(InstructionLedgerError, match='reported twice'):
            ledger.add_fill(fill('x.01', shares=5), None)


def test_a_closing_order_is_written_in_its_last_check(path: Path):
    """A refusal leaves nothing behind, and a clock that went back refuses as well."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True, order=OPENING)
        assert ledger.add_closing('a1', CLOSING, START, lambda _: 'no') == 'no'
        with pytest.raises(ClockWentBackError):
            ledger.add_closing('a1', CLOSING, START - SECOND, lambda _: '')
        assert len(ledger.orders('a1')) == 1
        assert ledger.add_closing('a1', CLOSING, START, lambda _: '') == ''
        assert ledger.reasons('a1') == []

        again = replace(CLOSING, order_ref='pi-a1-d')
        with pytest.raises(sqlite3.IntegrityError):
            ledger.add_closing('a1', again, START, lambda _: '')
        for number in (1, 2):
            person = replace(CLOSING, order_ref=f'pi-a1-p{number}', role=Role.PERSON)
            assert ledger.add_closing('a1', person, START, lambda _: '') == ''
        assert ledger.reasons('a1') == [Why.BY_PERSON]


def test_an_instruction_left_to_a_person_ends_only_when_finished(path: Path):
    """After the end something new can bring it back."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.decide_opening(add(ledger), LIMITS, START, offered=True, order=OPENING)
        ledger.leave('a1', Why.NOT_SENT, START)
        ledger.leave('a1', Why.NOT_SENT, START)
        ledger.leave('a1', Why.CONTRADICTION, START)
        assert ledger.reasons('a1') == [Why.NOT_SENT, Why.CONTRADICTION]
        ledger.finish('a1', 'by a person', START)
        assert (ledger.reasons('a1'), ledger.unfinished()) == ([], [])
        with pytest.raises(sqlite3.IntegrityError):
            ledger.finish('a1', 'by a person', START)
        ledger.leave('a1', Why.LATE_RECORD, START)
        assert ledger.reasons('a1') == [Why.LATE_RECORD]
        assert len(ledger.unfinished()) == 1
        ledger.finish('a1', 'by a person', START)
        assert ledger.unfinished() == []


def test_an_issue_stays_until_it_is_cleared(path: Path):
    """It keeps the time since when it is wrong."""
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        assert not ledger.was_raised('x')
        ledger.raise_issue('x', START, 'ten')
        ledger.raise_issue('x', START + SECOND, 'nine')
        assert ledger.issues() == {'x': Issue(START, 'ten', for_person=False)}
        ledger.clear_issue('x', START + 3 * SECOND)
        ledger.clear_issue('x', START + 4 * SECOND)
        assert ledger.was_raised('x')
        ledger.raise_issue('x', START + 5 * SECOND, for_person=True)

        assert ledger.issue_times('x') == [
            (START, START + 3 * SECOND),
            (START + 5 * SECOND, None),
        ]
        assert ledger.raised_since(START + SECOND) == [(START + 5 * SECOND, 'x')]


def test_a_new_count_of_the_clock_keeps_the_former_one(path: Path):
    """It needs a clock that is behind, and moves forward from there."""
    ahead = START + timedelta(days=30)
    with closing(InstructionLedger.open(path, ACCOUNT, Purpose.SEND)) as ledger:
        ledger.observe(ahead)
        with pytest.raises(InstructionLedgerError, match='not behind'):
            ledger.reset_clock(ahead, 'why')

        assert ledger.reset_clock(START, 'it ran ahead') == ahead
        ledger.observe(START)
        with pytest.raises(ClockWentBackError):
            ledger.observe(START - SECOND)
    assert len(rows(path)['clock']) == 2
