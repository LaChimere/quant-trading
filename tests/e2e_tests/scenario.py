"""Set a scene for the end-to-end tests and run the command in it as a process."""

import json
import os
import subprocess
import sys
import threading
import time as time_module
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from quant_trading.broker.port import AccountSummary
from quant_trading.data.snapshots import Bar, Series
from quant_trading.ledger.reconcile import ledger_positions
from quant_trading.ledger.store import Adjustment, AdjustmentSource, Ledger
from quant_trading.orders.states import BatchState
from quant_trading.run.schedule import exchange_sessions
from tests.e2e_tests.sim import (
    CLOCK,
    CONTROL,
    IB_STATE,
    PAUSED,
    RESUME,
    SEVERAL_TARGETS,
    YAHOO,
    sent_orders,
)
from tests.simulation.broker import (
    START_NODE,
    STOP_NODE,
    HoursText,
    SimulatedIb,
    load,
    save,
)

ROOT = Path(__file__).resolve().parents[2]
ET = ZoneInfo('America/New_York')
ACCOUNT = 'DU0000001'
SPY = 756733
QQQ = 320227571
SYMBOLS = {SPY: 'SPY', QQQ: 'QQQ'}
CUTOFF_LEAD = timedelta(minutes=2)
FIRST_BAR = date(2026, 9, 1)
WINDOW = 5
CASH = Decimal('50000.00')
WAIT_SECONDS = 120
HOURS = HoursText(
    'US/Eastern',
    '20261205:CLOSED;20261206:CLOSED;20261207:0930-20261207:1600;'
    '20261208:0930-20261208:1600;20261209:0930-20261209:1600;'
    '20261210:0930-20261210:1600;20261211:0930-20261211:1600;'
    '20261212:CLOSED;20261213:CLOSED;20261214:0930-20261214:1600;'
    '20261215:0930-20261215:1600',
    '20261207:0400-20261207:2000;20261214:0400-20261214:2000',
)

CONFIG = """\
version = 1
mode = "paper"

[account]
id = "{account}"
label = "paper"

[gateway]
host = "127.0.0.1"
port = 4002
client_id = 17
connect_seconds = 5
request_seconds = 5

[paths]
ledger = "state/ledger.sqlite"
locks = "state/locks"
snapshots = "state/snapshots"
reports = "state/reports"

[[instruments]]
contract_id = {spy}
yahoo_symbol = "SPY"
nautilus_instrument = "SPY.ARCA"

[strategy]
id = "spy-ma"
contract_id = {spy}
window = {window}
frequency = "weekly"
order_type = "market"
time_in_force = "opening_auction"

[capital]
cap = "20000"

[limits]
per_order_cap = "25000"
precautionary_limit = "30000"
max_orders = 4
minimum_trade_value = "100"
cash_buffer_rate = "0.005"
manual_buy_cap = "2000"

[timing]
cutoff_lead_seconds = 120
send_margin_seconds = 30
acknowledgment_timeout_seconds = 10

[data]
history_years = 2
largest_daily_move = "0.2"
rescale_tolerance = "0.00001"
smallest_overlap = 5
largest_dividend_yield = "0.05"
price_tolerance = "0.001"

[flex]
period_days = 30
"""

SECOND_INSTRUMENT = f"""\
[[instruments]]
contract_id = {QQQ}
yahoo_symbol = "QQQ"
nautilus_instrument = "QQQ.NASDAQ"

"""


def eastern(day: date, clock: str) -> datetime:
    """Return a moment on a day, given as New York time."""
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=ET)


def falling_week(closes: dict[date, Decimal], last: date) -> dict[date, Decimal]:
    """Return the closes continued to `last` with sessions that each lose four dollars."""
    result = dict(closes)
    previous = max(closes)
    price = closes[previous]
    for session in exchange_sessions(previous, last)[1:]:
        price -= Decimal('4.00')
        result[session.day] = price
    return result


def rising(last: date, *, top: Decimal = Decimal('430.00')) -> dict[date, Decimal]:
    """Return closes that rise by half a dollar a session and end at `top`."""
    days = [session.day for session in exchange_sessions(FIRST_BAR, last)]
    return {
        day: top - (len(days) - 1 - index) * Decimal('0.50')
        for index, day in enumerate(days)
    }


@dataclass(frozen=True, slots=True)
class Ran:
    """How one run of the command ended."""

    status: int
    output: str

    @property
    def last_line(self) -> str:
        """Return the line that says how the run ended."""
        return self.output.strip().splitlines()[-1]


