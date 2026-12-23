#!/usr/bin/env python3
"""Layer 6 — Production Operations & Chaos Resilience Suite."""

import argparse
import hashlib
import os
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def test_work_mem_spill(dbname: str, table_am: str, ref_am: str, do_diff: bool):
    conn = h.connect(dbname, table_am=table_am)
    try:
        with conn.cursor() as cur:
            pairs = [("spill_t", table_am), ("spill_ref", ref_am)] if do_diff else [("spill_t", table_am)]
            for tbl, am in pairs:
                cur.execute(f"DROP TABLE IF EXISTS {tbl}")
                cur.execute(f"CREATE TABLE {tbl} (id INT, grp INT, payload TEXT) USING {am}")
                cur.execute(
                    f"INSERT INTO {tbl} SELECT g, g % 500, md5(g::text) || repeat('x', 200) FROM generate_series(1, 8000) g"
                )
        conn.commit()

        q = """
            SELECT a.grp, COUNT(*), MIN(a.payload), MAX(b.payload)
            FROM {t} a JOIN {t} b ON a.id = b.id
            GROUP BY a.grp ORDER BY a.grp DESC LIMIT 50
        """
        with conn.cursor() as cur:
            cur.execute("SET LOCAL work_mem = '64kB'")
            cur.execute(q.format(t="spill_t"))
            res_t = cur.fetchall()
        conn.commit()
        assert len(res_t) == 50, f"spill query returned {len(res_t)} rows"

        if do_diff:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL work_mem = '64kB'")
                cur.execute(q.format(t="spill_ref"))
                res_r = cur.fetchall()
            conn.commit()
            assert res_t == res_r, f"work_mem spill mismatch between {table_am} and {ref_am}!"
    finally:
        conn.close()


def test_online_ddl_under_writes(dbname: str, table_am: str):
    conn = h.connect(dbname, table_am=table_am)
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS ddl_live")
        cur.execute(f"CREATE TABLE ddl_live (id INT PRIMARY KEY, v INT NOT NULL, note TEXT) USING {table_am}")
        cur.execute("INSERT INTO ddl_live SELECT g, g * 2, 'init-' || g FROM generate_series(1, 500) g")
    conn.commit()
    conn.close()

    stop = threading.Event()
    writer_errs = []
    committed = [0]
    next_id = [501]
    lock = threading.Lock()

    def live_writer():
        c = h.connect(dbname, autocommit=False)
        try:
            while not stop.is_set():
                with lock:
                    nid = next_id[0]
                    next_id[0] += 1
                try:
                    with c.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '5000ms'")
                        cur.execute("INSERT INTO ddl_live (id, v, note) VALUES (%s, %s, %s)", (nid, nid * 2, f"live-{nid}"))
                        cur.execute("UPDATE ddl_live SET v = v + 1 WHERE id = %s", ((nid % 400) + 1,))
                    c.commit()
                    with lock:
                        committed[0] += 1
                except psycopg.Error as exc:
                    c.rollback()
                    sqlstate = getattr(exc, "sqlstate", "")
                    if sqlstate not in ("55P03", "40001", "40P01"):
                        with lock:
                            writer_errs.append(f"writer SQL error ({sqlstate}): {exc}")
                        break
        finally:
            c.close()

    w1 = threading.Thread(target=live_writer)
    w2 = threading.Thread(target=live_writer)
    w1.start()
    w2.start()

    try:
        ddl_c = h.connect(dbname, autocommit=True)
        try:
            with ddl_c.cursor() as cur:
                cur.execute("CREATE INDEX CONCURRENTLY idx_ddl_live_v ON ddl_live (v)")
                cur.execute("ALTER TABLE ddl_live ADD COLUMN extra TEXT DEFAULT 'added'")
                cur.execute("VACUUM ANALYZE ddl_live")
                h.run_maintenance(dbname, "ddl_live")
                cur.execute("DROP INDEX CONCURRENTLY idx_ddl_live_v")
                cur.execute("ALTER TABLE ddl_live DROP COLUMN extra")
        finally:
            ddl_c.close()
    finally:
        stop.set()
        w1.join(timeout=5.0)
        w2.join(timeout=5.0)

    if writer_errs:
        raise RuntimeError(writer_errs[0])

    chk = h.connect(dbname)
    with chk.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM ddl_live")
        cnt = cur.fetchone()[0]
    chk.close()
    assert cnt == 500 + committed[0], f"Row count drift after online DDL: got {cnt}, expected {500 + committed[0]}"
    return committed[0]


