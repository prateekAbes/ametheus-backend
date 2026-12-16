"""Standalone trusted host worker (Tier 2) for isolated Ametheus attachment scanning (Protocol v2.0).

Architecture:
    Tier 1: FastAPI (`ubuntu`)
        -> restricted Unix domain socket (`/run/ametheus-scanner/scanner.sock`, UUIDv4 + hash/size only)
    Tier 2: Trusted Host Worker (`root`, THIS MODULE)
        -> opens `quarantine/` via `O_DIRECTORY` + `O_RDONLY | O_NOFOLLOW | O_CLOEXEC`
        -> verifies regular file & `(st_dev, st_ino)` via `os.fstat(fd)`
        -> streams FD directly to `tmp/staging/<request_id>/payload` (`0700` dir, `0640` file, `0:CLAMAV_GID`)
        -> executes one-shot `docker run --entrypoint clamscan` BEFORE any bytes touch `clean/`
        -> on exit 0: promotes `clean/.tmp.<request_id>` (`0640`, `0:UBUNTU_GID`) -> `renameat` -> `clean/{id}` ->
           durable receipt `tmp/receipts/{id}.json` -> inode-verified `unlinkat` in `quarantine/`
        -> startup & on-demand crash recovery cleans orphaned staging/temp files and moves any
           unreceipted/mismatched `clean/` artifacts to `blocked/unverified_<id>`

Security & Cross-Platform Boundaries:
- Zero imports from FastAPI, Motor, MongoDB, Clerk, or Ametheus database/auth modules.
- Zero host-side archive decompression (`zipfile`, `tarfile`, etc.).
- Linux-only POSIX APIs (`fcntl`, `grp`, `os.chown`, `O_NOFOLLOW`, `O_DIRECTORY`, `dir_fd`) are
  guarded cleanly so local test suites run cleanly on Windows/macOS while enforcing full kernel
  semantics on Ubuntu Linux.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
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
_ACTIVE_STAGING_REQUESTS: set[str] = set()


def _supports_dir_fd() -> bool:
    return (
        os.name != "nt"
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.replace in os.supports_dir_fd
    )


def _open_flags_ro_nofollow() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def _open_flags_dir() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


@dataclass(frozen=True)
class WorkerConfig:
    """Environment-driven configuration for the standalone Tier 2 scanner worker."""

    storage_root: Path
    socket_path: Path
    socket_group: Optional[str] = "ubuntu"
    clean_group: Optional[str] = "ubuntu"
    ubuntu_gid: Optional[int] = None
    clamav_image: str = "clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST"
    clamav_db_dir: Path = Path("/var/lib/ametheus-attachments/clamav-db")
    clamav_uid: int = 1002
    clamav_gid: int = 1002
    scanner_timeout_seconds: float = 30.0
    max_size_bytes: int = 10 * 1024 * 1024
    archive_max_scansize: int = 25 * 1024 * 1024
    archive_max_files: int = 100
    archive_max_recursion: int = 2
    max_scantime_ms: int = 25000
    cpus: str = "1.0"
    memory: str = "1536m"
    pids_limit: int = 64
    tmpfs_size: str = "64m"
    docker_bin: str = "docker"
    docker_remove_timeout_seconds: float = 5.0

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        storage_root = Path(
            os.getenv("ATTACHMENTS_ROOT_DIR")
            or os.getenv("ATTACHMENT_STORAGE_ROOT")
            or "/var/lib/ametheus-attachments"
        )
        socket_path = Path(
            os.getenv("SCANNER_SOCKET_PATH")
            or os.getenv("ATTACHMENT_SCANNER_SOCKET_PATH")
            or "/run/ametheus-scanner/scanner.sock"
        )
        socket_group = os.getenv("ATTACHMENT_SOCKET_GROUP", "ubuntu").strip() or None
        clean_group = os.getenv("ATTACHMENT_CLEAN_GROUP", socket_group or "ubuntu").strip() or None
        ubuntu_gid_raw = os.getenv("UBUNTU_GID", "").strip()
        ubuntu_gid = int(ubuntu_gid_raw) if ubuntu_gid_raw else None
        clamav_db_dir = Path(
            os.getenv("CLAMAV_DB_DIR")
            or os.getenv("ATTACHMENT_CLAMAV_DB_DIR")
            or str(storage_root / "clamav-db")
        )
        clamav_image = (
            os.getenv("CLAMAV_IMAGE_DIGEST")
            or os.getenv("ATTACHMENT_CLAMAV_IMAGE")
            or "clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST"
        ).strip()
        timeout_raw = (
            os.getenv("CONTAINER_TIMEOUT_SECONDS")
            or os.getenv("ATTACHMENT_SCANNER_TIMEOUT_SECONDS")
            or "30.0"
        )
        max_bytes_raw = (
            os.getenv("MAX_ATTACHMENT_BYTES")
            or os.getenv("ATTACHMENT_MAX_SIZE_BYTES")
            or str(10 * 1024 * 1024)
        )
        return cls(
            storage_root=storage_root,
            socket_path=socket_path,
            socket_group=socket_group,
            clean_group=clean_group,
            ubuntu_gid=ubuntu_gid,
            clamav_image=clamav_image,
            clamav_db_dir=clamav_db_dir,
            clamav_uid=int(os.getenv("CLAMAV_UID") or os.getenv("ATTACHMENT_CLAMAV_UID") or "1002"),
            clamav_gid=int(os.getenv("CLAMAV_GID") or os.getenv("ATTACHMENT_CLAMAV_GID") or "1002"),
            scanner_timeout_seconds=float(timeout_raw),
            max_size_bytes=int(max_bytes_raw),
            archive_max_scansize=int(
                os.getenv("ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED_BYTES", str(25 * 1024 * 1024))
            ),
            archive_max_files=int(os.getenv("ATTACHMENT_MAX_ARCHIVE_ENTRIES", "100")),
            archive_max_recursion=int(os.getenv("ATTACHMENT_MAX_ARCHIVE_DEPTH", "2")),
            max_scantime_ms=int(os.getenv("CLAMAV_MAX_SCANTIME_MS", "25000")),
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
    def staging_dir(self) -> Path:
        return self.tmp_dir / "staging"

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


class InodeMismatchError(OSError):
    """Raised when a quarantined inode swaps unexpectedly between open and unlink."""


class SpecialFileError(OSError):
    """Raised when an attachment entry is a special file (FIFO, socket, device, directory)."""


class HardLinkError(SpecialFileError):
    """Raised when a file has unexpected extra hard links (st_nlink != 1)."""


class StorageLayoutError(OSError):
    """Raised when a storage or lock directory fails security/ownership verification."""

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


def _is_canonical_uuid4(value: str) -> bool:
    if not _UUID4_RE.match(value):
        return False
    try:
        return uuid.UUID(value).version == 4
    except ValueError:
        return False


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


def _fsync_dir_fd(dir_fd: Optional[int], dir_path: Path) -> None:
    if os.name == "nt":
        return
    if dir_fd is not None:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
        return
    with contextlib.suppress(OSError):
        fd = os.open(str(dir_path), _open_flags_dir())
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _is_posix_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _resolve_clean_gid(config: WorkerConfig) -> Optional[int]:
    if config.ubuntu_gid is not None:
        return config.ubuntu_gid
    return _resolve_gid(config.clean_group)


def _resolve_gid(group_name: Optional[str]) -> Optional[int]:
    if not group_name or grp is None:
        return None
    try:
        return grp.getgrnam(group_name).gr_gid
    except KeyError:
        return None


def _stat_uid_value(st: os.stat_result, stat_uid_override_fn: Optional[Callable[[os.stat_result], int]]) -> int:
    return int(stat_uid_override_fn(st)) if stat_uid_override_fn is not None else int(st.st_uid)


def _verify_dir_stat_security(
    st: os.stat_result,
    *,
    label: str,
    expected_uid: Optional[int],
    forbidden_mode_bits: int = 0,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlinked directory '{label}'.")
    if not stat.S_ISDIR(st.st_mode):
        raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Target '{label}' is not a directory.")
    if expected_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
        actual_uid = _stat_uid_value(st, stat_uid_override_fn)
        if actual_uid != int(expected_uid):
            raise StorageLayoutError(
                "DIRECTORY_OWNERSHIP_MISMATCH",
                f"Directory '{label}' owner UID {actual_uid} != expected UID {expected_uid}.",
            )
    if forbidden_mode_bits and os.name != "nt":
        bad_bits = stat.S_IMODE(st.st_mode) & forbidden_mode_bits
        if bad_bits:
            raise StorageLayoutError(
                "DIRECTORY_PERMISSION_UNSAFE",
                f"Directory '{label}' has unsafe permissions {oct(stat.S_IMODE(st.st_mode))}.",
            )


def _is_symlink_entry(
    label: str,
    *,
    parent_dfd: Optional[int] = None,
    parent_path: Optional[Path] = None,
    segment: Optional[str] = None,
) -> bool:
    """Inspect whether an already-rejected path is a symlink without following it."""
    try:
        if parent_path is not None and segment is not None:
            st = _stat_no_follow(parent_path, segment, dir_fd=parent_dfd)
        else:
            st = os.lstat(label)
        return stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def _map_open_dir_error(
    exc: OSError,
    label: str,
    *,
    is_root: bool,
    parent_dfd: Optional[int] = None,
    parent_path: Optional[Path] = None,
    segment: Optional[str] = None,
) -> StorageLayoutError:
    if exc.errno == errno.ENOENT:
        return StorageLayoutError(
            "STORAGE_ROOT_MISSING" if is_root else "STORAGE_DIR_MISSING",
            f"Required directory does not exist: {label}",
        )
    if exc.errno == errno.ELOOP:
        return StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlinked directory: {label}")
    if exc.errno == errno.ENOTDIR:
        # On Linux, O_DIRECTORY | O_NOFOLLOW returns ENOTDIR (not ELOOP) when the target is a symlink.
        # Because os.open() has already failed closed without returning an FD, safely classify S_ISLNK.
        if _is_symlink_entry(label, parent_dfd=parent_dfd, parent_path=parent_path, segment=segment):
            return StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlinked directory: {label}")
        return StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Path is not a real directory: {label}")
    if exc.errno in (errno.EACCES, errno.EPERM):
        return StorageLayoutError("DIRECTORY_PERMISSION_DENIED", f"Permission denied opening directory {label}: {exc}")
    return StorageLayoutError("DIRECTORY_OPEN_FAILED", f"Failed opening directory {label}: {exc}")


@contextlib.contextmanager
def open_verified_dir_ctx(
    root_path: Path,
    segments: tuple[str, ...] = (),
    *,
    expected_root_uid: Optional[int] = None,
    segment_uids: Optional[dict[str, Optional[int]]] = None,
    root_forbidden_mode_bits: int = 0,
    segment_forbidden_mode_bits: Optional[dict[str, int]] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
    missing_last_segment_ok: bool = False,
):
    """
    Open and verify `root_path / segment_1 / ...` without using `Path.resolve()` on Linux.

    On POSIX with `dir_fd` support, each hop uses `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`
    relative to the previously verified parent `dir_fd`, checks `os.fstat(fd)` + ownership +
    mode bits + parent link identity, and verifies `stat("..", dir_fd=child_fd)` matches parent
    `(st_dev, st_ino)`. Only the Windows fallback (without `dir_fd`) uses `.resolve()`.
    """
    if _supports_dir_fd():
        try:
            root_fd = os.open(str(root_path), _open_flags_dir())
        except OSError as exc:
            raise _map_open_dir_error(exc, str(root_path), is_root=True) from exc

        opened_fds: list[int] = [root_fd]
        try:
            root_st = os.fstat(root_fd)
            _verify_dir_stat_security(
                root_st,
                label=str(root_path),
                expected_uid=expected_root_uid,
                forbidden_mode_bits=root_forbidden_mode_bits,
                stat_uid_override_fn=stat_uid_override_fn,
            )
            try:
                root_lstat = os.lstat(str(root_path))
            except OSError as exc:
                raise _map_open_dir_error(exc, str(root_path), is_root=True) from exc
            if stat.S_ISLNK(root_lstat.st_mode):
                raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlinked directory: {root_path}")
            if (int(root_lstat.st_dev), int(root_lstat.st_ino)) != (
                int(root_st.st_dev),
                int(root_st.st_ino),
            ):
                raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Storage root identity mismatch: {root_path}")

            cur_fd = root_fd
            cur_st = root_st
            cur_path = root_path

            for idx, seg in enumerate(segments):
                if "/" in seg or "\\" in seg or seg in ("", ".", ".."):
                    raise StorageLayoutError("INVALID_DIRECTORY_SEGMENT", f"Unsafe directory segment: {seg!r}")
                child_path = cur_path / seg
                try:
                    child_fd = os.open(seg, _open_flags_dir(), dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno == errno.ENOENT and missing_last_segment_ok and idx == len(segments) - 1:
                        yield None, child_path
                        return
                    raise _map_open_dir_error(
                        exc,
                        str(child_path),
                        is_root=False,
                        parent_dfd=cur_fd,
                        parent_path=cur_path,
                        segment=seg,
                    ) from exc

                opened_fds.append(child_fd)
                child_st = os.fstat(child_fd)
                seg_uid = segment_uids.get(seg) if segment_uids else expected_root_uid
                seg_forbidden = (segment_forbidden_mode_bits or {}).get(seg, 0)
                _verify_dir_stat_security(
                    child_st,
                    label=str(child_path),
                    expected_uid=seg_uid,
                    forbidden_mode_bits=seg_forbidden,
                    stat_uid_override_fn=stat_uid_override_fn,
                )

                # Confirm child link and ".." identity strictly through open descriptors (no Path.resolve())
                link_st = _stat_no_follow(cur_path, seg, dir_fd=cur_fd)
                if stat.S_ISLNK(link_st.st_mode):
                    raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlinked directory: {child_path}")
                if (int(link_st.st_dev), int(link_st.st_ino)) != (
                    int(child_st.st_dev),
                    int(child_st.st_ino),
                ):
                    raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Directory link swapped: {child_path}")

                dotdot_st = os.stat("..", dir_fd=child_fd, follow_symlinks=False)
                if (int(dotdot_st.st_dev), int(dotdot_st.st_ino)) != (int(cur_st.st_dev), int(cur_st.st_ino)):
                    raise StorageLayoutError(
                        "DIRECTORY_CONTAINMENT_MISMATCH",
                        f"Descriptor '..' mismatch inside {child_path}.",
                    )

                cur_fd = child_fd
                cur_st = child_st
                cur_path = child_path

            yield cur_fd, cur_path
            return
        finally:
            for fd in reversed(opened_fds):
                with contextlib.suppress(OSError):
                    os.close(fd)

    # Windows / non-dir_fd fallback (never used on Linux)
    try:
        root_lstat = os.lstat(str(root_path))
    except OSError as exc:
        raise _map_open_dir_error(exc, str(root_path), is_root=True) from exc
    _verify_dir_stat_security(
        root_lstat,
        label=str(root_path),
        expected_uid=expected_root_uid,
        stat_uid_override_fn=stat_uid_override_fn,
    )

    cur_path = root_path
    for idx, seg in enumerate(segments):
        if "/" in seg or "\\" in seg or seg in ("", ".", ".."):
            raise StorageLayoutError("INVALID_DIRECTORY_SEGMENT", f"Unsafe directory segment: {seg!r}")
        child_path = cur_path / seg
        try:
            child_st = os.lstat(str(child_path))
        except OSError as exc:
            if exc.errno == errno.ENOENT and missing_last_segment_ok and idx == len(segments) - 1:
                yield None, child_path
                return
            raise _map_open_dir_error(exc, str(child_path), is_root=False) from exc

        seg_uid = segment_uids.get(seg) if segment_uids else expected_root_uid
        _verify_dir_stat_security(
            child_st,
            label=str(child_path),
            expected_uid=seg_uid,
            stat_uid_override_fn=stat_uid_override_fn,
        )
        if child_path.resolve().parent != cur_path.resolve() or child_path.resolve().name != seg:
            raise StorageLayoutError("WRONG_DIRECTORY", f"Directory '{child_path}' escaped expected parent.")
        cur_path = child_path

    yield None, cur_path


def verify_storage_layout(
    config: WorkerConfig,
    *,
    expected_root_uid: Optional[int] = None,
    check_quarantine: bool = True,
    check_clean: bool = True,
    check_blocked: bool = True,
    check_tmp: bool = True,
    enforce_strict_modes: Optional[bool] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> None:
    """
    Strictly validate the worker storage layout without creating, chowning, or repairing
    any existing tampered directories or symlinks.
    """
    is_root = _is_posix_root()
    strict_modes = is_root if enforce_strict_modes is None else bool(enforce_strict_modes)
    eff_root_uid = expected_root_uid
    if eff_root_uid is None and os.name != "nt" and hasattr(os, "geteuid"):
        eff_root_uid = 0 if is_root else os.geteuid()

    root_forbidden = 0o002 if strict_modes else 0
    private_forbidden = 0o077 if strict_modes else 0
    clean_forbidden = 0o022 if strict_modes else 0
    quarantine_forbidden = 0o077 if strict_modes else 0

    with open_verified_dir_ctx(
        config.storage_root,
        (),
        expected_root_uid=eff_root_uid,
        root_forbidden_mode_bits=root_forbidden,
        stat_uid_override_fn=stat_uid_override_fn,
    ):
        pass

    if check_quarantine:
        # Note: in production VPS `quarantine/` is owned by `ubuntu` (not `root`),
        # so root worker checks non-symlink/dir/mode rather than requiring UID == 0.
        q_uid = None if is_root else eff_root_uid
        with open_verified_dir_ctx(
            config.storage_root,
            ("quarantine",),
            expected_root_uid=eff_root_uid,
            segment_uids={"quarantine": q_uid},
            root_forbidden_mode_bits=root_forbidden,
            segment_forbidden_mode_bits={"quarantine": quarantine_forbidden},
            stat_uid_override_fn=stat_uid_override_fn,
        ):
            pass

    if check_clean:
        with open_verified_dir_ctx(
            config.storage_root,
            ("clean",),
            expected_root_uid=eff_root_uid,
            segment_uids={"clean": eff_root_uid},
            root_forbidden_mode_bits=root_forbidden,
            segment_forbidden_mode_bits={"clean": clean_forbidden},
            stat_uid_override_fn=stat_uid_override_fn,
        ):
            pass

    if check_blocked:
        with open_verified_dir_ctx(
            config.storage_root,
            ("blocked",),
            expected_root_uid=eff_root_uid,
            segment_uids={"blocked": eff_root_uid},
            root_forbidden_mode_bits=root_forbidden,
            segment_forbidden_mode_bits={"blocked": private_forbidden},
            stat_uid_override_fn=stat_uid_override_fn,
        ):
            pass

    if check_tmp:
        for tmp_sub in ("staging", "receipts", "locks"):
            with open_verified_dir_ctx(
                config.storage_root,
                ("tmp", tmp_sub),
                expected_root_uid=eff_root_uid,
                segment_uids={"tmp": eff_root_uid, tmp_sub: eff_root_uid},
                root_forbidden_mode_bits=root_forbidden,
                segment_forbidden_mode_bits={"tmp": private_forbidden, tmp_sub: private_forbidden},
                stat_uid_override_fn=stat_uid_override_fn,
            ):
                pass


def _ensure_dir(path: Path, mode: int, *, gid: Optional[int] = None) -> None:
    """
    Create missing initial provisioning directory safely; NEVER repair or chmod/chown
    a pre-existing symlink or tampered directory.
    """
    if os.path.lexists(str(path)):
        lstat_res = os.lstat(str(path))
        if stat.S_ISLNK(lstat_res.st_mode):
            raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing pre-existing symlink directory: {path}")
        if not stat.S_ISDIR(lstat_res.st_mode):
            raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Refusing non-directory at path: {path}")
        # Verify open via O_DIRECTORY | O_NOFOLLOW and refuse silent repair of wrong owner/unsafe perms
        with open_verified_dir_ctx(path, ()):
            pass
        return

    path.mkdir(parents=False, exist_ok=False)
    if _supports_dir_fd():
        fd = os.open(str(path), _open_flags_dir())
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Created entry is not directory: {path}")
            if _is_posix_root():
                if gid is not None and hasattr(os, "fchown"):
                    os.fchown(fd, 0, gid)
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
    elif os.name != "nt":
        os.chmod(str(path), mode)


def ensure_worker_directories(config: WorkerConfig) -> None:
    """Explicit initial provisioning for worker directories (never mutates existing dirs)."""
    clean_gid = _resolve_clean_gid(config)
    config.storage_root.parent.mkdir(parents=True, exist_ok=True)
    _ensure_dir(config.storage_root, 0o755)
    if _is_posix_root():
        # Storage root must not be world-writable; refuse pre-existing unsafe permissions
        root_st = os.lstat(str(config.storage_root))
        _verify_dir_stat_security(root_st, label=str(config.storage_root), expected_uid=0, forbidden_mode_bits=0o002)

    if not os.path.lexists(str(config.quarantine_dir)):
        _ensure_dir(config.quarantine_dir, 0o700)
    else:
        verify_storage_layout(config, check_quarantine=True, check_clean=False, check_blocked=False, check_tmp=False)

    if not os.path.lexists(str(config.clean_dir)):
        _ensure_dir(config.clean_dir, 0o750, gid=clean_gid)
    else:
        verify_storage_layout(config, check_quarantine=False, check_clean=True, check_blocked=False, check_tmp=False)

    if not os.path.lexists(str(config.blocked_dir)):
        _ensure_dir(config.blocked_dir, 0o700)
    else:
        verify_storage_layout(config, check_quarantine=False, check_clean=False, check_blocked=True, check_tmp=False)

    if not os.path.lexists(str(config.tmp_dir)):
        _ensure_dir(config.tmp_dir, 0o700)
    for sub in (config.staging_dir, config.receipts_dir, config.locks_dir):
        if not os.path.lexists(str(sub)):
            _ensure_dir(sub, 0o700)
    verify_storage_layout(config)


@contextlib.contextmanager
def _open_dir_fd_ctx(dir_path: Path):
    if not _supports_dir_fd():
        yield None
        return
    try:
        fd = os.open(str(dir_path), _open_flags_dir())
    except OSError as exc:
        raise _map_open_dir_error(exc, str(dir_path), is_root=False) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise StorageLayoutError("INVALID_TARGET_DIRECTORY", f"Target '{dir_path}' is not a directory.")
        yield fd
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _stat_no_follow(dir_path: Path, name: str, *, dir_fd: Optional[int] = None) -> os.stat_result:
    if dir_fd is not None and _supports_dir_fd():
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    return os.lstat(str(dir_path / name))


def _open_regular_file_ro(
    dir_path: Path,
    name: str,
    *,
    dir_fd: Optional[int] = None,
) -> tuple[int, os.stat_result]:
    """Open `name` inside `dir_path` using `O_RDONLY | O_NOFOLLOW | O_CLOEXEC` and verify `S_ISREG`."""
    flags = _open_flags_ro_nofollow()
    if dir_fd is not None and _supports_dir_fd():
        fd = os.open(name, flags, dir_fd=dir_fd)
    else:
        target = dir_path / name
        st_pre = os.lstat(str(target))
        if stat.S_ISLNK(st_pre.st_mode):
            raise OSError(errno.ELOOP, "Symbolic link rejected", str(target))
        fd = os.open(str(target), flags)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SpecialFileError("Non-regular / special file rejected.")
        if int(st.st_nlink) != 1:
            raise HardLinkError(f"Hard-linked file rejected (st_nlink={st.st_nlink}).")
        return fd, st
    except Exception:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _stream_fd_sha256_and_size(fd: int) -> tuple[str, int]:
    """Compute SHA-256 and exact byte length directly from an already-opened regular FD."""
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
    return digest.hexdigest(), total


def compute_sha256_and_size(path: Path) -> tuple[str, int]:
    """Verify via `O_NOFOLLOW` + `fstat` and hash regular file safely."""
    with _open_dir_fd_ctx(path.parent) as dfd:
        fd, _ = _open_regular_file_ro(path.parent, path.name, dir_fd=dfd)
        try:
            return _stream_fd_sha256_and_size(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def check_regular_file(path: Path) -> Optional[str]:
    """Fail-closed `lstat` check: reject symlinks, FIFOs, sockets, devices, directories, hard links."""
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
    if int(st.st_nlink) != 1:
        return f"Hard-linked file rejected (st_nlink={st.st_nlink})."
    return None


def copy_open_fd_to_dir_atomic(
    in_fd: int,
    dest_dir: Path,
    temp_name: str,
    final_name: str,
    *,
    mode: int,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> tuple[Path, str, int]:
    """
    Stream bytes directly from verified `in_fd` into `dest_dir/{temp_name}` with fsync + permissions,
    then atomically `renameat` / `replace` onto `dest_dir/{final_name}`, computing SHA-256 & byte length.
    """
    tmp_path = dest_dir / temp_name
    final_path = dest_dir / final_name

    out_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    with _open_dir_fd_ctx(dest_dir) as dest_dfd:
        if dest_dfd is not None and _supports_dir_fd():
            out_fd = os.open(temp_name, out_flags, mode, dir_fd=dest_dfd)
        else:
            out_fd = os.open(str(tmp_path), out_flags, mode)

        digest = hashlib.sha256()
        total = 0
        try:
            os.lseek(in_fd, 0, os.SEEK_SET)
            while True:
                chunk = os.read(in_fd, 65536)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    view = view[written:]
            os.fsync(out_fd)

            if uid is not None or gid is not None:
                resolved_uid = uid if uid is not None else 0
                resolved_gid = gid if gid is not None else 0
                if chown_fn is not None:
                    chown_fn(tmp_path, resolved_uid, resolved_gid)
                elif _is_posix_root() and hasattr(os, "fchown"):
                    os.fchown(out_fd, resolved_uid, resolved_gid)

            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(out_fd, mode)
        except Exception:
            with contextlib.suppress(OSError):
                os.close(out_fd)
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        else:
            os.close(out_fd)

        if dest_dfd is not None and _supports_dir_fd():
            os.replace(temp_name, final_name, src_dir_fd=dest_dfd, dst_dir_fd=dest_dfd)
        else:
            os.replace(str(tmp_path), str(final_path))
        _fsync_dir_fd(dest_dfd, dest_dir)
        return final_path, digest.hexdigest(), total


def unlinkat_inode_verified(
    dir_path: Path,
    name: str,
    *,
    expected_dev_ino: tuple[int, int],
    dir_fd: Optional[int] = None,
) -> None:
    """
    Verify `(st_dev, st_ino)` matches `expected_dev_ino` (and `S_ISREG`) immediately before unlinking.
    Aborts without unlinking if an unexpected file swap or symlink occurred.
    """
    try:
        st = _stat_no_follow(dir_path, name, dir_fd=dir_fd)
    except FileNotFoundError:
        return

    if not stat.S_ISREG(st.st_mode):
        raise InodeMismatchError(
            f"Refusing unlink of non-regular file in {dir_path / name}"
        )
    if int(st.st_nlink) != 1:
        raise InodeMismatchError(
            f"Refusing unlink of hard-linked file in {dir_path / name} (st_nlink={st.st_nlink})"
        )
    actual_dev_ino = (int(st.st_dev), int(st.st_ino))
    if actual_dev_ino != expected_dev_ino:
        raise InodeMismatchError(
            f"Inode changed before unlink for {dir_path / name}: "
            f"expected={expected_dev_ino}, actual={actual_dev_ino}"
        )

    if dir_fd is not None and _supports_dir_fd():
        os.unlink(name, dir_fd=dir_fd)
        _fsync_dir_fd(dir_fd, dir_path)
    else:
        (dir_path / name).unlink(missing_ok=True)
        _fsync_dir_fd(None, dir_path)


def _move_file_to_blocked(
    src_dir: Path,
    src_name: str,
    blocked_dir: Path,
    dest_name: str,
    *,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> Path:
    """Copy `src_dir/src_name` via `O_NOFOLLOW` FD into `blocked/{dest_name}` (0600) and unlink source cleanly."""
    with _open_dir_fd_ctx(src_dir) as src_dfd:
        in_fd, st = _open_regular_file_ro(src_dir, src_name, dir_fd=src_dfd)
        src_dev_ino = (int(st.st_dev), int(st.st_ino))
        try:
            blocked_path, _, _ = copy_open_fd_to_dir_atomic(
                in_fd,
                blocked_dir,
                f".tmp.{dest_name}.{uuid.uuid4().hex}",
                dest_name,
                mode=0o600,
                uid=0,
                gid=0,
                chown_fn=chown_fn,
            )
        finally:
            with contextlib.suppress(OSError):
                os.close(in_fd)
        unlinkat_inode_verified(
            src_dir,
            src_name,
            expected_dev_ino=src_dev_ino,
            dir_fd=src_dfd,
        )
        return blocked_path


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
        "scanner_image_digest": scanner_image,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reason_code": reason_code,
        "malware_signature": malware_signature,
    }


def write_receipt_atomic(config: WorkerConfig, receipt: dict[str, Any]) -> Path:
    """Atomically write and fsync durable receipt JSON inside verified `tmp/receipts/`."""
    attachment_id = receipt["attachment_id"]
    tmp_name = f".tmp.{attachment_id}.{uuid.uuid4().hex}.json"
    final_name = f"{attachment_id}.json"
    encoded = (json.dumps(receipt, sort_keys=True) + "\n").encode("utf-8")

    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    eff_uid = 0 if _is_posix_root() else (os.geteuid() if (os.name != "nt" and hasattr(os, "geteuid")) else None)
    with open_verified_dir_ctx(
        config.storage_root,
        ("tmp", "receipts"),
        expected_root_uid=eff_uid,
        segment_uids={"tmp": eff_uid, "receipts": eff_uid},
    ) as (rdfd, receipts_dir):
        tmp_path = receipts_dir / tmp_name
        receipt_path = receipts_dir / final_name
        if rdfd is not None and _supports_dir_fd():
            fd = os.open(tmp_name, flags, 0o600, dir_fd=rdfd)
        else:
            fd = os.open(str(tmp_path), flags, 0o600)
        try:
            view = memoryview(encoded)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
            if _is_posix_root() and hasattr(os, "fchown"):
                os.fchown(fd, 0, 0)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            if rdfd is not None and _supports_dir_fd():
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=rdfd)
            else:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise
        else:
            os.close(fd)

        if rdfd is not None and _supports_dir_fd():
            os.replace(tmp_name, final_name, src_dir_fd=rdfd, dst_dir_fd=rdfd)
        else:
            os.replace(str(tmp_path), str(receipt_path))
        _fsync_dir_fd(rdfd, receipts_dir)
    return receipt_path


def _validate_receipt_dict(data: Any, attachment_id: str) -> Optional[str]:
    if not isinstance(data, dict):
        return "Receipt JSON payload must be an object."
    if data.get("protocol_version") != PROTOCOL_VERSION:
        return "Receipt protocol_version mismatch."
    if data.get("attachment_id") != attachment_id:
        return "Receipt attachment_id does not match target attachment."
    if data.get("verdict") not in {"clean", "blocked"}:
        return "Receipt verdict invalid."
    if not isinstance(data.get("sha256"), str) or not _SHA256_RE.match(data["sha256"]):
        return "Receipt sha256 invalid."
    if type(data.get("size_bytes")) is not int or data["size_bytes"] <= 0:
        return "Receipt size_bytes invalid."
    digest_field = data.get("scanner_image_digest") or data.get("scanner_image")
    if not isinstance(digest_field, str) or not digest_field.strip():
        return "Receipt scanner_image_digest missing."
    return None


def read_verified_receipt_at_fd(
    receipts_dir: Path,
    receipts_dfd: Optional[int],
    *,
    attachment_id: str,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[tuple[int, int]]]:
    """
    Read and validate durable receipt JSON strictly through `receipts_dfd`.

    Returns `(None, None)` ONLY when the receipt file does not exist (`ENOENT`).
    Raises `StorageLayoutError` fail-closed on symlink, special file, ownership mismatch,
    read failure, corrupt JSON, or mismatched receipt schema/attachment identity.
    """
    uid = validate_uuid4_strict(attachment_id, "attachment_id")
    receipt_name = f"{uid}.json"
    try:
        lstat_entry = _stat_no_follow(receipts_dir, receipt_name, dir_fd=receipts_dfd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, None
        raise StorageLayoutError(
            "RECEIPT_IDENTITY_MISMATCH",
            f"Unable to stat receipt tmp/receipts/{receipt_name}: {exc}",
        ) from exc

    if stat.S_ISLNK(lstat_entry.st_mode):
        raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlink receipt tmp/receipts/{receipt_name}")
    if not stat.S_ISREG(lstat_entry.st_mode):
        raise StorageLayoutError(
            "SPECIAL_FILE_REJECTED",
            f"Refusing non-regular receipt tmp/receipts/{receipt_name}",
        )
    if int(lstat_entry.st_nlink) != 1:
        raise StorageLayoutError(
            "HARDLINK_REJECTED",
            f"Refusing hard-linked receipt tmp/receipts/{receipt_name} (st_nlink={lstat_entry.st_nlink})",
        )

    try:
        fd, st = _open_regular_file_ro(receipts_dir, receipt_name, dir_fd=receipts_dfd)
    except HardLinkError as exc:
        raise StorageLayoutError(
            "HARDLINK_REJECTED",
            f"Refusing hard-linked receipt tmp/receipts/{receipt_name}: {exc}",
        ) from exc
    except SpecialFileError as exc:
        raise StorageLayoutError(
            "SPECIAL_FILE_REJECTED",
            f"Refusing non-regular receipt tmp/receipts/{receipt_name}: {exc}",
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StorageLayoutError("SYMLINK_REJECTED", f"Refusing symlink receipt tmp/receipts/{receipt_name}") from exc
        if exc.errno == errno.ENOENT:
            return None, None
        raise StorageLayoutError(
            "RECEIPT_IDENTITY_MISMATCH",
            f"Cannot safely open receipt tmp/receipts/{receipt_name}: {exc}",
        ) from exc

    try:
        if expected_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
            actual_uid = _stat_uid_value(st, stat_uid_override_fn)
            if actual_uid != int(expected_uid):
                raise StorageLayoutError(
                    "FILE_OWNERSHIP_MISMATCH",
                    f"Receipt tmp/receipts/{receipt_name} owner UID {actual_uid} != expected UID {expected_uid}.",
                )
        dev_ino = (int(st.st_dev), int(st.st_ino))
        chunks = []
        while True:
            c = os.read(fd, 65536)
            if not c:
                break
            chunks.append(c)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)

    try:
        raw = b"".join(chunks).decode("utf-8")
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StorageLayoutError(
            "RECEIPT_IDENTITY_MISMATCH",
            f"Receipt tmp/receipts/{receipt_name} is corrupt: {exc}",
        ) from exc

    err = _validate_receipt_dict(data, uid)
    if err:
        raise StorageLayoutError("RECEIPT_IDENTITY_MISMATCH", err)

    return data, dev_ino


def read_verified_receipt(
    config: WorkerConfig, *, attachment_id: str
) -> Optional[dict[str, Any]]:
    """Read and validate durable receipt JSON; returns None if missing, symlinked, or corrupt."""
    eff_uid = 0 if _is_posix_root() else (os.geteuid() if (os.name != "nt" and hasattr(os, "geteuid")) else None)
    try:
        with open_verified_dir_ctx(
            config.storage_root,
            ("tmp", "receipts"),
            expected_root_uid=eff_uid,
            segment_uids={"tmp": eff_uid, "receipts": eff_uid},
        ) as (rdfd, receipts_dir):
            data, _ = read_verified_receipt_at_fd(
                receipts_dir,
                rdfd,
                attachment_id=attachment_id,
                expected_uid=eff_uid,
            )
            return data
    except (StorageLayoutError, ProtocolValidationError, OSError):
        return None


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
        "--alert-broken=yes",
        "--follow-file-symlinks=0",
        "--follow-dir-symlinks=0",
        f"--max-filesize={config.max_size_bytes}",
        f"--max-scansize={config.archive_max_scansize}",
        f"--max-files={config.archive_max_files}",
        f"--max-recursion={config.archive_max_recursion}",
        f"--max-scantime={config.max_scantime_ms}",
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
    if "BROKEN" in sig_upper:
        return "ARCHIVE_BROKEN_BLOCKED"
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
    """Execute one-shot isolated `clamscan` container and reap container on timeout or cancellation."""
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

    async def _reap_container() -> None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        while True:
            try:
                await asyncio.shield(proc.wait())
                break
            except asyncio.CancelledError:
                continue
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
        await _reap_container()
        return ContainerRunResult(
            exit_code=2,
            stdout="",
            stderr="clamscan container timed out",
            timed_out=True,
        )
    except asyncio.CancelledError:
        await _reap_container()
        raise


def _open_verified_lock_fd(
    config: WorkerConfig,
    attachment_id: str,
    *,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> tuple[int, tuple[int, int]]:
    """
    Validate `attachment_id`, verify `storage_root -> tmp -> locks` via directory FDs,
    and open `locks/{uid}.lock` with `O_NOFOLLOW` + regular-file + UID checks.
    Never silently creates/repairs missing lock directories.
    """
    uid = validate_uuid4_strict(attachment_id, "attachment_id")
    eff_uid = expected_uid
    if eff_uid is None and os.name != "nt" and hasattr(os, "geteuid"):
        eff_uid = 0 if _is_posix_root() else os.geteuid()

    strict_modes = _is_posix_root()
    with open_verified_dir_ctx(
        config.storage_root,
        ("tmp", "locks"),
        expected_root_uid=eff_uid,
        segment_uids={"tmp": eff_uid, "locks": eff_uid},
        root_forbidden_mode_bits=0o002 if strict_modes else 0,
        segment_forbidden_mode_bits={"tmp": 0o077, "locks": 0o077} if strict_modes else None,
        stat_uid_override_fn=stat_uid_override_fn,
    ) as (locks_dfd, locks_dir):
        lock_name = f"{uid}.lock"
        lock_path = locks_dir / lock_name
        try:
            l_st = _stat_no_follow(locks_dir, lock_name, dir_fd=locks_dfd)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise StorageLayoutError("LOCK_STAT_FAILED", f"Failed inspecting lock {lock_name}: {exc}") from exc
        else:
            if stat.S_ISLNK(l_st.st_mode):
                raise StorageLayoutError("LOCK_SYMLINK_REJECTED", f"Refusing symlinked lock file: {lock_name}")
            if not stat.S_ISREG(l_st.st_mode):
                raise StorageLayoutError("LOCK_SPECIAL_FILE_REJECTED", f"Refusing non-regular lock file: {lock_name}")
            if int(l_st.st_nlink) != 1:
                raise StorageLayoutError(
                    "LOCK_HARDLINK_REJECTED",
                    f"Refusing hard-linked lock file (st_nlink={l_st.st_nlink}): {lock_name}",
                )
            if eff_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
                actual_uid = _stat_uid_value(l_st, stat_uid_override_fn)
                if actual_uid != int(eff_uid):
                    raise StorageLayoutError(
                        "FILE_OWNERSHIP_MISMATCH",
                        f"File 'tmp/locks/{lock_name}' owner UID {actual_uid} != expected UID {eff_uid}.",
                    )

        open_flags = (
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            if locks_dfd is not None and _supports_dir_fd():
                fd = os.open(lock_name, open_flags, 0o600, dir_fd=locks_dfd)
            else:
                fd = os.open(str(lock_path), open_flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise StorageLayoutError("LOCK_SYMLINK_REJECTED", f"Refusing symlinked lock file: {lock_name}") from exc
            if exc.errno in (errno.EISDIR, errno.ENXIO):
                raise StorageLayoutError("LOCK_SPECIAL_FILE_REJECTED", f"Refusing non-regular lock file: {lock_name}") from exc
            raise StorageLayoutError("LOCK_OPEN_FAILED", f"Cannot safely open lock {lock_name}: {exc}") from exc

        try:
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise StorageLayoutError("LOCK_SPECIAL_FILE_REJECTED", "Opened lock descriptor is not a regular file.")
            if int(st_fd.st_nlink) != 1:
                raise StorageLayoutError(
                    "LOCK_HARDLINK_REJECTED",
                    f"Opened lock descriptor is hard-linked (st_nlink={st_fd.st_nlink}).",
                )
            if eff_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
                actual_uid = _stat_uid_value(st_fd, stat_uid_override_fn)
                if actual_uid != int(eff_uid):
                    raise StorageLayoutError(
                        "FILE_OWNERSHIP_MISMATCH",
                        f"File 'tmp/locks/{lock_name}' owner UID {actual_uid} != expected UID {eff_uid}.",
                    )
            if _is_posix_root() and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            return fd, (int(st_fd.st_dev), int(st_fd.st_ino))
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise


def _try_lock_fd(fd: int) -> bool:
    """Attempt non-blocking exclusive lock on open lock descriptor."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if msvcrt is not None:  # pragma: no cover - Windows locking
        try:
            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return True


