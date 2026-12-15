import asyncio
import base64
import hashlib
import json
import multiprocessing
import os
import stat
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from app.api.deps import get_current_user, get_current_user_optional, require_organizer
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.user import User
from app.services import attachment_validator
from app.services.attachment_scan_orchestrator import (
    claim_next_pending_scan,
    claim_specific_attachment_for_scan,
    reclaim_expired_scan_leases,
    run_orchestrator_cycle,
    scan_attachment_once,
)
from app.services.attachment_scanner_client import UnixSocketScannerClient
from app.services.attachment_storage import (
    get_attachment_dirs,
    ingest_attachment_bytes_to_quarantine,
    safe_attachment_path,
)
from app.services.attachment_validator import validate_attachment_file
from app.workers import attachment_scanner_worker as worker_mod
from app.workers.attachment_scanner_worker import (
    ContainerRunResult,
    ScanRequest,
    WorkerConfig,
    build_clamscan_docker_args,
    ensure_worker_directories,
    handle_socket_client,
    parse_worker_request,
    process_scan_request,
    read_verified_receipt,
    validate_pinned_image_ref,
)

PINNED_TEST_IMAGE = "clamav/clamav@sha256:" + ("a" * 64)


# Picklable module-level worker helpers for cross-process concurrency test (Windows spawn-safe)
async def _cross_process_clean_runner(_config, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
    await asyncio.sleep(0.15)
    return ContainerRunResult(exit_code=0, stdout="", stderr="")


def _mp_worker_entry(
    storage_root: str,
    attachment_id: str,
    request_id: str,
    expected_sha256: str,
    expected_size: int,
    out_queue,
) -> None:
    cfg = WorkerConfig(
        storage_root=Path(storage_root),
        socket_path=Path(storage_root) / "scanner.sock",
        clamav_image=PINNED_TEST_IMAGE,
        clamav_db_dir=Path(storage_root) / "clamav-db",
    )
    req = ScanRequest(
        protocol_version=1,
        request_id=request_id,
        attachment_id=attachment_id,
        expected_sha256=expected_sha256,
        expected_size_bytes=expected_size,
    )
    res = asyncio.run(process_scan_request(cfg, req, scan_runner=_cross_process_clean_runner))
    out_queue.put(res)


@pytest_asyncio.fixture
async def mock_db(tmp_path, monkeypatch):
    client = AsyncMongoMockClient()
    db = client["ametheus_attachment_sec_test"]
    monkeypatch.setattr(settings, "ATTACHMENT_STORAGE_ROOT", str(tmp_path / "var_lib_ametheus"))
    monkeypatch.setattr(settings, "ATTACHMENT_TMP_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_QUARANTINE_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_CLEAN_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_BLOCKED_DIR", None)
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_SIZE_BYTES", 2 * 1024 * 1024)
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_ARCHIVE_ENTRIES", 5)
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_ARCHIVE_DEPTH", 2)
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED_BYTES", 25 * 1024 * 1024)
    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_MAX_RETRIES", 3)
    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_RETRY_BASE_SECONDS", 1)
    monkeypatch.setattr(settings, "ATTACHMENT_CLAMAV_IMAGE", PINNED_TEST_IMAGE)
    get_attachment_dirs(ensure_exists=True)
    return db


def _worker_cfg(tmp_path: Path, *, clamav_image: str = PINNED_TEST_IMAGE, max_size_bytes: int = 2 * 1024 * 1024) -> WorkerConfig:
    root = tmp_path / "var_lib_ametheus"
    cfg = WorkerConfig(
        storage_root=root,
        socket_path=root / "run" / "scanner.sock",
        socket_group=None,
        clean_group=None,
        clamav_image=clamav_image,
        clamav_db_dir=root / "clamav-db",
        scanner_timeout_seconds=10.0,
        max_size_bytes=max_size_bytes,
    )
    ensure_worker_directories(cfg)
    cfg.clamav_db_dir.mkdir(parents=True, exist_ok=True)
    return cfg


async def _start_socket_server(handler_coro):
    server = await asyncio.start_server(handler_coro, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]

    async def _conn_factory(_socket_path: str):
        return await asyncio.open_connection("127.0.0.1", port)

    return server, _conn_factory


# =====================================================================
# 1. STRICT O(1) PRE-SCAN VALIDATION & STORAGE BOUNDARY TESTS
# =====================================================================

def test_validator_allows_authentic_png_and_rejects_spoofed_magic_and_extension(tmp_path):
    png_file = tmp_path / "valid.png"
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRsampledata"
    png_file.write_bytes(png_bytes)
    res_ok = validate_attachment_file(str(png_file), "valid.png")
    assert res_ok.passed is True
    assert res_ok.detected_mime == "image/png"
    assert res_ok.sha256 == hashlib.sha256(png_bytes).hexdigest()

    # Spoofed PE executable renamed .png
    exe_as_png = tmp_path / "malware.png"
    exe_as_png.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00PE_HEADER")
    res_exe = validate_attachment_file(str(exe_as_png), "malware.png")
    assert res_exe.passed is False
    assert res_exe.reason_code == "BLOCKED_DISALLOWED_TYPE"

    # Authentic PNG bytes but claimed .jpg extension -> mismatch
    res_mismatch = validate_attachment_file(str(png_file), "fake.jpg")
    assert res_mismatch.passed is False
    assert res_mismatch.reason_code == "BLOCKED_EXTENSION_MIME_MISMATCH"

    # HTML / SVG content disguised as .txt or .svg -> rejected
    html_file = tmp_path / "evil.txt"
    html_file.write_bytes(b"<!DOCTYPE html><script>alert(1)</script>")
    res_html = validate_attachment_file(str(html_file), "evil.txt")
    assert res_html.passed is False
    assert res_html.reason_code == "BLOCKED_ACTIVE_CONTENT"

    svg_file = tmp_path / "vector.svg"
    svg_file.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
    res_svg = validate_attachment_file(str(svg_file), "vector.svg")
    assert res_svg.passed is False
    assert res_svg.reason_code == "BLOCKED_ACTIVE_CONTENT"


def test_validator_rejects_path_traversal_null_bytes_and_symlinks(tmp_path):
    clean_file = tmp_path / "log.txt"
    clean_file.write_bytes(b"normal log line\n")

    for bad_name in ["../../etc/passwd", "subdir/file.txt", "C:\\Windows\\win.ini", "log.txt\x00.exe"]:
        res = validate_attachment_file(str(clean_file), bad_name)
        assert res.passed is False
        assert res.reason_code == "BLOCKED_PATH_TRAVERSAL"

    link_target = tmp_path / "target.txt"
    link_target.write_bytes(b"hello")
    with patch("app.services.attachment_validator.os.lstat") as mock_lstat:
        fake_st = type("St", (), {"st_mode": stat.S_IFLNK | 0o777, "st_size": 5})()
        mock_lstat.return_value = fake_st
        res_sym = attachment_validator.validate_attachment_file(str(link_target), "target.txt")
        assert res_sym.passed is False
        assert res_sym.reason_code == "BLOCKED_SYMLINK"


def test_no_host_side_zip_decompression_and_worker_is_standalone(tmp_path):
    """Verify host validator & root worker never perform host zipfile decompression
    and that `attachment_scanner_worker` imports zero FastAPI/Motor dependencies."""
    assert not hasattr(attachment_validator, "zipfile")
    assert not hasattr(worker_mod, "zipfile")

    # Even if an unverified zip header arrives, host only inspects O(1) magic bytes;
    # archive explosion/encryption inspection happens strictly inside the clamscan container.
    raw_zip_header = tmp_path / "bundle.zip"
    raw_zip_header.write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00malformed_body_not_decompressed_on_host")
    res_zip = validate_attachment_file(str(raw_zip_header), "bundle.zip")
    assert res_zip.passed is True
    assert res_zip.detected_mime == "application/zip"

    # Worker subprocess check without FastAPI/Motor loaded in fresh interpreter
    backend_root = Path(__file__).resolve().parents[1]
    proc = __import__("subprocess").run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import app.workers.attachment_scanner_worker as w; "
                "assert 'fastapi' not in sys.modules; "
                "assert 'motor' not in sys.modules; "
                "assert 'pymongo' not in sys.modules; "
                "print('STANDALONE_OK')"
            ),
        ],
        cwd=str(backend_root),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "STANDALONE_OK" in proc.stdout


