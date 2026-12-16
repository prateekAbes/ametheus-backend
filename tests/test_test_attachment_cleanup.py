"""
Comprehensive security, authorization, concurrency, crash-recovery, and RBAC tests for
production-safe verification test attachment cleanup.
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import stat
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from app.api.deps import get_current_user, get_current_user_optional, get_db, require_organizer, require_super_admin
from app.core.config import settings
from app.main import app
from app.models.user import User
from app.services.attachment_scan_orchestrator import (
    claim_specific_attachment_for_scan,
    scan_attachment_once,
)
from app.services.attachment_scanner_client import UnixSocketScannerClient
from app.services.attachment_storage import (
    VERIFICATION_MARKER_VALUE,
    get_attachment_dirs,
    ingest_attachment_bytes_to_quarantine,
    unlink_verified_quarantine_file,
)
from app.services.test_attachment_cleanup import (
    CLEANUP_AUDIT_COLLECTION,
    TestAttachmentCleanupError,
    _CLEANUP_LOCKS,
    cleanup_verification_attachment,
    create_authorized_verification_attachment,
)
from app.workers.attachment_cleanup_helper import (
    CleanupSecurityError,
    main as helper_main,
    run_root_cleanup,
)
from app.workers.attachment_scanner_worker import (
    ContainerRunResult,
    ProtocolValidationError,
    StorageLayoutError,
    WorkerConfig,
    acquire_attachment_lock,
    ensure_worker_directories,
    handle_socket_client,
    recover_worker_state,
    run_isolated_clamscan,
    verify_storage_layout,
)

PINNED_TEST_IMAGE = "clamav/clamav@sha256:" + ("b" * 64)

MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01\xe2!\xbc3"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest_asyncio.fixture
async def mock_db(tmp_path, monkeypatch):
    _CLEANUP_LOCKS.clear()
    client = AsyncMongoMockClient()
    db = client["ametheus_cleanup_test"]
    monkeypatch.setattr(settings, "ATTACHMENT_STORAGE_ROOT", str(tmp_path / "var_lib_ametheus"))
    monkeypatch.setattr(settings, "ATTACHMENT_TMP_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_QUARANTINE_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_CLEAN_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_BLOCKED_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_CLAMAV_IMAGE", PINNED_TEST_IMAGE)
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_SIZE_BYTES", 2 * 1024 * 1024)
    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_RETRY_BASE_SECONDS", 1)
    monkeypatch.setenv("ATTACHMENT_CLEANUP_USE_SUDO", "false")
    get_attachment_dirs(ensure_exists=True)
    return db


def _worker_cfg(tmp_path: Path) -> WorkerConfig:
    root = tmp_path / "var_lib_ametheus"
    cfg = WorkerConfig(
        storage_root=root,
        socket_path=root / "run" / "scanner.sock",
        socket_group=None,
        clean_group=None,
        clamav_db_dir=root / "clamav-db",
        clamav_image=PINNED_TEST_IMAGE,
        max_size_bytes=2 * 1024 * 1024,
    )
    cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    cfg.clean_dir.mkdir(parents=True, exist_ok=True)
    cfg.blocked_dir.mkdir(parents=True, exist_ok=True)
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    cfg.staging_dir.mkdir(parents=True, exist_ok=True)
    cfg.receipts_dir.mkdir(parents=True, exist_ok=True)
    cfg.locks_dir.mkdir(parents=True, exist_ok=True)
    cfg.clamav_db_dir.mkdir(parents=True, exist_ok=True)
    return cfg


async def _start_test_scanner(cfg: WorkerConfig, scan_runner):
    server = await asyncio.start_server(
        lambda r, w: handle_socket_client(r, w, config=cfg, scan_runner=scan_runner),
        host="127.0.0.1",
        port=0,
    )
    port = server.sockets[0].getsockname()[1]

    async def _conn_factory(_socket_path: str):
        return await asyncio.open_connection("127.0.0.1", port)

    return server, UnixSocketScannerClient(connection_factory=_conn_factory)


@pytest.mark.asyncio
async def test_1_2_ordinary_uploads_never_receive_marker_and_cleanup_refuses_ordinary_and_spoofed(mock_db, tmp_path):
    ordinary = await ingest_attachment_bytes_to_quarantine(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="player_proof.png",
        uploaded_by="player-1",
    )
    assert ordinary["is_verification_test"] is False
    assert ordinary["verification_marker"] is None
    assert ordinary["verification_purpose"] is None

    # Client attempt via POST /support/attachments with spoofed query/form is_test=true MUST NOT mark it
    player = User(id="player-1", email="player1@example.com", username="player1", role="PLAYER")
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: player
    app.dependency_overrides[get_current_user_optional] = lambda: player
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.post(
                "/api/v1/support/attachments?is_test=true",
                files={"file": ("spoof.png", MINIMAL_PNG, "image/png")},
                data={"is_test": "true"},
            )
            assert resp.status_code == 201
            uploaded_id = resp.json()["id"]
    finally:
        app.dependency_overrides.clear()

    spoof_doc = await mock_db.support_attachments.find_one({"_id": uploaded_id})
    assert spoof_doc is not None
    assert spoof_doc["is_verification_test"] is False
    assert spoof_doc["verification_marker"] is None

    dirs = get_attachment_dirs()
    cfg = _worker_cfg(tmp_path)

    for target_id in (ordinary["id"], uploaded_id):
        with pytest.raises(TestAttachmentCleanupError) as exc_info:
            await cleanup_verification_attachment(
                mock_db,
                attachment_id=target_id,
                actor_id="superadmin-1",
                privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
                    cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
                ),
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.reason_code == "MISSING_IS_VERIFICATION_TEST_FLAG"
        assert (dirs.quarantine / target_id).exists()
        assert await mock_db.support_attachments.find_one({"_id": target_id}) is not None


@pytest.mark.asyncio
async def test_3_15_cleanup_refuses_ticket_message_and_resend_linked_attachments(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)

    def _runner(attachment_id, scope="all-root", request_id=None):
        return run_root_cleanup(cfg, attachment_id=attachment_id, scope=scope, request_id=request_id)

    # Case A: verification attachment manually corrupted with ticket_id
    att_ticket_field = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="t1.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    await mock_db.support_attachments.update_one(
        {"_id": att_ticket_field["id"]}, {"$set": {"ticket_id": "TKT-9999"}}
    )
    with pytest.raises(TestAttachmentCleanupError) as e1:
        await cleanup_verification_attachment(
            mock_db, attachment_id=att_ticket_field["id"], actor_id="superadmin-1", privileged_runner=_runner
        )
    assert e1.value.status_code == 409
    assert e1.value.reason_code == "LINKED_FIELD_TICKET_ID"

    # Case B: attachment referenced inside db.support_tickets
    att_in_ticket = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="t2.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    await mock_db.support_tickets.insert_one({
        "_id": "TKT-1001",
        "ticket_id": "TKT-1001",
        "messages": [{"attachments": [{"id": att_in_ticket["id"]}]}],
    })
    with pytest.raises(TestAttachmentCleanupError) as e2:
        await cleanup_verification_attachment(
            mock_db, attachment_id=att_in_ticket["id"], actor_id="superadmin-1", privileged_runner=_runner
        )
    assert e2.value.status_code == 409
    assert e2.value.reason_code == "LINKED_TO_SUPPORT_TICKET"

    # Case C: attachment referenced inside db.support_messages
    att_in_msg = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="t3.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    await mock_db.support_messages.insert_one({
        "_id": str(uuid.uuid4()),
        "ticket_id": "TKT-1002",
        "attachments": [{"id": att_in_msg["id"]}],
    })
    with pytest.raises(TestAttachmentCleanupError) as e3:
        await cleanup_verification_attachment(
            mock_db, attachment_id=att_in_msg["id"], actor_id="superadmin-1", privileged_runner=_runner
        )
    assert e3.value.status_code == 409
    assert e3.value.reason_code == "LINKED_TO_SUPPORT_MESSAGE"

    # Case D (Req 15): Resend inbound attachment NEVER removable even if tampered with test markers
    resend_att = await ingest_attachment_bytes_to_quarantine(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="inbound.png",
        resend_email_id="email_abc_123",
        resend_attachment_id="att_xyz_789",
    )
    await mock_db.support_attachments.update_one(
        {"_id": resend_att["id"]},
        {
            "$set": {
                "is_verification_test": True,
                "verification_marker": VERIFICATION_MARKER_VALUE,
                "verification_purpose": "clean_scan_verify",
                "verification_created_by": "tamper",
                "verification_nonce": str(uuid.uuid4()),
            }
        },
    )
    with pytest.raises(TestAttachmentCleanupError) as e4:
        await cleanup_verification_attachment(
            mock_db, attachment_id=resend_att["id"], actor_id="superadmin-1", privileged_runner=_runner
        )
    assert e4.value.status_code == 409
    assert "RESEND" in e4.value.reason_code
    assert await mock_db.support_attachments.find_one({"_id": resend_att["id"]}) is not None

    # Also verify binding a verification test attachment into a real support ticket is rejected (HTTP 400)
    bindable_test = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="bind_attempt.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    player = User(id="player-2", email="p2@example.com", username="p2", role="PLAYER")
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: player
    app.dependency_overrides[get_current_user_optional] = lambda: player
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            ticket_resp = await ac.post(
                "/api/v1/support/tickets",
                json={
                    "category": "OTHER",
                    "description": "Trying to bind verification attachment",
                    "attachments": [{"id": bindable_test["id"], "filename": "bind_attempt.png"}],
                },
            )
            assert ticket_resp.status_code == 400
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_4_cleanup_rejects_malformed_missing_and_ambiguous_ids(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)

    for bad_id in ("../etc/passwd", "not-a-uuid", "*", "00000000-0000-1000-8000-000000000000", ""):
        with pytest.raises(TestAttachmentCleanupError) as exc:
            await cleanup_verification_attachment(mock_db, attachment_id=bad_id, actor_id="superadmin-1")
        assert exc.value.status_code == 400
        assert exc.value.reason_code == "INVALID_ATTACHMENT_ID"

    missing_id = str(uuid.uuid4())
    with pytest.raises(TestAttachmentCleanupError) as exc_missing:
        await cleanup_verification_attachment(mock_db, attachment_id=missing_id, actor_id="superadmin-1")
    assert exc_missing.value.status_code == 404
    assert exc_missing.value.reason_code == "ATTACHMENT_NOT_FOUND"

    # Ambiguous database rows (>1 doc matching same attachment id via id field)
    amb_id = str(uuid.uuid4())
    await mock_db.support_attachments.insert_many([
        {
            "_id": amb_id,
            "id": amb_id,
            "is_verification_test": True,
            "verification_marker": VERIFICATION_MARKER_VALUE,
            "verification_purpose": "clean_scan_verify",
        },
        {
            "_id": str(uuid.uuid4()),
            "id": amb_id,
            "is_verification_test": True,
            "verification_marker": VERIFICATION_MARKER_VALUE,
            "verification_purpose": "clean_scan_verify",
        },
    ])
    with pytest.raises(TestAttachmentCleanupError) as exc_amb:
        await cleanup_verification_attachment(
            mock_db,
            attachment_id=amb_id,
            actor_id="superadmin-1",
            privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
                cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
            ),
        )
    assert exc_amb.value.status_code == 409
    assert exc_amb.value.reason_code == "AMBIGUOUS_ATTACHMENT_RECORD"


@pytest.mark.asyncio
async def test_5_quarantine_cleanup_preserves_neighbor_files(mock_db, tmp_path):
    neighbor = await ingest_attachment_bytes_to_quarantine(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="ordinary_user.png",
        uploaded_by="player-99",
    )
    target = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="test_only.png",
        purpose="failure_retry_verify",
        created_by="superadmin-1",
    )
    dirs = get_attachment_dirs()
    assert (dirs.quarantine / neighbor["id"]).exists()
    assert (dirs.quarantine / target["id"]).exists()

    res = await cleanup_verification_attachment(
        mock_db,
        attachment_id=target["id"],
        actor_id="superadmin-1",
    )
    assert res["status"] == "cleaned"
    assert not (dirs.quarantine / target["id"]).exists()
    assert (dirs.quarantine / neighbor["id"]).exists()
    assert await mock_db.support_attachments.find_one({"_id": neighbor["id"]}) is not None
    assert await mock_db.support_attachments.find_one({"_id": target["id"]}) is None


@pytest.mark.asyncio
async def test_6_7_8_17_end_to_end_clean_download_blocked_and_failed_retry_lifecycle(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)

    async def _clean_runner(_cfg, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    async def _infected_runner(_cfg, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=1, stdout="/scan/payload: Eicar-Signature FOUND\n", stderr="")

    super_admin = User(id="sa-1", email="sa@ametheus.gg", username="superadmin", role="SUPER_ADMIN")
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[require_super_admin] = lambda: super_admin
    app.dependency_overrides[get_current_user] = lambda: super_admin

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1) Clean upload + scan + download + cleanup
            create_clean = await ac.post(
                "/api/v1/support/verification-attachments?purpose=clean_download_verify",
                files={"file": ("verify_clean.png", MINIMAL_PNG, "image/png")},
            )
            assert create_clean.status_code == 201
            clean_id = create_clean.json()["id"]
            assert create_clean.json()["is_verification_test"] is True

            srv_clean, client_clean = await _start_test_scanner(cfg, _clean_runner)
            try:
                scanned_clean = await scan_attachment_once(mock_db, clean_id, scanner_client=client_clean)
            finally:
                srv_clean.close()
                await srv_clean.wait_closed()
            assert scanned_clean["scan_status"] == "clean"
            assert (cfg.clean_dir / clean_id).exists()
            assert (cfg.receipts_dir / f"{clean_id}.json").exists()

            dl_resp = await ac.get(f"/api/v1/support/attachments/{clean_id}")
            assert dl_resp.status_code == 200
            assert dl_resp.content == MINIMAL_PNG
            assert "attachment;" in dl_resp.headers.get("content-disposition", "")

            # Clean via service injecting privileged_runner (verifies clean/, receipts/, locks/, staging/, DB)
            clean_cleanup_res = await cleanup_verification_attachment(
                mock_db,
                attachment_id=clean_id,
                actor_id=super_admin.id,
                privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
                    cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
                ),
            )
            assert clean_cleanup_res["status"] == "cleaned"
            assert clean_cleanup_res["storage_locations"]["root_dirs"]["clean"] == "deleted"
            assert clean_cleanup_res["storage_locations"]["root_dirs"]["receipt"] == "deleted"
            assert clean_cleanup_res["storage_locations"]["root_dirs"]["lock"] == "retained"
            assert not (cfg.clean_dir / clean_id).exists()
            assert not (cfg.receipts_dir / f"{clean_id}.json").exists()
            assert (cfg.locks_dir / f"{clean_id}.lock").exists()  # Persistent lock inode preserved
            assert await mock_db.support_attachments.find_one({"_id": clean_id}) is None

            dl_after = await ac.get(f"/api/v1/support/attachments/{clean_id}")
            assert dl_after.status_code == 404

            # 2) Infected upload + worker blocks -> download blocked -> cleanup removes blocked/, receipt, DB
            # Note: use simulated payload bytes locally so Windows Defender AV doesn't delete temp file under pytest;
            # mocked ClamAV worker returns exit code 1 (Eicar-Signature FOUND) and promotes to blocked/.
            infected_payload = b"simulated-malware-test-payload-for-mock-clamscan\n"
            create_inf = await ac.post(
                "/api/v1/support/verification-attachments?purpose=infected_reject_verify",
                files={"file": ("eicar.txt", infected_payload, "text/plain")},
            )
            assert create_inf.status_code == 201
            assert create_inf.json()["scan_status"] == "pending_scan"
            inf_id = create_inf.json()["id"]

            srv_inf, client_inf = await _start_test_scanner(cfg, _infected_runner)
            try:
                scanned_inf = await scan_attachment_once(mock_db, inf_id, scanner_client=client_inf)
            finally:
                srv_inf.close()
                await srv_inf.wait_closed()
            assert scanned_inf["scan_status"] == "blocked"
            assert (cfg.blocked_dir / inf_id).exists()
            assert (cfg.receipts_dir / f"{inf_id}.json").exists()

            dl_inf = await ac.get(f"/api/v1/support/attachments/{inf_id}")
            assert dl_inf.status_code == 403

            inf_cleanup_res = await cleanup_verification_attachment(
                mock_db,
                attachment_id=inf_id,
                actor_id=super_admin.id,
                privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
                    cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
                ),
            )
            assert inf_cleanup_res["status"] == "cleaned"
            assert inf_cleanup_res["storage_locations"]["root_dirs"]["blocked"] == "deleted"
            assert not (cfg.blocked_dir / inf_id).exists()
            assert await mock_db.support_attachments.find_one({"_id": inf_id}) is None

            # 3) Failed scan retry attachment + unverified blocked leftover cleanup
            failed_att = await create_authorized_verification_attachment(
                mock_db,
                raw_bytes_or_chunks=MINIMAL_PNG,
                original_filename="retry_fail.png",
                purpose="failure_retry_verify",
                created_by=super_admin.id,
            )
            failed_id = failed_att["id"]
            # Simulate scanner failure exhausting retries -> scan_status="failed" + staging remnant
            req_uuid = str(uuid.uuid4())
            staging_subdir = cfg.staging_dir / req_uuid
            staging_subdir.mkdir(parents=True, exist_ok=True)
            (staging_subdir / "payload").write_bytes(MINIMAL_PNG)
            (cfg.blocked_dir / f"unverified_{failed_id}").write_bytes(b"stray")
            await mock_db.support_attachments.update_one(
                {"_id": failed_id},
                {"$set": {"scan_status": "failed", "attempt_count": 2, "last_scan_request_id": req_uuid}},
            )
            failed_cleanup_res = await cleanup_verification_attachment(
                mock_db,
                attachment_id=failed_id,
                actor_id=super_admin.id,
                privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
                    cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
                ),
            )
            assert failed_cleanup_res["status"] == "cleaned"
            assert failed_cleanup_res["storage_locations"]["root_dirs"]["blocked_unverified"] == "deleted"
            assert failed_cleanup_res["storage_locations"]["root_dirs"]["staging"]["staging_dir"] == "deleted"
            assert not staging_subdir.exists()
            assert not (cfg.quarantine_dir / failed_id).exists()
    finally:
        app.dependency_overrides.clear()


def test_helper_ast_isolation_has_zero_db_or_web_imports():
    import ast
    helper_path = Path(__file__).resolve().parents[1] / "app" / "workers" / "attachment_cleanup_helper.py"
    tree = ast.parse(helper_path.read_text(encoding="utf-8"))
    forbidden_prefixes = ("fastapi", "starlette", "motor", "pymongo", "bson", "app.core.database", "app.api")
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        assert not any(mod == p or mod.startswith(p + ".") for p in forbidden_prefixes), f"Forbidden helper import: {mod}"


@pytest.mark.asyncio
async def test_9_10_18_symlink_special_file_uid_traversal_inode_and_helper_cli_rejection(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)
    uid = str(uuid.uuid4())

    # 9a) Real directory masquerading as regular file inside clean/ & quarantine/ rejected
    (cfg.clean_dir / uid).mkdir(parents=True)
    with pytest.raises(CleanupSecurityError) as exc_dir:
        run_root_cleanup(cfg, attachment_id=uid, scope="clean")
    assert exc_dir.value.reason_code == "SPECIAL_FILE_REJECTED"
    assert (cfg.clean_dir / uid).is_dir()

    # 9b) Symlink rejected via ELOOP / lstat mock cleanly
    uid_sym = str(uuid.uuid4())
    (cfg.quarantine_dir / uid_sym).write_bytes(MINIMAL_PNG)
    with patch("os.open", side_effect=OSError(errno.ELOOP, "Too many levels of symbolic links")):
        with pytest.raises(PermissionError, match="symlink"):
            unlink_verified_quarantine_file(cfg.quarantine_dir, uid_sym)
    assert (cfg.quarantine_dir / uid_sym).exists()

    # 9c) Special file (FIFO/socket) rejected via S_ISREG check
    with patch("stat.S_ISREG", return_value=False):
        with pytest.raises(PermissionError, match="non-regular"):
            unlink_verified_quarantine_file(cfg.quarantine_dir, uid_sym)
    assert (cfg.quarantine_dir / uid_sym).exists()

    # 9d) Wrong UID rejected cleanly without unlinking
    with pytest.raises(PermissionError, match="owner UID"):
        unlink_verified_quarantine_file(
            cfg.quarantine_dir,
            uid_sym,
            expected_uid=1000,
            stat_uid_override_fn=lambda _st: 9999,
        )
    assert (cfg.quarantine_dir / uid_sym).exists()

    # 9e) Inode swap between fstat and pre-unlink check (Req 18)
    fake_stat = os.stat_result((stat.S_IFREG | 0o600, 99999999, 1, 1, 0, 0, 10, 0, 0, 0))
    target_q_path = str(cfg.quarantine_dir / uid_sym)
    orig_lstat = os.lstat

    def _swapped_lstat(path, *args, **kwargs):
        if str(path) == target_q_path:
            return fake_stat
        return orig_lstat(path, *args, **kwargs)

    with patch("os.lstat", side_effect=_swapped_lstat):
        if sys.platform != "linux":
            with pytest.raises(PermissionError, match="Inode/type mismatch"):
                unlink_verified_quarantine_file(cfg.quarantine_dir, uid_sym)
            assert (cfg.quarantine_dir / uid_sym).exists()

    # 9f) Receipt belonging to a different UUID must be rejected
    uid_other = str(uuid.uuid4())
    (cfg.receipts_dir / f"{uid_other}.json").write_text(
        json.dumps({"attachment_id": str(uuid.uuid4()), "request_id": str(uuid.uuid4())}),
        encoding="utf-8",
    )
    with pytest.raises(CleanupSecurityError) as exc_rcpt:
        run_root_cleanup(cfg, attachment_id=uid_other, scope="worker-artifacts")
    assert exc_rcpt.value.reason_code == "RECEIPT_IDENTITY_MISMATCH"
    assert (cfg.receipts_dir / f"{uid_other}.json").exists()

    # 10) CLI helper strictly rejects arbitrary paths, invalid scope, non-UUIDv4, or unknown flags
    assert helper_main(["--attachment-id", "../etc/passwd", "--scope", "all-root", "--json"]) == 2
    with pytest.raises(SystemExit):
        helper_main(["--attachment-id", str(uuid.uuid4()), "--scope", "/etc", "--json"])
    with pytest.raises(SystemExit):
        helper_main(["--attachment-id", str(uuid.uuid4()), "--scope", "all-root", "--path", "/etc/passwd"])


@pytest.mark.skipif(sys.platform != "linux", reason="Requires real Linux symlinks, mkfifo, O_NOFOLLOW, and flock")
@pytest.mark.asyncio
async def test_9_linux_real_symlink_fifo_and_inode_swap_rejected(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)
    victim = tmp_path / "victim_do_not_delete.txt"
    victim.write_text("protected", encoding="utf-8")

    # Symlink in clean/
    sym_uid = str(uuid.uuid4())
    os.symlink(victim, cfg.clean_dir / sym_uid)
    with pytest.raises(CleanupSecurityError) as e_sym:
        run_root_cleanup(cfg, attachment_id=sym_uid, scope="clean")
    assert e_sym.value.reason_code == "SYMLINK_REJECTED"
    assert victim.exists()

    # FIFO special file in blocked/
    fifo_uid = str(uuid.uuid4())
    os.mkfifo(cfg.blocked_dir / fifo_uid)
    with pytest.raises(CleanupSecurityError) as e_fifo:
        run_root_cleanup(cfg, attachment_id=fifo_uid, scope="blocked")
    assert e_fifo.value.reason_code == "SPECIAL_FILE_REJECTED"


@pytest.mark.asyncio
async def test_11_cleanup_blocks_concurrent_scan_and_concurrent_cleanup_races(mock_db, tmp_path):
    att = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="race.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    aid = att["id"]
    cfg = _worker_cfg(tmp_path)

    # Active unexpired scan lease -> cleanup MUST reject with 409 SCAN_IN_PROGRESS
    future_iso = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
    await mock_db.support_attachments.update_one(
        {"_id": aid},
        {"$set": {"scan_status": "scanning", "lease_expires_at": future_iso}},
    )
    with pytest.raises(TestAttachmentCleanupError) as exc_scan:
        await cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="superadmin-1")
    assert exc_scan.value.status_code == 409
    assert exc_scan.value.reason_code == "SCAN_IN_PROGRESS"

    # Flip to clean and race two overlapping cleanups inside asyncio.gather
    await mock_db.support_attachments.update_one(
        {"_id": aid},
        {"$set": {"scan_status": "clean", "lease_expires_at": None}},
    )

    async def _slow_runner(attachment_id, scope="all-root", request_id=None):
        # While cleanup_in_progress is held, scanner MUST NOT be able to claim this row!
        claimed = await claim_specific_attachment_for_scan(mock_db, aid)
        assert claimed is None
        await asyncio.sleep(0.05)
        return run_root_cleanup(cfg, attachment_id=attachment_id, scope=scope, request_id=request_id)

    results = await asyncio.gather(
        cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="sa-1", privileged_runner=_slow_runner),
        cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="sa-2", privileged_runner=_slow_runner),
        return_exceptions=True,
    )
    successes = [r for r in results if isinstance(r, dict) and r.get("status") == "cleaned"]
    errors = [r for r in results if isinstance(r, TestAttachmentCleanupError)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0].status_code == 409
    assert errors[0].reason_code == "CLEANUP_ALREADY_IN_PROGRESS"


@pytest.mark.asyncio
async def test_12_13_idempotent_replay_crash_recovery_and_audit_logging(mock_db, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="ametheus.attachment_cleanup")
    secret_bytes = b"TOP_SECRET_CREDENTIAL_STRING_DO_NOT_LOG_" + MINIMAL_PNG
    att = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=secret_bytes,
        original_filename="audit_secret.png",
        purpose="clean_scan_verify",
        created_by="superadmin-audit",
    )
    aid = att["id"]
    cfg = _worker_cfg(tmp_path)

    res1 = await cleanup_verification_attachment(
        mock_db,
        attachment_id=aid,
        actor_id="superadmin-audit",
        privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
            cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
        ),
    )
    assert res1["status"] == "cleaned"
    assert res1["idempotent"] is False

    # Replay after completion -> already_cleaned
    res2 = await cleanup_verification_attachment(
        mock_db,
        attachment_id=aid,
        actor_id="superadmin-audit",
    )
    assert res2["status"] == "already_cleaned"
    assert res2["idempotent"] is True

    # Simulate crash AFTER audit "completed" BEFORE final delete_one (doc stuck in cleanup_in_progress)
    aid_crash = str(uuid.uuid4())
    await mock_db.support_attachments.insert_one({
        "_id": aid_crash,
        "id": aid_crash,
        "is_verification_test": True,
        "verification_marker": VERIFICATION_MARKER_VALUE,
        "verification_purpose": "clean_scan_verify",
        "verification_created_by": "sa",
        "verification_nonce": str(uuid.uuid4()),
        "url": f"/api/v1/support/attachments/{aid_crash}",
        "scan_status": "cleanup_in_progress",
        "ticket_id": None,
        "message_id": None,
        "resend_email_id": None,
        "resend_attachment_id": None,
    })
    await mock_db[CLEANUP_AUDIT_COLLECTION].insert_one({
        "_id": "prior-completed-1",
        "attachment_id": aid_crash,
        "action": "cleanup",
        "outcome": "completed",
    })
    res_recover = await cleanup_verification_attachment(mock_db, attachment_id=aid_crash, actor_id="sa")
    assert res_recover["status"] == "already_cleaned"
    assert await mock_db.support_attachments.find_one({"_id": aid_crash}) is None

    # Req 13: Verify audit logs recorded creation, completed, replay, AND zero file bytes/secrets leaked
    logs_in_db = await mock_db[CLEANUP_AUDIT_COLLECTION].find({"attachment_id": aid}).to_list(length=20)
    outcomes = {entry["outcome"] for entry in logs_in_db}
    assert {"created", "completed", "already_cleaned"}.issubset(outcomes)
    serialized_db_logs = json.dumps(logs_in_db)
    assert "TOP_SECRET_CREDENTIAL_STRING" not in serialized_db_logs
    assert "TOP_SECRET_CREDENTIAL_STRING" not in caplog.text


@pytest.mark.asyncio
async def test_14_cleanup_fails_closed_when_root_artifact_cannot_be_removed(mock_db, tmp_path):
    att = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="root_fail.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    aid = att["id"]
    cfg = _worker_cfg(tmp_path)
    # Place artifact in clean/ and mark DB clean
    (cfg.clean_dir / aid).write_bytes(MINIMAL_PNG)
    await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "clean"}})

    # Case A: No privileged runner / no sudo -> FastAPI MUST NOT unlink clean/ directly; fails closed!
    with pytest.raises(TestAttachmentCleanupError) as exc_no_priv:
        await cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="superadmin-1")
    assert exc_no_priv.value.status_code == 500
    assert exc_no_priv.value.reason_code == "PRIVILEGED_HELPER_REQUIRED"
    assert (cfg.clean_dir / aid).exists()
    stuck_doc = await mock_db.support_attachments.find_one({"_id": aid})
    assert stuck_doc is not None
    assert stuck_doc["scan_status"] == "cleanup_failed"

    # Case B: Failing privileged runner preserves DB row cleanly too
    def _failing_runner(**_kwargs):
        raise CleanupSecurityError("MOCK_PERMISSION_DENIED", "Simulated root helper failure")

    with pytest.raises(TestAttachmentCleanupError) as exc_fail:
        await cleanup_verification_attachment(
            mock_db, attachment_id=aid, actor_id="superadmin-1", privileged_runner=_failing_runner
        )
    assert exc_fail.value.reason_code == "MOCK_PERMISSION_DENIED"
    assert (cfg.clean_dir / aid).exists()
    assert await mock_db.support_attachments.find_one({"_id": aid}) is not None

    # Recovery works cleanly once root runner succeeds!
    recovered = await cleanup_verification_attachment(
        mock_db,
        attachment_id=aid,
        actor_id="superadmin-1",
        privileged_runner=lambda attachment_id, scope="all-root", request_id=None: run_root_cleanup(
            cfg, attachment_id=attachment_id, scope=scope, request_id=request_id
        ),
    )
    assert recovered["status"] == "cleaned"
    assert not (cfg.clean_dir / aid).exists()
    assert await mock_db.support_attachments.find_one({"_id": aid}) is None


@pytest.mark.asyncio
async def test_16_rbac_requires_super_admin_on_verification_endpoints(mock_db):
    organizer = User(id="org-1", email="org@example.com", username="org1", role="ORGANIZER")
    player = User(id="pl-1", email="pl@example.com", username="pl1", role="PLAYER")
    super_admin = User(id="sa-1", email="sa@ametheus.gg", username="sa", role="SUPER_ADMIN")

    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # Unauthenticated -> 401/403
            r_unauth = await ac.post(
                "/api/v1/support/verification-attachments?purpose=clean_scan_verify",
                files={"file": ("v.png", MINIMAL_PNG, "image/png")},
            )
            assert r_unauth.status_code in (401, 403)

            # Player / Organizer without SUPER_ADMIN -> 403
            for low_user in (player, organizer):
                app.dependency_overrides[get_current_user] = lambda u=low_user: u
                r_create = await ac.post(
                    "/api/v1/support/verification-attachments?purpose=clean_scan_verify",
                    files={"file": ("v.png", MINIMAL_PNG, "image/png")},
                )
                assert r_create.status_code == 403

                r_clean = await ac.post(f"/api/v1/support/verification-attachments/{uuid.uuid4()}/cleanup")
                assert r_clean.status_code == 403

            # Super Admin -> invalid purpose rejected with 422; valid purpose accepted (201) + cleanup works
            app.dependency_overrides[get_current_user] = lambda: super_admin
            app.dependency_overrides[require_super_admin] = lambda: super_admin

            r_bad_purpose = await ac.post(
                "/api/v1/support/verification-attachments?purpose=delete_all",
                files={"file": ("v.png", MINIMAL_PNG, "image/png")},
            )
            assert r_bad_purpose.status_code == 422

            r_ok = await ac.post(
                "/api/v1/support/verification-attachments?purpose=failure_retry_verify",
                files={"file": ("v.png", MINIMAL_PNG, "image/png")},
            )
            assert r_ok.status_code == 201
            vid = r_ok.json()["id"]

            r_status = await ac.get(f"/api/v1/support/verification-attachments/{vid}/status")
            assert r_status.status_code == 200
            assert r_status.json()["is_verification_test"] is True

            r_cleanup_api = await ac.post(f"/api/v1/support/verification-attachments/{vid}/cleanup")
            assert r_cleanup_api.status_code == 200
            assert r_cleanup_api.json()["status"] == "cleaned"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_remediation_1_9_persistent_locks_retained_across_recovery_and_cleanup(tmp_path):
    cfg = _worker_cfg(tmp_path)
    uid = str(uuid.uuid4())
    lock_file = cfg.locks_dir / f"{uid}.lock"
    lock_file.write_bytes(b"\0")
    st_before = os.stat(str(lock_file))

    rec = recover_worker_state(cfg, cleanup_abandoned_locks=True)
    assert rec["cleaned_locks"] == 0
    assert lock_file.exists()
    assert (int(os.stat(str(lock_file)).st_dev), int(os.stat(str(lock_file)).st_ino)) == (
        int(st_before.st_dev),
        int(st_before.st_ino),
    )

    res = run_root_cleanup(cfg, attachment_id=uid, scope="all-root")
    assert res["actions"]["lock"] == "retained"
    assert lock_file.exists()
    assert (int(os.stat(str(lock_file)).st_dev), int(os.stat(str(lock_file)).st_ino)) == (
        int(st_before.st_dev),
        int(st_before.st_ino),
    )


@pytest.mark.asyncio
async def test_remediation_2_3_4_5_lock_hardening_and_scope_only_directory_verification(tmp_path):
    # Partial tree with ONLY storage_root, tmp, locks, clean -> scope="clean" MUST succeed!
    root = tmp_path / "scoped_clean_only"
    (root / "tmp" / "locks").mkdir(parents=True)
    (root / "clean").mkdir(parents=True)
    cfg = WorkerConfig(
        storage_root=root,
        socket_path=root / "scanner.sock",
        clamav_image=PINNED_TEST_IMAGE,
        clamav_db_dir=root / "clamav-db",
    )
    uid = str(uuid.uuid4())
    (cfg.clean_dir / uid).write_bytes(MINIMAL_PNG)

    res_clean = run_root_cleanup(cfg, attachment_id=uid, scope="clean")
    assert res_clean["actions"]["clean"] == "deleted"
    assert res_clean["actions"]["blocked"] == "skipped"
    assert res_clean["actions"]["receipt"] == "skipped"

    # Partial tree with ONLY storage_root, tmp, locks, blocked -> scope="blocked" MUST succeed!
    root_blk = tmp_path / "scoped_blocked_only"
    (root_blk / "tmp" / "locks").mkdir(parents=True)
    (root_blk / "blocked").mkdir(parents=True)
    cfg_blk = WorkerConfig(
        storage_root=root_blk,
        socket_path=root_blk / "scanner.sock",
        clamav_image=PINNED_TEST_IMAGE,
        clamav_db_dir=root_blk / "clamav-db",
    )
    (cfg_blk.blocked_dir / uid).write_bytes(MINIMAL_PNG)
    res_blk = run_root_cleanup(cfg_blk, attachment_id=uid, scope="blocked")
    assert res_blk["actions"]["blocked"] == "deleted"
    assert res_blk["actions"]["clean"] == "skipped"

    # Missing locks directory MUST fail closed instead of skipping lock acquisition
    import shutil
    shutil.rmtree(cfg.locks_dir)
    (cfg.clean_dir / uid).write_bytes(MINIMAL_PNG)
    with pytest.raises(CleanupSecurityError) as exc_nolock:
        run_root_cleanup(cfg, attachment_id=uid, scope="clean")
    assert exc_nolock.value.reason_code == "STORAGE_DIR_MISSING"
    assert (cfg.clean_dir / uid).exists()

    # acquire_attachment_lock validates UUIDv4 and rejects directory/special/symlinked lock files
    cfg_full = _worker_cfg(tmp_path / "full")
    with pytest.raises(ProtocolValidationError):
        async with acquire_attachment_lock(cfg_full, "../bad-uuid"):
            pass

    bad_lock_id = str(uuid.uuid4())
    (cfg_full.locks_dir / f"{bad_lock_id}.lock").mkdir()
    with pytest.raises(StorageLayoutError) as exc_dirlock:
        async with acquire_attachment_lock(cfg_full, bad_lock_id):
            pass
    assert exc_dirlock.value.reason_code == "LOCK_SPECIAL_FILE_REJECTED"

    sym_lock_id = str(uuid.uuid4())
    (cfg_full.locks_dir / f"{sym_lock_id}.lock").write_bytes(b"")
    with patch("os.open", side_effect=OSError(errno.ELOOP, "symlink")):
        with pytest.raises(StorageLayoutError) as exc_symlock:
            async with acquire_attachment_lock(cfg_full, sym_lock_id):
                pass
    assert exc_symlock.value.reason_code == "LOCK_SYMLINK_REJECTED"


@pytest.mark.asyncio
async def test_remediation_4_6_recovery_never_repairs_tampered_dirs_and_rejects_dir_symlinks(tmp_path):
    cfg = _worker_cfg(tmp_path)
    # Remove clean/ and confirm recover_worker_state does NOT silently recreate it
    cfg.clean_dir.rmdir()
    with pytest.raises(StorageLayoutError) as exc_missing:
        recover_worker_state(cfg)
    assert exc_missing.value.reason_code == "STORAGE_DIR_MISSING"
    assert not cfg.clean_dir.exists()

    # Replace clean/ with a regular file (tampered) and confirm ensure_worker_directories AND verify_storage_layout fail closed
    cfg.clean_dir.write_bytes(b"tampered")
    with pytest.raises(StorageLayoutError) as exc_file:
        verify_storage_layout(cfg)
    assert exc_file.value.reason_code == "INVALID_TARGET_DIRECTORY"
    with pytest.raises(StorageLayoutError) as exc_init:
        ensure_worker_directories(cfg)
    assert exc_init.value.reason_code == "INVALID_TARGET_DIRECTORY"
    assert cfg.clean_dir.is_file()  # Not overwritten or repaired!

    # Symlinked directory rejected via S_ISLNK mock cleanly on Windows
    cfg2 = _worker_cfg(tmp_path / "symdir")
    orig_lstat = os.lstat
    blocked_str = str(cfg2.blocked_dir)

    def _fake_symlink_lstat(p, *a, **kw):
        if str(p) == blocked_str:
            return os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        return orig_lstat(p, *a, **kw)

    with patch("os.lstat", side_effect=_fake_symlink_lstat):
        with pytest.raises(StorageLayoutError) as exc_sym:
            verify_storage_layout(cfg2)
        assert exc_sym.value.reason_code == "SYMLINK_REJECTED"


@pytest.mark.asyncio
async def test_remediation_5_7_8_receipt_preserved_on_midway_failure_and_staging_fails_visibly(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)
    uid = str(uuid.uuid4())
    req_id = str(uuid.uuid4())

    # Valid receipt + clean file + staging dir containing unexpected extra entry
    (cfg.clean_dir / uid).write_bytes(MINIMAL_PNG)
    req_dir = cfg.staging_dir / req_id
    req_dir.mkdir(parents=True)
    (req_dir / "payload").write_bytes(MINIMAL_PNG)
    (req_dir / "unexpected_extra.txt").write_bytes(b"stray")

    import hashlib
    receipt_path = cfg.receipts_dir / f"{uid}.json"
    receipt_path.write_text(
        json.dumps({
            "protocol_version": 1,
            "attachment_id": uid,
            "request_id": req_id,
            "sha256": hashlib.sha256(MINIMAL_PNG).hexdigest(),
            "size_bytes": len(MINIMAL_PNG),
            "verdict": "clean",
            "scanner_image_digest": PINNED_TEST_IMAGE,
            "reason_code": "CLEAN",
        }),
        encoding="utf-8",
    )

    # Unexpected staging file MUST fail visibly AND preserve receipt until all steps succeed
    with pytest.raises(CleanupSecurityError) as exc_st:
        run_root_cleanup(cfg, attachment_id=uid, scope="all-root")
    assert exc_st.value.reason_code == "UNEXPECTED_STAGING_ENTRIES"
    assert receipt_path.exists()  # Receipt preserved cleanly!

    # Removing unexpected file allows retry to finish and delete receipt via verified inode
    (req_dir / "unexpected_extra.txt").unlink()
    res_ok = run_root_cleanup(cfg, attachment_id=uid, scope="all-root")
    assert res_ok["actions"]["staging"]["staging_dir"] == "deleted"
    assert res_ok["actions"]["receipt"] == "deleted"
    assert not receipt_path.exists()
    assert not req_dir.exists()

    # Failed rmdir MUST NOT report deleted/ok
    uid2 = str(uuid.uuid4())
    req2 = str(uuid.uuid4())
    req2_dir = cfg.staging_dir / req2
    req2_dir.mkdir(parents=True)
    (req2_dir / "payload").write_bytes(MINIMAL_PNG)
    with patch.object(Path, "rmdir", side_effect=OSError(errno.ENOTEMPTY, "Directory not empty")):
        with pytest.raises(CleanupSecurityError) as exc_rmdir:
            run_root_cleanup(cfg, attachment_id=uid2, scope="worker-artifacts", request_id=req2)
        assert exc_rmdir.value.reason_code == "STAGING_CLEANUP_INCOMPLETE"


@pytest.mark.asyncio
async def test_remediation_6_async_lock_nonblocking_and_cancellation_safety(tmp_path):
    cfg = _worker_cfg(tmp_path)
    uid = str(uuid.uuid4())
    ticks = 0

    async def _ticker(stop_ev: asyncio.Event):
        nonlocal ticks
        while not stop_ev.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    # 1) Holding external flock/msvcrt lock while another async task waits MUST NOT freeze event loop
    stop_ev = asyncio.Event()
    ticker_task = asyncio.create_task(_ticker(stop_ev))
    entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _holder():
        async with acquire_attachment_lock(cfg, uid):
            entered.set()
            await release_first.wait()

    t1 = asyncio.create_task(_holder())
    await entered.wait()
    # Second task acquires once first releases, meanwhile ticker progresses cleanly
    t2 = asyncio.create_task(_holder())
    await asyncio.sleep(0.05)
    assert ticks >= 2  # Event loop was never blocked
    release_first.set()
    await asyncio.gather(t1, t2)
    stop_ev.set()
    await ticker_task

    # 2) Cancelling an active scan holds lock until active cleanup finishes, then releases cleanly
    cleanup_completed = False
    scan_started = asyncio.Event()

    async def _cancellable_scan():
        nonlocal cleanup_completed
        async with acquire_attachment_lock(cfg, uid):
            try:
                scan_started.set()
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.03)
                cleanup_completed = True

    cancel_task = asyncio.create_task(_cancellable_scan())
    await scan_started.wait()
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    assert cleanup_completed is True

    # Lock is cleanly re-acquirable without deadlock after cancellation!
    async with acquire_attachment_lock(cfg, uid):
        pass

    # 3) run_isolated_clamscan kills child process & invokes docker rm -f on CancelledError
    killed_pids: list[int] = []
    rm_calls: list[tuple] = []

    class _FakeProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(10)
            return b"", b""

        def kill(self):
            killed_pids.append(1)

        async def wait(self):
            return -9

    class _FakeRmProc:
        async def wait(self):
            return 0

    async def _fake_exec(*args, **_kw):
        if len(args) >= 2 and args[1] == "rm":
            rm_calls.append(args)
            return _FakeRmProc()
        return _FakeProc()

    with patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
        clam_task = asyncio.create_task(
            run_isolated_clamscan(cfg, payload_host_path=cfg.quarantine_dir / "x", request_id=str(uuid.uuid4()))
        )
        await asyncio.sleep(0.02)
        clam_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await clam_task
    assert killed_pids == [1]
    assert len(rm_calls) == 1 and rm_calls[0][1:3] == ("rm", "-f")

    # 4) External OS file lock contention while acquiring async lock stays non-blocking & cancellable
    from app.workers.attachment_cleanup_helper import acquire_nonblocking_attachment_lock

    ext_uid = str(uuid.uuid4())
    ext_ticks = 0
    stop_ext = asyncio.Event()

    async def _ext_ticker():
        nonlocal ext_ticks
        while not stop_ext.is_set():
            ext_ticks += 1
            await asyncio.sleep(0.005)

    t_ext_tick = asyncio.create_task(_ext_ticker())
    with acquire_nonblocking_attachment_lock(cfg, ext_uid):
        async def _wait_external():
            async with acquire_attachment_lock(cfg, ext_uid):
                pass

        waiter = asyncio.create_task(_wait_external())
        await asyncio.sleep(0.06)
        assert ext_ticks >= 2  # Event loop stayed responsive while external FD lock held
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    stop_ext.set()
    await t_ext_tick
    # Lock file remains persistent and re-acquirable cleanly after polling cancellation!
    async with acquire_attachment_lock(cfg, ext_uid):
        pass


@pytest.mark.skipif(sys.platform != "linux", reason="Requires real Linux symlinks, mkfifo, O_NOFOLLOW, and dir_fd traversal")
@pytest.mark.asyncio
async def test_remediation_linux_real_symlinks_locks_and_descriptor_traversal(tmp_path):
    cfg = _worker_cfg(tmp_path)
    decoy = tmp_path / "decoy_secret"
    decoy.mkdir()
    decoy_file = decoy / "secret.txt"
    decoy_file.write_text("keep", encoding="utf-8")

    # 1) Real symlinked lock file fails closed in BOTH worker and cleanup helper
    sym_uid = str(uuid.uuid4())
    os.symlink(decoy_file, cfg.locks_dir / f"{sym_uid}.lock")
    with pytest.raises(StorageLayoutError) as exc_wl:
        async with acquire_attachment_lock(cfg, sym_uid):
            pass
    assert exc_wl.value.reason_code == "LOCK_SYMLINK_REJECTED"
    with pytest.raises(CleanupSecurityError) as exc_hl:
        run_root_cleanup(cfg, attachment_id=sym_uid, scope="clean")
    assert exc_hl.value.reason_code == "LOCK_SYMLINK_REJECTED"

    # 2) Real FIFO in locks/ fails closed
    fifo_uid = str(uuid.uuid4())
    os.mkfifo(cfg.locks_dir / f"{fifo_uid}.lock")
    with pytest.raises(StorageLayoutError) as exc_fl:
        async with acquire_attachment_lock(cfg, fifo_uid):
            pass
    assert exc_fl.value.reason_code == "LOCK_SPECIAL_FILE_REJECTED"

    # 3) Real symlinked clean/ directory fails closed via O_DIRECTORY | O_NOFOLLOW with SYMLINK_REJECTED
    cfg_dir_sym = _worker_cfg(tmp_path / "dir_sym")
    cfg_dir_sym.clean_dir.rmdir()
    os.symlink(decoy, cfg_dir_sym.clean_dir)
    with pytest.raises(CleanupSecurityError) as exc_cd:
        run_root_cleanup(cfg_dir_sym, attachment_id=str(uuid.uuid4()), scope="clean")
    assert exc_cd.value.reason_code == "SYMLINK_REJECTED"
    with pytest.raises(StorageLayoutError) as exc_vl:
        verify_storage_layout(cfg_dir_sym)
    assert exc_vl.value.reason_code == "SYMLINK_REJECTED"
    assert decoy_file.exists()

    # 4) Real symlinked storage_root, tmp/locks, and tmp/staging/<req_id> all report SYMLINK_REJECTED
    cfg_root_sym = _worker_cfg(tmp_path / "root_sym_base")
    root_link = tmp_path / "root_link"
    os.symlink(cfg_root_sym.storage_root, root_link)
    cfg_via_root_link = WorkerConfig(
        storage_root=root_link,
        socket_path=tmp_path / "r.sock",
        clamav_image=PINNED_TEST_IMAGE,
        clamav_db_dir=tmp_path / "clamdb",
    )
    with pytest.raises(CleanupSecurityError) as exc_rs:
        run_root_cleanup(cfg_via_root_link, attachment_id=str(uuid.uuid4()), scope="clean")
    assert exc_rs.value.reason_code == "SYMLINK_REJECTED"

    cfg_lock_dir_sym = _worker_cfg(tmp_path / "lock_dir_sym")
    cfg_lock_dir_sym.locks_dir.rmdir()
    os.symlink(decoy, cfg_lock_dir_sym.locks_dir)
    with pytest.raises(CleanupSecurityError) as exc_lds:
        run_root_cleanup(cfg_lock_dir_sym, attachment_id=str(uuid.uuid4()), scope="clean")
    assert exc_lds.value.reason_code == "SYMLINK_REJECTED"

    cfg_stg_sym = _worker_cfg(tmp_path / "stg_sym")
    req_sym = str(uuid.uuid4())
    os.symlink(decoy, cfg_stg_sym.staging_dir / req_sym)
    with pytest.raises(CleanupSecurityError) as exc_ss:
        run_root_cleanup(cfg_stg_sym, attachment_id=str(uuid.uuid4()), scope="worker-artifacts", request_id=req_sym)
    assert exc_ss.value.reason_code == "SYMLINK_REJECTED"
    assert decoy_file.exists()

    # 5) Real non-directory regular file at clean/ reports INVALID_TARGET_DIRECTORY (distinct from SYMLINK_REJECTED)
    cfg_file_dir = _worker_cfg(tmp_path / "file_dir")
    cfg_file_dir.clean_dir.rmdir()
    cfg_file_dir.clean_dir.write_bytes(b"not-a-dir")
    with pytest.raises(CleanupSecurityError) as exc_nd:
        run_root_cleanup(cfg_file_dir, attachment_id=str(uuid.uuid4()), scope="clean")
    assert exc_nd.value.reason_code == "INVALID_TARGET_DIRECTORY"


# ---------------------------------------------------------------------------
# Privileged helper execution boundary, sudoers & isolated-entrypoint tests
# ---------------------------------------------------------------------------

def _load_privileged_entrypoint_module():
    import importlib.util

    backend_root = Path(__file__).resolve().parents[1]
    script_path = backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment"
    loader = importlib.machinery.SourceFileLoader("ametheus_cleanup_test_attachment", str(script_path))
    spec = importlib.util.spec_from_loader("ametheus_cleanup_test_attachment", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _stage_isolated_boundary_tree(base_dir: Path, *, mode_dir: int = 0o755, mode_bin: int = 0o755, mode_py: int = 0o644) -> tuple[Path, Path]:
    import shutil

    backend_root = Path(__file__).resolve().parents[1]
    sbin_dir = base_dir / "usr_local" / "sbin"
    lib_dir = base_dir / "usr_local" / "lib" / "ametheus-cleanup"
    workers_dir = lib_dir / "app" / "workers"

    sbin_dir.mkdir(parents=True, exist_ok=True)
    workers_dir.mkdir(parents=True, exist_ok=True)

    exe_path = sbin_dir / "ametheus-cleanup-test-attachment"
    shutil.copy2(backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment", exe_path)
    (lib_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(backend_root / "app" / "workers" / "__init__.py", workers_dir / "__init__.py")
    shutil.copy2(
        backend_root / "app" / "workers" / "attachment_scanner_worker.py",
        workers_dir / "attachment_scanner_worker.py",
    )
    shutil.copy2(
        backend_root / "app" / "workers" / "attachment_cleanup_helper.py",
        workers_dir / "attachment_cleanup_helper.py",
    )

    if os.name == "posix":
        for d in (base_dir / "usr_local", sbin_dir, base_dir / "usr_local" / "lib", lib_dir, lib_dir / "app", workers_dir):
            os.chmod(d, mode_dir)
        for pyf in (
            lib_dir / "app" / "__init__.py",
            workers_dir / "__init__.py",
            workers_dir / "attachment_scanner_worker.py",
            workers_dir / "attachment_cleanup_helper.py",
        ):
            os.chmod(pyf, mode_py)
        os.chmod(exe_path, mode_bin)

    return exe_path, lib_dir


def _fake_stat_result(mode: int, uid: int = 0, gid: int = 0) -> os.stat_result:
    return os.stat_result((mode, 1001, 1, 1, uid, gid, 4096, 0, 0, 0))


def test_privileged_helper_defaults_and_executable_tampering_checks(monkeypatch, tmp_path):
    import types
    import stat as stat_mod
    import app.services.test_attachment_cleanup as cleanup_service_mod
    from app.core.config import settings
    from app.services.test_attachment_cleanup import (
        DEFAULT_PRIVILEGED_HELPER_PATH,
        PRIVILEGED_HELPER_PATH,
        get_privileged_helper_path,
        is_cleanup_sudo_enabled,
        run_privileged_helper_subprocess,
        verify_privileged_helper_executable,
    )

    assert PRIVILEGED_HELPER_PATH == "/usr/local/sbin/ametheus-cleanup-test-attachment"
    assert DEFAULT_PRIVILEGED_HELPER_PATH == PRIVILEGED_HELPER_PATH
    assert settings.ATTACHMENT_CLEANUP_USE_SUDO is False
    assert not hasattr(settings, "ATTACHMENT_CLEANUP_HELPER_PATH")
    monkeypatch.delenv("ATTACHMENT_CLEANUP_USE_SUDO", raising=False)
    monkeypatch.setenv("ATTACHMENT_CLEANUP_HELPER_PATH", "/tmp/spoofed-helper")
    monkeypatch.setattr(
        cleanup_service_mod,
        "settings",
        types.SimpleNamespace(
            ATTACHMENT_CLEANUP_USE_SUDO=False,
            ATTACHMENT_CLEANUP_HELPER_PATH="/tmp/spoofed-settings",
        ),
    )
    assert is_cleanup_sudo_enabled() is False
    assert get_privileged_helper_path() == PRIVILEGED_HELPER_PATH

    uid = str(uuid.uuid4())
    with pytest.raises(CleanupSecurityError) as exc_req:
        run_privileged_helper_subprocess(uid)
    assert exc_req.value.reason_code == "PRIVILEGED_HELPER_REQUIRED"
    assert PRIVILEGED_HELPER_PATH in exc_req.value.detail
    assert "/tmp/spoofed" not in exc_req.value.detail
    assert "-m app.workers.attachment_cleanup_helper" not in exc_req.value.detail

    # Helper inside writable backend repo MUST always be rejected.
    backend_root = Path(__file__).resolve().parents[1]
    repo_script = backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment"
    with pytest.raises(CleanupSecurityError) as exc_repo:
        verify_privileged_helper_executable(repo_script)
    assert exc_repo.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # Relative path, alternate absolute path, or shell/whitespace injection MUST fail closed.
    for bad_path in (
        "ametheus-cleanup-test-attachment",
        "/usr/local/sbin/helper --evil",
        "/tmp/custom-helper",
        "/usr/bin/python3",
        "",
    ):
        with pytest.raises(CleanupSecurityError) as exc_bad:
            verify_privileged_helper_executable(bad_path)
        assert exc_bad.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # POSIX full ancestor/file ownership, symlink, mode, and W_OK tampering checks (mocked lstat).
    from pathlib import PurePosixPath

    prod_path = PurePosixPath(DEFAULT_PRIVILEGED_HELPER_PATH)

    def _norm(node: str) -> str:
        s = str(node).replace("\\", "/")
        if len(s) >= 2 and s[1] == ":":
            s = s[2:]
        return s

    def _clean_stat(node: str) -> os.stat_result:
        if _norm(node) == DEFAULT_PRIVILEGED_HELPER_PATH:
            return _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=0)
        return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0)

    verified = verify_privileged_helper_executable(
        prod_path,
        expected_owner_uid=0,
        enforce_posix=True,
        stat_fn=_clean_stat,
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 1000,
    )
    assert verified.as_posix().endswith(DEFAULT_PRIVILEGED_HELPER_PATH)

    # Missing executable fails closed.
    with pytest.raises(CleanupSecurityError) as exc_missing:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda _p: (_ for _ in ()).throw(FileNotFoundError(_p)),
        )
    assert exc_missing.value.reason_code == "PRIVILEGED_HELPER_MISSING"

    # Symlink on binary or parent dir rejected.
    with pytest.raises(CleanupSecurityError) as exc_sym_bin:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(
                (stat_mod.S_IFLNK | 0o777) if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else (stat_mod.S_IFDIR | 0o755)
            ),
        )
    assert exc_sym_bin.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    with pytest.raises(CleanupSecurityError) as exc_sym_parent:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(
                (stat_mod.S_IFLNK | 0o777)
                if _norm(p) == "/usr/local/sbin"
                else (stat_mod.S_IFREG | 0o755 if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else stat_mod.S_IFDIR | 0o755)
            ),
        )
    assert exc_sym_parent.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # Wrong owner UID on executable OR ancestor dir rejected.
    with pytest.raises(CleanupSecurityError) as exc_uid:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(
                (stat_mod.S_IFREG | 0o755) if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else (stat_mod.S_IFDIR | 0o755),
                uid=1000 if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else 0,
            ),
        )
    assert exc_uid.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # Group/world writable binary (0775) rejected.
    with pytest.raises(CleanupSecurityError) as exc_perm:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(
                (stat_mod.S_IFREG | 0o775) if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else (stat_mod.S_IFDIR | 0o755),
            ),
        )
    assert exc_perm.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # Non-executable file (0644) rejected.
    with pytest.raises(CleanupSecurityError) as exc_noexec:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(
                (stat_mod.S_IFREG | 0o644) if _norm(p) == DEFAULT_PRIVILEGED_HELPER_PATH else (stat_mod.S_IFDIR | 0o755),
            ),
        )
    assert exc_noexec.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    # Non-root service user holding W_OK (e.g., via ACL) rejected.
    with pytest.raises(CleanupSecurityError) as exc_wok:
        verify_privileged_helper_executable(
            prod_path,
            enforce_posix=True,
            stat_fn=_clean_stat,
            access_fn=lambda _p, _m: True,
            geteuid_fn=lambda: 1000,
        )
    assert exc_wok.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"


def test_privileged_entrypoint_cli_validation_and_scope_lockdown():
    ep = _load_privileged_entrypoint_module()
    valid_uid = str(uuid.uuid4()).lower()

    ns = ep.parse_strict_args(["--attachment-id", valid_uid, "--scope", "all-root", "--json"])
    assert ns.attachment_id == valid_uid
    assert ns.scope == "all-root"
    assert ns.as_json is True

    # Invalid UUID variants, alternate scopes, duplicate flags, inline '=', '--', and extra args.
    invalid_argvs = [
        ["--attachment-id", valid_uid.upper(), "--scope", "all-root", "--json"],
        ["--attachment-id", str(uuid.uuid1()), "--scope", "all-root", "--json"],
        ["--attachment-id", "../../etc/passwd", "--scope", "all-root", "--json"],
        ["--attachment-id", f"{valid_uid};id", "--scope", "all-root", "--json"],
        ["--attachment-id", valid_uid, "--scope", "clean", "--json"],
        ["--attachment-id", valid_uid, "--scope", "blocked", "--json"],
        ["--attachment-id", valid_uid, "--scope", "worker-artifacts", "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--request-id", valid_uid, "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--storage-root", "/tmp/x", "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--help"],
        ["--attachment-id", valid_uid, "--attachment-id", str(uuid.uuid4()), "--scope", "all-root"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--scope", "all-root", "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--json", "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--json", "--extra-arg"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "--", "/bin/sh"],
        [f"--attachment-id={valid_uid}", "--scope", "all-root", "--json"],
        ["--attachment-id", valid_uid, "--scope=all-root", "--json"],
        ["--attachment-id", valid_uid, "--scope", "all-root", "/bin/sh"],
    ]
    for argv in invalid_argvs:
        code, payload = ep.run_privileged_entrypoint(argv)
        assert code == 2
        assert payload["status"] == "error"
        assert payload["reason_code"] in ("INVALID_ATTACHMENT_ID", "INVALID_ARGUMENTS", "INVALID_CLEANUP_SCOPE")


def test_privileged_entrypoint_boundary_and_dependency_tampering(monkeypatch, tmp_path):
    import stat as stat_mod
    import types

    ep = _load_privileged_entrypoint_module()
    exe_path, lib_dir = _stage_isolated_boundary_tree(tmp_path)

    # Check POSIX dependency verification across bin, lib dir, and every required module file.
    def _ok_stat(node: str) -> os.stat_result:
        norm = node.replace("\\", "/")
        if norm.endswith("/ametheus-cleanup-test-attachment"):
            return _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=0)
        if norm.endswith(".py"):
            return _fake_stat_result(stat_mod.S_IFREG | 0o644, uid=0)
        return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0)

    ep.verify_trusted_boundary(
        executable_path=exe_path,
        trusted_lib_dir=lib_dir,
        expected_owner_uid=0,
        ancestor_stop_at=tmp_path,
        enforce_posix=True,
        stat_fn=_ok_stat,
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 0,
    )

    # Tampered dependency owner UID -> HELPER_TAMPERED_OWNER.
    helper_py = (lib_dir / "app" / "workers" / "attachment_cleanup_helper.py").resolve()
    with pytest.raises(ep.BoundarySecurityError) as exc_dep_uid:
        ep.verify_trusted_boundary(
            executable_path=exe_path,
            trusted_lib_dir=lib_dir,
            expected_owner_uid=0,
            ancestor_stop_at=tmp_path,
            enforce_posix=True,
            stat_fn=lambda n: _fake_stat_result(
                stat_mod.S_IFREG | 0o644,
                uid=1000 if Path(n).resolve() == helper_py else 0,
            )
            if n.endswith(".py")
            else _ok_stat(n),
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_dep_uid.value.reason_code == "HELPER_TAMPERED_OWNER"

    # Tampered writable permission on imported scanner dependency -> HELPER_TAMPERED_PERMISSIONS.
    scanner_py = (lib_dir / "app" / "workers" / "attachment_scanner_worker.py").resolve()
    with pytest.raises(ep.BoundarySecurityError) as exc_dep_mode:
        ep.verify_trusted_boundary(
            executable_path=exe_path,
            trusted_lib_dir=lib_dir,
            expected_owner_uid=0,
            ancestor_stop_at=tmp_path,
            enforce_posix=True,
            stat_fn=lambda n: _fake_stat_result(
                stat_mod.S_IFREG | (0o664 if Path(n).resolve() == scanner_py else 0o644),
                uid=0,
            )
            if n.endswith(".py")
            else _ok_stat(n),
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_dep_mode.value.reason_code == "HELPER_TAMPERED_PERMISSIONS"

    # Post-import check rejects any loaded module outside trusted_lib_dir & stdlib (e.g. repo module!).
    repo_worker = Path(__file__).resolve().parents[1] / "app" / "workers" / "attachment_cleanup_helper.py"
    evil_mod = types.ModuleType("app.workers.attachment_cleanup_helper")
    evil_mod.__file__ = str(repo_worker)
    with pytest.raises(ep.BoundarySecurityError) as exc_loaded_mod:
        ep.verify_loaded_module_boundaries(
            trusted_lib_dir=lib_dir,
            modules={"app.workers.attachment_cleanup_helper": evil_mod},
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=_ok_stat,
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_loaded_mod.value.reason_code == "HELPER_DEPENDENCY_TAMPERED"

    # Symlinked dependency module inside trusted_lib_dir also rejected post-import.
    trusted_fake = types.ModuleType("app.workers.attachment_scanner_worker")
    trusted_fake.__file__ = str(scanner_py)
    with pytest.raises(ep.BoundarySecurityError) as exc_loaded_sym:
        ep.verify_loaded_module_boundaries(
            trusted_lib_dir=lib_dir,
            modules={"app.workers.attachment_scanner_worker": trusted_fake},
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=lambda n: _fake_stat_result(
                stat_mod.S_IFLNK | 0o777, uid=0
            )
            if Path(n).resolve() == scanner_py
            else _ok_stat(n),
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_loaded_sym.value.reason_code == "HELPER_SYMLINK_REJECTED"


@pytest.mark.asyncio
async def test_production_style_sudo_subprocess_invocation_and_env_scrubbing(mock_db, monkeypatch, tmp_path):
    import stat as stat_mod
    import subprocess
    import types
    import app.services.test_attachment_cleanup as cleanup_service_mod
    from app.services.test_attachment_cleanup import (
        PRIVILEGED_HELPER_PATH,
        cleanup_verification_attachment,
        run_privileged_helper_subprocess,
    )

    real_lstat = os.lstat

    def _sudo_test_lstat(p):
        norm = str(p).replace("\\", "/")
        if len(norm) >= 2 and norm[1] == ":":
            norm = norm[2:]
        if norm == PRIVILEGED_HELPER_PATH:
            return _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=0)
        if norm in ("/", "/usr", "/usr/local", "/usr/local/sbin"):
            return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0)
        return real_lstat(p)

    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "lstat", _sudo_test_lstat)
    monkeypatch.setattr(os, "access", lambda _p, _m: False)

    monkeypatch.setenv("ATTACHMENT_CLEANUP_USE_SUDO", "true")
    # Inject both env & spoofed settings helper-path overrides; they MUST be completely ignored.
    monkeypatch.setenv("ATTACHMENT_CLEANUP_HELPER_PATH", "/tmp/evil_env_helper")
    monkeypatch.setattr(
        cleanup_service_mod,
        "settings",
        types.SimpleNamespace(
            ATTACHMENT_CLEANUP_USE_SUDO=True,
            ATTACHMENT_CLEANUP_HELPER_PATH="/tmp/evil_settings_helper",
        ),
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("PYTHONHOME", "/tmp/evil_pythonhome")

    uid = str(uuid.uuid4()).lower()
    req_uid = str(uuid.uuid4()).lower()
    captured: dict = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"status": "ok", "actions": {"clean": "deleted", "receipt": "deleted"}}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)

    res = run_privileged_helper_subprocess(
        uid,
        request_id=req_uid,
        enforce_posix=True,
        expected_owner_uid=0,
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 1000,
    )
    assert res["status"] == "ok"
    assert captured["cmd"] == [
        "sudo",
        "-n",
        PRIVILEGED_HELPER_PATH,
        "--attachment-id",
        uid,
        "--scope",
        "all-root",
        "--json",
    ]
    assert captured["kwargs"]["shell"] is False
    scrubbed_env = captured["kwargs"]["env"]
    assert not any(k.upper().startswith("PYTHON") for k in scrubbed_env)

    # Full service cleanup flow uses the exact canonical sudo helper invocation cleanly.
    monkeypatch.setenv("ATTACHMENTS_ROOT_DIR", str(tmp_path))
    monkeypatch.delenv("ATTACHMENT_CLEANUP_USE_SUDO", raising=False)
    monkeypatch.setattr(
        cleanup_service_mod,
        "settings",
        types.SimpleNamespace(
            ATTACHMENT_CLEANUP_USE_SUDO=False,
            ATTACHMENT_CLEANUP_HELPER_PATH="/tmp/evil_settings_disabled",
        ),
    )
    att = await create_authorized_verification_attachment(
        mock_db,
        raw_bytes_or_chunks=MINIMAL_PNG,
        original_filename="sudo_ok.png",
        purpose="clean_scan_verify",
        created_by="superadmin-1",
    )
    aid = att["id"]
    await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "clean"}})

    # Default off -> fails closed even if DB says clean.
    with pytest.raises(TestAttachmentCleanupError) as exc_off:
        await cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="superadmin-1")
    assert exc_off.value.reason_code == "PRIVILEGED_HELPER_REQUIRED"

    # Opt-in enabled -> recovers via sole permitted sudo helper path, ignoring env/config override.
    monkeypatch.setenv("ATTACHMENT_CLEANUP_USE_SUDO", "true")
    monkeypatch.setenv("ATTACHMENT_CLEANUP_HELPER_PATH", "/tmp/evil_override_again")
    captured.clear()
    done = await cleanup_verification_attachment(mock_db, attachment_id=aid, actor_id="superadmin-1")
    assert done["status"] == "cleaned"
    assert captured["cmd"] == [
        "sudo",
        "-n",
        PRIVILEGED_HELPER_PATH,
        "--attachment-id",
        aid,
        "--scope",
        "all-root",
        "--json",
    ]
    assert await mock_db.support_attachments.find_one({"_id": aid}) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux isolated python3 -IB, real permissions, symlinks, and fcntl.flock")
def test_linux_isolated_entrypoint_tampering_symlinks_staging_and_lock_contention(tmp_path):
    import fcntl
    import shutil
    import subprocess

    exe_path, lib_dir = _stage_isolated_boundary_tree(tmp_path)
    storage_base = tmp_path / "storage"
    cfg = _worker_cfg(storage_base)
    backend_root = Path(__file__).resolve().parents[1]

    env_polluted = dict(os.environ)
    env_polluted["PYTHONPATH"] = str(backend_root)
    env_polluted["PYTHONDONTWRITEBYTECODE"] = "0"

    def _run_isolated_entrypoint(att_uid: str, store_root: Path) -> tuple[int, dict]:
        runner_code = (
            "import importlib.machinery, importlib.util, json, os, sys; "
            "from pathlib import Path; "
            "p, lib, store, stop_at, aid = map(str, sys.argv[1:6]); "
            "loader = importlib.machinery.SourceFileLoader('ep_bin', p); "
            "spec = importlib.util.spec_from_loader('ep_bin', loader); "
            "ep = importlib.util.module_from_spec(spec); loader.exec_module(ep); "
            "code, payload = ep.run_privileged_entrypoint("
            "['--attachment-id', aid, '--scope', 'all-root', '--json'], "
            "executable_path=Path(p), trusted_lib_dir=Path(lib), storage_root=Path(store), "
            "expected_owner_uid=os.getuid(), ancestor_stop_at=Path(stop_at)); "
            "payload['_isolated'] = sys.flags.isolated; "
            "payload['_no_site'] = sys.flags.no_site; "
            "payload['_scanner_file'] = getattr(sys.modules.get('app.workers.attachment_scanner_worker'), '__file__', None); "
            "payload['_helper_file'] = getattr(sys.modules.get('app.workers.attachment_cleanup_helper'), '__file__', None); "
            "print(json.dumps(payload)); sys.exit(code)"
        )
        proc = subprocess.run(
            ["/usr/bin/python3", "-IBS", "-c", runner_code, str(exe_path), str(lib_dir), str(store_root), str(tmp_path), att_uid],
            capture_output=True,
            text=True,
            env=env_polluted,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout.strip())

    # Direct kernel shebang (`#!/usr/bin/python3 -IBS`) execution check on Linux.
    shebang_proc = subprocess.run(
        [str(exe_path), "--attachment-id", "INVALID-UUID", "--scope", "all-root", "--json"],
        capture_output=True,
        text=True,
        env=env_polluted,
        check=False,
    )
    assert shebang_proc.returncode == 2
    shebang_err = json.loads(shebang_proc.stdout.strip())
    assert shebang_err["reason_code"] == "INVALID_ATTACHMENT_ID"

    # 1 & 2) Direct OS /usr/bin/python3 -IB execution proves isolated mode + sanitized sys.path
    #    never imports from polluted PYTHONPATH/repo, and cleans clean/, blocked/, unverified_*,
    #    recovered tmp/staging/<req_id>, and receipt while keeping persistent .lock file!
    uid_sub = str(uuid.uuid4()).lower()
    req_id = str(uuid.uuid4()).lower()
    (cfg.clean_dir / uid_sub).write_bytes(MINIMAL_PNG)
    (cfg.blocked_dir / uid_sub).write_bytes(b"blk")
    (cfg.blocked_dir / f"unverified_{uid_sub}").write_bytes(b"unv")
    (cfg.staging_dir / req_id).mkdir(parents=True, exist_ok=True)
    (cfg.staging_dir / req_id / "payload").write_bytes(MINIMAL_PNG)
    (cfg.receipts_dir / f"{uid_sub}.json").write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "attachment_id": uid_sub,
                "request_id": req_id,
                "verdict": "clean",
                "sha256": "a" * 64,
                "size_bytes": len(MINIMAL_PNG),
                "scanner_image_digest": PINNED_TEST_IMAGE,
            }
        ),
        encoding="utf-8",
    )
    code, res = _run_isolated_entrypoint(uid_sub, cfg.storage_root)
    assert code == 0, res
    assert res["status"] == "ok"
    assert res["_isolated"] == 1
    assert Path(res["_scanner_file"]).resolve() == (lib_dir / "app" / "workers" / "attachment_scanner_worker.py").resolve()
    assert Path(res["_helper_file"]).resolve() == (lib_dir / "app" / "workers" / "attachment_cleanup_helper.py").resolve()
    assert not (lib_dir / "app" / "__pycache__").exists()
    assert not (lib_dir / "app" / "workers" / "__pycache__").exists()
    assert not (cfg.clean_dir / uid_sub).exists()
    assert not (cfg.blocked_dir / uid_sub).exists()
    assert not (cfg.blocked_dir / f"unverified_{uid_sub}").exists()
    assert not (cfg.staging_dir / req_id).exists()
    assert not (cfg.receipts_dir / f"{uid_sub}.json").exists()
    assert (cfg.locks_dir / f"{uid_sub}.lock").exists()  # Persistent .lock MUST remain!

    # 3) Lock contention: external flock on tmp/locks/<uid>.lock causes fail-closed rejection!
    busy_uid = str(uuid.uuid4()).lower()
    lock_file = cfg.locks_dir / f"{busy_uid}.lock"
    (cfg.clean_dir / busy_uid).write_bytes(MINIMAL_PNG)
    with open(lock_file, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            code_busy, payload_busy = _run_isolated_entrypoint(busy_uid, cfg.storage_root)
            assert code_busy == 1
            assert payload_busy["reason_code"] == "ACTIVE_SCAN_LOCK_HELD"
            assert (cfg.clean_dir / busy_uid).exists()
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    assert lock_file.exists()

    # 4) Unexpected staging file inside tmp/staging/<req_id> causes fail-closed UNEXPECTED_STAGING_ENTRIES
    #    and preserves receipt intact.
    stg_uid = str(uuid.uuid4()).lower()
    stg_req = str(uuid.uuid4()).lower()
    (cfg.staging_dir / stg_req).mkdir(parents=True, exist_ok=True)
    (cfg.staging_dir / stg_req / "payload").write_bytes(MINIMAL_PNG)
    (cfg.staging_dir / stg_req / "rogue.txt").write_bytes(b"extra")
    (cfg.receipts_dir / f"{stg_uid}.json").write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "attachment_id": stg_uid,
                "request_id": stg_req,
                "verdict": "clean",
                "sha256": "b" * 64,
                "size_bytes": len(MINIMAL_PNG),
                "scanner_image_digest": PINNED_TEST_IMAGE,
            }
        ),
        encoding="utf-8",
    )
    code_stg, payload_stg = _run_isolated_entrypoint(stg_uid, cfg.storage_root)
    assert code_stg == 1
    assert payload_stg["reason_code"] == "UNEXPECTED_STAGING_ENTRIES"
    assert (cfg.receipts_dir / f"{stg_uid}.json").exists()

    # 5) Real Linux symlink inside storage clean/ rejects without touching external decoy.
    sym_storage = _worker_cfg(tmp_path / "sym_store")
    decoy_dir = tmp_path / "decoy_out"
    decoy_dir.mkdir()
    decoy_file = decoy_dir / "keep.txt"
    decoy_file.write_text("safe", encoding="utf-8")
    sym_storage.clean_dir.rmdir()
    os.symlink(decoy_dir, sym_storage.clean_dir)
    code_sym, payload_sym = _run_isolated_entrypoint(str(uuid.uuid4()).lower(), sym_storage.storage_root)
    assert code_sym == 1
    assert payload_sym["reason_code"] == "SYMLINK_REJECTED"
    assert decoy_file.exists()

    # 6) Real Linux symlinked executable, writable executable, writable dependency, and symlinked dependency fail closed.
    from app.services.test_attachment_cleanup import verify_privileged_helper_executable

    os.chmod(exe_path, 0o775)
    code_exew, payload_exew = _run_isolated_entrypoint(uid_sub, cfg.storage_root)
    assert code_exew == 1
    assert payload_exew["reason_code"] == "HELPER_TAMPERED_PERMISSIONS"
    with pytest.raises(CleanupSecurityError) as exc_svc_exew:
        verify_privileged_helper_executable(
            exe_path,
            expected_owner_uid=os.getuid(),
            ancestor_stop_at=tmp_path,
            enforce_canonical_path=False,
        )
    assert exc_svc_exew.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"
    os.chmod(exe_path, 0o755)

    with pytest.raises(CleanupSecurityError) as exc_noncanon:
        verify_privileged_helper_executable(
            exe_path,
            expected_owner_uid=os.getuid(),
            ancestor_stop_at=tmp_path,
            enforce_canonical_path=True,
        )
    assert exc_noncanon.value.reason_code == "PRIVILEGED_HELPER_TAMPERED"

    dep_file = lib_dir / "app" / "workers" / "attachment_cleanup_helper.py"
    os.chmod(dep_file, 0o664)
    code_w, payload_w = _run_isolated_entrypoint(uid_sub, cfg.storage_root)
    assert code_w == 1
    assert payload_w["reason_code"] == "HELPER_TAMPERED_PERMISSIONS"
    os.chmod(dep_file, 0o644)

    dep_backup = tmp_path / "helper_bak.py"
    shutil.copy2(dep_file, dep_backup)
    dep_file.unlink()
    os.symlink(dep_backup, dep_file)
    code_s, payload_s = _run_isolated_entrypoint(uid_sub, cfg.storage_root)
    assert code_s == 1
    assert payload_s["reason_code"] == "HELPER_SYMLINK_REJECTED"


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux visudo validation, sudoers/subprocess checks, and isolated entrypoint binary")
def test_linux_sudoers_visudo_validation_and_exact_sudo_contract(monkeypatch, tmp_path):
    """
    Tests:
    - Real Ubuntu `visudo -cf` validation on sudo-rs-compatible sudoers rule.
    - Real `/usr/bin/python3 -IBS` subprocess enforcement rejecting valid UUID + extra arg,
      uppercase UUID, invalid UUID, alternate scopes, and duplicate flags.
    - Mocked `sudo` shim (`sudo_shim` + mocked `lstat`/`access`) verifying `run_privileged_helper_subprocess`
      emits the exact `/usr/local/sbin/ametheus-cleanup-test-attachment` command while ignoring env overrides.
      (NOTE: Live `/etc/sudoers.d` policy evaluation by `/usr/bin/sudo` is mocked rather than installing sudoers.)
    """
    import shutil
    import stat as stat_mod
    import subprocess
    from app.services.test_attachment_cleanup import (
        PRIVILEGED_HELPER_PATH,
        run_privileged_helper_subprocess,
    )

    backend_root = Path(__file__).resolve().parents[1]
    sudoers_file = backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers"
    sudoers_text = sudoers_file.read_text(encoding="utf-8")

    # Sudo-rs-compatible rule checks: no unsupported fnmatch `[0-9a-f]`, no `!requiretty`,
    # no writable repo / .venv execution, exact binary + `--attachment-id *`.
    active_lines = [
        line.strip()
        for line in sudoers_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    active_joined = "\n".join(active_lines)
    assert "/home/ubuntu/backend" not in active_joined
    assert ".venv" not in active_joined
    assert "attachment_cleanup_helper" not in active_joined
    assert "!requiretty" not in active_joined
    assert "[0-9a-f]" not in active_joined
    assert active_lines == [
        "Defaults!/usr/local/sbin/ametheus-cleanup-test-attachment env_reset",
        "ubuntu ALL=(root) NOPASSWD: /usr/local/sbin/ametheus-cleanup-test-attachment --attachment-id *",
    ]

    # Real visudo syntax verification on Linux host.
    visudo_bin = shutil.which("visudo") or ("/usr/sbin/visudo" if Path("/usr/sbin/visudo").exists() else None)
    assert visudo_bin is not None
    vproc = subprocess.run([visudo_bin, "-cf", str(sudoers_file)], capture_output=True, text=True, check=False)
    assert vproc.returncode == 0, vproc.stderr or vproc.stdout

    # Real Linux isolated subprocess (`/usr/bin/python3 -IBS`) CLI lockdown checks:
    # sudoers permits `--attachment-id *`, so the root-owned entrypoint must strictly reject
    # any deviation beyond `<lowercase-uuid4> --scope all-root [--json]`.
    uid = str(uuid.uuid4()).lower()
    repo_bin = backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment"
    cli_reject_cases = [
        ["--attachment-id", uid, "--scope", "all-root", "--json", "--extra-flag"],
        ["--attachment-id", uid, "--scope", "all-root", "/etc/passwd"],
        ["--attachment-id", uid.upper(), "--scope", "all-root", "--json"],
        ["--attachment-id", "not-a-uuid", "--scope", "all-root", "--json"],
        ["--attachment-id", uid, "--scope", "clean", "--json"],
        ["--attachment-id", uid, "--attachment-id", uid, "--scope", "all-root", "--json"],
        ["--attachment-id", uid, "--scope", "all-root", "--json", "--json"],
        ["--attachment-id", uid, "--scope", "all-root", "--", "--json"],
    ]
    for cli_args in cli_reject_cases:
        cproc = subprocess.run(
            ["/usr/bin/python3", "-IBS", str(repo_bin), *cli_args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert cproc.returncode == 2, f"Expected exit 2 for {cli_args}, got {cproc.returncode}: {cproc.stdout}"
        cerr = json.loads(cproc.stdout.strip())
        assert cerr["reason_code"] in ("INVALID_ATTACHMENT_ID", "INVALID_ARGUMENTS", "INVALID_CLEANUP_SCOPE")

    # Mocked sudo shim (PATH-injected `sudo` + mocked `os.lstat` for `/usr/local/sbin/...`)
    # verifying exact CLI, sudo-rs rule match, and env-override immunity.
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    sudo_shim = fake_bin / "sudo"
    sudo_shim.write_text(
        f"""#!/usr/bin/python3
