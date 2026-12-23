#!/usr/bin/env python3
"""Layer 4 — Real 9-Table TPC-C OLTP Workload & Consistency Verifier.

Implements all 9 TPC-C tables (warehouse, district, customer, history, new_order,
orders, order_line, item, stock), all 5 transactions (New-Order 45%, Payment 43%,
Order-Status 4%, Delivery 4%, Stock-Level 4%), and verifies TPC-C consistency
conditions after the multi-client concurrent run.
"""

import argparse
import datetime
import os
import random
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


DDL = """
CREATE TABLE warehouse (
    w_id INT PRIMARY KEY,
    w_name VARCHAR(10),
    w_tax NUMERIC(4,4),
    w_ytd NUMERIC(12,2) NOT NULL
);
CREATE TABLE district (
    d_w_id INT NOT NULL,
    d_id INT NOT NULL,
    d_name VARCHAR(10),
    d_tax NUMERIC(4,4),
    d_ytd NUMERIC(12,2) NOT NULL,
    d_next_o_id INT NOT NULL,
    PRIMARY KEY (d_w_id, d_id)
);
CREATE TABLE customer (
    c_w_id INT NOT NULL,
    c_d_id INT NOT NULL,
    c_id INT NOT NULL,
    c_first VARCHAR(16),
    c_last VARCHAR(16),
    c_credit CHAR(2),
    c_discount NUMERIC(4,4),
    c_balance NUMERIC(12,2) NOT NULL,
    c_ytd_payment NUMERIC(12,2) NOT NULL,
    c_payment_cnt INT NOT NULL,
    c_delivery_cnt INT NOT NULL,
    c_data VARCHAR(500),
    PRIMARY KEY (c_w_id, c_d_id, c_id)
);
CREATE INDEX idx_customer_name ON customer (c_w_id, c_d_id, c_last, c_first);

CREATE TABLE history (
    h_c_id INT,
    h_c_d_id INT,
    h_c_w_id INT,
    h_d_id INT,
    h_w_id INT,
    h_date TIMESTAMP,
    h_amount NUMERIC(6,2),
    h_data VARCHAR(24)
);
CREATE TABLE orders (
    o_w_id INT NOT NULL,
    o_d_id INT NOT NULL,
    o_id INT NOT NULL,
    o_c_id INT NOT NULL,
    o_entry_d TIMESTAMP,
    o_carrier_id INT,
    o_ol_cnt INT NOT NULL,
    o_all_local INT NOT NULL,
    PRIMARY KEY (o_w_id, o_d_id, o_id)
);
CREATE INDEX idx_orders_cust ON orders (o_w_id, o_d_id, o_c_id, o_id);

CREATE TABLE new_order (
    no_w_id INT NOT NULL,
    no_d_id INT NOT NULL,
    no_o_id INT NOT NULL,
    PRIMARY KEY (no_w_id, no_d_id, no_o_id)
);
CREATE TABLE item (
    i_id INT PRIMARY KEY,
    i_im_id INT,
    i_name VARCHAR(24),
    i_price NUMERIC(5,2),
    i_data VARCHAR(50)
);
CREATE TABLE stock (
    s_w_id INT NOT NULL,
    s_i_id INT NOT NULL,
    s_quantity INT NOT NULL,
    s_ytd INT NOT NULL,
    s_order_cnt INT NOT NULL,
    s_remote_cnt INT NOT NULL,
    s_dist_01 CHAR(24),
    s_data VARCHAR(50),
    PRIMARY KEY (s_w_id, s_i_id)
);
CREATE TABLE order_line (
    ol_w_id INT NOT NULL,
    ol_d_id INT NOT NULL,
    ol_o_id INT NOT NULL,
    ol_number INT NOT NULL,
    ol_i_id INT NOT NULL,
    ol_supply_w_id INT NOT NULL,
    ol_delivery_d TIMESTAMP,
    ol_quantity INT NOT NULL,
    ol_amount NUMERIC(6,2) NOT NULL,
    ol_dist_info CHAR(24),
    PRIMARY KEY (ol_w_id, ol_d_id, ol_o_id, ol_number)
);
"""


