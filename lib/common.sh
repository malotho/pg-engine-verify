#!/usr/bin/env bash
# Shared shell helpers for pg-engine-verify

set -euo pipefail

SUITE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENDOR_DIR="${SUITE_ROOT}/vendor"
VENV_DIR="${VENDOR_DIR}/venv"
REPOS_DIR="${VENDOR_DIR}/repos"

if [[ -t 1 ]]; then
    C_RED=$'\033[0;31m'
    C_GREEN=$'\033[0;32m'
    C_YELLOW=$'\033[0;33m'
    C_BLUE=$'\033[0;34m'
    C_CYAN=$'\033[0;36m'
    C_BOLD=$'\033[1m'
    C_RESET=$'\033[0m'
else
    C_RED="" C_GREEN="" C_YELLOW="" C_BLUE="" C_CYAN="" C_BOLD="" C_RESET=""
fi

log_info()  { printf "%s[INFO]%s  %s\n" "${C_BLUE}"   "${C_RESET}" "$*"; }
log_ok()    { printf "%s[OK]%s    %s\n" "${C_GREEN}"  "${C_RESET}" "$*"; }
log_warn()  { printf "%s[WARN]%s  %s\n" "${C_YELLOW}" "${C_RESET}" "$*"; }
log_err()   { printf "%s[ERR]%s   %s\n" "${C_RED}"    "${C_RESET}" "$*" >&2; }
log_head()  { printf "\n%s=== %s ===%s\n" "${C_BOLD}${C_CYAN}" "$*" "${C_RESET}"; }

detect_os() {
    local u
    u="$(uname -s | tr '[:upper:]' '[:lower:]')"
    case "$u" in
        darwin*) echo "macos" ;;
        linux*)  echo "linux" ;;
        *)       echo "$u" ;;
    esac
}

detect_cpus() {
    if command -v nproc >/dev/null 2>&1; then
        nproc
    elif command -v sysctl >/dev/null 2>&1; then
        sysctl -n hw.ncpu
    else
        echo 4
    fi
}

pick_python() {
    if [[ -x "${VENV_DIR}/bin/python" ]] && "${VENV_DIR}/bin/python" -c "import sys" >/dev/null 2>&1; then
        echo "${VENV_DIR}/bin/python"
        return 0
    fi
    local cand path
    for cand in python3.13 python3.12 python3.11 python3.14 python3 \
        /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 \
        /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3 /usr/bin/python3; do
        path="$(command -v "$cand" 2>/dev/null || true)"
        if [[ -n "$path" && -x "$path" ]] && "$path" -c "import sys, venv; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
            echo "$path"
            return 0
        fi
    done
    return 1
}

