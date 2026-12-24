#!/usr/bin/env bash
# Master End-to-End Test Orchestrator for PostgreSQL & Custom Table Access Methods.
# Supports both monolithic profiles (pr, nightly, release, soak, all) AND independent tracks
# (sql, acid, bench, fuzz, soak, chaos, storage, all-public) with structured JSON/MD/CSV outputs.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

# Load optional untracked local config.env if present
if [[ -f "${SCRIPT_DIR}/config.env" ]]; then
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/config.env"
fi

PROFILE=""
TRACK_FILTER=""
SUITE_FILTER=""
START_LOCAL_PG=0
QUICK_MODE=0
TABLE_AM="${TABLE_AM:-heap}"
REFERENCE_AM="${REFERENCE_AM:-heap}"
PG_PRELOAD_LIBS="${PG_PRELOAD_LIBS:-}"
PG_EXTENSIONS="${PG_EXTENSIONS:-}"
DIFF_ALT_GUC="${DIFF_ALT_GUC:-}"
MAINTENANCE_SQL="${MAINTENANCE_SQL:-}"
DISK_SIZE_SQL="${DISK_SIZE_SQL:-}"
LOCAL_PGPORT="${LOCAL_PGPORT:-55432}"
KEEP_LOCAL_PGDATA=0
CONTINUE_ON_ERROR=1
CLICKBENCH_FULL=0
POSTGRESBENCH_FULL=0
SOAK_SECONDS_OVERRIDE=""
SOAK_HOURS_OVERRIDE=""
ENGINE_NAME="${ENGINE_NAME:-}"
ENGINE_COMMIT="${ENGINE_COMMIT:-}"
RUN_LABEL="${RUN_LABEL:-}"
HARDWARE_INFO="${HARDWARE_INFO:-}"
ENVIRONMENT_INFO="${ENVIRONMENT_INFO:-}"

ALL_SUITES=(
    "01_sqllogictest"
    "02_pg_regress_isolation"
    "03_sqlancer_fuzz"
    "04_sqlsmith_fuzz"
    "05_hermitage_isolation"
    "06_elle_acid_verifier"
    "07_crash_recovery"
    "08_drivers_orm_compat"
    "09_tpcc_oltp"
    "10_pgbench_postgresbench"
    "11_ycsb_sysbench"
    "12_tpch_analytics"
    "13_tpcds_analytics"
    "14_job_imdb"
    "15_clickbench"
    "16_htap_tpcch"
    "17_ops_chaos"
    "18_soak"
    "19_benchbase"
    "20_hammerdb"
    "21_fs_storage_torture"
)

# Original 18 suites kept as default `all` profile for full backward compatibility
CORE_18_SUITES=("${ALL_SUITES[@]:0:18}")
PR_SUITES=(
    "01_sqllogictest"
    "02_pg_regress_isolation"
    "03_sqlancer_fuzz"
    "04_sqlsmith_fuzz"
    "05_hermitage_isolation"
    "06_elle_acid_verifier"
    "07_crash_recovery"
    "08_drivers_orm_compat"
    "09_tpcc_oltp"
    "12_tpch_analytics"
    "15_clickbench"
    "16_htap_tpcch"
)

# Independent tracks (can run and publish separately or concurrently)
TRACK_SQL=("01_sqllogictest" "02_pg_regress_isolation" "04_sqlsmith_fuzz" "08_drivers_orm_compat")
TRACK_ACID=("05_hermitage_isolation" "06_elle_acid_verifier" "07_crash_recovery")
TRACK_BENCH=("09_tpcc_oltp" "10_pgbench_postgresbench" "11_ycsb_sysbench" "12_tpch_analytics" "13_tpcds_analytics" "14_job_imdb" "15_clickbench" "16_htap_tpcch")
TRACK_FUZZ=("03_sqlancer_fuzz")
TRACK_SOAK=("17_ops_chaos" "18_soak" "19_benchbase" "20_hammerdb")
TRACK_CHAOS=("06_elle_acid_verifier")
TRACK_STORAGE=("21_fs_storage_torture")

