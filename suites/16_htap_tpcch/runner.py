#!/usr/bin/env python3
"""Layer 5 — Live HTAP (TPC-CH Style) Mixed Transactional + Analytical Concurrency Suite."""

import argparse
import os
import random
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def setup_htap(conn, table_am: str):
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE htap_orders (
                order_id BIGINT PRIMARY KEY,
                region TEXT NOT NULL,
                total_cents BIGINT NOT NULL,
                created_at TIMESTAMP DEFAULT clock_timestamp()
            ) USING {table_am};
            CREATE TABLE htap_lines (
                order_id BIGINT NOT NULL,
                line_no INT NOT NULL,
                sku_id INT NOT NULL,
                amount_cents BIGINT NOT NULL,
                PRIMARY KEY (order_id, line_no)
            ) USING {table_am};
            CREATE INDEX idx_htap_lines_sku ON htap_lines (sku_id);
            """
        )
        regions = ["ZA", "EU", "US", "APAC"]
        for oid in range(1, 1001):
            a1, a2, a3 = 100 + (oid % 50), 200 + (oid % 70), 300 + (oid % 90)
            cur.execute("INSERT INTO htap_orders VALUES (%s, %s, %s)", (oid, regions[oid % 4], a1 + a2 + a3))
            cur.execute(
                "INSERT INTO htap_lines VALUES (%s, 1, %s, %s), (%s, 2, %s, %s), (%s, 3, %s, %s)",
                (oid, oid % 100, a1, oid, (oid + 1) % 100, a2, oid, (oid + 2) % 100, a3),
            )
        cur.execute("ANALYZE")
    conn.commit()


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--duration", type=int, default=10)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    conn = h.connect(args.db, table_am=table_am)
    setup_htap(conn, table_am)
    conn.close()

    stop_at = time.time() + args.duration
    lock = threading.Lock()
    next_oid = [1001]
    stats = {"oltp_tx": 0, "olap_queries": 0, "maint_cycles": 0, "retries": 0}
    oltp_lat = []
    olap_lat = []
    failures = []

    def oltp_writer(wid: int):
        rng = random.Random(300 + wid)
        regions = ["ZA", "EU", "US", "APAC"]
        c = h.connect(args.db, autocommit=False)
        try:
            while time.time() < stop_at:
                with lock:
                    oid = next_oid[0]
                    next_oid[0] += 1
                a1, a2, a3 = rng.randint(50, 500), rng.randint(50, 500), rng.randint(50, 500)
                ts = time.perf_counter()
                try:
                    with c.cursor() as cur:
                        cur.execute("INSERT INTO htap_orders VALUES (%s, %s, %s)", (oid, rng.choice(regions), a1 + a2 + a3))
                        cur.execute(
                            "INSERT INTO htap_lines VALUES (%s, 1, %s, %s), (%s, 2, %s, %s), (%s, 3, %s, %s)",
                            (oid, rng.randint(1, 200), a1, oid, rng.randint(1, 200), a2, oid, rng.randint(1, 200), a3),
                        )
                        if oid % 5 == 0:
                            upd_oid = rng.randint(1, 1000)
                            cur.execute("SELECT order_id FROM htap_orders WHERE order_id = %s FOR UPDATE", (upd_oid,))
                            cur.execute("UPDATE htap_orders SET total_cents = total_cents + 10 WHERE order_id = %s", (upd_oid,))
                            cur.execute("UPDATE htap_lines SET amount_cents = amount_cents + 10 WHERE order_id = %s AND line_no = 1", (upd_oid,))
                    c.commit()
                    with lock:
                        stats["oltp_tx"] += 1
                        oltp_lat.append((time.perf_counter() - ts) * 1000.0)
                except psycopg.Error as exc:
                    c.rollback()
                    if getattr(exc, "sqlstate", "") in ("40001", "40P01"):
                        with lock:
                            stats["retries"] += 1
                    else:
                        with lock:
                            failures.append(f"OLTP writer {wid} error: {exc}")
                        break
        finally:
            c.close()

    def olap_reader(rid: int):
        c = h.connect(args.db, autocommit=False)
        try:
            while time.time() < stop_at:
                ts = time.perf_counter()
                try:
                    with c.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        cur.execute("SELECT COUNT(*), SUM(total_cents) FROM htap_orders")
                        o_cnt, o_sum = cur.fetchone()
                        cur.execute(
                            """
                            SELECT o.region, COUNT(DISTINCT o.order_id), SUM(l.amount_cents)
                            FROM htap_orders o JOIN htap_lines l ON o.order_id = l.order_id
                            GROUP BY o.region
                            """
                        )
                        by_reg = cur.fetchall()
                    c.commit()
                    l_cnt = sum(r[1] for r in by_reg)
                    l_sum = sum(r[2] for r in by_reg)
                    if o_cnt != l_cnt or o_sum != l_sum:
                        with lock:
                            failures.append(
                                f"HTAP SNAPSHOT TORN READ (reader {rid}): orders=({o_cnt},{o_sum}) vs lines=({l_cnt},{l_sum})"
                            )
                        break
                    with lock:
                        stats["olap_queries"] += 1
                        olap_lat.append((time.perf_counter() - ts) * 1000.0)
                except psycopg.Error as exc:
                    c.rollback()
                    with lock:
                        failures.append(f"OLAP reader {rid} error: {exc}")
                    break
        finally:
            c.close()

    def maintenance_worker():
        while time.time() < stop_at:
            time.sleep(2.5)
            if time.time() >= stop_at:
                break
            try:
                h.run_maintenance(args.db, "htap_orders")
                h.run_maintenance(args.db, "htap_lines")
                with lock:
                    stats["maint_cycles"] += 1
            except Exception as exc:
                with lock:
                    failures.append(f"HTAP maintenance error: {exc}")
                break

    t_run = time.time()
    threads = (
        [threading.Thread(target=oltp_writer, args=(i,)) for i in range(3)]
        + [threading.Thread(target=olap_reader, args=(i,)) for i in range(2)]
        + [threading.Thread(target=maintenance_worker)]
    )
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    dur = max(0.001, time.time() - t_run)

    chk = h.connect(args.db)
    with chk.cursor() as cur:
        cur.execute("SELECT SUM(total_cents) FROM htap_orders")
        s1 = cur.fetchone()[0]
        cur.execute("SELECT SUM(amount_cents) FROM htap_lines")
        s2 = cur.fetchone()[0]
    chk.close()
    if s1 != s2:
        failures.append(f"FINAL HTAP DRIFT: sum(orders)={s1} != sum(lines)={s2}")

    oltp_tps = round(stats["oltp_tx"] / dur, 1)
    olap_qps = round(stats["olap_queries"] / dur, 1)
    oltp_st = h.latency_stats_ms(oltp_lat)
    olap_st = h.latency_stats_ms(olap_lat)

    metrics = {
        "oltp_tx": stats["oltp_tx"],
        "oltp_tps": oltp_tps,
        "oltp_p95_ms": oltp_st["p95_ms"],
        "olap_queries": stats["olap_queries"],
        "olap_qps": olap_qps,
        "olap_p95_ms": olap_st["p95_ms"],
        "live_maintenance_cycles": stats["maint_cycles"],
        "failures": len(failures),
    }

    if failures or stats["oltp_tx"] == 0 or stats["olap_queries"] == 0:
        for f in failures:
            print("FAIL:", f)
        h.write_result(args.out, "16_htap_tpcch", "Layer 5: OLAP & HTAP", "FAIL", t0, failures[0] if failures else "0 ops", metrics)
        return 1

    summary = f"0 torn snapshots under live HTAP | OLTP={oltp_tps} TPS (p95={oltp_st['p95_ms']}ms) + OLAP={olap_qps} QPS (p95={olap_st['p95_ms']}ms) + {stats['maint_cycles']} live maint cycles"
    print("PASS:", summary)
    h.write_result(args.out, "16_htap_tpcch", "Layer 5: OLAP & HTAP", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