@pytest.mark.asyncio
async def test_streaming_quarantine_blocks_oversized_upload_without_touching_tmp_or_blocked(mock_db, monkeypatch):
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_SIZE_BYTES", 64)
    dirs = get_attachment_dirs()

    att_doc = await ingest_attachment_bytes_to_quarantine(
        mock_db,
        raw_bytes_or_chunks=b"\x89PNG\r\n\x1a\n" + (b"Z" * 200),
        original_filename="oversized.png",
        declared_content_type="image/png",
        validate_immediately=True,
    )
    assert att_doc["scan_status"] == "blocked"
    assert att_doc["scan_reason_code"] == "BLOCKED_MAX_SIZE_EXCEEDED"
    assert att_doc["storage_path"] is None
    # FastAPI (ubuntu) must not create/populate root-owned tmp/, blocked/, or clean/
    assert list(dirs.quarantine.iterdir()) == []
    assert not dirs.tmp.exists()
    assert not dirs.blocked.exists()
    assert not dirs.clean.exists()


# =====================================================================
# 2. DOCKER ENTRYPOINT, IMAGE PINNING & SOCKET PROTOCOL SECURITY TESTS
# =====================================================================

def test_pinned_image_validation_and_exact_docker_cli_args(tmp_path):
    assert validate_pinned_image_ref("clamav/clamav:1.5_base-debian13-slim") is not None
    assert validate_pinned_image_ref("clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST") is not None
    assert validate_pinned_image_ref("clamav/clamav@sha256:xyz") is not None
    assert validate_pinned_image_ref(PINNED_TEST_IMAGE) is None

    cfg = _worker_cfg(tmp_path)
    req_id = str(uuid.uuid4())
    payload_path = cfg.tmp_dir / f"scan-{req_id}" / "payload"
    args = build_clamscan_docker_args(cfg, payload_host_path=payload_path, request_id=req_id)

    assert args[:6] == ["docker", "run", "--rm", "--pull=never", "--name", f"ametheus-scan-{req_id}"]
    assert "--entrypoint" in args
    ep_idx = args.index("--entrypoint")
    assert args[ep_idx + 1] == "clamscan"

    assert "--network=none" in args
    assert "--read-only" in args
    assert "--cap-drop=ALL" in args
    assert "--security-opt=no-new-privileges" in args
    assert args[args.index("--user") + 1] == f"{cfg.clamav_uid}:{cfg.clamav_gid}"
    assert f"--cpus={cfg.cpus}" in args
    assert f"--memory={cfg.memory}" in args
    assert f"--memory-swap={cfg.memory}" in args
    assert f"--pids-limit={cfg.pids_limit}" in args
    assert f"/tmp:rw,noexec,nosuid,nodev,size={cfg.tmpfs_size}" in args
    assert f"{payload_path}:/scan/payload:ro" in args
    assert f"{cfg.clamav_db_dir}:/var/lib/clamav:ro" in args
    assert str(cfg.quarantine_dir) not in " ".join(args)

    img_idx = args.index(PINNED_TEST_IMAGE)
    clam_flags = args[img_idx + 1 :]
    assert "--scan-archive=yes" in clam_flags
    assert "--alert-exceeds-max=yes" in clam_flags
    assert "--alert-encrypted=yes" in clam_flags
    assert f"--max-filesize={cfg.max_size_bytes}" in clam_flags
    assert f"--max-scansize={cfg.archive_max_scansize}" in clam_flags
    assert f"--max-files={cfg.archive_max_files}" in clam_flags
    assert f"--max-recursion={cfg.archive_max_recursion}" in clam_flags
    assert clam_flags[-1] == "/scan/payload"


