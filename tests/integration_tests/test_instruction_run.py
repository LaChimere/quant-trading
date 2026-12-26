"""The `instructions` command against a simulated IB (design section 4.11).

These are the ordinary ways, and what a person can ask for.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from quant_trading.instruction_broker.port import (
    Availability,
    DailyBar,
    OrderEvent,
    Problem,
    Timing,
)
from quant_trading.instructions.command import make_pass
from quant_trading.instructions.records import Kind
from quant_trading.instructions.store import Switch
from quant_trading.orders.planning import Side
from quant_trading.run.lock import RunLock, lock_path
from tests.simulation.instruction_broker import SimulatedReply
from tests.simulation.instruction_desk import (
    CLOSING,
    OPENING,
    STOCKS,
    Desk,
    at,
    closing_out,
    give,
    opened,
    order_pair,
    stays_wrong,
)
from tests.simulation.instructions import ACCOUNT, CONFIG, symbol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    """Return a desk with an empty ledger for sending."""
    made = Desk(tmp_path)
    made.begin()
    return made


_NINE = '2026-03-03T09:00:00-05:00'


# The whole way


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('auction', ['open', 'close'])
@pytest.mark.parametrize('end', ['open', 'close'])
def test_a_position_is_opened_and_closed_in_either_auction(
    desk: Desk, side: str, auction: str, end: str
):
    """Each direction and each pair of auctions sends two orders and ends by itself."""
    market = desk.market
    give(desk, **order_pair(side, auction, end))
    first = '2026-03-03 09:05' if auction == 'open' else '2026-03-03 09:50'
    desk.lend(first)
    assert desk.run(first) == []
    clock = {'open': '09:30', 'close': '16:00'}
    market.fill(OPENING, at(f'2026-03-03 {clock[auction]}'))
    assert desk.run(f'2026-03-03 {"09:31" if auction == "open" else "16:01"}') == []
    market.next_day()
    before, start = ('09:04', '09:05') if end == 'open' else ('09:40', '09:41')
    assert desk.run(f'2026-03-05 {before}') == []
    assert market.refs == []
    assert desk.run(f'2026-03-05 {start}') == []
    assert market.refs == [CLOSING]
    assert desk.run('2026-03-05 09:25') == [] if end == 'open' else True
    market.fill(CLOSING, at(f'2026-03-05 {clock[end]}'))
    assert desk.run(f'2026-03-05 {"09:31" if end == "open" else "16:01"}') == []
    opening, closing = market.sent
    assert (opening.side, closing.side) == (
        (Side.BUY, Side.SELL) if side == 'buy' else (Side.SELL, Side.BUY)
    )
    assert (opening.timing, closing.timing) == (Timing(auction), Timing(end))
    assert (opening.shares, closing.shares) == (10, 10)
    result = desk.results['a1']
    assert result['finished'] == 'closed'
    assert result['timing']['open_in_time'] is True
    assert result['timing']['close_as_planned'] is True
    assert result['live_possible'] is True
    assert not any(market.holdings.values())


def test_a_partly_filled_opening_is_closed_for_what_it_filled(desk: Desk):
    """The shares of the closing order are the proven count and nothing else."""
    give(desk, **order_pair(last='2026-03-03'))
    desk.run('2026-03-03 09:05')
    desk.market.fill(OPENING, at('2026-03-03 09:30'), 4)
    desk.market.end(OPENING)
    assert desk.run('2026-03-03 09:31') == []
    assert desk.run('2026-03-03 09:41') == []
    assert [request.shares for request in desk.market.sent] == [10, 4]
    desk.market.fill(CLOSING, at('2026-03-03 16:00'))
    assert desk.run('2026-03-03 16:01') == []
    assert desk.results['a1']['finished'] == 'closed'


def test_an_opening_that_filled_nothing_ends_without_a_closing(desk: Desk):
    """A proven zero ends the instruction."""
    give(desk)
    desk.run('2026-03-03 09:05')
    desk.market.end(OPENING)
    assert desk.run('2026-03-03 09:31') == []
    assert desk.results['a1']['finished'] == 'nothing was opened'
    assert desk.run('2026-03-05 09:41') == []
    assert len(desk.market.sent) == 1


def test_nothing_to_do_opens_no_connection(desk: Desk):
    """IB is asked for a due order, and for as long as an instruction is not finished."""
    assert desk.run('2026-03-03 08:59') == []
    give(desk)
    desk.run('2026-03-03 08:59')
    assert desk.market.sessions == 0
    assert desk.beat['gateway'] == 'not needed'
    assert desk.beat['checked'] is False
    desk.run('2026-03-03 09:05')
    assert desk.beat['checked'] is True
    desk.market.fill(OPENING, at('2026-03-03 09:30'))
    for moment, looks in (
        ('2026-03-03 22:30', True),
        ('2026-03-03 22:31', False),
        ('2026-03-04 08:30', True),
        ('2026-03-07 10:00', False),
    ):
        before = desk.market.sessions
        desk.run(moment)
        assert (desk.market.sessions > before) is looks, moment


def test_a_finished_instruction_is_watched_for_some_days(desk: Desk):
    """That IB cannot be asked then is no alarm, because nothing is known to be open."""
    closing_out(desk)
    desk.market.fill(CLOSING, at('2026-03-03 16:00'))
    assert desk.run('2026-03-03 16:01') == []
    before = desk.market.sessions
    assert desk.run('2026-03-04 10:00') == []
    assert desk.market.sessions == before + 1
    desk.market.port = 'refused the connection'
    assert desk.run('2026-03-04 10:01') == []
    assert desk.run('2026-03-09 10:00') == []
    assert desk.beat['gateway'] == 'not needed'


# Opening


def test_an_opening_is_not_begun_without_time_to_send_it(desk: Desk):
    """Less than one request's time before its last moment it is left to expire."""
    give(desk)
    assert desk.run('2026-03-03 09:19:50') == []
    assert desk.market.sessions == 0
    assert desk.run('2026-03-03 09:20') == []
    assert desk.kinds() == [Kind.EXPIRED]


