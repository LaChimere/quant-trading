"""Paper command: one order through the Nautilus node, then cancelled (design 4.4, 4.9, 9).

Run one stage with IB Gateway logged in to the paper account and its
Read-Only API setting turned off:

- `python -m tests.paper_tests.submit limit` sends a limit order to buy one
  share of SPY at 1.00, far below any price SPY trades at, so it cannot fill.
- `python -m tests.paper_tests.submit moo` sends a market order for one share
  of SPY at the next open instead. It is refused on a weekday from 09:00 to
  16:00 Eastern: before the open the order could fill before it is cancelled,
  and while the session is open IB cancels such an order at once (seen on the
  paper account on 2026-12-14), so the stage would show nothing.
- `python -m tests.paper_tests.submit cancel` takes back what an earlier
  stage left listed, if its cancel did not get through.

`limit` and `moo` send the order through the program's own submitter,
`quant_trading.submit.nautilus.ib_submitter`, report what the node said of
it, find it in the list `quant_trading.broker.ib.IbCanceller` reads, cancel
it there, and read the list on new connections until the order is gone.

The command works under a client id of its own, never the one in
`QT_IB_CLIENT_ID`, which the other paper commands place their orders under:
`QT_IB_SUBMIT_CLIENT_ID` if it is set, else `QT_IB_CLIENT_ID` plus one. It
takes every order under that client id for its own, whatever its reference
reads, and cancels nothing else; every other open order is counted before
and after and must read the same. Nothing else may use that client id.

The node's risk engine values the `moo` stage's market order at the price the
command hands it, 1.00, so its order-value limit does not bound what a fill
would cost; only the quantity, one share, does.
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
    TEST_PREFIX,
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
PREFIX = f'{TEST_PREFIX}submit-'
"""What the reference of every order of this command starts with.

Under the paper commands' `qtest-`, and apart from `moo`'s own `qtest-moo-`."""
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
    'cancel': 'Cancel every open order placed under client id {client_id}, {count} now?',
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
_RECONNECT_SECONDS = 10.0
_STEP_SECONDS = 2.0
_SATURDAY = 5
_MAY_BE_LISTED = '{}; an order of this command may be listed, run the cancel stage'
_REFUSED_FROM, _REFUSED_TO = (9, 0), (16, 0)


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
    """Refuse the `moo` stage on a weekday from 09:00 to 16:00 Eastern.

    Before the open its order could fill before the cancel arrives. During
    the regular session IB does not keep a market-on-open order for the next
    open: it cancels it as soon as it arrives. A weekday that is a holiday or
    closes early is refused as well, which costs nothing.
    """
    local = now.astimezone(_EASTERN)
    if (
        local.weekday() < _SATURDAY
        and _REFUSED_FROM <= (local.hour, local.minute) < _REFUSED_TO
    ):
        message = (
            'the moo stage is refused on a weekday from 09:00 to 16:00 Eastern, '
            'when its order could fill or IB cancels it at once; run it outside '
            'those hours, or use the limit stage'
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


def _connected(tools: Tools) -> Canceller:
    """Return a connected canceller, trying again while IB refuses the connection.

    IB can refuse a client id for a moment after the connection before it
    under the same id was closed (seen on the paper Gateway, 2026-12-12).
    """
    deadline = tools.monotonic() + _RECONNECT_SECONDS
    while True:
        canceller = tools.canceller()
        try:
            canceller.connect()
        except BrokerError:
            if tools.monotonic() >= deadline:
                raise
            tools.sleep(_STEP_SECONDS)
        else:
            return canceller


def _listed(tools: Tools) -> list[ListedOrder]:
    """Read the open orders over a connection of its own."""
    canceller = _connected(tools)
    try:
        return canceller.listed_orders()
    finally:
        canceller.disconnect()


def _is_own(order: ListedOrder, client_id: int) -> bool:
    """Tell whether an open order is this command's.

    Every order under the command's client id is, whatever its reference
    reads, since nothing else uses that id; so is one that carries the
    command's reference under another id.
    """
    return order.client_id == client_id or order.order_ref.startswith(PREFIX)


def _others(
    orders: list[ListedOrder], client_id: int
) -> list[tuple[str, int | None, str]]:
    """Return what must not change: every listed order that is not this command's."""
    return sorted(
        (order.order_ref, order.perm_id, order.status)
        for order in orders
        if not _is_own(order, client_id)
    )


