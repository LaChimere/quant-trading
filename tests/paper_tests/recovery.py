"""Interrupt a paper run or replay a settled order (design sections 4.1 and 9.1)."""

import argparse
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from quant_trading import __main__ as program
from quant_trading.broker.flex import REPORT_ZONE, NoFlex
from quant_trading.broker.port import BrokerError
from quant_trading.common.records import OrderTerms, OrderType, TimeInForce
from quant_trading.ledger.reconcile import ledger_positions
from quant_trading.ledger.store import (
    Adjustment,
    AdjustmentSource,
    Ledger,
    NewBatch,
    NewOrder,
)
from quant_trading.orders.planning import Order, Side
from quant_trading.orders.states import BatchState, OrderState
from quant_trading.run import cli
from quant_trading.run.config import Mode, check_paths_are_private, load_config
from quant_trading.run.lock import (
    RunLock,
    RunLockHeldError,
    RunLockLostError,
    lock_path,
)
from quant_trading.run.settle import FlexAccess, read_checked_records, settle
from quant_trading.submit.port import Outcome, SubmitterError
from tests.paper_tests import gateway
from tests.paper_tests.common import (
    PaperOnlyError,
    check_account_type,
    checked_facts,
    read_dotenv,
    settings_from,
    write_result,
)
from tests.paper_tests.reads import SPY
lazy from quant_trading.broker.port import Broker
lazy from quant_trading.ledger.store import OrderRecord
lazy from quant_trading.run.config import Config
lazy from quant_trading.run.ports import Clock
lazy from quant_trading.run.rebalance import Ports
lazy from quant_trading.submit.port import NodeStart, SubmitResult, SubmittableOrder
lazy from tests.paper_tests.common import Settings

CRASH = 86
CONFIG = Path('config/paper.toml')


def drill_config(stage: str, settings: Settings) -> Config:
    """Use the program's client id and lock even for the unsent order."""
    config = load_config(CONFIG)
    target = config.gateway
    if config.mode is not Mode.PAPER or (config.account, target.host, target.port) != (
        settings.account,
        settings.host,
        settings.port,
    ):
        raise PaperOnlyError('the configuration and paper settings must agree')
    check_paths_are_private(CONFIG, config)
    if stage in {'after', 'replay'}:
        if not config.paths.ledger.is_file():
            raise PaperOnlyError('the regular paper ledger must already exist')
        return config
    folder = config.paths.ledger.parent / 'recovery-before'
    paths = replace(
        config.paths,
        ledger=folder / 'ledger.sqlite',
        snapshots=folder / 'snapshots',
        reports=folder / 'reports',
    )
    if (
        config.paths.ledger.resolve() == paths.ledger.resolve()
        or config.label == 'unsent'
    ):
        raise PaperOnlyError('the drill needs its own ledger and label')
    isolated = replace(config, paths=paths, label='unsent')
    check_paths_are_private(CONFIG, isolated)
    return isolated


def _plan_again(
    source: Ledger, scratch: Ledger, account: str, now: datetime
) -> OrderRecord:
    """Rebuild today's batch up to the last write before submission."""
    today = now.astimezone(REPORT_ZONE).date()
    batches = [
        batch
        for batch in source.batches(account, BatchState.CLOSED)
        if batch.fill_session == today
    ]
    if source.blocks(account) or len(batches) != 1:
        raise PaperOnlyError('replay needs a clear ledger with one closed batch today')
    batch = batches[0]
    name = batch.batch_id
    orders = source.orders(name)
    if len(orders) != 1 or orders[0].state is not OrderState.FILLED:
        raise PaperOnlyError('replay needs a single filled order')
    original = orders[0]
    times = {event.state: event.at for event in source.batch_events(name)}
    prepared = times[BatchState.PREPARED]
    prior = (
        order for order in source.account_orders(account) if order.batch_id != name
    )
    positions = ledger_positions(prior, source.adjustments(account))
    for contract, shares in positions.items():
        scratch.record_adjustment(
            Adjustment(
                account,
                prepared,
                AdjustmentSource.IB_RECORD,
                'opening position',
                contract,
                shares,
                'paper ledger excluding the replayed batch',
            )
        )
    scratch.create_batch(
        NewBatch(
            name,
            account,
            batch.manual,
            batch.evaluation_day,
            batch.fill_session,
            batch.cutoff,
            batch.capital,
            batch.config_version,
            batch.config_hash,
            tuple(source.snapshots(name)),
            tuple(source.targets(name)),
            (NewOrder(original.client_order_id, original.order, original.terms),),
        ),
        at=prepared,
    )
    scratch.set_batch_state(name, BatchState.APPROVED, at=times[BatchState.APPROVED])
    scratch.plan_orders(name, at=times[BatchState.SENT])
    return original