QUESTION_END = 'anything else rejects it: '
RESOLVE_QUESTION_END = 'anything else leaves it: '


class Scene:
    """One account's files: the simulated IB, the configuration and the ledger."""

    def __init__(self, folder: Path, *, second_instrument: bool = False) -> None:
        """Lay out a scene in an empty folder, with cash and no position."""
        self.folder = folder
        self.sim = folder / 'sim'
        self.sim.mkdir()
        self.config = folder / 'paper.toml'
        self.instruments: tuple[int, ...] = (SPY, QQQ) if second_instrument else (SPY,)
        text = CONFIG.format(account=ACCOUNT, spy=SPY, window=WINDOW)
        if second_instrument:
            text = text.replace('[strategy]', SECOND_INSTRUMENT + '[strategy]')
            (self.sim / SEVERAL_TARGETS).touch()
        self.config.write_text(text, encoding='utf-8')
        summary = AccountSummary('INDIVIDUAL', 'USD', CASH, CASH, None)
        hours: dict[int, HoursText] = dict.fromkeys(self.instruments, HOURS)
        save(SimulatedIb([ACCOUNT], summary, hours=hours), self.sim / IB_STATE)

    # The simulated outside.

    @property
    def ib(self) -> SimulatedIb:
        """Return the simulated IB's state as it is now."""
        return load(self.sim / IB_STATE)

    def change_ib(self, state: SimulatedIb) -> None:
        """Replace the simulated IB's state."""
        save(state, self.sim / IB_STATE)

    def set_clock(self, moment: datetime) -> None:
        """Set the time every later run reads."""
        (self.sim / CLOCK).write_text(moment.astimezone(UTC).isoformat())

    def set_closes(
        self,
        closes: dict[date, Decimal],
        *,
        adjusted: dict[date, Decimal] | None = None,
        yahoo: bool = True,
    ) -> None:
        """Give IB both series of every instrument, and yfinance the same closes."""
        state = self.ib
        for series, prices in (
            (Series.TRADES, closes),
            (Series.ADJUSTED_LAST, adjusted or closes),
        ):
            for contract_id in self.instruments:
                state.bars[contract_id, series] = [
                    Bar(day, close, close, close, close)
                    for day, close in prices.items()
                ]
        self.change_ib(state)
        answer: dict[str, object] = {
            SYMBOLS[contract_id]: {
                'closes': {
                    day.isoformat(): str(close) for day, close in closes.items()
                },
                'dividend_days': [],
                'split_factors': {},
            }
            for contract_id in self.instruments
        }
        (self.sim / YAHOO).write_text(json.dumps(answer if yahoo else {}))

    def control(self, **asked: object) -> None:
        """Say what the simulated outside does differently, until told otherwise.

        `start_fails` and `stop_fails` go into the simulated IB's own list
        of what fails; the rest is read by the test command (`command.py`)
        and by `ScenarioSubmitter`.
        """
        state = self.ib
        state.failing -= {START_NODE, STOP_NODE}
        state.failing |= {
            name
            for key, name in (('start_fails', START_NODE), ('stop_fails', STOP_NODE))
            if asked.pop(key, None)
        }
        self.change_ib(state)
        (self.sim / CONTROL).write_text(json.dumps(asked))

    # The program.

    def _command(self, *arguments: str) -> list[str]:
        return [
            sys.executable,
            '-m',
            'tests.e2e_tests.command',
            str(self.sim),
            *arguments,
            '--config',
            str(self.config),
        ]

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        """Start the command and leave it running, for a test that acts half-way."""
        environment = {**os.environ, 'PYTHONPATH': str(ROOT / 'src')}
        return subprocess.Popen(  # noqa: S603 - this interpreter and the test's own command
            self._command(*arguments),
            cwd=ROOT,
            env=environment,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def run(self, *arguments: str, answers: str = '') -> Ran:
        """Run the command to its end, typing `answers` when it asks."""
        process = self.start(*arguments or ('run',))
        output, _ = process.communicate(answers, timeout=WAIT_SECONDS)
        return Ran(process.returncode, output)

    def start_until_asked(self, *arguments: str) -> subprocess.Popen[str]:
        """Start a run and return once it waits for the owner's approval."""
        process = self.start(*arguments or ('run',))
        assert process.stdout is not None
        watchdog = threading.Timer(WAIT_SECONDS, process.kill)
        watchdog.start()
        try:
            # The question ends without a newline, so it is read by character.
            shown = ''
            while character := process.stdout.read(1):
                shown += character
                if shown.endswith((QUESTION_END, RESOLVE_QUESTION_END)):
                    return process
        finally:
            watchdog.cancel()
        process.wait(timeout=WAIT_SECONDS)
        raise AssertionError('the run ended before it asked for an approval')

    def approve_until_paused(
        self, batch: str, *arguments: str
    ) -> subprocess.Popen[str]:
        """Approve a batch and return once the submitter pauses after an order."""
        process = self.start_until_asked(*arguments)
        assert process.stdin is not None
        process.stdin.write(f'{batch}\n')
        process.stdin.close()
        deadline = time_module.monotonic() + WAIT_SECONDS
        while not (self.sim / PAUSED).exists():
            assert process.poll() is None, 'the run ended before the submitter paused'
            assert time_module.monotonic() < deadline, 'the submitter never paused'
            time_module.sleep(0.02)
        return process

    def resume(self, process: subprocess.Popen[str]) -> Ran:
        """Let a paused submitter go on and the run end."""
        (self.sim / RESUME).touch()
        assert process.stdout is not None
        status = process.wait(timeout=WAIT_SECONDS)
        return Ran(status, process.stdout.read())

    def hold(self, contract_id: int, shares: int, at: datetime) -> None:
        """Give the account an opening position that the ledger knows of."""
        state = self.ib
        state.positions[contract_id] = shares
        self.change_ib(state)
        ledger = self.ledger()
        ledger.record_adjustment(
            Adjustment(
                ACCOUNT,
                at,
                AdjustmentSource.OWNER,
                'opening position',
                contract_id,
                shares,
                'invented for the test',
            )
        )
        ledger.close()

    @staticmethod
    def answer(process: subprocess.Popen[str], text: str) -> Ran:
        """Type an answer into a waiting run and let it end."""
        output, _ = process.communicate(text, timeout=WAIT_SECONDS)
        return Ran(process.returncode, output)

    def approve(self, batch: str, *arguments: str) -> Ran:
        """Run the command and approve the batch it prepares."""
        return self.run(*arguments or ('run',), answers=f'{batch}\n')

    def ledger(self) -> Ledger:
        """Open the ledger the runs wrote; the caller closes it."""
        return Ledger.open(self.folder / 'state' / 'ledger.sqlite')

    def report(self, batch: str) -> str:
        """Return a batch's report."""
        path = self.folder / 'state' / 'reports' / f'{batch}.md'
        return path.read_text(encoding='utf-8')

    def check_rules(self, *, settled: bool = True) -> None:
        """Check the rules of design section 11 that hold in every scenario.

        What was sent, and when, comes from the simulated side's own record
        and the calendar, not from the program's ledger. `settled` adds the
        two rules that hold once a later run has settled the orders.
        """
        sent = sent_orders(self.sim)
        references = [line['ref'] for line in sent]
        assert len(references) == len(set(references)), 'an order was sent twice'
        per_day = [
            (line['ref'].split('-')[2], line['contract'], line['side']) for line in sent
        ]
        assert len(per_day) == len(set(per_day)), 'two orders for a day, contract, side'
        for line in sent:
            if line['side'] == 'sell':
                assert line['quantity'] <= line['held'], 'a sale exceeded the position'
            day = date.fromisoformat(
                '-'.join((line['ref'][9:13], line['ref'][13:15], line['ref'][15:17]))
            )
            fill = exchange_sessions(day, day + timedelta(days=10))[1]
            at = datetime.fromisoformat(line['at'])
            assert at < fill.opens - CUTOFF_LEAD, 'sent at or after the cutoff'
        ledger = self.ledger()
        try:
            for reference in references:
                name = ledger.order(reference).batch_id
                states = [event.state for event in ledger.batch_events(name)]
                assert states.index(BatchState.APPROVED) < states.index(
                    BatchState.SENT
                ), 'an order was sent without an approval'
            if settled:
                assert ledger.batches(ACCOUNT, BatchState.SENT) == []
                held = ledger_positions(
                    ledger.account_orders(ACCOUNT), ledger.adjustments(ACCOUNT)
                )
                at_ib = {
                    key: shares for key, shares in self.ib.positions.items() if shares
                }
                assert held == at_ib, 'the ledger disagrees with the simulated IB'
        finally:
            ledger.close()
