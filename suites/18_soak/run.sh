#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_soak"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

EXTRA_ARGS=()
if [[ -n "${TELEMETRY_HOOK:-}" ]]; then
    EXTRA_ARGS+=(--telemetry-hook "${TELEMETRY_HOOK}")
fi

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --seconds "${SOAK_SECONDS:-15}" \
    --telemetry "${RUN_DIR}/artifacts/soak_telemetry.csv" \
    --out "${OUT_JSON}" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}