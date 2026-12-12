"""Paper command: one order through the Nautilus node, then cancelled (design 4.4, 4.9, 9).

Run one stage with IB Gateway logged in to the paper account and its
Read-Only API setting turned off:

- `python -m tests.paper_tests.submit limit` sends a limit order to buy one
  share of SPY at 1.00, far below any price SPY trades at, so it cannot fill.
- `python -m tests.paper_tests.submit moo` sends a market order for one share
  of SPY at the next open instead. It is refused on a weekday from 09:00 to
  09:35 Eastern, when the order could fill before it is cancelled.
- `python -m tests.paper_tests.submit cancel` takes back what an earlier
  stage left listed, if its cancel did not get through.

`limit` and `moo` send the order through the program's own submitter,
`quant_trading.submit.nautilus.ib_submitter`, report what the node said of
it, find it in the list `quant_trading.broker.ib.IbCanceller` reads, cancel
it there, and read the list on new connections until the order is gone.

The command works under a client id of its own, never the one in
`QT_IB_CLIENT_ID`, which the other paper commands place their orders under:
`QT_IB_SUBMIT_CLIENT_ID` if it is set, else `QT_IB_CLIENT_ID` plus one. It
cancels only orders whose reference starts with `qt-paper-submit-` and that
were placed under that client id; every other open order is counted before
and after and must read the same.
"""

import os
import re
import sys
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
lazy from collections.abc import Callable

from quant_trading.broker.ib import Connection, IbCanceller
from quant_trading.broker.port import BrokerError
from quant_trading.common.records import OrderTerms, OrderType, TimeInForce
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.nautilus import NodeSettings, ib_submitter
from quant_trading.submit.port import NodeStart, Outcome, SubmitterError
from tests.paper_tests import gateway
from tests.paper_tests.common import (
    ROOT,
    Fact,
    PaperOnlyError,
    Settings,
    checked_facts,
    read_dotenv,
    write_result,
)
lazy from quant_trading.broker.port import Canceller, ListedOrder
lazy from quant_trading.submit.port import Submitter

SPY = 756733
"""SPY's IB contract id."""
INSTRUMENT = 'SPY.ARCA'
PREFIX = 'qt-paper-submit-'
"""What the reference of every order of this command starts with."""
LIMIT_PRICE = Decimal('1.00')
"""A price no share of SPY is sold at, so the limit order rests until cancelled."""
CLIENT_ID_SETTING = 'QT_IB_SUBMIT_CLIENT_ID'
TERMS = {
    'limit': OrderTerms(OrderType.LIMIT, TimeInForce.DAY, LIMIT_PRICE),
    'moo': OrderTerms(OrderType.MARKET, TimeInForce.OPENING_AUCTION),
}
QUESTIONS = {
    'limit': 'Send a limit order to buy 1 SPY at 1.00 through the node, then cancel it?',
    'moo': 'Send a market-on-open order to buy 1 SPY through the node, then cancel it?',
    'cancel': 'Cancel the orders this command left listed?',
}
ROUND_FIELDS = frozenset(
    {
        'node_started',
        'node_stopped',
        'outcome',
        'note',
        'venue_order_id_form',
        'listed_after_sending',
        'listed_reference_is_the_order_id',
        'listed_under_this_client_id',
        'listed_status',
        'cancel_sent',
        'listed_after_cancel',
        'other_orders_before',
        'other_orders_after',
        'other_orders_unchanged',
        'problem',
    }
)
CANCEL_FIELDS = frozenset(
    {
        'found',
        'cancel_sent',
        'listed_after_cancel',
        'other_orders_before',
        'other_orders_after',
        'other_orders_unchanged',
        'problem',
    }
)
_EASTERN = ZoneInfo('America/New_York')
_NOT_REPORTABLE = re.compile(r'[^A-Za-z0-9 _.:;,/+\-]')
_CONNECT_SECONDS = 10
_REQUEST_SECONDS = 30
_START_SECONDS = 60
_STOP_SECONDS = 30
_ACKNOWLEDGMENT_SECONDS = 30
_GONE_SECONDS = 30.0
_STEP_SECONDS = 2.0
_SATURDAY = 5
_AUCTION_FROM, _AUCTION_TO = (9, 0), (9, 35)


@dataclass(frozen=True, slots=True)
class _Planned:
    """One order as the submitter's port takes it."""

    client_order_id: str
    order: Order
    terms: OrderTerms


