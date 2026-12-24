"""Stand-ins for the submitter, yfinance and the clock, for the end-to-end tests.

They keep their state in files of one folder beside the simulated IB's, so a
test can change it between two runs of the command and a run that is ended
half-way leaves it behind. The submitter is the shared simulated one
(design section 4.9); `ScenarioSubmitter` scripts and watches it.
"""

import dataclasses
import json
import os
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, NoReturn
lazy from pathlib import Path

from quant_trading.broker.port import BrokerExecution
from quant_trading.data.checks import Yahoo
from quant_trading.orders.planning import Side
from quant_trading.submit.port import Outcome
from tests.simulation.broker import load, save
from tests.simulation.submitter import SimulatedSubmitter
lazy from quant_trading.submit.port import NodeStart, SubmitResult, SubmittableOrder

IB_STATE = 'ib.json'
CLOCK = 'clock.txt'
YAHOO = 'yahoo.json'
CONTROL = 'control.json'
FLEX = 'flex.json'
SEVERAL_TARGETS = 'several_targets'
"""Present in a scene of two instruments: its command takes several manual targets."""
HANDED_OVER = 'handed_over.jsonl'
CRASH_STATUS = 70
PAUSED, RESUME = 'paused', 'resume'
_PAUSE_SECONDS = 60
"""The exit status of a run that the control file ends half-way."""


class FileClock:
    """A clock a test sets by writing a time to a file."""

    def __init__(self, folder: Path) -> None:
        self._path = folder / CLOCK

    def now(self) -> datetime:
        """Return the time the file holds."""
        return datetime.fromisoformat(self._path.read_text(encoding='utf-8').strip())


class FileYahoo:
    """yfinance's answers from a file; a symbol the file lacks is no answer."""

    def __init__(self, folder: Path) -> None:
        self._path = folder / YAHOO

    def history(self, symbol: str, first: date, last: date) -> Yahoo | None:
        """Return what the file holds for a symbol between two days."""
        if not self._path.exists():
            return None
        kept = json.loads(self._path.read_text(encoding='utf-8')).get(symbol)
        if kept is None:
            return None
        closes = {
            date.fromisoformat(day): Decimal(text)
            for day, text in kept['closes'].items()
        }
        return Yahoo(
            closes={
                day: close for day, close in closes.items() if first <= day <= last
            },
            dividend_days=frozenset(
                date.fromisoformat(day) for day in kept['dividend_days']
            ),
            split_factors={
                date.fromisoformat(day): Decimal(text)
                for day, text in kept['split_factors'].items()
            },
        )


def read_control(folder: Path) -> dict[str, Any]:
    """Return what a test asked the submitter to do, if anything."""
    path = folder / CONTROL
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def sent_orders(folder: Path) -> list[dict[str, Any]]:
    """Return every order that reached the simulated IB, in the order sent.

    Each holds the reference, side, contract and quantity as IB lists them,
    the clock's time when the order was handed over, and the position held
    then.
    """
    path = folder / HANDED_OVER
    if not path.exists():
        return []
    state = load(folder / IB_STATE)
    listed = {
        order.order_ref: order
        for order in [*state.open_orders, *state.completed_orders]
    }
    sent: list[dict[str, Any]] = []
    for text in path.read_text(encoding='utf-8').splitlines():
        line = json.loads(text)
        order = listed.get(line['ref'])
        if order is not None:
            sent.append(
                line
                | {
                    'side': order.side.value,
                    'contract': order.contract_id,
                    'quantity': order.quantity,
                }
            )
    return sent


