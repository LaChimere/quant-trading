"""Operator entry point for single paper instructions (design section 4.11)."""

import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
lazy from collections.abc import Callable

from quant_trading.broker.ib import Connection
from quant_trading.broker.port import BrokerError
from quant_trading.common.checks import require_shares
from quant_trading.instruction_broker.ib import SnapshotError, paper_broker
from quant_trading.instruction_broker.port import (
    DELAYED_NOTICES,
    Outcome,
    SessionError,
    SessionFault,
    Timing,
)
from quant_trading.instructions.command import load_instruction
from quant_trading.instructions.config import PAPER_PORT, check_paths, load_config
from quant_trading.instructions.files import (
    EASTERN,
    PRIMARY_EXCHANGES,
    InstructionError,
)
from quant_trading.instructions.fills import Reports, evidence, latest_fills
from quant_trading.instructions.journal import (
    RefusalError,
    check_text,
    encode,
    locked,
    require,
)
from quant_trading.instructions.orders import (
    CLIENT,
    Command,
    checked_time,
    matches,
    reference,
)
from quant_trading.orders.planning import Side
from quant_trading.run.config import ConfigError
lazy from quant_trading.instruction_broker.ib import PaperBroker
lazy from quant_trading.instruction_broker.port import Execution, Reply, WorkingOrder
lazy from quant_trading.instructions.config import InstructionConfig
lazy from quant_trading.instructions.files import Instruction
lazy from quant_trading.instructions.journal import Journal, Row

_REJECTED = 201
type Result = tuple[int, Row]
type Listing = tuple[str, str]


def _listing(text: str) -> Listing:
    symbol, _, exchange = text.partition(':')
    if exchange not in PRIMARY_EXCHANGES or not re.fullmatch(
        r'[A-Z]{1,6}( [A-Z]{1,3})?', symbol
    ):
        raise ValueError
    return symbol, exchange


def _parse(args: list[str]) -> tuple[Path, Command, list[Listing]]:
    if any(
        not word.strip() or '\x00' in word or word.startswith('-') for word in args[1:]
    ):
        raise ValueError
    match args:
        case ['--config', path, 'status', *stocks] if len(stocks) == len(set(stocks)):
            return Path(path), Command('status'), [_listing(value) for value in stocks]
        case ['--config', path, ('open' | 'close' | 'record') as action, file]:
            return Path(path), Command(action, path=Path(file)), []
        case ['--config', path, 'cancel', ref] if check_text(ref):
            return Path(path), Command('cancel', ref=ref), []
        case [
            '--config',
            path,
            'reduce',
            stock,
            side,
            shares,
            ('day' | 'close') as timing,
            reason,
            *related,
        ]:
            symbol, exchange = _listing(stock)
            if (
                re.search(r'[\x00-\x1f\x7f-\x9f]', reason)
                or not re.fullmatch(r'[1-9][0-9]*', shares)
                or len(related) > 1
            ):
                raise ValueError
            key = related[0] if related else ''
            if key and (
                key.startswith('qt-')
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,30}[a-z0-9]', key)
            ):
                raise ValueError
            size = require_shares('shares', int(shares), minimum=1)
            return (
                Path(path),
                Command(
                    'reduce',
                    symbol=symbol,
                    exchange=exchange,
                    side=Side(side),
                    shares=size,
                    timing=Timing(timing),
                    reason=reason,
                    related=key,
                ),
                [],
            )
        case _:
            raise ValueError


def _stock(broker: PaperBroker, symbol: str, exchange: str) -> Row:
    details = broker.listings(symbol, exchange, 'USD')
    row: Row = {
        'unique': len(details) == 1,
        'common': None,
        'contract_id': None,
        'primary_exchange': None,
    }
    if len(details) != 1 or details[0].contract is None:
        return row
    contract = details[0].contract
    row.update(
        common=contract.secType == 'STK' and details[0].stockType == 'COMMON',
        contract_id=contract.conId,
        primary_exchange=contract.primaryExchange,
    )
    try:
        stock = broker.qualify(symbol, exchange, 'USD', details)
        quote = broker.availability(stock, wait_seconds=2)
    except BrokerError:
        return row
    row.update(
        shortable=quote.shortable,
        shortable_shares=quote.shortable_shares,
        bid=quote.bid,
        ask=quote.ask,
        last=quote.last,
        close=quote.close,
        halted=quote.halted,
        market_data=quote.market_data,
        errors=[error.code for error in quote.errors],
    )
    return row


def _unexpected(quote: Row) -> bool:
    codes = set(quote.get('errors', ()))
    if quote.get('market_data') == 'delayed':
        codes -= DELAYED_NOTICES
    return bool(codes)


