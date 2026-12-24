#!/usr/bin/env bash
# Layer 4 — Official TPC-Council HammerDB TPROC-C Endurance & OLTP Suite.
# Supports native `hammerdbcli` OR official Docker image (`tpcorg/hammerdb:postgres`).
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
auto_detect_pg_paths
T0="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"

RUN_MODE=""
HAMMERDB_DIR="${HAMMERDB_DIR:-}"
HAMMERDB_IMAGE="${HAMMERDB_IMAGE:-tpcorg/hammerdb:postgres}"
if [[ -n "${HAMMERDB_DIR}" && -x "${HAMMERDB_DIR}/hammerdbcli" ]]; then
    RUN_MODE="native"
elif command -v docker >/dev/null 2>&1 && docker image inspect "${HAMMERDB_IMAGE}" >/dev/null 2>&1; then
    RUN_MODE="docker"
else
    write_suite_result "${OUT_JSON}" "20_hammerdb" "Layer 4: OLTP Workloads" "SKIP" "0" \
        "HammerDB not provisioned (set HAMMERDB_DIR or pull ${HAMMERDB_IMAGE} via ./setup_all.sh --with-endurance-tools)" "{}"
    exit 0
fi

DB="e2e_hammerdb_tpcc"
WAREHOUSES="${HAMMERDB_WAREHOUSES:-2}"
VUSERS="${HAMMERDB_VUSERS:-4}"
BUILD_VUSERS="${VUSERS}"
(( BUILD_VUSERS > WAREHOUSES )) && BUILD_VUSERS="${WAREHOUSES}"
(( BUILD_VUSERS < 1 )) && BUILD_VUSERS=1
DURATION_MIN="${HAMMERDB_MINUTES:-1}"
RAMPUP_MIN="${HAMMERDB_RAMPUP:-0}"
if [[ -n "${SOAK_SECONDS:-}" && -z "${HAMMERDB_MINUTES:-}" ]]; then
    DURATION_MIN="$("${E2E_PYTHON}" -c "import math; print(max(1, int(math.ceil(int('${SOAK_SECONDS}') / 60.0))))")"
fi
ART_DIR="${RUN_DIR}/artifacts/hammerdb"
mkdir -p "${ART_DIR}"

reset_suite_db "${DB}" "${TABLE_AM}"
cleanup_hdb() {
    rm -f "${ART_DIR}/hammerdb_build.tcl" "${ART_DIR}/hammerdb_run.tcl" || true
    drop_suite_db "${DB}"
}
trap cleanup_hdb EXIT

ROLE_PW="${PGPASSWORD:-hammerdb_tpcc}"
SQL_PW="${ROLE_PW//\'/\'\'}"
TCL_PW="$("${E2E_PYTHON}" -c 'import sys; s=sys.argv[1]; print("{" + s.replace("\\","\\\\").replace("{","\\{").replace("}","\\}") + "}")' "${ROLE_PW}")"
psql_exec postgres -c \
    "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tpcc') THEN CREATE ROLE tpcc LOGIN SUPERUSER PASSWORD '${SQL_PW}'; ELSE ALTER ROLE tpcc PASSWORD '${SQL_PW}'; END IF; END \$\$;" >/dev/null
psql_exec postgres -c "ALTER DATABASE \"${DB}\" OWNER TO tpcc;" >/dev/null
psql_exec postgres -c "ALTER ROLE tpcc SET default_table_access_method = '${TABLE_AM}';" >/dev/null

