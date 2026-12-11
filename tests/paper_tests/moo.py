"""Paper command: a market-on-open order, and whether it survives a disconnect (design 9, 9.1).

Run the stages in this order, with IB Gateway logged in to the paper account
and its Read-Only API setting turned off:

1. `python -m tests.paper_tests.moo place` after the close, or on a weekend.
   It sends one share of SPY at the next open and leaves it resting.
2. Disconnect, restart the Gateway or log out and in again, then
   `python -m tests.paper_tests.moo check`. Repeat for each of the three.
3. `python -m tests.paper_tests.moo cancel` to take the order back, or leave
   it to fill and run `check` again after the open.
"""

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
lazy from collections.abc import Sequence
lazy from typing import Any

from tests.paper_tests import common, gateway
from tests.paper_tests.common import Fact, PaperOnlyError, checked_facts, write_result

REFERENCE_PREFIX = 'qt-paper-'
STAGE_FILE = 'moo-stage.json'
_SETTLE_SECONDS = 10
_STEP_SECONDS = 0.5

PLACE_FIELDS = frozenset({'sent', 'status', 'error_code', 'listed_open_after_sending'})
CHECK_FIELDS = frozenset(
    {'listed_open', 'open_status', 'listed_completed', 'completed_status', 'holds_spy'}
)
CANCEL_FIELDS = frozenset(
    {'open_orders', 'status_after_cancel', 'still_open_after_cancel'}
)


def ours(trades: Sequence[Any], reference: str | None = None) -> list[Any]:
    """Return the trades these commands sent: all of them, or the one with a reference."""
    return [
        trade
        for trade in trades
        if trade.order.orderRef.startswith(REFERENCE_PREFIX)
        and (reference is None or trade.order.orderRef == reference)
    ]


def stage_path() -> Any:
    """Return where the reference of the resting order is kept between stages."""
    return common.RESULTS / STAGE_FILE


def read_stage() -> str:
    """Return the reference of the order `place` sent, or stop if there is none."""
    path = stage_path()
    if not path.is_file():
        message = 'no order was placed by `moo place`, or it was already cancelled'
        raise PaperOnlyError(message)
    return str(json.loads(path.read_text(encoding='utf-8'))['reference'])


def settle(ib: Any, trade: Any) -> None:
    """Wait a few seconds for IB's first answer to an order or a cancel."""
    waited = 0.0
    while (
        trade.orderStatus.status in {'PendingSubmit', 'PendingCancel'}
        and waited < _SETTLE_SECONDS
    ):
        ib.sleep(_STEP_SECONDS)
        waited += _STEP_SECONDS


def last_error(trade: Any) -> int | None:
    """Return the last error code IB attached to a trade, if any."""
    codes = [entry.errorCode for entry in trade.log if entry.errorCode]
    return codes[-1] if codes else None


def place(ib: Any, settings: common.Settings, *, now: datetime) -> dict[str, Fact]:
    """Send one share of SPY at the open and report IB's first answer."""
    from ib_async import Order, Stock

    if ours(ib.reqAllOpenOrders()) or stage_path().is_file():
        message = 'an order of these commands is still open; run `moo cancel` first'
        raise PaperOnlyError(message)
    gateway.confirm(settings, 'Send a BUY of 1 share of SPY at the next open?')
    (contract,) = ib.qualifyContracts(Stock('SPY', 'SMART', 'USD'))
    if contract is None:
        message = 'IB did not recognise the SPY contract'
        raise PaperOnlyError(message)
    reference = f'{REFERENCE_PREFIX}{now.strftime("%Y%m%dT%H%M%SZ")}'
    order = Order(
        action='BUY',
        totalQuantity=Decimal(1),
        orderType='MKT',
        tif='OPG',
        account=settings.account,
        orderRef=reference,
    )
    # The reference is written down before the order leaves, so a crash cannot lose it.
    common.RESULTS.mkdir(exist_ok=True)
    stage_path().write_text(json.dumps({'reference': reference}), encoding='utf-8')
    trade = ib.placeOrder(contract, order)
    settle(ib, trade)
    return {
        'sent': True,
        'status': trade.orderStatus.status,
        'error_code': last_error(trade),
        'listed_open_after_sending': bool(ours(ib.reqAllOpenOrders(), reference)),
    }


def check(ib: Any, settings: common.Settings) -> dict[str, Fact]:
    """Report whether the order `place` sent is still listed, and how."""
    reference = read_stage()
    still_open = ours(ib.reqAllOpenOrders(), reference)
    completed = ours(ib.reqCompletedOrders(apiOnly=False), reference)
    holds = any(
        position.contract.symbol == 'SPY' and position.position
        for position in ib.positions(settings.account)
    )
    return {
        'listed_open': bool(still_open),
        'open_status': still_open[0].orderStatus.status if still_open else None,
        'listed_completed': bool(completed),
        'completed_status': completed[0].orderStatus.status if completed else None,
        'holds_spy': holds,
    }


def cancel(ib: Any, settings: common.Settings) -> dict[str, Fact]:
    """Cancel every open order these commands sent, and forget the stage.

    It needs no stage file, so it also cleans up after a `place` that was
    interrupted.
    """
    still_open = ours(ib.reqAllOpenOrders())
    if not still_open:
        stage_path().unlink(missing_ok=True)
        return {
            'open_orders': 0,
            'status_after_cancel': None,
            'still_open_after_cancel': 0,
        }
    gateway.confirm(
        settings, f'Cancel {len(still_open)} resting order(s) of these commands?'
    )
    for trade in still_open:
        ib.cancelOrder(trade.order)
    for trade in still_open:
        settle(ib, trade)
    left = len(ours(ib.reqAllOpenOrders()))
    if not left:
        stage_path().unlink(missing_ok=True)
    return {
        'open_orders': len(still_open),
        'status_after_cancel': still_open[0].orderStatus.status,
        'still_open_after_cancel': left,
    }


def main(argv: list[str]) -> None:
    """Run one stage of this command."""
    stage = gateway.stage(frozenset({'place', 'check', 'cancel'}), argv)
    now = datetime.now(UTC)
    try:
        settings = gateway.load_settings()
        with gateway.paper_gateway(settings, orders=stage != 'check') as (ib, _):
            if stage == 'place':
                facts, fields = place(ib, settings, now=now), PLACE_FIELDS
            elif stage == 'check':
                facts, fields = check(ib, settings), CHECK_FIELDS
            else:
                facts, fields = cancel(ib, settings), CANCEL_FIELDS
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    write_result(
        'moo', stage, checked_facts(facts, allowed=fields, settings=settings), now=now
    )


if __name__ == '__main__':
    main(['tests.paper_tests.moo', *sys.argv[1:]])