def _missing_fee(fill: Execution) -> bool:
    return fill.commission_and_fees is None or not re.fullmatch(
        '[A-Z]{3}', fill.currency
    )


def _status(broker: PaperBroker, stocks: list[Listing]) -> Result:
    missing: list[str] = []
    data: Row = {'result': 'status', 'incomplete': missing}

    def read[T](name: str, request: Callable[[], T]) -> T | None:
        try:
            return request()
        except BrokerError, ValueError, OSError:
            missing.append(name)
            return None

    remote = read('clock', broker.current_time)
    data['clock_seconds'] = (
        (remote - datetime.now(EASTERN)).total_seconds() if remote else None
    )
    completed = read('completed', broker.completed_orders)
    data['completed'] = (
        None if completed is None else [asdict(row) for row in completed]
    )
    fills = read('executions', lambda: latest_fills(broker.executions()))
    data['executions'] = None if fills is None else [asdict(fill) for fill in fills]
    if fills and any(_missing_fee(fill) for fill in fills):
        missing.append('commissions')
    data['positions'] = read('positions', broker.positions)
    working = read('orders', broker.open_orders)
    data['orders'] = (
        None
        if working is None
        else [
            {
                **asdict(row),
                'held': None if row.why_held is None else bool(row.why_held),
            }
            for row in working
        ]
    )
    if working and any(
        row.why_held is None
        or row.remaining is None
        or row.order.filled_quantity is None
        for row in working
    ):
        missing.append('order details')
    quotes: Row = {}
    for symbol, exchange in stocks:
        key = f'{symbol}:{exchange}'
        quote = read(
            key,
            lambda symbol=symbol, exchange=exchange: _stock(broker, symbol, exchange),
        )
        quotes[key] = quote
        if quote and (
            _unexpected(quote)
            or any(
                quote.get(field) is None
                for field in (
                    'shortable',
                    'shortable_shares',
                    'bid',
                    'ask',
                    'last',
                    'close',
                    'halted',
                )
            )
        ):
            missing.append(key)
    data['stocks'] = quotes
    broker.check_session()
    return int(bool(missing)), data


def _working_id(order: Row, working: list[WorkingOrder]) -> tuple[int, str]:
    candidates = [
        entry.order
        for entry in working
        if entry.order.order_ref == order['ref']
        or (entry.order.client_id, entry.order.order_id)
        == (order['client_id'], order['order_id'])
    ]
    if not candidates:
        return 0, 'not listed'
    if len(candidates) != 1:
        return 0, 'ambiguous working orders'
    row = candidates[0]
    if not matches(row, order, row.perm_id):
        return 0, 'working order mismatch'
    return row.perm_id, 'working'


def _record_leg(
    journal: Journal,
    order: Row,
    reports: Reports,
    working: list[WorkingOrder],
    now: datetime,
) -> Row:
    known = journal.permanent(order['ref'])
    perm, source = (known, 'journal') if known else _working_id(order, working)
    row = evidence(journal, order, reports, now.date(), working_perm=perm)
    if not known and (
        row['conflict']
        or source in {'ambiguous working orders', 'working order mismatch'}
    ):
        row['perm_id'] = 0
        row['confirmed'] = None
        if row['conflict']:
            source = 'conflicting evidence'
    elif not perm and row['perm_id']:
        source = 'history'
    row['perm_source'] = source
    return row


def _record(broker: PaperBroker, journal: Journal, item: Instruction) -> Result:
    completed = broker.completed_orders()
    fills = latest_fills(broker.executions())
    working = broker.open_orders()
    now = checked_time(broker)
    reports = Reports(completed, fills, broker.events())
    rows: list[Row] = []
    refs = {reference(item, action) for action in ('open', 'close')}
    for order in journal.rows:
        if order['event'] != 'prepare' or order['action'] == 'cancel':
            continue
        if order['ref'] not in refs and order.get('related') != item.instruction_id:
            continue
        if order['at'].partition('T')[0] == now.date().isoformat():
            rows.append(_record_leg(journal, order, reports, working, now))
    require(bool(rows), 'no attempted leg today')
    for row in rows:
        journal.append(row)
    incomplete = any(
        _missing_fee(fill)
        for fill in fills
        if fill.execution.order_ref in {row['ref'] for row in rows}
    )
    bad = any(row['conflict'] or row['confirmed'] is None for row in rows)
    return int(bad or incomplete), {
        'result': 'record',
        'legs': rows,
        'missing_fees': incomplete,
    }


def _fault(fault: SessionFault | None) -> Row:
    """Name what ended the session in a field of its own, beside `reason`."""
    return {} if fault is None else {'session_fault': str(fault)}


