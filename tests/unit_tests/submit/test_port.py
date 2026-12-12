"""The rules every submitter applies before an order leaves (design 4.9)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.common.records import IbIds, OrderTerms, OrderType, TimeInForce
from quant_trading.ledger.store import MARKET_ON_OPEN, NewOrder
from quant_trading.orders.planning import Order, Side
from quant_trading.submit.port import (
    MAX_ACKNOWLEDGMENT_WAIT,
    NodeStart,
    Outcome,
    Session,
    SubmitResult,
    check_start,
    check_terms,
)

SPY = 756733
BATCH = 'qt-sim-20261211-1'
CUTOFF = datetime(2026, 12, 14, 14, 28, tzinfo=UTC)
BEFORE = CUTOFF - timedelta(minutes=1)
ACKNOWLEDGED = SubmitResult(Outcome.ACKNOWLEDGED, IbIds(17, 'PERM-9001'), '')


def start(**changes: Any) -> NodeStart:
    """Return a start that passes, with some values replaced."""
    values: dict[str, Any] = {
        'batch_id': BATCH,
        'cutoff': CUTOFF,
        'prices': {SPY: Decimal('500.00')},
        'max_notional_per_order': Decimal(5000),
        'kill_switch_is_set': lambda: False,
        'acknowledgment_timeout': timedelta(seconds=5),
        **changes,
    }
    return NodeStart(**values)


def order(number: int, *, contract_id: int = SPY) -> NewOrder:
    """Return an order of the batch."""
    return NewOrder(
        f'{BATCH}-{number}', Order(contract_id, Side.BUY, 1), MARKET_ON_OPEN
    )


def test_an_order_in_time_may_go():
    """An order of the batch, before the cutoff and with no flag set, may go."""
    assert Session(start()).refusal(order(1), now=BEFORE) is None


def test_at_the_cutoff_the_cutoff_has_passed():
    """At the moment of the cutoff nothing is sent any more (design 4.6)."""
    session = Session(start())

    refused = session.refusal(order(1), now=CUTOFF)

    assert refused == SubmitResult(Outcome.NOT_SENT, None, 'the cutoff has passed')


@pytest.mark.parametrize(
    ('changes', 'now', 'reason'),
    [
        ({'kill_switch_is_set': [True, False]}, BEFORE, 'the kill switch is set'),
        ({}, CUTOFF, 'the cutoff has passed'),
    ],
)
def test_an_order_held_back_ends_the_sending_for_good(
    changes: dict[str, Any], now: datetime, reason: str
):
    """A flag that is cleared, or a clock set back, lets no later order out."""
    flags = iter(changes.get('kill_switch_is_set', [False, False]))
    session = Session(start(kill_switch_is_set=lambda: next(flags, False)))

    first = session.refusal(order(1), now=now)
    second = session.refusal(order(2), now=BEFORE)
    again = session.refusal(order(1), now=BEFORE)

    assert first == SubmitResult(Outcome.NOT_SENT, None, reason)
    held = SubmitResult(
        Outcome.NOT_SENT, None, f'order {BATCH}-1 was not sent: {reason}'
    )
    assert second == held
    assert again == held


@pytest.mark.parametrize('outcome', [Outcome.DENIED, Outcome.UNKNOWN])
def test_after_an_order_that_was_not_acknowledged_nothing_goes(outcome: Outcome):
    """A denial or an unknown outcome stops every later order of the batch."""
    session = Session(start())
    session.refusal(order(1), now=BEFORE)
    session.record(order(1), SubmitResult(outcome, None, 'why'))

    refused = session.refusal(order(2), now=BEFORE)

    assert refused == SubmitResult(
        Outcome.NOT_SENT, None, f'order {BATCH}-1 was not acknowledged'
    )
    assert session.refusal(order(3), now=BEFORE) == refused


def test_an_acknowledgment_stops_nothing():
    """Only an order that was not acknowledged ends the sending."""
    session = Session(start())
    session.record(order(1), ACKNOWLEDGED)

    assert session.refusal(order(2), now=BEFORE) is None


def test_an_order_the_node_gave_back_unsent_ends_the_sending():
    """As when the node finds the cutoff passed right before the order leaves."""
    session = Session(start())
    session.refusal(order(1), now=BEFORE)
    session.record(
        order(1), SubmitResult(Outcome.NOT_SENT, None, 'the cutoff has passed')
    )

    assert session.refusal(order(2), now=BEFORE) == SubmitResult(
        Outcome.NOT_SENT, None, f'order {BATCH}-1 was not sent: the cutoff has passed'
    )


def test_send_hands_over_only_an_order_that_may_go_and_records_the_result():
    """The one call a submitter makes applies the rules on both sides of the hand-over."""
    session = Session(start())
    handed: list[int] = []

    def hand_over(number: int, result: SubmitResult) -> SubmitResult:
        handed.append(number)
        return result

    unknown = SubmitResult(Outcome.UNKNOWN, None, 'why')
    first = session.send(
        order(1), now=BEFORE, hand_over=lambda: hand_over(1, ACKNOWLEDGED)
    )
    second = session.send(order(2), now=BEFORE, hand_over=lambda: hand_over(2, unknown))
    third = session.send(
        order(3), now=BEFORE, hand_over=lambda: hand_over(3, ACKNOWLEDGED)
    )

    assert (first, second) == (ACKNOWLEDGED, unknown)
    assert third.outcome is Outcome.NOT_SENT
    assert handed == [1, 2]


@pytest.mark.parametrize('failure', [RuntimeError, KeyboardInterrupt])
def test_a_hand_over_that_raises_ends_the_sending(failure: type[BaseException]):
    """The order may have left, so nothing follows it; the error is passed on."""
    session = Session(start())

    def broken() -> SubmitResult:
        raise failure

    with pytest.raises(failure):
        session.send(order(1), now=BEFORE, hand_over=broken)

    assert session.refusal(order(2), now=BEFORE) == SubmitResult(
        Outcome.NOT_SENT, None, f'the hand-over of order {BATCH}-1 failed'
    )
    with pytest.raises(ValueError, match='already handed over'):
        session.refusal(order(1), now=BEFORE)


def test_record_hands_the_result_back():
    """So that a submitter can return what it records."""
    assert Session(start()).record(order(1), ACKNOWLEDGED) is ACKNOWLEDGED


def test_an_order_cannot_be_handed_over_twice():
    """The same client order id a second time is the caller's mistake."""
    session = Session(start())
    session.refusal(order(1), now=BEFORE)

    with pytest.raises(ValueError, match='already handed over'):
        session.refusal(order(1), now=BEFORE)


