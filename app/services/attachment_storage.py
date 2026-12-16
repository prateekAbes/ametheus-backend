import asyncio
import hashlib
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterable, Callable, Dict, Iterable, Optional, Union
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from app.services.attachment_validator import (
    AttachmentValidationResult,
    validate_attachment_file,
)

_UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_INGESTION_LOCKS: dict[str, asyncio.Lock] = {}

VERIFICATION_MARKER_VALUE = "AMETHEUS_PROD_VERIFY_V1"
ALLOWED_VERIFICATION_PURPOSES = frozenset({
    "clean_scan_verify",
    "clean_download_verify",
    "infected_reject_verify",
    "failure_retry_verify",
})


@dataclass(frozen=True)
class AttachmentStorageDirs:
    root: Path
    tmp: Path
    quarantine: Path
    clean: Path
    blocked: Path


def get_attachment_dirs(ensure_exists: bool = False) -> AttachmentStorageDirs:
    """
    Resolves attachment directory layout.
    NOTE: FastAPI (running unprivileged as `ubuntu`) ONLY writes into `quarantine/` and
    reads `clean/` (`root:ubuntu 0750`). It never creates or modifies `tmp/`, `clean/`, or
    `blocked/` (`root:root 0700`) in production.
    """
    root = Path(settings.ATTACHMENT_STORAGE_ROOT)
    tmp = Path(settings.ATTACHMENT_TMP_DIR) if settings.ATTACHMENT_TMP_DIR else root / "tmp"
    quarantine = Path(settings.ATTACHMENT_QUARANTINE_DIR) if settings.ATTACHMENT_QUARANTINE_DIR else root / "quarantine"
    clean = Path(settings.ATTACHMENT_CLEAN_DIR) if settings.ATTACHMENT_CLEAN_DIR else root / "clean"
    blocked = Path(settings.ATTACHMENT_BLOCKED_DIR) if settings.ATTACHMENT_BLOCKED_DIR else root / "blocked"

    if ensure_exists:
        quarantine.mkdir(parents=True, exist_ok=True)
    return AttachmentStorageDirs(root=root, tmp=tmp, quarantine=quarantine, clean=clean, blocked=blocked)


def validate_uuid4_attachment_id(attachment_id: str) -> str:
    """Strictly verifies that `attachment_id` is a lowercase UUIDv4 string."""
    clean = str(attachment_id or "").strip().lower()
    if not _UUID4_RE.match(clean):
        raise ValueError("Invalid attachment identifier format.")
    parsed = uuid.UUID(clean, version=4)
    return str(parsed)


def safe_attachment_path(directory: Path, attachment_id: str) -> Path:
    """Resolves `{directory}/{uuid4}` safely without ever using user-supplied filenames."""
    uid = validate_uuid4_attachment_id(attachment_id)
    target = (directory / uid).resolve()
    base = directory.resolve()
    if target.parent != base:
        raise ValueError("Resolved attachment path escapes storage root.")
    return target


def sanitize_display_filename(raw_filename: Optional[str]) -> str:
    """Creates a display-only sanitized filename preserving readability without path semantics."""
    name = str(raw_filename or "").replace("\x00", "").replace("\r", "").replace("\n", "")
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    if "\\" in name:
        name = name.rsplit("\\", 1)[-1]
    cleaned = re.sub(r"[^a-zA-Z0-9._\-\s]", "_", name).strip().strip(".")
    if not cleaned:
        return "attachment"
    return cleaned[:160]