auto_detect_pg_paths() {
    if [[ -z "${PG_BIN_DIR:-}" ]]; then
        if command -v postgres >/dev/null 2>&1; then
            PG_BIN_DIR="$(cd "$(dirname "$(command -v postgres)")" && pwd)"
        elif [[ -d /usr/lib/postgresql ]]; then
            local latest
            latest="$(ls -1 /usr/lib/postgresql | sort -V | tail -n 1 || true)"
            if [[ -n "$latest" && -x "/usr/lib/postgresql/${latest}/bin/postgres" ]]; then
                PG_BIN_DIR="/usr/lib/postgresql/${latest}/bin"
            fi
        elif [[ -d /opt/homebrew/opt ]]; then
            local hb_pg
            hb_pg="$(ls -1d /opt/homebrew/opt/postgresql*/bin 2>/dev/null | sort -V | tail -n 1 || true)"
            if [[ -n "${hb_pg}" && -x "${hb_pg}/postgres" ]]; then
                PG_BIN_DIR="${hb_pg}"
            fi
        elif [[ -d /usr/local/opt ]]; then
            local hb_pg2
            hb_pg2="$(ls -1d /usr/local/opt/postgresql*/bin 2>/dev/null | sort -V | tail -n 1 || true)"
            if [[ -n "${hb_pg2}" && -x "${hb_pg2}/postgres" ]]; then
                PG_BIN_DIR="${hb_pg2}"
            fi
        fi
    fi

    export PG_BIN_DIR="${PG_BIN_DIR:-}"
    export PG_SRC_DIR="${PG_SRC_DIR:-}"
    export PG_BUILD_DIR="${PG_BUILD_DIR:-}"

    if [[ -n "${PG_BIN_DIR}" && -d "${PG_BIN_DIR}" ]]; then
        export PATH="${PG_BIN_DIR}:${PATH}"
    fi

    # Optional endurance / JVM tool discovery (populated by setup_all.sh --with-endurance-tools)
    if [[ -z "${JAVA_BIN:-}" ]]; then
        for cand in \
            /opt/homebrew/opt/openjdk@21/bin/java \
            /usr/lib/jvm/java-21-openjdk-arm64/bin/java \
            /usr/lib/jvm/java-21-openjdk-amd64/bin/java \
            "$(command -v java 2>/dev/null || true)"; do
            if [[ -n "${cand}" && -x "${cand}" ]] && "${cand}" -version >/dev/null 2>&1; then
                JAVA_BIN="${cand}"
                break
            fi
        done
    fi
    if [[ -z "${JAVA_LATEST_BIN:-}" ]]; then
        for cand in \
            /opt/homebrew/opt/openjdk/bin/java \
            "${JAVA_BIN:-}"; do
            if [[ -n "${cand}" && -x "${cand}" ]] && "${cand}" -version >/dev/null 2>&1; then
                JAVA_LATEST_BIN="${cand}"
                break
            fi
        done
    fi
    if [[ -z "${SQLANCER_JAR:-}" ]]; then
        local sj
        sj="$(find "${REPOS_DIR}/sqlancer/target" -maxdepth 1 -name 'sqlancer-*.jar' ! -name 'original-*' 2>/dev/null | head -n 1 || true)"
        [[ -n "${sj}" ]] && SQLANCER_JAR="${sj}"
    fi
    if [[ -z "${ELLE_CLI_JAR:-}" ]]; then
        local ej
        ej="$(find "${VENDOR_DIR}/elle-cli" -name 'elle-cli*standalone*.jar' 2>/dev/null | head -n 1 || true)"
        [[ -n "${ej}" ]] && ELLE_CLI_JAR="${ej}"
    fi
    if [[ -z "${BENCHBASE_DIR:-}" && -f "${VENDOR_DIR}/benchbase/benchbase.jar" ]]; then
        BENCHBASE_DIR="${VENDOR_DIR}/benchbase"
    fi

    export JAVA_BIN="${JAVA_BIN:-}"
    export JAVA_LATEST_BIN="${JAVA_LATEST_BIN:-}"
    export SQLANCER_JAR="${SQLANCER_JAR:-}"
    export ELLE_CLI_JAR="${ELLE_CLI_JAR:-}"
    export BENCHBASE_DIR="${BENCHBASE_DIR:-}"
    export HAMMERDB_IMAGE="${HAMMERDB_IMAGE:-tpcorg/hammerdb:postgres}"
}

psql_exec() {
    local dbname="${1:-${PGDATABASE:-postgres}}"
    shift
    local conn_args=(-h "${PGHOST:-127.0.0.1}" -p "${PGPORT:-5432}" -U "${PGUSER:-postgres}" -d "${dbname}")
    PGHOSTADDR="${PGHOSTADDR:-}" PGSSLMODE="${PGSSLMODE:-}" \
        psql "${conn_args[@]}" -v ON_ERROR_STOP=1 -X -q "$@"
}

install_configured_extensions() {
    local dbname="$1"
    local exts="${PG_EXTENSIONS:-}"
    [[ -z "${exts}" ]] && return 0
    local IFS=','
    for ext in ${exts}; do
        ext="$(echo "${ext}" | tr -d '[:space:]')"
        [[ -z "${ext}" ]] && continue
        psql_exec "${dbname}" -c "CREATE EXTENSION IF NOT EXISTS \"${ext}\";" >/dev/null
    done
}