usage() {
    cat <<EOF
Usage: $0 [options]

Tracks, Profiles & Selection:
  --track <csv>            Independent track(s): sql | acid | bench | fuzz | soak | chaos | storage | all-public
  --profile <name>         pr | nightly | release | soak | all (default: pr when --track/--suite omitted)
  --suite <csv>            Comma-separated suite IDs (overrides --track/--profile)
  --list-suites            List all 21 suites and exit
  --list-tracks            List all 7 independent tracks and exit
  --quick                  Fast smoke scale across selected suites

Target Server & Engine Hooks:
  --start-local-pg         Spin up an isolated local PostgreSQL cluster and tear it down on exit
  --pg-bin <dir>           Path to postgres/initdb/pg_ctl/psql binaries
  --pg-src <dir>           Optional PostgreSQL source directory (for official pg_regress/isolation)
  --pg-build <dir>         Optional PostgreSQL build directory (for compiled pg_regress/isolation)
  --table-am <am>          Table access method under test (default: heap)
  --reference-am <am>      Reference AM for differential checks when != table-am (default: heap)
  --preload-libs <csv>     Optional shared_preload_libraries for --start-local-pg
  --extension <csv>        Optional comma-separated extension names to CREATE EXTENSION in test DBs
  --alt-guc <k=v>          Optional GUC setting checked differentially (e.g. enable_indexscan=off)
  --maintenance-sql <sql>  Optional maintenance SQL template with {table} (default: VACUUM {table})
  --disk-size-sql <sql>    Optional byte-size SQL template with {table} (default: pg_total_relation_size)
  --local-port <port>      Port for --start-local-pg (default: 55432)
  --keep-local-pgdata      Do not delete temporary local PGDATA after run

Endurance, Fuzz, Chaos & Storage Hooks:
  --soak-seconds <N>       Override soak duration in seconds
  --soak-hours <X>         Override soak duration in hours (supports decimals, e.g. 0.5, 4, 12)
  --sqlancer-java          Enable upstream Java SQLancer in 03_sqlancer_fuzz (auto-on for --track fuzz)
  --sqlancer-oracle <O>    QUERY_PARTITIONING | NOREC | PQS (default: QUERY_PARTITIONING)
  --sqlancer-threads <N>   Java SQLancer threads (default: 2)
  --sqlancer-seconds <N>   Java SQLancer timeout in seconds
  --chaos-hook <cmd>       External fault-injection command invoked as "<cmd> fault <round>" / "<cmd> cleanup 0"
  --chaos-interval <N>     Seconds between chaos fault rounds (default: 30)
  --chaos-seconds <N>      Duration of chaos Elle run in seconds (default: 90)
  --telemetry-hook <cmd>   External telemetry command returning JSON {"mem_mb": ..., "cpu_pct": ...}
  --benchbase-benchmark <B> BenchBase workload: tpcc|ycsb|smallbank|wikipedia|seats (default: tpcc)
  --benchbase-scale <N>    BenchBase scale factor (default: 2)
  --benchbase-terminals <N> BenchBase terminals (default: 4)
  --benchbase-seconds <N>  BenchBase execute seconds
  --hammerdb-warehouses <N> HammerDB TPROC-C warehouses (default: 2)
  --hammerdb-vusers <N>    HammerDB virtual users (default: 4)
  --hammerdb-minutes <N>   HammerDB timed run minutes
  --hammerdb-rampup <N>    HammerDB ramp-up minutes (default: 0)
  --fs-dir <path>          Scratch directory for 21_fs_storage_torture (fio/fsx/fsstress)
  --storage-exec-prefix <cmd> Optional command prefix for remote FS torture (e.g. "ssh user@host")

Report Metadata:
  --engine-name <name>     Engine label for scorecards (e.g. PostgreSQL, MyEngine)
  --engine-commit <sha>    Commit SHA or version tag under test
  --run-label <label>      Human-readable run label
  --hardware-info <text>   Hardware description for Fair Comparison disclosure
  --environment-info <txt> Target environment description
  --clickbench-full        Run full 100M-row ClickBench dataset
  --postgresbench-full     Run full upstream ClickHouse/PostgresBench
  --fail-fast              Stop immediately on first failing suite
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --track)               TRACK_FILTER="$2"; shift 2 ;;
        --profile)             PROFILE="$2"; shift 2 ;;
        --suite)               SUITE_FILTER="$2"; shift 2 ;;
        --list-suites)         printf "%s\n" "${ALL_SUITES[@]}"; exit 0 ;;
        --list-tracks)         printf "%s\n" sql acid bench fuzz soak chaos storage all-public; exit 0 ;;
        --quick)               QUICK_MODE=1; shift ;;
        --start-local-pg)      START_LOCAL_PG=1; shift ;;
        --pg-bin)              PG_BIN_DIR="$2"; shift 2 ;;
        --pg-src)              PG_SRC_DIR="$2"; shift 2 ;;
        --pg-build)            PG_BUILD_DIR="$2"; shift 2 ;;
        --table-am)            TABLE_AM="$2"; shift 2 ;;
        --reference-am)        REFERENCE_AM="$2"; shift 2 ;;
        --preload-libs)        PG_PRELOAD_LIBS="$2"; shift 2 ;;
        --extension)           PG_EXTENSIONS="$2"; shift 2 ;;
        --alt-guc)             DIFF_ALT_GUC="$2"; shift 2 ;;
        --maintenance-sql)     MAINTENANCE_SQL="$2"; shift 2 ;;
        --disk-size-sql)       DISK_SIZE_SQL="$2"; shift 2 ;;
        --local-port)          LOCAL_PGPORT="$2"; shift 2 ;;
        --keep-local-pgdata)   KEEP_LOCAL_PGDATA=1; shift ;;
        --soak-seconds)        SOAK_SECONDS_OVERRIDE="$2"; shift 2 ;;
        --soak-hours)          SOAK_HOURS_OVERRIDE="$2"; shift 2 ;;
        --sqlancer-java)       export SQLANCER_JAVA=1; shift ;;
        --sqlancer-oracle)     export SQLANCER_ORACLE="$2"; shift 2 ;;
        --sqlancer-threads)    export SQLANCER_THREADS="$2"; shift 2 ;;
        --sqlancer-seconds)    export SQLANCER_SECONDS="$2"; shift 2 ;;
        --chaos-hook)          export CHAOS_HOOK="$2"; shift 2 ;;
        --chaos-interval)      export CHAOS_INTERVAL="$2"; shift 2 ;;
        --chaos-seconds)       export CHAOS_SECONDS="$2"; shift 2 ;;
        --telemetry-hook)      export TELEMETRY_HOOK="$2"; shift 2 ;;
        --benchbase-benchmark) export BENCHBASE_BENCHMARK="$2"; shift 2 ;;
        --benchbase-scale)     export BENCHBASE_SCALE="$2"; shift 2 ;;
        --benchbase-terminals) export BENCHBASE_TERMINALS="$2"; shift 2 ;;
        --benchbase-seconds)   export BENCHBASE_SECONDS="$2"; shift 2 ;;
        --hammerdb-warehouses) export HAMMERDB_WAREHOUSES="$2"; shift 2 ;;
        --hammerdb-vusers)     export HAMMERDB_VUSERS="$2"; shift 2 ;;
        --hammerdb-minutes)    export HAMMERDB_MINUTES="$2"; shift 2 ;;
        --hammerdb-rampup)     export HAMMERDB_RAMPUP="$2"; shift 2 ;;
        --fs-dir)              export FS_TORTURE_DIR="$2"; shift 2 ;;
        --storage-exec-prefix) export STORAGE_EXEC_PREFIX="$2"; shift 2 ;;
        --engine-name)         ENGINE_NAME="$2"; shift 2 ;;
        --engine-commit)       ENGINE_COMMIT="$2"; shift 2 ;;
        --run-label)           RUN_LABEL="$2"; shift 2 ;;
        --hardware-info)       HARDWARE_INFO="$2"; shift 2 ;;
        --environment-info)    ENVIRONMENT_INFO="$2"; shift 2 ;;
        --clickbench-full)     CLICKBENCH_FULL=1; shift ;;
        --postgresbench-full)  POSTGRESBENCH_FULL=1; shift ;;
        --fail-fast)           CONTINUE_ON_ERROR=0; shift ;;
        -h|--help)             usage; exit 0 ;;
        *)                     log_err "Unknown option: $1"; usage; exit 1 ;;
    esac