@pytest.mark.parametrize(
    ('case', 'reason'),
    [
        ('position', 'the account already holds or trades this stock'),
        ('order', 'the account already holds or trades this stock'),
        ('limit', 'the order is worth more than limits.per_order'),
    ],
)
def test_a_stock_that_is_in_use_or_too_much_is_skipped(
    desk: Desk, case: str, reason: str
):
    """What belongs to no instruction is an alarm as well, until a person has seen to it."""
    market = desk.market
    if case == 'position':
        market.holdings[900] = 1
    if case == 'order':
        market.foreign(900)
    give(desk, shares=21 if case == 'limit' else 10, max_notional='7300')
    desk.run('2026-03-03 09:05')
    assert market.sent == []
    result = desk.results['a1']
    assert (result['decision'], result['reason']) == ('skipped', reason)
    if case == 'limit':
        assert desk.wrong == set()
        return
    assert desk.wrong == {'stock'}
    desk.run('2026-03-03 23:30')
    assert desk.wrong == {'stock'}
    assert desk.ask('--acknowledge', '--reason', 'seen')[0] == 0
    assert desk.run('2026-03-03 23:31') == []


def test_the_limits_count_every_unfinished_instruction(desk: Desk):
    """A fourth instruction finds the number of positions reached."""
    for number in range(4):
        give(desk, f's{number}', symbol=symbol(number))
    assert desk.run('2026-03-03 09:05') == []
    decisions = [row['decision'] for row in desk.results.values()]
    assert decisions.count('claimed') == 3
    assert desk.results['s3']['reason'] == 'limits.positions is reached'


def test_an_order_that_sells_first_needs_shares_to_borrow(desk: Desk):
    """Three times the shares, on a list that can be read. A buy needs no list."""
    give(desk, **order_pair('sell'))
    desk.lend('2026-03-03 09:00', shares=29)
    assert desk.run('2026-03-03 09:05') == []
    assert desk.results['a1']['reason'] == 'too few shares can be borrowed'
    give(desk, 'b1', symbol=symbol(0), **order_pair('sell'))
    desk.config.borrow_list.write_text('{', encoding='utf-8')
    desk.run('2026-03-03 09:06')
    assert desk.wrong == {'lists'}
    desk.run('2026-03-03 23:30')
    assert desk.wrong == {'lists'}
    desk.lend('2026-03-03 23:30')
    assert desk.run('2026-03-03 23:31') == []
    assert desk.market.sent == []
    give(desk, 'c1', symbol=symbol(1), **order_pair('buy', 'close'))
    desk.config.borrow_list.unlink()
    assert desk.run('2026-03-03 23:32') == []


