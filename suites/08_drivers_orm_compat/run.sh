#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_drivers_compat"
RESTORE_DB="e2e_drivers_restore"
reset_suite_db "${DB}" "${TABLE_AM}"
reset_suite_db "${RESTORE_DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"; drop_suite_db "${RESTORE_DB}"' EXIT

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --restore-db "${RESTORE_DB}" \
    --go-bin "${VENDOR_DIR}/bin/go_pgx_test" \
    --out "${OUT_JSON}"
