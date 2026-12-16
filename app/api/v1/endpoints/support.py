import asyncio
import base64
import os
import re
import secrets
from datetime import datetime, timezone
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from app.api.deps import get_db, get_current_user, get_current_user_optional, require_organizer, require_super_admin
from app.services.attachment_storage import (
    ALLOWED_VERIFICATION_PURPOSES,
)
from app.services.test_attachment_cleanup import (
    TestAttachmentCleanupError,
    cleanup_verification_attachment,
    create_authorized_verification_attachment,
)
from app.core.ws import ws_manager
from app.services.attachment_storage import (
    get_attachment_dirs,
    ingest_attachment_bytes_to_quarantine,
    open_verified_regular_file,
    safe_attachment_path,
    sanitize_display_filename,
    validate_uuid4_attachment_id,
)
from app.services.attachment_scan_orchestrator import trigger_scan_worker
from app.models.user import User
from app.models.support import (
    SupportAttachment,
    SupportTicket,
    SupportMessage,
    SupportLogEntry,
    generate_ticket_id,
)
from app.schemas.support import (
    SupportAttachmentInput,
    SupportAttachmentResponse,
    SupportTicketCreateRequest,
    SupportTicketUpdateRequest,
    SupportTicketReplyRequest,
    SupportTicketUserReplyRequest,
    SupportTicketResponse,
    SupportTicketPublicResponse,
    SupportTicketListResponse,
    SupportLogResponse,
    SupportSettingsResponse,
    SupportSettingsUpdateRequest,
    SupportEmailRetryRequest,
    SupportEmailStatus,
)
from app.services.email_service import (
    send_ticket_confirmation_email,
    send_admin_ticket_notification_email,
    format_friendly_ticket_status,
)
from app.services.audit import record_audit_log
from app.core.config import settings
from app.schemas.archive import (
    ArchiveFilterRequest,
    ArchivePreviewResponse,
    ArchiveExecutionResponse,
    UnarchiveResponse,
)
from app.services.archive_service import (
    preview_archive,
    execute_archive,
    archive_single_record,
    unarchive_record,
)

router = APIRouter()

VALID_STATUSES = {
    "NEW",
    "OPEN",
    "WAITING_FOR_USER",
    "WAITING_FOR_ADMIN",
    "UNREAD",
    "IN_PROGRESS",
    "ON_HOLD",
    "RESOLVED",
    "CLOSED",
    "ARCHIVED",
}
VALID_CATEGORIES = {
    "PAYMENT",
    "WALLET",
    "TOURNAMENT",
    "REGISTRATION",
    "TEAM",
    "MATCH",
    "ACCOUNT",
    "TECHNICAL_ISSUE",
    "GAME_ISSUE",
    "OTHER",
}


from app.services.email_config_service import get_support_email

async def _get_configured_support_email(db: AsyncIOMotorDatabase) -> str:
    """Returns the platform-configured support destination email for admin alerts."""
    return getattr(settings, "SUPPORT_ADMIN_EMAIL", None) or "support@tenetadmissions.com"


def _clean_message_dict(m: dict, ticket_id: str) -> dict:
    msg = dict(m)
    msg["id"] = str(msg.get("id") or msg.get("_id") or f"msg_{datetime.now(timezone.utc).timestamp()}")
    msg["ticket_id"] = str(msg.get("ticket_id") or ticket_id)
    msg["sender_name"] = str(msg.get("sender_name") or "User")
    msg["message"] = str(msg.get("message") or msg.get("body_text") or "")
    role = str(msg.get("sender_role") or "USER").upper()
    if role not in ("USER", "ADMIN", "SYSTEM"):
        role = "USER"
    msg["sender_role"] = role
    mtype = str(msg.get("message_type") or role).upper()
    if mtype not in ("USER", "ADMIN", "SYSTEM"):
        mtype = role
    msg["message_type"] = mtype
    msg["direction"] = str(msg.get("direction") or ("outbound" if role in ("ADMIN", "SYSTEM") else "inbound"))
    msg["created_at"] = str(msg.get("created_at") or datetime.now(timezone.utc).isoformat())
    raw_attachments = msg.get("attachments", [])
    clean_attachments = []
    if isinstance(raw_attachments, list):
        for att in raw_attachments:
            if isinstance(att, dict):
                att_id = str(att.get("id") or "att_1")
                size_bytes = int(att.get("size_bytes") or att.get("size") or 0)
                detected_mime = att.get("detected_mime")
                clean_attachments.append({
                    "id": att_id,
                    "filename": str(att.get("filename") or "attachment"),
                    "original_filename": att.get("original_filename") or str(att.get("filename") or "attachment"),
                    "content_type": str(detected_mime or att.get("content_type") or att.get("contentType") or "application/octet-stream"),
                    "detected_mime": detected_mime,
                    "size": size_bytes,
                    "size_bytes": size_bytes,
                    "sha256": att.get("sha256"),
                    "url": att.get("url") or f"/api/v1/support/attachments/{att_id}",
                    "scan_status": str(att.get("scan_status") or "pending_scan"),
                    "scan_reason_code": att.get("scan_reason_code"),
                    "scanned_at": att.get("scanned_at"),
                    "updated_at": att.get("updated_at"),
                })
    msg["attachments"] = clean_attachments
    return msg


def _clean_ticket_doc(doc: dict) -> dict:
    item = dict(doc)
    item["id"] = str(item.get("_id", item.get("id", "")))
    if "_id" in item:
        item["_id"] = str(item["_id"])
    if not item.get("ticket_id"):
        item["ticket_id"] = item["id"]
    raw_archived = item.get("is_archived")
    raw_status = str(item.get("status", "OPEN")).strip().upper().replace(" ", "_")
    is_arch = bool(
        raw_archived is True
        or str(raw_archived).strip().lower() in ("true", "1")
        or raw_status == "ARCHIVED"
    )
    item["is_archived"] = is_arch
    now_iso = datetime.now(timezone.utc).isoformat()
    def _to_opt_iso(val) -> Optional[str]:
        if val is None or val == "":
            return None
        return val.isoformat() if hasattr(val, "isoformat") else str(val)

    def _to_opt_str(val) -> Optional[str]:
        if val is None:
            return None
        return str(val)

    item["name"] = str(item.get("name") or "Player")
    item["email"] = str(item.get("email") or "unknown@ametheus.games")
    item["user_id"] = _to_opt_str(item.get("user_id"))
    item["user_handle"] = _to_opt_str(item.get("user_handle"))
    item["category"] = str(item.get("category") or "OTHER")
    item["payment_type"] = _to_opt_str(item.get("payment_type"))
    item["description"] = str(item.get("description") if item.get("description") is not None else "")
    item["internal_notes"] = _to_opt_str(item.get("internal_notes"))
    item["email_status"] = str(item.get("email_status") or "PENDING")
    item["email_error"] = _to_opt_str(item.get("email_error"))
    item["user_email_status"] = _to_opt_str(item.get("user_email_status"))
    item["support_email_status"] = _to_opt_str(item.get("support_email_status"))
    item["archived_at"] = _to_opt_iso(item.get("archived_at"))
    item["archived_by"] = _to_opt_str(item.get("archived_by"))
    item["archive_reason"] = _to_opt_str(item.get("archive_reason"))
    item["resolved_at"] = _to_opt_iso(item.get("resolved_at"))
    item["has_new_reply"] = bool(item.get("has_new_reply", False))
    item["last_message_at"] = _to_opt_iso(item.get("last_message_at"))
    item["last_message_by"] = _to_opt_str(item.get("last_message_by"))

    raw_created = item.get("created_at")
    raw_updated = item.get("updated_at")
    item["created_at"] = raw_created.isoformat() if hasattr(raw_created, "isoformat") else str(raw_created or now_iso)
    item["updated_at"] = raw_updated.isoformat() if hasattr(raw_updated, "isoformat") else str(raw_updated or item["created_at"])

    raw_logs = item.get("logs") or []
    cleaned_logs = []
    tid_fallback = item.get("ticket_id") or item.get("id", "")
    for l_idx, log_entry in enumerate(raw_logs):
        if isinstance(log_entry, dict):
            cleaned_logs.append({
                "id": str(log_entry.get("id") or f"log_{l_idx}"),
                "ticket_id": str(log_entry.get("ticket_id") or tid_fallback),
                "action": str(log_entry.get("action") or "UPDATED"),
                "timestamp": _to_opt_iso(log_entry.get("timestamp")) or item["updated_at"],
                "actor": str(log_entry.get("actor") or "System"),
                "actor_role": str(log_entry.get("actor_role") or "SYSTEM"),
                "details": str(log_entry.get("details") or ""),
            })
    item["logs"] = cleaned_logs

    # Strict normalization to the standard support ticket statuses
    if raw_status in ("NEW", "UNREAD"):
        raw_status = "OPEN"
    elif raw_status == "ON_HOLD":
        raw_status = "IN_PROGRESS"
    elif raw_status not in ("OPEN", "IN_PROGRESS", "WAITING_FOR_USER", "WAITING_FOR_ADMIN", "RESOLVED", "CLOSED", "ARCHIVED"):
        # Prevent tournament/game statuses like REGISTRATION_OPEN from ever appearing
        raw_status = "OPEN"
    item["status"] = raw_status

    tid = item.get("ticket_id") or item.get("id", "")
    raw_msgs = item.get("messages", [])
    if not raw_msgs and item.get("description"):
        raw_msgs = [
            {
                "id": "msg_initial",
                "ticket_id": tid,
                "sender_id": item.get("user_id") or "user",
                "sender_name": item.get("name", "Contender"),
                "sender_role": "USER",
                "message_type": "USER",
                "direction": "inbound",
                "message": item.get("description", ""),
                "created_at": str(item.get("created_at") or datetime.now(timezone.utc).isoformat()),
                "attachments": [],
            }
        ]
    item["messages"] = [_clean_message_dict(m, tid) for m in raw_msgs]
    return item


