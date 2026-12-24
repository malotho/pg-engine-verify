#!/usr/bin/env bash
# End-to-end idempotent installer and provisioner for pg-engine-verify.
# Works on macOS (Apple Silicon / Intel) and Linux (Debian / Ubuntu / etc.).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

INSTALL_SYS_DEPS=0
SKIP_NETWORK=0
BUILD_OPTIONAL_UPSTREAM=1
WITH_ENDURANCE_TOOLS=0

usage() {
    cat <<EOF
Usage: $0 [options]

Options:
  --install-sys-deps     On Debian/Ubuntu Linux, install missing OS packages via apt-get
  --with-endurance-tools Build/fetch heavy endurance & chaos tools (BenchBase, SQLancer + libs, elle-cli, HammerDB Docker image)
  --offline              Skip git clones / pip downloads / Go module downloads (validate local only)
  --skip-upstream        Skip cloning optional upstream benchmark repos
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-sys-deps)     INSTALL_SYS_DEPS=1; shift ;;
        --with-endurance-tools) WITH_ENDURANCE_TOOLS=1; shift ;;
        --offline)              SKIP_NETWORK=1; shift ;;
        --skip-upstream)        BUILD_OPTIONAL_UPSTREAM=0; shift ;;
        -h|--help)              usage; exit 0 ;;
        *)                      log_err "Unknown option: $1"; usage; exit 1 ;;
    esac
done

OS_NAME="$(detect_os)"
log_head "pg-engine-verify — Setup (${OS_NAME})"

auto_detect_pg_paths
mkdir -p "${VENDOR_DIR}" "${REPOS_DIR}" "${SUITE_ROOT}/results"

# 1. Optional Linux system package installation
if [[ "${OS_NAME}" == "linux" && "${INSTALL_SYS_DEPS}" -eq 1 && "${SKIP_NETWORK}" -eq 0 ]]; then
    if command -v apt-get >/dev/null 2>&1; then
        log_info "Installing required OS packages via apt-get..."
        SUDO=""
        if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
            SUDO="sudo"
        fi
        ${SUDO} apt-get update -qq
        ${SUDO} apt-get install -y -qq \
            git curl wget jq build-essential make gcc flex bison \
            python3 python3-venv python3-pip libpq-dev postgresql-client \
            ca-certificates pkg-config
        log_ok "System packages installed."
    else
        log_warn "apt-get not available; skipping --install-sys-deps."
    fi
fi

# 2. Check base toolchain
log_head "Step 1/5 — Checking Toolchain & PostgreSQL Binaries"
if [[ -n "${PG_BIN_DIR}" && -x "${PG_BIN_DIR}/psql" ]]; then
    log_ok "PostgreSQL binaries: ${PG_BIN_DIR}"
else
    log_warn "PG_BIN_DIR not auto-detected yet (set PG_BIN_DIR or install postgresql before running)."
fi
if [[ -n "${PG_BUILD_DIR}" && -x "${PG_BUILD_DIR}/src/test/regress/pg_regress" ]]; then
    log_ok "pg_regress found: ${PG_BUILD_DIR}/src/test/regress/pg_regress"
else
    log_info "pg_regress binary not configured (standalone PG15–18 regression suite will still run)."
fi
if [[ -n "${PG_BUILD_DIR}" && -x "${PG_BUILD_DIR}/src/test/isolation/pg_isolation_regress" ]]; then
    log_ok "pg_isolation_regress found: ${PG_BUILD_DIR}/src/test/isolation/pg_isolation_regress"
fi

# Pick a genuinely working Python 3.10+ interpreter (skipping unconfigured shims)
BASE_PY=""
for cand in python3.13 python3.12 python3.11 python3.14 python3 \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 \
    /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3 /usr/bin/python3; do
    cand_path="$(command -v "$cand" 2>/dev/null || true)"
    if [[ -n "${cand_path}" && -x "${cand_path}" ]] && "${cand_path}" -c "import sys, venv; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
        BASE_PY="${cand_path}"
        break
    fi
done
if [[ -z "${BASE_PY}" ]]; then
    log_err "No working Python 3.10+ interpreter with venv support found."
    exit 1
fi
log_ok "Selected Python interpreter: ${BASE_PY} ($("${BASE_PY}" --version))"

# 3. Create / update isolated Python virtual environment
log_head "Step 2/5 — Provisioning Isolated Python Virtual Environment"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    log_info "Creating venv at ${VENV_DIR}..."
    "${BASE_PY}" -m venv "${VENV_DIR}"
else
    log_ok "Existing venv found at ${VENV_DIR}"
fi

VENV_PY="${VENV_DIR}/bin/python"
VENV_PIP="${VENV_DIR}/bin/pip"