@pytest.mark.parametrize(
    ('rows', 'expected'),
    [
        ([{'symbol': 'FAKECO', 'triggered_at': _NINE}], (True, False)),
        ([], (False, True)),
        ([{'symbo': 'FAKECO', 'triggered_at': _NINE}], (None, None)),
        (
            [{'symbol': 'FAKECO', 'triggered_at': '2026-03-03T11:00:00-05:00'}],
            (None, None),
        ),
        ([{'symbol': 'FAKECO', 'triggered_at': ACCOUNT}], (None, None)),
    ],
)
def test_a_restriction_marks_the_result_and_decides_nothing(
    desk: Desk, rows: list[dict[str, str]], expected: tuple[bool | None, bool | None]
):
    """A row that cannot be read leaves it open whether the stock is on the list."""
    give(desk, **order_pair('sell'))
    desk.lend('2026-03-03 09:00')
    generated = at('2026-03-03 09:00').isoformat()
    desk.write_list(desk.config.restricted_list, generated, rows)
    desk.run('2026-03-03 09:05')
    result = desk.results['a1']
    assert desk.market.refs == [OPENING]
    listed = result['borrow']['restricted'].get('listed')
    assert (listed, result['live_possible']) == expected
    assert ACCOUNT not in desk.config.results.read_text(encoding='utf-8')


def test_what_ib_says_of_borrowing_is_recorded(desk: Desk):
    """The ticks decide nothing."""
    desk.market.borrow[STOCKS[0]] = Availability(1.0, 0.0, (Problem(354, 'x'),))
    give(desk, **order_pair('sell'))
    desk.lend('2026-03-03 09:00')
    assert desk.run('2026-03-03 09:05') == []
    assert desk.results['a1']['borrow']['ticks'] == {
        'shortable': 1.0,
        'shares': 0.0,
        'errors': [354],
    }


def test_a_held_opening_is_taken_back_at_its_last_moment(desk: Desk):
    """The end is proven by IB's record on a later pass. Until then it is an alarm."""
    market = desk.market
    held = OrderEvent(
        at('2026-03-03 09:05'), 0, 0, 'PreSubmitted', 'locate', error=Problem(404, 'x')
    )
    market.responses[OPENING] = SimulatedReply((held,))
    market.cancel_responses[OPENING] = SimulatedReply()
    give(desk, **order_pair('sell'))
    desk.lend('2026-03-03 09:00')
    assert desk.run('2026-03-03 09:05') == []
    assert desk.run('2026-03-03 09:19') == []
    desk.run('2026-03-03 09:20')
    desk.run('2026-03-03 09:21')
    assert len(market.cancelled) == 2
    assert desk.wrong == {'cancel-unconfirmed'}
    market.end(OPENING)
    assert desk.run('2026-03-03 09:22') == []
    result = desk.results['a1']
    assert result['finished'] == 'nothing was opened'
    assert result['orders'][0]['held'] is True


def test_an_opening_left_over_after_its_auction_is_taken_back(desk: Desk):
    """An order that waits for its auction is not cancelled before it."""
    give(desk)
    desk.run('2026-03-03 09:05')
    assert desk.run('2026-03-03 09:34') == []
    assert desk.market.cancelled == []
    desk.run('2026-03-03 09:35')
    assert len(desk.market.cancelled) == 1
    assert desk.run('2026-03-03 09:36') == []
    assert desk.results['a1']['finished'] == 'nothing was opened'


# Closing


def test_a_closing_order_is_verified_in_the_pass_that_sends_it(desk: Desk):
    """An answer is no proof. The order has to be in IB's list as it was sent."""
    opened(desk)
    assert desk.run('2026-03-03 09:41') == []
    order = desk.orders()[1]
    assert [step.kind for step in order.steps] == ['answered', 'listed']
    assert order.perm_id == 1002


