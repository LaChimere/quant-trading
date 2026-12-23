"""The `adjust` command: the owner records an adjustment event (design section 4.1).

An adjustment event explains what the program's orders do not: an opening
position, a trade by hand, a split, a deposit, a resolution that turned out
wrong. It may change the shares the ledger counts and it closes the
reconciliation differences the owner names. The command records it only when
the ledger and IB agree on every position afterwards, so a mistyped number
is refused and not stored.
"""

from dataclasses import dataclass, replace
lazy from datetime import date

from quant_trading.broker.flex import REPORT_ZONE
from quant_trading.common.checks import MAX_SHARES
from quant_trading.ledger.reconcile import (
    cash_is_a_difference,
    ledger_positions,
    position_differences,
)
from quant_trading.ledger.store import Adjustment, AdjustmentSource
from quant_trading.run.rebalance import (
    Context,
    Ending,
    RunStopError,
    connect,
    say_settled,
    settled_ending,
)
from quant_trading.run.schedule import exchange_sessions
from quant_trading.run.settle import CASH_BELOW_ZERO, recover
lazy from quant_trading.ledger.store import Difference

WORD = 'adjust'
"""What the owner types to have the adjustment recorded."""
MAX_KIND = 100
"""The longest kind, in characters."""
MAX_EVIDENCE = 500
"""The longest evidence text, in characters."""


@dataclass(frozen=True, slots=True)
class Request:
    """What the owner asks to have recorded."""

    kind: str
    """What happened, such as an opening position, a manual trade or a split."""
    evidence: str
    """Where the owner saw it."""
    changes: tuple[tuple[int, int], ...] = ()
    """Per contract id, the signed change in the shares the ledger counts."""
    closes: tuple[int, ...] = ()
    """The numbers of the differences this explains."""
    day: date | None = None


@dataclass(frozen=True, slots=True)
class _Proposal:
    """What would be recorded, as the ledger and IB stand now."""

    differences: tuple[Difference, ...]
    lines: tuple[str, ...]
    """Per change, the shares the ledger counts before and after."""
    held: tuple[tuple[int, int], ...]
    """The positions the ledger and IB agree on afterwards, per contract id."""


def _one_line(name: str, text: str, longest: int) -> None:
    """Stop on a text that is empty, too long, or would break a line or a terminal."""
    if not (text.strip() and text.isprintable()) or len(text) > longest:
        message = f'the {name} must be 1 to {longest} printable characters on one line'
        raise RunStopError(message)


def _check(request: Request) -> None:
    """Stop on a request that cannot be recorded whatever the ledger holds."""
    _one_line('kind', request.kind, MAX_KIND)
    _one_line('evidence', request.evidence, MAX_EVIDENCE)
    if not (request.changes or request.closes):
        message = 'an adjustment changes a share count or closes a difference'
        raise RunStopError(message)
    contracts = [contract for contract, _ in request.changes]
    if len(set(contracts)) != len(contracts):
        message = 'one instrument is changed twice'
        raise RunStopError(message)
    if len(set(request.closes)) != len(request.closes):
        message = 'one difference is named twice'
        raise RunStopError(message)
    for contract, shares in request.changes:
        if contract < 1 or shares == 0 or abs(shares) > MAX_SHARES:
            message = f'instrument {contract} cannot change by {shares:+d} shares'
            raise RunStopError(message)


def _named(context: Context, request: Request) -> tuple[Difference, ...]:
    """Return the differences the request names, or stop on one that is not open."""
    known = {
        difference.difference_id: difference
        for difference in context.ledger.open_differences(context.account)
    }
    for number in request.closes:
        if number not in known:
            message = f'difference {number} is not an open difference of this account'
            raise RunStopError(message)
    return tuple(known[number] for number in request.closes)


