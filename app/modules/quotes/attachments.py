"""Resolve server-generated quote attachments without modifying historical records."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .domain import compact_text


_GENERATED_WORKBOOK = re.compile(
    r"u[0-9]+-(?P<user>[A-Za-z0-9_.-]+)/re[0-9]{6}-(?P=user)-[^/]+-"
    r"(?P<suffix>[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\.xlsx?)"
)


def resolve_quote_attachment(output_dir: Path, reference: str) -> Path | None:
    relative = PurePosixPath(reference)
    if not reference or "\0" in reference or relative.is_absolute() or ".." in relative.parts:
        return None
    root = output_dir.resolve()
    path = root / relative
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        return None
    if resolved.is_file():
        return resolved

    # Older drafts collapsed whitespace in the path. Require the same user, date,
    # full UUID4 and filename after that exact transformation. Never search other directories.
    match = _GENERATED_WORKBOOK.fullmatch(reference)
    if (" " not in relative.name or not match
            or path.parent.is_symlink() or not path.parent.is_dir() or path.is_symlink()):
        return None
    found = None
    try:
        for entry in path.parent.iterdir():
            if not entry.name.endswith(match["suffix"]) or compact_text(entry.name) != relative.name:
                continue
            if found is not None or entry.is_symlink() or not entry.is_file():
                return None
            found = entry
    except OSError:
        return None  # A partial directory listing cannot establish uniqueness.
    return found
