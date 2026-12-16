"""
Authoritative service for creating and safely cleaning up explicitly marked
production verification support attachments.

Strict security invariants:
- Ordinary user uploads and Resend inbound attachments NEVER receive the verification marker.
- Only server-controlled creation sets `is_verification_test=True`, explicit marker constants,
  and an allowlisted `verification_purpose`, with zero ticket/message/Resend linkage.
- Cleanup requires strict UUIDv4 input, matching DB verification marker, zero ticket/message/Resend
  associations across `support_attachments`, `support_tickets`, and `support_messages`, and no
  active unexpired scan lease.
- FastAPI (`ubuntu`) ONLY unlinks verified regular files inside `quarantine/` (`0700 ubuntu:ubuntu`).
- Root-owned `clean/`, `blocked/`, and `tmp/` are cleaned exclusively via the standalone Tier 2
  root-owned helper (`app/workers/attachment_cleanup_helper.py`), never directly by FastAPI.
- Two-phase DB consistency: atomic `cleanup_in_progress` CAS prior to filesystem operations;
  never delete the MongoDB attachment row if filesystem cleanup fails (`cleanup_failed`).
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import stat
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterable, Callable, Dict, Iterable, Optional, Union

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from app.core.config import settings

from app.services.attachment_storage import (
    ALLOWED_VERIFICATION_PURPOSES,
    VERIFICATION_MARKER_VALUE,
    get_attachment_dirs,
    ingest_attachment_bytes_to_quarantine,
    unlink_verified_quarantine_file,
    validate_uuid4_attachment_id,
)
from app.workers.attachment_cleanup_helper import (
    CleanupSecurityError,
    run_root_cleanup,
)
from app.workers.attachment_scanner_worker import WorkerConfig

logger = logging.getLogger("ametheus.attachment_cleanup")

CLEANUP_AUDIT_COLLECTION = "support_attachment_cleanup_logs"
_CLEANUP_LEASE_SECONDS = 60
_CLEANUP_LOCKS: Dict[str, asyncio.Lock] = {}

PrivilegedCleanupRunner = Callable[..., Any]


class TestAttachmentCleanupError(Exception):
    """Explicit security/validation/operational rejection for verification attachment lifecycle."""

    __test__ = False

    def __init__(self, status_code: int, reason_code: str, detail: str):
        super().__init__(detail)
        self.status_code = int(status_code)
        self.reason_code = str(reason_code)
        self.detail = str(detail)


def _utc_now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _utc_now_iso(now: Optional[datetime] = None) -> str:
    return _utc_now(now).isoformat()


async def _record_cleanup_audit(
    db: Optional[AsyncIOMotorDatabase],
    *,
    attachment_id: str,
    actor_id: str,
    action: str,
    outcome: str,
    reason_code: Optional[str] = None,
    checks: Optional[Dict[str, Any]] = None,
    storage_locations: Optional[Dict[str, Any]] = None,
    detail: Optional[str] = None,
) -> str:
    """
    Persist structured, secret-free audit entry in MongoDB and emit structured log line.
    Never logs file bytes, auth tokens, credentials, or webhook secrets.
    """
    audit_id = str(uuid.uuid4())
    entry = {
        "_id": audit_id,
        "audit_id": audit_id,
        "attachment_id": str(attachment_id),
        "actor_id": str(actor_id),
        "action": str(action),
        "outcome": str(outcome),
        "reason_code": reason_code,
        "checks": checks or {},
        "storage_locations": storage_locations or {},
        "detail": detail,
        "created_at": _utc_now_iso(),
    }
    log_msg = (
        "[ATTACHMENT CLEANUP AUDIT] audit_id=%s action=%s outcome=%s "
        "attachment_id=%s actor_id=%s reason_code=%s"
    )
    if outcome in ("rejected", "failed"):
        logger.warning(log_msg, audit_id, action, outcome, attachment_id, actor_id, reason_code)
    else:
        logger.info(log_msg, audit_id, action, outcome, attachment_id, actor_id, reason_code)

    if db is not None:
        try:
            await db[CLEANUP_AUDIT_COLLECTION].insert_one(entry)
        except Exception as exc:
            logger.error(
                "[ATTACHMENT CLEANUP AUDIT] Failed persisting audit_id=%s for %s: %s",
                audit_id,
                attachment_id,
                exc,
            )
    return audit_id


async def create_authorized_verification_attachment(
    db: AsyncIOMotorDatabase,
    *,
    raw_bytes_or_chunks: Union[bytes, Iterable[bytes], AsyncIterable[bytes]],
    original_filename: Optional[str],
    purpose: str,
    created_by: str,
    declared_content_type: Optional[str] = None,
    dedup_key: Optional[str] = None,
    validate_immediately: bool = True,
) -> dict:
    """
    Create an isolated production verification attachment in `quarantine/` with an
    explicit server-side verification marker and ZERO ticket/message/Resend linkage.
    """
    clean_purpose = str(purpose or "").strip()
    if clean_purpose not in ALLOWED_VERIFICATION_PURPOSES:
        raise TestAttachmentCleanupError(
            422,
            "INVALID_VERIFICATION_PURPOSE",
            f"Verification purpose must be one of {sorted(ALLOWED_VERIFICATION_PURPOSES)}.",
        )

    clean_actor = str(created_by or "").strip()
    if not clean_actor:
        raise TestAttachmentCleanupError(
            422,
            "MISSING_CREATED_BY",
            "Verification attachment creation requires an explicit authenticated actor.",
        )

    scoped_dedup = f"verify:{dedup_key.strip()}" if dedup_key and dedup_key.strip() else None
    att_doc = await ingest_attachment_bytes_to_quarantine(
        db,
        raw_bytes_or_chunks=raw_bytes_or_chunks,
        original_filename=original_filename,
        declared_content_type=declared_content_type,
        uploaded_by=clean_actor,
        ticket_id=None,
        message_id=None,
        resend_email_id=None,
        resend_attachment_id=None,
        dedup_key=scoped_dedup,
        validate_immediately=validate_immediately,
    )

    if _has_any_non_verification_linkage(att_doc):
        raise TestAttachmentCleanupError(
            409,
            "CONFLICTING_ASSOCIATION",
            "Refusing to mark an attachment linked to tickets, messages, or inbound email.",
        )

    nonce = str(att_doc.get("verification_nonce") or uuid.uuid4())
    now_iso = _utc_now_iso()
    updated = await db.support_attachments.find_one_and_update(
        {
            "_id": att_doc["_id"],
            "ticket_id": None,
            "message_id": None,
            "resend_email_id": None,
            "resend_attachment_id": None,
        },
        {
            "$set": {
                "is_verification_test": True,
                "verification_marker": VERIFICATION_MARKER_VALUE,
                "verification_purpose": clean_purpose,
                "verification_created_by": clean_actor,
                "verification_nonce": nonce,
                "updated_at": now_iso,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise TestAttachmentCleanupError(
            409,
            "VERIFICATION_MARKING_FAILED",
            "Failed to atomically apply explicit verification test marker.",
        )

    att_id = str(updated.get("id") or updated["_id"])
    await _record_cleanup_audit(
        db,
        attachment_id=att_id,
        actor_id=clean_actor,
        action="create_verification",
        outcome="created",
        reason_code=clean_purpose,
        checks={"marker_applied": True, "ticket_linked": False},
        storage_locations={"quarantine_scan_status": updated.get("scan_status")},
    )
    return updated


def _has_any_non_verification_linkage(att_doc: dict) -> Optional[str]:
    for field in ("ticket_id", "message_id", "resend_email_id", "resend_attachment_id", "email_id", "thread_id"):
        val = att_doc.get(field)
        if val is not None and str(val).strip() != "":
            return f"LINKED_FIELD_{field.upper()}"
    dedup_key = att_doc.get("dedup_key")
    if dedup_key is not None and str(dedup_key).strip() != "" and not str(dedup_key).startswith("verify:"):
        return "NON_VERIFICATION_DEDUP_KEY"
    return None


def _verify_test_marker_fields(att_doc: dict, uid: str) -> Optional[str]:
    if att_doc.get("is_verification_test") is not True:
        return "MISSING_IS_VERIFICATION_TEST_FLAG"
    if att_doc.get("verification_marker") != VERIFICATION_MARKER_VALUE:
        return "INVALID_VERIFICATION_MARKER"
    if att_doc.get("verification_purpose") not in ALLOWED_VERIFICATION_PURPOSES:
        return "INVALID_VERIFICATION_PURPOSE"
    if not str(att_doc.get("verification_created_by") or "").strip():
        return "MISSING_VERIFICATION_CREATED_BY"
    if not str(att_doc.get("verification_nonce") or "").strip():
        return "MISSING_VERIFICATION_NONCE"
    if str(att_doc.get("_id") or "") != uid or str(att_doc.get("id") or "") != uid:
        return "ATTACHMENT_ID_RECORD_MISMATCH"
    expected_url = f"/api/v1/support/attachments/{uid}"
    if str(att_doc.get("url") or "") != expected_url:
        return "ATTACHMENT_URL_RECORD_MISMATCH"
    return None


async def _find_cross_collection_links(db: AsyncIOMotorDatabase, uid: str) -> Optional[str]:
    linked_ticket = await db.support_tickets.find_one(
        {
            "$or": [
                {"attachments.id": uid},
                {"messages.attachments.id": uid},
                {"initial_attachments.id": uid},
            ]
        },
        {"_id": 1},
    )
    if linked_ticket:
        return "LINKED_TO_SUPPORT_TICKET"

    linked_msg = await db.support_messages.find_one(
        {"attachments.id": uid},
        {"_id": 1},
    )
    if linked_msg:
        return "LINKED_TO_SUPPORT_MESSAGE"
    return None


def _lexists_status(path: Path) -> Optional[bool]:
    """
    Returns True if entry exists, False if guaranteed absent, or None if permission
    prevents FastAPI (`ubuntu`) from inspecting a `root:root 0700` parent directory.
    """
    try:
        return os.path.lexists(str(path))
    except PermissionError:
        return None
    except OSError:
        return None


PRIVILEGED_HELPER_PATH = "/usr/local/sbin/ametheus-cleanup-test-attachment"
DEFAULT_PRIVILEGED_HELPER_PATH = PRIVILEGED_HELPER_PATH
_BACKEND_REPO_ROOT = Path(__file__).resolve().parents[2]


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _default_geteuid() -> int:
    geteuid_fn = getattr(os, "geteuid", None)
    if callable(geteuid_fn):
        return int(geteuid_fn())
    return 0


def is_cleanup_sudo_enabled() -> bool:
    """Return whether sudo-based privileged cleanup execution is explicitly enabled (disabled by default)."""
    raw_env = os.environ.get("ATTACHMENT_CLEANUP_USE_SUDO")
    if raw_env is not None:
        return raw_env.strip().lower() in ("1", "true", "yes")
    return bool(getattr(settings, "ATTACHMENT_CLEANUP_USE_SUDO", False))


def get_privileged_helper_path() -> str:
    """Return the sole permitted root-owned privileged cleanup executable path (ignores env/config)."""
    return PRIVILEGED_HELPER_PATH


def verify_privileged_helper_executable(
    helper_path: Union[str, Path, PurePosixPath] = PRIVILEGED_HELPER_PATH,
    *,
    expected_owner_uid: int = 0,
    ancestor_stop_at: Optional[Path] = None,
    repo_root: Optional[Path] = _BACKEND_REPO_ROOT,
    enforce_canonical_path: bool = True,
    enforce_posix: Optional[bool] = None,
    stat_fn: Callable[[str], os.stat_result] = os.lstat,
    access_fn: Callable[[str, int], bool] = os.access,
    geteuid_fn: Callable[[], int] = _default_geteuid,
) -> Union[Path, PurePosixPath]:
    """Verify the privileged helper binary and its parent directory chain are root-owned and non-writable."""
    raw = str(helper_path).strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise CleanupSecurityError(
            "PRIVILEGED_HELPER_TAMPERED",
            "Privileged helper path must be a non-empty path without whitespace.",
        )

    is_posix = (os.name == "posix") if enforce_posix is None else bool(enforce_posix)
    use_pure_posix = (os.name != "posix") and (
        isinstance(helper_path, PurePosixPath) or raw.startswith("/")
    )
    target: Union[Path, PurePosixPath] = PurePosixPath(raw) if use_pure_posix else Path(raw)
    if not target.is_absolute():
        raise CleanupSecurityError(
            "PRIVILEGED_HELPER_TAMPERED",
            f"Privileged helper path must be absolute: {raw}",
        )

    if repo_root is not None and isinstance(target, Path):
        repo_resolved = repo_root.resolve()
        if _is_relative_to(target, repo_root) or _is_relative_to(target.resolve(), repo_resolved):
            raise CleanupSecurityError(
                "PRIVILEGED_HELPER_TAMPERED",
                f"Privileged helper MUST NOT reside inside the writable application repository: {target}",
            )

    if enforce_canonical_path and raw != PRIVILEGED_HELPER_PATH:
        raise CleanupSecurityError(
            "PRIVILEGED_HELPER_TAMPERED",
            f"Only canonical privileged helper {PRIVILEGED_HELPER_PATH} is permitted (got: {raw}).",
        )

    chain: list[Union[Path, PurePosixPath]] = []
    cur = target
    while True:
        chain.append(cur)
        if ancestor_stop_at is not None and isinstance(cur, Path) and cur == ancestor_stop_at:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    chain.reverse()
    for idx, node in enumerate(chain):
        is_target = idx == len(chain) - 1
        try:
            st = stat_fn(str(node))
        except FileNotFoundError as exc:
            raise CleanupSecurityError(
                "PRIVILEGED_HELPER_MISSING",
                f"Privileged helper boundary path does not exist: {node}",
            ) from exc
        except OSError as exc:
            raise CleanupSecurityError(
                "PRIVILEGED_HELPER_TAMPERED",
                f"Cannot stat privileged helper boundary path {node}: {exc}",
            ) from exc

        if stat.S_ISLNK(st.st_mode):
            raise CleanupSecurityError(
                "PRIVILEGED_HELPER_TAMPERED",
                f"Symlink rejected along privileged helper path: {node}",
            )

        if is_target:
            if not stat.S_ISREG(st.st_mode):
                raise CleanupSecurityError(
                    "PRIVILEGED_HELPER_TAMPERED",
                    f"Privileged helper is not a regular file: {node}",
                )
            if is_posix and (st.st_mode & 0o111) == 0:
                raise CleanupSecurityError(
                    "PRIVILEGED_HELPER_TAMPERED",
                    f"Privileged helper lacks execute permission: {node}",
                )
        else:
            if not stat.S_ISDIR(st.st_mode):
                raise CleanupSecurityError(
                    "PRIVILEGED_HELPER_TAMPERED",
                    f"Privileged helper ancestor is not a directory: {node}",
                )

        if is_posix:
            if int(st.st_uid) != int(expected_owner_uid):
                raise CleanupSecurityError(
                    "PRIVILEGED_HELPER_TAMPERED",
                    f"Privileged helper path {node} owned by UID {st.st_uid}, expected {expected_owner_uid}.",
                )
            if (st.st_mode & 0o022) != 0:
                raise CleanupSecurityError(
                    "PRIVILEGED_HELPER_TAMPERED",
                    f"Group/world writable mode {oct(stat.S_IMODE(st.st_mode))} rejected on {node}.",
                )
            if int(geteuid_fn()) != int(expected_owner_uid):
                try:
                    if access_fn(str(node), os.W_OK):
                        raise CleanupSecurityError(
                            "PRIVILEGED_HELPER_TAMPERED",
                            f"Privileged helper boundary path is writable by non-root service user: {node}",
                        )
                except OSError:
                    pass

    return target


def run_privileged_helper_subprocess(
    attachment_id: str,
    *,
    request_id: Optional[str] = None,
    timeout_seconds: float = 15.0,
    expected_owner_uid: int = 0,
    ancestor_stop_at: Optional[Path] = None,
    enforce_posix: Optional[bool] = None,
    stat_fn: Optional[Callable[[str], os.stat_result]] = None,
    access_fn: Optional[Callable[[str, int], bool]] = None,
    geteuid_fn: Optional[Callable[[], int]] = None,
) -> dict[str, Any]:
    """
    Invoke the sole permitted standalone root-owned cleanup executable
    (/usr/local/sbin/ametheus-cleanup-test-attachment) using a fixed argument array
    (never shell=True, ignoring any helper-path env/config overrides).
    """
    uid = validate_uuid4_attachment_id(attachment_id).lower()
    if request_id is not None:
        validate_uuid4_attachment_id(request_id)

    resolved_helper_str = PRIVILEGED_HELPER_PATH
    use_sudo = is_cleanup_sudo_enabled()
    is_root = sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0

    if not is_root and not use_sudo:
        raise CleanupSecurityError(
            "PRIVILEGED_HELPER_REQUIRED",
            (
                "Root-owned storage cleanup requires root helper execution: "
                f"sudo {resolved_helper_str} --attachment-id {uid} --scope all-root --json"
            ),
        )

    verified_helper = verify_privileged_helper_executable(
        resolved_helper_str,
        expected_owner_uid=expected_owner_uid,
        ancestor_stop_at=ancestor_stop_at,
        enforce_canonical_path=True,
        enforce_posix=enforce_posix,
        stat_fn=stat_fn or os.lstat,
        access_fn=access_fn or os.access,
        geteuid_fn=geteuid_fn or _default_geteuid,
    )

    cmd: list[str] = []
    if not is_root and use_sudo:
        cmd.extend(["sudo", "-n"])
    cmd.extend([
        str(verified_helper),
        "--attachment-id",
        uid,
        "--scope",
        "all-root",
        "--json",
    ])

    clean_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        shell=False,
        check=False,
        env=clean_env,
    )
    stdout_txt = (proc.stdout or "").strip()
    stderr_txt = (proc.stderr or "").strip()

    parsed: Optional[dict[str, Any]] = None
    if stdout_txt:
        try:
            candidate = json.loads(stdout_txt)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    if proc.returncode != 0 or not parsed or parsed.get("status") != "ok":
        reason_code = (parsed or {}).get("reason_code") or "PRIVILEGED_HELPER_FAILED"
        detail = (parsed or {}).get("detail") or stderr_txt or f"Helper exited with code {proc.returncode}"
        raise CleanupSecurityError(str(reason_code), str(detail))

    return parsed


def _root_cleanup_needed(att_doc: dict, uid: str, previous_status: str) -> bool:
    """Determine conservatively whether root-owned directories might hold artifacts for `uid`."""
    dirs = get_attachment_dirs(ensure_exists=False)
    for root_candidate in (
        dirs.clean / uid,
        dirs.blocked / uid,
        dirs.blocked / f"unverified_{uid}",
        dirs.tmp / "receipts" / f"{uid}.json",
        dirs.tmp / "locks" / f"{uid}.lock",
    ):
        state = _lexists_status(root_candidate)
        if state is True:
            return True

    if previous_status in ("clean", "blocked", "scanning", "cleanup_failed"):
        return True
    if att_doc.get("last_scan_request_id"):
        return True
    if int(att_doc.get("attempt_count") or 0) > 0:
        return True

    # On Linux as non-root `ubuntu`, `blocked/` and `tmp/` are 0700 root:root (PermissionError -> None).
    # Require the root helper unless we are certain the file never left quarantine.
    blocked_check = _lexists_status(dirs.blocked / uid)
    receipt_check = _lexists_status(dirs.tmp / "receipts" / f"{uid}.json")
    if (blocked_check is None or receipt_check is None) and previous_status != "pending_scan":
        return True

    return False


async def _execute_root_cleanup_step(
    *,
    att_doc: dict,
    uid: str,
    previous_status: str,
    last_req_id: Optional[str],
    privileged_runner: Optional[PrivilegedCleanupRunner],
) -> dict[str, Any]:
    if privileged_runner is not None:
        res = privileged_runner(attachment_id=uid, scope="all-root", request_id=last_req_id)
        if inspect.isawaitable(res):
            res = await res
        if not isinstance(res, dict) or res.get("status") != "ok":
            raise CleanupSecurityError(
                "PRIVILEGED_HELPER_FAILED",
                "Privileged cleanup runner did not return explicit ok status.",
            )
        return res

    is_root = sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0
    if is_root:
        cfg = WorkerConfig.from_env()
        return await asyncio.to_thread(
            run_root_cleanup,
            cfg,
            attachment_id=uid,
            scope="all-root",
            request_id=last_req_id,
        )

    if is_cleanup_sudo_enabled():
        return await asyncio.to_thread(
            run_privileged_helper_subprocess,
            uid,
            request_id=last_req_id,
        )

    if not _root_cleanup_needed(att_doc, uid, previous_status):
        return {
            "status": "ok",
            "actions": {
                "clean": "absent",
                "blocked": "absent",
                "blocked_unverified": "absent",
                "receipt": "skipped",
                "staging": "skipped",
                "lock": "skipped",
            },
        }

    raise CleanupSecurityError(
        "PRIVILEGED_HELPER_REQUIRED",
        (
            "Attachment has or may have root-owned artifacts in clean/, blocked/, or tmp/. "
            f"Run privileged helper cleanly as root: sudo {get_privileged_helper_path()} "
            f"--attachment-id {uid} --scope all-root --json"
        ),
    )


async def _resolve_quarantine_expected_uid(
    dirs_quarantine: Path,
    explicit_uid: Optional[int],
) -> Optional[int]:
    if explicit_uid is not None:
        return explicit_uid
    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0:
        if os.path.lexists(str(dirs_quarantine)):
            return int(os.lstat(str(dirs_quarantine)).st_uid)
    return None


async def cleanup_verification_attachment(
    db: AsyncIOMotorDatabase,
    *,
    attachment_id: str,
    actor_id: str,
    privileged_runner: Optional[PrivilegedCleanupRunner] = None,
    quarantine_expected_uid: Optional[int] = None,
    quarantine_stat_uid_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> dict[str, Any]:
    """
    Execute strictly authorized, fail-closed, auditable cleanup for a single verified
    test attachment identified strictly by UUIDv4.
    """
    clean_actor = str(actor_id or "").strip() or "unknown"
    try:
        uid = validate_uuid4_attachment_id(attachment_id)
    except ValueError as exc:
        await _record_cleanup_audit(
            db,
            attachment_id=str(attachment_id),
            actor_id=clean_actor,
            action="cleanup",
            outcome="rejected",
            reason_code="INVALID_ATTACHMENT_ID",
            detail=str(exc),
        )
        raise TestAttachmentCleanupError(400, "INVALID_ATTACHMENT_ID", str(exc)) from exc

    lock = _CLEANUP_LOCKS.setdefault(uid, asyncio.Lock())
    if lock.locked():
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=clean_actor,
            action="cleanup",
            outcome="rejected",
            reason_code="CLEANUP_ALREADY_IN_PROGRESS",
            detail="Concurrent cleanup already executing for this attachment.",
        )
        raise TestAttachmentCleanupError(
            409,
            "CLEANUP_ALREADY_IN_PROGRESS",
            "Cleanup is already in progress for this verification attachment.",
        )

    async with lock:
        return await _cleanup_verification_attachment_locked(
            db,
            uid=uid,
            actor_id=clean_actor,
            privileged_runner=privileged_runner,
            quarantine_expected_uid=quarantine_expected_uid,
            quarantine_stat_uid_fn=quarantine_stat_uid_fn,
        )


async def _cleanup_verification_attachment_locked(
    db: AsyncIOMotorDatabase,
    *,
    uid: str,
    actor_id: str,
    privileged_runner: Optional[PrivilegedCleanupRunner],
    quarantine_expected_uid: Optional[int],
    quarantine_stat_uid_fn: Optional[Callable[[os.stat_result], int]],
) -> dict[str, Any]:
    now = _utc_now()
    now_iso = now.isoformat()
    dirs = get_attachment_dirs(ensure_exists=False)

    matches = await db.support_attachments.find(
        {"$or": [{"_id": uid}, {"id": uid}]},
        {"data": 0},
    ).to_list(length=2)

    if len(matches) > 1:
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code="AMBIGUOUS_ATTACHMENT_RECORD",
        )
        raise TestAttachmentCleanupError(
            409,
            "AMBIGUOUS_ATTACHMENT_RECORD",
            "Multiple database records matched this attachment ID; refusing cleanup.",
        )

    if not matches:
        completed_log = await db[CLEANUP_AUDIT_COLLECTION].find_one(
            {"attachment_id": uid, "action": "cleanup", "outcome": "completed"}
        )
        if completed_log:
            if _lexists_status(dirs.quarantine / uid) or _lexists_status(dirs.clean / uid):
                raise TestAttachmentCleanupError(
                    409,
                    "INCONSISTENT_POST_CLEANUP_FILES",
                    "Cleanup audit log shows completed, but residual files still exist in storage.",
                )
            replay_audit_id = await _record_cleanup_audit(
                db,
                attachment_id=uid,
                actor_id=actor_id,
                action="cleanup_idempotent_replay",
                outcome="already_cleaned",
                reason_code="ALREADY_CLEANED",
                checks={"prior_audit_id": completed_log.get("_id")},
            )
            return {
                "status": "already_cleaned",
                "idempotent": True,
                "attachment_id": uid,
                "prior_audit_id": completed_log.get("_id"),
                "audit_log_id": replay_audit_id,
                "message": "Verification test attachment was already cleaned up.",
            }

        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code="ATTACHMENT_NOT_FOUND",
        )
        raise TestAttachmentCleanupError(
            404,
            "ATTACHMENT_NOT_FOUND",
            "Support attachment record not found.",
        )

    att_doc = matches[0]
    checks: Dict[str, Any] = {}

    marker_err = _verify_test_marker_fields(att_doc, uid)
    checks["marker_valid"] = marker_err is None
    if marker_err:
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code=marker_err,
            checks=checks,
        )
        raise TestAttachmentCleanupError(
            403,
            marker_err,
            "Refusing cleanup: attachment is not an authorized verification test attachment.",
        )

    field_link_err = _has_any_non_verification_linkage(att_doc)
    checks["doc_unlinked"] = field_link_err is None
    if field_link_err:
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code=field_link_err,
            checks=checks,
        )
        raise TestAttachmentCleanupError(
            409,
            field_link_err,
            "Refusing cleanup: attachment carries ticket, message, or inbound email metadata.",
        )

    cross_err = await _find_cross_collection_links(db, uid)
    checks["cross_collections_unlinked"] = cross_err is None
    if cross_err:
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code=cross_err,
            checks=checks,
        )
        raise TestAttachmentCleanupError(
            409,
            cross_err,
            "Refusing cleanup: attachment is referenced by a support ticket or message.",
        )

    current_status = str(att_doc.get("scan_status") or "pending_scan")
    if current_status == "cleanup_in_progress":
        # Recover cleanly if crash happened AFTER audit completion before final delete_one
        prior_completed = await db[CLEANUP_AUDIT_COLLECTION].find_one(
            {"attachment_id": uid, "action": "cleanup", "outcome": "completed"}
        )
        if prior_completed and not _lexists_status(dirs.quarantine / uid) and not _lexists_status(dirs.clean / uid):
            await db.support_attachments.delete_one({"_id": uid, "scan_status": "cleanup_in_progress"})
            return {
                "status": "already_cleaned",
                "idempotent": True,
                "attachment_id": uid,
                "prior_audit_id": prior_completed.get("_id"),
                "message": "Finalized interrupted DB deletion for already-cleaned verification attachment.",
            }

        cleanup_lease = att_doc.get("cleanup_lease_expires_at")
        if not cleanup_lease or str(cleanup_lease) > now_iso:
            await _record_cleanup_audit(
                db,
                attachment_id=uid,
                actor_id=actor_id,
                action="cleanup",
                outcome="rejected",
                reason_code="CLEANUP_ALREADY_IN_PROGRESS",
                checks=checks,
            )
            raise TestAttachmentCleanupError(
                409,
                "CLEANUP_ALREADY_IN_PROGRESS",
                "Cleanup lease is currently active for this verification attachment.",
            )

    if current_status == "scanning":
        scan_lease = att_doc.get("lease_expires_at")
        if not scan_lease or str(scan_lease) > now_iso:
            await _record_cleanup_audit(
                db,
                attachment_id=uid,
                actor_id=actor_id,
                action="cleanup",
                outcome="rejected",
                reason_code="SCAN_IN_PROGRESS",
                checks=checks,
            )
            raise TestAttachmentCleanupError(
                409,
                "SCAN_IN_PROGRESS",
                "Active scan lease is still held; wait for scan completion or lease expiry.",
            )

    previous_status = (
        str(att_doc.get("cleanup_previous_scan_status") or current_status)
        if current_status in ("cleanup_failed", "cleanup_in_progress")
        else current_status
    )

    cas_filter: Dict[str, Any] = {
        "_id": uid,
        "id": uid,
        "is_verification_test": True,
        "verification_marker": VERIFICATION_MARKER_VALUE,
        "verification_purpose": {"$in": sorted(ALLOWED_VERIFICATION_PURPOSES)},
        "ticket_id": None,
        "message_id": None,
        "resend_email_id": None,
        "resend_attachment_id": None,
    }
    if current_status == "scanning":
        cas_filter["scan_status"] = "scanning"
        cas_filter["lease_expires_at"] = {"$lte": now_iso}
    elif current_status == "cleanup_in_progress":
        cas_filter["scan_status"] = "cleanup_in_progress"
        cas_filter["cleanup_lease_expires_at"] = {"$lte": now_iso}
    else:
        cas_filter["scan_status"] = {"$in": ["pending_scan", "clean", "blocked", "failed", "cleanup_failed"]}

    cleanup_lease_iso = (now + timedelta(seconds=_CLEANUP_LEASE_SECONDS)).isoformat()
    claimed = await db.support_attachments.find_one_and_update(
        cas_filter,
        {
            "$set": {
                "scan_status": "cleanup_in_progress",
                "cleanup_started_at": now_iso,
                "cleanup_lease_expires_at": cleanup_lease_iso,
                "cleanup_requested_by": actor_id,
                "cleanup_previous_scan_status": previous_status,
                "updated_at": now_iso,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="rejected",
            reason_code="CLEANUP_STATE_CONFLICT",
            checks=checks,
        )
        raise TestAttachmentCleanupError(
            409,
            "CLEANUP_STATE_CONFLICT",
            "Concurrent scan or state transition prevented cleanup lock acquisition.",
        )

    storage_locations: Dict[str, Any] = {
        "quarantine": "pending",
        "root_dirs": "pending",
    }
    eff_q_uid = await _resolve_quarantine_expected_uid(dirs.quarantine, quarantine_expected_uid)
    last_req_id: Optional[str] = None
    raw_req_id = claimed.get("last_scan_request_id")
    if raw_req_id:
        try:
            last_req_id = validate_uuid4_attachment_id(str(raw_req_id))
        except ValueError:
            last_req_id = None

    try:
        storage_locations["quarantine"] = unlink_verified_quarantine_file(
            dirs.quarantine,
            uid,
            expected_uid=eff_q_uid,
            stat_uid_override_fn=quarantine_stat_uid_fn,
        )
        root_res = await _execute_root_cleanup_step(
            att_doc=claimed,
            uid=uid,
            previous_status=previous_status,
            last_req_id=last_req_id,
            privileged_runner=privileged_runner,
        )
        storage_locations["root_dirs"] = root_res.get("actions", {})
    except (CleanupSecurityError, PermissionError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        reason_code = getattr(exc, "reason_code", "FILESYSTEM_CLEANUP_FAILED")
        err_iso = _utc_now_iso()
        await db.support_attachments.update_one(
            {"_id": uid, "scan_status": "cleanup_in_progress"},
            {
                "$set": {
                    "scan_status": "cleanup_failed",
                    "cleanup_error_code": str(reason_code),
                    "cleanup_error_detail": str(exc),
                    "cleanup_lease_expires_at": None,
                    "updated_at": err_iso,
                }
            },
        )
        await _record_cleanup_audit(
            db,
            attachment_id=uid,
            actor_id=actor_id,
            action="cleanup",
            outcome="failed",
            reason_code=str(reason_code),
            checks=checks,
            storage_locations=storage_locations,
            detail=str(exc),
        )
        raise TestAttachmentCleanupError(500, str(reason_code), str(exc)) from exc

    # Write durable "completed" audit record BEFORE deleting DB row so crashes stay idempotent
    audit_id = await _record_cleanup_audit(
        db,
        attachment_id=uid,
        actor_id=actor_id,
        action="cleanup",
        outcome="completed",
        reason_code="CLEANED",
        checks=checks,
        storage_locations=storage_locations,
    )
    del_res = await db.support_attachments.delete_one(
        {"_id": uid, "scan_status": "cleanup_in_progress"}
    )
    return {
        "status": "cleaned",
        "idempotent": False,
        "attachment_id": uid,
        "verification_purpose": claimed.get("verification_purpose"),
        "storage_locations": storage_locations,
        "db_deleted_count": int(del_res.deleted_count),
        "audit_log_id": audit_id,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cleanup a single explicitly marked verification attachment (never touches user files)."
    )
    parser.add_argument("--attachment-id", required=True, help="Strict UUIDv4 verification attachment ID.")
    parser.add_argument("--actor", required=True, help="Operator / admin identifier recorded in audit logs.")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required explicit confirmation flag to perform single-UUID cleanup.",
    )
    args = parser.parse_args(argv)
    if not args.confirm:
        print("[CLEANUP REFUSED] Pass --confirm to clean up the specified verification attachment.", file=sys.stderr)
        return 2

    from app.core.database import get_client, get_database

    async def _run() -> dict[str, Any]:
        db = get_database()
        try:
            return await cleanup_verification_attachment(
                db,
                attachment_id=args.attachment_id,
                actor_id=args.actor,
            )
        finally:
            try:
                get_client().close()
            except Exception:
                pass

    try:
        res = asyncio.run(_run())
    except TestAttachmentCleanupError as exc:
        print(json.dumps({"status": "error", "reason_code": exc.reason_code, "detail": exc.detail}))
        return 2

    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