def _archived_filter_clause(is_archived: bool) -> dict:
    """Builds a consistent MongoDB filter for archived vs active support tickets."""
    if is_archived:
        return {
            "$or": [
                {"is_archived": True},
                {"is_archived": "true"},
                {"is_archived": "True"},
                {"is_archived": 1},
                {"status": "ARCHIVED"},
            ]
        }
    return {
        "$and": [
            {"is_archived": {"$nin": [True, "true", "True", 1]}},
            {"status": {"$ne": "ARCHIVED"}},
        ]
    }


def _combine_and_clauses(clauses: List[dict]) -> dict:
    """Combines multiple MongoDB filter conditions without overwriting $or keys."""
    if not clauses:
        return {}
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


async def _hydrate_ticket_docs(db: AsyncIOMotorDatabase, docs: List[dict]) -> List[dict]:
    """
    Cleans ticket documents and merges any standalone messages (with attachments)
    from db.support_messages so conversation history is preserved in list and detail views.
    """
    if not docs:
        return []

    ticket_ids = []
    for d in docs:
        tid = d.get("ticket_id") or d.get("id") or (str(d["_id"]) if d.get("_id") is not None else None)
        if tid:
            ticket_ids.append(str(tid))

    msgs_by_tid: dict[str, List[dict]] = {}
    if ticket_ids:
        cursor = db.support_messages.find({"ticket_id": {"$in": ticket_ids}}).sort("created_at", 1)
        db_msgs = await cursor.to_list(length=2000)
        for m in db_msgs:
            m_tid = str(m.get("ticket_id") or "")
            if m_tid:
                msgs_by_tid.setdefault(m_tid, []).append(m)

    cleaned_list: List[dict] = []
    # Collect user_ids/emails lacking user_handle for batch lookup
    lookup_uids = {str(doc.get("user_id")) for doc in docs if doc.get("user_id") and not doc.get("user_handle")}
    lookup_emails = {str(doc.get("email")).strip().lower() for doc in docs if doc.get("email") and not doc.get("user_handle")}
    users_by_key: dict[str, str] = {}
    if lookup_uids or lookup_emails:
        u_or = []
        if lookup_uids:
            u_or.extend([{"_id": {"$in": list(lookup_uids)}}, {"id": {"$in": list(lookup_uids)}}, {"clerk_user_id": {"$in": list(lookup_uids)}}])
        if lookup_emails:
            u_or.append({"email": {"$in": list(lookup_emails)}})
        async for u in db.users.find({"$or": u_or}, {"_id": 1, "id": 1, "clerk_user_id": 1, "email": 1, "username": 1}):
            uname = u.get("username")
            if not uname:
                continue
            for k in (u.get("_id"), u.get("id"), u.get("clerk_user_id")):
                if k:
                    users_by_key[str(k)] = uname
            if u.get("email"):
                users_by_key[str(u["email"]).strip().lower()] = uname

    for doc in docs:
        cleaned = _clean_ticket_doc(doc)
        if not cleaned.get("user_handle"):
            uid_k = str(cleaned.get("user_id") or "")
            email_k = str(cleaned.get("email") or "").strip().lower()
            cleaned["user_handle"] = users_by_key.get(uid_k) or users_by_key.get(email_k) or None
        clean_tid = cleaned.get("ticket_id") or cleaned.get("id", "")
        standalone = msgs_by_tid.get(clean_tid, [])
        if standalone:
            existing_ids = {m["id"] for m in cleaned.get("messages", [])}
            for m in standalone:
                m_id = str(m.get("id") or m.get("_id") or "")
                if m_id and m_id not in existing_ids:
                    cleaned.setdefault("messages", []).append(_clean_message_dict(m, clean_tid))
                    existing_ids.add(m_id)
            cleaned["messages"].sort(key=lambda x: str(x.get("created_at", "")))
        cleaned_list.append(cleaned)
    await _overlay_authoritative_attachment_states(db, cleaned_list)
    return cleaned_list


async def _overlay_authoritative_attachment_states(db: AsyncIOMotorDatabase, cleaned_tickets: List[dict]) -> None:
    """Overlays live scan_status, verified MIME, SHA-256, and size metadata from support_attachments."""
    att_ids: list[str] = []
    for t in cleaned_tickets:
        for m in t.get("messages", []):
            for a in m.get("attachments", []):
                if isinstance(a, dict) and a.get("id"):
                    att_ids.append(str(a["id"]))
    if not att_ids:
        return

    live_map: dict[str, dict] = {}
    async for a_doc in db.support_attachments.find(
        {"_id": {"$in": list(set(att_ids))}},
        {"data": 0, "storage_path": 0, "malware_signature": 0},
    ):
        live_map[str(a_doc.get("id") or a_doc["_id"])] = a_doc

    for t in cleaned_tickets:
        for m in t.get("messages", []):
            for a in m.get("attachments", []):
                if not isinstance(a, dict):
                    continue
                aid = str(a.get("id") or "")
                live = live_map.get(aid)
                if not live:
                    continue
                a["scan_status"] = str(live.get("scan_status") or a.get("scan_status") or "pending_scan")
                a["scan_reason_code"] = live.get("scan_reason_code")
                a["detected_mime"] = live.get("detected_mime")
                a["sha256"] = live.get("sha256")
                sz = int(live.get("size_bytes") or live.get("size") or a.get("size") or 0)
                a["size"] = sz
                a["size_bytes"] = sz
                a["scanned_at"] = live.get("scanned_at")
                a["updated_at"] = live.get("updated_at")
                if live.get("detected_mime"):
                    a["content_type"] = live["detected_mime"]
                if live.get("filename"):
                    a["filename"] = live["filename"]
                if live.get("original_filename"):
                    a["original_filename"] = live["original_filename"]
                a["url"] = f"/api/v1/support/attachments/{aid}"


def _sanitize_attachment_filename(filename: Optional[str]) -> str:
    return sanitize_display_filename(filename)


