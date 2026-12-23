#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_clickbench"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --repo "${REPOS_DIR}/ClickBench" \
    --rows "${CLICKBENCH_ROWS:-5000}" \
    --full "${CLICKBENCH_FULL:-0}" \
    --out "${OUT_JSON}"
