"""Simulated clients inside a real NautilusTrader node (design sections 4.9 and 11).

`NautilusSubmitter` is tested with Nautilus's own node, engines and risk
checks; only the two ends that would reach IB Gateway are replaced. The
instrument client loads the instruments, as Nautilus's IB data client does,
and the execution client answers each order as its script says. All values
are invented.
"""

import asyncio
import threading
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, final, override
lazy from collections.abc import Sequence

from nautilus_trader import common, config, live, model
from nautilus_trader.live import clients

from quant_trading.submit.nautilus import Wiring

ACCEPT = 'accept'
"""Acknowledge under a permanent id, as IB does once it has assigned one."""
ACCEPT_BY_ORDER_ID = 'accept_by_order_id'
"""Acknowledge under IB's order id, before a permanent id exists."""
REJECT = 'reject'
CANCEL = 'cancel'
SILENT = 'silent'
"""Take the order and never answer."""
LATE_ACCEPT = 'late_accept'
"""Acknowledge only after `SimulatedVenue.late_seconds`."""
FILL_FIRST = 'fill_first'
"""Report the fill before any acknowledgment."""
DENY_AFTER_SUBMIT = 'deny_after_submit'
"""Report the order submitted, then denied, as a failed send is reported."""
DENY_BEFORE_SUBMIT = 'deny_before_submit'
"""Deny in the execution client, before the order is reported submitted."""
RAISE = 'raise'
"""Fail inside the execution client while it sends the order."""
INSTRUMENT_CLIENT = 'SIM-INSTRUMENTS'
EXEC_CLIENT = 'SIM-IB'
FIRST_PERM_ID = 9001
FIRST_ORDER_ID = 41
VENUE = 'SIMIB'
FIRST_RESTING_ID = 7001


@dataclass(frozen=True, slots=True)
class Received:
    """One order as it arrived at the simulated execution client."""

    client_order_id: str
    instrument_id: str
    side: str
    quantity: Decimal
    order_type: str
    time_in_force: str
    price: Decimal | None


@dataclass(slots=True)
class SimulatedVenue:
    """What the simulated clients load and answer, and what they saw."""

    instruments: dict[int, str]
    """Per contract id, the instrument the venue loads for it."""
    answers: dict[str, str] = field(default_factory=dict[str, str])
    """Per client order id, how the order is answered; `ACCEPT` if not named."""
    price_precision: int = 2
    connects: bool = True
    connect_seconds: float = 0
    """How long the simulated Gateway takes to answer the connection."""
    late_seconds: float = 0
    """How long a `LATE_ACCEPT` takes."""
    positions: dict[str, tuple[int, Decimal | None]] = field(
        default_factory=dict[str, tuple[int, Decimal | None]]
    )
    """Per instrument id, the shares the account holds when the node starts,
    and the average price the venue reports for them, if it reports one."""
    resting: dict[str, str] = field(default_factory=dict[str, str])
    """Per client order id, the instrument of an order of one share that is
    already open at the venue when the node starts."""
    received: list[Received] = field(default_factory=list[Received])
    cancels: list[str] = field(default_factory=list[str])
    """Client order ids the node asked to cancel; a stop must leave it empty."""
    lock: threading.Lock = field(default_factory=threading.Lock)


_NO_VENUE = SimulatedVenue({}, connects=False)
"""What a simulated client holds until its factory gives it the test's venue."""


def equity(instrument_id: str, contract_id: int, precision: int) -> model.Equity:
    """Return a stock as Nautilus's IB adapter describes one, by its contract id."""
    identifier = model.InstrumentId.from_str(instrument_id)
    return model.Equity(
        identifier,
        model.Symbol(instrument_id.partition('.')[0]),
        model.Currency.from_str('USD'),
        precision,
        model.Price.from_str(f'{Decimal(1).scaleb(-precision):f}'),
        0,
        0,
        info={'contract': {'conId': contract_id}},
    )


@final
class _InstrumentClient(clients.DataClient):
    """Puts the venue's instruments into the node's cache when it connects."""

    venue_state: SimulatedVenue = _NO_VENUE

    @override
    async def _connect(self) -> None:
        state = self.venue_state
        await asyncio.sleep(state.connect_seconds)
        if not state.connects:
            message = 'the simulated Gateway refuses the connection'
            raise ConnectionRefusedError(message)
        for contract_id, instrument_id in state.instruments.items():
            self._handle_instrument(
                equity(instrument_id, contract_id, state.price_precision)
            )

    @override
    async def _disconnect(self) -> None:
        return


