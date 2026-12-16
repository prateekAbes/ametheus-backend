import ast
import asyncio
import base64
import errno
import hashlib
import hmac
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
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
    recover_worker_state,
    serve_unix_socket,
    validate_pinned_image_ref,
)

PINNED_TEST_IMAGE = "clamav/clamav@sha256:" + ("a" * 64)


# Picklable module-level worker helper for cross-process concurrency test (Windows spawn-safe)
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

    raw_zip_header = tmp_path / "bundle.zip"
    raw_zip_header.write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00malformed_body_not_decompressed_on_host")
    res_zip = validate_attachment_file(str(raw_zip_header), "bundle.zip")
    assert res_zip.passed is True
    assert res_zip.detected_mime == "application/zip"

    backend_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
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
    assert list(dirs.quarantine.iterdir()) == []
    assert not dirs.tmp.exists()
    assert not dirs.blocked.exists()
    assert not dirs.clean.exists()


# =====================================================================
# 2. PROTOCOL v2.0 CLAMAV 1.5.5 FLAGS, PINNING & SOCKET SECURITY TESTS
# =====================================================================

def test_pinned_image_validation_and_exact_v2_docker_cli_args(tmp_path):
    assert validate_pinned_image_ref("clamav/clamav:1.5_base-debian13-slim") is not None
    assert validate_pinned_image_ref("clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST") is not None
    assert validate_pinned_image_ref("clamav/clamav@sha256:xyz") is not None
    assert validate_pinned_image_ref(PINNED_TEST_IMAGE) is None

    cfg = _worker_cfg(tmp_path)
    req_id = str(uuid.uuid4())
    payload_path = cfg.staging_dir / req_id / "payload"
    args = build_clamscan_docker_args(cfg, payload_host_path=payload_path, request_id=req_id)

    assert args[:6] == ["docker", "run", "--rm", "--pull=never", "--name", f"ametheus-scan-{req_id}"]
    assert args[args.index("--entrypoint") + 1] == "clamscan"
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
    for required_flag in (
        "--database=/var/lib/clamav",
        "--tempdir=/tmp",
        "--scan-archive=yes",
        "--alert-exceeds-max=yes",
        "--alert-encrypted=yes",
        "--alert-broken=yes",
        "--follow-file-symlinks=0",
        "--follow-dir-symlinks=0",
        f"--max-filesize={cfg.max_size_bytes}",
        f"--max-scansize={cfg.archive_max_scansize}",
        f"--max-files={cfg.archive_max_files}",
        f"--max-recursion={cfg.archive_max_recursion}",
        f"--max-scantime={cfg.max_scantime_ms}",
        "--no-summary",
        "--stdout",
    ):
        assert required_flag in clam_flags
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

    trav = dict(valid, attachment_id="../../etc/passwd")
    with pytest.raises(worker_mod.ProtocolValidationError) as exc_trav:
        parse_worker_request(json.dumps(trav).encode("utf-8"), max_size_bytes=4096)
    assert exc_trav.value.reason_code == "PROTOCOL_INVALID_UUID"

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
    assert not (cfg.staging_dir / req_id).exists()
    assert not (cfg.clean_dir / att_id).exists()


