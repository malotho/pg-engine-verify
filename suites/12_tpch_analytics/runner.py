#!/usr/bin/env python3
"""Layer 5 — Official 22-Query TPC-H Analytics Suite with Cross-AM Differential Verification."""

import argparse
import datetime
import os
import random
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h

TPCH_DDL = """
CREATE TABLE region (r_regionkey INT PRIMARY KEY, r_name CHAR(25) NOT NULL, r_comment VARCHAR(152));
CREATE TABLE nation (n_nationkey INT PRIMARY KEY, n_name CHAR(25) NOT NULL, n_regionkey INT NOT NULL, n_comment VARCHAR(152));
CREATE TABLE part (
    p_partkey INT PRIMARY KEY, p_name VARCHAR(55) NOT NULL, p_mfgr CHAR(25) NOT NULL,
    p_brand CHAR(10) NOT NULL, p_type VARCHAR(25) NOT NULL, p_size INT NOT NULL,
    p_container CHAR(10) NOT NULL, p_retailprice NUMERIC(15,2) NOT NULL, p_comment VARCHAR(23) NOT NULL
);
CREATE TABLE supplier (
    s_suppkey INT PRIMARY KEY, s_name CHAR(25) NOT NULL, s_address VARCHAR(40) NOT NULL,
    s_nationkey INT NOT NULL, s_phone CHAR(15) NOT NULL, s_acctbal NUMERIC(15,2) NOT NULL, s_comment VARCHAR(101) NOT NULL
);
CREATE TABLE partsupp (
    ps_partkey INT NOT NULL, ps_suppkey INT NOT NULL, ps_availqty INT NOT NULL,
    ps_supplycost NUMERIC(15,2) NOT NULL, ps_comment VARCHAR(199) NOT NULL, PRIMARY KEY (ps_partkey, ps_suppkey)
);
CREATE TABLE customer (
    c_custkey INT PRIMARY KEY, c_name VARCHAR(25) NOT NULL, c_address VARCHAR(40) NOT NULL,
    c_nationkey INT NOT NULL, c_phone CHAR(15) NOT NULL, c_acctbal NUMERIC(15,2) NOT NULL,
    c_mktsegment CHAR(10) NOT NULL, c_comment VARCHAR(117) NOT NULL
);
CREATE TABLE orders (
    o_orderkey INT PRIMARY KEY, o_custkey INT NOT NULL, o_orderstatus CHAR(1) NOT NULL,
    o_totalprice NUMERIC(15,2) NOT NULL, o_orderdate DATE NOT NULL, o_orderpriority CHAR(15) NOT NULL,
    o_clerk CHAR(15) NOT NULL, o_shippriority INT NOT NULL, o_comment VARCHAR(79) NOT NULL
);
CREATE TABLE lineitem (
    l_orderkey INT NOT NULL, l_partkey INT NOT NULL, l_suppkey INT NOT NULL, l_linenumber INT NOT NULL,
    l_quantity NUMERIC(15,2) NOT NULL, l_extendedprice NUMERIC(15,2) NOT NULL, l_discount NUMERIC(15,2) NOT NULL,
    l_tax NUMERIC(15,2) NOT NULL, l_returnflag CHAR(1) NOT NULL, l_linestatus CHAR(1) NOT NULL,
    l_shipdate DATE NOT NULL, l_commitdate DATE NOT NULL, l_receiptdate DATE NOT NULL,
    l_shipinstruct CHAR(25) NOT NULL, l_shipmode CHAR(10) NOT NULL, l_comment VARCHAR(44) NOT NULL,
    PRIMARY KEY (l_orderkey, l_linenumber)
);
"""