done

auto_detect_pg_paths
export E2E_PYTHON
E2E_PYTHON="$(pick_python)"

if [[ -n "${SOAK_HOURS_OVERRIDE}" && -z "${SOAK_SECONDS_OVERRIDE}" ]]; then
    SOAK_SECONDS_OVERRIDE="$("${E2E_PYTHON}" - "${SOAK_HOURS_OVERRIDE}" <<'PY'
import math, sys
try:
    hours = float(sys.argv[1])
except ValueError:
    raise SystemExit(f"Invalid --soak-hours value: {sys.argv[1]!r}")
if not math.isfinite(hours) or hours <= 0:
    raise SystemExit(f"--soak-hours must be a positive finite number, got {sys.argv[1]!r}")
print(max(15, int(round(hours * 3600))))
PY
)"
fi

append_unique_suites() {
    local cand exists
    for cand in "$@"; do
        exists=0
        for s in ${SELECTED_SUITES[@]+"${SELECTED_SUITES[@]}"}; do
            [[ "$s" == "$cand" ]] && { exists=1; break; }
        done
        [[ "${exists}" -eq 0 ]] && SELECTED_SUITES+=("$cand")
    done
}

SELECTED_SUITES=()
TRACK_NAME=""
if [[ -n "${SUITE_FILTER}" ]]; then
    IFS=',' read -r -a SELECTED_SUITES <<< "${SUITE_FILTER}"
    TRACK_NAME="custom"
    [[ -z "${PROFILE}" ]] && PROFILE="custom"
