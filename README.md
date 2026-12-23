# pg-engine-verify

A self-contained, 6-layer end-to-end verification and benchmarking harness for **PostgreSQL**, PostgreSQL forks, and **custom PostgreSQL Table Access Methods (TAMs)** / storage engines.

Instead of checking only synthetic speed numbers, `pg-engine-verify` proves real-world SQL correctness, ACID isolation, `SIGKILL` crash durability, multi-language driver/ORM compatibility, OLTP throughput, OLAP/HTAP analytics, and production chaos/soak stability end to end — including automatic **differential oracle verification** against PostgreSQL's reference `heap` engine whenever you test a custom `--table-am`.

## 18 Verification Suites Across 6 Layers

| Layer | Suite ID | What It Proves |
|---|---|---|
| **1. SQL Correctness & Fuzzing** | `01_sqllogictest` | Standard `.test` corpus (3VL NULLs, JOINs, CTEs, windows, type coercion, DML) with optional differential `--table-am` vs `--reference-am` and `--alt-guc` parity checks |
| | `02_pg_regress_isolation` | Standalone PostgreSQL 15–18 SQL/MVCC/DDL regression pack (`MERGE`, generated columns, `SAVEPOINT`, `COPY`, `SKIP LOCKED`, writable CTEs) + automatic official `pg_regress` & `pg_isolation_regress` when `--pg-src`/`--pg-build` are provided |
| | `03_sqlancer_fuzz` | SQLancer-style **TLP** (Ternary Logic Partitioning), **NoREC**, and **Cross-AM / GUC Differential** logic-bug fuzzer (+ optional upstream Java SQLancer when Maven is present) |
| | `04_sqlsmith_fuzz` | Random complex PostgreSQL AST crash/panic/`XX000` fuzzer (nested CTEs, lateral joins, windows, `GROUPING SETS`, JSONB, arrays, regex) |
| **2. ACID, Isolation & Crash Safety** | `05_hermitage_isolation` | Full Martin Kleppmann **Hermitage** anomaly matrix (G0, G1a, G1b, G1c, P4, G-single, G2-item, G2) across `READ COMMITTED`, `REPEATABLE READ`, and `SERIALIZABLE` |
| | `06_elle_acid_verifier` | Concurrent bank-conservation workload + **Elle-style** list-append dependency-graph cycle detector (`ww`/`wr`/`rw`) verifying zero anomalies under `SERIALIZABLE` |
| | `07_crash_recovery` | Repeated hard `SIGKILL` (`kill -9`) mid-transaction, mid-`CHECKPOINT`, mid-DDL, and mid-maintenance on an isolated temp cluster, verifying 100% committed durability, 0% uncommitted leaks, `REINDEX` + `seq == idx` parity, and `pg_amcheck` (when installed) |
| **3. Drivers, ORMs & Backup** | `08_drivers_orm_compat` | Real client compatibility: **Python `psycopg` v3** (binary/text wire protocol, prepared statements, `COPY`, named server cursors, `LISTEN/NOTIFY`), **SQLAlchemy 2** ORM + `pg_catalog` reflection + transactional DDL migrations, **Go `pgx/v5`**, and **`pg_dump`/`pg_restore` bit-exact SHA-256 round-trip** |
| **4. OLTP Workloads** | `09_tpcc_oltp` | Full 9-table **TPC-C** (New-Order, Payment, Order-Status, Delivery, Stock-Level) with consistency invariant verification and TPS / tpmC / latency reporting |
| | `10_pgbench_postgresbench` | `pgbench` (RW simple & RO prepared) with accounting invariant check + upstream `ClickHouse/PostgresBench` integration |
| | `11_ycsb_sysbench` | Zipfian hot-key **YCSB Workloads A–F** + `sysbench`-style point/range/index-update/non-index-update diagnostic matrix |
| **5. Analytics (OLAP) & HTAP** | `12_tpch_analytics` | Real 8-table **TPC-H** + all **22 official queries (Q1–Q22)** with exact row-by-row differential parity against `--reference-am` |
| | `13_tpcds_analytics` | Star-schema **TPC-DS** multi-CTE, `ROLLUP`, `CUBE`, `GROUPING SETS`, `EXCEPT`/`INTERSECT`, and window suite with differential verification |
| | `14_job_imdb` | **Join Order Benchmark (JOB / IMDb)** 21-table multi-way join suite using upstream `gregrahn/join-order-benchmark` queries with differential verification |
| | `15_clickbench` | Official **`ClickHouse/ClickBench`** 105-column `hits` schema + all **43 official queries** (CI synthetic mode with differential & storage-ratio check, plus `--clickbench-full` mode) |
| | `16_htap_tpcch` | Live **HTAP** mixed workload: concurrent OLTP mutations + `REPEATABLE READ` OLAP aggregations verifying zero torn snapshots + concurrent maintenance |
| **6. Production Ops, Chaos & Soak** | `17_ops_chaos` | `work_mem = 64kB` spill-to-disk verification, online DDL (`CREATE/DROP INDEX CONCURRENTLY`, `ALTER TABLE`) under live concurrent writes, 80-client connection storm, 256KB TOAST/bytea integrity, `statement_timeout`, and deadlock (`40P01`) recovery |
| | `18_soak` | Configurable continuous mixed-workload soak (`--soak-seconds N`) recording time-series RSS memory, table storage footprint, TPS, and P95/P99 latency to CSV with exact row-count accounting |

