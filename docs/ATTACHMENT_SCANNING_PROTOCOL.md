# Ametheus Attachment Scanning & Quarantine Protocol (v2.0)

## 1. Architecture Overview (Strict Three-Tier Isolation)

Ametheus processes untrusted web and inbound email (`Resend`) support attachments using a **strictly separated three-tier fail-closed architecture**:

```text
[1. Tier 1: FastAPI Process (systemd user: ubuntu)]
  - Writes incoming uploads/webhooks strictly inside quarantine/.staging-{id}.part -> quarantine/{id}
  - Never accesses Docker, clamav-db/, tmp/, or blocked/, and never writes/unlinks in clean/
  - Sends exact 5-field v1 request JSON over /run/ametheus-scanner/scanner.sock (connect=2.0s, read=45.0s)
  - Independently opens clean/{id} (O_NOFOLLOW + fstat + SHA-256) before CAS MongoDB update -> "clean"
  - Serves authenticated downloads with Content-Disposition: attachment only
        │
        ▼ (AF_UNIX SOCK_STREAM, chmod 0660 root:ubuntu, protocol_version: 1)
[2. Tier 2: Standalone Trusted Host Worker (systemd user: root)]
  - Module: app/workers/attachment_scanner_worker.py (zero FastAPI/Motor/MongoDB imports)
  - Acquires exclusive fcntl.flock per attachment in tmp/locks/{id}.lock
  - Opens quarantine/{id} via dir_fd (O_DIRECTORY) + O_RDONLY|O_NOFOLLOW|O_CLOEXEC, checks fstat + (st_dev, st_ino)
  - Streams FD bytes -> tmp/staging/<request_id>/payload (0700 dir, 0640 file, chown 0:CLAMAV_GID)
  - Executes isolated one-shot clamscan container BEFORE touching clean/
  - Promotes only on exit 0: clean/.tmp.<request_id> (0640, 0:UBUNTU_GID, fsync) -> renameat clean/{id} -> receipt -> inode-verified unlinkat quarantine/{id}
        │
        ▼ (Fixed docker run argument array, no shell interpolation)
[3. Tier 3: Isolated One-Shot clamscan Container (UID/GID 1002:1002)]
  - --entrypoint clamscan, --pull=never, pinned CLAMAV_IMAGE_DIGEST (@sha256:<64-hex>)
  - --network=none, --read-only, --cap-drop=ALL, --security-opt=no-new-privileges
  - --cpus=1.0, --memory=1536m, --memory-swap=1536m, --pids-limit=64, bounded --tmpfs /tmp
  - Mounts ONLY /scan/payload:ro (single file) and /var/lib/clamav:ro
```

An attachment MUST remain undownloadable (`409 Conflict` while `pending_scan`/`scanning`, `403 Forbidden` when `blocked`, `422 Unprocessable Entity` when `failed`) until every host validation, container scan (`exit 0`), receipt verification, and post-scan integrity check passes end-to-end.

---

## 2. Host Directory Ownership, Permissions & Boundaries

Base root directory: `ATTACHMENTS_ROOT_DIR=/var/lib/ametheus-attachments` (also honors `ATTACHMENT_STORAGE_ROOT`).

