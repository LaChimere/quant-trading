"""The instruction file of design section 4.11: its form and its times."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from quant_trading.instructions.files import (
    Auction,
    InstructionError,
    Leg,
    auction_time,
    check_calendar,
    read_instruction,
)
from quant_trading.orders.planning import Side
from tests.simulation.instructions import raw, values


def leg(name: str, **changes: Any) -> dict[str, Any]:
    """Return one of the good file's orders with some fields changed."""
    return {name: values()[name] | changes}


def test_a_complete_file_is_read_exactly():
    """Amounts are exact decimals and times keep their moment."""
    instruction = read_instruction(raw(symbol='FAKECO B'))

    assert (instruction.instruction_id, instruction.symbol) == ('a1', 'FAKECO B')
    assert (instruction.primary_exchange, instruction.shares) == ('NYSE', 10)
    assert instruction.value == Decimal(500)
    assert instruction.max_notional == Decimal(900)
    assert instruction.reference_day == date(2026, 3, 2)
    assert instruction.not_before == datetime(2026, 3, 3, 14, tzinfo=UTC)
    assert instruction.opening == Leg(
        Side.BUY,
        date(2026, 3, 3),
        Auction.OPEN,
        datetime(2026, 3, 3, 14, 20, tzinfo=UTC),
    )
    assert instruction.closing == Leg(
        Side.SELL,
        date(2026, 3, 5),
        Auction.CLOSE,
        datetime(2026, 3, 5, 20, 30, tzinfo=UTC),
    )
    check_calendar(instruction)


@pytest.mark.parametrize('key', values())
def test_every_key_is_required(key: str):
    """Nothing is filled in."""
    fields = values()
    del fields[key]

    with pytest.raises(InstructionError, match=f'the instruction lacks {key}'):
        read_instruction(json.dumps(fields).encode())


@pytest.mark.parametrize('name', ['open', 'close'])
def test_every_key_of_an_order_is_required_and_no_other_is_taken(name: str):
    """Only the opening order has a time before which it is not sent."""
    for key in values()[name]:
        fields = values()
        del fields[name][key]
        with pytest.raises(InstructionError, match=f'{name} lacks {key}'):
            read_instruction(json.dumps(fields).encode())
    with pytest.raises(InstructionError, match='unknown keys'):
        read_instruction(raw(**leg(name, limit='1')))


@pytest.mark.parametrize(
    'changes',
    [
        {'extra': 1},
        {'schema': 2},
        {'schema': True},
        {'schema': '1'},
        {'id': ''},
        {'id': 'A1'},
        {'id': 'a:1'},
        {'id': 'a1\n'},
        {'id': 'a' * 33},
        {'id': 'qt-a1'},
        {'id': 7},
        {'symbol': 'fakeco'},
        {'symbol': ''},
        {'primary_exchange': 'SMART'},
        {'primary_exchange': ['NYSE']},
        {'currency': 'EUR'},
        {'shares': 0},
        {'shares': -10},
        {'shares': True},
        {'shares': '10'},
        {'shares': 10**13},
        {'reference_price': 50},
        {'reference_price': '0.00'},
        {'reference_price': '-5'},
        {'reference_price': '5e1'},
        {'reference_price': 'NaN'},
        {'reference_price': '\uff15\uff10'},
        {'max_notional': None},
        {'reference_day': '20260302'},
        {'reference_day': '2026-02-30'},
        {'open': []},
        leg('open', side='short'),
        leg('open', side=['buy']),
        leg('open', auction='noon'),
        leg('close', auction=None),
        leg('open', not_before='2026-03-03T09:00:00'),
        leg('open', not_before='2026-03-03 09:00:00-05:00'),
        leg('open', send_by='2026-03-03T25:00:00-05:00'),
        leg('close', send_by='2026-03-05T15:30:00-25:00'),
    ],
)
def test_a_field_of_another_form_is_refused(changes: dict[str, Any]):
    """Each differs in one thing from a file that is accepted."""
    with pytest.raises(InstructionError) as refusal:
        read_instruction(raw(**changes))

    assert len(str(refusal.value)) < 250


@pytest.mark.parametrize(
    ('content', 'says'),
    [
        (b'', 'not JSON'),
        (b'{"schema": 1', 'not JSON'),
        (b'\xff', 'not JSON'),
        (b'[' * 16_000, 'not JSON'),
        (b'[]', 'must be an object'),
        (raw().replace(b'"shares": 10', b'"shares": 10.0'), 'not a whole number'),
        (raw().replace(b'"shares": 10', b'"shares": NaN'), 'not a whole number'),
        (raw().replace(b'"shares": 10', b'"shares": 9, "shares": 10'), 'given twice'),
    ],
)
def test_content_json_would_let_pass_is_refused(content: bytes, says: str):
    """Python's reader keeps the last of two keys and takes NaN for a number."""
    with pytest.raises(InstructionError, match=says):
        read_instruction(content)


def test_the_value_may_equal_its_maximum_and_not_exceed_it():
    """The maximum is compared exactly."""
    assert read_instruction(raw(max_notional='500')).value == Decimal(500)
    with pytest.raises(InstructionError, match='more than max_notional'):
        read_instruction(raw(max_notional='499.999999'))


@pytest.mark.parametrize(
    ('changes', 'says'),
    [
        (leg('close', side='buy'), 'other side'),
        ({'reference_day': '2026-03-03'}, 'reference_day must be before'),
        (leg('close', session='2026-03-02'), 'must come after'),
        (leg('close', session='2026-03-03', auction='open'), 'must come after'),
        (leg('open', not_before='2026-03-03T09:20:00-05:00'), 'not_before must be'),
        (leg('open', not_before='2026-03-02T15:00:00-05:00'), "session's day"),
        (leg('close', send_by='2026-03-04T15:30:00-05:00'), "session's day"),
        # 23:30 in New York is already the next day in UTC.
        (leg('close', send_by='2026-03-05T04:30:00+00:00'), "session's day"),
    ],
)
def test_fields_that_contradict_each_other_are_refused(
    changes: dict[str, Any], says: str
):
    """A day order sent on an earlier day would fill in that day's auction."""
    with pytest.raises(InstructionError, match=says):
        read_instruction(raw(**changes))