def test_worker_socket_protocol_rejects_arbitrary_fields_and_bad_inputs():
    req_id = str(uuid.uuid4())
    att_id = str(uuid.uuid4())
    valid = {
        "protocol_version": 1,
        "request_id": req_id,
        "attachment_id": att_id,
        "expected_sha256": "b" * 64,
        "expected_size_bytes": 128,
    }
    parsed = parse_worker_request(json.dumps(valid).encode("utf-8"), max_size_bytes=4096)
    assert parsed.attachment_id == att_id

    for bad_key in ("path", "command", "docker_args", "image"):
        payload = dict(valid)
        payload[bad_key] = "/etc/shadow"
        with pytest.raises(worker_mod.ProtocolValidationError) as exc_info:
            parse_worker_request(json.dumps(payload).encode("utf-8"), max_size_bytes=4096)
        assert exc_info.value.reason_code == "PROTOCOL_UNEXPECTED_FIELDS"

    # Path traversal in attachment_id
    trav = dict(valid, attachment_id="../../etc/passwd")
    with pytest.raises(worker_mod.ProtocolValidationError) as exc_trav:
        parse_worker_request(json.dumps(trav).encode("utf-8"), max_size_bytes=4096)
    assert exc_trav.value.reason_code == "PROTOCOL_INVALID_UUID"

    # Numeric size exceeding limit or negative
    for bad_size in (0, -5, True, 5000):
        sz = dict(valid, expected_size_bytes=bad_size)
        with pytest.raises(worker_mod.ProtocolValidationError) as exc_sz:
            parse_worker_request(json.dumps(sz).encode("utf-8"), max_size_bytes=4096)
        assert exc_sz.value.reason_code == "PROTOCOL_INVALID_SIZE"


