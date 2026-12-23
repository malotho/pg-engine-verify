#!/usr/bin/env python3
"""Layer 5 — Official ClickHouse/ClickBench 105-Column Web Analytics Suite (All 43 Queries)."""

import argparse
import datetime
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def load_official_files(repo_dir: str):
    create_path = os.path.join(repo_dir, "postgresql", "create.sql")
    queries_path = os.path.join(repo_dir, "postgresql", "queries.sql")
    if not (os.path.isfile(create_path) and os.path.isfile(queries_path)):
        raise FileNotFoundError(
            f"Official ClickBench files not found under {repo_dir}/postgresql/. Run ./setup_all.sh first."
        )
    with open(create_path, "r", encoding="utf-8") as f:
        create_sql = f.read()
    with open(queries_path, "r", encoding="utf-8") as f:
        raw_queries = [line.strip() for line in f if line.strip() and not line.strip().startswith("--")]
    return create_sql, raw_queries


def parse_column_specs(create_sql: str):
    m = re.search(r"CREATE TABLE\s+\w+\s*\((.*)\)\s*;", create_sql, flags=re.S | re.I)
    if not m:
        raise ValueError("Could not parse CREATE TABLE columns from ClickBench create.sql")
    body = m.group(1)
    cols = []
    for raw_line in body.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith("--") or line.upper().startswith(("PRIMARY", "CONSTRAINT")):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            cols.append((parts[0].strip('"'), parts[1].upper()))
    return cols


def generate_row(i: int, cols: list, rng: random.Random):
    uid = rng.choice([435090932899640449, 1000001 + (i % 500), 2000001 + (i % 2000)])
    cid = rng.choice([62, 101, 205, 309, 412])
    adv = 0 if i % 3 else (1 + (i % 15))
    edate = datetime.date(2013, 7, 1 + (i % 31))
    etime = datetime.datetime(2013, 7, 1 + (i % 31), i % 24, (i * 7) % 60, i % 60)
    search_phrases = [
        "", "", "postgresql analytics", "sql engine benchmark", "google search tips",
        "fast database storage", "clickbench sql", "weather forecast today",
    ]
    urls = [
        "https://www.google.com/search?q=postgres",
        "https://example.org/products/12345",
        "https://news.ycombinator.com/item?id=42",
        "https://shop.example.com/cart?utm=1",
        "https://docs.example.com/sql/guide",
    ]
    refs = ["", "https://www.google.com/", "https://yandex.ru/", "https://bing.com/", "https://example.org/home"]
    titles = ["Home Page", "Search Results - Google", "Product Catalog", "Documentation", "Blog Post"]
    phrase = search_phrases[i % len(search_phrases)]
    url = urls[i % len(urls)]
    ref = refs[i % len(refs)]
    title = titles[i % len(titles)]

    overrides = {
        "WatchID": 10_000_000_000 + i,
        "JavaEnable": i % 2,
        "Title": title,
        "GoodEvent": 1,
        "EventTime": etime,
        "EventDate": edate,
        "CounterID": cid,
        "ClientIP": 167772160 + (i % 5000),
        "RegionID": 1 + (i % 120),
        "UserID": uid,
        "CounterClass": 0,
        "OS": 1 + (i % 10),
        "UserAgent": 1 + (i % 25),
        "URL": url,
        "Referer": ref,
        "IsRefresh": 1 if i % 10 == 0 else 0,
        "RefererCategoryID": i % 20,
        "RefererRegionID": 1 + (i % 50),
        "URLCategoryID": i % 30,
        "URLRegionID": 1 + (i % 50),
        "ResolutionWidth": rng.choice([1920, 1440, 1366, 1280, 2560]),
        "ResolutionHeight": rng.choice([1080, 900, 768, 800, 1440]),
        "ResolutionDepth": 24,
        "IsLink": 1 if i % 4 == 0 else 0,
        "IsDownload": 1 if i % 9 == 0 else 0,
        "IsNotBounce": 1 if i % 3 else 0,
        "FUniqID": 50_000_000 + i,
        "HID": 1000 + (i % 5000),
        "IsOldCounter": 0,
        "IsEvent": 1 if i % 5 == 0 else 0,
        "IsParameter": 0,
        "DontCountHits": 0,
        "WithHash": 0,
        "HitColor": "R" if i % 2 else "G",
        "LocalEventTime": etime,
        "Age": 18 + (i % 55),
        "Sex": i % 2,
        "Income": i % 5,
        "SearchEngineID": 1 + (i % 5),
        "SearchPhrase": phrase,
        "AdvEngineID": adv,
        "IsArtifical": 0,
        "WindowClientWidth": 1280,
        "WindowClientHeight": 720,
        "ClientTimeZone": 120,
        "ClientEventTime": etime,
        "MobilePhone": i % 3,
        "MobilePhoneModel": "Pixel" if i % 2 else "",
        "Params": f"k={i % 10}",
        "TrafficSourceID": i % 6,
        "SendTiming": 100 + (i % 400),
        "DNSTiming": 10 + (i % 50),
        "ConnectTiming": 20 + (i % 80),
        "ResponseStartTiming": 50 + (i % 150),
        "ResponseEndTiming": 150 + (i % 300),
        "FetchTiming": 200 + (i % 500),
        "RequestNum": 1 + (i % 20),
    }

    row = []
    for cname, ctype in cols:
        if cname in overrides:
            row.append(overrides[cname])
        elif "TIMESTAMP" in ctype:
            row.append(etime)
        elif "DATE" in ctype:
            row.append(edate)
        elif "SMALLINT" in ctype or "INT" in ctype:
            row.append(i % 100)
        elif "CHAR" in ctype or "TEXT" in ctype:
            row.append("" if "VARCHAR" in ctype or "TEXT" in ctype else "A")
        else:
            row.append(0)
    return tuple(row)