TPCH_QUERIES = {
    "Q01": """
        SELECT l_returnflag, l_linestatus, SUM(l_quantity) AS sum_qty, SUM(l_extendedprice) AS sum_base_price,
               SUM(l_extendedprice * (1 - l_discount)) AS sum_disc_price,
               SUM(l_extendedprice * (1 - l_discount) * (1 + l_tax)) AS sum_charge,
               AVG(l_quantity) AS avg_qty, AVG(l_extendedprice) AS avg_price, AVG(l_discount) AS avg_disc, COUNT(*) AS count_order
        FROM lineitem WHERE l_shipdate <= DATE '1998-12-01' - INTERVAL '90 days'
        GROUP BY l_returnflag, l_linestatus ORDER BY l_returnflag, l_linestatus
    """,
    "Q02": """
        SELECT s_acctbal, s_name, n_name, p_partkey, p_mfgr, s_address, s_phone, s_comment
        FROM part, supplier, partsupp, nation, region
        WHERE p_partkey = ps_partkey AND s_suppkey = ps_suppkey AND p_size = 15 AND p_type LIKE '%BRASS'
          AND s_nationkey = n_nationkey AND n_regionkey = r_regionkey AND r_name = 'EUROPE'
          AND ps_supplycost = (
              SELECT MIN(ps_supplycost) FROM partsupp, supplier, nation, region
              WHERE p_partkey = ps_partkey AND s_suppkey = ps_suppkey AND s_nationkey = n_nationkey
                AND n_regionkey = r_regionkey AND r_name = 'EUROPE'
          )
        ORDER BY s_acctbal DESC, n_name, s_name, p_partkey LIMIT 100
    """,
    "Q03": """
        SELECT l_orderkey, SUM(l_extendedprice * (1 - l_discount)) AS revenue, o_orderdate, o_shippriority
        FROM customer, orders, lineitem
        WHERE c_mktsegment = 'BUILDING' AND c_custkey = o_custkey AND l_orderkey = o_orderkey
          AND o_orderdate < DATE '1995-03-15' AND l_shipdate > DATE '1995-03-15'
        GROUP BY l_orderkey, o_orderdate, o_shippriority ORDER BY revenue DESC, o_orderdate, l_orderkey LIMIT 10
    """,
    "Q04": """
        SELECT o_orderpriority, COUNT(*) AS order_count FROM orders
        WHERE o_orderdate >= DATE '1993-07-01' AND o_orderdate < DATE '1993-07-01' + INTERVAL '3 months'
          AND EXISTS (SELECT * FROM lineitem WHERE l_orderkey = o_orderkey AND l_commitdate < l_receiptdate)
        GROUP BY o_orderpriority ORDER BY o_orderpriority
    """,
    "Q05": """
        SELECT n_name, SUM(l_extendedprice * (1 - l_discount)) AS revenue
        FROM customer, orders, lineitem, supplier, nation, region
        WHERE c_custkey = o_custkey AND l_orderkey = o_orderkey AND l_suppkey = s_suppkey
          AND c_nationkey = s_nationkey AND s_nationkey = n_nationkey AND n_regionkey = r_regionkey
          AND r_name = 'ASIA' AND o_orderdate >= DATE '1994-01-01' AND o_orderdate < DATE '1995-01-01'
        GROUP BY n_name ORDER BY revenue DESC, n_name
    """,
    "Q06": """
        SELECT SUM(l_extendedprice * l_discount) AS revenue FROM lineitem
        WHERE l_shipdate >= DATE '1994-01-01' AND l_shipdate < DATE '1995-01-01'
          AND l_discount BETWEEN 0.05 AND 0.07 AND l_quantity < 24
    """,
    "Q07": """
        SELECT supp_nation, cust_nation, l_year, SUM(volume) AS revenue
        FROM (
            SELECT n1.n_name AS supp_nation, n2.n_name AS cust_nation, EXTRACT(YEAR FROM l_shipdate) AS l_year,
                   l_extendedprice * (1 - l_discount) AS volume
            FROM supplier, lineitem, orders, customer, nation n1, nation n2
            WHERE s_suppkey = l_suppkey AND o_orderkey = l_orderkey AND c_custkey = o_custkey
              AND s_nationkey = n1.n_nationkey AND c_nationkey = n2.n_nationkey
              AND ((n1.n_name = 'FRANCE' AND n2.n_name = 'GERMANY') OR (n1.n_name = 'GERMANY' AND n2.n_name = 'FRANCE'))
              AND l_shipdate BETWEEN DATE '1995-01-01' AND DATE '1996-12-31'
        ) AS shipping
        GROUP BY supp_nation, cust_nation, l_year ORDER BY supp_nation, cust_nation, l_year
    """,
    "Q08": """
        SELECT o_year, SUM(CASE WHEN nation = 'BRAZIL' THEN volume ELSE 0 END) / NULLIF(SUM(volume), 0) AS mkt_share
        FROM (
            SELECT EXTRACT(YEAR FROM o_orderdate) AS o_year, l_extendedprice * (1 - l_discount) AS volume, n2.n_name AS nation
            FROM part, supplier, lineitem, orders, customer, nation n1, nation n2, region
            WHERE p_partkey = l_partkey AND s_suppkey = l_suppkey AND l_orderkey = o_orderkey AND o_custkey = c_custkey
              AND c_nationkey = n1.n_nationkey AND n1.n_regionkey = r_regionkey AND r_name = 'AMERICA'
              AND s_nationkey = n2.n_nationkey AND o_orderdate BETWEEN DATE '1995-01-01' AND DATE '1996-12-31'
              AND p_type = 'ECONOMY ANODIZED STEEL'
        ) AS all_nations
        GROUP BY o_year ORDER BY o_year
    """,
    "Q09": """
        SELECT nation, o_year, SUM(amount) AS sum_profit
        FROM (
            SELECT n_name AS nation, EXTRACT(YEAR FROM o_orderdate) AS o_year,
                   l_extendedprice * (1 - l_discount) - ps_supplycost * l_quantity AS amount
            FROM part, supplier, lineitem, partsupp, orders, nation
            WHERE s_suppkey = l_suppkey AND ps_suppkey = l_suppkey AND ps_partkey = l_partkey
              AND p_partkey = l_partkey AND o_orderkey = l_orderkey AND s_nationkey = n_nationkey
              AND p_name LIKE '%green%'
        ) AS profit
        GROUP BY nation, o_year ORDER BY nation, o_year DESC
    """,
    "Q10": """
        SELECT c_custkey, c_name, SUM(l_extendedprice * (1 - l_discount)) AS revenue, c_acctbal, n_name, c_address, c_phone, c_comment
        FROM customer, orders, lineitem, nation
        WHERE c_custkey = o_custkey AND l_orderkey = o_orderkey AND o_orderdate >= DATE '1993-10-01'
          AND o_orderdate < DATE '1994-01-01' AND l_returnflag = 'R' AND c_nationkey = n_nationkey
        GROUP BY c_custkey, c_name, c_acctbal, c_phone, n_name, c_address, c_comment
        ORDER BY revenue DESC, c_custkey LIMIT 20
    """,
    "Q11": """
        SELECT ps_partkey, SUM(ps_supplycost * ps_availqty) AS value
        FROM partsupp, supplier, nation
        WHERE ps_suppkey = s_suppkey AND s_nationkey = n_nationkey AND n_name = 'GERMANY'
        GROUP BY ps_partkey
        HAVING SUM(ps_supplycost * ps_availqty) > (
            SELECT SUM(ps_supplycost * ps_availqty) * 0.0001
            FROM partsupp, supplier, nation
            WHERE ps_suppkey = s_suppkey AND s_nationkey = n_nationkey AND n_name = 'GERMANY'
        )
        ORDER BY value DESC, ps_partkey
    """,
    "Q12": """
        SELECT l_shipmode,
               SUM(CASE WHEN o_orderpriority = '1-URGENT' OR o_orderpriority = '2-HIGH' THEN 1 ELSE 0 END) AS high_line_count,
               SUM(CASE WHEN o_orderpriority <> '1-URGENT' AND o_orderpriority <> '2-HIGH' THEN 1 ELSE 0 END) AS low_line_count
        FROM orders, lineitem
        WHERE o_orderkey = l_orderkey AND l_shipmode IN ('MAIL', 'SHIP')
          AND l_commitdate < l_receiptdate AND l_shipdate < l_commitdate
          AND l_receiptdate >= DATE '1994-01-01' AND l_receiptdate < DATE '1995-01-01'
        GROUP BY l_shipmode ORDER BY l_shipmode
    """,
    "Q13": """
        SELECT c_count, COUNT(*) AS custdist
        FROM (
            SELECT c_custkey, COUNT(o_orderkey) AS c_count
            FROM customer LEFT OUTER JOIN orders ON c_custkey = o_custkey AND o_comment NOT LIKE '%special%requests%'
            GROUP BY c_custkey
        ) AS c_orders
        GROUP BY c_count ORDER BY custdist DESC, c_count DESC
    """,
    "Q14": """
        SELECT 100.00 * SUM(CASE WHEN p_type LIKE 'PROMO%' THEN l_extendedprice * (1 - l_discount) ELSE 0 END)
               / NULLIF(SUM(l_extendedprice * (1 - l_discount)), 0) AS promo_revenue
        FROM lineitem, part
        WHERE l_partkey = p_partkey AND l_shipdate >= DATE '1995-09-01' AND l_shipdate < DATE '1995-10-01'
    """,
    "Q15": """
        WITH revenue0 AS (
            SELECT l_suppkey AS supplier_no, SUM(l_extendedprice * (1 - l_discount)) AS total_revenue
            FROM lineitem WHERE l_shipdate >= DATE '1996-01-01' AND l_shipdate < DATE '1996-04-01'
            GROUP BY l_suppkey
        )
        SELECT s_suppkey, s_name, s_address, s_phone, total_revenue
        FROM supplier, revenue0
        WHERE s_suppkey = supplier_no AND total_revenue = (SELECT MAX(total_revenue) FROM revenue0)
        ORDER BY s_suppkey
    """,
    "Q16": """
        SELECT p_brand, p_type, p_size, COUNT(DISTINCT ps_suppkey) AS supplier_cnt
        FROM partsupp, part
        WHERE p_partkey = ps_partkey AND p_brand <> 'Brand#45' AND p_type NOT LIKE 'MEDIUM POLISHED%'
          AND p_size IN (49, 14, 23, 45, 19, 3, 36, 9)
          AND ps_suppkey NOT IN (SELECT s_suppkey FROM supplier WHERE s_comment LIKE '%Customer%Complaints%')
        GROUP BY p_brand, p_type, p_size ORDER BY supplier_cnt DESC, p_brand, p_type, p_size
    """,
    "Q17": """
        SELECT SUM(l_extendedprice) / 7.0 AS avg_yearly
        FROM lineitem, part
        WHERE p_partkey = l_partkey AND p_brand = 'Brand#23' AND p_container = 'MED BOX'
          AND l_quantity < (SELECT 0.2 * AVG(l_quantity) FROM lineitem WHERE l_partkey = p_partkey)
    """,
    "Q18": """
        SELECT c_name, c_custkey, o_orderkey, o_orderdate, o_totalprice, SUM(l_quantity)
        FROM customer, orders, lineitem
        WHERE o_orderkey IN (SELECT l_orderkey FROM lineitem GROUP BY l_orderkey HAVING SUM(l_quantity) > 100)
          AND c_custkey = o_custkey AND o_orderkey = l_orderkey
        GROUP BY c_name, c_custkey, o_orderkey, o_orderdate, o_totalprice
        ORDER BY o_totalprice DESC, o_orderdate, o_orderkey LIMIT 100
    """,
    "Q19": """
        SELECT SUM(l_extendedprice * (1 - l_discount)) AS revenue
        FROM lineitem, part
        WHERE (p_partkey = l_partkey AND p_brand = 'Brand#12' AND p_container IN ('SM CASE', 'SM BOX', 'SM PACK', 'SM PKG')
               AND l_quantity >= 1 AND l_quantity <= 11 AND p_size BETWEEN 1 AND 5 AND l_shipmode IN ('AIR', 'AIR REG') AND l_shipinstruct = 'DELIVER IN PERSON')
           OR (p_partkey = l_partkey AND p_brand = 'Brand#23' AND p_container IN ('MED BAG', 'MED BOX', 'MED PKG', 'MED PACK')
               AND l_quantity >= 10 AND l_quantity <= 20 AND p_size BETWEEN 1 AND 10 AND l_shipmode IN ('AIR', 'AIR REG') AND l_shipinstruct = 'DELIVER IN PERSON')
           OR (p_partkey = l_partkey AND p_brand = 'Brand#34' AND p_container IN ('LG CASE', 'LG BOX', 'LG PACK', 'LG PKG')
               AND l_quantity >= 20 AND l_quantity <= 30 AND p_size BETWEEN 1 AND 15 AND l_shipmode IN ('AIR', 'AIR REG') AND l_shipinstruct = 'DELIVER IN PERSON')
    """,
    "Q20": """
        SELECT s_name, s_address FROM supplier, nation
        WHERE s_suppkey IN (
            SELECT ps_suppkey FROM partsupp
            WHERE ps_partkey IN (SELECT p_partkey FROM part WHERE p_name LIKE 'forest%')
              AND ps_availqty > (
                  SELECT 0.5 * SUM(l_quantity) FROM lineitem
                  WHERE l_partkey = ps_partkey AND l_suppkey = ps_suppkey
                    AND l_shipdate >= DATE '1994-01-01' AND l_shipdate < DATE '1995-01-01'
              )
        ) AND s_nationkey = n_nationkey AND n_name = 'CANADA' ORDER BY s_name
    """,
    "Q21": """
        SELECT s_name, COUNT(*) AS numwait
        FROM supplier, lineitem l1, orders, nation
        WHERE s_suppkey = l1.l_suppkey AND o_orderkey = l1.l_orderkey AND o_orderstatus = 'F'
          AND l1.l_receiptdate > l1.l_commitdate
          AND EXISTS (SELECT * FROM lineitem l2 WHERE l2.l_orderkey = l1.l_orderkey AND l2.l_suppkey <> l1.l_suppkey)
          AND NOT EXISTS (SELECT * FROM lineitem l3 WHERE l3.l_orderkey = l1.l_orderkey AND l3.l_suppkey <> l1.l_suppkey AND l3.l_receiptdate > l3.l_commitdate)
          AND s_nationkey = n_nationkey AND n_name = 'SAUDI ARABIA'
        GROUP BY s_name ORDER BY numwait DESC, s_name LIMIT 100
    """,
    "Q22": """
        SELECT cntrycode, COUNT(*) AS numcust, SUM(c_acctbal) AS totacctbal
        FROM (
            SELECT SUBSTRING(c_phone FROM 1 FOR 2) AS cntrycode, c_acctbal FROM customer
            WHERE SUBSTRING(c_phone FROM 1 FOR 2) IN ('13','31','23','29','30','18','17')
              AND c_acctbal > (SELECT AVG(c_acctbal) FROM customer WHERE c_acctbal > 0.00 AND SUBSTRING(c_phone FROM 1 FOR 2) IN ('13','31','23','29','30','18','17'))
              AND NOT EXISTS (SELECT * FROM orders WHERE o_custkey = c_custkey)
        ) AS custsale
        GROUP BY cntrycode ORDER BY cntrycode
    """,
}


