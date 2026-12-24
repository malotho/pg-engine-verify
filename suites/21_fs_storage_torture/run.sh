#!/usr/bin/env bash
# Opt-in Storage / Filesystem Endurance Torture Suite (`--track storage`).
# Runs fio (8k mixed randrw + fdatasync + crc32c verification) plus xfstests `fsx` and `fsstress`
# against --fs-dir locally or on a remote storage host via --storage-exec-prefix (e.g. "ssh user@host").
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
T0="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"

FS_DIR="${FS_TORTURE_DIR:-}"
EXEC_PREFIX="${STORAGE_EXEC_PREFIX:-}"
SECS="${FS_TORTURE_SECONDS:-${SOAK_SECONDS:-60}}"
ART_DIR="${RUN_DIR}/artifacts/fs_torture"
mkdir -p "${ART_DIR}"

if [[ -z "${FS_DIR}" ]]; then
    write_suite_result "${OUT_JSON}" "21_fs_storage_torture" "Layer 6: Ops, Chaos & Soak" "SKIP" "0" \
        "No --fs-dir configured for filesystem torture suite" "{}"
    exit 0
fi

# Build remote-or-local inner script executed via bash -s
INNER_SCRIPT="$(mktemp)"
trap 'rm -f "${INNER_SCRIPT}"' EXIT
cat > "${INNER_SCRIPT}" <<'INNER'
set -euo pipefail
TARGET_DIR="$1"
SECONDS_RUN="$2"
LTP_DIR="${3:-}"
if ! command -v fio >/dev/null 2>&1; then
  echo "MISSING_FIO"
  exit 20
fi
mkdir -p "${TARGET_DIR}/fio" "${TARGET_DIR}/fsx" "${TARGET_DIR}/fsstress"
FSX=""
FSSTRESS=""
for p in ${LTP_DIR:+"${LTP_DIR}/fsx"} /usr/lib/xfstests/ltp/fsx /usr/local/lib/xfstests/ltp/fsx "$(command -v fsx 2>/dev/null || true)"; do
  [[ -n "$p" && -x "$p" ]] && { FSX="$p"; break; }
done
for p in ${LTP_DIR:+"${LTP_DIR}/fsstress"} /usr/lib/xfstests/ltp/fsstress /usr/local/lib/xfstests/ltp/fsstress "$(command -v fsstress 2>/dev/null || true)"; do
  [[ -n "$p" && -x "$p" ]] && { FSSTRESS="$p"; break; }
done

fio \
  --name=pg_storage_soak \
  --directory="${TARGET_DIR}/fio" \
  --ioengine=psync \
  --rw=randrw \
  --rwmixread=65 \
  --bs=8k \
  --size=256M \
  --numjobs=2 \
  --fdatasync=16 \
  --verify=crc32c \
  --verify_fatal=1 \
  --do_verify=1 \
  --time_based \
  --runtime="${SECONDS_RUN}" \
  --group_reporting \
  --output="${TARGET_DIR}/fio_verify.log" &
PID_FIO=$!

PID_FSX=""
if [[ -n "${FSX}" ]]; then
  FSX_OPS=$(( SECONDS_RUN * 800 ))
  (( FSX_OPS < 10000 )) && FSX_OPS=10000
  timeout --signal=INT "$(( SECONDS_RUN + 15 ))" \
    "${FSX}" -N "${FSX_OPS}" -l 8388608 -o 65536 -S 42 -q -W -R "${TARGET_DIR}/fsx/fsx_file" \
    >"${TARGET_DIR}/fsx.log" 2>&1 &
  PID_FSX=$!
fi

PID_FSS=""
if [[ -n "${FSSTRESS}" ]]; then
  FSS_OPS=$(( SECONDS_RUN * 150 ))
  (( FSS_OPS < 3000 )) && FSS_OPS=3000
  timeout --signal=INT "$(( SECONDS_RUN + 15 ))" \
    "${FSSTRESS}" -d "${TARGET_DIR}/fsstress" -n "${FSS_OPS}" -p 4 -s 42 \
    >"${TARGET_DIR}/fsstress.log" 2>&1 &
  PID_FSS=$!
fi

FAIL=0
wait "${PID_FIO}" && echo "FIO_OK" || { echo "FIO_FAIL"; FAIL=1; }
if [[ -n "${PID_FSX}" ]]; then
  set +e; wait "${PID_FSX}"; rc=$?; set -e
  if [[ "$rc" -eq 0 || "$rc" -eq 124 || "$rc" -eq 130 ]] && ! grep -qiE "READ BAD DATA|MISCOMPARE|CORRUPT" "${TARGET_DIR}/fsx.log"; then
    echo "FSX_OK"
  else
    echo "FSX_FAIL:$rc"; FAIL=1
  fi
else
  echo "FSX_ABSENT"
fi
if [[ -n "${PID_FSS}" ]]; then
  set +e; wait "${PID_FSS}"; rc=$?; set -e
  if [[ "$rc" -eq 0 || "$rc" -eq 124 || "$rc" -eq 130 ]]; then
    echo "FSSTRESS_OK"
  else
    echo "FSSTRESS_FAIL:$rc"; FAIL=1
  fi
else
  echo "FSSTRESS_ABSENT"
fi
rm -rf "${TARGET_DIR}/fio" "${TARGET_DIR}/fsx" "${TARGET_DIR}/fsstress"
exit "${FAIL}"
INNER

set +e
if [[ -n "${EXEC_PREFIX}" ]]; then
    read -r -a _prefix_cmd <<< "${EXEC_PREFIX}"
    "${_prefix_cmd[@]}" bash -s -- "${FS_DIR}" "${SECS}" "${XFSTESTS_LTP_DIR:-}" < "${INNER_SCRIPT}" 2>&1 | tee "${ART_DIR}/fs_torture_status.txt"
    rc=${PIPESTATUS[0]}
else
    bash "${INNER_SCRIPT}" "${FS_DIR}" "${SECS}" "${XFSTESTS_LTP_DIR:-}" 2>&1 | tee "${ART_DIR}/fs_torture_status.txt"
    rc=${PIPESTATUS[0]}
fi
set -e

dur="$("${E2E_PYTHON}" -c "import time; print(round(time.time()-${T0},3))")"
if [[ "${rc}" -eq 20 ]]; then
    write_suite_result "${OUT_JSON}" "21_fs_storage_torture" "Layer 6: Ops, Chaos & Soak" "SKIP" "${dur}" \
        "fio not installed on target storage host" "{}"
    exit 0
fi

OUT_TXT="$(tr '\n' ' ' < "${ART_DIR}/fs_torture_status.txt")"
if [[ "${rc}" -ne 0 ]]; then
    write_suite_result "${OUT_JSON}" "21_fs_storage_torture" "Layer 6: Ops, Chaos & Soak" "FAIL" "${dur}" \
        "Filesystem torture failed: ${OUT_TXT}" "{\"seconds\":${SECS},\"rc\":${rc}}"
    exit 1
fi

write_suite_result "${OUT_JSON}" "21_fs_storage_torture" "Layer 6: Ops, Chaos & Soak" "PASS" "${dur}" \
    "Filesystem torture passed (${SECS}s): ${OUT_TXT}" "{\"seconds\":${SECS},\"fio_verify\":\"crc32c\"}"
exit 0