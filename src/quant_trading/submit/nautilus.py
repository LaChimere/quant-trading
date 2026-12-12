"""The `Submitter` port over a NautilusTrader live node (design sections 4.5 and 4.9).

One node per batch, in a thread of the run's process, with no persisted
cache. The node's strategy sends one order at a time, as the caller hands
them over, and reports what the node's events say. Prices come from the
batch, not from a market-data subscription: a small data client inside the
node answers the strategy's bar subscription with one bar per instrument.

The node object must be built, run and disposed of in one thread; only its
handle and the queues of `_Link` cross to the caller's thread.
"""

import gc
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from types import MappingProxyType
from typing import Any, Protocol, cast, final, override
lazy from collections.abc import Callable, Mapping, Sequence
lazy from pathlib import Path

from nautilus_trader import common, config, live, model, trading
from nautilus_trader.adapters import interactive_brokers
from nautilus_trader.live import clients

from quant_trading.common.records import IbIds, OrderType, TimeInForce
from quant_trading.orders.planning import Side
from quant_trading.submit.port import (
    Outcome,
    Session,
    SubmitResult,
    SubmitterError,
    not_sent,
)
lazy from quant_trading.broker.ib import Connection
lazy from quant_trading.submit.port import NodeStart, SubmittableOrder

TRADER_ID = 'QT-001'
STRATEGY_ID = 'QT-SUBMIT'
PRICE_CLIENT = 'QT-PRICES'
"""The data client inside the node that answers with the batch's prices."""
IB_CLIENT = 'IB'
_POLL = timedelta(milliseconds=20)
_POLL_TIMER = 'qt-poll'
_STEP_SECONDS = 0.02
_ASK_AGAIN = 0.5
_READY = 'ready'
_GRACE_SECONDS = 2.0
"""Added to the acknowledgment timeout for the hand-over between the threads."""
_NO_REASON_CODE = 'no reason code'
_GIT = shutil.which('git') or 'git'
_GIT_SECONDS = 10
RISK_DENIALS = frozenset(
    {
        'CUMULATIVE_NOTIONAL_EXCEEDS_FREE_BALANCE',
        'INSTRUMENT_NOT_FOUND',
        'INVALID_MAX_NOTIONAL_PER_ORDER',
        'MARKET_PRICE_UNAVAILABLE',
        'NOTIONAL_BELOW_MINIMUM',
        'NOTIONAL_CALCULATION_FAILED',
        'NOTIONAL_EXCEEDS_FREE_BALANCE',
        'NOTIONAL_EXCEEDS_MAXIMUM',
        'NOTIONAL_EXCEEDS_MAX_PER_ORDER',
        'PRICE_NOT_POSITIVE',
        'PRICE_PRECISION_EXCEEDS_MAXIMUM',
        'QUANTITY_BELOW_MINIMUM',
        'QUANTITY_EXCEEDS_MAXIMUM',
        'QUANTITY_PRECISION_EXCEEDS_MAXIMUM',
        'RATE_LIMIT_EXCEEDED',
        'TRADING_HALTED',
        'TRADING_STATE_REDUCING',
    }
)
"""The reason codes only Nautilus's risk engine gives a denial (`crates/risk`).

A denial with one of them, before the order was submitted, is final: the
order never reached an execution client. Any other denial can come from the
execution engine or an adapter, `SUBMIT_FAILED` among them, and is treated
as unknown.
"""

_SIDES = {Side.BUY: model.OrderSide.BUY, Side.SELL: model.OrderSide.SELL}
_TIMES_IN_FORCE = {
    (OrderType.MARKET, TimeInForce.OPENING_AUCTION): model.TimeInForce.AT_THE_OPEN,
    (OrderType.LIMIT, TimeInForce.OPENING_AUCTION): model.TimeInForce.AT_THE_OPEN,
    (OrderType.MARKET, TimeInForce.DAY): model.TimeInForce.DAY,
    (OrderType.LIMIT, TimeInForce.DAY): model.TimeInForce.DAY,
    # The IB adapter turns these two into market-on-close and limit-on-close.
    (OrderType.MARKET_ON_CLOSE, TimeInForce.DAY): model.TimeInForce.AT_THE_CLOSE,
    (OrderType.LIMIT_ON_CLOSE, TimeInForce.DAY): model.TimeInForce.AT_THE_CLOSE,
}


