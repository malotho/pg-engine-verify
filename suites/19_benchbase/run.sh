#!/usr/bin/env bash
# Layer 4 — Official CMU BenchBase Workload & Endurance Suite (TPC-C, YCSB, SmallBank, Wikipedia, SEATS).
set -euo pipefail
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SUITE_DIR}/../../lib/common.sh"

OUT_JSON="$1"
auto_detect_pg_paths
T0="$("${E2E_PYTHON}" -c 'import time; print(time.time())')"

if [[ -z "${BENCHBASE_DIR:-}" || ! -f "${BENCHBASE_DIR}/benchbase.jar" || -z "${JAVA_LATEST_BIN:-}" ]]; then
    write_suite_result "${OUT_JSON}" "19_benchbase" "Layer 4: OLTP Workloads" "SKIP" "0" \
        "BenchBase not provisioned (run ./setup_all.sh --with-endurance-tools)" "{}"
    exit 0
fi

BENCHMARK="${BENCHBASE_BENCHMARK:-tpcc}"
DB="e2e_benchbase_${BENCHMARK}"
SCALE="${BENCHBASE_SCALE:-2}"
TERMINALS="${BENCHBASE_TERMINALS:-4}"
SECONDS_RUN="${BENCHBASE_SECONDS:-${SOAK_SECONDS:-30}}"
WARMUP_SEC="${BENCHBASE_WARMUP:-$(( SECONDS_RUN / 5 ))}"
(( WARMUP_SEC < 5 )) && WARMUP_SEC=5
(( WARMUP_SEC > 60 )) && WARMUP_SEC=60
RATE="${BENCHBASE_RATE:-unlimited}"
ART_DIR="${RUN_DIR}/artifacts/benchbase"
mkdir -p "${ART_DIR}"

SAMPLE_CFG="${BENCHBASE_DIR}/config/postgres/sample_${BENCHMARK}_config.xml"
if [[ ! -f "${SAMPLE_CFG}" ]]; then
    write_suite_result "${OUT_JSON}" "19_benchbase" "Layer 4: OLTP Workloads" "FAIL" "0" \
        "Unknown BenchBase benchmark '${BENCHMARK}' (missing ${SAMPLE_CFG})" "{}"
    exit 1
fi

reset_suite_db "${DB}" "${TABLE_AM}"
GEN_CFG=""
HOSTS_FILE=""
cleanup_bb() {
    [[ -n "${GEN_CFG}" && -f "${GEN_CFG}" ]] && rm -f "${GEN_CFG}" || true
    [[ -n "${HOSTS_FILE}" && -f "${HOSTS_FILE}" ]] && rm -f "${HOSTS_FILE}" || true
    drop_suite_db "${DB}"
}
trap cleanup_bb EXIT

