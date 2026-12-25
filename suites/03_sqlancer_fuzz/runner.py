#!/usr/bin/env python3
"""Layer 1 — SQLancer-Style Logic Bug Fuzzer (TLP + NoREC + Cross-AM / GUC Differential).

Catches silent wrong-result bugs in predicates, codecs, custom scans, indexes,
aggregates, NULL 3VL handling, updates, deletes, and storage maintenance.
"""

import argparse
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional

from psycopg import sql

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def make_random_predicate(rng: random.Random, depth: int = 0) -> str:
    txt_lits = ["'alpha'", "'beta'", "'a%'", "'%e%'", "''"]
    atoms = [
        f"c_int {rng.choice(['=', '<>', '<', '<=', '>', '>='])} {rng.choice([-50, 0, 1, 7, 42, 100, 500])}",
        f"c_big {rng.choice(['=', '<', '>'])} {rng.choice([-1000, 0, 500, 10000])}",
        f"c_flt {rng.choice(['<', '<=', '>', '>='])} {rng.choice([-10.5, 0.0, 25.5, 99.9])}",
        f"c_num {rng.choice(['=', '<', '>'])} {rng.choice(['0.00', '10.50', '50.00'])}::numeric",
        f"c_txt {rng.choice(['=', '<>', 'LIKE', 'ILIKE'])} {rng.choice(txt_lits)}",
        f"c_bool IS {rng.choice(['TRUE', 'FALSE', 'UNKNOWN', 'NOT TRUE', 'NOT FALSE'])}",
        f"{rng.choice(['c_int', 'c_big', 'c_txt', 'c_flt', 'c_date'])} IS {rng.choice(['NULL', 'NOT NULL'])}",
        f"c_int BETWEEN {rng.choice([-20, 0, 10])} AND {rng.choice([15, 80, 200])}",
        f"c_int IN ({', '.join(str(rng.choice([-10, 0, 5, 10, 42, 99])) for _ in range(3))})",
        f"c_date {rng.choice(['<', '>=', '='])} DATE '{rng.choice(['2024-01-15', '2025-06-01', '2026-03-10'])}'",
        "c_int = c_big",
        "COALESCE(c_int, -1) > 10",
        "length(c_txt) > 3",
    ]
    if depth >= 2 or rng.random() < 0.45:
        return rng.choice(atoms)
    op = rng.choice(["AND", "OR", "NOT"])
    if op == "NOT":
        return f"(NOT ({make_random_predicate(rng, depth + 1)}))"
    return f"(({make_random_predicate(rng, depth + 1)}) {op} ({make_random_predicate(rng, depth + 1)}))"


