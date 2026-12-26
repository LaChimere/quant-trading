"""One shot at one operator-selected paper order."""

import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
lazy from pathlib import Path

from quant_trading.common.checks import EXACT
from quant_trading.instruction_broker.port import FINISHED, Request, Timing
from quant_trading.instructions.files import CLOSING_LEAD, EASTERN
from quant_trading.instructions.fills import Reports, confirmed, latest_fills, records
from quant_trading.instructions.journal import RefusalError, encode, require
from quant_trading.orders.planning import Side
from quant_trading.run.schedule import exchange_sessions
lazy from quant_trading.broker.port import BrokerOrder
lazy from quant_trading.instruction_broker.ib import PaperBroker
lazy from quant_trading.instruction_broker.port import Reply, WorkingOrder
lazy from quant_trading.instructions.config import InstructionConfig
lazy from quant_trading.instructions.files import Instruction
lazy from quant_trading.instructions.journal import Journal, Row

CLIENT = 71
_SKEW = timedelta(seconds=3)


def reference(instruction: Instruction, action: str) -> str:
    """Use a stable broker reference for each instruction leg."""
    return f'pi-{instruction.instruction_id}-{action}'


def fingerprint(instruction: Instruction) -> str:
    """Bind both legs to the same checked instruction."""
    return sha256(encode(asdict(instruction)).encode()).hexdigest()


def matches(order: BrokerOrder, saved: Row, perm: int) -> bool:
    """Check every saved attribute of one working order."""
    return (
        order.perm_id == perm > 0
        and order.client_id == saved['client_id'] == CLIENT
        and order.order_id == saved['order_id'] > 0
        and order.order_ref == saved['ref']
        and order.contract_id == saved['contract_id']
        and order.quantity == saved['shares']
        and order.side == saved['side']
    )


def _limits(
    config: InstructionConfig,
    journal: Journal,
    instruction: Instruction,
    holdings: dict[int, tuple[int, Decimal | None]],
    working: list[WorkingOrder],
) -> None:
    count, total = 1, instruction.value
    for contract, (shares, cost) in holdings.items():
        if contract in config.base_contracts:
            continue
        if cost is None or not cost.is_finite() or cost <= 0:
            message = 'unknown position value'
            raise RefusalError(message)
        count += 1
        total = EXACT.add(total, EXACT.multiply(cost, Decimal(abs(shares))))
    for item in working:
        row = item.order
        if row.contract_id in config.base_contracts:
            continue
        saved = journal.attempt(row.order_ref)
        if not saved or not matches(row, saved, journal.permanent(row.order_ref)):
            message = 'unidentified pending order'
            raise RefusalError(message)
        if saved['action'] == 'open':
            count += 1
            total = EXACT.add(
                total, EXACT.multiply(Decimal(saved['price']), Decimal(row.quantity))
            )
    require(count <= config.limits.positions, 'position limit')
    require(total <= config.limits.total, 'total limit')


def _window(
    now: datetime, action: str, instruction: Instruction | None, timing: Timing
) -> None:
    if instruction:
        leg = instruction.opening if action == 'open' else instruction.closing
        require(now.date() == leg.session and now < leg.send_by, 'outside leg window')
        if action == 'open':
            require(now >= instruction.not_before, 'before opening window')
    elif action == 'reduce':
        sessions = exchange_sessions(now.date(), now.date())
        lead = CLOSING_LEAD if timing == Timing.CLOSE else timedelta(seconds=30)
        require(
            bool(sessions) and sessions[0].opens <= now < sessions[0].closes - lead,
            'outside reduction window',
        )


def checked_time(broker: PaperBroker) -> datetime:
    """Take one local time after the Gateway answers."""
    remote = broker.current_time()
    now = datetime.now(EASTERN)
    require(abs(now - remote) <= _SKEW, 'clock skew')
    broker.check_snapshot()
    return now


