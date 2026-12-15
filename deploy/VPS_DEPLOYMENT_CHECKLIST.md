# Ametheus Ubuntu ARM64 VPS Deployment Checklist (Protocol v2.0)

Run these commands directly on your Ubuntu VPS **after** `git pull` inside `/home/ubuntu/backend`:

## 1. Pull Repository Updates
```bash
cd /home/ubuntu/backend
git pull origin main
```

## 2. Verify ClamAV 1.5.5 Image & Resolve Immutable `@sha256:` Digest
```bash
# Confirm your pulled ARM64 ClamAV image digest:
docker inspect --format='{{index .RepoDigests 0}}' clamav/clamav:1.5_base-debian13-slim

# Verify ClamAV 1.5.5 flags accepted by your pulled ARM64 image:
docker run --rm --pull=never --entrypoint clamscan \
  --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --user 1002:1002 --cpus=1.0 --memory=1536m --memory-swap=1536m --pids-limit=64 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  -v /var/lib/ametheus-attachments/clamav-db:/var/lib/clamav:ro \
  "$(docker inspect --format='{{index .RepoDigests 0}}' clamav/clamav:1.5_base-debian13-slim)" \
  --scan-archive=yes --alert-exceeds-max=yes --alert-encrypted=yes --alert-broken=yes \
  --follow-file-symlinks=0 --follow-dir-symlinks=0 --max-scantime=25000 --version
```

## 3. Configure Host Storage Directories & Strict Permissions
```bash
sudo install -d -o root -g root -m 0755 /var/lib/ametheus-attachments
sudo install -d -o ubuntu -g ubuntu -m 0700 /var/lib/ametheus-attachments/quarantine
sudo install -d -o root -g ubuntu -m 0750 /var/lib/ametheus-attachments/clean
sudo install -d -o root -g root -m 0700 /var/lib/ametheus-attachments/blocked
sudo install -d -o root -g root -m 0700 /var/lib/ametheus-attachments/tmp
sudo install -d -o root -g root -m 0700 /var/lib/ametheus-attachments/tmp/staging
sudo install -d -o root -g root -m 0700 /var/lib/ametheus-attachments/tmp/receipts
sudo install -d -o root -g root -m 0700 /var/lib/ametheus-attachments/tmp/locks
sudo chown -R 1002:1002 /var/lib/ametheus-attachments/clamav-db
```

## 4. Configure `/home/ubuntu/backend/.env`
Append or verify these required Protocol v2.0 variables in `/home/ubuntu/backend/.env`:
```env
ATTACHMENTS_ROOT_DIR=/var/lib/ametheus-attachments
SCANNER_SOCKET_PATH=/run/ametheus-scanner/scanner.sock
MAX_ATTACHMENT_BYTES=10485760
MAX_SCAN_ATTEMPTS=5
CONTAINER_TIMEOUT_SECONDS=30.0
CLAMAV_IMAGE_DIGEST=clamav/clamav@sha256:<REPLACE_WITH_OUTPUT_FROM_STEP_2>
CLAMAV_DB_DIR=/var/lib/ametheus-attachments/clamav-db
CLAMAV_UID=1002
CLAMAV_GID=1002
UBUNTU_GID=<RUN_id_-g_ubuntu>
CLAMAV_MAX_SCANTIME_MS=25000
ATTACHMENT_SCANNER_ENABLED=true
ATTACHMENT_SCANNER_CONNECT_TIMEOUT_SECONDS=2.0
ATTACHMENT_SCANNER_TIMEOUT_SECONDS=45.0
```

Validate worker config before starting systemd (must exit `0`):
```bash
sudo -u root bash -c 'set -a && source /home/ubuntu/backend/.env && set +a && /home/ubuntu/backend/.venv/bin/python -m app.workers.attachment_scanner_worker --check-config'
```

## 5. Install & Start Systemd Services
```bash
sudo cp /home/ubuntu/backend/deploy/systemd/ametheus-scanner-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ametheus-scanner-worker.service
sudo systemctl status ametheus-scanner-worker.service --no-pager

# Confirm Unix socket ownership & mode (expected: 0660 root:ubuntu):
ls -l /run/ametheus-scanner/scanner.sock

# Restart your existing Ametheus FastAPI systemd service (replace unit name if different):
sudo systemctl restart ametheus-backend.service
```

## 6. Run Full Linux Verification Suite (Including `AF_UNIX` & `flock` Tests)
```bash
cd /home/ubuntu/backend
./.venv/bin/python -m pytest tests/test_attachment_security_scanning.py -v
```