def _reply(reply: Reply, command: Command, journal: Journal) -> Result:
    events = [
        {
            'status': event.status,
            'why_held': event.why_held,
            'perm_id': event.perm_id,
            'filled': event.filled,
            'code': event.error.code if event.error else None,
            'rejected': bool(
                event.reject_reason or (event.error and event.error.code == _REJECTED)
            ),
        }
        for event in reply.events
    ]
    ids = {event.perm_id for event in reply.events if event.perm_id > 0}
    outcome = str(reply.outcome)
    if reply.cancelling:
        perm = journal.permanent(command.ref)
        if outcome == Outcome.ACCEPTED:
            confirmed = any(
                event.status in {'Cancelled', 'ApiCancelled'} and event.perm_id == perm
                for event in reply.events
            )
            outcome = 'cancelled' if confirmed else 'unknown'
        elif outcome == Outcome.FILLED and ids != {perm}:
            outcome = 'unknown'
        ids.add(perm)
    if reply.transport_error or len(ids) > 1:
        outcome = 'unknown'
    row = {
        'event': 'reply',
        'action': command.action,
        'ref': command.ref,
        'client_id': reply.client_id,
        'order_id': reply.order_id,
        'perm_id': next(iter(ids)) if len(ids) == 1 else 0,
        'result': outcome,
        'events': events,
    }
    journal.append(row)
    return (3 if outcome == 'unknown' else 0), {**row, **_fault(reply.session_fault)}


def _run(config: InstructionConfig, command: Command, stocks: list[Listing]) -> Result:
    journal: Journal | None = None
    try:
        with locked(config.locks, config.account) as journal:
            if command.path is not None:
                path = command.path
                require(
                    path.parent.resolve() == config.instructions,
                    'wrong instruction folder',
                )
                command.instruction = load_instruction(path)
                require(
                    check_text(command.instruction.instruction_id, config.account),
                    'private instruction id',
                )
            require(
                check_text(command.related, config.account), 'private instruction id'
            )
            command.check_local(journal, config)
            connection = Connection(
                '127.0.0.1', PAPER_PORT, CLIENT, config.account, 5, 5
            )
            with paper_broker(connection) as broker:
                if command.action == 'status':
                    code, result = _status(broker, stocks)
                elif command.action == 'record' and command.instruction:
                    code, result = _record(broker, journal, command.instruction)
                else:
                    code, result = _reply(
                        command.send(broker, journal, config), command, journal
                    )
                return code, {**result, 'new_journal': journal.created}
    except SnapshotError as error:
        return 1, {
            'result': 'not_sent',
            'reason': str(error),
            'new_journal': bool(journal and journal.created),
            'leg_consumed': bool(
                journal and journal.prepared and command.action in {'open', 'close'}
            ),
            **_fault(error.fault),
        }
    except (
        RefusalError,
        RuntimeError,
        OSError,
        ValueError,
        TypeError,
        ArithmeticError,
        KeyError,
        KeyboardInterrupt,
    ) as error:
        # Do not expose exception text from the transport or a private path.
        created = bool(journal and journal.created)
        if journal and journal.prepared:
            return 3, {
                'new_journal': created,
                'result': 'unknown',
                'leg_consumed': command.action in {'open', 'close'},
                'ref': command.ref,
                'reason': 'interrupted or reply unavailable',
            }
        if isinstance(error, (InstructionError, RefusalError, BrokerError)):
            return 1, {
                'result': 'not_sent',
                'reason': str(error),
                'new_journal': created,
                **_fault(error.fault if isinstance(error, SessionError) else None),
            }
        return 1, {
            'result': 'not_sent',
            'reason': 'read or journal failure',
            'new_journal': created,
        }


def main(args: list[str]) -> tuple[int, str]:
    """Return one account-free JSON object, even on a usage error."""
    try:
        path, command, stocks = _parse(args)
    except TypeError, ValueError:
        return 2, encode({'result': 'usage', 'reason': 'invalid arguments'})
    try:
        config = load_config(path)
        check_paths(path, config)
        code, row = _run(config, command, stocks)
    except ConfigError as error:
        # A rejected configuration can include arbitrary key names.
        reason = str(error).partition('unknown keys:')[0]
        if reason != str(error):
            reason += 'unknown keys'
        return 1, encode({'result': 'not_sent', 'reason': reason})
    except OSError, ValueError, TypeError, KeyError, KeyboardInterrupt:
        return 1, encode(
            {'result': 'not_sent', 'reason': 'configuration, file or journal failure'}
        )
    return code, encode(row, config.account)