# Start an isolated local PostgreSQL cluster in a dedicated temp directory
start_local_pg_cluster() {
    local pgdata="$1"
    local sockdir="$2"
    local port="$3"
    local table_am="${4:-heap}"
    local logfile="$5"

    if [[ -z "${PG_BIN_DIR:-}" || ! -x "${PG_BIN_DIR}/initdb" || ! -x "${PG_BIN_DIR}/pg_ctl" ]]; then
        log_err "Cannot start local PostgreSQL: initdb/pg_ctl not found in PG_BIN_DIR='${PG_BIN_DIR:-}'."
        return 1
    fi

    mkdir -p "${pgdata}" "${sockdir}" "$(dirname "${logfile}")"
    chmod 700 "${pgdata}"

    log_info "Initializing isolated PostgreSQL cluster at ${pgdata} (port ${port}, table_am=${table_am})..."
    "${PG_BIN_DIR}/initdb" \
        -D "${pgdata}" \
        --username=postgres \
        --encoding=UTF8 \
        --locale=C \
        --auth=trust \
        >"${logfile}.initdb" 2>&1

    local preload_line=""
    if [[ -n "${PG_PRELOAD_LIBS:-}" ]]; then
        preload_line="shared_preload_libraries = '${PG_PRELOAD_LIBS}'"
    fi

    cat >> "${pgdata}/postgresql.conf" <<EOF
listen_addresses = '127.0.0.1'
port = ${port}
unix_socket_directories = '${sockdir}'
max_connections = 300
shared_buffers = 256MB
work_mem = 16MB
maintenance_work_mem = 128MB
checkpoint_timeout = 10min
max_wal_size = 2GB
log_min_messages = warning
log_line_prefix = '%m [%p] '
${preload_line}
EOF

    log_info "Starting local PostgreSQL server (log: ${logfile})..."
    "${PG_BIN_DIR}/pg_ctl" -D "${pgdata}" -l "${logfile}" -w -t 30 start >/dev/null

    unset PGHOSTADDR PGSSLMODE
    export PGHOST="${sockdir}"
    export PGHOST_TCP="127.0.0.1"
    export PGPORT="${port}"
    export PGUSER="postgres"
    export PGPASSWORD=""
    export PGDATABASE="postgres"

    if [[ -n "${PG_EXTENSIONS:-}" ]]; then
        install_configured_extensions postgres
        install_configured_extensions template1
    fi

    psql_exec postgres -c "ALTER SYSTEM SET default_table_access_method = '${table_am}';" >/dev/null
    psql_exec postgres -c "SELECT pg_reload_conf();" >/dev/null

    local ver am_now
    ver="$(psql_exec postgres -At -c "SELECT version();")"
    am_now="$(psql_exec postgres -At -c "SHOW default_table_access_method;")"
    log_ok "Local server ready: ${ver%%,*} | default_table_access_method=${am_now}"
}

stop_local_pg_cluster() {
    local pgdata="$1"
    if [[ -n "${pgdata}" && -f "${pgdata}/postmaster.pid" && -x "${PG_BIN_DIR:-}/pg_ctl" ]]; then
        "${PG_BIN_DIR}/pg_ctl" -D "${pgdata}" -m fast -w -t 20 stop >/dev/null 2>&1 \
            || "${PG_BIN_DIR}/pg_ctl" -D "${pgdata}" -m immediate -w -t 10 stop >/dev/null 2>&1 \
            || true
    fi
}

reset_suite_db() {
    local dbname="$1"
    local table_am="${2:-${TABLE_AM:-heap}}"
    psql_exec postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${dbname}' AND pid <> pg_backend_pid();" >/dev/null
    psql_exec postgres -c "DROP DATABASE IF EXISTS \"${dbname}\";"
    psql_exec postgres -c "CREATE DATABASE \"${dbname}\";"
    install_configured_extensions "${dbname}"
    psql_exec "${dbname}" -c "ALTER DATABASE \"${dbname}\" SET default_table_access_method = '${table_am}';" >/dev/null
}

drop_suite_db() {
    local dbname="$1"
    psql_exec postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${dbname}' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
    psql_exec postgres -c "DROP DATABASE IF EXISTS \"${dbname}\";" >/dev/null 2>&1 || true
}

write_suite_result() {
    local out_json="$1"
    local suite_id="$2"
    local layer="$3"
    local status="$4"
    local duration_sec="$5"
    local summary="$6"
    local metrics_json="${7:-}"
    [[ -z "${metrics_json}" ]] && metrics_json="{}"
    local py
    py="$(pick_python)"
    "${py}" - "$out_json" "$suite_id" "$layer" "$status" "$duration_sec" "$summary" "$metrics_json" <<'PY'
import json, sys, datetime
out_json, suite_id, layer, status, dur, summary, metrics_raw = sys.argv[1:8]
try:
    metrics = json.loads(metrics_raw) if metrics_raw else {}
except Exception:
    metrics = {"raw": metrics_raw}
payload = {
    "suite_id": suite_id,
    "layer": layer,
    "status": status,
    "duration_sec": round(float(dur), 3),
    "summary": summary,
    "metrics": metrics,
    "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
with open(out_json, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
PY
}
