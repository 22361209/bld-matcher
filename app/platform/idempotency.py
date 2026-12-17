from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import wraps
from typing import overload

from flask import Response, current_app, make_response, request

from app.config import DB_PATH
from app.database import connect
from app.platform.clock import now_text

from .api_errors import ApiError
from .api_auth import current_api_principal
from .audit import current_audit_context, record_api_mutation
from .runtime_factory import get_runtime_settings


IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
IDEMPOTENCY_PENDING_TTL = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class IdempotencyClaim:
    state: str
    status: int = 0
    body: str = ""
    content_type: str = "application/json"
    headers: tuple[tuple[str, str], ...] = ()
    row_id: int | None = None


LegacyReplayCheck = Callable[[IdempotencyClaim], bool]


def _timestamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _request_hash(*, include_if_match: bool = False) -> str:
    digest = hashlib.sha256()
    digest.update(request.method.encode("ascii"))
    digest.update(b"\0")
    digest.update(request.path.encode("utf-8"))
    digest.update(b"?")
    digest.update(request.query_string)
    digest.update(b"\0")
    if include_if_match:
        digest.update(b"If-Match:")
        digest.update(request.headers.get("If-Match", "").strip().encode("utf-8"))
        digest.update(b"\0")
    digest.update(request.get_data(cache=True))
    return digest.hexdigest()


def _claim(
    conn: sqlite3.Connection,
    *,
    principal_id: str,
    endpoint: str,
    method: str,
    key: str,
    request_hash: str,
    atomic: bool = False,
    legacy: tuple[str, LegacyReplayCheck] | None = None,
) -> IdempotencyClaim:
    now = datetime.now()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM api_idempotency_keys WHERE expires_at <= ?", (_timestamp(now),))
    row = conn.execute(
        """
        SELECT request_hash, state, response_status, response_body, response_content_type, response_headers
        FROM api_idempotency_keys
        WHERE principal_id = ? AND method = ? AND endpoint = ? AND idempotency_key = ?
        """,
        (principal_id, method, endpoint, key),
    ).fetchone()
    if row:
        conn.commit()
        previous_hash = str(row["request_hash"])
        same_request = hmac.compare_digest(previous_hash, request_hash)
        if not same_request:
            if not legacy or row["state"] != "completed" or not hmac.compare_digest(previous_hash, legacy[0]):
                return IdempotencyClaim("conflict")
        if row["state"] == "completed":
            try:
                stored_headers = json.loads(str(row["response_headers"] or "{}"))
            except (TypeError, json.JSONDecodeError):
                stored_headers = {}
            replay = IdempotencyClaim(
                "replay",
                int(row["response_status"]),
                str(row["response_body"]),
                str(row["response_content_type"] or "application/json"),
                tuple(
                    (str(name), str(value))
                    for name, value in (stored_headers.items() if isinstance(stored_headers, dict) else ())
                    if name in {"ETag", "Location"}
                ),
            )
            if not same_request and (not legacy or not legacy[1](replay)):
                return IdempotencyClaim("conflict")
            return replay
        return IdempotencyClaim("in_progress")
    timestamp = _timestamp(now)
    inserted = conn.execute(
        """
        INSERT INTO api_idempotency_keys
          (principal_id, method, endpoint, idempotency_key, request_hash, state,
           created_at, updated_at, expires_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
        """,
        (
            principal_id,
            method,
            endpoint,
            key,
            request_hash,
            timestamp,
            timestamp,
            _timestamp(now + IDEMPOTENCY_PENDING_TTL),
        ),
    )
    if not atomic:
        conn.commit()
    return IdempotencyClaim("claimed", row_id=inserted.lastrowid)


def _release_claim(conn: sqlite3.Connection, row_id: int) -> None:
    # A slow export may outlive its lease. Never release its successor's claim.
    conn.rollback()
    conn.execute("DELETE FROM api_idempotency_keys WHERE id = ? AND state = 'pending'", (row_id,))
    conn.commit()


def _complete(
    conn: sqlite3.Connection,
    *,
    principal_id: str,
    endpoint: str,
    method: str,
    key: str,
    response: Response,
    claim_id: int,
) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    result = conn.execute(
        """
        UPDATE api_idempotency_keys
        SET state = 'completed', response_status = ?, response_body = ?, response_content_type = ?,
            response_headers = ?, updated_at = ?, expires_at = ?
        WHERE principal_id = ? AND method = ? AND endpoint = ? AND idempotency_key = ? AND state = 'pending'
          AND id = ?
        """,
        (
            response.status_code,
            response.get_data(as_text=True),
            response.content_type,
            json.dumps(
                {
                    name: response.headers[name]
                    for name in ("ETag", "Location")
                    if name in response.headers
                },
                sort_keys=True,
            ),
            now_text(),
            _timestamp(datetime.now() + timedelta(hours=get_runtime_settings().idempotency_retention_hours)),
            principal_id,
            method,
            endpoint,
            key,
            claim_id,
        ),
    )
    if result.rowcount != 1:
        raise RuntimeError("Idempotency claim no longer pending.")
    record_api_mutation(
        conn,
        context=current_audit_context(),
        endpoint=endpoint,
        method=method,
        status=response.status_code,
        idempotency_key=key,
    )
    conn.commit()


