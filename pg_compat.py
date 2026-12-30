"""Postgres (Supabase) backend that behaves like the sqlite3 connections the app was written for.

The app issues ~630 SQLite-flavoured queries (`?` placeholders, PRAGMA table_info, INSERT OR IGNORE,
case-insensitive LIKE, cursor.lastrowid, sqlite3.Row access ...). Instead of rewriting every query,
connections returned by get_pg_connection() translate each statement on the fly and return rows that
work like sqlite3.Row (row["col"], row[0], dict(row), row.keys()).

Each statement runs inside its own SAVEPOINT (sent in the same network round trip), so code that does
`try: conn.execute(...) except: pass` keeps working: a failed statement is rolled back on its own
instead of aborting the whole transaction (which is Postgres' default behaviour).
"""
import datetime as _dt
import decimal
import functools
import os
import re
import sqlite3
import threading

import psycopg
from psycopg import ClientCursor
from psycopg.adapt import Dumper
from psycopg_pool import ConnectionPool, PoolTimeout

_IST_NOW_TEXT = "to_char(now() AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS')"


# ---------------------------------------------------------------------------
# Parameter adaptation: send numbers/dates as untyped quoted literals so Postgres infers the type
# from the column they are compared with (SQLite is loosely typed and the code relies on that).
# ---------------------------------------------------------------------------
class _UnknownLiteralDumper(Dumper):
    oid = 0

    def dump(self, obj):
        if isinstance(obj, bool):
            return b"1" if obj else b"0"
        if isinstance(obj, _dt.datetime):
            return obj.isoformat(" ").encode()
        if isinstance(obj, float) and obj != obj:
            return b"NaN"
        return str(obj).encode()

    def quote(self, obj):
        return b"'" + self.dump(obj) + b"'"


def _configure_adapters(ctx):
    for t in (int, float, bool, decimal.Decimal, _dt.date, _dt.datetime):
        ctx.adapters.register_dumper(t, _UnknownLiteralDumper)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------
class Row(tuple):
    """Tuple that also supports row['col'] / row.keys() like sqlite3.Row."""

    __slots__ = ()
    _index = {}
    _keys = ()

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._index[key])
            except KeyError:
                lk = key.lower()
                for i, k in enumerate(self._keys):
                    if k.lower() == lk:
                        return tuple.__getitem__(self, i)
                raise IndexError(f"No item with that key: {key}")
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._keys)


@functools.lru_cache(maxsize=512)
def _row_class(names):
    return type("Row", (Row,), {"__slots__": (), "_keys": names, "_index": {n: i for i, n in enumerate(names)}})


def _py_value(v):
    if isinstance(v, decimal.Decimal):  # SUM()/AVG()/ROUND() return numeric in Postgres
        return int(v) if v == v.to_integral_value() and v.as_tuple().exponent >= 0 else float(v)
    return v


# ---------------------------------------------------------------------------
# SQL translation
# ---------------------------------------------------------------------------
_PRAGMA_TABLE_INFO = re.compile(r"^\s*PRAGMA\s+table_info\s*\(\s*\[?\"?(\w+)\"?\]?\s*\)\s*;?\s*$", re.I)
_PRAGMA_ANY = re.compile(r"^\s*PRAGMA\b", re.I)
_INSERT_RE = re.compile(r"^\s*INSERT\s+(OR\s+(IGNORE|REPLACE)\s+)?INTO\s+\"?(\w+)\"?", re.I)
_DDL_RE = re.compile(r"^\s*(CREATE\s+TABLE|ALTER\s+TABLE)", re.I)
_VACUUM_RE = re.compile(r"^\s*(VACUUM|ANALYZE|REINDEX)\b", re.I)

TABLE_INFO_SQL = (
    "SELECT ordinal_position - 1 AS cid, column_name AS name, data_type AS type, "
    "CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull, column_default AS dflt_value, 0 AS pk "
    "FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s "
    "ORDER BY ordinal_position"
)


