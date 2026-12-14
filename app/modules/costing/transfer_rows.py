"""Request-local storage for large ledgers. Keep row indexes, not the entire history, in RAM."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import tempfile
from typing import Iterator, overload
from weakref import finalize

from .values import CostingValidationError


MEMORY_BYTES = 8 * 1024 * 1024


@dataclass(slots=True)
class _Entry:
    key: int | str
    owner: str
    version: int
    offset: int
    previous: int | None = None


class _Storage:
    """Close the anonymous file when the last owner or history view is released."""

    def __init__(self):
        self.file = tempfile.TemporaryFile(mode="w+b")
        finalize(self, self.file.close)


class DiskRows:
    """Read-only views share one anonymous file. Only revision after-images are stored."""

    def __init__(self, storage: _Storage, entries: list[_Entry], *, view: str):
        self.storage = storage
        self.entries = entries
        self.view = view

    def __len__(self):
        return len(self.entries)

    def _read(self, offset: int) -> dict:
        self.storage.file.seek(offset)
        return json.loads(self.storage.file.readline())

    @overload
    def __getitem__(self, index: int) -> dict: ...

    @overload
    def __getitem__(self, index: slice) -> DiskRows: ...

    def __getitem__(self, index):
        if isinstance(index, slice):
            return DiskRows(self.storage, self.entries[index], view=self.view)
        entry = self.entries[index]
        row = self._read(entry.offset)
        if self.view == "current":
            return row["after"]
        if self.view == "history":
            row["before"] = self._read(entry.previous)["after"] if entry.previous is not None else None
        return row

    def __iter__(self) -> Iterator[dict]:
        for index in range(len(self)):
            yield self[index]

    def histories(self) -> dict:
        groups = defaultdict(list)
        for entry in self.entries:
            groups[entry.owner].append(entry)
        return {key: DiskRows(self.storage, sorted(rows, key=lambda e: e.version), view="history")
                for key, rows in groups.items()}

    def current(self):
        latest = {}
        for entry in self.entries:
            if entry.owner not in latest or latest[entry.owner].version < entry.version:
                latest[entry.owner] = entry
        return DiskRows(self.storage, [latest[key] for key in sorted(latest)], view="current")


def by_id(rows):
    # Disk views are already in canonical order. Sorting decoded rows would load every image.
    return rows if isinstance(rows, DiskRows) else sorted(rows, key=lambda row: row["id"])


def histories(rows) -> dict:
    if isinstance(rows, DiskRows):
        return rows.histories()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["record_id"]].append(row)
    for group in grouped.values():
        group.sort(key=lambda row: row["version"])
    return grouped


class RowBuffer:
    """Spill complete rows past the memory budget. This is never a ledger size limit."""

    def __init__(self, *, revisions: bool):
        self.revisions = revisions
        self.rows: list[dict] = []
        self.size = 0
        self.storage: _Storage | None = None
        self.entries: list[_Entry] = []

    def append(self, row: dict, size: int) -> None:
        if self.revisions and (type(row.get("id")) is not int or type(row.get("version")) is not int
                               or not isinstance(row.get("record_id"), str)):
            raise CostingValidationError("成本修订编号或版本无效。")
        self.size += size
        if self.storage is None and self.size > MEMORY_BYTES:
            self.storage = _Storage()
            for saved in self.rows:
                self._write(saved)
            self.rows.clear()
        if self.storage is None:
            self.rows.append(row)
        else:
            self._write(row)

    def _write(self, row: dict) -> None:
        assert self.storage is not None
        file = self.storage.file
        self.entries.append(_Entry(row["id"], row.get("record_id", ""), row.get("version", 0), file.tell()))
        # The wire omits before-images. The DB reader independently verifies every stored one.
        file.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n")

    def finish(self):
        if self.storage is None:
            if self.revisions:
                for group in histories(self.rows).values():
                    previous = None
                    for row in group:
                        row["before"] = previous
                        previous = row["after"]
            return by_id(self.rows)
        if self.revisions:
            prior = {}
            for entry in sorted(self.entries, key=lambda e: e.version):
                entry.previous = prior.get(entry.owner)
                prior[entry.owner] = entry.offset
        self.entries.sort(key=lambda e: e.key)
        return DiskRows(self.storage, self.entries, view="history" if self.revisions else "records")
