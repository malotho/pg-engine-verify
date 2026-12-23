#!/usr/bin/env python3
"""Layer 5 — Join Order Benchmark (JOB / IMDb) Multi-Way Join Optimizer & Correctness Suite."""

import argparse
import glob
import os
import random
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib")))
import pg_helpers as h

FALLBACK_IMDB_DDL = """
CREATE TABLE aka_name (id INT PRIMARY KEY, person_id INT NOT NULL, name TEXT, imdb_index VARCHAR(12), name_pcode_cf VARCHAR(5), name_pcode_nf VARCHAR(5), surname_pcode VARCHAR(5), md5sum VARCHAR(32));
CREATE TABLE aka_title (id INT PRIMARY KEY, movie_id INT NOT NULL, title TEXT, imdb_index VARCHAR(12), kind_id INT NOT NULL, production_year INT, phonetic_code VARCHAR(5), episode_of_id INT, season_nr INT, episode_nr INT, note TEXT, md5sum VARCHAR(32));
CREATE TABLE cast_info (id INT PRIMARY KEY, person_id INT NOT NULL, movie_id INT NOT NULL, person_role_id INT, note TEXT, nr_order INT, role_id INT NOT NULL);
CREATE TABLE char_name (id INT PRIMARY KEY, name TEXT NOT NULL, imdb_index VARCHAR(12), imdb_id INT, name_pcode_nf VARCHAR(5), surname_pcode VARCHAR(5), md5sum VARCHAR(32));
CREATE TABLE comp_cast_type (id INT PRIMARY KEY, kind VARCHAR(32) NOT NULL);
CREATE TABLE company_name (id INT PRIMARY KEY, name TEXT NOT NULL, country_code VARCHAR(255), imdb_id INT, name_pcode_nf VARCHAR(5), name_pcode_sf VARCHAR(5), md5sum VARCHAR(32));
CREATE TABLE company_type (id INT PRIMARY KEY, kind VARCHAR(32));
CREATE TABLE complete_cast (id INT PRIMARY KEY, movie_id INT, subject_id INT NOT NULL, status_id INT NOT NULL);
CREATE TABLE info_type (id INT PRIMARY KEY, info VARCHAR(32) NOT NULL);
CREATE TABLE keyword (id INT PRIMARY KEY, keyword TEXT NOT NULL, phonetic_code VARCHAR(5));
CREATE TABLE kind_type (id INT PRIMARY KEY, kind VARCHAR(15));
CREATE TABLE link_type (id INT PRIMARY KEY, link VARCHAR(32) NOT NULL);
CREATE TABLE movie_companies (id INT PRIMARY KEY, movie_id INT NOT NULL, company_id INT NOT NULL, company_type_id INT NOT NULL, note TEXT);
CREATE TABLE movie_info_idx (id INT PRIMARY KEY, movie_id INT NOT NULL, info_type_id INT NOT NULL, info TEXT NOT NULL, note TEXT);
CREATE TABLE movie_keyword (id INT PRIMARY KEY, movie_id INT NOT NULL, keyword_id INT NOT NULL);
CREATE TABLE movie_link (id INT PRIMARY KEY, movie_id INT NOT NULL, linked_movie_id INT NOT NULL, link_type_id INT NOT NULL);
CREATE TABLE name (id INT PRIMARY KEY, name TEXT NOT NULL, imdb_index VARCHAR(12), imdb_id INT, gender VARCHAR(1), name_pcode_cf VARCHAR(5), name_pcode_nf VARCHAR(5), surname_pcode VARCHAR(5), md5sum VARCHAR(32));
CREATE TABLE role_type (id INT PRIMARY KEY, role VARCHAR(32) NOT NULL);
CREATE TABLE title (id INT PRIMARY KEY, title TEXT NOT NULL, imdb_index VARCHAR(12), kind_id INT NOT NULL, production_year INT, imdb_id INT, phonetic_code VARCHAR(5), episode_of_id INT, season_nr INT, episode_nr INT, series_years VARCHAR(49), md5sum VARCHAR(32));
CREATE TABLE movie_info (id INT PRIMARY KEY, movie_id INT NOT NULL, info_type_id INT NOT NULL, info TEXT NOT NULL, note TEXT);
CREATE TABLE person_info (id INT PRIMARY KEY, person_id INT NOT NULL, info_type_id INT NOT NULL, info TEXT NOT NULL, note TEXT);
"""

