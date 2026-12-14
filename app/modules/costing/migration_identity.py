"""Trusted, deployment-local authorization for one-time cost adoption."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import stat
from pathlib import Path

from .values import CostingValidationError


_MAX_BYTES = 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_ERROR = "成本迁入私有校验清单缺失或无效，请由部署管理员核对。"


@dataclass(frozen=True)
class MigrationIdentity:
    baseline_seal: str
    reserved: frozenset[str]


def load_identity() -> MigrationIdentity | None:
    """Read only the administrator-configured file, not any part of an upload."""
    raw = os.environ.get("BLD_COST_MIGRATION_MANIFEST", "").strip()
    if not raw:
        if os.environ.get("BLD_COST_MIGRATION_REQUIRED") == "1":
            raise CostingValidationError(_ERROR, "migration_review")
        return None
    try:
        path = Path(raw)
        if not path.is_absolute():
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o037:
                raise ValueError
            payload = source.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError
        data = json.loads(payload)
        if (not isinstance(data, dict) or set(data) != {"version", "baseline_seal", "reserved_id_digests"}
                or type(data["version"]) is not int or data["version"] != 1):
            raise ValueError
        seal, identities = data["baseline_seal"], data["reserved_id_digests"]
        if (not isinstance(seal, str) or not _HEX.fullmatch(seal)
                or not isinstance(identities, list) or not identities
                or any(not isinstance(key, str) or not _HEX.fullmatch(key) for key in identities)
                or len(set(identities)) != len(identities)):
            raise ValueError
        return MigrationIdentity(seal, frozenset(identities))
    except (OSError, ValueError, RecursionError) as exc:
        raise CostingValidationError(_ERROR, "migration_review") from exc