def _split_outside_quotes(sql):
    """Yield (is_literal, text) chunks so rewrites never touch string literals or quoted identifiers."""
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            if buf:
                out.append((False, "".join(buf)))
                buf = []
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            out.append((True, sql[i : j + 1]))
            i = j + 1
            continue
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            i = j
            continue
        buf.append(ch)
        i += 1
    if buf:
        out.append((False, "".join(buf)))
    return out


def _rewrite_round(code):
    """ROUND(x, n) -> ROUND((x)::numeric, n)::double precision (Postgres has no round(double, int))."""
    res, i = [], 0
    pat = re.compile(r"\bROUND\s*\(", re.I)
    while True:
        m = pat.search(code, i)
        if not m:
            res.append(code[i:])
            break
        res.append(code[i : m.start()])
        depth, j, comma = 1, m.end(), -1
        while j < len(code) and depth:
            c = code[j]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c == "," and depth == 1 and comma < 0:
                comma = j
            j += 1
        inner = code[m.end() : j - 1]
        if comma >= 0:
            a, b = code[m.end() : comma], code[comma + 1 : j - 1]
            res.append(f"ROUND(({_rewrite_round(a)})::numeric, {b.strip()})::double precision")
        else:
            res.append(f"ROUND(({_rewrite_round(inner)})::numeric)::double precision")
        i = j
    return "".join(res)


def _translate_code(code, is_ddl):
    code = code.replace("%", "%%").replace("?", "%s")
    code = re.sub(r"\s+COLLATE\s+NOCASE\b", "", code, flags=re.I)
    code = re.sub(r"\bNOT\s+LIKE\b", "NOT ILIKE", code, flags=re.I)
    code = re.sub(r"(?<!NOT )(?<!I)\bLIKE\b", "ILIKE", code, flags=re.I)
    code = re.sub(r"\bIFNULL\s*\(", "COALESCE(", code, flags=re.I)
    code = re.sub(r"\bGROUP_CONCAT\s*\(", "STRING_AGG(", code, flags=re.I)
    if re.search(r"\bROUND\s*\(", code, re.I):
        code = _rewrite_round(code)
    if is_ddl:
        code = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY(\s+AUTOINCREMENT)?", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", code, flags=re.I)
        code = re.sub(r"\bINTEGER\b", "BIGINT", code, flags=re.I)
        code = re.sub(r"\bREAL\b", "DOUBLE PRECISION", code, flags=re.I)
        code = re.sub(r"\bDATETIME\b", "TEXT", code, flags=re.I)
        code = re.sub(r"\bADD\s+COLUMN\s+(?!IF\b)", "ADD COLUMN IF NOT EXISTS ", code, flags=re.I)
        code = re.sub(r"(REFERENCES\s+\w+\s*\([^)]*\)(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:SET\s+NULL|CASCADE|RESTRICT|NO\s+ACTION|SET\s+DEFAULT))*)",
                      r"\1 DEFERRABLE INITIALLY DEFERRED", code, flags=re.I)
    return code