@pytest.mark.asyncio
async def test_worker_unpinned_image_and_subprocess_timeout_cleanup(tmp_path, monkeypatch):
    content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRpinnedtest"
    att_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    sha = hashlib.sha256(content).hexdigest()

    # 1. Unpinned image fails closed without removing quarantine file
    bad_cfg = _worker_cfg(tmp_path, clamav_image="clamav/clamav:1.5_base-debian13-slim")
    q_file = bad_cfg.quarantine_dir / att_id
    q_file.write_bytes(content)

    res_unpinned = await process_scan_request(
        bad_cfg,
        ScanRequest(1, req_id, att_id, sha, len(content)),
    )
    assert res_unpinned["verdict"] == "error"
    assert res_unpinned["reason_code"] == "UNPINNED_SCANNER_IMAGE"
    assert q_file.exists()

    # 2. Timeout kills subprocess + calls `docker rm -f ametheus-scan-{req_id}`, cleans tmp staging, preserves quarantine
    cfg = _worker_cfg(tmp_path, clamav_image=PINNED_TEST_IMAGE)
    cfg = WorkerConfig(**{**cfg.__dict__, "scanner_timeout_seconds": 0.05})
    calls = []

    class _HangingProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(2.0)
            return b"", b""

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return -9

    class _RmProc:
        returncode = 0

        async def wait(self):
            return 0

    async def _fake_exec(*cmd, **_kwargs):
        calls.append(cmd)
        if "rm" in cmd:
            return _RmProc()
        return _HangingProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    res_to = await process_scan_request(
        cfg,
        ScanRequest(1, req_id, att_id, sha, len(content)),
    )
    assert res_to["verdict"] == "error"
    assert res_to["retryable"] is True
    assert res_to["reason_code"] == "SCANNER_TIMEOUT"
    assert any("rm" in c and f"ametheus-scan-{req_id}" in c for c in calls)
    assert any("--entrypoint" in c and "clamscan" in c for c in calls)
    assert q_file.exists()
    assert not (cfg.tmp_dir / f"scan-{req_id}").exists()


# =====================================================================
# 3. CRASH RECOVERY, HASH MISMATCH SEMANTICS & PERMISSION FAILURES
# =====================================================================