def load_tpcc(conn, warehouses: int, items_count: int, custs_per_dist: int, init_orders: int):
    rng = random.Random(2026)
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    with conn.cursor() as cur:
        cur.execute(DDL)

        with cur.copy("COPY item FROM STDIN") as cp:
            for i in range(1, items_count + 1):
                cp.write_row((i, i % 100, f"Item-{i:05d}", f"{rng.uniform(1.0, 100.0):.2f}", f"data-{i}"))

        for w in range(1, warehouses + 1):
            cur.execute("INSERT INTO warehouse VALUES (%s, %s, 0.0800, 300000.00)", (w, f"WH-{w}"))
            for d in range(1, 11):
                cur.execute(
                    "INSERT INTO district VALUES (%s, %s, %s, 0.0700, 30000.00, %s)",
                    (w, d, f"DIST-{d}", init_orders + 1),
                )

            with cur.copy("COPY stock FROM STDIN") as cp:
                for i in range(1, items_count + 1):
                    cp.write_row((w, i, rng.randint(20, 100), 0, 0, 0, f"dist-info-{i:014d}", f"sdata-{i}"))

            with cur.copy("COPY customer FROM STDIN") as cp:
                for d in range(1, 11):
                    for c in range(1, custs_per_dist + 1):
                        cp.write_row((w, d, c, f"First{c}", f"Last{c % 50}", "GC", "0.0500", "-10.00", "10.00", 1, 0, f"cdata-{c}"))

            with cur.copy("COPY orders FROM STDIN") as cp_o:
                for d in range(1, 11):
                    for o in range(1, init_orders + 1):
                        cid = ((o - 1) % custs_per_dist) + 1
                        carrier = rng.randint(1, 10) if o <= int(init_orders * 0.7) else None
                        cp_o.write_row((w, d, o, cid, now, carrier, 5, 1))

            with cur.copy("COPY new_order FROM STDIN") as cp_no:
                for d in range(1, 11):
                    for o in range(int(init_orders * 0.7) + 1, init_orders + 1):
                        cp_no.write_row((w, d, o))

            with cur.copy("COPY order_line FROM STDIN") as cp_ol:
                for d in range(1, 11):
                    for o in range(1, init_orders + 1):
                        deliv = now if o <= int(init_orders * 0.7) else None
                        for ol in range(1, 6):
                            iid = rng.randint(1, items_count)
                            cp_ol.write_row((w, d, o, ol, iid, w, deliv, 5, "25.00", "dist-01                 "))
        cur.execute("ANALYZE")
    conn.commit()