def replay(config: Config, broker: Broker, clock: Clock) -> None:
    """Read IB twice and compare the recovered executions with the paper ledger."""
    account = config.account

    def connect() -> None:
        broker.connect()
        check_account_type(broker.account_summary().account_type)

    with (
        RunLock.acquire(lock_path(config.paths.locks, account)) as lock,
        closing(Ledger.open_read_only(config.paths.ledger)) as source,
        TemporaryDirectory() as directory,
        closing(Ledger.create(Path(directory) / 'ledger.sqlite')) as scratch,
    ):
        original = _plan_again(source, scratch, account, clock.now())
        reference = original.client_order_id
        expected = source.fills(reference)
        if not expected or any(fill.origin != 'api' for fill in expected):
            raise PaperOnlyError('replay requires API executions')
        try:
            connect()
            for closed in ((original.batch_id,), ()):
                records = read_checked_records(broker, lock, connect)
                flex = FlexAccess(
                    NoFlex('API replay'), account, config.flex_period_days
                )
                result = settle(
                    scratch, account, broker, (flex, clock.now()), records=records
                )
                recovered = scratch.order(reference)
                fills = scratch.fills(reference)
                if result.unfinished:
                    raise PaperOnlyError(
                        f'replay left the order {recovered.state} in the temporary '
                        f'ledger (matching executions: {len(fills)})'
                    )
                if (
                    not result.clean
                    or result.closed_batches != closed
                    or scratch.batch(original.batch_id).state is not BatchState.CLOSED
                    or scratch.blocks(account)
                ):
                    raise PaperOnlyError(
                        'replay did not reconcile and close exactly once'
                    )
                if (
                    recovered.state is not OrderState.FILLED
                    or recovered.filled_quantity != original.filled_quantity
                    or fills != expected
                ):
                    raise PaperOnlyError(
                        'the recovered executions differ from the ledger'
                    )
        finally:
            broker.disconnect()


class InterruptedSubmitter:
    """Exit without unwinding the run or giving its ledger an answer."""

    def __init__(self, settings: Settings, ports: Ports | None) -> None:
        self.settings = settings
        self.ports = ports

    def start(self, start: NodeStart) -> None:
        """Ask before the run marks any order planned."""
        if self.ports is not None:
            broker = self.ports.broker
            try:
                broker.connect()
                check_account_type(broker.account_summary().account_type)
                if broker.positions() or broker.open_orders():
                    raise SubmitterError(
                        'the drill requires no position or working order'
                    )
            except PaperOnlyError as error:
                raise SubmitterError(str(error)) from error
            finally:
                broker.disconnect()
            try:
                gateway.confirm(
                    self.settings, 'Buy one SPY at the open and interrupt the run?'
                )
            except PaperOnlyError as error:
                raise SubmitterError(str(error)) from error
            self.ports.submitter.start(start)

    def submit(self, order: SubmittableOrder) -> SubmitResult:
        """Only the after stage has a node, and only an acknowledgment trips it."""
        stage = 'before'
        if self.ports is not None:
            if order.order != Order(SPY, Side.BUY, 1) or order.terms != OrderTerms(
                OrderType.MARKET, TimeInForce.OPENING_AUCTION
            ):
                return SubmitResult(Outcome.NOT_SENT, None, 'unexpected drill order')
            answer = self.ports.submitter.submit(order)
            if answer.outcome is not Outcome.ACKNOWLEDGED:
                return answer
            stage = 'after'
        facts = checked_facts(
            {'acknowledged': self.ports is not None},
            allowed=frozenset({'acknowledged'}),
            settings=self.settings,
        )
        write_result('recovery', stage, facts, now=datetime.now(UTC))
        sys.stdout.flush()
        os._exit(CRASH)

    def stop(self) -> None:
        """Shut down normally if the run stops before the interruption."""
        if self.ports is not None:
            self.ports.submitter.stop()


def main(argv: list[str]) -> int:
    """Run from the directory holding the paper configuration and .env."""
    stage = gateway.stage(frozenset({'before', 'after', 'replay'}), argv)
    os.umask(0o077)
    settings = settings_from({**read_dotenv(Path('.env')), **os.environ})
    config = drill_config(stage, settings)
    if stage == 'replay':
        ports = program._ports(config, cli.SETTLE)
        replay(config, ports.broker, ports.clock)
        facts = checked_facts(
            {'closed_once': True, 'fills_match': True},
            allowed=frozenset({'closed_once', 'fills_match'}),
            settings=settings,
        )
        write_result('recovery', stage, facts, now=datetime.now(UTC))
        return 0
    ports = program._ports(config, cli.RUN)
    submitter = InterruptedSubmitter(settings, ports if stage == 'after' else None)
    drill = replace(ports, submitter=submitter)
    arguments = argparse.Namespace(command=cli.RUN, manual_target=[(SPY, 1)])
    console = cli.StreamConsole(sys.stdin, sys.stdout)
    ending = cli._locked(config, drill, console, arguments)
    console.say(ending.line)
    return ending.status


if __name__ == '__main__':
    try:
        sys.exit(main(['tests.paper_tests.recovery', *sys.argv[1:]]))
    except PaperOnlyError as error:
        gateway.stop(error)
    except (
        OSError,
        ValueError,
        SubmitterError,
        BrokerError,
        RunLockHeldError,
        RunLockLostError,
        subprocess.TimeoutExpired,
        sqlite3.Error,
    ) as error:
        gateway.stop(type(error).__name__)
