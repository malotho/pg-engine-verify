#!/usr/bin/env python3
"""Layer 4 — Zipfian YCSB Workloads A–F + Sysbench-Style OLTP Diagnostics.

Exercises hot-key Zipfian contention, read-heavy/write-heavy/range/read-modify-write
patterns, plus sysbench-style point select, index update, non-index update, and range
sum across concurrency levels.
"""

import argparse
import bisect
import os
import random
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


class ZipfSampler:
    def __init__(self, n: int, theta: float = 0.99):
        # Compact CDF table for fast Zipfian hot-key sampling
        self.n = n
        weights = [1.0 / ((i + 1) ** theta) for i in range(n)]
        total = sum(weights)
        self.cdf = []
        acc = 0.0
        for w in weights:
            acc += w / total
            self.cdf.append(acc)

    def sample(self, rng: random.Random) -> int:
        return bisect.bisect_left(self.cdf, rng.random()) + 1


def load_table(conn, n_rows: int):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE usertable (
                ycsb_key INT PRIMARY KEY,
                k_idx INT NOT NULL,
                c_val TEXT NOT NULL,
                pad TEXT NOT NULL
            );
            CREATE INDEX idx_ut_k ON usertable (k_idx);
            """
        )
        with cur.copy("COPY usertable FROM STDIN") as cp:
            for i in range(1, n_rows + 1):
                cp.write_row((i, (i * 7919) % n_rows, f"val-{i:08d}-{'a'*40}", f"pad-{i:08d}-{'p'*30}"))
        cur.execute("ANALYZE usertable")
    conn.commit()


def run_ycsb_workload(dbname: str, name: str, zipf: ZipfSampler, n_rows: int, ops: int, clients: int) -> dict:
    # Workload definitions: (read_pct, update_pct, insert_pct, scan_pct, rmw_pct)
    mix = {
        "A_50R_50U": (0.50, 0.50, 0.0, 0.0, 0.0),
        "B_95R_5U":  (0.95, 0.05, 0.0, 0.0, 0.0),
        "C_100R":    (1.00, 0.00, 0.0, 0.0, 0.0),
        "E_95SCAN":  (0.00, 0.00, 0.05, 0.95, 0.0),
        "F_RMW":     (0.50, 0.00, 0.0, 0.0, 0.50),
    }[name]

    per_c = max(20, ops // clients)
    lat = []
    errors = []
    next_ins = [n_rows + 1000 * (list(["A_50R_50U", "B_95R_5U", "C_100R", "E_95SCAN", "F_RMW"]).index(name) + 1)]
    lock = threading.Lock()

    def worker(wid: int):
        rng = random.Random(hash((name, wid)) & 0xFFFFFFFF)
        c = h.connect(dbname, autocommit=False)
        try:
            for _ in range(per_c):
                r = rng.random()
                t1 = time.perf_counter()
                try:
                    with c.cursor() as cur:
                        k = zipf.sample(rng)
                        if r < mix[0]:
                            cur.execute("SELECT c_val, pad FROM usertable WHERE ycsb_key = %s", (k,))
                            cur.fetchone()
                        elif r < mix[0] + mix[1]:
                            cur.execute("UPDATE usertable SET c_val = %s WHERE ycsb_key = %s", (f"upd-{k}-{rng.randint(1,9999)}", k))
                        elif r < mix[0] + mix[1] + mix[2]:
                            with lock:
                                next_ins[0] += 1
                                nk = next_ins[0]
                            cur.execute("INSERT INTO usertable VALUES (%s, %s, %s, %s)", (nk, nk % n_rows, f"ins-{nk}", "pad-ins"))
                        elif r < mix[0] + mix[1] + mix[2] + mix[3]:
                            span = rng.randint(5, 40)
                            cur.execute("SELECT ycsb_key, c_val FROM usertable WHERE ycsb_key >= %s ORDER BY ycsb_key LIMIT %s", (k, span))
                            cur.fetchall()
                        else:
                            cur.execute("SELECT c_val FROM usertable WHERE ycsb_key = %s FOR UPDATE", (k,))
                            cur.fetchone()
                            cur.execute("UPDATE usertable SET c_val = %s WHERE ycsb_key = %s", (f"rmw-{k}-{rng.randint(1,9999)}", k))
                    c.commit()
                    with lock:
                        lat.append((time.perf_counter() - t1) * 1000.0)
                except psycopg.Error as exc:
                    c.rollback()
                    if getattr(exc, "sqlstate", "") not in ("40001", "40P01"):
                        with lock:
                            errors.append(str(exc))
                        break
        finally:
            c.close()

    ts0 = time.time()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(clients)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    dur = max(0.001, time.time() - ts0)
    st = h.latency_stats_ms(lat)
    return {"ops": len(lat), "ops_sec": round(len(lat) / dur, 1), "p95_ms": st["p95_ms"], "errors": errors}


def run_sysbench_diagnostics(dbname: str, n_rows: int) -> dict:
    c = h.connect(dbname, autocommit=False)
    rng = random.Random(777)
    out = {}
    try:
        for label, fn in [
            ("point_select", lambda cur: cur.execute("SELECT c_val FROM usertable WHERE ycsb_key = %s", (rng.randint(1, n_rows),))),
            ("range_sum", lambda cur: cur.execute("SELECT SUM(k_idx) FROM usertable WHERE ycsb_key BETWEEN %s AND %s", (r := rng.randint(1, n_rows - 100), r + 100))),
            ("index_update", lambda cur: cur.execute("UPDATE usertable SET k_idx = k_idx + 1 WHERE ycsb_key = %s", (rng.randint(1, n_rows),))),
            ("non_index_update", lambda cur: cur.execute("UPDATE usertable SET pad = %s WHERE ycsb_key = %s", ("sysbench-upd", rng.randint(1, n_rows)))),
        ]:
            t0 = time.perf_counter()
            iters = 200
            for _ in range(iters):
                with c.cursor() as cur:
                    fn(cur)
                    if cur.description:
                        cur.fetchall()
                c.commit()
            elapsed = max(0.001, time.perf_counter() - t0)
            out[label] = round(iters / elapsed, 1)
    finally:
        c.close()
    return out


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--rows", type=int, default=5000)
    ap.add_argument("--ops", type=int, default=1500)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    conn = h.connect(args.db, table_am=table_am)
    load_table(conn, args.rows)
    conn.close()

    zipf = ZipfSampler(args.rows, theta=0.99)
    results = {}
    all_err = []
    for wl in ("A_50R_50U", "B_95R_5U", "C_100R", "E_95SCAN", "F_RMW"):
        r = run_ycsb_workload(args.db, wl, zipf, args.rows, args.ops // 5, clients=4)
        results[wl] = {"ops_sec": r["ops_sec"], "p95_ms": r["p95_ms"], "ops": r["ops"]}
        all_err.extend(r["errors"])
        print(f"YCSB {wl:10s}: {r['ops_sec']:8.1f} ops/s | p95={r['p95_ms']}ms | ops={r['ops']}")

    sb = run_sysbench_diagnostics(args.db, args.rows)
    print("Sysbench diagnostics (ops/sec):", sb)

    metrics = {
        "rows": args.rows,
        "ycsb_A_ops_s": results["A_50R_50U"]["ops_sec"],
        "ycsb_C_ops_s": results["C_100R"]["ops_sec"],
        "ycsb_F_ops_s": results["F_RMW"]["ops_sec"],
        "sysbench_point_select_s": sb["point_select"],
        "sysbench_index_upd_s": sb["index_update"],
        "ycsb": results,
        "sysbench": sb,
    }

    if all_err:
        h.write_result(args.out, "11_ycsb_sysbench", "Layer 4: OLTP Workloads", "FAIL", t0, all_err[0], metrics)
        return 1

    summary = f"YCSB A={results['A_50R_50U']['ops_sec']} C={results['C_100R']['ops_sec']} F={results['F_RMW']['ops_sec']} ops/s | Sysbench pt={sb['point_select']} ops/s"
    print("PASS:", summary)
    h.write_result(args.out, "11_ycsb_sysbench", "Layer 4: OLTP Workloads", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