def test_a_position_that_waits_for_its_day_is_looked_at_and_left_alone(desk: Desk):
    """Between its two sessions a position is compared with the fills, and that is all."""
    opened(desk, closing_='open')
    desk.market.next_day()
    assert desk.run('2026-03-04 09:41') == []
    assert desk.run('2026-03-04 15:59') == []
    desk.market.holdings[900] = 9
    desk.run('2026-03-04 16:00')
    assert desk.wrong == {'position'}
    desk.run('2026-03-04 23:30')
    assert desk.wrong == {'position'}
    desk.market.holdings[900] = 10
    assert desk.run('2026-03-05 09:05') == []
    assert desk.market.refs == [CLOSING]


# Stopping


def test_a_stop_opens_nothing_and_leaves_closing_orders(desk: Desk):
    """The openings are taken back. A closing order is still sent."""
    opened(desk)
    give(desk, 'b1', symbol=symbol(0), **order_pair(opening='close'))
    status, _ = desk.ask('--halt', '--reason', 'a test', when='2026-03-03 09:50')
    assert status == 0
    assert desk.market.refs == [CLOSING]
    assert desk.market.cancelled == []
    assert desk.beat['switch'] == 'halt'
    assert desk.run('2026-03-03 10:00') == []
    assert desk.beat['waiting'] == 1
    assert desk.ask('--resume', '--reason', 'done')[0] == 0
    assert desk.market.refs == [CLOSING, 'pi-b1-o']


def test_a_stop_is_an_alarm_until_the_end_of_each_opening_is_proven(desk: Desk):
    """The request to cancel is no proof, and neither is an empty list."""
    give(desk)
    desk.run('2026-03-03 09:05')
    desk.market.cancel_responses[OPENING] = SimulatedReply()
    assert desk.ask('--halt', '--reason', 'a test', when='2026-03-03 09:06')[0] == 1
    stays_wrong(desk, 'cancel-unconfirmed', sent=1)


def test_a_stop_looks_at_any_time_of_day(desk: Desk):
    """An opening that can still fill is taken back before the usual hours and after."""
    pair = order_pair(opening='close')
    give(desk, **pair)
    desk.run('2026-03-03 09:50')
    desk.ask('--halt', '--reason', 'a test', when='2026-03-07 03:00')
    assert len(desk.market.cancelled) == 1


def test_a_first_run_and_a_resume_make_a_whole_pass(tmp_path: Path):
    """What is due goes out, as the README warns."""
    desk = Desk(tmp_path)
    give(desk)
    assert desk.ask('--first-run', when='2026-03-03 09:05')[0] == 0
    assert desk.market.refs == [OPENING]
    assert desk.ask('--first-run')[0] == 1


# What a person asks for


def test_a_person_can_close_shares_that_are_left(desk: Desk):
    """The order goes out at the market, and the instruction stays with the person."""
    closing_out(desk)
    desk.market.end(CLOSING)
    desk.run('2026-03-03 09:45')
    assert desk.wrong == {'close-not-filled'}
    why = ('--reason', 'looked at IB')
    status, line = desk.ask('--close', 'a1', '--shares', '11', *why)
    assert (status, line) == (1, 'refused: at most 10 shares are confirmed to be left')
    assert desk.ask('--close', 'a1', '--shares', '4', *why)[0] == 0
    request = desk.market.sent[-1]
    assert (request.order_ref, request.side, request.shares, request.timing) == (
        'pi-a1-p1',
        Side.SELL,
        4,
        Timing.DAY,
    )
    assert desk.ask('--close', 'a1', '--shares', '6', *why)[0] == 1
    desk.market.fill('pi-a1-p1', desk.now)
    assert desk.ask('--close', 'a1', '--shares', '7', *why)[0] == 1
    assert desk.ask('--close', 'a1', '--shares', '6', *why)[0] == 0
    desk.market.fill('pi-a1-p2', desk.now)
    assert desk.ask('--close', 'a1', '--shares', '1', *why)[0] == 1
    desk.run('2026-03-03 10:30')
    assert desk.wrong == {'close-not-filled', 'closed-by-person'}
    assert desk.ask('--finish', 'a1', *why)[0] == 0
    assert desk.run('2026-03-03 10:31') == []
    assert desk.market.holdings[900] == 0