elif [[ -n "${TRACK_FILTER}" ]]; then
    TRACK_NAME="${TRACK_FILTER}"
    [[ -z "${PROFILE}" ]] && PROFILE="track"
    IFS=',' read -r -a req_tracks <<< "${TRACK_FILTER}"
    for tk in "${req_tracks[@]}"; do
        case "${tk}" in
            sql)        append_unique_suites "${TRACK_SQL[@]}" ;;
            acid)       append_unique_suites "${TRACK_ACID[@]}" ;;
            bench)      append_unique_suites "${TRACK_BENCH[@]}" ;;
            fuzz)       append_unique_suites "${TRACK_FUZZ[@]}"
                        [[ -n "${SQLANCER_JAR:-}" && -n "${JAVA_BIN:-}" ]] && export SQLANCER_JAVA="${SQLANCER_JAVA:-1}" ;;
            soak)       append_unique_suites "${TRACK_SOAK[@]}" ;;
            chaos)      append_unique_suites "${TRACK_CHAOS[@]}" ;;
            storage)    append_unique_suites "${TRACK_STORAGE[@]}" ;;
            all-public) append_unique_suites "${TRACK_SQL[@]}" "${TRACK_ACID[@]}" "${TRACK_BENCH[@]}" "${TRACK_FUZZ[@]}" "${TRACK_SOAK[@]}" ;;
            *)          log_err "Unknown track: ${tk}"; exit 1 ;;
        esac
    done
else
    [[ -z "${PROFILE}" ]] && PROFILE="pr"
    TRACK_NAME="${PROFILE}"
    case "${PROFILE}" in
        pr)      SELECTED_SUITES=("${PR_SUITES[@]}") ;;
        nightly) SELECTED_SUITES=("${CORE_18_SUITES[@]}") ;;
        release) SELECTED_SUITES=("${CORE_18_SUITES[@]}") ;;
        soak)    SELECTED_SUITES=("${TRACK_SOAK[@]}") ;;
        all)     SELECTED_SUITES=("${CORE_18_SUITES[@]}") ;;
        *)       log_err "Unknown profile: ${PROFILE}"; exit 1 ;;
    esac
fi

RUN_TAG="${TRACK_NAME//,/-}"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)_${TABLE_AM}_${RUN_TAG}"
RUN_DIR="${SUITE_ROOT}/results/${RUN_ID}"
mkdir -p "${RUN_DIR}/logs" "${RUN_DIR}/suites" "${RUN_DIR}/artifacts"

