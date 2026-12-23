#!/usr/bin/env python3
"""Layer 2 — Concurrent ACID & Elle-Style Dependency-Cycle History Verifier."""

import argparse
import collections
import os
import random
import sys
import threading
import time
import psycopg

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h


def run_bank_conservation(dbname: str, table_am: str, ops_per_worker: int) -> dict:
    num_accounts = 12
    initial_bal = 1000
    expected_total = num_accounts * initial_bal

    conn = h.connect(dbname, table_am=table_am)
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS bank_accounts")
        cur.execute(f"CREATE TABLE bank_accounts (id INT PRIMARY KEY, balance INT NOT NULL CHECK (balance >= 0)) USING {table_am}")
        for i in range(1, num_accounts + 1):
            cur.execute("INSERT INTO bank_accounts VALUES (%s, %s)", (i, initial_bal))
    conn.commit()
    conn.close()

    anomalies = []
    stats = {"transfers_committed": 0, "serialization_retries": 0, "audits_ok": 0}
    lock = threading.Lock()
    stop_flag = threading.Event()

    def transfer_worker(wid: int, iso_mode: str):
        rng = random.Random(1000 + wid)
        c = h.connect(dbname, autocommit=False)
        try:
            done = 0
            attempts = 0
            while done < ops_per_worker and attempts < ops_per_worker * 6:
                attempts += 1
                a = rng.randint(1, num_accounts)
                b = rng.randint(1, num_accounts - 1)
                if b >= a:
                    b += 1
                lo, hi = (a, b) if a < b else (b, a)
                amt = rng.randint(1, 50)
                try:
                    with c.cursor() as cur:
                        cur.execute(f"SET TRANSACTION ISOLATION LEVEL {iso_mode}")
                        if iso_mode == "READ COMMITTED":
                            cur.execute("SELECT id, balance FROM bank_accounts WHERE id IN (%s, %s) ORDER BY id FOR UPDATE", (lo, hi))
                        else:
                            cur.execute("SELECT id, balance FROM bank_accounts WHERE id IN (%s, %s) ORDER BY id", (lo, hi))
                        bal_map = dict(cur.fetchall())
                        if bal_map[a] >= amt:
                            cur.execute("UPDATE bank_accounts SET balance = balance - %s WHERE id = %s", (amt, a))
                            cur.execute("UPDATE bank_accounts SET balance = balance + %s WHERE id = %s", (amt, b))
                    c.commit()
                    done += 1
                    with lock:
                        stats["transfers_committed"] += 1
                except psycopg.Error as exc:
                    c.rollback()
                    sqlstate = getattr(exc, "sqlstate", "")
                    if sqlstate in ("40001", "40P01"):
                        with lock:
                            stats["serialization_retries"] += 1
                    else:
                        with lock:
                            anomalies.append(f"bank worker {wid} unexpected SQL error ({sqlstate}): {exc}")
                        break
        finally:
            c.close()

    def auditor_worker():
        c = h.connect(dbname, autocommit=False)
        try:
            while not stop_flag.is_set():
                try:
                    with c.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        cur.execute("SELECT SUM(balance), MIN(balance), COUNT(*) FROM bank_accounts")
                        tot, mn, cnt = cur.fetchone()
                    c.commit()
                    if tot != expected_total or mn < 0 or cnt != num_accounts:
                        with lock:
                            anomalies.append(
                                f"BANK INVARIANT VIOLATION: sum={tot} (expected {expected_total}), min={mn}, cnt={cnt}"
                            )
                    else:
                        with lock:
                            stats["audits_ok"] += 1
                except psycopg.Error as exc:
                    c.rollback()
                    if getattr(exc, "sqlstate", "") not in ("40001", "40P01"):
                        with lock:
                            anomalies.append(f"auditor error: {exc}")
                time.sleep(0.01)
        finally:
            c.close()

    aud = threading.Thread(target=auditor_worker)
    aud.start()
    workers = [
        threading.Thread(target=transfer_worker, args=(0, "READ COMMITTED")),
        threading.Thread(target=transfer_worker, args=(1, "READ COMMITTED")),
        threading.Thread(target=transfer_worker, args=(2, "REPEATABLE READ")),
        threading.Thread(target=transfer_worker, args=(3, "SERIALIZABLE")),
        threading.Thread(target=transfer_worker, args=(4, "SERIALIZABLE")),
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    stop_flag.set()
    aud.join()

    chk = h.connect(dbname)
    with chk.cursor() as cur:
        cur.execute("SELECT SUM(balance), MIN(balance), COUNT(*) FROM bank_accounts")
        tot, mn, cnt = cur.fetchone()
    chk.close()
    if tot != expected_total or mn < 0 or cnt != num_accounts:
        anomalies.append(f"FINAL BANK MISMATCH: sum={tot} expected={expected_total}, min={mn}, cnt={cnt}")

    stats["anomalies"] = anomalies
    return stats


def has_cycle(graph: dict) -> list:
    color = {}
    parent = {}
    for start in list(graph.keys()):
        if color.get(start, 0) != 0:
            continue
        stack = [(start, iter(graph.get(start, ())))]
        color[start] = 1
        while stack:
            node, it = stack[-1]
            try:
                nxt = next(it)
                if color.get(nxt, 0) == 0:
                    color[nxt] = 1
                    parent[nxt] = node
                    stack.append((nxt, iter(graph.get(nxt, ()))))
                elif color.get(nxt, 0) == 1:
                    cyc = [nxt, node]
                    cur = node
                    while cur != nxt and cur in parent:
                        cur = parent[cur]
                        cyc.append(cur)
                    cyc.reverse()
                    return cyc
            except StopIteration:
                color[node] = 2
                stack.pop()
    return []


def run_elle_list_append(dbname: str, table_am: str, total_ops: int) -> dict:
    num_keys = 6
    conn = h.connect(dbname, table_am=table_am)
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS elle_lists")
        cur.execute(f"CREATE TABLE elle_lists (k INT PRIMARY KEY, vals INT[] NOT NULL) USING {table_am}")
        for k in range(1, num_keys + 1):
            cur.execute("INSERT INTO elle_lists VALUES (%s, ARRAY[]::INT[])", (k,))
    conn.commit()
    conn.close()

    history = []
    aborted_vals = set()
    anomalies = []
    lock = threading.Lock()
    tx_counter = [0]
    val_counter = [0]
    retries = [0]

    def worker(wid: int, n_txs: int):
        rng = random.Random(9000 + wid)
        c = h.connect(dbname, autocommit=False)
        try:
            done = 0
            attempts = 0
            while done < n_txs and attempts < n_txs * 8:
                attempts += 1
                with lock:
                    tx_counter[0] += 1
                    tx_id = tx_counter[0]
                ops_plan = []
                keys = rng.sample(range(1, num_keys + 1), k=3)
                for k in keys:
                    if rng.random() < 0.5:
                        with lock:
                            val_counter[0] += 1
                            v = val_counter[0]
                        ops_plan.append(("a", k, v))
                    else:
                        ops_plan.append(("r", k, None))

                executed = []
                written_this_tx = []
                try:
                    with c.cursor() as cur:
                        cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                        for kind, k, v in ops_plan:
                            if kind == "a":
                                cur.execute("UPDATE elle_lists SET vals = array_append(vals, %s) WHERE k = %s", (v, k))
                                executed.append(("a", k, v))
                                written_this_tx.append(v)
                            else:
                                cur.execute("SELECT vals FROM elle_lists WHERE k = %s", (k,))
                                row = cur.fetchone()
                                executed.append(("r", k, list(row[0])))
                    if rng.random() < 0.10:
                        c.rollback()
                        with lock:
                            aborted_vals.update(written_this_tx)
                        continue
                    c.commit()
                    done += 1
                    with lock:
                        history.append({"tx_id": tx_id, "ops": executed})
                except psycopg.Error as exc:
                    c.rollback()
                    with lock:
                        aborted_vals.update(written_this_tx)
                    sqlstate = getattr(exc, "sqlstate", "")
                    if sqlstate in ("40001", "40P01"):
                        with lock:
                            retries[0] += 1
                    else:
                        with lock:
                            anomalies.append(f"elle worker {wid} unexpected SQL error ({sqlstate}): {exc}")
                        break
        finally:
            c.close()

    n_workers = 4
    per_w = max(10, total_ops // n_workers)
    threads = [threading.Thread(target=worker, args=(i, per_w)) for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final_lists = {}
    chk = h.connect(dbname)
    with chk.cursor() as cur:
        cur.execute("SELECT k, vals FROM elle_lists ORDER BY k")
        for k, vals in cur.fetchall():
            final_lists[k] = list(vals)
    chk.close()

    val_to_tx = {}
    expected_by_key = collections.defaultdict(set)
    for tx in history:
        for kind, k, arg in tx["ops"]:
            if kind == "a":
                val_to_tx[arg] = tx["tx_id"]
                expected_by_key[k].add(arg)

    for k in range(1, num_keys + 1):
        fl = final_lists.get(k, [])
        if len(fl) != len(set(fl)):
            anomalies.append(f"Elle duplicate element in final list for key {k}: {fl}")
        leaked = set(fl) & aborted_vals
        if leaked:
            anomalies.append(f"Elle G1a ABORTED WRITE LEAKED in final list k={k}: {leaked}")
        missing = expected_by_key[k] - set(fl)
        if missing:
            anomalies.append(f"Elle LOST COMMITTED APPEND on k={k}: missing {missing}")

    graph = collections.defaultdict(set)
    for k, fl in final_lists.items():
        for i in range(len(fl) - 1):
            t_prev = val_to_tx.get(fl[i])
            t_next = val_to_tx.get(fl[i + 1])
            if t_prev and t_next and t_prev != t_next:
                graph[t_prev].add(t_next)

    for tx in history:
        tid = tx["tx_id"]
        self_writes = collections.defaultdict(list)
        for kind, k, arg in tx["ops"]:
            if kind == "a":
                self_writes[k].append(arg)
            elif kind == "r":
                obs = arg
                fl = final_lists.get(k, [])
                if set(obs) & aborted_vals:
                    anomalies.append(f"Elle G1a tx {tid} read aborted values on k={k}: {set(obs) & aborted_vals}")
                if not self_writes[k]:
                    if fl[: len(obs)] != obs:
                        anomalies.append(f"Elle G1b/G0 non-prefix read by tx {tid} on k={k}: obs={obs} vs final={fl}")
                    else:
                        if obs:
                            w_last = val_to_tx.get(obs[-1])
                            if w_last and w_last != tid:
                                graph[w_last].add(tid)
                        if len(obs) < len(fl):
                            w_next = val_to_tx.get(fl[len(obs)])
                            if w_next and w_next != tid:
                                graph[tid].add(w_next)

    cyc = has_cycle(graph)
    if cyc:
        anomalies.append(f"Elle SERIALIZABILITY CYCLE DETECTED across committed txs: {cyc[:10]}")

    return {
        "committed_txs": len(history),
        "serialization_retries": retries[0],
        "graph_nodes": len(graph),
        "graph_edges": sum(len(v) for v in graph.values()),
        "cycle_detected": bool(cyc),
        "anomalies": anomalies,
    }


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ops", type=int, default=80)
    args = ap.parse_args()

    table_am = h.get_table_am()
    bank = run_bank_conservation(args.db, table_am, max(15, args.ops // 2))
    elle = run_elle_list_append(args.db, table_am, args.ops)

    all_anomalies = bank["anomalies"] + elle["anomalies"]
    metrics = {
        "bank_transfers": bank["transfers_committed"],
        "bank_audits": bank["audits_ok"],
        "elle_committed_txs": elle["committed_txs"],
        "elle_edges": elle["graph_edges"],
        "elle_retries": elle["serialization_retries"],
        "anomalies": len(all_anomalies),
    }

    if all_anomalies:
        for a in all_anomalies[:15]:
            print("FAIL:", a)
        h.write_result(args.out, "06_elle_acid_verifier", "Layer 2: ACID & Crash Safety", "FAIL", t0, all_anomalies[0], metrics)
        return 1

    summary = (
        f"0 ACID anomalies: {bank['transfers_committed']} bank transfers ({bank['audits_ok']} audits) + "
        f"{elle['committed_txs']} SERIALIZABLE Elle txs ({elle['graph_edges']} ww/wr/rw edges, acyclic)"
    )
    print("PASS:", summary)
    h.write_result(args.out, "06_elle_acid_verifier", "Layer 2: ACID & Crash Safety", "PASS", t0, summary, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