def test_a_persons_order_ends_the_automatic_handling(desk: Desk):
    """After it the program does not send its own closing order any more."""
    opened(desk)
    why = ('--reason', 'early')
    assert (
        desk.ask('--close', 'a1', '--shares', '4', *why, when='2026-03-03 09:35')[0]
        == 0
    )
    desk.market.fill('pi-a1-p1', desk.now)
    desk.run('2026-03-03 09:41')
    stays_wrong(desk, 'closed-by-person', sent=2)


def _at(moment: str) -> Callable[[Desk], None]:
    def change(desk: Desk) -> None:
        desk.now = at(f'2026-03-03 {moment}')

    return change


def _holding(shares: int) -> Callable[[Desk], None]:
    def change(desk: Desk) -> None:
        desk.market.holdings[900] = shares

    return change


def _foreign(desk: Desk) -> None:
    desk.market.foreign(900)


def _refuse_connections(desk: Desk) -> None:
    desk.market.port = 'refused the connection'


@pytest.mark.parametrize(
    ('spoil', 'reason'),
    [
        (_at('16:00'), 'session is not under way'),
        (_holding(3), 'IB shows a position of 3'),
        (_holding(-10), 'IB shows a position of -10'),
        (_foreign, 'has an open order'),
        (_at('09:30'), 'clock is behind'),
        (_refuse_connections, 'IB could not be asked'),
    ],
)
def test_a_persons_order_is_checked_like_any_other(
    desk: Desk, spoil: Callable[[Desk], object], reason: str
):
    """It only closes, within the session, and with a clock that can be trusted."""
    closing_out(desk)
    desk.market.end(CLOSING)
    desk.run('2026-03-03 09:45')
    spoil(desk)
    status, line = desk.ask('--close', 'a1', '--shares', '4', '--reason', 'x')
    assert status == 1
    assert reason in line
    assert len(desk.market.sent) == 2


def test_a_person_can_end_only_what_ib_shows_to_be_over(desk: Desk):
    """The program looks for itself. A word alone ends nothing."""
    give(desk)
    desk.run('2026-03-03 09:05')
    why = ('--reason', 'I believe so')
    status, line = desk.ask('--finish', 'a1', *why)
    assert (status, 'lists an order' in line) == (1, True)
    desk.market.fill(OPENING, at('2026-03-03 09:30'))
    status, line = desk.ask('--finish', 'a1', *why, when='2026-03-03 09:35')
    assert (status, 'shows a position' in line) == (1, True)
    assert desk.beat['unfinished'] == ['a1']
    assert desk.ask('--finish', 'b1', *why)[0] == 1
    desk.market.port = 'refused the connection'
    assert desk.ask('--finish', 'a1', *why)[0] == 1
    assert desk.beat['unfinished'] == ['a1']


def test_a_reason_stays_in_the_ledger(desk: Desk):
    """Neither the heartbeat nor the results repeat what a person writes."""
    closing_out(desk)
    desk.market.end(CLOSING)
    desk.run('2026-03-03 09:45')
    words = 'asked DU0000001 about it'
    desk.market.holdings[900] = 0
    for options in (
        ('--halt',),
        ('--resume',),
        ('--acknowledge',),
        ('--finish', 'a1'),
    ):
        assert desk.ask(*options, '--reason', words)[0] in {0, 1}
    desk.run('2026-03-03 09:50')
    for path in (desk.config.heartbeat, desk.config.results):
        assert 'asked' not in path.read_text(encoding='utf-8')
    assert words.encode() in desk.config.ledger.read_bytes()


