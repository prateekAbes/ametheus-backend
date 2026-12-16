"""Standalone, narrowly scoped Tier 2 root helper for test attachment cleanup.

Security Boundaries:
- Zero imports from FastAPI, Starlette, Motor, PyMongo, BSON, or Ametheus DB/auth modules.
- Accepts ONLY a strictly validated canonical UUIDv4 (`--attachment-id`) and a fixed
  directory scope (`clean`, `blocked`, `worker-artifacts`, `all-root`) — NEVER arbitrary paths.
- Verifies `storage_root -> tmp -> locks` and ONLY scope-required storage directories via
  descriptor-relative `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` traversal and `fstat` identity
  checks (never relying on `Path.resolve()` as a security boundary on Linux).
- Shares the exact lock path and locking protocol with `attachment_scanner_worker.py` via
  non-blocking `LOCK_EX | LOCK_NB`, holds the lock for the entire cleanup, and NEVER unlinks
  persistent lock files.
- Verifies receipt identity & inode BEFORE deletions and preserves the receipt until all
  target `clean/`, `blocked/`, and `staging/` operations succeed.
- Fails closed on partial staging cleanup or unexpected staging entries.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from app.workers.attachment_scanner_worker import (
    HardLinkError,
    InodeMismatchError,
    ProtocolValidationError,
    SpecialFileError,
    StorageLayoutError,
    WorkerConfig,
    _fsync_dir_fd,
    _is_posix_root,
    _open_flags_dir,
    _open_regular_file_ro,
    _stat_no_follow,
    _supports_dir_fd,
    acquire_attachment_lock_nonblocking,
    open_verified_dir_ctx,
    read_verified_receipt_at_fd,
    unlinkat_inode_verified,
    validate_uuid4_strict,
)

ALLOWED_CLEANUP_SCOPES = frozenset({"clean", "blocked", "worker-artifacts", "all-root"})
_ALLOWED_STAGING_FILENAMES = frozenset({"payload", ".tmp.payload"})


class CleanupSecurityError(Exception):
    """Raised when a filesystem boundary, ownership, symlink, special-file, or lock check fails."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


def _stat_uid(st: os.stat_result, stat_uid_override_fn: Optional[Callable[[os.stat_result], int]]) -> int:
    return int(stat_uid_override_fn(st)) if stat_uid_override_fn is not None else int(st.st_uid)