def _cancel(tools: Tools, client_id: int, facts: dict[str, Fact]) -> None:
    """Cancel this command's listed orders, counting each cancel as it goes out."""
    facts['cancel_sent'] = 0
    canceller = _connected(tools)
    try:
        for order in canceller.listed_orders():
            # Only an order of this client id can be named; another is left alone.
            if order.client_id == client_id and order.order_id is not None:
                canceller.cancel(order)
                facts['cancel_sent'] += 1
    finally:
        canceller.disconnect()


def _left(tools: Tools, client_id: int, facts: dict[str, Fact]) -> list[ListedOrder]:
    """Read the list until none of this command's orders is on it, or time is up."""
    deadline = tools.monotonic() + _GONE_SECONDS
    while True:
        orders = _listed(tools)
        mine = [order for order in orders if _is_own(order, client_id)]
        facts['listed_after_cancel'] = len(mine)
        if not mine or tools.monotonic() >= deadline:
            break
        tools.sleep(_STEP_SECONDS)
    if mine:
        elsewhere = sum(order.client_id != client_id for order in mine)
        _add_problem(
            facts,
            f'{len(mine)} order(s) of this command are still listed, {elsewhere} of '
            'them under another client id, where this command cannot cancel; '
            'run the cancel stage or cancel by hand',
        )
    return orders


def _add_problem(facts: dict[str, Fact], text: str) -> None:
    """Add to what the report says went wrong."""
    known = facts.get('problem') or ''
    facts['problem'] = _text(f'{known}; {text}' if known else text)


def _text(value: object) -> str:
    """Make a status word or a note reportable."""
    return _NOT_REPORTABLE.sub(' ', str(value))


def _send(
    tools: Tools, planned: _Planned, start: NodeStart, facts: dict[str, Fact]
) -> None:
    """Start the node, hand it the order, stop it, and say how each went."""
    facts.update(
        node_started=False,
        node_stopped=False,
        outcome=None,
        note='',
        venue_order_id_form=None,
    )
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
        _add_problem(facts, str(error))
    finally:
        try:
            submitter.stop()
            facts['node_stopped'] = True
        except SubmitterError as error:
            _add_problem(facts, str(error))


def _after_sending(facts: dict[str, Fact], error: BrokerError) -> None:
    """Say what a failure of the canceller leaves open; the facts so far are kept."""
    if facts.get('cancel_sent'):
        advice = (
            'the cancel was sent, and whether the order is gone was not seen; '
            'run the cancel stage to see'
        )
    else:
        advice = 'no cancel was sent; run the cancel stage'
    _add_problem(facts, f'after sending: {error}; {advice}')


def round_trip(
    tools: Tools, stage: str, client_id: int, now: datetime
) -> dict[str, Fact]:
    """Send one order through the node and cancel it through the canceller.

    Whatever the node says of the order, the list is read afterwards and an
    order of this command found there is cancelled: nothing is left resting.
    Each fact is written as it is learned, so a failure half-way reports
    everything up to it.
    """
    before = _listed(tools)
    if any(_is_own(order, client_id) for order in before):
        message = 'an order of this command is still listed; run the cancel stage first'
        raise PaperOnlyError(message)
    batch = f'{PREFIX}{now.astimezone(UTC):%Y%m%dT%H%M%S}'
    planned = _Planned(f'{batch}-1', Order(SPY, Side.BUY, 1), TERMS[stage])
    facts: dict[str, Fact] = {
        'problem': '',
        'other_orders_before': len(_others(before, client_id)),
    }
    _send(tools, planned, node_start(batch, now), facts)
    try:
        mine = [order for order in _listed(tools) if _is_own(order, client_id)]
        first = mine[0] if mine else None
        facts['listed_after_sending'] = len(mine)
        facts['listed_reference_is_the_order_id'] = (
            None if first is None else first.order_ref == planned.client_order_id
        )
        facts['listed_under_this_client_id'] = (
            None if first is None else first.client_id == client_id
        )
        facts['listed_status'] = None if first is None else _text(first.status)
        if mine:
            _cancel(tools, client_id, facts)
        else:
            facts['cancel_sent'] = 0
        _compare(facts, before, _left(tools, client_id, facts), client_id)
    except BrokerError as error:
        _after_sending(facts, error)
    return facts