@pytest.mark.parametrize(
    'options',
    [
        ('--finish', '', '--reason', 'x'),
        ('--finish', ''),
        ('--close', '', '--shares', '1', '--reason', 'x'),
        ('--close', 'a1', '--reason', 'x'),
        ('--close', 'a1', '--shares', '0', '--reason', 'x'),
        ('--shares', '1'),
        ('--shares', '0'),
        ('--reason', ''),
        ('--reason', 'x'),
        ('--halt',),
        ('--halt', '--reason', ' '),
        ('--resume', '--reason', ''),
        ('--acknowledge',),
        ('--reset-clock', '--reason', ''),
        ('--halt', '--resume', '--reason', 'x'),
        ('--dry-run', '--reason', 'x'),
        ('--dry-run', '--first-run'),
    ],
)
def test_wrong_options_are_never_a_pass(desk: Desk, options: tuple[str, ...]):
    """An empty value is a value, so that no slip turns a command into a trading pass."""
    give(desk)
    assert desk.ask(*options, when='2026-03-03 09:05')[0] == 2
    assert desk.market.sessions == 0


@pytest.mark.parametrize('option', ['--flatten', '--settle'])
def test_the_former_commands_are_gone(desk: Desk, option: str):
    """The program no longer closes everything, and takes nobody's word for a fill."""
    with pytest.raises(SystemExit) as stopped:
        desk.ask(option, '--reason', 'x', when='2026-03-03 09:05')
    assert stopped.value.code == 2


# The clock


def test_a_clock_behind_sends_nothing(desk: Desk):
    """Neither an opening nor a closing order leaves until the clock has caught up."""
    opened(desk)
    give(desk, 'b1', symbol=symbol(0), **order_pair(opening='close'))
    desk.run('2026-03-03 09:35')
    desk.run('2026-03-03 09:34')
    assert desk.wrong == {'clock'}
    assert desk.beat['clock'] == 'behind'
    desk.tools.clock()
    assert desk.run('2026-03-03 09:50') == []
    assert desk.market.refs == [CLOSING, 'pi-b1-o']


def test_a_person_can_start_a_new_count_of_the_clock(desk: Desk):
    """After a clock ran ahead and is right again. Before that it is refused."""
    closing = ('--reset-clock', '--reason', 'compared')
    assert desk.ask(*closing)[0] == 1
    opened(desk)
    desk.run('2026-03-03 09:39')
    desk.run('2026-03-03 09:38')
    assert desk.ask(*closing)[0] == 0
    assert desk.run('2026-03-03 09:38') == []
    assert desk.run('2026-03-03 09:41') == []


# The ledger, the lock and the files


def test_sending_needs_a_ledger_a_person_asked_for(tmp_path: Path):
    """A lost ledger is never replaced by an empty one."""
    desk = Desk(tmp_path)
    give(desk)
    status, line = desk.ask(when='2026-03-03 09:05')
    assert status == 1
    assert 'no ledger for sending' in line
    assert desk.beat['alarm'] == [line]
    assert desk.market.sessions == 0


def test_another_process_with_the_lock_is_told_apart(desk: Desk):
    """The pass writes no heartbeat then. A stop is recorded all the same."""
    before = desk.beat
    with RunLock.acquire(lock_path(desk.config.locks, ACCOUNT)):
        assert make_pass(desk.config, desk.tools)[0] == 3
    assert desk.beat == before


def test_a_changed_or_bad_file_is_an_alarm_while_it_is_there(desk: Desk):
    """The recorded content stands, and a name from outside becomes a code."""
    path = give(desk)
    desk.run('2026-03-03 08:30')
    give(desk, shares=9)
    bad = desk.config.instructions / f'{ACCOUNT}.json'
    bad.write_text('{', encoding='utf-8')
    desk.run('2026-03-03 09:05')
    assert desk.wrong == {'file'}
    assert len(desk.beat['issues']) == 2
    assert desk.market.sent == []
    assert ACCOUNT not in desk.config.heartbeat.read_text(encoding='utf-8')
    bad.unlink()
    path.unlink()
    assert desk.run('2026-03-03 09:06') == []


def test_a_folder_that_cannot_be_read_holds_no_closing_order_back(desk: Desk):
    """What is open does not depend on the files any more."""
    opened(desk)
    folder = desk.config.instructions
    folder.rename(folder.with_name('away'))
    desk.run('2026-03-03 09:41')
    assert desk.wrong == {'folder'}
    assert desk.market.refs == [CLOSING]