def open_verified_regular_file(file_path: Path) -> tuple[int, str, int]:
    """
    Opens `file_path` ONCE using O_RDONLY | O_NOFOLLOW | O_CLOEXEC, verifies via fstat() that the
    open file descriptor refers to a regular file, computes SHA-256 and exact byte length from
    that descriptor, rewinds offset to 0, and returns `(fd, sha256_hex, size_bytes)`.
    Caller is responsible for closing `fd`.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(str(file_path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileNotFoundError("Target file descriptor is not a regular file.")
        if int(st.st_nlink) != 1:
            raise PermissionError(f"Refusing hard-linked regular file (st_nlink={st.st_nlink}).")
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
        os.lseek(fd, 0, os.SEEK_SET)
        return fd, hasher.hexdigest(), total
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def compute_file_sha256_and_size(file_path: Path) -> tuple[str, int]:
    """Computes exact SHA-256 and byte length directly from an O_NOFOLLOW + fstat verified FD."""
    fd, sha256_hex, total = open_verified_regular_file(file_path)
    try:
        return sha256_hex, total
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def fsync_directory(dir_path: Path) -> None:
    """Flushes directory metadata updates to disk on POSIX hosts (no-op on Windows)."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def move_attachment_atomic(src_path: Path, dest_path: Path) -> None:
    """Atomically renames a staged file inside the caller's writable directory."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src_path, dest_path)
    fsync_directory(dest_path.parent)


async def sync_attachment_state_to_thread(
    db: AsyncIOMotorDatabase,
    attachment_id: str,
    att_doc: Dict,
    broadcast: bool = True,
) -> None:
    """
    Propagates authoritative attachment scan status back into linked support_messages and
    support_tickets, and broadcasts real-time updates to open frontend threads.
    """
    state_patch = {
        "scan_status": att_doc.get("scan_status", "pending_scan"),
        "scan_reason_code": att_doc.get("scan_reason_code"),
        "detected_mime": att_doc.get("detected_mime"),
        "sha256": att_doc.get("sha256"),
        "size_bytes": int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        "scanned_at": att_doc.get("scanned_at"),
        "updated_at": att_doc.get("updated_at") or datetime.now(timezone.utc).isoformat(),
    }
    if att_doc.get("detected_mime") and att_doc.get("scan_status") == "clean":
        state_patch["content_type"] = att_doc["detected_mime"]

    affected_tids: set[str] = set()
    if att_doc.get("ticket_id"):
        affected_tids.add(str(att_doc["ticket_id"]))

    async for msg_doc in db.support_messages.find({"attachments.id": attachment_id}, {"_id": 1, "ticket_id": 1, "attachments": 1}):
        updated_atts = []
        for a in msg_doc.get("attachments", []):
            if isinstance(a, dict) and str(a.get("id")) == attachment_id:
                updated_atts.append({**a, **state_patch})
            else:
                updated_atts.append(a)
        await db.support_messages.update_one(
            {"_id": msg_doc["_id"]},
            {"$set": {"attachments": updated_atts}},
        )
        if msg_doc.get("ticket_id"):
            affected_tids.add(str(msg_doc["ticket_id"]))

    async for t_doc in db.support_tickets.find({"messages.attachments.id": attachment_id}, {"_id": 1, "ticket_id": 1, "messages": 1}):
        new_msgs = []
        for m in t_doc.get("messages", []):
            if isinstance(m, dict) and isinstance(m.get("attachments"), list):
                new_atts = []
                for a in m["attachments"]:
                    if isinstance(a, dict) and str(a.get("id")) == attachment_id:
                        new_atts.append({**a, **state_patch})
                    else:
                        new_atts.append(a)
                new_msgs.append({**m, "attachments": new_atts})
            else:
                new_msgs.append(m)
        await db.support_tickets.update_one(
            {"_id": t_doc["_id"]},
            {"$set": {"messages": new_msgs}},
        )
        if t_doc.get("ticket_id"):
            affected_tids.add(str(t_doc["ticket_id"]))

    if broadcast and affected_tids:
        try:
            from app.core.ws import ws_manager
            for tid in affected_tids:
                await ws_manager.broadcast({
                    "type": "SUPPORT_TICKET_UPDATED",
                    "ticket_id": tid,
                    "attachment_id": attachment_id,
                    "scan_status": state_patch["scan_status"],
                    "updated_at": state_patch["updated_at"],
                })
        except Exception:
            pass


async def _find_existing_idempotent_attachment(
    db: AsyncIOMotorDatabase,
    *,
    dedup_key: Optional[str],
    resend_email_id: Optional[str],
    resend_attachment_id: Optional[str],
) -> Optional[dict]:
    if dedup_key:
        existing = await db.support_attachments.find_one({"dedup_key": dedup_key})
        if existing:
            return existing
    if resend_email_id and resend_attachment_id:
        existing = await db.support_attachments.find_one({
            "resend_email_id": resend_email_id,
            "resend_attachment_id": resend_attachment_id,
        })
        if existing:
            return existing
    return None


async def ingest_attachment_bytes_to_quarantine(
    db: AsyncIOMotorDatabase,
    *,
    raw_bytes_or_chunks: Union[bytes, Iterable[bytes], AsyncIterable[bytes]],
    original_filename: Optional[str],
    declared_content_type: Optional[str] = None,
    uploaded_by: Optional[str] = None,
    ticket_id: Optional[str] = None,
    message_id: Optional[str] = None,
    resend_email_id: Optional[str] = None,
    resend_attachment_id: Optional[str] = None,
    dedup_key: Optional[str] = None,
    validate_immediately: bool = True,
) -> dict:
    """
    Stages incoming untrusted bytes strictly inside FastAPI-owned `quarantine/.staging-{uuid4}.part`
    (never touching root-owned `tmp/` or `blocked/`), computes SHA-256 and enforces max size
    during streaming, runs O(1)-memory validation before promotion to `quarantine/{uuid4}`,
    and creates an idempotent `support_attachments` record.

    - Valid files atomically move `.staging-{uuid4}.part` -> `quarantine/{uuid4}` (`pending_scan`).
    - Pre-scan blocked/oversized files never touch `blocked/` from FastAPI (`ubuntu`): the
      `.staging-{uuid4}.part` file is unlinked and MongoDB records `scan_status="blocked"`.
    """
    lock_id = dedup_key or (
        f"resend:{resend_email_id}:{resend_attachment_id}"
        if (resend_email_id and resend_attachment_id)
        else None
    )
    if lock_id:
        lock = _INGESTION_LOCKS.setdefault(lock_id, asyncio.Lock())
        async with lock:
            return await _ingest_attachment_bytes_unlocked(
                db,
                raw_bytes_or_chunks=raw_bytes_or_chunks,
                original_filename=original_filename,
                declared_content_type=declared_content_type,
                uploaded_by=uploaded_by,
                ticket_id=ticket_id,
                message_id=message_id,
                resend_email_id=resend_email_id,
                resend_attachment_id=resend_attachment_id,
                dedup_key=dedup_key,
                validate_immediately=validate_immediately,
            )
    return await _ingest_attachment_bytes_unlocked(
        db,
        raw_bytes_or_chunks=raw_bytes_or_chunks,
        original_filename=original_filename,
        declared_content_type=declared_content_type,
        uploaded_by=uploaded_by,
        ticket_id=ticket_id,
        message_id=message_id,
        resend_email_id=resend_email_id,
        resend_attachment_id=resend_attachment_id,
        dedup_key=dedup_key,
        validate_immediately=validate_immediately,
    )


async def _ingest_attachment_bytes_unlocked(
    db: AsyncIOMotorDatabase,
    *,
    raw_bytes_or_chunks: Union[bytes, Iterable[bytes], AsyncIterable[bytes]],
    original_filename: Optional[str],
    declared_content_type: Optional[str] = None,
    uploaded_by: Optional[str] = None,
    ticket_id: Optional[str] = None,
    message_id: Optional[str] = None,
    resend_email_id: Optional[str] = None,
    resend_attachment_id: Optional[str] = None,
    dedup_key: Optional[str] = None,
    validate_immediately: bool = True,
) -> dict:
    existing = await _find_existing_idempotent_attachment(
        db,
        dedup_key=dedup_key,
        resend_email_id=resend_email_id,
        resend_attachment_id=resend_attachment_id,
    )
    if existing:
        return existing

    dirs = get_attachment_dirs(ensure_exists=True)
    attachment_id = str(uuid.uuid4())
    display_name = sanitize_display_filename(original_filename)
    # Hidden staging file lives inside ubuntu-owned quarantine/ so rename(2) stays atomic
    # and root-owned tmp/ (`root:root 0700`) is never touched by FastAPI (`ubuntu`).
    staging_path = dirs.quarantine / f".staging-{attachment_id}.part"
    quarantine_path = safe_attachment_path(dirs.quarantine, attachment_id)
    max_bytes = int(settings.ATTACHMENT_MAX_SIZE_BYTES)
    now_iso = datetime.now(timezone.utc).isoformat()

    hasher = hashlib.sha256()
    size_bytes = 0
    oversized = False

    try:
        fd = os.open(str(staging_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "wb") as fp:
            if isinstance(raw_bytes_or_chunks, (bytes, bytearray)):
                mv = memoryview(raw_bytes_or_chunks)
                offset = 0
                while offset < len(mv):
                    chunk = bytes(mv[offset : offset + 65536])
                    offset += len(chunk)
                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        oversized = True
                        break
                    hasher.update(chunk)
                    fp.write(chunk)
            elif hasattr(raw_bytes_or_chunks, "__aiter__"):
                async for chunk in raw_bytes_or_chunks:
                    if not chunk:
                        continue
                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        oversized = True
                        break
                    hasher.update(chunk)
                    fp.write(chunk)
            else:
                for chunk in raw_bytes_or_chunks:
                    if not chunk:
                        continue
                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        oversized = True
                        break
                    hasher.update(chunk)
                    fp.write(chunk)
            fp.flush()
            os.fsync(fp.fileno())

        if oversized:
            try:
                staging_path.unlink(missing_ok=True)
            except OSError:
                pass
            doc = {
                "_id": attachment_id,
                "id": attachment_id,
                "filename": display_name,
                "original_filename": str(original_filename or display_name)[:255],
                "content_type": "application/octet-stream",
                "detected_mime": "application/octet-stream",
                "size": size_bytes,
                "size_bytes": size_bytes,
                "sha256": None,
                "url": f"/api/v1/support/attachments/{attachment_id}",
                "storage_path": None,
                "scan_status": "blocked",
                "scan_reason_code": "BLOCKED_MAX_SIZE_EXCEEDED",
                "malware_signature": None,
                "attempt_count": 0,
                "lease_expires_at": None,
                "next_retry_at": None,
                "scanned_at": now_iso,
                "uploaded_by": uploaded_by,
                "ticket_id": ticket_id,
                "message_id": message_id,
                "resend_email_id": resend_email_id,
                "resend_attachment_id": resend_attachment_id,
                "dedup_key": dedup_key,
                "is_verification_test": False,
                "verification_marker": None,
                "verification_purpose": None,
                "verification_created_by": None,
                "verification_nonce": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            await db.support_attachments.insert_one(doc)
            return doc

        sha256_hex = hasher.hexdigest()
        scan_status = "pending_scan"
        scan_reason_code: Optional[str] = None
        detected_mime: Optional[str] = None
        storage_path: Optional[str] = str(quarantine_path)
        scanned_at: Optional[str] = None

        if validate_immediately:
            val_res: AttachmentValidationResult = validate_attachment_file(
                str(staging_path),
                original_filename,
                max_size_bytes=max_bytes,
            )
            detected_mime = val_res.detected_mime
            sha256_hex = val_res.sha256 or sha256_hex
            size_bytes = val_res.size_bytes
            if not val_res.passed:
                try:
                    staging_path.unlink(missing_ok=True)
                except OSError:
                    pass
                storage_path = None
                scan_status = "blocked"
                scan_reason_code = val_res.reason_code or "BLOCKED_VALIDATION_FAILED"
                scanned_at = now_iso
            else:
                move_attachment_atomic(staging_path, quarantine_path)
        else:
            move_attachment_atomic(staging_path, quarantine_path)
    except Exception:
        try:
            staging_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    safe_declared_ctype = (declared_content_type or "application/octet-stream").split(";")[0].strip().lower()
    doc = {
        "_id": attachment_id,
        "id": attachment_id,
        "filename": display_name,
        "original_filename": str(original_filename or display_name)[:255],
        "content_type": detected_mime or safe_declared_ctype,
        "detected_mime": detected_mime,
        "size": size_bytes,
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "url": f"/api/v1/support/attachments/{attachment_id}",
        "storage_path": storage_path,
        "scan_status": scan_status,
        "scan_reason_code": scan_reason_code,
        "malware_signature": None,
        "attempt_count": 0,
        "lease_expires_at": None,
        "next_retry_at": None,
        "scanned_at": scanned_at,
        "uploaded_by": uploaded_by,
        "ticket_id": ticket_id,
        "message_id": message_id,
        "resend_email_id": resend_email_id,
        "resend_attachment_id": resend_attachment_id,
        "dedup_key": dedup_key,
        "is_verification_test": False,
        "verification_marker": None,
        "verification_purpose": None,
        "verification_created_by": None,
        "verification_nonce": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    await db.support_attachments.insert_one(doc)
    return doc


async def create_failed_attachment_placeholder(
    db: AsyncIOMotorDatabase,
    *,
    original_filename: Optional[str],
    declared_content_type: Optional[str],
    declared_size: int = 0,
    reason_code: str = "INGESTION_FETCH_FAILED",
    ticket_id: Optional[str] = None,
    message_id: Optional[str] = None,
    resend_email_id: Optional[str] = None,
    resend_attachment_id: Optional[str] = None,
    dedup_key: Optional[str] = None,
) -> dict:
    """
    Records a fail-closed placeholder (`pending_scan` or `failed`) when inbound bytes
    could not yet be retrieved, keeping thread visibility without allowing unsafe access.
    """
    existing = await _find_existing_idempotent_attachment(
        db,
        dedup_key=dedup_key,
        resend_email_id=resend_email_id,
        resend_attachment_id=resend_attachment_id,
    )
    if existing:
        return existing

    attachment_id = str(uuid.uuid4())
    display_name = sanitize_display_filename(original_filename)
    now_iso = datetime.now(timezone.utc).isoformat()
    doc = {
        "_id": attachment_id,
        "id": attachment_id,
        "filename": display_name,
        "original_filename": str(original_filename or display_name)[:255],
        "content_type": (declared_content_type or "application/octet-stream").split(";")[0].strip().lower(),
        "detected_mime": None,
        "size": max(0, int(declared_size or 0)),
        "size_bytes": max(0, int(declared_size or 0)),
        "sha256": None,
        "url": f"/api/v1/support/attachments/{attachment_id}",
        "storage_path": None,
        "scan_status": "failed" if reason_code.startswith("FAILED") or "FAILED" in reason_code else "pending_scan",
        "scan_reason_code": reason_code,
        "malware_signature": None,
        "attempt_count": 0,
        "lease_expires_at": None,
        "next_retry_at": None,
        "scanned_at": None,
        "uploaded_by": None,
        "ticket_id": ticket_id,
        "message_id": message_id,
        "resend_email_id": resend_email_id,
        "resend_attachment_id": resend_attachment_id,
        "dedup_key": dedup_key,
        "is_verification_test": False,
        "verification_marker": None,
        "verification_purpose": None,
        "verification_created_by": None,
        "verification_nonce": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    await db.support_attachments.insert_one(doc)
    return doc


def unlink_verified_quarantine_file(
    quarantine_dir: Path,
    attachment_id: str,
    *,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> str:
    """
    Safely remove ONLY `quarantine/{uuid4}` owned by the FastAPI service (`ubuntu`).
    Never operates on `clean/`, `blocked/`, or `tmp/`.
    Rejects symlinks, special files (FIFO/socket/device/dir), wrong directory, or wrong UID.
    Verifies `(st_dev, st_ino)` matches `fstat` immediately prior to `unlinkat`.
    """
    import errno

    uid = validate_uuid4_attachment_id(attachment_id)
    if not os.path.lexists(str(quarantine_dir)):
        return "absent"

    q_lstat = os.lstat(str(quarantine_dir))
    if stat.S_ISLNK(q_lstat.st_mode) or not stat.S_ISDIR(q_lstat.st_mode):
        raise PermissionError("Quarantine directory must be a real non-symlink directory.")

    target = (quarantine_dir / uid).resolve()
    base = quarantine_dir.resolve()
    if target.parent != base:
        raise ValueError("Resolved quarantine path escapes quarantine directory.")

    eff_uid = expected_uid
    if eff_uid is None and os.name != "nt" and hasattr(os, "geteuid"):
        eff_uid = os.geteuid()

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    ro_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )

    dir_fd: Optional[int] = None
    if os.name != "nt" and os.open in os.supports_dir_fd:
        dir_fd = os.open(str(quarantine_dir), dir_flags)

    try:
        try:
            if dir_fd is not None:
                fd = os.open(uid, ro_flags, dir_fd=dir_fd)
            else:
                fd = os.open(str(quarantine_dir / uid), ro_flags)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return "absent"
            if exc.errno == errno.ELOOP:
                raise PermissionError(f"Refusing symlink in quarantine/{uid}") from exc
            raise PermissionError(f"Cannot safely open quarantine/{uid}: {exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError(f"Refusing non-regular file in quarantine/{uid}")
            if int(st.st_nlink) != 1:
                raise PermissionError(
                    f"Refusing hard-linked file in quarantine/{uid} (st_nlink={st.st_nlink})"
                )
            if eff_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
                actual_uid = stat_uid_override_fn(st) if stat_uid_override_fn else int(st.st_uid)
                if int(actual_uid) != int(eff_uid):
                    raise PermissionError(
                        f"Quarantine file owner UID {actual_uid} != expected UID {eff_uid}"
                    )
            expected_dev_ino = (int(st.st_dev), int(st.st_ino))
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        if dir_fd is not None and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd:
            st_now = os.stat(uid, dir_fd=dir_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(st_now.st_mode)
                or int(st_now.st_nlink) != 1
                or (int(st_now.st_dev), int(st_now.st_ino)) != expected_dev_ino
            ):
                raise PermissionError(f"Inode/type mismatch prior to unlink in quarantine/{uid}")
            os.unlink(uid, dir_fd=dir_fd)
        else:
            st_now = os.lstat(str(quarantine_dir / uid))
            if (
                not stat.S_ISREG(st_now.st_mode)
                or int(st_now.st_nlink) != 1
                or (int(st_now.st_dev), int(st_now.st_ino)) != expected_dev_ino
            ):
                raise PermissionError(f"Inode/type mismatch prior to unlink in quarantine/{uid}")
            (quarantine_dir / uid).unlink(missing_ok=True)
        fsync_directory(quarantine_dir)
        return "deleted"
    finally:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass
