"""Paper command: a market-on-open order, and whether it survives a disconnect (design 9, 9.1).

Run the stages in this order, with IB Gateway logged in to the paper account
and its Read-Only API setting turned off:

1. `python -m tests.paper_tests.moo place` after the close, or on a weekend.
   It sends one share of SPY at the next open and leaves it resting.
2. Disconnect, restart the Gateway or log out and in again, then
   `python -m tests.paper_tests.moo check`. Repeat for each of the three.
3. `python -m tests.paper_tests.moo cancel` to take the order back. Or leave
   it to fill, run `check` after the open, which records the bought share,
   then `sell` during trading hours and `check` once more.
"""

import json
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
lazy from collections.abc import Sequence
lazy from pathlib import Path
lazy from typing import Any

from tests.paper_tests import common, gateway
from tests.paper_tests.common import Fact, PaperOnlyError, checked_facts, write_result

REFERENCE_PREFIX = f'{common.TEST_PREFIX}moo-'
STAGE_FILE = 'moo-stage.json'
_SETTLE_SECONDS = 10
_STEP_SECONDS = 0.5
_FILLED = 'Filled'
_CANCELLED = frozenset({'Cancelled', 'ApiCancelled'})

SEND_FIELDS = frozenset({'sent', 'status', 'error_code', 'listed_open_after_sending'})
CHECK_FIELDS = frozenset(
    {
        'listed_open',
        'open_status',
        'listed_completed',
        'completed_status',
        'holds_spy',
        'share_recorded',
        'sell_status',
    }
)
CANCEL_FIELDS = frozenset(
    {
        'open_orders',
        'cancelled',
        'still_open_after_cancel',
        'share_recorded',
        'stage_kept',
    }
)


@dataclass
class Stage:
    """What the stages keep between runs: the order sent and the share it bought."""

    reference: str
    bought: bool = False
    sell_reference: str | None = None


def ours(trades: Sequence[Any], reference: str | None = None) -> list[Any]:
    """Return the trades these commands sent: all of them, or the one with a reference."""
    return [
        trade
        for trade in trades
        if trade.order.orderRef.startswith(REFERENCE_PREFIX)
        and (reference is None or trade.order.orderRef == reference)
    ]


def outcome(
    listed: Sequence[Any], finished: Sequence[Any], reference: str
) -> str | None:
    """Return what IB shows of an order: filled, cancelled, open, or None if nothing."""
    trades = ours([*listed, *finished], reference)
    statuses = {trade.orderStatus.status for trade in trades}
    if _FILLED in statuses:
        return 'filled'
    if statuses & _CANCELLED:
        return 'cancelled'
    return 'open' if trades else None


def status(trades: Sequence[Any]) -> str | None:
    """Return the status of the first of these trades, if there is one."""
    return trades[0].orderStatus.status if trades else None


def stage_path() -> Path:
    """Return where the stage is kept between runs."""
    return common.RESULTS / STAGE_FILE


def read_stage() -> Stage | None:
    """Return the stage that an earlier run left, if any; stop if it cannot be read."""
    path = stage_path()
    if not path.is_file():
        return None
    try:
        kept = json.loads(path.read_text(encoding='utf-8'))
        reference, bought, sell_reference = (
            kept['reference'],
            kept['bought'],
            kept['sell_reference'],
        )
    except ValueError, KeyError, TypeError:
        reference, bought, sell_reference = None, None, 0
    # A record written before the prefix changed (2026-12-15) names orders
    # that `ours` no longer takes for these commands': it is not guessed at.
    if (
        not isinstance(reference, str)
        or not isinstance(bought, bool)
        or not isinstance(sell_reference, str | None)
        or not reference.startswith(REFERENCE_PREFIX)
        or not (sell_reference is None or sell_reference.startswith(REFERENCE_PREFIX))
    ):
        message = (
            f'{STAGE_FILE} in paper_results cannot be read; look at the paper'
            ' account for an open order or a share of these commands, then delete it'
        )
        raise PaperOnlyError(message)
    return Stage(reference, bought, sell_reference)


def write_stage(stage: Stage | None) -> None:
    """Keep the stage for the next run, or forget it."""
    if stage is None:
        stage_path().unlink(missing_ok=True)
        return
    common.RESULTS.mkdir(exist_ok=True)
    draft = stage_path().with_suffix('.draft')
    draft.write_text(json.dumps(asdict(stage)), encoding='utf-8')
    draft.replace(stage_path())