@pytest.mark.asyncio
async def test_worker_crash_recovery_boundaries_and_receipt_verification(tmp_path):
    cfg = _worker_cfg(tmp_path)
    content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRcrashrecovery"
    sha = hashlib.sha256(content).hexdigest()
    size = len(content)

    # Boundary A: Crash AFTER clean/{id} promotion, BEFORE durable receipt write.
    # Recovery MUST NOT blindly trust unreceipted clean/{id}; must re-run isolated scan first.
    att_a = str(uuid.uuid4())
    (cfg.clean_dir / att_a).write_bytes(content)
    (cfg.quarantine_dir / att_a).write_bytes(content)  # leftover quarantine
    scan_calls = []

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        scan_calls.append(str(payload_host_path))
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    res_a = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_a, sha, size),
        scan_runner=_clean_runner,
    )
    assert res_a["verdict"] == "clean"
    assert len(scan_calls) == 1  # Explicitly re-scanned instead of trusting missing receipt
    assert not (cfg.quarantine_dir / att_a).exists()
    receipt_a = read_verified_receipt(cfg, attachment_id=att_a)
    assert receipt_a is not None and receipt_a["verdict"] == "clean" and receipt_a["sha256"] == sha

    # Boundary B: Second request / crash AFTER receipt written, BEFORE quarantine unlink -> zero re-scans, cleans quarantine
    (cfg.quarantine_dir / att_a).write_bytes(content)
    scan_calls.clear()
    res_b = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_a, sha, size),
        scan_runner=_clean_runner,
    )
    assert res_b["verdict"] == "clean"
    assert scan_calls == []  # Idempotent receipt verification needed no container spawn
    assert not (cfg.quarantine_dir / att_a).exists()

    # Boundary C: Unreceipted clean/{id} that FAILS re-scan (e.g. updated signatures) -> moves clean/{id} -> blocked/{id}
    att_c = str(uuid.uuid4())
    (cfg.clean_dir / att_c).write_bytes(content)

    async def _malware_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=1, stdout="/scan/payload: Heuristics.Limits.Exceeded FOUND\n", stderr="")

    res_c = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_c, sha, size),
        scan_runner=_malware_runner,
    )
    assert res_c["verdict"] == "blocked"
    assert res_c["reason_code"] == "ARCHIVE_LIMIT_EXCEEDED"
    assert not (cfg.clean_dir / att_c).exists()
    assert (cfg.blocked_dir / att_c).exists()
    assert read_verified_receipt(cfg, attachment_id=att_c)["verdict"] == "blocked"

    # Boundary D: Crash AFTER blocked/{id} write, BEFORE receipt -> creates recovery receipt idempotently
    att_d = str(uuid.uuid4())
    (cfg.blocked_dir / att_d).write_bytes(content)
    (cfg.quarantine_dir / att_d).write_bytes(content)
    res_d = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_d, sha, size),
        scan_runner=_clean_runner,
    )
    assert res_d["verdict"] == "blocked"
    assert not (cfg.quarantine_dir / att_d).exists()
    assert read_verified_receipt(cfg, attachment_id=att_d)["verdict"] == "blocked"


@pytest.mark.asyncio
async def test_crash_between_quarantine_unlink_and_mongo_update_recovers_via_orchestrator(mock_db, tmp_path):
    """If worker already moved quarantine/{id} -> clean/{id} & wrote receipt, then FastAPI crashed before
    updating MongoDB, the next orchestrator cycle must NOT falsely abort with QUARANTINE_FILE_MISSING."""
    cfg = _worker_cfg(tmp_path)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRpostcrashmongo"

    att_doc = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="recover.png"
    )
    aid = att_doc["id"]

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    # Run worker directly (simulates FastAPI crash after worker finished & unlinked quarantine/{id})
    worker_res = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), aid, att_doc["sha256"], att_doc["size_bytes"]),
        scan_runner=_clean_runner,
    )
    assert worker_res["verdict"] == "clean"
    assert (cfg.clean_dir / aid).exists()
    assert not (cfg.quarantine_dir / aid).exists()

    # Now orchestrator claims & calls real worker socket handler -> recovers cleanly to MongoDB `clean`!
    server, conn_factory = await _start_socket_server(
        lambda r, w: handle_socket_client(r, w, config=cfg, scan_runner=_clean_runner)
    )
    try:
        updated = await scan_attachment_once(
            mock_db,
            aid,
            scanner_client=UnixSocketScannerClient(connection_factory=conn_factory),
        )
    finally:
        server.close()
        await server.wait_closed()

    assert updated is not None
    assert updated["scan_status"] == "clean"
    assert updated["scanner_image"] == PINNED_TEST_IMAGE


