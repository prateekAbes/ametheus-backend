import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from pymongo import ReturnDocument
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from app.core.database import get_database
from app.services.attachment_scanner_client import UnixSocketScannerClient, ScannerScanResult
from app.services.attachment_storage import (
    compute_file_sha256_and_size,
    fsync_directory,
    get_attachment_dirs,
    safe_attachment_path,
    sync_attachment_state_to_thread,
    validate_uuid4_attachment_id,
)
from app.services.attachment_validator import (
    check_path_is_regular_file,
    validate_attachment_file,
)

logger = logging.getLogger("ametheus.attachment_orchestrator")

_scan_trigger_event: Optional[asyncio.Event] = None
_orchestrator_task: Optional[asyncio.Task] = None


def trigger_scan_worker() -> None:
    """Wakes up the background scan orchestrator loop immediately when new work arrives."""
    if _scan_trigger_event is not None:
        _scan_trigger_event.set()


def compute_backoff_retry_iso(attempt_count: int, now: Optional[datetime] = None) -> str:
    base = max(1, int(settings.ATTACHMENT_SCAN_RETRY_BASE_SECONDS))
    delay_seconds = min(base * (2 ** max(0, attempt_count - 1)), 600)
    ref_time = now or datetime.now(timezone.utc)
    return (ref_time + timedelta(seconds=delay_seconds)).isoformat()