def test_a_failure_to_write_is_kept_as_an_alarm(desk: Desk):
    """It ends when the results are written again, and stays among the recent alarms."""
    give(desk)
    desk.config.results.unlink()
    desk.config.results.mkdir()
    desk.run('2026-03-03 08:30')
    assert desk.wrong == {'results'}
    desk.config.results.rmdir()
    assert desk.run('2026-03-03 08:31') == []
    assert len(desk.beat['recent_alarms']) == 1


def test_an_unexpected_failure_still_leaves_a_heartbeat(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
):
    """The next whole pass ends the alarm."""

    def fail(*_: object, **__: object) -> None:
        raise ZeroDivisionError

    give(desk)
    with monkeypatch.context() as patch:
        patch.setattr(desk.market, 'positions', fail)
        desk.run('2026-03-03 09:05')
    assert desk.wrong == {'stopped'}
    assert desk.run('2026-03-03 09:06') == []


# The results


def test_the_results_hold_prices_costs_and_times(desk: Desk):
    """Commissions and prices that come late are taken in all evening."""
    market = desk.market
    closing_out(desk, 'sell')
    market.fill(CLOSING, at('2026-03-03 16:00'), price='51')
    whole = market.fills[1]
    market.fills[1] = replace(whole, commission_and_fees=None)
    assert desk.run('2026-03-03 16:10') == []
    assert desk.results['a1']['missing'] == ['commissions', 'prices']
    day = at('2026-03-03 16:00').date()
    market.bars[STOCKS[0], 'TRADES'] = [
        DailyBar(day, Decimal(49), None, None, Decimal(51), None)
    ]
    market.fills[1] = whole
    assert desk.run('2026-03-03 16:19') == []
    assert desk.results['a1']['missing'] == ['prices']
    assert desk.run('2026-03-03 16:20') == []
    result = desk.results['a1']
    assert result['missing'] == []
    opening, closing = result['orders']
    assert opening['fills'][0]['slippage_bps'] == {'open': '-204.08', 'close': '196.08'}
    assert closing['fills'][0]['commission'] == '1.00'
    assert result['borrow_fee_estimate'] == '0.00'
    assert closing['tried_at'] == closing['answered_at'] == '2026-03-03T09:41:00-05:00'


def test_the_wait_for_the_gateway_is_told_apart_from_the_whole_wait(desk: Desk):
    """Only the time in which IB could not be asked counts for the Gateway."""
    give(desk)
    desk.market.port = 'refused the connection'
    desk.run('2026-03-03 09:05')
    assert desk.wrong == {'gateway'}
    assert desk.beat['gateway'] == 'the port refused the connection'
    desk.market.port = ''
    assert desk.run('2026-03-03 09:10') == []
    timing = desk.results['a1']['timing']
    assert timing['waited_seconds'] == 600
    assert timing['gateway_waited_seconds'] == 300


def test_an_attempt_that_failed_is_over_once_the_opening_is_decided(desk: Desk):
    """The alarm does not outlive an instruction of which nothing was sent."""
    give(desk)
    stocks, desk.market.stocks = desk.market.stocks, []
    desk.run('2026-03-03 09:05')
    assert desk.wrong == {'not-opened'}
    desk.run('2026-03-03 09:19:55')
    assert desk.wrong == {'not-opened'}
    assert desk.run('2026-03-03 09:20') == []
    assert desk.kinds() == [Kind.EXPIRED]
    desk.market.stocks = stocks
    assert desk.run(desk.now + timedelta(days=1)) == []


def test_a_switch_set_during_a_pass_stops_the_order_that_is_about_to_leave(desk: Desk):
    """The last look reads the switch again."""

    def stop() -> None:
        with desk.ledger() as ledger:
            ledger.set_switch(Switch.HALT, 'now', desk.now)

    give(desk)
    desk.market.before_guard = stop
    assert desk.run('2026-03-03 09:05') == []
    assert desk.market.sent == []
    assert desk.beat['waiting'] == 1


def test_a_configuration_can_move_the_closing_times(tmp_path: Path):
    """An order for the closing auction goes out as early as the file of settings says."""
    more = '\n[closing]\nclose_auction_from_minutes = 5\n'
    desk = Desk(tmp_path, CONFIG + more)
    desk.begin()
    opened(desk)
    assert desk.run('2026-03-03 09:35') == []
    assert desk.market.refs == [CLOSING]
