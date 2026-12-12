"""One-time copy of the SQLite database (sql_data/tvs_followup.db) into Supabase Postgres.

    python migrate_to_supabase.py            # refuses if Supabase tables already hold data
    python migrate_to_supabase.py --replace  # wipes the Supabase tables first, then copies

Reads DATABASE_URL from the environment or from .env (never printed).
"""
import argparse
import os
import sqlite3
import sys
import time

import psycopg

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import db  # noqa: E402,F401  (loads .env)
from pg_compat import translate_sql  # noqa: E402

SQLITE_PATH = os.environ.get("TVS_DB_PATH", os.path.join(BASE_DIR, "sql_data", "tvs_followup.db"))


def sqlite_schema(conn):
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
        "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, rowid"
    ).fetchall()
    tables = sorted([r for r in rows if r[0] == "table"], key=lambda r: 0 if r[1] == "customers" else 1)
    indexes = [r for r in rows if r[0] == "index"]
    stmts = []
    for typ, name, sql in tables + indexes:
        _, q = translate_sql(sql)
        q = q.replace("%%", "%")
        if typ == "table" and "IF NOT EXISTS" not in q.upper()[:60]:
            q = q.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
        if typ == "index" and "IF NOT EXISTS" not in q.upper():
            q = q.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1).replace(
                "CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
        stmts.append((typ, name, q))
    return stmts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--replace", action="store_true", help="truncate Supabase tables before copying")
    args = ap.parse_args()

    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn.startswith(("postgres://", "postgresql://")):
        sys.exit("DATABASE_URL is not set (add it to .env). See DEPLOY.md.")
    if not os.path.isfile(SQLITE_PATH):
        sys.exit(f"SQLite file not found: {SQLITE_PATH}")

    src = sqlite3.connect(SQLITE_PATH)
    src.row_factory = sqlite3.Row
    stmts = sqlite_schema(src)
    tables = [n for t, n, _ in stmts if t == "table"]

    with psycopg.connect(dsn, autocommit=False, connect_timeout=20, prepare_threshold=None) as pg:
        cur = pg.cursor()
        cur.execute("SET TIME ZONE 'Asia/Kolkata'")
        schema = os.environ.get("TVS_DB_SCHEMA", "").strip()
        if schema:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            cur.execute(f"SET search_path TO {schema}")
            print(f"Using schema: {schema}")
        print("Creating schema ...")
        for typ, name, q in stmts:
            cur.execute(q)
        pg.commit()

        existing = 0
        for t in tables:
            cur.execute(f'SELECT COUNT(*) FROM "{t}"')
            existing += cur.fetchone()[0]
        if existing and not args.replace:
            sys.exit(f"Supabase already holds {existing} rows. Re-run with --replace to overwrite them.")
        if args.replace:
            cur.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")

        cur.execute("SET CONSTRAINTS ALL DEFERRED")  # foreign keys are checked once, at commit
        total = 0
        for t in tables:
            cols = [r[1] for r in src.execute(f'PRAGMA table_info("{t}")')]
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s",
                (t,),
            )
            pg_cols = {r[0] for r in cur.fetchall()}
            cols = [c for c in cols if c in pg_cols]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            t0 = time.time()
            n = 0
            with cur.copy(f'COPY "{t}" ({col_sql}) FROM STDIN') as cp:
                for row in src.execute(f'SELECT {col_sql} FROM "{t}"'):
                    cp.write_row(tuple(row))
                    n += 1
            total += n
            if "id" in cols:
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('\"{t}\"', 'id'), COALESCE((SELECT MAX(id) FROM \"{t}\"), 0) + 1, false)"
                )
            print(f"  {t:34} {n:>8} rows  ({time.time() - t0:.1f}s)")

        pg.commit()  # deferred foreign-key checks run here
        print("Locking tables from the public Supabase API (Row Level Security, no policies) ...")
        for t in tables:
            cur.execute(f'ALTER TABLE "{t}" ENABLE ROW LEVEL SECURITY')
        cur.execute("ANALYZE")
        pg.commit()

        bad = []
        for t in tables:
            n_src = src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            cur.execute(f'SELECT COUNT(*) FROM "{t}"')
            n_dst = cur.fetchone()[0]
            if n_src != n_dst:
                bad.append((t, n_src, n_dst))
        if bad:
            sys.exit(f"Row count mismatch: {bad}")
        print(f"Done: {total} rows copied into Supabase, counts verified for {len(tables)} tables.")


if __name__ == "__main__":
    main()