def _verify_locked_fd_identity(
    config: WorkerConfig,
    uid: str,
    expected_dev_ino: tuple[int, int],
    *,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> None:
    eff_uid = expected_uid
    if eff_uid is None and os.name != "nt" and hasattr(os, "geteuid"):
        eff_uid = 0 if _is_posix_root() else os.geteuid()
    with open_verified_dir_ctx(
        config.storage_root,
        ("tmp", "locks"),
        expected_root_uid=eff_uid,
        segment_uids={"tmp": eff_uid, "locks": eff_uid},
        stat_uid_override_fn=stat_uid_override_fn,
    ) as (locks_dfd, locks_dir):
        st_live = _stat_no_follow(locks_dir, f"{uid}.lock", dir_fd=locks_dfd)
        if not stat.S_ISREG(st_live.st_mode):
            raise StorageLayoutError("LOCK_SPECIAL_FILE_REJECTED", "Lock file became non-regular after locking.")
        if int(st_live.st_nlink) != 1:
            raise StorageLayoutError(
                "LOCK_HARDLINK_REJECTED",
                f"Lock file became hard-linked after locking (st_nlink={st_live.st_nlink}).",
            )
        if (int(st_live.st_dev), int(st_live.st_ino)) != expected_dev_ino:
            raise StorageLayoutError(
                "LOCK_INODE_MISMATCH",
                f"Lock inode for {uid}.lock changed during lock acquisition.",
            )


def _unlock_and_close_lock_fd(fd: int, locked: bool) -> None:
    """Unlock and close persistent lock FD atomically (never unlinks `.lock` file)."""
    try:
        if locked:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows locking
                with contextlib.suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def acquire_attachment_lock_nonblocking(
    config: WorkerConfig,
    attachment_id: str,
    *,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
):
    """
    Shared non-blocking exclusive lock protocol used by cleanup helper.
    Fails closed if `storage_root/tmp/locks` cannot be verified or active lock is held.
    """
    uid = validate_uuid4_strict(attachment_id, "attachment_id")
    fd, dev_ino = _open_verified_lock_fd(
        config,
        uid,
        expected_uid=expected_uid,
        stat_uid_override_fn=stat_uid_override_fn,
    )
    locked = False
    try:
        if not _try_lock_fd(fd):
            raise StorageLayoutError(
                "ACTIVE_SCAN_LOCK_HELD",
                f"Attachment {uid} lock is currently held by active scan/worker.",
            )
        locked = True
        _verify_locked_fd_identity(
            config,
            uid,
            dev_ino,
            expected_uid=expected_uid,
            stat_uid_override_fn=stat_uid_override_fn,
        )
        yield True
    finally:
        _unlock_and_close_lock_fd(fd, locked)


@contextlib.asynccontextmanager
async def acquire_attachment_lock(config: WorkerConfig, attachment_id: str):
    """
    Coordinate exclusive lock per attachment across tasks AND external processes.
    - Non-blocking `LOCK_EX | LOCK_NB` polling avoids stalling the event loop or stranding
      blocked OS lock threads on cancellation.
    - Cancellation in `finally:` shields unlock+close so lock release is atomic and never
      releases `task_lock` while scan/unlock cleanup is still executing.
    - Persistent lock inodes are never deleted.
    """
    uid = validate_uuid4_strict(attachment_id, "attachment_id")
    task_lock = _PROCESS_LOCKS.get(uid)
    if task_lock is None:
        task_lock = asyncio.Lock()
        _PROCESS_LOCKS[uid] = task_lock

    await task_lock.acquire()
    fd: Optional[int] = None
    locked = False
    try:
        fd, dev_ino = await asyncio.to_thread(_open_verified_lock_fd, config, uid)
        while True:
            if await asyncio.to_thread(_try_lock_fd, fd):
                locked = True
                break
            await asyncio.sleep(0.02)

        await asyncio.to_thread(_verify_locked_fd_identity, config, uid, dev_ino)
        yield
    finally:
        pending_cancel: Optional[BaseException] = None
        if fd is not None:
            while True:
                try:
                    await asyncio.shield(
                        asyncio.to_thread(_unlock_and_close_lock_fd, fd, locked)
                    )
                    break
                except asyncio.CancelledError as exc:
                    pending_cancel = exc
        task_lock.release()
        if pending_cancel is not None:
            raise pending_cancel


def _format_response(
    req: ScanRequest,
    *,
    verdict: str,
    retryable: bool,
    reason_code: str,
    scanner_image_digest: Optional[str] = None,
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
        "scanner_image_digest": scanner_image_digest,
        "detail": detail,
    }


def _cleanup_dir_tree(target_dir: Path) -> None:
    if not target_dir.exists():
        return
    for item in target_dir.rglob("*"):
        with contextlib.suppress(OSError):
            os.chmod(str(item), 0o700 if item.is_dir() else 0o600)
    with contextlib.suppress(OSError):
        os.chmod(str(target_dir), 0o700)
    with contextlib.suppress(OSError):
        shutil.rmtree(str(target_dir), ignore_errors=True)


def _cleanup_orphaned_staging_and_temps(config: WorkerConfig) -> dict[str, int]:
    """Remove orphaned `tmp/staging/*`, `clean/.tmp.*`, and `blocked/.tmp.*` entries not actively held."""
    cleaned_staging = 0
    cleaned_clean_tmps = 0
    cleaned_blocked_tmps = 0

    if config.staging_dir.exists():
        for entry in list(config.staging_dir.iterdir()):
            if entry.name in _ACTIVE_STAGING_REQUESTS:
                continue
            if entry.is_dir() and not entry.is_symlink():
                _cleanup_dir_tree(entry)
                cleaned_staging += 1
            else:
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)
                    cleaned_staging += 1

    if config.clean_dir.exists():
        for entry in list(config.clean_dir.iterdir()):
            if entry.name.startswith(".tmp."):
                req_suffix = entry.name[len(".tmp.") :]
                if req_suffix in _ACTIVE_STAGING_REQUESTS:
                    continue
                with contextlib.suppress(OSError):
                    if entry.is_dir() and not entry.is_symlink():
                        _cleanup_dir_tree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                    cleaned_clean_tmps += 1

    if config.blocked_dir.exists():
        for entry in list(config.blocked_dir.iterdir()):
            if entry.name.startswith(".tmp."):
                req_suffix = entry.name[len(".tmp.") :]
                if req_suffix in _ACTIVE_STAGING_REQUESTS:
                    continue
                with contextlib.suppress(OSError):
                    if entry.is_dir() and not entry.is_symlink():
                        _cleanup_dir_tree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                    cleaned_blocked_tmps += 1

    return {
        "cleaned_staging": cleaned_staging,
        "cleaned_clean_tmps": cleaned_clean_tmps,
        "cleaned_blocked_tmps": cleaned_blocked_tmps,
    }