class ScenarioSubmitter:
    """The shared simulated submitter, scripted by call and watched.

    The submitter itself is `tests.simulation.submitter.SimulatedSubmitter`,
    with the run's clock. This wrapper only prepares it and looks on: it
    writes the answer a test asked for into the simulated IB's script under
    the order's reference, lets time pass between the run's check and the
    submitter's, notes when each order was handed over, and can wait after
    an order so that a test can act between two orders. It answers nothing
    itself.
    """

    def __init__(self, folder: Path, account: str, client_id: int) -> None:
        self._folder = folder
        self._inner = SimulatedSubmitter(
            folder / IB_STATE,
            account,
            client_id=client_id,
            now=FileClock(folder).now,
            kill=_end_this_process,
        )
        self._calls = 0

    def start(self, start: NodeStart) -> None:
        """Start the simulated submitter, with a start it refuses if the test asks."""
        if read_control(self._folder).get('spoil_start'):
            start = dataclasses.replace(start, prices={})
        self._inner.start(start)

    def _asked(self, key: str) -> object:
        """Return a control value if it applies to this call."""
        control = read_control(self._folder)
        if control.get('on_call', self._calls) != self._calls:
            return None
        return control.get(key)

    def _prepare(self, order: SubmittableOrder) -> None:
        """Write what the test asked for this call where the submitter reads it."""
        later = self._asked('clock_becomes')
        if later is not None:
            (self._folder / CLOCK).write_text(str(later), encoding='utf-8')
        path = self._folder / IB_STATE
        state = load(path)
        answer = self._asked('answer')
        if answer is not None:
            state.submissions[order.client_order_id] = str(answer)
            save(state, path)
        line: dict[str, object] = {
            'ref': order.client_order_id,
            'at': FileClock(self._folder).now().isoformat(),
            'held': state.positions.get(order.order.contract_id, 0),
        }
        with (self._folder / HANDED_OVER).open('a', encoding='utf-8') as file:
            file.write(json.dumps(line) + '\n')

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Hand one order to the simulated submitter."""
        self._calls += 1
        self._prepare(order)
        result = self._inner.submit(order)
        if result.outcome is Outcome.ACKNOWLEDGED and self._asked('pause'):
            self._pause()
        return result

    def _pause(self) -> None:
        """Wait, after an order was acknowledged, until the test says to go on."""
        (self._folder / PAUSED).touch()
        deadline = time.monotonic() + _PAUSE_SECONDS
        while not (self._folder / RESUME).exists():
            if time.monotonic() > deadline:
                os._exit(CRASH_STATUS)
            time.sleep(0.02)

    def stop(self) -> None:
        """Stop the simulated submitter."""
        self._inner.stop()


def _end_this_process() -> NoReturn:
    """End the process at once, with a status a test can tell from a failure."""
    os._exit(CRASH_STATUS)


def run_auction(
    folder: Path,
    *,
    at: datetime,
    price: Decimal | dict[int, Decimal],
    fills: dict[str, int] | None = None,
) -> None:
    """Let the simulated IB finish every open order, as an opening auction does.

    `price` is one for every instrument, or one per contract id. An order
    fills in full unless `fills` names fewer shares for its
    reference; what does not fill is cancelled by IB. Positions and cash
    follow the fills. A completed order carries no client id, which is the
    less helpful of the two things IB may do (design section 4.7).
    """
    path = folder / IB_STATE
    state = load(path)
    cash = state.summary.total_cash
    for order in state.open_orders:
        filled = (fills or {}).get(order.order_ref, order.quantity)
        sign = 1 if order.side is Side.BUY else -1
        paid = price if isinstance(price, Decimal) else price[order.contract_id]
        if filled:
            state.executions.append(
                BrokerExecution(
                    execution_id=f'0000e0d5.{order.perm_id:08x}.01.01',
                    order_ref=order.order_ref,
                    perm_id=order.perm_id,
                    order_id=order.order_id,
                    client_id=order.client_id,
                    contract_id=order.contract_id,
                    side=order.side,
                    quantity=filled,
                    cumulative_quantity=filled,
                    price=paid,
                    at=at,
                )
            )
            held = state.positions.get(order.contract_id, 0) + sign * filled
            state.positions[order.contract_id] = held
            cash -= sign * filled * paid
        status = 'Filled' if filled == order.quantity else 'Cancelled'
        state.completed_orders.append(
            dataclasses.replace(
                order, status=status, filled_quantity=filled, client_id=0
            )
        )
    state.open_orders = []
    state.summary = dataclasses.replace(state.summary, total_cash=cash)
    save(state, path)