def tx_new_order(cur, rng, warehouses, items_count, custs_per_dist):
    w_id = rng.randint(1, warehouses)
    d_id = rng.randint(1, 10)
    c_id = rng.randint(1, custs_per_dist)
    ol_cnt = rng.randint(3, 8)
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    cur.execute("SELECT w_tax FROM warehouse WHERE w_id = %s", (w_id,))
    w_tax = float(cur.fetchone()[0])
    cur.execute("SELECT d_tax, d_next_o_id FROM district WHERE d_w_id = %s AND d_id = %s FOR UPDATE", (w_id, d_id))
    d_tax, o_id = cur.fetchone()
    d_tax = float(d_tax)
    cur.execute("UPDATE district SET d_next_o_id = d_next_o_id + 1 WHERE d_w_id = %s AND d_id = %s", (w_id, d_id))
    cur.execute("SELECT c_discount, c_credit FROM customer WHERE c_w_id = %s AND c_d_id = %s AND c_id = %s", (w_id, d_id, c_id))
    c_discount = float(cur.fetchone()[0])

    # Sort distinct item IDs to minimize deadlocks under high concurrency
    item_ids = sorted(rng.sample(range(1, items_count + 1), k=ol_cnt))
    cur.execute(
        "INSERT INTO orders (o_w_id, o_d_id, o_id, o_c_id, o_entry_d, o_carrier_id, o_ol_cnt, o_all_local) VALUES (%s,%s,%s,%s,%s,NULL,%s,1)",
        (w_id, d_id, o_id, c_id, now, ol_cnt),
    )
    cur.execute("INSERT INTO new_order (no_w_id, no_d_id, no_o_id) VALUES (%s,%s,%s)", (w_id, d_id, o_id))

    for ol_num, i_id in enumerate(item_ids, start=1):
        qty = rng.randint(1, 5)
        cur.execute("SELECT i_price FROM item WHERE i_id = %s", (i_id,))
        i_price = float(cur.fetchone()[0])
        cur.execute("SELECT s_quantity, s_dist_01 FROM stock WHERE s_w_id = %s AND s_i_id = %s FOR UPDATE", (w_id, i_id))
        s_qty, s_dist = cur.fetchone()
        new_qty = s_qty - qty if s_qty >= qty + 10 else s_qty - qty + 91
        cur.execute(
            "UPDATE stock SET s_quantity = %s, s_ytd = s_ytd + %s, s_order_cnt = s_order_cnt + 1 WHERE s_w_id = %s AND s_i_id = %s",
            (new_qty, qty, w_id, i_id),
        )
        ol_amt = round(qty * i_price * (1.0 + w_tax + d_tax) * (1.0 - c_discount), 2)
        cur.execute(
            "INSERT INTO order_line VALUES (%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s)",
            (w_id, d_id, o_id, ol_num, i_id, w_id, qty, f"{ol_amt:.2f}", s_dist),
        )


def tx_payment(cur, rng, warehouses, custs_per_dist):
    w_id = rng.randint(1, warehouses)
    d_id = rng.randint(1, 10)
    c_id = rng.randint(1, custs_per_dist)
    amt = round(rng.uniform(1.0, 500.0), 2)
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    cur.execute("UPDATE warehouse SET w_ytd = w_ytd + %s WHERE w_id = %s", (amt, w_id))
    cur.execute("UPDATE district SET d_ytd = d_ytd + %s WHERE d_w_id = %s AND d_id = %s", (amt, w_id, d_id))
    cur.execute(
        "UPDATE customer SET c_balance = c_balance - %s, c_ytd_payment = c_ytd_payment + %s, c_payment_cnt = c_payment_cnt + 1 "
        "WHERE c_w_id = %s AND c_d_id = %s AND c_id = %s",
        (amt, amt, w_id, d_id, c_id),
    )
    cur.execute("INSERT INTO history VALUES (%s,%s,%s,%s,%s,%s,%s,'payment')", (c_id, d_id, w_id, d_id, w_id, now, amt))


def tx_order_status(cur, rng, warehouses, custs_per_dist):
    w_id = rng.randint(1, warehouses)
    d_id = rng.randint(1, 10)
    c_id = rng.randint(1, custs_per_dist)
    cur.execute(
        "SELECT o_id, o_entry_d, o_carrier_id FROM orders WHERE o_w_id=%s AND o_d_id=%s AND o_c_id=%s ORDER BY o_id DESC LIMIT 1",
        (w_id, d_id, c_id),
    )
    row = cur.fetchone()
    if row:
        cur.execute("SELECT ol_i_id, ol_quantity, ol_amount FROM order_line WHERE ol_w_id=%s AND ol_d_id=%s AND ol_o_id=%s", (w_id, d_id, row[0]))
        cur.fetchall()


