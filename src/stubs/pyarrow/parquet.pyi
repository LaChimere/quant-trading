"""Types for the part of pyarrow.parquet this project uses."""

from pathlib import Path

from pyarrow import Table

def write_table(table: Table, where: Path, compression: str = ...) -> None: ...
def read_table(source: Path) -> Table: ...