def _compare(
    facts: dict[str, Fact],
    before: list[ListedOrder],
    after: list[ListedOrder],
    client_id: int,
) -> None:
    """Say whether every order that is not this command's reads as it did."""
    facts['other_orders_after'] = len(_others(after, client_id))
    unchanged = _others(before, client_id) == _others(after, client_id)
    facts['other_orders_unchanged'] = unchanged
    if not unchanged:
        _add_problem(facts, "an order that is not this command's reads differently")


def clean_up(tools: Tools, client_id: int) -> dict[str, Fact]:
    """Cancel what an earlier stage left listed, and say what is still there."""
    before = _listed(tools)
    facts: dict[str, Fact] = {
        'problem': '',
        'found': sum(_is_own(order, client_id) for order in before),
        'other_orders_before': len(_others(before, client_id)),
    }
    try:
        _cancel(tools, client_id, facts)
        _compare(facts, before, _left(tools, client_id, facts), client_id)
    except BrokerError as error:
        _after_sending(facts, error)
    return facts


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


def _environment() -> dict[str, str]:
    """Return the environment over the git-ignored `.env`, as the settings read it."""
    try:
        kept = read_dotenv(ROOT / '.env')
    except (OSError, UnicodeDecodeError) as error:
        message = f'the .env file cannot be read ({type(error).__name__})'
        raise PaperOnlyError(message) from None
    return {**kept, **os.environ}


def _prepare(stage: str, now: datetime) -> Settings:
    """Make every check and ask the question; nothing is sent here."""
    if stage == 'moo':
        check_moo_time(now)
    settings = own_settings(gateway.load_settings(), _environment())
    # The account is checked over a connection of its own, which is closed
    # before the node or the canceller connects under the same client id.
    with gateway.paper_gateway(settings):
        pass
    question = QUESTIONS[stage]
    if stage == 'cancel':
        # The stage cancels whatever rests under its client id, so the question
        # says which id that is and how many orders it holds.
        count = sum(
            order.client_id == settings.client_id for order in _listed(_tools(settings))
        )
        question = question.format(client_id=settings.client_id, count=count)
    gateway.confirm(settings, question)
    return settings


def _run(stage: str, settings: Settings) -> tuple[dict[str, Fact], frozenset[str]]:
    """Run a stage after its question was answered with yes."""
    tools = _tools(settings)
    if stage == 'cancel':
        return clean_up(tools, settings.client_id), CANCEL_FIELDS
    # Read again: the question may have waited for its answer.
    now = datetime.now(UTC)
    if stage == 'moo':
        check_moo_time(now)
    return round_trip(tools, stage, settings.client_id, now), ROUND_FIELDS


def main(argv: list[str]) -> None:
    """Run the stage named on the command line."""
    stage = gateway.stage(frozenset(QUESTIONS), argv)
    now = datetime.now(UTC)
    try:
        settings = _prepare(stage, now)
    except (PaperOnlyError, BrokerError) as error:
        gateway.stop(_text(error))
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; nothing was sent')
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(f'{gateway.unanswered(error)}; nothing was sent')
        return
    try:
        facts, fields = _run(stage, settings)
    except (PaperOnlyError, BrokerError) as error:
        # Raised before the node is started: the first list, or the time of day.
        gateway.stop(f'{_text(error)}; nothing was sent')
        return
    except KeyboardInterrupt:
        gateway.stop(_MAY_BE_LISTED.format('interrupted'))
        return
    except (TimeoutError, OSError) as error:
        gateway.stop(_MAY_BE_LISTED.format(gateway.unanswered(error)))
        return
    write_result(
        'submit',
        stage,
        checked_facts(facts, allowed=fields, settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.submit', *sys.argv[1:]])