SSLMODE="${PGSSLMODE:-prefer}"
HOST_NAME="${PGHOST_TCP:-${PGHOST:-127.0.0.1}}"
[[ "${HOST_NAME}" == /* ]] && HOST_NAME="127.0.0.1"
HOST_ADDR="${PGHOSTADDR:-}"
HOSTS_FLAG=()
if [[ -n "${HOST_ADDR}" && "${HOST_NAME}" != "${HOST_ADDR}" ]]; then
    HOSTS_FILE="${ART_DIR}/jdk_sni.hosts"
    echo "${HOST_ADDR} ${HOST_NAME}" > "${HOSTS_FILE}"
    HOSTS_FLAG=("-Djdk.net.hosts.file=${HOSTS_FILE}")
fi

GEN_CFG="${ART_DIR}/benchbase_${BENCHMARK}.xml"
umask 077
"${E2E_PYTHON}" - "${SAMPLE_CFG}" "${GEN_CFG}" "${HOST_NAME}" "${PGPORT:-5432}" "${DB}" "${PGUSER:-postgres}" "${PGPASSWORD:-}" "${SSLMODE}" "${SCALE}" "${TERMINALS}" "${SECONDS_RUN}" "${WARMUP_SEC}" "${RATE}" <<'PY'
import sys, xml.etree.ElementTree as ET
src, dst, host, port, db, user, pw, sslmode, scale, terms, secs, warmup, rate = sys.argv[1:14]
tree = ET.parse(src)
root = tree.getroot()
def set_tag(tag, val):
    el = root.find(tag)
    if el is None:
        el = ET.SubElement(root, tag)
    el.text = str(val)

set_tag("url", f"jdbc:postgresql://{host}:{port}/{db}?sslmode={sslmode}&ApplicationName=pg_verify_bb&reWriteBatchedInserts=true")
set_tag("username", user)
set_tag("password", pw)
set_tag("scalefactor", scale)
set_tag("terminals", terms)
set_tag("batchsize", "128")
works = root.find("works")
if works is not None:
    wl = works.findall("work")
    if wl:
        w = wl[0]
        for tag, val in (("time", secs), ("warmup", warmup), ("rate", rate)):
            el = w.find(tag)
            if el is None:
                el = ET.SubElement(w, tag)
            el.text = str(val)
        for extra in wl[1:]:
            works.remove(extra)
tree.write(dst, encoding="utf-8", xml_declaration=True)
PY

BB_TIMEOUT="${BENCHBASE_TIMEOUT:-$(( SECONDS_RUN * 10 + 300 ))}"
log_info "Running CMU BenchBase (${BENCHMARK}, scale=${SCALE}, terminals=${TERMINALS}, ${SECONDS_RUN}s, warmup=${WARMUP_SEC}s, timeout=${BB_TIMEOUT}s, table_am=${TABLE_AM})..."
set +e
"${E2E_PYTHON}" - "${BENCHBASE_DIR}" "${JAVA_LATEST_BIN}" "${BENCHMARK}" "${GEN_CFG}" "${ART_DIR}" "${ART_DIR}/benchbase_${BENCHMARK}.log" "${BB_TIMEOUT}" ${HOSTS_FLAG[@]+"${HOSTS_FLAG[@]}"} <<'PY'
import subprocess, sys
bb_dir, java_bin, bm, cfg, art_dir, log_path, timeout_s = sys.argv[1:8]
hosts_flags = sys.argv[8:]
cmd = [java_bin, "-Xmx2g", *hosts_flags, "-jar", "benchbase.jar",
       "-b", bm, "-c", cfg, "--create=true", "--load=true", "--execute=true",
       "-s", "10", "-d", art_dir]
with open(log_path, "w", encoding="utf-8") as lf:
    try:
        proc = subprocess.Popen(cmd, cwd=bb_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        import selectors, time
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.time() + float(timeout_s)
        timed_out = False
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                timed_out = True
                proc.kill()
                break
            events = sel.select(timeout=min(1.0, rem))
            if events:
                line = proc.stdout.readline()
                if not line:
                    break
                sys.stdout.write(line)
                sys.stdout.flush()
                lf.write(line)
                lf.flush()
            elif proc.poll() is not None:
                break
        rc = proc.wait(timeout=10)
        if timed_out:
            msg = f"\n[TIMEOUT] BenchBase ({bm}) exceeded {timeout_s}s and was terminated.\n"
            sys.stdout.write(msg); lf.write(msg)
            sys.exit(124)
        sys.exit(rc)
    except Exception as exc:
        lf.write(f"\n[ERR] {exc}\n")
        sys.exit(1)
PY
bb_rc=$?
set -e

if [[ "${bb_rc}" -ne 0 ]]; then
    REASON="BenchBase (${BENCHMARK}) exited ${bb_rc}"
    if [[ "${bb_rc}" -eq 124 ]]; then
        REASON="BenchBase (${BENCHMARK}) timed out after ${BB_TIMEOUT}s during load/execute"
    fi
    write_suite_result "${OUT_JSON}" "19_benchbase" "Layer 4: OLTP Workloads" "FAIL" "$("${E2E_PYTHON}" -c "import time; print(round(time.time()-${T0},3))")" \
        "${REASON}" "{\"benchmark\":\"${BENCHMARK}\",\"rc\":${bb_rc},\"timeout_sec\":${BB_TIMEOUT}}"
    exit 1
fi

AM_CHECK="$(psql_exec "${DB}" -At -c "SELECT COUNT(*), COUNT(*) FILTER (WHERE a.amname = '${TABLE_AM}') FROM pg_class c JOIN pg_am a ON c.relam = a.oid JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'public' AND c.relkind = 'r';")"
psql_exec "${DB}" -c "SELECT c.relname, a.amname, pg_size_pretty(pg_total_relation_size(c.oid)) AS pg_size FROM pg_class c JOIN pg_am a ON c.relam = a.oid JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname;" > "${ART_DIR}/benchbase_tables.txt"

"${E2E_PYTHON}" - "${OUT_JSON}" "${T0}" "${ART_DIR}" "${BENCHMARK}" "${SCALE}" "${TERMINALS}" "${SECONDS_RUN}" "${TABLE_AM}" "${AM_CHECK}" <<'PY'
import glob, json, os, shutil, sys, time, datetime
out_json, t0, art_dir, bm, scale, terms, secs, table_am, am_check = sys.argv[1:10]
dur = round(time.time() - float(t0), 3)
total_tbl, am_tbl = [int(x) for x in am_check.strip().split("|")]
sum_files = sorted(glob.glob(os.path.join(art_dir, "*.summary.json")))
bb_sum = {}
if sum_files:
    with open(sum_files[-1], "r", encoding="utf-8") as f:
        bb_sum = json.load(f)
    shutil.copy2(sum_files[-1], os.path.join(art_dir, "benchbase_summary.json"))

throughput = round(float(bb_sum.get("Throughput (requests/second)", 0.0) or 0.0), 2)
goodput = round(float(bb_sum.get("Goodput (requests/second)", 0.0) or 0.0), 2)
lat = bb_sum.get("Latency Distribution", {}) or {}
p50_ms = round(float(lat.get("Median Latency (microseconds)", 0) or 0) / 1000.0, 2)
p95_ms = round(float(lat.get("95th Percentile Latency (microseconds)", 0) or 0) / 1000.0, 2)
p99_ms = round(float(lat.get("99th Percentile Latency (microseconds)", 0) or 0) / 1000.0, 2)

errors = []
if total_tbl == 0 or am_tbl != total_tbl:
    errors.append(f"Table AM mismatch: {am_tbl}/{total_tbl} tables use '{table_am}'")
if throughput <= 0:
    errors.append("BenchBase reported 0 throughput")
if goodput <= 0:
    errors.append("BenchBase reported 0 goodput")

metrics = {
    "benchmark": bm,
    "scale": float(scale),
    "terminals": int(terms),
    "duration_sec": int(secs),
    "tables_total": total_tbl,
    "tables_matching_am": am_tbl,
    "throughput_rps": throughput,
    "goodput_rps": goodput,
    "p50_ms": p50_ms,
    "p95_ms": p95_ms,
    "p99_ms": p99_ms,
}
status = "PASS" if not errors else "FAIL"
summary = (
    errors[0] if errors else
    f"BenchBase {bm} (scale={scale}, {secs}s): throughput={throughput} req/s, goodput={goodput} req/s, p95={p95_ms}ms, {am_tbl}/{total_tbl} tables USING {table_am}"
)
print(f"{status}: {summary}")
with open(out_json, "w", encoding="utf-8") as f:
    json.dump({
        "suite_id": "19_benchbase",
        "layer": "Layer 4: OLTP Workloads",
        "status": status,
        "duration_sec": dur,
        "summary": summary,
        "metrics": metrics,
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }, f, indent=2)
sys.exit(0 if status == "PASS" else 1)
PY