FALLBACK_JOB_QUERIES = {
    "job_01a": """
        SELECT MIN(mc.note) AS production_note, MIN(t.title) AS movie_title, MIN(t.production_year) AS movie_year
        FROM company_type AS ct, info_type AS it, movie_companies AS mc, movie_info_idx AS mi_idx, title AS t
        WHERE ct.kind = 'production companies' AND it.info = 'top 250 rank'
          AND mc.note NOT LIKE '%(as Metro-Goldwyn-Mayer Pictures)%'
          AND (mc.note LIKE '%(co-production)%' OR mc.note LIKE '%(presents)%')
          AND ct.id = mc.company_type_id AND t.id = mc.movie_id AND t.id = mi_idx.movie_id
          AND mc.movie_id = mi_idx.movie_id AND it.id = mi_idx.info_type_id
    """,
    "job_02a": """
        SELECT MIN(t.title) AS movie_title
        FROM company_name AS cn, keyword AS k, movie_companies AS mc, movie_keyword AS mk, title AS t
        WHERE cn.country_code = '[de]' AND k.keyword = 'character-name-in-title'
          AND cn.id = mc.company_id AND mc.movie_id = t.id AND t.id = mk.movie_id
          AND mk.keyword_id = k.id AND mc.movie_id = mk.movie_id
    """,
    "job_06a": """
        SELECT MIN(k.keyword) AS movie_keyword, MIN(n.name) AS actor_name, MIN(t.title) AS marvel_movie
        FROM cast_info AS ci, keyword AS k, movie_keyword AS mk, name AS n, title AS t
        WHERE k.keyword = 'marvel-cinematic-universe' AND n.name LIKE '%Downey%Robert%'
          AND t.production_year > 2010 AND k.id = mk.keyword_id AND t.id = mk.movie_id
          AND t.id = ci.movie_id AND ci.movie_id = mk.movie_id AND n.id = ci.person_id
    """,
    "job_10a": """
        SELECT MIN(chn.name) AS uncredited_voiced_character, MIN(t.title) AS russian_movie
        FROM char_name AS chn, cast_info AS ci, company_name AS cn, company_type AS ct,
             movie_companies AS mc, role_type AS rt, title AS t
        WHERE ci.note LIKE '%(voice)%' AND ci.note LIKE '%(uncredited)%' AND cn.country_code = '[ru]'
          AND rt.role = 'actor' AND t.production_year > 2005
          AND t.id = mc.movie_id AND t.id = ci.movie_id AND ci.movie_id = mc.movie_id
          AND chn.id = ci.person_role_id AND rt.id = ci.role_id
          AND cn.id = mc.company_id AND ct.id = mc.company_type_id
    """,
    "job_17a": """
        SELECT MIN(n.name) AS member_in_charnamed_american_movie, MIN(n.name) AS a1
        FROM cast_info AS ci, company_name AS cn, keyword AS k, movie_companies AS mc,
             movie_keyword AS mk, name AS n, title AS t
        WHERE cn.country_code = '[us]' AND k.keyword = 'character-name-in-title' AND n.name LIKE 'B%'
          AND n.id = ci.person_id AND ci.movie_id = t.id AND t.id = mk.movie_id
          AND mk.keyword_id = k.id AND t.id = mc.movie_id AND mc.company_id = cn.id
          AND ci.movie_id = mc.movie_id AND ci.movie_id = mk.movie_id AND mc.movie_id = mk.movie_id
    """,
}


