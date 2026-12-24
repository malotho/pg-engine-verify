# pg-engine-verify

A self-contained, vendor-neutral **21-suite** verification, fuzzing, chaos, endurance, and benchmarking harness for **PostgreSQL**, PostgreSQL forks, and **custom PostgreSQL Table Access Methods (TAMs)** / storage engines.

Runs either as one suite or split into **7 independent tracks** (`sql`, `acid`, `bench`, `fuzz`, `soak`, `chaos`, `storage`) with automatic **differential oracle verification** against PostgreSQL's reference `heap` engine and clean, machine-readable JSON/Markdown/CSV outputs ready for any external reporter (Allure, dashboards, docs sites).

---

## 7 Independent Tracks & 21 Suites

| Track (`--track`) | Suites | What It Proves |
|---|---|---|
| **`sql`** | `01_sqllogictest`, `02_pg_regress_isolation`, `04_sqlsmith_fuzz`, `08_drivers_orm_compat` | SQL 3VL/NULL/JOIN/CTE/window parity, PG 15–18 regressions (+ compiled `pg_regress`/`pg_isolation_regress`), random AST crash fuzzing, and real drivers (`psycopg3`, `SQLAlchemy 2`, Go `pgx/v5`, `pg_dump`/`pg_restore` SHA-256) |
| **`acid`** | `05_hermitage_isolation`, `06_elle_acid_verifier`, `07_crash_recovery` | Kleppmann Hermitage anomaly matrix, bank-conservation + Elle dependency-cycle check (+ official **`jepsen-io/elle` `elle-cli`** when provisioned), and repeated `SIGKILL` crash recovery + `pg_amcheck` |
| **`bench`** | `09_tpcc_oltp`, `10_pgbench_postgresbench`, `11_ycsb_sysbench`, `12_tpch_analytics`, `13_tpcds_analytics`, `14_job_imdb`, `15_clickbench`, `16_htap_tpcch` | Full OLTP (TPC-C, `pgbench`, YCSB A–F, sysbench), OLAP (TPC-H Q1–Q22, TPC-DS, upstream JOB, official 43-query ClickBench w/ storage ratio vs `heap`), and live HTAP mixed workloads |
| **`fuzz`** | `03_sqlancer_fuzz` | Built-in Python TLP/NoREC/Cross-AM differential fuzzer **plus real upstream Java SQLancer** (`QUERY_PARTITIONING`, `NOREC`, `PQS`) when `--sqlancer-java` or `--track fuzz` is used |
| **`soak`** | `17_ops_chaos`, `18_soak`, `19_benchbase`, `20_hammerdb` | `work_mem` spill + live online DDL + connection storm, configurable `--soak-hours` endurance soak (with pluggable `--telemetry-hook` for real remote pod/host RSS), **CMU BenchBase**, and **TPC-Council HammerDB TPROC-C** |
| **`chaos`** | `06_elle_acid_verifier` (w/ `--chaos-hook`) | Concurrent `SERIALIZABLE` `list-append` verified by official **`elle-cli`** while an external `--chaos-hook` injects live faults (pod kills, network delay, container restarts, etc.) |
| **`storage`** | `21_fs_storage_torture` *(opt-in)* | `fio` 8 KiB mixed `randrw` + `fdatasync` + `crc32c` verification plus `xfstests` `fsx` & `fsstress` against `--fs-dir` (local or via `--storage-exec-prefix "ssh user@host"`) |

---

## Quick Start

### 1. Provisioning
```bash
# Fast core setup (Python venv, upstream SQL/OLAP repos, Go pgx/v5 binary):
./setup_all.sh

# Full endurance & chaos toolchain (adds upstream Java SQLancer, elle-cli, CMU BenchBase, HammerDB Docker image):
./setup_all.sh --with-endurance-tools
```
On Debian/Ubuntu Linux, add `--install-sys-deps` to install OS packages automatically.

### 2. Run Independent Tracks (or Monolithic Profiles)
```bash
# Fast core CI check against an isolated auto-started PostgreSQL:
./run_all.sh --start-local-pg --track sql,acid --quick

# Run clean benchmarks (exclusive quiet window recommended):
./run_all.sh --track bench --table-am my_am --reference-am heap --extension my_am

# Run upstream Java SQLancer fuzzing for 10 minutes:
./run_all.sh --track fuzz --sqlancer-java --sqlancer-oracle QUERY_PARTITIONING --sqlancer-seconds 600

# Run a 4-hour endurance soak (BenchBase + HammerDB + 18_soak) with remote RSS telemetry:
./run_all.sh --track soak --soak-hours 4 \
  --benchbase-benchmark tpcc --benchbase-scale 20 \
  --hammerdb-warehouses 20 --hammerdb-vusers 8 \
  --telemetry-hook "/path/to/telemetry_hook.sh"

# Run Jepsen/Elle with external fault injection (e.g., Chaos Mesh, Docker kill, or VM reset):
./run_all.sh --track chaos \
  --chaos-hook "/path/to/chaos_hook.sh" --chaos-interval 30 --chaos-seconds 180

# Opt-in filesystem endurance torture:
./run_all.sh --track storage --fs-dir /mnt/data/pg-verify-torture --soak-hours 1
```

Classic `--profile pr|nightly|release|soak|all` and `--suite <csv>` flags continue to work identically.

---

## TLS / SNI & Remote Managed Databases

Every driver (libpq/`psql`/`pgbench`/`pg_dump`, `psycopg3`, `SQLAlchemy 2`, Go `pgx/v5`, Java SQLancer, CMU BenchBase, and HammerDB) honors:
- `PGHOST` (TLS/SNI hostname)
- `PGHOSTADDR` (target IP/gateway override — passed to JVM drivers via `-Djdk.net.hosts.file` and HammerDB Docker via `--add-host`)
- `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`
- `PGSSLMODE` (`prefer`, `require`, `verify-full`, etc.)

See [config.env.example](config.env.example) for all environment variables and pluggable hook contracts.

---

## Outputs: Structured Data Only

Every run writes a timestamped folder under `results/<run-id>/` (symlinked at `results/latest`):
- `report.md` — Clean Markdown scorecard with track metadata, hardware disclosure, suite results, and metrics.
- `summary.json` — Structured JSON (schema v2) for CI gates, Allure converters, dashboards, and docs sites.
- `suites/<suite>.json` — Per-suite structured JSON results.
- `artifacts/` — Raw suite outputs (`soak_telemetry.csv`, `elle_result.txt`, `elle_history.json`, `sqlancer_java.log`, BenchBase/HammerDB outputs).
- `logs/<suite>.log` — Full stdout/stderr for every suite.

*(Presentation layers such as Allure HTML reports or SVG/interactive charts intentionally live downstream in your CI or docs repo, keeping `pg-engine-verify` lean and dependency-free.)*

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
