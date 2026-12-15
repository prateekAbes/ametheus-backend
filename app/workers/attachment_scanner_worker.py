"""Standalone trusted host worker for isolated Ametheus attachment scanning.

Architecture:
    FastAPI (unprivileged systemd user `ubuntu`)
        -> restricted Unix domain socket (UUIDv4 + expected SHA-256/size only)
    Trusted Host Worker (standalone systemd process `root`)
        -> validates quarantine integrity, stages single read-only payload in `tmp/`
        -> invokes one-shot `docker run --entrypoint clamscan` on pinned `@sha256:` image
        -> independently verifies exit status & writes durable atomic receipt
        -> promotes `quarantine/{id}` into `clean/{id}` (`0640` root:ubuntu) or `blocked/{id}` (`0600` root:root)

Security Boundaries:
- Zero imports from FastAPI, Motor, MongoDB, Clerk, or application secrets.
- Zero host-side archive decompression (`zipfile`, `tarfile`, etc.). All archive inspection
  runs strictly inside the resource-limited, network-disabled `clamscan` container.
- Accepts ONLY the 5 documented v1 JSON fields over the socket; rejects arbitrary paths,
  commands, Docker options, or image names.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore

try:
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore

try:
    import grp  # type: ignore
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    grp = None  # type: ignore


logger = logging.getLogger("ametheus.attachment_scanner_worker")

PROTOCOL_VERSION = 1
MAX_REQUEST_LINE_BYTES = 16 * 1024
ALLOWED_REQUEST_KEYS = frozenset(
    {
        "protocol_version",
        "request_id",
        "attachment_id",
        "expected_sha256",
        "expected_size_bytes",
    }
)

_UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_PINNED_IMAGE_RE = re.compile(
    r"^[a-z0-9._-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)*(?::[a-zA-Z0-9._-]+)?@sha256:[a-f0-9]{64}$"
)

_PROCESS_LOCKS: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class WorkerConfig:
    """Environment-driven configuration for the standalone scanner worker."""

    storage_root: Path
    socket_path: Path
    socket_group: Optional[str] = "ubuntu"
    clean_group: Optional[str] = "ubuntu"
    clamav_image: str = "clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST"
    clamav_db_dir: Path = Path("/var/lib/ametheus-attachments/clamav-db")
    clamav_uid: int = 1002
    clamav_gid: int = 1002
    scanner_timeout_seconds: float = 90.0
    max_size_bytes: int = 10 * 1024 * 1024
    archive_max_scansize: int = 25 * 1024 * 1024
    archive_max_files: int = 100
    archive_max_recursion: int = 2
    cpus: str = "1.0"
    memory: str = "1536m"
    pids_limit: int = 64
    tmpfs_size: str = "64m"
    docker_bin: str = "docker"
    docker_remove_timeout_seconds: float = 5.0

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        storage_root = Path(
            os.getenv("ATTACHMENT_STORAGE_ROOT", "/var/lib/ametheus-attachments")
        )
        socket_path = Path(
            os.getenv(
                "ATTACHMENT_SCANNER_SOCKET_PATH",
                "/run/ametheus-scanner/scanner.sock",
            )
        )
        socket_group = os.getenv("ATTACHMENT_SOCKET_GROUP", "ubuntu").strip() or None
        clean_group = os.getenv("ATTACHMENT_CLEAN_GROUP", socket_group or "ubuntu").strip() or None
        clamav_db_dir = Path(
            os.getenv(
                "ATTACHMENT_CLAMAV_DB_DIR",
                str(storage_root / "clamav-db"),
            )
        )
        return cls(
            storage_root=storage_root,
            socket_path=socket_path,
            socket_group=socket_group,
            clean_group=clean_group,
            clamav_image=os.getenv(
                "ATTACHMENT_CLAMAV_IMAGE",
                "clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST",
            ).strip(),
            clamav_db_dir=clamav_db_dir,
            clamav_uid=int(os.getenv("ATTACHMENT_CLAMAV_UID", "1002")),
            clamav_gid=int(os.getenv("ATTACHMENT_CLAMAV_GID", "1002")),
            scanner_timeout_seconds=float(
                os.getenv("ATTACHMENT_SCANNER_TIMEOUT_SECONDS", "90.0")
            ),
            max_size_bytes=int(
                os.getenv("ATTACHMENT_MAX_SIZE_BYTES", str(10 * 1024 * 1024))
            ),
            archive_max_scansize=int(
                os.getenv(
                    "ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED_BYTES",
                    str(25 * 1024 * 1024),
                )
            ),
            archive_max_files=int(os.getenv("ATTACHMENT_MAX_ARCHIVE_ENTRIES", "100")),
            archive_max_recursion=int(os.getenv("ATTACHMENT_MAX_ARCHIVE_DEPTH", "2")),
            cpus=os.getenv("ATTACHMENT_SCANNER_CPUS", "1.0").strip(),
            memory=os.getenv("ATTACHMENT_SCANNER_MEMORY", "1536m").strip(),
            pids_limit=int(os.getenv("ATTACHMENT_SCANNER_PIDS_LIMIT", "64")),
            tmpfs_size=os.getenv("ATTACHMENT_SCANNER_TMPFS_SIZE", "64m").strip(),
            docker_bin=os.getenv("ATTACHMENT_DOCKER_BIN", "docker").strip(),
        )

    @property
    def quarantine_dir(self) -> Path:
        return self.storage_root / "quarantine"

    @property
    def clean_dir(self) -> Path:
        return self.storage_root / "clean"

    @property
    def blocked_dir(self) -> Path:
        return self.storage_root / "blocked"

    @property
    def tmp_dir(self) -> Path:
        return self.storage_root / "tmp"

    @property
    def receipts_dir(self) -> Path:
        return self.tmp_dir / "receipts"

    @property
    def locks_dir(self) -> Path:
        return self.tmp_dir / "locks"


@dataclass(frozen=True)
class ScanRequest:
    protocol_version: int
    request_id: str
    attachment_id: str
    expected_sha256: str
    expected_size_bytes: int


class ProtocolValidationError(Exception):
    """Raised when an incoming socket payload violates the strict v1 contract."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


