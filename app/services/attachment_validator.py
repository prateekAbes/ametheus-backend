import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from typing import Optional, Set
from app.core.config import settings

# Allowed detected MIME types (HTML and SVG are strictly forbidden)
ALLOWED_ATTACHMENT_MIMES: Set[str] = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "application/pdf",
    "application/zip",
    "text/plain",
    "text/csv",
    "text/markdown",
    "application/json",
}

MIME_TO_ALLOWED_EXTENSIONS: dict[str, Set[str]] = {
    "image/png": {".png"},
    "image/jpeg": {".jpg", ".jpeg"},
    "image/webp": {".webp"},
    "image/gif": {".gif"},
    "application/pdf": {".pdf"},
    "application/zip": {".zip"},
    "text/plain": {".txt", ".log"},
    "text/csv": {".csv", ".txt"},
    "text/markdown": {".md", ".txt"},
    "application/json": {".json", ".txt"},
}

SAFE_INLINE_PREVIEW_MIMES: Set[str] = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
}

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

_BLOCKED_ACTIVE_EXTENSIONS: Set[str] = {
    ".html", ".htm", ".xhtml", ".svg",
}

# Explicitly forbidden active, script, macro-enabled, or executable extensions
_BLOCKED_UNSAFE_EXTENSIONS: Set[str] = {
    ".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".sh", ".bash", ".py", ".php", ".pl", ".rb", ".hta",
    ".msi", ".scr", ".com", ".pif",
    ".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm", ".ppam", ".sldm",
    ".accde", ".jar",
}


@dataclass
class AttachmentValidationResult:
    passed: bool
    detected_mime: str
    size_bytes: int
    sha256: str
    reason_code: Optional[str] = None
    detail: Optional[str] = None


def check_filename_safety(raw_filename: Optional[str]) -> Optional[str]:
    """
    Validates an untrusted display filename for traversal, drive prefixes,
    path separators, or null bytes. Returns reason_code on failure, else None.
    """
    if raw_filename is None:
        return "BLOCKED_INVALID_FILENAME"
    name = str(raw_filename)
    if not name or not name.strip():
        return "BLOCKED_INVALID_FILENAME"
    if "\x00" in name:
        return "BLOCKED_PATH_TRAVERSAL"
    if name.startswith("/") or name.startswith("\\") or _DRIVE_PREFIX_RE.match(name):
        return "BLOCKED_PATH_TRAVERSAL"
    if "/" in name or "\\" in name:
        return "BLOCKED_PATH_TRAVERSAL"
    if name in (".", "..") or ".." in name.split("/"):
        return "BLOCKED_PATH_TRAVERSAL"
    return None


def check_path_is_regular_file(file_path: str) -> Optional[str]:
    """Ensures target on disk exists, is not a symlink, and is a regular file."""
    try:
        st = os.lstat(file_path)
    except FileNotFoundError:
        return "BLOCKED_MISSING_FILE"
    except OSError:
        return "BLOCKED_UNREADABLE_FILE"

    if stat.S_ISLNK(st.st_mode):
        return "BLOCKED_SYMLINK"
    if not stat.S_ISREG(st.st_mode):
        return "BLOCKED_SPECIAL_FILE"
    return None