@pytest.mark.asyncio
async def test_hash_mismatch_semantics_and_permission_failures(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)
    orig = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRhashsemantics"
    orig_sha = hashlib.sha256(orig).hexdigest()

    # 1. Quarantine disk corruption -> worker quarantines corrupted bytes into blocked/
    att_qcorrupt = str(uuid.uuid4())
    (cfg.quarantine_dir / att_qcorrupt).write_bytes(b"TAMPERED_ON_DISK")
    res_qc = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_qcorrupt, orig_sha, len(orig)),
    )
    assert res_qc["verdict"] == "blocked"
    assert res_qc["reason_code"] == "QUARANTINE_INTEGRITY_MISMATCH"
    assert (cfg.blocked_dir / att_qcorrupt).exists()
    assert not (cfg.quarantine_dir / att_qcorrupt).exists()

    # 2. Clean artifact disk corruption -> worker quarantines corrupted clean/{id} -> blocked/
    att_ccorrupt = str(uuid.uuid4())
    (cfg.clean_dir / att_ccorrupt).write_bytes(b"CORRUPTED_CLEAN_BYTES")
    res_cc = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_ccorrupt, orig_sha, len(orig)),
    )
    assert res_cc["verdict"] == "blocked"
    assert res_cc["reason_code"] == "CLEAN_ARTIFACT_INTEGRITY_MISMATCH"
    assert (cfg.blocked_dir / att_ccorrupt).exists()
    assert not (cfg.clean_dir / att_ccorrupt).exists()

    # 3. Malformed/mismatched scanner socket response -> fail-closed AND quarantine/{id} PRESERVED intact!
    att_bad_resp = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=orig, original_filename="preserved.png"
    )

    async def _wrong_sha_handler(reader, writer):
        req = json.loads((await reader.readline()).decode("utf-8"))
        resp = {
            "protocol_version": 1,
            "request_id": req["request_id"],
            "attachment_id": req["attachment_id"],
            "verdict": "clean",
            "verified_sha256": "0" * 64,
            "verified_size_bytes": req["expected_size_bytes"],
            "scanner_image": PINNED_TEST_IMAGE,
        }
        writer.write((json.dumps(resp) + "\n").encode("utf-8"))
        await writer.drain()
        writer.close()

    srv, cfac = await _start_socket_server(_wrong_sha_handler)
    try:
        res_bad = await scan_attachment_once(
            mock_db, att_bad_resp["id"], scanner_client=UnixSocketScannerClient(connection_factory=cfac)
        )
    finally:
        srv.close()
        await srv.wait_closed()

    assert res_bad["scan_status"] == "failed"
    assert res_bad["scan_reason_code"] == "SCANNER_SHA256_MISMATCH"
    assert safe_attachment_path(get_attachment_dirs().quarantine, att_bad_resp["id"]).exists()
    assert not safe_attachment_path(get_attachment_dirs().blocked, att_bad_resp["id"]).exists()
    assert not safe_attachment_path(get_attachment_dirs().clean, att_bad_resp["id"]).exists()

    # 4. Worker PermissionError -> fail-closed error, quarantine preserved
    att_perm = str(uuid.uuid4())
    (cfg.quarantine_dir / att_perm).write_bytes(orig)

    def _deny_chown(_p, _u, _g):
        raise PermissionError("Operation not permitted")

    res_perm = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_perm, orig_sha, len(orig)),
        chown_fn=_deny_chown,
    )
    assert res_perm["verdict"] == "error"
    assert res_perm["retryable"] is True
    assert res_perm["reason_code"] == "WORKER_PERMISSION_ERROR"
    assert (cfg.quarantine_dir / att_perm).exists()


# =====================================================================
# 4. CROSS-PROCESS CONCURRENCY & RESEND WEBHOOK / UPLOAD IDEMPOTENCY
# =====================================================================

def test_cross_process_concurrent_worker_execution_is_serialized_and_idempotent(tmp_path):
    cfg = _worker_cfg(tmp_path)
    content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRmultiprocess"
    att_id = str(uuid.uuid4())
    (cfg.quarantine_dir / att_id).write_bytes(content)
    sha = hashlib.sha256(content).hexdigest()

    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    p1 = ctx.Process(
        target=_mp_worker_entry,
        args=(str(cfg.storage_root), att_id, str(uuid.uuid4()), sha, len(content), q),
    )
    p2 = ctx.Process(
        target=_mp_worker_entry,
        args=(str(cfg.storage_root), att_id, str(uuid.uuid4()), sha, len(content), q),
    )
    p1.start()
    p2.start()
    p1.join(timeout=15)
    p2.join(timeout=15)
    assert p1.exitcode == 0
    assert p2.exitcode == 0

    results = [q.get(timeout=5), q.get(timeout=5)]
    assert all(r["verdict"] == "clean" for r in results)
    assert (cfg.clean_dir / att_id).exists()
    assert not (cfg.quarantine_dir / att_id).exists()
    receipt = read_verified_receipt(cfg, attachment_id=att_id)
    assert receipt is not None and receipt["verdict"] == "clean"