if [[ "${SKIP_NETWORK}" -eq 0 ]]; then
    log_info "Ensuring Python packages (psycopg, SQLAlchemy, alembic, pytest)..."
    "${VENV_PY}" -m pip install --quiet --upgrade pip wheel >/dev/null 2>&1 || true
    if ! "${VENV_PY}" -c "import psycopg, sqlalchemy" >/dev/null 2>&1; then
        if ! "${VENV_PIP}" install --quiet "psycopg[binary]>=3.1" "SQLAlchemy>=2.0" "alembic>=1.13" "pytest>=8.0"; then
            log_warn "psycopg[binary] wheel unavailable; falling back to pure-Python psycopg + libpq."
            "${VENV_PIP}" install --quiet "psycopg>=3.1" "SQLAlchemy>=2.0" "alembic>=1.13" "pytest>=8.0"
        fi
    else
        log_ok "Core Python packages already installed in venv."
    fi
fi

if "${VENV_PY}" -c "import psycopg, sqlalchemy" >/dev/null 2>&1; then
    PY_DEPS_OK=1
    log_ok "Verified Python imports: psycopg $("${VENV_PY}" -c 'import psycopg; print(psycopg.__version__)'), SQLAlchemy $("${VENV_PY}" -c 'import sqlalchemy; print(sqlalchemy.__version__)')"
else
    PY_DEPS_OK=0
    log_warn "psycopg/SQLAlchemy not importable (offline mode without cached venv?)."
fi

# 4. Clone/update upstream benchmark & correctness repos
log_head "Step 3/5 — Provisioning Upstream Benchmark & Verification Suites"

clone_or_update() {
    local name="$1"
    local url="$2"
    local dest="${REPOS_DIR}/${name}"
    if [[ -d "${dest}/.git" ]]; then
        log_ok "Upstream repo ready: ${name} (${dest})"
        return 0
    fi
    if [[ "${SKIP_NETWORK}" -eq 1 || "${BUILD_OPTIONAL_UPSTREAM}" -eq 0 ]]; then
        log_info "Skipping clone of ${name} (offline/skip-upstream)."
        return 0
    fi
    log_info "Cloning ${name} from ${url}..."
    if git clone --depth 1 --quiet "${url}" "${dest}"; then
        log_ok "Cloned ${name}"
    else
        log_warn "Failed to clone ${name} (${url}); built-in harness fallback will be used."
    fi
}

clone_or_update "ClickBench"           "https://github.com/ClickHouse/ClickBench.git"
clone_or_update "PostgresBench"        "https://github.com/ClickHouse/PostgresBench.git"
clone_or_update "hermitage"            "https://github.com/ept/hermitage.git"
clone_or_update "join-order-benchmark" "https://github.com/gregrahn/join-order-benchmark.git"
clone_or_update "tpch-kit"             "https://github.com/gregrahn/tpch-kit.git"
clone_or_update "tpcds-kit"            "https://github.com/gregrahn/tpcds-kit.git"
clone_or_update "sqlancer"             "https://github.com/sqlancer/sqlancer.git"

# Optionally compile tpch-kit dbgen (best-effort; Python TPC-H generator always works as fallback)
if [[ -d "${REPOS_DIR}/tpch-kit/dbgen" && ! -x "${REPOS_DIR}/tpch-kit/dbgen/dbgen" ]]; then
    if command -v make >/dev/null 2>&1 && command -v cc >/dev/null 2>&1; then
        local_mach="LINUX"
        [[ "${OS_NAME}" == "macos" ]] && local_mach="MACOS"
        log_info "Building tpch-kit dbgen (MACHINE=${local_mach})..."
        if (cd "${REPOS_DIR}/tpch-kit/dbgen" && make -s MACHINE="${local_mach}" DATABASE=POSTGRESQL dbgen >/dev/null 2>&1); then
            log_ok "Built tpch-kit dbgen binary."
        else
            log_warn "tpch-kit dbgen did not compile cleanly on this compiler; built-in Python TPC-H generator will be used."
        fi
    fi
fi