@pytest.mark.asyncio
async def test_worker_exit_codes_0_1_2_and_archive_alerts(tmp_path):
    cfg = _worker_cfg(tmp_path)
    payload_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRexitcodes"
    sha = hashlib.sha256(payload_bytes).hexdigest()

    # Exit 0 -> clean/ + durable receipt (scanner_image_digest) + quarantine removed
    att0 = str(uuid.uuid4())
    (cfg.quarantine_dir / att0).write_bytes(payload_bytes)
    saw_payload_before_clean = []

    async def _run_clean(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        # Protocol v2.0 Task 1.1: clean/ must NOT contain the file while ClamAV is scanning staging/
        saw_payload_before_clean.append(not (cfg.clean_dir / att0).exists() and payload_host_path.exists())
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    r0 = await process_scan_request(cfg, ScanRequest(1, str(uuid.uuid4()), att0, sha, len(payload_bytes)), scan_runner=_run_clean)
    assert saw_payload_before_clean == [True]
    assert r0["verdict"] == "clean" and r0["scanner_image_digest"] == PINNED_TEST_IMAGE
    assert (cfg.clean_dir / att0).exists() and not (cfg.quarantine_dir / att0).exists()

    # Exit 1 variants: encrypted archive, broken archive, limit exceeded -> blocked/
    for idx, (stdout_line, expected_reason) in enumerate([
        ("/scan/payload: Heuristics.Encrypted.Zip FOUND\n", "ENCRYPTED_ARCHIVE_BLOCKED"),
        ("/scan/payload: Heuristics.Broken.Executable FOUND\n", "ARCHIVE_BROKEN_BLOCKED"),
        ("/scan/payload: Heuristics.Limits.Exceeded FOUND\n", "ARCHIVE_LIMIT_EXCEEDED"),
        ("/scan/payload: Win.Test.EICAR_HDB-1 FOUND\n", "MALWARE_DETECTED"),
    ]):
        att_b = str(uuid.uuid4())
        b_bytes = payload_bytes + bytes([idx])
        (cfg.quarantine_dir / att_b).write_bytes(b_bytes)

        async def _run_alert(_c, *, payload_host_path: Path, request_id: str, line=stdout_line) -> ContainerRunResult:
            return ContainerRunResult(exit_code=1, stdout=line, stderr="")

        rb = await process_scan_request(
            cfg,
            ScanRequest(1, str(uuid.uuid4()), att_b, hashlib.sha256(b_bytes).hexdigest(), len(b_bytes)),
            scan_runner=_run_alert,
        )
        assert rb["verdict"] == "blocked" and rb["retryable"] is False
        assert rb["reason_code"] == expected_reason
        assert (cfg.blocked_dir / att_b).exists() and not (cfg.clean_dir / att_b).exists()
        assert not (cfg.quarantine_dir / att_b).exists()

    # Exit 2 -> fail-closed error, quarantine preserved intact
    att2 = str(uuid.uuid4())
    (cfg.quarantine_dir / att2).write_bytes(payload_bytes)

    async def _run_err(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=2, stdout="", stderr="database load error")

    r2 = await process_scan_request(cfg, ScanRequest(1, str(uuid.uuid4()), att2, sha, len(payload_bytes)), scan_runner=_run_err)
    assert r2["verdict"] == "error" and r2["retryable"] is True
    assert (cfg.quarantine_dir / att2).exists()
    assert not (cfg.clean_dir / att2).exists()


# =====================================================================
# 3. CRASH RECOVERY, TOCTOU INODE/SYMLINK PROTECTION & HASH SEMANTICS
# =====================================================================

@pytest.mark.asyncio
async def test_worker_crash_recovery_startup_audit_and_replay(tmp_path):
    cfg = _worker_cfg(tmp_path)
    content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRcrashrecovery"
    sha = hashlib.sha256(content).hexdigest()
    size = len(content)

    # 1. Startup/on-demand recovery quarantines orphaned staging, .tmp files, AND unreceipted clean/ files
    orphan_stage = cfg.staging_dir / str(uuid.uuid4())
    orphan_stage.mkdir(parents=True, exist_ok=True)
    (orphan_stage / "payload").write_bytes(b"stale")
    (cfg.clean_dir / f".tmp.{uuid.uuid4()}").write_bytes(b"halfpromoted")
    rogue_id = str(uuid.uuid4())
    (cfg.clean_dir / rogue_id).write_bytes(b"injected_without_receipt")

    stats = recover_worker_state(cfg)
    assert stats["cleaned_staging"] >= 1
    assert stats["cleaned_clean_tmps"] >= 1
    assert stats["quarantined_unverified"] == 1
    assert not (cfg.clean_dir / rogue_id).exists()
    assert (cfg.blocked_dir / f"unverified_{rogue_id}").exists()

    # 2. Crash AFTER clean/{id} write, BEFORE receipt write (with intact quarantine/{id}):
    # Unverified clean/{id} is moved to blocked/unverified_{id}, then fresh scan succeeds from quarantine/{id}!
    att_a = str(uuid.uuid4())
    (cfg.clean_dir / att_a).write_bytes(content)
    (cfg.quarantine_dir / att_a).write_bytes(content)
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
    assert len(scan_calls) == 1
    assert (cfg.blocked_dir / f"unverified_{att_a}").exists()
    assert (cfg.clean_dir / att_a).exists()
    assert not (cfg.quarantine_dir / att_a).exists()
    receipt_a = read_verified_receipt(cfg, attachment_id=att_a)
    assert receipt_a is not None and receipt_a["verdict"] == "clean" and receipt_a["sha256"] == sha

    # 3. Crash AFTER receipt write, BEFORE quarantine unlink -> zero Docker re-scans, cleans quarantine
    (cfg.quarantine_dir / att_a).write_bytes(content)
    scan_calls.clear()
    res_b = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_a, sha, size),
        scan_runner=_clean_runner,
    )
    assert res_b["verdict"] == "clean"
    assert scan_calls == []
    assert not (cfg.quarantine_dir / att_a).exists()

    # 4. Crash AFTER blocked/{id} write, BEFORE receipt -> creates recovery receipt idempotently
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
async def test_toctou_inode_swap_and_o_nofollow_symlink_rejection(tmp_path):
    cfg = _worker_cfg(tmp_path)
    orig = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtoctouinodetest"
    orig_sha = hashlib.sha256(orig).hexdigest()
    att_swap = str(uuid.uuid4())
    q_path = cfg.quarantine_dir / att_swap
    q_path.write_bytes(orig)

    # Swap quarantine file mid-scan with different content + different inode (unlink + recreate on disk)
    async def _swap_mid_scan(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        q_path.unlink()
        (cfg.quarantine_dir / att_swap).write_bytes(b"SWAPPED_NEW_CONTENT_DIFFERENT_INODE")
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    # On filesystems that might reuse inode immediately after unlink, force simulated inode mismatch cleanly if same
    orig_stat_fn = worker_mod._stat_no_follow
    seen_q_open = {"ino": None}

    def _detect_or_swap_ino(dir_path: Path, name: str, *, dir_fd=None):
        st = orig_stat_fn(dir_path, name, dir_fd=dir_fd)
        if dir_path == cfg.quarantine_dir and name == att_swap:
            if seen_q_open["ino"] is None:
                seen_q_open["ino"] = (st.st_dev, st.st_ino)
            elif (st.st_dev, st.st_ino) == seen_q_open["ino"]:
                # Synthesize distinct st_ino in case test filesystem recycled identical inode slot
                fake_st = os.stat_result((
                    st.st_mode,
                    st.st_ino + 999999,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                ))
                return fake_st
        return st

    with patch.object(worker_mod, "_open_regular_file_ro", wraps=worker_mod._open_regular_file_ro):
        with patch.object(worker_mod, "_stat_no_follow", side_effect=_detect_or_swap_ino):
            # Capture opened q_st inode via fstat wrapper
            orig_open_ro = worker_mod._open_regular_file_ro

            def _capture_q(dp, nm, *, dir_fd=None):
                fd, st = orig_open_ro(dp, nm, dir_fd=dir_fd)
                if dp == cfg.quarantine_dir and nm == att_swap:
                    seen_q_open["ino"] = (int(st.st_dev), int(st.st_ino))
                return fd, st

            with patch.object(worker_mod, "_open_regular_file_ro", side_effect=_capture_q):
                res_swap = await process_scan_request(
                    cfg,
                    ScanRequest(1, str(uuid.uuid4()), att_swap, orig_sha, len(orig)),
                    scan_runner=_swap_mid_scan,
                )

    assert res_swap["verdict"] == "error"
    assert res_swap["reason_code"] == "QUARANTINE_INODE_MISMATCH"
    # Swapped file MUST NOT be unlinked
    assert q_path.exists()
    assert q_path.read_bytes() == b"SWAPPED_NEW_CONTENT_DIFFERENT_INODE"

    # Symlink rejection (ELOOP on O_NOFOLLOW)
    att_sym = str(uuid.uuid4())
    with patch.object(
        worker_mod,
        "_open_regular_file_ro",
        side_effect=OSError(errno.ELOOP, "Too many levels of symbolic links"),
    ):
        res_sym = await process_scan_request(
            cfg,
            ScanRequest(1, str(uuid.uuid4()), att_sym, orig_sha, len(orig)),
        )
    assert res_sym["verdict"] == "error"
    assert res_sym["reason_code"] == "QUARANTINE_SYMLINK_REJECTED"


@pytest.mark.asyncio
async def test_crash_between_quarantine_unlink_and_mongo_update_recovers_via_orchestrator(mock_db, tmp_path):
    cfg = _worker_cfg(tmp_path)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRpostcrashmongo"

    att_doc = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="recover.png"
    )
    aid = att_doc["id"]

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    worker_res = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), aid, att_doc["sha256"], att_doc["size_bytes"]),
        scan_runner=_clean_runner,
    )
    assert worker_res["verdict"] == "clean"
    assert (cfg.clean_dir / aid).exists()
    assert not (cfg.quarantine_dir / aid).exists()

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
    assert updated["scanner_image_digest"] == PINNED_TEST_IMAGE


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

    # 2. Malformed/mismatched scanner socket responses -> fail-closed AND quarantine/{id} PRESERVED!
    for bad_label, resp_override in [
        ("SCANNER_SHA256_MISMATCH", {"verified_sha256": "0" * 64}),
        ("SCANNER_MISSING_IMAGE_DIGEST", {"scanner_image_digest": ""}),
    ]:
        att_bad_resp = await ingest_attachment_bytes_to_quarantine(
            mock_db, raw_bytes_or_chunks=orig, original_filename=f"{bad_label}.png"
        )

        async def _bad_handler(reader, writer, overrides=resp_override):
            req = json.loads((await reader.readline()).decode("utf-8"))
            resp = {
                "protocol_version": 1,
                "request_id": req["request_id"],
                "attachment_id": req["attachment_id"],
                "verdict": "clean",
                "verified_sha256": req["expected_sha256"],
                "verified_size_bytes": req["expected_size_bytes"],
                "scanner_image_digest": PINNED_TEST_IMAGE,
                **overrides,
            }
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
            writer.close()

        srv, cfac = await _start_socket_server(_bad_handler)
        try:
            res_bad = await scan_attachment_once(
                mock_db, att_bad_resp["id"], scanner_client=UnixSocketScannerClient(connection_factory=cfac)
            )
        finally:
            srv.close()
            await srv.wait_closed()

        assert res_bad["scan_status"] == "failed"
        assert res_bad["scan_reason_code"] == bad_label
        assert safe_attachment_path(get_attachment_dirs().quarantine, att_bad_resp["id"]).exists()
        assert not safe_attachment_path(get_attachment_dirs().blocked, att_bad_resp["id"]).exists()
        assert not safe_attachment_path(get_attachment_dirs().clean, att_bad_resp["id"]).exists()

    # 3. Worker PermissionError -> fail-closed error, quarantine preserved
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
# 4. CROSS-PROCESS CONCURRENCY & RESEND WEBHOOK / ATTACHMENT DOWNLOADS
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
async def test_upload_idempotency_and_resend_webhook_and_attachment_only_download(mock_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "support.inbound@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    test_secret_raw = hashlib.sha256(b"ametheus-test-svix-signing-key-v1").digest()
    test_webhook_secret = "whsec_" + base64.b64encode(test_secret_raw).decode("utf-8")
    monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", test_webhook_secret)

    def _signed_svix_headers(svix_id: str, raw_body: bytes) -> dict:
        ts = str(int(time.time()))
        to_sign = f"{svix_id}.{ts}.".encode("utf-8") + raw_body
        sig = base64.b64encode(
            hmac.new(test_secret_raw, to_sign, hashlib.sha256).digest()
        ).decode("utf-8")
        return {
            "content-type": "application/json",
            "svix-id": svix_id,
            "svix-timestamp": ts,
            "svix-signature": f"v1,{sig}",
        }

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
            raw_webhook_body = json.dumps(webhook_payload, separators=(",", ":")).encode("utf-8")
            hdrs_evt1 = _signed_svix_headers("svix_evt_e2e_1", raw_webhook_body)
            hdrs_evt2 = _signed_svix_headers("svix_evt_e2e_2", raw_webhook_body)
            assert hdrs_evt1["svix-signature"] != hdrs_evt2["svix-signature"]

            r1 = await ac.post(
                "/api/v1/webhooks/resend/inbound",
                content=raw_webhook_body,
                headers=hdrs_evt1,
            )
            assert r1.status_code == 200
            tid = r1.json()["ticket_id"]

            r_dup = await ac.post(
                "/api/v1/webhooks/resend/inbound",
                content=raw_webhook_body,
                headers=hdrs_evt2,
            )
            assert r_dup.status_code == 200
            assert r_dup.json()["status"] == "duplicate"

            det_resp = await ac.get(f"/api/v1/support/tickets/{tid}")
            aid = det_resp.json()["messages"][0]["attachments"][0]["id"]
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 409

            # 3. End-to-end scan through real worker socket handler -> download gate opens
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
            # Protocol v2.0 Task 1.4 & 2.4: STRICTLY attachment-only (inline is forbidden)
            assert dl_ok.headers["content-disposition"] == 'attachment; filename="proof.png"'

            # 4. State gates, unauthorized/unauthenticated rejection, permission check & traversal protections
            assert (await ac.get("/api/v1/support/attachments/../../etc/passwd")).status_code == 404

            # Unauthorized other player -> 403
            other_player = User(
                id="player_other_sec",
                clerk_user_id="clerk_other_sec",
                email="other99@example.com",
                username="OtherPlayer",
                role="PLAYER",
            )
            app.dependency_overrides[get_current_user] = lambda: other_player
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 403

            # Unauthenticated request -> 401/403
            app.dependency_overrides.pop(get_current_user, None)
            unauth_resp = await ac.get(f"/api/v1/support/attachments/{aid}")
            assert unauth_resp.status_code in (401, 403)
            app.dependency_overrides[get_current_user] = lambda: admin_user

            # Terminal state immutability: clean/blocked records cannot be re-claimed by worker
            assert await claim_specific_attachment_for_scan(mock_db, aid) is None

            with patch(
                "app.api.v1.endpoints.support.open_verified_regular_file",
                side_effect=PermissionError("Permission denied on clean/"),
            ):
                assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 403
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "scanning"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 409
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "blocked"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 403
            assert await claim_specific_attachment_for_scan(mock_db, aid) is None
            await mock_db.support_attachments.update_one({"_id": aid}, {"$set": {"scan_status": "failed"}})
            assert (await ac.get(f"/api/v1/support/attachments/{aid}")).status_code == 422
            assert await claim_specific_attachment_for_scan(mock_db, aid) is None
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_orchestrator_downtime_malformed_json_lease_recovery_and_clean_read_permission_error(
    mock_db, tmp_path, monkeypatch
):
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


@pytest.mark.asyncio
async def test_acceptance_ast_isolation_macro_fifo_size_corrupt_receipt_and_resend_streaming(
    mock_db, tmp_path, monkeypatch
):
    # 1. Worker AST isolation check: ZERO imports from fastapi, starlette, motor, pymongo, bson, app.*
    worker_src = Path(worker_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(worker_src)
    forbidden_roots = {"fastapi", "starlette", "motor", "pymongo", "bson", "app"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_roots

    # 2. Macro-enabled Office (.docm/.xlsm with ZIP magic bytes) and script extensions are blocked
    macro_file = tmp_path / "invoice.docm"
    macro_file.write_bytes(b"PK\x03\x04\x14\x00\x00\x00macro_payload")
    res_macro = validate_attachment_file(str(macro_file), "invoice.docm")
    assert res_macro.passed is False and res_macro.reason_code == "BLOCKED_DISALLOWED_TYPE"

    # 3. FIFO / special file rejection in BOTH validator and worker
    regular = tmp_path / "pipe.txt"
    regular.write_bytes(b"data")
    with patch("app.services.attachment_validator.os.lstat") as mock_lstat:
        mock_lstat.return_value = type("St", (), {"st_mode": stat.S_IFIFO | 0o600, "st_size": 4})()
        res_fifo = validate_attachment_file(str(regular), "pipe.txt")
    assert res_fifo.passed is False and res_fifo.reason_code == "BLOCKED_SPECIAL_FILE"

    cfg = _worker_cfg(tmp_path)
    fifo_att = str(uuid.uuid4())
    with patch.object(worker_mod, "_open_regular_file_ro", side_effect=worker_mod.SpecialFileError("FIFO rejected")):
        res_w_fifo = await process_scan_request(
            cfg, ScanRequest(1, str(uuid.uuid4()), fifo_att, "c" * 64, 16)
        )
    assert res_w_fifo["verdict"] == "error"
    assert res_w_fifo["retryable"] is False
    assert res_w_fifo["reason_code"] == "QUARANTINE_SPECIAL_FILE_REJECTED"

    # 4. Worker quarantine size mismatch + blocked/.tmp cleanup + corrupt receipt recovery + abandoned locks
    orig = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRsizemismatch"
    att_sz = str(uuid.uuid4())
    (cfg.quarantine_dir / att_sz).write_bytes(orig)
    res_sz = await process_scan_request(
        cfg,
        ScanRequest(1, str(uuid.uuid4()), att_sz, hashlib.sha256(orig).hexdigest(), len(orig) + 10),
    )
    assert res_sz["verdict"] == "blocked" and res_sz["reason_code"] == "QUARANTINE_INTEGRITY_MISMATCH"

    # Corrupt receipt & blocked/.tmp & abandoned .lock cleanup
    corrupt_clean_id = str(uuid.uuid4())
    (cfg.clean_dir / corrupt_clean_id).write_bytes(b"unverified_clean_bytes")
    (cfg.receipts_dir / f"{corrupt_clean_id}.json").write_text("{corrupt-json", encoding="utf-8")
    (cfg.blocked_dir / f".tmp.{uuid.uuid4()}").write_bytes(b"interrupted_blocked_tmp")
    stale_lock = cfg.locks_dir / f"{uuid.uuid4()}.lock"
    stale_lock.write_bytes(b"")
    rec_stats = recover_worker_state(cfg, cleanup_abandoned_locks=True)
    assert rec_stats["cleaned_blocked_tmps"] >= 1
    assert rec_stats["cleaned_locks"] == 0
    assert stale_lock.exists()  # Persistent lock inodes are never unlinked
    assert rec_stats["quarantined_unverified"] == 1
    assert not (cfg.clean_dir / corrupt_clean_id).exists()
    assert (cfg.blocked_dir / f"unverified_{corrupt_clean_id}").exists()

    # 5. Protocol/Identity/Size mismatch in socket responses preserve quarantine intact
    for err_code, override in [
        ("SCANNER_PROTOCOL_MISMATCH", {"protocol_version": 2}),
        ("SCANNER_IDENTITY_MISMATCH", {"request_id": str(uuid.uuid4())}),
        ("SCANNER_SIZE_MISMATCH", {"verified_size_bytes": 999999}),
    ]:
        att_e = await ingest_attachment_bytes_to_quarantine(
            mock_db, raw_bytes_or_chunks=orig, original_filename=f"{err_code}.png"
        )

        async def _bad_sock(reader, writer, ov=override):
            req = json.loads((await reader.readline()).decode("utf-8"))
            resp = {
                "protocol_version": 1,
                "request_id": req["request_id"],
                "attachment_id": req["attachment_id"],
                "verdict": "clean",
                "verified_sha256": req["expected_sha256"],
                "verified_size_bytes": req["expected_size_bytes"],
                "scanner_image_digest": PINNED_TEST_IMAGE,
                **ov,
            }
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
            writer.close()

        srv, cfac = await _start_socket_server(_bad_sock)
        try:
            r_err = await scan_attachment_once(
                mock_db, att_e["id"], scanner_client=UnixSocketScannerClient(connection_factory=cfac)
            )
            assert r_err["scan_status"] == "failed" and r_err["scan_reason_code"] == err_code
            assert safe_attachment_path(get_attachment_dirs().quarantine, att_e["id"]).exists()
        finally:
            srv.close()
            await srv.wait_closed()

    # 6. Resend Receiving API streaming fetch + byte-cap enforcement
    monkeypatch.setattr(settings, "ATTACHMENT_MAX_SIZE_BYTES", 32)
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key_streaming")
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "support.inbound@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    test_secret_raw = hashlib.sha256(b"ametheus-test-svix-signing-key-v1").digest()
    test_webhook_secret = "whsec_" + base64.b64encode(test_secret_raw).decode("utf-8")
    monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", test_webhook_secret)

    def _signed_svix_headers(svix_id: str, raw_body: bytes) -> dict:
        ts = str(int(time.time()))
        to_sign = f"{svix_id}.{ts}.".encode("utf-8") + raw_body
        sig = base64.b64encode(
            hmac.new(test_secret_raw, to_sign, hashlib.sha256).digest()
        ).decode("utf-8")
        return {
            "content-type": "application/json",
            "svix-id": svix_id,
            "svix-timestamp": ts,
            "svix-signature": f"v1,{sig}",
        }

    class _StreamCtx:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_bytes(self, _chunk_size):
            yield b"\x89PNG\r\n\x1a\n"
            yield b"X" * 100

    class _FakeHttpxClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, **_kw):
            if url.endswith("/attachments/att_stream_1"):
                return type("R", (), {"status_code": 200, "json": lambda self: {"download_url": "https://cdn.resend.test/blob"}})()
            return type("R", (), {"status_code": 404})()

        def stream(self, _method, _url):
            return _StreamCtx()

    from app.services.resend_inbound_service import process_resend_inbound_email

    with patch("httpx.AsyncClient", _FakeHttpxClient):
        res_inbound = await process_resend_inbound_email(
            mock_db,
            {
                "email_id": "re_stream_cap_1",
                "from": "Player <stream@example.com>",
                "to": ["support.inbound@ametheus.games"],
                "subject": "Oversized Resend Attachment",
                "text": "See attachment",
                "message_id": "<stream-cap-001@example.com>",
                "attachments": [
                    {
                        "id": "att_stream_1",
                        "filename": "big.png",
                        "content_type": "image/png",
                        "size": 108,
                    }
                ],
            },
        )
    assert res_inbound["status"] == "ticket_created"
    stream_att = await mock_db.support_attachments.find_one({"resend_attachment_id": "att_stream_1"})
    assert stream_att["scan_status"] == "blocked"
    assert stream_att["scan_reason_code"] == "BLOCKED_MAX_SIZE_EXCEEDED"


# =====================================================================
# 5. LINUX-ONLY REAL AF_UNIX SOCKET & POSIX KERNEL ENFORCEMENT SUITE
# =====================================================================

@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux AF_UNIX, fcntl.flock, and O_NOFOLLOW")
@pytest.mark.asyncio
async def test_linux_real_af_unix_socket_end_to_end_and_symlink_enforcement(mock_db, tmp_path):
    """Runs automatically when executed on Ubuntu Linux VPS after git pull."""
    cfg = _worker_cfg(tmp_path)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRlinuxafunix"

    att_doc = await ingest_attachment_bytes_to_quarantine(
        mock_db, raw_bytes_or_chunks=png_bytes, original_filename="linux_proof.png"
    )

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    server_task = asyncio.create_task(serve_unix_socket(cfg, scan_runner=_clean_runner))
    for _ in range(50):
        if cfg.socket_path.exists():
            break
        await asyncio.sleep(0.05)

    try:
        assert cfg.socket_path.exists()
        st_sock = os.lstat(str(cfg.socket_path))
        assert stat.S_ISSOCK(st_sock.st_mode)
        assert (st_sock.st_mode & 0o777) == 0o660

        # Uses real asyncio.open_unix_connection over AF_UNIX (no TCP connection_factory)
        client = UnixSocketScannerClient(socket_path=str(cfg.socket_path))
        scanned = await scan_attachment_once(mock_db, att_doc["id"], scanner_client=client)
        assert scanned is not None
        assert scanned["scan_status"] == "clean"
        assert scanned["scanner_image_digest"] == PINNED_TEST_IMAGE
        assert (cfg.clean_dir / att_doc["id"]).exists()
        assert not (cfg.quarantine_dir / att_doc["id"]).exists()

        # Verify real kernel O_NOFOLLOW symlink rejection on Linux
        att_link = str(uuid.uuid4())
        target = tmp_path / "outside.txt"
        target.write_bytes(b"secret")
        os.symlink(str(target), str(cfg.quarantine_dir / att_link))
        res_sym = await process_scan_request(
            cfg,
            ScanRequest(1, str(uuid.uuid4()), att_link, hashlib.sha256(b"secret").hexdigest(), 6),
        )
        assert res_sym["verdict"] == "error"
        assert res_sym["reason_code"] == "QUARANTINE_SYMLINK_REJECTED"

        # Verify real Linux named FIFO special-file rejection without hanging
        att_fifo = str(uuid.uuid4())
        os.mkfifo(str(cfg.quarantine_dir / att_fifo))
        res_fifo = await process_scan_request(
            cfg,
            ScanRequest(1, str(uuid.uuid4()), att_fifo, "a" * 64, 16),
        )
        assert res_fifo["verdict"] == "error"
        assert res_fifo["reason_code"] == "QUARANTINE_SPECIAL_FILE_REJECTED"
    finally:
        server_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await server_task


class _MockResponseWriter:
    def __init__(self, *, fail_at: str, exc_cls: type[BaseException]):
        self.fail_at = fail_at
        self.exc_cls = exc_cls
        self.closed = False
        self.waited_closed = False

    def write(self, _data: bytes) -> None:
        if self.fail_at == "write":
            raise self.exc_cls("simulated socket write failure")

    async def drain(self) -> None:
        if self.fail_at == "drain":
            raise self.exc_cls("simulated socket drain failure")

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.waited_closed = True


def _prepare_quarantined_request(cfg: WorkerConfig, payload_bytes: bytes) -> tuple[str, asyncio.StreamReader]:
    att_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    (cfg.quarantine_dir / att_id).write_bytes(payload_bytes)
    req_line = (
        json.dumps(
            {
                "protocol_version": 1,
                "request_id": req_id,
                "attachment_id": att_id,
                "expected_sha256": hashlib.sha256(payload_bytes).hexdigest(),
                "expected_size_bytes": len(payload_bytes),
            }
        )
        + "\n"
    ).encode("utf-8")
    reader = asyncio.StreamReader()
    reader.feed_data(req_line)
    reader.feed_eof()
    return att_id, reader


@pytest.mark.parametrize(
    "exc_cls,fail_at",
    [
        (ConnectionResetError, "drain"),
        (BrokenPipeError, "drain"),
        (BrokenPipeError, "write"),
        (ConnectionResetError, "write"),
    ],
)
@pytest.mark.asyncio
async def test_socket_handler_treats_client_disconnect_on_response_as_benign(
    tmp_path, caplog, exc_cls, fail_at
):
    cfg = _worker_cfg(tmp_path)
    att_id, reader = _prepare_quarantined_request(
        cfg, b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRdisconnect"
    )
    writer = _MockResponseWriter(fail_at=fail_at, exc_cls=exc_cls)

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    with caplog.at_level("INFO", logger=worker_mod.logger.name):
        await handle_socket_client(reader, writer, config=cfg, scan_runner=_clean_runner)

    assert writer.closed is True
    assert writer.waited_closed is True
    assert (cfg.clean_dir / att_id).exists()
    assert not (cfg.quarantine_dir / att_id).exists()
    assert any(
        r.levelname == "INFO" and "disconnected before response delivery completed" in r.getMessage()
        for r in caplog.records
    )
    assert not any(r.levelno >= 40 for r in caplog.records)


@pytest.mark.asyncio
async def test_socket_handler_propagates_unexpected_write_errors_and_preserves_cleanup(tmp_path):
    cfg = _worker_cfg(tmp_path)
    _att_id, reader = _prepare_quarantined_request(
        cfg, b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRunexpected"
    )
    writer = _MockResponseWriter(fail_at="drain", exc_cls=RuntimeError)

    async def _clean_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    with pytest.raises(RuntimeError, match="simulated socket drain failure"):
        await handle_socket_client(reader, writer, config=cfg, scan_runner=_clean_runner)

    assert writer.closed is True
    assert writer.waited_closed is True


@pytest.mark.asyncio
async def test_socket_server_recovers_cleanly_after_real_client_early_disconnect(tmp_path):
    cfg = _worker_cfg(tmp_path)
    first_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRearlyclose"
    second_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfollowupscan"
    first_id = str(uuid.uuid4())
    second_id = str(uuid.uuid4())
    (cfg.quarantine_dir / first_id).write_bytes(first_bytes)
    (cfg.quarantine_dir / second_id).write_bytes(second_bytes)

    handler_errors: list[BaseException] = []
    handler_done = asyncio.Event()
    scan_started = asyncio.Event()
    allow_scan_finish = asyncio.Event()

    async def _controlled_runner(_c, *, payload_host_path: Path, request_id: str) -> ContainerRunResult:
        if payload_host_path.read_bytes() == first_bytes:
            scan_started.set()
            await allow_scan_finish.wait()
        return ContainerRunResult(exit_code=0, stdout="", stderr="")

    async def _wrapped_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await handle_socket_client(reader, writer, config=cfg, scan_runner=_controlled_runner)
        except BaseException as exc:  # pragma: no cover - regression guard
            handler_errors.append(exc)
            raise
        finally:
            handler_done.set()

    server, conn_factory = await _start_socket_server(_wrapped_handler)
    try:
        # Client 1 sends a request and disconnects before response delivery
        _r1, w1 = await conn_factory(str(cfg.socket_path))
        req1 = {
            "protocol_version": 1,
            "request_id": str(uuid.uuid4()),
            "attachment_id": first_id,
            "expected_sha256": hashlib.sha256(first_bytes).hexdigest(),
            "expected_size_bytes": len(first_bytes),
        }
        w1.write((json.dumps(req1) + "\n").encode("utf-8"))
        await w1.drain()
        await asyncio.wait_for(scan_started.wait(), timeout=5.0)
        w1.transport.abort()

        allow_scan_finish.set()
        await asyncio.wait_for(handler_done.wait(), timeout=5.0)
        assert handler_errors == []

        # Client 2 connects after the disconnect and receives its scan response normally
        handler_done.clear()
        client = UnixSocketScannerClient(
            socket_path=str(cfg.socket_path),
            connection_factory=conn_factory,
        )
        verdict = await client.scan_attachment(
            attachment_id=second_id,
            expected_sha256=hashlib.sha256(second_bytes).hexdigest(),
            expected_size_bytes=len(second_bytes),
        )
        await asyncio.wait_for(handler_done.wait(), timeout=5.0)
        assert handler_errors == []
        assert verdict.verdict == "clean"
        assert (cfg.clean_dir / second_id).exists()
    finally:
        server.close()
        await server.wait_closed()
