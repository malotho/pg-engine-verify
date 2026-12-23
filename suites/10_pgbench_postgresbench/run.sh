#!/usr/bin/env bash
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
DB="e2e_pgbench"
reset_suite_db "${DB}" "${TABLE_AM}"
trap 'drop_suite_db "${DB}"' EXIT

T0="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"
SCALE="${PGBENCH_SCALE:-5}"
DURATION="${PGBENCH_TIME:-8}"
CLIENTS="${PGBENCH_CLIENTS:-4}"
JOBS="${PGBENCH_JOBS:-2}"

log_info "Initializing pgbench schema (scale=${SCALE}, table_am=${TABLE_AM})..."
pgbench -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -i -s "${SCALE}" -q "${DB}"

log_info "Running pgbench Read-Write (simple protocol, ${DURATION}s, ${CLIENTS} clients)..."
RW_OUT="$(pgbench -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -c "${CLIENTS}" -j "${JOBS}" -T "${DURATION}" -P 5 "${DB}" 2>&1)"
echo "${RW_OUT}"

log_info "Running pgbench Read-Only (prepared protocol, ${DURATION}s, ${CLIENTS} clients)..."
RO_OUT="$(pgbench -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -S -M prepared -c "${CLIENTS}" -j "${JOBS}" -T "${DURATION}" "${DB}" 2>&1)"
echo "${RO_OUT}"

PB_REPO="${REPOS_DIR}/PostgresBench"
PB_STATUS="repo_not_cloned"
if [[ -d "${PB_REPO}" && -f "${PB_REPO}/run.sh" ]]; then
    PB_STATUS="installed_ready"
    if [[ "${POSTGRESBENCH_FULL:-0}" -eq 1 ]]; then
        log_info "Executing FULL upstream ClickHouse/PostgresBench..."
        (cd "${PB_REPO}" && PGDATABASE="${DB}" ./run.sh)
        PB_STATUS="full_run_complete"
    fi
fi

CONS_CHECK="$(psql_exec "${DB}" -At -c "SELECT (SELECT SUM(abalance) FROM pgbench_accounts) = (SELECT SUM(bbalance) FROM pgbench_branches) AND (SELECT SUM(abalance) FROM pgbench_accounts) = (SELECT SUM(tbalance) FROM pgbench_tellers);")"

"${E2E_PYTHON}" - "${OUT_JSON}" "${T0}" "${RW_OUT}" "${RO_OUT}" "${CONS_CHECK}" "${PB_STATUS}" "${SCALE}" <<'PY'
import json, re, sys, time, datetime
out_json, t0, rw_out, ro_out, cons_ok, pb_status, scale = sys.argv[1:8]
def parse_tps(txt):
    m = re.search(r"tps\s*=\s*([0-9.]+)", txt)
    return round(float(m.group(1)), 1) if m else 0.0
def parse_lat(txt):
    m = re.search(r"latency average\s*=\s*([0-9.]+)\s*ms", txt)
    return round(float(m.group(1)), 3) if m else 0.0

rw_tps, rw_lat = parse_tps(rw_out), parse_lat(rw_out)
ro_tps, ro_lat = parse_tps(ro_out), parse_lat(ro_out)
ok = (rw_tps > 0 and ro_tps > 0 and cons_ok.strip() == "t")
status = "PASS" if ok else "FAIL"
summary = f"RW={rw_tps} TPS ({rw_lat}ms), RO-prepared={ro_tps} TPS ({ro_lat}ms), balance_invariant={cons_ok.strip()}, PostgresBench={pb_status}"
payload = {
    "suite_id": "10_pgbench_postgresbench",
    "layer": "Layer 4: OLTP Workloads",
    "status": status,
    "duration_sec": round(time.time() - float(t0), 3),
    "summary": summary,
    "metrics": {
        "scale": int(scale),
        "rw_tps": rw_tps,
        "rw_avg_ms": rw_lat,
        "ro_prepared_tps": ro_tps,
        "ro_avg_ms": ro_lat,
        "balance_invariant": cons_ok.strip() == "t",
        "postgresbench_status": pb_status,
    },
    "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
with open(out_json, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
sys.exit(0 if ok else 1)
PY