if [[ "${QUICK_MODE}" -eq 1 ]]; then
    export E2E_QUICK=1
    export FUZZ_ITERATIONS="${FUZZ_ITERATIONS:-60}"
    export SQLSMITH_QUERIES="${SQLSMITH_QUERIES:-80}"
    export ELLE_OPS="${ELLE_OPS:-80}"
    export CRASH_ROUNDS="${CRASH_ROUNDS:-3}"
    export TPCC_WAREHOUSES="${TPCC_WAREHOUSES:-1}"
    export TPCC_CLIENTS="${TPCC_CLIENTS:-4}"
    export TPCC_DURATION="${TPCC_DURATION:-10}"
    export PGBENCH_SCALE="${PGBENCH_SCALE:-5}"
    export PGBENCH_TIME="${PGBENCH_TIME:-8}"
    export YCSB_ROWS="${YCSB_ROWS:-5000}"
    export YCSB_OPS="${YCSB_OPS:-1500}"
    export TPCH_SCALE="${TPCH_SCALE:-0.01}"
    export TPCDS_SCALE="${TPCDS_SCALE:-1}"
    export JOB_SCALE="${JOB_SCALE:-1}"
    export CLICKBENCH_ROWS="${CLICKBENCH_ROWS:-5000}"
    export HTAP_DURATION="${HTAP_DURATION:-10}"
    export SOAK_SECONDS="${SOAK_SECONDS_OVERRIDE:-15}"
    export SQLANCER_SECONDS="${SQLANCER_SECONDS:-30}"
    export CHAOS_SECONDS="${CHAOS_SECONDS:-45}"
    export PG_REGRESS_MODE="${PG_REGRESS_MODE:-quick}"
elif [[ "${PROFILE}" == "release" ]]; then
    export E2E_QUICK=0
    export FUZZ_ITERATIONS="${FUZZ_ITERATIONS:-1000}"
    export SQLSMITH_QUERIES="${SQLSMITH_QUERIES:-1500}"
    export ELLE_OPS="${ELLE_OPS:-600}"
    export CRASH_ROUNDS="${CRASH_ROUNDS:-10}"
    export TPCC_WAREHOUSES="${TPCC_WAREHOUSES:-10}"
    export TPCC_CLIENTS="${TPCC_CLIENTS:-16}"
    export TPCC_DURATION="${TPCC_DURATION:-120}"
    export PGBENCH_SCALE="${PGBENCH_SCALE:-50}"
    export PGBENCH_TIME="${PGBENCH_TIME:-60}"
    export YCSB_ROWS="${YCSB_ROWS:-100000}"
    export YCSB_OPS="${YCSB_OPS:-25000}"
    export TPCH_SCALE="${TPCH_SCALE:-1}"
    export TPCDS_SCALE="${TPCDS_SCALE:-10}"
    export JOB_SCALE="${JOB_SCALE:-5}"
    export CLICKBENCH_ROWS="${CLICKBENCH_ROWS:-100000}"
    export HTAP_DURATION="${HTAP_DURATION:-60}"
    export SOAK_SECONDS="${SOAK_SECONDS_OVERRIDE:-3600}"
    export SQLANCER_SECONDS="${SQLANCER_SECONDS:-600}"
    export CHAOS_SECONDS="${CHAOS_SECONDS:-300}"
    export PG_REGRESS_MODE="${PG_REGRESS_MODE:-full}"
else
    export E2E_QUICK=0
    export FUZZ_ITERATIONS="${FUZZ_ITERATIONS:-250}"
    export SQLSMITH_QUERIES="${SQLSMITH_QUERIES:-300}"
    export ELLE_OPS="${ELLE_OPS:-250}"
    export CRASH_ROUNDS="${CRASH_ROUNDS:-5}"
    export TPCC_WAREHOUSES="${TPCC_WAREHOUSES:-2}"
    export TPCC_CLIENTS="${TPCC_CLIENTS:-8}"
    export TPCC_DURATION="${TPCC_DURATION:-30}"
    export PGBENCH_SCALE="${PGBENCH_SCALE:-10}"
    export PGBENCH_TIME="${PGBENCH_TIME:-15}"
    export YCSB_ROWS="${YCSB_ROWS:-20000}"
    export YCSB_OPS="${YCSB_OPS:-6000}"
    export TPCH_SCALE="${TPCH_SCALE:-0.05}"
    export TPCDS_SCALE="${TPCDS_SCALE:-3}"
    export JOB_SCALE="${JOB_SCALE:-2}"
    export CLICKBENCH_ROWS="${CLICKBENCH_ROWS:-20000}"
    export HTAP_DURATION="${HTAP_DURATION:-20}"
    export SOAK_SECONDS="${SOAK_SECONDS_OVERRIDE:-60}"
    export SQLANCER_SECONDS="${SQLANCER_SECONDS:-120}"
    export CHAOS_SECONDS="${CHAOS_SECONDS:-90}"
    export PG_REGRESS_MODE="${PG_REGRESS_MODE:-standard}"