@dataclass(frozen=True, slots=True)
class Tools:
    """What the stages reach the outside with; a test replaces each."""

    submitter: Callable[[], Submitter]
    canceller: Callable[[], Canceller]
    """Return a canceller, not yet connected, under this command's client id."""
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def own_settings(settings: Settings, environment: dict[str, str]) -> Settings:
    """Return the settings with this command's own client id in them.

    The other paper commands place their orders under `QT_IB_CLIENT_ID`, and
    one of them may rest there, so that id is refused here.
    """
    text = environment.get(CLIENT_ID_SETTING, '')
    if text and not (text.isascii() and text.isdigit()):
        message = f'{CLIENT_ID_SETTING} must be a whole number'
        raise PaperOnlyError(message)
    client_id = int(text) if text else settings.client_id + 1
    if client_id in {0, settings.client_id}:
        message = (
            f'{CLIENT_ID_SETTING} must be neither 0 nor QT_IB_CLIENT_ID, which '
            'the other paper commands place their orders under'
        )
        raise PaperOnlyError(message)
    return replace(settings, client_id=client_id)


def check_moo_time(now: datetime) -> None:
    """Refuse the `moo` stage when its order could fill before the cancel arrives."""
    local = now.astimezone(_EASTERN)
    if (
        local.weekday() < _SATURDAY
        and _AUCTION_FROM <= (local.hour, local.minute) < _AUCTION_TO
    ):
        message = (
            'the moo stage is refused on a weekday from 09:00 to 09:35 Eastern; '
            'use the limit stage'
        )
        raise PaperOnlyError(message)


def node_start(batch: str, now: datetime) -> NodeStart:
    """Return a start under which one share at the batch's price may be sent."""
    return NodeStart(
        batch_id=batch,
        cutoff=now + timedelta(minutes=5),
        prices={SPY: LIMIT_PRICE},
        max_notional_per_order=Decimal(10),
        kill_switch_is_set=lambda: False,
        acknowledgment_timeout=timedelta(seconds=_ACKNOWLEDGMENT_SECONDS),
    )


def _listed(tools: Tools) -> list[ListedOrder]:
    """Read the open orders over a connection of its own."""
    canceller = tools.canceller()
    canceller.connect()
    try:
        return canceller.listed_orders()
    finally:
        canceller.disconnect()


def _others(orders: list[ListedOrder]) -> list[tuple[str, int | None, str]]:
    """Return what must not change: every listed order that is not this command's."""
    return sorted(
        (order.order_ref, order.perm_id, order.status)
        for order in orders
        if not order.order_ref.startswith(PREFIX)
    )


def _cancel(tools: Tools, client_id: int) -> tuple[int, int]:
    """Cancel this command's listed orders; return how many were found and sent."""
    canceller = tools.canceller()
    canceller.connect()
    try:
        mine = [
            order
            for order in canceller.listed_orders()
            if order.order_ref.startswith(PREFIX)
        ]
        sent = 0
        for order in mine:
            # Only an order of this client id can be named; another is left alone.
            if order.client_id == client_id and order.order_id is not None:
                canceller.cancel(order)
                sent += 1
        return len(mine), sent
    finally:
        canceller.disconnect()


def _left(tools: Tools) -> tuple[int, list[ListedOrder]]:
    """Read the list until none of this command's orders is on it, or time is up."""
    deadline = tools.monotonic() + _GONE_SECONDS
    while True:
        orders = _listed(tools)
        mine = sum(order.order_ref.startswith(PREFIX) for order in orders)
        if not mine or tools.monotonic() >= deadline:
            return mine, orders
        tools.sleep(_STEP_SECONDS)


def _text(value: object) -> str:
    """Make a status word or a note reportable."""
    return _NOT_REPORTABLE.sub(' ', str(value))


def _send(tools: Tools, planned: _Planned, start: NodeStart) -> dict[str, Fact]:
    """Start the node, hand it the order, stop it, and say how each went."""
    facts: dict[str, Fact] = {
        'node_started': False,
        'node_stopped': False,
        'outcome': None,
        'note': '',
        'venue_order_id_form': None,
    }
    problems: list[str] = []
    submitter = tools.submitter()
    try:
        submitter.start(start)
        facts['node_started'] = True
        result = submitter.submit(planned)
        facts['outcome'] = result.outcome.value
        facts['note'] = _text(result.note)
        if result.outcome is Outcome.ACKNOWLEDGED and result.ids is not None:
            permanent = result.ids.venue_order_id.startswith('PERM-')
            facts['venue_order_id_form'] = 'PERM' if permanent else 'order id'
    except SubmitterError as error:
        problems.append(str(error))
    finally:
        try:
            submitter.stop()
            facts['node_stopped'] = True
        except SubmitterError as error:
            problems.append(str(error))
    facts['problem'] = _text('; '.join(problems))
    return facts