def _cleanup_abandoned_locks(config: WorkerConfig) -> int:
    """
    Persistent lock policy: attachment `.lock` files are never deleted during live
    worker startup or recovery to prevent POSIX `flock()` inode-split races.
    """
    return 0


def recover_worker_state(
    config: WorkerConfig,
    *,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
    cleanup_abandoned_locks: bool = True,
) -> dict[str, int]:
    """
    Startup & on-demand crash recovery:
    1. Strictly validates existing storage layout via `verify_storage_layout` (never creates
       missing directories or silently repairs tampered ownership/permissions).
    2. Cleans orphaned `tmp/staging/*`, `clean/.tmp.*`, and `blocked/.tmp.*` entries while
       retaining persistent `.lock` inodes permanently.
    3. Audits every file in `clean/`: moves any artifact without a valid, parseable `clean` receipt
       matching its exact on-disk `sha256` & `size_bytes` out to `blocked/unverified_<attachment_id>`.
    """
    verify_storage_layout(config)
    counts = _cleanup_orphaned_staging_and_temps(config)
    counts["cleaned_locks"] = 0
    quarantined_unverified = 0

    if config.clean_dir.exists():
        for entry in list(config.clean_dir.iterdir()):
            if entry.name.startswith(".tmp."):
                continue

            dest_name = f"unverified_{re.sub(r'[^a-zA-Z0-9._-]', '_', entry.name)[:120]}"
            try:
                st_entry = os.lstat(str(entry))
            except OSError:
                continue

            if (
                stat.S_ISLNK(st_entry.st_mode)
                or not stat.S_ISREG(st_entry.st_mode)
                or int(st_entry.st_nlink) != 1
            ):
                with contextlib.suppress(OSError):
                    if stat.S_ISDIR(st_entry.st_mode) and not stat.S_ISLNK(st_entry.st_mode):
                        _cleanup_dir_fd_target = entry
                        _cleanup_dir_tree(_cleanup_dir_fd_target)
                    else:
                        entry.unlink(missing_ok=True)
                quarantined_unverified += 1
                continue

            if not _is_canonical_uuid4(entry.name):
                with contextlib.suppress(OSError):
                    _move_file_to_blocked(
                        config.clean_dir, entry.name, config.blocked_dir, dest_name, chown_fn=chown_fn
                    )
                quarantined_unverified += 1
                continue

            receipt = read_verified_receipt(config, attachment_id=entry.name)
            try:
                disk_sha, disk_size = compute_sha256_and_size(entry)
            except OSError:
                with contextlib.suppress(OSError):
                    _move_file_to_blocked(
                        config.clean_dir, entry.name, config.blocked_dir, dest_name, chown_fn=chown_fn
                    )
                quarantined_unverified += 1
                continue

            receipt_valid = (
                receipt is not None
                and receipt.get("verdict") == "clean"
                and receipt.get("sha256") == disk_sha
                and receipt.get("size_bytes") == disk_size
            )
            if not receipt_valid:
                logger.warning(
                    "Audit moving unverified clean/%s to blocked/%s (missing/mismatched receipt)",
                    entry.name,
                    dest_name,
                )
                _move_file_to_blocked(
                    config.clean_dir,
                    entry.name,
                    config.blocked_dir,
                    dest_name,
                    chown_fn=chown_fn,
                )
                quarantined_unverified += 1

    counts["quarantined_unverified"] = quarantined_unverified
    return counts