def test_an_instruction_may_open_and_close_on_one_day_but_not_backwards():
    """The day's opening auction comes before its closing one."""
    day = {'session': '2026-03-03', 'send_by': '2026-03-03T15:30:00-05:00'}
    read_instruction(raw(**leg('close', **day)))

    backwards = leg('open', auction='close') | leg('close', auction='open', **day)
    with pytest.raises(InstructionError, match='must come after'):
        read_instruction(raw(**backwards))


@pytest.mark.parametrize(
    ('changes', 'says'),
    [
        ({'reference_day': '2026-03-01'}, 'reference_day is not a session'),
        (
            leg('close', session='2026-04-03', send_by='2026-04-03T15:30:00-04:00'),
            'close.session is not a session',
        ),
        (
            leg('close', session='2099-03-05', send_by='2099-03-05T15:30:00-05:00'),
            'calendar covers',
        ),
    ],
)
def test_days_without_a_session_are_refused(changes: dict[str, Any], says: str):
    """A Sunday, Good Friday and a year the calendar does not reach."""
    with pytest.raises(InstructionError, match=says):
        check_calendar(read_instruction(raw(**changes)))


@pytest.mark.parametrize(
    ('session', 'auction', 'last', 'late'),
    [
        ('2026-03-05', 'open', '09:26:00-05:00', '09:26:01-05:00'),
        ('2026-03-05', 'close', '15:40:00-05:00', '15:40:01-05:00'),
        # Daylight saving time began on March 8.
        ('2026-03-09', 'open', '09:26:00-04:00', '09:26:00-05:00'),
        ('2026-03-09', 'close', '15:40:00-04:00', '15:40:00-05:00'),
        # The day after Thanksgiving closes at 13:00.
        ('2026-11-27', 'open', '09:26:00-05:00', '09:26:01-05:00'),
        ('2026-11-27', 'close', '12:40:00-05:00', '12:40:01-05:00'),
    ],
)
def test_no_order_may_be_sent_after_the_last_moment_for_its_auction(
    session: str, auction: str, last: str, late: str
):
    """Four minutes before the open and twenty before the close, as that day has them."""
    order = {'session': session, 'auction': auction}
    check_calendar(
        read_instruction(raw(**leg('close', **order, send_by=f'{session}T{last}')))
    )

    with pytest.raises(InstructionError, match='after the last moment'):
        check_calendar(
            read_instruction(raw(**leg('close', **order, send_by=f'{session}T{late}')))
        )


def test_the_opening_order_is_held_to_its_last_moment_too():
    """The same rule, on the other order."""
    late = read_instruction(raw(**leg('open', send_by='2026-03-03T09:27:00-05:00')))

    with pytest.raises(InstructionError, match=r'open.send_by .* 09:26 Eastern'):
        check_calendar(late)


@pytest.mark.parametrize(
    ('send_by', 'says'),
    [
        ('09:29:59', 'must be after the opening auction'),
        ('09:30:00', 'must be after the opening auction'),
        ('09:30:01', ''),
    ],
)
def test_a_closing_order_can_be_sent_only_after_the_opening_auction(
    send_by: str, says: str
):
    """Its shares are those the opening order filled, so before that there are none."""
    day = {'session': '2026-03-03', 'send_by': f'2026-03-03T{send_by}-05:00'}
    instruction = read_instruction(raw(**leg('close', **day)))

    if says:
        with pytest.raises(InstructionError, match=says):
            check_calendar(instruction)
    else:
        check_calendar(instruction)


def test_a_closing_order_of_a_later_day_may_be_sent_before_the_open():
    """Opened at one close, closed at the next open."""
    opening = {
        'auction': 'close',
        'not_before': '2026-03-03T09:45:00-05:00',
        'send_by': '2026-03-03T15:30:00-05:00',
    }
    ending = {
        'auction': 'open',
        'session': '2026-03-04',
        'send_by': '2026-03-04T09:20:00-05:00',
    }

    check_calendar(
        read_instruction(raw(**leg('open', **opening), **leg('close', **ending)))
    )


@pytest.mark.parametrize(
    ('name', 'field', 'time'),
    [
        ('close', 'send_by', '9999-12-31T23:59:59-12:00'),
        ('close', 'send_by', '9999-12-31T23:00:00-05:00'),
        ('open', 'send_by', '0001-01-01T00:00:00+00:00'),
        ('open', 'not_before', '0001-01-01T00:00:00+14:00'),
    ],
)
def test_a_time_at_the_end_of_the_years_is_refused_by_its_name(
    name: str, field: str, time: str
):
    """Python cannot move such a time into another zone."""
    with pytest.raises(InstructionError, match=rf'{name}\.{field} is not a time'):
        read_instruction(raw(**leg(name, **{field: time})))


def test_an_auction_takes_place_at_that_days_open_or_close():
    """An early close moves the closing auction."""
    moment = datetime(2026, 11, 27, 12, tzinfo=UTC)

    opens = Leg(Side.BUY, date(2026, 11, 27), Auction.OPEN, moment)
    closes = Leg(Side.BUY, date(2026, 11, 27), Auction.CLOSE, moment)

    assert auction_time(opens) == datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    assert auction_time(closes) == datetime(2026, 11, 27, 18, tzinfo=UTC)
