"""Read-only file checks for the local disaster-recovery drill. No repairs or deletions."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from app.media_names import IMAGE_SLOT_FIELDS, IMAGE_SUFFIXES, PRODUCT_IMAGE_DATA_PREFIX, drawing_storage_name


def version_digest(rows: Iterable[tuple[int, str]]) -> str:
    """Compare with paginated API metadata without printing customer or price data."""
    return hashlib.sha256(json.dumps(sorted(rows), ensure_ascii=False).encode()).hexdigest()


def _key(path: Path) -> str:
    # The backup may have travelled between macOS and Linux.
    return unicodedata.normalize("NFC", path.as_posix())


def _validate_file(path: Path, kind: str, size: int | None, digest: str) -> str:
    try:
        if not path.is_file():
            return "missing"
        length = path.stat().st_size
        if not length:
            return "empty"
        if size is not None and length != size:
            return "size_mismatch"
        if digest:
            with path.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                    return "checksum_mismatch"
        if kind in ("image", "thumbnail"):
            with Image.open(path) as image:
                image.load()
        elif kind in ("drawing", "material_drawing", "contract", "purchase", "legacy_sales"):
            with path.open("rb") as handle:
                if handle.read(5) != b"%PDF-":
                    return "invalid_pdf_header"
                handle.seek(max(0, length - 4096))
                if b"%%EOF" not in handle.read():
                    return "missing_pdf_end"
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return "unreadable"
    return ""


@dataclass
class _Inspection:
    root: Path
    counts: Counter[str] = field(default_factory=Counter)
    files: set[str] = field(default_factory=set)
    failures: list[dict[str, str]] = field(default_factory=list)
    review: list[dict[str, str]] = field(default_factory=list)

    def issue(self, kind: str, ref: object, reason: str, *, warning: bool = False) -> None:
        entries = self.review if warning else self.failures
        entries.append({"kind": kind, "id": str(ref), "reason": reason})

    def check(self, kind: str, ref: object, base: Path, value: str, *,
              size: int | None = None, digest: str = "") -> None:
        self.counts[kind] += 1
        relative = Path(value)
        path = base / relative
        if (not value or relative.is_absolute() or ".." in relative.parts or "\\" in value or "\0" in value
                or not path.resolve().is_relative_to(base.resolve()) or base.resolve() != base):
            self.issue(kind, ref, "invalid_reference")
            return
        self.files.add(_key(path))
        reason = _validate_file(path, kind, size, digest)
        if reason:
            self.issue(kind, ref, reason, warning=kind in ("thumbnail", "attachment") and reason == "missing")

    def products(self, db: sqlite3.Connection) -> str:
        data = self.root / "data"
        images = data / "product_images"
        drawings = data / "drawings/pdf"
        versions = []
        for row in db.execute(f"SELECT id,bld_no,updated_at,drawing_path,{','.join(IMAGE_SLOT_FIELDS)} FROM products"):
            versions.append((row["id"], row["updated_at"]))
            for slot, field_name in enumerate(IMAGE_SLOT_FIELDS, start=1):
                stored = row[field_name]
                if not stored:
                    continue
                ref = f"{row['id']}/{slot}"
                name = stored.removeprefix(PRODUCT_IMAGE_DATA_PREFIX)
                if not stored.startswith(PRODUCT_IMAGE_DATA_PREFIX) or not name or Path(name).name != name:
                    self.issue("image", ref, "unrecognized_reference", warning=True)
                    continue
                self.check("image", ref, images, name)
                self.check("thumbnail", ref, images / "thumbs", f"{Path(name).stem}.webp")
            if row["drawing_path"]:
                self.check("drawing", row["id"], data, row["drawing_path"])
            else:
                name = drawing_storage_name(row["bld_no"])
                if (drawings / name).is_file():
                    self.counts["drawing_by_name"] += 1
                    self.check("drawing", row["id"], drawings, name)
        self.counts["products"] = len(versions)
        for folder, kind, suffixes in ((images, "image", IMAGE_SUFFIXES), (drawings, "drawing", {".pdf"}),
                                       (images / "thumbs", "thumbnail", {".webp"})):
            if folder.is_dir():
                for path in folder.iterdir():
                    if path.suffix.lower() in suffixes and path.is_file() and _key(path) not in self.files:
                        self.issue(kind, path.name, "unreferenced", warning=True)
        return version_digest(versions)

    def documents(self, db: sqlite3.Connection) -> str:
        data = self.root / "data"
        outputs = self.root / "outputs"
        for table, directory in (("customer_document_files", "customer_files"),
                                 ("customer_drawing_files", "customer_files"),
                                 ("development_document_revisions", "development_files")):
            for row in db.execute(f"SELECT id,storage_path,size_bytes,sha256 FROM {table}"):
                self.check(table, row["id"], data / directory, row["storage_path"],
                           size=row["size_bytes"], digest=row["sha256"])
        for row in db.execute("SELECT id,file_path,source_snapshot_json,source_snapshot_sha256 FROM contract_documents"):
            self.check("contract", row["id"], outputs, row["file_path"])
            source = row["source_snapshot_json"]
            digest = row["source_snapshot_sha256"]
            if source or digest:
                self.counts["contract_snapshot"] += 1
                if not source or hashlib.sha256(source.encode()).hexdigest() != digest:
                    self.issue("contract", row["id"], "source_snapshot_mismatch")
        for path in outputs.rglob("*.pdf"):
            parts = path.relative_to(outputs).parts[:-1]
            if _key(path) not in self.files and ("采购合同" in parts or "销售合同" in parts):
                kind = "purchase" if "采购合同" in parts else "legacy_sales"
                self.check(kind, path.name, outputs, path.relative_to(outputs).as_posix())
        materials = data / "material_drawings"
        for path in materials.glob("*.pdf"):
            self.check("material_drawing", path.name, materials, path.name)
        versions = []
        seen: set[str] = set()
        for row in db.execute("SELECT id,updated_at,attachment_path FROM quote_records"):
            versions.append((row["id"], row["updated_at"]))
            if (name := row["attachment_path"]) and name not in seen:
                seen.add(name)
                self.check("attachment", row["id"], outputs, name)
        self.counts["quotes"] = len(versions)
        return version_digest(versions)


def inspect_files(db: sqlite3.Connection, root: Path) -> dict[str, object]:
    inspection = _Inspection(root.resolve())
    return {
        "product_versions": inspection.products(db),
        "quote_versions": inspection.documents(db),
        "counts": dict(inspection.counts),
        "failures": inspection.failures,
        "review": inspection.review,
    }