def _check_ownership(
    st: os.stat_result,
    expected_uid: Optional[int],
    target_label: str,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> None:
    if expected_uid is not None and (os.name != "nt" or stat_uid_override_fn is not None):
        actual_uid = _stat_uid(st, stat_uid_override_fn)
        if actual_uid != int(expected_uid):
            raise CleanupSecurityError(
                "FILE_OWNERSHIP_MISMATCH",
                f"File '{target_label}' owner UID {actual_uid} != expected UID {expected_uid}.",
            )


@contextlib.contextmanager
def _map_worker_errors():
    try:
        yield
    except StorageLayoutError as exc:
        raise CleanupSecurityError(exc.reason_code, exc.detail) from exc
    except ProtocolValidationError as exc:
        raise CleanupSecurityError("INVALID_ATTACHMENT_ID", exc.detail) from exc
    except InodeMismatchError as exc:
        raise CleanupSecurityError("INODE_MISMATCH", str(exc)) from exc


@contextlib.contextmanager
def acquire_nonblocking_attachment_lock(
    config: WorkerConfig,
    attachment_id: str,
    *,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
):
    """Non-blocking exclusive lock sharing exact worker protocol; never skips or unlinks lock."""
    with _map_worker_errors():
        with acquire_attachment_lock_nonblocking(
            config,
            attachment_id,
            expected_uid=expected_uid,
            stat_uid_override_fn=stat_uid_override_fn,
        ) as has_lock:
            yield has_lock


def safe_unlink_verified_file_at_dfd(
    dir_path: Path,
    dir_dfd: Optional[int],
    filename: str,
    *,
    dir_name: str,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> str:
    """
    Safely inspect and unlink one regular file using an already-verified open directory FD:
    - Never uses `Path.resolve()` on Linux (`_supports_dir_fd()`).
    - Rejects path separators/traversal, symlinks (`S_ISLNK` / `ELOOP`), special files (`S_ISREG`),
      wrong UID ownership, and mid-flight `(st_dev, st_ino)` swaps before `unlinkat`.
    Returns `"deleted"` or `"absent"`.
    """
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise CleanupSecurityError("INVALID_FILENAME", "Filename contains forbidden path components.")

    try:
        lstat_entry = _stat_no_follow(dir_path, filename, dir_fd=dir_dfd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return "absent"
        raise CleanupSecurityError("STAT_FAILED", f"Failed inspecting {dir_name}/{filename}: {exc}") from exc

    if stat.S_ISLNK(lstat_entry.st_mode):
        raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlink in {dir_name}/{filename}.")
    if not stat.S_ISREG(lstat_entry.st_mode):
        raise CleanupSecurityError(
            "SPECIAL_FILE_REJECTED",
            f"Refusing non-regular entry in {dir_name}/{filename}.",
        )
    if int(lstat_entry.st_nlink) != 1:
        raise CleanupSecurityError(
            "HARDLINK_REJECTED",
            f"Refusing hard-linked entry in {dir_name}/{filename} (st_nlink={lstat_entry.st_nlink}).",
        )

    try:
        fd, st = _open_regular_file_ro(dir_path, filename, dir_fd=dir_dfd)
    except HardLinkError as exc:
        raise CleanupSecurityError(
            "HARDLINK_REJECTED",
            f"Refusing hard-linked entry in {dir_name}/{filename}: {exc}",
        ) from exc
    except SpecialFileError as exc:
        raise CleanupSecurityError(
            "SPECIAL_FILE_REJECTED",
            f"Refusing special or non-regular entry in {dir_name}/{filename}: {exc}",
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CleanupSecurityError(
                "SYMLINK_REJECTED",
                f"Refusing symlink in {dir_name}/{filename}.",
            ) from exc
        if exc.errno == errno.ENOENT:
            return "absent"
        if exc.errno in (errno.EISDIR, errno.EACCES, errno.EPERM):
            raise CleanupSecurityError(
                "SPECIAL_FILE_OR_PERMISSION_REJECTED",
                f"Refusing directory or inaccessible entry in {dir_name}/{filename}: {exc}",
            ) from exc
        raise CleanupSecurityError("FILE_OPEN_FAILED", f"Failed opening {dir_name}/{filename}: {exc}") from exc

    try:
        if not stat.S_ISREG(st.st_mode):
            raise CleanupSecurityError("SPECIAL_FILE_REJECTED", f"Descriptor is not regular file: {dir_name}/{filename}")
        if int(st.st_nlink) != 1:
            raise CleanupSecurityError(
                "HARDLINK_REJECTED",
                f"Refusing hard-linked descriptor in {dir_name}/{filename} (st_nlink={st.st_nlink}).",
            )
        _check_ownership(st, expected_uid, f"{dir_name}/{filename}", stat_uid_override_fn=stat_uid_override_fn)

        if not _supports_dir_fd():
            resolved_parent = (dir_path / filename).parent.resolve()
            if resolved_parent != dir_path.resolve():
                raise CleanupSecurityError("WRONG_DIRECTORY", "Resolved parent escaped allowed storage directory.")

        dev_ino = (int(st.st_dev), int(st.st_ino))
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)

    with _map_worker_errors():
        unlinkat_inode_verified(dir_path, filename, expected_dev_ino=dev_ino, dir_fd=dir_dfd)
    return "deleted"


def safe_unlink_verified_file_in_dir(
    dir_path: Path,
    filename: str,
    *,
    expected_root: Path,
    dir_name: str,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> str:
    """Verify `expected_root -> dir_name` via descriptor chain and safely unlink one regular file."""
    with _map_worker_errors():
        with open_verified_dir_ctx(
            expected_root,
            (dir_name,),
            expected_root_uid=expected_uid,
            segment_uids={dir_name: expected_uid},
            stat_uid_override_fn=stat_uid_override_fn,
        ) as (dfd, verified_dir):
            return safe_unlink_verified_file_at_dfd(
                verified_dir,
                dfd,
                filename,
                dir_name=dir_name,
                expected_uid=expected_uid,
                stat_uid_override_fn=stat_uid_override_fn,
            )


def _open_verified_staging_request_dir(
    staging_dir: Path,
    staging_dfd: Optional[int],
    clean_req_id: str,
    *,
    expected_uid: Optional[int],
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]],
):
    """Open `tmp/staging/<request_id>` anchored to `staging_dfd`; yields `(req_dfd, req_dir)` or `(None, None)` if absent."""
    req_path = staging_dir / clean_req_id
    if _supports_dir_fd() and staging_dfd is not None:
        try:
            staging_st = os.fstat(staging_dfd)
            req_dfd = os.open(clean_req_id, _open_flags_dir(), dir_fd=staging_dfd)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return contextlib.nullcontext((None, None))
            if exc.errno == errno.ELOOP:
                raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlinked staging directory {req_path}") from exc
            if exc.errno == errno.ENOTDIR:
                try:
                    st_fail = _stat_no_follow(staging_dir, clean_req_id, dir_fd=staging_dfd)
                    if stat.S_ISLNK(st_fail.st_mode):
                        raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlinked staging directory {req_path}") from exc
                except CleanupSecurityError:
                    raise
                except OSError:
                    pass
                raise CleanupSecurityError("SPECIAL_FILE_REJECTED", f"Staging entry is not a directory: {req_path}") from exc
            raise CleanupSecurityError("STAGING_OPEN_FAILED", f"Cannot safely open staging dir {req_path}: {exc}") from exc

        @contextlib.contextmanager
        def _posix_req_ctx():
            try:
                req_st = os.fstat(req_dfd)
                if stat.S_ISLNK(req_st.st_mode):
                    raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlinked staging directory {req_path}")
                if not stat.S_ISDIR(req_st.st_mode):
                    raise CleanupSecurityError("INVALID_TARGET_DIRECTORY", f"Staging entry is not a directory: {req_path}")
                _check_ownership(req_st, expected_uid, f"tmp/staging/{clean_req_id}", stat_uid_override_fn=stat_uid_override_fn)
                link_st = _stat_no_follow(staging_dir, clean_req_id, dir_fd=staging_dfd)
                if stat.S_ISLNK(link_st.st_mode):
                    raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlinked staging directory {req_path}")
                if (int(link_st.st_dev), int(link_st.st_ino)) != (
                    int(req_st.st_dev),
                    int(req_st.st_ino),
                ):
                    raise CleanupSecurityError("INVALID_TARGET_DIRECTORY", f"Staging dir identity mismatch: {req_path}")
                dotdot_st = os.stat("..", dir_fd=req_dfd, follow_symlinks=False)
                if (int(dotdot_st.st_dev), int(dotdot_st.st_ino)) != (
                    int(staging_st.st_dev),
                    int(staging_st.st_ino),
                ):
                    raise CleanupSecurityError("WRONG_DIRECTORY", f"Staging '..' containment mismatch: {req_path}")
                yield req_dfd, req_path
            finally:
                with contextlib.suppress(OSError):
                    os.close(req_dfd)

        return _posix_req_ctx()

    # Windows fallback
    try:
        st_rdir = os.lstat(str(req_path))
    except FileNotFoundError:
        return contextlib.nullcontext((None, None))
    except OSError as exc:
        raise CleanupSecurityError("STAGING_STAT_FAILED", f"Failed inspecting staging dir {req_path}: {exc}") from exc

    if stat.S_ISLNK(st_rdir.st_mode):
        raise CleanupSecurityError("SYMLINK_REJECTED", f"Refusing symlinked staging directory {req_path}")
    if not stat.S_ISDIR(st_rdir.st_mode):
        raise CleanupSecurityError("SPECIAL_FILE_REJECTED", f"Staging entry is not a directory: {req_path}")
    _check_ownership(st_rdir, expected_uid, f"tmp/staging/{clean_req_id}", stat_uid_override_fn=stat_uid_override_fn)
    if req_path.resolve().parent != staging_dir.resolve():
        raise CleanupSecurityError("WRONG_DIRECTORY", f"Staging dir escaped parent: {req_path}")
    return contextlib.nullcontext((None, req_path))


def _cleanup_staging_at_fds(
    *,
    staging_dir: Path,
    staging_dfd: Optional[int],
    request_id: str,
    clean_dir: Optional[Path],
    clean_dfd: Optional[int],
    clean_present: bool,
    blocked_dir: Optional[Path],
    blocked_dfd: Optional[int],
    blocked_present: bool,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> dict[str, str]:
    clean_req_id = validate_uuid4_strict(request_id, "request_id")
    results: dict[str, str] = {"staging_dir": "absent", "clean_tmp": "absent", "blocked_tmp": "absent"}

    with _open_verified_staging_request_dir(
        staging_dir,
        staging_dfd,
        clean_req_id,
        expected_uid=expected_uid,
        stat_uid_override_fn=stat_uid_override_fn,
    ) as (req_dfd, req_path):
        if req_path is not None:
            try:
                entries = (
                    os.listdir(req_dfd)
                    if (req_dfd is not None and _supports_dir_fd())
                    else os.listdir(str(req_path))
                )
            except OSError as exc:
                raise CleanupSecurityError(
                    "STAGING_LIST_FAILED",
                    f"Unable to list staging directory tmp/staging/{clean_req_id}: {exc}",
                ) from exc

            unexpected = sorted(e for e in entries if e not in _ALLOWED_STAGING_FILENAMES)
            if unexpected:
                raise CleanupSecurityError(
                    "UNEXPECTED_STAGING_ENTRIES",
                    f"Unexpected entries remain inside tmp/staging/{clean_req_id}: {unexpected}",
                )

            payload_res = safe_unlink_verified_file_at_dfd(
                req_path,
                req_dfd,
                "payload",
                dir_name=clean_req_id,
                expected_uid=expected_uid,
                stat_uid_override_fn=stat_uid_override_fn,
            )
            tmp_payload_res = safe_unlink_verified_file_at_dfd(
                req_path,
                req_dfd,
                ".tmp.payload",
                dir_name=clean_req_id,
                expected_uid=expected_uid,
                stat_uid_override_fn=stat_uid_override_fn,
            )
            try:
                remaining = (
                    os.listdir(req_dfd)
                    if (req_dfd is not None and _supports_dir_fd())
                    else os.listdir(str(req_path))
                )
            except OSError as exc:
                raise CleanupSecurityError(
                    "STAGING_VERIFY_EMPTY_FAILED",
                    f"Unable to confirm staging dir empty for tmp/staging/{clean_req_id}: {exc}",
                ) from exc
            if remaining:
                raise CleanupSecurityError(
                    "UNEXPECTED_STAGING_ENTRIES",
                    f"Staging directory tmp/staging/{clean_req_id} still contains entries: {sorted(remaining)}",
                )

        if req_path is not None:
            try:
                if staging_dfd is not None and os.rmdir in os.supports_dir_fd:
                    os.rmdir(clean_req_id, dir_fd=staging_dfd)
                else:
                    req_path.rmdir()
                _fsync_dir_fd(staging_dfd, staging_dir)
            except OSError as exc:
                raise CleanupSecurityError(
                    "STAGING_CLEANUP_INCOMPLETE",
                    f"Failed removing empty staging directory tmp/staging/{clean_req_id}: {exc}",
                ) from exc

            # Verify directory no longer exists cleanly
            still_present = True
            try:
                _stat_no_follow(staging_dir, clean_req_id, dir_fd=staging_dfd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    still_present = False
                else:
                    raise CleanupSecurityError(
                        "STAGING_CLEANUP_INCOMPLETE",
                        f"Unable to confirm removal of tmp/staging/{clean_req_id}: {exc}",
                    ) from exc
            if still_present:
                raise CleanupSecurityError(
                    "STAGING_CLEANUP_INCOMPLETE",
                    f"Staging directory tmp/staging/{clean_req_id} still exists after rmdir.",
                )
            results["staging_dir"] = "deleted" if (payload_res == "deleted" or tmp_payload_res == "deleted" or not still_present) else "absent"

    tmp_prefix_name = f".tmp.{clean_req_id}"
    if clean_present and clean_dir is not None:
        results["clean_tmp"] = safe_unlink_verified_file_at_dfd(
            clean_dir,
            clean_dfd,
            tmp_prefix_name,
            dir_name="clean",
            expected_uid=expected_uid,
            stat_uid_override_fn=stat_uid_override_fn,
        )
    if blocked_present and blocked_dir is not None:
        results["blocked_tmp"] = safe_unlink_verified_file_at_dfd(
            blocked_dir,
            blocked_dfd,
            tmp_prefix_name,
            dir_name="blocked",
            expected_uid=expected_uid,
            stat_uid_override_fn=stat_uid_override_fn,
        )
    return results


def run_root_cleanup(
    config: WorkerConfig,
    *,
    attachment_id: str,
    scope: str = "all-root",
    request_id: Optional[str] = None,
    expected_uid: Optional[int] = None,
    stat_uid_override_fn: Optional[Callable[[os.stat_result], int]] = None,
) -> dict[str, Any]:
    """
    Execute narrowly scoped privileged cleanup strictly for `attachment_id` (UUIDv4):
    1. Always verifies `storage_root -> tmp -> locks` and holds non-blocking exclusive
       `locks/{uid}.lock` for the entire cleanup without ever unlinking the lock file.
    2. Verifies ONLY the directories required by `scope` using descriptor-relative checks.
    3. Reads & verifies `tmp/receipts/{uid}.json` BEFORE deletions and preserves the receipt
       until all `clean/`, `blocked/`, and `staging/` operations succeed, then deletes the
       exact verified receipt inode.
    """
    try:
        uid = validate_uuid4_strict(attachment_id, "attachment_id")
    except ProtocolValidationError as exc:
        raise CleanupSecurityError("INVALID_ATTACHMENT_ID", exc.detail) from exc

    clean_scope = str(scope or "").strip().lower()
    if clean_scope not in ALLOWED_CLEANUP_SCOPES:
        raise CleanupSecurityError(
            "INVALID_SCOPE",
            f"Scope '{scope}' not in allowed scopes {sorted(ALLOWED_CLEANUP_SCOPES)}.",
        )

    verified_req_id: Optional[str] = None
    if request_id is not None:
        try:
            verified_req_id = validate_uuid4_strict(request_id, "request_id")
        except ProtocolValidationError as exc:
            raise CleanupSecurityError("INVALID_REQUEST_ID", exc.detail) from exc

    eff_uid = expected_uid
    if eff_uid is None and os.name != "nt" and hasattr(os, "geteuid"):
        eff_uid = 0 if _is_posix_root() else os.geteuid()

    strict_modes = _is_posix_root()
    root_forbidden = 0o002 if strict_modes else 0
    private_forbidden = 0o077 if strict_modes else 0
    clean_forbidden = 0o022 if strict_modes else 0

    need_clean = clean_scope in ("clean", "all-root")
    need_blocked = clean_scope in ("blocked", "all-root")
    need_worker = clean_scope in ("worker-artifacts", "all-root")

    actions: dict[str, Any] = {
        "attachment_id": uid,
        "scope": clean_scope,
        "clean": "skipped",
        "blocked": "skipped",
        "blocked_unverified": "skipped",
        "receipt": "skipped",
        "staging": "skipped",
        "lock": "retained",
    }

    with acquire_nonblocking_attachment_lock(
        config,
        uid,
        expected_uid=eff_uid,
        stat_uid_override_fn=stat_uid_override_fn,
    ):
        with _map_worker_errors(), contextlib.ExitStack() as stack:
            clean_dfd: Optional[int] = None
            clean_dir: Optional[Path] = None
            clean_present = False

            blocked_dfd: Optional[int] = None
            blocked_dir: Optional[Path] = None
            blocked_present = False

            receipts_dfd: Optional[int] = None
            receipts_dir: Optional[Path] = None
            staging_dfd: Optional[int] = None
            staging_dir: Optional[Path] = None

            if need_clean:
                clean_dfd, clean_dir = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("clean",),
                        expected_root_uid=eff_uid,
                        segment_uids={"clean": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"clean": clean_forbidden} if strict_modes else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                    )
                )
                clean_present = True
            elif need_worker:
                clean_dfd, maybe_clean = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("clean",),
                        expected_root_uid=eff_uid,
                        segment_uids={"clean": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"clean": clean_forbidden} if strict_modes else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                        missing_last_segment_ok=True,
                    )
                )
                if os.path.lexists(str(maybe_clean)):
                    clean_dir = maybe_clean
                    clean_present = True

            if need_blocked:
                blocked_dfd, blocked_dir = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("blocked",),
                        expected_root_uid=eff_uid,
                        segment_uids={"blocked": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"blocked": private_forbidden} if strict_modes else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                    )
                )
                blocked_present = True
            elif need_worker:
                blocked_dfd, maybe_blocked = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("blocked",),
                        expected_root_uid=eff_uid,
                        segment_uids={"blocked": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"blocked": private_forbidden} if strict_modes else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                        missing_last_segment_ok=True,
                    )
                )
                if os.path.lexists(str(maybe_blocked)):
                    blocked_dir = maybe_blocked
                    blocked_present = True

            receipt_dev_ino: Optional[tuple[int, int]] = None
            receipt_file = f"{uid}.json"
            if need_worker:
                receipts_dfd, receipts_dir = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("tmp", "receipts"),
                        expected_root_uid=eff_uid,
                        segment_uids={"tmp": eff_uid, "receipts": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"tmp": private_forbidden, "receipts": private_forbidden}
                        if strict_modes
                        else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                    )
                )
                staging_dfd, staging_dir = stack.enter_context(
                    open_verified_dir_ctx(
                        config.storage_root,
                        ("tmp", "staging"),
                        expected_root_uid=eff_uid,
                        segment_uids={"tmp": eff_uid, "staging": eff_uid},
                        root_forbidden_mode_bits=root_forbidden,
                        segment_forbidden_mode_bits={"tmp": private_forbidden, "staging": private_forbidden}
                        if strict_modes
                        else None,
                        stat_uid_override_fn=stat_uid_override_fn,
                    )
                )

                # Step 1: Inspect and verify receipt identity + inode BEFORE removing any target artifacts
                receipt_data, receipt_dev_ino = read_verified_receipt_at_fd(
                    receipts_dir,
                    receipts_dfd,
                    attachment_id=uid,
                    expected_uid=eff_uid,
                    stat_uid_override_fn=stat_uid_override_fn,
                )
                if receipt_data is not None and verified_req_id is None and receipt_data.get("request_id"):
                    verified_req_id = validate_uuid4_strict(receipt_data["request_id"], "receipt.request_id")

            # Step 2: Clean target directories BEFORE deleting durable receipt
            if need_clean and clean_dir is not None:
                actions["clean"] = safe_unlink_verified_file_at_dfd(
                    clean_dir,
                    clean_dfd,
                    uid,
                    dir_name="clean",
                    expected_uid=eff_uid,
                    stat_uid_override_fn=stat_uid_override_fn,
                )

            if need_blocked and blocked_dir is not None:
                actions["blocked"] = safe_unlink_verified_file_at_dfd(
                    blocked_dir,
                    blocked_dfd,
                    uid,
                    dir_name="blocked",
                    expected_uid=eff_uid,
                    stat_uid_override_fn=stat_uid_override_fn,
                )
                actions["blocked_unverified"] = safe_unlink_verified_file_at_dfd(
                    blocked_dir,
                    blocked_dfd,
                    f"unverified_{uid}",
                    dir_name="blocked",
                    expected_uid=eff_uid,
                    stat_uid_override_fn=stat_uid_override_fn,
                )

            if need_worker and staging_dir is not None:
                if verified_req_id:
                    actions["staging"] = _cleanup_staging_at_fds(
                        staging_dir=staging_dir,
                        staging_dfd=staging_dfd,
                        request_id=verified_req_id,
                        clean_dir=clean_dir,
                        clean_dfd=clean_dfd,
                        clean_present=clean_present,
                        blocked_dir=blocked_dir,
                        blocked_dfd=blocked_dfd,
                        blocked_present=blocked_present,
                        expected_uid=eff_uid,
                        stat_uid_override_fn=stat_uid_override_fn,
                    )
                else:
                    actions["staging"] = "skipped"

            # Step 3: Preserve receipt until ALL target clean/blocked/staging operations succeed;
            # then delete strictly by verified inode captured during Step 1.
            if need_worker and receipts_dir is not None:
                if receipt_dev_ino is not None:
                    unlinkat_inode_verified(
                        receipts_dir,
                        receipt_file,
                        expected_dev_ino=receipt_dev_ino,
                        dir_fd=receipts_dfd,
                    )
                    actions["receipt"] = "deleted"
                else:
                    actions["receipt"] = "absent"

    return {"status": "ok", "actions": actions}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Narrowly scoped root-owned cleanup helper for verified test support attachments."
    )
    parser.add_argument(
        "--attachment-id",
        required=True,
        help="Strict UUIDv4 of the explicitly marked verification attachment.",
    )
    parser.add_argument(
        "--scope",
        required=True,
        choices=sorted(ALLOWED_CLEANUP_SCOPES),
        help="Fixed root storage cleanup scope (no arbitrary paths permitted).",
    )
    parser.add_argument(
        "--request-id",
        default=None,
        help="Optional strict UUIDv4 request_id to remove matching tmp/staging/<request_id> entry.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )

    # Reject unknown arguments/flags instead of silently ignoring
    args = parser.parse_args(argv)
    config = WorkerConfig.from_env()
    try:
        res = run_root_cleanup(
            config,
            attachment_id=args.attachment_id,
            scope=args.scope,
            request_id=args.request_id,
        )
    except (CleanupSecurityError, StorageLayoutError, ProtocolValidationError, OSError, ValueError) as exc:
        err_payload = {
            "status": "error",
            "reason_code": getattr(exc, "reason_code", "CLEANUP_HELPER_FAILED"),
            "detail": str(exc),
        }
        if args.json:
            print(json.dumps(err_payload))
        else:
            print(f"[CLEANUP ERROR] {err_payload['reason_code']}: {err_payload['detail']}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res))
    else:
        print(f"[CLEANUP OK] {res['actions']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
