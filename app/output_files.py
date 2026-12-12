"""Publish a complete workbook, with no interval between choosing a name and claiming it."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


@contextmanager
def staged_workbook(destination: Path | None) -> Iterator[Path | None]:
    if destination is None:
        yield None
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, prefix=".export-", suffix=destination.suffix,
                            delete_on_close=False) as staging:
        staging.close()
        yield Path(staging.name)


def publish_workbook(completed: Path, destination: Path) -> Path:
    candidate = destination
    number = 1
    while True:
        try:
            candidate.hardlink_to(completed)
        except FileExistsError:
            number += 1
            candidate = destination.with_stem(f"{destination.stem}_{number}")
        else:
            return candidate
