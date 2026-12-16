#!/usr/bin/env bash
set -euo pipefail

# Install the root-owned privileged Ametheus verification-attachment cleanup helper
# outside the ubuntu-writable repository using a private staging directory, pre-activation
# validation, atomic target replacement, and full rollback on failure.
#
# Standard operator usage on Ubuntu VPS:
#   sudo bash deploy/scripts/install-cleanup-helper.sh
#   sudo bash deploy/scripts/install-cleanup-helper.sh --with-sudoers

WITH_SUDOERS=false
INSTALL_PREFIX="/usr/local"
SUDOERS_DIR="/etc/sudoers.d"
SUDOERS_NAME="ametheus-attachment-cleanup"
TEST_SRC_ROOT=""
TEST_SUDOERS_SRC=""
TEST_EXPECTED_UID=""
TEST_MODE=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-sudoers)
      WITH_SUDOERS=true
      shift
      ;;
    --test-prefix)
      TEST_MODE=true
      INSTALL_PREFIX="$2"
      shift 2
      ;;
    --test-sudoers-dir)
      TEST_MODE=true
      SUDOERS_DIR="$2"
      shift 2
      ;;
    --test-src-root)
      TEST_MODE=true
      TEST_SRC_ROOT="$2"
      shift 2
      ;;
    --test-sudoers-src)
      TEST_MODE=true
      TEST_SUDOERS_SRC="$2"
      shift 2
      ;;
    --test-expected-uid)
      TEST_MODE=true
      TEST_EXPECTED_UID="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: sudo bash $0 [--with-sudoers]"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_BACKEND_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
BACKEND_ROOT="${TEST_SRC_ROOT:-${DEFAULT_BACKEND_ROOT}}"

if [[ "${TEST_MODE}" == "true" ]]; then
  # Guard against misusing test options on real production system paths.
  case "${INSTALL_PREFIX}" in
    ""|"/"|"/usr"|"/usr/local")
      echo "ERROR: --test-prefix cannot target production prefix '${INSTALL_PREFIX}'." >&2
      exit 2
      ;;
  esac
  if [[ "${WITH_SUDOERS}" == "true" ]]; then
    case "${SUDOERS_DIR}" in
      ""|"/"|"/etc"|"/etc/sudoers.d")
        echo "ERROR: --test-sudoers-dir cannot target production directory '${SUDOERS_DIR}'." >&2
        exit 2
        ;;
    esac
  fi
  EXPECTED_UID="${TEST_EXPECTED_UID:-0}"
  EXPECTED_GID="$(id -g "${EXPECTED_UID}" 2>/dev/null || id -g)"
  if [[ "${EXPECTED_UID}" == "0" && "${EUID}" -ne 0 ]]; then
    echo "ERROR: Must be run as root when expected UID is 0." >&2
    exit 1
  fi
else
  if [[ "${EUID}" -ne 0 ]]; then
    echo "ERROR: Must be run as root (e.g. sudo bash $0)." >&2
    exit 1
  fi
  EXPECTED_UID="0"
  EXPECTED_GID="0"
fi

SRC_BIN="${BACKEND_ROOT}/deploy/bin/ametheus-cleanup-test-attachment"
SRC_SUDOERS="${TEST_SUDOERS_SRC:-${BACKEND_ROOT}/deploy/sudoers/ametheus-attachment-cleanup.sudoers}"
SRC_WORKERS_INIT="${BACKEND_ROOT}/app/workers/__init__.py"
SRC_SCANNER="${BACKEND_ROOT}/app/workers/attachment_scanner_worker.py"
SRC_HELPER="${BACKEND_ROOT}/app/workers/attachment_cleanup_helper.py"

DEST_SBIN="${INSTALL_PREFIX}/sbin"
DEST_LIB_PARENT="${INSTALL_PREFIX}/lib"
DEST_BIN="${DEST_SBIN}/ametheus-cleanup-test-attachment"
DEST_LIB="${DEST_LIB_PARENT}/ametheus-cleanup"
DEST_SUDOERS="${SUDOERS_DIR}/${SUDOERS_NAME}"

for f in "${SRC_BIN}" "${SRC_WORKERS_INIT}" "${SRC_SCANNER}" "${SRC_HELPER}"; do
  if [[ -L "${f}" || ! -f "${f}" ]]; then
    echo "ERROR: Required source file missing or symlink: ${f}" >&2
    exit 1
  fi