@dataclass
class Command:
    """One validated invocation, with no retries or follow-up actions."""

    action: str
    path: Path | None = None
    instruction: Instruction | None = None
    symbol: str = ''
    exchange: str = ''
    side: Side = Side.BUY
    shares: int = 0
    timing: Timing = Timing.DAY
    reason: str = ''
    related: str = ''
    ref: str = ''

    def check_local(self, journal: Journal, config: InstructionConfig) -> None:
        """Reject repeated attempts and changed instructions before connecting."""
        item = self.instruction
        if item:
            self.ref = reference(item, self.action)
            self.symbol, self.exchange = item.symbol, item.primary_exchange
            opening = reference(item, 'open')
            saved = journal.attempt(opening)
            if self.action != 'record':
                require(journal.attempt(self.ref) is None, 'leg already attempted')
            if self.action == 'open':
                require(item.value <= config.limits.per_order, 'per-order limit')
            elif self.action == 'record' and not saved:
                require(
                    any(
                        row.get('related') == item.instruction_id
                        for row in journal.rows
                    ),
                    'missing opening attempt',
                )
            else:
                require(saved is not None, 'missing opening attempt')
                require(
                    bool(saved and saved['digest'] == fingerprint(item)),
                    'changed instruction',
                )
            if self.action == 'close':
                require(
                    not any(row['conflict'] for row in records(journal, opening)),
                    'recorded conflict',
                )
        if self.action == 'cancel':
            require(journal.attempt(self.ref) is not None, 'unknown order')
            require(journal.permanent(self.ref) > 0, 'missing permanent id')
        if self.action == 'reduce':
            self.ref = 'reduce-' + secrets.token_hex(10)

    def send(
        self, broker: PaperBroker, journal: Journal, config: InstructionConfig
    ) -> Reply:
        """Build a single request from a fresh snapshot and log before dispatch."""
        if self.action == 'cancel':
            return self._cancel(broker, journal)
        stock = broker.resolve(self.symbol, self.exchange, 'USD')
        contract = stock.contract_id
        if self.action == 'open':
            require(contract not in config.base_contracts, 'base contract')
        item = self.instruction
        completed = broker.completed_orders() if item else []
        fills = broker.executions(wait_seconds=0) if item else []
        holdings = broker.holdings()
        working = broker.open_orders()
        broker.check_snapshot()
        position = holdings.get(contract, (0, None))[0]
        require(
            all(row.order.contract_id != contract for row in working),
            'working order on contract',
        )
        if item:
            reports = Reports(completed, latest_fills(fills), broker.events())
            require(
                not broker.saw_reference(self.ref),
                'reference already used',
            )
            leg = item.opening if self.action == 'open' else item.closing
            self.side, self.timing = leg.side, Timing(leg.auction)
            if self.action == 'open':
                require(not position, 'existing position')
                _limits(config, journal, item, holdings, working)
                self.shares = item.shares
            else:
                self.shares = _closing_size(
                    journal, item, reports, working, contract, position
                )
        else:
            require(position != 0, 'no position')
            require((position > 0) == (self.side == Side.SELL), 'wrong reduction side')
            require(self.shares <= abs(position), 'reduction too large')
        request = Request(stock, self.side, self.shares, self.timing, self.ref)

        def prepare(number: int) -> None:
            now = checked_time(broker)
            _window(now, self.action, item, self.timing)
            journal.append(
                {
                    'event': 'prepare',
                    'action': self.action,
                    'at': now.isoformat(),
                    'ref': self.ref,
                    'client_id': CLIENT,
                    'order_id': number,
                    'contract_id': contract,
                    'shares': self.shares,
                    'side': self.side,
                    'timing': self.timing,
                    'reason': self.reason,
                    'related': self.related,
                    'digest': fingerprint(item) if item else '',
                    'price': str(item.reference_price) if item else None,
                }
            )

        return broker.place(request, prepare=prepare, wait_seconds=2)

    def _cancel(self, broker: PaperBroker, journal: Journal) -> Reply:
        saved = journal.attempt(self.ref)
        perm = journal.permanent(self.ref)
        broker.holdings()
        rows = [item for item in broker.open_orders() if item.order.perm_id == perm]
        require(len(rows) == 1, 'no unique working order')
        require(
            bool(saved and matches(rows[0].order, saved, perm)),
            'cancel identity mismatch',
        )

        def prepare(number: int) -> None:
            journal.append(
                {
                    'event': 'prepare',
                    'action': 'cancel',
                    'ref': self.ref,
                    'at': datetime.now(EASTERN).isoformat(),
                    'perm_id': perm,
                    'client_id': CLIENT,
                    'order_id': number,
                }
            )

        return broker.cancel(rows[0], prepare=prepare, wait_seconds=2)


def _closing_size(
    journal: Journal,
    item: Instruction,
    reports: Reports,
    working: list[WorkingOrder],
    contract: int,
    position: int,
) -> int:
    ref = reference(item, 'open')
    saved = journal.attempt(ref)
    require(
        bool(saved and saved['contract_id'] == contract), 'opening contract mismatch'
    )
    perm = journal.permanent(ref)
    require(
        not any(
            row.order.order_ref == ref or (perm and row.order.perm_id == perm)
            for row in working
        ),
        'opening still working',
    )
    for event in reversed(reports.statuses):
        same = saved and (event.client_id, event.order_id) == (
            saved['client_id'],
            saved['order_id'],
        )
        if event.status and (same or (perm and event.perm_id == perm)):
            require(event.status in FINISHED, 'opening still working')
            break
    size = confirmed(
        journal, saved or {}, reports, item.opening.session, item.closing.session
    )
    require(
        position == (size if item.opening.side == Side.BUY else -size),
        'position mismatch',
    )
    return size