@pytest.mark.asyncio
async def test_upload_idempotency_and_resend_webhook_end_to_end_via_real_worker(mock_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "support.inbound@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)

    cfg = _worker_cfg(tmp_path)
    admin_user = User(
        id="admin_sec_1",
        clerk_user_id="clerk_admin_sec_1",
        email="admin@ametheus.gg",
        username="SecArbiter",
        role="SUPER_ADMIN",
    )
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[require_organizer] = lambda: admin_user
    app.dependency_overrides[get_current_user_optional] = lambda: admin_user
    await mock_db.users.insert_one(admin_user.to_mongo())

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRresend_end_to_end"

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Web upload with Idempotency-Key deduplication
            up1 = await ac.post(
                "/api/v1/support/attachments",
                files={"file": ("client.png", png_bytes, "image/png")},
                headers={"Idempotency-Key": "req-upload-001"},
            )
            up2 = await ac.post(
                "/api/v1/support/attachments",
                files={"file": ("client.png", png_bytes, "image/png")},
                headers={"Idempotency-Key": "req-upload-001"},
            )
            assert up1.status_code == 201 and up2.status_code == 201
            assert up1.json()["id"] == up2.json()["id"]

            # 2. Resend webhook ingestion + duplicate svix-id / message_id protection
            webhook_payload = {
                "type": "email.received",
                "data": {
                    "email_id": "re_email_e2e",
                    "from": "Player <player99@example.com>",
                    "to": ["support.inbound@ametheus.games"],
                    "subject": "Screenshot proof",
                    "text": "Please review attached screenshot.",
                    "message_id": "<unique-msg-e2e@mail.example.com>",
                    "attachments": [
                        {
                            "id": "re_att_e2e",
                            "filename": "proof.png",
                            "content_type": "image/png",
                            "size": len(png_bytes),
                            "content": base64.b64encode(png_bytes).decode("utf-8"),
                        }
                    ],
                },
            }
            r1 = await ac.post(
                "/api/v1/webhooks/resend/inbound",
                json=webhook_payload,
                headers={"svix-id": "svix_evt_e2e_1"},
            )
            assert r1.status_code == 200
            tid = r1.json()["ticket_id"]

            r_dup = await ac.post(
                "/api/v1/webhooks/resend/inbound",
                json=webhook_payload,
                headers={"svix-id": "svix_evt_e2e_2"},
            )
            assert r_dup.status_code == 200
            assert r_dup.json()["status"] == "duplicate"

            det_resp = await ac.get(f"/api/v1/support/tickets/{tid}")
            aid = det_resp.json()["messages"][0]["attachments"][0]["id"]
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 409

            # 3. End-to-end scan through real worker socket handler -> download gate opens cleanly
            server, conn_factory = await _start_socket_server(
                lambda r, w: handle_socket_client(r, w, config=cfg, scan_runner=_clean_runner)
            )
            try:
                scanned = await scan_attachment_once(
                    mock_db, aid, scanner_client=UnixSocketScannerClient(connection_factory=conn_factory)
                )
                assert scanned["scan_status"] == "clean"
            finally:
                server.close()
                await server.wait_closed()

            dl_ok = await ac.get(f"/api/v1/support/attachments/{aid}")
            assert dl_ok.status_code == 200
            assert dl_ok.content == png_bytes
            assert dl_ok.headers["content-type"] == "image/png"
            assert dl_ok.headers["x-content-type-options"] == "nosniff"
            assert dl_ok.headers["content-security-policy"] == "sandbox"
            assert dl_ok.headers["cache-control"] == "private, no-store"
            assert "inline" in dl_ok.headers["content-disposition"]

            # 4. State gates, permission check & traversal protections
            assert (await ac.get("/api/v1/support/attachments/../../etc/passwd")).status_code == 404
            with patch(
                "app.api.v1.endpoints.support.compute_file_sha256_and_size",
                side_effect=PermissionError("Permission denied on clean/"),
            ):
                assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 403
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "scanning"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 409
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "blocked"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 403
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "failed"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_orchestrator_downtime_malformed_json_lease_recovery_and_clean_read_permission_error(
    mock_db, tmp_path, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "ATTACHMENT_SCAN_RETRY_BASE_SECONDS", 0)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRleaseandperm"

    # 1. Socket unavailable -> retry backoff -> failed after exhaustion, quarantine preserved
    att_down = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="down.png"
    )

    async def _refused(_p):
        raise ConnectionRefusedError("scanner down")

    down_client = UnixSocketScannerClient(connection_factory=_refused)
    await scan_attachment_once(mock_db, att_down["id"], scanner_client=down_client)
    doc1 = await mock_db.support_attachments.find_one({"_id": att_down["id"]})
    assert doc1["scan_status"] == "pending_scan" and doc1["attempt_count"] == 1
    await mock_db.support_attachments.update_one({"_id": att_down["id"]}, {"$set": {"next_retry_at": "2020-01-01T00:00:00+00:00"}})
    await run_orchestrator_cycle(mock_db, scanner_client=down_client)
    doc2 = await mock_db.support_attachments.find_one({"_id": att_down["id"]})
    assert doc2["scan_status"] == "failed" and doc2["scan_reason_code"] == "SCANNER_UNAVAILABLE"
    assert safe_attachment_path(get_attachment_dirs().quarantine, att_down["id"]).exists()

    # 2. Malformed JSON fails closed (pending_scan on retry 1)
    att_mal = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="mal.png"
    )

    async def _mal_handler(reader, writer):
        await reader.readline()
        writer.write(b"{not-json\n")
        await writer.drain()
        writer.close()

    s_mal, f_mal = await _start_socket_server(_mal_handler)
    try:
        res_mal = await scan_attachment_once(
            mock_db, att_mal["id"], scanner_client=UnixSocketScannerClient(connection_factory=f_mal)
        )
        assert res_mal["scan_status"] == "pending_scan"
        assert res_mal["scan_reason_code"] == "SCANNER_MALFORMED_JSON"
    finally:
        s_mal.close()
        await s_mal.wait_closed()

    # 3. Concurrent DB claim protection & expired lease reclamation
    att_race = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="race.png"
    )
    c1, c2 = await asyncio.gather(
        claim_specific_attachment_for_scan(mock_db, att_race["id"]),
        claim_specific_attachment_for_scan(mock_db, att_race["id"]),
    )
    assert len([c for c in (c1, c2) if c is not None]) == 1
    assert await claim_next_pending_scan(mock_db) is None

    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    await mock_db.support_attachments.update_one({"_id": att_race["id"]}, {"$set": {"lease_expires_at": past_iso}})
    assert await reclaim_expired_scan_leases(mock_db) == 1
    reclaimed_doc = await mock_db.support_attachments.find_one({"_id": att_race["id"]})
    assert reclaimed_doc["scan_status"] == "pending_scan"
    assert reclaimed_doc["scan_reason_code"] == "SCAN_LEASE_RECLAIMED"

    # 4. Orchestrator PermissionError while reading promoted clean/{id} fails closed without touching clean/
    att_perm_clean = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="perm_clean.png"
    )
    cfg = _worker_cfg(tmp_path)

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    s_perm, f_perm = await _start_socket_server(
        lambda r, w: handle_socket_client(r, w, config=cfg, scan_runner=_clean_runner)
    )
    try:
        with patch(
            "app.services.attachment_scan_orchestrator.compute_file_sha256_and_size",
            side_effect=PermissionError("Permission denied reading clean file"),
        ):
            res_p = await scan_attachment_once(
                mock_db, att_perm_clean["id"], scanner_client=UnixSocketScannerClient(connection_factory=f_perm)
            )
        assert res_p["scan_status"] == "pending_scan"
        assert res_p["scan_reason_code"] == "CLEAN_ARTIFACT_PERMISSION_DENIED"
        assert (cfg.clean_dir / att_perm_clean["id"]).exists()
    finally:
        s_perm.close()
        await s_perm.wait_closed()

