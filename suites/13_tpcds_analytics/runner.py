#!/usr/bin/env python3
"""Layer 5 — TPC-DS Star-Schema Analytics Suite (CTEs, ROLLUP, GROUPING SETS, CUBE, Windows)."""

import argparse
import os
import random
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h

DDL = """
CREATE TABLE date_dim (d_date_sk INT PRIMARY KEY, d_year INT NOT NULL, d_moy INT NOT NULL, d_qoy INT NOT NULL, d_dow INT NOT NULL);
CREATE TABLE store (s_store_sk INT PRIMARY KEY, s_state CHAR(2) NOT NULL, s_city VARCHAR(40) NOT NULL, s_store_name VARCHAR(50) NOT NULL);
CREATE TABLE item (i_item_sk INT PRIMARY KEY, i_category VARCHAR(30) NOT NULL, i_class VARCHAR(30) NOT NULL, i_brand VARCHAR(30) NOT NULL, i_current_price NUMERIC(7,2) NOT NULL);
CREATE TABLE customer (c_customer_sk INT PRIMARY KEY, c_customer_id VARCHAR(16) NOT NULL, c_state CHAR(2) NOT NULL, c_preferred_cust_flag CHAR(1));
CREATE TABLE store_sales (
    ss_sold_date_sk INT, ss_item_sk INT NOT NULL, ss_customer_sk INT, ss_store_sk INT,
    ss_ticket_number INT NOT NULL, ss_quantity INT, ss_sales_price NUMERIC(7,2),
    ss_net_paid NUMERIC(7,2), ss_net_profit NUMERIC(7,2), PRIMARY KEY (ss_item_sk, ss_ticket_number)
);
CREATE TABLE store_returns (
    sr_returned_date_sk INT, sr_item_sk INT NOT NULL, sr_customer_sk INT, sr_store_sk INT,
    sr_ticket_number INT NOT NULL, sr_return_amt NUMERIC(7,2), PRIMARY KEY (sr_item_sk, sr_ticket_number)
);
CREATE TABLE web_sales (
    ws_sold_date_sk INT, ws_item_sk INT NOT NULL, ws_bill_customer_sk INT, ws_order_number INT NOT NULL,
    ws_quantity INT, ws_ext_sales_price NUMERIC(7,2), ws_net_profit NUMERIC(7,2), PRIMARY KEY (ws_item_sk, ws_order_number)
);
"""

