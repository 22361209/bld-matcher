"""Synthetic Excel files for tests that exercise cached formula results."""
from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from openpyxl import Workbook


_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def write_fixture(path: Path, workbook: Workbook, cache: dict[str, dict[str, object]] | None = None) -> None:
    """Place explicit formula caches in synthetic OOXML, without using Excel."""
    workbook.save(path)
    if not cache:
        return
    with ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    for sheet, cells in cache.items():
        part = f"xl/worksheets/sheet{workbook.sheetnames.index(sheet) + 1}.xml"
        root = ET.fromstring(files[part])
        for cell in root.iter(f"{_NS}c"):
            if cell.attrib["r"] not in cells:
                continue
            cached = cells[cell.attrib["r"]]
            if isinstance(cached, str):
                cell.set("t", "str")
            value = cell.find(f"{_NS}v")
            if value is None:
                value = ET.SubElement(cell, f"{_NS}v")
            value.text = str(cached)
        files[part] = ET.tostring(root, encoding="utf-8")
    with ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
