"""The read-only paper commands when IB does not answer (design section 9.1)."""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from tests.paper_tests import connection, gateway, history, hours
from tests.paper_tests.common import PaperOnlyError, Settings

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import ModuleType

SETTINGS = Settings('127.0.0.1', 4002, 17, 'DU0000001')
UNANSWERED = (
    'stopped: IB did not answer, or the connection failed ({}); nothing is reported\n'
)
COMMANDS = [
    (connection, 'check', 'reqCurrentTime'),
    (history, 'daily', 'reqHistoricalData'),
    (hours, 'show', 'reqContractDetails'),
]


@pytest.mark.parametrize(('command', 'stage', 'read'), COMMANDS)
@pytest.mark.parametrize(
    ('failure', 'line'),
    [
        (TimeoutError, UNANSWERED.format('TimeoutError')),
        (ConnectionResetError, UNANSWERED.format('ConnectionResetError')),
        (KeyboardInterrupt, 'stopped: interrupted; nothing is reported\n'),
    ],
)
def test_a_read_that_does_not_finish_stops_with_one_line(
    command: ModuleType,
    stage: str,
    read: str,
    failure: type[BaseException],
    line: str,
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
    assert printed.err == line


@pytest.mark.parametrize(
    'failure', [PermissionError('x'), UnicodeDecodeError('utf-8', b'', 0, 1, 'x')]
)
def test_an_env_file_that_cannot_be_read_is_named_as_the_reason(
    failure: Exception, monkeypatch: pytest.MonkeyPatch
):
    """It is not reported as IB failing to answer."""

    def unreadable(_: Any) -> dict[str, str]:
        raise failure

    monkeypatch.setattr(gateway, 'read_dotenv', unreadable)

    with pytest.raises(PaperOnlyError, match=r'the \.env file cannot be read'):
        gateway.load_settings()