def validate_pinned_image_ref(image_ref: str) -> Optional[str]:
    """Require immutable `@sha256:<64-hex>` image digest; reject mutable tags or placeholders."""
    normalized = (image_ref or "").strip()
    if not normalized:
        return "Scanner image configuration is empty."
    if "REPLACE_WITH" in normalized.upper():
        return "Scanner image digest placeholder has not been replaced."
    if not _PINNED_IMAGE_RE.match(normalized):
        return (
            "Scanner image MUST be pinned to an immutable @sha256:<64-hex> digest "
            f"(got {normalized!r})."
        )
    return None


def validate_uuid4_strict(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_UUID", f"{field_name} must be a UUIDv4 string."
        )
    normalized = value.strip().lower()
    if not _UUID4_RE.match(normalized):
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_UUID", f"{field_name} must be canonical UUIDv4."
        )
    try:
        parsed = uuid.UUID(normalized)
    except ValueError as exc:
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_UUID", f"{field_name} is malformed."
        ) from exc
    if parsed.version != 4 or str(parsed) != normalized:
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_UUID", f"{field_name} must be version-4 UUID."
        )
    return normalized


def parse_worker_request(raw_line: bytes, *, max_size_bytes: int) -> ScanRequest:
    """Strictly validate incoming newline-delimited v1 request JSON."""
    if not raw_line:
        raise ProtocolValidationError("PROTOCOL_EMPTY_REQUEST", "Empty request line.")
    if len(raw_line) > MAX_REQUEST_LINE_BYTES:
        raise ProtocolValidationError(
            "PROTOCOL_REQUEST_TOO_LARGE",
            f"Request exceeded {MAX_REQUEST_LINE_BYTES} bytes.",
        )

    try:
        payload = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_JSON", f"Malformed JSON payload: {exc}"
        ) from exc

    if not isinstance(payload, dict):
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_JSON", "Request payload must be a JSON object."
        )

    extra_keys = set(payload.keys()) - ALLOWED_REQUEST_KEYS
    if extra_keys:
        raise ProtocolValidationError(
            "PROTOCOL_UNEXPECTED_FIELDS",
            f"Unexpected request keys rejected: {sorted(extra_keys)}",
        )

    missing_keys = ALLOWED_REQUEST_KEYS - set(payload.keys())
    if missing_keys:
        raise ProtocolValidationError(
            "PROTOCOL_MISSING_FIELDS",
            f"Missing required request keys: {sorted(missing_keys)}",
        )

    version = payload["protocol_version"]
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ProtocolValidationError(
            "PROTOCOL_UNSUPPORTED_VERSION",
            f"Unsupported protocol_version {version!r}; expected {PROTOCOL_VERSION}.",
        )

    request_id = validate_uuid4_strict(payload["request_id"], "request_id")
    attachment_id = validate_uuid4_strict(payload["attachment_id"], "attachment_id")

    expected_sha256_raw = payload["expected_sha256"]
    if not isinstance(expected_sha256_raw, str):
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_HASH", "expected_sha256 must be a string."
        )
    expected_sha256 = expected_sha256_raw.strip().lower()
    if not _SHA256_RE.match(expected_sha256):
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_HASH",
            "expected_sha256 must be a 64-character hex SHA-256 digest.",
        )

    expected_size = payload["expected_size_bytes"]
    if type(expected_size) is not int or expected_size <= 0 or expected_size > max_size_bytes:
        raise ProtocolValidationError(
            "PROTOCOL_INVALID_SIZE",
            f"expected_size_bytes must be an integer in [1, {max_size_bytes}].",
        )

    return ScanRequest(
        protocol_version=PROTOCOL_VERSION,
        request_id=request_id,
        attachment_id=attachment_id,
        expected_sha256=expected_sha256,
        expected_size_bytes=expected_size,
    )