async def reclaim_expired_scan_leases(db: AsyncIOMotorDatabase) -> int:
    """
    Crash-recovery sweep: atomically reclaims expired `scanning` leases cleanly without
    ever approving unscanned files. Exhausted attempts transition to `failed`.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    max_retries = max(1, int(settings.ATTACHMENT_SCAN_MAX_RETRIES))
    reclaimed_count = 0

    cursor = db.support_attachments.find({
        "scan_status": "scanning",
        "lease_expires_at": {"$lte": now_iso},
    })
    expired_docs = await cursor.to_list(length=100)

    for doc in expired_docs:
        att_id = str(doc.get("id") or doc.get("_id"))
        attempts = int(doc.get("attempt_count") or 0)
        if attempts >= max_retries:
            update_fields = {
                "scan_status": "failed",
                "lease_expires_at": None,
                "next_retry_at": None,
                "scan_reason_code": "SCAN_LEASE_EXPIRED_MAX_RETRIES",
                "updated_at": now_iso,
            }
        else:
            update_fields = {
                "scan_status": "pending_scan",
                "lease_expires_at": None,
                "next_retry_at": compute_backoff_retry_iso(max(1, attempts), now=now),
                "scan_reason_code": "SCAN_LEASE_RECLAIMED",
                "updated_at": now_iso,
            }

        claimed = await db.support_attachments.find_one_and_update(
            {
                "_id": doc["_id"],
                "scan_status": "scanning",
                "lease_expires_at": {"$lte": now_iso},
            },
            {"$set": update_fields},
            return_document=ReturnDocument.AFTER,
        )
        if claimed:
            reclaimed_count += 1
            await sync_attachment_state_to_thread(db, att_id, claimed, broadcast=True)

    return reclaimed_count


async def claim_next_pending_scan(db: AsyncIOMotorDatabase) -> Optional[dict]:
    """
    Atomically transitions one eligible `pending_scan` attachment -> `scanning`
    with an explicit lease timestamp and incremented `attempt_count`.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    lease_iso = (now + timedelta(seconds=max(10, int(settings.ATTACHMENT_SCAN_LEASE_SECONDS)))).isoformat()
    req_id = str(uuid.uuid4())

    return await db.support_attachments.find_one_and_update(
        {
            "scan_status": "pending_scan",
            "$or": [
                {"next_retry_at": None},
                {"next_retry_at": {"$exists": False}},
                {"next_retry_at": {"$lte": now_iso}},
            ],
        },
        {
            "$set": {
                "scan_status": "scanning",
                "lease_expires_at": lease_iso,
                "next_retry_at": None,
                "last_scan_request_id": req_id,
                "updated_at": now_iso,
            },
            "$inc": {"attempt_count": 1},
        },
        sort=[("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def claim_specific_attachment_for_scan(db: AsyncIOMotorDatabase, attachment_id: str) -> Optional[dict]:
    """Atomically claims a specific `pending_scan` attachment for immediate scanning."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    lease_iso = (now + timedelta(seconds=max(10, int(settings.ATTACHMENT_SCAN_LEASE_SECONDS)))).isoformat()
    req_id = str(uuid.uuid4())

    return await db.support_attachments.find_one_and_update(
        {
            "$or": [{"_id": attachment_id}, {"id": attachment_id}],
            "scan_status": "pending_scan",
        },
        {
            "$set": {
                "scan_status": "scanning",
                "lease_expires_at": lease_iso,
                "next_retry_at": None,
                "last_scan_request_id": req_id,
                "updated_at": now_iso,
            },
            "$inc": {"attempt_count": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def _fail_or_retry_scan(
    db: AsyncIOMotorDatabase,
    claimed_doc: dict,
    *,
    reason_code: str,
    retryable: bool,
) -> dict:
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    attempts = int(claimed_doc.get("attempt_count") or 1)
    max_retries = max(1, int(settings.ATTACHMENT_SCAN_MAX_RETRIES))
    att_id = str(claimed_doc.get("id") or claimed_doc.get("_id"))

    if not retryable or attempts >= max_retries:
        final_status = "failed"
        next_retry = None
    else:
        final_status = "pending_scan"
        next_retry = compute_backoff_retry_iso(attempts, now=now)

    updated = await db.support_attachments.find_one_and_update(
        {"_id": claimed_doc["_id"], "scan_status": "scanning"},
        {
            "$set": {
                "scan_status": final_status,
                "scan_reason_code": reason_code,
                "lease_expires_at": None,
                "next_retry_at": next_retry,
                "updated_at": now_iso,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated:
        await sync_attachment_state_to_thread(db, att_id, updated, broadcast=True)
        return updated
    return claimed_doc


async def process_claimed_attachment(
    db: AsyncIOMotorDatabase,
    claimed_doc: dict,
    scanner_client: Optional[UnixSocketScannerClient] = None,
) -> dict:
    """
    Executes O(1) validation + Unix socket request to trusted host worker + independent
    read-only `clean/` verification for an already-claimed `scanning` attachment.

    Permission boundary:
    - FastAPI (`ubuntu`) owns only `quarantine/` (`0700`) and reads `clean/` (`0750 root:ubuntu`).
    - FastAPI NEVER writes to `tmp/` or `blocked/` and NEVER unlinks from `clean/`.
    - Even if `quarantine/{id}` is already missing (crash after worker promotion/receipt),
      delegates to the trusted worker using persisted SHA-256/size so recovery succeeds cleanly.
    """
    att_id = str(claimed_doc.get("id") or claimed_doc.get("_id"))
    now_iso = datetime.now(timezone.utc).isoformat()
    client = scanner_client or UnixSocketScannerClient()

    try:
        uid = validate_uuid4_attachment_id(att_id)
    except ValueError:
        return await _fail_or_retry_scan(db, claimed_doc, reason_code="INVALID_ATTACHMENT_ID", retryable=False)

    dirs = get_attachment_dirs(ensure_exists=True)
    quarantine_path = safe_attachment_path(dirs.quarantine, uid)
    clean_path = safe_attachment_path(dirs.clean, uid)

    original_filename = claimed_doc.get("original_filename") or claimed_doc.get("filename")
    stored_sha = str(claimed_doc.get("sha256") or "").strip().lower()
    stored_size = int(claimed_doc.get("size_bytes") or claimed_doc.get("size") or 0)
    detected_mime = str(claimed_doc.get("detected_mime") or claimed_doc.get("content_type") or "application/octet-stream")

    q_err = check_path_is_regular_file(str(quarantine_path))
    if q_err is None:
        # Run fast O(1) header/extension/regular-file check before calling worker
        val_res = validate_attachment_file(str(quarantine_path), original_filename)
        if not val_res.passed:
            # Remove unsafe quarantine file inside ubuntu-owned quarantine/ without touching blocked/
            try:
                quarantine_path.unlink(missing_ok=True)
                fsync_directory(dirs.quarantine)
            except OSError:
                pass
            updated = await db.support_attachments.find_one_and_update(
                {"_id": claimed_doc["_id"], "scan_status": "scanning"},
                {
                    "$set": {
                        "scan_status": "blocked",
                        "scan_reason_code": val_res.reason_code or "BLOCKED_VALIDATION_FAILED",
                        "detected_mime": val_res.detected_mime,
                        "sha256": val_res.sha256,
                        "size_bytes": val_res.size_bytes,
                        "size": val_res.size_bytes,
                        "storage_path": None,
                        "lease_expires_at": None,
                        "next_retry_at": None,
                        "scanned_at": now_iso,
                        "updated_at": now_iso,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                await sync_attachment_state_to_thread(db, uid, updated, broadcast=True)
                return updated
            return claimed_doc

        detected_mime = val_res.detected_mime
        expected_sha = stored_sha if len(stored_sha) == 64 else val_res.sha256
        expected_size = stored_size if stored_size > 0 else val_res.size_bytes
    else:
        # Quarantine missing: could be crash recovery after worker promoted clean/{id} or blocked/{id}.
        # Delegate to worker if authoritative SHA-256 and size exist on the DB record.
        if len(stored_sha) != 64 or stored_size <= 0:
            return await _fail_or_retry_scan(db, claimed_doc, reason_code="QUARANTINE_FILE_MISSING", retryable=False)
        expected_sha = stored_sha
        expected_size = stored_size

    # Invoke isolated ClamAV scanner worker over local Unix-domain socket
    scan_res: ScannerScanResult = await client.scan_attachment(
        attachment_id=uid,
        expected_sha256=expected_sha,
        expected_size_bytes=expected_size,
    )

    if scan_res.verdict == "clean":
        # Independently verify clean/{attachment_id} read-only via single O_NOFOLLOW + fstat open
        try:
            disk_sha, disk_size = compute_file_sha256_and_size(clean_path)
        except PermissionError:
            logger.error(f"[SCAN ORCHESTRATOR] Permission denied reading clean/{uid}; failing closed.")
            return await _fail_or_retry_scan(db, claimed_doc, reason_code="CLEAN_ARTIFACT_PERMISSION_DENIED", retryable=True)
        except FileNotFoundError:
            logger.warning(f"[SCAN ORCHESTRATOR] Scanner returned clean for {uid}, but clean/{uid} was not found.")
            return await _fail_or_retry_scan(db, claimed_doc, reason_code="CLEAN_ARTIFACT_MISSING", retryable=False)
        except OSError as exc:
            logger.error(f"[SCAN ORCHESTRATOR] Error reading clean/{uid}: {exc}")
            return await _fail_or_retry_scan(db, claimed_doc, reason_code="CLEAN_ARTIFACT_UNREADABLE", retryable=False)

        if disk_sha != expected_sha or disk_size != expected_size:
            # Verified disk corruption of clean artifact -> fail closed in MongoDB as blocked (never unlink clean/)
            logger.error(f"[SCAN ORCHESTRATOR] Clean artifact hash/size mismatch for {uid}; blocking fail-closed.")
            done_iso = datetime.now(timezone.utc).isoformat()
            updated = await db.support_attachments.find_one_and_update(
                {"_id": claimed_doc["_id"], "scan_status": "scanning"},
                {
                    "$set": {
                        "scan_status": "blocked",
                        "scan_reason_code": "CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                        "detected_mime": detected_mime,
                        "sha256": disk_sha,
                        "size_bytes": disk_size,
                        "size": disk_size,
                        "storage_path": None,
                        "lease_expires_at": None,
                        "next_retry_at": None,
                        "scanned_at": done_iso,
                        "updated_at": done_iso,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                await sync_attachment_state_to_thread(db, uid, updated, broadcast=True)
                return updated
            return claimed_doc

        # Safe idempotent cleanup ONLY inside ubuntu-owned quarantine/ if leftover
        if quarantine_path.exists():
            try:
                quarantine_path.unlink(missing_ok=True)
                fsync_directory(dirs.quarantine)
            except OSError:
                pass

        done_iso = datetime.now(timezone.utc).isoformat()
        updated = await db.support_attachments.find_one_and_update(
            {"_id": claimed_doc["_id"], "scan_status": "scanning"},
            {
                "$set": {
                    "scan_status": "clean",
                    "scan_reason_code": "SCAN_CLEAN",
                    "scanner_image": scan_res.scanner_image_digest,
                    "scanner_image_digest": scan_res.scanner_image_digest,
                    "detected_mime": detected_mime,
                    "content_type": detected_mime,
                    "sha256": disk_sha,
                    "size_bytes": disk_size,
                    "size": disk_size,
                    "storage_path": str(clean_path),
                    "lease_expires_at": None,
                    "next_retry_at": None,
                    "scanned_at": done_iso,
                    "updated_at": done_iso,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated:
            await sync_attachment_state_to_thread(db, uid, updated, broadcast=True)
            return updated
        return claimed_doc

    if scan_res.verdict == "blocked":
        # Worker already placed artifact into blocked/ (0600 root:root) and persisted receipt.
        done_iso = datetime.now(timezone.utc).isoformat()
        updated = await db.support_attachments.find_one_and_update(
            {"_id": claimed_doc["_id"], "scan_status": "scanning"},
            {
                "$set": {
                    "scan_status": "blocked",
                    "scan_reason_code": scan_res.reason_code or "MALWARE_DETECTED",
                    "malware_signature": scan_res.malware_signature,
                    "scanner_image": scan_res.scanner_image_digest,
                    "scanner_image_digest": scan_res.scanner_image_digest,
                    "detected_mime": detected_mime,
                    "sha256": scan_res.verified_sha256 or expected_sha,
                    "size_bytes": scan_res.verified_size_bytes or expected_size,
                    "size": scan_res.verified_size_bytes or expected_size,
                    "storage_path": None,
                    "lease_expires_at": None,
                    "next_retry_at": None,
                    "scanned_at": done_iso,
                    "updated_at": done_iso,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated:
            await sync_attachment_state_to_thread(db, uid, updated, broadcast=True)
            return updated
        return claimed_doc

    # Fail closed on transient / malformed / mismatched scanner errors WITHOUT deleting quarantine/ or clean/
    return await _fail_or_retry_scan(
        db,
        claimed_doc,
        reason_code=scan_res.reason_code or "SCANNER_ERROR",
        retryable=scan_res.retryable,
    )


async def scan_attachment_once(
    db: AsyncIOMotorDatabase,
    attachment_id: str,
    scanner_client: Optional[UnixSocketScannerClient] = None,
) -> Optional[dict]:
    """Claims a specific `pending_scan` attachment and runs one scan attempt."""
    claimed = await claim_specific_attachment_for_scan(db, attachment_id)
    if not claimed:
        return None
    return await process_claimed_attachment(db, claimed, scanner_client=scanner_client)


async def run_orchestrator_cycle(
    db: AsyncIOMotorDatabase,
    scanner_client: Optional[UnixSocketScannerClient] = None,
    batch_limit: int = 10,
) -> int:
    """Reclaims expired leases and processes queued `pending_scan` attachments."""
    await reclaim_expired_scan_leases(db)
    processed = 0
    for _ in range(batch_limit):
        claimed = await claim_next_pending_scan(db)
        if not claimed:
            break
        await process_claimed_attachment(db, claimed, scanner_client=scanner_client)
        processed += 1
    return processed


async def _orchestrator_loop():
    global _scan_trigger_event
    _scan_trigger_event = asyncio.Event()
    poll_interval = max(0.5, float(settings.ATTACHMENT_SCAN_POLL_INTERVAL_SECONDS))

    while True:
        try:
            db = get_database()
            await run_orchestrator_cycle(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[SCAN ORCHESTRATOR] Loop error: {exc}")

        try:
            await asyncio.wait_for(_scan_trigger_event.wait(), timeout=poll_interval)
        except asyncio.TimeoutError:
            pass
        finally:
            if _scan_trigger_event is not None:
                _scan_trigger_event.clear()


def start_attachment_scan_orchestrator() -> None:
    global _orchestrator_task
    if not settings.ATTACHMENT_SCANNER_ENABLED:
        logger.info("[SCAN ORCHESTRATOR] Disabled via ATTACHMENT_SCANNER_ENABLED=false")
        return
    if _orchestrator_task is None or _orchestrator_task.done():
        _orchestrator_task = asyncio.create_task(_orchestrator_loop())
        logger.info("[SCAN ORCHESTRATOR] Started background attachment scan worker.")


async def stop_attachment_scan_orchestrator() -> None:
    global _orchestrator_task
    if _orchestrator_task is not None and not _orchestrator_task.done():
        _orchestrator_task.cancel()
        try:
            await _orchestrator_task
        except asyncio.CancelledError:
            pass
    _orchestrator_task = None