| Path | Owner:Group | Mode | Access Rules & Boundaries |
|---|---|---|---|
| `/var/lib/ametheus-attachments/` | `root:root` | `0755` | Storage root container |
| `.../quarantine/` | `ubuntu:ubuntu` | `0700` | Tier 1 (`ubuntu`) streams uploads to `.staging-{id}.part`, hashes/validates, fsyncs, and atomically renames to `{id}`; Tier 2 (`root`) opens via `dir_fd` + `O_NOFOLLOW` and unlinks only after `(st_dev, st_ino)` match |
| `.../clean/` | `root:ubuntu` | `0750` | Exclusively written by Tier 2 (`0640`, `0:UBUNTU_GID`); Tier 1 (`ubuntu`) has read-only access and NEVER writes or unlinks |
| `.../blocked/` | `root:root` | `0700` | Exclusively managed by Tier 2 (`0600`, `0:0`); inaccessible to Tier 1 and Docker containers |
| `.../tmp/` | `root:root` | `0700` | Exclusively managed by Tier 2; holds `tmp/staging/`, `tmp/locks/`, `tmp/receipts/` |
| `.../tmp/staging/` | `root:root` | `0700` | Holds per-request `tmp/staging/<request_id>/payload` (`0700` dir, `0640` file, `0:CLAMAV_GID`) |
| `.../tmp/locks/` | `root:root` | `0700` | Exclusive `fcntl.flock` locks (`<attachment_id>.lock`) |
| `.../tmp/receipts/` | `root:root` | `0700` | Atomic fsynced durable receipts (`<attachment_id>.json`, `0600`) |
| `.../clamav-db/` | `1002:1002` | `0755` | Read-only ClamAV signature mount |
| `/run/ametheus-scanner/` | `root:ubuntu` | `0750` | Systemd `RuntimeDirectory=ametheus-scanner` |
| `/run/ametheus-scanner/scanner.sock` | `root:ubuntu` | `0660` | Unix-domain stream socket connecting Tier 1 (`ubuntu`) to Tier 2 (`root`) |

---

## 3. TOCTOU & Race-Condition Protection (Mandatory POSIX Semantics)

To eliminate time-of-check to time-of-use (TOCTOU) races and symlink substitution:

1. **Directory File Descriptors (`O_DIRECTORY`):** Tier 2 opens `quarantine/`, `clean/`, `blocked/`, `tmp/staging/`, and `tmp/receipts/` using directory descriptors (`O_RDONLY | O_DIRECTORY | O_CLOEXEC`).
2. **Non-Following Opens (`O_NOFOLLOW`):** Every payload read or verification open in Tier 1 and Tier 2 passes `O_RDONLY | O_NOFOLLOW | O_CLOEXEC` (using `openat` on `dir_fd` where supported by Linux).
3. **Descriptor `fstat()` Verification:** Immediately after opening the file descriptor, verify `stat.S_ISREG(st.st_mode)` and `st.st_size` directly on the open descriptor (`os.fstat(fd)`), capturing `(q_dev, q_ino) = (st.st_dev, st.st_ino)` for `quarantine/<attachment_id>`.
4. **Stream Directly From Verified FD:** Copy bytes into `tmp/staging/<request_id>/payload` and compute SHA-256 + `size_bytes` directly from that already-opened FD (never re-opening by path mid-copy).
5. **Inode-Verified `unlinkat()`:** Before unlinking `quarantine/<attachment_id>` after promotion, `fstatat(quarantine_dir_fd, attachment_id, follow_symlinks=False)` MUST confirm `(st.st_dev, st.st_ino) == (q_dev, q_ino)`. If the inode changed mid-scan, the worker aborts the unlink and logs a security violation rather than deleting a replaced file.
6. **Clean & Download Verification:** Both post-scan orchestrator verification and `GET /api/v1/support/attachments/{attachment_id}` open `clean/<attachment_id>` once with `O_NOFOLLOW`, assert `S_ISREG(fstat.st_mode)` and `st_size == expected_size_bytes`, compute SHA-256 directly from that open FD, and (on download) `lseek(fd, 0, SEEK_SET)` to stream the exact verified inode.

---

## 4. Non-Decompressing Host Validation & Locked-Down ClamAV 1.5.5 Policy

