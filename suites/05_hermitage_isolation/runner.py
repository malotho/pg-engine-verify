#!/usr/bin/env python3
"""Layer 2 — Martin Kleppmann Hermitage SQL Isolation Anomaly Suite."""

import argparse
import os
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def reset_kv(conn, table_am: str):
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS herm_test")
        cur.execute(f"CREATE TABLE herm_test (id INT PRIMARY KEY, value INT) USING {table_am}")
        cur.execute("INSERT INTO herm_test VALUES (1, 10), (2, 20)")
    conn.commit()


def open_iso_conn(dbname: str, level: str):
    c = h.connect(dbname, autocommit=False)
    with c.cursor() as cur:
        cur.execute("SET lock_timeout = '2000ms'")
        cur.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
    return c


def run_in_thread(fn):
    res = {"done": False, "err": None, "val": None}

    def _wrap():
        try:
            res["val"] = fn()
        except Exception as e:
            res["err"] = e
        finally:
            res["done"] = True

    th = threading.Thread(target=_wrap, daemon=True)
    th.start()
    return th, res


def test_g0_dirty_write(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 11 WHERE id = 1")

        def _t2_upd():
            with t2.cursor() as c2:
                c2.execute("UPDATE herm_test SET value = 12 WHERE id = 1")

        th, res = run_in_thread(_t2_upd)
        time.sleep(0.15)
        blocked_before_commit = not res["done"]
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 21 WHERE id = 2")
        t1.commit()
        th.join(timeout=3.0)
        if res["err"] is not None:
            t2.rollback()
            sqlstate = getattr(res["err"], "sqlstate", "")
            assert sqlstate == "40001", f"Unexpected T2 error under {level}: {res['err']}"
            return "prevented (40001 serialization conflict)"
        with t2.cursor() as c2:
            c2.execute("UPDATE herm_test SET value = 22 WHERE id = 2")
        t2.commit()
        chk = h.connect(dbname)
        with chk.cursor() as cc:
            cc.execute("SELECT id, value FROM herm_test ORDER BY id")
            rows = cc.fetchall()
        chk.close()
        assert blocked_before_commit, f"G0: T2 did not block on locked row under {level}"
        assert rows == [(1, 12), (2, 22)], f"G0 DIRTY WRITE DETECTED under {level}: {rows}"
        return "prevented (blocked cleanly)"
    finally:
        t1.close()
        t2.close()


def test_g1a_aborted_read(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 101 WHERE id = 1")
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            v_during = c2.fetchone()[0]
        t1.rollback()
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            v_after = c2.fetchone()[0]
        t2.commit()
        assert v_during == 10 and v_after == 10, f"G1a ABORTED READ under {level}: during={v_during}, after={v_after}"
        return "prevented"
    finally:
        t1.close()
        t2.close()


def test_g1b_intermediate_read(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 101 WHERE id = 1")
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            v1 = c2.fetchone()[0]
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 102 WHERE id = 1")
        t1.commit()
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            v2 = c2.fetchone()[0]
        t2.commit()
        assert v1 == 10, f"G1b INTERMEDIATE READ under {level}: saw uncommitted 101 ({v1})"
        if level == "READ COMMITTED":
            assert v2 == 102, f"Expected committed 102 in RC, got {v2}"
        else:
            assert v2 == 10, f"Snapshot violated in {level}: got {v2}"
        return "prevented"
    finally:
        t1.close()
        t2.close()


def test_g1c_circular_info_flow(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 11 WHERE id = 1")
        with t2.cursor() as c2:
            c2.execute("UPDATE herm_test SET value = 22 WHERE id = 2")
        with t1.cursor() as c1:
            c1.execute("SELECT value FROM herm_test WHERE id = 2")
            t1_sees_2 = c1.fetchone()[0]
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            t2_sees_1 = c2.fetchone()[0]
        t1.commit()
        try:
            t2.commit()
        except psycopg.Error as exc:
            t2.rollback()
            if level == "SERIALIZABLE" and getattr(exc, "sqlstate", "") == "40001":
                return "prevented (40001)"
            raise
        assert t1_sees_2 == 20 and t2_sees_1 == 10, f"G1c DETECTED under {level}: t1={t1_sees_2}, t2={t2_sees_1}"
        return "prevented"
    finally:
        t1.close()
        t2.close()


def test_p4_lost_update(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("SELECT value FROM herm_test WHERE id = 1")
            assert c1.fetchone()[0] == 10
        with t2.cursor() as c2:
            c2.execute("SELECT value FROM herm_test WHERE id = 1")
            assert c2.fetchone()[0] == 10
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 11 WHERE id = 1")

        def _t2_p4():
            with t2.cursor() as c2:
                c2.execute("UPDATE herm_test SET value = 12 WHERE id = 1")

        th, res = run_in_thread(_t2_p4)
        time.sleep(0.15)
        t1.commit()
        th.join(timeout=3.0)
        if level in ("REPEATABLE READ", "SERIALIZABLE"):
            assert res["err"] is not None and getattr(res["err"], "sqlstate", "") == "40001", (
                f"P4 LOST UPDATE NOT PREVENTED under {level}! err={res['err']}"
            )
            t2.rollback()
            return "prevented (40001)"
        t2.commit()
        return "allowed under READ COMMITTED (per PG spec)"
    finally:
        t1.close()
        t2.close()


def test_g_single_read_skew(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("SELECT value FROM herm_test WHERE id = 1")
            v1 = c1.fetchone()[0]
        with t2.cursor() as c2:
            c2.execute("UPDATE herm_test SET value = 12 WHERE id = 1")
            c2.execute("UPDATE herm_test SET value = 18 WHERE id = 2")
        t2.commit()
        with t1.cursor() as c1:
            c1.execute("SELECT value FROM herm_test WHERE id = 2")
            v2 = c1.fetchone()[0]
        t1.commit()
        if level in ("REPEATABLE READ", "SERIALIZABLE"):
            assert (v1, v2) == (10, 20), f"G-single READ SKEW DETECTED under {level}: saw ({v1}, {v2})"
            return "prevented"
        return f"RC saw ({v1}, {v2}) per PG spec"
    finally:
        t1.close()
        t2.close()


def test_g2_item_write_skew(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("SELECT id, value FROM herm_test WHERE id IN (1, 2) ORDER BY id")
            c1.fetchall()
        with t2.cursor() as c2:
            c2.execute("SELECT id, value FROM herm_test WHERE id IN (1, 2) ORDER BY id")
            c2.fetchall()
        with t1.cursor() as c1:
            c1.execute("UPDATE herm_test SET value = 11 WHERE id = 1")
        with t2.cursor() as c2:
            c2.execute("UPDATE herm_test SET value = 21 WHERE id = 2")
        t1.commit()
        ser_failed = False
        try:
            t2.commit()
        except psycopg.Error as exc:
            t2.rollback()
            if getattr(exc, "sqlstate", "") == "40001":
                ser_failed = True
            else:
                raise
        if level == "SERIALIZABLE":
            assert ser_failed, "G2-item WRITE SKEW NOT PREVENTED under SERIALIZABLE!"
            return "prevented (40001 SSI)"
        return "allowed under snapshot/RC (per PG spec)"
    finally:
        t1.close()
        t2.close()


def test_g2_phantom_cycle(dbname: str, table_am: str, level: str):
    admin = h.connect(dbname)
    reset_kv(admin, table_am)
    admin.close()

    t1 = open_iso_conn(dbname, level)
    t2 = open_iso_conn(dbname, level)
    try:
        with t1.cursor() as c1:
            c1.execute("SELECT * FROM herm_test WHERE value % 3 = 0")
            c1.fetchall()
        with t2.cursor() as c2:
            c2.execute("SELECT * FROM herm_test WHERE value % 3 = 0")
            c2.fetchall()
        with t1.cursor() as c1:
            c1.execute("INSERT INTO herm_test VALUES (3, 30)")
        with t2.cursor() as c2:
            c2.execute("INSERT INTO herm_test VALUES (4, 42)")
        t1.commit()
        ser_failed = False
        try:
            t2.commit()
        except psycopg.Error as exc:
            t2.rollback()
            if getattr(exc, "sqlstate", "") == "40001":
                ser_failed = True
            else:
                raise
        if level == "SERIALIZABLE":
            assert ser_failed, "G2 PHANTOM WRITE SKEW NOT PREVENTED under SERIALIZABLE!"
            return "prevented (40001 SSI)"
        return "allowed under snapshot/RC (per PG spec)"
    finally:
        t1.close()
        t2.close()


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    levels = ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
    cases = [
        ("G0_dirty_write", test_g0_dirty_write),
        ("G1a_aborted_read", test_g1a_aborted_read),
        ("G1b_intermediate_read", test_g1b_intermediate_read),
        ("G1c_circular_info_flow", test_g1c_circular_info_flow),
        ("P4_lost_update", test_p4_lost_update),
        ("G_single_read_skew", test_g_single_read_skew),
        ("G2_item_write_skew", test_g2_item_write_skew),
        ("G2_phantom_cycle", test_g2_phantom_cycle),
    ]

    passed = 0
    failures = []
    matrix = {}

    for lvl in levels:
        matrix[lvl] = {}
        for name, fn in cases:
            try:
                note = fn(args.db, table_am, lvl)
                matrix[lvl][name] = f"OK: {note}"
                passed += 1
                print(f"[PASS] {lvl:16s} | {name:24s} | {note}")
            except Exception as exc:
                msg = f"{lvl} / {name}: {exc}"
                matrix[lvl][name] = f"FAIL: {exc}"
                failures.append(msg)
                print(f"[FAIL] {msg}")

    metrics = {"total_checks": len(levels) * len(cases), "passed": passed, "failed": len(failures), "matrix": matrix}

    if failures:
        h.write_result(
            args.out,
            "05_hermitage_isolation",
            "Layer 2: ACID & Crash Safety",
            "FAIL",
            t0,
            f"{len(failures)}/{len(levels)*len(cases)} Hermitage isolation checks failed: {failures[0]}",
            metrics,
        )
        return 1

    summary = f"All {passed}/{len(levels)*len(cases)} Hermitage anomaly checks matched PostgreSQL isolation guarantees"
    h.write_result(args.out, "05_hermitage_isolation", "Layer 2: ACID & Crash Safety", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
