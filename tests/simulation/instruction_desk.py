"""Run the `instructions` command against a simulated IB with a clock and fills to order."""

import json
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from typing import TYPE_CHECKING, Any, Never, override
from unittest.mock import patch

from quant_trading.broker.port import (
    BrokerExecution,
    BrokerOrder,
    PortClosedError,
)
from quant_trading.instruction_broker.port import (
    Execution,
    InstructionBroker,
    OrderEvent,
    Reply,
    Request,
    Stock,
    WorkingOrder,
)
from quant_trading.instructions import command
from quant_trading.instructions.command import make_pass, set_switch
from quant_trading.instructions.config import InstructionConfig, load_config
from quant_trading.instructions.files import EASTERN
from quant_trading.instructions.run import Tools
from quant_trading.instructions.store import (
    InstructionLedger,
    Purpose,
    Switch,
)
from quant_trading.orders.planning import Side
from quant_trading.run.cli import main
from tests.simulation.instruction_broker import SimulatedInstructions, listed, whole
from tests.simulation.instructions import ACCOUNT, CONFIG, SYMBOL, symbol, write

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from quant_trading.instructions.records import Kind, OrderRecord

STOCKS = [
    Stock(name, 'NYSE', 'USD', 900 + number)
    for number, name in enumerate([SYMBOL, *(symbol(n) for n in range(12))])
]


class Crash(BaseException):
    """The process ends here. Nothing in the program may catch it."""


class Market(SimulatedInstructions):
    """The simulated IB with fills, and an end of the process around a send."""

    def __init__(self) -> None:
        """Start with an empty account."""
        super().__init__(STOCKS, client_id=41)
        self.port = ''
        self.sessions = 0
        self.crash = ''
        """`before` or `after` the next order reaches IB."""
        self.numbers = 0
        self.truth: dict[str, int] = {}
        """The shares each order filled, whatever the program is told."""
        self.before_guard: Callable[[], None] = lambda: None
        """Runs after the account check of an order and before its last look."""
        self.late: list[OrderEvent] = []
        """Messages that follow the first answer to the next order."""

    @override
    def place(
        self,
        request: Request,
        *,
        wait_seconds: float | None = None,
        guard: Callable[[int], None] | None = None,
    ) -> Reply:
        """Take an order, unless the process ends around it."""
        crash, self.crash = self.crash, ''
        if crash == 'before':
            raise Crash
        self.before_guard()
        reply = super().place(request, wait_seconds=wait_seconds, guard=guard)
        self.pending += self.late
        self.late = []
        if crash == 'after':
            raise Crash
        return reply

    def row(self, ref: str) -> WorkingOrder:
        """Return the working order with a reference."""
        return next(row for row in self.working if row.order_ref == ref)

    @property
    def refs(self) -> list[str]:
        """Return the references of the orders that can trade, shown or not."""
        return [row.order_ref for row in self.working]

    def fill(
        self,
        ref: str,
        at: datetime,
        shares: int | None = None,
        *,
        price: str = '50',
        told: bool = True,
        moved: bool = True,
    ) -> None:
        """Fill shares of a working order, all of them by default.

        `told` False keeps the execution back, `moved` False the position.
        """
        working = self.row(ref)
        order = whole(working)
        done = order.filled_quantity or 0
        shares = order.quantity - done if shares is None else shares
        self.numbers += 1
        self.truth[ref] = self.truth.get(ref, 0) + shares
        if told:
            execution = BrokerExecution(
                f'0000.{self.numbers:04}.01',
                ref,
                order.perm_id,
                order.order_id,
                order.client_id,
                order.contract_id,
                order.side,
                shares,
                done + shares,
                Decimal(price),
                at,
            )
            self.fills.append(Execution(execution, Decimal('1.00'), 'USD'))
        if moved:
            sign = 1 if order.side is Side.BUY else -1
            held = self.holdings.get(order.contract_id, 0) + sign * shares
            self.holdings[order.contract_id] = held
        self.working.remove(working)
        after = replace(order, filled_quantity=done + shares)
        if done + shares == order.quantity:
            self.completed.append(replace(after, status='Filled'))
        else:
            self.working.append(replace(working, order=after))

    def end(self, ref: str, status: str = 'Cancelled') -> None:
        """Take a working order off the list, as IB does."""
        working = self.row(ref)
        self.working.remove(working)
        self.completed.append(replace(whole(working), status=status))

    def lose(self, ref: str) -> None:
        """Show an order in no list any more, although it can still trade."""
        self.row(ref)
        self.hidden.add(ref)

    def hold(self, ref: str, why: str = 'locate') -> None:
        """Keep a working order back."""
        working = self.row(ref)
        self.working.remove(working)
        self.working.append(replace(working, why_held=why))

    def change(self, ref: str, **fields: Any) -> None:
        """Let IB's list show an order with other values."""
        working = self.row(ref)
        self.working.remove(working)
        self.working.append(replace(working, order=replace(whole(working), **fields)))

    def alter(self, ref: str, **fields: Any) -> None:
        """Change what IB's list says beside the order itself."""
        working = self.row(ref)
        self.working.remove(working)
        self.working.append(replace(working, **fields))

    def foreign(self, contract: int, ref: str = 'by hand', **fields: Any) -> None:
        """List an order that somebody else placed."""
        self.numbers += 1
        order = BrokerOrder(
            ref,
            7000 + self.numbers,
            3,
            99,
            contract,
            Side.BUY,
            10,
            'MOC',
            'DAY',
            'Submitted',
            0,
        )
        self.working.append(listed(replace(order, **fields)))

    def next_day(self) -> None:
        """Forget the executions and completed orders of the day, as IB's API does."""
        self.fills.clear()
        self.completed.clear()