def setup_twin_tables(conn, dbname: str, table_am: str, ref_am: str, do_diff: bool, rng: random.Random):
    ddl = """
    CREATE TABLE {name} (
        id INT PRIMARY KEY,
        c_int INT,
        c_big BIGINT,
        c_flt DOUBLE PRECISION,
        c_num NUMERIC(12, 2),
        c_txt TEXT,
        c_bool BOOLEAN,
        c_date DATE
    ) USING {am}
    """
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS fuzz_target, fuzz_ref")
        cur.execute(ddl.format(name="fuzz_target", am=table_am))
        cur.execute("CREATE INDEX idx_ft_int ON fuzz_target (c_int)")
        cur.execute("CREATE INDEX idx_ft_txt ON fuzz_target (c_txt)")
        if do_diff:
            cur.execute(ddl.format(name="fuzz_ref", am=ref_am))
            cur.execute("CREATE INDEX idx_fr_int ON fuzz_ref (c_int)")
            cur.execute("CREATE INDEX idx_fr_txt ON fuzz_ref (c_txt)")

        words = ["alpha", "beta", "gamma", "delta", "epsilon", "ALPHA", "", "engine_test", "hello world", None]
        dates = ["2024-01-01", "2024-01-15", "2025-06-01", "2026-03-10", "2026-12-23", None]
        rows = []
        for i in range(1, 2001):
            c_int = None if rng.random() < 0.12 else rng.choice([-50, -10, 0, 1, 5, 7, 10, 42, 99, 100, 500, rng.randint(-100, 600)])
            c_big = None if rng.random() < 0.12 else rng.choice([-1000, 0, 10, 42, 500, 10000, rng.randint(-2000, 12000)])
            c_flt = None if rng.random() < 0.12 else round(rng.uniform(-50.0, 150.0), 3)
            c_num = None if rng.random() < 0.12 else f"{rng.choice([0.0, 10.5, 50.0, round(rng.uniform(-100, 200), 2)]):.2f}"
            c_txt = rng.choice(words)
            c_bool = rng.choice([True, False, None])
            c_date = rng.choice(dates)
            rows.append((i, c_int, c_big, c_flt, c_num, c_txt, c_bool, c_date))

        for tbl in (["fuzz_target", "fuzz_ref"] if do_diff else ["fuzz_target"]):
            with cur.copy(f"COPY {tbl} (id, c_int, c_big, c_flt, c_num, c_txt, c_bool, c_date) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
            cur.execute(f"DELETE FROM {tbl} WHERE id % 13 = 0")
            cur.execute(f"UPDATE {tbl} SET c_int = COALESCE(c_int, 0) + 7, c_txt = COALESCE(c_txt, 'patched') WHERE id % 11 = 0")
            cur.execute(f"UPDATE {tbl} SET c_bool = NULL WHERE id % 29 = 0")
            cur.execute(f"ANALYZE {tbl}")
    conn.commit()

    # Run configured maintenance (VACUUM or custom compaction) outside a transaction block
    h.run_maintenance(dbname, "fuzz_target")


def build_role_ddl(
    role_name: str,
    role_pw: str,
    table_am: str,
    role_exists: bool,
    is_superuser: bool,
) -> List[sql.Composable]:
    """Build SQL-injection-safe role DDL without $1 bind placeholders (forbidden in PG utility DDL)."""
    verb = sql.SQL("ALTER ROLE") if role_exists else sql.SQL("CREATE ROLE")
    priv = sql.SQL("SUPERUSER") if is_superuser else sql.SQL("CREATEDB")
    return [
        sql.SQL("{} {} LOGIN {} PASSWORD {}").format(
            verb,
            sql.Identifier(role_name),
            priv,
            sql.Literal(role_pw),
        ),
        sql.SQL("ALTER ROLE {} SET default_table_access_method = {}").format(
            sql.Identifier(role_name),
            sql.Literal(table_am),
        ),
    ]


def write_pgjdbc_driverconfig(work_dir: str, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Write org/postgresql/driverconfig.properties so unmodified sqlancer.jar negotiates TLS + SNI."""
    src_env = os.environ if env is None else env
    sslmode = src_env.get("PGSSLMODE", "").strip()
    if not sslmode or sslmode.lower() == "disable":
        return None

    def _esc(val: str) -> str:
        return val.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")

    cfg_dir = os.path.join(work_dir, "org", "postgresql")
    os.makedirs(cfg_dir, exist_ok=True)
    cfg_path = os.path.join(cfg_dir, "driverconfig.properties")
    lines = [f"sslmode={_esc(sslmode)}\n"]
    sslrootcert = src_env.get("PGSSLROOTCERT", "").strip()
    if sslrootcert:
        lines.append(f"sslrootcert={_esc(sslrootcert)}\n")
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return cfg_path


def build_sqlancer_java_cmd(
    java_bin: str,
    effective_cp: str,
    hosts_file: Optional[str],
    threads: int,
    timeout_sec: int,
    role_name: str,
    role_pw: str,
    host: str,
    port: str,
    oracle: str,
) -> List[str]:
    cmd = [java_bin, "-Xmx2g"]
    if hosts_file:
        cmd.append(f"-Djdk.net.hosts.file={hosts_file}")
    cmd.extend([
        "-cp", effective_cp,
        "sqlancer.Main",
        "--num-threads", str(threads),
        "--timeout-seconds", str(timeout_sec),
        "--num-tries", str(max(1, threads)),
        "--num-queries", "5000",
        "--log-execution-time", "false",
        "--username", role_name,
        "--password", role_pw,
        "--host", host,
        "--port", port,
        "postgres",
        "--oracle", oracle,
        "--test-collations", "false",
    ])
    return cmd


def _install_extensions_and_verify_am(dbname: str, exts: List[str], table_am: str) -> None:
    conn = h.connect(dbname, autocommit=True, table_am="")
    try:
        with conn.cursor() as cur:
            for ext in exts:
                cur.execute(sql.SQL("CREATE EXTENSION IF NOT EXISTS {}").format(sql.Identifier(ext)))
            if table_am:
                cur.execute("SELECT 1 FROM pg_am WHERE amname = %s", (table_am,))
                if cur.fetchone() is None:
                    raise RuntimeError(f"Table access method {table_am!r} is missing in pg_am of database {dbname!r}")
    finally:
        conn.close()


def run_upstream_java_sqlancer(
    java_bin: str,
    sqlancer_jar: str,
    oracle: str,
    threads: int,
    timeout_sec: int,
    table_am: str,
    artifact_log: str,
    install_template0: bool,
) -> dict:
    if not (java_bin and os.path.isfile(java_bin) and sqlancer_jar and os.path.isfile(sqlancer_jar)):
        return {"ran": False, "reason": "Java or sqlancer.jar not configured"}

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(sqlancer_jar)), "lib")
    classpath = f"{sqlancer_jar}:{lib_dir}/*" if os.path.isdir(lib_dir) else sqlancer_jar
    host = os.environ.get("PGHOST_TCP") or os.environ.get("PGHOST", "127.0.0.1")
    if host.startswith("/"):
        host = "127.0.0.1"
    port = str(os.environ.get("PGPORT", "5432"))
    pw = os.environ.get("PGPASSWORD", "")
    exts = [e.strip() for e in os.environ.get("PG_EXTENSIONS", "").split(",") if e.strip()]

    # Prepare dedicated sqlancer role defaulting to TABLE_AM + entry database 'test'
    admin = h.connect("postgres", autocommit=True, table_am="")
    role_name = "sqlancer"
    role_pw = pw or "sqlancer"
    do_template0 = bool(exts) and (install_template0 or os.environ.get("SQLANCER_SKIP_TEMPLATE0", "0") != "1")
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            srow = cur.fetchone()
            is_super = bool(srow and srow[0])

            if exts:
                _install_extensions_and_verify_am("template1", exts, table_am)
                if do_template0 and is_super:
                    cur.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = 'template0' AND pid <> pg_backend_pid()"
                    )
                    cur.execute("UPDATE pg_database SET datallowconn = true WHERE datname = 'template0'")
                    try:
                        _install_extensions_and_verify_am("template0", exts, table_am)
                    finally:
                        cur.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = 'template0' AND pid <> pg_backend_pid()"
                        )
                        cur.execute("UPDATE pg_database SET datallowconn = false WHERE datname = 'template0'")

            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
            role_exists = cur.fetchone() is not None
            for ddl_stmt in build_role_ddl(
                role_name=role_name,
                role_pw=role_pw,
                table_am=table_am,
                role_exists=role_exists,
                is_superuser=is_super,
            ):
                cur.execute(ddl_stmt)

            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'test'")
            if not cur.fetchone():
                cur.execute(sql.SQL("CREATE DATABASE test OWNER {}").format(sql.Identifier(role_name)))
            elif is_super:
                cur.execute(sql.SQL("ALTER DATABASE test OWNER TO {}").format(sql.Identifier(role_name)))

        _install_extensions_and_verify_am("test", exts, table_am)
    finally:
        admin.close()

    os.makedirs(os.path.dirname(os.path.abspath(artifact_log)), exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="pg_verify_sqlancer_")
    hosts_file = h.write_jdk_hosts_file(os.path.join(work_dir, "jdk_sni.hosts"))
    driver_cfg = write_pgjdbc_driverconfig(work_dir)
    effective_cp = f"{work_dir}:{classpath}" if driver_cfg else classpath

    cmd = build_sqlancer_java_cmd(
        java_bin=java_bin,
        effective_cp=effective_cp,
        hosts_file=hosts_file,
        threads=threads,
        timeout_sec=timeout_sec,
        role_name=role_name,
        role_pw=role_pw,
        host=host,
        port=port,
        oracle=oracle,
    )

    print(f"[SQLancer-Java] oracle={oracle} threads={threads} timeout={timeout_sec}s default_am={table_am}")
    try:
        proc = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, timeout=timeout_sec + 90)
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        with open(artifact_log, "w", encoding="utf-8") as f:
            f.write(combined + "\n")
        q_counts = [int(x) for x in re.findall(r"Executed\s+(\d+)\s+queries", combined)]
        queries_exec = max(q_counts) if q_counts else 0
        rc = proc.returncode
        tail = "\n".join(combined.splitlines()[-15:])
        print(tail)
        return {
            "ran": True,
            "rc": rc,
            "oracle": oracle,
            "queries_executed": queries_exec,
            "artifact_log": artifact_log,
            "error_excerpt": "" if rc == 0 else tail[-400:],
        }
    except subprocess.TimeoutExpired as exc:
        with open(artifact_log, "w", encoding="utf-8") as f:
            f.write((exc.stdout or "") + "\n" + (exc.stderr or "") + "\n[TIMEOUT]\n")
        return {"ran": True, "rc": 124, "oracle": oracle, "queries_executed": 0, "artifact_log": artifact_log, "error_excerpt": "SQLancer timed out"}
    finally:
        # Clean up temporary databaseN databases created by SQLancer
        try:
            adm = h.connect("postgres", autocommit=True, table_am="")
            with adm.cursor() as cur:
                cur.execute("SELECT datname FROM pg_database WHERE datname ~ '^database[0-9]+$'")
                dbs = [r[0] for r in cur.fetchall()]
                for d in dbs:
                    cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (d,))
                    cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(d)))
            adm.close()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--iterations", type=int, default=60)
    ap.add_argument("--seed", type=int, default=20261223)
    ap.add_argument("--java", action="store_true")
    ap.add_argument("--java-bin", default="")
    ap.add_argument("--sqlancer-jar", default="")
    ap.add_argument("--oracle", default="QUERY_PARTITIONING")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--timeout-seconds", type=int, default=60)
    ap.add_argument("--artifact-log", default="")
    ap.add_argument("--install-template0", action="store_true")
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()
    alt_guc = h.get_alt_guc()
    rng = random.Random(args.seed)

    conn = h.connect(args.db, table_am=table_am)
    failures = []
    tlp_checks = 0
    norec_checks = 0
    diff_checks = 0
    alt_guc_checks = 0

    try:
        setup_twin_tables(conn, args.db, table_am, ref_am, do_diff, rng)

        with conn.cursor() as cur:
            cur.execute("SELECT id FROM fuzz_target ORDER BY id")
            all_ids = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*), COALESCE(SUM(c_int), 0), MIN(c_int), MAX(c_int) FROM fuzz_target")
            base_agg = cur.fetchone()

        agg_sql = (
            "SELECT COUNT(*), COALESCE(SUM(c_int), 0), COALESCE(SUM(c_big), 0), "
            "MIN(c_txt), MAX(c_txt), MIN(c_date), MAX(c_date) "
            "FROM {tbl} WHERE ({pred})"
        )

        for it in range(args.iterations):
            pred = make_random_predicate(rng)

            # 1. TLP WHERE Oracle: P U (NOT P) U (P IS NULL) == ALL ROWS
            with conn.cursor() as cur:
                cur.execute(f"SELECT id FROM fuzz_target WHERE ({pred})")
                r_true = [r[0] for r in cur.fetchall()]
                cur.execute(f"SELECT id FROM fuzz_target WHERE NOT ({pred})")
                r_false = [r[0] for r in cur.fetchall()]
                cur.execute(f"SELECT id FROM fuzz_target WHERE ({pred}) IS NULL")
                r_null = [r[0] for r in cur.fetchall()]
            tlp_checks += 1

            combined = sorted(r_true + r_false + r_null)
            if combined != all_ids:
                failures.append(
                    f"TLP mismatch iter {it} pred=({pred}): len(all)={len(all_ids)} vs "
                    f"true={len(r_true)}+false={len(r_false)}+null={len(r_null)}={len(combined)}"
                )
                break

            # 2. NoREC Oracle: optimized WHERE COUNT(*) == unoptimized CASE SUM
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM fuzz_target WHERE ({pred})")
                opt_cnt = cur.fetchone()[0]
                cur.execute(f"SELECT COALESCE(SUM(CASE WHEN ({pred}) THEN 1 ELSE 0 END), 0) FROM fuzz_target")
                unopt_cnt = cur.fetchone()[0]
            norec_checks += 1
            if opt_cnt != unopt_cnt:
                failures.append(f"NoREC mismatch iter {it} pred=({pred}): opt={opt_cnt} vs unopt={unopt_cnt}")
                break

            # 3. Cross-AM Differential Oracle (target AM vs reference AM)
            target_res = None
            if do_diff or alt_guc:
                with conn.cursor() as cur:
                    cur.execute(agg_sql.format(tbl="fuzz_target", pred=pred))
                    target_res = cur.fetchone()
                conn.commit()

            if do_diff:
                with conn.cursor() as cur:
                    cur.execute(agg_sql.format(tbl="fuzz_ref", pred=pred))
                    ref_res = cur.fetchone()
                conn.commit()
                diff_checks += 1
                if target_res != ref_res:
                    failures.append(
                        f"{table_am}-vs-{ref_am} mismatch iter {it} pred=({pred}): {table_am}={target_res!r} {ref_am}={ref_res!r}"
                    )
                    break

                if it % 5 == 0:
                    gb_sql = (
                        "SELECT c_bool, COUNT(*), COALESCE(SUM(c_int), 0) "
                        "FROM {tbl} WHERE ({pred}) GROUP BY c_bool ORDER BY c_bool NULLS FIRST"
                    )
                    with conn.cursor() as cur:
                        cur.execute(gb_sql.format(tbl="fuzz_target", pred=pred))
                        rn = cur.fetchall()
                        cur.execute(gb_sql.format(tbl="fuzz_ref", pred=pred))
                        rh = cur.fetchall()
                    conn.commit()
                    diff_checks += 1
                    if rn != rh:
                        failures.append(f"GROUP BY differential mismatch iter {it} pred=({pred}): {rn!r} vs {rh!r}")
                        break

            # 4. Optional alternative-GUC Differential Oracle (e.g. custom scan or index scan toggle)
            if alt_guc:
                gk, gv = alt_guc
                with conn.cursor() as cur:
                    cur.execute(f"SET LOCAL {gk} = '{gv}'")
                    cur.execute(agg_sql.format(tbl="fuzz_target", pred=pred))
                    alt_res = cur.fetchone()
                conn.commit()
                alt_guc_checks += 1
                if alt_res != target_res:
                    failures.append(
                        f"alt-GUC ({gk}={gv}) mismatch iter {it} pred=({pred}): alt={alt_res!r} default={target_res!r}"
                    )
                    break

        conn.commit()

        java_res = {"ran": False}
        if args.java and not failures:
            art_log = args.artifact_log or os.path.join(os.path.dirname(os.path.abspath(args.out)), "sqlancer_java.log")
            java_res = run_upstream_java_sqlancer(
                args.java_bin,
                args.sqlancer_jar,
                args.oracle,
                args.threads,
                args.timeout_seconds,
                table_am,
                art_log,
                args.install_template0,
            )
            if not java_res.get("ran"):
                failures.append(f"SQLancer-Java explicitly requested but did not run: {java_res.get('reason', 'unknown')}")
            elif java_res.get("rc", 0) != 0:
                failures.append(f"SQLancer-Java ({args.oracle}) exited {java_res['rc']}: {java_res.get('error_excerpt', '')[:200]}")
            elif java_res.get("queries_executed", 0) <= 0:
                failures.append(f"SQLancer-Java ({args.oracle}) executed 0 queries (check {art_log})")

        metrics = {
            "iterations": args.iterations,
            "tlp_checks": tlp_checks,
            "norec_checks": norec_checks,
            "diff_am_checks": diff_checks,
            "alt_guc_checks": alt_guc_checks,
            "base_rows": len(all_ids),
            "base_agg_sum": int(base_agg[1]),
            "java_sqlancer_ran": bool(java_res.get("ran", False)),
            "java_sqlancer_oracle": java_res.get("oracle", ""),
            "java_sqlancer_queries": java_res.get("queries_executed", 0),
            "java_sqlancer_rc": java_res.get("rc", 0),
            "failures": len(failures),
        }

        if failures:
            for f in failures:
                print("FAIL:", f)
            h.write_result(args.out, "03_sqlancer_fuzz", "Layer 1: SQL Correctness", "FAIL", t0, failures[0], metrics)
            return 1

        extras = []
        if diff_checks:
            extras.append(f"{diff_checks} {table_am}-vs-{ref_am}")
        if alt_guc_checks:
            extras.append(f"{alt_guc_checks} alt-GUC")
        if java_res.get("ran"):
            extras.append(f"Java SQLancer {java_res['queries_executed']}q ({args.oracle})")
        extra_str = (" + " + " + ".join(extras)) if extras else ""
        summary = f"0 logic bugs across {tlp_checks} TLP + {norec_checks} NoREC{extra_str} checks"
        print("PASS:", summary)
        h.write_result(args.out, "03_sqlancer_fuzz", "Layer 1: SQL Correctness", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
