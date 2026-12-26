"""Append-only evidence for the operator's paper commands."""

import fcntl
import json
import os
import re
import stat
from contextlib import contextmanager
from hashlib import sha256
from typing import Any, cast
lazy from collections.abc import Generator
lazy from pathlib import Path
lazy from typing import BinaryIO

type Row = dict[str, Any]
_ACCOUNT = re.compile(r'D?U[A-Z]?[0-9]{6,}', re.IGNORECASE)


class RefusalError(Exception):
    """An operator-facing reason to stop before submission."""


def require(condition: object, reason: str) -> None:
    """Stop on the first failed check."""
    if not condition:
        raise RefusalError(reason)


def _redact(text: str, account: str) -> str:
    text = _ACCOUNT.sub('[private]', text)
    if account:
        return re.sub(re.escape(account), '[private]', text, flags=re.IGNORECASE)
    return text


def _clean(value: Any, account: str) -> Any:
    if isinstance(value, str):
        return _redact(value, account)
    if isinstance(value, dict):
        return {
            _redact(str(key), account): _clean(item, account)
            for key, item in cast('Row', value).items()
        }
    if isinstance(value, list | tuple):
        return [
            _clean(item, account) for item in cast('list[Any] | tuple[Any,...]', value)
        ]
    if value is None or isinstance(value, int | float):
        return value
    return str(value)


def encode(row: Row, account: str = '') -> str:
    """Redact fields before escaping control characters in JSON."""
    clean = _clean(row, account)
    line = json.dumps(clean, allow_nan=False)
    require(json.loads(line) == clean, 'invalid JSON round trip')
    return line


def check_text(text: str, account: str = '') -> bool:
    """Keep references unambiguous after redaction."""
    return text == _redact(text, account)


class Journal:
    """Read the small local history once under its exclusive lock."""

    def __init__(self, file: BinaryIO, account: str) -> None:
        self.file = file
        self.account = account
        self.rows: list[Row] = []
        self.prepared: Row | None = None
        owner = sha256(account.encode()).hexdigest()
        for line in file:
            require(line.endswith(b'\n'), 'incomplete journal')
            row: Row = json.loads(line)
            require(
                row['event'] in {'account', 'prepare', 'reply', 'record'},
                'invalid journal',
            )
            self.rows.append(row)
        header = {'event': 'account', 'owner': owner}
        self.created = not self.rows
        if self.created:
            self.append(header)
        require(self.rows[0] == header, 'wrong journal')

    def append(self, row: Row) -> None:
        """Make a whole line durable before returning to the caller."""
        data = (encode(row, self.account) + '\n').encode()
        require(self.file.write(data) == len(data), 'short journal write')
        self.file.flush()
        os.fsync(self.file.fileno())
        self.rows.append(row)
        if row['event'] == 'prepare':
            self.prepared = row

    def attempt(self, ref: str) -> Row | None:
        """Find the immutable submission, ignoring requests to cancel it."""
        return next(
            (
                row
                for row in self.rows
                if row['event'] == 'prepare'
                and row['action'] != 'cancel'
                and row['ref'] == ref
            ),
            None,
        )

    def permanent(self, ref: str) -> int:
        """Require one permanent id across replies and recorded fills."""
        ids = {
            row['perm_id']
            for row in self.rows
            if row.get('ref') == ref and row.get('perm_id')
        }
        require(len(ids) <= 1, 'conflicting permanent ids')
        return next(iter(ids), 0)


@contextmanager
def locked(folder: Path, account: str) -> Generator[Journal]:
    """Lock the journal itself without replacing or truncating a file."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'paper-orders.jsonl'
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        new = True
    except FileExistsError:
        descriptor = os.open(path, flags)
        new = False
    with os.fdopen(descriptor, 'a+b') as file:
        info = os.fstat(file.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'invalid journal file'
        )
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            message = 'paper command already running'
            raise RefusalError(message) from error
        require(new or info.st_size > 0, 'empty journal')
        file.seek(0)
        journal = Journal(file, account)
        directory = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        yield journal
