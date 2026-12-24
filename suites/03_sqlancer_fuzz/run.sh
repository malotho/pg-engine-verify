#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
auto_detect_pg_paths
DB="e2e_sqlancer_fuzz"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

EXTRA_ARGS=()
if [[ "${SQLANCER_JAVA:-0}" -eq 1 ]]; then
    EXTRA_ARGS+=(--java)
    [[ -n "${JAVA_BIN:-}" ]] && EXTRA_ARGS+=(--java-bin "${JAVA_BIN}")
    [[ -n "${SQLANCER_JAR:-}" ]] && EXTRA_ARGS+=(--sqlancer-jar "${SQLANCER_JAR}")
    EXTRA_ARGS+=(
        --oracle "${SQLANCER_ORACLE:-QUERY_PARTITIONING}"
        --threads "${SQLANCER_THREADS:-2}"
        --timeout-seconds "${SQLANCER_SECONDS:-60}"
        --artifact-log "${RUN_DIR}/artifacts/sqlancer_java.log"
    )
    [[ "${SQLANCER_INSTALL_TEMPLATE0:-0}" -eq 1 ]] && EXTRA_ARGS+=(--install-template0)
fi

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --out "${OUT_JSON}" \
    --iterations "${FUZZ_ITERATIONS:-60}" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}