@functools.lru_cache(maxsize=4096)
def translate_sql(sql, id_tables=frozenset()):
    """Return (kind, pg_sql). kind: 'noop' | 'table_info' | 'query'."""
    s = sql.strip().rstrip(";").strip()
    m = _PRAGMA_TABLE_INFO.match(s)
    if m:
        return "table_info", m.group(1)
    if _PRAGMA_ANY.match(s) or _VACUUM_RE.match(s) or not s:
        return "noop", ""
    s = re.sub(r"\(\s*datetime\(\s*'now'\s*,\s*'localtime'\s*\)\s*\)", f"({_IST_NOW_TEXT})", s, flags=re.I)
    s = re.sub(r"datetime\(\s*'now'\s*,\s*'localtime'\s*\)", _IST_NOW_TEXT, s, flags=re.I)
    is_ddl = bool(_DDL_RE.match(s))
    parts = []
    for is_lit, txt in _split_outside_quotes(s):
        if is_lit:
            if txt.startswith('"'):
                parts.append(txt)  # quoted identifier
            else:
                parts.append(txt.replace("%", "%%"))
        else:
            parts.append(_translate_code(txt, is_ddl))
    out = "".join(parts)
    im = _INSERT_RE.match(out)
    if im:
        mode = (im.group(2) or "").upper()
        table = im.group(3)
        t_low = table.lower()
        _comp_map = {
            "allocation_selections": "scope_key",
            "pd_charge_slabs": "vehicle_condition",
            "service_schedule_master": "model_keyword",
            "vehicle_sales": "frame_no",
            "service_vehicles": "dedup_key",
            "psf_cards": "dedup_key",
            "advisors": "name",
            "technicians": "name",
            "cces": "name",
            "admins": "login_id",
            "uploaders": "name",
        }
        _ck = _comp_map.get(t_low)
        if _ck:
            out = re.sub(
                rf"\bON\s+CONFLICT\s*\(\s*{_ck}\s*\)",
                f"ON CONFLICT(dealer_code, {_ck})",
                out,
                count=1,
                flags=re.I,
            )
        out = re.sub(r"^\s*INSERT\s+OR\s+(IGNORE|REPLACE)\s+INTO", "INSERT INTO", out, flags=re.I)
        if mode in ("IGNORE", "REPLACE") and not re.search(r"\bON\s+CONFLICT\b", out, re.I):
            out += " ON CONFLICT DO NOTHING"
        if t_low in id_tables and not re.search(r"\bRETURNING\b", out, re.I):
            out += " RETURNING id"
    return "query", out


def split_script(script):
    stmts, cur = [], []
    for is_lit, txt in _split_outside_quotes(script):
        if is_lit:
            cur.append(txt)
            continue
        pieces = txt.split(";")
        for k, p in enumerate(pieces):
            cur.append(p)
            if k < len(pieces) - 1:
                stmt = "".join(cur).strip()
                if stmt:
                    stmts.append(stmt)
                cur = []
    tail = "".join(cur).strip()
    if tail:
        stmts.append(tail)
    return stmts


# ---------------------------------------------------------------------------
# Connection / cursor wrappers
# ---------------------------------------------------------------------------
def _map_error(exc):
    if isinstance(exc, psycopg.errors.IntegrityError):
        e = sqlite3.IntegrityError(str(exc))
    else:
        e = sqlite3.OperationalError(str(exc))
    e.__cause__ = exc
    return e


class PgCursor:
    def __init__(self, rows=None, description=None, rowcount=-1, lastrowid=None):
        self._rows = rows or []
        self._pos = 0
        self.description = description
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        r = self._rows[self._pos]
        self._pos += 1
        return r

    def fetchall(self):
        r = self._rows[self._pos :]
        self._pos = len(self._rows)
        return r

    def fetchmany(self, size=100):
        r = self._rows[self._pos : self._pos + size]
        self._pos += len(r)
        return r

    def __iter__(self):
        while True:
            r = self.fetchone()
            if r is None:
                return
            yield r

    def close(self):
        pass