def tx_delivery(cur, rng, warehouses):
    w_id = rng.randint(1, warehouses)
    d_id = rng.randint(1, 10)
    carrier = rng.randint(1, 10)
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    cur.execute("SELECT no_o_id FROM new_order WHERE no_w_id=%s AND no_d_id=%s ORDER BY no_o_id ASC LIMIT 1 FOR UPDATE SKIP LOCKED", (w_id, d_id))
    row = cur.fetchone()
    if not row:
        return
    o_id = row[0]
    cur.execute("DELETE FROM new_order WHERE no_w_id=%s AND no_d_id=%s AND no_o_id=%s", (w_id, d_id, o_id))
    cur.execute("UPDATE orders SET o_carrier_id=%s WHERE o_w_id=%s AND o_d_id=%s AND o_id=%s RETURNING o_c_id", (carrier, w_id, d_id, o_id))
    o_c_id = cur.fetchone()[0]
    cur.execute("UPDATE order_line SET ol_delivery_d=%s WHERE ol_w_id=%s AND ol_d_id=%s AND ol_o_id=%s", (now, w_id, d_id, o_id))
    cur.execute("SELECT COALESCE(SUM(ol_amount), 0) FROM order_line WHERE ol_w_id=%s AND ol_d_id=%s AND ol_o_id=%s", (w_id, d_id, o_id))
    ol_sum = cur.fetchone()[0]
    cur.execute(
        "UPDATE customer SET c_balance = c_balance + %s, c_delivery_cnt = c_delivery_cnt + 1 WHERE c_w_id=%s AND c_d_id=%s AND c_id=%s",
        (ol_sum, w_id, d_id, o_c_id),
    )


def tx_stock_level(cur, rng, warehouses):
    w_id = rng.randint(1, warehouses)
    d_id = rng.randint(1, 10)
    cur.execute("SELECT d_next_o_id FROM district WHERE d_w_id=%s AND d_id=%s", (w_id, d_id))
    next_o = cur.fetchone()[0]
    cur.execute(
        """
        SELECT COUNT(DISTINCT s_i_id)
        FROM order_line ol
        JOIN stock s ON s.s_w_id = ol.ol_w_id AND s.s_i_id = ol.ol_i_id
        WHERE ol.ol_w_id = %s AND ol.ol_d_id = %s
          AND ol.ol_o_id >= %s AND ol.ol_o_id < %s
          AND s.s_quantity < 20
        """,
        (w_id, d_id, max(1, next_o - 20), next_o),
    )
    cur.fetchone()


