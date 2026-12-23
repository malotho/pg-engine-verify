#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_tpcc"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --warehouses "${TPCC_WAREHOUSES:-1}" \
    --clients "${TPCC_CLIENTS:-4}" \
    --duration "${TPCC_DURATION:-10}" \
    --out "${OUT_JSON}"