# Optionally build upstream Java SQLancer if Maven is installed
SQLANCER_JAR=""
if [[ -d "${REPOS_DIR}/sqlancer" ]] && command -v mvn >/dev/null 2>&1 && command -v java >/dev/null 2>&1; then
    existing_jar="$(find "${REPOS_DIR}/sqlancer/target" -maxdepth 1 -name 'sqlancer-*.jar' 2>/dev/null | head -n 1 || true)"
    if [[ -n "${existing_jar}" ]]; then
        SQLANCER_JAR="${existing_jar}"
        log_ok "Upstream SQLancer JAR ready: ${SQLANCER_JAR}"
    elif [[ "${SKIP_NETWORK}" -eq 0 ]]; then
        log_info "Maven detected; building upstream SQLancer JAR (best-effort)..."
        if (cd "${REPOS_DIR}/sqlancer" && mvn -q -DskipTests package >/dev/null 2>&1); then
            SQLANCER_JAR="$(find "${REPOS_DIR}/sqlancer/target" -maxdepth 1 -name 'sqlancer-*.jar' 2>/dev/null | head -n 1 || true)"
            log_ok "Built upstream SQLancer JAR: ${SQLANCER_JAR}"
        else
            log_warn "Maven SQLancer build skipped/failed; built-in Python TLP/NoREC/Differential fuzzer is always active."
        fi
    fi
else
    log_info "Maven not installed — built-in zero-Maven Python SQLancer (TLP + NoREC + Differential) will run."
fi

# 5. Optional heavy endurance & chaos tools (BenchBase, elle-cli, HammerDB Docker)
if [[ "${WITH_ENDURANCE_TOOLS}" -eq 1 && "${SKIP_NETWORK}" -eq 0 ]]; then
    log_head "Step 3b/5 — Provisioning Endurance & Chaos Tools (SQLancer, elle-cli, BenchBase, HammerDB)"
    ELLE_VERSION="0.1.11"
    ELLE_DIR="${VENDOR_DIR}/elle-cli"
    if ! find "${ELLE_DIR}" -name 'elle-cli*standalone*.jar' 2>/dev/null | grep -q .; then
        log_info "Downloading official elle-cli ${ELLE_VERSION} (jepsen-io/elle JVM checker)..."
        mkdir -p "${ELLE_DIR}"
        if curl -fsSL -o "${VENDOR_DIR}/elle-cli.zip" "https://github.com/ligurio/elle-cli/releases/download/${ELLE_VERSION}/elle-cli-bin-${ELLE_VERSION}.zip"; then
            unzip -qo "${VENDOR_DIR}/elle-cli.zip" -d "${ELLE_DIR}"
            rm -f "${VENDOR_DIR}/elle-cli.zip"
            log_ok "Installed elle-cli ${ELLE_VERSION}."
        else
            log_warn "Failed to download elle-cli ${ELLE_VERSION}."
        fi
    else
        log_ok "elle-cli already installed."
    fi

    BB_DIR="${VENDOR_DIR}/benchbase"
    if [[ ! -f "${BB_DIR}/benchbase.jar" ]]; then
        if command -v mvn >/dev/null 2>&1 && command -v java >/dev/null 2>&1; then
            log_info "Cloning & building CMU BenchBase (PostgreSQL profile)..."
            BB_SRC="${VENDOR_DIR}/benchbase-src"
            rm -rf "${BB_SRC}" "${BB_DIR}"
            mkdir -p "${BB_DIR}"
            if git clone --depth 1 --quiet https://github.com/cmu-db/benchbase.git "${BB_SRC}"; then
                sed -i.bak 's|<arg>-Werror</arg>||g' "${BB_SRC}/pom.xml" || true
                if (cd "${BB_SRC}" && mvn -q clean package -P postgres -DskipTests -Dfmt.skip=true >/dev/null 2>&1); then
                    tar -xzf "${BB_SRC}/target/benchbase-postgres.tgz" -C "${BB_DIR}" --strip-components=1
                    log_ok "Built CMU BenchBase (${BB_DIR}/benchbase.jar)."
                else
                    log_warn "BenchBase build failed (requires JDK 23+); skipping."
                fi
                rm -rf "${BB_SRC}"
            fi
        else
            log_warn "Maven/Java not installed; skipping BenchBase build."
        fi
    else
        log_ok "CMU BenchBase already installed."
    fi

    if command -v docker >/dev/null 2>&1; then
        log_info "Pulling official HammerDB PostgreSQL image (tpcorg/hammerdb:postgres)..."
        docker pull --quiet tpcorg/hammerdb:postgres >/dev/null 2>&1 && log_ok "HammerDB image ready." || log_warn "Docker pull for tpcorg/hammerdb:postgres skipped/failed."
    else
        log_info "Docker not available; install HammerDB natively or start Docker to enable 20_hammerdb."
    fi
fi

# 6. Build Go pgx/v5 driver compatibility binary
log_head "Step 4/5 — Building Real-World Go (pgx/v5) Driver Verification Binary"
GO_PGX_DIR="${SUITE_ROOT}/suites/08_drivers_orm_compat/go_pgx_test"
GO_PGX_BIN="${VENDOR_DIR}/bin/go_pgx_test"
mkdir -p "${VENDOR_DIR}/bin"

