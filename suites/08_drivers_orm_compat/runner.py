#!/usr/bin/env python3
"""Layer 3 — Real-World Drivers, ORMs, Wire Protocol & Backup/Restore Compatibility."""

import argparse
import datetime
import decimal
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import sqlalchemy as sa
from sqlalchemy import ForeignKey, Integer, Numeric, String, create_engine, inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def test_psycopg_v3(dbname: str, table_am: str):
    conn = h.connect(dbname, table_am=table_am)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE drv_types (
                    id INT PRIMARY KEY,
                    u UUID NOT NULL,
                    amt NUMERIC(14, 4),
                    ts TIMESTAMPTZ,
                    raw BYTEA,
                    doc JSONB,
                    arr INT[],
                    note TEXT
                )
                """
            )
        conn.commit()

        sample_uuid = uuid.uuid4()
        sample_ts = datetime.datetime(2026, 6, 15, 12, 30, 45, tzinfo=datetime.timezone.utc)
        sample_bytes = b"\x00\x01\x02pg-binary-test\xff\xfe"

        with conn.cursor(binary=True) as cur:
            cur.execute(
                "INSERT INTO drv_types VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (1, sample_uuid, decimal.Decimal("12345.6789"), sample_ts, sample_bytes, '{"k":"v","n":7}', [1, 2, 3], "prepared-bin"),
                prepare=True,
            )
            cur.execute(
                "INSERT INTO drv_types VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (2, uuid.uuid4(), decimal.Decimal("-0.0001"), sample_ts, b"abc", '{"k":"v2"}', [9, 8], "prepared-2"),
                prepare=True,
            )
        conn.commit()

        with conn.cursor() as cur:
            with cur.copy("COPY drv_types (id, u, amt, ts, raw, doc, arr, note) FROM STDIN") as cp:
                for i in range(3, 503):
                    cp.write_row((i, uuid.uuid4(), decimal.Decimal(f"{i}.5000"), sample_ts, b"bulk", f'{{"i":{i}}}', [i, i + 1], f"copy-{i}"))
        conn.commit()

        with conn.cursor(name="drv_srv_cur", binary=True) as cur:
            cur.itersize = 100
            cur.execute("SELECT id, u, amt, raw, arr, note FROM drv_types ORDER BY id")
            rows = cur.fetchall()
        conn.commit()
        assert len(rows) == 502, f"expected 502 rows, got {len(rows)}"
        assert rows[0][1] == sample_uuid and rows[0][2] == decimal.Decimal("12345.6789") and bytes(rows[0][3]) == sample_bytes

        c_listen = h.connect(dbname, autocommit=True)
        try:
            c_listen.execute("LISTEN pg_compat_chan")
            conn.execute("NOTIFY pg_compat_chan, 'hello-postgres'")
            conn.commit()
            notifs = list(c_listen.notifies(timeout=2.0, stop_after=1))
            assert len(notifs) == 1 and notifs[0].payload == "hello-postgres", f"LISTEN/NOTIFY failed: {notifs}"
        finally:
            c_listen.close()
    finally:
        conn.close()


def test_sqlalchemy_orm_and_migrations(dbname: str):
    params = h.get_conn_params(dbname)
    q = {}
    if params.get("hostaddr"):
        q["hostaddr"] = params["hostaddr"]
    if params.get("sslmode"):
        q["sslmode"] = params["sslmode"]
    if params["host"].startswith("/"):
        q["host"] = params["host"]
        url = sa.URL.create("postgresql+psycopg", username=params["user"], password=params.get("password"), port=params["port"], database=dbname, query=q)
    else:
        url = sa.URL.create("postgresql+psycopg", username=params["user"], password=params.get("password"), host=params["host"], port=params["port"], database=dbname, query=q or None)

    engine = create_engine(url)
    try:
        class Base(DeclarativeBase):
            pass

        class Org(Base):
            __tablename__ = "orm_orgs"
            id: Mapped[int] = mapped_column(Integer, primary_key=True)
            name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
            members: Mapped[list["Member"]] = relationship(back_populates="org")

        class Member(Base):
            __tablename__ = "orm_members"
            id: Mapped[int] = mapped_column(Integer, primary_key=True)
            org_id: Mapped[int] = mapped_column(ForeignKey("orm_orgs.id"), nullable=False, index=True)
            email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
            spend: Mapped[decimal.Decimal] = mapped_column(Numeric(12, 2), default=decimal.Decimal("0.00"))
            org: Mapped["Org"] = relationship(back_populates="members")

        Base.metadata.create_all(engine)

        with Session(engine) as sess:
            o1 = Org(id=1, name="Acme Labs")
            o2 = Org(id=2, name="Globex Systems")
            sess.add_all([
                o1, o2,
                Member(id=1, org=o1, email="a@acme.example", spend=decimal.Decimal("120.50")),
                Member(id=2, org=o1, email="b@acme.example", spend=decimal.Decimal("79.50")),
                Member(id=3, org=o2, email="c@globex.example", spend=decimal.Decimal("500.00")),
            ])
            sess.commit()

        with Session(engine) as sess:
            rows = sess.execute(
                select(Org.name, sa.func.sum(Member.spend)).join(Member).group_by(Org.name).order_by(Org.name)
            ).all()
            assert [(r[0], float(r[1])) for r in rows] == [("Acme Labs", 200.0), ("Globex Systems", 500.0)], f"ORM join mismatch: {rows}"

        insp = inspect(engine)
        tables = set(insp.get_table_names())
        assert "orm_orgs" in tables and "orm_members" in tables, f"Reflection missing tables: {tables}"
        fks = insp.get_foreign_keys("orm_members")
        assert len(fks) == 1 and fks[0]["referred_table"] == "orm_orgs", f"FK reflection failed: {fks}"
        pks = insp.get_pk_constraint("orm_members")
        assert pks["constrained_columns"] == ["id"], f"PK reflection failed: {pks}"

        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orm_members ADD COLUMN tier VARCHAR(20)"))
            conn.execute(text("UPDATE orm_members SET tier = CASE WHEN spend >= 200 THEN 'pro' ELSE 'std' END"))
            conn.execute(text("ALTER TABLE orm_members ALTER COLUMN tier SET NOT NULL"))
        with engine.connect() as conn:
            tiers = conn.execute(text("SELECT id, tier FROM orm_members ORDER BY id")).all()
            assert tiers == [(1, "std"), (2, "std"), (3, "pro")], f"DDL migration mismatch: {tiers}"
    finally:
        engine.dispose()


def compute_db_table_hashes(dbname: str, tables: list) -> dict:
    hashes = {}
    conn = h.connect(dbname)
    try:
        with conn.cursor() as cur:
            for t in tables:
                cur.execute(f"SELECT * FROM {t} ORDER BY 1")
                hasher = hashlib.sha256()
                cnt = 0
                for row in cur.fetchall():
                    cnt += 1
                    hasher.update(repr(h.norm_val(row)).encode("utf-8") + b"\n")
                hashes[t] = (cnt, hasher.hexdigest())
    finally:
        conn.close()
    return hashes


def test_pg_dump_restore_roundtrip(dbname: str, restore_db: str):
    tables = ["drv_types", "orm_orgs", "orm_members"]
    before = compute_db_table_hashes(dbname, tables)

    tmp_dir = tempfile.mkdtemp(prefix="pg_engine_dump_")
    try:
        dump_file = os.path.join(tmp_dir, "backup.dump")
        env = os.environ.copy()
        p_dump = subprocess.run(
            ["pg_dump", "-h", env.get("PGHOST", "127.0.0.1"), "-p", env.get("PGPORT", "5432"), "-U", env.get("PGUSER", "postgres"), "-Fc", "-f", dump_file, dbname],
            env=env,
            capture_output=True,
            text=True,
        )
        if p_dump.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {p_dump.stderr}")

        p_res = subprocess.run(
            ["pg_restore", "-h", env.get("PGHOST", "127.0.0.1"), "-p", env.get("PGPORT", "5432"), "-U", env.get("PGUSER", "postgres"), "-d", restore_db, "--no-owner", "--no-privileges", dump_file],
            env=env,
            capture_output=True,
            text=True,
        )
        after = compute_db_table_hashes(restore_db, tables)
        if before != after:
            raise RuntimeError(f"pg_dump/pg_restore SHA-256 mismatch! before={before} after={after} stderr={p_res.stderr[:300]}")
        return {"tables_verified": len(tables), "dump_bytes": os.path.getsize(dump_file)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_go_pgx(go_bin: str, dbname: str) -> str:
    if not (go_bin and os.path.isfile(go_bin) and os.access(go_bin, os.X_OK)):
        return "skipped (binary not built)"
    host = os.environ.get("PGHOST_TCP", os.environ.get("PGHOST", "127.0.0.1"))
    sslmode = os.environ.get("PGSSLMODE", "").strip() or "prefer"
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")
    pw = os.environ.get("PGPASSWORD", "")
    from urllib.parse import quote
    if host.startswith("/"):
        dsn = f"postgres://{quote(user, safe='')}@/{quote(dbname, safe='')}?host={quote(host, safe='')}&port={port}"
    else:
        auth = f"{quote(user, safe='')}:{quote(pw, safe='')}@" if pw else f"{quote(user, safe='')}@"
        dsn = f"postgres://{auth}{host}:{port}/{quote(dbname, safe='')}?sslmode={quote(sslmode, safe='')}"
    try:
        proc = subprocess.run([go_bin, dsn], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"go_pgx_test timed out after 60s connecting to {host}:{port}/{dbname}")
    if proc.returncode != 0:
        sock_host = os.environ.get("PGHOST", "")
        if sock_host.startswith("/") and sock_host != host:
            dsn2 = f"postgres://{user}@/{dbname}?host={sock_host}&port={port}"
            proc2 = subprocess.run([go_bin, dsn2], capture_output=True, text=True, timeout=60)
            if proc2.returncode == 0:
                print(proc2.stdout.strip())
                return "PASS (unix socket)"
            raise RuntimeError(f"go_pgx_test failed: {proc.stderr} | {proc2.stderr}")
        raise RuntimeError(f"go_pgx_test failed: {proc.stderr or proc.stdout}")
    print(proc.stdout.strip())
    return "PASS"


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--restore-db", required=True)
    ap.add_argument("--go-bin", default="")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    results = {}
    failures = []

    for name, fn in [
        ("psycopg3_wire_copy_notify", lambda: test_psycopg_v3(args.db, table_am)),
        ("sqlalchemy2_orm_reflect_ddl", lambda: test_sqlalchemy_orm_and_migrations(args.db)),
        ("pg_dump_restore_sha256", lambda: test_pg_dump_restore_roundtrip(args.db, args.restore_db)),
        ("go_pgx_v5", lambda: test_go_pgx(args.go_bin, args.db)),
    ]:
        try:
            r = fn()
            results[name] = r if r is not None else "PASS"
            print(f"[PASS] {name}: {results[name]}")
        except Exception as exc:
            msg = re.sub(r"://([^:@/\s]+):[^@/\s]+@", r"://\1:***@", str(exc))
            results[name] = f"FAIL: {msg}"
            failures.append(f"{name}: {msg}")
            print(f"[FAIL] {name}: {msg}")

    if failures:
        h.write_result(args.out, "08_drivers_orm_compat", "Layer 3: Drivers & Ecosystem", "FAIL", t0, failures[0], results)
        return 1

    summary = f"psycopg3, SQLAlchemy 2 + reflection/DDL, pg_dump/pg_restore SHA-256 parity, Go pgx ({results['go_pgx_v5']})"
    h.write_result(args.out, "08_drivers_orm_compat", "Layer 3: Drivers & Ecosystem", "PASS", t0, summary, results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