- **Host-Side O(1) Validation (`app/services/attachment_validator.py`):**
  - Validates sanitized display filenames (rejecting `..`, `/`, `\`, drive prefixes, null bytes).
  - Enforces `1 <= size_bytes <= MAX_ATTACHMENT_BYTES` and `O_NOFOLLOW` / regular file checks.
  - Inspects magic bytes against the safe allowlist (`image/png`, `image/jpeg`, `image/webp`, `image/gif`, `application/pdf`, `application/zip`, `text/plain`, `text/csv`, `text/markdown`, `application/json`), rejecting active HTML/SVG (`text/html`, `image/svg+xml`) and executables (`MZ`, `\x7fELF`, Mach-O, shebang scripts), and verifying filename extension matches detected MIME.
  - **Zero Host Archive Decompression:** `zipfile` or recursive archive extraction is prohibited on the host.
- **Container-Side ClamAV 1.5.5 Scanning:**
  - Before enabling production scanning on Ubuntu, verify every flag below against `clamscan --help` on the installed ARM64 ClamAV 1.5.5 image (`docker run --rm --pull=never --entrypoint clamscan <CLAMAV_IMAGE_DIGEST> --help`).
  - Invoked strictly with fixed arguments and pinned `CLAMAV_IMAGE_DIGEST` (`@sha256:<64-hex>`):

```text
docker run \
  --rm \
  --pull=never \
  --name ametheus-scan-<request_id> \
  --entrypoint clamscan \
  --network=none \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --user 1002:1002 \
  --cpus=1.0 \
  --memory=1536m \
  --memory-swap=1536m \
  --pids-limit=64 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  -v /var/lib/ametheus-attachments/tmp/staging/<request_id>/payload:/scan/payload:ro \
  -v /var/lib/ametheus-attachments/clamav-db:/var/lib/clamav:ro \
  <CLAMAV_IMAGE_DIGEST> \
  --database=/var/lib/clamav \
  --tempdir=/tmp \
  --scan-archive=yes \
  --alert-exceeds-max=yes \
  --alert-encrypted=yes \
  --alert-broken=yes \
  --follow-file-symlinks=0 \
  --follow-dir-symlinks=0 \
  --max-filesize=10485760 \
  --max-scansize=26214400 \
  --max-files=100 \
  --max-recursion=2 \
  --max-scantime=25000 \
  --no-summary \
  --stdout \
  /scan/payload
```

Container exit code semantics (`CONTAINER_TIMEOUT_SECONDS=30.0`):
- **Exit `0`:** Clean -> proceed to verified promotion (`clean/`).
- **Exit `1`:** Threat, encrypted archive, broken/malformed/uninspectable archive, or archive-limit exceeded -> fail-closed `blocked` verdict (`MALWARE_DETECTED`, `ENCRYPTED_ARCHIVE_BLOCKED`, `ARCHIVE_LIMIT_EXCEEDED`, `ARCHIVE_BROKEN_BLOCKED`). Moves staged artifact atomically to `blocked/<attachment_id>` (`0600`), writes `blocked` receipt, inode-verified unlinks `quarantine/<attachment_id>`.
- **Exit `>= 2` or Timeout:** Unrecoverable scanner failure or uninspectable error -> force-kills/removes container (`docker rm -f`), removes staging directory, **preserves `quarantine/<attachment_id>`**, returns `verdict="error"`, `retryable=True` (never transitions to `clean`).

---

## 5. Unix-Domain Socket Protocol (Version 1 Request / Response Contract)

Transport: `AF_UNIX`, `SOCK_STREAM`, newline-delimited UTF-8 JSON (`16 KiB` max request / `64 KiB` max response). FastAPI defaults: `connect_timeout = 2.0s`, `read_timeout = 45.0s`.

### Request JSON (Exact 5 Keys Allowed)
```json
{
  "protocol_version": 1,
  "request_id": "2c8d30f0-8a52-4b02-9a3f-9d1a0d6a7b11",
  "attachment_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
  "expected_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "expected_size_bytes": 1024
}
```

### Response JSON
```json
{
  "protocol_version": 1,
  "request_id": "2c8d30f0-8a52-4b02-9a3f-9d1a0d6a7b11",
  "attachment_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
  "verdict": "clean",
  "retryable": false,
  "reason_code": "CLEAN",
  "malware_signature": null,
  "verified_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "verified_size_bytes": 1024,
  "scanner_image_digest": "clamav/clamav@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "detail": "Scan passed cleanly and artifact promoted."
}
```

Tier 1 rejects any clean response if `protocol_version != 1`, `request_id`/`attachment_id` mismatch, `verdict` not in `{"clean", "blocked", "error"}`, `verified_sha256 != expected_sha256`, `verified_size_bytes != expected_size_bytes`, or `scanner_image_digest` is empty/missing.

---

## 6. Scan-to-Promotion Pipeline, Durable Receipts & Crash Recovery

### 14-Step Scan-to-Promotion Order (ClamAV MUST exit 0 BEFORE touching `clean/`)
1. Acquire exclusive `fcntl.flock` on `tmp/locks/<attachment_id>.lock`.
2. Check `tmp/receipts/<attachment_id>.json`: if a valid `clean` receipt exists AND `clean/<attachment_id>` passes `O_NOFOLLOW` + `fstat` + SHA-256 + `size_bytes`, replay `verdict="clean"` idempotently (cleaning any leftover `quarantine/<attachment_id>`).
3. If `clean/<attachment_id>` exists without a valid matching receipt or fails hash verification, quarantine it immediately to `blocked/unverified_<attachment_id>` so unverified artifacts are never served.
4. Check `blocked/<attachment_id>` for idempotent `blocked` replay.
5. Open `quarantine/<attachment_id>` via `dir_fd` + `O_RDONLY | O_NOFOLLOW | O_CLOEXEC`, assert `S_ISREG` + `st_size == expected_size_bytes`, record `(q_dev, q_ino)`.
6. Stream directly from that open FD into `tmp/staging/<request_id>/payload` (`0700` dir, `0640` file, `chown` `0:CLAMAV_GID`), computing SHA-256 and `size_bytes`. If mismatched -> quarantine directly to `blocked/<attachment_id>`, write `blocked` receipt (`QUARANTINE_INTEGRITY_MISMATCH`), inode-verify and unlink `quarantine/<attachment_id>`.
7. Execute isolated one-shot `clamscan` container on `/scan/payload:ro` with `CONTAINER_TIMEOUT_SECONDS`.
8. On exit `>= 2` or timeout -> kill/remove container, delete staging, preserve `quarantine/<attachment_id>`, return `verdict="error"`, `retryable=True`.
9. On exit `1` -> promote staged artifact to `blocked/<attachment_id>` (`0600`, `0:0`), write `blocked` receipt (`fsync`), verify `(q_dev, q_ino)` and `unlinkat` `quarantine/<attachment_id>`, remove staging, return `verdict="blocked"`, `retryable=False`.
10. On exit `0`: re-open staged `payload` (`O_NOFOLLOW`), verify `S_ISREG`, `st_size`, and SHA-256.
11. Write `clean/.tmp.<request_id>` (`0640`, `chown 0:UBUNTU_GID`, `fsync`), atomically `renameat` -> `clean/<attachment_id>`, and `fsync` `clean/` directory.
12. Re-open `clean/<attachment_id>` (`O_NOFOLLOW`) and verify SHA-256 and `st_size`.
13. Write atomic `fsync`ed receipt `tmp/receipts/<attachment_id>.json` (`0600`) recording `scanner_image_digest`, `sha256`, `size_bytes`, `verdict`, `timestamp`, and `reason_code`.
14. Verify `(q_dev, q_ino)` of `quarantine/<attachment_id>` via `fstatat(..., follow_symlinks=False)` before calling `unlinkat()` + `fsync` `quarantine/`, remove `tmp/staging/<request_id>`, and return `verdict="clean"`.

### Startup & On-Demand Crash Recovery (`recover_worker_state`)
- Removes orphaned `tmp/staging/*` directories (whose lock/request is not active) and leftover `clean/.tmp.*` temporary files.
- Audits every file in `clean/`: any file without a valid, parseable `clean` receipt in `tmp/receipts/<attachment_id>.json` matching its exact `sha256` and `size_bytes` is moved out of `clean/` to `blocked/unverified_<attachment_id>`.
- Reclaims expired FastAPI MongoDB `scanning` leases (`lease_expires_at < now`) back to `pending_scan` (up to `MAX_SCAN_ATTEMPTS`), or `failed` once attempts are exhausted.

---

## 7. Authenticated Attachment-Only Download Responses

`GET /api/v1/support/attachments/{attachment_id}` validates authentication, ticket-owner/staff RBAC, UUIDv4 ID, terminal `scan_status` (`pending_scan`/`scanning` -> `409`, `blocked` -> `403`, `failed` -> `422`), and single-FD `O_NOFOLLOW` + `fstat` + SHA-256 verification on `clean/<attachment_id>`.

Every `200 OK` download response MUST set:
- `Content-Disposition: attachment; filename="<rfc6266_sanitized_filename>"` *(strictly attachment-only; `inline` is forbidden)*
- `Content-Type: <verified_detected_mime>` *(HTML and SVG never served as executable types; coerced to `application/octet-stream` if encountered)*
- `X-Content-Type-Options: nosniff`
- `Content-Security-Policy: sandbox`
- `Cache-Control: private, no-store`

---

## 8. Canonical Environment Variables

| Variable | Default / Alias | Used By |
|---|---|---|
| `ATTACHMENTS_ROOT_DIR` | `/var/lib/ametheus-attachments` (`ATTACHMENT_STORAGE_ROOT`) | FastAPI & Worker |
| `SCANNER_SOCKET_PATH` | `/run/ametheus-scanner/scanner.sock` (`ATTACHMENT_SCANNER_SOCKET_PATH`) | FastAPI & Worker |
| `CLAMAV_IMAGE_DIGEST` | `clamav/clamav@sha256:REPLACE_WITH_VERIFIED_IMAGE_DIGEST` (`ATTACHMENT_CLAMAV_IMAGE`) | Worker |
| `CLAMAV_DB_DIR` | `/var/lib/ametheus-attachments/clamav-db` (`ATTACHMENT_CLAMAV_DB_DIR`) | Worker |
| `CLAMAV_UID` / `CLAMAV_GID` | `1002` / `1002` (`ATTACHMENT_CLAMAV_UID` / `_GID`) | Worker |
| `UBUNTU_GID` | Auto-resolved `ubuntu` group GID (or numeric `UBUNTU_GID`) | Worker |
| `CONTAINER_TIMEOUT_SECONDS` | `30.0` (`ATTACHMENT_SCANNER_TIMEOUT_SECONDS`) | Worker |
| `ATTACHMENT_SCANNER_CONNECT_TIMEOUT_SECONDS` | `2.0` | FastAPI Client |
| `ATTACHMENT_SCANNER_READ_TIMEOUT_SECONDS` | `45.0` | FastAPI Client |
| `MAX_ATTACHMENT_BYTES` | `10485760` (10 MiB; `ATTACHMENT_MAX_SIZE_BYTES`) | FastAPI & Worker |
| `MAX_SCAN_ATTEMPTS` | `5` (`ATTACHMENT_SCAN_MAX_RETRIES`) | FastAPI Orchestrator |
| `ATTACHMENT_SCAN_LEASE_SECONDS` | `240` | FastAPI Orchestrator |
| `ATTACHMENT_MAX_ARCHIVE_ENTRIES` | `100` | Worker (`--max-files`) |
| `ATTACHMENT_MAX_ARCHIVE_DEPTH` | `2` | Worker (`--max-recursion`) |
| `ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED_BYTES` | `26214400` (25 MiB) | Worker (`--max-scansize`) |
| `CLAMAV_MAX_SCANTIME_MS` | `25000` | Worker (`--max-scantime`) |
| `ATTACHMENT_SCANNER_CPUS` | `1.0` | Worker (`--cpus`) |
| `ATTACHMENT_SCANNER_MEMORY` | `1536m` | Worker (`--memory`, `--memory-swap`) |
| `ATTACHMENT_SCANNER_PIDS_LIMIT` | `64` | Worker (`--pids-limit`) |
| `ATTACHMENT_SCANNER_TMPFS_SIZE` | `64m` | Worker (`--tmpfs /tmp:...`) |