@dataclass(frozen=True, slots=True)
class NodeSettings:
    """What every node of one account is built with."""

    instruments: Mapping[int, str]
    """Per contract id, the instrument's id in Nautilus, such as `SPY.ARCA`.

    The node's risk limit is set per instrument id before the node connects,
    so the id must be known ahead. A node whose instrument of that id is
    another contract does not start.
    """
    start_seconds: float
    """How long the node may take to connect, load instruments and prices."""
    stop_seconds: float
    """How long the node may take to end."""
    log_directory: Path | None = None
    """Where Nautilus writes its log, or None for no log at all.

    The log names the account. It is for a look on the owner's machine and
    belongs in a folder git ignores.
    """


@dataclass(frozen=True, slots=True)
class Wiring:
    """The clients a node is built with; a test hands over simulated ones."""

    client_id: int
    """The IB client id the node's orders are placed under."""
    exec_client: str
    """The name of the node's execution client."""
    add_clients: Callable[
        [live.LiveNodeBuilder, Sequence[int], float], live.LiveNodeBuilder
    ]
    """Adds the execution client and whatever loads the instruments, for
    the contract ids and the request timeout given."""


def ib_wiring(connection: Connection) -> Wiring:
    """Return the clients for IB Gateway: Nautilus's IB data and execution clients.

    Both use the one client id and so share one connection. The data client
    subscribes to nothing; it is there because it is what puts the loaded
    instruments into the node's cache. Neither reconnects: a run that loses
    its connection stops, and recovery settles its orders.
    """

    def add(
        builder: live.LiveNodeBuilder, contract_ids: Sequence[int], seconds: float
    ) -> live.LiveNodeBuilder:
        provider = interactive_brokers.InteractiveBrokersInstrumentProviderConfig(
            symbology_method=interactive_brokers.SymbologyMethod.SIMPLIFIED,
            load_contracts=[{'conId': contract_id} for contract_id in contract_ids],
        )
        connect = max(1, round(connection.connect_seconds))
        request = max(1, round(seconds))
        data = interactive_brokers.InteractiveBrokersDataClientConfig(
            host=connection.host,
            port=connection.port,
            client_id=connection.client_id,
            instrument_provider=provider,
            connection_timeout=connect,
            request_timeout=request,
            max_reconnect_attempts=0,
        )
        execution = interactive_brokers.InteractiveBrokersExecutionClientConfig(
            host=connection.host,
            port=connection.port,
            client_id=connection.client_id,
            account_id=connection.account,
            instrument_provider=provider,
            connection_timeout=connect,
            request_timeout=request,
            max_reconnect_attempts=0,
        )
        return builder.add_data_client(
            IB_CLIENT, interactive_brokers.InteractiveBrokersDataClientFactory(), data
        ).add_exec_client(
            IB_CLIENT,
            interactive_brokers.InteractiveBrokersExecutionClientFactory(),
            execution,
            live.RoutingConfig(default=True),
        )

    return Wiring(connection.client_id, IB_CLIENT, add)


def bar_type(instrument_id: str) -> model.BarType:
    """Return the bar type the batch's price of an instrument is published as."""
    return model.BarType.from_str(f'{instrument_id}-1-DAY-LAST-EXTERNAL')


def reason_code(reason: object) -> str:
    """Return the code a Nautilus denial starts with, and none of the text after it.

    Nautilus writes `CODE: details`. The details can hold amounts and, from
    an adapter, names; only a code of capital letters and underscores is kept.
    """
    code = str(reason).partition(':')[0]
    if code and code.isascii() and code.replace('_', '').isalpha() and code.isupper():
        return code
    return _NO_REASON_CODE


@dataclass(frozen=True, slots=True)
class _Request:
    """One order on its way from the caller's thread to the node's."""

    order: SubmittableOrder
    instrument_id: str