def at(text: str) -> datetime:
    """Return a time in New York, such as `2026-03-03 09:05`."""
    return datetime.fromisoformat(text).replace(tzinfo=EASTERN)


class Desk:
    """A folder with a configuration, a simulated IB and a clock the test sets."""

    def __init__(self, folder: Path, config: str = CONFIG) -> None:
        """Write the configuration; there is no ledger yet."""
        self.folder = folder
        self.file = folder / 'instructions.toml'
        self.file.write_text(config, encoding='utf-8')
        (folder / 'inbox').mkdir()
        (folder / 'lists').mkdir()
        self.config: InstructionConfig = load_config(self.file)
        self.market = Market()
        self.now = at('2026-03-03 08:00')
        self.lines: list[str] = []
        self.market.clock = lambda: self.now

    @contextmanager
    def _open(self, config: InstructionConfig) -> Generator[InstructionBroker]:
        assert config.account == ACCOUNT
        if self.market.port:
            message = 'cannot connect to IB'
            raise PortClosedError(message, self.market.port)
        self.market.sessions += 1
        self.market.reconnect()
        yield self.market

    @property
    def tools(self) -> Tools:
        """Return what a pass works with."""
        return Tools(self._open, lambda: self.now, self.lines.append)

    def begin(self) -> None:
        """Make the first run, with nothing to do."""
        status, line = make_pass(self.config, self.tools, first_run=True)
        assert status == 0, line

    def run(self, when: str | datetime | None = None) -> list[str]:
        """Make a pass at a time and return its alarms."""
        if when is not None:
            self.now = at(when) if isinstance(when, str) else when
        self.lines.clear()
        status, line = make_pass(self.config, self.tools)
        alarms: list[str] = self.beat['alarm']
        assert status == bool(alarms), line
        return alarms

    def switch(self, state: Switch, when: str) -> list[str]:
        """Set a switch as a person does, and return the alarms of its pass."""
        self.now = at(when)
        set_switch(self.config, state, 'a test', self.tools)
        alarms: list[str] = self.beat['alarm']
        return alarms

    def ask(self, *options: str, when: str | None = None) -> tuple[int, str]:
        """Give the options a person gives, through the command line."""
        if when is not None:
            self.now = at(when)
        shown = StringIO()
        self.lines.clear()
        with patch.object(command, '_now', lambda: self.now):
            status = main(
                ['instructions', '--config', str(self.file), *options],
                never,
                never,
                stdin=StringIO(),
                stdout=shown,
                open_broker=self._open,
            )
        self.lines += shown.getvalue().splitlines()
        return status, self.lines[-1]

    @property
    def beat(self) -> dict[str, Any]:
        """Return the heartbeat."""
        return json.loads(self.config.heartbeat.read_text(encoding='utf-8'))

    @property
    def wrong(self) -> set[str]:
        """Return the kinds of what the heartbeat calls wrong."""
        assert self.beat['status'] == bool(self.beat['issues'])
        return {issue['kind'] for issue in self.beat['issues']}

    @property
    def results(self) -> dict[str, dict[str, Any]]:
        """Return the results by instruction."""
        lines = self.config.results.read_text(encoding='utf-8').splitlines()
        return {row['id']: row for row in map(json.loads, filter(None, lines))}

    @contextmanager
    def ledger(self) -> Generator[InstructionLedger]:
        """Open the ledger for sending."""
        with closing(
            InstructionLedger.open(
                self.config.ledger, ACCOUNT, Purpose.SEND, create=False
            )
        ) as ledger:
            yield ledger

    def kinds(self, name: str = 'a1') -> list[Kind]:
        """Return the kinds of an instruction's events."""
        with self.ledger() as ledger:
            return [event.kind for event in ledger.events(name)]

    def orders(self, name: str = 'a1') -> list[OrderRecord]:
        """Return an instruction's orders."""
        with self.ledger() as ledger:
            return ledger.orders(name)

    def lend(self, when: str | datetime, shares: int = 1_000, **more: Any) -> None:
        """Write the borrow list and an empty restricted list."""
        generated = (at(when) if isinstance(when, str) else when).isoformat()
        rows: list[dict[str, Any]] = [
            {'symbol': stock.symbol, 'shares': shares, 'fee_rate': '3.6'} | more
            for stock in STOCKS
        ]
        self.write_list(self.config.borrow_list, generated, rows)
        self.write_list(self.config.restricted_list, generated, [])

    @staticmethod
    def write_list(path: Path, generated: str, rows: list[dict[str, Any]]) -> None:
        """Write one of the two lists."""
        values: dict[str, Any] = {'schema': 1, 'generated': generated, 'rows': rows}
        path.write_text(json.dumps(values), encoding='utf-8')


