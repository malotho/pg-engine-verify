#!/usr/bin/env python3
"""Layer 1 — SQLsmith-Style Random Valid PostgreSQL AST Crash & Panic Fuzzer."""

import argparse
import os
import random
import sys
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def setup_schema(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE s_users (
                uid INT PRIMARY KEY,
                name TEXT,
                country TEXT,
                age INT,
                balance NUMERIC(12,2),
                active BOOLEAN,
                tags TEXT[]
            );
            CREATE TABLE s_events (
                eid INT PRIMARY KEY,
                uid INT,
                kind TEXT,
                val DOUBLE PRECISION,
                ts TIMESTAMP,
                meta JSONB
            );
            CREATE TABLE s_products (
                pid INT PRIMARY KEY,
                sku TEXT,
                price INT,
                stock INT
            );
            CREATE INDEX idx_ev_uid ON s_events(uid);
            CREATE INDEX idx_ev_kind ON s_events(kind);
            """
        )
        cur.execute(
            """
            INSERT INTO s_users
            SELECT g, 'user_' || g, (ARRAY['ZA','US','DE','JP',NULL])[1 + (g % 5)],
                   CASE WHEN g % 9 = 0 THEN NULL ELSE 18 + (g % 60) END,
                   (g * 13.75)::numeric(12,2),
                   (g % 3 <> 0),
                   ARRAY['t' || (g % 4), 'k' || (g % 7)]
            FROM generate_series(1, 500) g;

            INSERT INTO s_events
            SELECT g, 1 + (g % 520), (ARRAY['click','buy','view','refund',NULL])[1 + (g % 5)],
                   CASE WHEN g % 11 = 0 THEN NULL ELSE (g * 0.37) END,
                   TIMESTAMP '2026-01-01' + (g || ' minutes')::interval,
                   jsonb_build_object('n', g, 'ok', (g % 2 = 0))
            FROM generate_series(1, 2000) g;

            INSERT INTO s_products
            SELECT g, 'SKU-' || lpad(g::text, 4, '0'), (g * 10) % 500, g % 100
            FROM generate_series(1, 300) g;
            ANALYZE;
            """
        )
    conn.commit()


def generate_complex_query(rng: random.Random) -> str:
    template = rng.choice([
        lambda: (
            "WITH cte1 AS ("
            f"  SELECT uid, country, COALESCE(age, {rng.randint(0,50)}) AS eff_age, "
            f"         ROW_NUMBER() OVER (PARTITION BY country ORDER BY balance {rng.choice(['ASC','DESC'])} NULLS LAST) AS rn "
            "  FROM s_users "
            f"  WHERE active IS {rng.choice(['TRUE', 'NOT FALSE', 'DISTINCT FROM FALSE'])}"
            "), cte2 AS ("
            "  SELECT e.uid, e.kind, COUNT(*) AS cnt, AVG(e.val) AS avg_v "
            "  FROM s_events e "
            f"  WHERE e.val IS NOT NULL OR e.kind {rng.choice(['IS NULL', 'LIKE ''c%''', 'ILIKE ''%y'''])}"
            "  GROUP BY GROUPING SETS ((e.uid, e.kind), (e.kind), ())"
            ") "
            "SELECT c1.country, c2.kind, SUM(c2.cnt), MAX(c1.eff_age) "
            f"FROM cte1 c1 {rng.choice(['LEFT JOIN', 'INNER JOIN', 'FULL OUTER JOIN'])} cte2 c2 ON c1.uid = c2.uid "
            f"WHERE c1.rn <= {rng.randint(1, 50)} "
            "GROUP BY c1.country, c2.kind "
            f"ORDER BY 1 NULLS FIRST, 2 NULLS LAST LIMIT {rng.randint(5, 30)}"
        ),
        lambda: (
            "SELECT u.uid, u.name, lat.last_kind, array_length(u.tags, 1) "
            "FROM s_users u "
            "LEFT JOIN LATERAL ("
            "  SELECT e.kind AS last_kind, (e.meta->>'n')::int AS nval "
            "  FROM s_events e WHERE e.uid = u.uid "
            f"  ORDER BY e.ts {rng.choice(['ASC','DESC'])} LIMIT {rng.randint(1, 3)}"
            ") lat ON true "
            f"WHERE u.balance > {rng.randint(0, 3000)} "
            f"AND EXISTS (SELECT 1 FROM s_products p WHERE p.price < COALESCE(u.age, 40) * {rng.randint(1, 10)}) "
            f"LIMIT {rng.randint(5, 40)}"
        ),
        lambda: (
            "SELECT DISTINCT ON (country) country, lower(COALESCE(name, '')), "
            "       CASE WHEN age > 30 THEN 'senior' ELSE 'junior' END "
            "FROM s_users "
            f"WHERE name ~ '{rng.choice(['^user_[0-9]+$', '5$', '[13579]'])}' "
            "ORDER BY country NULLS LAST, balance DESC "
            f"LIMIT {rng.randint(3, 20)}"
        ),
        lambda: (
            "SELECT e.kind, "
            "       COUNT(*) FILTER (WHERE e.val > 100) AS hi_cnt, "
            "       SUM(COALESCE(e.val, 0)) OVER (ORDER BY e.kind ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING) AS win_sum, "
            "       DENSE_RANK() OVER (ORDER BY COUNT(*) DESC) AS dr "
            "FROM s_events e "
            "GROUP BY e.kind "
            f"HAVING COUNT(*) >= {rng.randint(1, 50)} "
            "ORDER BY 1 NULLS FIRST"
        ),
        lambda: (
            "(SELECT uid FROM s_users WHERE age IS NULL OR age < 25 "
            f" {rng.choice(['UNION', 'UNION ALL', 'INTERSECT', 'EXCEPT'])} "
            " SELECT uid FROM s_events WHERE kind = 'buy') "
            f"ORDER BY 1 LIMIT {rng.randint(5, 50)}"
        ),
        lambda: (
            "SELECT p.sku, p.price, p.stock, (p.price::numeric / NULLIF(p.stock, 0)) AS ratio "
            "FROM s_products p "
            "WHERE NOT EXISTS (SELECT 1 FROM s_users u WHERE u.uid = p.pid AND u.country = 'JP') "
            f"ORDER BY ratio DESC NULLS LAST LIMIT {rng.randint(5, 25)}"
        ),
    ])
    return template()


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--queries", type=int, default=80)
    ap.add_argument("--seed", type=int, default=424242)
    args = ap.parse_args()

    table_am = h.get_table_am()
    rng = random.Random(args.seed)

    conn = h.connect(args.db, table_am=table_am)
    succeeded = 0
    expected_sql_errors = 0
    fatal_errors = []

    try:
        setup_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '3000ms'")
        conn.commit()

        for i in range(args.queries):
            q = generate_complex_query(rng)
            try:
                with conn.cursor() as cur:
                    cur.execute(q)
                    cur.fetchall()
                conn.commit()
                succeeded += 1
            except psycopg.OperationalError as exc:
                fatal_errors.append(f"Query #{i} CRASH/CONNECTION DROP: {exc} | SQL={q[:160]}")
                break
            except psycopg.Error as exc:
                conn.rollback()
                sqlstate = getattr(exc, "sqlstate", None) or ""
                if sqlstate.startswith("XX"):
                    fatal_errors.append(f"Query #{i} INTERNAL ERROR ({sqlstate}): {exc} | SQL={q[:160]}")
                    break
                expected_sql_errors += 1

        if not fatal_errors:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone() == (1,)

        metrics = {
            "queries_executed": succeeded + expected_sql_errors,
            "queries_succeeded": succeeded,
            "benign_sql_errors": expected_sql_errors,
            "crashes_or_internal_errors": len(fatal_errors),
        }

        if fatal_errors:
            for f in fatal_errors:
                print("FAIL:", f)
            h.write_result(args.out, "04_sqlsmith_fuzz", "Layer 1: SQL Correctness", "FAIL", t0, fatal_errors[0], metrics)
            return 1

        summary = f"0 crashes/panics/XX000 across {succeeded + expected_sql_errors} complex AST queries ({succeeded} ok)"
        print("PASS:", summary)
        h.write_result(args.out, "04_sqlsmith_fuzz", "Layer 1: SQL Correctness", "PASS", t0, summary, metrics)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