def detect_mime_from_bytes(head: bytes, raw_filename: str, full_sample: Optional[bytes] = None) -> tuple[str, Optional[str]]:
    """
    O(1)-memory header & active-content inspection to determine actual MIME type
    without ever decompressing archives or trusting sender headers.
    """
    if len(head) >= 8 and head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", None
    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return "image/jpeg", None
    if len(head) >= 6 and (head[:6] == b"GIF87a" or head[:6] == b"GIF89a"):
        return "image/gif", None
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", None
    if len(head) >= 5 and head[:5] == b"%PDF-":
        return "application/pdf", None
    if len(head) >= 4 and head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "application/zip", None

    # Explicit binary executable/script rejection
    if len(head) >= 2 and head[:2] == b"MZ":
        return "application/x-dosexec", "BLOCKED_DISALLOWED_TYPE"
    if len(head) >= 4 and head[:4] == b"\x7fELF":
        return "application/x-elf", "BLOCKED_DISALLOWED_TYPE"
    if len(head) >= 4 and head[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
        return "application/x-mach-binary", "BLOCKED_DISALLOWED_TYPE"
    if head.startswith(b"#!"):
        return "text/x-shellscript", "BLOCKED_DISALLOWED_TYPE"

    sample = full_sample if full_sample is not None else head
    if b"\x00" in sample:
        return "application/octet-stream", "BLOCKED_DISALLOWED_TYPE"

    try:
        decoded = sample.decode("utf-8")
    except UnicodeDecodeError:
        return "application/octet-stream", "BLOCKED_DISALLOWED_TYPE"

    lower_trim = decoded.lstrip("\ufeff \t\r\n").lower()
    if (
        lower_trim.startswith("<!doctype html")
        or lower_trim.startswith("<html")
        or "<script" in lower_trim[:4096]
        or lower_trim.startswith("<svg")
        or ("<?xml" in lower_trim[:256] and ("<svg" in lower_trim[:4096] or "<!entity" in lower_trim[:4096]))
    ):
        return "text/html", "BLOCKED_ACTIVE_CONTENT"

    _, ext = os.path.splitext(raw_filename.lower())
    if ext == ".json":
        try:
            json.loads(decoded)
            return "application/json", None
        except Exception:
            return "application/json", "BLOCKED_MALFORMED_JSON"
    if ext == ".csv":
        return "text/csv", None
    if ext == ".md":
        return "text/markdown", None
    if ext in (".txt", ".log"):
        return "text/plain", None

    return "text/plain", None


def validate_attachment_file(
    file_path: str,
    original_filename: Optional[str],
    *,
    max_size_bytes: Optional[int] = None,
) -> AttachmentValidationResult:
    """
    Lightweight, strictly bounded validation executed during unprivileged ingestion (never in root worker,
    zero archive decompression/recursion on the host). Complex archive unpacking & inspection
    executes exclusively inside the isolated resource-limited ClamAV Docker container.
    """
    max_size = max_size_bytes if max_size_bytes is not None else int(settings.ATTACHMENT_MAX_SIZE_BYTES)

    fs_err = check_path_is_regular_file(file_path)
    if fs_err:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=0,
            sha256="",
            reason_code=fs_err,
            detail="File failed filesystem safety check (symlink or special file rejected).",
        )

    st = os.lstat(file_path)
    size_bytes = int(st.st_size)

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(file_path, open_flags)
    except OSError:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=0,
            sha256="",
            reason_code="BLOCKED_SYMLINK",
            detail="Failed O_NOFOLLOW open on attachment file.",
        )

    fd_stat = os.fstat(fd)
    if not stat.S_ISREG(fd_stat.st_mode):
        os.close(fd)
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=0,
            sha256="",
            reason_code="BLOCKED_SPECIAL_FILE",
            detail="Open file descriptor is not a regular file.",
        )

    size_bytes = int(fd_stat.st_size)
    hasher = hashlib.sha256()
    head_chunks: list[bytes] = []
    head_len = 0
    full_for_text: Optional[bytearray] = bytearray() if size_bytes <= max_size and size_bytes <= 2 * 1024 * 1024 else None

    with os.fdopen(fd, "rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            if head_len < 8192:
                needed = 8192 - head_len
                head_chunks.append(chunk[:needed])
                head_len += len(chunk[:needed])
            if full_for_text is not None:
                full_for_text.extend(chunk)

    sha256_hex = hasher.hexdigest()
    head = b"".join(head_chunks)

    fn_err = check_filename_safety(original_filename)
    if fn_err:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code=fn_err,
            detail="Attachment filename contains unsafe path characters or traversal tokens.",
        )

    _, unsafe_ext = os.path.splitext(str(original_filename or "").strip().lower())
    if unsafe_ext in _BLOCKED_ACTIVE_EXTENSIONS:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="text/html",
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_ACTIVE_CONTENT",
            detail=f"Disallowed active HTML/SVG extension '{unsafe_ext}'.",
        )
    if unsafe_ext in _BLOCKED_UNSAFE_EXTENSIONS:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_DISALLOWED_TYPE",
            detail=f"Disallowed script, macro-enabled, or executable file extension '{unsafe_ext}'.",
        )

    if size_bytes <= 0:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_EMPTY_FILE",
            detail="Attachment file is empty.",
        )

    if size_bytes > max_size:
        return AttachmentValidationResult(
            passed=False,
            detected_mime="application/octet-stream",
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_MAX_SIZE_EXCEEDED",
            detail=f"Attachment size ({size_bytes} bytes) exceeds max allowed ({max_size} bytes).",
        )

    clean_name = str(original_filename or "").strip()
    detected_mime, type_err = detect_mime_from_bytes(
        head,
        clean_name,
        full_sample=bytes(full_for_text) if full_for_text is not None else None,
    )
    if type_err:
        return AttachmentValidationResult(
            passed=False,
            detected_mime=detected_mime,
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code=type_err,
            detail=f"Disallowed or unsafe content detected ({detected_mime}).",
        )

    if detected_mime not in ALLOWED_ATTACHMENT_MIMES:
        return AttachmentValidationResult(
            passed=False,
            detected_mime=detected_mime,
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_DISALLOWED_MIME",
            detail=f"Detected MIME type '{detected_mime}' is not on the allowlist.",
        )

    _, ext = os.path.splitext(clean_name.lower())
    allowed_exts = MIME_TO_ALLOWED_EXTENSIONS.get(detected_mime, set())
    if not ext or ext not in allowed_exts:
        return AttachmentValidationResult(
            passed=False,
            detected_mime=detected_mime,
            size_bytes=size_bytes,
            sha256=sha256_hex,
            reason_code="BLOCKED_EXTENSION_MIME_MISMATCH",
            detail=f"Filename extension '{ext or '(none)'}' does not match detected content type '{detected_mime}'.",
        )

    return AttachmentValidationResult(
        passed=True,
        detected_mime=detected_mime,
        size_bytes=size_bytes,
        sha256=sha256_hex,
        reason_code=None,
        detail=None,
    )
