#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
auto_detect_pg_paths

if [[ -z "${PG_BIN_DIR:-}" || ! -x "${PG_BIN_DIR}/initdb" || ! -x "${PG_BIN_DIR}/pg_ctl" ]]; then
    write_suite_result "${OUT_JSON}" "07_crash_recovery" "Layer 2: ACID & Crash Safety" "SKIP" "0" \
        "Requires local PG_BIN_DIR (initdb/pg_ctl/postgres) to safely SIGKILL an isolated cluster" "{}"
    exit 0
fi

# When testing a remote custom Table AM with only vanilla local postgres binaries,
# skip cleanly if the local PG_BIN_DIR does not have the required extension(s) installed.
if [[ "${TABLE_AM:-heap}" != "heap" && -n "${PG_EXTENSIONS:-}" && -x "${PG_BIN_DIR}/pg_config" ]]; then
    LOCAL_SHAREDIR="$("${PG_BIN_DIR}/pg_config" --sharedir 2>/dev/null || true)"
    if [[ -n "${LOCAL_SHAREDIR}" ]]; then
        IFS=',' read -r -a _req_exts <<< "${PG_EXTENSIONS}"
        for _ext in "${_req_exts[@]}"; do
            _ext="${_ext// /}"
            [[ -z "${_ext}" ]] && continue
            if [[ ! -f "${LOCAL_SHAREDIR}/extension/${_ext}.control" ]]; then
                write_suite_result "${OUT_JSON}" "07_crash_recovery" "Layer 2: ACID & Crash Safety" "SKIP" "0" \
                    "Local PG_BIN_DIR lacks extension '${_ext}' required for isolated SIGKILL test of AM '${TABLE_AM}'" "{}"
                exit 0
            fi
        done
    fi
fi

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --pg-bin "${PG_BIN_DIR}" \
    --table-am "${TABLE_AM}" \
    --rounds "${CRASH_ROUNDS:-3}" \
    --out "${OUT_JSON}"
