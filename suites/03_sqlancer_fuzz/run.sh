#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_sqlancer_fuzz"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" --db "${DB}" --out "${OUT_JSON}" --iterations "${FUZZ_ITERATIONS:-60}"
