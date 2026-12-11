"""Guard against source files that git or the quality gate would silently skip.

The ignore rules name many directories, such as `target`, `lib` and `logs`. A
package with one of those names would never be committed or checked.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIRS = ('src', 'tests')
SUFFIXES = {'.py', '.pyi'}


def source_files() -> set[Path]:
    """Return every Python file under the source directories, relative to the root."""
    return {
        path.relative_to(ROOT)
        for source_dir in SOURCE_DIRS
        for path in (ROOT / source_dir).rglob('*')
        if path.suffix in SUFFIXES and path.is_file()
    }


def run(*command: str) -> list[str]:
    """Run a command in the project root and return its output lines."""
    result = subprocess.run(  # noqa: S603 - fixed commands, no outside input
        command, cwd=ROOT, capture_output=True, text=True, check=True
    )
    return result.stdout.splitlines()


def test_git_ignores_no_source_file():
    """An ignored source file is never committed, and Ruff and ty skip it."""
    git = shutil.which('git')
    if git is None or not (ROOT / '.git').exists():
        pytest.skip('needs a git checkout')

    ignored = run(
        git, 'ls-files', '--others', '--ignored', '--exclude-standard', *SOURCE_DIRS
    )

    assert [line for line in ignored if Path(line).suffix in SUFFIXES] == []


def test_ruff_checks_every_source_file():
    """Ruff's own exclude list must not hide a source file."""
    listed = run(sys.executable, '-m', 'ruff', 'check', '--show-files', *SOURCE_DIRS)
    checked = {Path(line).resolve().relative_to(ROOT) for line in listed}

    assert sorted(source_files() - checked) == []


def test_no_source_file_is_hidden():
    """Pyright skips every file and directory whose name starts with a dot."""
    hidden = [
        path
        for path in source_files()
        if any(part.startswith('.') for part in path.parts)
    ]

    assert hidden == []


@pytest.mark.parametrize('package', ['common', 'orders', 'strategy', 'data', 'run'])
def test_only_the_ledger_package_knows_the_ledger(package: str):
    """Signals, targets, orders and data stay usable without SQLite, as in a backtest."""
    importers = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / 'src' / 'quant_trading' / package).rglob('*.py')
        if 'quant_trading.ledger' in path.read_text(encoding='utf-8')
    ]

    assert importers == []
