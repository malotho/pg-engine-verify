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

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --pg-bin "${PG_BIN_DIR}" \
    --table-am "${TABLE_AM}" \
    --rounds "${CRASH_ROUNDS:-3}" \
    --out "${OUT_JSON}"