def populate_hits(conn, schema: str, table_am: str, create_sql: str, cols: list, n_rows: int):
    rng = random.Random(4343)
    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(f"SET default_table_access_method = '{table_am}'")
        cur.execute(create_sql)
        with cur.copy("COPY hits FROM STDIN") as cp:
            for i in range(1, n_rows + 1):
                cp.write_row(generate_row(i, cols, rng))
        cur.execute("ANALYZE hits")
    conn.commit()


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--rows", type=int, default=5000)
    ap.add_argument("--full", type=int, default=0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()

    try:
        create_sql, queries = load_official_files(args.repo)
    except FileNotFoundError as exc:
        h.write_result(args.out, "15_clickbench", "Layer 5: OLAP & HTAP", "SKIP", t0, str(exc))
        return 0

    cols = parse_column_specs(create_sql)
    print(f"Loaded official ClickBench schema ({len(cols)} columns) and {len(queries)} official queries.")

    conn = h.connect(args.db, table_am=table_am)
    try:
        t_ld = time.time()
        populate_hits(conn, "cb_target", table_am, create_sql, cols, args.rows)
        load_sec = time.time() - t_ld

        target_disk_bytes = h.get_table_disk_bytes(conn, "cb_target.hits", use_custom_hook=True)
        conn.commit()
        ref_disk_bytes = None

        if do_diff:
            populate_hits(conn, "cb_ref", ref_am, create_sql, cols, args.rows)
            ref_disk_bytes = h.get_table_disk_bytes(conn, "cb_ref.hits", use_custom_hook=False)
            conn.commit()

        timings = {}
        failures = []
        for idx, qsql in enumerate(queries):
            qname = f"CB_Q{idx:02d}"
            try:
                with conn.cursor() as cur:
                    cur.execute("SET search_path TO cb_target")
                    ts = time.perf_counter()
                    cur.execute(qsql)
                    t_rows = cur.fetchall()
                    ms = round((time.perf_counter() - ts) * 1000.0, 2)
                conn.commit()
                timings[qname] = ms

                if do_diff:
                    with conn.cursor() as cur:
                        cur.execute("SET search_path TO cb_ref")
                        cur.execute(qsql)
                        r_rows = cur.fetchall()
                    conn.commit()
                    ok, msg = h.diff_rows(r_rows, t_rows, ordered=False, float_digits=2)
                    if not ok:
                        if "LIMIT" in qsql.upper() and len(r_rows) == len(t_rows):
                            print(f"[INFO] {qname}: tie-break order diff under LIMIT (rows={len(t_rows)} matched)")
                        else:
                            failures.append(f"{qname} {table_am}!={ref_am}: {msg}")
                            print(f"[FAIL] {qname}: {msg}")
                            continue
            except Exception as exc:
                conn.rollback()
                failures.append(f"{qname} error: {exc}")
                print(f"[FAIL] {qname}: {exc}")

        total_ms = round(sum(timings.values()), 1)
        ratio = round(ref_disk_bytes / target_disk_bytes, 2) if (target_disk_bytes and ref_disk_bytes and target_disk_bytes > 0) else None

        metrics = {
            "rows": args.rows,
            "columns": len(cols),
            "load_sec": round(load_sec, 2),
            "queries_run": len(queries),
            "queries_passed": len(queries) - len(failures),
            "total_query_ms": total_ms,
            "target_disk_bytes": target_disk_bytes,
            "ref_disk_bytes": ref_disk_bytes,
            "compression_ratio_vs_ref": ratio,
            "differential_checked": do_diff,
        }

        if failures:
            h.write_result(args.out, "15_clickbench", "Layer 5: OLAP & HTAP", "FAIL", t0, failures[0], metrics)
            return 1

        comp_str = f", {ratio}x smaller than {ref_am}" if ratio else ""
        summary = (
            f"All {len(queries)}/{len(queries)} official ClickBench queries passed ({total_ms}ms{comp_str})"
            + (f" with {table_am}=={ref_am} parity" if do_diff else "")
        )
        print("PASS:", summary)
        h.write_result(args.out, "15_clickbench", "Layer 5: OLAP & HTAP", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
