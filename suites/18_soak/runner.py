#!/usr/bin/env python3
"""Layer 6 — Configurable Continuous Mixed-Workload Endurance & Memory/Disk Soak Suite."""

import argparse
import csv
import json
import os
import random
import subprocess
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def sample_postgres_rss_mb(dbname: str) -> float:
    """Sum RSS (MB) of active backend PIDs on this server when running locally."""
    try:
        c = h.connect(dbname, autocommit=True)
        with c.cursor() as cur:
            cur.execute("SELECT pid FROM pg_stat_activity WHERE pid IS NOT NULL")
            pids = [str(r[0]) for r in cur.fetchall()]
        c.close()
        if not pids:
            return 0.0
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", ",".join(pids)], text=True, stderr=subprocess.DEVNULL)
        kb = sum(int(x.strip()) for x in out.splitlines() if x.strip().isdigit())
        return round(kb / 1024.0, 2)
    except Exception:
        return 0.0


def sample_telemetry_hook(hook_cmd: str) -> dict:
    """Invoke optional user-provided external telemetry command returning JSON (e.g. {'mem_mb': 420.5, 'cpu_pct': 35.0})."""
    try:
        p = subprocess.run(["bash", "-c", hook_cmd], capture_output=True, text=True, timeout=15)
        if p.returncode == 0 and p.stdout.strip():
            data = json.loads(p.stdout.strip().splitlines()[-1])
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--seconds", type=int, default=15)
    ap.add_argument("--telemetry", required=True)
    ap.add_argument("--telemetry-hook", default="")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    conn = h.connect(args.db, table_am=table_am)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE soak_events (
                id BIGINT PRIMARY KEY,
                tenant INT NOT NULL,
                amount BIGINT NOT NULL,
                state TEXT NOT NULL,
                payload TEXT NOT NULL
            ) USING {table_am};
            CREATE INDEX idx_soak_tenant ON soak_events (tenant, state);
            INSERT INTO soak_events
            SELECT g, g % 50, g * 10, 'active', 'seed-' || g || '-' || repeat('s', 40)
            FROM generate_series(1, 2000) g;
            ANALYZE soak_events;
            """
        )
    conn.commit()
    conn.close()

    stop_at = time.time() + args.seconds
    stop_ev = threading.Event()
    lock = threading.Lock()
    next_id = [2001]
    live_expected = [2000]
    ops_total = [0]
    lat_ms = []
    errors = []

    def worker(wid: int):
        rng = random.Random(7700 + wid)
        c = h.connect(args.db, autocommit=False)
        try:
            while time.time() < stop_at and not stop_ev.is_set():
                r = rng.random()
                ts = time.perf_counter()
                try:
                    delta_rows = 0
                    with c.cursor() as cur:
                        if r < 0.30:
                            with lock:
                                nid = next_id[0]
                                next_id[0] += 1
                            cur.execute(
                                "INSERT INTO soak_events VALUES (%s, %s, %s, 'active', %s)",
                                (nid, nid % 50, rng.randint(1, 1000), f"ins-{nid}-{'w'*40}"),
                            )
                            delta_rows = 1
                        elif r < 0.55:
                            tid = rng.randint(1, 2000)
                            cur.execute("UPDATE soak_events SET amount = amount + 1, state = 'updated' WHERE id = %s", (tid,))
                        elif r < 0.65:
                            with lock:
                                hi = next_id[0] - 1
                            if hi > 2050:
                                did = rng.randint(2001, hi - 5)
                                cur.execute("DELETE FROM soak_events WHERE id = %s", (did,))
                                delta_rows = -cur.rowcount
                        elif r < 0.88:
                            cur.execute("SELECT id, amount FROM soak_events WHERE tenant = %s LIMIT 15", (rng.randint(0, 49),))
                            cur.fetchall()
                        else:
                            cur.execute("SELECT state, COUNT(*), SUM(amount) FROM soak_events GROUP BY state")
                            cur.fetchall()
                    c.commit()
                    with lock:
                        live_expected[0] += delta_rows
                        ops_total[0] += 1
                        lat_ms.append((time.perf_counter() - ts) * 1000.0)
                except psycopg.Error as exc:
                    try:
                        c.rollback()
                    except Exception:
                        pass
                    if getattr(exc, "sqlstate", "") not in ("40001", "40P01"):
                        with lock:
                            errors.append(f"soak worker {wid}: {exc}")
                        stop_ev.set()
                        break
        finally:
            try:
                c.close()
            except Exception:
                pass

    telemetry_rows = []

    def monitor_and_maintain():
        c = h.connect(args.db, autocommit=True)
        step = 0
        interval = max(2, min(10, args.seconds // 4))
        try:
            while time.time() < stop_at and not stop_ev.is_set():
                if stop_ev.wait(timeout=interval):
                    break
                step += 1
                cpu_pct = 0.0
                mem_source = "local_ps"
                extra_json = ""
                if args.telemetry_hook:
                    hk = sample_telemetry_hook(args.telemetry_hook)
                    rss = round(float(hk.get("mem_mb", 0.0) or 0.0), 2)
                    cpu_pct = round(float(hk.get("cpu_pct", 0.0) or 0.0), 2)
                    mem_source = "telemetry_hook"
                    extra = {k: v for k, v in hk.items() if k not in ("mem_mb", "cpu_pct")}
                    if extra:
                        extra_json = json.dumps(extra, separators=(",", ":"))
                else:
                    rss = sample_postgres_rss_mb(args.db)
                disk_bytes = 0
                try:
                    if step % 2 == 0:
                        h.run_maintenance(args.db, "soak_events")
                    disk_bytes = h.get_table_disk_bytes(c, "soak_events", use_custom_hook=True)
                    if step % 3 == 0:
                        with c.cursor() as cur:
                            cur.execute("CHECKPOINT")
                except Exception as exc:
                    with lock:
                        errors.append(f"soak maintenance: {exc}")
                    stop_ev.set()
                    break
                with lock:
                    cur_ops = ops_total[0]
                telemetry_rows.append({
                    "elapsed_sec": round(time.time() - t0, 1),
                    "ops_cumulative": cur_ops,
                    "rss_mb": rss,
                    "mem_source": mem_source,
                    "cpu_pct": cpu_pct,
                    "disk_bytes": disk_bytes,
                    "extra_json": extra_json,
                })
                print(f"[SOAK t={telemetry_rows[-1]['elapsed_sec']:5.1f}s] ops={cur_ops} rss={rss}MB ({mem_source}) disk={disk_bytes}B")
        finally:
            try:
                c.close()
            except Exception:
                pass

    t_run = time.time()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)] + [threading.Thread(target=monitor_and_maintain)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    dur = max(0.001, time.time() - t_run)

    os.makedirs(os.path.dirname(os.path.abspath(args.telemetry)), exist_ok=True)
    with open(args.telemetry, "w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=["elapsed_sec", "ops_cumulative", "rss_mb", "mem_source", "cpu_pct", "disk_bytes", "extra_json"])
        w.writeheader()
        w.writerows(telemetry_rows)

    chk = h.connect(args.db)
    with chk.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM soak_events")
        actual_rows = cur.fetchone()[0]
    chk.close()
    if actual_rows != live_expected[0]:
        errors.append(f"SOAK ROW ACCOUNTING MISMATCH: actual={actual_rows} vs expected={live_expected[0]}")

    lstats = h.latency_stats_ms(lat_ms)
    tps = round(ops_total[0] / dur, 1)
    peak_rss = max((r["rss_mb"] for r in telemetry_rows), default=0.0)
    final_disk = telemetry_rows[-1]["disk_bytes"] if telemetry_rows else 0

    metrics = {
        "duration_sec": round(dur, 1),
        "total_ops": ops_total[0],
        "avg_tps": tps,
        "p95_ms": lstats["p95_ms"],
        "p99_ms": lstats["p99_ms"],
        "peak_rss_mb": peak_rss,
        "final_disk_bytes": final_disk,
        "final_live_rows": actual_rows,
        "telemetry_csv": args.telemetry,
        "errors": len(errors),
    }

    if errors or ops_total[0] == 0:
        for e in errors:
            print("FAIL:", e)
        h.write_result(args.out, "18_soak", "Layer 6: Ops, Chaos & Soak", "FAIL", t0, errors[0] if errors else "0 ops", metrics)
        return 1

    summary = f"Soak clean ({dur:.0f}s): {ops_total[0]} ops ({tps} TPS, p95={lstats['p95_ms']}ms), sum_backend_rss={peak_rss}MB, 0 errors, {actual_rows} rows exact"
    print("PASS:", summary)
    h.write_result(args.out, "18_soak", "Layer 6: Ops, Chaos & Soak", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