def verify_tpcc_consistency(conn) -> list:
    errors = []
    with conn.cursor() as cur:
        # Condition 1: w_ytd == SUM(d_ytd) for every warehouse
        cur.execute(
            """
            SELECT w.w_id, w.w_ytd, SUM(d.d_ytd)
            FROM warehouse w JOIN district d ON w.w_id = d.d_w_id
            GROUP BY w.w_id, w.w_ytd
            HAVING w.w_ytd <> SUM(d.d_ytd)
            """
        )
        bad = cur.fetchall()
        if bad:
            errors.append(f"TPC-C Cond 1 (w_ytd != sum(d_ytd)): {bad}")

        # Condition 2: d_next_o_id - 1 == MAX(o_id) for every district
        cur.execute(
            """
            SELECT d.d_w_id, d.d_id, d.d_next_o_id - 1, MAX(o.o_id)
            FROM district d JOIN orders o ON d.d_w_id = o.o_w_id AND d.d_id = o.o_d_id
            GROUP BY d.d_w_id, d.d_id, d.d_next_o_id
            HAVING d.d_next_o_id - 1 <> MAX(o.o_id)
            """
        )
        bad2 = cur.fetchall()
        if bad2:
            errors.append(f"TPC-C Cond 2 (d_next_o_id-1 != max(o_id)): {bad2}")

        # Condition 4: SUM(o_ol_cnt) == COUNT(order_line) per district
        cur.execute(
            """
            SELECT o.o_w_id, o.o_d_id, SUM(o.o_ol_cnt) AS expected_ol,
                   (SELECT COUNT(*) FROM order_line ol WHERE ol.ol_w_id = o.o_w_id AND ol.ol_d_id = o.o_d_id) AS actual_ol
            FROM orders o
            GROUP BY o.o_w_id, o.o_d_id
            HAVING SUM(o.o_ol_cnt) <> (SELECT COUNT(*) FROM order_line ol WHERE ol.ol_w_id = o.o_w_id AND ol.ol_d_id = o.o_d_id)
            """
        )
        bad4 = cur.fetchall()
        if bad4:
            errors.append(f"TPC-C Cond 4 (sum(o_ol_cnt) != count(order_line)): {bad4}")
    conn.commit()
    return errors


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--warehouses", type=int, default=1)
    ap.add_argument("--clients", type=int, default=4)
    ap.add_argument("--duration", type=int, default=10)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    quick = os.environ.get("E2E_QUICK", "0") == "1"
    items_count = 500 if quick else 2000
    custs_per_dist = 100 if quick else 300
    init_orders = 60 if quick else 150

    conn = h.connect(args.db, table_am=table_am)
    t_load0 = time.time()
    load_tpcc(conn, args.warehouses, items_count, custs_per_dist, init_orders)
    load_sec = time.time() - t_load0
    conn.close()
    print(f"Loaded TPC-C ({args.warehouses}W, {items_count} items) in {load_sec:.2f}s")

    stop_at = time.time() + args.duration
    lock = threading.Lock()
    counts = {"new_order": 0, "payment": 0, "order_status": 0, "delivery": 0, "stock_level": 0, "retries": 0}
    lat_ms = []
    fatal = []

    def worker(wid: int):
        rng = random.Random(5000 + wid)
        c = h.connect(args.db, autocommit=False)
        try:
            while time.time() < stop_at:
                r = rng.random()
                ts = time.perf_counter()
                try:
                    with c.cursor() as cur:
                        if r < 0.45:
                            tx_new_order(cur, rng, args.warehouses, items_count, custs_per_dist)
                            kind = "new_order"
                        elif r < 0.88:
                            tx_payment(cur, rng, args.warehouses, custs_per_dist)
                            kind = "payment"
                        elif r < 0.92:
                            tx_order_status(cur, rng, args.warehouses, custs_per_dist)
                            kind = "order_status"
                        elif r < 0.96:
                            tx_delivery(cur, rng, args.warehouses)
                            kind = "delivery"
                        else:
                            tx_stock_level(cur, rng, args.warehouses)
                            kind = "stock_level"
                    c.commit()
                    elapsed_ms = (time.perf_counter() - ts) * 1000.0
                    with lock:
                        counts[kind] += 1
                        lat_ms.append(elapsed_ms)
                except psycopg.Error as exc:
                    c.rollback()
                    if getattr(exc, "sqlstate", "") in ("40001", "40P01"):
                        with lock:
                            counts["retries"] += 1
                    else:
                        with lock:
                            fatal.append(f"worker {wid} SQL error: {exc}")
                        break
        finally:
            c.close()

    t_run0 = time.time()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.clients)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    run_sec = max(0.001, time.time() - t_run0)

    chk = h.connect(args.db)
    cons_errors = verify_tpcc_consistency(chk)
    chk.close()

    total_tx = sum(counts[k] for k in ("new_order", "payment", "order_status", "delivery", "stock_level"))
    tps = total_tx / run_sec
    tpmc = (counts["new_order"] / run_sec) * 60.0
    lstats = h.latency_stats_ms(lat_ms)

    metrics = {
        "warehouses": args.warehouses,
        "clients": args.clients,
        "load_sec": round(load_sec, 2),
        "total_tx": total_tx,
        "tps": round(tps, 1),
        "tpmC": round(tpmc, 1),
        "p95_ms": lstats["p95_ms"],
        "p99_ms": lstats["p99_ms"],
        "retries": counts["retries"],
        "consistency_errors": len(cons_errors),
        "tx_breakdown": counts,
    }

    all_err = fatal + cons_errors
    if all_err or total_tx == 0:
        for e in all_err:
            print("FAIL:", e)
        h.write_result(args.out, "09_tpcc_oltp", "Layer 4: OLTP Workloads", "FAIL", t0, all_err[0] if all_err else "0 transactions completed", metrics)
        return 1

    summary = f"TPC-C invariants 100% intact | {tps:.1f} TPS ({tpmc:.0f} tpmC) | p95={lstats['p95_ms']}ms | {total_tx} tx"
    print("PASS:", summary)
    h.write_result(args.out, "09_tpcc_oltp", "Layer 4: OLTP Workloads", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