SSLMODE="${PGSSLMODE:-prefer}"
HOST_NAME="${PGHOST_TCP:-${PGHOST:-127.0.0.1}}"
[[ "${HOST_NAME}" == /* ]] && HOST_NAME="127.0.0.1"
HOST_ADDR="${PGHOSTADDR:-}"
DOCKER_HOST_ARGS=()
if [[ "${RUN_MODE}" == "docker" ]]; then
    if [[ -n "${HOST_ADDR}" ]]; then
        if [[ "${HOST_ADDR}" == "127.0.0.1" ]]; then
            DOCKER_HOST_ARGS=("--add-host=${HOST_NAME}:host-gateway")
        else
            DOCKER_HOST_ARGS=("--add-host=${HOST_NAME}:${HOST_ADDR}")
        fi
    elif [[ "${HOST_NAME}" == "127.0.0.1" || "${HOST_NAME}" == "localhost" ]]; then
        HOST_NAME="host.docker.internal"
        DOCKER_HOST_ARGS=("--add-host=host.docker.internal:host-gateway")
    fi
fi

umask 077
cat > "${ART_DIR}/hammerdb_build.tcl" <<EOF
puts "=== HammerDB Build Schema (${WAREHOUSES} warehouses, ${BUILD_VUSERS} loaders) ==="
dbset db pg
dbset bm TPROC-C
diset connection pg_host ${HOST_NAME}
diset connection pg_port ${PGPORT:-5432}
diset connection pg_sslmode ${SSLMODE}
diset tpcc pg_superuser ${PGUSER:-postgres}
diset tpcc pg_superuserpass ${TCL_PW}
diset tpcc pg_defaultdbase postgres
diset tpcc pg_user tpcc
diset tpcc pg_pass ${TCL_PW}
diset tpcc pg_dbase ${DB}
diset tpcc pg_count_ware ${WAREHOUSES}
diset tpcc pg_num_vu ${BUILD_VUSERS}
diset tpcc pg_storedprocs true
buildschema
vudestroy
puts "=== HammerDB Build Complete ==="
EOF

cat > "${ART_DIR}/hammerdb_run.tcl" <<EOF
puts "=== HammerDB Timed Run (${DURATION_MIN}m, rampup ${RAMPUP_MIN}m, ${VUSERS} vusers) ==="
dbset db pg
dbset bm TPROC-C
diset connection pg_host ${HOST_NAME}
diset connection pg_port ${PGPORT:-5432}
diset connection pg_sslmode ${SSLMODE}
diset tpcc pg_superuser ${PGUSER:-postgres}
diset tpcc pg_superuserpass ${TCL_PW}
diset tpcc pg_defaultdbase postgres
diset tpcc pg_user tpcc
diset tpcc pg_pass ${TCL_PW}
diset tpcc pg_dbase ${DB}
diset tpcc pg_driver timed
diset tpcc pg_rampup ${RAMPUP_MIN}
diset tpcc pg_duration ${DURATION_MIN}
diset tpcc pg_allwarehouse true
diset tpcc pg_timeprofile true
diset tpcc pg_vacuum false
diset tpcc pg_storedprocs true
loadscript
vuset vu ${VUSERS}
vuset logtotemp 1
vuset unique 1
vucreate
tcstart
tcstatus
vurun
tcstop
vudestroy
puts "=== HammerDB Run Complete ==="
EOF

HDB_TIMEOUT="${HAMMERDB_TIMEOUT:-$(( (RAMPUP_MIN + DURATION_MIN) * 60 + 600 ))}"
run_hdb() {
    local tcl_name="$1"
    local log_file="$2"
    if [[ "${RUN_MODE}" == "native" ]]; then
        "${E2E_PYTHON}" - "${HAMMERDB_DIR}" "${HDB_TIMEOUT}" "${log_file}" ./hammerdbcli tcl auto "${ART_DIR}/${tcl_name}" <<'PY'
import subprocess, sys
cwd, timeout_s, log_file, *cmd = sys.argv[1:]
with open(log_file, "w", encoding="utf-8") as lf:
    try:
        p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=float(timeout_s))
        sys.stdout.write(p.stdout); lf.write(p.stdout)
        sys.exit(p.returncode)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        sys.stdout.write(out + f"\n[TIMEOUT] HammerDB exceeded {timeout_s}s\n")
        lf.write(out + f"\n[TIMEOUT] HammerDB exceeded {timeout_s}s\n")
        sys.exit(124)
PY
    else
        "${E2E_PYTHON}" - "${HDB_TIMEOUT}" "${log_file}" docker run --rm ${DOCKER_HOST_ARGS[@]+"${DOCKER_HOST_ARGS[@]}"} -v "${ART_DIR}:/work" "${HAMMERDB_IMAGE}" ./hammerdbcli tcl auto "/work/${tcl_name}" <<'PY'
import subprocess, sys
timeout_s, log_file, *cmd = sys.argv[1:]
with open(log_file, "w", encoding="utf-8") as lf:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=float(timeout_s))
        sys.stdout.write(p.stdout); lf.write(p.stdout)
        sys.exit(p.returncode)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        sys.stdout.write(out + f"\n[TIMEOUT] HammerDB exceeded {timeout_s}s\n")
        lf.write(out + f"\n[TIMEOUT] HammerDB exceeded {timeout_s}s\n")
        sys.exit(124)
PY
    fi
}

log_info "Building HammerDB TPROC-C schema (mode=${RUN_MODE}, warehouses=${WAREHOUSES}, loaders=${BUILD_VUSERS}, timeout=${HDB_TIMEOUT}s, table_am=${TABLE_AM})..."
run_hdb hammerdb_build.tcl "${ART_DIR}/hammerdb_build.log"

AM_CHECK="$(psql_exec "${DB}" -At -c "SELECT COUNT(*), COUNT(*) FILTER (WHERE a.amname = '${TABLE_AM}') FROM pg_class c JOIN pg_am a ON c.relam = a.oid JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'public' AND c.relkind = 'r';")"
psql_exec "${DB}" -c "SELECT c.relname, a.amname, pg_size_pretty(pg_total_relation_size(c.oid)) AS pg_size FROM pg_class c JOIN pg_am a ON c.relam = a.oid JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname;" > "${ART_DIR}/hammerdb_tables.txt"

log_info "Running HammerDB TPROC-C timed workload (${DURATION_MIN}m, rampup=${RAMPUP_MIN}m, vusers=${VUSERS}, timeout=${HDB_TIMEOUT}s)..."
run_hdb hammerdb_run.tcl "${ART_DIR}/hammerdb_run.log"

"${E2E_PYTHON}" - "${OUT_JSON}" "${T0}" "${ART_DIR}/hammerdb_run.log" "${WAREHOUSES}" "${VUSERS}" "${DURATION_MIN}" "${TABLE_AM}" "${AM_CHECK}" "${RUN_MODE}" <<'PY'
import datetime, json, re, sys, time
out_json, t0, log_path, wh, vu, mins, table_am, am_check, run_mode = sys.argv[1:10]
dur = round(time.time() - float(t0), 3)
total_tbl, am_tbl = [int(x) for x in am_check.strip().split("|")]
txt = open(log_path, "r", encoding="utf-8", errors="replace").read()
m = re.search(r"TEST RESULT\s*:\s*System achieved\s*([0-9]+)\s*NOPM\s*from\s*([0-9]+)\s*PostgreSQL\s*TPM", txt, re.I)
nopm = int(m.group(1)) if m else 0
tpm = int(m.group(2)) if m else 0

errors = []
if total_tbl < 9 or am_tbl != total_tbl:
    errors.append(f"Expected >=9 TPC-C tables USING '{table_am}', got {am_tbl}/{total_tbl}")
if re.search(r"Error in Virtual User|FATAL:|ORA-\d+|could not connect", txt, re.I):
    errors.append("HammerDB log reported virtual user / connection error")
if not m or nopm <= 0:
    errors.append("HammerDB did not emit a valid TEST RESULT / NOPM / TPM line")

metrics = {
    "mode": run_mode,
    "warehouses": int(wh),
    "vusers": int(vu),
    "duration_min": int(mins),
    "tables_total": total_tbl,
    "tables_matching_am": am_tbl,
    "nopm": nopm,
    "tpm": tpm,
}
status = "PASS" if not errors else "FAIL"
summary = (
    errors[0] if errors else
    f"HammerDB TPROC-C ({wh}wh, {vu}vu, {mins}m): {nopm} NOPM / {tpm} TPM, {am_tbl}/{total_tbl} tables USING {table_am}"
)
print(f"{status}: {summary}")
with open(out_json, "w", encoding="utf-8") as f:
    json.dump({
        "suite_id": "20_hammerdb",
        "layer": "Layer 4: OLTP Workloads",
        "status": status,
        "duration_sec": dur,
        "summary": summary,
        "metrics": metrics,
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }, f, indent=2)
sys.exit(0 if status == "PASS" else 1)
PY