class PgConnection:
    """sqlite3.Connection look-alike on top of a pooled psycopg connection."""

    def __init__(self, raw, pool):
        self._raw = raw
        self._pool = pool
        self._sp_open = False
        self.row_factory = None
        self.total_changes = 0

    # -- core --------------------------------------------------------------
    def execute(self, sql, params=()):
        kind, pg_sql = translate_sql(sql, _id_tables(self._raw))
        if kind == "noop":
            return PgCursor()
        if kind == "table_info":
            return self._run(TABLE_INFO_SQL, (pg_sql,), raw_sql=True)
        if params is None:
            params = ()
        if isinstance(params, dict):
            raise NotImplementedError("named parameters are not supported by the Postgres backend")
        cur = self._run(pg_sql, tuple(params))
        if re.match(r"^\s*(CREATE|ALTER|DROP)\s+TABLE", pg_sql, re.I):
            _id_tables.cache_clear()
        return cur

    def _run(self, pg_sql, params, raw_sql=False):
        prefix = "RELEASE SAVEPOINT _q; " if self._sp_open else ""
        full = prefix + "SAVEPOINT _q; " + pg_sql
        self._sp_open = True
        cur = ClientCursor(self._raw)
        try:
            cur.execute(full, params)
        except psycopg.Error as exc:
            try:
                with ClientCursor(self._raw) as c2:
                    c2.execute("ROLLBACK TO SAVEPOINT _q")
            except psycopg.Error:
                self._raw.rollback()
                self._sp_open = False
            raise _map_error(exc) from exc
        while cur.nextset():
            pass
        rows, desc = [], cur.description
        if desc:
            names = tuple(d.name for d in desc)
            rc = _row_class(names)
            rows = [rc(tuple(_py_value(v) for v in r)) for r in cur.fetchall()]
        lastrowid = None
        if rows and re.match(r"^\s*INSERT\b", pg_sql, re.I) and desc and desc[-1].name == "id":
            lastrowid = rows[0][-1]
        rc_count = cur.rowcount
        if rc_count and rc_count > 0 and re.match(r"^\s*(INSERT|UPDATE|DELETE)\b", pg_sql, re.I):
            self.total_changes += rc_count
        cur.close()
        return PgCursor(rows, desc, rc_count, lastrowid)

    def executemany(self, sql, seq_of_params):
        params_list = [tuple(p) for p in seq_of_params]
        if not params_list:
            return PgCursor()
        kind, pg_sql = translate_sql(sql, _id_tables(self._raw))
        if kind == "noop":
            return PgCursor()
        if kind == "query":
            pg_batch_sql = re.sub(r"\s+RETURNING\s+\w+\s*$", "", pg_sql, flags=re.I)
            try:
                if self._sp_open:
                    with ClientCursor(self._raw) as c0:
                        c0.execute("RELEASE SAVEPOINT _q")
                    self._sp_open = False
                with ClientCursor(self._raw) as c_sp:
                    c_sp.execute("SAVEPOINT _q")
                self._sp_open = True
                cur = ClientCursor(self._raw)
                cur.executemany(pg_batch_sql, params_list)
                rc_count = cur.rowcount if (cur.rowcount and cur.rowcount > 0) else len(params_list)
                if re.match(r"^\s*(INSERT|UPDATE|DELETE)\b", pg_batch_sql, re.I):
                    self.total_changes += rc_count
                cur.close()
                return PgCursor([], None, rc_count, None)
            except psycopg.Error:
                try:
                    with ClientCursor(self._raw) as c2:
                        c2.execute("ROLLBACK TO SAVEPOINT _q")
                except psycopg.Error:
                    self._raw.rollback()
                    self._sp_open = False
        last = PgCursor()
        total = 0
        for p in params_list:
            last = self.execute(sql, p)
            total += max(0, last.rowcount or 0)
        last.rowcount = total
        return last

    def executescript(self, script):
        for stmt in split_script(script):
            self.execute(stmt)
        return PgCursor()

    def cursor(self):
        return _CursorShim(self)

    def commit(self):
        self._sp_open = False
        self._raw.commit()

    def rollback(self):
        self._sp_open = False
        self._raw.rollback()

    def close(self):
        if self._raw is None:
            return
        try:
            if self._raw.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                self._raw.rollback()
        except Exception:
            pass
        self._pool.putconn(self._raw)
        self._raw = None

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.commit()
        else:
            self.rollback()
        return False


class _CursorShim:
    def __init__(self, conn):
        self._conn = conn
        self._cur = PgCursor()

    def execute(self, sql, params=()):
        self._cur = self._conn.execute(sql, params)
        return self

    def executemany(self, sql, seq):
        self._cur = self._conn.executemany(sql, seq)
        return self

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __iter__(self):
        return iter(self._cur)


_ID_TABLES = {"value": None}
_ID_LOCK = threading.Lock()


def _id_tables(raw):
    v = _ID_TABLES["value"]
    if v is not None:
        return v
    with _ID_LOCK:
        if _ID_TABLES["value"] is None:
            with raw.cursor() as c:
                c.execute(
                    "SELECT table_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND column_name = 'id'"
                )
                _ID_TABLES["value"] = frozenset(r[0].lower() for r in c.fetchall())
    return _ID_TABLES["value"]


_id_tables.cache_clear = lambda: _ID_TABLES.update(value=None)