def need_stage() -> Stage:
    """Return the stage, or stop if `place` left none."""
    stage = read_stage()
    if stage is None:
        message = 'no order of `moo place` is on record'
        raise PaperOnlyError(message)
    return stage


def spy_shares(ib: Any, settings: common.Settings) -> float:
    """Ask IB for the positions and return the account's shares of SPY."""
    return sum(
        float(position.position)
        for position in ib.reqPositions()
        if position.account == settings.account and position.contract.symbol == 'SPY'
    )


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
    """Return the last error or warning code IB attached to a trade, if any."""
    codes = [entry.errorCode for entry in trade.log if entry.errorCode]
    return codes[-1] if codes else None


def reference_at(now: datetime, side: str) -> str:
    """Return the order reference for an order sent now."""
    return f'{REFERENCE_PREFIX}{side}-{now.strftime("%Y%m%dT%H%M%SZ")}'


def spy_contract(ib: Any) -> Any:
    """Return SPY as IB knows it, or stop."""
    from ib_async import Stock

    (contract,) = ib.qualifyContracts(Stock('SPY', 'SMART', 'USD'))
    if contract is None:
        message = 'IB did not recognise the SPY contract'
        raise PaperOnlyError(message)
    return contract


def send(
    ib: Any, settings: common.Settings, contract: Any, order: Any
) -> dict[str, Fact]:
    """Send one order for SPY and report IB's first answer."""
    order.account = settings.account
    trade = ib.placeOrder(contract, order)
    settle(ib, trade)
    return {
        'sent': True,
        'status': trade.orderStatus.status,
        'error_code': last_error(trade),
        'listed_open_after_sending': bool(ours(ib.reqAllOpenOrders(), order.orderRef)),
    }


def place(ib: Any, settings: common.Settings, *, now: datetime) -> dict[str, Fact]:
    """Send one share of SPY at the open and report IB's first answer."""
    from ib_async import Order

    earlier = read_stage()
    if ours(ib.reqAllOpenOrders()):
        message = 'an order of these commands is open; run `moo cancel` first'
        raise PaperOnlyError(message)
    if earlier is not None:
        message = (
            'an earlier `moo place` is on record; run `moo check`, then `moo cancel`,'
            ' or `moo sell` if its share was bought'
        )
        raise PaperOnlyError(message)
    held = 'The account already holds SPY. ' if spy_shares(ib, settings) else ''
    gateway.confirm(settings, f'{held}Send a BUY of 1 share of SPY at the next open?')
    reference = reference_at(now, 'buy')
    order = Order(
        action='BUY',
        totalQuantity=Decimal(1),
        orderType='MKT',
        tif='OPG',
        orderRef=reference,
    )
    contract = spy_contract(ib)
    # The reference is written down before the order leaves, so a crash cannot lose it.
    write_stage(Stage(reference))
    return send(ib, settings, contract, order)


def sell(ib: Any, settings: common.Settings, *, now: datetime) -> dict[str, Fact]:
    """Sell the one share that `place` bought, and only that one."""
    from ib_async import Order

    stage = need_stage()
    if not stage.bought:
        message = 'no bought share is on record; run `moo check` after the open'
        raise PaperOnlyError(message)
    if stage.sell_reference is not None or ours(ib.reqAllOpenOrders()):
        message = (
            'a sell was already sent or an order is open; run `moo check`,'
            ' and see the README if it shows no sell'
        )
        raise PaperOnlyError(message)
    if spy_shares(ib, settings) < 1:
        message = 'the account holds no share of SPY to sell; run `moo cancel`'
        raise PaperOnlyError(message)
    gateway.confirm(settings, 'Send a SELL of 1 share of SPY at the market?')
    reference = reference_at(now, 'sell')
    order = Order(
        action='SELL',
        totalQuantity=Decimal(1),
        orderType='MKT',
        tif='DAY',
        orderRef=reference,
    )
    contract = spy_contract(ib)
    stage.sell_reference = reference
    write_stage(stage)
    return send(ib, settings, contract, order)


def update(
    stage: Stage, listed: Sequence[Any], finished: Sequence[Any], shares: float
) -> Stage | None:
    """Bring the stage up to date with what IB shows; None once the share is sold.

    A sell is taken off the record only when IB shows it cancelled. A sell
    that IB shows nowhere stays on record unless the account holds no SPY,
    which is how a fill looks once IB has stopped listing the order.
    """
    if outcome(listed, finished, stage.reference) == 'filled':
        stage.bought = True
    if stage.sell_reference is not None:
        sold = outcome(listed, finished, stage.sell_reference)
        if sold == 'filled' or (sold is None and not shares):
            return None
        if sold == 'cancelled':
            stage.sell_reference = None
    return stage


