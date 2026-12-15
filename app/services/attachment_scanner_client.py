import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Tuple
from app.core.config import settings
from app.services.attachment_storage import validate_uuid4_attachment_id

PROTOCOL_VERSION = 1
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_SCANNER_REQUEST_BYTES = 16 * 1024
MAX_SCANNER_RESPONSE_BYTES = 64 * 1024

ConnectionFactory = Callable[
    [str],
    Awaitable[Tuple[asyncio.StreamReader, asyncio.StreamWriter]],
]


@dataclass(frozen=True)
class ScannerScanResult:
    verdict: str  # "clean" | "blocked" | "error"
    retryable: bool = False
    reason_code: Optional[str] = None
    malware_signature: Optional[str] = None
    verified_sha256: Optional[str] = None
    verified_size_bytes: Optional[int] = None
    scanner_image_digest: Optional[str] = None
    detail: Optional[str] = None


async def _default_unix_connection_factory(socket_path: str) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if not hasattr(asyncio, "open_unix_connection"):
        raise OSError("Unix domain sockets are not supported on this host runtime.")
    return await asyncio.open_unix_connection(socket_path)


class UnixSocketScannerClient:
    """
    Restricted, fail-closed client communicating over a local Unix-domain socket with an
    independent ClamAV scanner worker using newline-delimited JSON.
    Never passes arbitrary paths, shell commands, secrets, or database credentials.
    """

    def __init__(
        self,
        socket_path: Optional[str] = None,
        connect_timeout: Optional[float] = None,
        scan_timeout: Optional[float] = None,
        connection_factory: Optional[ConnectionFactory] = None,
    ):
        self.socket_path = socket_path or settings.ATTACHMENT_SCANNER_SOCKET_PATH
        self.connect_timeout = float(
            connect_timeout if connect_timeout is not None else settings.ATTACHMENT_SCANNER_CONNECT_TIMEOUT_SECONDS
        )
        self.scan_timeout = float(
            scan_timeout if scan_timeout is not None else settings.ATTACHMENT_SCANNER_TIMEOUT_SECONDS
        )
        self._connection_factory = connection_factory or _default_unix_connection_factory

    async def scan_attachment(
        self,
        *,
        attachment_id: str,
        expected_sha256: str,
        expected_size_bytes: int,
    ) -> ScannerScanResult:
        try:
            uid = validate_uuid4_attachment_id(attachment_id)
        except ValueError:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="INVALID_ATTACHMENT_ID",
                detail="Attachment ID must be a valid UUIDv4.",
            )

        clean_sha = str(expected_sha256 or "").strip().lower()
        if not _SHA256_HEX_RE.match(clean_sha):
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="INVALID_SHA256",
                detail="Expected SHA-256 digest is invalid.",
            )

        if int(expected_size_bytes or 0) <= 0:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="INVALID_SIZE",
                detail="Expected size must be strictly positive.",
            )

        request_id = str(uuid.uuid4())
        payload = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "attachment_id": uid,
            "expected_sha256": clean_sha,
            "expected_size_bytes": int(expected_size_bytes),
        }
        wire_msg = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(wire_msg) > MAX_SCANNER_REQUEST_BYTES:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="SCANNER_REQUEST_TOO_LARGE",
                detail=f"Scanner request exceeds {MAX_SCANNER_REQUEST_BYTES}-byte limit.",
            )

        reader: Optional[asyncio.StreamReader] = None
        writer: Optional[asyncio.StreamWriter] = None

        try:
            reader, writer = await asyncio.wait_for(
                self._connection_factory(self.socket_path),
                timeout=self.connect_timeout,
            )
            writer.write(wire_msg)
            await asyncio.wait_for(writer.drain(), timeout=self.scan_timeout)

            raw_line = await asyncio.wait_for(
                reader.readline(),
                timeout=self.scan_timeout,
            )
        except (TimeoutError, asyncio.TimeoutError):
            return ScannerScanResult(
                verdict="error",
                retryable=True,
                reason_code="SCANNER_TIMEOUT",
                detail="Scanner socket operation timed out.",
            )
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError, OSError) as exc:
            return ScannerScanResult(
                verdict="error",
                retryable=True,
                reason_code="SCANNER_UNAVAILABLE",
                detail=f"Scanner socket unavailable: {exc}",
            )
        finally:
            if writer is not None:
                try:
                    writer.close()
                    if hasattr(writer, "wait_closed"):
                        await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except Exception:
                    pass

        if not raw_line:
            return ScannerScanResult(
                verdict="error",
                retryable=True,
                reason_code="SCANNER_EMPTY_RESPONSE",
                detail="Scanner closed connection without a response.",
            )

        if len(raw_line) > MAX_SCANNER_RESPONSE_BYTES:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="SCANNER_RESPONSE_TOO_LARGE",
                detail="Scanner response exceeded protocol line bound.",
            )

        try:
            resp = json.loads(raw_line.decode("utf-8"))
        except Exception:
            return ScannerScanResult(
                verdict="error",
                retryable=True,
                reason_code="SCANNER_MALFORMED_JSON",
                detail="Scanner returned malformed JSON.",
            )

        if not isinstance(resp, dict):
            return ScannerScanResult(
                verdict="error",
                retryable=True,
                reason_code="SCANNER_INVALID_PAYLOAD",
                detail="Scanner response JSON must be an object.",
            )

        resp_proto = resp.get("protocol_version")
        if type(resp_proto) is not int or resp_proto != PROTOCOL_VERSION:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="SCANNER_PROTOCOL_MISMATCH",
                detail="Unsupported or mismatched scanner protocol version.",
            )

        if str(resp.get("request_id") or "") != request_id or str(resp.get("attachment_id") or "").lower() != uid:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="SCANNER_IDENTITY_MISMATCH",
                detail="Scanner response request_id/attachment_id mismatch.",
            )

        verdict = str(resp.get("verdict") or "").strip().lower()
        if verdict not in {"clean", "blocked", "error"}:
            return ScannerScanResult(
                verdict="error",
                retryable=False,
                reason_code="SCANNER_INVALID_VERDICT",
                detail="Scanner response verdict must be clean, blocked, or error.",
            )

        scanner_image_digest = resp.get("scanner_image_digest") or resp.get("scanner_image")
        if scanner_image_digest is not None:
            scanner_image_digest = str(scanner_image_digest).strip() or None

        if verdict == "clean":
            verified_sha = str(resp.get("verified_sha256") or "").strip().lower()
            if verified_sha != clean_sha:
                return ScannerScanResult(
                    verdict="error",
                    retryable=False,
                    reason_code="SCANNER_SHA256_MISMATCH",
                    detail="Scanner verified_sha256 does not match stored quarantine digest.",
                )
            verified_size = resp.get("verified_size_bytes")
            if type(verified_size) is not int or verified_size != int(expected_size_bytes):
                return ScannerScanResult(
                    verdict="error",
                    retryable=False,
                    reason_code="SCANNER_SIZE_MISMATCH",
                    detail="Scanner verified_size_bytes does not match stored size.",
                )
            if not scanner_image_digest:
                return ScannerScanResult(
                    verdict="error",
                    retryable=False,
                    reason_code="SCANNER_MISSING_IMAGE_DIGEST",
                    detail="Scanner clean response missing mandatory scanner_image_digest.",
                )
            return ScannerScanResult(
                verdict="clean",
                retryable=False,
                reason_code=resp.get("reason_code") or "SCAN_CLEAN",
                verified_sha256=verified_sha,
                verified_size_bytes=int(expected_size_bytes),
                scanner_image_digest=scanner_image_digest,
            )

        if verdict == "blocked":
            return ScannerScanResult(
                verdict="blocked",
                retryable=False,
                reason_code=str(resp.get("reason_code") or "MALWARE_DETECTED"),
                malware_signature=resp.get("malware_signature") or resp.get("signature"),
                verified_sha256=str(resp.get("verified_sha256") or "").strip().lower() or None,
                verified_size_bytes=resp.get("verified_size_bytes") if type(resp.get("verified_size_bytes")) is int else None,
                scanner_image_digest=scanner_image_digest,
                detail=resp.get("detail") or "Attachment flagged by malware scanner.",
            )

        # Explicit scanner verdict == "error"
        return ScannerScanResult(
            verdict="error",
            retryable=bool(resp.get("retryable", True)),
            reason_code=str(resp.get("reason_code") or "SCANNER_ERROR"),
            detail=resp.get("detail") or "Scanner reported an internal scan error.",
        )