done
if [[ "${WITH_SUDOERS}" == "true" ]]; then
  if [[ -L "${SRC_SUDOERS}" || ! -f "${SRC_SUDOERS}" ]]; then
    echo "ERROR: Required sudoers source file missing or symlink: ${SRC_SUDOERS}" >&2
    exit 1
  fi
fi

if [[ ! -x "/usr/bin/python3" ]]; then
  echo "ERROR: /usr/bin/python3 is missing or not executable." >&2
  exit 1
fi

verify_secure_dir() {
  local dir_check="$1"
  if [[ -L "${dir_check}" || ! -d "${dir_check}" ]]; then
    echo "ERROR: Required directory ${dir_check} must be a real directory (not symlink)." >&2
    return 1
  fi
  local owner_uid mode_oct
  owner_uid="$(stat -c '%u' "${dir_check}")"
  mode_oct="$(stat -c '%a' "${dir_check}")"
  if [[ "${owner_uid}" != "${EXPECTED_UID}" ]]; then
    echo "ERROR: ${dir_check} must be owned by uid=${EXPECTED_UID}, got uid=${owner_uid}." >&2
    return 1
  fi
  if (( (8#${mode_oct} & 022) != 0 )); then
    echo "ERROR: ${dir_check} has group/world write permission (${mode_oct})." >&2
    return 1
  fi
}

verify_staged_regular_file() {
  local fpath="$1" expected_mode="$2" allow_empty="${3:-false}"
  if [[ -L "${fpath}" || ! -f "${fpath}" ]]; then
    echo "ERROR: Staged entry is missing, symlinked, or not a regular file: ${fpath}" >&2
    return 1
  fi
  local owner_uid mode_oct size_bytes
  owner_uid="$(stat -c '%u' "${fpath}")"
  mode_oct="$(stat -c '%a' "${fpath}")"
  size_bytes="$(stat -c '%s' "${fpath}")"
  if [[ "${owner_uid}" != "${EXPECTED_UID}" ]]; then
    echo "ERROR: Staged file ${fpath} owner uid=${owner_uid} != ${EXPECTED_UID}." >&2
    return 1
  fi
  if [[ "${mode_oct}" != "${expected_mode}" ]]; then
    echo "ERROR: Staged file ${fpath} mode=${mode_oct} != ${expected_mode}." >&2
    return 1
  fi
  if (( (8#${mode_oct} & 022) != 0 )); then
    echo "ERROR: Staged file ${fpath} has forbidden group/world write bits (${mode_oct})." >&2
    return 1
  fi
  if [[ "${allow_empty}" != "true" && "${size_bytes}" -le 0 ]]; then
    echo "ERROR: Staged file ${fpath} is unexpectedly empty." >&2
    return 1
  fi
}

if [[ "${TEST_MODE}" == "false" ]]; then
  for dir_check in "/usr" "/usr/local" "/usr/local/sbin" "/usr/local/lib"; do
    verify_secure_dir "${dir_check}"
  done
  if [[ "${WITH_SUDOERS}" == "true" ]]; then
    for dir_check in "/etc" "/etc/sudoers.d"; do
      verify_secure_dir "${dir_check}"
    done
  fi
else
  for dir_check in "${INSTALL_PREFIX}" "${DEST_SBIN}" "${DEST_LIB_PARENT}"; do
    verify_secure_dir "${dir_check}"
  done
  if [[ "${WITH_SUDOERS}" == "true" ]]; then
    verify_secure_dir "${SUDOERS_DIR}"
  fi
fi

for check_no_link in "${DEST_BIN}" "${DEST_LIB}" "${DEST_LIB}/app" "${DEST_LIB}/app/workers"; do
  if [[ -L "${check_no_link}" ]]; then
    echo "ERROR: Refusing to install over symlink: ${check_no_link}" >&2
    exit 1
  fi
done
if [[ "${WITH_SUDOERS}" == "true" && -L "${DEST_SUDOERS}" ]]; then
  echo "ERROR: Refusing to overwrite symlink ${DEST_SUDOERS}" >&2
  exit 1
fi

VISUDO_BIN="$(command -v visudo || true)"
if [[ -z "${VISUDO_BIN}" && -x "/usr/sbin/visudo" ]]; then
  VISUDO_BIN="/usr/sbin/visudo"
fi
if [[ "${WITH_SUDOERS}" == "true" ]]; then
  if [[ -z "${VISUDO_BIN}" || ! -x "${VISUDO_BIN}" ]]; then
    echo "ERROR: visudo binary not found for sudoers validation." >&2
    exit 1
  fi
  "${VISUDO_BIN}" -cf "${SRC_SUDOERS}"
fi

umask 022

INSTALL_COMMITTED=false
HAD_OLD_LIB=false
LIB_BACKED_UP=false
LIB_ACTIVATED=false
HAD_OLD_BIN=false
BIN_ACTIVATED=false
HAD_OLD_SUDOERS=false
SUDOERS_ACTIVATED=false

STAGE_WORK_DIR=""
STAGE_LIB=""
BACKUP_LIB=""
STAGE_BIN=""
BACKUP_BIN=""
STAGE_SUDOERS=""
BACKUP_SUDOERS=""

cleanup_or_rollback() {
  local rc=$?
  set +e
  if [[ "${INSTALL_COMMITTED}" != "true" ]]; then
    if [[ "${SUDOERS_ACTIVATED}" == "true" ]]; then
      if [[ "${HAD_OLD_SUDOERS}" == "true" && -f "${BACKUP_SUDOERS}" ]]; then
        mv -f "${BACKUP_SUDOERS}" "${DEST_SUDOERS}"
        chmod 0440 "${DEST_SUDOERS}"
        chown "${EXPECTED_UID}:${EXPECTED_GID}" "${DEST_SUDOERS}"
      else
        rm -f "${DEST_SUDOERS}"
      fi
    fi

    if [[ "${BIN_ACTIVATED}" == "true" ]]; then
      if [[ "${HAD_OLD_BIN}" == "true" && -f "${BACKUP_BIN}" ]]; then
        mv -f "${BACKUP_BIN}" "${DEST_BIN}"
        chmod 0755 "${DEST_BIN}"
        chown "${EXPECTED_UID}:${EXPECTED_GID}" "${DEST_BIN}"
      else
        rm -f "${DEST_BIN}"
      fi
    fi

    if [[ "${LIB_ACTIVATED}" == "true" ]]; then
      rm -rf "${DEST_LIB}"
    fi
    if [[ "${LIB_BACKED_UP}" == "true" && -d "${BACKUP_LIB}" && ! -e "${DEST_LIB}" ]]; then
      mv "${BACKUP_LIB}" "${DEST_LIB}"
    fi
  fi

  if [[ -n "${STAGE_BIN}" && -e "${STAGE_BIN}" ]]; then
    rm -f "${STAGE_BIN}"
  fi
  if [[ -n "${STAGE_SUDOERS}" && -e "${STAGE_SUDOERS}" ]]; then
    rm -f "${STAGE_SUDOERS}"
  fi
  if [[ -n "${STAGE_WORK_DIR}" && -d "${STAGE_WORK_DIR}" ]]; then
    rm -rf "${STAGE_WORK_DIR}"
  fi
  exit "${rc}"
}
trap cleanup_or_rollback EXIT

# Create private staging root inside DEST_LIB_PARENT so `mv STAGE_LIB -> DEST_LIB`
# is an atomic same-filesystem directory rename.
STAGE_WORK_DIR="$(mktemp -d "${DEST_LIB_PARENT}/.ametheus-cleanup-stage.XXXXXX")"
chmod 0700 "${STAGE_WORK_DIR}"
chown "${EXPECTED_UID}:${EXPECTED_GID}" "${STAGE_WORK_DIR}"

STAGE_LIB="${STAGE_WORK_DIR}/ametheus-cleanup-new"
BACKUP_LIB="${STAGE_WORK_DIR}/ametheus-cleanup-backup"
BACKUP_BIN="${STAGE_WORK_DIR}/ametheus-cleanup-test-attachment.backup"
BACKUP_SUDOERS="${STAGE_WORK_DIR}/ametheus-attachment-cleanup.sudoers.backup"

install -d -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0755 \
  "${STAGE_LIB}" \
  "${STAGE_LIB}/app" \
  "${STAGE_LIB}/app/workers"

# Explicit empty app/__init__.py prevents PEP 420 multi-dir namespace package merging.
install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0644 /dev/null "${STAGE_LIB}/app/__init__.py"
install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0644 "${SRC_WORKERS_INIT}" "${STAGE_LIB}/app/workers/__init__.py"
install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0644 "${SRC_SCANNER}" "${STAGE_LIB}/app/workers/attachment_scanner_worker.py"
install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0644 "${SRC_HELPER}" "${STAGE_LIB}/app/workers/attachment_cleanup_helper.py"

# Stage new executable directly in DEST_SBIN for same-dir atomic rename onto DEST_BIN.
STAGE_BIN="$(mktemp "${DEST_SBIN}/.ametheus-cleanup-test-attachment.stage.XXXXXX")"
install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0755 "${SRC_BIN}" "${STAGE_BIN}"

# Verify ALL staged directories and files strictly before modifying any live destination.
for dcheck in "${STAGE_LIB}" "${STAGE_LIB}/app" "${STAGE_LIB}/app/workers"; do
  verify_secure_dir "${dcheck}"
  dmode="$(stat -c '%a' "${dcheck}")"
  if [[ "${dmode}" != "755" ]]; then
    echo "ERROR: Staged directory ${dcheck} mode=${dmode} != 755." >&2
    exit 1
  fi
done
verify_staged_regular_file "${STAGE_LIB}/app/__init__.py" "644" "true"
verify_staged_regular_file "${STAGE_LIB}/app/workers/__init__.py" "644" "true"
verify_staged_regular_file "${STAGE_LIB}/app/workers/attachment_scanner_worker.py" "644" "false"
verify_staged_regular_file "${STAGE_LIB}/app/workers/attachment_cleanup_helper.py" "644" "false"
verify_staged_regular_file "${STAGE_BIN}" "755" "false"

if [[ "${WITH_SUDOERS}" == "true" ]]; then
  STAGE_SUDOERS="$(mktemp "${SUDOERS_DIR}/.ametheus-attachment-cleanup.stage.XXXXXX")"
  install -o "${EXPECTED_UID}" -g "${EXPECTED_GID}" -m 0440 "${SRC_SUDOERS}" "${STAGE_SUDOERS}"
  verify_staged_regular_file "${STAGE_SUDOERS}" "440" "false"
  "${VISUDO_BIN}" -cf "${STAGE_SUDOERS}"
fi

# Back up existing installation cleanly before swapping targets.
if [[ -e "${DEST_LIB}" ]]; then
  verify_secure_dir "${DEST_LIB}"
  HAD_OLD_LIB=true
  mv "${DEST_LIB}" "${BACKUP_LIB}"
  LIB_BACKED_UP=true
fi
if [[ -e "${DEST_BIN}" ]]; then
  HAD_OLD_BIN=true
  cp -p "${DEST_BIN}" "${BACKUP_BIN}"
fi
if [[ "${WITH_SUDOERS}" == "true" && -e "${DEST_SUDOERS}" ]]; then
  HAD_OLD_SUDOERS=true
  cp -p "${DEST_SUDOERS}" "${BACKUP_SUDOERS}"
fi

# Atomic activations (any failure from here down restores prior valid state via trap).
mv "${STAGE_LIB}" "${DEST_LIB}"
LIB_ACTIVATED=true

mv -f "${STAGE_BIN}" "${DEST_BIN}"
STAGE_BIN=""
BIN_ACTIVATED=true
verify_staged_regular_file "${DEST_BIN}" "755" "false"

if [[ "${WITH_SUDOERS}" == "true" ]]; then
  mv -f "${STAGE_SUDOERS}" "${DEST_SUDOERS}"
  STAGE_SUDOERS=""
  chmod 0440 "${DEST_SUDOERS}"
  chown "${EXPECTED_UID}:${EXPECTED_GID}" "${DEST_SUDOERS}"
  SUDOERS_ACTIVATED=true
  verify_staged_regular_file "${DEST_SUDOERS}" "440" "false"
  "${VISUDO_BIN}" -cf "${DEST_SUDOERS}"
fi

INSTALL_COMMITTED=true
rm -rf "${STAGE_WORK_DIR}"

echo "Installed privileged helper executable: ${DEST_BIN}"
echo "Installed root-owned helper modules:   ${DEST_LIB}"
if [[ "${WITH_SUDOERS}" == "true" ]]; then
  echo "Installed validated sudoers rule:      ${DEST_SUDOERS}"
else
  echo "Skipped sudoers installation (pass --with-sudoers to install ${DEST_SUDOERS})."
fi