@pytest.mark.parametrize(
    'client_order_id',
    ['qt-sim-20261211-2-1', BATCH, f'{BATCH}1', 'qt-sim-20261211-11-1'],
)
def test_an_order_of_another_batch_is_a_mistake(client_order_id: str):
    """An order's id starts with the batch id and a hyphen."""
    other = NewOrder(client_order_id, Order(SPY, Side.BUY, 1), MARKET_ON_OPEN)

    with pytest.raises(ValueError, match='not of batch'):
        Session(start()).refusal(other, now=BEFORE)


def test_an_order_in_an_instrument_without_a_price_is_a_mistake():
    """The node could not check such an order against its limit."""
    with pytest.raises(ValueError, match='no price for'):
        Session(start()).refusal(order(1, contract_id=4391), now=BEFORE)


@pytest.mark.parametrize(
    'identifier', ['', 'a:b', 'a b', 'ä', 'a\n', 'x' * 65, 17, None]
)
def test_an_id_that_would_not_survive_the_order_reference_is_refused(
    identifier: Any,
):
    """Nautilus drops what follows a colon when it reads the reference back."""
    with pytest.raises(ValueError, match='batch_id must be'):
        check_start(start(batch_id=identifier))
    bad = NewOrder(identifier, Order(SPY, Side.BUY, 1), MARKET_ON_OPEN)
    with pytest.raises(ValueError, match='client_order_id must be'):
        Session(start()).refusal(bad, now=BEFORE)


@pytest.mark.parametrize(
    ('changes', 'problem'),
    [
        ({'cutoff': datetime(2026, 12, 14, 14, 28)}, 'cutoff must carry a time zone'),  # noqa: DTZ001
        ({'prices': {}}, 'prices must name at least one instrument'),
        ({'prices': {SPY: Decimal(0)}}, 'the price of 756733 must be more than zero'),
        ({'prices': {0: Decimal(1)}}, 'prices must hold IB contract ids'),
        ({'max_notional_per_order': Decimal(0)}, 'max_notional_per_order must be'),
        ({'acknowledgment_timeout': timedelta(0)}, 'acknowledgment_timeout must be'),
        (
            {'acknowledgment_timeout': MAX_ACKNOWLEDGMENT_WAIT + timedelta(seconds=1)},
            'acknowledgment_timeout must be',
        ),
    ],
)
def test_a_start_a_node_could_not_be_built_from_is_refused(
    changes: dict[str, object], problem: str
):
    """A session is not created from such a start either."""
    with pytest.raises(ValueError, match=problem):
        Session(start(**changes))


def test_a_price_that_is_not_a_decimal_is_refused():
    """A float would make the limit inexact."""
    with pytest.raises(TypeError, match='must be a Decimal'):
        check_start(start(prices={SPY: 500.0}))


@pytest.mark.parametrize(
    'terms',
    [
        MARKET_ON_OPEN,
        OrderTerms(OrderType.MARKET, TimeInForce.DAY),
        OrderTerms(OrderType.LIMIT, TimeInForce.OPENING_AUCTION, Decimal('1.5')),
        OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal('1.5')),
        OrderTerms(OrderType.MARKET_ON_CLOSE, TimeInForce.DAY),
        OrderTerms(OrderType.LIMIT_ON_CLOSE, TimeInForce.DAY, Decimal('1.5')),
    ],
)
def test_the_six_kinds_of_order_are_accepted(terms: OrderTerms):
    """These are the terms the ledger stores (design 4.1, reading 5)."""
    check_terms(terms)


@pytest.mark.parametrize(
    ('terms', 'problem'),
    [
        (
            OrderTerms(OrderType.MARKET_ON_CLOSE, TimeInForce.OPENING_AUCTION),
            'is a day order',
        ),
        (
            OrderTerms(
                OrderType.LIMIT_ON_CLOSE, TimeInForce.OPENING_AUCTION, Decimal(1)
            ),
            'is a day order',
        ),
        (OrderTerms(OrderType.LIMIT, TimeInForce.DAY), 'needs a limit price'),
        (
            OrderTerms(OrderType.MARKET, TimeInForce.DAY, Decimal(1)),
            'takes no limit price',
        ),
        (OrderTerms(OrderType.LIMIT, TimeInForce.DAY, Decimal(0)), 'more than zero'),
    ],
)
def test_terms_no_order_can_have_are_refused(terms: OrderTerms, problem: str):
    """A session refuses an order with such terms before anything is sent."""
    with pytest.raises(ValueError, match=problem):
        check_terms(terms)
    bad = NewOrder(f'{BATCH}-1', Order(SPY, Side.BUY, 1), terms)
    with pytest.raises(ValueError, match=problem):
        Session(start()).refusal(bad, now=BEFORE)
