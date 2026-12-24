#!/usr/bin/env python3
"""Shared Python helpers for pg-engine-verify suites."""

import datetime
import decimal
import json
import math
import os
import statistics
import time
from typing import Any, List, Optional, Sequence, Tuple

import psycopg


def get_conn_params(dbname: Optional[str] = None) -> dict:
    params = {
        "host": os.environ.get("PGHOST", "127.0.0.1"),
        "port": int(os.environ.get("PGPORT", "5432")),
        "user": os.environ.get("PGUSER", "postgres"),
        "dbname": dbname or os.environ.get("PGDATABASE", "postgres"),
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
    }
    hostaddr = os.environ.get("PGHOSTADDR", "").strip()
    if hostaddr:
        params["hostaddr"] = hostaddr
    sslmode = os.environ.get("PGSSLMODE", "").strip()
    if sslmode:
        params["sslmode"] = sslmode
    pw = os.environ.get("PGPASSWORD", "")
    if pw:
        params["password"] = pw
    return params


def write_jdk_hosts_file(path: str) -> Optional[str]:
    """Write a JVM -Djdk.net.hosts.file mapping PGHOST -> PGHOSTADDR for SNI routing."""
    host = os.environ.get("PGHOST", "").strip()
    hostaddr = os.environ.get("PGHOSTADDR", "").strip()
    if not host or not hostaddr or host == hostaddr:
        return None
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{hostaddr} {host}\n")
    return path


def connect(dbname: Optional[str] = None, autocommit: bool = False, table_am: Optional[str] = None):
    conn = psycopg.connect(**get_conn_params(dbname), autocommit=autocommit)
    am = table_am if table_am is not None else os.environ.get("TABLE_AM", "")
    if am:
        with conn.cursor() as cur:
            cur.execute(f"SET default_table_access_method = '{am}'")
        if not autocommit:
            conn.commit()
    return conn


def get_table_am() -> str:
    return os.environ.get("TABLE_AM", "heap")


def get_reference_am() -> str:
    return os.environ.get("REFERENCE_AM", "heap")


def is_differential_enabled() -> bool:
    return get_table_am() != get_reference_am()


def get_alt_guc() -> Optional[Tuple[str, str]]:
    raw = os.environ.get("DIFF_ALT_GUC", "").strip()
    if not raw or "=" not in raw:
        return None
    k, v = raw.split("=", 1)
    return k.strip(), v.strip()


def run_maintenance(dbname: str, table_name: str) -> None:
    """Run configured maintenance SQL (defaults to VACUUM {table}) outside a transaction block."""
    tmpl = os.environ.get("MAINTENANCE_SQL", "").strip() or "VACUUM {table}"
    sql = tmpl.format(table=table_name)
    ac = connect(dbname, autocommit=True)
    try:
        with ac.cursor() as cur:
            cur.execute("SET search_path TO public")
            cur.execute("SET lock_timeout = '60s'")
            cur.execute(sql)
    finally:
        ac.close()


def get_table_disk_bytes(conn, table_name: str, use_custom_hook: bool = True) -> int:
    """Measure physical storage bytes using configured DISK_SIZE_SQL or pg_total_relation_size."""
    custom = os.environ.get("DISK_SIZE_SQL", "").strip() if use_custom_hook else ""
    sql = custom.format(table=table_name) if custom else f"SELECT pg_total_relation_size('{table_name}'::regclass)"
    with conn.cursor() as cur:
        cur.execute("SET search_path TO public")
        cur.execute(sql)
        row = cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def norm_val(v: Any, float_digits: int = 4) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, decimal.Decimal):
        if v.is_nan():
            return "NaN"
        return round(float(v), float_digits)
    if isinstance(v, float):
        if math.isnan(v):
            return "NaN"
        if math.isinf(v):
            return "Inf" if v > 0 else "-Inf"
        return round(v, float_digits)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return tuple(norm_val(x, float_digits) for x in v)
    return str(v)


def normalize_rows(rows: Sequence[Sequence[Any]], ordered: bool = False, float_digits: int = 4) -> List[Tuple[Any, ...]]:
    out = [tuple(norm_val(c, float_digits) for c in r) for r in rows]
    if not ordered:
        out.sort(key=lambda r: tuple((0 if x is None else 1, str(type(x).__name__), str(x)) for x in r))
    return out


def diff_rows(
    expected: Sequence[Sequence[Any]],
    actual: Sequence[Sequence[Any]],
    ordered: bool = False,
    float_digits: int = 4,
) -> Tuple[bool, str]:
    ne = normalize_rows(expected, ordered=ordered, float_digits=float_digits)
    na = normalize_rows(actual, ordered=ordered, float_digits=float_digits)
    if ne == na:
        return True, ""
    msg = f"row count expected={len(ne)} actual={len(na)}"
    for i in range(min(len(ne), len(na))):
        if ne[i] != na[i]:
            msg += f"; first mismatch at row {i}: expected={ne[i]!r} actual={na[i]!r}"
            break
    return False, msg


def percentile(samples: Sequence[float], pct: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def latency_stats_ms(samples_ms: Sequence[float]) -> dict:
    if not samples_ms:
        return {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    return {
        "count": len(samples_ms),
        "avg_ms": round(statistics.mean(samples_ms), 3),
        "p50_ms": round(percentile(samples_ms, 50), 3),
        "p95_ms": round(percentile(samples_ms, 95), 3),
        "p99_ms": round(percentile(samples_ms, 99), 3),
        "max_ms": round(max(samples_ms), 3),
    }


def write_result(
    out_json: str,
    suite_id: str,
    layer: str,
    status: str,
    start_time: float,
    summary: str,
    metrics: Optional[dict] = None,
) -> None:
    payload = {
        "suite_id": suite_id,
        "layer": layer,
        "status": status,
        "duration_sec": round(time.time() - start_time, 3),
        "summary": summary,
        "metrics": metrics or {},
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
