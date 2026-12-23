#!/usr/bin/env python3
"""Layer 1 — Standard sqllogictest (.test) runner with differential AM & GUC verification."""

import argparse
import glob
import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def format_slt_val(val, col_type: str) -> str:
    if val is None:
        return "NULL"
    if col_type == "I":
        if isinstance(val, bool):
            return "1" if val else "0"
        return str(int(val))
    if col_type == "R":
        return f"{float(val):.3f}"
    if isinstance(val, bool):
        return "true" if val else "false"
    s = str(val)
    return "(empty)" if s == "" else s


def parse_slt_file(path: str):
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    records = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line or line.startswith("#"):
            i += 1
            continue
        if line.startswith(("skipif ", "onlyif ")):
            cond_kind, target = line.split(None, 1)
            i += 1
            records.append(("cond", cond_kind, target.strip()))
            continue
        if line.startswith("hash-threshold "):
            i += 1
            continue
        if line.startswith("statement "):
            expect = line.split(None, 1)[1].strip()
            i += 1
            sql_lines = []
            while i < n and lines[i].strip() != "":
                sql_lines.append(lines[i])
                i += 1
            records.append(("statement", expect, "\n".join(sql_lines)))
            continue
        if line.startswith("query "):
            parts = line.split()
            col_types = parts[1]
            sort_mode = parts[2] if len(parts) > 2 else "nosort"
            i += 1
            sql_lines = []
            while i < n and lines[i].strip() != "----" and lines[i].strip() != "":
                sql_lines.append(lines[i])
                i += 1
            expected = []
            if i < n and lines[i].strip() == "----":
                i += 1
                while i < n and lines[i].strip() != "":
                    expected.append(lines[i])
                    i += 1
            records.append(("query", col_types, sort_mode, "\n".join(sql_lines), expected))
            continue
        i += 1
    return records