def _fsync_dir(dir_path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _is_posix_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _resolve_gid(group_name: Optional[str]) -> Optional[int]:
    if not group_name or grp is None:
        return None
    try:
        return grp.getgrnam(group_name).gr_gid
    except KeyError:
        return None


def _ensure_dir(path: Path, mode: int, *, gid: Optional[int] = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if _is_posix_root():
        if gid is not None and hasattr(os, "chown"):
            os.chown(str(path), 0, gid)
        os.chmod(str(path), mode)


def ensure_worker_directories(config: WorkerConfig) -> None:
    """Create worker-owned directories with least-privilege permissions on startup."""
    clean_gid = _resolve_gid(config.clean_group)
    _ensure_dir(config.storage_root, 0o755)
    _ensure_dir(config.quarantine_dir, 0o700)
    _ensure_dir(config.clean_dir, 0o750, gid=clean_gid)
    _ensure_dir(config.blocked_dir, 0o700)
    _ensure_dir(config.tmp_dir, 0o700)
    _ensure_dir(config.receipts_dir, 0o700)
    _ensure_dir(config.locks_dir, 0o700)


def check_regular_file(path: Path) -> Optional[str]:
    """Fail-closed `lstat` check: reject symlinks, FIFOs, sockets, devices, directories."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return "File not found."
    except OSError as exc:
        return f"Unable to stat file: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return "Symbolic link rejected."
    if not stat.S_ISREG(st.st_mode):
        return "Non-regular file rejected."
    return None


def compute_sha256_and_size(path: Path) -> tuple[str, int]:
    """Stream regular file safely without following symlinks on supported platforms."""
    err = check_regular_file(path)
    if err:
        raise FileNotFoundError(err)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()
    total_bytes = 0
    fd = os.open(str(path), flags)
    try:
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
            total_bytes += len(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest(), total_bytes


def atomic_copy_file(
    src: Path,
    dest_dir: Path,
    dest_name: str,
    *,
    mode: int,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> Path:
    """Copy `src` into a fsynced temp file inside `dest_dir` then atomically replace `dest_name`."""
    err = check_regular_file(src)
    if err:
        raise FileNotFoundError(f"Source file invalid for atomic copy: {err}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_dir / f".tmp-{dest_name}-{uuid.uuid4().hex}"
    dest_path = dest_dir / dest_name

    in_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    out_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )

    in_fd = os.open(str(src), in_flags)
    try:
        out_fd = os.open(str(tmp_path), out_flags, mode)
        try:
            while True:
                chunk = os.read(in_fd, 65536)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    view = view[written:]
            os.fsync(out_fd)
        finally:
            os.close(out_fd)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        os.close(in_fd)

    if uid is not None or gid is not None:
        resolved_uid = uid if uid is not None else 0
        resolved_gid = gid if gid is not None else 0
        if chown_fn is not None:
            chown_fn(tmp_path, resolved_uid, resolved_gid)
        elif _is_posix_root() and hasattr(os, "chown"):
            os.chown(str(tmp_path), resolved_uid, resolved_gid)

    if os.name != "nt":
        os.chmod(str(tmp_path), mode)

    os.replace(str(tmp_path), str(dest_path))
    _fsync_dir(dest_dir)
    return dest_path


def move_quarantine_file_to_dir(
    src_path: Path,
    dest_dir: Path,
    attachment_id: str,
    *,
    mode: int,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> Path:
    """Safely move an artifact to `dest_dir/{attachment_id}` with durability and permissions."""
    dest_path = dest_dir / attachment_id
    atomic_copy_file(
        src_path,
        dest_dir,
        attachment_id,
        mode=mode,
        uid=uid,
        gid=gid,
        chown_fn=chown_fn,
    )
    src_path.unlink(missing_ok=True)
    _fsync_dir(src_path.parent)
    return dest_path


def build_receipt_payload(
    *,
    attachment_id: str,
    request_id: str,
    sha256: str,
    size_bytes: int,
    verdict: str,
    scanner_image: str,
    reason_code: str,
    malware_signature: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "attachment_id": attachment_id,
        "request_id": request_id,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "verdict": verdict,
        "scanner_image": scanner_image,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reason_code": reason_code,
        "malware_signature": malware_signature,
    }


def write_receipt_atomic(config: WorkerConfig, receipt: dict[str, Any]) -> Path:
    """Atomically write and fsync durable receipt JSON inside `tmp/receipts/`."""
    attachment_id = receipt["attachment_id"]
    config.receipts_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = config.receipts_dir / f".tmp-{attachment_id}-{uuid.uuid4().hex}.json"
    receipt_path = config.receipts_dir / f"{attachment_id}.json"
    encoded = (json.dumps(receipt, sort_keys=True) + "\n").encode("utf-8")

    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        os.close(fd)

    if _is_posix_root() and hasattr(os, "chown"):
        os.chown(str(tmp_path), 0, 0)
    if os.name != "nt":
        os.chmod(str(tmp_path), 0o600)

    os.replace(str(tmp_path), str(receipt_path))
    _fsync_dir(config.receipts_dir)
    return receipt_path


def read_verified_receipt(
    config: WorkerConfig, *, attachment_id: str
) -> Optional[dict[str, Any]]:
    """Read and validate durable receipt JSON; returns None if missing, symlinked, or corrupt."""
    receipt_path = config.receipts_dir / f"{attachment_id}.json"
    if check_regular_file(receipt_path) is not None:
        return None
    try:
        raw = receipt_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    if data.get("protocol_version") != PROTOCOL_VERSION:
        return None
    if data.get("attachment_id") != attachment_id:
        return None
    if data.get("verdict") not in {"clean", "blocked"}:
        return None
    if not isinstance(data.get("sha256"), str) or not _SHA256_RE.match(data["sha256"]):
        return None
    if type(data.get("size_bytes")) is not int or data["size_bytes"] <= 0:
        return None
    if not isinstance(data.get("scanner_image"), str) or not data["scanner_image"]:
        return None
    return data


def build_clamscan_docker_args(
    config: WorkerConfig,
    *,
    payload_host_path: Path,
    request_id: str,
) -> list[str]:
    """Construct the exact fixed `docker run` argument list for one-shot clamscan.

    Never accepts dynamic image names, arbitrary volume mounts, or CLI flags from callers.
    """
    container_name = f"ametheus-scan-{request_id}"
    return [
        config.docker_bin,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        container_name,
        "--entrypoint",
        "clamscan",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{config.clamav_uid}:{config.clamav_gid}",
        f"--cpus={config.cpus}",
        f"--memory={config.memory}",
        f"--memory-swap={config.memory}",
        f"--pids-limit={config.pids_limit}",
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,nodev,size={config.tmpfs_size}",
        "-v",
        f"{payload_host_path}:/scan/payload:ro",
        "-v",
        f"{config.clamav_db_dir}:/var/lib/clamav:ro",
        config.clamav_image,
        "--database=/var/lib/clamav",
        "--tempdir=/tmp",
        "--scan-archive=yes",
        "--alert-exceeds-max=yes",
        "--alert-encrypted=yes",
        f"--max-filesize={config.max_size_bytes}",
        f"--max-scansize={config.archive_max_scansize}",
        f"--max-files={config.archive_max_files}",
        f"--max-recursion={config.archive_max_recursion}",
        "--no-summary",
        "--stdout",
        "/scan/payload",
    ]


def parse_clamscan_signature(stdout_text: str) -> Optional[str]:
    """Extract sanitized signature/alert identifier from `clamscan --stdout` output."""
    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.endswith(" FOUND"):
            body = line[: -len(" FOUND")].strip()
            if ":" in body:
                sig = body.split(":", 1)[1].strip()
            else:
                sig = body
            return re.sub(r"[^a-zA-Z0-9._:/-]", "_", sig)[:128] or "CLAMAV_ALERT"
    return None


def classify_alert_reason(signature: Optional[str]) -> str:
    sig_upper = (signature or "").upper()
    if "ENCRYPTED" in sig_upper:
        return "ENCRYPTED_ARCHIVE_BLOCKED"
    if "LIMITS" in sig_upper or "EXCEEDED" in sig_upper or "MAX" in sig_upper:
        return "ARCHIVE_LIMIT_EXCEEDED"
    return "MALWARE_DETECTED"


@dataclass(frozen=True)
class ContainerRunResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


async def run_isolated_clamscan(
    config: WorkerConfig,
    *,
    payload_host_path: Path,
    request_id: str,
) -> ContainerRunResult:
    """Execute one-shot isolated `clamscan` container and force-remove container on timeout."""
    args = build_clamscan_docker_args(
        config,
        payload_host_path=payload_host_path,
        request_id=request_id,
    )
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=config.scanner_timeout_seconds,
        )
        return ContainerRunResult(
            exit_code=int(proc.returncode if proc.returncode is not None else 2),
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            timed_out=False,
        )
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        # Ensure container does not linger if docker CLI process exited before engine stopped it
        with contextlib.suppress(Exception):
            rm_proc = await asyncio.create_subprocess_exec(
                config.docker_bin,
                "rm",
                "-f",
                f"ametheus-scan-{request_id}",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(
                rm_proc.wait(), timeout=config.docker_remove_timeout_seconds
            )
        return ContainerRunResult(
            exit_code=2,
            stdout="",
            stderr="clamscan container timed out",
            timed_out=True,
        )


@contextlib.asynccontextmanager
async def acquire_attachment_lock(config: WorkerConfig, attachment_id: str):
    """Coordinate exclusive lock per attachment across tasks AND worker processes."""
    task_lock = _PROCESS_LOCKS.get(attachment_id)
    if task_lock is None:
        task_lock = asyncio.Lock()
        _PROCESS_LOCKS[attachment_id] = task_lock

    async with task_lock:
        config.locks_dir.mkdir(parents=True, exist_ok=True)
        lock_path = config.locks_dir / f"{attachment_id}.lock"
        fd = await asyncio.to_thread(
            os.open,
            str(lock_path),
            os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            if fcntl is not None:
                await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows locking
                def _lock_win() -> None:
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

                await asyncio.to_thread(_lock_win)
            yield
        finally:
            try:
                if fcntl is not None:
                    await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows unlocking
                    def _unlock_win() -> None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(_unlock_win)
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _format_response(
    req: ScanRequest,
    *,
    verdict: str,
    retryable: bool,
    reason_code: str,
    scanner_image: Optional[str] = None,
    malware_signature: Optional[str] = None,
    verified_sha256: Optional[str] = None,
    verified_size_bytes: Optional[int] = None,
    detail: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": req.request_id,
        "attachment_id": req.attachment_id,
        "verdict": verdict,
        "retryable": retryable,
        "reason_code": reason_code,
        "malware_signature": malware_signature,
        "verified_sha256": verified_sha256,
        "verified_size_bytes": verified_size_bytes,
        "scanner_image": scanner_image,
        "detail": detail,
    }


def _stage_payload_into_tmp(
    config: WorkerConfig,
    *,
    src_path: Path,
    request_id: str,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> tuple[Path, Path]:
    """Stage single read-only payload copy inside `tmp/scan-{request_id}/payload`."""
    stage_dir = config.tmp_dir / f"scan-{request_id}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    if _is_posix_root():
        os.chmod(str(stage_dir), 0o750)
    payload_path = atomic_copy_file(
        src_path,
        stage_dir,
        "payload",
        mode=0o440,
        uid=config.clamav_uid,
        gid=config.clamav_gid,
        chown_fn=chown_fn,
    )
    return stage_dir, payload_path


async def _scan_staged_file(
    config: WorkerConfig,
    req: ScanRequest,
    *,
    source_path: Path,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]],
    chown_fn: Optional[Callable[[Path, int, int], None]],
) -> ContainerRunResult:
    stage_dir: Optional[Path] = None
    try:
        stage_dir, payload_path = _stage_payload_into_tmp(
            config,
            src_path=source_path,
            request_id=req.request_id,
            chown_fn=chown_fn,
        )
        staged_sha, staged_size = compute_sha256_and_size(payload_path)
        if staged_sha != req.expected_sha256 or staged_size != req.expected_size_bytes:
            return ContainerRunResult(
                exit_code=2,
                stdout="",
                stderr="Staged payload digest mismatch before container launch",
                timed_out=False,
            )
        return await scan_runner(
            config,
            payload_host_path=payload_path,
            request_id=req.request_id,
        )
    finally:
        if stage_dir is not None:
            for item in stage_dir.glob("*"):
                with contextlib.suppress(OSError):
                    os.chmod(str(item), 0o600)
            with contextlib.suppress(OSError):
                os.chmod(str(stage_dir), 0o700)
            with contextlib.suppress(OSError):
                shutil.rmtree(str(stage_dir), ignore_errors=True)


async def process_scan_request(
    config: WorkerConfig,
    req: ScanRequest,
    *,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]] = run_isolated_clamscan,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> dict[str, Any]:
    """Process one validated attachment scan request safely, idempotently, and crash-safely."""
    image_err = validate_pinned_image_ref(config.clamav_image)
    if image_err:
        return _format_response(
            req,
            verdict="error",
            retryable=True,
            reason_code="UNPINNED_SCANNER_IMAGE",
            detail=image_err,
        )

    clean_gid = _resolve_gid(config.clean_group)
    quarantine_path = config.quarantine_dir / req.attachment_id
    clean_path = config.clean_dir / req.attachment_id
    blocked_path = config.blocked_dir / req.attachment_id

    try:
        async with acquire_attachment_lock(config, req.attachment_id):
            receipt = read_verified_receipt(config, attachment_id=req.attachment_id)

            # 1. Idempotent / crash-recovery check for already-blocked artifact
            if check_regular_file(blocked_path) is None:
                blk_sha, blk_size = compute_sha256_and_size(blocked_path)
                if receipt and receipt.get("verdict") == "blocked":
                    reason = str(receipt.get("reason_code") or "MALWARE_DETECTED")
                    sig = receipt.get("malware_signature")
                else:
                    reason = (
                        "QUARANTINE_INTEGRITY_MISMATCH"
                        if (blk_sha != req.expected_sha256 or blk_size != req.expected_size_bytes)
                        else "BLOCKED_ARTIFACT_RECOVERY"
                    )
                    sig = None
                    recovery_receipt = build_receipt_payload(
                        attachment_id=req.attachment_id,
                        request_id=req.request_id,
                        sha256=blk_sha,
                        size_bytes=blk_size,
                        verdict="blocked",
                        scanner_image=config.clamav_image,
                        reason_code=reason,
                        malware_signature=None,
                    )
                    write_receipt_atomic(config, recovery_receipt)

                if quarantine_path.exists():
                    quarantine_path.unlink(missing_ok=True)
                    _fsync_dir(config.quarantine_dir)
                return _format_response(
                    req,
                    verdict="blocked",
                    retryable=False,
                    reason_code=reason,
                    scanner_image=config.clamav_image,
                    malware_signature=sig,
                    verified_sha256=blk_sha,
                    verified_size_bytes=blk_size,
                    detail="Attachment is blocked.",
                )

            # 2. Idempotent / crash-recovery check for promoted clean artifact
            if check_regular_file(clean_path) is None:
                clean_sha, clean_size = compute_sha256_and_size(clean_path)
                if clean_sha != req.expected_sha256 or clean_size != req.expected_size_bytes:
                    # Verified disk corruption in clean/ -> quarantine immediately into blocked/
                    move_quarantine_file_to_dir(
                        clean_path,
                        config.blocked_dir,
                        req.attachment_id,
                        mode=0o600,
                        uid=0,
                        gid=0,
                        chown_fn=chown_fn,
                    )
                    corrupt_receipt = build_receipt_payload(
                        attachment_id=req.attachment_id,
                        request_id=req.request_id,
                        sha256=clean_sha,
                        size_bytes=clean_size,
                        verdict="blocked",
                        scanner_image=config.clamav_image,
                        reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                        malware_signature=None,
                    )
                    write_receipt_atomic(config, corrupt_receipt)
                    if quarantine_path.exists():
                        quarantine_path.unlink(missing_ok=True)
                        _fsync_dir(config.quarantine_dir)
                    return _format_response(
                        req,
                        verdict="blocked",
                        retryable=False,
                        reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                        scanner_image=config.clamav_image,
                        verified_sha256=clean_sha,
                        verified_size_bytes=clean_size,
                        detail="Clean artifact failed SHA-256 verification and was blocked.",
                    )

                if (
                    receipt is not None
                    and receipt.get("verdict") == "clean"
                    and receipt.get("sha256") == req.expected_sha256
                    and receipt.get("size_bytes") == req.expected_size_bytes
                    and receipt.get("scanner_image") == config.clamav_image
                ):
                    if quarantine_path.exists():
                        quarantine_path.unlink(missing_ok=True)
                        _fsync_dir(config.quarantine_dir)
                    return _format_response(
                        req,
                        verdict="clean",
                        retryable=False,
                        reason_code="CLEAN",
                        scanner_image=config.clamav_image,
                        verified_sha256=clean_sha,
                        verified_size_bytes=clean_size,
                        detail="Verified existing clean artifact and durable receipt.",
                    )

                # Crash boundary: clean/{id} exists and matches hash, but durable receipt is missing
                # or from an outdated/invalid image -> NEVER trust blindly; re-scan via isolated container!
                re_scan_res = await _scan_staged_file(
                    config,
                    req,
                    source_path=clean_path,
                    scan_runner=scan_runner,
                    chown_fn=chown_fn,
                )
                if re_scan_res.timed_out:
                    return _format_response(
                        req,
                        verdict="error",
                        retryable=True,
                        reason_code="SCANNER_TIMEOUT",
                        detail="Recovery scan timed out.",
                    )
                if re_scan_res.exit_code == 1:
                    sig = parse_clamscan_signature(re_scan_res.stdout)
                    reason = classify_alert_reason(sig)
                    move_quarantine_file_to_dir(
                        clean_path,
                        config.blocked_dir,
                        req.attachment_id,
                        mode=0o600,
                        uid=0,
                        gid=0,
                        chown_fn=chown_fn,
                    )
                    blk_receipt = build_receipt_payload(
                        attachment_id=req.attachment_id,
                        request_id=req.request_id,
                        sha256=clean_sha,
                        size_bytes=clean_size,
                        verdict="blocked",
                        scanner_image=config.clamav_image,
                        reason_code=reason,
                        malware_signature=sig,
                    )
                    write_receipt_atomic(config, blk_receipt)
                    if quarantine_path.exists():
                        quarantine_path.unlink(missing_ok=True)
                        _fsync_dir(config.quarantine_dir)
                    return _format_response(
                        req,
                        verdict="blocked",
                        retryable=False,
                        reason_code=reason,
                        scanner_image=config.clamav_image,
                        malware_signature=sig,
                        verified_sha256=clean_sha,
                        verified_size_bytes=clean_size,
                        detail="Re-scan detected prohibited content during receipt recovery.",
                    )
                if re_scan_res.exit_code != 0:
                    return _format_response(
                        req,
                        verdict="error",
                        retryable=True,
                        reason_code="SCANNER_EXECUTION_FAILED",
                        detail=re_scan_res.stderr[:256] or "clamscan failed during receipt recovery.",
                    )

                # Re-verify clean artifact hash after scan before sealing durable receipt
                clean_sha_after, clean_size_after = compute_sha256_and_size(clean_path)
                if (
                    clean_sha_after != req.expected_sha256
                    or clean_size_after != req.expected_size_bytes
                ):
                    move_quarantine_file_to_dir(
                        clean_path,
                        config.blocked_dir,
                        req.attachment_id,
                        mode=0o600,
                        uid=0,
                        gid=0,
                        chown_fn=chown_fn,
                    )
                    return _format_response(
                        req,
                        verdict="blocked",
                        retryable=False,
                        reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                        scanner_image=config.clamav_image,
                        verified_sha256=clean_sha_after,
                        verified_size_bytes=clean_size_after,
                        detail="Clean artifact changed during recovery verification.",
                    )

                recovered_receipt = build_receipt_payload(
                    attachment_id=req.attachment_id,
                    request_id=req.request_id,
                    sha256=clean_sha_after,
                    size_bytes=clean_size_after,
                    verdict="clean",
                    scanner_image=config.clamav_image,
                    reason_code="CLEAN",
                    malware_signature=None,
                )
                write_receipt_atomic(config, recovered_receipt)
                if quarantine_path.exists():
                    quarantine_path.unlink(missing_ok=True)
                    _fsync_dir(config.quarantine_dir)
                return _format_response(
                    req,
                    verdict="clean",
                    retryable=False,
                    reason_code="CLEAN",
                    scanner_image=config.clamav_image,
                    verified_sha256=clean_sha_after,
                    verified_size_bytes=clean_size_after,
                    detail="Re-verified clean artifact and persisted durable receipt.",
                )

            # 3. Fresh scan path: require valid non-symlink quarantine artifact
            q_err = check_regular_file(quarantine_path)
            if q_err is not None:
                return _format_response(
                    req,
                    verdict="error",
                    retryable=False,
                    reason_code="QUARANTINE_FILE_MISSING",
                    detail=f"Quarantine file unavailable ({q_err}).",
                )

            q_sha, q_size = compute_sha256_and_size(quarantine_path)
            if q_sha != req.expected_sha256 or q_size != req.expected_size_bytes:
                move_quarantine_file_to_dir(
                    quarantine_path,
                    config.blocked_dir,
                    req.attachment_id,
                    mode=0o600,
                    uid=0,
                    gid=0,
                    chown_fn=chown_fn,
                )
                corrupt_receipt = build_receipt_payload(
                    attachment_id=req.attachment_id,
                    request_id=req.request_id,
                    sha256=q_sha,
                    size_bytes=q_size,
                    verdict="blocked",
                    scanner_image=config.clamav_image,
                    reason_code="QUARANTINE_INTEGRITY_MISMATCH",
                    malware_signature=None,
                )
                write_receipt_atomic(config, corrupt_receipt)
                return _format_response(
                    req,
                    verdict="blocked",
                    retryable=False,
                    reason_code="QUARANTINE_INTEGRITY_MISMATCH",
                    scanner_image=config.clamav_image,
                    verified_sha256=q_sha,
                    verified_size_bytes=q_size,
                    detail="Quarantine file hash/size mismatched expected metadata and was blocked.",
                )

            scan_res = await _scan_staged_file(
                config,
                req,
                source_path=quarantine_path,
                scan_runner=scan_runner,
                chown_fn=chown_fn,
            )

            if scan_res.timed_out:
                return _format_response(
                    req,
                    verdict="error",
                    retryable=True,
                    reason_code="SCANNER_TIMEOUT",
                    detail="ClamAV container timed out; quarantine preserved for retry.",
                )

            if scan_res.exit_code == 1:
                sig = parse_clamscan_signature(scan_res.stdout)
                reason = classify_alert_reason(sig)
                move_quarantine_file_to_dir(
                    quarantine_path,
                    config.blocked_dir,
                    req.attachment_id,
                    mode=0o600,
                    uid=0,
                    gid=0,
                    chown_fn=chown_fn,
                )
                blk_receipt = build_receipt_payload(
                    attachment_id=req.attachment_id,
                    request_id=req.request_id,
                    sha256=q_sha,
                    size_bytes=q_size,
                    verdict="blocked",
                    scanner_image=config.clamav_image,
                    reason_code=reason,
                    malware_signature=sig,
                )
                write_receipt_atomic(config, blk_receipt)
                return _format_response(
                    req,
                    verdict="blocked",
                    retryable=False,
                    reason_code=reason,
                    scanner_image=config.clamav_image,
                    malware_signature=sig,
                    verified_sha256=q_sha,
                    verified_size_bytes=q_size,
                    detail="Attachment blocked by ClamAV scanner.",
                )

            if scan_res.exit_code != 0:
                return _format_response(
                    req,
                    verdict="error",
                    retryable=True,
                    reason_code="SCANNER_EXECUTION_FAILED",
                    detail=scan_res.stderr[:256] or f"clamscan exited with code {scan_res.exit_code}",
                )

            # Exact crash-consistent promotion order for clean verdict:
            # Step A: promote cleanly into clean/{id} with fsync (0640, root:ubuntu)
            atomic_copy_file(
                quarantine_path,
                config.clean_dir,
                req.attachment_id,
                mode=0o640,
                uid=0,
                gid=clean_gid,
                chown_fn=chown_fn,
            )
            # Re-verify promoted clean artifact hash on disk before sealing receipt
            promoted_sha, promoted_size = compute_sha256_and_size(clean_path)
            if promoted_sha != req.expected_sha256 or promoted_size != req.expected_size_bytes:
                move_quarantine_file_to_dir(
                    clean_path,
                    config.blocked_dir,
                    req.attachment_id,
                    mode=0o600,
                    uid=0,
                    gid=0,
                    chown_fn=chown_fn,
                )
                corrupt_receipt = build_receipt_payload(
                    attachment_id=req.attachment_id,
                    request_id=req.request_id,
                    sha256=promoted_sha,
                    size_bytes=promoted_size,
                    verdict="blocked",
                    scanner_image=config.clamav_image,
                    reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                    malware_signature=None,
                )
                write_receipt_atomic(config, corrupt_receipt)
                if quarantine_path.exists():
                    quarantine_path.unlink(missing_ok=True)
                    _fsync_dir(config.quarantine_dir)
                return _format_response(
                    req,
                    verdict="blocked",
                    retryable=False,
                    reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                    scanner_image=config.clamav_image,
                    verified_sha256=promoted_sha,
                    verified_size_bytes=promoted_size,
                    detail="Promoted clean artifact failed hash verification.",
                )

            # Step B: write durable receipt (fsync file + dir)
            clean_receipt = build_receipt_payload(
                attachment_id=req.attachment_id,
                request_id=req.request_id,
                sha256=promoted_sha,
                size_bytes=promoted_size,
                verdict="clean",
                scanner_image=config.clamav_image,
                reason_code="CLEAN",
                malware_signature=None,
            )
            write_receipt_atomic(config, clean_receipt)

            # Step C: unlink quarantine artifact & fsync quarantine dir
            quarantine_path.unlink(missing_ok=True)
            _fsync_dir(config.quarantine_dir)

            return _format_response(
                req,
                verdict="clean",
                retryable=False,
                reason_code="CLEAN",
                scanner_image=config.clamav_image,
                verified_sha256=promoted_sha,
                verified_size_bytes=promoted_size,
                detail="Scan passed cleanly and artifact promoted.",
            )

    except PermissionError as exc:
        logger.error(
            "Worker permission error scanning attachment %s: %s",
            req.attachment_id,
            exc,
        )
        return _format_response(
            req,
            verdict="error",
            retryable=True,
            reason_code="WORKER_PERMISSION_ERROR",
            detail=f"Permission denied during worker operation: {exc}",
        )
    except OSError as exc:
        logger.error(
            "Worker OS error scanning attachment %s: %s",
            req.attachment_id,
            exc,
        )
        return _format_response(
            req,
            verdict="error",
            retryable=True,
            reason_code="WORKER_FILESYSTEM_ERROR",
            detail=f"Filesystem error during worker operation: {exc}",
        )


async def handle_socket_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    config: WorkerConfig,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]] = run_isolated_clamscan,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> None:
    """Handle single-request-per-connection protocol over restricted Unix domain socket."""
    request_id = ""
    attachment_id = ""
    try:
        try:
            raw_line = await asyncio.wait_for(
                reader.readuntil(b"\n"),
                timeout=10.0,
            )
            raw_line = raw_line.rstrip(b"\r\n")
        except asyncio.IncompleteReadError as exc:
            raw_line = exc.partial.rstrip(b"\r\n")
        except asyncio.LimitOverrunError:
            raise ProtocolValidationError(
                "PROTOCOL_REQUEST_TOO_LARGE",
                f"Request exceeded {MAX_REQUEST_LINE_BYTES} bytes.",
            )

        req = parse_worker_request(raw_line, max_size_bytes=config.max_size_bytes)
        request_id = req.request_id
        attachment_id = req.attachment_id
        response_payload = await process_scan_request(
            config,
            req,
            scan_runner=scan_runner,
            chown_fn=chown_fn,
        )
    except ProtocolValidationError as exc:
        response_payload = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "attachment_id": attachment_id,
            "verdict": "error",
            "retryable": False,
            "reason_code": exc.reason_code,
            "malware_signature": None,
            "verified_sha256": None,
            "verified_size_bytes": None,
            "scanner_image": None,
            "detail": exc.detail,
        }
    except asyncio.TimeoutError:
        response_payload = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "attachment_id": attachment_id,
            "verdict": "error",
            "retryable": True,
            "reason_code": "PROTOCOL_READ_TIMEOUT",
            "malware_signature": None,
            "verified_sha256": None,
            "verified_size_bytes": None,
            "scanner_image": None,
            "detail": "Timed out reading request line from socket.",
        }
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Unexpected error in scanner worker socket handler")
        response_payload = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "attachment_id": attachment_id,
            "verdict": "error",
            "retryable": True,
            "reason_code": "WORKER_INTERNAL_ERROR",
            "malware_signature": None,
            "verified_sha256": None,
            "verified_size_bytes": None,
            "scanner_image": None,
            "detail": str(exc),
        }

    try:
        writer.write((json.dumps(response_payload) + "\n").encode("utf-8"))
        await writer.drain()
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def serve_unix_socket(
    config: WorkerConfig,
    *,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]] = run_isolated_clamscan,
) -> None:
    """Start the standalone Unix-domain socket server (`chmod 0660 root:ubuntu`)."""
    image_err = validate_pinned_image_ref(config.clamav_image)
    if image_err:
        raise RuntimeError(f"Refusing to start scanner worker: {image_err}")

    if not hasattr(asyncio, "start_unix_server"):
        raise RuntimeError(
            "Unix-domain socket server requires a POSIX host with AF_UNIX support."
        )

    ensure_worker_directories(config)
    socket_parent = config.socket_path.parent
    socket_gid = _resolve_gid(config.socket_group)
    _ensure_dir(socket_parent, 0o750, gid=socket_gid)

    if config.socket_path.exists():
        config.socket_path.unlink()

    server = await asyncio.start_unix_server(
        lambda r, w: handle_socket_client(r, w, config=config, scan_runner=scan_runner),
        path=str(config.socket_path),
        limit=MAX_REQUEST_LINE_BYTES,
    )
    if _is_posix_root() and socket_gid is not None and hasattr(os, "chown"):
        os.chown(str(config.socket_path), 0, socket_gid)
    if os.name != "nt":
        os.chmod(str(config.socket_path), 0o660)

    logger.info(
        "Ametheus trusted attachment scanner worker listening on %s (image=%s)",
        config.socket_path,
        config.clamav_image,
    )

    async with server:
        await server.serve_forever()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ametheus standalone trusted host worker for isolated ClamAV attachment scanning"
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate worker configuration and pinned ClamAV image digest without binding socket.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    config = WorkerConfig.from_env()
    image_err = validate_pinned_image_ref(config.clamav_image)
    if image_err:
        logger.error("Invalid worker configuration: %s", image_err)
        return 2

    if args.check_config:
        logger.info("Configuration OK (image=%s, socket=%s)", config.clamav_image, config.socket_path)
        return 0

    try:
        asyncio.run(serve_unix_socket(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