async def _bind_ticket_attachments(
    db: AsyncIOMotorDatabase,
    attachments: Optional[List[SupportAttachmentInput]],
    ticket_id: str,
) -> List[SupportAttachment]:
    """
    Resolves submitted attachment IDs against authoritative db.support_attachments rows
    so clients can never spoof scan_status, MIME type, SHA-256, or size.
    """
    normalized: List[SupportAttachment] = []
    for att in attachments or []:
        att_id = str(att.id or "").strip()
        stored = await db.support_attachments.find_one(
            {"$or": [{"_id": att_id}, {"id": att_id}]},
            {"data": 0},
        )
        if stored:
            if stored.get("is_verification_test") or stored.get("verification_marker"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Verification test attachments cannot be attached to support tickets or messages.",
                )
            await db.support_attachments.update_one(
                {"_id": stored["_id"]},
                {"$set": {"ticket_id": ticket_id}},
            )
            normalized.append(
                SupportAttachment(
                    id=str(stored.get("id") or stored["_id"]),
                    filename=str(stored.get("filename") or _sanitize_attachment_filename(att.filename)),
                    original_filename=stored.get("original_filename"),
                    content_type=str(stored.get("detected_mime") or stored.get("content_type") or "application/octet-stream"),
                    detected_mime=stored.get("detected_mime"),
                    size=int(stored.get("size_bytes") or stored.get("size") or 0),
                    size_bytes=int(stored.get("size_bytes") or stored.get("size") or 0),
                    sha256=stored.get("sha256"),
                    url=f"/api/v1/support/attachments/{stored.get('id') or stored['_id']}",
                    scan_status=str(stored.get("scan_status") or "pending_scan"),
                    scan_reason_code=stored.get("scan_reason_code"),
                    scanned_at=stored.get("scanned_at"),
                    updated_at=stored.get("updated_at"),
                )
            )
        else:
            # Reject or fail-closed unregistered attachment references (never clean)
            normalized.append(
                SupportAttachment(
                    id=att_id or "missing",
                    filename=_sanitize_attachment_filename(att.filename),
                    content_type="application/octet-stream",
                    size=0,
                    size_bytes=0,
                    url=f"/api/v1/support/attachments/{att_id}",
                    scan_status="failed",
                    scan_reason_code="UNREGISTERED_ATTACHMENT",
                )
            )
    return normalized


async def _user_owns_ticket(doc: dict, current_user: User) -> bool:
    role_upper = str(getattr(current_user, "role", "") or "").upper()
    if role_upper in ("SUPER_ADMIN", "ORGANIZER", "ADMIN"):
        return True
    ticket_uid = str(doc.get("user_id") or "")
    if ticket_uid and ticket_uid in {str(current_user.id or ""), str(current_user.clerk_user_id or "")}:
        return True
    ticket_email = str(doc.get("email") or "").strip().lower()
    user_email = str(current_user.email or "").strip().lower()
    if ticket_email and user_email and ticket_email == user_email:
        return True
    return False


async def _resolve_ticket_username(db: AsyncIOMotorDatabase, cleaned: dict) -> dict:
    if not cleaned.get("user_handle"):
        u_or = []
        if cleaned.get("user_id"):
            uid = str(cleaned["user_id"])
            u_or.extend([{"_id": uid}, {"id": uid}, {"clerk_user_id": uid}])
        if cleaned.get("email"):
            u_or.append({"email": str(cleaned["email"]).strip().lower()})
        if u_or:
            u_doc = await db.users.find_one({"$or": u_or}, {"username": 1})
            if u_doc and u_doc.get("username"):
                cleaned["user_handle"] = u_doc["username"]
    return cleaned


@router.post("/attachments", response_model=SupportAttachmentResponse, status_code=status.HTTP_201_CREATED)
async def upload_support_attachment(
    file: UploadFile = File(...),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Streams an uploaded support attachment into `quarantine/.staging-{uuid4}.part` -> `quarantine/{uuid4}`,
    computes SHA-256 and byte length, enforces O(1) file/MIME validation (never accessing
    root-owned `tmp/` or `blocked/`), supports optional `Idempotency-Key` deduplication,
    and queues valid quarantined artifacts for isolated ClamAV scanning over Unix-domain socket.
    """
    async def _chunk_reader():
        while True:
            chunk = await file.read(65536)
            if not chunk:
                break
            yield chunk

    dedup_key = None
    if idempotency_key and idempotency_key.strip():
        clean_idem = re.sub(r"[^a-zA-Z0-9._:-]", "_", idempotency_key.strip())[:128]
        actor = str(current_user.id) if current_user and getattr(current_user, "id", None) else "anon"
        dedup_key = f"upload:{actor}:{clean_idem}"

    att_doc = await ingest_attachment_bytes_to_quarantine(
        db,
        raw_bytes_or_chunks=_chunk_reader(),
        original_filename=file.filename,
        declared_content_type=file.content_type,
        uploaded_by=current_user.id if current_user else None,
        dedup_key=dedup_key,
        validate_immediately=True,
    )

    if att_doc.get("scan_status") == "blocked":
        code = att_doc.get("scan_reason_code") or "BLOCKED_UNSAFE_FILE"
        if code == "BLOCKED_MAX_SIZE_EXCEEDED":
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Attachment exceeds the maximum allowed file size limit.",
            )
        raise HTTPException(
            status_code=400,
            detail=f"Attachment blocked by security validation ({code}).",
        )

    if att_doc.get("scan_status") == "pending_scan":
        trigger_scan_worker()
    return SupportAttachmentResponse(
        id=att_doc["id"],
        filename=att_doc["filename"],
        original_filename=att_doc.get("original_filename"),
        content_type=att_doc.get("detected_mime") or att_doc.get("content_type") or "application/octet-stream",
        detected_mime=att_doc.get("detected_mime"),
        size=int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        size_bytes=int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        sha256=att_doc.get("sha256"),
        url=att_doc.get("url"),
        scan_status=str(att_doc.get("scan_status") or "pending_scan"),
        scan_reason_code=att_doc.get("scan_reason_code"),
        scanned_at=att_doc.get("scanned_at"),
        updated_at=att_doc.get("updated_at"),
    )


@router.post("/verification-attachments", status_code=status.HTTP_201_CREATED)
async def create_verification_support_attachment(
    purpose: str = Query(
        ...,
        description="Strict allowlisted verification test purpose.",
    ),
    file: UploadFile = File(...),
    dedup_key: Optional[str] = Query(default=None),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Create an isolated verification-test attachment strictly for authorized production
    testing. Requires SUPER_ADMIN privilege, explicit purpose allowlist, and zero ticket linkage.
    """
    if purpose.strip() not in ALLOWED_VERIFICATION_PURPOSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "reason_code": "INVALID_VERIFICATION_PURPOSE",
                "message": f"purpose must be one of {sorted(ALLOWED_VERIFICATION_PURPOSES)}",
            },
        )

    max_allowed = max(1024, int(settings.ATTACHMENT_MAX_SIZE_BYTES))
    chunks: list[bytes] = []
    total_read = 0
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
        total_read += len(chunk)
        if total_read > max_allowed:
            break

    actor_id = str(admin_user.id or admin_user.email or "super_admin")
    try:
        att_doc = await create_authorized_verification_attachment(
            db,
            raw_bytes_or_chunks=chunks,
            original_filename=file.filename or "verification.bin",
            purpose=purpose.strip(),
            created_by=actor_id,
            declared_content_type=file.content_type,
            dedup_key=dedup_key,
            validate_immediately=True,
        )
    except TestAttachmentCleanupError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"reason_code": exc.reason_code, "message": exc.detail},
        ) from exc

    if att_doc.get("scan_status") == "pending_scan":
        trigger_scan_worker()

    att_id = str(att_doc.get("id") or att_doc["_id"])
    return {
        "id": att_id,
        "filename": str(att_doc.get("filename") or "verification.bin"),
        "original_filename": att_doc.get("original_filename"),
        "content_type": str(att_doc.get("detected_mime") or att_doc.get("content_type") or "application/octet-stream"),
        "detected_mime": att_doc.get("detected_mime"),
        "size": int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        "size_bytes": int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        "sha256": att_doc.get("sha256"),
        "url": att_doc.get("url") or f"/api/v1/support/attachments/{att_id}",
        "scan_status": str(att_doc.get("scan_status") or "pending_scan"),
        "scan_reason_code": att_doc.get("scan_reason_code"),
        "is_verification_test": bool(att_doc.get("is_verification_test")),
        "verification_marker": att_doc.get("verification_marker"),
        "verification_purpose": att_doc.get("verification_purpose"),
        "created_at": att_doc.get("created_at"),
        "updated_at": att_doc.get("updated_at"),
    }