---

## Quick Start

### 1. One-Time Setup (macOS or Linux)
```bash
./setup_all.sh
```
On a fresh Debian/Ubuntu server, you can also let setup install required OS packages:
```bash
sudo ./setup_all.sh --install-sys-deps
```

### 2. Run All 18 Suites Against an Auto-Started Local PostgreSQL Instance
```bash
# Fast end-to-end verification of all 18 suites (~1–2 minutes):
./run_all.sh --start-local-pg --profile all --quick

# CI / PR gate profile:
./run_all.sh --start-local-pg --profile pr

# Nightly medium-scale run:
./run_all.sh --start-local-pg --profile nightly

# Release qualification with long endurance soak (e.g., 1h or 48h):
./run_all.sh --start-local-pg --profile release --soak-seconds 3600
```

### 3. Run Against an Existing / Remote PostgreSQL Server
```bash
export PGHOST=127.0.0.1
export PGPORT=5432
export PGUSER=postgres
export PGPASSWORD=secret
export PGDATABASE=postgres

./run_all.sh --profile pr
```
*(Note: `07_crash_recovery` requires local `PG_BIN_DIR` binaries so it can safely spin up and `SIGKILL` a throwaway temporary cluster without touching your target server.)*

---

## Testing Custom PostgreSQL Table Access Methods & Storage Engines

`pg-engine-verify` is designed to validate any custom PostgreSQL storage engine or Table Access Method (e.g., columnar engines, LSM/B-tree replacements, custom extensions) with **automatic differential testing against `heap`**:

```bash
./run_all.sh \
  --start-local-pg \
  --pg-bin /path/to/custom-pg/bin \
  --table-am my_custom_am \
  --reference-am heap \
  --preload-libs my_engine \
  --extension my_engine \
  --alt-guc "my_engine.enable_custom_scan=off" \
  --maintenance-sql "SELECT my_engine_compact('{table}')" \
  --disk-size-sql "SELECT my_engine_disk_bytes('{table}'::regclass)" \
  --profile all --quick
```

Whenever `--table-am` differs from `--reference-am` (`heap` by default), suites `01`, `03`, `12`, `13`, `14`, `15`, and `17` automatically create twin tables using both access methods and assert **bit-exact query result parity** (plus storage compression ratio vs. `heap` in ClickBench).

You can also store local environment settings in an untracked `config.env` file (see [config.env.example](config.env.example)).

---

## Outputs & Scorecards

Every run writes a timestamped folder under `results/<run-id>/` (symlinked at `results/latest`):
- `report.md` — Human-readable Markdown scorecard with PASS/FAIL/SKIP status, durations, and key metrics.
- `summary.json` — Structured JSON summary for CI gates and dashboards.
- `logs/<suite>.log` — Full stdout/stderr output for every suite.
- `suites/<suite>.json` — Per-suite structured JSON results.
- `artifacts/soak_telemetry.csv` — Time-series soak telemetry (ops, RSS memory, disk bytes).

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