def _completion_persisted(
    *, principal_id: str, endpoint: str, method: str, key: str, request_hash: str, response: Response,
) -> bool:
    # A separate connection cannot see the writer's pending or rolled-back response.
    with connect(DB_PATH) as reader:
        return reader.execute(
            """
            SELECT 1 FROM api_idempotency_keys
            WHERE principal_id = ? AND method = ? AND endpoint = ? AND idempotency_key = ?
              AND request_hash = ? AND state = 'completed' AND expires_at > ?
              AND response_status = ? AND response_body = ?
            """,
            (principal_id, method, endpoint, key, request_hash, _timestamp(datetime.now()),
             response.status_code, response.get_data(as_text=True)),
        ).fetchone() is not None


@overload
def idempotency_required(fn: Callable, *, atomic: bool = False,
                         with_files: bool = False, defer_write: bool = False,
                         legacy_replay: LegacyReplayCheck | None = None) -> Callable[..., Response]: ...


@overload
def idempotency_required(*, atomic: bool,
                         with_files: bool = False, defer_write: bool = False,
                         legacy_replay: LegacyReplayCheck | None = None) -> Callable[[Callable], Callable[..., Response]]: ...


def idempotency_required(
    fn: Callable | None = None, *, atomic: bool = False, with_files: bool = False, defer_write: bool = False,
    legacy_replay: LegacyReplayCheck | None = None,
) -> Callable[..., Response] | Callable[[Callable], Callable[..., Response]]:
    """Atomic handlers must join the supplied transaction and leave commit to this guard."""
    if defer_write and not with_files:
        raise ValueError("Deferred writes require file compensation.")
    if with_files and not atomic:
        raise ValueError("File compensation requires an atomic API write.")
    if fn is None:
        return lambda handler: idempotency_required(
            handler, atomic=atomic, with_files=with_files, defer_write=defer_write, legacy_replay=legacy_replay,
        )

    @wraps(fn)
    def wrapper(*args, **kwargs):
        principal = current_api_principal()
        if principal is None:
            raise RuntimeError("idempotency_required must run after api_scope_required.")
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key:
            raise ApiError("idempotency.required", "写操作必须提供 Idempotency-Key。", 400)
        if not IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise ApiError(
                "idempotency.invalid",
                "Idempotency-Key 必须为 8 到 128 位字母、数字或 . _ : -。",
                400,
            )

        endpoint = request.endpoint or request.path
        method = request.method
        principal_id = principal.subject
        identity = dict(principal_id=principal_id, endpoint=endpoint, method=method, key=key)
        with connect(DB_PATH) as conn:
            fingerprint = _request_hash(include_if_match=getattr(fn, "__if_match_required__", False))
            legacy = (_request_hash(), legacy_replay) if legacy_replay else None
            claim = _claim(conn, **identity, request_hash=fingerprint, atomic=atomic, legacy=legacy)
            if atomic and claim.state == "claimed":
                assert claim.row_id is not None
                # Compensate on serialization, audit, response storage and commit failures.
                with ExitStack() as on_rollback:
                    if defer_write:
                        # Reserve the key, then let Excel processing run without a SQLite writer lock.
                        # The first write starts the critical section shared with completion.
                        on_rollback.callback(_release_claim, conn, claim.row_id)
                        conn.commit()
                        conn.execute("BEGIN DEFERRED")
                    on_commit = ExitStack()
                    if with_files:
                        kwargs.update(on_rollback=on_rollback, on_commit=on_commit)
                    response = make_response(fn(*args, transaction=conn, **kwargs))
                    if response.status_code >= 500:
                        on_rollback.close()
                        conn.rollback()
                        return response
                    try:
                        _complete(conn, **identity, response=response, claim_id=claim.row_id)
                    except Exception:
                        if not with_files or not _completion_persisted(**identity, request_hash=fingerprint, response=response):
                            raise
                        current_app.logger.exception("API commit confirmed after a lost acknowledgement")
                    on_rollback.pop_all()
                    on_commit.close()
                return response
        if claim.state == "conflict":
            raise ApiError(
                "idempotency.conflict",
                "该 Idempotency-Key 已用于不同的请求。",
                409,
            )
        if claim.state == "in_progress":
            raise ApiError(
                "idempotency.in_progress",
                "相同请求正在处理中，请稍后重试。",
                409,
                retryable=True,
            )
        if claim.state == "replay":
            response = current_app.response_class(
                claim.body,
                status=claim.status,
                content_type=claim.content_type,
            )
            response.headers["Idempotency-Replayed"] = "true"
            for name, value in claim.headers:
                response.headers[name] = value
            return response

        assert claim.row_id is not None
        try:
            response = make_response(fn(*args, **kwargs))
        except Exception:
            with connect(DB_PATH) as conn:
                _release_claim(conn, claim.row_id)
            raise
        with connect(DB_PATH) as conn:
            if response.status_code >= 500:
                _release_claim(conn, claim.row_id)
            else:
                _complete(conn, **identity, response=response, claim_id=claim.row_id)
        return response

    setattr(wrapper, "__idempotency_required__", True)
    return wrapper