def execute_corpus_on_schema(conn, schema_name: str, table_am: str, guc_override, files: list):
    stats = {"statements": 0, "queries": 0, "failures": []}
    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")
        cur.execute(f"CREATE SCHEMA {schema_name}")
        cur.execute(f"SET search_path TO {schema_name}")
        cur.execute(f"SET default_table_access_method = '{table_am}'")
        if guc_override:
            gk, gv = guc_override
            cur.execute(f"SET {gk} = '{gv}'")
    conn.commit()

    query_outputs = {}
    for fpath in files:
        fname = os.path.basename(fpath)
        recs = parse_slt_file(fpath)
        skip_next = False
        qidx = 0
        for rec in recs:
            if rec[0] == "cond":
                _, kind, target = rec
                is_pg = target.lower() in ("postgresql", "postgres")
                if (kind == "skipif" and is_pg) or (kind == "onlyif" and not is_pg):
                    skip_next = True
                continue
            if skip_next:
                skip_next = False
                continue

            if rec[0] == "statement":
                _, expect, sql = rec
                stats["statements"] += 1
                try:
                    with conn.cursor() as cur:
                        cur.execute(sql)
                    conn.commit()
                    if expect == "error":
                        stats["failures"].append(f"{fname}: statement unexpectedly succeeded: {sql[:120]}")
                except Exception as exc:
                    conn.rollback()
                    if expect == "ok":
                        stats["failures"].append(f"{fname}: statement failed ({exc}): {sql[:120]}")
            elif rec[0] == "query":
                _, col_types, sort_mode, sql, expected = rec
                stats["queries"] += 1
                qidx += 1
                key = f"{fname}#Q{qidx}"
                try:
                    with conn.cursor() as cur:
                        cur.execute(sql)
                        rows = cur.fetchall()
                    conn.commit()
                except Exception as exc:
                    conn.rollback()
                    stats["failures"].append(f"{key} execution error ({exc}): {sql[:120]}")
                    continue

                flat_rows = []
                for r in rows:
                    formatted = [format_slt_val(v, col_types[min(idx, len(col_types) - 1)]) for idx, v in enumerate(r)]
                    flat_rows.append(formatted)

                if sort_mode == "rowsort":
                    flat_rows.sort(key=lambda r: " ".join(r))
                    flat = [v for r in flat_rows for v in r]
                elif sort_mode == "valuesort":
                    flat = sorted(v for r in flat_rows for v in r)
                else:
                    flat = [v for r in flat_rows for v in r]

                row_lines = [" ".join(r) for r in flat_rows]
                query_outputs[key] = flat

                if len(expected) == 1 and "values hashing to" in expected[0]:
                    parts = expected[0].split()
                    exp_count = int(parts[0])
                    exp_hash = parts[-1]
                    got_hash = hashlib.md5(("\n".join(flat) + "\n").encode("utf-8")).hexdigest()
                    if len(flat) != exp_count or got_hash != exp_hash:
                        stats["failures"].append(
                            f"{key} hash mismatch: expected {exp_count}/{exp_hash}, got {len(flat)}/{got_hash}"
                        )
                elif expected != flat and expected != row_lines:
                    stats["failures"].append(
                        f"{key} mismatch: expected={expected[:8]!r} (len {len(expected)}), got_rows={row_lines[:8]!r} (len {len(row_lines)})"
                    )
    return stats, query_outputs


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--corpus", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()
    alt_guc = h.get_alt_guc()

    files = sorted(glob.glob(os.path.join(args.corpus, "**", "*.test"), recursive=True))
    if not files:
        h.write_result(args.out, "01_sqllogictest", "Layer 1: SQL Correctness", "FAIL", t0, "No .test corpus files found")
        return 1

    conn = h.connect(args.db, table_am=table_am)
    try:
        primary_stats, primary_out = execute_corpus_on_schema(conn, "slt_primary", table_am, None, files)
        diff_mismatches = []

        if do_diff:
            ref_stats, ref_out = execute_corpus_on_schema(conn, "slt_ref", ref_am, None, files)
            for k, val in primary_out.items():
                if k in ref_out and ref_out[k] != val:
                    diff_mismatches.append(f"{table_am}-vs-{ref_am} mismatch on {k}: {table_am}={val[:6]} {ref_am}={ref_out[k][:6]}")
            for f in ref_stats["failures"]:
                diff_mismatches.append(f"[{ref_am} ref failure] {f}")

        if alt_guc:
            guc_stats, guc_out = execute_corpus_on_schema(conn, "slt_alt_guc", table_am, alt_guc, files)
            for k, val in primary_out.items():
                if k in guc_out and guc_out[k] != val:
                    diff_mismatches.append(f"alt-guc ({alt_guc[0]}={alt_guc[1]}) mismatch on {k}")
            for f in guc_stats["failures"]:
                diff_mismatches.append(f"[alt-guc failure] {f}")

        all_failures = primary_stats["failures"] + diff_mismatches
        metrics = {
            "test_files": len(files),
            "statements": primary_stats["statements"],
            "queries": primary_stats["queries"],
            "differential_am": do_diff,
            "alt_guc_checked": bool(alt_guc),
            "failures": len(all_failures),
            "sample_failures": all_failures[:10],
        }
        if all_failures:
            for msg in all_failures[:25]:
                print("FAIL:", msg)
            h.write_result(
                args.out,
                "01_sqllogictest",
                "Layer 1: SQL Correctness",
                "FAIL",
                t0,
                f"{len(all_failures)} sqllogictest/differential failures across {primary_stats['queries']} queries",
                metrics,
            )
            return 1

        extras = []
        if do_diff:
            extras.append(f"{table_am}=={ref_am}")
        if alt_guc:
            extras.append(f"{alt_guc[0]}={alt_guc[1]}")
        extra_str = f" with exact {' + '.join(extras)} parity" if extras else ""
        summary = f"All {primary_stats['queries']} queries & {primary_stats['statements']} statements passed{extra_str}"
        print("PASS:", summary)
        h.write_result(args.out, "01_sqllogictest", "Layer 1: SQL Correctness", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