def round_trip(
    tools: Tools, stage: str, client_id: int, now: datetime
) -> dict[str, Fact]:
    """Send one order through the node and cancel it through the canceller.

    Whatever the node says of the order, the list is read afterwards and an
    order of this command found there is cancelled: nothing is left resting.
    """
    before = _listed(tools)
    if any(order.order_ref.startswith(PREFIX) for order in before):
        message = 'an order of this command is still listed; run the cancel stage first'
        raise PaperOnlyError(message)
    batch = f'{PREFIX}{now.astimezone(UTC):%Y%m%dT%H%M%S}'
    planned = _Planned(f'{batch}-1', Order(SPY, Side.BUY, 1), TERMS[stage])
    facts = _send(tools, planned, node_start(batch, now))
    facts['other_orders_before'] = len(_others(before))
    try:
        facts.update(_take_back(tools, planned, client_id, before))
    except BrokerError as error:
        # The order may rest at IB: the report must say so, not be lost.
        facts['problem'] = _text(
            f'{facts["problem"]}; after sending: {error}; run the cancel stage'
        ).removeprefix('; ')
    return facts


def _take_back(
    tools: Tools, planned: _Planned, client_id: int, before: list[ListedOrder]
) -> dict[str, Fact]:
    """Find the order in the canceller's list, cancel it, and wait until it is gone."""
    mine = [order for order in _listed(tools) if order.order_ref.startswith(PREFIX)]
    first = mine[0] if mine else None
    facts: dict[str, Fact] = {
        'listed_after_sending': len(mine),
        'listed_reference_is_the_order_id': (
            None if first is None else first.order_ref == planned.client_order_id
        ),
        'listed_under_this_client_id': (
            None if first is None else first.client_id == client_id
        ),
        'listed_status': None if first is None else _text(first.status),
    }
    facts['cancel_sent'] = _cancel(tools, client_id)[1] if mine else 0
    left, after = _left(tools)
    facts['listed_after_cancel'] = left
    facts['other_orders_after'] = len(_others(after))
    facts['other_orders_unchanged'] = _others(before) == _others(after)
    return facts


def clean_up(tools: Tools, client_id: int) -> dict[str, Fact]:
    """Cancel what an earlier stage left listed, and say what is still there."""
    before = _listed(tools)
    found, sent = _cancel(tools, client_id)
    left, after = _left(tools)
    return {
        'found': found,
        'cancel_sent': sent,
        'listed_after_cancel': left,
        'other_orders_before': len(_others(before)),
        'other_orders_after': len(_others(after)),
        'other_orders_unchanged': _others(before) == _others(after),
        'problem': '',
    }


def _tools(settings: Settings) -> Tools:
    """Build the program's own submitter and canceller for the paper Gateway."""
    connection = Connection(
        settings.host,
        settings.port,
        settings.client_id,
        settings.account,
        _CONNECT_SECONDS,
        _REQUEST_SECONDS,
    )
    node = NodeSettings(
        instruments={SPY: INSTRUMENT},
        start_seconds=_START_SECONDS,
        stop_seconds=_STOP_SECONDS,
    )
    return Tools(
        submitter=lambda: ib_submitter(connection, node),
        canceller=lambda: IbCanceller(connection),
    )


def main(argv: list[str]) -> None:
    """Run the stage named on the command line."""
    stage = gateway.stage(frozenset(QUESTIONS), argv)
    now = datetime.now(UTC)
    try:
        if stage == 'moo':
            check_moo_time(now)
        kept = read_dotenv(ROOT / '.env')
        settings = own_settings(gateway.load_settings(), {**kept, **os.environ})
        # The account is checked over a connection of its own, which is closed
        # before the node or the canceller connects under the same client id.
        with gateway.paper_gateway(settings):
            pass
        gateway.confirm(settings, QUESTIONS[stage])
        tools = _tools(settings)
        if stage == 'cancel':
            facts, fields = clean_up(tools, settings.client_id), CANCEL_FIELDS
        else:
            # Read again: the question above may have waited for its answer.
            facts = round_trip(tools, stage, settings.client_id, datetime.now(UTC))
            fields = ROUND_FIELDS
    except (PaperOnlyError, BrokerError) as error:
        gateway.stop(_text(error))
        return
    except KeyboardInterrupt:
        gateway.stop(
            'interrupted; an order of this command may be listed, run the cancel stage'
        )
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(
            f'{gateway.unanswered(error)}; an order of this command may be '
            'listed, run the cancel stage'
        )
        return
    write_result(
        'submit',
        stage,
        checked_facts(facts, allowed=fields, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.submit', *sys.argv[1:]])