fi

export TABLE_AM REFERENCE_AM PG_PRELOAD_LIBS PG_EXTENSIONS DIFF_ALT_GUC MAINTENANCE_SQL DISK_SIZE_SQL
export PROFILE RUN_DIR CLICKBENCH_FULL POSTGRESBENCH_FULL LOCAL_PGPORT

LOCAL_TMP_ROOT=""
LOCAL_PGDATA=""
cleanup() {
    if [[ -n "${LOCAL_PGDATA}" ]]; then
        log_info "Stopping temporary local PostgreSQL cluster..."
        stop_local_pg_cluster "${LOCAL_PGDATA}"
        if [[ "${KEEP_LOCAL_PGDATA}" -eq 0 && -n "${LOCAL_TMP_ROOT}" && -d "${LOCAL_TMP_ROOT}" ]]; then
            rm -rf "${LOCAL_TMP_ROOT}"
        fi
    fi
}
trap cleanup EXIT INT TERM

log_head "pg-engine-verify Run — ${RUN_ID}"
log_info "Track=${TRACK_NAME} | Profile=${PROFILE} | Quick=${QUICK_MODE} | TableAM=${TABLE_AM} (ref=${REFERENCE_AM}) | Suites=${#SELECTED_SUITES[@]}"
log_info "Results directory: ${RUN_DIR}"

SERVER_VERSION="storage-only"
if [[ "${TRACK_NAME}" == "storage" ]]; then
    log_info "Storage-only track selected; skipping PostgreSQL connectivity check."
elif [[ "${START_LOCAL_PG}" -eq 1 ]]; then
    LOCAL_TMP_ROOT="$(mktemp -d /tmp/pg_engine_verify_cluster.XXXXXX)"
    LOCAL_PGDATA="${LOCAL_TMP_ROOT}/pgdata"
    LOCAL_SOCK="${LOCAL_TMP_ROOT}/sock"
    start_local_pg_cluster "${LOCAL_PGDATA}" "${LOCAL_SOCK}" "${LOCAL_PGPORT}" "${TABLE_AM}" "${RUN_DIR}/logs/local_postgres.log"
    export PGHOST_TCP="127.0.0.1"
    SERVER_VERSION="$(psql_exec postgres -At -c "SELECT version();" 2>/dev/null | head -n 1 || echo "unreachable")"
else
    export PGHOST="${PGHOST:-127.0.0.1}"
    export PGPORT="${PGPORT:-5432}"
    export PGUSER="${PGUSER:-postgres}"
    export PGDATABASE="${PGDATABASE:-postgres}"
    export PGHOST_TCP="${PGHOST}"
    [[ -n "${PGHOSTADDR:-}" ]] && export PGHOSTADDR
    [[ -n "${PGSSLMODE:-}" ]] && export PGSSLMODE
    [[ -n "${PGPASSWORD:-}" ]] && export PGPASSWORD
    log_info "Connecting to target server ${PGUSER}@${PGHOST}:${PGPORT}/${PGDATABASE} (hostaddr=${PGHOSTADDR:-direct}, sslmode=${PGSSLMODE:-default})..."
    CONNECT_ERR_LOG="${RUN_DIR}/logs/connect_check.err"
    mkdir -p "${RUN_DIR}/logs"
    SERVER_VERSION="$(psql_exec postgres -At -c "SELECT version();" 2>"${CONNECT_ERR_LOG}" | head -n 1 || echo "unreachable")"
    if [[ -z "${SERVER_VERSION}" ]]; then
        SERVER_VERSION="unreachable"
    fi
fi

if [[ "${SERVER_VERSION}" == "unreachable" ]]; then
    log_err "Could not connect to PostgreSQL at ${PGHOST}:${PGPORT} as ${PGUSER}."
    if [[ -s "${CONNECT_ERR_LOG:-/dev/null}" ]]; then
        log_err "Connection error: $(cat "${CONNECT_ERR_LOG}")"
    fi
    exit 1
fi
log_ok "Target: ${SERVER_VERSION%%,*}"