async def process_scan_request(
    config: WorkerConfig,
    req: ScanRequest,
    *,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]] = run_isolated_clamscan,
    chown_fn: Optional[Callable[[Path, int, int], None]] = None,
) -> dict[str, Any]:
    """Process one attachment scan request via the Protocol v2.0 14-step TOCTOU-safe pipeline."""
    image_err = validate_pinned_image_ref(config.clamav_image)
    if image_err:
        return _format_response(
            req,
            verdict="error",
            retryable=True,
            reason_code="UNPINNED_SCANNER_IMAGE",
            detail=image_err,
        )

    clean_gid = _resolve_clean_gid(config)
    quarantine_path = config.quarantine_dir / req.attachment_id
    clean_path = config.clean_dir / req.attachment_id
    blocked_path = config.blocked_dir / req.attachment_id
    stage_request_dir = config.staging_dir / req.request_id

    try:
        async with acquire_attachment_lock(config, req.attachment_id):
            _cleanup_orphaned_staging_and_temps(config)

            # Step 2: Check durable receipt + clean/{id} for idempotent replay; never serve unverified files
            receipt = read_verified_receipt(config, attachment_id=req.attachment_id)
            if check_regular_file(clean_path) is None:
                try:
                    clean_sha, clean_size = compute_sha256_and_size(clean_path)
                except OSError:
                    clean_sha, clean_size = "", 0

                receipt_digest = (
                    (receipt.get("scanner_image_digest") or receipt.get("scanner_image"))
                    if receipt
                    else None
                )
                if (
                    receipt is not None
                    and receipt.get("verdict") == "clean"
                    and clean_sha == req.expected_sha256
                    and clean_size == req.expected_size_bytes
                    and receipt.get("sha256") == clean_sha
                    and receipt.get("size_bytes") == clean_size
                    and bool(receipt_digest)
                ):
                    if check_regular_file(quarantine_path) is None:
                        with contextlib.suppress(OSError):
                            with _open_dir_fd_ctx(config.quarantine_dir) as qdfd:
                                q_st = _stat_no_follow(config.quarantine_dir, req.attachment_id, dir_fd=qdfd)
                                unlinkat_inode_verified(
                                    config.quarantine_dir,
                                    req.attachment_id,
                                    expected_dev_ino=(int(q_st.st_dev), int(q_st.st_ino)),
                                    dir_fd=qdfd,
                                )
                    return _format_response(
                        req,
                        verdict="clean",
                        retryable=False,
                        reason_code="CLEAN",
                        scanner_image_digest=str(receipt_digest),
                        verified_sha256=clean_sha,
                        verified_size_bytes=clean_size,
                        detail="Verified existing clean artifact and durable receipt.",
                    )

                # Unreceipted or mismatched clean/ artifact MUST be quarantined immediately before proceeding
                logger.warning(
                    "Quarantining unverified/corrupt clean/%s to blocked/unverified_%s",
                    req.attachment_id,
                    req.attachment_id,
                )
                _move_file_to_blocked(
                    config.clean_dir,
                    req.attachment_id,
                    config.blocked_dir,
                    f"unverified_{req.attachment_id}",
                    chown_fn=chown_fn,
                )

            # Clean non-regular entries in clean/{id} (e.g. symlink injected into clean) via verified clean FD
            elif os.path.lexists(str(clean_path)):
                eff_uid = 0 if _is_posix_root() else (os.geteuid() if (os.name != "nt" and hasattr(os, "geteuid")) else None)
                with open_verified_dir_ctx(
                    config.storage_root,
                    ("clean",),
                    expected_root_uid=eff_uid,
                    segment_uids={"clean": eff_uid},
                ) as (cdfd, _clean_dir_verified):
                    if cdfd is not None and _supports_dir_fd():
                        os.unlink(req.attachment_id, dir_fd=cdfd)
                    else:
                        clean_path.unlink(missing_ok=True)

            # Step 3: Idempotent / recovery check for already-blocked artifact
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

                if check_regular_file(quarantine_path) is None:
                    with contextlib.suppress(OSError):
                        with _open_dir_fd_ctx(config.quarantine_dir) as qdfd:
                            q_st = _stat_no_follow(config.quarantine_dir, req.attachment_id, dir_fd=qdfd)
                            unlinkat_inode_verified(
                                config.quarantine_dir,
                                req.attachment_id,
                                expected_dev_ino=(int(q_st.st_dev), int(q_st.st_ino)),
                                dir_fd=qdfd,
                            )
                return _format_response(
                    req,
                    verdict="blocked",
                    retryable=False,
                    reason_code=reason,
                    scanner_image_digest=config.clamav_image,
                    malware_signature=sig,
                    verified_sha256=blk_sha,
                    verified_size_bytes=blk_size,
                    detail="Attachment is blocked.",
                )

            # Step 4: Open quarantine/{id} via O_DIRECTORY + O_RDONLY|O_NOFOLLOW|O_CLOEXEC, verify fstat & record (dev, ino)
            _ACTIVE_STAGING_REQUESTS.add(req.request_id)
            try:
                with _open_dir_fd_ctx(config.quarantine_dir) as qdfd:
                    try:
                        q_fd, q_st = _open_regular_file_ro(
                            config.quarantine_dir,
                            req.attachment_id,
                            dir_fd=qdfd,
                        )
                    except HardLinkError as exc:
                        return _format_response(
                            req,
                            verdict="error",
                            retryable=False,
                            reason_code="QUARANTINE_HARDLINK_REJECTED",
                            detail=f"Quarantine hard-linked file rejected ({exc}).",
                        )
                    except SpecialFileError as exc:
                        return _format_response(
                            req,
                            verdict="error",
                            retryable=False,
                            reason_code="QUARANTINE_SPECIAL_FILE_REJECTED",
                            detail=f"Quarantine special/non-regular file rejected ({exc}).",
                        )
                    except OSError as exc:
                        if exc.errno in (errno.ELOOP,):
                            return _format_response(
                                req,
                                verdict="error",
                                retryable=False,
                                reason_code="QUARANTINE_SYMLINK_REJECTED",
                                detail="Quarantine entry is a symlink and was rejected (O_NOFOLLOW).",
                            )
                        return _format_response(
                            req,
                            verdict="error",
                            retryable=False,
                            reason_code="QUARANTINE_FILE_MISSING",
                            detail=f"Quarantine file unavailable ({exc}).",
                        )

                    q_dev_ino = (int(q_st.st_dev), int(q_st.st_ino))
                    q_fstat_size = int(q_st.st_size)

                    # Step 5: Stream verified FD into verified tmp/staging/<request_id>/payload (0700 dir, 0640 file, 0:CLAMAV_GID)
                    eff_uid = 0 if _is_posix_root() else (os.geteuid() if (os.name != "nt" and hasattr(os, "geteuid")) else None)
                    with open_verified_dir_ctx(
                        config.storage_root,
                        ("tmp", "staging"),
                        expected_root_uid=eff_uid,
                        segment_uids={"tmp": eff_uid, "staging": eff_uid},
                    ) as (st_dfd, _staging_dir):
                        if st_dfd is not None and _supports_dir_fd():
                            try:
                                os.mkdir(req.request_id, 0o700, dir_fd=st_dfd)
                            except FileExistsError:
                                pass
                        else:
                            stage_request_dir.mkdir(parents=False, exist_ok=True)
                    with open_verified_dir_ctx(
                        config.storage_root,
                        ("tmp", "staging", req.request_id),
                        expected_root_uid=eff_uid,
                        segment_uids={"tmp": eff_uid, "staging": eff_uid, req.request_id: eff_uid},
                    ):
                        pass

                    try:
                        payload_path, staged_sha, staged_size = copy_open_fd_to_dir_atomic(
                            q_fd,
                            stage_request_dir,
                            ".tmp.payload",
                            "payload",
                            mode=0o640,
                            uid=0,
                            gid=config.clamav_gid,
                            chown_fn=chown_fn,
                        )
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(q_fd)

                    if (
                        q_fstat_size != req.expected_size_bytes
                        or staged_size != req.expected_size_bytes
                        or staged_sha != req.expected_sha256
                    ):
                        # Quarantined file fails integrity check -> block corrupted evidence & unlink verified inode
                        with _open_dir_fd_ctx(stage_request_dir) as sdfd:
                            s_fd, _ = _open_regular_file_ro(stage_request_dir, "payload", dir_fd=sdfd)
                            try:
                                copy_open_fd_to_dir_atomic(
                                    s_fd,
                                    config.blocked_dir,
                                    f".tmp.{req.request_id}",
                                    req.attachment_id,
                                    mode=0o600,
                                    uid=0,
                                    gid=0,
                                    chown_fn=chown_fn,
                                )
                            finally:
                                with contextlib.suppress(OSError):
                                    os.close(s_fd)

                        corrupt_receipt = build_receipt_payload(
                            attachment_id=req.attachment_id,
                            request_id=req.request_id,
                            sha256=staged_sha,
                            size_bytes=staged_size,
                            verdict="blocked",
                            scanner_image=config.clamav_image,
                            reason_code="QUARANTINE_INTEGRITY_MISMATCH",
                            malware_signature=None,
                        )
                        write_receipt_atomic(config, corrupt_receipt)
                        unlinkat_inode_verified(
                            config.quarantine_dir,
                            req.attachment_id,
                            expected_dev_ino=q_dev_ino,
                            dir_fd=qdfd,
                        )
                        return _format_response(
                            req,
                            verdict="blocked",
                            retryable=False,
                            reason_code="QUARANTINE_INTEGRITY_MISMATCH",
                            scanner_image_digest=config.clamav_image,
                            verified_sha256=staged_sha,
                            verified_size_bytes=staged_size,
                            detail="Quarantine file hash/size mismatched expected metadata and was blocked.",
                        )

                    # Step 6: Execute isolated one-shot clamscan container BEFORE touching clean/
                    scan_res = await scan_runner(
                        config,
                        payload_host_path=payload_path,
                        request_id=req.request_id,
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
                        with _open_dir_fd_ctx(stage_request_dir) as sdfd:
                            s_fd, _ = _open_regular_file_ro(stage_request_dir, "payload", dir_fd=sdfd)
                            try:
                                copy_open_fd_to_dir_atomic(
                                    s_fd,
                                    config.blocked_dir,
                                    f".tmp.{req.request_id}",
                                    req.attachment_id,
                                    mode=0o600,
                                    uid=0,
                                    gid=0,
                                    chown_fn=chown_fn,
                                )
                            finally:
                                with contextlib.suppress(OSError):
                                    os.close(s_fd)

                        blk_receipt = build_receipt_payload(
                            attachment_id=req.attachment_id,
                            request_id=req.request_id,
                            sha256=staged_sha,
                            size_bytes=staged_size,
                            verdict="blocked",
                            scanner_image=config.clamav_image,
                            reason_code=reason,
                            malware_signature=sig,
                        )
                        write_receipt_atomic(config, blk_receipt)
                        unlinkat_inode_verified(
                            config.quarantine_dir,
                            req.attachment_id,
                            expected_dev_ino=q_dev_ino,
                            dir_fd=qdfd,
                        )
                        return _format_response(
                            req,
                            verdict="blocked",
                            retryable=False,
                            reason_code=reason,
                            scanner_image_digest=config.clamav_image,
                            malware_signature=sig,
                            verified_sha256=staged_sha,
                            verified_size_bytes=staged_size,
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

                    # Step 10 (Exit 0): Re-verify staged payload FD before promotion into clean/
                    with _open_dir_fd_ctx(stage_request_dir) as sdfd:
                        s_fd, s_st = _open_regular_file_ro(stage_request_dir, "payload", dir_fd=sdfd)
                        try:
                            recheck_sha, recheck_size = _stream_fd_sha256_and_size(s_fd)
                            if (
                                int(s_st.st_size) != req.expected_size_bytes
                                or recheck_size != req.expected_size_bytes
                                or recheck_sha != req.expected_sha256
                            ):
                                return _format_response(
                                    req,
                                    verdict="error",
                                    retryable=True,
                                    reason_code="STAGED_ARTIFACT_INTEGRITY_MISMATCH",
                                    detail="Staged artifact mutated after scan; refusing promotion.",
                                )

                            # Step 11: Write clean/.tmp.<request_id> (0640, 0:UBUNTU_GID, fsync) -> renameat clean/{id}
                            _, promoted_sha, promoted_size = copy_open_fd_to_dir_atomic(
                                s_fd,
                                config.clean_dir,
                                f".tmp.{req.request_id}",
                                req.attachment_id,
                                mode=0o640,
                                uid=0,
                                gid=clean_gid,
                                chown_fn=chown_fn,
                            )
                        finally:
                            with contextlib.suppress(OSError):
                                os.close(s_fd)

                    # Step 12: Independent O_NOFOLLOW verification of promoted clean/{id}
                    verified_clean_sha, verified_clean_size = compute_sha256_and_size(clean_path)
                    if (
                        verified_clean_sha != req.expected_sha256
                        or verified_clean_size != req.expected_size_bytes
                    ):
                        _move_file_to_blocked(
                            config.clean_dir,
                            req.attachment_id,
                            config.blocked_dir,
                            req.attachment_id,
                            chown_fn=chown_fn,
                        )
                        corrupt_receipt = build_receipt_payload(
                            attachment_id=req.attachment_id,
                            request_id=req.request_id,
                            sha256=verified_clean_sha,
                            size_bytes=verified_clean_size,
                            verdict="blocked",
                            scanner_image=config.clamav_image,
                            reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                            malware_signature=None,
                        )
                        write_receipt_atomic(config, corrupt_receipt)
                        unlinkat_inode_verified(
                            config.quarantine_dir,
                            req.attachment_id,
                            expected_dev_ino=q_dev_ino,
                            dir_fd=qdfd,
                        )
                        return _format_response(
                            req,
                            verdict="blocked",
                            retryable=False,
                            reason_code="CLEAN_ARTIFACT_INTEGRITY_MISMATCH",
                            scanner_image_digest=config.clamav_image,
                            verified_sha256=verified_clean_sha,
                            verified_size_bytes=verified_clean_size,
                            detail="Promoted clean artifact failed hash verification.",
                        )

                    # Step 13: Write atomic fsynced durable receipt BEFORE unlinking quarantine
                    clean_receipt = build_receipt_payload(
                        attachment_id=req.attachment_id,
                        request_id=req.request_id,
                        sha256=verified_clean_sha,
                        size_bytes=verified_clean_size,
                        verdict="clean",
                        scanner_image=config.clamav_image,
                        reason_code="CLEAN",
                        malware_signature=None,
                    )
                    write_receipt_atomic(config, clean_receipt)

                    # Step 14: Verify `(st_dev, st_ino)` prior to unlinkat() in quarantine/
                    unlinkat_inode_verified(
                        config.quarantine_dir,
                        req.attachment_id,
                        expected_dev_ino=q_dev_ino,
                        dir_fd=qdfd,
                    )

                    return _format_response(
                        req,
                        verdict="clean",
                        retryable=False,
                        reason_code="CLEAN",
                        scanner_image_digest=config.clamav_image,
                        verified_sha256=verified_clean_sha,
                        verified_size_bytes=verified_clean_size,
                        detail="Scan passed cleanly and artifact promoted.",
                    )
            finally:
                _ACTIVE_STAGING_REQUESTS.discard(req.request_id)
                _cleanup_dir_tree(stage_request_dir)

    except InodeMismatchError as exc:
        logger.error("TOCTOU inode mismatch on attachment %s: %s", req.attachment_id, exc)
        return _format_response(
            req,
            verdict="error",
            retryable=False,
            reason_code="QUARANTINE_INODE_MISMATCH",
            detail=str(exc),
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
            "scanner_image_digest": None,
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
            "scanner_image_digest": None,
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
            "scanner_image_digest": None,
            "detail": str(exc),
        }

    try:
        writer.write((json.dumps(response_payload) + "\n").encode("utf-8"))
        await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        logger.info(
            "Scanner client disconnected before response delivery completed (request_id=%s, attachment_id=%s)",
            request_id or "unknown",
            attachment_id or "unknown",
        )
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def serve_unix_socket(
    config: WorkerConfig,
    *,
    scan_runner: Callable[..., Awaitable[ContainerRunResult]] = run_isolated_clamscan,
) -> None:
    """Run startup recovery audit and start Unix-domain socket server (`chmod 0660 root:ubuntu`)."""
    image_err = validate_pinned_image_ref(config.clamav_image)
    if image_err:
        raise RuntimeError(f"Refusing to start scanner worker: {image_err}")

    if not hasattr(asyncio, "start_unix_server"):
        raise RuntimeError(
            "Unix-domain socket server requires a POSIX host with AF_UNIX support."
        )

    recovery_stats = recover_worker_state(config)
    logger.info("Worker startup recovery completed: %s", recovery_stats)

    socket_parent = config.socket_path.parent
    socket_gid = _resolve_gid(config.socket_group)
    _ensure_dir(socket_parent, 0o750, gid=socket_gid)

    # Safely replace stale socket on startup (rejecting non-socket files if present unexpectedly)
    if os.path.lexists(str(config.socket_path)):
        st_sock = os.lstat(str(config.socket_path))
        if stat.S_ISSOCK(st_sock.st_mode):
            config.socket_path.unlink()
        else:
            raise RuntimeError(
                f"Refusing to remove non-socket file at socket path {config.socket_path}"
            )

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
        description="Ametheus standalone trusted host worker (Tier 2) for isolated ClamAV scanning"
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
