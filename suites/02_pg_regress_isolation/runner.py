#!/usr/bin/env python3
"""Layer 1 — PostgreSQL Regression & Isolation Suite.

Runs:
1. Standalone PostgreSQL 15–18 SQL/MVCC/DDL regression pack (works locally & remotely).
2. Official compiled `pg_regress` and `pg_isolation_regress` into an isolated temp
   output directory whenever PG_SRC_DIR and PG_BUILD_DIR are provided.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def run_standalone_pg_regression(dbname: str, table_am: str) -> dict:
    checks_passed = 0
    failures = []

    conn = h.connect(dbname, table_am=table_am)

    def check(name: str, fn):
        nonlocal checks_passed
        try:
            fn()
            checks_passed += 1
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            failures.append(f"{name}: {exc}")

    try:
        # 1. MERGE statement (PG 15–18 SQL standard)
        def test_merge():
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE m_target (id INT PRIMARY KEY, val INT, status TEXT)")
                cur.execute("CREATE TABLE m_src (id INT, delta INT, action TEXT)")
                cur.execute("INSERT INTO m_target VALUES (1, 10, 'open'), (2, 20, 'open'), (3, 30, 'closed')")
                cur.execute("INSERT INTO m_src VALUES (1, 5, 'add'), (2, 0, 'del'), (4, 40, 'add')")
                cur.execute(
                    """
                    MERGE INTO m_target t
                    USING m_src s ON t.id = s.id
                    WHEN MATCHED AND s.action = 'del' THEN DELETE
                    WHEN MATCHED THEN UPDATE SET val = t.val + s.delta
                    WHEN NOT MATCHED THEN INSERT (id, val, status) VALUES (s.id, s.delta, 'new')
                    """
                )
                cur.execute("SELECT id, val, status FROM m_target ORDER BY id")
                rows = cur.fetchall()
            conn.commit()
            assert rows == [(1, 15, "open"), (3, 30, "closed"), (4, 40, "new")], f"unexpected MERGE rows: {rows}"

        check("sql_merge", test_merge)

        # 2. Generated stored columns + expression & partial indexes
        def test_generated_and_indexes():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE gen_orders (
                        id INT PRIMARY KEY,
                        qty INT NOT NULL,
                        unit_price NUMERIC(10,2) NOT NULL,
                        total NUMERIC(12,2) GENERATED ALWAYS AS (qty * unit_price) STORED,
                        email TEXT,
                        active BOOLEAN DEFAULT true
                    )
                    """
                )
                cur.execute("CREATE INDEX idx_gen_email_lower ON gen_orders (lower(email))")
                cur.execute("CREATE INDEX idx_gen_active_total ON gen_orders (total) WHERE active")
                cur.execute(
                    """
                    INSERT INTO gen_orders (id, qty, unit_price, email, active) VALUES
                    (1, 3, 12.50, 'Alice@Example.COM', true),
                    (2, 5, 20.00, 'Bob@Example.COM', false),
                    (3, 2, 50.00, 'Carol@Example.COM', true)
                    """
                )
                cur.execute("SELECT id, total FROM gen_orders WHERE lower(email) = 'alice@example.com'")
                r1 = cur.fetchall()
                cur.execute("SELECT id FROM gen_orders WHERE active AND total >= 100")
                r2 = cur.fetchall()
            conn.commit()
            assert len(r1) == 1 and float(r1[0][1]) == 37.50, f"bad generated/expr idx: {r1}"
            assert r2 == [(3,)], f"bad partial idx: {r2}"

        check("generated_cols_expr_partial_idx", test_generated_and_indexes)

        # 3. Nested SAVEPOINT & subtransaction rollback visibility
        def test_savepoints():
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE sp_t (id INT PRIMARY KEY, tag TEXT)")
                cur.execute("INSERT INTO sp_t VALUES (1, 'committed_outer')")
                cur.execute("SAVEPOINT sp1")
                cur.execute("INSERT INTO sp_t VALUES (2, 'rolled_back_sp1')")
                cur.execute("UPDATE sp_t SET tag = 'mutated_sp1' WHERE id = 1")
                cur.execute("SAVEPOINT sp2")
                cur.execute("INSERT INTO sp_t VALUES (3, 'rolled_back_sp2')")
                cur.execute("ROLLBACK TO SAVEPOINT sp2")
                cur.execute("INSERT INTO sp_t VALUES (4, 'kept_before_sp1_rb')")
                cur.execute("ROLLBACK TO SAVEPOINT sp1")
                cur.execute("INSERT INTO sp_t VALUES (5, 'committed_after_sp1')")
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SELECT id, tag FROM sp_t ORDER BY id")
                rows = cur.fetchall()
            conn.commit()
            assert rows == [(1, "committed_outer"), (5, "committed_after_sp1")], f"savepoint leak: {rows}"

        check("nested_savepoints_mvcc", test_savepoints)

        # 4. Bulk COPY + Update/Delete + configured maintenance hook (VACUUM or custom compact) + TRUNCATE
        def test_bulk_copy_maint_truncate():
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE bulk_t (id INT PRIMARY KEY, grp INT, payload TEXT, score DOUBLE PRECISION)")
                with cur.copy("COPY bulk_t (id, grp, payload, score) FROM STDIN") as copy:
                    for i in range(1, 4001):
                        copy.write_row((i, i % 17, f"row-{i}-{'x' * (i % 32)}", (i * 1.25) % 1000.0))
                cur.execute("DELETE FROM bulk_t WHERE id % 5 = 0")
                cur.execute("UPDATE bulk_t SET score = score + 10.0, payload = payload || '-u' WHERE id % 3 = 0")
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*), MIN(id), MAX(id) FROM bulk_t")
                cnt, mn, mx = cur.fetchone()
                assert cnt == 3200 and mn == 1 and mx == 3999, f"bulk counts wrong: {(cnt, mn, mx)}"
            conn.commit()

            h.run_maintenance(dbname, "bulk_t")

            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM bulk_t")
                cnt_after = cur.fetchone()[0]
                assert cnt_after == 3200, f"maintenance changed live row count: {cnt_after}"
                cur.execute("TRUNCATE TABLE bulk_t")
                cur.execute("SELECT COUNT(*) FROM bulk_t")
                assert cur.fetchone()[0] == 0, "TRUNCATE left rows behind"
            conn.commit()

        check("bulk_copy_update_delete_maint_truncate", test_bulk_copy_maint_truncate)

        # 5. Row-level locking: FOR UPDATE / SKIP LOCKED across two sessions
        def test_row_locks_skip_locked():
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE job_q (id INT PRIMARY KEY, state TEXT)")
                cur.execute("INSERT INTO job_q VALUES (1, 'queued'), (2, 'queued'), (3, 'queued')")
            conn.commit()

            c1 = h.connect(dbname, table_am=table_am)
            c2 = h.connect(dbname, table_am=table_am)
            try:
                with c1.cursor() as cur1:
                    cur1.execute("SELECT id FROM job_q WHERE state='queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED")
                    r1 = cur1.fetchone()[0]
                with c2.cursor() as cur2:
                    cur2.execute("SELECT id FROM job_q WHERE state='queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED")
                    r2 = cur2.fetchone()[0]
                c1.commit()
                c2.commit()
                assert r1 == 1 and r2 == 2, f"SKIP LOCKED returned duplicate/wrong rows: r1={r1}, r2={r2}"
            finally:
                c1.close()
                c2.close()

        check("row_locks_skip_locked", test_row_locks_skip_locked)

        # 6. RETURNING + writable CTE (wCTE)
        def test_wcte_returning():
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE src_m (id INT PRIMARY KEY, v INT)")
                cur.execute("CREATE TABLE dst_m (id INT PRIMARY KEY, v INT)")
                cur.execute("INSERT INTO src_m VALUES (1, 100), (2, 200), (3, 300)")
                cur.execute(
                    """
                    WITH moved AS (
                        DELETE FROM src_m WHERE v >= 200 RETURNING id, v
                    )
                    INSERT INTO dst_m SELECT id, v * 2 FROM moved RETURNING id, v
                    """
                )
                ret = sorted(cur.fetchall())
                cur.execute("SELECT id FROM src_m ORDER BY id")
                rem = cur.fetchall()
            conn.commit()
            assert ret == [(2, 400), (3, 600)] and rem == [(1,)], f"wCTE mismatch: ret={ret}, rem={rem}"

        check("writable_cte_returning", test_wcte_returning)
    finally:
        conn.close()

    return {"standalone_passed": checks_passed, "standalone_failures": failures}


