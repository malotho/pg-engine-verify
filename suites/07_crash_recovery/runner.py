#!/usr/bin/env python3
"""Layer 2 — Real SIGKILL (kill -9) Crash & Power-Loss Recovery Suite.

Spins up an isolated temporary PostgreSQL cluster, fires real SIGKILL mid-OLTP,
mid-CHECKPOINT, mid-DDL, and mid-maintenance, restarts after every crash, and verifies:
  - 100% of acknowledged commits survived (Durability)
  - 0% of uncommitted poisoned rows leaked (Atomicity)
  - Exact B-tree index-scan vs sequential-scan parity + REINDEX verification
  - pg_amcheck structural verification when contrib/amcheck is installed
"""

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def kill_postmaster_and_children(pgdata: str) -> int:
    pidfile = os.path.join(pgdata, "postmaster.pid")
    if not os.path.isfile(pidfile):
        return 0
    with open(pidfile, "r", encoding="utf-8") as f:
        pm_pid = int(f.readline().strip())

    killed = 0
    try:
        out = subprocess.check_output(["pgrep", "-P", str(pm_pid)], text=True).strip()
        child_pids = [int(x) for x in out.splitlines() if x.strip().isdigit()]
    except Exception:
        child_pids = []

    for pid in child_pids + [pm_pid]:
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except ProcessLookupError:
            pass
    for _ in range(50):
        try:
            os.kill(pm_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    return killed


_ENV_LOCK = threading.Lock()


def connect_local(sockdir: str, port: int, dbname: str = "postgres", autocommit: bool = False):
    # Serialize env scrubbing across worker threads so libpq connects strictly over the local Unix socket.
    with _ENV_LOCK:
        saved = {}
        for k in ("PGHOST", "PGHOSTADDR", "PGSSLMODE", "PGPASSWORD", "PGPORT", "PGUSER"):
            if k in os.environ:
                saved[k] = os.environ.pop(k)
        try:
            return psycopg.connect(host=sockdir, port=port, user="postgres", dbname=dbname, autocommit=autocommit)
        finally:
            os.environ.update(saved)


def start_cluster(pg_bin: str, pgdata: str, logfile: str):
    proc = subprocess.run(
        [os.path.join(pg_bin, "pg_ctl"), "-D", pgdata, "-l", logfile, "-w", "-t", "30", "start"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pg_ctl start failed after crash: {proc.stdout}\n{proc.stderr}")


def stop_cluster(pg_bin: str, pgdata: str):
    subprocess.run(
        [os.path.join(pg_bin, "pg_ctl"), "-D", pgdata, "-m", "immediate", "-w", "-t", "10", "stop"],
        capture_output=True,
        text=True,
    )


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg-bin", required=True)
    ap.add_argument("--table-am", default="heap")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    tmp_root = tempfile.mkdtemp(prefix="pg_engine_crash_")
    pgdata = os.path.join(tmp_root, "pgdata")
    sockdir = os.path.join(tmp_root, "sock")
    logfile = os.path.join(tmp_root, "postgres.log")
    port = int(os.environ.get("LOCAL_PGPORT", "55432")) + 47
    os.makedirs(sockdir, exist_ok=True)

    preload_libs = os.environ.get("PG_PRELOAD_LIBS", "").strip()
    extensions = [e.strip() for e in os.environ.get("PG_EXTENSIONS", "").split(",") if e.strip()]
    maint_tmpl = os.environ.get("MAINTENANCE_SQL", "").strip() or "VACUUM {table}"

    failures = []
    committed_ids = set()
    total_kills = 0
    rounds_ok = 0

    try:
        init_proc = subprocess.run(
            [os.path.join(args.pg_bin, "initdb"), "-D", pgdata, "--username=postgres", "--encoding=UTF8", "--locale=C", "--auth=trust"],
            capture_output=True,
            text=True,
        )
        if init_proc.returncode != 0:
            raise RuntimeError(f"initdb failed: {init_proc.stderr}")

        preload_line = f"shared_preload_libraries = '{preload_libs}'\n" if preload_libs else ""
        with open(os.path.join(pgdata, "postgresql.conf"), "a", encoding="utf-8") as cf:
            cf.write(
                f"\nlisten_addresses = ''\n"
                f"port = {port}\n"
                f"unix_socket_directories = '{sockdir}'\n"
                f"max_connections = 100\n"
                f"shared_buffers = 128MB\n"
                f"fsync = on\n"
                f"synchronous_commit = on\n"
                f"full_page_writes = on\n"
                f"{preload_line}"
            )

        start_cluster(args.pg_bin, pgdata, logfile)

        c = connect_local(sockdir, port, autocommit=True)
        with c.cursor() as cur:
            for ext in extensions:
                cur.execute(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')
            cur.execute(f"ALTER SYSTEM SET default_table_access_method = '{args.table_am}'")
            cur.execute("SELECT pg_reload_conf()")
            cur.execute(
                f"""
                CREATE TABLE crash_ledger (
                    id INT PRIMARY KEY,
                    round_no INT NOT NULL,
                    state TEXT NOT NULL,
                    payload TEXT NOT NULL
                ) USING {args.table_am}
                """
            )
            cur.execute("CREATE INDEX idx_crash_state ON crash_ledger (state, round_no)")
        c.close()

        next_id = 1
        lock = threading.Lock()

        for rnd in range(1, args.rounds + 1):
            print(f"--- Crash round {rnd}/{args.rounds} ---")
            stop_workers = threading.Event()

            def committed_writer():
                nonlocal next_id
                try:
                    cw = connect_local(sockdir, port, autocommit=False)
                except Exception:
                    return
                try:
                    while not stop_workers.is_set():
                        with lock:
                            rid = next_id
                            next_id += 1
                        try:
                            with cw.cursor() as cur:
                                cur.execute(
                                    "INSERT INTO crash_ledger VALUES (%s, %s, 'COMMITTED', %s)",
                                    (rid, rnd, f"ok-payload-{rid}-{'z'*40}"),
                                )
                            cw.commit()
                            with lock:
                                committed_ids.add(rid)
                        except Exception:
                            break
                finally:
                    try:
                        cw.close()
                    except Exception:
                        pass

            def uncommitted_poison_writer():
                try:
                    cu = connect_local(sockdir, port, autocommit=False)
                except Exception:
                    return
                try:
                    with cu.cursor() as cur:
                        for j in range(1, 200):
                            cur.execute(
                                "INSERT INTO crash_ledger VALUES (%s, %s, 'UNCOMMITTED_POISON', 'must_never_survive')",
                                (1_000_000 + rnd * 10000 + j, rnd),
                            )
                    stop_workers.wait(timeout=5.0)
                except Exception:
                    pass
                finally:
                    try:
                        cu.close()
                    except Exception:
                        pass

            def chaos_maintenance():
                try:
                    cm = connect_local(sockdir, port, autocommit=True)
                except Exception:
                    return
                try:
                    with cm.cursor() as cur:
                        if rnd == 2:
                            cur.execute("CHECKPOINT")
                        elif rnd >= 3:
                            cur.execute(maint_tmpl.format(table="crash_ledger"))
                            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_crash_r{rnd} ON crash_ledger (id) WHERE round_no = {rnd}")
                except Exception:
                    pass
                finally:
                    try:
                        cm.close()
                    except Exception:
                        pass

            threads = [
                threading.Thread(target=committed_writer),
                threading.Thread(target=committed_writer),
                threading.Thread(target=uncommitted_poison_writer),
                threading.Thread(target=chaos_maintenance),
            ]
            for t in threads:
                t.start()

            time.sleep(0.45)
            k = kill_postmaster_and_children(pgdata)
            total_kills += k
            stop_workers.set()
            for t in threads:
                t.join(timeout=3.0)

            print(f"SIGKILL fired ({k} processes killed; {len(committed_ids)} committed rows tracked). Recovering...")
            start_cluster(args.pg_bin, pgdata, logfile)

            chk = connect_local(sockdir, port, autocommit=False)
            try:
                with chk.cursor() as cur:
                    cur.execute("SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off;")
                    cur.execute("SELECT id, state FROM crash_ledger ORDER BY id")
                    seq_rows = cur.fetchall()
                chk.commit()

                with chk.cursor() as cur:
                    cur.execute("SET LOCAL enable_seqscan = off;")
                    cur.execute("SELECT id, state FROM crash_ledger WHERE id >= 0 ORDER BY id")
                    idx_rows = cur.fetchall()
                chk.commit()
            finally:
                chk.close()

            poison = [r for r in seq_rows if r[1] != "COMMITTED"]
            surviving_ids = {r[0] for r in seq_rows if r[1] == "COMMITTED"}
            missing = committed_ids - surviving_ids

            if poison:
                failures.append(f"Round {rnd}: ATOMICITY FAILURE — {len(poison)} uncommitted poison rows survived crash!")
            if missing:
                failures.append(f"Round {rnd}: DURABILITY FAILURE — {len(missing)} acknowledged commits LOST (sample {sorted(missing)[:5]})!")
            if seq_rows != idx_rows:
                failures.append(f"Round {rnd}: INDEX CORRUPTION — seqscan ({len(seq_rows)}) != indexscan ({len(idx_rows)})!")

            if not poison and not missing and seq_rows == idx_rows:
                rounds_ok += 1
                print(f"[PASS] Round {rnd} recovered cleanly: {len(surviving_ids)}/{len(committed_ids)} commits intact, 0 poison rows, seq==idx parity.")

        # Deep REINDEX + pg_amcheck verification
        amcheck_bin = os.path.join(args.pg_bin, "pg_amcheck")
        amcheck_note = "REINDEX + seq==idx parity clean"
        chk2 = connect_local(sockdir, port, autocommit=True)
        try:
            with chk2.cursor() as cur:
                cur.execute("REINDEX TABLE crash_ledger")
                cur.execute("SELECT COUNT(*) FROM crash_ledger WHERE id >= 0")
                reidx_cnt = cur.fetchone()[0]
                if reidx_cnt < len(committed_ids):
                    failures.append(f"Post-REINDEX row loss: {reidx_cnt} < {len(committed_ids)}")
                cur.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'amcheck'")
                has_amcheck_ext = cur.fetchone() is not None
        finally:
            chk2.close()

        if has_amcheck_ext and os.path.isfile(amcheck_bin):
            cmd = [amcheck_bin, "-h", sockdir, "-p", str(port), "-U", "postgres", "--install-missing"]
            if args.table_am != "heap":
                cmd.extend(["-i", "public.*crash_ledger*", "--parent-check", "--rootdescend", "postgres"])
            else:
                cmd.extend(["-t", "public.crash_ledger", "--parent-check", "--rootdescend", "postgres"])
            amc_env = os.environ.copy()
            for k in ("PGHOST", "PGHOSTADDR", "PGSSLMODE", "PGPASSWORD", "PGPORT", "PGUSER"):
                amc_env.pop(k, None)
            proc = subprocess.run(cmd, env=amc_env, capture_output=True, text=True)
            if proc.returncode == 0:
                amcheck_note = "pg_amcheck clean (0 corruptions) + REINDEX parity"
            else:
                amcheck_note = f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:200]}"
                failures.append(f"pg_amcheck reported issue: {amcheck_note}")
        else:
            amcheck_note = "REINDEX + seq==idx parity clean (contrib/amcheck not installed)"

        metrics = {
            "crash_rounds": args.rounds,
            "rounds_passed": rounds_ok,
            "processes_sigkilled": total_kills,
            "acknowledged_commits_verified": len(committed_ids),
            "pg_amcheck": amcheck_note,
            "failures": len(failures),
        }

        if failures:
            for f in failures:
                print("FAIL:", f)
            h.write_result(args.out, "07_crash_recovery", "Layer 2: ACID & Crash Safety", "FAIL", t0, failures[0], metrics)
            return 1

        summary = (
            f"All {rounds_ok}/{args.rounds} SIGKILL crash-recovery rounds clean: "
            f"{len(committed_ids)} committed rows 100% durable, 0 uncommitted leaks, seq==idx & integrity clean"
        )
        print("PASS:", summary)
        h.write_result(args.out, "07_crash_recovery", "Layer 2: ACID & Crash Safety", "PASS", t0, summary, metrics)
        return 0
    finally:
        stop_cluster(args.pg_bin, pgdata)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
