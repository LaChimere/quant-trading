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


_DYNAMIC = frozenset({'import_module', '__import__'})


def _package(path: Path) -> list[str]:
    """Return the dotted package a source file is in, for its relative imports."""
    for source_dir in SOURCE_DIRS:
        root = ROOT / source_dir
        if path.is_relative_to(root):
            parts = list(path.relative_to(root).parent.parts)
            return parts if source_dir == 'src' else [source_dir, *parts]
    return []


def _imports(path: Path) -> set[str]:
    """Return every module a file imports, with the names taken from a package.

    A relative import is resolved against the file's package, and a module
    named as text to `importlib.import_module` or `__import__` counts too.
    """
    found: set[str] = set()
    package = _package(path)
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = '.'.join([*base, *([node.module] if node.module else [])])
            found.add(module)
            found.update(f'{module}.{alias.name}' for alias in node.names)
        elif isinstance(node, ast.Call):
            found.update(_named_as_text(node))
    return found


def _named_as_text(call: ast.Call) -> set[str]:
    """Return the module a call imports by name, when the name is written out."""
    called = call.func
    name = (
        called.attr if isinstance(called, ast.Attribute) else getattr(called, 'id', '')
    )
    first = call.args[0] if call.args else None
    if name in _DYNAMIC and isinstance(first, ast.Constant):
        return {str(first.value)}
    return set()


JOINING_MODULES = frozenset(
    {
        'run/adjust.py',
        'run/cli.py',
        'run/kill_cli.py',
        'run/paper.py',
        'run/rebalance.py',
        'run/resolve.py',
        'run/settle.py',
        'run/status.py',
    }
)
"""The run command's modules, which join the packages and so may use the ledger."""

INSTRUCTIONS_LEDGER = frozenset({'instructions/command.py', 'instructions/store.py'})
"""The paper instructions keep a SQLite ledger of their own (design section 4.11)."""


def test_only_the_ledger_package_and_the_run_command_know_the_ledger_and_sqlite():
    """Signals, targets, orders and data stay usable without the ledger, as in a backtest.

    The run lock, the schedule, the configuration and the reports stay free
    of it too; only the modules that join everything into a run are exempt. The
    paper instructions may use SQLite for their own ledger, and not the rule's.
    """
    package = ROOT / 'src' / 'quant_trading'
    offenders = sorted(
        path.relative_to(ROOT).as_posix()
        for path in package.rglob('*.py')
        if 'ledger' not in path.relative_to(package).parts
        and path.relative_to(package).as_posix() not in JOINING_MODULES
        and any(
            name.startswith('quant_trading.ledger')
            or (
                name == 'sqlite3'
                and path.relative_to(package).as_posix() not in INSTRUCTIONS_LEDGER
            )
            for name in _imports(path)
        )
    )

    assert offenders == []
    named = JOINING_MODULES | INSTRUCTIONS_LEDGER
    assert all((package / name).is_file() for name in named)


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
        'from ..simulation import broker\nfrom . import test_layout\n'
        'import importlib\nimportlib.import_module("quant_trading.orders.states")\n'
        '__import__("json")\n'
    )
    probe = ROOT / 'tests' / 'repo_tests' / '_probe_imports.txt'
    probe.write_text(code, encoding='utf-8')
    try:
        found = _imports(probe)
    finally:
        probe.unlink()

    assert {'sqlite3', 'quant_trading.ledger.store', 'quant_trading.ledger'} <= found
    assert 'quant_trading.ledger.store.Fill' in found
    assert {'tests.simulation.broker', 'tests.repo_tests.test_layout'} <= found
    assert {'quant_trading.orders.states', 'json'} <= found
