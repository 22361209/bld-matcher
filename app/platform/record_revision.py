"""Opaque edit revisions for forms whose rows have no monotonic version."""
from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from datetime import datetime, timedelta

from app.config import SECRET_KEY


class EditConflict(ValueError):
    """An editor no longer describes the stored row. Never retry a write automatically."""


def record_revision(data: Mapping[str, object]) -> str:
    # Hidden catalog prices and file names must not be recoverable from the token.
    payload = json.dumps(dict(data), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hmac.digest(SECRET_KEY.encode(), payload.encode(), "sha256").hex()


def revision_time(previous: str = "") -> str:
    current = datetime.now()
    # A clock can return the same reading twice. Never reuse an edit token
    # during a rapid series of writes, even when its precision is coarse.
    if previous and previous[:19] == current.isoformat(sep=" ", timespec="seconds"):
        try:
            stored = datetime.fromisoformat(previous)
        except ValueError:
            pass
        else:
            if stored.tzinfo is None and stored >= current:
                current = stored + timedelta(microseconds=1)
    return current.isoformat(sep=" ", timespec="microseconds")