class _Link:
    """What the caller's thread and the node's thread share.

    Everything here is safe to use from both: two queues, two events and a
    handle that Nautilus allows to be used from another thread.
    """

    def __init__(self, cutoff: datetime, now: Callable[[], datetime]) -> None:
        self.cutoff = cutoff
        self.now = now
        self.requests: queue.Queue[_Request] = queue.Queue()
        self.answers: queue.Queue[tuple[str, SubmitResult | str]] = queue.Queue()
        self.closed = threading.Event()
        """Set once nothing more may be sent; the strategy asks before each order."""
        self.ended = threading.Event()
        """Set when the node's thread is done."""
        self.handle: live.LiveNodeHandle | None = None

    def answer(self, key: str, value: SubmitResult | str) -> None:
        """Tell the caller's thread something from the node's."""
        self.answers.put((key, value))


def _unknown(note: str) -> SubmitResult:
    return SubmitResult(Outcome.UNKNOWN, None, note)


@final
class _PriceClient(clients.DataClient):
    """Answers a bar subscription with the batch's price of the instrument."""

    prices: Mapping[str, Decimal] = MappingProxyType({})
    """Per Nautilus instrument id; the factory sets it right after building."""

    @override
    async def _connect(self) -> None:
        return

    @override
    async def _disconnect(self) -> None:
        return

    @override
    async def _subscribe_bars(self, command: live.SubscribeBars) -> None:
        now = self.clock.timestamp_ns()
        for wanted in command.bar_types:
            instrument_id = wanted.instrument_id
            instrument = self.cache.instrument(instrument_id)
            price = self.prices.get(str(instrument_id))
            if instrument is None or price is None:
                # Without a bar the strategy never reports ready, and the start fails.
                continue
            # The risk engine multiplies this by the quantity for its limit. A
            # price finer than the instrument's is rounded up, so the node's
            # limit is never looser than the batch's own arithmetic.
            step = Decimal(1).scaleb(-instrument.price_precision)
            quoted = model.Price.from_str(
                f'{price.quantize(step, rounding=ROUND_CEILING):f}'
            )
            self._handle_data(
                model.Bar(
                    wanted,
                    quoted,
                    quoted,
                    quoted,
                    quoted,
                    model.Quantity.from_int(0),
                    now,
                    now,
                )
            )

    @override
    async def _unsubscribe_bars(self, command: live.UnsubscribeBars) -> None:
        return


def _price_factory(prices: Mapping[str, Decimal]) -> clients.DataClientFactory:
    """Build the factory Nautilus asks for the price client."""

    class Factory(clients.DataClientFactory):
        @staticmethod
        @override
        def create(
            *,
            name: str,
            config: config.DataClientConfig,
            cache: live.ClientCache,
            clock: common.Clock,
        ) -> clients.DataClient:
            client = _PriceClient(name=name, config=config, cache=cache, clock=clock)
            client.prices = prices
            return client

    return Factory()


@dataclass(frozen=True, slots=True)
class _Work:
    """What the strategy of one node is there for."""

    link: _Link
    instruments: Mapping[int, str]
    """Per contract id, the Nautilus instrument id of each instrument with a price."""
    exec_client: str
    client_id: int


class _StrategyCalls(Protocol):
    """The two calls of Nautilus's strategy whose stubs leave a type open."""

    def subscribe_bars(
        self, bar_type: model.BarType, *, client_id: model.ClientId
    ) -> None:
        """Ask a data client for an instrument's bars."""
        ...

    def submit_order(self, order: Any, *, client_id: model.ClientId) -> None:
        """Send an order through an execution client."""
        ...