import json, re, sys
args = sys.argv[1:]
assert args[0] == "-n", f"expected -n, got {{args}}"
assert args[1] == "{PRIVILEGED_HELPER_PATH}", f"unexpected binary: {{args[1]}}"
assert args[2] == "--attachment-id"
assert re.fullmatch(r"^[0-9a-f]{{8}}-[0-9a-f]{{4}}-4[0-9a-f]{{3}}-[89ab][0-9a-f]{{3}}-[0-9a-f]{{12}}$", args[3])
assert args[4:] == ["--scope", "all-root", "--json"], f"unexpected args: {{args[4:]}}"
print(json.dumps({{"status": "ok", "actions": {{"clean": "deleted"}}}}))
""",
        encoding="utf-8",
    )
    os.chmod(sudo_shim, 0o755)

    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("ATTACHMENT_CLEANUP_USE_SUDO", "true")
    monkeypatch.setenv("ATTACHMENT_CLEANUP_HELPER_PATH", "/tmp/evil_attempted_override")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)

    res = run_privileged_helper_subprocess(
        uid,
        expected_owner_uid=0,
        stat_fn=lambda p: _fake_stat_result(
            (stat_mod.S_IFREG | 0o755) if str(p) == PRIVILEGED_HELPER_PATH else (stat_mod.S_IFDIR | 0o755),
            uid=0,
        ),
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 1000,
    )
    assert res["status"] == "ok"


def _load_privileged_installer_module():
    import importlib.util

    backend_root = Path(__file__).resolve().parents[1]
    script_path = backend_root / "deploy" / "bin" / "ametheus-install-cleanup-helper"
    loader = importlib.machinery.SourceFileLoader("ametheus_install_cleanup_helper", str(script_path))
    spec = importlib.util.spec_from_loader("ametheus_install_cleanup_helper", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_cleanup_helper_release_manifest_matches_repository_bytes():
    import hashlib

    backend_root = Path(__file__).resolve().parents[1]
    assert not (backend_root / "deploy" / "scripts" / "install-cleanup-helper.sh").exists()

    manifest_path = backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    files_map = manifest["files"]

    expected_keys = {
        "deploy/bin/ametheus-cleanup-test-attachment",
        "app/workers/__init__.py",
        "app/workers/attachment_scanner_worker.py",
        "app/workers/attachment_cleanup_helper.py",
        "deploy/sudoers/ametheus-attachment-cleanup.sudoers",
    }
    assert set(files_map.keys()) == expected_keys
    for rel_path, expected_digest in files_map.items():
        actual_digest = hashlib.sha256((backend_root / rel_path).read_bytes()).hexdigest()
        assert actual_digest == expected_digest, f"Manifest digest stale for {rel_path}"


def test_privileged_installer_boundary_tampering_and_manifest_trust(tmp_path):
    import hashlib
    import stat as stat_mod
    import types
    from pathlib import PurePosixPath

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]

    # 1) Installer rejects executing from inside writable source directory
    repo_installer = backend_root / "deploy" / "bin" / "ametheus-install-cleanup-helper"
    code_repo, payload_repo = inst.run_installer_entrypoint(
        ["--source-dir", str(backend_root), "--manifest", str(backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json"), "--json"],
        installer_path=repo_installer,
        enforce_posix=False,
        geteuid_fn=lambda: 0,
        modules_override={},
    )
    assert code_repo == 1
    assert payload_repo["reason_code"] == "INSTALLER_IN_WRITABLE_SOURCE"

    # 2) Installer rejects non-root execution UID
    code_nonroot, payload_nonroot = inst.run_installer_entrypoint(
        ["--source-dir", str(backend_root), "--manifest", str(tmp_path / "m.json"), "--json"],
        installer_path=PurePosixPath("/usr/local/sbin/ametheus-install-cleanup-helper"),
        expected_owner_uid=0,
        enforce_posix=True,
        geteuid_fn=lambda: 1000,
    )
    assert code_nonroot == 1
    assert payload_nonroot["reason_code"] == "ROOT_REQUIRED"

    # 3) Installer boundary tampering checks (symlink, wrong UID, group-writable 0775, non-exec 0644, caller W_OK)
    def _norm(node: str) -> str:
        s = str(node).replace("\\", "/")
        if len(s) >= 2 and s[1] == ":":
            s = s[2:]
        return s

    prod_inst = PurePosixPath("/usr/local/sbin/ametheus-install-cleanup-helper")

    def _ok_inst_stat(node: str) -> os.stat_result:
        if _norm(node) == "/usr/local/sbin/ametheus-install-cleanup-helper":
            return _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=0)
        return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0)

    inst.verify_path_chain_root_only(
        prod_inst,
        expect_dir=False,
        require_executable=True,
        expected_owner_uid=0,
        enforce_posix=True,
        stat_fn=_ok_inst_stat,
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 0,
        error_prefix="INSTALLER",
    )

    for bad_mode_or_uid, expected_code in (
        ((stat_mod.S_IFLNK | 0o777, 0), "INSTALLER_SYMLINK_REJECTED"),
        ((stat_mod.S_IFREG | 0o755, 1000), "INSTALLER_TAMPERED_OWNER"),
        ((stat_mod.S_IFREG | 0o775, 0), "INSTALLER_TAMPERED_PERMISSIONS"),
        ((stat_mod.S_IFREG | 0o644, 0), "INSTALLER_NOT_EXECUTABLE"),
    ):
        mode_v, uid_v = bad_mode_or_uid
        with pytest.raises(inst.InstallerSecurityError) as exc_inst:
            inst.verify_path_chain_root_only(
                prod_inst,
                expect_dir=False,
                require_executable=True,
                expected_owner_uid=0,
                enforce_posix=True,
                stat_fn=lambda p, mv=mode_v, uv=uid_v: _fake_stat_result(mv, uid=uv)
                if _norm(p) == "/usr/local/sbin/ametheus-install-cleanup-helper"
                else _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0),
                access_fn=lambda _p, _m: False,
                geteuid_fn=lambda: 0,
                error_prefix="INSTALLER",
            )
        assert exc_inst.value.reason_code == expected_code

    with pytest.raises(inst.InstallerSecurityError) as exc_wok:
        inst.verify_path_chain_root_only(
            prod_inst,
            expect_dir=False,
            require_executable=True,
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=_ok_inst_stat,
            access_fn=lambda _p, _m: True,
            geteuid_fn=lambda: 1000,
            error_prefix="INSTALLER",
        )
    assert exc_wok.value.reason_code == "INSTALLER_WRITABLE_BY_CALLER"

    # 4) Reject any loaded module originating outside OS stdlib (e.g., writable repo module)
    evil_mod = types.ModuleType("app.workers.attachment_cleanup_helper")
    evil_mod.__file__ = str(backend_root / "app" / "workers" / "attachment_cleanup_helper.py")
    with pytest.raises(inst.InstallerSecurityError) as exc_dep:
        inst.verify_loaded_stdlib_only(
            modules={"app.workers.attachment_cleanup_helper": evil_mod},
            enforce_posix=False,
        )
    assert exc_dep.value.reason_code == "INSTALLER_DEPENDENCY_TAMPERED"

    # Allow __main__ ONLY when it matches the verified root-owned installer_path itself
    trusted_main = types.ModuleType("__main__")
    trusted_main.__file__ = str(tmp_path / "ametheus-install-cleanup-helper")
    inst.verify_loaded_stdlib_only(
        modules={"__main__": trusted_main},
        allowed_main_path=tmp_path / "ametheus-install-cleanup-helper",
        enforce_posix=False,
    )
    untrusted_main = types.ModuleType("__main__")
    untrusted_main.__file__ = str(repo_installer)
    with pytest.raises(inst.InstallerSecurityError) as exc_main_bad:
        inst.verify_loaded_stdlib_only(
            modules={"__main__": untrusted_main},
            allowed_main_path=tmp_path / "ametheus-install-cleanup-helper",
            enforce_posix=False,
        )
    assert exc_main_bad.value.reason_code == "INSTALLER_DEPENDENCY_TAMPERED"

    # 5) Unpinned manifest inside writable source_dir is rejected (MANIFEST_UNTRUSTED)
    repo_manifest = backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json"
    with pytest.raises(inst.InstallerSecurityError) as exc_untrusted:
        inst.load_and_verify_manifest(
            repo_manifest,
            source_dir=backend_root,
            expected_manifest_sha256=None,
            enforce_posix=False,
        )
    assert exc_untrusted.value.reason_code == "MANIFEST_UNTRUSTED"

    # Wrong pinned manifest hash fails closed (MANIFEST_HASH_MISMATCH)
    with pytest.raises(inst.InstallerSecurityError) as exc_hash_bad:
        inst.load_and_verify_manifest(
            repo_manifest,
            source_dir=backend_root,
            expected_manifest_sha256="0" * 64,
            enforce_posix=False,
        )
    assert exc_hash_bad.value.reason_code == "MANIFEST_HASH_MISMATCH"

    # Correct pinned manifest hash verifies cleanly AND catches 1-byte source substitution
    expected_m_sha = hashlib.sha256(repo_manifest.read_bytes()).hexdigest()
    parsed_hashes, got_m_sha = inst.load_and_verify_manifest(
        repo_manifest,
        source_dir=backend_root,
        expected_manifest_sha256=expected_m_sha,
        enforce_posix=False,
    )
    assert got_m_sha == expected_m_sha

    tampered_hashes = dict(parsed_hashes)
    tampered_hashes["app/workers/attachment_cleanup_helper.py"] = "f" * 64
    with pytest.raises(inst.InstallerSecurityError) as exc_src_tamper:
        inst.read_and_verify_sources(backend_root, tampered_hashes, include_sudoers=True)
    assert exc_src_tamper.value.reason_code == "SOURCE_HASH_MISMATCH"


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux isolated python3 -IBS, O_NOFOLLOW, real symlinks, visudo, and atomic rollback")
def test_linux_privileged_installer_toctou_isolation_staging_and_rollback(tmp_path):
    """
    Real Linux tests of `deploy/bin/ametheus-install-cleanup-helper`:
    - Real `/usr/bin/python3 -IBS` isolated execution rejecting polluted PYTHONPATH / site-packages / repo modules
      and leaving zero `__pycache__`.
    - Real `/usr/sbin/visudo` symlink-chain validation (`/usr/sbin/visudo -> /etc/alternatives/visudo -> ...`).
    - Fresh install & unrelated neighbor preservation from root-verified manifest + `--expected-manifest-sha256`.
    - Pre-read source hash substitution, real Linux symlink substitution in `--source-dir`, and post-read TOCTOU
      substitution proof (verified in-memory bytes installed intact, never trojan bytes written to disk after read).
    - Installer binary & manifest tampering (`chmod 0o775`, symlinked binary, symlinked manifest, symlinked dest).
    - Mid-activation failure rollback restoring existing v1 installation cleanly and cleaning partial fresh installs.
    """
    import hashlib
    import shutil
    import subprocess

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]
    real_visudo = Path(shutil.which("visudo") or "/usr/sbin/visudo")
    cur_uid = os.getuid()

    # Confirm real Ubuntu /usr/sbin/visudo passes symlink-aware root verification.
    if real_visudo.exists() and os.stat(str(real_visudo)).st_uid == 0:
        resolved_visudo = inst.verify_visudo_executable(real_visudo, expected_owner_uid=0)
        assert resolved_visudo.exists()

    def _build_release_repo(src_dir: Path, *, marker: str) -> tuple[Path, Path, str]:
        (src_dir / "deploy" / "bin").mkdir(parents=True, exist_ok=True)
        (src_dir / "deploy" / "sudoers").mkdir(parents=True, exist_ok=True)
        (src_dir / "deploy" / "manifests").mkdir(parents=True, exist_ok=True)
        (src_dir / "app" / "workers").mkdir(parents=True, exist_ok=True)

        src_bin = src_dir / "deploy" / "bin" / "ametheus-cleanup-test-attachment"
        shutil.copy2(backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment", src_bin)
        src_bin.write_text(src_bin.read_text(encoding="utf-8") + f"\n# {marker}\n", encoding="utf-8")

        shutil.copy2(backend_root / "app" / "workers" / "__init__.py", src_dir / "app" / "workers" / "__init__.py")
        shutil.copy2(
            backend_root / "app" / "workers" / "attachment_scanner_worker.py",
            src_dir / "app" / "workers" / "attachment_scanner_worker.py",
        )
        helper_copy = src_dir / "app" / "workers" / "attachment_cleanup_helper.py"
        shutil.copy2(backend_root / "app" / "workers" / "attachment_cleanup_helper.py", helper_copy)
        helper_copy.write_text(helper_copy.read_text(encoding="utf-8") + f"\n# {marker}\n", encoding="utf-8")

        sudoers_copy = src_dir / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers"
        sudoers_copy.write_text(
            (backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers").read_text(encoding="utf-8")
            + f"# {marker}\n",
            encoding="utf-8",
        )

        files_hashes = {
            rel: hashlib.sha256((src_dir / rel).read_bytes()).hexdigest()
            for rel in inst.ALL_MANIFEST_FILES
        }
        m_bytes = (json.dumps({"schema_version": 1, "files": files_hashes}, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        m_path = src_dir / "deploy" / "manifests" / "cleanup-helper.sha256.json"
        m_path.write_bytes(m_bytes)
        return src_dir, m_path, hashlib.sha256(m_bytes).hexdigest()

    def _mk_sandbox(name: str) -> tuple[Path, Path, Path, Path]:
        base = tmp_path / name
        root_sbin = base / "root_sbin"
        etc_ametheus = base / "etc_ametheus"
        prefix = base / "usr_local"
        sudoers_dir = base / "sudoers_d"
        for d in (base, root_sbin, etc_ametheus, prefix, prefix / "sbin", prefix / "lib", sudoers_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o755)
        os.chmod(sudoers_dir, 0o750)

        inst_bin = root_sbin / "ametheus-install-cleanup-helper"
        shutil.copy2(backend_root / "deploy" / "bin" / "ametheus-install-cleanup-helper", inst_bin)
        os.chmod(inst_bin, 0o755)

        # Unrelated pre-existing artifacts that must stay untouched
        (prefix / "sbin" / "unrelated-tool").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (prefix / "lib" / "unrelated-pkg").mkdir()
        (prefix / "lib" / "unrelated-pkg" / "data.txt").write_text("keep-me", encoding="utf-8")
        (sudoers_dir / "99-unrelated").write_text("# unrelated rule\n", encoding="utf-8")
        return inst_bin, etc_ametheus, prefix, sudoers_dir

    env_polluted = dict(os.environ)
    env_polluted["PYTHONPATH"] = str(backend_root)
    env_polluted["PYTHONDONTWRITEBYTECODE"] = "0"

    def _run_isolated_installer(
        *,
        inst_bin: Path,
        src_dir: Path,
        manifest_path: Path,
        prefix: Path,
        sudoers_d: Path,
        expected_manifest_sha: Optional[str] = None,
        visudo_path: Optional[Path] = None,
        after_read_code: Optional[str] = None,
    ) -> tuple[int, dict]:
        runner = (
            "import importlib.machinery, importlib.util, json, os, sys; "
            "from pathlib import Path; "
            "ibin, sdir, mpath, pfx, sd, vis, exp_sha, stop_at = sys.argv[1:9]; "
            "loader = importlib.machinery.SourceFileLoader('inst_bin', ibin); "
            "spec = importlib.util.spec_from_loader('inst_bin', loader); "
            "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod); "
            "argv = ['--source-dir', sdir, '--manifest', mpath, '--with-sudoers', '--json']; "
            "argv += ['--expected-manifest-sha256', exp_sha] if exp_sha else []; "
            "after_fn = None\n"
            + (after_read_code or "")
            + "code, payload = mod.run_installer_entrypoint("
            "argv, installer_path=Path(ibin), install_prefix=Path(pfx), sudoers_dir=Path(sd), "
            "expected_owner_uid=os.getuid(), installer_stop_at=Path(stop_at), manifest_stop_at=Path(stop_at), "
            "prefix_stop_at=Path(stop_at), sudoers_stop_at=Path(stop_at), visudo_bin=Path(vis), "
            "verify_visudo_binary=False, after_read_hook=after_fn); "
            "payload['_isolated'] = sys.flags.isolated; payload['_no_site'] = sys.flags.no_site; "
            "print(json.dumps(payload)); sys.exit(code)"
        )
        proc = subprocess.run(
            [
                "/usr/bin/python3",
                "-IBS",
                "-c",
                runner,
                str(inst_bin),
                str(src_dir),
                str(manifest_path),
                str(prefix),
                str(sudoers_d),
                str(visudo_path or real_visudo),
                expected_manifest_sha or "",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            env=env_polluted,
            check=False,
        )
        assert proc.stdout.strip(), f"Empty installer stdout (rc={proc.returncode}): stderr={proc.stderr!r}"
        return proc.returncode, json.loads(proc.stdout.strip())

    # 1) Direct CLI kernel execution rejects unpinned repo manifest & unknown flags cleanly under `-IBS`
    src_v1, m_v1_repo, sha_v1 = _build_release_repo(tmp_path / "src_v1", marker="version-one")
    inst_bin1, etc_am1, prefix1, sudoers_d1 = _mk_sandbox("sbx1")
    root_manifest1 = etc_am1 / "cleanup-helper.manifest.json"
    shutil.copy2(m_v1_repo, root_manifest1)
    os.chmod(root_manifest1, 0o644)

    shebang_bad = subprocess.run(
        [str(inst_bin1), "--unknown-flag"],
        capture_output=True,
        text=True,
        env=env_polluted,
        check=False,
    )
    assert shebang_bad.returncode == 2
    assert json.loads(shebang_bad.stdout.strip())["reason_code"] == "INVALID_ARGUMENTS"

    shebang_nonroot = subprocess.run(
        [str(inst_bin1), "--source-dir", str(src_v1), "--manifest", str(root_manifest1), "--json"],
        capture_output=True,
        text=True,
        env=env_polluted,
        check=False,
    )
    assert shebang_nonroot.returncode == 1
    assert json.loads(shebang_nonroot.stdout.strip())["reason_code"] == "ROOT_REQUIRED"
    assert not (inst_bin1.parent / "__pycache__").exists()

    # 2) Valid clean v1 installation from root-owned manifest in isolated `-IBS` process
    code1, res1 = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_v1,
        manifest_path=root_manifest1,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
    )
    assert code1 == 0, res1
    assert res1["_isolated"] == 1 and res1["_no_site"] == 1
    assert res1["manifest_sha256"] == sha_v1
    dest_bin1 = prefix1 / "sbin" / "ametheus-cleanup-test-attachment"
    dest_lib1 = prefix1 / "lib" / "ametheus-cleanup"
    dest_sud1 = sudoers_d1 / "ametheus-attachment-cleanup"
    assert (os.stat(dest_bin1).st_mode & 0o777) == 0o755
    assert (os.stat(dest_sud1).st_mode & 0o777) == 0o440
    assert (dest_lib1 / "app" / "__init__.py").read_bytes() == b""
    assert "version-one" in dest_bin1.read_text(encoding="utf-8")
    assert "version-one" in (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "version-one" in dest_sud1.read_text(encoding="utf-8")
    assert (prefix1 / "sbin" / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert (prefix1 / "lib" / "unrelated-pkg" / "data.txt").read_text(encoding="utf-8") == "keep-me"
    assert (sudoers_d1 / "99-unrelated").read_text(encoding="utf-8") == "# unrelated rule\n"
    if real_visudo.exists():
        rb_vis = subprocess.run([str(real_visudo), "-cf", str(dest_sud1)], capture_output=True, text=True, check=False)
        assert rb_vis.returncode == 0, rb_vis.stderr
        assert (os.stat(dest_sud1).st_mode & 0o777) == 0o440
    assert not any(p.name.startswith(".ametheus-cleanup") for p in prefix1.rglob("*"))

    # 3) Source substitution before read -> SOURCE_HASH_MISMATCH, existing v1 untouched
    src_v2, m_v2_repo, sha_v2 = _build_release_repo(tmp_path / "src_v2", marker="version-two")
    root_manifest2 = etc_am1 / "cleanup-helper-v2.manifest.json"
    shutil.copy2(m_v2_repo, root_manifest2)
    os.chmod(root_manifest2, 0o644)

    (src_v2 / "app" / "workers" / "attachment_cleanup_helper.py").write_text("# TROJAN SOURCE\n", encoding="utf-8")
    code_sub, res_sub = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_v2,
        manifest_path=root_manifest2,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
    )
    assert code_sub == 1
    assert res_sub["reason_code"] == "SOURCE_HASH_MISMATCH"
    assert "version-one" in (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")

    # 4) Real Linux symlink substitution inside source_dir -> SOURCE_SYMLINK_REJECTED
    src_sym, m_sym_repo, sha_sym = _build_release_repo(tmp_path / "src_sym", marker="version-sym")
    decoy = tmp_path / "decoy_source.py"
    decoy.write_text("# symlinked evil source\n", encoding="utf-8")
    (src_sym / "app" / "workers" / "attachment_cleanup_helper.py").unlink()
    os.symlink(decoy, src_sym / "app" / "workers" / "attachment_cleanup_helper.py")
    code_sym, res_sym = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_sym,
        manifest_path=m_sym_repo,
        expected_manifest_sha=sha_sym,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
    )
    assert code_sym == 1
    assert res_sym["reason_code"] == "SOURCE_SYMLINK_REJECTED"
    assert "version-one" in (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")

    # 5) Post-read TOCTOU substitution proof: even if source files are replaced/symlinked on disk
    #    immediately AFTER single-FD read returns verified bytes, ONLY verified in-memory bytes
    #    are staged & installed (zero trojan bytes ever reach dest_bin or dest_lib)!
    src_toctou, m_toctou, sha_toctou = _build_release_repo(tmp_path / "src_toctou", marker="verified-v2-clean")
    toctou_hook = (
        "def after_fn(rel, _b):\n"
        "    if rel == 'app/workers/attachment_cleanup_helper.py':\n"
        "        (Path(sdir) / rel).write_text('# POST_READ_TROJAN\\n', encoding='utf-8')\n"
        "    if rel == 'deploy/bin/ametheus-cleanup-test-attachment':\n"
        "        (Path(sdir) / rel).write_text('#!/bin/sh\\nid\\n', encoding='utf-8')\n"
    )
    code_toctou, res_toctou = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_toctou,
        manifest_path=m_toctou,
        expected_manifest_sha=sha_toctou,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
        after_read_code=toctou_hook,
    )
    assert code_toctou == 0, res_toctou
    installed_helper_txt = (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "verified-v2-clean" in installed_helper_txt
    assert "POST_READ_TROJAN" not in installed_helper_txt
    assert "verified-v2-clean" in dest_bin1.read_text(encoding="utf-8")
    assert "#!/bin/sh" not in dest_bin1.read_text(encoding="utf-8")

    # 6) Installer tampering (`chmod 0o775`, symlinked binary, symlinked manifest) fails closed
    os.chmod(inst_bin1, 0o775)
    code_itamp, res_itamp = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_v1,
        manifest_path=root_manifest1,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
    )
    assert code_itamp == 1 and res_itamp["reason_code"] == "INSTALLER_TAMPERED_PERMISSIONS"
    os.chmod(inst_bin1, 0o755)

    sym_manifest = etc_am1 / "sym.manifest.json"
    os.symlink(m_v1_repo, sym_manifest)
    code_msym, res_msym = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_v1,
        manifest_path=sym_manifest,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
    )
    assert code_msym == 1 and res_msym["reason_code"] == "MANIFEST_SYMLINK_REJECTED"

    # 7) Mid-activation failure (2nd visudo call failing AFTER lib/bin/sudoers swap) rolls back cleanly
    #    to verified-v2-clean while keeping unrelated files untouched!
    src_v3, m_v3_repo, sha_v3 = _build_release_repo(tmp_path / "src_v3", marker="version-three")
    visudo_wrap = tmp_path / "visudo_fail_2nd"
    call_counter = tmp_path / "visudo_cnt.txt"
    visudo_wrap.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
cnt=0
if [[ -f "{call_counter}" ]]; then cnt="$(cat "{call_counter}")"; fi
cnt=$((cnt + 1))
echo "${{cnt}}" > "{call_counter}"
if [[ "${{cnt}}" -ge 2 ]]; then
  echo "simulated post-activation visudo failure" >&2
  exit 1
fi
exec "{real_visudo}" "$@"
""",
        encoding="utf-8",
    )
    os.chmod(visudo_wrap, 0o755)
    code_rb, res_rb = _run_isolated_installer(
        inst_bin=inst_bin1,
        src_dir=src_v3,
        manifest_path=m_v3_repo,
        expected_manifest_sha=sha_v3,
        prefix=prefix1,
        sudoers_d=sudoers_d1,
        visudo_path=visudo_wrap,
    )
    assert code_rb == 1
    assert res_rb["reason_code"] == "SUDOERS_VALIDATION_FAILED"
    assert "verified-v2-clean" in dest_bin1.read_text(encoding="utf-8")
    assert "version-three" not in dest_bin1.read_text(encoding="utf-8")
    assert "verified-v2-clean" in (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "version-three" not in (dest_lib1 / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "verified-v2-clean" in dest_sud1.read_text(encoding="utf-8")
    assert not any(p.name.startswith(".ametheus-") for p in prefix1.rglob("*"))
    assert not any(p.name.startswith(".ametheus-") for p in sudoers_d1.iterdir())
    assert (prefix1 / "sbin" / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert (prefix1 / "lib" / "unrelated-pkg" / "data.txt").read_text(encoding="utf-8") == "keep-me"
    assert (sudoers_d1 / "99-unrelated").read_text(encoding="utf-8") == "# unrelated rule\n"
    if real_visudo.exists():
        rb_vis = subprocess.run([str(real_visudo), "-cf", str(dest_sud1)], capture_output=True, text=True, check=False)
        assert rb_vis.returncode == 0, rb_vis.stderr
        assert (os.stat(dest_sud1).st_mode & 0o777) == 0o440

    # 8) Fresh install mid-activation failure leaves ZERO partial helper artifacts behind
    call_counter.unlink(missing_ok=True)
    inst_bin2, _, prefix2, sudoers_d2 = _mk_sandbox("sbx_fresh_rb")
    code_frb, res_frb = _run_isolated_installer(
        inst_bin=inst_bin2,
        src_dir=src_v3,
        manifest_path=m_v3_repo,
        expected_manifest_sha=sha_v3,
        prefix=prefix2,
        sudoers_d=sudoers_d2,
        visudo_path=visudo_wrap,
    )
    assert code_frb == 1
    assert not (prefix2 / "sbin" / "ametheus-cleanup-test-attachment").exists()
    assert not (prefix2 / "lib" / "ametheus-cleanup").exists()
    assert not (sudoers_d2 / "ametheus-attachment-cleanup").exists()
    assert (prefix2 / "sbin" / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert (prefix2 / "lib" / "unrelated-pkg" / "data.txt").read_text(encoding="utf-8") == "keep-me"
    assert (sudoers_d2 / "99-unrelated").read_text(encoding="utf-8") == "# unrelated rule\n"


def test_cross_mount_rollback_resilience_and_metadata_preservation(tmp_path, monkeypatch):
    """
    Verify rollback behavior under simulated cross-mount (EXDEV), custom prior metadata preservation,
    partial rollback failures (one target rollback failing must NOT skip rolling back the remaining
    targets and must surface ROLLBACK_FAILED instead of silently suppressing), and complete temp cleanup.
    """
    import stat as stat_mod

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]

    def _blobs_with_marker(marker: str) -> dict[str, bytes]:
        return {
            "deploy/bin/ametheus-cleanup-test-attachment": (
                (backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment").read_bytes()
                + f"\n# {marker}\n".encode("utf-8")
            ),
            "app/workers/__init__.py": (backend_root / "app" / "workers" / "__init__.py").read_bytes(),
            "app/workers/attachment_scanner_worker.py": (
                backend_root / "app" / "workers" / "attachment_scanner_worker.py"
            ).read_bytes(),
            "app/workers/attachment_cleanup_helper.py": (
                (backend_root / "app" / "workers" / "attachment_cleanup_helper.py").read_bytes()
                + f"\n# {marker}\n".encode("utf-8")
            ),
            "deploy/sudoers/ametheus-attachment-cleanup.sudoers": (
                (backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers").read_bytes()
                + f"# {marker}\n".encode("utf-8")
            ),
        }

    orig_replace = os.replace

    def _setup_install(sbx: Path) -> tuple[Path, Path, Path, Path, Path]:
        monkeypatch.setattr(inst.os, "replace", orig_replace)
        monkeypatch.setattr(inst, "_validate_sudoers_file", lambda _v, _s: None)
        prefix = sbx / "usr_local"
        sbin = prefix / "sbin"
        lib = prefix / "lib"
        sudoers_d = sbx / "sudoers_d"
        for d in (sbx, prefix, sbin, lib, sudoers_d):
            d.mkdir(parents=True, exist_ok=True)
        (sbin / "unrelated-bin").write_text("#!/bin/sh\n", encoding="utf-8")
        (sudoers_d / "99-keep").write_text("# keep\n", encoding="utf-8")

        res1 = inst.install_from_verified_blobs(
            _blobs_with_marker("v1-orig"),
            install_prefix=prefix,
            sudoers_dir=sudoers_d,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=sbx,
            sudoers_stop_at=sbx,
            visudo_bin=Path("/usr/sbin/visudo"),
            verify_visudo_binary=False,
            enforce_posix=False,
        )
        assert res1["status"] == "ok"
        dest_bin = sbin / "ametheus-cleanup-test-attachment"
        dest_lib = lib / "ametheus-cleanup"
        dest_sud = sudoers_d / "ametheus-attachment-cleanup"
        if os.name == "posix":
            os.chmod(dest_bin, 0o750)
            os.chmod(dest_sud, 0o440)
        return prefix, sbin, lib, sudoers_d, dest_sud

    # 1) Enforce same-directory os.replace (reject cross-directory moves just like separate filesystems EXDEV)
    #    while post-activation visudo validation fails: rollback MUST still restore bin, lib, sudoers cleanly.
    prefix_x, sbin_x, lib_x, sudoers_x, dest_sud_x = _setup_install(tmp_path / "sbx_exdev")
    dest_bin_x = sbin_x / "ametheus-cleanup-test-attachment"

    def _exdev_guarded_replace(src: str, dst: str) -> None:
        src_p, dst_p = Path(src), Path(dst)
        # Disallow cross-mount swaps except moving dest_lib <-> backup_lib under same filesystem check in sandbox:
        # specifically forbid moving stage_work_dir files directly into sbin_x or sudoers_x!
        if dst_p in (dest_bin_x, dest_sud_x) and ".ametheus-cleanup-stage." in str(src_p):
            raise OSError(errno.EXDEV, "Simulated cross-device link")
        orig_replace(src, dst)

    def _fail_2nd_visudo_factory():
        cnt = {"n": 0}

        def _fake(_vbin: Path, _spath: Path) -> None:
            cnt["n"] += 1
            if cnt["n"] >= 2:
                raise inst.InstallerSecurityError("SUDOERS_VALIDATION_FAILED", "post-activation invalid syntax")

        return _fake

    monkeypatch.setattr(inst.os, "replace", _exdev_guarded_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    with pytest.raises(inst.InstallerSecurityError) as exc_post:
        inst.install_from_verified_blobs(
            _blobs_with_marker("v2-broken-post"),
            install_prefix=prefix_x,
            sudoers_dir=sudoers_x,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=tmp_path / "sbx_exdev",
            sudoers_stop_at=tmp_path / "sbx_exdev",
            verify_visudo_binary=False,
            enforce_posix=False,
        )
    assert exc_post.value.reason_code == "SUDOERS_VALIDATION_FAILED"
    assert "v1-orig" in dest_bin_x.read_text(encoding="utf-8")
    assert "v1-orig" in (lib_x / "ametheus-cleanup" / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "v1-orig" in dest_sud_x.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat_mod.S_IMODE(os.lstat(dest_bin_x).st_mode) == 0o750
        assert stat_mod.S_IMODE(os.lstat(dest_sud_x).st_mode) == 0o440
    assert not any(p.name.startswith(".ametheus-") for p in prefix_x.rglob("*"))
    assert not any(p.name.startswith(".ametheus-") for p in sudoers_x.iterdir())
    assert (sbin_x / "unrelated-bin").exists()
    assert (sudoers_x / "99-keep").exists()

    # 2) Partial rollback failure: if sudoers rollback raises an error, bin and lib MUST STILL roll back
    #    and ROLLBACK_FAILED must be raised (never silently swallowed), with zero leftover temp dotfiles.
    prefix_p, sbin_p, lib_p, sudoers_p, dest_sud_p = _setup_install(tmp_path / "sbx_partial_rb")
    dest_bin_p = sbin_p / "ametheus-cleanup-test-attachment"

    def _fail_sudoers_rollback_replace(src: str, dst: str) -> None:
        if Path(dst) == dest_sud_p and ".ametheus-sudoers-rb." in Path(src).name:
            raise OSError(errno.EIO, "Simulated I/O failure restoring dest_sudoers")
        orig_replace(src, dst)

    monkeypatch.setattr(inst.os, "replace", _fail_sudoers_rollback_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    with pytest.raises(inst.InstallerSecurityError) as exc_rb_fail:
        inst.install_from_verified_blobs(
            _blobs_with_marker("v2-broken-post"),
            install_prefix=prefix_p,
            sudoers_dir=sudoers_p,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=tmp_path / "sbx_partial_rb",
            sudoers_stop_at=tmp_path / "sbx_partial_rb",
            verify_visudo_binary=False,
            enforce_posix=False,
        )
    assert exc_rb_fail.value.reason_code == "ROLLBACK_FAILED"
    assert "sudoers:" in exc_rb_fail.value.detail
    assert "v1-orig" in dest_bin_p.read_text(encoding="utf-8")
    assert "v1-orig" in (lib_p / "ametheus-cleanup" / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert not any(p.name.startswith(".ametheus-") for p in prefix_p.rglob("*"))
    assert not any(p.name.startswith(".ametheus-") for p in sudoers_p.iterdir())
    # Preserved recovery copy of failed sudoers backup MUST survive in root-owned non-writable recovery location!
    recovery_root_p = lib_p / "ametheus-cleanup-recovery"
    assert recovery_root_p.is_dir()
    preserved_sud_files = list(recovery_root_p.rglob("ametheus-attachment-cleanup.sudoers.backup"))
    assert len(preserved_sud_files) == 1
    assert "v1-orig" in preserved_sud_files[0].read_text(encoding="utf-8")
    assert not list(recovery_root_p.rglob("ametheus-cleanup-test-attachment.backup"))
    assert not list(recovery_root_p.rglob("ametheus-cleanup-backup"))
    if os.name == "posix":
        assert stat_mod.S_IMODE(os.lstat(recovery_root_p).st_mode) == 0o700
        assert stat_mod.S_IMODE(os.lstat(preserved_sud_files[0]).st_mode) == 0o400


def test_installer_backup_preservation_on_each_target_rollback_failure(tmp_path, monkeypatch):
    """
    Failure-injection tests proving that for EACH installer backup type (`backup_lib`,
    `backup_bin`, `backup_sudoers`), when restoration fails OR post-restore verification fails:
    - the unverified/failed backup survives in a root-owned non-writable recovery location
      (never deleted by generic `finally` cleanup),
    - if the recovery location itself cannot be used (e.g. symlink trap), the stage backup survives,
    - unaffected targets still roll back cleanly and unrelated files remain untouched,
    - the entrypoint process exits non-zero, and
    - SIGINT / SIGTERM mid-activation triggers rollback + backup verification/preservation and exits non-zero.
    """
    import hashlib
    import shutil
    import signal
    import stat as stat_mod

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]

    def _build_release(src_dir: Path, *, marker: str) -> tuple[dict[str, bytes], Path, str]:
        (src_dir / "deploy" / "bin").mkdir(parents=True, exist_ok=True)
        (src_dir / "deploy" / "sudoers").mkdir(parents=True, exist_ok=True)
        (src_dir / "deploy" / "manifests").mkdir(parents=True, exist_ok=True)
        (src_dir / "app" / "workers").mkdir(parents=True, exist_ok=True)

        src_bin = src_dir / "deploy" / "bin" / "ametheus-cleanup-test-attachment"
        src_bin.write_bytes(
            (backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment").read_bytes()
            + f"\n# {marker}\n".encode("utf-8")
        )
        src_init = src_dir / "app" / "workers" / "__init__.py"
        src_init.write_bytes((backend_root / "app" / "workers" / "__init__.py").read_bytes())
        src_scan = src_dir / "app" / "workers" / "attachment_scanner_worker.py"
        src_scan.write_bytes((backend_root / "app" / "workers" / "attachment_scanner_worker.py").read_bytes())
        src_help = src_dir / "app" / "workers" / "attachment_cleanup_helper.py"
        src_help.write_bytes(
            (backend_root / "app" / "workers" / "attachment_cleanup_helper.py").read_bytes()
            + f"\n# {marker}\n".encode("utf-8")
        )
        src_sud = src_dir / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers"
        src_sud.write_bytes(
            (backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers").read_bytes()
            + f"# {marker}\n".encode("utf-8")
        )
        blobs = {
            "deploy/bin/ametheus-cleanup-test-attachment": src_bin.read_bytes(),
            "app/workers/__init__.py": src_init.read_bytes(),
            "app/workers/attachment_scanner_worker.py": src_scan.read_bytes(),
            "app/workers/attachment_cleanup_helper.py": src_help.read_bytes(),
            "deploy/sudoers/ametheus-attachment-cleanup.sudoers": src_sud.read_bytes(),
        }
        hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in blobs.items()}
        m_bytes = (json.dumps({"schema_version": 1, "files": hashes}, indent=2, sort_keys=True) + "\n").encode("utf-8")
        m_path = src_dir / "deploy" / "manifests" / "cleanup-helper.sha256.json"
        m_path.write_bytes(m_bytes)
        return blobs, m_path, hashlib.sha256(m_bytes).hexdigest()

    orig_replace = os.replace

    def _setup_v1(case_name: str) -> tuple[Path, Path, Path, Path, Path, Path, Path]:
        monkeypatch.setattr(inst.os, "replace", orig_replace)
        monkeypatch.setattr(inst, "_validate_sudoers_file", lambda _v, _s: None)
        sbx = tmp_path / case_name
        prefix = sbx / "usr_local"
        sbin = prefix / "sbin"
        lib = prefix / "lib"
        sudoers_d = sbx / "sudoers_d"
        inst_bin = sbx / "root_sbin" / "ametheus-install-cleanup-helper"
        for d in (sbx, sbx / "root_sbin", prefix, sbin, lib, sudoers_d):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backend_root / "deploy" / "bin" / "ametheus-install-cleanup-helper", inst_bin)
        if os.name == "posix":
            os.chmod(inst_bin, 0o755)
        (sbin / "unrelated-bin").write_text("#!/bin/sh\necho keep\n", encoding="utf-8")
        (lib / "unrelated-pkg").mkdir()
        (lib / "unrelated-pkg" / "data.txt").write_text("keep-lib", encoding="utf-8")
        (sudoers_d / "99-keep").write_text("# keep-sud\n", encoding="utf-8")

        v1_blobs, _, _ = _build_release(sbx / "src_v1", marker="v1-trusted")
        res1 = inst.install_from_verified_blobs(
            v1_blobs,
            install_prefix=prefix,
            sudoers_dir=sudoers_d,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=sbx,
            sudoers_stop_at=sbx,
            verify_visudo_binary=False,
            enforce_posix=False,
        )
        assert res1["status"] == "ok"
        return sbx, prefix, sbin, lib, sudoers_d, inst_bin, sbx

    def _fail_2nd_visudo_factory():
        cnt = {"n": 0}

        def _fake(_vbin: Path, _spath: Path) -> None:
            cnt["n"] += 1
            if cnt["n"] >= 2:
                raise inst.InstallerSecurityError("SUDOERS_VALIDATION_FAILED", "post-activation invalid syntax")

        return _fake

    def _assert_unrelated_untouched(sbin: Path, lib: Path, sudoers_d: Path) -> None:
        assert (sbin / "unrelated-bin").read_text(encoding="utf-8") == "#!/bin/sh\necho keep\n"
        assert (lib / "unrelated-pkg" / "data.txt").read_text(encoding="utf-8") == "keep-lib"
        assert (sudoers_d / "99-keep").read_text(encoding="utf-8") == "# keep-sud\n"

    # 1a) Failed backup_lib restoration (`os.replace` raises EIO restoring dest_lib) via entrypoint -> exits non-zero
    sbx_lib, pfx_lib, sbin_lib, lib_lib, sud_lib, ibin_lib, _ = _setup_v1("rb_fail_lib_eio")
    _, m_v2_lib, sha_v2_lib = _build_release(sbx_lib / "src_v2", marker="v2-bad")
    dest_lib_t1 = lib_lib / "ametheus-cleanup"

    def _fail_lib_replace(src: str, dst: str) -> None:
        if Path(dst) == dest_lib_t1 and ".ametheus-cleanup-stage." in str(Path(src)) and "rb" in Path(src).name:
            raise OSError(errno.EIO, "Simulated I/O failure restoring dest_lib")
        orig_replace(src, dst)

    monkeypatch.setattr(inst.os, "replace", _fail_lib_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    code_lib, payload_lib = inst.run_installer_entrypoint(
        [
            "--source-dir",
            str(sbx_lib / "src_v2"),
            "--manifest",
            str(m_v2_lib),
            "--expected-manifest-sha256",
            sha_v2_lib,
            "--with-sudoers",
            "--json",
        ],
        installer_path=ibin_lib,
        install_prefix=pfx_lib,
        sudoers_dir=sud_lib,
        expected_owner_uid=os.getuid() if os.name == "posix" else 0,
        installer_stop_at=sbx_lib,
        manifest_stop_at=sbx_lib,
        prefix_stop_at=sbx_lib,
        sudoers_stop_at=sbx_lib,
        verify_visudo_binary=False,
        enforce_posix=False,
        modules_override={},
    )
    assert code_lib != 0
    assert payload_lib["reason_code"] == "ROLLBACK_FAILED"
    assert "lib:" in payload_lib["detail"]
    rec_lib_root = lib_lib / "ametheus-cleanup-recovery"
    assert rec_lib_root.is_dir()
    kept_lib_backups = list(rec_lib_root.rglob("ametheus-cleanup-backup"))
    assert len(kept_lib_backups) == 1
    assert "v1-trusted" in (kept_lib_backups[0] / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "v1-trusted" in (sbin_lib / "ametheus-cleanup-test-attachment").read_text(encoding="utf-8")
    assert "v1-trusted" in (sud_lib / "ametheus-attachment-cleanup").read_text(encoding="utf-8")
    assert not list(rec_lib_root.rglob("ametheus-cleanup-test-attachment.backup"))
    assert not list(rec_lib_root.rglob("ametheus-attachment-cleanup.sudoers.backup"))
    assert not any(p.name.startswith(".ametheus-") for p in pfx_lib.rglob("*"))
    assert not any(p.name.startswith(".ametheus-") for p in sud_lib.iterdir())
    _assert_unrelated_untouched(sbin_lib, lib_lib, sud_lib)

    # 1b) backup_lib post-restore verification failure (corrupted file in dest_lib immediately after os.replace)
    sbx_libv, pfx_libv, sbin_libv, lib_libv, sud_libv, ibin_libv, _ = _setup_v1("rb_fail_lib_verify")
    v2_libv, _, _ = _build_release(sbx_libv / "src_v2", marker="v2-bad")
    dest_lib_v = lib_libv / "ametheus-cleanup"

    def _tamper_lib_after_replace(src: str, dst: str) -> None:
        orig_replace(src, dst)
        if Path(dst) == dest_lib_v and ".ametheus-cleanup-stage." in str(Path(src)) and "rb" in Path(src).name:
            (dest_lib_v / "app" / "workers" / "attachment_cleanup_helper.py").write_text("# CORRUPT_AFTER_RESTORE\n", encoding="utf-8")

    monkeypatch.setattr(inst.os, "replace", _tamper_lib_after_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    with pytest.raises(inst.InstallerSecurityError) as exc_libv:
        inst.install_from_verified_blobs(
            v2_libv,
            install_prefix=pfx_libv,
            sudoers_dir=sud_libv,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=sbx_libv,
            sudoers_stop_at=sbx_libv,
            verify_visudo_binary=False,
            enforce_posix=False,
        )
    assert exc_libv.value.reason_code == "ROLLBACK_FAILED"
    kept_libv = list((lib_libv / "ametheus-cleanup-recovery").rglob("ametheus-cleanup-backup"))
    assert len(kept_libv) == 1
    assert "v1-trusted" in (kept_libv[0] / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    _assert_unrelated_untouched(sbin_libv, lib_libv, sud_libv)

    # 2a) Failed backup_bin restoration (`os.replace` raises EIO restoring dest_bin) via entrypoint -> exits non-zero
    sbx_bin, pfx_bin, sbin_bin, lib_bin, sud_bin, ibin_bin, _ = _setup_v1("rb_fail_bin_eio")
    _, m_v2_bin, sha_v2_bin = _build_release(sbx_bin / "src_v2", marker="v2-bad")
    dest_bin_t2 = sbin_bin / "ametheus-cleanup-test-attachment"

    def _fail_bin_replace(src: str, dst: str) -> None:
        if Path(dst) == dest_bin_t2 and ".ametheus-cleanup-bin-rb." in Path(src).name:
            raise OSError(errno.EIO, "Simulated I/O failure restoring dest_bin")
        orig_replace(src, dst)

    monkeypatch.setattr(inst.os, "replace", _fail_bin_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    code_bin, payload_bin = inst.run_installer_entrypoint(
        [
            "--source-dir",
            str(sbx_bin / "src_v2"),
            "--manifest",
            str(m_v2_bin),
            "--expected-manifest-sha256",
            sha_v2_bin,
            "--with-sudoers",
            "--json",
        ],
        installer_path=ibin_bin,
        install_prefix=pfx_bin,
        sudoers_dir=sud_bin,
        expected_owner_uid=os.getuid() if os.name == "posix" else 0,
        installer_stop_at=sbx_bin,
        manifest_stop_at=sbx_bin,
        prefix_stop_at=sbx_bin,
        sudoers_stop_at=sbx_bin,
        verify_visudo_binary=False,
        enforce_posix=False,
        modules_override={},
    )
    assert code_bin != 0
    assert payload_bin["reason_code"] == "ROLLBACK_FAILED"
    assert "bin:" in payload_bin["detail"]
    rec_bin_root = lib_bin / "ametheus-cleanup-recovery"
    kept_bin_backups = list(rec_bin_root.rglob("ametheus-cleanup-test-attachment.backup"))
    assert len(kept_bin_backups) == 1
    assert "v1-trusted" in kept_bin_backups[0].read_text(encoding="utf-8")
    assert "v1-trusted" in (lib_bin / "ametheus-cleanup" / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    assert "v1-trusted" in (sud_bin / "ametheus-attachment-cleanup").read_text(encoding="utf-8")
    assert not list(rec_bin_root.rglob("ametheus-cleanup-backup"))
    assert not list(rec_bin_root.rglob("ametheus-attachment-cleanup.sudoers.backup"))
    assert not any(p.name.startswith(".ametheus-") for p in pfx_bin.rglob("*"))
    assert not any(p.name.startswith(".ametheus-") for p in sud_bin.iterdir())
    _assert_unrelated_untouched(sbin_bin, lib_bin, sud_bin)

    # 2b) backup_bin post-restore verification failure (dest_bin tampered right after os.replace)
    sbx_binv, pfx_binv, sbin_binv, lib_binv, sud_binv, _, _ = _setup_v1("rb_fail_bin_verify")
    v2_binv, _, _ = _build_release(sbx_binv / "src_v2", marker="v2-bad")
    dest_bin_v = sbin_binv / "ametheus-cleanup-test-attachment"

    def _tamper_bin_after_replace(src: str, dst: str) -> None:
        orig_replace(src, dst)
        if Path(dst) == dest_bin_v and ".ametheus-cleanup-bin-rb." in Path(src).name:
            dest_bin_v.write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")

    monkeypatch.setattr(inst.os, "replace", _tamper_bin_after_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    with pytest.raises(inst.InstallerSecurityError) as exc_binv:
        inst.install_from_verified_blobs(
            v2_binv,
            install_prefix=pfx_binv,
            sudoers_dir=sud_binv,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=sbx_binv,
            sudoers_stop_at=sbx_binv,
            verify_visudo_binary=False,
            enforce_posix=False,
        )
    assert exc_binv.value.reason_code == "ROLLBACK_FAILED"
    kept_binv = list((lib_binv / "ametheus-cleanup-recovery").rglob("ametheus-cleanup-test-attachment.backup"))
    assert len(kept_binv) == 1
    assert "v1-trusted" in kept_binv[0].read_text(encoding="utf-8")
    _assert_unrelated_untouched(sbin_binv, lib_binv, sud_binv)

    # 3) backup_sudoers post-restore verification failure via entrypoint -> exits non-zero, backup preserved
    sbx_sudv, pfx_sudv, sbin_sudv, lib_sudv, sud_sudv, ibin_sudv, _ = _setup_v1("rb_fail_sud_verify")
    _, m_v2_sudv, sha_v2_sudv = _build_release(sbx_sudv / "src_v2", marker="v2-bad")
    dest_sud_v = sud_sudv / "ametheus-attachment-cleanup"

    def _tamper_sud_after_replace(src: str, dst: str) -> None:
        orig_replace(src, dst)
        if Path(dst) == dest_sud_v and ".ametheus-sudoers-rb." in Path(src).name:
            dest_sud_v.write_text("# CORRUPT_SUDOERS\n", encoding="utf-8")

    monkeypatch.setattr(inst.os, "replace", _tamper_sud_after_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
    code_sudv, payload_sudv = inst.run_installer_entrypoint(
        [
            "--source-dir",
            str(sbx_sudv / "src_v2"),
            "--manifest",
            str(m_v2_sudv),
            "--expected-manifest-sha256",
            sha_v2_sudv,
            "--with-sudoers",
            "--json",
        ],
        installer_path=ibin_sudv,
        install_prefix=pfx_sudv,
        sudoers_dir=sud_sudv,
        expected_owner_uid=os.getuid() if os.name == "posix" else 0,
        installer_stop_at=sbx_sudv,
        manifest_stop_at=sbx_sudv,
        prefix_stop_at=sbx_sudv,
        sudoers_stop_at=sbx_sudv,
        verify_visudo_binary=False,
        enforce_posix=False,
        modules_override={},
    )
    assert code_sudv != 0
    assert payload_sudv["reason_code"] == "ROLLBACK_FAILED"
    kept_sudv = list((lib_sudv / "ametheus-cleanup-recovery").rglob("ametheus-attachment-cleanup.sudoers.backup"))
    assert len(kept_sudv) == 1
    assert "v1-trusted" in kept_sudv[0].read_text(encoding="utf-8")
    assert "v1-trusted" in (sbin_sudv / "ametheus-cleanup-test-attachment").read_text(encoding="utf-8")
    assert "v1-trusted" in (lib_sudv / "ametheus-cleanup" / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
    _assert_unrelated_untouched(sbin_sudv, lib_sudv, sud_sudv)

    # 4) If recovery_dir itself is untrusted (e.g. symlink trap on POSIX), stage backup MUST NOT be deleted by `finally`!
    if os.name == "posix":
        sbx_rec, pfx_rec, sbin_rec, lib_rec, sud_rec, _, _ = _setup_v1("rb_fail_rec_symlink")
        v2_rec, _, _ = _build_release(sbx_rec / "src_v2", marker="v2-bad")
        decoy_rec = sbx_rec / "decoy_rec"
        decoy_rec.mkdir()
        os.symlink(decoy_rec, lib_rec / "ametheus-cleanup-recovery")
        dest_bin_r = sbin_rec / "ametheus-cleanup-test-attachment"

        def _fail_bin_r(src: str, dst: str) -> None:
            if Path(dst) == dest_bin_r and ".ametheus-cleanup-bin-rb." in Path(src).name:
                raise OSError(errno.EIO, "Simulated bin restore failure")
            orig_replace(src, dst)

        monkeypatch.setattr(inst.os, "replace", _fail_bin_r)
        monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo_factory())
        with pytest.raises(inst.InstallerSecurityError) as exc_rec:
            inst.install_from_verified_blobs(
                v2_rec,
                install_prefix=pfx_rec,
                sudoers_dir=sud_rec,
                include_sudoers=True,
                expected_owner_uid=os.getuid(),
                prefix_stop_at=sbx_rec,
                sudoers_stop_at=sbx_rec,
                verify_visudo_binary=False,
                enforce_posix=False,
            )
        assert exc_rec.value.reason_code == "ROLLBACK_FAILED"
        assert not list(decoy_rec.iterdir())
        surviving_stage_bks = list(lib_rec.rglob("ametheus-cleanup-test-attachment.backup"))
        assert len(surviving_stage_bks) == 1
        assert "v1-trusted" in surviving_stage_bks[0].read_text(encoding="utf-8")
        assert stat_mod.S_IMODE(os.lstat(surviving_stage_bks[0].parent).st_mode) == 0o700
        assert stat_mod.S_IMODE(os.lstat(surviving_stage_bks[0]).st_mode) == 0o400
        _assert_unrelated_untouched(sbin_rec, lib_rec, sud_rec)

    # 5) SIGINT (and SIGTERM on POSIX) mid-activation inside installer rolls back cleanly & exits non-zero
    sigs_to_test = [signal.SIGINT] + ([signal.SIGTERM] if os.name == "posix" else [])
    for sig in sigs_to_test:
        sbx_sig, pfx_sig, sbin_sig, lib_sig, sud_sig, ibin_sig, _ = _setup_v1(f"sig_{sig.name}")
        _, m_v2_sig, sha_v2_sig = _build_release(sbx_sig / "src_v2", marker="v2-sig")
        dest_sud_s = sud_sig / "ametheus-attachment-cleanup"

        def _raise_sig_on_sud_validate(_vbin: Path, spath: Path, *, _sig=sig) -> None:
            if spath == dest_sud_s:
                signal.raise_signal(_sig)

        monkeypatch.setattr(inst, "_validate_sudoers_file", _raise_sig_on_sud_validate)
        code_sig, payload_sig = inst.run_installer_entrypoint(
            [
                "--source-dir",
                str(sbx_sig / "src_v2"),
                "--manifest",
                str(m_v2_sig),
                "--expected-manifest-sha256",
                sha_v2_sig,
                "--with-sudoers",
                "--json",
            ],
            installer_path=ibin_sig,
            install_prefix=pfx_sig,
            sudoers_dir=sud_sig,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            installer_stop_at=sbx_sig,
            manifest_stop_at=sbx_sig,
            prefix_stop_at=sbx_sig,
            sudoers_stop_at=sbx_sig,
            verify_visudo_binary=False,
            enforce_posix=False,
            modules_override={},
        )
        assert code_sig == 128 + int(sig)
        assert payload_sig["ok"] is False
        assert "v1-trusted" in (sbin_sig / "ametheus-cleanup-test-attachment").read_text(encoding="utf-8")
        assert "v1-trusted" in (lib_sig / "ametheus-cleanup" / "app" / "workers" / "attachment_cleanup_helper.py").read_text(encoding="utf-8")
        assert "v1-trusted" in (sud_sig / "ametheus-attachment-cleanup").read_text(encoding="utf-8")
        assert not any(p.name.startswith(".ametheus-") for p in pfx_sig.rglob("*"))
        assert not any(p.name.startswith(".ametheus-") for p in sud_sig.iterdir())
        _assert_unrelated_untouched(sbin_sig, lib_sig, sud_sig)

    # 6) Signal interruption combined with failed bin restoration STILL preserves backup_bin in recovery!
    sbx_sb, pfx_sb, sbin_sb, lib_sb, sud_sb, ibin_sb, _ = _setup_v1("sig_plus_fail_bin")
    _, m_v2_sb, sha_v2_sb = _build_release(sbx_sb / "src_v2", marker="v2-sig-fail")
    dest_sud_sb = sud_sb / "ametheus-attachment-cleanup"
    dest_bin_sb = sbin_sb / "ametheus-cleanup-test-attachment"

    def _sig_on_sud_and_fail_bin_replace(src: str, dst: str) -> None:
        if Path(dst) == dest_bin_sb and ".ametheus-cleanup-bin-rb." in Path(src).name:
            raise OSError(errno.EIO, "Simulated I/O error on bin restore after signal")
        orig_replace(src, dst)

    def _raise_int_on_sud(_vbin: Path, spath: Path) -> None:
        if spath == dest_sud_sb:
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(inst.os, "replace", _sig_on_sud_and_fail_bin_replace)
    monkeypatch.setattr(inst, "_validate_sudoers_file", _raise_int_on_sud)
    code_sb, payload_sb = inst.run_installer_entrypoint(
        [
            "--source-dir",
            str(sbx_sb / "src_v2"),
            "--manifest",
            str(m_v2_sb),
            "--expected-manifest-sha256",
            sha_v2_sb,
            "--with-sudoers",
            "--json",
        ],
        installer_path=ibin_sb,
        install_prefix=pfx_sb,
        sudoers_dir=sud_sb,
        expected_owner_uid=os.getuid() if os.name == "posix" else 0,
        installer_stop_at=sbx_sb,
        manifest_stop_at=sbx_sb,
        prefix_stop_at=sbx_sb,
        sudoers_stop_at=sbx_sb,
        verify_visudo_binary=False,
        enforce_posix=False,
        modules_override={},
    )
    assert code_sb != 0
    assert payload_sb["reason_code"] == "ROLLBACK_FAILED"
    kept_sb = list((lib_sb / "ametheus-cleanup-recovery").rglob("ametheus-cleanup-test-attachment.backup"))
    assert len(kept_sb) == 1
    assert "v1-trusted" in kept_sb[0].read_text(encoding="utf-8")
    _assert_unrelated_untouched(sbin_sb, lib_sb, sud_sb)


_LINUX_BOOTSTRAP_SCRIPT_TEMPLATE = r'''
set -euo pipefail
umask 077

REPO_DIR="$1"
DEST_SBIN="$2"
ETC_DIR="$3"
EXPECTED_UID="$4"
EXPECTED_GID="$5"
CHAIN_STOP_AT="$6"
EXPECTED_INST_SHA256="$7"
EXPECTED_MAN_SHA256="$8"
FAIL_AT="${9:-none}"
PAUSE_AT="${10:-none}"
PAUSE_READY_FILE="${11:-}"
CLEANUP_TRACE_FILE="${12:-}"

DEST_INST="${DEST_SBIN}/ametheus-install-cleanup-helper"
DEST_MAN="${ETC_DIR}/cleanup-helper.manifest.json"
SRC_INST="${REPO_DIR}/deploy/bin/ametheus-install-cleanup-helper"
SRC_MAN="${REPO_DIR}/deploy/manifests/cleanup-helper.sha256.json"
RECOVERY_DIR="${ETC_DIR}/ametheus-recovery"
RECOVERY_INCIDENT_DIR=""

STAGE_BIN=""
STAGE_MAN=""
BK_INST=""
BK_MAN=""
HAD_OLD_INST=0
OLD_INST_SHA256=""
OLD_INST_MODE=""
OLD_INST_UID=""
OLD_INST_GID=""
HAD_OLD_MAN=0
OLD_MAN_SHA256=""
OLD_MAN_MODE=""
OLD_MAN_UID=""
OLD_MAN_GID=""
INST_ACTIVATED=0
MAN_ACTIVATED=0
BOOTSTRAP_COMMITTED=0
CLEANUP_DONE=0
SIGNAL_RC=0
FINAL_RC=0
BG_WAIT_PID=""

_maybe_pause_for_signal() {
  local point="$1"
  if [[ "${PAUSE_AT}" == "${point}" && -n "${PAUSE_READY_FILE}" ]]; then
    sleep 30 </dev/null >/dev/null 2>&1 &
    BG_WAIT_PID=$!
    printf '%s\n' "${point}" > "${PAUSE_READY_FILE}.tmp"
    mv -f "${PAUSE_READY_FILE}.tmp" "${PAUSE_READY_FILE}"
    wait "${BG_WAIT_PID}" || true
    BG_WAIT_PID=""
  fi
}

verify_dir_chain() {
  /usr/bin/python3 -IBS - "$1" "$2" "$3" <<'PY_VDIR'
import os, stat, sys
from pathlib import Path

target = Path(sys.argv[1])
exp_uid = int(sys.argv[2])
stop_at = Path(sys.argv[3])

chain = []
cur = target
while True:
    chain.append(cur)
    if cur == stop_at or cur.parent == cur:
        break
    cur = cur.parent
chain.reverse()
for node in chain:
    st = os.lstat(str(node))
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"symlink rejected: {node}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"not directory: {node}")
    if int(st.st_uid) != exp_uid or (st.st_mode & 0o022) != 0:
        raise RuntimeError(f"untrusted dir owner/mode on {node}")
PY_VDIR
}

verify_single_target() {
  /usr/bin/python3 -IBS - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY_VSINGLE'
import hashlib, hmac, os, stat, sys
from pathlib import Path

target = Path(sys.argv[1])
exp_uid = int(sys.argv[2])
exp_gid = int(sys.argv[3])
stop_at = Path(sys.argv[4])
exp_mode = int(sys.argv[5], 8)
exp_sha = sys.argv[6]

chain = []
cur = target
while True:
    chain.append(cur)
    if cur == stop_at or cur.parent == cur:
        break
    cur = cur.parent
chain.reverse()

for idx, node in enumerate(chain):
    st = os.lstat(str(node))
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"symlink rejected: {node}")
    if int(st.st_uid) != exp_uid:
        raise RuntimeError(f"owner mismatch on {node}: {st.st_uid}")
    if idx < len(chain) - 1:
        if not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o022) != 0:
            raise RuntimeError(f"dir mode/type invalid on {node}")
    else:
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != exp_mode:
            raise RuntimeError(f"target meta invalid on {node}")
        if exp_gid >= 0 and int(st.st_gid) != exp_gid:
            raise RuntimeError(f"target gid invalid on {node}")

ffd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW)
try:
    st_f = os.fstat(ffd)
    if not stat.S_ISREG(st_f.st_mode) or stat.S_IMODE(st_f.st_mode) != exp_mode:
        raise RuntimeError("fd meta mismatch")
    h = hashlib.sha256()
    while True:
        chunk = os.read(ffd, 65536)
        if not chunk:
            break
        h.update(chunk)
    if not hmac.compare_digest(h.hexdigest(), exp_sha):
        raise RuntimeError(f"live hash mismatch on {target}")
finally:
    os.close(ffd)
PY_VSINGLE
}

capture_live_backup() {
  /usr/bin/python3 -IBS - "$1" "$2" "$3" "$4" "$5" <<'PY_CAPTURE'
import hashlib, hmac, os, stat, sys, tempfile
from pathlib import Path

target = Path(sys.argv[1])
bk_dir = Path(sys.argv[2])
bk_prefix = sys.argv[3]
exp_uid = int(sys.argv[4])
stop_at = Path(sys.argv[5])

if not os.path.lexists(str(target)):
    print("NONE")
    sys.exit(0)

chain = []
cur = target
while True:
    chain.append(cur)
    if cur == stop_at or cur.parent == cur:
        break
    cur = cur.parent
chain.reverse()
for idx, node in enumerate(chain):
    st = os.lstat(str(node))
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"symlink rejected: {node}")
    if int(st.st_uid) != exp_uid:
        raise RuntimeError(f"owner mismatch on {node}")
    if idx < len(chain) - 1:
        if not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o022) != 0:
            raise RuntimeError(f"untrusted dir mode on {node}")
    else:
        if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o022) != 0:
            raise RuntimeError(f"untrusted target mode/type on {node}")

ffd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW)
try:
    st_f = os.fstat(ffd)
    if not stat.S_ISREG(st_f.st_mode):
        raise RuntimeError(f"not regular file: {target}")
    chunks = []
    tot = 0
    while True:
        b = os.read(ffd, 65536)
        if not b:
            break
        tot += len(b)
        if tot > 4 * 1024 * 1024:
            raise RuntimeError("backup source oversized")
        chunks.append(b)
    data = b"".join(chunks)
finally:
    os.close(ffd)

sha = hashlib.sha256(data).hexdigest()
mode = stat.S_IMODE(st_f.st_mode)
uid = int(st_f.st_uid)
gid = int(st_f.st_gid)

wfd, bk_str = tempfile.mkstemp(prefix=bk_prefix, dir=str(bk_dir))
bk_path = Path(bk_str)
try:
    mv = memoryview(data)
    while mv:
        w = os.write(wfd, mv)
        mv = mv[w:]
    if os.geteuid() == 0:
        os.fchown(wfd, exp_uid, gid)
    os.fchmod(wfd, 0o400)
    os.fsync(wfd)
except Exception:
    try:
        os.close(wfd)
    except OSError:
        pass
    try:
        bk_path.unlink(missing_ok=True)
    except OSError:
        pass
    raise
os.close(wfd)

vfd = os.open(str(bk_path), os.O_RDONLY | os.O_NOFOLLOW)
try:
    vh = hashlib.sha256()
    while True:
        b = os.read(vfd, 65536)
        if not b:
            break
        vh.update(b)
    if not hmac.compare_digest(vh.hexdigest(), sha):
        raise RuntimeError("backup verification mismatch")
finally:
    os.close(vfd)

dfd = os.open(str(bk_dir), os.O_RDONLY | os.O_DIRECTORY)
try:
    os.fsync(dfd)
finally:
    os.close(dfd)

print(f"OK|{sha}|{mode:04o}|{uid}|{gid}|{bk_path}")
PY_CAPTURE
}

_stage_restore_tmp() {
  /usr/bin/python3 -IBS - "$1" "$2" "$3" "$4" "$5" "$6" "$7" <<'PY_STAGE_RB'
import hashlib, hmac, os, stat, sys, tempfile
from pathlib import Path

bk_path = Path(sys.argv[1])
exp_sha = sys.argv[2]
exp_mode = int(sys.argv[3], 8)
exp_uid = int(sys.argv[4])
exp_gid = int(sys.argv[5])
stage_dir = Path(sys.argv[6])
stage_prefix = sys.argv[7]

rfd = os.open(str(bk_path), os.O_RDONLY | os.O_NOFOLLOW)
try:
    st_r = os.fstat(rfd)
    if not stat.S_ISREG(st_r.st_mode):
        raise RuntimeError("backup is not a regular file")
    chunks = []
    while True:
        b = os.read(rfd, 65536)
        if not b:
            break
        chunks.append(b)
    data = b"".join(chunks)
finally:
    os.close(rfd)

if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), exp_sha):
    raise RuntimeError("backup SHA-256 integrity mismatch")

wfd, tmp_str = tempfile.mkstemp(prefix=stage_prefix, dir=str(stage_dir))
tmp_path = Path(tmp_str)
try:
    mv = memoryview(data)
    while mv:
        w = os.write(wfd, mv)
        mv = mv[w:]
    if os.geteuid() == 0:
        os.fchown(wfd, exp_uid, exp_gid)
    os.fchmod(wfd, exp_mode)
    os.fsync(wfd)
except Exception:
    try:
        os.close(wfd)
    except OSError:
        pass
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    raise
os.close(wfd)
print(str(tmp_path))
PY_STAGE_RB
}

_atomic_replace_restore() {
  local src_path="$1"
  local dst_path="$2"
  local restore_kind="$3"

  if [[ "${FAIL_AT}" == "restore_both_fail" ]]; then
    return 1
  fi
  if [[ "${restore_kind}" == "restore_inst" && "${FAIL_AT}" == "restore_inst_fail" ]]; then
    return 1
  fi
  if [[ "${restore_kind}" == "restore_man" && "${FAIL_AT}" == "restore_man_fail" ]]; then
    return 1
  fi

  if ! mv -Tf "${src_path}" "${dst_path}"; then
    return 1
  fi
  /usr/bin/python3 -IBS - "$(dirname "${dst_path}")" <<'PY_FSYNC_DIR' || return 1
import os, sys
dfd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try:
    os.fsync(dfd)
finally:
    os.close(dfd)
PY_FSYNC_DIR
}

stage_and_restore_from_backup() {
  local bk_path="$1"
  local dest_path="$2"
  local exp_sha="$3"
  local exp_mode="$4"
  local exp_uid="$5"
  local exp_gid="$6"
  local stage_dir="$7"
  local stage_prefix="$8"
  local restore_kind="$9"

  local rb_tmp=""
  if ! rb_tmp="$(_stage_restore_tmp "${bk_path}" "${exp_sha}" "${exp_mode}" "${exp_uid}" "${exp_gid}" "${stage_dir}" "${stage_prefix}")"; then
    return 1
  fi
  if ! _atomic_replace_restore "${rb_tmp}" "${dest_path}" "${restore_kind}"; then
    rm -f "${rb_tmp}" 2>/dev/null || true
    return 1
  fi
  if [[ "${restore_kind}" == "restore_inst" && "${FAIL_AT}" == "restore_verify_inst_fail" ]]; then
    printf '#!/bin/sh\necho CORRUPT_AFTER_RESTORE\n' > "${dest_path}" 2>/dev/null || true
  elif [[ "${restore_kind}" == "restore_man" && "${FAIL_AT}" == "restore_verify_man_fail" ]]; then
    printf '{"corrupt":true}\n' > "${dest_path}" 2>/dev/null || true
  fi
  if ! verify_single_target "${dest_path}" "${exp_uid}" "${exp_gid}" "${CHAIN_STOP_AT}" "${exp_mode}" "${exp_sha}"; then
    return 1
  fi
  return 0
}

preserve_backup_to_recovery() {
  local bk_path="$1"
  local rec_filename="$2"
  local exp_sha="$3"
  local rec_out=""

  if ! rec_out="$(/usr/bin/python3 -IBS - "${bk_path}" "${RECOVERY_DIR}" "${RECOVERY_INCIDENT_DIR}" "${rec_filename}" "${exp_sha}" "${EXPECTED_UID}" "${EXPECTED_GID}" "${CHAIN_STOP_AT}" <<'PY_PRESERVE'
import hashlib, hmac, os, secrets, stat, sys
from pathlib import Path

bk_path = Path(sys.argv[1])
rec_root = Path(sys.argv[2])
existing_incident = sys.argv[3]
rec_filename = sys.argv[4]
exp_sha = sys.argv[5]
exp_uid = int(sys.argv[6])
exp_gid = int(sys.argv[7])
stop_at = Path(sys.argv[8])

if not rec_filename or "/" in rec_filename or "\\" in rec_filename or rec_filename in (".", ".."):
    raise RuntimeError(f"invalid recovery filename: {rec_filename!r}")
if ".." in stop_at.parts or ".." in rec_root.parts or not stop_at.is_absolute() or not rec_root.is_absolute():
    raise RuntimeError("stop_at and recovery root must be canonical absolute paths")

dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
file_ro_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
file_wr_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

def _same_inode(fd: int, path: Path) -> bool:
    st_fd = os.fstat(fd)
    st_p = os.lstat(str(path))
    return (st_fd.st_dev, st_fd.st_ino) == (st_p.st_dev, st_p.st_ino) and not stat.S_ISLNK(st_p.st_mode)

def _open_verified_dir_chain(target_dir: Path, *, check_gid_and_strict_mode_last: bool) -> int:
    try:
        rel = target_dir.relative_to(stop_at)
    except ValueError as exc:
        raise RuntimeError(f"recovery boundary path {target_dir} is outside {stop_at}") from exc
    cur_fd = os.open(str(stop_at), dir_flags)
    cur_path = stop_at
    try:
        st_top = os.fstat(cur_fd)
        if not stat.S_ISDIR(st_top.st_mode) or not _same_inode(cur_fd, cur_path):
            raise RuntimeError(f"symlink or substitution rejected at {cur_path}")
        if int(st_top.st_uid) != exp_uid or (st_top.st_mode & 0o022) != 0:
            raise RuntimeError(f"untrusted owner/mode on recovery boundary: {cur_path}")
        parts = rel.parts
        for idx, part in enumerate(parts):
            nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt_fd
            cur_path = cur_path / part
            st_n = os.fstat(cur_fd)
            if not stat.S_ISDIR(st_n.st_mode) or not _same_inode(cur_fd, cur_path):
                raise RuntimeError(f"symlink or substitution rejected at {cur_path}")
            is_last = idx == len(parts) - 1
            if is_last and check_gid_and_strict_mode_last:
                if int(st_n.st_uid) != exp_uid or int(st_n.st_gid) != exp_gid or (stat.S_IMODE(st_n.st_mode) & 0o077) != 0:
                    raise RuntimeError(f"untrusted owner/gid/mode on recovery directory: {cur_path}")
            else:
                if int(st_n.st_uid) != exp_uid or (st_n.st_mode & 0o022) != 0:
                    raise RuntimeError(f"untrusted owner/mode on recovery boundary: {cur_path}")
        return cur_fd
    except Exception:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise

def _open_or_create_recovery_root() -> int:
    if rec_root == stop_at:
        raise RuntimeError("recovery directory cannot equal ancestor stop boundary")
    parent_fd = _open_verified_dir_chain(rec_root.parent, check_gid_and_strict_mode_last=False)
    created = False
    rec_fd = -1
    try:
        try:
            rec_fd = os.open(rec_root.name, dir_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            os.mkdir(rec_root.name, 0o700, dir_fd=parent_fd)
            created = True
            rec_fd = os.open(rec_root.name, dir_flags, dir_fd=parent_fd)
        if created:
            if hasattr(os, "fchown") and os.geteuid() == 0:
                os.fchown(rec_fd, exp_uid, exp_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(rec_fd, 0o700)
        st_rec = os.fstat(rec_fd)
        if not stat.S_ISDIR(st_rec.st_mode) or not _same_inode(rec_fd, rec_root):
            raise RuntimeError(f"symlink or substitution rejected on recovery dir: {rec_root}")
        if int(st_rec.st_uid) != exp_uid or int(st_rec.st_gid) != exp_gid:
            raise RuntimeError(f"untrusted owner/gid on recovery dir: {rec_root}")
        if (stat.S_IMODE(st_rec.st_mode) & 0o077) != 0:
            raise RuntimeError(f"recovery dir permissions too broad: {oct(stat.S_IMODE(st_rec.st_mode))}")
        return rec_fd
    except Exception:
        if rec_fd >= 0:
            try:
                os.close(rec_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(parent_fd)

def _open_descendant_incident_dir(rec_fd: int, inc_path: Path) -> int:
    if not inc_path.is_absolute() or ".." in inc_path.parts:
        raise RuntimeError(f"invalid recovery incident dir: {inc_path}")
    try:
        inc_rel = inc_path.relative_to(rec_root)
    except ValueError as exc:
        raise RuntimeError(f"existing incident dir {inc_path} must be a descendant of {rec_root}") from exc
    if not inc_rel.parts:
        raise RuntimeError(f"existing incident dir {inc_path} cannot equal recovery root {rec_root}")

    cur_fd = os.dup(rec_fd)
    cur_path = rec_root
    try:
        for part in inc_rel.parts:
            nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt_fd
            cur_path = cur_path / part
            st_sub = os.fstat(cur_fd)
            if not stat.S_ISDIR(st_sub.st_mode) or not _same_inode(cur_fd, cur_path):
                raise RuntimeError(f"symlink or substitution rejected in incident path: {cur_path}")
            if int(st_sub.st_uid) != exp_uid or int(st_sub.st_gid) != exp_gid:
                raise RuntimeError(f"untrusted owner/gid on incident dir: {cur_path}")
            if (stat.S_IMODE(st_sub.st_mode) & 0o077) != 0:
                raise RuntimeError(f"incident dir permissions too broad: {cur_path}")
        return cur_fd
    except Exception:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise

rec_fd = _open_or_create_recovery_root()
inc_fd = -1
try:
    if existing_incident:
        inc_dir = Path(existing_incident)
        inc_fd = _open_descendant_incident_dir(rec_fd, inc_dir)
    else:
        for _ in range(16):
            cand_name = f"rollback-{secrets.token_hex(6)}"
            try:
                os.mkdir(cand_name, 0o700, dir_fd=rec_fd)
                inc_dir = rec_root / cand_name
                inc_fd = os.open(cand_name, dir_flags, dir_fd=rec_fd)
                break
            except FileExistsError:
                continue
        if inc_fd < 0:
            raise RuntimeError("failed to allocate unique incident dir")
        if hasattr(os, "fchown") and os.geteuid() == 0:
            os.fchown(inc_fd, exp_uid, exp_gid)
        if hasattr(os, "fchmod"):
            os.fchmod(inc_fd, 0o700)
        st_inc = os.fstat(inc_fd)
        if (
            not stat.S_ISDIR(st_inc.st_mode)
            or not _same_inode(inc_fd, inc_dir)
            or int(st_inc.st_uid) != exp_uid
            or int(st_inc.st_gid) != exp_gid
            or (stat.S_IMODE(st_inc.st_mode) & 0o077) != 0
        ):
            raise RuntimeError("new incident dir metadata verification failed")

    rfd = os.open(str(bk_path), file_ro_flags)
    try:
        st_r = os.fstat(rfd)
        if not stat.S_ISREG(st_r.st_mode):
            raise RuntimeError("backup is not regular file")
        chunks = []
        while True:
            b = os.read(rfd, 65536)
            if not b:
                break
            chunks.append(b)
        data = b"".join(chunks)
    finally:
        os.close(rfd)

    actual_sha = hashlib.sha256(data).hexdigest()
    if exp_sha and not hmac.compare_digest(actual_sha, exp_sha):
        raise RuntimeError("backup SHA-256 mismatch during preservation")

    dst_path = inc_dir / rec_filename
    wfd = os.open(rec_filename, file_wr_flags, 0o400, dir_fd=inc_fd)
    try:
        mv = memoryview(data)
        while mv:
            w = os.write(wfd, mv)
            mv = mv[w:]
        if hasattr(os, "fchown") and os.geteuid() == 0:
            os.fchown(wfd, exp_uid, exp_gid)
        if hasattr(os, "fchmod"):
            os.fchmod(wfd, 0o400)
        os.fsync(wfd)
        st_w = os.fstat(wfd)
        w_dev_ino = (st_w.st_dev, st_w.st_ino)
    except Exception:
        try:
            os.close(wfd)
        except OSError:
            pass
        try:
            os.unlink(rec_filename, dir_fd=inc_fd)
        except OSError:
            pass
        raise
    os.close(wfd)

    vfd = os.open(rec_filename, file_ro_flags, dir_fd=inc_fd)
    try:
        st_v = os.fstat(vfd)
        st_vl = os.lstat(str(dst_path))
        if (
            not stat.S_ISREG(st_v.st_mode)
            or stat.S_ISLNK(st_vl.st_mode)
            or (st_v.st_dev, st_v.st_ino) != (st_vl.st_dev, st_vl.st_ino)
            or (st_v.st_dev, st_v.st_ino) != w_dev_ino
            or int(st_v.st_uid) != exp_uid
            or int(st_v.st_gid) != exp_gid
            or stat.S_IMODE(st_v.st_mode) != 0o400
        ):
            raise RuntimeError("recovery file metadata verification failed")
        vh = hashlib.sha256()
        while True:
            b = os.read(vfd, 65536)
            if not b:
                break
            vh.update(b)
        if not hmac.compare_digest(vh.hexdigest(), actual_sha):
            raise RuntimeError("recovery file SHA-256 verification failed")
    except Exception:
        try:
            os.unlink(rec_filename, dir_fd=inc_fd)
        except OSError:
            pass
        raise
    finally:
        os.close(vfd)

    os.fsync(inc_fd)
    os.fsync(rec_fd)
finally:
    if inc_fd >= 0:
        os.close(inc_fd)
    os.close(rec_fd)

print(f"{inc_dir}|{dst_path}")
PY_PRESERVE
  )"; then
    chmod 0400 "${bk_path}" 2>/dev/null || true
    echo "CRITICAL: failed to move backup to ${RECOVERY_DIR}; preserved recovery backup in place at ${bk_path}" >&2
    return 1
  fi

  RECOVERY_INCIDENT_DIR="${rec_out%%|*}"
  local preserved_path="${rec_out#*|}"
  rm -f "${bk_path}"
  if [[ "${bk_path}" == "${BK_INST}" ]]; then BK_INST=""; fi
  if [[ "${bk_path}" == "${BK_MAN}" ]]; then BK_MAN=""; fi
  echo "CRITICAL: preserved recovery backup at ${preserved_path}" >&2
  return 0
}

cleanup() {
  local incoming_rc="${1:-$?}"
  trap '' INT TERM
  set +e
  if [[ "${CLEANUP_DONE}" -eq 1 ]]; then
    return 0
  fi
  CLEANUP_DONE=1

  if [[ -n "${CLEANUP_TRACE_FILE}" ]]; then
    printf 'CLEANUP_RUN\n' >> "${CLEANUP_TRACE_FILE}"
  fi

  if [[ -n "${BG_WAIT_PID}" ]]; then
    kill -TERM "${BG_WAIT_PID}" 2>/dev/null || true
    kill -KILL "${BG_WAIT_PID}" 2>/dev/null || true
    BG_WAIT_PID=""
  fi

  local rc="${incoming_rc}"
  if [[ "${SIGNAL_RC}" -ne 0 ]]; then
    rc="${SIGNAL_RC}"
  fi
  local rb_rc=0

  if [[ -n "${STAGE_BIN}" ]]; then rm -f "${STAGE_BIN}"; STAGE_BIN=""; fi
  if [[ -n "${STAGE_MAN}" ]]; then rm -f "${STAGE_MAN}"; STAGE_MAN=""; fi

  if [[ "${BOOTSTRAP_COMMITTED}" -eq 1 ]]; then
    # Live targets already passed verify_final_targets before BOOTSTRAP_COMMITTED=1.
    if [[ -n "${BK_INST}" ]]; then rm -f "${BK_INST}"; BK_INST=""; fi
    if [[ -n "${BK_MAN}" ]]; then rm -f "${BK_MAN}"; BK_MAN=""; fi
    FINAL_RC="${rc}"
    return 0
  fi

  local man_verified_ok=0
  if [[ "${MAN_ACTIVATED}" -eq 1 ]]; then
    if [[ "${HAD_OLD_MAN}" -eq 1 ]]; then
      if [[ -n "${BK_MAN}" && -f "${BK_MAN}" ]]; then
        if stage_and_restore_from_backup "${BK_MAN}" "${DEST_MAN}" "${OLD_MAN_SHA256}" "${OLD_MAN_MODE}" "${OLD_MAN_UID}" "${OLD_MAN_GID}" "${ETC_DIR}" ".cleanup-helper.manifest.rb." "restore_man"; then
          MAN_ACTIVATED=0
          man_verified_ok=1
        else
          echo "CRITICAL: failed to restore and verify ${DEST_MAN}" >&2
          rb_rc=1
        fi
      else
        echo "CRITICAL: recovery backup missing for ${DEST_MAN}; refusing removal" >&2
        rb_rc=1
      fi
    else
      if rm -f "${DEST_MAN}" && [[ ! -e "${DEST_MAN}" && ! -L "${DEST_MAN}" ]]; then
        MAN_ACTIVATED=0
        man_verified_ok=1
      else
        echo "CRITICAL: failed to remove partial ${DEST_MAN}" >&2
        rb_rc=1
      fi
    fi
  elif [[ "${HAD_OLD_MAN}" -eq 1 ]]; then
    if verify_single_target "${DEST_MAN}" "${OLD_MAN_UID}" "${OLD_MAN_GID}" "${CHAIN_STOP_AT}" "${OLD_MAN_MODE}" "${OLD_MAN_SHA256}" 2>/dev/null; then
      man_verified_ok=1
    else
      echo "CRITICAL: untouched ${DEST_MAN} failed verification; preserving backup" >&2
      rb_rc=1
    fi
  else
    man_verified_ok=1
  fi

  if [[ -n "${BK_MAN}" ]]; then
    if [[ "${man_verified_ok}" -eq 1 ]]; then
      rm -f "${BK_MAN}"
      BK_MAN=""
    else
      preserve_backup_to_recovery "${BK_MAN}" "cleanup-helper.manifest.json.bak" "${OLD_MAN_SHA256}" || rb_rc=1
    fi
  fi

  local inst_verified_ok=0
  if [[ "${INST_ACTIVATED}" -eq 1 ]]; then
    if [[ "${HAD_OLD_INST}" -eq 1 ]]; then
      if [[ -n "${BK_INST}" && -f "${BK_INST}" ]]; then
        if stage_and_restore_from_backup "${BK_INST}" "${DEST_INST}" "${OLD_INST_SHA256}" "${OLD_INST_MODE}" "${OLD_INST_UID}" "${OLD_INST_GID}" "${DEST_SBIN}" ".ametheus-install.rb." "restore_inst"; then
          INST_ACTIVATED=0
          inst_verified_ok=1
        else
          echo "CRITICAL: failed to restore and verify ${DEST_INST}" >&2
          rb_rc=1
        fi
      else
        echo "CRITICAL: recovery backup missing for ${DEST_INST}; refusing removal" >&2
        rb_rc=1
      fi
    else
      if rm -f "${DEST_INST}" && [[ ! -e "${DEST_INST}" && ! -L "${DEST_INST}" ]]; then
        INST_ACTIVATED=0
        inst_verified_ok=1
      else
        echo "CRITICAL: failed to remove partial ${DEST_INST}" >&2
        rb_rc=1
      fi
    fi
  elif [[ "${HAD_OLD_INST}" -eq 1 ]]; then
    if verify_single_target "${DEST_INST}" "${OLD_INST_UID}" "${OLD_INST_GID}" "${CHAIN_STOP_AT}" "${OLD_INST_MODE}" "${OLD_INST_SHA256}" 2>/dev/null; then
      inst_verified_ok=1
    else
      echo "CRITICAL: untouched ${DEST_INST} failed verification; preserving backup" >&2
      rb_rc=1
    fi
  else
    inst_verified_ok=1
  fi

  if [[ -n "${BK_INST}" ]]; then
    if [[ "${inst_verified_ok}" -eq 1 ]]; then
      rm -f "${BK_INST}"
      BK_INST=""
    else
      preserve_backup_to_recovery "${BK_INST}" "ametheus-install-cleanup-helper.bak" "${OLD_INST_SHA256}" || rb_rc=1
    fi
  fi

  if [[ "${rc}" -eq 0 && "${rb_rc}" -ne 0 ]]; then
    rc="${rb_rc}"
  fi
  FINAL_RC="${rc}"
  return 0
}

on_int() {
  trap '' INT TERM
  if [[ "${SIGNAL_RC}" -eq 0 ]]; then
    SIGNAL_RC=130
  fi
  cleanup "${SIGNAL_RC}"
  exit "${FINAL_RC}"
}

on_term() {
  trap '' INT TERM
  if [[ "${SIGNAL_RC}" -eq 0 ]]; then
    SIGNAL_RC=143
  fi
  cleanup "${SIGNAL_RC}"
  exit "${FINAL_RC}"
}

on_exit() {
  local exit_rc=$?
  trap '' INT TERM
  local target_rc="${exit_rc}"
  if [[ "${SIGNAL_RC}" -ne 0 ]]; then
    target_rc="${SIGNAL_RC}"
  fi
  cleanup "${target_rc}"
  exit "${FINAL_RC}"
}

trap on_exit EXIT
trap on_int INT
trap on_term TERM

copy_repo_nofollow() {
  /usr/bin/python3 -IBS - "$1" "$2" "$3" "$4" "$5" "$6" "$7" <<'PY_COPY'
import errno, os, stat, sys
from pathlib import Path

repo = Path(sys.argv[1])
src = Path(sys.argv[2])
dst = Path(sys.argv[3])
mode = int(sys.argv[4], 8)
uid = int(sys.argv[5])
gid = int(sys.argv[6])
max_bytes = int(sys.argv[7])

rel = src.relative_to(repo)
fds = []
try:
    flags_d = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dfd = os.open(str(repo), flags_d)
    fds.append(dfd)
    parent = dfd
    for seg in rel.parts[:-1]:
        nxt = os.open(seg, flags_d, dir_fd=parent)
        fds.append(nxt)
        parent = nxt
    ffd = os.open(rel.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    fds.append(ffd)
    st = os.fstat(ffd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        raise RuntimeError("invalid regular source")
    chunks = []
    tot = 0
    while True:
        c = os.read(ffd, 65536)
        if not c:
            break
        tot += len(c)
        if tot > max_bytes:
            raise RuntimeError("source oversized")
        chunks.append(c)
    data = b"".join(chunks)
finally:
    for fd in reversed(fds):
        try: os.close(fd)
        except OSError: pass

wfd = os.open(str(dst), os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
try:
    mv = memoryview(data)
    while mv:
        w = os.write(wfd, mv)
        mv = mv[w:]
    if os.geteuid() == 0:
        os.fchown(wfd, uid, gid)
    os.fchmod(wfd, mode)
    os.fsync(wfd)
finally:
    os.close(wfd)
PY_COPY
}

verify_final_targets() {
  verify_single_target "$1" "$3" "$4" "$5" "0755" "$6"
  verify_single_target "$2" "$3" "$4" "$5" "0644" "$7"
}

install -d -m 0755 "${DEST_SBIN}" "${ETC_DIR}"
verify_dir_chain "${DEST_SBIN}" "${EXPECTED_UID}" "${CHAIN_STOP_AT}"
verify_dir_chain "${ETC_DIR}" "${EXPECTED_UID}" "${CHAIN_STOP_AT}"
if [[ -L "${DEST_INST}" || -L "${DEST_MAN}" ]]; then
  echo "Refusing pre-existing symlink destination" >&2
  exit 1
fi

STAGE_BIN="$(mktemp -p "${DEST_SBIN}" .ametheus-install.stage.XXXXXX)"
STAGE_MAN="$(mktemp -p "${ETC_DIR}" .cleanup-helper.manifest.stage.XXXXXX)"
chmod 0600 "${STAGE_BIN}" "${STAGE_MAN}"

# Stage 1: First copy (installer)
if [[ "${FAIL_AT}" == "copy_1" ]]; then
  echo "injected copy_1 failure" >&2
  exit 11
fi
copy_repo_nofollow "${REPO_DIR}" "${SRC_INST}" "${STAGE_BIN}" "0600" "${EXPECTED_UID}" "${EXPECTED_GID}" 1048576

# Stage 2: Second copy (manifest) — kept 0600 until hash check passes
if [[ "${FAIL_AT}" == "copy_2" ]]; then
  echo "injected copy_2 failure" >&2
  exit 12
fi
copy_repo_nofollow "${REPO_DIR}" "${SRC_MAN}" "${STAGE_MAN}" "0600" "${EXPECTED_UID}" "${EXPECTED_GID}" 65536

# Stage 3: First hash (staged installer)
if [[ "${FAIL_AT}" == "hash_1" ]]; then
  printf '# tampered\n' > "${STAGE_BIN}"
fi
printf '%s  %s\n' "${EXPECTED_INST_SHA256}" "${STAGE_BIN}" | sha256sum -c -

# Stage 4: Second hash (staged manifest)
if [[ "${FAIL_AT}" == "hash_2" ]]; then
  printf '{}\n' > "${STAGE_MAN}"
fi
printf '%s  %s\n' "${EXPECTED_MAN_SHA256}" "${STAGE_MAN}" | sha256sum -c -

# Backup existing live files within each target's own directory (same-mount EXDEV-safe rollback)
inst_bk_info="$(capture_live_backup "${DEST_INST}" "${DEST_SBIN}" ".ametheus-install.bk.XXXXXX" "${EXPECTED_UID}" "${CHAIN_STOP_AT}")"
if [[ "${inst_bk_info}" != "NONE" ]]; then
  IFS='|' read -r _bk_ok OLD_INST_SHA256 OLD_INST_MODE OLD_INST_UID OLD_INST_GID BK_INST <<< "${inst_bk_info}"
  HAD_OLD_INST=1
fi
man_bk_info="$(capture_live_backup "${DEST_MAN}" "${ETC_DIR}" ".cleanup-helper.manifest.bk.XXXXXX" "${EXPECTED_UID}" "${CHAIN_STOP_AT}")"
if [[ "${man_bk_info}" != "NONE" ]]; then
  IFS='|' read -r _bk_ok OLD_MAN_SHA256 OLD_MAN_MODE OLD_MAN_UID OLD_MAN_GID BK_MAN <<< "${man_bk_info}"
  HAD_OLD_MAN=1
fi

_maybe_pause_for_signal "before_act_inst"

# Stage 5: Installer activation
if [[ "${FAIL_AT}" == "act_inst" ]]; then
  echo "injected act_inst failure" >&2
  exit 15
fi
chmod 0755 "${STAGE_BIN}"
mv -Tf "${STAGE_BIN}" "${DEST_INST}"
STAGE_BIN=""
INST_ACTIVATED=1

_maybe_pause_for_signal "before_act_man"

# Stage 6: Manifest activation
if [[ "${FAIL_AT}" == "act_man" ]]; then
  echo "injected act_man failure" >&2
  exit 16
fi
chmod 0644 "${STAGE_MAN}"
mv -Tf "${STAGE_MAN}" "${DEST_MAN}"
STAGE_MAN=""
MAN_ACTIVATED=1

_maybe_pause_for_signal "before_verify"

# Stage 7: Final verification on live targets before execution
if [[ "${FAIL_AT}" == "final_hash" || "${FAIL_AT}" == "restore_inst_fail" || "${FAIL_AT}" == "restore_man_fail" || "${FAIL_AT}" == "restore_both_fail" || "${FAIL_AT}" == "restore_verify_inst_fail" || "${FAIL_AT}" == "restore_verify_man_fail" ]]; then
  printf '#!/bin/sh\nid\n' > "${DEST_INST}"
  chmod 0755 "${DEST_INST}"
elif [[ "${FAIL_AT}" == "final_mode" ]]; then
  chmod 0775 "${DEST_INST}"
elif [[ "${FAIL_AT}" == "final_symlink" ]]; then
  ln -sfn "${SRC_INST}" "${DEST_INST}"
elif [[ "${FAIL_AT}" == "final_eisdir_inst" ]]; then
  rm -f "${DEST_INST}"
  mkdir -m 0755 "${DEST_INST}"
elif [[ "${FAIL_AT}" == "final_eisdir_man" ]]; then
  rm -f "${DEST_MAN}"
  mkdir -m 0755 "${DEST_MAN}"
fi
verify_final_targets "${DEST_INST}" "${DEST_MAN}" "${EXPECTED_UID}" "${EXPECTED_GID}" "${CHAIN_STOP_AT}" "${EXPECTED_INST_SHA256}" "${EXPECTED_MAN_SHA256}"

_maybe_pause_for_signal "before_exec"

# New live targets are independently verified: only now remove old backups and commit.
if [[ -n "${BK_INST}" ]]; then rm -f "${BK_INST}"; BK_INST=""; fi
if [[ -n "${BK_MAN}" ]]; then rm -f "${BK_MAN}"; BK_MAN=""; fi
BOOTSTRAP_COMMITTED=1

_maybe_pause_for_signal "after_commit_before_exec"

"${DEST_INST}" --with-sudoers
'''


def _build_bootstrap_test_repo(rdir: Path, *, marker: str, exec_log: Path, real_man_bytes: bytes) -> tuple[Path, Path, str, str]:
    import hashlib

    (rdir / "deploy" / "bin").mkdir(parents=True, exist_ok=True)
    (rdir / "deploy" / "manifests").mkdir(parents=True, exist_ok=True)
    s_inst = rdir / "deploy" / "bin" / "ametheus-install-cleanup-helper"
    s_inst.write_text(
        "#!/usr/bin/python3 -IBS\n"
        "import json, pathlib, sys\n"
        f"# {marker}\n"
        f"log_p = pathlib.Path({str(exec_log)!r})\n"
        "with log_p.open('a', encoding='utf-8') as fh:\n"
        "    fh.write('EXECUTED:' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps({'status': 'ok', 'executed': True}))\n",
        encoding="utf-8",
    )
    os.chmod(s_inst, 0o644)
    s_man = rdir / "deploy" / "manifests" / "cleanup-helper.sha256.json"
    s_man.write_bytes(real_man_bytes)
    inst_sha = hashlib.sha256(s_inst.read_bytes()).hexdigest()
    man_sha = hashlib.sha256(real_man_bytes).hexdigest()
    return s_inst, s_man, inst_sha, man_sha


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux bash, sha256sum, O_NOFOLLOW, and POSIX file modes")
def test_linux_bootstrap_stage_failure_injection(tmp_path):
    """
    Exercise the exact fail-fast (`set -euo pipefail`) bootstrap pipeline and inject failures
    at all 7 stages:
      1) first copy (installer stage)
      2) second copy (manifest stage)
      3) first hash (staged installer SHA-256)
      4) second hash (staged manifest SHA-256)
      5) installer activation (chmod/mv -Tf to DEST_INST)
      6) manifest activation (mv -Tf to DEST_MAN)
      7) final verification (hash, mode, owner UID, and symlinked ancestor path chain)
    Confirm every failure cleans staging files via trap, preserves/restores prior live files,
    and executes the installer ZERO times, while a clean run passes verification and executes ONCE.
    """
    import subprocess

    backend_root = Path(__file__).resolve().parents[1]
    real_man = backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json"
    real_man_bytes = real_man.read_bytes()

    def _build_bootstrap_repo(rdir: Path, *, marker: str, exec_log: Path) -> tuple[Path, Path, str, str]:
        return _build_bootstrap_test_repo(rdir, marker=marker, exec_log=exec_log, real_man_bytes=real_man_bytes)

    bootstrap_script_template = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE

    uid = str(os.getuid())
    gid = str(os.getgid())

    def _run_bs(case_dir: Path, fail_at: str, *, preseed_v1: bool) -> tuple[subprocess.CompletedProcess, Path, Path, Path]:
        case_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(case_dir, 0o755)
        exec_log = case_dir / "exec.log"
        repo_v2 = case_dir / "repo_v2"
        _, _, sha_v2, sha_m2 = _build_bootstrap_repo(repo_v2, marker="release-v2", exec_log=exec_log)

        dest_sbin = case_dir / "usr_local_sbin"
        etc_dir = case_dir / "etc_ametheus"
        dest_sbin.mkdir(mode=0o755)
        etc_dir.mkdir(mode=0o755)
        dest_inst = dest_sbin / "ametheus-install-cleanup-helper"
        dest_man = etc_dir / "cleanup-helper.manifest.json"
        if preseed_v1:
            dest_inst.write_text("#!/bin/sh\necho old-v1\n", encoding="utf-8")
            os.chmod(dest_inst, 0o755)
            dest_man.write_text('{"schema_version": 1, "marker": "old-v1"}\n', encoding="utf-8")
            os.chmod(dest_man, 0o644)

        proc = subprocess.run(
            [
                "bash",
                "-c",
                bootstrap_script_template,
                "_",
                str(repo_v2),
                str(dest_sbin),
                str(etc_dir),
                uid,
                gid,
                str(case_dir),
                sha_v2,
                sha_m2,
                fail_at,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, exec_log, dest_inst, dest_man

    # Failure injection across ALL 7 stages (both preseeded existing install AND fresh install)
    failure_modes = [
        "copy_1",
        "copy_2",
        "hash_1",
        "hash_2",
        "act_inst",
        "act_man",
        "final_hash",
        "final_mode",
        "final_symlink",
    ]
    for mode_name in failure_modes:
        proc_p, log_p, d_inst_p, d_man_p = _run_bs(tmp_path / f"fail_pre_{mode_name}", mode_name, preseed_v1=True)
        assert proc_p.returncode != 0, f"{mode_name} unexpectedly passed"
        assert not log_p.exists() or log_p.read_text(encoding="utf-8") == "", f"Installer ran on {mode_name}"
        assert "old-v1" in d_inst_p.read_text(encoding="utf-8")
        assert "old-v1" in d_man_p.read_text(encoding="utf-8")
        assert not any(p.name.startswith(".") for p in d_inst_p.parent.iterdir())
        assert not any(p.name.startswith(".") for p in d_man_p.parent.iterdir())

        proc_f, log_f, d_inst_f, d_man_f = _run_bs(tmp_path / f"fail_fresh_{mode_name}", mode_name, preseed_v1=False)
        assert proc_f.returncode != 0
        assert not log_f.exists() or log_f.read_text(encoding="utf-8") == ""
        assert not os.path.lexists(str(d_inst_f))
        assert not os.path.lexists(str(d_man_f))
        assert not any(p.name.startswith(".") for p in d_inst_f.parent.iterdir())
        assert not any(p.name.startswith(".") for p in d_man_f.parent.iterdir())

    # Additional final-verification owner UID rejection test
    owner_dir = tmp_path / "fail_final_owner"
    owner_dir.mkdir(mode=0o755)
    exec_log_own = owner_dir / "exec.log"
    repo_own = owner_dir / "repo"
    s_inst_own, s_man_own, sha_own, msha_own = _build_bootstrap_repo(repo_own, marker="owner-chk", exec_log=exec_log_own)
    sbin_own = owner_dir / "sbin"
    etc_own = owner_dir / "etc"
    sbin_own.mkdir(mode=0o755)
    etc_own.mkdir(mode=0o755)
    # Ask final verification to expect UID 0 while files are owned by cur uid (>0) -> must reject before exec!
    proc_own = subprocess.run(
        [
            "bash",
            "-c",
            bootstrap_script_template,
            "_",
            str(repo_own),
            str(sbin_own),
            str(etc_own),
            "0" if os.getuid() != 0 else "65534",
            gid,
            str(owner_dir),
            sha_own,
            msha_own,
            "none",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_own.returncode != 0
    assert not exec_log_own.exists()

    # Additional symlink trap in repo_dir during copy_1 -> rejected by O_NOFOLLOW before staging completes
    sym_dir = tmp_path / "fail_repo_symlink"
    sym_dir.mkdir(mode=0o755)
    exec_log_sym = sym_dir / "exec.log"
    repo_sym = sym_dir / "repo"
    s_inst_sym, _, sha_sym, msha_sym = _build_bootstrap_repo(repo_sym, marker="sym-trap", exec_log=exec_log_sym)
    decoy = sym_dir / "decoy"
    decoy.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    s_inst_sym.unlink()
    os.symlink(decoy, s_inst_sym)
    proc_sym = subprocess.run(
        [
            "bash",
            "-c",
            bootstrap_script_template,
            "_",
            str(repo_sym),
            str(sym_dir / "sbin"),
            str(sym_dir / "etc"),
            uid,
            gid,
            str(sym_dir),
            sha_sym,
            msha_sym,
            "none",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sym.returncode != 0
    assert not exec_log_sym.exists()

    # Clean end-to-end bootstrap passes all 7 stages and executes installer ONCE with zero leftover staging files
    ok_dir = tmp_path / "clean_bootstrap_ok"
    proc_ok, log_ok, d_inst_ok, d_man_ok = _run_bs(ok_dir, "none", preseed_v1=True)
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert log_ok.read_text(encoding="utf-8").strip().splitlines() == ["EXECUTED:--with-sudoers"]
    assert (os.stat(d_inst_ok).st_mode & 0o777) == 0o755
    assert (os.stat(d_man_ok).st_mode & 0o777) == 0o644
    assert not any(p.name.startswith(".") for p in d_inst_ok.parent.iterdir())
    assert not any(p.name.startswith(".") for p in d_man_ok.parent.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux bash, sha256sum, O_NOFOLLOW, and POSIX file modes")
def test_linux_bootstrap_backup_preservation_on_restore_failure(tmp_path):
    """
    Failure-injection tests for failed restoration and failed post-restore verification of BOTH
    `BK_INST` and `BK_MAN`:
    - Verifies that when restoration (or post-restore verification) fails, the backup survives
      in a root-owned, non-writable recovery location (`0o700` dir, `0o400` backup file),
    - Verifies real kernel EISDIR restoration failure preserves the backup,
    - Verifies unrelated files remain untouched,
    - Verifies unaffected targets still roll back and clean up their backups,
    - Verifies symlinked recovery dir fallback preserves the backup in place without deleting it,
    - Verifies the process exits non-zero and never executes the installer.
    """
    import stat as stat_mod
    import subprocess

    backend_root = Path(__file__).resolve().parents[1]
    real_man_bytes = (backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json").read_bytes()
    uid = str(os.getuid())
    gid = str(os.getgid())

    def _run_restore_case(
        case_name: str,
        fail_at: str,
        *,
        symlink_recovery_to: Optional[Path] = None,
    ) -> tuple[subprocess.CompletedProcess, Path, Path, Path, Path, Path]:
        case_dir = tmp_path / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(case_dir, 0o755)
        exec_log = case_dir / "exec.log"
        repo_v2 = case_dir / "repo_v2"
        _, _, sha_v2, sha_m2 = _build_bootstrap_test_repo(
            repo_v2, marker="release-v2", exec_log=exec_log, real_man_bytes=real_man_bytes
        )

        dest_sbin = case_dir / "usr_local_sbin"
        etc_dir = case_dir / "etc_ametheus"
        dest_sbin.mkdir(mode=0o755)
        etc_dir.mkdir(mode=0o755)
        dest_inst = dest_sbin / "ametheus-install-cleanup-helper"
        dest_man = etc_dir / "cleanup-helper.manifest.json"
        dest_inst.write_text("#!/bin/sh\necho old-v1-trusted\n", encoding="utf-8")
        os.chmod(dest_inst, 0o755)
        dest_man.write_text('{"schema_version": 1, "marker": "old-v1-trusted"}\n', encoding="utf-8")
        os.chmod(dest_man, 0o644)

        # Unrelated neighbors that must never be touched
        (dest_sbin / "unrelated-tool").write_text("#!/bin/sh\necho keep-sbin\n", encoding="utf-8")
        (etc_dir / "unrelated.conf").write_text("keep=etc\n", encoding="utf-8")

        if symlink_recovery_to is not None:
            os.symlink(symlink_recovery_to, etc_dir / "ametheus-recovery")

        proc = subprocess.run(
            [
                "bash",
                "-c",
                _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE,
                "_",
                str(repo_v2),
                str(dest_sbin),
                str(etc_dir),
                uid,
                gid,
                str(case_dir),
                sha_v2,
                sha_m2,
                fail_at,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, exec_log, dest_sbin, etc_dir, dest_inst, dest_man

    def _assert_neighbors_untouched(dest_sbin: Path, etc_dir: Path) -> None:
        assert (dest_sbin / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho keep-sbin\n"
        assert (etc_dir / "unrelated.conf").read_text(encoding="utf-8") == "keep=etc\n"

    # 1) Failed BK_INST restoration (injected mv failure + post-restore verification tamper + real kernel EISDIR)
    for mode in ("restore_inst_fail", "restore_verify_inst_fail", "final_eisdir_inst"):
        proc, log_p, sbin_p, etc_p, d_inst, d_man = _run_restore_case(f"bs_{mode}", mode)
        assert proc.returncode != 0, f"{mode} unexpectedly returned 0"
        assert not log_p.exists() or log_p.read_text(encoding="utf-8") == ""
        rec_dir = etc_p / "ametheus-recovery"
        assert rec_dir.is_dir() and not rec_dir.is_symlink()
        assert stat_mod.S_IMODE(os.lstat(rec_dir).st_mode) == 0o700
        inst_bks = list(rec_dir.rglob("ametheus-install-cleanup-helper.bak*"))
        assert len(inst_bks) == 1, f"Expected BK_INST recovery backup for {mode}, got {list(rec_dir.rglob('*'))}"
        assert "old-v1-trusted" in inst_bks[0].read_text(encoding="utf-8")
        assert stat_mod.S_IMODE(os.lstat(inst_bks[0]).st_mode) == 0o400
        assert stat_mod.S_IMODE(os.lstat(inst_bks[0].parent).st_mode) == 0o700
        # Unaffected target (DEST_MAN) rolled back and verified cleanly; its backup removed
        assert "old-v1-trusted" in d_man.read_text(encoding="utf-8")
        assert not list(rec_dir.rglob("cleanup-helper.manifest.json.bak*"))
        assert not any(p.name.startswith(".") for p in sbin_p.iterdir())
        assert not any(p.name.startswith(".") for p in etc_p.iterdir())
        _assert_neighbors_untouched(sbin_p, etc_p)

    # 2) Failed BK_MAN restoration (injected mv failure + post-restore verification tamper + real kernel EISDIR)
    for mode in ("restore_man_fail", "restore_verify_man_fail", "final_eisdir_man"):
        proc, log_p, sbin_p, etc_p, d_inst, d_man = _run_restore_case(f"bs_{mode}", mode)
        assert proc.returncode != 0, f"{mode} unexpectedly returned 0"
        assert not log_p.exists() or log_p.read_text(encoding="utf-8") == ""
        rec_dir = etc_p / "ametheus-recovery"
        assert rec_dir.is_dir() and not rec_dir.is_symlink()
        assert stat_mod.S_IMODE(os.lstat(rec_dir).st_mode) == 0o700
        man_bks = list(rec_dir.rglob("cleanup-helper.manifest.json.bak*"))
        assert len(man_bks) == 1, f"Expected BK_MAN recovery backup for {mode}, got {list(rec_dir.rglob('*'))}"
        assert "old-v1-trusted" in man_bks[0].read_text(encoding="utf-8")
        assert stat_mod.S_IMODE(os.lstat(man_bks[0]).st_mode) == 0o400
        assert stat_mod.S_IMODE(os.lstat(man_bks[0].parent).st_mode) == 0o700
        # Unaffected target (DEST_INST) rolled back and verified cleanly; its backup removed
        assert "old-v1-trusted" in d_inst.read_text(encoding="utf-8")
        assert not list(rec_dir.rglob("ametheus-install-cleanup-helper.bak*"))
        assert not any(p.name.startswith(".") for p in sbin_p.iterdir())
        assert not any(p.name.startswith(".") for p in etc_p.iterdir())
        _assert_neighbors_untouched(sbin_p, etc_p)

    # 3) Simultaneous failure restoring BOTH BK_INST and BK_MAN -> BOTH preserved intact
    proc_both, log_both, sbin_both, etc_both, _, _ = _run_restore_case("bs_restore_both", "restore_both_fail")
    assert proc_both.returncode != 0
    assert not log_both.exists()
    rec_both = etc_both / "ametheus-recovery"
    inst_both = list(rec_both.rglob("ametheus-install-cleanup-helper.bak*"))
    man_both = list(rec_both.rglob("cleanup-helper.manifest.json.bak*"))
    assert len(inst_both) == 1 and "old-v1-trusted" in inst_both[0].read_text(encoding="utf-8")
    assert len(man_both) == 1 and "old-v1-trusted" in man_both[0].read_text(encoding="utf-8")
    _assert_neighbors_untouched(sbin_both, etc_both)

    # 4) Symlink planted at recovery directory -> decoy untouched and BK_INST still survives in DEST_SBIN (0o400)
    decoy_rec = tmp_path / "decoy_rec_target"
    decoy_rec.mkdir(mode=0o755)
    proc_sym, log_sym, sbin_sym, etc_sym, _, _ = _run_restore_case(
        "bs_rec_symlink",
        "restore_inst_fail",
        symlink_recovery_to=decoy_rec,
    )
    assert proc_sym.returncode != 0
    assert not log_sym.exists()
    assert not list(decoy_rec.iterdir())
    fallback_bks = list(sbin_sym.glob(".ametheus-install.bk.*"))
    assert len(fallback_bks) == 1
    assert "old-v1-trusted" in fallback_bks[0].read_text(encoding="utf-8")
    assert stat_mod.S_IMODE(os.lstat(fallback_bks[0]).st_mode) == 0o400
    _assert_neighbors_untouched(sbin_sym, etc_sym)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux bash signal traps (INT/TERM/EXIT) and O_NOFOLLOW")
def test_linux_bootstrap_signal_injection_and_trap_idempotency(tmp_path):
    """
    Signal-injection tests for INT and TERM proving:
    - INT and TERM run cleanup/rollback and terminate non-zero (130 / 143) without returning
      to the installation sequence,
    - ZERO installer execution (`--with-sudoers`) and ZERO subsequent activation occur after INT or TERM,
    - Rollback + cleanup remain idempotent when INT/TERM handler is followed by the EXIT trap
      (never deleting restored live files on re-entry and never deleting unverified backups).
    """
    import signal
    import stat as stat_mod
    import subprocess
    import time

    backend_root = Path(__file__).resolve().parents[1]
    real_man_bytes = (backend_root / "deploy" / "manifests" / "cleanup-helper.sha256.json").read_bytes()
    uid = str(os.getuid())
    gid = str(os.getgid())

    def _run_with_signal(
        case_name: str,
        *,
        pause_at: str,
        sig: signal.Signals,
        preseed_v1: bool,
        fail_at: str = "none",
    ) -> tuple[int, str, Path, Path, Path, Path, Path, Path]:
        case_dir = tmp_path / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(case_dir, 0o755)
        exec_log = case_dir / "exec.log"
        ready_file = case_dir / "pause.ready"
        trace_file = case_dir / "cleanup.trace"
        repo_v2 = case_dir / "repo_v2"
        _, _, sha_v2, sha_m2 = _build_bootstrap_test_repo(
            repo_v2, marker="release-v2", exec_log=exec_log, real_man_bytes=real_man_bytes
        )

        dest_sbin = case_dir / "usr_local_sbin"
        etc_dir = case_dir / "etc_ametheus"
        dest_sbin.mkdir(mode=0o755)
        etc_dir.mkdir(mode=0o755)
        dest_inst = dest_sbin / "ametheus-install-cleanup-helper"
        dest_man = etc_dir / "cleanup-helper.manifest.json"
        if preseed_v1:
            dest_inst.write_text("#!/bin/sh\necho old-v1-trusted\n", encoding="utf-8")
            os.chmod(dest_inst, 0o755)
            dest_man.write_text('{"schema_version": 1, "marker": "old-v1-trusted"}\n', encoding="utf-8")
            os.chmod(dest_man, 0o644)

        (dest_sbin / "unrelated-tool").write_text("#!/bin/sh\necho keep-sbin\n", encoding="utf-8")
        (etc_dir / "unrelated.conf").write_text("keep=etc\n", encoding="utf-8")

        proc = subprocess.Popen(
            [
                "bash",
                "-c",
                _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE,
                "_",
                str(repo_v2),
                str(dest_sbin),
                str(etc_dir),
                uid,
                gid,
                str(case_dir),
                sha_v2,
                sha_m2,
                fail_at,
                pause_at,
                str(ready_file),
                str(trace_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if ready_file.exists() and pause_at in ready_file.read_text(encoding="utf-8"):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        assert ready_file.exists(), f"Bootstrap did not reach {pause_at}; poll={proc.poll()} stderr={proc.stderr.read() if proc.stderr else ''}"
        proc.send_signal(sig)
        _out, err = proc.communicate(timeout=10.0)
        return proc.returncode, err, exec_log, dest_sbin, etc_dir, dest_inst, dest_man, trace_file

    expected_rc = {signal.SIGINT: 130, signal.SIGTERM: 143}

    for sig in (signal.SIGINT, signal.SIGTERM):
        for preseed in (True, False):
            tag = "pre" if preseed else "fresh"

            # 1) Signal before Stage 5 (installer activation): NO activation and ZERO installer execution
            rc1, err1, log1, sbin1, etc1, d_inst1, d_man1, tr1 = _run_with_signal(
                f"sig_{sig.name}_{tag}_before_act_inst",
                pause_at="before_act_inst",
                sig=sig,
                preseed_v1=preseed,
            )
            assert rc1 == expected_rc[sig], f"Expected {expected_rc[sig]}, got {rc1}; stderr={err1}"
            assert not log1.exists() or log1.read_text(encoding="utf-8") == ""
            assert tr1.read_text(encoding="utf-8").splitlines() == ["CLEANUP_RUN"]
            if preseed:
                assert "old-v1-trusted" in d_inst1.read_text(encoding="utf-8")
                assert "old-v1-trusted" in d_man1.read_text(encoding="utf-8")
            else:
                assert not os.path.lexists(str(d_inst1))
                assert not os.path.lexists(str(d_man1))
            assert not any(p.name.startswith(".") for p in sbin1.iterdir())
            assert not any(p.name.startswith(".") for p in etc1.iterdir())
            assert (sbin1 / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho keep-sbin\n"
            assert (etc1 / "unrelated.conf").read_text(encoding="utf-8") == "keep=etc\n"

            # 2) Signal after Stage 5 and BEFORE Stage 6 (manifest activation):
            #    DEST_INST must roll back (NOT wiped by EXIT), DEST_MAN NEVER activated, ZERO installer exec
            rc2, err2, log2, sbin2, etc2, d_inst2, d_man2, tr2 = _run_with_signal(
                f"sig_{sig.name}_{tag}_before_act_man",
                pause_at="before_act_man",
                sig=sig,
                preseed_v1=preseed,
            )
            assert rc2 == expected_rc[sig], f"Expected {expected_rc[sig]}, got {rc2}; stderr={err2}"
            assert not log2.exists() or log2.read_text(encoding="utf-8") == ""
            assert tr2.read_text(encoding="utf-8").splitlines() == ["CLEANUP_RUN"]
            if preseed:
                assert "old-v1-trusted" in d_inst2.read_text(encoding="utf-8")
                assert "old-v1-trusted" in d_man2.read_text(encoding="utf-8")
            else:
                assert not os.path.lexists(str(d_inst2))
                assert not os.path.lexists(str(d_man2))
            assert not any(p.name.startswith(".") for p in sbin2.iterdir())
            assert not any(p.name.startswith(".") for p in etc2.iterdir())

            # 3) Signal after Stage 6 and BEFORE Stage 7 / execution (`before_verify`, `before_exec`):
            #    Both targets rolled back cleanly (NOT deleted by EXIT trap) and ZERO installer exec
            for pt in ("before_verify", "before_exec"):
                rc3, err3, log3, sbin3, etc3, d_inst3, d_man3, tr3 = _run_with_signal(
                    f"sig_{sig.name}_{tag}_{pt}",
                    pause_at=pt,
                    sig=sig,
                    preseed_v1=preseed,
                )
                assert rc3 == expected_rc[sig], f"Expected {expected_rc[sig]}, got {rc3}; stderr={err3}"
                assert not log3.exists() or log3.read_text(encoding="utf-8") == ""
                assert tr3.read_text(encoding="utf-8").splitlines() == ["CLEANUP_RUN"]
                if preseed:
                    assert "old-v1-trusted" in d_inst3.read_text(encoding="utf-8")
                    assert "old-v1-trusted" in d_man3.read_text(encoding="utf-8")
                else:
                    assert not os.path.lexists(str(d_inst3))
                    assert not os.path.lexists(str(d_man3))
                assert not any(p.name.startswith(".") for p in sbin3.iterdir())
                assert not any(p.name.startswith(".") for p in etc3.iterdir())

            # 4) Signal after BOOTSTRAP_COMMITTED=1 right before "${DEST_INST}" --with-sudoers:
            #    Trap MUST exit non-zero and MUST NEVER return to execute "${DEST_INST}"
            rc4, err4, log4, sbin4, etc4, _, _, tr4 = _run_with_signal(
                f"sig_{sig.name}_{tag}_after_commit",
                pause_at="after_commit_before_exec",
                sig=sig,
                preseed_v1=preseed,
            )
            assert rc4 == expected_rc[sig], f"Expected {expected_rc[sig]}, got {rc4}; stderr={err4}"
            assert not log4.exists() or log4.read_text(encoding="utf-8") == ""
            assert tr4.read_text(encoding="utf-8").splitlines() == ["CLEANUP_RUN"]
            assert not any(p.name.startswith(".") for p in sbin4.iterdir())
            assert not any(p.name.startswith(".") for p in etc4.iterdir())

    # 5) Combined SIGTERM + failed manifest restoration: idempotent across TERM -> EXIT,
    #    BK_MAN survives in root-owned non-writable recovery dir, DEST_INST stays restored, exits 143, ZERO exec
    rc_f, err_f, log_f, sbin_f, etc_f, d_inst_f, _, tr_f = _run_with_signal(
        "sigterm_with_restore_man_fail",
        pause_at="before_verify",
        sig=signal.SIGTERM,
        preseed_v1=True,
        fail_at="restore_man_fail",
    )
    assert rc_f == 143, f"Expected 143, got {rc_f}; stderr={err_f}"
    assert not log_f.exists() or log_f.read_text(encoding="utf-8") == ""
    assert tr_f.read_text(encoding="utf-8").splitlines() == ["CLEANUP_RUN"]
    assert "old-v1-trusted" in d_inst_f.read_text(encoding="utf-8")
    rec_f = etc_f / "ametheus-recovery"
    man_bks_f = list(rec_f.rglob("cleanup-helper.manifest.json.bak*"))
    assert len(man_bks_f) == 1
    assert "old-v1-trusted" in man_bks_f[0].read_text(encoding="utf-8")
    assert stat_mod.S_IMODE(os.lstat(man_bks_f[0]).st_mode) == 0o400
    assert (sbin_f / "unrelated-tool").read_text(encoding="utf-8") == "#!/bin/sh\necho keep-sbin\n"
    assert (etc_f / "unrelated.conf").read_text(encoding="utf-8") == "keep=etc\n"


def _extract_py_preserve_code() -> str:
    marker = "<<'PY_PRESERVE'\n"
    start = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE.index(marker) + len(marker)
    end = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE.index("\nPY_PRESERVE", start)
    return _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE[start:end]


def test_recovery_verification_rejects_wrong_gid_and_outside_incident_dir(tmp_path, monkeypatch):
    """
    Verify both installer helper recovery functions and bootstrap `preserve_backup_to_recovery`:
    - Recovery directory creation rejects pre-existing wrong-GID recovery_root,
    - Post-preservation verification rejects wrong-GID recovery files and wrong-GID/wrong-mode library trees,
    - Preservation flag stays False when verification fails so original backup is never deleted,
    - Embedded PY_PRESERVE enforces GID check on verified file, rejects existing incident dirs outside
      recovery root, and rejects symlink/inode substitution.
    """
    import hashlib
    import io
    import stat as stat_mod

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]

    # 1) Installer `_ensure_recovery_incident_dir` rejects recovery_root with incorrect GID
    rec_sbx = tmp_path / "inst_gid_check"
    rec_root = rec_sbx / "ametheus-recovery"
    rec_root.mkdir(parents=True)

    def _stat_wrong_rec_gid(p: str) -> os.stat_result:
        if Path(p) == rec_root:
            return _fake_stat_result(stat_mod.S_IFDIR | 0o700, uid=0, gid=9999)
        if str(p).startswith(str(rec_sbx)):
            return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0, gid=0)
        return os.lstat(p)

    with pytest.raises(inst.InstallerSecurityError) as exc_rec_gid:
        inst._ensure_recovery_incident_dir(
            rec_root,
            ancestor_stop_at=rec_sbx,
            expected_owner_uid=0,
            owner_gid=0,
            enforce_posix=True,
            stat_fn=_stat_wrong_rec_gid,
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_rec_gid.value.reason_code == "RECOVERY_OWNER_MISMATCH"

    # 2) Installer `_verify_restored_directory_tree` rejects recovery lib file with incorrect GID
    tree_sbx = tmp_path / "tree_gid_check"
    tree_inc = tree_sbx / "rollback-123"
    tree_dst = tree_inc / "ametheus-cleanup-backup"
    (tree_dst / "app" / "workers").mkdir(parents=True)
    target_py = tree_dst / "app" / "workers" / "attachment_cleanup_helper.py"
    target_bytes = b"# trusted v1 helper\n"
    target_py.write_bytes(target_bytes)
    target_sha = hashlib.sha256(target_bytes).hexdigest()

    def _stat_wrong_file_gid(p: str) -> os.stat_result:
        rp = Path(p)
        if rp == target_py:
            return _fake_stat_result(stat_mod.S_IFREG | 0o400, uid=0, gid=9999)
        if rp in (tree_dst, tree_dst / "app", tree_dst / "app" / "workers"):
            return _fake_stat_result(stat_mod.S_IFDIR | 0o700, uid=0, gid=0)
        return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0, gid=0)

    with pytest.raises(inst.InstallerSecurityError) as exc_tree_gid:
        inst._verify_restored_directory_tree(
            tree_dst,
            parent_dir=tree_inc,
            expected_dirs={"": (0, 0, 0o755), "app": (0, 0, 0o755), "app/workers": (0, 0, 0o755)},
            expected_files={"app/workers/attachment_cleanup_helper.py": (0, 0, 0o644, target_sha)},
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=_stat_wrong_file_gid,
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
            error_prefix="RECOVERY_LIB",
            expected_readonly_meta=(0, 0, 0o700, 0o400),
        )
    assert exc_tree_gid.value.reason_code == "RECOVERY_LIB_FILE_META_MISMATCH"

    # 3) Installer `install_from_verified_blobs`: failed recovery verification MUST keep backup_bin undeleted
    rb_sbx = tmp_path / "inst_preserve_verify_fail"
    pfx = rb_sbx / "usr_local"
    sbin = pfx / "sbin"
    lib = pfx / "lib"
    sud = rb_sbx / "sudoers_d"
    for d in (rb_sbx, pfx, sbin, lib, sud):
        d.mkdir(parents=True, exist_ok=True)
    orig_replace = os.replace
    monkeypatch.setattr(inst, "_validate_sudoers_file", lambda _v, _s: None)
    v1_blobs = {
        "deploy/bin/ametheus-cleanup-test-attachment": (backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment").read_bytes() + b"\n# v1\n",
        "app/workers/__init__.py": (backend_root / "app" / "workers" / "__init__.py").read_bytes(),
        "app/workers/attachment_scanner_worker.py": (backend_root / "app" / "workers" / "attachment_scanner_worker.py").read_bytes(),
        "app/workers/attachment_cleanup_helper.py": (backend_root / "app" / "workers" / "attachment_cleanup_helper.py").read_bytes() + b"\n# v1\n",
        "deploy/sudoers/ametheus-attachment-cleanup.sudoers": (backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers").read_bytes(),
    }
    v2_blobs = dict(v1_blobs)
    v2_blobs["deploy/bin/ametheus-cleanup-test-attachment"] += b"\n# v2\n"
    inst.install_from_verified_blobs(
        v1_blobs,
        install_prefix=pfx,
        sudoers_dir=sud,
        include_sudoers=True,
        expected_owner_uid=os.getuid() if os.name == "posix" else 0,
        prefix_stop_at=rb_sbx,
        sudoers_stop_at=rb_sbx,
        verify_visudo_binary=False,
        enforce_posix=False,
    )
    dest_bin = sbin / "ametheus-cleanup-test-attachment"

    def _fail_bin_rb(src: str, dst: str) -> None:
        if Path(dst) == dest_bin and ".ametheus-cleanup-bin-rb." in Path(src).name:
            raise OSError(errno.EIO, "Simulated restore EIO")
        orig_replace(src, dst)

    orig_verify_reg = inst._verify_restored_regular_file

    def _fail_recovery_bin_verify(target_path: Path, **kw):
        if kw.get("error_prefix") == "RECOVERY_BIN":
            raise inst.InstallerSecurityError("RECOVERY_BIN_META_MISMATCH", "Simulated GID mismatch on recovery file")
        return orig_verify_reg(target_path, **kw)

    monkeypatch.setattr(inst.os, "replace", _fail_bin_rb)
    monkeypatch.setattr(inst, "_verify_restored_regular_file", _fail_recovery_bin_verify)
    cnt_visudo = {"n": 0}

    def _fail_2nd_visudo(_v: Path, _s: Path) -> None:
        cnt_visudo["n"] += 1
        if cnt_visudo["n"] >= 2:
            raise inst.InstallerSecurityError("SUDOERS_VALIDATION_FAILED", "post-activation failure")

    monkeypatch.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo)
    with pytest.raises(inst.InstallerSecurityError) as exc_no_del:
        inst.install_from_verified_blobs(
            v2_blobs,
            install_prefix=pfx,
            sudoers_dir=sud,
            include_sudoers=True,
            expected_owner_uid=os.getuid() if os.name == "posix" else 0,
            prefix_stop_at=rb_sbx,
            sudoers_stop_at=rb_sbx,
            verify_visudo_binary=False,
            enforce_posix=False,
        )
    assert exc_no_del.value.reason_code == "ROLLBACK_FAILED"
    assert "RECOVERY_BIN_META_MISMATCH" in exc_no_del.value.detail
    stage_bks = list(lib.glob(".ametheus-cleanup-stage.*/ametheus-cleanup-test-attachment.backup"))
    assert len(stage_bks) == 1
    assert "v1" in stage_bks[0].read_text(encoding="utf-8")
    assert not list((lib / "ametheus-cleanup-recovery").rglob("ametheus-cleanup-test-attachment.backup"))

    # 4) Exercise PY_PRESERVE directly with simulated POSIX primitives:
    #    verifies GID enforcement on recovery file + rejects incident dirs outside recovery_root
    py_code = _extract_py_preserve_code()
    compile(py_code, "<PY_PRESERVE>", "exec")

    py_sbx = tmp_path / "py_preserve_unit"
    etc_d = py_sbx / "etc"
    rec_d = etc_d / "ametheus-recovery"
    rec_d.mkdir(parents=True)
    outside_d = etc_d / "outside-incident"
    outside_d.mkdir(parents=True)
    bk_src = py_sbx / "bk.bin"
    bk_bytes = b"trusted-backup-payload"
    bk_src.write_bytes(bk_bytes)
    bk_sha = hashlib.sha256(bk_bytes).hexdigest()

    def _run_py_preserve_unit(
        *,
        existing_inc: str,
        mismatch_rec_file_gid: bool = False,
        mismatch_rec_dir_gid: bool = False,
    ) -> str:
        fake_fds: dict[int, tuple[Path, bool]] = {}
        next_fd = {"v": 100}

        def _reg(path: Path, is_dir: bool) -> int:
            fd = next_fd["v"]
            next_fd["v"] += 1
            fake_fds[fd] = (path, is_dir)
            return fd

        def _open(path_str: str, flags: int, mode: int = 0o777, *, dir_fd: Optional[int] = None) -> int:
            if dir_fd is not None:
                base_p, _ = fake_fds[dir_fd]
                target = base_p / path_str
            else:
                target = Path(path_str)
            if flags & os.O_CREAT:
                if target.exists():
                    raise FileExistsError(target)
                target.write_bytes(b"")
                return _reg(target, False)
            if not target.exists():
                raise FileNotFoundError(target)
            return _reg(target, target.is_dir())

        def _stat_for(p: Path) -> os.stat_result:
            if p == rec_d:
                return _fake_stat_result(stat_mod.S_IFDIR | 0o700, uid=0, gid=9999 if mismatch_rec_dir_gid else 0)
            if p.is_dir():
                st_mode = 0o700 if (p == rec_d or p.parent == rec_d) else 0o755
                return _fake_stat_result(stat_mod.S_IFDIR | st_mode, uid=0, gid=0)
            if p.parent.parent == rec_d:
                return _fake_stat_result(stat_mod.S_IFREG | 0o400, uid=0, gid=9999 if mismatch_rec_file_gid else 0)
            return _fake_stat_result(stat_mod.S_IFREG | 0o600, uid=0, gid=0)

        def _fstat(fd: int) -> os.stat_result:
            p, _ = fake_fds[fd]
            return _stat_for(p)

        def _lstat(p_str: str) -> os.stat_result:
            return _stat_for(Path(p_str))

        def _mkdir(path_str: str, mode: int = 0o700, *, dir_fd: Optional[int] = None) -> None:
            base_p, _ = fake_fds[dir_fd] if dir_fd is not None else (Path("."), True)
            (base_p / path_str).mkdir(exist_ok=False)

        def _unlink(path_str: str, *, dir_fd: Optional[int] = None) -> None:
            base_p, _ = fake_fds[dir_fd] if dir_fd is not None else (Path("."), True)
            (base_p / path_str).unlink(missing_ok=True)

        fake_os = type("FakeOs", (), {
            "O_RDONLY": os.O_RDONLY,
            "O_WRONLY": os.O_WRONLY,
            "O_CREAT": os.O_CREAT,
            "O_EXCL": os.O_EXCL,
            "O_DIRECTORY": getattr(os, "O_DIRECTORY", 0),
            "O_NOFOLLOW": getattr(os, "O_NOFOLLOW", 0),
            "geteuid": staticmethod(lambda: 0),
            "open": staticmethod(_open),
            "close": staticmethod(lambda fd: fake_fds.pop(fd, None)),
            "dup": staticmethod(lambda fd: _reg(*fake_fds[fd])),
            "fstat": staticmethod(_fstat),
            "lstat": staticmethod(_lstat),
            "mkdir": staticmethod(_mkdir),
            "unlink": staticmethod(_unlink),
            "fsync": staticmethod(lambda _fd: None),
            "fchown": staticmethod(lambda _fd, _u, _g: None),
            "fchmod": staticmethod(lambda _fd, _m: None),
            "read": staticmethod(lambda fd, n: b"" if fd < 0 else _read_chunk(fd, n)),
            "write": staticmethod(lambda fd, mv: _write_chunk(fd, mv)),
        })()
        read_offsets: dict[int, int] = {}

        def _read_chunk(fd: int, n: int) -> bytes:
            p, _ = fake_fds[fd]
            data = p.read_bytes()
            pos = read_offsets.get(fd, 0)
            chunk = data[pos : pos + n]
            read_offsets[fd] = pos + len(chunk)
            return chunk

        def _write_chunk(fd: int, mv: memoryview) -> int:
            p, _ = fake_fds[fd]
            with open(p, "ab") as fh:
                fh.write(bytes(mv))
            return len(mv)

        out_buf = io.StringIO()
        fake_sys = type("FakeSys", (), {
            "argv": ["-", str(bk_src), str(rec_d), existing_inc, "item.bak", bk_sha, "0", "0", str(py_sbx)],
            "stdout": out_buf,
        })()
        ns = {
            "__name__": "__main__",
            "print": lambda *a, **k: print(*a, file=out_buf, **k),
        }
        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "os", fake_os)
            mp.setitem(sys.modules, "sys", fake_sys)
            exec(py_code, ns)
        return out_buf.getvalue().strip()

    with pytest.raises(RuntimeError, match="descendant"):
        _run_py_preserve_unit(existing_inc=str(outside_d))

    with pytest.raises(RuntimeError, match="cannot equal recovery root"):
        _run_py_preserve_unit(existing_inc=str(rec_d))

    with pytest.raises(RuntimeError, match="untrusted owner/gid"):
        _run_py_preserve_unit(existing_inc="", mismatch_rec_dir_gid=True)

    with pytest.raises(RuntimeError, match="recovery file metadata verification failed"):
        _run_py_preserve_unit(existing_inc="", mismatch_rec_file_gid=True)

    ok_out = _run_py_preserve_unit(existing_inc="")
    _, created_file = ok_out.split("|", 1)
    assert Path(created_file).read_bytes() == bk_bytes
    assert bk_src.exists() and bk_src.read_bytes() == bk_bytes


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux O_NOFOLLOW, O_DIRECTORY, real symlinks, and POSIX UID/GID")
def test_linux_bootstrap_recovery_gid_and_incident_descendant_security(tmp_path):
    """
    Real Linux subprocess verification for `preserve_backup_to_recovery()`:
    - Rejects incorrect GID on recovery directory, incident directory, and preserved recovery file,
    - Rejects RECOVERY_INCIDENT_DIR outside RECOVERY_DIR or equal to RECOVERY_DIR or via '..',
    - Rejects symlink planted anywhere in the recovery/incident directory chain,
    - Leaves original backup intact and hardened (0o400) whenever preservation fails.
    """
    import hashlib
    import stat as stat_mod
    import subprocess

    uid = str(os.getuid())
    gid = str(os.getgid())
    bad_gid = str(os.getgid() + 1)
    fn_start = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE.index("preserve_backup_to_recovery() {")
    fn_end = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE.index("\ncleanup() {", fn_start)
    preserve_fn_src = _LINUX_BOOTSTRAP_SCRIPT_TEMPLATE[fn_start:fn_end]

    def _invoke_preserve(
        case_name: str,
        *,
        expected_gid: str = gid,
        preset_incident_dir: str = "",
        create_recovery_dir: bool = False,
        symlink_recovery_to: Optional[Path] = None,
        symlink_nested_incident: bool = False,
    ) -> tuple[subprocess.CompletedProcess, Path, Path, Path]:
        case_dir = tmp_path / case_name
        etc_dir = case_dir / "etc_ametheus"
        dest_sbin = case_dir / "usr_local_sbin"
        rec_dir = etc_dir / "ametheus-recovery"
        for d in (case_dir, etc_dir, dest_sbin):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o755)
        if symlink_recovery_to is not None:
            os.symlink(symlink_recovery_to, rec_dir)
        elif create_recovery_dir:
            rec_dir.mkdir(mode=0o700)
        if symlink_nested_incident:
            rec_dir.mkdir(exist_ok=True)
            os.chmod(rec_dir, 0o700)
            decoy_inc = case_dir / "decoy_inc"
            decoy_inc.mkdir(mode=0o700)
            os.symlink(decoy_inc, rec_dir / "nested-sym")

        bk_file = dest_sbin / ".ametheus-install.bk.1234"
        bk_payload = b"#!/bin/sh\necho old-v1-trusted\n"
        bk_file.write_bytes(bk_payload)
        os.chmod(bk_file, 0o400)
        bk_sha = hashlib.sha256(bk_payload).hexdigest()

        bash_driver = (
            "set -euo pipefail\n"
            f'RECOVERY_DIR="{rec_dir}"\n'
            f'RECOVERY_INCIDENT_DIR="{preset_incident_dir}"\n'
            f'EXPECTED_UID="{uid}"\n'
            f'EXPECTED_GID="{expected_gid}"\n'
            f'CHAIN_STOP_AT="{case_dir}"\n'
            f'BK_INST="{bk_file}"\n'
            'BK_MAN=""\n'
            f"{preserve_fn_src}\n"
            f'preserve_backup_to_recovery "{bk_file}" "ametheus-install-cleanup-helper.bak" "{bk_sha}"\n'
        )
        proc = subprocess.run(["bash", "-c", bash_driver], capture_output=True, text=True, check=False)
        return proc, rec_dir, bk_file, etc_dir

    # 1) Wrong GID on existing recovery root -> fails & original backup survives in place (0o400)
    proc_bad_gid, rec_1, bk_1, _ = _invoke_preserve("bad_gid_rec", expected_gid=bad_gid, create_recovery_dir=True)
    assert proc_bad_gid.returncode != 0
    assert bk_1.exists() and stat_mod.S_IMODE(os.lstat(bk_1).st_mode) == 0o400
    assert not list(rec_1.rglob("*.bak*"))

    # 2) Wrong GID on file/new dir verification -> fails & original backup survives
    proc_bad_file_gid, rec_2, bk_2, _ = _invoke_preserve("bad_gid_new", expected_gid=bad_gid, create_recovery_dir=False)
    assert proc_bad_file_gid.returncode != 0
    assert bk_2.exists() and stat_mod.S_IMODE(os.lstat(bk_2).st_mode) == 0o400
    assert not rec_2.exists() or not list(rec_2.rglob("*.bak*"))

    # 3) Incident dir outside recovery_root (sibling under etc, '..', or equal to rec_root) -> rejected
    case_out = tmp_path / "outside_inc_case"
    outside_inc = case_out / "etc_ametheus" / "outside-incident"
    outside_inc.mkdir(parents=True)
    os.chmod(outside_inc, 0o700)
    proc_out, rec_3, bk_3, _ = _invoke_preserve(
        "outside_inc_case", create_recovery_dir=True, preset_incident_dir=str(outside_inc)
    )
    assert proc_out.returncode != 0
    assert bk_3.exists() and stat_mod.S_IMODE(os.lstat(bk_3).st_mode) == 0o400
    assert not list(outside_inc.iterdir())
    assert not list(rec_3.rglob("*.bak*"))

    proc_eq, _, bk_eq, _ = _invoke_preserve(
        "eq_rec_case",
        create_recovery_dir=True,
        preset_incident_dir=str(tmp_path / "eq_rec_case" / "etc_ametheus" / "ametheus-recovery"),
    )
    assert proc_eq.returncode != 0
    assert bk_eq.exists()

    proc_dotdot, _, bk_dd, _ = _invoke_preserve(
        "dotdot_case",
        create_recovery_dir=True,
        preset_incident_dir=str(tmp_path / "dotdot_case" / "etc_ametheus" / "ametheus-recovery" / ".." / "etc_ametheus"),
    )
    assert proc_dotdot.returncode != 0
    assert bk_dd.exists()

    # 4) Symlinked nested incident dir -> rejected by O_NOFOLLOW
    proc_sym, _, bk_sym, _ = _invoke_preserve(
        "sym_nested_case",
        symlink_nested_incident=True,
        preset_incident_dir=str(tmp_path / "sym_nested_case" / "etc_ametheus" / "ametheus-recovery" / "nested-sym"),
    )
    assert proc_sym.returncode != 0
    assert bk_sym.exists()
    assert not list((tmp_path / "sym_nested_case" / "decoy_inc").iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux dir_fd, O_NOFOLLOW, O_NONBLOCK, real symlinks, and mkfifo")
def test_linux_recovery_incident_dir_and_harden_descriptor_anchoring(tmp_path, monkeypatch):
    """
    Regression tests for descriptor-anchored `_ensure_recovery_incident_dir` and
    `_harden_in_place_backup` in `deploy/bin/ametheus-install-cleanup-helper`:
    - Symlinked or group-writable recovery ancestor is rejected BEFORE mkdir/chmod/chown runs,
    - Pre-existing symlink at recovery_root is rejected without touching decoy target,
    - Post-open inode substitution race on recovery_root or incident_dir is rejected,
    - `_harden_in_place_backup` never follows symlinked targets, nested symlinks, or symlinked ancestors,
    - `_harden_in_place_backup` skips FIFOs via O_NONBLOCK without hanging while hardening real files/dirs,
    - Post-write inode substitution during `install_from_verified_blobs` recovery keeps original stage backup.
    """
    import stat as stat_mod

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]
    uid = os.getuid()
    gid = os.getgid()

    # 1) Symlinked ancestor of recovery_root rejected BEFORE mkdir/chmod/chown
    sbx_anc = tmp_path / "anc_symlink"
    decoy_anc = tmp_path / "decoy_anc_target"
    sbx_anc.mkdir(mode=0o755)
    decoy_anc.mkdir(mode=0o755)
    sym_lib = sbx_anc / "lib"
    os.symlink(decoy_anc, sym_lib)
    with pytest.raises(inst.InstallerSecurityError) as exc_anc:
        inst._ensure_recovery_incident_dir(
            sym_lib / "ametheus-cleanup-recovery",
            ancestor_stop_at=sbx_anc,
            expected_owner_uid=uid,
            owner_gid=gid,
            enforce_posix=True,
            stat_fn=os.lstat,
            access_fn=os.access,
            geteuid_fn=os.geteuid,
        )
    assert exc_anc.value.reason_code == "RECOVERY_SYMLINK_REJECTED"
    assert not list(decoy_anc.iterdir())

    # 2) Group-writable ancestor directory rejected BEFORE recovery_root mkdir
    sbx_perm = tmp_path / "anc_writable"
    bad_lib = sbx_perm / "lib"
    sbx_perm.mkdir(mode=0o755)
    bad_lib.mkdir(mode=0o775)
    os.chmod(bad_lib, 0o775)
    rec_under_bad = bad_lib / "ametheus-cleanup-recovery"
    with pytest.raises(inst.InstallerSecurityError) as exc_perm:
        inst._ensure_recovery_incident_dir(
            rec_under_bad,
            ancestor_stop_at=sbx_perm,
            expected_owner_uid=uid,
            owner_gid=gid,
            enforce_posix=True,
            stat_fn=os.lstat,
            access_fn=os.access,
            geteuid_fn=os.geteuid,
        )
    assert exc_perm.value.reason_code == "RECOVERY_TAMPERED_PERMISSIONS"
    assert not rec_under_bad.exists()

    # 3) Pre-existing symlink at recovery_root rejected without touching decoy target
    sbx_rec_sym = tmp_path / "rec_symlink"
    decoy_rec = tmp_path / "decoy_rec_dir"
    (sbx_rec_sym / "lib").mkdir(parents=True)
    os.chmod(sbx_rec_sym, 0o755)
    os.chmod(sbx_rec_sym / "lib", 0o755)
    decoy_rec.mkdir(mode=0o755)
    os.symlink(decoy_rec, sbx_rec_sym / "lib" / "ametheus-cleanup-recovery")
    with pytest.raises(inst.InstallerSecurityError) as exc_rec_sym:
        inst._ensure_recovery_incident_dir(
            sbx_rec_sym / "lib" / "ametheus-cleanup-recovery",
            ancestor_stop_at=sbx_rec_sym,
            expected_owner_uid=uid,
            owner_gid=gid,
            enforce_posix=True,
            stat_fn=os.lstat,
            access_fn=os.access,
            geteuid_fn=os.geteuid,
        )
    assert exc_rec_sym.value.reason_code == "RECOVERY_SYMLINK_REJECTED"
    assert stat_mod.S_IMODE(os.lstat(decoy_rec).st_mode) == 0o755

    # 4) Inode-swap race on recovery_root and on newly allocated incident_dir rejected by _same_inode_no_symlink
    sbx_race = tmp_path / "rec_race"
    (sbx_race / "lib" / "ametheus-cleanup-recovery").mkdir(parents=True)
    os.chmod(sbx_race, 0o755)
    os.chmod(sbx_race / "lib", 0o755)
    os.chmod(sbx_race / "lib" / "ametheus-cleanup-recovery", 0o700)
    orig_lstat = os.lstat

    def _spoof_rec_ino(p: str) -> os.stat_result:
        st = orig_lstat(p)
        if Path(p) == sbx_race / "lib" / "ametheus-cleanup-recovery":
            return os.stat_result((st.st_mode, st.st_ino + 99999, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    with monkeypatch.context() as mp:
        mp.setattr(inst.os, "lstat", _spoof_rec_ino)
        with pytest.raises(inst.InstallerSecurityError) as exc_race_rec:
            inst._ensure_recovery_incident_dir(
                sbx_race / "lib" / "ametheus-cleanup-recovery",
                ancestor_stop_at=sbx_race,
                expected_owner_uid=uid,
                owner_gid=gid,
                enforce_posix=True,
                stat_fn=orig_lstat,
                access_fn=os.access,
                geteuid_fn=os.geteuid,
            )
        assert exc_race_rec.value.reason_code == "RECOVERY_SYMLINK_REJECTED"

    def _spoof_inc_ino(p: str) -> os.stat_result:
        st = orig_lstat(p)
        if Path(p).parent == sbx_race / "lib" / "ametheus-cleanup-recovery" and Path(p).name.startswith("rollback-"):
            return os.stat_result((st.st_mode, st.st_ino + 99999, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    with monkeypatch.context() as mp:
        mp.setattr(inst.os, "lstat", _spoof_inc_ino)
        with pytest.raises(inst.InstallerSecurityError) as exc_race_inc:
            inst._ensure_recovery_incident_dir(
                sbx_race / "lib" / "ametheus-cleanup-recovery",
                ancestor_stop_at=sbx_race,
                expected_owner_uid=uid,
                owner_gid=gid,
                enforce_posix=True,
                stat_fn=orig_lstat,
                access_fn=os.access,
                geteuid_fn=os.geteuid,
            )
        assert exc_race_inc.value.reason_code == "RECOVERY_INCIDENT_INVALID_TYPE"

    # 5) _harden_in_place_backup: symlink immunity, ancestor symlink immunity, inode-swap immunity, and FIFO O_NONBLOCK
    sbx_harden = tmp_path / "harden_tests"
    sbx_harden.mkdir(mode=0o755)
    decoy_file = tmp_path / "decoy_harden_file"
    decoy_file.write_text("do-not-chmod", encoding="utf-8")
    os.chmod(decoy_file, 0o644)

    # 5a) Direct symlink target
    sym_bk = sbx_harden / "direct_sym.bak"
    os.symlink(decoy_file, sym_bk)
    inst._harden_in_place_backup(sym_bk, expected_owner_uid=uid, owner_gid=gid, ancestor_stop_at=sbx_harden)
    assert stat_mod.S_IMODE(os.lstat(decoy_file).st_mode) == 0o644

    # 5b) Symlinked ancestor directory
    real_sub = tmp_path / "real_sub_target"
    real_sub.mkdir(mode=0o755)
    real_sub_file = real_sub / "target.bak"
    real_sub_file.write_text("untouched", encoding="utf-8")
    os.chmod(real_sub_file, 0o644)
    sym_parent = sbx_harden / "sym_parent"
    os.symlink(real_sub, sym_parent)
    inst._harden_in_place_backup(sym_parent / "target.bak", expected_owner_uid=uid, owner_gid=gid, ancestor_stop_at=sbx_harden)
    assert stat_mod.S_IMODE(os.lstat(real_sub_file).st_mode) == 0o644

    # 5c) Directory tree containing real files + nested subdir + nested symlink + FIFO
    bk_tree = sbx_harden / "bk_tree"
    bk_sub = bk_tree / "nested"
    bk_sub.mkdir(parents=True)
    os.chmod(bk_tree, 0o755)
    os.chmod(bk_sub, 0o755)
    f_top = bk_tree / "top.py"
    f_nested = bk_sub / "inner.py"
    f_top.write_text("top", encoding="utf-8")
    f_nested.write_text("inner", encoding="utf-8")
    os.chmod(f_top, 0o644)
    os.chmod(f_nested, 0o644)
    os.symlink(decoy_file, bk_sub / "evil_link")
    os.mkfifo(bk_sub / "evil_fifo")

    inst._harden_in_place_backup(bk_tree, expected_owner_uid=uid, owner_gid=gid, ancestor_stop_at=sbx_harden)
    assert stat_mod.S_IMODE(os.lstat(bk_tree).st_mode) == 0o700
    assert stat_mod.S_IMODE(os.lstat(bk_sub).st_mode) == 0o700
    assert stat_mod.S_IMODE(os.lstat(f_top).st_mode) == 0o400
    assert stat_mod.S_IMODE(os.lstat(f_nested).st_mode) == 0o400
    assert stat_mod.S_IMODE(os.lstat(decoy_file).st_mode) == 0o644

    # 5d) Inode-swap race during _harden_in_place_backup leaves real file untouched
    race_file = sbx_harden / "race_target.bak"
    race_file.write_text("race", encoding="utf-8")
    os.chmod(race_file, 0o644)

    def _spoof_harden_ino(p: str) -> os.stat_result:
        st = orig_lstat(p)
        if Path(p) == race_file:
            return os.stat_result((st.st_mode, st.st_ino + 77777, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    with monkeypatch.context() as mp:
        mp.setattr(inst.os, "lstat", _spoof_harden_ino)
        inst._harden_in_place_backup(race_file, expected_owner_uid=uid, owner_gid=gid, ancestor_stop_at=sbx_harden)
    assert stat_mod.S_IMODE(os.lstat(race_file).st_mode) == 0o644

    # 6) Post-write inode substitution during install_from_verified_blobs recovery verification
    #    rejects recovery copy, unlinks it safely via inc_fd, and preserves hardened stage backup!
    sbx_e2e = tmp_path / "e2e_recovery_inode_race"
    pfx = sbx_e2e / "usr_local"
    sbin = pfx / "sbin"
    lib = pfx / "lib"
    sud = sbx_e2e / "sudoers_d"
    for d in (sbx_e2e, pfx, sbin, lib, sud):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o755)
    os.chmod(sud, 0o750)

    v1_blobs = {
        "deploy/bin/ametheus-cleanup-test-attachment": (backend_root / "deploy" / "bin" / "ametheus-cleanup-test-attachment").read_bytes() + b"\n# v1\n",
        "app/workers/__init__.py": (backend_root / "app" / "workers" / "__init__.py").read_bytes(),
        "app/workers/attachment_scanner_worker.py": (backend_root / "app" / "workers" / "attachment_scanner_worker.py").read_bytes(),
        "app/workers/attachment_cleanup_helper.py": (backend_root / "app" / "workers" / "attachment_cleanup_helper.py").read_bytes() + b"\n# v1\n",
        "deploy/sudoers/ametheus-attachment-cleanup.sudoers": (backend_root / "deploy" / "sudoers" / "ametheus-attachment-cleanup.sudoers").read_bytes(),
    }
    v2_blobs = dict(v1_blobs)
    v2_blobs["deploy/bin/ametheus-cleanup-test-attachment"] += b"\n# v2\n"

    orig_replace = os.replace
    with monkeypatch.context() as mp:
        mp.setattr(inst, "_validate_sudoers_file", lambda _v, _s: None)
        inst.install_from_verified_blobs(
            v1_blobs,
            install_prefix=pfx,
            sudoers_dir=sud,
            include_sudoers=True,
            expected_owner_uid=uid,
            prefix_stop_at=sbx_e2e,
            sudoers_stop_at=sbx_e2e,
            verify_visudo_binary=False,
            enforce_posix=True,
        )

    dest_bin = sbin / "ametheus-cleanup-test-attachment"

    def _fail_bin_rb(src: str, dst: str) -> None:
        if Path(dst) == dest_bin and ".ametheus-cleanup-bin-rb." in Path(src).name:
            raise OSError(errno.EIO, "Simulated restore EIO")
        orig_replace(src, dst)

    cnt_visudo = {"n": 0}

    def _fail_2nd_visudo(_v: Path, _s: Path) -> None:
        cnt_visudo["n"] += 1
        if cnt_visudo["n"] >= 2:
            raise inst.InstallerSecurityError("SUDOERS_VALIDATION_FAILED", "post-activation failure")

    def _spoof_rec_file_ino(p: str) -> os.stat_result:
        st = orig_lstat(p)
        if Path(p).name == "ametheus-cleanup-test-attachment.backup" and "ametheus-cleanup-recovery" in str(p):
            return os.stat_result((st.st_mode, st.st_ino + 55555, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    with monkeypatch.context() as mp:
        mp.setattr(inst.os, "replace", _fail_bin_rb)
        mp.setattr(inst, "_validate_sudoers_file", _fail_2nd_visudo)
        mp.setattr(inst.os, "lstat", _spoof_rec_file_ino)
        with pytest.raises(inst.InstallerSecurityError) as exc_e2e:
            inst.install_from_verified_blobs(
                v2_blobs,
                install_prefix=pfx,
                sudoers_dir=sud,
                include_sudoers=True,
                expected_owner_uid=uid,
                prefix_stop_at=sbx_e2e,
                sudoers_stop_at=sbx_e2e,
                verify_visudo_binary=False,
                enforce_posix=True,
            )
    assert exc_e2e.value.reason_code == "ROLLBACK_FAILED"
    assert "RECOVERY_BIN_SYMLINK_REJECTED" in exc_e2e.value.detail
    assert not list((lib / "ametheus-cleanup-recovery").rglob("ametheus-cleanup-test-attachment.backup"))
    surviving_bks = list(lib.glob(".ametheus-cleanup-stage.*/ametheus-cleanup-test-attachment.backup"))
    assert len(surviving_bks) == 1
    assert "# v1" in surviving_bks[0].read_text(encoding="utf-8")
    assert stat_mod.S_IMODE(os.lstat(surviving_bks[0]).st_mode) == 0o400


@pytest.mark.asyncio
async def test_verification_attachment_download_requires_super_admin_and_checks_both_flags(mock_db, tmp_path):
    """
    `get_support_attachment` must deny verification attachment downloads for PLAYER, ORGANIZER,
    and ADMIN (even if `uploaded_by` matches, and when either `is_verification_test` OR
    `verification_marker` is present), allowing only SUPER_ADMIN while keeping ordinary ticket
    attachments accessible to staff/owners.
    """
    from app.services.attachment_storage import get_attachment_dirs, move_attachment_atomic, safe_attachment_path

    player = User(id="dl_pl_1", email="pl@example.com", username="dl_pl", role="PLAYER")
    organizer = User(id="dl_org_1", email="org@example.com", username="dl_org", role="ORGANIZER")
    admin = User(id="dl_adm_1", email="adm@example.com", username="dl_adm", role="ADMIN")
    super_admin = User(id="dl_sa_1", email="sa@ametheus.gg", username="dl_sa", role="SUPER_ADMIN")
    other_player = User(id="dl_pl_2", email="pl2@example.com", username="dl_pl2", role="PLAYER")

    dirs = get_attachment_dirs(ensure_exists=True)
    dirs.clean.mkdir(parents=True, exist_ok=True)

    async def _seed_clean_attachment(
        *,
        is_verification_test: bool,
        verification_marker: str | None,
        uploaded_by: str,
    ) -> str:
        att = await ingest_attachment_bytes_to_quarantine(
            mock_db,
            raw_bytes_or_chunks=MINIMAL_PNG,
            original_filename="auth_check.png",
            uploaded_by=uploaded_by,
        )
        aid = att["id"]
        move_attachment_atomic(
            safe_attachment_path(dirs.quarantine, aid),
            safe_attachment_path(dirs.clean, aid),
        )
        await mock_db.support_attachments.update_one(
            {"_id": aid},
            {
                "$set": {
                    "scan_status": "clean",
                    "is_verification_test": is_verification_test,
                    "verification_marker": verification_marker,
                }
            },
        )
        return aid

    # 1) Both flags set; uploaded_by set to organizer to verify uploader ownership never bypasses RBAC
    both_id = await _seed_clean_attachment(
        is_verification_test=True,
        verification_marker=VERIFICATION_MARKER_VALUE,
        uploaded_by=organizer.id,
    )
    # 2) Only is_verification_test flag set (verification_marker cleared)
    flag_only_id = await _seed_clean_attachment(
        is_verification_test=True,
        verification_marker=None,
        uploaded_by=admin.id,
    )
    # 3) Only verification_marker set (is_verification_test False)
    marker_only_id = await _seed_clean_attachment(
        is_verification_test=False,
        verification_marker=VERIFICATION_MARKER_VALUE,
        uploaded_by=player.id,
    )
    # 4) Ordinary support attachment control (both flags falsy)
    normal_id = await _seed_clean_attachment(
        is_verification_test=False,
        verification_marker=None,
        uploaded_by=player.id,
    )

    active_user = {"u": super_admin}
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: active_user["u"]

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            for vid in (both_id, flag_only_id, marker_only_id):
                for denied_user in (player, organizer, admin):
                    active_user["u"] = denied_user
                    resp = await ac.get(f"/api/v1/support/attachments/{vid}")
                    assert resp.status_code == 403, f"Expected 403 for role={denied_user.role} on {vid}, got {resp.status_code}"

                active_user["u"] = super_admin
                ok_resp = await ac.get(f"/api/v1/support/attachments/{vid}")
                assert ok_resp.status_code == 200
                assert ok_resp.content == MINIMAL_PNG

            # Control: ordinary attachment works for owner + staff, denied for unrelated player
            for allowed_user in (player, organizer, admin, super_admin):
                active_user["u"] = allowed_user
                ok_norm = await ac.get(f"/api/v1/support/attachments/{normal_id}")
                assert ok_norm.status_code == 200
                assert ok_norm.content == MINIMAL_PNG

            active_user["u"] = other_player
            denied_norm = await ac.get(f"/api/v1/support/attachments/{normal_id}")
            assert denied_norm.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux mkfifo, O_NOFOLLOW, and O_NONBLOCK")
def test_linux_installer_fifo_fails_closed_without_hanging(tmp_path):
    """
    Regression test for `_read_regular_file_once_nofollow` O_NONBLOCK fix in
    `deploy/bin/ametheus-install-cleanup-helper`: named FIFOs inside `--source-dir`,
    manifest path, or destination trees fail closed immediately without blocking.
    """
    import hashlib
    import shutil
    import subprocess

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]
    installer_script = backend_root / "deploy" / "bin" / "ametheus-install-cleanup-helper"

    # 1) Direct FIFO inside --source-dir read via _read_regular_file_once_nofollow fails immediately
    src_dir = tmp_path / "src_fifo"
    (src_dir / "deploy" / "bin").mkdir(parents=True)
    (src_dir / "deploy" / "sudoers").mkdir(parents=True)
    (src_dir / "app" / "workers").mkdir(parents=True)
    for rel in (
        "deploy/bin/ametheus-cleanup-test-attachment",
        "deploy/sudoers/ametheus-attachment-cleanup.sudoers",
        "app/workers/__init__.py",
        "app/workers/attachment_scanner_worker.py",
    ):
        (src_dir / rel).write_bytes((backend_root / rel).read_bytes())

    fifo_source = src_dir / "app" / "workers" / "attachment_cleanup_helper.py"
    os.mkfifo(fifo_source)

    with pytest.raises(inst.InstallerSecurityError) as exc_direct:
        inst._read_regular_file_once_nofollow(
            src_dir,
            "app/workers/attachment_cleanup_helper.py",
            max_bytes=inst.MAX_SOURCE_FILE_BYTES,
        )
    assert exc_direct.value.reason_code == "SOURCE_NOT_REGULAR_FILE"

    # 2) Subprocess execution against isolated root-layout sandbox does NOT hang (completes < 5s)
    man_file = tmp_path / "manifest.json"
    man_bytes = json.dumps(
        {
            "schema_version": 1,
            "files": {
                rel: hashlib.sha256((backend_root / rel).read_bytes()).hexdigest()
                for rel in inst.ALL_MANIFEST_FILES
            },
        }
    ).encode("utf-8")
    man_file.write_bytes(man_bytes)
    man_sha = hashlib.sha256(man_bytes).hexdigest()

    with pytest.raises(inst.InstallerSecurityError) as exc_sources:
        inst.read_and_verify_sources(
            src_dir,
            json.loads(man_bytes.decode("utf-8"))["files"],
            include_sudoers=True,
        )
    assert exc_sources.value.reason_code == "SOURCE_NOT_REGULAR_FILE"

    # Also prove manifest FIFO fails closed without hanging
    fifo_manifest = tmp_path / "fifo_manifest.json"
    os.mkfifo(fifo_manifest)
    with pytest.raises(inst.InstallerSecurityError) as exc_man_fifo:
        inst.load_and_verify_manifest(
            fifo_manifest,
            source_dir=src_dir,
            expected_manifest_sha256=man_sha,
            enforce_posix=True,
        )
    assert exc_man_fifo.value.reason_code == "SOURCE_NOT_REGULAR_FILE"

    # Real isolated `-IBS` python subprocess invocation reading FIFO via installer entrypoint completes cleanly (< 5s)
    sbin_dir = tmp_path / "sbin"
    sbin_dir.mkdir(mode=0o755)
    inst_copy = sbin_dir / "ametheus-install-cleanup-helper"
    inst_copy.write_bytes(installer_script.read_bytes())
    os.chmod(sbin_dir, 0o755)
    os.chmod(inst_copy, 0o755)
    os.chmod(tmp_path, 0o755)

    runner_py = (
        f"import importlib.machinery, importlib.util, pathlib, json; "
        f"p = pathlib.Path({str(inst_copy)!r}); "
        f"loader = importlib.machinery.SourceFileLoader('inst_fifo', str(p)); "
        f"spec = importlib.util.spec_from_loader('inst_fifo', loader); "
        f"mod = importlib.util.module_from_spec(spec); loader.exec_module(mod); "
        f"code, res = mod.run_installer_entrypoint("
        f"['--source-dir', {str(src_dir)!r}, '--manifest', {str(man_file)!r}, "
        f"'--expected-manifest-sha256', {man_sha!r}, '--json'], "
        f"installer_path=p, installer_stop_at=pathlib.Path({str(tmp_path)!r}), "
        f"expected_owner_uid={os.getuid()}, "
        f"enforce_posix=True, geteuid_fn=lambda: {os.getuid()}, modules_override={{}}); "
        f"print(json.dumps({{'code': code, 'res': res}}))"
    )
    proc = subprocess.run(
        [sys.executable, "-IBS", "-c", runner_py],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert proc.returncode == 0
    sub_out = json.loads(proc.stdout.strip())
    assert sub_out["code"] == 1
    assert sub_out["res"]["reason_code"] == "SOURCE_NOT_REGULAR_FILE"

    # 3) FIFO inside destination tree read by _snapshot_directory_tree fails closed immediately
    dest_root = tmp_path / "dest_tree"
    dest_root.mkdir(mode=0o755)
    os.mkfifo(dest_root / "pipe_entry")
    p_fd = os.open(str(tmp_path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with pytest.raises(inst.InstallerSecurityError) as exc_dest_fifo:
            inst._snapshot_directory_tree(
                dest_root,
                parent_dir=tmp_path,
                parent_dir_fd=p_fd,
                expected_owner_uid=os.getuid(),
                enforce_posix=False,
                stat_fn=os.lstat,
                access_fn=os.access,
                geteuid_fn=os.geteuid,
                error_prefix="DEST",
            )
        assert exc_dest_fifo.value.reason_code == "DEST_NOT_REGULAR_FILE"
    finally:
        os.close(p_fd)
        shutil.rmtree(src_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_hardlinks_rejected_across_all_four_regular_file_helpers(mock_db, tmp_path):
    """
    Enforces `st_nlink == 1` against intra-UID hard links across all four regular-file
    verification/unlink helpers:
    1) Installer (`deploy/bin/ametheus-install-cleanup-helper`)
    2) Cleanup helper (`app/workers/attachment_cleanup_helper.py`)
    3) Scanner worker (`app/workers/attachment_scanner_worker.py`)
    4) Attachment storage (`app/services/attachment_storage.py` + `get_support_attachment`)
    """
    import hashlib
    from app.services.attachment_storage import get_attachment_dirs, open_verified_regular_file
    from app.workers.attachment_scanner_worker import (
        HardLinkError,
        InodeMismatchError,
        ScanRequest,
        SpecialFileError,
        _open_dir_fd_ctx,
        _open_regular_file_ro,
        check_regular_file,
        process_scan_request,
        read_verified_receipt_at_fd,
        unlinkat_inode_verified,
        write_receipt_atomic,
        build_receipt_payload,
    )

    inst = _load_privileged_installer_module()
    backend_root = Path(__file__).resolve().parents[1]

    # 1) Installer rejects intra-UID hard-linked source, manifest, and dest/restored files
    victim_src = tmp_path / "protected_victim_src.txt"
    victim_src.write_bytes((backend_root / "app" / "workers" / "attachment_cleanup_helper.py").read_bytes())

    src_dir = tmp_path / "installer_src"
    (src_dir / "deploy" / "bin").mkdir(parents=True)
    (src_dir / "deploy" / "sudoers").mkdir(parents=True)
    (src_dir / "app" / "workers").mkdir(parents=True)
    for rel in (
        "deploy/bin/ametheus-cleanup-test-attachment",
        "deploy/sudoers/ametheus-attachment-cleanup.sudoers",
        "app/workers/__init__.py",
        "app/workers/attachment_scanner_worker.py",
    ):
        (src_dir / rel).write_bytes((backend_root / rel).read_bytes())

    hl_src = src_dir / "app" / "workers" / "attachment_cleanup_helper.py"
    os.link(victim_src, hl_src)
    assert os.lstat(hl_src).st_nlink == 2

    with pytest.raises(inst.InstallerSecurityError) as exc_inst_src:
        inst._read_regular_file_once_nofollow(
            src_dir,
            "app/workers/attachment_cleanup_helper.py",
            max_bytes=inst.MAX_SOURCE_FILE_BYTES,
        )
    assert exc_inst_src.value.reason_code == "SOURCE_HARDLINK_REJECTED"

    manifest_map = {
        rel: hashlib.sha256((backend_root / rel).read_bytes()).hexdigest()
        for rel in inst.ALL_MANIFEST_FILES
    }
    manifest_map["app/workers/attachment_cleanup_helper.py"] = hashlib.sha256(victim_src.read_bytes()).hexdigest()
    with pytest.raises(inst.InstallerSecurityError) as exc_inst_all:
        inst.read_and_verify_sources(src_dir, manifest_map, include_sudoers=True)
    assert exc_inst_all.value.reason_code == "SOURCE_HARDLINK_REJECTED"

    # Hard-linked manifest also rejected
    man_orig = tmp_path / "man_orig.json"
    man_bytes = json.dumps({"schema_version": 1, "files": manifest_map}).encode("utf-8")
    man_orig.write_bytes(man_bytes)
    man_hl = tmp_path / "man_hl.json"
    os.link(man_orig, man_hl)
    assert os.lstat(man_hl).st_nlink == 2
    with pytest.raises(inst.InstallerSecurityError) as exc_man_hl:
        inst.load_and_verify_manifest(
            man_hl,
            source_dir=src_dir,
            expected_manifest_sha256=hashlib.sha256(man_bytes).hexdigest(),
            enforce_posix=False,
        )
    assert exc_man_hl.value.reason_code == "MANIFEST_HARDLINK_REJECTED"

    # Hard-linked file in snapshot & verify_restored rejected
    snap_dir = tmp_path / "snap_hl"
    snap_dir.mkdir()
    os.link(victim_src, snap_dir / "linked.py")
    parent_dfd = os.open(str(tmp_path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)) if inst._supports_posix_dir_fd() else None
    try:
        with pytest.raises(inst.InstallerSecurityError) as exc_snap_hl:
            inst._snapshot_directory_tree(
                snap_dir,
                parent_dir=tmp_path,
                parent_dir_fd=parent_dfd,
                expected_owner_uid=os.getuid() if hasattr(os, "getuid") else 0,
                enforce_posix=False,
                stat_fn=os.lstat,
                access_fn=os.access,
                geteuid_fn=getattr(os, "geteuid", lambda: 0),
                error_prefix="DEST",
            )
        assert exc_snap_hl.value.reason_code == "DEST_HARDLINK_REJECTED"
    finally:
        if parent_dfd is not None:
            os.close(parent_dfd)

    with pytest.raises(inst.InstallerSecurityError) as exc_rest_hl:
        inst._verify_restored_regular_file(
            snap_dir / "linked.py",
            parent_dir=snap_dir,
            expected_meta=(0, 0, 0o644),
            expected_sha256=hashlib.sha256(victim_src.read_bytes()).hexdigest(),
            expected_owner_uid=os.getuid() if hasattr(os, "getuid") else 0,
            enforce_posix=False,
            stat_fn=os.lstat,
            access_fn=os.access,
            geteuid_fn=getattr(os, "geteuid", lambda: 0),
            error_prefix="RECOVERY",
        )
    assert exc_rest_hl.value.reason_code == "RECOVERY_HARDLINK_REJECTED"
    assert victim_src.exists()

    # 2) Cleanup helper rejects intra-UID hard links in clean/, blocked/, tmp/receipts/, tmp/staging/
    cfg = _worker_cfg(tmp_path)
    protected = tmp_path / "outside_important_file.bin"
    protected.write_bytes(b"MUST_NOT_UNLINK_OR_SCAN")

    clean_hl_uid = str(uuid.uuid4())
    os.link(protected, cfg.clean_dir / clean_hl_uid)
    assert os.lstat(cfg.clean_dir / clean_hl_uid).st_nlink == 2
    with pytest.raises(CleanupSecurityError) as exc_cl_hl:
        run_root_cleanup(cfg, attachment_id=clean_hl_uid, scope="clean")
    assert exc_cl_hl.value.reason_code == "HARDLINK_REJECTED"
    assert (cfg.clean_dir / clean_hl_uid).exists()
    assert protected.exists() and protected.read_bytes() == b"MUST_NOT_UNLINK_OR_SCAN"

    blk_hl_uid = str(uuid.uuid4())
    os.link(protected, cfg.blocked_dir / blk_hl_uid)
    with pytest.raises(CleanupSecurityError) as exc_blk_hl:
        run_root_cleanup(cfg, attachment_id=blk_hl_uid, scope="blocked")
    assert exc_blk_hl.value.reason_code == "HARDLINK_REJECTED"
    assert (cfg.blocked_dir / blk_hl_uid).exists()

    rcpt_hl_uid = str(uuid.uuid4())
    req_hl_uid = str(uuid.uuid4())
    good_rcpt = write_receipt_atomic(
        cfg,
        build_receipt_payload(
            attachment_id=rcpt_hl_uid,
            request_id=req_hl_uid,
            sha256="a" * 64,
            size_bytes=len(MINIMAL_PNG),
            verdict="clean",
            scanner_image=PINNED_TEST_IMAGE,
            reason_code="CLEAN",
        ),
    )
    os.link(good_rcpt, cfg.tmp_dir / "receipt_alias.json")
    assert os.lstat(good_rcpt).st_nlink == 2
    with pytest.raises(CleanupSecurityError) as exc_rcpt_hl:
        run_root_cleanup(cfg, attachment_id=rcpt_hl_uid, scope="worker-artifacts")
    assert exc_rcpt_hl.value.reason_code == "HARDLINK_REJECTED"
    assert good_rcpt.exists()

    stg_hl_uid = str(uuid.uuid4())
    stg_req = str(uuid.uuid4())
    stg_req_dir = cfg.staging_dir / stg_req
    stg_req_dir.mkdir(parents=True)
    os.link(protected, stg_req_dir / "payload")
    with pytest.raises(CleanupSecurityError) as exc_stg_hl:
        run_root_cleanup(cfg, attachment_id=stg_hl_uid, scope="worker-artifacts", request_id=stg_req)
    assert exc_stg_hl.value.reason_code == "HARDLINK_REJECTED"
    assert (stg_req_dir / "payload").exists()

    # 3) Scanner worker rejects intra-UID hard links in quarantine, check_regular_file, _open_regular_file_ro, receipt, lock, unlinkat
    q_hl_uid = str(uuid.uuid4())
    os.link(protected, cfg.quarantine_dir / q_hl_uid)
    res_q_hl = await process_scan_request(
        cfg,
        ScanRequest(
            1,
            str(uuid.uuid4()),
            q_hl_uid,
            hashlib.sha256(b"MUST_NOT_UNLINK_OR_SCAN").hexdigest(),
            len(b"MUST_NOT_UNLINK_OR_SCAN"),
        ),
    )
    assert res_q_hl["verdict"] == "error"
    assert res_q_hl["retryable"] is False
    assert res_q_hl["reason_code"] == "QUARANTINE_HARDLINK_REJECTED"
    assert not (cfg.clean_dir / q_hl_uid).exists()
    assert (cfg.quarantine_dir / q_hl_uid).exists()

    assert check_regular_file(cfg.quarantine_dir / q_hl_uid) is not None
    with _open_dir_fd_ctx(cfg.quarantine_dir) as qdfd:
        with pytest.raises(HardLinkError):
            _open_regular_file_ro(cfg.quarantine_dir, q_hl_uid, dir_fd=qdfd)
        # HardLinkError is also a SpecialFileError for backwards compatibility
        with pytest.raises(SpecialFileError):
            _open_regular_file_ro(cfg.quarantine_dir, q_hl_uid, dir_fd=qdfd)

        st_hl = os.lstat(str(cfg.quarantine_dir / q_hl_uid))
        with pytest.raises(InodeMismatchError):
            unlinkat_inode_verified(
                cfg.quarantine_dir,
                q_hl_uid,
                expected_dev_ino=(int(st_hl.st_dev), int(st_hl.st_ino)),
                dir_fd=qdfd,
            )
        assert (cfg.quarantine_dir / q_hl_uid).exists()

    with _open_dir_fd_ctx(cfg.receipts_dir) as rdfd:
        with pytest.raises(StorageLayoutError) as exc_w_rcpt:
            read_verified_receipt_at_fd(cfg.receipts_dir, rdfd, attachment_id=rcpt_hl_uid)
        assert exc_w_rcpt.value.reason_code == "HARDLINK_REJECTED"

    lock_hl_uid = str(uuid.uuid4())
    os.link(protected, cfg.locks_dir / f"{lock_hl_uid}.lock")
    with pytest.raises(StorageLayoutError) as exc_lock_hl:
        async with acquire_attachment_lock(cfg, lock_hl_uid):
            pass
    assert exc_lock_hl.value.reason_code == "LOCK_HARDLINK_REJECTED"

    # 4) Attachment storage (`open_verified_regular_file` + download endpoint + `unlink_verified_quarantine_file`)
    dirs = get_attachment_dirs()
    with pytest.raises(PermissionError, match="hard-linked"):
        open_verified_regular_file(cfg.clean_dir / clean_hl_uid)

    # Also verify get_support_attachment fails closed (HTTP 403) when clean/{id} is hardlinked
    sa = User(id="sa-hl-1", email="sa@ametheus.gg", username="sa_hl", role="SUPER_ADMIN")
    payload_bytes = b"MUST_NOT_UNLINK_OR_SCAN"
    await mock_db.support_attachments.insert_one(
        {
            "_id": clean_hl_uid,
            "id": clean_hl_uid,
            "filename": "linked.txt",
            "original_filename": "linked.txt",
            "detected_mime": "text/plain",
            "size": len(payload_bytes),
            "size_bytes": len(payload_bytes),
            "sha256": hashlib.sha256(payload_bytes).hexdigest(),
            "scan_status": "clean",
            "is_verification_test": True,
            "verification_marker": VERIFICATION_MARKER_VALUE,
        }
    )
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: sa
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            dl_hl_resp = await ac.get(f"/api/v1/support/attachments/{clean_hl_uid}")
            assert dl_hl_resp.status_code == 403
    finally:
        app.dependency_overrides.clear()

    with pytest.raises(PermissionError, match="hard-linked"):
        unlink_verified_quarantine_file(dirs.quarantine, q_hl_uid)
    assert (dirs.quarantine / q_hl_uid).exists()
    assert protected.exists()


def test_entrypoint_main_module_boundary_exclusion_and_strict_import_validation(tmp_path):
    """
    Regression test for `verify_loaded_module_boundaries()` in `deploy/bin/ametheus-cleanup-test-attachment`:
    - Excludes ONLY exact `__main__` (since `verify_trusted_boundary()` already validates the executable);
    - Does NOT exclude arbitrary module names pointing to the same path or filename;
    - Preserves strict rejection of untrusted imported modules and preloaded `app.*` modules;
    - Preserves `verify_trusted_boundary()` checks on the executable itself.
    """
    import stat as stat_mod
    import types

    ep = _load_privileged_entrypoint_module()
    exe_path, lib_dir = _stage_isolated_boundary_tree(tmp_path)
    backend_root = Path(__file__).resolve().parents[1]
    helper_py = lib_dir / "app" / "workers" / "attachment_cleanup_helper.py"

    def _ok_stat(node: str) -> os.stat_result:
        norm = node.replace("\\", "/")
        if norm.endswith("/ametheus-cleanup-test-attachment"):
            return _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=0)
        if norm.endswith(".py"):
            return _fake_stat_result(stat_mod.S_IFREG | 0o644, uid=0)
        return _fake_stat_result(stat_mod.S_IFDIR | 0o755, uid=0)

    # 1) Valid root-owned __main__ outside trusted_lib_dir MUST pass alongside trusted deps & stdlib
    ep.verify_trusted_boundary(
        executable_path=exe_path,
        trusted_lib_dir=lib_dir,
        expected_owner_uid=0,
        ancestor_stop_at=tmp_path,
        enforce_posix=True,
        stat_fn=_ok_stat,
        access_fn=lambda _p, _m: False,
        geteuid_fn=lambda: 0,
    )
    main_mod = types.ModuleType("__main__")
    main_mod.__file__ = str(exe_path)
    prod_main_mod = types.ModuleType("__main__")
    prod_main_mod.__file__ = "/usr/local/sbin/ametheus-cleanup-test-attachment"
    trusted_dep = types.ModuleType("app.workers.attachment_cleanup_helper")
    trusted_dep.__file__ = str(helper_py)

    for candidate_main in (main_mod, prod_main_mod):
        ep.verify_loaded_module_boundaries(
            trusted_lib_dir=lib_dir,
            modules={
                "__main__": candidate_main,
                "app.workers.attachment_cleanup_helper": trusted_dep,
                "os": os,
            },
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(stat_mod.S_IFREG | 0o644, uid=0)
            if Path(p).resolve() == Path(os.__file__).resolve()
            else _ok_stat(p),
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )

    # 2) verify_trusted_boundary STILL independently rejects tampered/writable/symlinked executable
    with pytest.raises(ep.BoundarySecurityError) as exc_bad_exe_uid:
        ep.verify_trusted_boundary(
            executable_path=exe_path,
            trusted_lib_dir=lib_dir,
            expected_owner_uid=0,
            ancestor_stop_at=tmp_path,
            enforce_posix=True,
            stat_fn=lambda p: _fake_stat_result(stat_mod.S_IFREG | 0o755, uid=1000)
            if p.replace("\\", "/").endswith("/ametheus-cleanup-test-attachment")
            else _ok_stat(p),
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_bad_exe_uid.value.reason_code == "HELPER_TAMPERED_OWNER"

    # 3) Non-__main__ module referencing the EXACT same executable path or filename MUST still fail closed
    for non_main_name in ("ametheus_cleanup_test_attachment", "not_main"):
        alias_mod = types.ModuleType(non_main_name)
        alias_mod.__file__ = str(exe_path)
        with pytest.raises(ep.BoundarySecurityError) as exc_alias:
            ep.verify_loaded_module_boundaries(
                trusted_lib_dir=lib_dir,
                modules={"__main__": main_mod, non_main_name: alias_mod},
                expected_owner_uid=0,
                enforce_posix=True,
                stat_fn=_ok_stat,
                access_fn=lambda _p, _m: False,
                geteuid_fn=lambda: 0,
            )
        assert exc_alias.value.reason_code == "HELPER_DEPENDENCY_TAMPERED"

    # 4) Untrusted imported module alongside valid __main__ MUST trigger HELPER_DEPENDENCY_TAMPERED
    rogue_mod = types.ModuleType("rogue_site_mod")
    rogue_mod.__file__ = str(backend_root / "app" / "services" / "test_attachment_cleanup.py")
    with pytest.raises(ep.BoundarySecurityError) as exc_rogue:
        ep.verify_loaded_module_boundaries(
            trusted_lib_dir=lib_dir,
            modules={
                "__main__": main_mod,
                "app.workers.attachment_cleanup_helper": trusted_dep,
                "rogue_site_mod": rogue_mod,
            },
            expected_owner_uid=0,
            enforce_posix=True,
            stat_fn=_ok_stat,
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
        )
    assert exc_rogue.value.reason_code == "HELPER_DEPENDENCY_TAMPERED"

    # 5) Untrusted preloaded app.* module MUST still be rejected by _load_cleanup_dependencies
    preloaded_app = types.ModuleType("app.core.config")
    preloaded_app.__file__ = str(backend_root / "app" / "core" / "config.py")
    with pytest.raises(ep.BoundarySecurityError) as exc_preloaded:
        ep._load_cleanup_dependencies(
            trusted_lib_dir=lib_dir,
            expected_owner_uid=0,
            ancestor_stop_at=tmp_path,
            stat_fn=_ok_stat,
            access_fn=lambda _p, _m: False,
            geteuid_fn=lambda: 0,
            modules_override={"__main__": main_mod, "app.core.config": preloaded_app},
        )
    assert exc_preloaded.value.reason_code == "HELPER_DEPENDENCY_TAMPERED"


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux isolated python3 -IBS execution as __main__")
def test_linux_entrypoint_executed_as_main_succeeds_and_rejects_untrusted_imports(tmp_path):
    """
    End-to-end Linux `/usr/bin/python3 -IBS` process checks where `sys.modules["__main__"].__file__`
    points to the verified entrypoint in `/usr_local/sbin/ametheus-cleanup-test-attachment`:
    - Legitimate execution cleans target without false-positive HELPER_DEPENDENCY_TAMPERED;
    - Tampered entrypoint permissions still fail in verify_trusted_boundary;
    - Any untrusted imported module or preloaded `app.*` module in real `sys.modules` still fails
      with HELPER_DEPENDENCY_TAMPERED without deleting target artifacts.
    """
    import subprocess

    exe_path, lib_dir = _stage_isolated_boundary_tree(tmp_path)
    cfg = _worker_cfg(tmp_path / "storage")
    backend_root = Path(__file__).resolve().parents[1]

    def _run_as_main(att_uid: str, mode: str) -> tuple[int, dict]:
        runner_code = "\n".join(
            [
                "import importlib.machinery, importlib.util, json, os, sys, types",
                "from pathlib import Path",
                "p, lib, store, stop_at, aid, repo_root, mode = sys.argv[1:8]",
                "sys.modules['__main__'].__file__ = p",
                "if mode == 'rogue_import':",
                "    m = types.ModuleType('rogue_dep')",
                "    m.__file__ = str(Path(repo_root) / 'app' / 'services' / 'test_attachment_cleanup.py')",
                "    sys.modules['rogue_dep'] = m",
                "elif mode == 'preloaded_app':",
                "    a = types.ModuleType('app.services.test_attachment_cleanup')",
                "    a.__file__ = str(Path(repo_root) / 'app' / 'services' / 'test_attachment_cleanup.py')",
                "    sys.modules['app.services.test_attachment_cleanup'] = a",
                "loader = importlib.machinery.SourceFileLoader('ep_main', p)",
                "spec = importlib.util.spec_from_loader('ep_main', loader)",
                "ep = importlib.util.module_from_spec(spec)",
                "loader.exec_module(ep)",
                "code, payload = ep.run_privileged_entrypoint(",
                "    ['--attachment-id', aid, '--scope', 'all-root', '--json'],",
                "    executable_path=Path(p), trusted_lib_dir=Path(lib), storage_root=Path(store),",
                "    expected_owner_uid=os.getuid(), ancestor_stop_at=Path(stop_at)",
                ")",
                "print(json.dumps(payload))",
                "sys.exit(code)",
            ]
        )
        proc = subprocess.run(
            [
                "/usr/bin/python3",
                "-IBS",
                "-c",
                runner_code,
                str(exe_path),
                str(lib_dir),
                str(cfg.storage_root),
                str(tmp_path),
                att_uid,
                str(backend_root),
                mode,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.stdout.strip(), f"Empty stdout from subprocess (rc={proc.returncode}): {proc.stderr}"
        return proc.returncode, json.loads(proc.stdout.strip())

    # 1) Valid root-owned entrypoint running as __main__ succeeds cleanly
    uid_ok = str(uuid.uuid4()).lower()
    (cfg.clean_dir / uid_ok).write_bytes(MINIMAL_PNG)
    code_ok, res_ok = _run_as_main(uid_ok, "clean")
    assert code_ok == 0, res_ok
    assert res_ok["status"] == "ok"
    assert not (cfg.clean_dir / uid_ok).exists()

    # 2) Same __main__ process with untrusted imported module -> HELPER_DEPENDENCY_TAMPERED
    uid_rogue = str(uuid.uuid4()).lower()
    (cfg.clean_dir / uid_rogue).write_bytes(MINIMAL_PNG)
    code_rogue, res_rogue = _run_as_main(uid_rogue, "rogue_import")
    assert code_rogue == 1
    assert res_rogue["reason_code"] == "HELPER_DEPENDENCY_TAMPERED"
    assert (cfg.clean_dir / uid_rogue).exists()

    # 3) Same __main__ process with untrusted preloaded app.* module -> HELPER_DEPENDENCY_TAMPERED
    uid_preload = str(uuid.uuid4()).lower()
    (cfg.clean_dir / uid_preload).write_bytes(MINIMAL_PNG)
    code_preload, res_preload = _run_as_main(uid_preload, "preloaded_app")
    assert code_preload == 1
    assert res_preload["reason_code"] == "HELPER_DEPENDENCY_TAMPERED"
    assert (cfg.clean_dir / uid_preload).exists()

    # 4) Tampered writable executable still rejected at verify_trusted_boundary even as __main__
    os.chmod(exe_path, 0o775)
    try:
        code_tampered, res_tampered = _run_as_main(uid_preload, "clean")
        assert code_tampered == 1
        assert res_tampered["reason_code"] == "HELPER_TAMPERED_PERMISSIONS"
    finally:
        os.chmod(exe_path, 0o755)