TPCDS_QUERIES = {
    "DS01_cte_above_avg_returns": """
        WITH customer_total_return AS (
            SELECT sr_customer_sk AS ctr_customer_sk, sr_store_sk AS ctr_store_sk, SUM(sr_return_amt) AS ctr_total_return
            FROM store_returns JOIN date_dim ON sr_returned_date_sk = d_date_sk
            WHERE d_year = 2000 GROUP BY sr_customer_sk, sr_store_sk
        )
        SELECT c_customer_id FROM customer_total_return ctr1, store, customer
        WHERE ctr1.ctr_total_return > (
            SELECT AVG(ctr_total_return) * 1.1 FROM customer_total_return ctr2 WHERE ctr1.ctr_store_sk = ctr2.ctr_store_sk
        ) AND s_store_sk = ctr1.ctr_store_sk AND s_state = 'TN' AND ctr1.ctr_customer_sk = c_customer_sk
        ORDER BY c_customer_id LIMIT 50
    """,
    "DS02_rollup_channel_sales": """
        SELECT i_category, i_class, SUM(ss_net_paid) AS total_paid, COUNT(*) AS tx_cnt,
               GROUPING(i_category) + GROUPING(i_class) AS lochierarchy
        FROM store_sales JOIN item ON ss_item_sk = i_item_sk JOIN date_dim ON ss_sold_date_sk = d_date_sk
        WHERE d_year IN (2000, 2001)
        GROUP BY ROLLUP(i_category, i_class)
        ORDER BY lochierarchy DESC, i_category NULLS FIRST, i_class NULLS FIRST
    """,
    "DS03_window_rank_per_category": """
        SELECT i_category, i_brand, rev, rnk FROM (
            SELECT i_category, i_brand, SUM(ss_net_paid) AS rev,
                   RANK() OVER (PARTITION BY i_category ORDER BY SUM(ss_net_paid) DESC, i_brand) AS rnk
            FROM store_sales JOIN item ON ss_item_sk = i_item_sk
            GROUP BY i_category, i_brand
        ) x WHERE rnk <= 3 ORDER BY i_category, rnk, i_brand
    """,
    "DS04_multichannel_intersect_customers": """
        SELECT c_customer_id FROM customer WHERE c_customer_sk IN (
            (SELECT ss_customer_sk FROM store_sales JOIN date_dim ON ss_sold_date_sk = d_date_sk WHERE d_year = 2000)
            INTERSECT
            (SELECT ws_bill_customer_sk FROM web_sales JOIN date_dim ON ws_sold_date_sk = d_date_sk WHERE d_year = 2000)
        ) ORDER BY c_customer_id LIMIT 50
    """,
    "DS05_store_only_except_web": """
        SELECT COUNT(*) FROM (
            (SELECT ss_customer_sk FROM store_sales WHERE ss_customer_sk IS NOT NULL)
            EXCEPT
            (SELECT ws_bill_customer_sk FROM web_sales WHERE ws_bill_customer_sk IS NOT NULL)
        ) diff_cust
    """,
    "DS06_yoy_quarterly_pivot": """
        SELECT s_state,
               SUM(CASE WHEN d_year = 2000 AND d_qoy = 1 THEN ss_net_paid ELSE 0 END) AS y00_q1,
               SUM(CASE WHEN d_year = 2000 AND d_qoy = 2 THEN ss_net_paid ELSE 0 END) AS y00_q2,
               SUM(CASE WHEN d_year = 2001 AND d_qoy = 1 THEN ss_net_paid ELSE 0 END) AS y01_q1,
               SUM(CASE WHEN d_year = 2001 AND d_qoy = 2 THEN ss_net_paid ELSE 0 END) AS y01_q2
        FROM store_sales JOIN store ON ss_store_sk = s_store_sk JOIN date_dim ON ss_sold_date_sk = d_date_sk
        GROUP BY s_state ORDER BY s_state
    """,
    "DS07_grouping_sets_profit_margin": """
        SELECT d_year, s_state, i_category,
               SUM(ss_net_profit) AS profit,
               SUM(ss_net_paid) AS sales,
               CASE WHEN SUM(ss_net_paid) > 0 THEN ROUND(100.0 * SUM(ss_net_profit) / SUM(ss_net_paid), 2) ELSE 0 END AS margin_pct
        FROM store_sales
        JOIN date_dim ON ss_sold_date_sk = d_date_sk
        JOIN store ON ss_store_sk = s_store_sk
        JOIN item ON ss_item_sk = i_item_sk
        GROUP BY GROUPING SETS ((d_year, s_state), (d_year, i_category), ())
        ORDER BY d_year NULLS FIRST, s_state NULLS FIRST, i_category NULLS FIRST
    """,
    "DS08_moving_window_monthly_sales": """
        WITH monthly AS (
            SELECT d_year, d_moy, SUM(ss_net_paid) AS m_sales
            FROM store_sales JOIN date_dim ON ss_sold_date_sk = d_date_sk
            GROUP BY d_year, d_moy
        )
        SELECT d_year, d_moy, m_sales,
               AVG(m_sales) OVER (ORDER BY d_year, d_moy ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS roll3_avg
        FROM monthly ORDER BY d_year, d_moy
    """,
    "DS09_cross_channel_union_cube": """
        WITH all_sales AS (
            SELECT 'store' AS channel, ss_item_sk AS item_sk, ss_net_paid AS amt FROM store_sales
            UNION ALL
            SELECT 'web' AS channel, ws_item_sk AS item_sk, ws_ext_sales_price AS amt FROM web_sales
        )
        SELECT channel, i_category, COUNT(*) AS cnt, SUM(amt) AS rev
        FROM all_sales JOIN item ON item_sk = i_item_sk
        GROUP BY CUBE(channel, i_category)
        ORDER BY channel NULLS FIRST, i_category NULLS FIRST
    """,
    "DS10_return_rate_by_store": """
        SELECT s.s_store_name,
               COUNT(DISTINCT ss.ss_ticket_number) AS sold_tickets,
               COUNT(DISTINCT sr.sr_ticket_number) AS ret_tickets,
               COALESCE(SUM(sr.sr_return_amt), 0) AS total_returned
        FROM store s
        JOIN store_sales ss ON s.s_store_sk = ss.ss_store_sk
        LEFT JOIN store_returns sr ON ss.ss_item_sk = sr.sr_item_sk AND ss.ss_ticket_number = sr.sr_ticket_number
        GROUP BY s.s_store_name ORDER BY s.s_store_name
    """,
}