def populate_tpch(conn, schema: str, table_am: str, scale: float):
    rng = random.Random(1998)
    n_parts = max(200, int(2000 * scale * 10))
    n_supps = max(30, int(200 * scale * 10))
    n_custs = max(150, int(1500 * scale * 10))
    n_orders = max(600, int(6000 * scale * 10))

    regions = [(0, "AFRICA"), (1, "AMERICA"), (2, "ASIA"), (3, "EUROPE"), (4, "MIDDLE EAST")]
    nations = [
        (0, "ALGERIA", 0), (1, "ARGENTINA", 1), (2, "BRAZIL", 1), (3, "CANADA", 1), (4, "EGYPT", 4),
        (5, "ETHIOPIA", 0), (6, "FRANCE", 3), (7, "GERMANY", 3), (8, "INDIA", 2), (9, "INDONESIA", 2),
        (10, "IRAN", 4), (11, "IRAQ", 4), (12, "JAPAN", 2), (13, "JORDAN", 4), (14, "KENYA", 0),
        (15, "MOROCCO", 0), (16, "MOZAMBIQUE", 0), (17, "PERU", 1), (18, "CHINA", 2), (19, "ROMANIA", 3),
        (20, "SAUDI ARABIA", 4), (21, "VIETNAM", 2), (22, "RUSSIA", 3), (23, "UNITED KINGDOM", 3), (24, "UNITED STATES", 1),
    ]
    brands = ["Brand#12", "Brand#23", "Brand#34", "Brand#45", "Brand#51"]
    types = ["ECONOMY ANODIZED STEEL", "PROMO BURNISHED BRASS", "STANDARD POLISHED BRASS", "MEDIUM POLISHED TIN", "LARGE ANODIZED COPPER"]
    containers = ["SM CASE", "SM BOX", "MED BOX", "MED PKG", "LG CASE", "LG BOX"]
    segments = ["BUILDING", "AUTOMOBILE", "MACHINERY", "HOUSEHOLD", "FURNITURE"]
    priorities = ["1-URGENT", "2-HIGH", "3-MEDIUM", "4-NOT SPECIFIED", "5-LOW"]
    shipmodes = ["MAIL", "SHIP", "AIR", "AIR REG", "TRUCK", "RAIL"]
    phone_codes = ["13", "31", "23", "29", "30", "18", "17", "21", "25"]

    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(f"SET default_table_access_method = '{table_am}'")
        cur.execute(TPCH_DDL)

        with cur.copy("COPY region FROM STDIN") as cp:
            for rk, rn in regions:
                cp.write_row((rk, rn, f"region {rn}"))
        with cur.copy("COPY nation FROM STDIN") as cp:
            for nk, nn, rk in nations:
                cp.write_row((nk, nn, rk, f"nation {nn}"))
        with cur.copy("COPY part FROM STDIN") as cp:
            for p in range(1, n_parts + 1):
                pname = ("forest green part " if p % 5 == 0 else "green steel part " if p % 3 == 0 else "standard part ") + str(p)
                cp.write_row((
                    p, pname, f"Manufacturer#{1 + (p % 5)}", brands[p % len(brands)], types[p % len(types)],
                    15 if p % 7 == 0 else (1 + (p % 50)), containers[p % len(containers)],
                    f"{100.0 + (p % 500):.2f}", f"pcomment-{p}",
                ))
        with cur.copy("COPY supplier FROM STDIN") as cp:
            for s in range(1, n_supps + 1):
                cmt = "Customer had Complaints about delivery" if s % 19 == 0 else f"supplier comment {s}"
                cp.write_row((s, f"Supplier#{s:09d}", f"Addr {s}", s % 25, f"{phone_codes[s % len(phone_codes)]}-555-{s:04d}", f"{rng.uniform(-500, 9000):.2f}", cmt))
        with cur.copy("COPY partsupp FROM STDIN") as cp:
            for p in range(1, n_parts + 1):
                for j in range(4):
                    s = 1 + ((p + j * 7) % n_supps)
                    cp.write_row((p, s, rng.randint(50, 2000), f"{rng.uniform(10.0, 500.0):.2f}", f"ps-{p}-{s}"))
        with cur.copy("COPY customer FROM STDIN") as cp:
            for c in range(1, n_custs + 1):
                cp.write_row((
                    c, f"Customer#{c:09d}", f"CAddr {c}", c % 25, f"{phone_codes[c % len(phone_codes)]}-888-{c:04d}",
                    f"{rng.uniform(-500, 8000):.2f}", segments[c % len(segments)], f"cust-{c}",
                ))

        base_date = datetime.date(1992, 1, 1)
        order_rows = []
        li_rows = []
        for o in range(1, n_orders + 1):
            ck = 1 + (o % int(n_custs * 0.85))
            odate = base_date + datetime.timedelta(days=rng.randint(0, 2400))
            n_lines = rng.randint(2, 5)
            tot = 0.0
            for ln in range(1, n_lines + 1):
                pk = rng.randint(1, n_parts)
                sk = 1 + ((pk + rng.randint(0, 3) * 7) % n_supps)
                qty = rng.randint(1, 50)
                ext = round(qty * (100.0 + (pk % 500)), 2)
                disc = round(rng.choice([0.00, 0.02, 0.05, 0.06, 0.07, 0.09]), 2)
                tax = round(rng.choice([0.00, 0.02, 0.04, 0.08]), 2)
                sdate = odate + datetime.timedelta(days=rng.randint(1, 90))
                cdate = odate + datetime.timedelta(days=rng.randint(15, 75))
                rdate = sdate + datetime.timedelta(days=rng.randint(1, 30))
                rflag = "R" if sdate < datetime.date(1995, 6, 1) and ln % 2 == 0 else ("A" if sdate < datetime.date(1995, 6, 1) else "N")
                lstat = "F" if sdate < datetime.date(1995, 6, 1) else "O"
                instr = "DELIVER IN PERSON" if ln % 2 == 0 else "COLLECT COD"
                smode = shipmodes[(o + ln) % len(shipmodes)]
                tot += ext * (1 - disc) * (1 + tax)
                li_rows.append((o, pk, sk, ln, f"{qty:.2f}", f"{ext:.2f}", f"{disc:.2f}", f"{tax:.2f}", rflag, lstat, sdate, cdate, rdate, instr, smode, "ok"))
            ost = "F" if o % 2 == 0 else "O"
            ocmt = "special express requests" if o % 17 == 0 else f"order comment {o}"
            order_rows.append((o, ck, ost, f"{tot:.2f}", odate, priorities[o % len(priorities)], f"Clerk#{o%100:09d}", 0, ocmt))

        with cur.copy("COPY orders FROM STDIN") as cp:
            for r in order_rows:
                cp.write_row(r)
        with cur.copy("COPY lineitem FROM STDIN") as cp:
            for r in li_rows:
                cp.write_row(r)
        cur.execute("ANALYZE")
    conn.commit()
    return len(li_rows)


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--scale", type=float, default=0.01)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()

    conn = h.connect(args.db, table_am=table_am)
    try:
        t_ld = time.time()
        li_rows = populate_tpch(conn, "tpch_target", table_am, args.scale)
        load_sec = time.time() - t_ld
        print(f"Loaded TPC-H target ({table_am}): {li_rows} lineitem rows in {load_sec:.2f}s")

        if do_diff:
            populate_tpch(conn, "tpch_ref", ref_am, args.scale)

        timings = {}
        failures = []
        non_empty = 0

        for qname, qsql in TPCH_QUERIES.items():
            try:
                with conn.cursor() as cur:
                    cur.execute("SET search_path TO tpch_target")
                    ts = time.perf_counter()
                    cur.execute(qsql)
                    target_rows = cur.fetchall()
                    ms = round((time.perf_counter() - ts) * 1000.0, 2)
                conn.commit()
                timings[qname] = ms
                if target_rows:
                    non_empty += 1

                if do_diff:
                    with conn.cursor() as cur:
                        cur.execute("SET search_path TO tpch_ref")
                        cur.execute(qsql)
                        ref_rows = cur.fetchall()
                    conn.commit()
                    ok, reason = h.diff_rows(ref_rows, target_rows, ordered=False, float_digits=2)
                    if not ok:
                        failures.append(f"{qname} {table_am}!={ref_am}: {reason}")
                        print(f"[FAIL] {qname}: {reason}")
                        continue
                print(f"[PASS] {qname}: {ms:7.2f} ms | rows={len(target_rows)}")
            except Exception as exc:
                conn.rollback()
                failures.append(f"{qname} error: {exc}")
                print(f"[FAIL] {qname}: {exc}")

        total_ms = round(sum(timings.values()), 1)
        metrics = {
            "scale": args.scale,
            "lineitem_rows": li_rows,
            "queries_run": len(TPCH_QUERIES),
            "queries_passed": len(TPCH_QUERIES) - len(failures),
            "non_empty_queries": non_empty,
            "total_query_ms": total_ms,
            "differential_checked": do_diff,
            "per_query_ms": timings,
        }

        if failures:
            h.write_result(args.out, "12_tpch_analytics", "Layer 5: OLAP & HTAP", "FAIL", t0, failures[0], metrics)
            return 1

        summary = (
            f"All 22/22 TPC-H queries passed ({total_ms}ms total, {non_empty}/22 non-empty)"
            + (f" with exact {table_am}=={ref_am} parity" if do_diff else "")
        )
        print("PASS:", summary)
        h.write_result(args.out, "12_tpch_analytics", "Layer 5: OLAP & HTAP", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