def load_imdb_schema(conn, schema: str, table_am: str, ddl: str, scale: int):
    n_movies = 400 * scale
    n_names = 300 * scale

    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(f"SET default_table_access_method = '{table_am}'")
        cur.execute(ddl)

        cur.execute("INSERT INTO kind_type VALUES (1,'movie'),(2,'tv series'),(3,'video movie'),(7,'episode')")
        cur.execute("INSERT INTO company_type VALUES (1,'distributors'),(2,'production companies')")
        cur.execute("INSERT INTO comp_cast_type VALUES (1,'cast'),(2,'crew'),(3,'complete'),(4,'complete+verified')")
        cur.execute("INSERT INTO link_type VALUES (1,'follows'),(2,'followed by'),(3,'remake of'),(4,'references')")
        cur.execute("INSERT INTO role_type VALUES (1,'actor'),(2,'actress'),(3,'producer'),(4,'director')")
        cur.execute(
            "INSERT INTO info_type VALUES "
            "(1,'runtimes'),(3,'genres'),(8,'countries'),(16,'release dates'),(100,'votes'),(101,'rating'),(112,'top 250 rank')"
        )
        keywords = [
            (1, "character-name-in-title"), (2, "marvel-cinematic-universe"), (3, "sequel"),
            (4, "murder"), (5, "violence"), (6, "superhero"), (7, "based-on-novel"), (8, "computer-animation"),
        ]
        for kid, kw in keywords:
            cur.execute("INSERT INTO keyword (id, keyword, phonetic_code) VALUES (%s, %s, 'K1')", (kid, kw))

        companies = [
            (1, "Warner Bros.", "[us]"), (2, "Universal Studios", "[us]"), (3, "Bavaria Film", "[de]"),
            (4, "Mosfilm", "[ru]"), (5, "Toho Company", "[jp]"), (6, "DreamWorks", "[us]"),
        ]
        for cid, cname, cc in companies:
            cur.execute("INSERT INTO company_name (id, name, country_code) VALUES (%s, %s, %s)", (cid, cname, cc))

        with cur.copy("COPY title (id, title, kind_id, production_year) FROM STDIN") as cp:
            for m in range(1, n_movies + 1):
                tname = f"The Movie {m}" if m % 3 else f"Iron Hero {m}"
                cp.write_row((m, tname, 1 if m % 4 else 2, 1985 + (m % 35)))

        with cur.copy("COPY name (id, name, gender) FROM STDIN") as cp:
            for p in range(1, n_names + 1):
                if p % 15 == 0:
                    nm = f"Downey Jr., Robert {p}"
                elif p % 7 == 0:
                    nm = f"Baker, Actor {p}"
                else:
                    nm = f"Smith, Person {p}"
                cp.write_row((p, nm, "m" if p % 2 else "f"))

        with cur.copy("COPY char_name (id, name) FROM STDIN") as cp:
            for ch in range(1, 101):
                cp.write_row((ch, f"Hero Character {ch}"))

        with cur.copy("COPY aka_name (id, person_id, name) FROM STDIN") as cp:
            for a in range(1, n_names + 1):
                cp.write_row((a, a, f"Alias {a}"))

        with cur.copy("COPY aka_title (id, movie_id, title, kind_id, production_year) FROM STDIN") as cp:
            for a in range(1, n_movies + 1):
                cp.write_row((a, a, f"Alt Movie {a}", 1, 1990 + (a % 25)))

        with cur.copy("COPY movie_companies (id, movie_id, company_id, company_type_id, note) FROM STDIN") as cp:
            notes = ["(co-production) (USA)", "(presents) (worldwide)", "(theatrical)", "(as Metro-Goldwyn-Mayer Pictures)", None]
            for i in range(1, n_movies * 2 + 1):
                cp.write_row((i, 1 + (i % n_movies), 1 + (i % 6), 1 + (i % 2), notes[i % len(notes)]))

        with cur.copy("COPY movie_keyword (id, movie_id, keyword_id) FROM STDIN") as cp:
            for i in range(1, n_movies * 2 + 1):
                cp.write_row((i, 1 + (i % n_movies), 1 + (i % len(keywords))))

        with cur.copy("COPY movie_info_idx (id, movie_id, info_type_id, info) FROM STDIN") as cp:
            it_ids = [100, 101, 112]
            for i in range(1, n_movies + 1):
                cp.write_row((i, i, it_ids[i % 3], f"{(i % 9) + 1}.5"))

        with cur.copy("COPY movie_info (id, movie_id, info_type_id, info) FROM STDIN") as cp:
            infos = ["USA", "Germany", "Japan", "Drama", "Action", "Horror", "English"]
            for i in range(1, n_movies + 1):
                cp.write_row((i, i, 3 if i % 2 else 8, infos[i % len(infos)]))

        with cur.copy("COPY cast_info (id, person_id, movie_id, person_role_id, note, nr_order, role_id) FROM STDIN") as cp:
            cnotes = ["(voice) (uncredited)", "(voice)", "(uncredited)", "(writer)", None]
            for i in range(1, n_movies * 3 + 1):
                cp.write_row((i, 1 + (i % n_names), 1 + (i % n_movies), 1 + (i % 100), cnotes[i % len(cnotes)], i % 20, 1 + (i % 4)))

        with cur.copy("COPY complete_cast (id, movie_id, subject_id, status_id) FROM STDIN") as cp:
            for i in range(1, n_movies // 2 + 1):
                cp.write_row((i, i, 1 + (i % 2), 3 + (i % 2)))

        with cur.copy("COPY movie_link (id, movie_id, linked_movie_id, link_type_id) FROM STDIN") as cp:
            for i in range(1, n_movies // 3 + 1):
                cp.write_row((i, i, 1 + ((i * 7) % n_movies), 1 + (i % 4)))

        with cur.copy("COPY person_info (id, person_id, info_type_id, info) FROM STDIN") as cp:
            for i in range(1, n_names + 1):
                cp.write_row((i, i, 16, f"Bio info {i}"))

        cur.execute("ANALYZE")
    conn.commit()


def main() -> int:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--repo", default="")
    ap.add_argument("--scale", type=int, default=1)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    table_am = h.get_table_am()
    ref_am = h.get_reference_am()
    do_diff = h.is_differential_enabled()
    quick = os.environ.get("E2E_QUICK", "0") == "1"

    ddl = FALLBACK_IMDB_DDL
    queries = dict(FALLBACK_JOB_QUERIES)
    using_upstream = False

    if args.repo and os.path.isdir(args.repo):
        schema_path = os.path.join(args.repo, "schema.sql")
        if os.path.isfile(schema_path):
            with open(schema_path, "r", encoding="utf-8") as sf:
                ddl = sf.read()
        sql_files = sorted(glob.glob(os.path.join(args.repo, "[0-9]*.sql")))
        if sql_files:
            using_upstream = True
            chosen = sql_files[:15] if quick else sql_files[:40]
            queries = {}
            for p in chosen:
                qname = os.path.splitext(os.path.basename(p))[0]
                with open(p, "r", encoding="utf-8") as qf:
                    queries[f"job_{qname}"] = qf.read()

    conn = h.connect(args.db, table_am=table_am)
    try:
        load_imdb_schema(conn, "job_target", table_am, ddl, args.scale)
        if do_diff:
            load_imdb_schema(conn, "job_ref", ref_am, ddl, args.scale)

        timings = {}
        failures = []
        for qname, qsql in queries.items():
            try:
                with conn.cursor() as cur:
                    cur.execute("SET search_path TO job_target")
                    ts = time.perf_counter()
                    cur.execute(qsql)
                    t_rows = cur.fetchall()
                    ms = round((time.perf_counter() - ts) * 1000.0, 2)
                conn.commit()
                timings[qname] = ms

                if do_diff:
                    with conn.cursor() as cur:
                        cur.execute("SET search_path TO job_ref")
                        cur.execute(qsql)
                        r_rows = cur.fetchall()
                    conn.commit()
                    ok, msg = h.diff_rows(r_rows, t_rows, ordered=False)
                    if not ok:
                        failures.append(f"{qname} {table_am}!={ref_am}: {msg}")
                        print(f"[FAIL] {qname}: {msg}")
                        continue
                print(f"[PASS] {qname}: {ms:7.2f} ms | rows={len(t_rows)}")
            except Exception as exc:
                conn.rollback()
                failures.append(f"{qname} error: {exc}")
                print(f"[FAIL] {qname}: {exc}")

        total_ms = round(sum(timings.values()), 1)
        metrics = {
            "upstream_job_queries": using_upstream,
            "queries_run": len(queries),
            "queries_passed": len(queries) - len(failures),
            "total_query_ms": total_ms,
            "differential_checked": do_diff,
        }

        if failures:
            h.write_result(args.out, "14_job_imdb", "Layer 5: OLAP & HTAP", "FAIL", t0, failures[0], metrics)
            return 1

        summary = (
            f"All {len(queries)}/{len(queries)} JOB multi-way join queries passed ({total_ms}ms, upstream={using_upstream})"
            + (f" with exact {table_am}=={ref_am} parity" if do_diff else "")
        )
        print("PASS:", summary)
        h.write_result(args.out, "14_job_imdb", "Layer 5: OLAP & HTAP", "PASS", t0, summary, metrics)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