def install_extensions_on_db(dbname: str):
    exts = [e.strip() for e in os.environ.get("PG_EXTENSIONS", "").split(",") if e.strip()]
    if not exts:
        return
    c = h.connect(dbname, autocommit=True)
    try:
        with c.cursor() as cur:
            for ext in exts:
                cur.execute(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')
    finally:
        c.close()


def run_official_pg_regress(table_am: str, mode: str) -> dict:
    src_dir = os.environ.get("PG_SRC_DIR", "")
    build_dir = os.environ.get("PG_BUILD_DIR", "")
    pg_regress = os.path.join(build_dir, "src/test/regress/pg_regress") if build_dir else ""
    input_dir = os.path.join(src_dir, "src/test/regress") if src_dir else ""

    if not (pg_regress and os.path.isfile(pg_regress) and os.path.isdir(input_dir)):
        return {"ran": False, "reason": "PG_SRC_DIR / PG_BUILD_DIR not configured"}

    # Core PG regression tests verifying exact SQL/type/expression behavior without
    # brittle heap-only EXPLAIN Seq Scan string assertions (works across any custom TAM).
    quick_tests = [
        "test_setup", "boolean", "char", "name", "varchar", "text",
        "int2", "int4", "int8", "oid", "float4", "float8",
        "bit", "case", "uuid", "date", "time", "timetz",
    ]
    standard_tests = quick_tests + ["money", "expressions", "json", "json_encoding", "interval", "timestamp"]

    tests = quick_tests if mode == "quick" else standard_tests
    out_dir = tempfile.mkdtemp(prefix="pg_engine_verify_regress_")
    regress_db = "e2e_pg_regress_official"
    dlpath = os.path.join(build_dir, "src/test/regress")
    try:
        conn = h.connect("postgres", autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{regress_db}"')
                cur.execute(f'CREATE DATABASE "{regress_db}"')
        finally:
            conn.close()
        install_extensions_on_db(regress_db)

        env = os.environ.copy()
        env["PGOPTIONS"] = f"-c default_table_access_method={table_am}"
        cmd = [
            pg_regress,
            f"--inputdir={input_dir}",
            f"--outputdir={out_dir}",
            f"--dlpath={dlpath}",
            f"--dbname={regress_db}",
            f"--host={os.environ.get('PGHOST', '127.0.0.1')}",
            f"--port={os.environ.get('PGPORT', '5432')}",
            f"--user={os.environ.get('PGUSER', 'postgres')}",
            "--use-existing",
            *tests,
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
        print(proc.stdout)
        if proc.stderr:
            print(proc.stderr)

        passed = sum(1 for line in proc.stdout.splitlines() if line.strip().startswith("ok "))
        failed = sum(1 for line in proc.stdout.splitlines() if line.strip().startswith("not ok "))
        diffs_path = os.path.join(out_dir, "regression.diffs")
        diff_excerpt = ""
        if os.path.isfile(diffs_path):
            run_dir = os.environ.get("RUN_DIR", "")
            if run_dir:
                saved = os.path.join(run_dir, "artifacts", "pg_regress.diffs")
                os.makedirs(os.path.dirname(saved), exist_ok=True)
                shutil.copyfile(diffs_path, saved)
            with open(diffs_path, "r", encoding="utf-8", errors="replace") as df:
                diff_excerpt = df.read(2000)

        return {
            "ran": True,
            "rc": proc.returncode,
            "tests_requested": len(tests),
            "passed": passed,
            "failed": failed,
            "diff_excerpt": diff_excerpt,
        }
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
        try:
            conn = h.connect("postgres", autocommit=True)
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{regress_db}' AND pid <> pg_backend_pid()"
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{regress_db}"')
            conn.close()
        except Exception:
            pass


def run_official_isolationtester(table_am: str) -> dict:
    src_dir = os.environ.get("PG_SRC_DIR", "")
    build_dir = os.environ.get("PG_BUILD_DIR", "")
    iso_regress = os.path.join(build_dir, "src/test/isolation/pg_isolation_regress") if build_dir else ""
    input_dir = os.path.join(src_dir, "src/test/isolation") if src_dir else ""

    if not (iso_regress and os.path.isfile(iso_regress) and os.path.isdir(input_dir)):
        return {"ran": False, "reason": "pg_isolation_regress not configured"}

    specs = ["read-write-unique", "simple-write-skew", "receipt-report", "fk-contention"]
    out_dir = tempfile.mkdtemp(prefix="pg_engine_verify_iso_")
    iso_db = "e2e_pg_isolation_official"
    try:
        conn = h.connect("postgres", autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{iso_db}"')
                cur.execute(f'CREATE DATABASE "{iso_db}"')
        finally:
            conn.close()
        install_extensions_on_db(iso_db)

        env = os.environ.copy()
        env["PGOPTIONS"] = f"-c default_table_access_method={table_am}"
        cmd = [
            iso_regress,
            f"--inputdir={input_dir}",
            f"--outputdir={out_dir}",
            f"--dbname={iso_db}",
            f"--host={os.environ.get('PGHOST', '127.0.0.1')}",
            f"--port={os.environ.get('PGPORT', '5432')}",
            f"--user={os.environ.get('PGUSER', 'postgres')}",
            "--use-existing",
            *specs,
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        print(proc.stdout)
        if proc.stderr:
            print(proc.stderr)
        passed = sum(1 for line in proc.stdout.splitlines() if line.strip().startswith("ok "))
        failed = sum(1 for line in proc.stdout.splitlines() if line.strip().startswith("not ok "))
        return {"ran": True, "rc": proc.returncode, "specs": len(specs), "passed": passed, "failed": failed}
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
        try:
            conn = h.connect("postgres", autocommit=True)
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{iso_db}' AND pid <> pg_backend_pid()"
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{iso_db}"')
            conn.close()
        except Exception:
            pass


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    mode = os.environ.get("PG_REGRESS_MODE", "quick")

    sa = run_standalone_pg_regression(args.db, table_am)
    pgr = run_official_pg_regress(table_am, mode)
    iso = run_official_isolationtester(table_am)

    metrics = {
        "standalone_passed": sa["standalone_passed"],
        "standalone_failed": len(sa["standalone_failures"]),
        "pg_regress_ran": pgr.get("ran", False),
        "pg_regress_passed": pgr.get("passed", 0),
        "pg_regress_failed": pgr.get("failed", 0),
        "isolation_ran": iso.get("ran", False),
        "isolation_passed": iso.get("passed", 0),
        "isolation_failed": iso.get("failed", 0),
    }

    fail_reasons = []
    if sa["standalone_failures"]:
        fail_reasons.extend(sa["standalone_failures"])
    if pgr.get("ran") and pgr.get("rc", 0) != 0:
        fail_reasons.append(f"pg_regress failed {pgr.get('failed')} / {pgr.get('tests_requested')} tests")
        if pgr.get("diff_excerpt"):
            metrics["pg_regress_diff_excerpt"] = pgr["diff_excerpt"]
    if iso.get("ran") and iso.get("rc", 0) != 0:
        fail_reasons.append(f"pg_isolation_regress failed {iso.get('failed')} / {iso.get('specs')} specs")

    if fail_reasons:
        for r in fail_reasons:
            print("FAIL:", r)
        h.write_result(args.out, "02_pg_regress_isolation", "Layer 1: SQL Correctness", "FAIL", t0, "; ".join(fail_reasons[:3]), metrics)
        return 1

    summary = f"Standalone {sa['standalone_passed']}/6 passed"
    if pgr.get("ran"):
        summary += f"; pg_regress {pgr['passed']}/{pgr['tests_requested']} passed"
    if iso.get("ran"):
        summary += f"; isolation {iso['passed']}/{iso['specs']} passed"

    print("PASS:", summary)
    h.write_result(args.out, "02_pg_regress_isolation", "Layer 1: SQL Correctness", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