# ---------------------------------------------------------------------------
# Pool
# ---------------------------------------------------------------------------
_POOL = {"pool": None}
_POOL_LOCK = threading.Lock()


def _configure(conn):
    _configure_adapters(conn)
    schema = os.environ.get("TVS_DB_SCHEMA", "").strip()
    sql = "SET TIME ZONE 'Asia/Kolkata'; SET idle_in_transaction_session_timeout = '15000'; SET statement_timeout = '25000'"
    if schema:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
            raise ValueError("invalid TVS_DB_SCHEMA")
        sql = f"{sql}; SET search_path TO {schema}"
    was_autocommit = conn.autocommit
    conn.execute(sql)
    if not was_autocommit:
        conn.commit()


def _effective_dsn(dsn):
    """On serverless hosts, use Supabase's transaction pooler (port 6543) instead of the session pooler
    (port 5432). Session mode caps the whole project at ~15 clients, which a few warm Vercel instances
    exhaust; transaction mode multiplexes hundreds of short-lived clients. Override with TVS_PG_POOLER_MODE."""
    mode = os.environ.get("TVS_PG_POOLER_MODE", "transaction" if os.environ.get("VERCEL") else "").strip().lower()
    if mode == "transaction" and "pooler.supabase.com:5432" in dsn:
        return dsn.replace("pooler.supabase.com:5432", "pooler.supabase.com:6543", 1)
    return dsn


class _OverflowPool:
    """Stand-in 'pool' for a one-off connection opened when the shared pool is busy: putconn closes it."""

    def putconn(self, raw):
        try:
            raw.close()
        except Exception:
            pass


_OVERFLOW = _OverflowPool()


def _is_emaxconn(exc):
    msg = str(exc).lower()
    return "emaxconn" in msg or "max client connections" in msg


def _connect_direct(dsn):
    """Open a short-lived connection that closes immediately on conn.close() (ideal for serverless + port 6543)."""
    for attempt in range(6):
        try:
            raw = psycopg.connect(dsn, autocommit=True, prepare_threshold=None, connect_timeout=8)
            try:
                _configure(raw)
                raw.autocommit = False
                return PgConnection(raw, _OVERFLOW)
            except Exception:
                try:
                    raw.close()
                except Exception:
                    pass
                raise
        except Exception as exc:
            if attempt < 5 and _is_emaxconn(exc):
                import random as _r
                import time as _t
                _t.sleep(min(2.0, 0.25 * (attempt + 1)) + _r.uniform(0.0, 0.25))
                continue
            raise


def get_pg_connection(dsn, max_size=3):
    dsn = _effective_dsn(dsn)
    # On Vercel serverless, frozen Lambda containers keep pooled TCP sockets open on Supavisor (port 6543)
    # because background reaper threads cannot run while frozen, exhausting Supavisor's 200-client limit.
    # Use short-lived direct connections to Supavisor transaction mode so conn.close() frees the slot at once.
    use_pool = os.environ.get("TVS_PG_USE_POOL", "0" if os.environ.get("VERCEL") else "1").strip().lower() not in ("0", "false", "no")
    if not use_pool:
        return _connect_direct(dsn)

    pool = _POOL["pool"]
    if pool is None:
        with _POOL_LOCK:
            pool = _POOL["pool"]
            if pool is None:
                pool = ConnectionPool(
                    dsn,
                    min_size=0,
                    max_size=max_size,
                    max_idle=10,
                    max_lifetime=180,
                    configure=_configure,
                    kwargs={"autocommit": False, "prepare_threshold": None, "connect_timeout": 8},
                    timeout=20,
                    open=True,
                )
                _POOL["pool"] = pool
    for _attempt in range(3):
        try:
            raw = pool.getconn(timeout=4)
            return PgConnection(raw, pool)
        except PoolTimeout:
            # Pool exhausted (e.g. a request that already holds a connection asks for another one).
            # Waiting here can deadlock every worker, so open a short-lived extra connection instead.
            return _connect_direct(dsn)
        except Exception as _pe:
            if _attempt < 2 and _is_emaxconn(_pe):
                import time as _t
                _t.sleep(0.25 * (_attempt + 1))
                continue
            raise