def check(ib: Any, settings: common.Settings) -> dict[str, Fact]:
    """Report whether the order `place` sent is still listed, and record its fill."""
    stage = need_stage()
    listed = ib.reqAllOpenOrders()
    finished = ib.reqCompletedOrders(apiOnly=False)
    shares = spy_shares(ib, settings)
    sell_reference = stage.sell_reference
    sell_status = (
        status(ours([*listed, *finished], sell_reference)) if sell_reference else None
    )
    buy_open = ours(listed, stage.reference)
    buy_finished = ours(finished, stage.reference)
    stage_now = update(stage, listed, finished, shares)
    write_stage(stage_now)
    return {
        'listed_open': bool(buy_open),
        'open_status': status(buy_open),
        'listed_completed': bool(buy_finished),
        'completed_status': status(buy_finished),
        'holds_spy': bool(shares),
        'share_recorded': stage_now is not None and stage_now.bought,
        'sell_status': sell_status,
    }


def settled(stage: Stage, buy: str | None, shares: float) -> bool:
    """Return whether nothing of the stage is left, so that `cancel` may forget it.

    Either IB shows the buy cancelled and no share was bought, or no sell is
    on record and the account holds no SPY: the buy never left, or the owner
    closed the share by hand. A buy that IB no longer lists while the account
    holds SPY may have filled, and stays on record.
    """
    return (buy == 'cancelled' and not stage.bought) or not shares


def cancel(ib: Any, settings: common.Settings) -> dict[str, Fact]:
    """Cancel every open order these commands sent; forget the stage if nothing is left.

    It needs no stage file, so it also cleans up after a `place` that was
    interrupted. A bought share stays on record until it is sold.
    """
    stage = read_stage()
    still_open = ours(ib.reqAllOpenOrders())
    if still_open:
        gateway.confirm(
            settings, f'Cancel {len(still_open)} resting order(s) of these commands?'
        )
        for trade in still_open:
            ib.cancelOrder(trade.order)
        for trade in still_open:
            settle(ib, trade)
    listed = ib.reqAllOpenOrders()
    left = ours(listed)
    if stage is not None:
        finished = ib.reqCompletedOrders(apiOnly=False)
        shares = spy_shares(ib, settings)
        buy = outcome(listed, finished, stage.reference)
        stage = update(stage, listed, finished, shares)
        if stage is not None and not left and settled(stage, buy, shares):
            stage = None
        write_stage(stage)
    return {
        'open_orders': len(still_open),
        'cancelled': sum(
            trade.orderStatus.status in _CANCELLED for trade in still_open
        ),
        'still_open_after_cancel': len(left),
        'share_recorded': stage is not None and stage.bought,
        'stage_kept': stage is not None,
    }


def run(
    stage: str, ib: Any, settings: common.Settings, now: datetime
) -> dict[str, Fact]:
    """Run the named stage on an open, checked connection."""
    if stage == 'place':
        return place(ib, settings, now=now)
    if stage == 'sell':
        return sell(ib, settings, now=now)
    if stage == 'check':
        return check(ib, settings)
    return cancel(ib, settings)


FIELDS = {
    'place': SEND_FIELDS,
    'sell': SEND_FIELDS,
    'check': CHECK_FIELDS,
    'cancel': CANCEL_FIELDS,
}


def main(argv: list[str]) -> None:
    """Run one stage of this command."""
    stage = gateway.stage(frozenset(FIELDS), argv)
    now = datetime.now(UTC)
    try:
        settings = gateway.load_settings()
        with gateway.paper_gateway(settings, orders=stage != 'check') as (ib, _):
            facts = run(stage, ib, settings, now)
    except PaperOnlyError as error:
        gateway.stop(error)
        return
    except KeyboardInterrupt:
        gateway.stop('interrupted; run `moo check` to see what was sent')
        return
    except (TimeoutError, OSError) as error:
        # Only the kind of failure is shown: IB's messages can carry the account id.
        gateway.stop(
            f'the stage did not finish ({type(error).__name__});'
            ' run `moo check` to see what was sent'
        )
        return
    write_result(
        'moo',
        stage,
        checked_facts(facts, allowed=FIELDS[stage], settings=settings),
        now=now,
    )


if __name__ == '__main__':
    main(['tests.paper_tests.moo', *sys.argv[1:]])
