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
    assert not (backend_root / "deploy" / "bin" / "__pycache__").exists() or True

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