AUCTIONS = {'open': ('09:00:00', '09:20:00'), 'close': ('09:45:00', '15:30:00')}


def order_pair(
    side: str = 'buy',
    opening: str = 'open',
    closing_: str = 'close',
    first: str = '2026-03-03',
    last: str = '2026-03-05',
) -> dict[str, Any]:
    """Return an instruction's two orders, for either side and any auctions."""

    def moment(day: str, auction: str, end: int) -> str:
        return at(f'{day} {AUCTIONS[auction][end]}').isoformat()

    return {
        'open': {
            'side': side,
            'session': first,
            'auction': opening,
            'not_before': moment(first, opening, 0),
            'send_by': moment(first, opening, 1),
        },
        'close': {
            'side': 'sell' if side == 'buy' else 'buy',
            'session': last,
            'auction': closing_,
            'send_by': moment(last, closing_, 1),
        },
    }


def give(desk: Desk, name: str = 'a1', **changes: Any) -> Path:
    """Put an instruction into the folder."""
    return write(desk.folder, name, **changes)


def never(*_: object, **__: object) -> Never:
    """Fail when something is called that must not be."""
    message = 'this must not be called'
    raise AssertionError(message)


OPENING, CLOSING = 'pi-a1-o', 'pi-a1-c'
"""The references of the two orders of the instruction `a1`."""


def opened(desk: Desk, side: str = 'buy', closing_: str = 'close', **more: Any) -> None:
    """Open ten shares at the open of 2026-03-03, to be closed that day."""
    last = '2026-03-03' if closing_ == 'close' else '2026-03-05'
    give(desk, **order_pair(side, closing_=closing_, last=last), **more)
    desk.lend('2026-03-03 09:00')
    assert desk.run('2026-03-03 09:05') == []
    desk.market.fill(OPENING, at('2026-03-03 09:30'))
    assert desk.run('2026-03-03 09:31') == []


def closing_out(desk: Desk, side: str = 'buy') -> None:
    """Open ten shares and have the closing order at IB, verified."""
    opened(desk, side)
    assert desk.run('2026-03-03 09:41') == []
    assert desk.market.refs == [CLOSING]


def stays_wrong(desk: Desk, *kinds: str, sent: int) -> None:
    """Check that an alarm outlives the day, and that no order follows by itself."""
    assert set(kinds) <= desk.wrong, desk.wrong
    begun = desk.now
    desk.run(begun + timedelta(minutes=1))
    assert desk.wrong
    for moment in ('2026-03-03 23:30', '2026-03-04 10:00', '2026-03-05 15:45'):
        if at(moment) > begun:
            desk.run(moment)
            assert desk.wrong, moment
    assert len(desk.market.sent) == sent
