"""Short, user-scoped handles for immutable Excel import previews."""
from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import time
from uuid import uuid4

from app.platform.record_revision import record_revision
from app.quote_import import decode_rows, encode_rows


LIFETIME_SECONDS = 3600


def source_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class PreviewStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _signature(self, key: str, content: bytes) -> str:
        return record_revision({
            "quote_import": key, "owner": self.directory.name,
            "sha256": hashlib.sha256(content).hexdigest(),
        })

    def encode(self, rows: list[dict]) -> str:
        self.directory.mkdir(parents=True, exist_ok=True)
        key = uuid4().hex
        content = encode_rows(rows).encode()
        with NamedTemporaryFile(dir=self.directory, prefix="quote-preview-", delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(content)
                temp.close()
                temporary.replace(self.directory / f"quote-preview-{key}.json")
            finally:
                temporary.unlink(missing_ok=True)
        return f"{key}.{self._signature(key, content)}"

    def decode(self, payload: str) -> list[dict]:
        if not re.fullmatch(r"[a-f0-9]{32}\.[a-f0-9]{64}", payload):
            raise ValueError("无效的报价预览编号。")
        key, signature = payload.split(".")
        path = self.directory / f"quote-preview-{key}.json"
        if path.is_symlink():
            raise ValueError("预览文件无效。")
        content = path.read_bytes()
        if not hmac.compare_digest(self._signature(key, content), signature):
            raise ValueError("报价预览已变化。")
        rows = decode_rows(content.decode())
        if not rows or time() - rows[0]["_issued"] >= LIFETIME_SECONDS:
            raise ValueError("报价预览已过期。")
        if source := rows[0].get("_source"):
            path = self.directory / source["name"]
            if path.is_symlink() or path.parent != self.directory or source_digest(path) != source["sha256"]:
                raise ValueError("原始工作簿已变化。")
        return rows