@final
class _SubmittingStrategy(trading.Strategy):
    """Sends the orders the caller hands over, one at a time, and reports each.

    `manage_stop` stays off, so stopping the node cancels nothing and closes
    nothing (design section 4.5).
    """

    assigned: _Work | None = None
    """Set right after building, before the strategy joins the node."""
    waiting_for: str | None = None
    submitted: bool = False
    """Whether the order in flight has passed the risk engine."""
    priced: frozenset[str] = frozenset()

    @property
    def work(self) -> _Work:
        """What this strategy was built to do."""
        if self.assigned is None:
            message = 'the strategy was given no work'
            raise RuntimeError(message)
        return self.assigned

    @override
    def on_start(self) -> None:
        for contract_id, text in self.work.instruments.items():
            instrument = self.cache.instrument(model.InstrumentId.from_str(text))
            if instrument is None:
                self.work.link.answer(_READY, f'the node loaded no instrument {text}')
                return
            info = cast('dict[str, Any]', instrument.info or {})
            contract = cast('dict[str, Any]', info.get('contract') or {})
            if contract.get('conId') != contract_id:
                self.work.link.answer(
                    _READY, f'instrument {text} is not contract {contract_id}'
                )
                return
        calls = cast('_StrategyCalls', self)
        for text in self.work.instruments.values():
            calls.subscribe_bars(bar_type(text), client_id=model.ClientId(PRICE_CLIENT))
        self.clock.set_timer(_POLL_TIMER, _POLL, callback=self.poll)

    @override
    def on_bar(self, bar: model.Bar) -> None:
        was = self.priced
        self.priced = was | {str(bar.bar_type.instrument_id)}
        if self.priced != was and self.priced >= set(self.work.instruments.values()):
            self.work.link.answer(_READY, '')

    def poll(self, _event: object) -> None:
        """Take the next order from the caller, if one waits and none is in flight."""
        if self.waiting_for is not None:
            return
        try:
            request = self.work.link.requests.get_nowait()
        except queue.Empty:
            return
        order_id = request.order.client_order_id
        if self.work.link.closed.is_set():
            self.work.link.answer(
                order_id, not_sent('the submitter gave up on the order')
            )
            return
        # The cutoff is asked again here, right before the order leaves (section 4.3).
        if self.work.link.now() >= self.work.link.cutoff:
            self.work.link.answer(order_id, not_sent('the cutoff has passed'))
            return
        self.waiting_for = order_id
        cast('_StrategyCalls', self).submit_order(
            self.build(request), client_id=model.ClientId(self.work.exec_client)
        )

    def build(self, request: _Request) -> Any:
        """Turn an approved order into Nautilus's, under its own client order id."""
        order, terms = request.order.order, request.order.terms
        instrument_id = model.InstrumentId.from_str(request.instrument_id)
        side = _SIDES[order.side]
        quantity = model.Quantity.from_int(order.quantity)
        time_in_force = _TIMES_IN_FORCE[
            OrderType(terms.order_type), TimeInForce(terms.time_in_force)
        ]
        client_order_id = model.ClientOrderId(request.order.client_order_id)
        if terms.limit_price is None:
            return self.order_factory.market(
                instrument_id,
                side,
                quantity,
                time_in_force=time_in_force,
                client_order_id=client_order_id,
            )
        return self.order_factory.limit(
            instrument_id,
            side,
            quantity,
            model.Price.from_str(f'{terms.limit_price:f}'),
            time_in_force=time_in_force,
            client_order_id=client_order_id,
        )

    @override
    def on_order_event(self, event: Any) -> None:
        order_id = str(event.client_order_id)
        if order_id != self.waiting_for:
            return
        if isinstance(event, model.OrderInitialized):
            return
        if isinstance(event, model.OrderSubmitted):
            self.submitted = True
            return
        left_the_engine, self.submitted = self.submitted, False
        self.waiting_for = None
        if isinstance(event, model.OrderAccepted):
            ids = IbIds(self.work.client_id, str(event.venue_order_id))
            self.work.link.answer(order_id, SubmitResult(Outcome.ACKNOWLEDGED, ids, ''))
        elif (
            isinstance(event, model.OrderDenied)
            and not left_the_engine
            and reason_code(event.reason) in RISK_DENIALS
        ):
            note = f'Nautilus denied the order: {reason_code(event.reason)}'
            self.work.link.answer(order_id, SubmitResult(Outcome.DENIED, None, note))
        elif isinstance(event, model.OrderDenied):
            # A denial from past the risk engine does not show that nothing left.
            note = (
                'the node reported OrderDenied that is not the risk '
                f"engine's: {reason_code(event.reason)}"
            )
            self.work.link.answer(order_id, _unknown(note))
        else:
            # A rejection or a cancel can be Nautilus's own or IB's (section 4.1).
            note = f'the node reported {type(event).__name__} before an acknowledgment'
            self.work.link.answer(order_id, _unknown(note))