@router.get("/verification-attachments/{attachment_id}/status")
async def get_verification_attachment_status(
    attachment_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Inspect verification attachment metadata without downloading bytes."""
    att_doc = await db.support_attachments.find_one(
        {"$or": [{"_id": attachment_id}, {"id": attachment_id}]},
        {"data": 0},
    )
    if not att_doc or not att_doc.get("is_verification_test"):
        raise HTTPException(status_code=404, detail="Verification attachment not found.")
    return {
        "id": str(att_doc.get("id") or att_doc["_id"]),
        "scan_status": str(att_doc.get("scan_status") or "pending_scan"),
        "scan_reason_code": att_doc.get("scan_reason_code"),
        "sha256": att_doc.get("sha256"),
        "size_bytes": int(att_doc.get("size_bytes") or att_doc.get("size") or 0),
        "is_verification_test": bool(att_doc.get("is_verification_test")),
        "verification_marker": att_doc.get("verification_marker"),
        "verification_purpose": att_doc.get("verification_purpose"),
        "scanned_at": att_doc.get("scanned_at"),
        "updated_at": att_doc.get("updated_at"),
    }


@router.post("/verification-attachments/{attachment_id}/cleanup")
async def cleanup_verification_attachment_endpoint(
    attachment_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Strictly scoped, SUPER_ADMIN-only cleanup of a single explicitly marked
    verification test attachment identified by UUIDv4.
    Never removes ordinary user or ticket/message/Resend attachments.
    """
    actor_id = str(admin_user.id or admin_user.email or "super_admin")
    try:
        return await cleanup_verification_attachment(
            db,
            attachment_id=attachment_id,
            actor_id=actor_id,
        )
    except TestAttachmentCleanupError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"reason_code": exc.reason_code, "message": exc.detail},
        ) from exc