def test_connection_storm(dbname: str, n_workers: int = 80):
    ok_cnt = [0]
    errs = []
    lock = threading.Lock()

    def burst(wid: int):
        try:
            c = h.connect(dbname, autocommit=True)
            with c.cursor() as cur:
                cur.execute("SELECT %s::int * 2", (wid,))
                assert cur.fetchone()[0] == wid * 2
            c.close()
            with lock:
                ok_cnt[0] += 1
        except Exception as exc:
            with lock:
                errs.append(f"storm worker {wid}: {exc}")

    threads = [threading.Thread(target=burst, args=(i,)) for i in range(n_workers)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    if errs or ok_cnt[0] != n_workers:
        raise RuntimeError(f"Connection storm failed ({ok_cnt[0]}/{n_workers} ok): {errs[:2]}")
    return ok_cnt[0]


def test_hostile_edge_cases(dbname: str, table_am: str):
    conn = h.connect(dbname, table_am=table_am)
    try:
        big_txt = ("PG-TOAST-PAYLOAD-" + "0123456789ABCDEF") * 7800
        big_bin = hashlib.sha512(b"pg-toast-seed").digest() * 4096
        with conn.cursor() as cur:
            cur.execute(f"CREATE TABLE toast_t (id INT PRIMARY KEY, big_t TEXT, big_b BYTEA) USING {table_am}")
            cur.execute("INSERT INTO toast_t VALUES (1, %s, %s)", (big_txt, big_bin))
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT big_t, big_b FROM toast_t WHERE id = 1")
            got_t, got_b = cur.fetchone()
        conn.commit()
        assert got_t == big_txt and bytes(got_b) == big_bin, "256KB TOAST/BYTEA corruption!"

        timed_out = False
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '150ms'")
                cur.execute("SELECT pg_sleep(2)")
        except psycopg.Error as exc:
            conn.rollback()
            if getattr(exc, "sqlstate", "") == "57014":
                timed_out = True
            else:
                raise
        assert timed_out, "statement_timeout did not fire 57014 query_canceled"

        with conn.cursor() as cur:
            cur.execute(f"CREATE TABLE dl_t (id INT PRIMARY KEY, v INT) USING {table_am}")
            cur.execute("INSERT INTO dl_t VALUES (1, 10), (2, 20)")
        conn.commit()
    finally:
        conn.close()

    c1 = h.connect(dbname, autocommit=False)
    c2 = h.connect(dbname, autocommit=False)
    dl_detected = [False]
    other_err = []
    b1 = threading.Barrier(2)

    def side(c, first_id, second_id):
        try:
            with c.cursor() as cur:
                cur.execute("UPDATE dl_t SET v = v + 1 WHERE id = %s", (first_id,))
                b1.wait(timeout=3.0)
                cur.execute("UPDATE dl_t SET v = v + 1 WHERE id = %s", (second_id,))
            c.commit()
        except psycopg.Error as exc:
            c.rollback()
            if getattr(exc, "sqlstate", "") == "40P01":
                dl_detected[0] = True
            else:
                other_err.append(str(exc))
        finally:
            c.close()

    t1 = threading.Thread(target=side, args=(c1, 1, 2))
    t2 = threading.Thread(target=side, args=(c2, 2, 1))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not other_err, f"Unexpected deadlock test error: {other_err}"
    assert dl_detected[0], "Deadlock detector did not trigger 40P01"


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()
    results = {}
    failures = []

    for name, fn in [
        ("work_mem_64kb_spill", lambda: (test_work_mem_spill(args.db, table_am, ref_am, do_diff), "PASS")[1]),
        ("online_ddl_under_writes", lambda: f"PASS ({test_online_ddl_under_writes(args.db, table_am)} live commits)"),
        ("connection_storm_80", lambda: f"PASS ({test_connection_storm(args.db, 80)}/80)"),
        ("toast_timeout_deadlock", lambda: (test_hostile_edge_cases(args.db, table_am), "PASS")[1]),
    ]:
        try:
            results[name] = fn()
            print(f"[PASS] {name}: {results[name]}")
        except Exception as exc:
            results[name] = f"FAIL: {exc}"
            failures.append(f"{name}: {exc}")
            print(f"[FAIL] {name}: {exc}")

    if failures:
        h.write_result(args.out, "17_ops_chaos", "Layer 6: Ops, Chaos & Soak", "FAIL", t0, failures[0], results)
        return 1

    summary = "All 4 chaos checks passed: work_mem spill, live online DDL, 80-client storm, 256KB TOAST/timeout/deadlock"
    h.write_result(args.out, "17_ops_chaos", "Layer 6: Ops, Chaos & Soak", "PASS", t0, summary, results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
