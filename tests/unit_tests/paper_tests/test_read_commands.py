"""The read-only paper commands when IB does not answer (design section 9.1)."""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tests.paper_tests import connection, gateway, history, hours
from tests.paper_tests.common import Settings

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import ModuleType

SETTINGS = Settings('127.0.0.1', 4002, 17, 'DU0000001')
COMMANDS = [
    (connection, 'check', 'reqCurrentTime'),
    (history, 'daily', 'reqHistoricalData'),
    (hours, 'show', 'reqContractDetails'),
]


@pytest.mark.parametrize(('command', 'stage', 'read'), COMMANDS)
@pytest.mark.parametrize('failure', [TimeoutError, ConnectionResetError])
def test_a_read_that_ib_does_not_answer_stops_with_one_line(
    command: ModuleType,
    stage: str,
    read: str,
    failure: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """No traceback and no result: one `stopped:` line that names only the kind."""

    def unanswered(*_: Any, **__: Any) -> None:
        raise failure(SETTINGS.account)

    @contextmanager
    def connected(_: Settings) -> Generator[tuple[Any, str | None]]:
        yield SimpleNamespace(**{read: unanswered}), 'INDIVIDUAL'

    monkeypatch.setattr(gateway, 'load_settings', lambda: SETTINGS)
    monkeypatch.setattr(gateway, 'paper_gateway', connected)

    with pytest.raises(SystemExit) as stopped:
        command.main([command.__name__, stage])

    printed = capsys.readouterr()
    assert stopped.value.code == 1
    assert printed.out == ''
    assert printed.err == (
        f'stopped: IB did not answer, or the connection failed ({failure.__name__});'
        ' nothing is reported\n'
    )