@router.get("/attachments/{attachment_id}")
async def get_support_attachment(
    attachment_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Strictly gated attachment download endpoint:
    - Enforces authentication & ticket-owner/staff RBAC
    - Validates opaque UUIDv4 ID (never accepts paths or sender filenames)
    - Hard state gate: serves bytes ONLY when scan_status == 'clean' and file exists in clean/{uuid4}
    - Verifies SHA-256, byte length, and regular non-symlink status on disk before streaming
    - Sets nosniff, sandbox CSP, private no-store cache headers, and verified Content-Type
    """
    try:
        uid = validate_uuid4_attachment_id(attachment_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Support attachment not found")

    att_doc = await db.support_attachments.find_one({"$or": [{"_id": uid}, {"id": uid}]})
    if not att_doc:
        raise HTTPException(status_code=404, detail="Support attachment not found")

    role_upper = str(getattr(current_user, "role", "") or "").strip().upper()
    is_verification_att = bool(att_doc.get("is_verification_test")) or bool(
        att_doc.get("verification_marker")
    )
    if is_verification_att:
        if role_upper != "SUPER_ADMIN":
            raise HTTPException(
                status_code=403,
                detail="Forbidden: Verification attachment downloads require SUPER_ADMIN privilege",
            )
    else:
        is_staff = role_upper in ("SUPER_ADMIN", "ORGANIZER", "ADMIN")
        if not is_staff:
            uploader = str(att_doc.get("uploaded_by") or "")
            uid_set = {str(current_user.id or ""), str(current_user.clerk_user_id or "")}
            allowed = bool(uploader and uploader in uid_set)
            if not allowed:
                ticket_match = await db.support_tickets.find_one({"messages.attachments.id": uid})
                if ticket_match and await _user_owns_ticket(ticket_match, current_user):
                    allowed = True
            if not allowed:
                raise HTTPException(status_code=403, detail="Not authorized to access this attachment")

    scan_status = str(att_doc.get("scan_status") or "pending_scan")
    if scan_status in ("pending_scan", "scanning"):
        raise HTTPException(
            status_code=409,
            detail="Attachment security scan is still in progress. Access blocked until scanning finishes.",
        )
    if scan_status == "blocked":
        raise HTTPException(
            status_code=403,
            detail="Attachment was blocked as unsafe and cannot be downloaded.",
        )
    if scan_status == "failed":
        raise HTTPException(
            status_code=422,
            detail="Attachment security scan failed; download unavailable.",
        )
    if scan_status != "clean":
        raise HTTPException(status_code=403, detail="Attachment access denied.")

    dirs = get_attachment_dirs()
    clean_path = safe_attachment_path(dirs.clean, uid)

    try:
        fd, disk_sha, disk_size = open_verified_regular_file(clean_path)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Clean attachment storage permission check failed.")
    except (FileNotFoundError, OSError):
        raise HTTPException(status_code=404, detail="Verified clean attachment file not found in storage.")

    expected_sha = str(att_doc.get("sha256") or "").strip().lower()
    expected_size = int(att_doc.get("size_bytes") or att_doc.get("size") or 0)
    if not expected_sha or disk_sha != expected_sha or expected_size <= 0 or disk_size != expected_size:
        try:
            os.close(fd)
        except OSError:
            pass
        raise HTTPException(status_code=409, detail="Clean attachment integrity verification failed.")

    verified_mime = str(att_doc.get("detected_mime") or "").strip().lower()
    if not verified_mime or verified_mime in ("text/html", "image/svg+xml"):
        verified_mime = "application/octet-stream"

    filename = _sanitize_attachment_filename(att_doc.get("original_filename") or att_doc.get("filename"))

    async def _file_stream():
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    return StreamingResponse(
        _file_stream(),
        media_type=verified_mime,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.get("/settings", response_model=SupportSettingsResponse)
async def get_support_settings():
    """Returns the currently configured support destination email from server environment."""
    return SupportSettingsResponse(support_email=settings.SUPPORT_EMAIL)


@router.post("/tickets", response_model=SupportTicketPublicResponse, status_code=status.HTTP_201_CREATED)
async def create_support_ticket(
    payload: SupportTicketCreateRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Creates a real support ticket in the database, generates a unique Ticket ID,

    records an audit log, and dispatches confirmation emails.
    """
    raw_name = (payload.name or "").strip() or (current_user.display_name or current_user.username if current_user else "Contender")
    raw_email = (payload.email or "").strip() or (current_user.email if current_user else "")
    email_clean = raw_email.lower()
    if not email_clean or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        email_clean = (current_user.email if current_user and current_user.email else "support-user@ametheus.games").strip().lower()

    # Normalize category
    cat_raw = payload.category or "OTHER"
    cat_upper = cat_raw.strip().upper().replace(" ", "_").replace("-", "_")
    if cat_upper not in VALID_CATEGORIES:
        cat_upper = "OTHER"

    # Payment type validation
    payment_type = payload.payment_type.strip().upper() if payload.payment_type else None
    if payment_type in ("NONE", "N/A", "NOT APPLICABLE", ""):
        payment_type = "NOT_APPLICABLE"

    desc = (payload.description or "").strip()
    if not desc and payload.message:
        desc = payload.message.strip()
    if payload.subject and payload.subject not in desc:
        desc = f"[{payload.subject.strip()}] {desc}" if desc else payload.subject.strip()
    if not desc:
        desc = "General support request"

    ticket_id = generate_ticket_id()
    now_iso = datetime.now(timezone.utc).isoformat()

    # User attribution
    user_id = current_user.id if current_user else None
    user_handle = current_user.username if current_user else None
    actor_name = current_user.display_name or current_user.username if current_user else raw_name
    actor_role = "USER" if current_user else "GUEST"

    # Initial creation log entry
    init_log = SupportLogEntry(
        ticket_id=ticket_id,
        action="TICKET_CREATED",
        timestamp=now_iso,
        actor=actor_name,
        actor_role=actor_role,
        details=f"Support ticket created under category '{cat_upper}'.",
    )

    ticket = SupportTicket(
        id=ticket_id,
        ticket_id=ticket_id,
        name=raw_name,
        email=email_clean,
        user_id=user_id,
        user_handle=user_handle,
        category=cat_upper,
        payment_type=payment_type,
        description=desc,
        status="WAITING_FOR_ADMIN",
        has_new_reply=True,
        last_message_at=now_iso,
        last_message_by=raw_name,
        email_status="PENDING",
        messages=[],
        logs=[init_log],
        created_at=now_iso,
        updated_at=now_iso,
    )

    initial_attachments = await _bind_ticket_attachments(db, payload.attachments, ticket_id)
    initial_user_msg = SupportMessage(
        ticket_id=ticket_id,
        thread_id=ticket_id,
        sender_id=user_id,
        sender_email=email_clean,
        sender_name=raw_name,
        recipient_email=settings.SUPPORT_EMAIL,
        subject=payload.subject or f"Support Ticket [{ticket_id}]",
        body_text=desc,
        message=desc,
        message_id=f"<AMT-INIT-{ticket_id}@ametheus.games>",
        direction="inbound",
        message_type="USER",
        sender_role="USER",
        attachments=initial_attachments,
        created_at=now_iso,
    )
    initial_user_msg_doc = initial_user_msg.to_mongo()
    await db.support_messages.insert_one(initial_user_msg_doc)

    doc = ticket.to_mongo()
    doc["messages"] = [initial_user_msg_doc]
    await db.support_tickets.insert_one(doc)
    await db.support_logs.insert_one(init_log.to_mongo())

    # Create persistent user in-app notification in DB
    target_uid = user_id
    if not target_uid and email_clean:
        try:
            u_doc = await db.users.find_one({"email": email_clean})
            if u_doc:
                target_uid = u_doc.get("id") or str(u_doc.get("_id"))
        except Exception:
            pass
    if target_uid and not str(target_uid).startswith("guest"):
        try:
            from app.services.notification import create_notification
            await create_notification(
                db=db,
                user_id=str(target_uid),
                title=f"Support Ticket Submitted [{ticket_id}]",
                message=f"Your support ticket for '{cat_upper}' has been received. Our operations team will review it shortly.",
                notification_type="SYSTEM",
                category="SYSTEM",
                sender_role="SYSTEM",
                label="System Notification",
                link="/support",
                send_email_copy=False,
            )
        except Exception:
            pass

    # Dispatch emails asynchronously with defensive error isolation
    ticket_dict = {
        "id": ticket_id,
        "ticket_id": ticket_id,
        "name": ticket.name,
        "email": ticket.email,
        "user_id": user_id,
        "category": cat_upper,
        "payment_type": payment_type,
        "description": ticket.description,
        "created_at": now_iso,
    }

    configured_support_email = await _get_configured_support_email(db)

    user_mail_ok = False
    user_mail_err = None
    confirm_msg_id = None
    admin_mail_ok = False
    admin_mail_err = None

    # Dispatch emails concurrently with defensive error isolation
    async def _send_user_mail():
        return await send_ticket_confirmation_email(ticket_dict)

    async def _send_admin_mail():
        # Only notify internal support desk if configured address is not the sender's own email
        if configured_support_email and configured_support_email.lower() != email_clean:
            return await send_admin_ticket_notification_email(
                ticket_dict,
                admin_recipient=configured_support_email,
            )
        return True, None

    try:
        results = await asyncio.wait_for(
            asyncio.gather(_send_user_mail(), _send_admin_mail(), return_exceptions=True),
            timeout=2.0,
        )
        if isinstance(results[0], tuple):
            user_mail_ok = results[0][0]
            user_mail_err = results[0][1] if len(results[0]) > 1 else None
            confirm_msg_id = results[0][2] if len(results[0]) > 2 else None
        elif isinstance(results[0], Exception):
            user_mail_err = str(results[0])

        if isinstance(results[1], tuple):
            admin_mail_ok = results[1][0]
            admin_mail_err = results[1][1] if len(results[1]) > 1 else None
        elif isinstance(results[1], Exception):
            admin_mail_err = str(results[1])
    except asyncio.TimeoutError:
        user_mail_err = "Email dispatch timeout (proceeding in background)"
        admin_mail_err = "Email dispatch timeout (proceeding in background)"
    except Exception as e:
        user_mail_err = str(e)
        admin_mail_err = str(e)

    if user_mail_ok and admin_mail_ok:
        email_status = "SENT"
    elif user_mail_ok or admin_mail_ok:
        email_status = "PARTIAL"
    else:
        email_status = "FAILED"

    user_email_status = "SENT" if user_mail_ok else "FAILED"
    support_email_status = "SENT" if admin_mail_ok else "FAILED"

    email_error_summary = None
    if email_status != "SENT":
        errs = []
        if user_mail_err:
            errs.append(f"User email: {user_mail_err}")
        if admin_mail_err:
            errs.append(f"Admin email: {admin_mail_err}")
        email_error_summary = "; ".join(errs)

    # Record email log entry
    email_log = SupportLogEntry(
        ticket_id=ticket_id,
        action="EMAIL_SENT" if email_status == "SENT" else ("EMAIL_PARTIAL" if email_status == "PARTIAL" else "EMAIL_FAILED"),
        timestamp=datetime.now(timezone.utc).isoformat(),
        actor="SYSTEM",
        actor_role="SYSTEM",
        details="Confirmation email delivered to user and admin" if email_status == "SENT" else f"Email status: {email_status}. Notes: {email_error_summary}",
    )

    system_confirm_msg = SupportMessage(
        ticket_id=ticket_id,
        thread_id=ticket_id,
        sender_email=settings.SUPPORT_EMAIL,
        sender_name="Ametheus System",
        recipient_email=email_clean,
        subject=f"Ametheus Support Ticket Created — {ticket_id}",
        body_text=f"Automated confirmation receipt dispatched to {email_clean}." if user_mail_ok else f"Automated confirmation attempted. Status: {user_mail_err or 'queued'}",
        message=f"Automated confirmation receipt dispatched to {email_clean}." if user_mail_ok else f"Automated confirmation attempted. Status: {user_mail_err or 'queued'}",
        message_id=confirm_msg_id or f"<AMT-CONFIRM-{ticket_id}@ametheus.games>",
        direction="outbound",
        message_type="SYSTEM",
        sender_role="SYSTEM",
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    sys_doc = system_confirm_msg.to_mongo()
    await db.support_messages.insert_one(sys_doc)

    try:
        await db.support_logs.insert_one(email_log.to_mongo())
        await db.support_tickets.update_one(
            {"_id": ticket_id},
            {
                "$set": {
                    "email_status": email_status,
                    "email_error": email_error_summary,
                    "user_email_status": user_email_status,
                    "support_email_status": support_email_status,
                },
                "$push": {
                    "messages": sys_doc,
                    "logs": email_log.to_mongo(),
                },
            },
        )
    except Exception:
        pass

    return SupportTicketPublicResponse(
        id=ticket_id,
        ticket_id=ticket_id,
        name=ticket.name,
        category=cat_upper,
        payment_type=payment_type,
        status="OPEN",
        created_at=now_iso,
        email_status=email_status,
        email_error=email_error_summary,
        user_email=SupportEmailStatus(
            status="sent" if user_mail_ok else "failed",
            error=user_mail_err,
        ),
        support_email=SupportEmailStatus(
            status="sent" if admin_mail_ok else "failed",
            error=admin_mail_err,
        ),
        ticket_created=True,
        message=f"Support ticket {ticket_id} created successfully.",
    )



@router.get("/my-tickets", response_model=List[SupportTicketResponse])
@router.get("/tickets/my", response_model=List[SupportTicketResponse])
async def list_my_support_tickets(
    is_archived: Optional[bool] = Query(False),
    limit: int = Query(50, ge=1, le=200),
    skip: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Retrieves support tickets owned by the authenticated user (active or archived)."""
    ownership_or = [{"user_id": current_user.id}]
    if current_user.clerk_user_id and current_user.clerk_user_id != current_user.id:
        ownership_or.append({"user_id": current_user.clerk_user_id})
    if current_user.email:
        ownership_or.append({"email": current_user.email.strip().lower()})

    conditions: List[dict] = [
        {"$or": ownership_or},
        {"is_dummy": {"$ne": True}},
    ]
    if is_archived is not None:
        conditions.append(_archived_filter_clause(bool(is_archived)))

    query = _combine_and_clauses(conditions)
    cursor = db.support_tickets.find(query).sort([("created_at", -1), ("_id", -1)]).skip(skip).limit(limit)
    docs = await cursor.to_list(length=limit)
    hydrated = await _hydrate_ticket_docs(db, docs)
    return [SupportTicketResponse(**d) for d in hydrated]


@router.get("/tickets", response_model=SupportTicketListResponse)
async def list_support_tickets(
    status_filter: Optional[str] = Query(None, alias="status"),
    category: Optional[str] = None,
    search: Optional[str] = None,
    is_archived: bool = Query(False),
    limit: int = Query(50, ge=1, le=200),
    skip: int = Query(0, ge=0),
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Admin endpoint to retrieve and search support tickets with status and category filtering."""
    conditions: List[dict] = [
        {"is_dummy": {"$ne": True}},
        _archived_filter_clause(is_archived),
    ]

    if status_filter and status_filter.upper() != "ALL":
        st = status_filter.upper()
        if st == "RESOLVED_CLOSED":
            conditions.append({"status": {"$in": ["RESOLVED", "CLOSED"]}})
        else:
            conditions.append({"status": st})

    if category and category.upper() != "ALL":
        conditions.append({"category": category.upper()})

    if search and search.strip():
        search_rgx = {"$regex": re.escape(search.strip()), "$options": "i"}
        conditions.append({
            "$or": [
                {"ticket_id": search_rgx},
                {"id": search_rgx},
                {"name": search_rgx},
                {"email": search_rgx},
                {"category": search_rgx},
                {"description": search_rgx},
            ]
        })

    query = _combine_and_clauses(conditions)
    total = await db.support_tickets.count_documents(query)
    cursor = db.support_tickets.find(query).sort([("created_at", -1), ("_id", -1)]).skip(skip).limit(limit)
    docs = await cursor.to_list(length=limit)

    tickets = await _hydrate_ticket_docs(db, docs)
    return SupportTicketListResponse(tickets=tickets, total=total)


@router.get("/tickets/counts")
async def get_support_ticket_counts(
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Returns real-time totals of active (non-archived) vs archived support tickets."""
    active_count = await db.support_tickets.count_documents(
        _combine_and_clauses([{"is_dummy": {"$ne": True}}, _archived_filter_clause(False)])
    )
    archived_count = await db.support_tickets.count_documents(
        _combine_and_clauses([{"is_dummy": {"$ne": True}}, _archived_filter_clause(True)])
    )
    return {
        "active": active_count,
        "archived": archived_count,
        "total": active_count + archived_count,
    }


@router.post("/tickets/archive/preview", response_model=ArchivePreviewResponse)
async def preview_support_archive_endpoint(
    payload: ArchiveFilterRequest,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    count = await preview_archive(db, "support_tickets", payload)
    return ArchivePreviewResponse(
        section="support_tickets",
        matching_count=count,
        filters_applied=payload.model_dump(exclude_none=True),
    )


@router.post("/tickets/archive", response_model=ArchiveExecutionResponse)
async def execute_support_archive_endpoint(
    payload: ArchiveFilterRequest,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    count = await execute_archive(db, "support_tickets", payload, admin_user)
    return ArchiveExecutionResponse(
        success=True,
        section="support_tickets",
        archived_count=count,
        message=f"Successfully archived {count} support tickets.",
    )


@router.post("/tickets/{ticket_id}/archive", response_model=SupportTicketResponse)
async def archive_single_support_ticket(
    ticket_id: str,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    await archive_single_record(db, "support_tickets", ticket_id, admin_user)
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return SupportTicketResponse(**_clean_ticket_doc(doc))


@router.post("/tickets/{ticket_id}/unarchive", response_model=SupportTicketResponse)
@router.post("/tickets/{ticket_id}/restore", response_model=SupportTicketResponse)
async def unarchive_single_support_ticket(
    ticket_id: str,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    await unarchive_record(db, "support_tickets", ticket_id, admin_user)
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return SupportTicketResponse(**_clean_ticket_doc(doc))


@router.get("/tickets/{ticket_id}", response_model=SupportTicketResponse)
async def get_support_ticket_details(
    ticket_id: str,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Admin endpoint to retrieve a full support ticket by Ticket ID along with its audit logs."""
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Support ticket '{ticket_id}' not found.",
        )

    clean_tid = doc.get("ticket_id", ticket_id)

    # Retrieve all standalone messages associated with this ticket
    msg_cursor = db.support_messages.find({"ticket_id": clean_tid}).sort("created_at", 1)
    db_msgs = await msg_cursor.to_list(length=200)

    # Retrieve all standalone logs associated with this ticket
    log_cursor = db.support_logs.find({"ticket_id": clean_tid}).sort("timestamp", 1)
    db_logs = await log_cursor.to_list(length=100)

    cleaned = _clean_ticket_doc(doc)
    if db_msgs:
        existing_msg_ids = {m["id"] for m in cleaned.get("messages", [])}
        for m in db_msgs:
            m_id = str(m.get("id") or m.get("_id"))
            if m_id not in existing_msg_ids:
                cleaned.setdefault("messages", []).append(_clean_message_dict(m, clean_tid))
        cleaned["messages"].sort(key=lambda x: str(x.get("created_at", "")))

    if db_logs:
        # Merge logs cleanly
        log_ids = {l["id"] for l in cleaned.get("logs", [])}
        for l in db_logs:
            if l.get("id") not in log_ids:
                cleaned.setdefault("logs", []).append(l)

    cleaned = await _resolve_ticket_username(db, cleaned)
    await _overlay_authoritative_attachment_states(db, [cleaned])
    return SupportTicketResponse(**cleaned)


@router.get("/my-tickets/{ticket_id}", response_model=SupportTicketResponse)
async def get_my_support_ticket_details(
    ticket_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Allows the authenticated ticket owner (or staff) to fetch the full ticket conversation thread."""
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail=f"Support ticket '{ticket_id}' not found.")
    if not await _user_owns_ticket(doc, current_user):
        raise HTTPException(status_code=403, detail="Not authorized to view this support ticket.")

    clean_tid = doc.get("ticket_id", ticket_id)
    msg_cursor = db.support_messages.find({"ticket_id": clean_tid}).sort("created_at", 1)
    db_msgs = await msg_cursor.to_list(length=200)
    log_cursor = db.support_logs.find({"ticket_id": clean_tid}).sort("timestamp", 1)
    db_logs = await log_cursor.to_list(length=100)

    cleaned = _clean_ticket_doc(doc)
    if db_msgs:
        existing_msg_ids = {m["id"] for m in cleaned.get("messages", [])}
        for m in db_msgs:
            m_id = str(m.get("id") or m.get("_id"))
            if m_id not in existing_msg_ids:
                cleaned.setdefault("messages", []).append(_clean_message_dict(m, clean_tid))
        cleaned["messages"].sort(key=lambda x: str(x.get("created_at", "")))
    if db_logs:
        log_ids = {l["id"] for l in cleaned.get("logs", [])}
        for l in db_logs:
            if l.get("id") not in log_ids:
                cleaned.setdefault("logs", []).append(l)
    cleaned = await _resolve_ticket_username(db, cleaned)
    await _overlay_authoritative_attachment_states(db, [cleaned])
    return SupportTicketResponse(**cleaned)


@router.post("/my-tickets/{ticket_id}/reply", response_model=SupportTicketResponse)
async def user_reply_support_ticket(
    ticket_id: str,
    payload: SupportTicketUserReplyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Allows the ticket owner to post a follow-up message and optional file attachments inside the ticket thread."""
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail=f"Support ticket '{ticket_id}' not found.")
    if not await _user_owns_ticket(doc, current_user):
        raise HTTPException(status_code=403, detail="Not authorized to reply to this support ticket.")

    clean_tid = doc.get("ticket_id", ticket_id)
    clean_msg = (payload.message or "").strip()
    user_attachments = await _bind_ticket_attachments(db, payload.attachments, clean_tid)
    if not clean_msg and not user_attachments:
        raise HTTPException(status_code=400, detail="Reply message or at least one attachment is required.")
    if not clean_msg and user_attachments:
        clean_msg = f"Attached {len(user_attachments)} file(s)."
    now_iso = datetime.now(timezone.utc).isoformat()
    actor_name = current_user.username or current_user.display_name or doc.get("name") or "Contender"
    actor_email = (current_user.email or doc.get("email") or "").strip().lower()

    user_msg = SupportMessage(
        ticket_id=clean_tid,
        thread_id=clean_tid,
        sender_id=current_user.id,
        sender_email=actor_email,
        sender_name=actor_name,
        recipient_email=settings.SUPPORT_EMAIL,
        subject=f"Re: [Ticket {clean_tid}] {doc.get('category')}",
        body_text=clean_msg,
        message=clean_msg,
        message_id=f"<AMT-USER-{secrets.token_hex(6)}@ametheus.games>",
        direction="inbound",
        message_type="USER",
        sender_role="USER",
        attachments=user_attachments,
        created_at=now_iso,
    )
    user_msg_doc = user_msg.to_mongo()
    await db.support_messages.insert_one(user_msg_doc)

    reply_log = SupportLogEntry(
        ticket_id=clean_tid,
        action="USER_REPLY",
        timestamp=now_iso,
        actor=actor_name,
        actor_role="USER",
        details=f"User replied in thread ({len(user_attachments)} attachment(s)).",
    )
    await db.support_logs.insert_one(reply_log.to_mongo())

    new_status = "WAITING_FOR_ADMIN"
    update_fields = {
        "status": new_status,
        "has_new_reply": True,
        "last_message_at": now_iso,
        "last_message_by": actor_name,
        "updated_at": now_iso,
    }
    if not doc.get("user_handle") and current_user.username:
        update_fields["user_handle"] = current_user.username

    await db.support_tickets.update_one(
        {"_id": doc["_id"]},
        {
            "$set": update_fields,
            "$push": {
                "messages": user_msg_doc,
                "logs": reply_log.to_mongo(),
            },
        },
    )

    try:
        await ws_manager.broadcast({
            "type": "SUPPORT_TICKET_UPDATED",
            "ticket_id": clean_tid,
            "status": new_status,
            "has_new_reply": True,
            "last_message_at": now_iso,
            "message": _clean_message_dict(user_msg_doc, clean_tid),
        })
    except Exception:
        pass

    refreshed = await db.support_tickets.find_one({"_id": doc["_id"]})
    clean_resp = _clean_ticket_doc(refreshed)
    all_current_msgs = await db.support_messages.find({"ticket_id": clean_tid}).sort("created_at", 1).to_list(length=200)
    if all_current_msgs:
        clean_resp["messages"] = [_clean_message_dict(m, clean_tid) for m in all_current_msgs]
    clean_resp = await _resolve_ticket_username(db, clean_resp)
    return SupportTicketResponse(**clean_resp)


@router.patch("/tickets/{ticket_id}", response_model=SupportTicketResponse)
async def update_support_ticket(
    ticket_id: str,
    payload: SupportTicketUpdateRequest,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Admin endpoint to update ticket status or add internal administrative notes."""
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Support ticket '{ticket_id}' not found.",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    update_fields: dict = {"updated_at": now_iso}
    new_logs: List[dict] = []
    actor_name = admin_user.display_name or admin_user.username or "Admin Arbiter"

    if payload.status:
        st_upper = payload.status.strip().upper().replace(" ", "_")
        if st_upper in ("NEW", "UNREAD"):
            st_upper = "OPEN"
        elif st_upper == "ON_HOLD":
            st_upper = "IN_PROGRESS"
        if st_upper not in VALID_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status '{payload.status}'. Allowed: ['OPEN', 'IN_PROGRESS', 'WAITING_FOR_USER', 'WAITING_FOR_ADMIN', 'RESOLVED', 'CLOSED']",
            )
        old_status = doc.get("status", "OPEN")
        if old_status != st_upper:
            update_fields["status"] = st_upper
            if st_upper in ("RESOLVED", "CLOSED"):
                update_fields["resolved_at"] = now_iso
            elif st_upper == "ARCHIVED":
                update_fields["is_archived"] = True
                update_fields["archived_at"] = doc.get("archived_at") or now_iso
                update_fields["archived_by"] = doc.get("archived_by") or actor_name

            status_log = SupportLogEntry(
                ticket_id=doc.get("ticket_id", ticket_id),
                action="STATUS_CHANGED",
                timestamp=now_iso,
                actor=actor_name,
                actor_role="ADMIN",
                details=f"Status changed from {old_status} to {st_upper}.",
            )
            new_logs.append(status_log.to_mongo())

    if payload.internal_notes is not None:
        update_fields["internal_notes"] = payload.internal_notes.strip()
        note_log = SupportLogEntry(
            ticket_id=doc.get("ticket_id", ticket_id),
            action="NOTE_ADDED",
            timestamp=now_iso,
            actor=actor_name,
            actor_role="ADMIN",
            details="Internal administrative notes updated.",
        )
        new_logs.append(note_log.to_mongo())

    update_op: dict = {"$set": update_fields}
    if new_logs:
        update_op["$push"] = {"logs": {"$each": new_logs}}
        for nl in new_logs:
            await db.support_logs.insert_one(nl)

    await db.support_tickets.update_one({"_id": doc["_id"]}, update_op)

    updated_doc = await db.support_tickets.find_one({"_id": doc["_id"]})
    return SupportTicketResponse(**_clean_ticket_doc(updated_doc))


@router.get("/users-with-tickets")
async def get_users_with_support_tickets(
    search: Optional[str] = None,
    is_archived: bool = Query(False),
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    User-centric 1st-level organization:
    Groups all tickets by user, reporting ticket counts, active statuses, and latest ticket activity.
    """
    conditions: List[dict] = [
        {"is_dummy": {"$ne": True}},
        _archived_filter_clause(is_archived),
    ]
    if search and search.strip():
        search_rgx = {"$regex": re.escape(search.strip()), "$options": "i"}
        conditions.append({
            "$or": [
                {"email": search_rgx},
                {"name": search_rgx},
                {"ticket_id": search_rgx},
                {"id": search_rgx},
                {"category": search_rgx},
                {"description": search_rgx},
            ]
        })
    match_query = _combine_and_clauses(conditions)

    pipeline = [
        {"$match": match_query},
        {"$sort": {"created_at": -1, "_id": -1}},
        {
            "$group": {
                "_id": {"$ifNull": ["$email", {"$ifNull": ["$user_id", {"$toString": "$_id"}]}]},
                "email": {"$first": "$email"},
                "user_name": {"$first": "$name"},
                "user_id": {"$first": "$user_id"},
                "total_tickets": {"$sum": 1},
                "open_tickets": {
                    "$sum": {
                        "$cond": [{"$in": ["$status", ["OPEN", "NEW", "IN_PROGRESS", "WAITING_FOR_ADMIN", "UNREAD"]]}, 1, 0]
                    }
                },
                "latest_activity": {"$first": "$created_at"},
                "tickets": {"$push": "$$ROOT"},
            }
        },
        {"$sort": {"open_tickets": -1, "latest_activity": -1, "_id": 1}},
    ]

    results = await db.support_tickets.aggregate(pipeline).to_list(100)
    for idx, r in enumerate(results):
        r["_id"] = str(r.get("_id") or r.get("email") or r.get("user_id") or f"group_{idx}")
        if hasattr(r.get("latest_activity"), "isoformat"):
            r["latest_activity"] = r["latest_activity"].isoformat()
        r["tickets"] = await _hydrate_ticket_docs(db, r.get("tickets", []))
        user_id = r.get("user_id")
        email = r.get("email")
        u_doc = None
        if user_id:
            u_doc = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}, {"clerk_user_id": user_id}]})
        if not u_doc and email:
            u_doc = await db.users.find_one({"email": email.lower()})
        if u_doc:
            r["username"] = u_doc.get("username") or r.get("user_name")
            r["display_name"] = u_doc.get("display_name") or u_doc.get("username")
        else:
            r["username"] = r.get("user_name")
            r["display_name"] = r.get("user_name")
    return results


