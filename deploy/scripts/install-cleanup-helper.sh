#!/usr/bin/env bash
set -euo pipefail

# Install the root-owned privileged Ametheus verification-attachment cleanup helper
# outside the ubuntu-writable repository.
#
# Usage (explicit operator invocation on Ubuntu VPS):
#   sudo bash deploy/scripts/install-cleanup-helper.sh
#   sudo bash deploy/scripts/install-cleanup-helper.sh --with-sudoers

WITH_SUDOERS=false
for arg in "$@"; do
  case "${arg}" in
    --with-sudoers)
      WITH_SUDOERS=true
      ;;
    -h|--help)
      echo "Usage: sudo bash $0 [--with-sudoers]"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: ${arg}" >&2
      exit 2
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Must be run as root (e.g. sudo bash $0)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

SRC_BIN="${BACKEND_ROOT}/deploy/bin/ametheus-cleanup-test-attachment"
SRC_SUDOERS="${BACKEND_ROOT}/deploy/sudoers/ametheus-attachment-cleanup.sudoers"
SRC_WORKERS_INIT="${BACKEND_ROOT}/app/workers/__init__.py"
SRC_SCANNER="${BACKEND_ROOT}/app/workers/attachment_scanner_worker.py"
SRC_HELPER="${BACKEND_ROOT}/app/workers/attachment_cleanup_helper.py"

DEST_BIN="/usr/local/sbin/ametheus-cleanup-test-attachment"
DEST_LIB="/usr/local/lib/ametheus-cleanup"
DEST_SUDOERS="/etc/sudoers.d/ametheus-attachment-cleanup"

for f in "${SRC_BIN}" "${SRC_SUDOERS}" "${SRC_WORKERS_INIT}" "${SRC_SCANNER}" "${SRC_HELPER}"; do
  if [[ ! -f "${f}" || -L "${f}" ]]; then
    echo "ERROR: Required source file missing or symlink: ${f}" >&2
    exit 1
  fi
done

if [[ ! -x "/usr/bin/python3" ]]; then
  echo "ERROR: /usr/bin/python3 is missing or not executable." >&2
  exit 1
fi

for dir_check in "/usr" "/usr/local" "/usr/local/sbin" "/usr/local/lib"; do
  if [[ -L "${dir_check}" || ! -d "${dir_check}" ]]; then
    echo "ERROR: System directory ${dir_check} must be a real directory (not symlink)." >&2
    exit 1
  fi
  owner_uid="$(stat -c '%u' "${dir_check}")"
  mode_oct="$(stat -c '%a' "${dir_check}")"
  if [[ "${owner_uid}" != "0" ]]; then
    echo "ERROR: ${dir_check} must be owned by root (uid=0), got uid=${owner_uid}." >&2
    exit 1
  fi
  if (( (8#${mode_oct} & 022) != 0 )); then
    echo "ERROR: ${dir_check} has group/world write permission (${mode_oct})." >&2
    exit 1
  fi
done

for check_no_link in "${DEST_BIN}" "${DEST_LIB}" "${DEST_LIB}/app" "${DEST_LIB}/app/workers"; do
  if [[ -L "${check_no_link}" ]]; then
    echo "ERROR: Refusing to install over symlink: ${check_no_link}" >&2
    exit 1
  fi
done

umask 022

install -d -o root -g root -m 0755 \
  "${DEST_LIB}" \
  "${DEST_LIB}/app" \
  "${DEST_LIB}/app/workers"

# Create an explicit empty app/__init__.py in the root-owned lib dir so Python treats
# `app` as a single locked package rather than searching sys.path as a namespace package.
install -o root -g root -m 0644 /dev/null "${DEST_LIB}/app/__init__.py"
install -o root -g root -m 0644 "${SRC_WORKERS_INIT}" "${DEST_LIB}/app/workers/__init__.py"
install -o root -g root -m 0644 "${SRC_SCANNER}" "${DEST_LIB}/app/workers/attachment_scanner_worker.py"
install -o root -g root -m 0644 "${SRC_HELPER}" "${DEST_LIB}/app/workers/attachment_cleanup_helper.py"
install -o root -g root -m 0755 "${SRC_BIN}" "${DEST_BIN}"

# Remove any legacy __pycache__ under DEST_LIB to keep tree strictly static root-owned source files.
rm -rf "${DEST_LIB}/app/__pycache__" "${DEST_LIB}/app/workers/__pycache__"

echo "Installed privileged helper executable: ${DEST_BIN}"
echo "Installed root-owned helper modules:   ${DEST_LIB}"

if [[ "${WITH_SUDOERS}" == "true" ]]; then
  if [[ -L "${DEST_SUDOERS}" ]]; then
    echo "ERROR: Refusing to overwrite symlink ${DEST_SUDOERS}" >&2
    exit 1
  fi
  visudo -cf "${SRC_SUDOERS}"
  TMP_SUDOERS="$(mktemp /etc/sudoers.d/.ametheus-attachment-cleanup.XXXXXX)"
  trap 'rm -f "${TMP_SUDOERS}"' EXIT
  install -o root -g root -m 0440 "${SRC_SUDOERS}" "${TMP_SUDOERS}"
  visudo -cf "${TMP_SUDOERS}"
  mv -f "${TMP_SUDOERS}" "${DEST_SUDOERS}"
  chmod 0440 "${DEST_SUDOERS}"
  chown root:root "${DEST_SUDOERS}"
  visudo -cf "${DEST_SUDOERS}"
  echo "Installed validated sudoers rule:      ${DEST_SUDOERS}"
else
  echo "Skipped sudoers installation (pass --with-sudoers to install ${DEST_SUDOERS})."
fi
