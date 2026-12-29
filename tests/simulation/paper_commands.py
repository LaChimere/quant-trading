"""Real ib_async requests answered by a disconnected paper transport."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

from ib_async import (
    IB,
    CommissionReport,
    Contract,
    ContractDetails,
    Execution,
    Order,
    OrderState,
)

from quant_trading.instruction_broker import ib
from quant_trading.instructions import operator, orders
from quant_trading.instructions.files import EASTERN
from tests.simulation.instructions import ACCOUNT, CONFIG, SYMBOL, values

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest

CONTRACT = Contract(
    secType='STK',
    symbol=SYMBOL,
    primaryExchange='NYSE',
    exchange='SMART',
    currency='USD',
    conId=901,
)
OPEN = 'pi-a1-open'
STOCK = f'{SYMBOL}:NYSE'
REDUCE = ('reduce', STOCK, 'sell', '4', 'day', 'residual')


class Desk:
    """Drive the command with a fresh client for each invocation."""

    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch) -> None:
        self.config = tmp_path / 'paper.toml'
        self.config.write_text(CONFIG)
        self.path = tmp_path / 'inbox' / 'a1.json'
        self.path.parent.mkdir()
        self.journal = tmp_path / 'locks' / 'paper-orders.jsonl'
        self.data = values()
        self.data['close'].update(
            session='2026-03-03', send_by='2026-03-03T15:30:00-05:00'
        )
        self.now = datetime(2026, 3, 3, 9, 5, tzinfo=EASTERN)
        self.skew = timedelta()
        self.clock = Mock()

        def clock(_zone: object) -> datetime:
            return self.now

        self.clock.now.side_effect = clock
        self.ib = IB()
        patch.setattr(orders, 'datetime', self.clock)
        patch.setattr(operator, 'datetime', self.clock)
        patch.setattr(ib, 'IB', self.gateway)
        self.accounts = [ACCOUNT]
        self.unanswered = False
        self.kind: str | None = 'INDIVIDUAL'
        self.details = [ContractDetails(contract=CONTRACT, stockType='COMMON')]
        self.positions: dict[int, int] = {}
        self.working: list[Order] = []
        self.completions: list[tuple[Order, str]] = []
        self.executions: list[Execution] = []
        self.fees = 'USD'
        self.totals = ['EUR', 'USD']
        self.reply = 'Submitted'
        self.hold = ''
        self.connections = 0
        self.placed: list[Order] = []
        self.cancelled: list[int] = []
        self.summary = Mock()
        self.inject = Mock()
        self.after = Mock()
        self.before_end = Mock()
        self.wait = Mock(return_value=False)
        self.subscribed = True
        self.halt = 0
        self.requests = 0
        self.warnings: list[int] = []
        self.before_quotes = Mock()
        self.data_types = [1]
        self.switch = Mock(side_effect=self.data_types.append)
        self.updates: list[Callable[[], None]] = []
        self.working_contract = CONTRACT
        self.contracts: dict[int, Contract] = {}
        self.listed = 'Submitted'
        self.part = 0
        self.in_positions = Mock()
        self.after_positions = Mock()
        self.unasked = Mock(side_effect=self.push)
        self.answers: list[Callable[[], None]] = []
        self.perm = 100
        self.ids = iter(range(11, 10000))

    def gateway(self) -> IB:
        """Replace the network, keeping the library's order and request handling."""
        gateway = IB()
        self.connections += 1
        self.ib = gateway
        client = gateway.client
        wrapper = gateway.wrapper
        wrapper.accounts = self.accounts
        wrapper.clientId = orders.CLIENT
        gateway.connect = Mock(side_effect=self._connect)
        gateway.disconnect = Mock()
        client.isReady = Mock(return_value=True)
        client.getReqId = Mock(side_effect=self.ids)
        self.summary = Mock(side_effect=self._summary)
        client.reqAccountSummary = self.summary
        client.cancelAccountSummary = Mock()
        client.reqCurrentTime = Mock(
            side_effect=lambda: wrapper.currentTime(
                int((self.now + self.skew).timestamp())
            )
        )
        client.reqPositions = Mock(side_effect=self._positions)
        client.reqAllOpenOrders = Mock(side_effect=self._list)
        client.reqExecutions = Mock(side_effect=self._executions)
        client.reqCompletedOrders = Mock(side_effect=self._completed)
        gateway.reqContractDetails = Mock(return_value=self.details)
        client.reqMktData = Mock(side_effect=self._quotes)
        client.cancelMktData = Mock()
        client.reqMarketDataType = self.switch
        client.placeOrder = Mock(side_effect=self._place)
        client.cancelOrder = Mock(side_effect=self._cancel)
        gateway.waitOnUpdate = self._update
        return gateway

    def _update(self, timeout: float = 0) -> bool:
        if self.updates:
            self.updates.pop(0)()
            return True
        return self.wait(timeout=timeout)

    def _quotes(self, request: int, *_args: object) -> None:
        """Answer as IB does with or without a live data subscription."""
        wrapper = self.ib.wrapper
        kind = self.data_types[-1]
        self.requests += 1
        self.updates.append(self.before_quotes)
        if not self.subscribed:
            code = 10089 if kind == 1 else 10167
            self.updates.append(lambda: wrapper.error(request, code, 'example', ''))
            if kind == 1:
                return
        bid, ask, last, close, halted = (
            (1, 2, 4, 9, 49) if kind == 1 else (66, 67, 68, 75, 90)
        )

        def ticks() -> None:
            wrapper.marketDataType(request, kind)
            for warning in self.warnings:
                wrapper.error(request, warning, 'example', '')
            wrapper.tickGeneric(request, 46, 3)
            wrapper.tickSize(request, 89, 100)
            for tick, price in ((bid, 1), (ask, 2), (last, 1), (close, 1)):
                wrapper.priceSizeTick(request, tick, price, 1)
            wrapper.tickGeneric(request, halted, self.halt)

        self.updates.append(ticks)

    def _connect(self, *_args: object, **_options: object) -> None:
        """Name the accounts as the Gateway's greeting does."""
        self.ib.wrapper.managedAccounts(','.join(self.accounts))
        if self.unanswered:
            library: Any = self.ib
            library.disconnectedEvent.emit()
            raise TimeoutError
        self.unasked()

    def _summary(self, number: int, _group: str, _tags: str) -> None:
        wrapper = self.ib.wrapper
        if self.summary.call_count == 2:
            self.inject(wrapper)
        for tag in ('NetLiquidation', 'TotalCashValue'):
            wrapper.accountSummary(number, ACCOUNT, tag, '0', 'USD')
        if self.kind is not None:
            wrapper.accountSummary(number, ACCOUNT, 'AccountType', self.kind, '')
        for currency in self.totals:
            for tag in ('CashBalance', 'NetLiquidationByCurrency', 'AccountOrGroup'):
                wrapper.accountSummary(number, 'All', f'$LEDGER-{tag}', '7', currency)
        wrapper.accountSummaryEnd(number)

    def _positions(self) -> None:
        for key, quantity in self.positions.items():
            self.ib.wrapper.position(
                ACCOUNT, replace(CONTRACT, conId=key), Decimal(quantity), Decimal(50)
            )
        self.in_positions()
        self.ib.wrapper.positionEnd()
        self.after_positions()

    def _contract(self, order: Order | Execution, default: Contract) -> Contract:
        return self.contracts.get(order.permId, default)

    def rows(self, orders: list[Order]) -> None:
        """Describe working orders without an end marker."""
        for order in orders:
            self.ib.wrapper.openOrder(
                order.orderId,
                self._contract(order, self.working_contract),
                order,
                OrderState(status=self.listed),
            )
            self.status(order, self.listed, self.part)

    def push(self) -> None:
        """List this client's orders unasked, as the Gateway does on connecting.

        No list came when the client had no order (paper account, 2026-12-29).
        """
        own = [order for order in self.working if order.clientId == orders.CLIENT]
        if own:
            self.rows(own)
            self.ib.wrapper.openOrderEnd()

    def answer(self) -> None:
        """List every client's orders. The marker does not say what it ends."""
        self.rows(self.working)
        self.ib.wrapper.openOrderEnd()

    def _list(self) -> None:
        """Answer one request, or run the next script of a test instead."""
        if self.answers:
            self.answers.pop(0)()
            return
        self.rows(self.working)
        requests: Any = self.ib.client.reqAllOpenOrders
        if requests.call_count == 1:
            self.before_end()
        self.ib.wrapper.openOrderEnd()

    def _completed(self, _api: object) -> None:
        for order, status in self.completions:
            self.ib.wrapper.completedOrder(
                self._contract(order, CONTRACT),
                order,
                OrderState(completedStatus=status),
            )
        self.ib.wrapper.completedOrdersEnd()

    def _executions(self, number: int, _query: object) -> None:
        for row in self.executions:
            self.ib.wrapper.execDetails(number, self._contract(row, CONTRACT), row)
            if self.fees:
                self.ib.wrapper.commissionReport(
                    CommissionReport(row.execId, Decimal('0.01'), self.fees)
                )
        self.ib.wrapper.execDetailsEnd(number)

    def status(self, order: Order, status: str, filled: int = 0) -> None:
        """Deliver a broker status independent of ib_async's local state."""
        self.ib.wrapper.orderStatus(
            order.orderId,
            status,
            Decimal(filled),
            Decimal(10 - filled),
            None,
            order.permId,
            0,
            None,
            order.clientId,
            self.hold,
        )

    def _place(self, number: int, _contract: Contract, order: Order) -> None:
        row = replace(order, clientId=orders.CLIENT, permId=self.perm)
        self.placed.append(row)
        self.perm += 1
        if self.reply == 'refused':
            self.ib.wrapper.error(number, 201, ACCOUNT, '')
        elif self.reply:
            self.status(row, self.reply)
        self.after(self.ib.wrapper)

    def _cancel(self, number: int, _request: object) -> None:
        self.cancelled.append(number)
        if self.reply:
            # An order that is gone gets no answer.
            for order in self.working:
                if order.orderId == number:
                    self.status(order, self.reply)
        self.after(self.ib.wrapper)

    def run(
        self, *args: str, code: int = 0, reason: str = '', writes: int = 0
    ) -> dict[str, Any]:
        """Count transport calls and verify the operator's exact result."""
        self.path.write_text(json.dumps(self.data))
        self.clock.reset_mock()
        before = len(self.placed) + len(self.cancelled)
        status, line = operator.main(['--config', str(self.config), *args])
        assert status == code, line
        assert len(self.placed) + len(self.cancelled) - before == writes
        assert self.clock.now.call_count <= 1
        assert ACCOUNT.lower() not in line.lower()
        if self.journal.exists():
            assert ACCOUNT.lower() not in self.journal.read_text().lower()
        result = json.loads(line)
        if reason:
            assert reason in result['reason']
        return result

    def open(self) -> Order:
        """Place the opening order and return the acknowledged identity."""
        self.run('open', str(self.path), writes=1)
        return self.placed[-1]

    def filled(self, size: int = 10) -> None:
        """Send, then report an opening execution and a terminal order."""
        order = self.open()
        self.now = self.now.replace(hour=10)
        sign = 1 if order.action == 'BUY' else -1
        self.positions[901] = sign * size
        self.completions = [
            (
                replace(order, filledQuantity=Decimal(size)),
                'Filled' if size == 10 else 'Cancelled',
            )
        ]
        self.executions = [
            Execution(
                execId='abc',
                time=self.now,
                acctNumber=ACCOUNT,
                side='BOT' if sign > 0 else 'SLD',
                shares=Decimal(size),
                cumQty=Decimal(size),
                price=Decimal(51),
                clientId=order.clientId,
                orderId=order.orderId,
                permId=order.permId,
                orderRef=OPEN,
            )
        ]
