"""Guard against source files that git or the quality gate would silently skip.

The ignore rules name many directories, such as `target`, `lib` and `logs`. A
package with one of those names would never be committed or checked.
"""

import ast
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


def _imports(path: Path) -> set[str]:
    """Return every module a file imports, with the names taken from a package."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f'{node.module}.{alias.name}' for alias in node.names)
    return found


JOINING_MODULES = frozenset(
    {
        '__main__.py',
        'run/cli.py',
        'run/ports.py',
        'run/rebalance.py',
        'run/settle.py',
    }
)
"""The run command's modules, which join the packages and so may use the ledger."""


def test_only_the_ledger_package_and_the_run_command_know_the_ledger_and_sqlite():
    """Signals, targets, orders and data stay usable without the ledger, as in a backtest.

    The run lock, the schedule, the configuration and the reports stay free
    of it too; only the modules that join everything into a run are exempt.
    """
    package = ROOT / 'src' / 'quant_trading'
    offenders = sorted(
        path.relative_to(ROOT).as_posix()
        for path in package.rglob('*.py')
        if 'ledger' not in path.relative_to(package).parts
        and path.relative_to(package).as_posix() not in JOINING_MODULES
        and any(
            name == 'sqlite3' or name.startswith('quant_trading.ledger')
            for name in _imports(path)
        )
    )

    assert offenders == []
    assert all((package / name).is_file() for name in JOINING_MODULES)


def test_the_program_never_imports_its_tests():
    """Simulated ports are handed over by a test's own command, never chosen in `src`."""
    package = ROOT / 'src' / 'quant_trading'
    offenders = sorted(
        path.relative_to(ROOT).as_posix()
        for path in package.rglob('*.py')
        if any(name == 'tests' or name.startswith('tests.') for name in _imports(path))
    )

    assert offenders == []


def test_the_import_reader_sees_every_way_of_importing():
    """So that the test above cannot be passed by spelling an import differently."""
    code = (
        'import sqlite3\nimport quant_trading.ledger.store as s\n'
        'from quant_trading import ledger\nfrom quant_trading.ledger.store import Fill\n'
        '# quant_trading.ledger in a comment is not an import\n'
    )
    probe = ROOT / 'tests' / 'repo_tests' / '_probe_imports.txt'
    probe.write_text(code, encoding='utf-8')
    try:
        found = _imports(probe)
    finally:
        probe.unlink()

    assert {'sqlite3', 'quant_trading.ledger.store', 'quant_trading.ledger'} <= found
    assert 'quant_trading.ledger.store.Fill' in found
