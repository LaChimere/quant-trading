"""Read paper data with python -m tests.paper_tests.instructions SYMBOL:EXCHANGE ...

Use the paper commands' environment or .env. Only the private JSON file
receives the responses, including messages for unavailable data.
"""

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
lazy from collections.abc import Callable

from quant_trading.broker.ib import Connection
from quant_trading.broker.port import BrokerError
from quant_trading.instruction_broker.ib import paper_broker
from quant_trading.instruction_broker.port import ReadError, SessionError
from tests.paper_tests.common import RESULTS, PaperOnlyError
from tests.paper_tests.gateway import load_settings, stop
lazy from quant_trading.instruction_broker.port import ProbeReader


def _listing(text: str) -> tuple[str, str]:
    symbol, _, exchange = text.partition(':')
    if not symbol.strip() or not exchange.strip() or ':' in exchange:
        raise argparse.ArgumentTypeError('expected SYMBOL:EXCHANGE')
    return symbol, exchange


def _failure(error: BrokerError) -> dict[str, object]:
    if isinstance(error, ReadError):
        return {'error': asdict(error.problem)}
    return {'error': str(error)}


def _read(request: Callable[[], object]) -> object:
    try:
        return request()
    except SessionError:
        raise
    except BrokerError as error:
        return _failure(error)


def _sample(reader: ProbeReader, symbol: str, exchange: str) -> dict[str, object]:
    try:
        stock = reader.resolve(symbol, exchange, 'USD')
    except SessionError:
        raise
    except BrokerError as error:
        return {'symbol': symbol, 'primary_exchange': exchange, **_failure(error)}
    return {
        'stock': asdict(stock),
        '236': _read(lambda: asdict(reader.availability(stock))),
        'TRADES': _read(
            lambda: [asdict(row) for row in reader.history(stock, 'TRADES')]
        ),
        'FEE_RATE': _read(
            lambda: [asdict(row) for row in reader.history(stock, 'FEE_RATE')]
        ),
    }


def probe(
    reader: ProbeReader, listings: list[tuple[str, str]], directory: Path
) -> Path:
    """Record each independent read, including failures, in a new private file."""
    facts: dict[str, object] = {
        'at': datetime.now(UTC).isoformat(),
        'single_paper_account_verified': True,
        'account_type': reader.account_type,
        'stocks': [_sample(reader, symbol, exchange) for symbol, exchange in listings],
    }
    reader.check_session()
    directory.mkdir(exist_ok=True)
    with NamedTemporaryFile(
        mode='w',
        encoding='utf-8',
        dir=directory,
        prefix='instructions-',
        suffix='.json',
        delete=False,
    ) as output:
        json.dump(facts, output, default=str, indent=2, allow_nan=False)
        return Path(output.name)


def main(argv: list[str]) -> None:
    """Check the paper session before collecting any market data."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('listings', metavar='SYMBOL:EXCHANGE', nargs='+', type=_listing)
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        connection = Connection(
            settings.host, settings.port, settings.client_id, settings.account, 10, 30
        )
        with paper_broker(connection) as reader:
            path = probe(reader, args.listings, RESULTS)
    except (PaperOnlyError, BrokerError) as error:
        stop(str(error))
        return
    except OSError as error:
        stop(f'cannot write the probe file ({error.strerror or type(error).__name__})')
        return
    print(f'Wrote paper_results/{path.name}')


if __name__ == '__main__':
    main(sys.argv[1:])