def load_tpcds(conn, schema: str, table_am: str, scale: int):
    rng = random.Random(2001)
    states = ["TN", "TX", "CA", "NY", "WA"]
    cats = ["Books", "Electronics", "Home", "Sports", "Music"]
    classes = ["Classic", "Modern", "Budget", "Luxury"]
    brands = ["BrandA", "BrandB", "BrandC", "BrandD", "BrandE"]
    n_items = 150 * scale
    n_custs = 250 * scale
    n_ss = 3000 * scale
    n_ws = 1200 * scale

    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(f"SET default_table_access_method = '{table_am}'")
        cur.execute(DDL)

        with cur.copy("COPY date_dim FROM STDIN") as cp:
            sk = 1
            for yr in (1999, 2000, 2001):
                for m in range(1, 13):
                    for d in range(1, 29):
                        cp.write_row((sk, yr, m, (m - 1) // 3 + 1, d % 7))
                        sk += 1
        max_date_sk = sk - 1

        with cur.copy("COPY store FROM STDIN") as cp:
            for s in range(1, 16):
                cp.write_row((s, states[s % len(states)], f"City_{s}", f"Store_{s:02d}"))

        with cur.copy("COPY item FROM STDIN") as cp:
            for i in range(1, n_items + 1):
                cp.write_row((i, cats[i % len(cats)], classes[i % len(classes)], brands[i % len(brands)], f"{rng.uniform(5, 250):.2f}"))

        with cur.copy("COPY customer FROM STDIN") as cp:
            for c in range(1, n_custs + 1):
                cp.write_row((c, f"CUST_{c:06d}", states[c % len(states)], "Y" if c % 3 == 0 else "N"))

        ss_rows = []
        sr_rows = []
        for t in range(1, n_ss + 1):
            dsk = rng.randint(1, max_date_sk)
            isk = rng.randint(1, n_items)
            csk = rng.randint(1, n_custs)
            ssk = rng.randint(1, 15)
            qty = rng.randint(1, 10)
            price = round(rng.uniform(5.0, 200.0), 2)
            paid = round(qty * price * 0.92, 2)
            prof = round(paid * rng.uniform(-0.1, 0.35), 2)
            ss_rows.append((dsk, isk, csk, ssk, t, qty, f"{price:.2f}", f"{paid:.2f}", f"{prof:.2f}"))
            if t % 6 == 0:
                sr_rows.append((min(max_date_sk, dsk + 5), isk, csk, ssk, t, f"{round(paid * 0.8, 2):.2f}"))

        with cur.copy("COPY store_sales FROM STDIN") as cp:
            for r in ss_rows:
                cp.write_row(r)
        with cur.copy("COPY store_returns FROM STDIN") as cp:
            for r in sr_rows:
                cp.write_row(r)
        with cur.copy("COPY web_sales FROM STDIN") as cp:
            for o in range(1, n_ws + 1):
                cp.write_row((
                    rng.randint(1, max_date_sk), rng.randint(1, n_items), rng.randint(1, n_custs),
                    o, rng.randint(1, 8), f"{rng.uniform(10, 400):.2f}", f"{rng.uniform(-20, 120):.2f}",
                ))
        cur.execute("ANALYZE")
    conn.commit()
    return n_ss + n_ws


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--scale", type=int, default=1)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()

    conn = h.connect(args.db, table_am=table_am)
    try:
        fact_rows = load_tpcds(conn, "tpcds_target", table_am, args.scale)
        if do_diff:
            load_tpcds(conn, "tpcds_ref", ref_am, args.scale)

        timings = {}
        failures = []
        for qname, qsql in TPCDS_QUERIES.items():
            try:
                with conn.cursor() as cur:
                    cur.execute("SET search_path TO tpcds_target")
                    ts = time.perf_counter()
                    cur.execute(qsql)
                    t_rows = cur.fetchall()
                    ms = round((time.perf_counter() - ts) * 1000.0, 2)
                conn.commit()
                timings[qname] = ms
                if do_diff:
                    with conn.cursor() as cur:
                        cur.execute("SET search_path TO tpcds_ref")
                        cur.execute(qsql)
                        r_rows = cur.fetchall()
                    conn.commit()
                    ok, msg = h.diff_rows(r_rows, t_rows, ordered=False, float_digits=2)
                    if not ok:
                        failures.append(f"{qname} {table_am}!={ref_am}: {msg}")
                        print(f"[FAIL] {qname}: {msg}")
                        continue
                print(f"[PASS] {qname}: {ms:7.2f} ms | rows={len(t_rows)}")
            except Exception as exc:
                conn.rollback()
                failures.append(f"{qname} error: {exc}")
                print(f"[FAIL] {qname}: {exc}")

        total_ms = round(sum(timings.values()), 1)
        metrics = {
            "fact_rows": fact_rows,
            "queries_run": len(TPCDS_QUERIES),
            "queries_passed": len(TPCDS_QUERIES) - len(failures),
            "total_query_ms": total_ms,
            "differential_checked": do_diff,
        }

        if failures:
            h.write_result(args.out, "13_tpcds_analytics", "Layer 5: OLAP & HTAP", "FAIL", t0, failures[0], metrics)
            return 1

        summary = (
            f"All {len(TPCDS_QUERIES)}/{len(TPCDS_QUERIES)} TPC-DS star-schema queries passed ({total_ms}ms)"
            + (f" with exact {table_am}=={ref_am} parity" if do_diff else "")
        )
        print("PASS:", summary)
        h.write_result(args.out, "13_tpcds_analytics", "Layer 5: OLAP & HTAP", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
