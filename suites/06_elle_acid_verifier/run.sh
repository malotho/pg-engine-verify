#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
auto_detect_pg_paths
DB="e2e_elle_acid"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

EXTRA_ARGS=()
if [[ -n "${ELLE_CLI_JAR:-}" && -n "${JAVA_BIN:-}" ]]; then
    EXTRA_ARGS+=(--elle-jar "${ELLE_CLI_JAR}" --java-bin "${JAVA_BIN}")
fi
if [[ -n "${CHAOS_HOOK:-}" ]]; then
    EXTRA_ARGS+=(
        --chaos-hook "${CHAOS_HOOK}"
        --chaos-interval "${CHAOS_INTERVAL:-30}"
        --elle-seconds "${CHAOS_SECONDS:-90}"
    )
elif [[ -n "${ELLE_SECONDS:-}" ]]; then
    EXTRA_ARGS+=(--elle-seconds "${ELLE_SECONDS}")
fi

"${E2E_PYTHON}" "${SUITE_DIR}/runner.py" \
    --db "${DB}" \
    --out "${OUT_JSON}" \
    --ops "${ELLE_OPS:-80}" \
    --artifact-dir "${RUN_DIR}/artifacts" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}