class NautilusSubmitter:
    """Submit one batch's orders through a NautilusTrader live node."""

    def __init__(
        self,
        settings: NodeSettings,
        wiring: Wiring,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """Remember how nodes are built; `now` replaces the system clock in a test."""
        self._settings = settings
        self._wiring = wiring
        self._now = now or (lambda: datetime.now(UTC))
        self._session: Session | None = None
        self._link: _Link | None = None
        self._thread: threading.Thread | None = None

    def start(self, start: NodeStart) -> None:
        """Start a node for the batch and wait until it has instruments and prices."""
        if self._thread is not None:
            message = 'the submitter was already started'
            raise SubmitterError(message)
        session = Session(start)
        if self._settings.log_directory is not None:
            require_ignored(self._settings.log_directory)
        missing = sorted(set(start.prices) - set(self._settings.instruments))
        if missing:
            message = f'no Nautilus instrument id is configured for contracts {missing}'
            raise SubmitterError(message)
        link = _Link(start.cutoff, self._now)
        thread = threading.Thread(
            target=self._run_node, args=(start, link), name='qt-node', daemon=True
        )
        self._link, self._thread = link, thread
        thread.start()
        problem = self._wait_until_ready(link)
        if problem:
            message = f'the node did not start: {problem}'
            try:
                self.stop()
            except SubmitterError as error:
                message = f'{message}; {error}'
            raise SubmitterError(message)
        self._session = session

    def _wait_until_ready(self, link: _Link) -> str:
        """Return what kept the node from being ready, or an empty text."""
        try:
            key, value = link.answers.get(timeout=self._settings.start_seconds)
        except queue.Empty:
            return f'not ready within {self._settings.start_seconds:g} seconds'
        if key != _READY:
            return 'an unexpected answer came first'
        return cast('str', value)

    def _build(self, start: NodeStart, link: _Link) -> live.LiveNode:
        """Build the node for one batch; runs in the node's thread."""
        settings, wiring = self._settings, self._wiring
        instruments = {
            contract_id: settings.instruments[contract_id]
            for contract_id in sorted(start.prices)
        }
        stop_seconds = max(1, round(settings.stop_seconds))
        builder = (
            live.LiveNode.builder(
                'qt', model.TraderId(TRADER_ID), common.Environment.LIVE
            )
            .with_logging(_logging(settings.log_directory))
            .with_load_state(False)  # noqa: FBT003 - Nautilus's own signature.
            .with_save_state(False)  # noqa: FBT003 - Nautilus's own signature.
            .with_timeout_connection_secs(max(1, round(settings.start_seconds)))
            .with_timeout_reconciliation_secs(max(1, round(settings.start_seconds)))
            .with_timeout_disconnection_secs(stop_seconds)
            .with_delay_post_stop_secs(0)
            .with_risk_engine_config(
                live.LiveRiskEngineConfig(
                    bypass=False,
                    max_notional_per_order=dict.fromkeys(
                        instruments.values(), f'{start.max_notional_per_order:f}'
                    ),
                )
            )
            .with_exec_engine_config(
                live.LiveExecutionEngineConfig(
                    # Startup reconciliation only asks IB; it sends nothing.
                    reconciliation=True,
                    submission_recovery_policy=(
                        live.SubmissionRecoveryPolicy.RETAIN_UNRESOLVED
                    ),
                )
            )
        )
        builder = wiring.add_clients(
            builder, list(instruments), settings.start_seconds
        ).add_data_client(
            PRICE_CLIENT,
            _price_factory(
                {text: start.prices[key] for key, text in instruments.items()}
            ),
            config.DataClientConfig(),
        )
        node = builder.build()
        strategy = _SubmittingStrategy(
            trading.StrategyConfig(
                strategy_id=model.StrategyId(STRATEGY_ID), manage_stop=False
            )
        )
        strategy.assigned = _Work(
            link, instruments, wiring.exec_client, wiring.client_id
        )
        node.add_strategy(strategy)
        return node

    def _run_node(self, start: NodeStart, link: _Link) -> None:
        """Build, run and dispose of the node; the whole life of the node's thread."""
        try:
            node = self._build(start, link)
        except Exception as error:  # noqa: BLE001 - whatever Nautilus raises ends the start.
            link.answer(_READY, f'building it failed ({type(error).__name__})')
            link.ended.set()
            return
        link.handle = node.handle()
        try:
            node.run()
        except Exception as error:  # noqa: BLE001 - whatever Nautilus raises ends the node.
            # Nautilus's message can name the account; only the kind is passed on.
            link.answer(_READY, f'running it failed ({type(error).__name__})')
        finally:
            link.closed.set()
            try:
                node.dispose()
            finally:
                del node
                _free_in_this_thread()
                link.ended.set()

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Hand one order to the node's strategy and wait for what becomes of it."""
        session, link = self._session, self._link
        if session is None or link is None:
            message = 'the submitter is not started'
            raise SubmitterError(message)
        instrument_id = self._settings.instruments.get(order.order.contract_id, '')
        return session.send(
            order,
            now=self._now(),
            hand_over=lambda: self._hand_over(link, session, order, instrument_id),
        )

    def _hand_over(
        self,
        link: _Link,
        session: Session,
        order: SubmittableOrder,
        instrument_id: str,
    ) -> SubmitResult:
        """Queue the order for the strategy and wait for its answer."""
        if link.ended.is_set() or link.closed.is_set():
            return not_sent('the node is no longer running')
        link.requests.put(_Request(order, instrument_id))
        wait = session.start.acknowledgment_timeout.total_seconds() + _GRACE_SECONDS
        deadline = time.monotonic() + wait
        while (left := deadline - time.monotonic()) > 0:
            try:
                key, value = link.answers.get(timeout=min(left, _STEP_SECONDS))
            except queue.Empty:
                if link.ended.is_set() and link.answers.empty():
                    break
                continue
            # An answer under another key is a late one for an order given up on.
            if key == order.client_order_id and isinstance(value, SubmitResult):
                return value
        # From here on the strategy sends nothing more, whatever it still holds.
        link.closed.set()
        if link.ended.is_set():
            return _unknown('the node ended before it answered')
        return _unknown('no answer from the node within the acknowledgment timeout')

    def stop(self) -> None:
        """End the node and wait for its thread; resting orders are left alone."""
        link, thread = self._link, self._thread
        if link is None or thread is None:
            return
        link.closed.set()
        self._session = None
        deadline = time.monotonic() + self._settings.stop_seconds
        asked = 0.0
        while thread.is_alive() and time.monotonic() < deadline:
            # The handle exists once the node is built. A stop that arrives
            # while the node is still starting can be lost, so it is repeated.
            if link.handle is not None and time.monotonic() - asked >= _ASK_AGAIN:
                link.handle.stop()
                asked = time.monotonic()
            thread.join(_STEP_SECONDS)
        if thread.is_alive():
            message = 'the node did not stop in time'
            raise SubmitterError(message)
        self._link = self._thread = None


def _free_in_this_thread() -> None:
    """Free what the node left behind, in the node's own thread.

    Nautilus's objects may only be freed in the thread that made them. Some
    are released by Nautilus while it does not hold the interpreter lock;
    those wait until Nautilus is next called, in whichever thread that is.
    Calling it here, between two collections, frees them in this thread.
    """
    gc.collect()
    model.TraderId(TRADER_ID)
    gc.collect()


def require_ignored(directory: Path) -> None:
    """Refuse a log directory whose files git could commit.

    Nautilus's log names the account, the machine and the orders. A
    directory outside any git work tree is fine; inside one, git itself is
    asked whether it ignores the directory.
    """
    place = directory.absolute()
    root = next((up for up in (place, *place.parents) if (up / '.git').exists()), None)
    if root is None:
        return
    try:
        asked = subprocess.run(  # noqa: S603 - git, with the directory's own path
            [_GIT, '-C', str(root), 'check-ignore', '-q', str(place)],
            capture_output=True,
            timeout=_GIT_SECONDS,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        ignored = False
    else:
        ignored = asked.returncode == 0
    if not ignored:
        message = 'the log directory is in a git work tree and git does not ignore it'
        raise SubmitterError(message)


def _logging(directory: Path | None) -> common.LoggerConfig:
    """Return Nautilus's logging: nothing on the screen, a file only if asked for.

    Nautilus's log lines name the account, so none may reach a terminal or a
    CI log.
    """
    if directory is None:
        return common.LoggerConfig(bypass_logging=True, print_config=False)
    return common.LoggerConfig(
        stdout_level=common.LogLevel.OFF,
        fileout_level=common.LogLevel.INFO,
        file_config=common.FileWriterConfig(directory=str(directory)),
        print_config=False,
        is_colored=False,
    )


def ib_submitter(connection: Connection, settings: NodeSettings) -> NautilusSubmitter:
    """Return the submitter the run uses against IB Gateway."""
    return NautilusSubmitter(settings, ib_wiring(connection))