if command -v go >/dev/null 2>&1 && [[ -f "${GO_PGX_DIR}/main.go" ]]; then
    if [[ -x "${GO_PGX_BIN}" && "${GO_PGX_BIN}" -nt "${GO_PGX_DIR}/main.go" ]]; then
        log_ok "Go pgx/v5 test binary already up to date: ${GO_PGX_BIN}"
    elif [[ "${SKIP_NETWORK}" -eq 0 ]]; then
        log_info "Compiling Go pgx/v5 compatibility binary..."
        if (cd "${GO_PGX_DIR}" && go mod tidy >/dev/null 2>&1 && go build -o "${GO_PGX_BIN}" .); then
            log_ok "Built Go pgx/v5 binary: ${GO_PGX_BIN}"
        else
            log_warn "Go pgx/v5 build failed (offline or module fetch issue); Go check will be skipped cleanly."
        fi
    else
        log_info "Offline mode: skipping Go pgx build."
    fi
else
    log_info "Go toolchain or go_pgx_test/main.go not present; skipping Go pgx build."
fi

# 6. Validate syntax of every shell & Python script in the repository
log_head "Step 5/5 — Validating Scripts & Recording Capabilities"
chmod +x "${SUITE_ROOT}/setup_all.sh" "${SUITE_ROOT}/run_all.sh" "${SUITE_ROOT}/lib/common.sh" "${SUITE_ROOT}/lib/report.py"
find "${SUITE_ROOT}/suites" -type f \( -name "*.sh" -o -name "*.py" \) -exec chmod +x {} + 2>/dev/null || true

sh_count=0
while IFS= read -r shf; do
    bash -n "${shf}"
    sh_count=$((sh_count + 1))
done < <(find "${SUITE_ROOT}" -maxdepth 4 -path "${VENDOR_DIR}" -prune -o -name "*.sh" -print)

py_count=0
while IFS= read -r pyf; do
    "${VENV_PY}" -m py_compile "${pyf}"
    py_count=$((py_count + 1))
done < <(find "${SUITE_ROOT}" -maxdepth 4 -path "${VENDOR_DIR}" -prune -o -name "*.py" -print)

log_ok "Syntax validated: ${sh_count} shell scripts, ${py_count} Python scripts."

"${VENV_PY}" - "${VENDOR_DIR}/capabilities.json" "${OS_NAME}" "${PG_BIN_DIR}" "${PG_SRC_DIR}" "${PG_BUILD_DIR}" "${PY_DEPS_OK}" "${SQLANCER_JAR}" "${GO_PGX_BIN}" <<'PY'
import json, os, shutil, sys
out, os_name, bin_dir, src_dir, build_dir, py_ok, sqlancer_jar, go_bin = sys.argv[1:9]
repos = os.path.join(os.path.dirname(out), "repos")
cap = {
    "os": os_name,
    "pg_bin_dir": bin_dir,
    "pg_src_dir": src_dir,
    "pg_build_dir": build_dir,
    "python_deps_ready": py_ok == "1",
    "go_pgx_ready": os.path.isfile(go_bin) and os.access(go_bin, os.X_OK),
    "pg_regress_ready": bool(build_dir and os.path.isfile(os.path.join(build_dir, "src/test/regress/pg_regress"))),
    "isolationtester_ready": bool(build_dir and os.path.isfile(os.path.join(build_dir, "src/test/isolation/pg_isolation_regress"))),
    "sqlancer_jar": sqlancer_jar,
    "elle_cli_ready": any("elle-cli" in f and f.endswith(".jar") for _, _, fs in os.walk(os.path.join(os.path.dirname(out), "elle-cli")) for f in fs),
    "benchbase_ready": os.path.isfile(os.path.join(os.path.dirname(out), "benchbase", "benchbase.jar")),
    "docker_ready": shutil.which("docker") is not None,
    "fio_ready": shutil.which("fio") is not None,
    "sqlsmith_bin": shutil.which("sqlsmith") or "",
    "tpch_dbgen_bin": os.path.join(repos, "tpch-kit/dbgen/dbgen") if os.path.isfile(os.path.join(repos, "tpch-kit/dbgen/dbgen")) else "",
    "upstream_repos": {
        name: os.path.isdir(os.path.join(repos, name, ".git"))
        for name in ["ClickBench", "PostgresBench", "hermitage", "join-order-benchmark", "tpch-kit", "tpcds-kit", "sqlancer"]
    },
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(cap, f, indent=2)
print(json.dumps(cap, indent=2))
PY

log_ok "Setup complete! Run './run_all.sh --start-local-pg --profile all --quick' to execute all 18 suites end to end."