ANY_FAILED=0

for suite_id in "${SELECTED_SUITES[@]}"; do
    suite_script="${SUITE_ROOT}/suites/${suite_id}/run.sh"
    suite_log="${RUN_DIR}/logs/${suite_id}.log"
    suite_json="${RUN_DIR}/suites/${suite_id}.json"

    if [[ ! -x "${suite_script}" ]]; then
        log_err "Suite script missing or not executable: ${suite_script}"
        write_suite_result "${suite_json}" "${suite_id}" "Unknown" "FAIL" "0" "Suite script not found" "{}"
        ANY_FAILED=1
        continue
    fi

    log_head "Running ${suite_id}"
    t0="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"
    set +e
    "${suite_script}" "${suite_json}" >"${suite_log}" 2>&1
    rc=$?
    set -e
    t1="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"
    elapsed="$("${E2E_PYTHON}" -c "print(f'{${t1} - ${t0}:.2f}')")"

    if [[ ! -f "${suite_json}" ]]; then
        if [[ "${rc}" -eq 0 ]]; then
            write_suite_result "${suite_json}" "${suite_id}" "Unknown" "PASS" "${elapsed}" "Completed cleanly" "{}"
        else
            tail_msg="$(tail -n 3 "${suite_log}" | tr '\n' ' ' | sed 's/"/\\"/g')"
            write_suite_result "${suite_json}" "${suite_id}" "Unknown" "FAIL" "${elapsed}" "Exited ${rc}: ${tail_msg}" "{}"
        fi
    fi

    st="$("${E2E_PYTHON}" -c "import json,sys; d=json.load(open(sys.argv[1])); print(d.get('status','FAIL'))" "${suite_json}")"
    summ="$("${E2E_PYTHON}" -c "import json,sys; d=json.load(open(sys.argv[1])); print(d.get('summary',''))" "${suite_json}")"

    case "${st}" in
        PASS) log_ok   "${suite_id} [${elapsed}s] — ${summ}" ;;
        SKIP) log_warn "${suite_id} [${elapsed}s] — SKIPPED: ${summ}" ;;
        WARN) log_warn "${suite_id} [${elapsed}s] — WARN: ${summ}" ;;
        *)    log_err  "${suite_id} [${elapsed}s] — FAIL: ${summ} (see ${suite_log})"
              ANY_FAILED=1
              if [[ "${CONTINUE_ON_ERROR}" -eq 0 ]]; then
                  break
              fi
              ;;
    esac
done

log_head "Generating Unified Scorecard"
REPORT_ARGS=(
    --run-dir "${RUN_DIR}"
    --profile "${PROFILE}"
    --track "${TRACK_NAME}"
    --table-am "${TABLE_AM}"
    --reference-am "${REFERENCE_AM}"
    --server-version "${SERVER_VERSION%%,*}"
)
[[ -n "${ENGINE_NAME}" ]] && REPORT_ARGS+=(--engine-name "${ENGINE_NAME}")
[[ -n "${ENGINE_COMMIT}" ]] && REPORT_ARGS+=(--engine-commit "${ENGINE_COMMIT}")
[[ -n "${RUN_LABEL}" ]] && REPORT_ARGS+=(--run-label "${RUN_LABEL}")
[[ -n "${HARDWARE_INFO}" ]] && REPORT_ARGS+=(--hardware-info "${HARDWARE_INFO}")
[[ -n "${ENVIRONMENT_INFO}" ]] && REPORT_ARGS+=(--environment-info "${ENVIRONMENT_INFO}")
[[ "${QUICK_MODE}" -eq 1 ]] && REPORT_ARGS+=(--quick)

set +e
"${E2E_PYTHON}" "${SUITE_ROOT}/lib/report.py" "${REPORT_ARGS[@]}"
rep_rc=$?
set -e

ln -sfn "${RUN_DIR}" "${SUITE_ROOT}/results/latest"

printf "\n"
cat "${RUN_DIR}/report.md"

if [[ "${ANY_FAILED}" -ne 0 || "${rep_rc}" -ne 0 ]]; then
    log_err "Run finished with failures. Full report: ${RUN_DIR}/report.md"
    exit 1
fi

log_ok "ALL SELECTED SUITES PASSED! Report: ${RUN_DIR}/report.md"
exit 0
