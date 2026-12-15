"""Session-bound previews for the one-time adoption of a reviewed cost ledger."""
from __future__ import annotations

import logging
import os
import secrets
import tempfile
import time
from pathlib import Path

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import local_cutover
from .domain import CostingConflict, CostingValidationError
from .transfer_codec import read_transfer, transfer_chunks
from .transfer_service import CostingTransferService


logger = logging.getLogger(__name__)
PREVIEW_TTL = 3600


class CostingTransferPreviewService:
    def __init__(self, service: CostingTransferService, directory: Path, secret: str) -> None:
        self.service = service
        self.directory = Path(directory) / "transfer-previews"
        self.signer = URLSafeTimedSerializer(secret, salt="costing-transfer-preview")

    def preview(self, upload, *, owner: str, replace_local: bool = False) -> tuple[dict, str]:
        if not upload or not str(upload.filename or "").lower().endswith(".json"):
            raise CostingValidationError("请选择已核对的新版成本 .json 接入包。")
        binding = local_cutover.check_upload(self.service.db_path, upload.stream) if replace_local else ""
        snapshot = read_transfer(upload.stream)
        result = (local_cutover.transfer(self.service.db_path, snapshot, binding)
                  if binding else self.service.preview(snapshot))
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in self.directory.glob("*.json"):
            try:
                if not path.name.endswith(".applying.json") and time.time() - path.stat().st_mtime > PREVIEW_TTL:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
        identifier = secrets.token_hex(16)
        # The signed token binds this private file to the exact account, session and digest.
        fd, name = tempfile.mkstemp(prefix=".costing-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.writelines(transfer_chunks(snapshot))
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.directory / f"{identifier}.json")
        finally:
            Path(name).unlink(missing_ok=True)
        token = self.signer.dumps({"id": identifier, "owner": owner, "digest": result["digest"], "cutover": binding})
        return result, token

    def apply(self, token: str, *, owner: str, actor: str, replace_local: bool = False) -> dict:
        if not isinstance(token, str) or not token or len(token) > 4096:
            raise CostingValidationError("成本接入预览凭证无效。")
        try:
            value = self.signer.loads(token, max_age=PREVIEW_TTL)
        except (BadSignature, SignatureExpired) as exc:
            raise CostingValidationError("接入预览已过期，请重新上传核对。") from exc
        if not isinstance(value, dict) or value.get("owner") != owner:
            raise CostingValidationError("接入预览不属于当前登录。")
        binding = value.get("cutover")
        if bool(binding) != replace_local:
            raise CostingConflict("确认操作与接入预览不符。")
        identifier = value.get("id", "")
        if not isinstance(identifier, str) or len(identifier) != 32 or any(c not in "0123456789abcdef" for c in identifier):
            raise CostingValidationError("成本接入预览凭证无效。")
        path = self.directory / f"{identifier}.json"
        claimed = self.directory / f"{identifier}.applying.json"
        try:
            path.replace(claimed)
        except FileNotFoundError as exc:
            raise CostingConflict("该接入预览已提交或失效，请查看成本列表。") from exc
        try:
            with claimed.open("rb") as stored:
                snapshot = read_transfer(stored)
            if binding:
                result = local_cutover.transfer(self.service.db_path, snapshot, binding, actor=actor or "",
                                                expected_digest=value.get("digest"))
            else:
                result = self.service.apply(snapshot, actor=actor, expected_digest=value.get("digest", ""))
        except Exception:
            if not binding:
                logger.exception("Cost ledger adoption failed", extra={"preview_id": identifier})
            claimed.replace(path)
            raise
        claimed.unlink(missing_ok=True)
        return result
