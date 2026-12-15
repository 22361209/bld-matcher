"""Transport each committed revision once, without materializing one giant JSON string."""
from __future__ import annotations

from collections.abc import Iterator
import json
from typing import IO

from .transfer_rows import DiskRows, RowBuffer, histories
from .values import CostingValidationError


# One batch is one complete revision (or the header), never the whole ledger.
MAX_ROW_BYTES = 32 * 1024 * 1024
_ENCODING = "revision-after-v1"
_PREFIX = b',"revisions":[\n'


class RebuiltLedger(dict):
    """Request-owned parsed JSON. Records and before images share immutable after images."""


def encoded(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CostingValidationError("成本迁移包必须是有效的 JSON 资料。") from exc


def checked_row(data: bytes) -> bytes:
    if len(data) > MAX_ROW_BYTES:
        raise CostingValidationError("成本包单条修订或文件头过大，请核对资料。")
    return data


def check_revision_size(after: dict, payload: str, actor: str, action: str) -> None:
    """Allow for the longest SQLite row id and a separator on any later export."""
    size = len(payload.encode("utf-8"))
    meta = dict(id=2**63 - 1, record_id=after["id"], version=after["version"], created_at=after["updated_at"],
                actor=actor, action=action, after=None)
    if size + len(encoded(meta)) - len(b"null") + 2 > MAX_ROW_BYTES:
        raise CostingValidationError("单版成本资料过大，无法完整传输，本次修改未写入。")


def transfer_chunks(snapshot: dict) -> Iterator[bytes]:
    """A single JSON object. A newline separates revisions so readers can bound each read."""
    header = {key: snapshot[key] for key in ("format_version", "references", "digest")}
    yield checked_row(encoded({**header, "encoding": _ENCODING})[:-1] + _PREFIX)
    for index, revision in enumerate(snapshot["revisions"]):
        row = {k: v for k, v in revision.items() if k != "before"}
        yield checked_row((b"," if index else b"") + encoded(row) + b"\n")
    yield b"]}"


def read_transfer(stream: IO[bytes]) -> RebuiltLedger:
    """Decode the wire layout only. The caller still verifies the full ledger and checksum."""
    def read_line() -> bytes:
        return checked_row(stream.readline(MAX_ROW_BYTES + 1))

    try:
        first = read_line()
        if not first.endswith(_PREFIX):
            raise ValueError
        header = json.loads(first[:-len(_PREFIX)] + b"}")
        if (not isinstance(header, dict) or set(header) != {"encoding", "format_version", "digest", "references"}
                or header.pop("encoding") != _ENCODING):
            raise ValueError
        buffer = RowBuffer(revisions=True)
        has_rows = False
        while True:
            line = read_line()
            if line == b"]}":
                break
            if (not line.endswith(b"\n")
                    or has_rows != line.startswith(b",")):
                raise ValueError
            row = json.loads(line.removeprefix(b","))
            if (not isinstance(row, dict) or "before" in row or not isinstance(row.get("record_id"), str)
                    or type(row.get("version")) is not int or not isinstance(row.get("after"), dict)):
                raise ValueError
            buffer.append(row, len(line))
            has_rows = True
        if stream.read(1):
            raise ValueError
        revisions = buffer.finish()
        if isinstance(revisions, DiskRows):
            records = revisions.current()
        else:
            groups = histories(revisions)
            records = [groups[key][-1]["after"] for key in sorted(groups)]
        return RebuiltLedger(header, records=records, revisions=revisions)
    except CostingValidationError:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise CostingValidationError("成本接入包格式无效，请用新版工具重新导出。") from exc