@router.post("/tickets/{ticket_id}/reply", response_model=SupportTicketResponse)
async def reply_support_ticket(
    ticket_id: str,
    payload: SupportTicketReplyRequest,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Admin sends a direct reply in the ticket conversation thread.
    - Sends email via Brevo SMTP with In-Reply-To and References threading headers
    - Saves ADMIN SupportMessage to support_messages collection and ticket.messages
    - Transitions ticket status to WAITING_FOR_USER (or RESOLVED/CLOSED if specified)
    - Resets has_new_reply flag to False
    - Dispatches in-app notification to user
    - Records audit and support logs
    """
    import secrets
    from app.services.notification import create_notification
    from app.services.email_service import send_support_email_threaded

    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Support ticket not found")

    clean_tid = doc.get("ticket_id", ticket_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    actor_name = admin_user.display_name or admin_user.username or "Ametheus Arbiter"

    # Status transition: Admin reply sets status to WAITING_FOR_USER unless RESOLVED or CLOSED was chosen
    raw_target_status = (payload.status or "WAITING_FOR_USER").strip().upper().replace(" ", "_")
    if raw_target_status in ("RESOLVED", "CLOSED"):
        new_status = raw_target_status
    else:
        new_status = "WAITING_FOR_USER"

    # Fetch previous messages to extract Message-IDs for threading
    prev_messages = await db.support_messages.find({"ticket_id": clean_tid}).sort("created_at", 1).to_list(length=200)
    all_msg_ids = [m.get("message_id") for m in prev_messages if m.get("message_id")]
    last_msg_id = all_msg_ids[-1] if all_msg_ids else None
    in_reply_to = last_msg_id
    references_header = " ".join(all_msg_ids) if all_msg_ids else None

    user_email = (doc.get("email") or "").strip().lower()
    admin_msg_id = None

    if user_email:
        friendly_status = format_friendly_ticket_status(new_status)
        category_name = (doc.get("category") or "General Inquiry").replace("_", " ").title()
        from app.services.email_template_system import build_support_admin_reply_email
        email_subject, email_text, email_html = build_support_admin_reply_email(
            user_name=doc.get("name", "Contender"),
            ticket_id=clean_tid,
            category=category_name,
            admin_message=payload.message,
            friendly_status=friendly_status,
        )
        try:
            _, _, admin_msg_id = await send_support_email_threaded(
                to_email=user_email,
                subject=email_subject,
                text_content=email_text,
                html_content=email_html,
                in_reply_to=in_reply_to,
                references=references_header,
                ticket_id=clean_tid,
            )
        except Exception:
            pass
    else:
        email_subject = f"Re: [Ticket {clean_tid}] {doc.get('category')} — Ametheus Support"

    if not admin_msg_id:
        admin_msg_id = f"<AMT-REPLY-{secrets.token_hex(6)}@ametheus.games>"

    # Save ADMIN SupportMessage
    admin_attachments = await _bind_ticket_attachments(db, payload.attachments, clean_tid)
    admin_msg = SupportMessage(
        ticket_id=clean_tid,
        thread_id=clean_tid,
        sender_id=admin_user.id,
        sender_email=settings.SUPPORT_EMAIL,
        sender_name=actor_name,
        recipient_email=user_email,
        subject=email_subject,
        body_text=payload.message.strip(),
        message=payload.message.strip(),
        message_id=admin_msg_id,
        in_reply_to=in_reply_to,
        references=all_msg_ids,
        direction="outbound",
        message_type="ADMIN",
        sender_role="ADMIN",
        attachments=admin_attachments,
        created_at=now_iso,
    )
    admin_msg_doc = admin_msg.to_mongo()
    await db.support_messages.insert_one(admin_msg_doc)

    reply_log = SupportLogEntry(
        ticket_id=clean_tid,
        action="ADMIN_REPLY",
        timestamp=now_iso,
        actor=actor_name,
        actor_role="ADMIN",
        details=f"Admin replied: {payload.message[:60]}...",
    )
    await db.support_logs.insert_one(reply_log.to_mongo())

    update_fields = {
        "status": new_status,
        "has_new_reply": False,
        "last_message_at": now_iso,
        "last_message_by": actor_name,
        "updated_at": now_iso,
    }
    if new_status in ("RESOLVED", "CLOSED"):
        update_fields["resolved_at"] = now_iso

    await db.support_tickets.update_one(
        {"_id": doc["_id"]},
        {
            "$set": update_fields,
            "$push": {
                "messages": admin_msg_doc,
                "logs": reply_log.to_mongo(),
            },
        },
    )

    user_id = doc.get("user_id")
    if user_id and not str(user_id).startswith("guest"):
        try:
            admin_role = getattr(admin_user, "role", "ADMIN")
            admin_name = getattr(admin_user, "username", None) or "Ametheus Support Team"
            await create_notification(
                db=db,
                user_id=str(user_id),
                title="Admin Response",
                message=f"Your support ticket has received a new response from the Ametheus support team: {payload.message[:120]}",
                notification_type="SUPPORT",
                category="SYSTEM",
                sender_role=admin_role,
                sender_name=admin_name,
                label="Admin Response",
                link="/support",
            )
        except Exception:
            pass

    try:
        await ws_manager.broadcast({
            "type": "SUPPORT_TICKET_UPDATED",
            "ticket_id": clean_tid,
            "status": new_status,
            "has_new_reply": False,
            "last_message_at": now_iso,
            "message": _clean_message_dict(admin_msg_doc, clean_tid),
        })
    except Exception:
        pass

    refreshed = await db.support_tickets.find_one({"_id": doc["_id"]})
    clean_resp = _clean_ticket_doc(refreshed)
    # Ensure all messages including newest are returned
    all_current_msgs = await db.support_messages.find({"ticket_id": clean_tid}).sort("created_at", 1).to_list(length=200)
    if all_current_msgs:
        clean_resp["messages"] = [_clean_message_dict(m, clean_tid) for m in all_current_msgs]
    clean_resp = await _resolve_ticket_username(db, clean_resp)
    return SupportTicketResponse(**clean_resp)


@router.post("/tickets/{ticket_id}/retry-email", response_model=SupportTicketResponse)
async def retry_support_ticket_email(
    ticket_id: str,
    payload: SupportEmailRetryRequest,
    admin_user: User = Depends(require_organizer),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Retries sending confirmation and/or notification email for a ticket without duplicating the ticket."""
    doc = await db.support_tickets.find_one({"$or": [{"_id": ticket_id}, {"ticket_id": ticket_id}, {"id": ticket_id}]})
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Support ticket '{ticket_id}' not found.",
        )

    t_dict = _clean_ticket_doc(doc)
    target = payload.target.strip().upper()
    now_iso = datetime.now(timezone.utc).isoformat()
    actor_name = admin_user.display_name or admin_user.username or "Admin Arbiter"

    user_mail_ok = None
    user_mail_err = None
    admin_mail_ok = None
    admin_mail_err = None
    log_entries = []

    # 1. User Email retry
    if target in ("USER", "ALL"):
        try:
            user_mail_ok, user_mail_err = await send_ticket_confirmation_email(t_dict)
        except Exception as e:
            user_mail_ok = False
            user_mail_err = str(e)

        log_user = SupportLogEntry(
            ticket_id=t_dict.get("ticket_id", ticket_id),
            action="EMAIL_RETRY_USER",
            timestamp=now_iso,
            actor=actor_name,
            actor_role="ADMIN",
            details="User confirmation email resent successfully." if user_mail_ok else f"User email retry failed: {user_mail_err}",
        )
        log_entries.append(log_user.to_mongo())

    # 2. Support / Admin Notification retry
    if target in ("SUPPORT", "ALL"):
        configured_email = await _get_configured_support_email(db)
        try:
            admin_mail_ok, admin_mail_err = await send_admin_ticket_notification_email(
                t_dict,
                admin_recipient=configured_email,
            )
        except Exception as e:
            admin_mail_ok = False
            admin_mail_err = str(e)

        log_admin = SupportLogEntry(
            ticket_id=t_dict.get("ticket_id", ticket_id),
            action="EMAIL_RETRY_SUPPORT",
            timestamp=now_iso,
            actor=actor_name,
            actor_role="ADMIN",
            details=f"Admin alert email resent to {configured_email}." if admin_mail_ok else f"Admin email retry failed: {admin_mail_err}",
        )
        log_entries.append(log_admin.to_mongo())

    # Calculate overall status
    current_user_status = "SENT" if user_mail_ok else ("FAILED" if user_mail_ok is False else doc.get("user_email_status", "PENDING"))
    current_admin_status = "SENT" if admin_mail_ok else ("FAILED" if admin_mail_ok is False else doc.get("support_email_status", "PENDING"))

    if current_user_status == "SENT" and current_admin_status == "SENT":
        overall_status = "SENT"
    elif current_user_status == "SENT" or current_admin_status == "SENT":
        overall_status = "PARTIAL"
    else:
        overall_status = "FAILED"

    errs = []
    if user_mail_err:
        errs.append(f"User email: {user_mail_err}")
    if admin_mail_err:
        errs.append(f"Admin email: {admin_mail_err}")
    err_summary = "; ".join(errs) if errs else doc.get("email_error")

    update_fields = {
        "email_status": overall_status,
        "email_error": err_summary,
        "user_email_status": current_user_status,
        "support_email_status": current_admin_status,
        "updated_at": now_iso,
    }

    update_op = {"$set": update_fields}
    if log_entries:
        update_op["$push"] = {"logs": {"$each": log_entries}}
        for le in log_entries:
            await db.support_logs.insert_one(le)

    await db.support_tickets.update_one({"_id": doc["_id"]}, update_op)

    updated_doc = await db.support_tickets.find_one({"_id": doc["_id"]})
    return SupportTicketResponse(**_clean_ticket_doc(updated_doc))