@final
class _ExecutionClient(clients.ExecutionClient):
    """Answers each order as the venue's script says and remembers what it saw."""

    venue_state: SimulatedVenue = _NO_VENUE
    accepted: int = 0

    @override
    async def _connect(self) -> None:
        funds = model.Money.from_str('1000000.00 USD')
        self.generate_account_state(
            [model.AccountBalance(funds, model.Money.from_str('0.00 USD'), funds)],
            [],
            True,  # noqa: FBT003 - Nautilus's own signature.
            self.clock.timestamp_ns(),
        )

    @override
    async def _disconnect(self) -> None:
        return

    @override
    def _handles_order_venue(self, venue: model.Venue | None) -> bool:
        return True

    @override
    async def _generate_mass_status(
        self, lookback_mins: int | None
    ) -> model.ExecutionMassStatus:
        """Report what the account already holds, for startup reconciliation."""
        state = self.venue_state
        now = self.clock.timestamp_ns()
        status = model.ExecutionMassStatus(
            self.client_id, self.account_id, model.Venue(VENUE), now
        )
        status.add_position_reports(
            [
                model.PositionStatusReport(
                    self.account_id,
                    model.InstrumentId.from_str(instrument_id),
                    model.PositionSide.LONG,
                    model.Quantity.from_int(shares),
                    now,
                    now,
                    avg_px_open=average,
                )
                for instrument_id, (shares, average) in state.positions.items()
            ]
        )
        status.add_order_reports(
            [
                model.OrderStatusReport(
                    self.account_id,
                    model.InstrumentId.from_str(instrument_id),
                    model.VenueOrderId(f'PERM-{FIRST_RESTING_ID + number}'),
                    model.OrderSide.BUY,
                    model.OrderType.MARKET,
                    model.TimeInForce.AT_THE_OPEN,
                    model.OrderStatus.ACCEPTED,
                    model.Quantity.from_int(1),
                    model.Quantity.from_int(0),
                    now,
                    now,
                    now,
                    client_order_id=model.ClientOrderId(client_order_id),
                )
                for number, (client_order_id, instrument_id) in enumerate(
                    state.resting.items()
                )
            ]
        )
        return status

    @override
    async def _submit_order(self, command: live.SubmitOrder) -> None:
        order: Any = command.order
        state = self.venue_state
        order_id = str(order.client_order_id)
        price = getattr(order, 'price', None)
        with state.lock:
            state.received.append(
                Received(
                    order_id,
                    str(order.instrument_id),
                    order.side.name,
                    order.quantity.as_decimal(),
                    order.order_type.name,
                    order.time_in_force.name,
                    None if price is None else price.as_decimal(),
                )
            )
        answer = state.answers.get(order_id, ACCEPT)
        now = self.clock.timestamp_ns()
        if answer == RAISE:
            message = 'the simulated send failed for account SIM000'
            raise RuntimeError(message)
        if answer == DENY_BEFORE_SUBMIT:
            self.generate_order_denied(order, 'SUBMIT_FAILED: account SIM000')
            return
        self.generate_order_submitted(order)
        if answer == DENY_AFTER_SUBMIT:
            self.generate_order_denied(
                order, 'NOTIONAL_EXCEEDS_MAX_PER_ORDER: not the risk engine'
            )
            return
        if answer == LATE_ACCEPT:
            await asyncio.sleep(state.late_seconds)
            answer = ACCEPT
        if answer == FILL_FIRST:
            self.generate_order_filled(
                order,
                model.VenueOrderId(f'PERM-{FIRST_PERM_ID + self.accepted}'),
                None,
                model.TradeId('SIM-1'),
                order.quantity,
                model.Price.from_str('500.00'),
                model.Currency.from_str('USD'),
                None,
                model.LiquiditySide.TAKER,
                now,
            )
            return
        if answer in {ACCEPT, ACCEPT_BY_ORDER_ID}:
            number = self.accepted
            self.accepted = number + 1
            venue_order_id = (
                f'PERM-{FIRST_PERM_ID + number}'
                if answer == ACCEPT
                else str(FIRST_ORDER_ID + number)
            )
            self.generate_order_accepted(order, model.VenueOrderId(venue_order_id), now)
        elif answer == REJECT:
            self.generate_order_rejected(
                order,
                'simulated rejection for account SIM000',
                now,
                False,  # noqa: FBT003 - Nautilus's own signature.
            )
        elif answer == CANCEL:
            self.generate_order_canceled(order, None, now)

    @override
    async def _cancel_order(self, command: live.CancelOrder) -> None:
        with self.venue_state.lock:
            self.venue_state.cancels.append(str(command.client_order_id))

    @override
    async def _cancel_all_orders(self, command: live.CancelAllOrders) -> None:
        with self.venue_state.lock:
            self.venue_state.cancels.append('all')


def simulated_wiring(venue: SimulatedVenue, *, client_id: int = 17) -> Wiring:
    """Return the simulated clients for a node, in place of `ib_wiring`."""

    class InstrumentFactory(clients.DataClientFactory):
        @staticmethod
        @override
        def create(
            *,
            name: str,
            config: config.DataClientConfig,
            cache: live.ClientCache,
            clock: common.Clock,
        ) -> clients.DataClient:
            client = _InstrumentClient(
                name=name, config=config, cache=cache, clock=clock
            )
            client.venue_state = venue
            return client

    class ExecutionFactory(clients.ExecutionClientFactory):
        @staticmethod
        @override
        def create(
            *,
            name: str,
            config: config.ExecutionClientConfig,
            cache: live.ClientCache,
            clock: common.Clock,
            trader_id: model.TraderId,
        ) -> clients.ExecutionClient:
            client = _ExecutionClient(
                name=name,
                config=config,
                cache=cache,
                clock=clock,
                trader_id=trader_id,
                venue=model.Venue(VENUE),
                account_id=model.AccountId(f'{name}-001'),
                account_type=model.AccountType.MARGIN,
                oms_type=model.OmsType.NETTING,
                base_currency=model.Currency.from_str('USD'),
            )
            client.venue_state = venue
            return client

    def add(
        builder: live.LiveNodeBuilder, _contract_ids: Sequence[int], _seconds: float
    ) -> live.LiveNodeBuilder:
        return builder.add_data_client(
            INSTRUMENT_CLIENT, InstrumentFactory(), config.DataClientConfig()
        ).add_exec_client(
            EXEC_CLIENT,
            ExecutionFactory(),
            config.ExecutionClientConfig(),
            live.RoutingConfig(default=True),
        )

    return Wiring(client_id, EXEC_CLIENT, add)