def _propose(context: Context, request: Request) -> _Proposal:
    """Work out what would be recorded, or stop when it would not agree with IB.

    The positions are derived from every order and adjustment event of the
    account, the changes are added, and the result must be what IB holds:
    then no position difference is left for the next run to find. A cash
    difference is closed only once cash at IB is no longer below zero.
    """
    ledger, broker = context.ledger, context.ports.broker
    differences = _named(context, request)
    before = ledger_positions(
        ledger.account_orders(context.account), ledger.adjustments(context.account)
    )
    after = dict(before)
    for contract, shares in request.changes:
        after[contract] = after.get(contract, 0) + shares
    left = position_differences(after, broker.positions())
    if left:
        told = '; '.join(
            f'instrument {one.contract_id}: the ledger would hold {one.ledger} '
            f'and IB holds {one.ib}'
            for one in left
        )
        message = f'the ledger and IB would not agree afterwards: {told}'
        raise RunStopError(message)
    if any(
        difference.description == CASH_BELOW_ZERO for difference in differences
    ) and cash_is_a_difference(broker.account_summary().cash):
        message = 'cash at IB is still below zero, so that difference stays open'
        raise RunStopError(message)
    lines = tuple(
        f'instrument {contract}: {shares:+d} shares, from '
        f'{before.get(contract, 0)} to {after[contract]} in the ledger'
        for contract, shares in request.changes
    )
    return _Proposal(differences, lines, tuple(sorted(after.items())))


def _confirmed(context: Context, request: Request, proposal: _Proposal) -> bool:
    """Show what will be recorded and ask the owner to type the word."""
    say = context.console.say
    say(f'event session: {request.day} ET')
    say(f'to record, for good: {request.kind}; evidence: {request.evidence}')
    for line in proposal.lines:
        say(f'change: {line}')
    for difference in proposal.differences:
        say(f'closes difference {difference.difference_id}: {difference.description}')
    answer = context.console.ask(f'Type {WORD} to record it; anything else leaves it: ')
    return answer.strip() == WORD


def _warnings(context: Context, proposal: _Proposal) -> list[str]:
    """Name the positions a run will stop on although nothing blocks the account.

    The adjustment is recorded all the same: it is what IB holds. The run
    trades only the configuration's instruments and never from a short
    position, so the owner hears now what the next run would say.
    """
    listed = {instrument.contract_id for instrument in context.config.instruments}
    notes: list[str] = []
    for contract, shares in proposal.held:
        if shares < 0:
            notes.append(
                f'instrument {contract} is short by {-shares}; every run stops '
                'while the account is short'
            )
        elif shares and contract not in listed:
            notes.append(
                f"instrument {contract} is not one of the configuration's "
                'instruments; every run stops while the account holds it'
            )
    return notes


def _record(context: Context, request: Request) -> None:
    """Write the events and the closings to the ledger in one step, and say so."""
    now = context.now()

    def event(contract: int | None, shares: int | None) -> Adjustment:
        return Adjustment(
            context.account,
            now,
            AdjustmentSource.OWNER,
            request.kind,
            contract,
            shares,
            request.evidence,
            note=f'event day {request.day}',
        )

    events = [event(contract, shares) for contract, shares in request.changes]
    numbers = context.ledger.record_adjustments(
        events or [event(None, None)], request.closes, at=now
    )
    told = ', '.join(str(number) for number in numbers)
    context.console.say(f'recorded: adjustment {told}')
    for number in request.closes:
        context.console.say(f'closed difference {number}')


def _adjust(context: Context, request: Request) -> Ending:
    """Recover, check that the adjustment agrees with IB, ask and record."""
    _check(request)
    needs_owner, unfinished = recover(
        context.ledger, context.account, context.records(), context.reading()
    )
    if needs_owner or unfinished:
        return Ending(
            1,
            'stopped: an order is not final, so the positions cannot be compared; '
            'settle or resolve it first',
        )
    proposal = _propose(context, request)
    if not _confirmed(context, request, proposal):
        return Ending(1, 'stopped: the ledger was left as it is')
    # The owner may have taken any time to answer: the lock and IB are asked again.
    context.lock.confirm()
    try:
        proposal = _propose(context, request)
    except RunStopError as error:
        return Ending(
            1,
            f'stopped: the ledger was left as it is, because since the question {error}',
        )
    _record(context, request)
    settled = context.settle()
    say_settled(context.console, settled)
    for note in _warnings(context, proposal):
        context.console.say(f'note: {note}')
    return settled_ending(settled) or Ending(0, 'settled: nothing is left open')


def adjust(context: Context, request: Request) -> Ending:
    """Run the `adjust` command."""
    today = context.now().astimezone(REPORT_ZONE).date()
    day = request.day or today
    if day > today or not exchange_sessions(day, day):
        return Ending(2, 'usage: specify a non-future trading session with --day')
    connect(context)
    try:
        return _adjust(context, replace(request, day=day))
    finally:
        context.ports.broker.disconnect()
