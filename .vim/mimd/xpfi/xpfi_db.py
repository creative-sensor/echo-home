#!/usr/bin/env python
"""
xpfi's hands on the databases: one adapter per engine, all with the same face —

  connect() -> version · run(q) -> result · explain(q, analyze) -> plan result · schema() -> tree nodes ·
  stats(topic, obj) -> result (built-in diagnostics) · bench(q, n) -> times · classify(q) -> read | write | danger ·
  objects(q) -> object paths a query touches · fingerprint(q) -> the query's shape (literals as ?) ·
  export(q, path, fmt, …) -> the whole result of a read streamed to a file (csv / jsonl) on a connection of its own

Engines: postgres (psycopg 3 / psycopg2, else the psql CLI), mongodb (pymongo, else mongosh), redis (RESP over a
socket: no driver), memgraph and neo4j (the neo4j driver), clickhouse (HTTP), sqlite (built in), duckdb (its module).

A result is a plain dict, kept as JSON (contexts/c<n>/results/r<k>.json) and rendered by xpfi_render:
  {"kind": "rows"|"docs"|"plan"|"bench"|"text"|"error", "columns": [{"name", "type"}], "rows": [[..]] | [{doc}],
   "total": n|None, "truncated": bool, "ms": float, "note": "..", "plan": {...}, "insights": [..]}
Types are coarse: int num text bool time json uuid bytes list node rel path any.

Safety: reads run in read-only transactions where the engine has them (postgres, sqlite, clickhouse readonly=2),
with a statement timeout; classify() tells the agent what needs the user's approval; EXPLAIN ANALYZE / PROFILE of a
write runs inside a transaction that is rolled back.
"""
import csv
import io
import json
import math
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import threading
import time
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
from xpfi_graph import replace as safe_replace   # rides out Windows file locks

ENGINES = ("postgres", "mongodb", "redis", "memgraph", "neo4j", "clickhouse", "sqlite", "duckdb")
SCHEMES = {"postgres": "postgres", "postgresql": "postgres", "pg": "postgres", "mongodb": "mongodb",
           "mongodb+srv": "mongodb", "mongo": "mongodb", "redis": "redis", "rediss": "redis", "bolt": "memgraph",
           "memgraph": "memgraph", "neo4j": "neo4j", "neo4j+s": "neo4j", "clickhouse": "clickhouse",
           "clickhouses": "clickhouse", "sqlite": "sqlite", "duckdb": "duckdb"}
LANG = {"postgres": "sql", "sqlite": "sql", "duckdb": "sql", "clickhouse": "sql", "memgraph": "cypher",
        "neo4j": "cypher", "mongodb": "mongo", "redis": "redis"}


class DbError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def expand(s: str) -> str:
    """${VAR} and ~ in a connection setting."""
    s = re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), str(s or ""))
    return os.path.expanduser(s) if s.startswith("~") else s


def mask(url: str) -> str:
    """The URL with its password hidden."""
    return re.sub(r"(//[^:/@]*:)([^@]*)(@)", r"\1***\3", str(url or ""))   # redis://:pw@ too (no user)


def engine_of(cfg: dict) -> str:
    e = str(cfg.get("engine") or "").lower()
    if e in ("postgresql", "pg"):
        e = "postgres"
    if e == "mongo":
        e = "mongodb"
    if e in ENGINES:
        return e
    scheme = urlparse(str(cfg.get("url") or "")).scheme.lower()
    if scheme in SCHEMES:
        return SCHEMES[scheme]
    url = str(cfg.get("url") or "")
    if url.endswith((".db", ".sqlite", ".sqlite3")):
        return "sqlite"
    if url.endswith(".duckdb"):
        return "duckdb"
    raise DbError(f"cannot tell the engine of {mask(url) or cfg}: give engine: postgres|mongodb|redis|memgraph|neo4j|"
                  "clickhouse|sqlite|duckdb")


def utc_iso(v) -> str:
    """A datetime as ISO 8601 in UTC with Z (naive ones are taken as UTC)."""
    if v.tzinfo is not None:
        v = v.astimezone(timezone.utc).replace(tzinfo=None)
    s = v.isoformat()
    return s + "Z"


def jsafe(v):
    """A driver value as JSON (graph values keep their shape: {"_t": "node"|"rel"|"path", ..})."""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else str(v)
    if isinstance(v, Decimal):
        if not v.is_finite():
            return str(v)
        f = float(v)
        return f if abs(f) < 1e15 else str(v)
    if isinstance(v, datetime):
        return utc_iso(v)
    if isinstance(v, (date, dtime)):
        return v.isoformat()
    if isinstance(v, timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return "\\x" + b[:48].hex() + ("…" if len(b) > 48 else "")
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, dict):
        return {str(k): jsafe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [jsafe(x) for x in v]
    if hasattr(v, "labels") and hasattr(v, "element_id"):  # neo4j Node
        return {"_t": "node", "id": str(getattr(v, "id", v.element_id)), "labels": sorted(v.labels),
                "props": {k: jsafe(x) for k, x in dict(v).items()}}
    if hasattr(v, "start_node") and hasattr(v, "type"):  # neo4j Relationship
        return {"_t": "rel", "type": v.type, "props": {k: jsafe(x) for k, x in dict(v).items()},
                "start": str(getattr(v.start_node, "id", "")), "end": str(getattr(v.end_node, "id", ""))}
    if hasattr(v, "relationships") and hasattr(v, "nodes"):  # neo4j Path
        return {"_t": "path", "nodes": [jsafe(n) for n in v.nodes], "rels": [jsafe(r) for r in v.relationships]}
    if hasattr(v, "iso_format"):  # neo4j temporal types
        try:
            return v.iso_format()
        except Exception:
            pass
    if hasattr(v, "to_native"):
        try:
            return jsafe(v.to_native())
        except Exception:
            pass
    return str(v)


def infer_type(values) -> str:
    seen = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            seen.add("bool")
        elif isinstance(v, int):
            seen.add("int")
        elif isinstance(v, float):
            seen.add("num")
        elif isinstance(v, dict):
            seen.add(v.get("_t") if v.get("_t") in ("node", "rel", "path") else
                     "time" if "$date" in v else "json")
        elif isinstance(v, list):
            seen.add("list")
        elif isinstance(v, str):
            seen.add("time" if re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", v) else "text")
        if len(seen) > 2:
            break
    if not seen:
        return "any"
    if seen <= {"int", "num"}:
        return "num" if "num" in seen else "int"
    return seen.pop() if len(seen) == 1 else "any"


TYPE_CATS = [(r"\b(bool|boolean)\b", "bool"), (r"(int|serial|oid|uint)", "int"),
             (r"(numeric|decimal|real|double|float|money)", "num"), (r"(timestamp|date|time|interval)", "time"),
             (r"(json|map|tuple|object|document)", "json"), (r"uuid", "uuid"), (r"(bytea|blob|binary)", "bytes"),
             (r"(\[\]|array|list)", "list")]


def type_cat(name: str) -> str:
    n = str(name or "").lower()
    if n.startswith("array(") or n.endswith("[]") or n.startswith("_"):
        return "list"
    for pat, cat in TYPE_CATS:
        if re.search(pat, n):
            return cat
    return "text"


def rows_result(names: List[str], types: List[str], rows: List[list], fetch: int, ms: float, note: str = "",
                total=None) -> dict:
    trunc = len(rows) > fetch
    rows = [[jsafe(v) for v in r] for r in rows[:fetch]]
    cols = []
    for i, n in enumerate(names):
        t = types[i] if i < len(types) and types[i] else ""
        cat = type_cat(t) if t else infer_type(r[i] for r in rows if i < len(r))
        if cat == "text" and not t:
            cat = infer_type(r[i] for r in rows if i < len(r))
        cols.append({"name": str(n), "type": cat, "db_type": t or ""})
    return {"kind": "rows", "columns": cols, "rows": rows, "total": total if total is not None else
            (None if trunc else len(rows)), "truncated": trunc, "ms": round(ms, 3), "note": note}


def text_result(text: str, ms: float = 0.0, note: str = "") -> dict:
    return {"kind": "text", "text": str(text), "ms": round(ms, 3), "note": note}


def percentile(xs: List[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    return s[int(k)] if f == c else s[f] + (s[c] - s[f]) * (k - f)


def bench_result(times: List[float], label: str = "", note: str = "") -> dict:
    t = [round(x, 3) for x in times]
    return {"kind": "bench", "runs": t, "n": len(t), "p50": round(percentile(t, 0.5), 3),
            "p95": round(percentile(t, 0.95), 3), "min": min(t) if t else 0, "max": max(t) if t else 0,
            "mean": round(sum(t) / len(t), 3) if t else 0, "label": label, "note": note,
            "ms": round(sum(t), 3)}


# ---------------------------------------------------------------- export: a whole result to a file
EXPORT_FORMATS = ("csv", "jsonl")


class ExportStop(Exception):
    """An export stops early: a limit, or the user."""


def csv_cell(v) -> str:
    v = jsafe(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v)


class Sink:
    """The file an export writes: <path>.part until it ends, then renamed. Counts records (CSV: newlines outside
    quotes, so a value holding a newline stays one row; JSONL: lines) and stops at max_rows / max_bytes or when
    cancel is set (what was written is kept, marked incomplete)."""

    def __init__(self, path: str, fmt: str, max_rows: int = 0, max_bytes: int = 0, cancel=None, header: bool = True):
        if fmt not in EXPORT_FORMATS + ("raw",):   # raw: a command's output as printed (records = lines)
            raise DbError(f"export formats: {', '.join(EXPORT_FORMATS)}")
        self.path, self.fmt = path, fmt
        self.part = path + ".part"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.f = open(self.part, "wb")
        self.max_rows, self.max_bytes = int(max_rows or 0), int(max_bytes or 0)
        self.cancel = cancel
        self.header = header and fmt == "csv"
        self.records = 0
        self.bytes = 0
        self.inq = False
        self.stopped = ""
        self.t0 = time.perf_counter()

    @property
    def rows(self) -> int:
        return max(0, self.records - (1 if self.header else 0))

    def check(self, more: bool = False):
        """more: a record is about to be written (stop once max_rows are in); else after a raw chunk."""
        if self.cancel is not None and self.cancel.is_set():
            self.stopped = "stopped by the user"
        elif self.max_rows and more and self.rows >= self.max_rows:
            self.stopped = f"row limit {self.max_rows}"
        elif self.max_bytes and self.bytes >= self.max_bytes:
            self.stopped = f"size limit {human_bytes(self.max_bytes)}"
        if self.stopped:
            raise ExportStop(self.stopped)

    def _put(self, b: bytes, records: int, raw: bool = False):
        if not raw:
            self.check(more=True)
        self.f.write(b)
        self.bytes += len(b)
        self.records += records
        if raw:
            self.check()

    def _ends(self, chunk: bytes) -> List[int]:
        """Offsets just past each record's end in chunk (CSV: a newline outside quotes); updates the quote state."""
        if self.fmt != "csv":
            out, i = [], chunk.find(b"\n")
            while i >= 0:
                out.append(i + 1)
                i = chunk.find(b"\n", i + 1)
            return out
        out, pos, inq = [], 0, self.inq
        while True:
            nl = chunk.find(b"\n", pos)
            if nl < 0:
                inq ^= chunk.count(b'"', pos) % 2 == 1
                break
            inq ^= chunk.count(b'"', pos, nl) % 2 == 1
            if not inq:
                out.append(nl + 1)
            pos = nl + 1
        self.inq = inq
        return out

    def raw(self, chunk: bytes):
        """Bytes as the server sends them (COPY, ClickHouse): cut at the exact record when max_rows is reached."""
        if not chunk:
            return
        if self.cancel is not None and self.cancel.is_set():
            self.check()
        if self.max_rows:
            room = self.max_rows + (1 if self.header else 0) - self.records  # records still allowed
            if room <= 0:  # more bytes after the last allowed record: another record
                self.stopped = f"row limit {self.max_rows}"
                raise ExportStop(self.stopped)
            ends = self._ends(chunk)
            if len(ends) >= room:  # the last allowed record ends in this chunk: nothing after it is written
                cut = ends[room - 1]
                self._put(chunk[:cut], room, raw=True)
                if cut < len(chunk):
                    self.stopped = f"row limit {self.max_rows}"
                    raise ExportStop(self.stopped)
                return
            self._put(chunk, len(ends), raw=True)
            return
        self._put(chunk, len(self._ends(chunk)), raw=True)

    def line(self, text: str):
        self._put((text + "\n").encode("utf-8"), 1)

    def _csv(self, values: List[str]):
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(values)
        self._put(buf.getvalue().encode("utf-8"), 1)

    def columns(self, names: List[str]):
        if self.fmt == "csv":
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerow([str(x) for x in names])
            b = buf.getvalue().encode("utf-8")
            self.f.write(b)
            self.bytes += len(b)
            self.records += 1

    def row(self, names: List[str], values: list):
        if self.fmt == "csv":
            self._csv([csv_cell(v) for v in values])
        else:
            self.line(json.dumps({str(k): jsafe(v) for k, v in zip(names, values)}, ensure_ascii=False, default=str))

    def doc(self, d: dict):
        self.line(json.dumps(jsafe(d), ensure_ascii=False, default=str))

    def close(self, ok: bool) -> dict:
        try:
            self.f.close()
        except OSError:
            pass
        if ok or self.stopped:
            safe_replace(self.part, self.path)
        else:
            try:
                os.remove(self.part)
            except OSError:
                pass
        return {"path": self.path, "format": self.fmt, "rows": self.rows, "bytes": self.bytes,
                "ms": round((time.perf_counter() - self.t0) * 1000, 1), "complete": bool(ok and not self.stopped),
                "note": self.stopped}


def export_run(sink: Sink, write) -> dict:
    """write(sink) writes the whole result; the export's outcome (a limit or the user: kept, incomplete)."""
    try:
        write(sink)
    except ExportStop:
        return sink.close(False)
    except DbError:
        sink.close(False)
        raise
    except Exception as e:
        sink.close(False)
        raise DbError(str(e).strip().split("\n")[0][:400])
    return sink.close(True)


# ---------------------------------------------------------------- SQL text
_SQL_TOKEN = re.compile(r"""('(?:[^']|'')*')|("(?:[^"]|"")*")|(--[^\n]*)|(/\*.*?\*/)|(\$\$.*?\$\$)""", re.S)


def sql_strip(q: str, keep_idents: bool = True) -> str:
    """The SQL with comments removed and string literals as '?' (quoted identifiers kept)."""
    def sub(m):
        if m.group(1) or m.group(5):
            return "'?'"
        if m.group(2):
            return m.group(2) if keep_idents else '"?"'
        return " "
    return _SQL_TOKEN.sub(sub, q or "")


def sql_statements(q: str) -> List[str]:
    """Statements of a script (semicolons outside literals and comments)."""
    out, cur, i = [], [], 0
    s = q or ""
    for m in _SQL_TOKEN.finditer(s):
        part = s[i:m.start()]
        for ch in part:
            if ch == ";":
                out.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        cur.append(m.group(0))
        i = m.end()
    for ch in s[i:]:
        if ch == ";":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if sql_strip(x).strip()]


READ_SQL = ("select", "with", "show", "explain", "values", "table", "describe", "desc", "exists", "pragma")
DANGER_SQL = ("drop", "truncate")
NO_TXN_SQL = re.compile(r"^\s*(vacuum|create\s+database|drop\s+database|create\s+index\s+concurrently|"
                        r"drop\s+index\s+concurrently|reindex\s+.*concurrently|alter\s+system|cluster\b)", re.I | re.S)


def classify_sql(q: str) -> Tuple[str, str]:
    """(read | write | danger, why)"""
    worst, why = "read", ""
    stmts = sql_statements(q)
    if not stmts:
        return "read", "empty"
    for st in stmts:
        s = sql_strip(st).strip().lower()
        s = re.sub(r"\s+", " ", s)
        head = s.split(" ", 1)[0].strip("(")
        lvl, w = "read", ""
        if head in DANGER_SQL:
            lvl, w = "danger", head.upper()
        elif head in ("delete", "update") and not re.search(r"\bwhere\b", s):
            lvl, w = "danger", f"{head.upper()} without WHERE"
        elif head == "alter" and re.search(r"\bdrop\b", s):
            lvl, w = "danger", "ALTER … DROP"
        elif head == "explain":
            inner = re.sub(r"^explain\s*(\([^)]*\))?\s*(analy[sz]e\s*)?(verbose\s*)?", "", s)
            if re.search(r"\banaly[sz]e\b", s[:60]) and inner.split(" ", 1)[0] not in READ_SQL:
                lvl, w = "write", "EXPLAIN ANALYZE runs the statement"
        elif head == "with":
            if re.search(r"\b(insert|update|delete|merge)\b", s):
                lvl, w = "write", "data-modifying WITH"
        elif head == "pragma":
            if "=" in s:
                lvl, w = "write", "PRAGMA assignment"
        elif head == "select":
            if re.search(r"\binto\s+(?!outfile)\w", s) and not re.search(r"\binto\s+strict\b", s):
                lvl, w = "write", "SELECT INTO creates a table"
            elif re.search(r"\b(pg_terminate_backend|pg_cancel_backend|pg_reload_conf|setval|nextval|"
                           r"pg_stat_statements_reset|pg_stat_reset|lo_unlink|dblink_exec)\s*\(", s):
                lvl, w = "write", "a function with side effects"
        elif head not in READ_SQL:
            lvl, w = "write", head.upper()
        rank = {"read": 0, "write": 1, "danger": 2}
        if rank[lvl] > rank[worst]:
            worst, why = lvl, w
    return worst, why


def sql_fingerprint(q: str) -> str:
    s = sql_strip(q)
    s = re.sub(r"'\?'", "?", s)
    s = re.sub(r"(?<![\w.])-?\d+(\.\d+)?(e[+-]?\d+)?\b", "?", s, flags=re.I)
    s = re.sub(r"\bin\s*\(\s*\?(\s*,\s*\?)*\s*\)", "in (?)", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip().rstrip(";").strip()
    return s


_SQL_REL = re.compile(r'\b(from|join|update|into|table)\s+(?:only\s+)?((?:"[^"]+"|[A-Za-z_][\w$]*)'
                      r'(?:\.(?:"[^"]+"|[A-Za-z_][\w$]*))?)(\s*\()?', re.I)


def sql_relations(q: str) -> List[str]:
    out = []
    for m in _SQL_REL.finditer(sql_strip(q)):
        if m.group(3):  # a function: FROM generate_series(…)
            continue
        name = m.group(2).replace('"', "")
        if name.lower() in ("select", "lateral", "unnest", "set", "values"):
            continue
        out.append(name)
    return list(dict.fromkeys(out))


def cypher_classify(q: str) -> Tuple[str, str]:
    s = re.sub(r"\s+", " ", sql_strip(q)).lower()
    s = re.sub(r"//[^\n]*", " ", s)
    if re.search(r"\b(drop|detach delete)\b", s) and not re.search(r"\bwhere\b", s) or \
            re.search(r"\bstorage mode\b|\bdrop graph\b|\bfree memory\b", s):
        return "danger", "DROP / DETACH DELETE without WHERE"
    if re.search(r"\b(create|merge|set|delete|remove|load csv|foreach)\b", s):
        return "write", "a write clause"
    m = re.search(r"\bcall\s+([\w.]+)", s)
    if m and not re.match(r"(db\.(labels|relationshiptypes|propertykeys|schema|indexes|constraints)|schema\.|"
                           r"mg\.(procedures|functions|transformations)|dbms\.(components|procedures|functions)|"
                           r"apoc\.meta)", m.group(1)):
        return "write", f"procedure {m.group(1)} (may write)"
    return "read", ""


def cypher_labels(q: str) -> List[str]:
    s = sql_strip(q)
    out = [":" + x for x in re.findall(r"\(\s*\w*\s*:\s*`?(\w+)`?", s)]
    out += ["-" + x for x in re.findall(r"\[\s*\w*\s*:\s*`?(\w+)`?", s)]
    return list(dict.fromkeys(out))


def json_fingerprint(v):
    if isinstance(v, dict):
        return {k: json_fingerprint(x) for k, x in v.items()}
    if isinstance(v, list):
        return [json_fingerprint(x) for x in v[:3]]
    return "?"


# ---------------------------------------------------------------- the base adapter
# ---------------------------------------------------------------- data profiles
PROFILABLE = ("table", "view", "collection", "label", "edge", "pattern")
MISSING = object()   # a document without the field (not the same as null)
CATS = ("int", "num", "bool", "time", "json", "uuid", "bytes", "list", "node", "rel", "path")


def sql_ident(path: str) -> str:
    """public.orders → public.orders; My Table → "My Table" (each part quoted when it needs to be)."""
    parts = re.findall(r'"(?:[^"]|"")+"|[^.]+', str(path or ""))
    out = []
    for p in parts:
        if p.startswith('"') or re.fullmatch(r"[a-z_][a-z0-9_$]*", p):
            out.append(p)
        else:
            out.append('"' + p.replace('"', '""') + '"')
    return ".".join(out)


def flatten_doc(d: dict, prefix: str = "", depth: int = 0) -> dict:
    """{"a": {"b": 1}} → {"a.b": 1} (two levels; lists stay values)."""
    out = {}
    for k, v in (d or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 1 and not any(str(x).startswith("$") for x in v) and \
                v.get("_t") not in ("node", "rel", "path"):
            out.update(flatten_doc(v, key + ".", depth + 1))
        else:
            out[key] = v
    return out


def _pkey(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, default=str)[:200]
    return v if isinstance(v, (int, float, bool)) or v is None else str(v)[:200]


def profile_columns(names: List[str], rows: List[list], types: Optional[List[str]] = None) -> List[dict]:
    """Per column, over the sample: n, nulls, missing (documents without it), distinct, top value + share, min,
    max, mean (numbers), the text length, empty strings."""
    out = []
    for i, name in enumerate(names):
        raw = [r[i] if i < len(r) else MISSING for r in rows]
        missing = sum(1 for v in raw if v is MISSING)
        vals = [v for v in raw if v is not MISSING]
        nonnull = [v for v in vals if v is not None]
        t = types[i] if types and i < len(types) else ""
        cat = (t if t in CATS else type_cat(t)) if t and t not in ("any", "text") else infer_type(nonnull[:500])
        counts: Dict = {}
        for v in nonnull:
            k = _pkey(v)
            counts[k] = counts.get(k, 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:5]
        st = {"name": str(name), "type": cat, "n": len(raw), "nulls": len(vals) - len(nonnull), "missing": missing,
              "distinct": len(counts), "top": [[jsafe(k), c] for k, c in top]}
        nums = [v for v in nonnull if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if nums and len(nums) >= len(nonnull) * 0.9:
            st.update(min=min(nums), max=max(nums), mean=round(sum(nums) / len(nums), 4),
                      neg=sum(1 for v in nums if v < 0), zero=sum(1 for v in nums if v == 0))
        strs = [v for v in nonnull if isinstance(v, str)]
        if strs:
            lens = [len(v) for v in strs]
            st.update(len_avg=round(sum(lens) / len(lens), 1), len_max=max(lens),
                      empty=sum(1 for v in strs if not v.strip()))
            if cat == "time" or (len(strs) >= len(nonnull) * 0.9 and
                                 all(re.match(r"^\d{4}-\d\d-\d\d", v) for v in strs[:50])):
                st.update(type="time", min=min(strs), max=max(strs))
        out.append(st)
    return out


def profile_result(node: dict, cols: List[dict], n: int, total, ms: float, engine: str, note: str = "") -> dict:
    def share(c, k):
        return round(100.0 * k / c["n"], 1) if c["n"] else None

    rows = []
    for c in cols:
        top = c["top"][0] if c["top"] else None
        rows.append([c["name"], c["type"], share(c, c["nulls"] + c["missing"]), c["distinct"],
                     clip_text(top[0], 40) if top else None, share(c, top[1]) if top else None,
                     clip_text(c.get("min"), 30), clip_text(c.get("max"), 30), c.get("len_avg")])
    res = rows_result(["column", "type", "null %", "distinct", "top value", "top %", "min", "max", "avg len"],
                      ["text", "text", "num", "int", "text", "num", "text", "text", "num"], rows, 100000, ms)
    of = f" of ~{human_n(total)}" if total not in (None, "") else ""
    res["note"] = (f"profile of {node.get('path')}: a sample of {n} {'documents' if engine == 'mongodb' else 'rows'}"
                   f"{of}" + (f" · {note}" if note else ""))
    res["profile"] = {"object": node.get("path"), "id": node.get("id"), "kind": node.get("kind"), "sample": n,
                      "total": total, "cols": cols}
    return res


def clip_text(v, n: int):
    if v is None:
        return None
    s = v if isinstance(v, str) else json.dumps(jsafe(v), default=str) if isinstance(v, (dict, list)) else v
    return s[:n] + "…" if isinstance(s, str) and len(s) > n else s


class Adapter:
    engine = ""
    lang = "sql"
    TOPICS: Tuple[str, ...] = ()
    EXPORT = "csv"       # the file format of an export, unless asked
    WHOLE = 200000       # rows an engine that cannot stream exports at most (held in memory)

    def __init__(self, name: str, cfg: dict, timeout: float = 30.0, fetch: int = 500):
        self.name, self.cfg = name, dict(cfg or {})
        self.url = expand(self.cfg.get("url") or "")
        self.timeout, self.fetch = float(timeout), int(fetch)
        self.lock = threading.RLock()
        self.version = ""
        self.via = ""        # the driver or CLI used
        self.error = ""
        self.up = False

    # the face
    def connect(self) -> str:
        raise NotImplementedError

    def close(self):
        self.up = False

    def run(self, q: str, write: bool = False) -> dict:
        raise NotImplementedError

    def explain(self, q: str, analyze: bool = False) -> dict:
        return text_result(f"explain is not available for {self.engine}: use bench, or stats")

    def schema(self) -> List[dict]:
        return []

    def stats(self, topic: str, obj: str = "") -> dict:
        return text_result(f"no stats topic {topic!r} for {self.engine} (topics: {', '.join(self.TOPICS)})")

    def bench(self, q: str, n: int) -> List[float]:
        times = []
        t_end = time.time() + max(5.0, self.timeout)
        for _ in range(max(1, n)):
            t0 = time.perf_counter()
            self.run(q)
            times.append((time.perf_counter() - t0) * 1000)
            if time.time() > t_end:
                break
        return times

    # health and data profiles
    PING = "SELECT 1"

    def ping(self):
        """One round trip to the server; raises when it does not answer (the monitor's check)."""
        with self.lock:
            self.connect()
            try:
                self.run(self.PING)
            except Exception:
                self.close()
                raise

    def sample_q(self, node: dict, n: int):
        """A read returning up to n rows of a table-like object: the sample of its data profile."""
        return f"SELECT * FROM {sql_ident(node['path'])} LIMIT {int(n)}"

    def profile(self, node: dict, n: int = 5000) -> dict:
        """What the data of a table, collection or label looks like, from a sample of n rows (on a connection of its
        own): per column the nulls, the distinct values, the top value and its share, the range, the text length."""
        if node.get("kind") not in PROFILABLE:
            raise DbError(f"profile works on a table, view, collection, label, edge type or key pattern "
                          f"(not a {node.get('kind')})")
        a = type(self)(self.name, self.cfg, timeout=max(self.timeout, 60.0), fetch=n)
        a.engine = self.engine
        try:
            a.connect()
            res = a.run(self.sample_q(node, n))
        finally:
            a.close()
        if res.get("kind") not in ("rows", "docs"):
            raise DbError(f"no rows to profile ({res.get('kind')})")
        names = [c["name"] for c in res.get("columns") or []]
        rows = res.get("rows") or []
        if rows and isinstance(rows[0], dict):
            docs = [flatten_doc(d) for d in rows]
        elif names == ["p"] or (len(names) == 1 and rows and isinstance(rows[0][0], dict)):
            docs = [flatten_doc(r[0] if isinstance(r[0], dict) else {"value": r[0]}) for r in rows]
        else:
            docs = None
        if docs is not None:
            names = []
            for d in docs[:500]:
                for k in d:
                    if k not in names:
                        names.append(k)
            rows = [[d.get(k, MISSING) for k in names] for d in docs]
        meta = node.get("meta") or {}
        total = meta.get("rows") if meta.get("rows") is not None else meta.get("count")
        cols = profile_columns(names, rows, [c.get("db_type") or c.get("type") for c in res.get("columns") or []]
                               if docs is None else None)
        return profile_result(node, cols, len(rows), total, res.get("ms") or 0.0, self.engine)

    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        """The whole result of a read written to path (csv or jsonl), on a connection of its own (the agent goes on
        with this one). This generic way runs the query on a fresh adapter with fetch = max_rows and writes what it
        returns; engines that can stream (postgres COPY, sqlite/duckdb cursors, clickhouse HTTP, bolt records,
        pymongo cursors) override it."""
        fmt = fmt or self.EXPORT
        cap = min(max_rows or self.WHOLE, self.WHOLE)
        a = type(self)(self.name, self.cfg, timeout=timeout, fetch=cap)
        a.engine = self.engine
        try:
            res = a.run(q)
        finally:
            a.close()

        def write(s: Sink):
            if res.get("kind") not in ("rows", "docs"):
                raise DbError("nothing to export: this returns no rows")
            names = [c["name"] for c in res.get("columns") or []]
            if res["kind"] == "docs" and fmt == "jsonl":
                for d in res.get("rows") or []:
                    s.doc(d)
                return
            s.columns(names)
            for r in res.get("rows") or []:
                s.row(names, [r.get(n) for n in names] if isinstance(r, dict) else r)

        out = export_run(Sink(path, fmt, max_rows, max_bytes, cancel), write)
        if res.get("truncated") and out["complete"]:
            out.update(complete=False, note=f"row limit {cap}" + ("" if cap == max_rows else
                                                                  f" ({self.engine} exports in one piece)"))
        return out

    def classify(self, q: str) -> Tuple[str, str]:
        return classify_sql(q)

    def fingerprint(self, q: str) -> str:
        return sql_fingerprint(q)

    def objects(self, q: str) -> List[str]:
        return sql_relations(q)

    def where(self) -> str:
        u = urlparse(self.url)
        if u.hostname:
            return f"{u.hostname}:{u.port or ''}".rstrip(":") + (u.path if u.path not in ("", "/") else "")
        return mask(self.url)

    def describe(self) -> str:
        return f"{self.engine} {self.version}".strip()

    # schema nodes
    @staticmethod
    def node(nid: str, parent: Optional[str], kind: str, name: str, detail: str = "", path: str = "", **meta) -> dict:
        return {"id": nid, "parent": parent, "kind": kind, "name": name, "detail": detail, "path": path or name,
                "meta": {k: jsafe(v) for k, v in meta.items() if v is not None}}


def human_bytes(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_n(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return str(n)
    if abs(n) >= 1e9:
        return f"{n / 1e9:.1f}G"
    if abs(n) >= 1e6:
        return f"{n / 1e6:.1f}M"
    if abs(n) >= 1e4:
        return f"{n / 1e3:.0f}k"
    if abs(n) >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{n:.0f}"


# ---------------------------------------------------------------- postgres
PG_OIDS = {16: "boolean", 17: "bytea", 18: "char", 19: "name", 20: "bigint", 21: "smallint", 23: "integer",
           25: "text", 26: "oid", 114: "json", 3802: "jsonb", 700: "real", 701: "double precision", 1700: "numeric",
           1042: "character", 1043: "character varying", 1082: "date", 1083: "time", 1114: "timestamp",
           1184: "timestamp with time zone", 1186: "interval", 2950: "uuid", 790: "money", 869: "inet", 650: "cidr",
           1000: "boolean[]", 1005: "smallint[]", 1007: "integer[]", 1016: "bigint[]", 1009: "text[]",
           1015: "character varying[]", 1021: "real[]", 1022: "double precision[]", 1231: "numeric[]", 199: "json[]",
           3807: "jsonb[]", 2951: "uuid[]", 1185: "timestamptz[]", 2249: "record", 1266: "timetz", 1560: "bit",
           1562: "varbit", 3614: "tsvector", 600: "point", 142: "xml", 2278: "void"}
CURSORABLE = ("select", "with", "values", "table")

PG_SCHEMA_SQL = r"""
SELECT json_build_object(
 'version', current_setting('server_version'),
 'db', current_database(),
 'bytes', pg_database_size(current_database()),
 'tables', (SELECT coalesce(json_agg(x), '[]') FROM (
    SELECT n.nspname AS s, c.relname AS t, c.relkind AS k, greatest(c.reltuples,0)::bigint AS rows,
           pg_total_relation_size(c.oid) AS bytes, obj_description(c.oid,'pg_class') AS cmt
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE c.relkind IN ('r','v','m','p','f') AND n.nspname NOT IN ('pg_catalog','information_schema')
      AND n.nspname NOT LIKE 'pg_toast%' AND NOT c.relispartition AND NOT EXISTS (SELECT 1 FROM pg_depend dp WHERE dp.objid=c.oid AND dp.deptype='e')
    ORDER BY 1,2 LIMIT 2000) x),
 'columns', (SELECT coalesce(json_agg(x), '[]') FROM (
    SELECT n.nspname AS s, c.relname AS t, a.attname AS c, format_type(a.atttypid,a.atttypmod) AS ty,
           a.attnotnull AS nn, a.attnum AS i, pg_get_expr(d.adbin, d.adrelid) AS def
    FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
    LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
    WHERE a.attnum>0 AND NOT a.attisdropped AND c.relkind IN ('r','v','m','p','f') AND NOT c.relispartition
      AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND NOT EXISTS (SELECT 1 FROM pg_depend dp WHERE dp.objid=c.oid AND dp.deptype='e')
    ORDER BY 1,2,a.attnum LIMIT 20000) x),
 'cons', (SELECT coalesce(json_agg(x), '[]') FROM (
    SELECT n.nspname AS s, c.relname AS t, con.conname AS name, con.contype AS ty,
      (SELECT array_agg(a.attname ORDER BY k.ord) FROM unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
         JOIN pg_attribute a ON a.attrelid=con.conrelid AND a.attnum=k.attnum) AS cols,
      fn.nspname AS fs, fc.relname AS ft,
      (SELECT array_agg(a.attname ORDER BY k.ord) FROM unnest(con.confkey) WITH ORDINALITY k(attnum, ord)
         JOIN pg_attribute a ON a.attrelid=con.confrelid AND a.attnum=k.attnum) AS fcols
    FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
    LEFT JOIN pg_class fc ON fc.oid=con.confrelid LEFT JOIN pg_namespace fn ON fn.oid=fc.relnamespace
    WHERE con.contype IN ('p','u','f') AND n.nspname NOT IN ('pg_catalog','information_schema') LIMIT 5000) x),
 'indexes', (SELECT coalesce(json_agg(x), '[]') FROM (
    SELECT n.nspname AS s, c.relname AS t, i.relname AS name, pg_get_indexdef(x.indexrelid) AS def,
      x.indisunique AS uniq, x.indisprimary AS pk, pg_relation_size(x.indexrelid) AS bytes,
      coalesce(st.idx_scan,0) AS scans,
      (SELECT array_agg(a.attname ORDER BY k.ord) FROM unnest(x.indkey::int2[]) WITH ORDINALITY k(attnum, ord)
         JOIN pg_attribute a ON a.attrelid=x.indrelid AND a.attnum=k.attnum) AS cols
    FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid JOIN pg_class i ON i.oid=x.indexrelid
    JOIN pg_namespace n ON n.oid=c.relnamespace LEFT JOIN pg_stat_all_indexes st ON st.indexrelid=x.indexrelid
    WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' LIMIT 5000) x)
) AS schema
"""

PG_STATS = {
    "tables": r"""SELECT schemaname||'.'||relname AS "table", n_live_tup AS rows, n_dead_tup AS dead,
  round(100.0*n_dead_tup/greatest(n_live_tup+n_dead_tup,1),1) AS dead_pct, seq_scan, seq_tup_read,
  coalesce(idx_scan,0) AS idx_scan, pg_total_relation_size(relid) AS bytes,
  greatest(last_vacuum,last_autovacuum) AS vacuumed, greatest(last_analyze,last_autoanalyze) AS analyzed,
  n_tup_ins AS ins, n_tup_upd AS upd, n_tup_del AS del
FROM pg_stat_user_tables @WHERE ORDER BY pg_total_relation_size(relid) DESC LIMIT 50""",
    "indexes": r"""SELECT s.schemaname||'.'||s.relname AS "table", s.indexrelname AS index, s.idx_scan AS scans,
  s.idx_tup_read AS tup_read, pg_relation_size(s.indexrelid) AS bytes, i.indisunique AS uniq, i.indisprimary AS pk,
  pg_get_indexdef(s.indexrelid) AS def
FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid=s.indexrelid @WHERE
ORDER BY s.idx_scan ASC, pg_relation_size(s.indexrelid) DESC LIMIT 60""",
    "slow": r"""SELECT calls, round(total_exec_time::numeric,1) AS total_ms, round(mean_exec_time::numeric,2) AS mean_ms,
  round(max_exec_time::numeric,1) AS max_ms, rows,
  round(100.0*shared_blks_hit/greatest(shared_blks_hit+shared_blks_read,1),1) AS hit_pct,
  left(regexp_replace(query, '\s+', ' ', 'g'), 300) AS query
FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
  AND query NOT ILIKE '%pg_stat_statements%' AND query NOT LIKE '%json_build_object(%''tables''%'
ORDER BY mean_exec_time DESC LIMIT 25""",
    "activity": r"""SELECT pid, usename AS "user", state, wait_event_type||':'||wait_event AS wait,
  date_trunc('second', now()-query_start)::text AS running, date_trunc('second', now()-xact_start)::text AS in_xact,
  left(regexp_replace(query,'\s+',' ','g'),200) AS query
FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND state IS DISTINCT FROM 'idle'
ORDER BY query_start NULLS LAST LIMIT 50""",
    "locks": r"""SELECT a.pid AS blocked, pg_blocking_pids(a.pid)::text AS blocked_by, a.usename AS "user",
  date_trunc('second', now()-a.query_start)::text AS waiting, a.wait_event_type AS wait,
  left(regexp_replace(a.query,'\s+',' ','g'),200) AS query
FROM pg_stat_activity a WHERE cardinality(pg_blocking_pids(a.pid))>0 LIMIT 50""",
    "size": r"""SELECT n.nspname||'.'||c.relname AS relation,
  CASE c.relkind WHEN 'r' THEN 'table' WHEN 'i' THEN 'index' WHEN 'm' THEN 'matview' ELSE c.relkind::text END AS kind,
  pg_total_relation_size(c.oid) AS total_bytes, pg_relation_size(c.oid) AS bytes, greatest(c.reltuples,0)::bigint AS rows
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','i','m')
ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 30""",
    "health": r"""SELECT 'cache hit %' AS metric, round(100.0*sum(blks_hit)/greatest(sum(blks_hit)+sum(blks_read),1),2)::text AS value
  FROM pg_stat_database WHERE datname=current_database()
UNION ALL SELECT 'connections', (SELECT count(*) FROM pg_stat_activity)::text||' / '||current_setting('max_connections')
UNION ALL SELECT 'database size', pg_size_pretty(pg_database_size(current_database()))
UNION ALL SELECT 'oldest xid age', (SELECT max(age(datfrozenxid)) FROM pg_database)::text
UNION ALL SELECT 'deadlocks', (SELECT deadlocks FROM pg_stat_database WHERE datname=current_database())::text
UNION ALL SELECT 'temp files', (SELECT temp_files||' · '||pg_size_pretty(temp_bytes) FROM pg_stat_database WHERE datname=current_database())
UNION ALL SELECT 'commits / rollbacks', (SELECT xact_commit||' / '||xact_rollback FROM pg_stat_database WHERE datname=current_database())
UNION ALL SELECT 'idle in transaction', (SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%')::text
UNION ALL SELECT 'up since', date_trunc('second', pg_postmaster_start_time() AT TIME ZONE 'UTC')::text||'Z'
UNION ALL SELECT 'version', current_setting('server_version')""",
    "settings": r"""SELECT name, setting, unit, source, short_desc FROM pg_settings WHERE name IN ('shared_buffers','work_mem',
  'maintenance_work_mem','effective_cache_size','max_connections','random_page_cost','effective_io_concurrency',
  'max_wal_size','checkpoint_timeout','autovacuum','autovacuum_vacuum_scale_factor','autovacuum_analyze_scale_factor',
  'default_statistics_target','jit','max_parallel_workers_per_gather','statement_timeout',
  'idle_in_transaction_session_timeout','shared_preload_libraries','track_io_timing') ORDER BY name""",
}


class Postgres(Adapter):
    engine = "postgres"
    TOPICS = ("tables", "indexes", "slow", "activity", "locks", "size", "health", "settings")

    def sample_q(self, node: dict, n: int):
        est = float((node.get("meta") or {}).get("rows") or 0)
        q = sql_ident(node["path"])
        if node.get("kind") == "table" and est > 4 * n:
            pct = min(100.0, max(0.001, 300.0 * n / est))
            return f"SELECT * FROM {q} TABLESAMPLE SYSTEM ({pct:.4f}) LIMIT {int(n)}"
        return f"SELECT * FROM {q} LIMIT {int(n)}"

    def profile(self, node: dict, n: int = 5000) -> dict:
        """The sample's profile, with pg_stats (the whole table, as of its last ANALYZE) where there are some."""
        res = super().profile(node, n)
        if node.get("kind") != "table":
            return res
        sc, _, t = str(node["path"]).partition(".")
        lit = lambda x: "'" + x.strip('"').replace("'", "''") + "'"  # noqa: E731
        try:
            with self.lock:
                self.connect()
                rows = self._query(f"SELECT attname, null_frac, n_distinct FROM pg_stats WHERE schemaname = {lit(sc)} "
                                   f"AND tablename = {lit(t)}", read=True, limit=5000)[2]
        except DbError:
            return res
        est = float(res["profile"].get("total") or 0)
        by = {str(r[0]): r for r in rows}
        for c in res["profile"]["cols"]:
            r = by.get(c["name"])
            if not r:
                continue
            try:
                c["stats_null"] = round(float(r[1]) * 100, 2)
                nd = float(r[2])
                c["stats_distinct"] = round(-nd * est) if nd < 0 and est else round(nd)
            except (TypeError, ValueError):
                pass
        if by:
            res["note"] += " · pg_stats for the whole table (last ANALYZE)"
        return res

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.mod = None
        self.conn = None
        if not self.url:
            raise DbError(f"{self.name}: postgres needs url: postgresql://user@host:5432/db")

    # --- connection
    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            prefer = str(self.cfg.get("driver") or "")
            for modname in ([prefer] if prefer else []) + ["psycopg", "psycopg2"]:
                if modname == "psql":
                    break
                try:
                    self.mod = __import__(modname)
                    break
                except ImportError:
                    self.mod = None
            if self.mod is not None:
                try:
                    if self.mod.__name__ == "psycopg":
                        self.conn = self.mod.connect(self.url, connect_timeout=5, autocommit=True)
                    else:
                        self.conn = self.mod.connect(self.url, connect_timeout=5)
                        self.conn.autocommit = True
                    self.via = self.mod.__name__
                except Exception as e:
                    raise DbError(f"{self.name}: {str(e).strip()}")
            else:
                if not shutil.which(self.cfg.get("psql") or "psql"):
                    raise DbError(f"{self.name}: no postgres driver (pip install 'psycopg[binary]') and no psql CLI")
                self.via = "psql"
            rows = self._query("SELECT current_setting('server_version'), current_database()", read=True)[2]
            self.version = str(rows[0][0]) if rows else ""
            self.up = True
            return self.version

    def close(self):
        with self.lock:
            if self.conn is not None:
                try:
                    self.conn.close()
                except Exception:
                    pass
            self.conn, self.up = None, False

    # --- the low level: (names, types, rows, ms, note)
    def _query(self, q: str, read: bool = True, limit: Optional[int] = None):
        q = q.strip().rstrip(";").strip()
        limit = self.fetch if limit is None else limit
        if self.via == "psql":
            return self._psql_query(q, read, limit)
        return self._drv_query(q, read, limit)

    def _drv_query(self, q: str, read: bool, limit: int):
        mod, conn = self.mod, self.conn
        head = sql_strip(q).strip().split(None, 1)[0].lower() if q else ""
        no_txn = bool(NO_TXN_SQL.match(sql_strip(q)))
        t0 = time.perf_counter()
        note = ""
        try:
            if no_txn:
                cur = conn.cursor()
                cur.execute(f"SET statement_timeout = {int(self.timeout * 1000)}")
                cur.execute(q)
                names = [d[0] for d in cur.description] if cur.description else []
                types = [self._tname(d) for d in cur.description] if cur.description else []
                rows = cur.fetchmany(limit + 1) if cur.description else []
                note = cur.statusmessage if hasattr(cur, "statusmessage") else ""
                cur.close()
                return names, types, rows, (time.perf_counter() - t0) * 1000, note
            if mod.__name__ == "psycopg":
                with conn.transaction(force_rollback=False) as tx:
                    cur = conn.cursor()
                    if read:
                        cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {int(self.timeout * 1000)}")
                    if read and head in CURSORABLE:
                        cur.close()
                        cur = conn.cursor(name="xpfi_c")
                    cur.execute(q)
                    names = [d.name for d in cur.description] if cur.description else []
                    types = [self._tname(d) for d in cur.description] if cur.description else []
                    rows = cur.fetchmany(limit + 1) if cur.description else []
                    note = getattr(cur, "statusmessage", "") or ""
                    cur.close()
                    _ = tx
            else:  # psycopg2: autocommit off for the transaction
                conn.autocommit = False
                try:
                    cur = conn.cursor()
                    if read:
                        cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {int(self.timeout * 1000)}")
                    if read and head in CURSORABLE:
                        cur.close()
                        cur = conn.cursor(name="xpfi_c")
                    cur.execute(q)
                    names = [d[0] for d in cur.description] if cur.description else []
                    types = [self._tname(d) for d in cur.description] if cur.description else []
                    rows = cur.fetchmany(limit + 1) if cur.description else []
                    note = getattr(cur, "statusmessage", "") or ""
                    cur.close()
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.autocommit = True
        except Exception as e:
            msg = str(e).strip()
            if "terminating connection" in msg or "server closed" in msg or "connection" in msg.lower() and \
                    "closed" in msg.lower():
                self.close()
            raise DbError(msg.split("\n")[0] + (" · " + " ".join(msg.split("\n")[1:3]) if "\n" in msg else ""))
        return names, types, [list(r) for r in rows], (time.perf_counter() - t0) * 1000, note

    def _tname(self, d) -> str:
        code = getattr(d, "type_code", None)
        if code is None and isinstance(d, (tuple, list)) and len(d) > 1:
            code = d[1]
        try:
            if self.mod and self.mod.__name__ == "psycopg":
                info = self.mod.adapters.types.get(code)
                if info is not None:
                    return info.name
        except Exception:
            pass
        return PG_OIDS.get(code, str(code))

    def _psql(self, script: str, timeout: Optional[float] = None) -> str:
        cmd = [self.cfg.get("psql") or "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", self.url]
        env = dict(os.environ, PGCONNECT_TIMEOUT="5", PGAPPNAME="xpfi")
        try:
            p = subprocess.run(cmd, input=script, capture_output=True, text=True, env=env,
                               timeout=(timeout or self.timeout) + 10)
        except subprocess.TimeoutExpired:
            raise DbError(f"psql timed out after {(timeout or self.timeout) + 10:.0f} s")
        if p.returncode != 0:
            err = [ln for ln in p.stderr.splitlines() if ln.strip()]
            pick = [ln for ln in err if re.match(r"^(ERROR|FATAL|psql:.*(ERROR|FATAL)|DETAIL|HINT|LINE)", ln)] or err
            raise DbError(" · ".join(re.sub(r"^psql:<stdin>:\d+:\s*", "", x).strip() for x in pick[:3]) or
                          f"psql exit {p.returncode}")
        return p.stdout

    NULL = "\u2400xpfi"

    def _psql_query(self, q: str, read: bool, limit: int):
        head = sql_strip(q).strip().split(None, 1)[0].lower() if q else ""
        no_txn = bool(NO_TXN_SQL.match(sql_strip(q)))
        lines = ["\\pset format csv", f"\\pset null '{self.NULL}'", "\\pset pager off",
                 f"SET statement_timeout = {int(self.timeout * 1000)};"]
        if not no_txn:
            lines.append("BEGIN READ ONLY;" if read else "BEGIN;")
        single = len(sql_statements(q)) <= 1
        if single:
            lines += [q, "\\gdesc"]
        lines.append("\\echo __XPFI_ROWS__")
        lines.append("\\timing on")
        if read and head in CURSORABLE and single:
            lines += [f"DECLARE xpfi_c NO SCROLL CURSOR FOR {q};", f"FETCH {limit + 1} FROM xpfi_c;"]
        else:
            lines.append(q + ";")
        lines += ["\\timing off", "\\echo __XPFI_END__"]
        if not no_txn:
            lines.append("COMMIT;")
        out = self._psql("\n".join(lines) + "\n")
        desc, _, rest = out.partition("__XPFI_ROWS__\n")
        body, _, _ = rest.partition("__XPFI_END__")
        types: Dict[str, str] = {}
        tlist: List[str] = []
        if desc.startswith("Column,Type"):
            for r in list(csv.reader(io.StringIO(desc)))[1:]:
                if len(r) >= 2:
                    tlist.append(r[1])
        ms = 0.0
        keep = []
        for ln in body.split("\n"):
            m = re.match(r"^Time: ([\d.]+) ms", ln)
            if m:
                ms += float(m.group(1))
            else:
                keep.append(ln)
        text = "\n".join(keep).strip("\n")
        if not text:
            return [], [], [], ms, ""
        rows = list(csv.reader(io.StringIO(text)))
        names = rows[0] if rows else []
        data = rows[1:]
        if not tlist or len(tlist) != len(names):
            tlist = [""] * len(names)
        _ = types
        conv = [self._conv(t) for t in tlist]
        out_rows = []
        for r in data:
            out_rows.append([None if v == self.NULL else conv[i](v) if i < len(conv) else v for i, v in enumerate(r)])
        return names, tlist, out_rows, ms, ""

    @staticmethod
    def _conv(t: str):
        cat = type_cat(t)
        if cat == "int" and not t.endswith("[]"):
            return lambda v: int(v) if re.match(r"^-?\d+$", v) else v
        if cat == "num" and not t.endswith("[]") and "money" not in t:
            return lambda v: float(v) if re.match(r"^-?[\d.]+(e[+-]?\d+)?$", v, re.I) else v
        if cat == "bool":
            return lambda v: v == "t" if v in ("t", "f") else v
        if cat == "json" and "json" in t:
            def j(v):
                try:
                    return json.loads(v)
                except ValueError:
                    return v
            return j
        if "timestamp with time zone" in t:
            def ts(v):
                m = re.match(r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d(?:\.\d+)?)([+-]\d\d)(?::?(\d\d))?$", v)
                if not m:
                    return v
                try:
                    off = timedelta(hours=int(m.group(3)), minutes=int(m.group(4) or 0) * (1 if m.group(3)[0] == "+"
                                                                                         else -1))
                    d = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}") - off
                    return d.isoformat() + "Z"
                except ValueError:
                    return v
            return ts
        return lambda v: v

    # --- the face
    def run(self, q: str, write: bool = False) -> dict:
        with self.lock:
            self.connect()
            stmts = sql_statements(q)
            if not write and len(stmts) > 1:
                raise DbError("one statement at a time for a read (this has %d)" % len(stmts))
            names, types, rows, ms, note = self._query(q, read=not write)
            if not names:
                return text_result(note or ("done" if write else "(no rows)"), ms, note)
            r = rows_result(names, types, rows, self.fetch, ms, note)
            if r["truncated"]:
                r["note"] = f"first {self.fetch} rows"
            return r

    def explain(self, q: str, analyze: bool = False) -> dict:
        with self.lock:
            self.connect()
            q = q.strip().rstrip(";")
            q = re.sub(r"^\s*explain\b(\s*\([^)]*\))?(\s+analy[sz]e)?(\s+verbose)?", "", q, flags=re.I).strip()
            lvl, _ = classify_sql(q)
            opts = "FORMAT JSON" + (", ANALYZE, BUFFERS" if analyze else "")
            sql = f"EXPLAIN ({opts}) {q}"
            if analyze and lvl != "read":  # the statement runs: undo it
                names, types, rows, ms, note = self._rolled_back(sql)
            else:
                names, types, rows, ms, note = self._query(sql, read=lvl == "read" or not analyze)
            raw = rows[0][0] if rows else None
            if isinstance(raw, str):
                raw = json.loads(raw)
            if isinstance(raw, list):
                raw = raw[0]
            plan = (raw or {}).get("Plan") or {}
            return {"kind": "plan", "engine": "postgres", "plan": plan, "analyze": bool(analyze),
                    "planning_ms": (raw or {}).get("Planning Time"), "exec_ms": (raw or {}).get("Execution Time"),
                    "ms": round(ms, 3), "rolled_back": analyze and lvl != "read"}

    def _rolled_back(self, sql: str):
        if self.via == "psql":
            script = "\n".join(["\\pset format csv", f"SET statement_timeout = {int(self.timeout * 1000)};",
                                "BEGIN;", "\\echo __XPFI_ROWS__", sql + ";", "\\echo __XPFI_END__", "ROLLBACK;"])
            out = self._psql(script + "\n")
            body = out.partition("__XPFI_ROWS__\n")[2].partition("__XPFI_END__")[0]
            rows = list(csv.reader(io.StringIO(body.strip("\n"))))
            return rows[0] if rows else [], [], [r for r in rows[1:]], 0.0, "rolled back"
        conn = self.conn
        t0 = time.perf_counter()
        if self.mod.__name__ == "psycopg":
            conn.autocommit = False
        else:
            conn.autocommit = False
        try:
            cur = conn.cursor()
            cur.execute(f"SET LOCAL statement_timeout = {int(self.timeout * 1000)}")
            cur.execute(sql)
            rows = cur.fetchall()
            names = [d[0] for d in cur.description]
        except Exception as e:
            raise DbError(str(e).strip().split("\n")[0])
        finally:
            conn.rollback()
            conn.autocommit = True
        return names, [], [list(r) for r in rows], (time.perf_counter() - t0) * 1000, "rolled back"

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            _, _, rows, _, _ = self._query(PG_SCHEMA_SQL, read=True, limit=1)
        raw = rows[0][0] if rows else {}
        if isinstance(raw, str):
            raw = json.loads(raw)
        return self._tree(raw or {})

    def _tree(self, s: dict) -> List[dict]:
        c = self.name
        tables = s.get("tables") or []
        nodes = [self.node(c, None, "conn", c, f"postgres {s.get('version') or self.version} · {s.get('db')} · "
                           f"{len(tables)} relations · {human_bytes(s.get('bytes'))}", c, engine="postgres",
                           version=s.get("version"), db=s.get("db"), bytes=s.get("bytes"))]
        cols: Dict[str, list] = {}
        for x in s.get("columns") or []:
            cols.setdefault(f"{x['s']}.{x['t']}", []).append(x)
        pk, uq, fk = {}, {}, {}
        for x in s.get("cons") or []:
            key = f"{x['s']}.{x['t']}"
            for col in x.get("cols") or []:
                if x["ty"] == "p":
                    pk.setdefault(key, set()).add(col)
                elif x["ty"] == "u" and len(x.get("cols") or []) == 1:
                    uq.setdefault(key, set()).add(col)
            if x["ty"] == "f" and x.get("cols"):
                target = f"{x['fs']}.{x['ft']}"
                fk.setdefault(key, []).append({"cols": x["cols"], "to": target, "tocols": x.get("fcols") or [],
                                               "name": x["name"]})
        idx: Dict[str, list] = {}
        for x in s.get("indexes") or []:
            idx.setdefault(f"{x['s']}.{x['t']}", []).append(x)
        schemas = []
        for t in tables:
            if t["s"] not in schemas:
                schemas.append(t["s"])
        kinds = {"r": "table", "p": "table", "v": "view", "m": "matview", "f": "foreign"}
        for sc in schemas:
            sid = f"{c}/schema/{sc}"
            n_t = sum(1 for t in tables if t["s"] == sc)
            nodes.append(self.node(sid, c, "schema", sc, f"{n_t} relations", sc))
            for t in tables:
                if t["s"] != sc:
                    continue
                path = f"{sc}.{t['t']}"
                kind = kinds.get(t["k"], "table")
                tid = f"{c}/{'table' if kind == 'table' else 'view'}/{path}"
                fks = fk.get(path, [])
                detail = (f"{human_n(t['rows'])} rows · {human_bytes(t['bytes'])}" if kind == "table" else kind)
                nodes.append(self.node(tid, sid, "table" if kind == "table" else "view", t["t"], detail, path,
                                       rows=t["rows"], bytes=t["bytes"], relkind=kind, comment=t.get("cmt"),
                                       pk=sorted(pk.get(path, [])), fks=fks,
                                       indexes=[{"name": i["name"], "cols": i.get("cols") or [], "uniq": i["uniq"],
                                                 "pk": i["pk"], "bytes": i["bytes"], "scans": i["scans"]}
                                                for i in idx.get(path, [])]))
                fkcols = {col: f for f in fks for col in f["cols"]}
                for col in cols.get(path, []):
                    marks = []
                    if col["c"] in pk.get(path, set()):
                        marks.append("PK")
                    if col["c"] in uq.get(path, set()):
                        marks.append("UNIQUE")
                    if col["c"] in fkcols:
                        f = fkcols[col["c"]]
                        marks.append("FK→" + f["to"].split(".", 1)[-1] + (f".{f['tocols'][0]}" if f["tocols"] else ""))
                    if col["nn"] and "PK" not in marks:
                        marks.append("NOT NULL")
                    nodes.append(self.node(f"{c}/column/{path}.{col['c']}", tid, "column", col["c"],
                                           " · ".join([col["ty"]] + marks), f"{path}.{col['c']}", type=col["ty"],
                                           notnull=col["nn"], default=col.get("def"), marks=marks))
                for i in idx.get(path, []):
                    bits = [f"({', '.join(i.get('cols') or ['expr'])})"]
                    if i["pk"]:
                        bits.append("PK")
                    elif i["uniq"]:
                        bits.append("UNIQUE")
                    bits += [human_bytes(i["bytes"]), f"{i['scans']} scans"]
                    nodes.append(self.node(f"{c}/index/{sc}.{i['name']}", tid, "index", i["name"], " · ".join(bits),
                                           f"{sc}.{i['name']}", table=path, cols=i.get("cols") or [], uniq=i["uniq"],
                                           pk=i["pk"], bytes=i["bytes"], scans=i["scans"], definition=i["def"]))
        return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "tables").lower()
        if topic not in PG_STATS:
            return super().stats(topic, obj)
        sql = PG_STATS[topic]
        where = ""
        if obj and topic in ("tables", "indexes"):
            tname = obj.split(".")[-1].replace("'", "")
            col = "relname" if topic == "tables" else "s.relname"
            where = f"WHERE {col} = '{tname}'"
        sql = sql.replace("@WHERE", where)
        if topic == "slow":
            with self.lock:
                self.connect()
                have = self._query("SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'", read=True)[2]
            if not have:
                return text_result("pg_stat_statements is not installed in this database: CREATE EXTENSION "
                                   "pg_stat_statements (the server needs shared_preload_libraries = "
                                   "'pg_stat_statements'). Meanwhile: stats activity, or explain analyze a suspect.")
        r = self.run(sql)
        r["topic"] = topic
        return r

    def bench(self, q: str, n: int) -> List[float]:
        if self.via != "psql":
            return super().bench(q, n)
        with self.lock:
            self.connect()
            q = q.strip().rstrip(";")
            n = max(1, min(int(n), 200))
            lines = [f"SET statement_timeout = {int(self.timeout * 1000)};", "\\o /dev/null", "\\timing on"]
            lines += [q + ";"] * n
            out = self._psql("\n".join(lines) + "\n", timeout=self.timeout * 3)
            return [float(x) for x in re.findall(r"^Time: ([\d.]+) ms", out, re.M)]

    def objects(self, q: str) -> List[str]:
        return [x if "." in x else f"public.{x}" for x in sql_relations(q)]

    # --- export: COPY (q) TO STDOUT, streamed into the file, in a read-only transaction of its own
    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        fmt = fmt or "csv"
        q = str(q).strip().rstrip(";").strip()
        head = sql_strip(q).strip().split(None, 1)[0].lower() if q else ""
        if head not in CURSORABLE or len(sql_statements(q)) != 1:
            return super().export(q, path, fmt, max_rows, max_bytes, timeout, cancel)
        with self.lock:
            self.connect()
        if fmt == "jsonl":  # one JSON object a line: CSV with a quote and a delimiter that never occur
            copy = (f"COPY (SELECT row_to_json(_xpfi) FROM ({q}) _xpfi) TO STDOUT WITH (FORMAT csv, "
                    "QUOTE E'\\x01', DELIMITER E'\\x02')")
        else:
            copy = f"COPY ({q}) TO STDOUT WITH (FORMAT csv, HEADER)"
        sink = Sink(path, fmt, max_rows, max_bytes, cancel)
        if self.via == "psql":
            return export_run(sink, lambda s: self._psql_copy(copy, s, timeout))
        return export_run(sink, lambda s: self._drv_copy(copy, s, timeout))

    def _psql_copy(self, copy: str, sink: Sink, timeout: float):
        cmd = [self.cfg.get("psql") or "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", self.url]
        env = dict(os.environ, PGCONNECT_TIMEOUT="5", PGAPPNAME="xpfi-export")
        script = f"SET statement_timeout = {int(timeout * 1000)};\nBEGIN READ ONLY;\n{copy};\nCOMMIT;\n"
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        err: List[bytes] = []
        reader = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
        reader.start()
        t_end = time.time() + timeout + 30
        why: List[str] = []

        def watch():  # a stop or the time limit ends psql even while the server sends nothing
            while p.poll() is None:
                if sink.cancel is not None and sink.cancel.is_set():
                    why.append("stop")
                elif time.time() > t_end:
                    why.append("time")
                if why:
                    p.kill()
                    return
                time.sleep(0.2)
        threading.Thread(target=watch, daemon=True).start()
        try:
            p.stdin.write(script.encode("utf-8"))
            p.stdin.close()
            while True:
                chunk = p.stdout.read1(65536)
                if not chunk:
                    break
                sink.raw(chunk)
        except BaseException:
            p.kill()
            p.wait()
            raise
        rc = p.wait(30)
        reader.join(5)
        if "stop" in why:
            sink.check()
        if "time" in why:
            raise DbError(f"export timed out after {timeout:.0f} s")
        if rc != 0:
            text = (err[0] if err else b"").decode("utf-8", "replace")
            lines = [x for x in text.splitlines() if x.strip()]
            pick = [x for x in lines if re.search(r"ERROR|FATAL", x)] or lines
            raise DbError(" · ".join(re.sub(r"^psql:<stdin>:\d+:\s*", "", x).strip() for x in pick[:3]) or
                          f"psql exit {rc}")

    def _drv_copy(self, copy: str, sink: Sink, timeout: float):
        mod = self.mod
        conn = mod.connect(self.url, connect_timeout=5)
        try:
            if mod.__name__ == "psycopg":
                with conn.transaction():
                    cur = conn.cursor()
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {int(timeout * 1000)}")
                    with cur.copy(copy) as cp:
                        for block in cp:
                            sink.raw(bytes(block))
            else:
                class _W:
                    def write(self, data):
                        sink.raw(data.encode("utf-8") if isinstance(data, str) else bytes(data))

                cur = conn.cursor()
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = {int(timeout * 1000)}")
                try:
                    cur.copy_expert(copy, _W())
                finally:
                    conn.rollback()
        finally:
            conn.close()


# ---------------------------------------------------------------- sqlite / duckdb
class Sqlite(Adapter):
    engine = "sqlite"
    TOPICS = ("tables", "indexes", "pragma", "integrity")

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        u = self.url
        if u.startswith("sqlite:///"):
            u = u[len("sqlite://"):]
        elif u.startswith("sqlite://"):
            u = u[len("sqlite://"):]
        self.path = re.sub(r"^/+", "/", os.path.expanduser(u))  # sqlite:////abs and sqlite:///abs: the same file
        self.ro = None
        self.rw = None

    def _ro_uri(self) -> str:
        from urllib.parse import quote
        return f"file:{quote(os.path.abspath(self.path))}?mode=ro"

    def connect(self) -> str:
        import sqlite3
        with self.lock:
            if self.up:
                return self.version
            if not os.path.exists(self.path):
                raise DbError(f"{self.name}: no sqlite file {self.path}")
            self.ro = sqlite3.connect(self._ro_uri(), uri=True, timeout=self.timeout, check_same_thread=False)
            self.version = sqlite3.sqlite_version
            self.via = "sqlite3"
            self.up = True
            return self.version

    def _rw(self):
        import sqlite3
        if self.rw is None:
            self.rw = sqlite3.connect(self.path, timeout=self.timeout, check_same_thread=False)
        return self.rw

    def close(self):
        for c in (self.ro, self.rw):
            try:
                c and c.close()
            except Exception:
                pass
        self.ro = self.rw = None
        self.up = False

    def _exec(self, q: str, write: bool = False, limit: Optional[int] = None):
        limit = self.fetch if limit is None else limit
        con = self._rw() if write else self.ro
        t0 = time.perf_counter()
        try:
            if write and len(sql_statements(q)) > 1:
                con.executescript(q)
                con.commit()
                return [], [], [], (time.perf_counter() - t0) * 1000, "script done"
            cur = con.execute(q)
            names = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchmany(limit + 1) if cur.description else []
            if write:
                con.commit()
            note = f"{cur.rowcount} rows changed" if write and cur.rowcount >= 0 else ""
        except Exception as e:
            raise DbError(str(e))
        return names, [], [list(r) for r in rows], (time.perf_counter() - t0) * 1000, note

    def run(self, q: str, write: bool = False) -> dict:
        with self.lock:
            self.connect()
            names, types, rows, ms, note = self._exec(q.strip(), write)
            if not names:
                return text_result(note or "done", ms, note)
            r = rows_result(names, types, rows, self.fetch, ms, note)
            if r["truncated"]:
                r["note"] = f"first {self.fetch} rows"
            return r

    def _export_con(self):
        import sqlite3
        return sqlite3.connect(self._ro_uri(), uri=True, timeout=self.timeout, check_same_thread=False)

    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        fmt = fmt or "csv"
        with self.lock:
            self.connect()
            con = self._export_con()

        def write(s: Sink):
            try:
                cur = con.execute(str(q).strip().rstrip(";"))
            except Exception as e:
                raise DbError(str(e))
            if not cur.description:
                raise DbError("nothing to export: this returns no rows")
            names = [d[0] for d in cur.description]
            s.columns(names)
            while True:
                batch = cur.fetchmany(2000)
                if not batch:
                    break
                for r in batch:
                    s.row(names, list(r))

        try:
            return export_run(Sink(path, fmt, max_rows, max_bytes, cancel), write)
        finally:
            try:
                con.close()
            except Exception:
                pass

    def explain(self, q: str, analyze: bool = False) -> dict:
        with self.lock:
            self.connect()
            q = re.sub(r"^\s*explain(\s+query\s+plan)?\s+", "", q.strip().rstrip(";"), flags=re.I)
            names, _, rows, ms, _ = self._exec("EXPLAIN QUERY PLAN " + q)
            res = {"kind": "plan", "engine": "sqlite", "plan": [{"id": r[0], "parent": r[1], "detail": r[-1]}
                                                                 for r in rows], "ms": round(ms, 3)}
            if analyze and classify_sql(q)[0] == "read":
                t0 = time.perf_counter()
                _, _, rr, _, _ = self._exec(q, limit=100000)
                res["exec_ms"] = round((time.perf_counter() - t0) * 1000, 3)
                res["rows"] = len(rr)
            return res

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            con = self.ro
            c = self.name
            objs = con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' "
                               "ORDER BY type DESC, name").fetchall()
            tables = [o for o in objs if o[0] in ("table", "view")]
            size = os.path.getsize(self.path)
            nodes = [self.node(c, None, "conn", c, f"sqlite {self.version} · {os.path.basename(self.path)} · "
                               f"{len(tables)} tables · {human_bytes(size)}", c, engine="sqlite", bytes=size)]
            for typ, name, _, _ in tables:
                q = '"' + name.replace('"', '""') + '"'
                rows = None
                if typ == "table" and size < 512 * 1024 * 1024:
                    try:
                        rows = con.execute(f"SELECT count(*) FROM {q}").fetchone()[0]
                    except Exception:
                        rows = None
                cols = con.execute(f"PRAGMA table_info({q})").fetchall()
                fks = con.execute(f"PRAGMA foreign_key_list({q})").fetchall() if typ == "table" else []
                ilist = con.execute(f"PRAGMA index_list({q})").fetchall() if typ == "table" else []
                pkc = [x[1] for x in cols if x[5]]
                fkmap = {f[3]: f"{f[2]}.{f[4]}" for f in fks}
                indexes = []
                for il in ilist:
                    icols = [x[2] for x in con.execute(f"PRAGMA index_info(\"{il[1]}\")").fetchall()]
                    indexes.append({"name": il[1], "cols": icols, "uniq": bool(il[2]), "pk": il[3] == "pk"})
                tid = f"{c}/{'table' if typ == 'table' else 'view'}/{name}"
                nodes.append(self.node(tid, c, "table" if typ == "table" else "view", name,
                                       (f"{human_n(rows)} rows" if rows is not None else typ), name, rows=rows,
                                       pk=pkc, fks=[{"cols": [k], "to": v.split(".")[0], "tocols": [v.split(".")[-1]]}
                                                    for k, v in fkmap.items()], indexes=indexes))
                for x in cols:
                    marks = (["PK"] if x[5] else []) + ([f"FK→{fkmap[x[1]]}"] if x[1] in fkmap else []) + \
                            (["NOT NULL"] if x[3] and not x[5] else [])
                    nodes.append(self.node(f"{c}/column/{name}.{x[1]}", tid, "column", x[1],
                                           " · ".join([x[2] or "any"] + marks), f"{name}.{x[1]}", type=x[2],
                                           marks=marks))
                for i in indexes:
                    nodes.append(self.node(f"{c}/index/{i['name']}", tid, "index", i["name"],
                                           f"({', '.join(i['cols'])})" + (" · UNIQUE" if i["uniq"] else ""),
                                           i["name"], table=name, cols=i["cols"], uniq=i["uniq"]))
            return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "tables").lower()
        with self.lock:
            self.connect()
            if topic == "tables":
                rows = []
                for n in self.schema():
                    if n["kind"] in ("table", "view"):
                        m = n["meta"]
                        rows.append([n["name"], m.get("rows"), len(m.get("indexes") or []),
                                     ", ".join(m.get("pk") or []) or None])
                r = rows_result(["table", "rows", "indexes", "pk"], ["text", "int", "int", "text"], rows, self.fetch,
                                0)
            elif topic == "indexes":
                r = self.run("SELECT tbl_name AS \"table\", name AS index, sql FROM sqlite_master WHERE type='index' "
                             "ORDER BY tbl_name")
            elif topic == "pragma":
                rows = []
                for p in ("page_size", "page_count", "freelist_count", "journal_mode", "auto_vacuum", "cache_size",
                          "synchronous", "user_version", "foreign_keys"):
                    try:
                        rows.append([p, str(self.ro.execute(f"PRAGMA {p}").fetchone()[0])])
                    except Exception:
                        pass
                r = rows_result(["pragma", "value"], ["text", "text"], rows, self.fetch, 0)
            elif topic == "integrity":
                r = self.run("PRAGMA quick_check")
            else:
                return super().stats(topic, obj)
        r["topic"] = topic
        return r


class Duckdb(Sqlite):
    def sample_q(self, node: dict, n: int):
        return f"SELECT * FROM {sql_ident(node['path'])} USING SAMPLE {int(n)} ROWS"

    engine = "duckdb"
    TOPICS = ("tables", "settings")

    def __init__(self, *a, **k):
        Adapter.__init__(self, *a, **k)
        u = self.url
        for p in ("duckdb:///", "duckdb://"):
            if u.startswith(p):
                u = u[len(p) - (1 if p.endswith("///") else 0):]
                break
        self.path = os.path.expanduser(u)
        self.ro = self.rw = None

    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            try:
                import duckdb
            except ImportError:
                raise DbError(f"{self.name}: pip install duckdb")
            self.ro = duckdb.connect(self.path, read_only=True)
            self.version = duckdb.__version__
            self.via = "duckdb"
            self.up = True
            return self.version

    def _export_con(self):
        return self.ro.cursor()  # duckdb: one database per process; a cursor is a connection of its own

    def _rw(self):
        import duckdb
        if self.rw is None:
            self.close()
            self.rw = duckdb.connect(self.path)
            self.ro = self.rw
            self.up = True
        return self.rw

    def explain(self, q: str, analyze: bool = False) -> dict:
        with self.lock:
            self.connect()
            q = re.sub(r"^\s*explain(\s+analy[sz]e)?\s+", "", q.strip().rstrip(";"), flags=re.I)
            names, _, rows, ms, _ = self._exec(("EXPLAIN ANALYZE " if analyze else "EXPLAIN ") + q)
            text = "\n".join(str(r[-1]) for r in rows)
            return {"kind": "plan", "engine": "text", "text": text, "ms": round(ms, 3)}

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            c = self.name
            tabs = self.ro.execute("SELECT table_schema, table_name, table_type FROM information_schema.tables "
                                   "WHERE table_schema NOT IN ('information_schema','pg_catalog') ORDER BY 1,2"
                                   ).fetchall()
            cols = self.ro.execute("SELECT table_schema, table_name, column_name, data_type FROM "
                                   "information_schema.columns ORDER BY 1,2,ordinal_position").fetchall()
            nodes = [self.node(c, None, "conn", c, f"duckdb {self.version} · {len(tabs)} tables", c, engine="duckdb")]
            for s, t, ty in tabs:
                path = f"{s}.{t}"
                tid = f"{c}/table/{path}"
                nodes.append(self.node(tid, c, "table", path, ty.lower(), path))
                for s2, t2, cn, dt in cols:
                    if s2 == s and t2 == t:
                        nodes.append(self.node(f"{c}/column/{path}.{cn}", tid, "column", cn, dt, f"{path}.{cn}",
                                               type=dt))
            return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        if topic == "settings":
            r = self.run("SELECT name, value, description FROM duckdb_settings() WHERE name IN ('threads',"
                         "'memory_limit','max_memory','temp_directory','default_order')")
        else:
            r = self.run("SELECT schema_name||'.'||table_name AS \"table\", estimated_size AS rows, column_count "
                         "AS columns FROM duckdb_tables() ORDER BY estimated_size DESC")
        r["topic"] = topic
        return r


# ---------------------------------------------------------------- redis (RESP2 over a socket)
class RespError(Exception):
    pass


REDIS_READ = set("""GET MGET STRLEN GETRANGE EXISTS TYPE TTL PTTL EXPIRETIME PEXPIRETIME HGET HMGET HGETALL HKEYS HVALS
HLEN HEXISTS HSCAN HSTRLEN HRANDFIELD LRANGE LLEN LINDEX LPOS SMEMBERS SISMEMBER SMISMEMBER SCARD SSCAN SRANDMEMBER
SINTER SUNION SDIFF SINTERCARD ZRANGE ZRANGEBYSCORE ZREVRANGE ZREVRANGEBYSCORE ZRANK ZREVRANK ZSCORE ZMSCORE ZCARD
ZCOUNT ZSCAN ZRANGEBYLEX ZREVRANGEBYLEX ZLEXCOUNT ZRANDMEMBER XRANGE XREVRANGE XLEN XINFO XPENDING SCAN DBSIZE INFO
PING ECHO TIME BITCOUNT BITPOS GETBIT PFCOUNT GEOPOS GEODIST GEOHASH GEOSEARCH GEORADIUS_RO GEORADIUSBYMEMBER_RO
JSON.GET JSON.MGET JSON.TYPE JSON.OBJKEYS JSON.OBJLEN JSON.ARRLEN JSON.STRLEN FT.SEARCH FT.INFO FT.AGGREGATE FT._LIST
TS.GET TS.RANGE TS.INFO ROLE LASTSAVE RANDOMKEY TOUCH OBJECT COMMAND LOLWUT DUMP SUBSTR LCS""".split())
REDIS_READ_SUB = {"SLOWLOG": {"GET", "LEN", "HELP"}, "MEMORY": {"USAGE", "STATS", "DOCTOR", "MALLOC-STATS", "HELP"},
                  "CLIENT": {"LIST", "INFO", "GETNAME", "ID", "HELP"}, "CONFIG": {"GET", "HELP"},
                  "LATENCY": {"LATEST", "HISTORY", "DOCTOR", "GRAPH", "HISTOGRAM", "HELP"},
                  "CLUSTER": {"INFO", "NODES", "SLOTS", "SHARDS", "KEYSLOT", "MYID", "COUNTKEYSINSLOT"},
                  "ACL": {"WHOAMI", "LIST", "USERS", "CAT", "LOG"}, "FUNCTION": {"LIST", "STATS", "DUMP"},
                  "SCRIPT": {"EXISTS"}, "MODULE": {"LIST"}, "PUBSUB": {"CHANNELS", "NUMSUB", "NUMPAT"}}
REDIS_DANGER = {"FLUSHALL", "FLUSHDB", "SHUTDOWN", "DEBUG", "SWAPDB", "REPLICAOF", "SLAVEOF", "MIGRATE", "FAILOVER"}
REDIS_DANGER_SUB = {"CLUSTER": {"RESET", "FAILOVER", "FORGET", "FLUSHSLOTS"}, "SCRIPT": {"FLUSH"},
                    "FUNCTION": {"FLUSH", "DELETE"}, "ACL": {"DELUSER"}, "CLIENT": {"KILL"}}
REDIS_WRITE = set("""SET SETEX SETNX PSETEX GETSET GETDEL GETEX MSET MSETNX DEL UNLINK EXPIRE PEXPIRE EXPIREAT
PEXPIREAT PERSIST RENAME RENAMENX INCR INCRBY INCRBYFLOAT DECR DECRBY APPEND SETRANGE SETBIT HSET HSETNX HMSET HDEL
HINCRBY HINCRBYFLOAT LPUSH RPUSH LPUSHX RPUSHX LPOP RPOP LSET LREM LTRIM LINSERT LMOVE RPOPLPUSH BLPOP BRPOP SADD SREM
SPOP SMOVE SINTERSTORE SUNIONSTORE SDIFFSTORE ZADD ZREM ZINCRBY ZPOPMIN ZPOPMAX ZREMRANGEBYSCORE ZREMRANGEBYRANK
ZREMRANGEBYLEX ZUNIONSTORE ZINTERSTORE XADD XDEL XTRIM XGROUP XACK XCLAIM PUBLISH PFADD PFMERGE GEOADD KEYS SELECT COPY
MOVE RESTORE EVAL EVALSHA FCALL MULTI EXEC DISCARD WATCH UNWATCH SAVE BGSAVE BGREWRITEAOF AUTH HELLO WAIT JSON.SET
JSON.DEL JSON.ARRAPPEND JSON.NUMINCRBY TS.ADD TS.CREATE TS.MADD FT.CREATE FT.DROPINDEX FT.ALTER""".split())
REDIS_CMDS = REDIS_READ | REDIS_WRITE | REDIS_DANGER | set(REDIS_READ_SUB) | set(REDIS_DANGER_SUB)

# ---------------------------------------------------------------- which language a query is written in
LANG_LABEL = {"sql": "SQL", "cypher": "Cypher", "redis": "a redis command", "mongo": "a mongodb request"}
SQL_ONLY = set("""SELECT INSERT UPDATE DELETE ALTER TRUNCATE VACUUM PRAGMA DESCRIBE DESC OPTIMIZE ATTACH VALUES TABLE
REINDEX COMMENT RESET LOCK DO LISTEN NOTIFY UNLISTEN PREPARE EXECUTE DEALLOCATE DECLARE FETCH CLOSE CHECKPOINT REFRESH
SUMMARIZE INSTALL REPLACE UPSERT SAVEPOINT RELEASE START ABORT KILL SYSTEM IMPORT EXPORT PIVOT UNPIVOT FROM""".split())
CYPHER_ONLY = {"MATCH", "OPTIONAL", "UNWIND", "RETURN", "FOREACH", "STORAGE", "FREE", "TERMINATE"}
BOTH = frozenset({"sql", "cypher"})
REDIS_CLUSTER_SUB = REDIS_READ_SUB["CLUSTER"] | REDIS_DANGER_SUB["CLUSTER"] | {"ADDSLOTS", "DELSLOTS", "MEET",
                                                                              "REPLICATE", "SETSLOT", "COUNT-FAILURE-REPORTS"}


def lang_of(q) -> frozenset:
    """The languages a query can be written in (sql, cypher, redis, mongo), from its first statement; empty: it does
    not tell (an unknown head word). SELECT 1 fits SQL and redis (SELECT db), SHOW SQL and Cypher, …"""
    if isinstance(q, dict):
        return frozenset({"mongo"})
    s = str(q or "")
    while True:     # leading comments: -- // # /* */
        t = re.sub(r"^\s*(--[^\n]*|//[^\n]*|#[^\n]*|/\*.*?\*/)", "", s, count=1, flags=re.S)
        if t == s:
            break
        s = t
    s = s.strip()
    if not s:
        return frozenset()
    if s[0] in "{[":
        try:
            obj = json.loads(s)
        except ValueError:
            return frozenset()
        keys = set(obj) if isinstance(obj, dict) else set()
        return frozenset({"mongo"}) if keys & {"coll", "collection", "op", "filter", "pipeline", "command", "db"} \
            else frozenset()
    if re.match(r"(?i)db\s*\.\s*(\w+|getCollection\s*\()|show\s+(dbs|collections)\b", s):
        return frozenset({"mongo"})
    words = s.split(None, 2)
    head = words[0].upper().rstrip(";")
    second = words[1].upper().rstrip(";") if len(words) > 1 else ""
    rest = s[len(words[0]):].strip()
    if head in ("EXPLAIN", "PROFILE"):
        inner = rest
        while True:
            t = re.sub(r"(?i)^(ANALYZE|VERBOSE|QUERY\s+PLAN|PLAN|PIPELINE|SYNTAX|AST|ESTIMATE|\([^)]*\))\s*", "", inner)
            if t == inner:
                break
            inner = t
        allowed = BOTH if head == "EXPLAIN" else frozenset({"cypher"})
        return (lang_of(inner) & allowed) or allowed
    if head in CYPHER_ONLY:
        return frozenset({"cypher"})
    pattern = bool(re.search(r"\(\s*\w*\s*:(?!:)\s*`?[A-Za-z_]", s) or re.search(r"\]-+>|<-+\[|\)-\[|\)-+>?\(|\)<-+", s))
    sql, cy, rd, both = frozenset({"sql"}), frozenset({"cypher"}), frozenset({"redis"}), BOTH
    if head == "SELECT":
        return frozenset({"sql", "redis"}) if re.fullmatch(r"(?i)SELECT\s+\d+\s*;?", s) else sql
    if head == "SET":
        if re.match(r"(?i)SET\s+(LOCAL|SESSION|TIME\s+ZONE|ROLE|TRANSACTION|CONSTRAINTS|NAMES|SCHEMA)\b", s) or \
                re.match(r"(?i)SET\s+[\w.]+\s*(=|TO\b)", s):
            return sql
        return rd
    if head == "COPY":
        return sql if re.search(r"(?i)\b(TO|FROM)\b", rest) else rd
    if head == "RENAME":
        return sql if second in ("TABLE", "DATABASE", "DICTIONARY") else rd
    if head == "EXISTS":
        return sql if second in ("TABLE", "DATABASE", "DICTIONARY", "TEMPORARY", "VIEW") else rd
    if head == "CLUSTER":
        return rd if second in REDIS_CLUSTER_SUB else sql
    if head == "DISCARD":
        return sql if second in ("ALL", "PLANS", "SEQUENCES", "TEMP", "TEMPORARY") else rd
    if head == "DUMP":
        return cy if second == "DATABASE" else rd
    if head in ("CREATE", "MERGE", "DROP", "WITH", "CALL", "SHOW", "ANALYZE", "DETACH", "LOAD", "USE", "BEGIN",
                "COMMIT", "ROLLBACK", "GRANT", "REVOKE", "DENY"):
        u = s.upper()
        if head == "CREATE":
            if pattern or re.match(r"(?i)CREATE\s+(\w+\s+)?(INDEX|CONSTRAINT)\s+ON\s*:", s) or re.search(r"(?i)\bFOR\s*\(", s):
                return cy
            if re.match(r"(?i)CREATE\s+(OR\s+REPLACE\s+)?(GLOBAL\s+|LOCAL\s+)?(TEMP|TEMPORARY|UNLOGGED\s+)?\s*"
                        r"(TABLE|VIEW|SCHEMA|EXTENSION|FUNCTION|SEQUENCE|TYPE|MATERIALIZED|POLICY|PROCEDURE|"
                        r"DICTIONARY|UNIQUE\s+INDEX|INDEX\s+\w*\s*ON\s+\w|INDEX\s+ON\s+\w|INDEX\s+IF)", s):
                return sql
            return both
        if head == "MERGE":
            return sql if second == "INTO" else cy
        if head == "DROP":
            if re.search(r"(?i)\bON\s*:", s) or second in ("CONSTRAINT", "GRAPH"):
                return cy
            if second in ("TABLE", "VIEW", "SCHEMA", "EXTENSION", "FUNCTION", "TRIGGER", "SEQUENCE", "TYPE",
                          "MATERIALIZED", "DICTIONARY", "PROCEDURE", "COLUMN", "OWNED", "POLICY"):
                return sql
            return both
        if head == "WITH":
            if re.search(r"\b(SELECT|INSERT|UPDATE)\b|\bDELETE\s+FROM\b", u):
                return sql
            return cy if (pattern or re.search(r"\b(MATCH|RETURN|UNWIND)\b", u)) else both
        if head == "CALL":
            if re.match(r"(?i)CALL\s*\{", s) or re.search(r"\bYIELD\b", u) or re.match(
                    r"(?i)CALL\s+(db|dbms|mg|schema|apoc|gds|algo|nxalg|meta|periodic|path|util|llm_util)\.", s):
                return cy
            return both
        if head == "ANALYZE":
            return cy if second == "GRAPH" else sql
        if head == "DETACH":
            return cy if second == "DELETE" else sql
        if head == "LOAD":
            return cy if second == "CSV" else sql
        return both
    if head in SQL_ONLY:
        return sql
    if head in REDIS_CMDS:
        return rd
    return frozenset()


def fits(engine: str, q) -> bool:
    """Whether a query can be in the engine's language (True when the query does not tell)."""
    langs, want = lang_of(q), LANG.get(engine, "")
    return not langs or not want or want in langs


class Resp:
    def __init__(self, host: str, port: int, password: str = "", username: str = "", db: int = 0, tls: bool = False,
                 timeout: float = 10.0):
        self.host, self.port, self.password, self.username = host, port, password, username
        self.db, self.tls, self.timeout = db, tls, timeout
        self.sock = None
        self.f = None

    def connect(self):
        s = socket.create_connection((self.host, self.port), timeout=min(5.0, self.timeout))
        if self.tls:
            s = ssl.create_default_context().wrap_socket(s, server_hostname=self.host)
        s.settimeout(self.timeout)
        self.sock, self.f = s, s.makefile("rb")
        if self.password:
            self.call(*(["AUTH", self.username, self.password] if self.username else ["AUTH", self.password]))
        if self.db:
            self.call("SELECT", str(self.db))

    def close(self):
        for x in (self.f, self.sock):
            try:
                x and x.close()
            except Exception:
                pass
        self.sock = self.f = None

    @staticmethod
    def _pack(args) -> bytes:
        out = [b"*%d\r\n" % len(args)]
        for a in args:
            b = a if isinstance(a, bytes) else str(a).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(b), b))
        return b"".join(out)

    def _read(self):
        line = self.f.readline()
        if not line:
            raise ConnectionError("redis closed the connection")
        t, rest = line[:1], line[1:-2]
        if t == b"+":
            return rest.decode("utf-8", "replace")
        if t == b"-":
            return RespError(rest.decode("utf-8", "replace"))
        if t == b":":
            return int(rest)
        if t == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = self.f.read(n + 2)[:-2]
            return data.decode("utf-8", "replace")
        if t == b"*":
            n = int(rest)
            if n < 0:
                return None
            return [self._read() for _ in range(n)]
        if t == b"_":
            return None
        if t == b",":
            return float(rest)
        if t == b"%":
            n = int(rest)
            out = []
            for _ in range(n):
                out += [self._read(), self._read()]
            return out
        raise ConnectionError(f"unexpected redis reply {line[:40]!r}")

    def call(self, *args):
        if self.sock is None:
            self.connect()
        self.sock.sendall(self._pack(args))
        r = self._read()
        if isinstance(r, RespError):
            raise r
        return r

    def pipe(self, cmds: List[list]) -> list:
        if self.sock is None:
            self.connect()
        self.sock.sendall(b"".join(self._pack(c) for c in cmds))
        return [self._read() for _ in cmds]


def _key_pattern(key: str) -> str:
    parts = re.split(r"([:/|#])", key)
    out = []
    for p in parts:
        if re.fullmatch(r"[:/|#]", p):
            out.append(p)
        elif re.fullmatch(r"\d+|[0-9a-f]{8,}|[0-9a-f-]{32,36}|[A-Za-z0-9_\-]{20,}", p, re.I):
            out.append("*")
        else:
            out.append(p)
    pat = "".join(out)
    return pat if pat != key or ":" in key else (key.split("_")[0] + "_*" if "_" in key else key)


class Redis(Adapter):
    engine = "redis"
    lang = "redis"
    TOPICS = ("info", "slow", "keys", "memory", "clients", "latency", "config")
    PING = "PING"

    def profile(self, node: dict, n: int = 2000) -> dict:
        """A key pattern's keys, sampled with SCAN MATCH: their type, TTL and size, and a hash's fields."""
        if node.get("kind") != "pattern":
            raise DbError("on redis, profile works on a key pattern (⌗ in SCHEMA)")
        pat = str(node.get("name") or "*")
        t0 = time.perf_counter()
        with self.lock:
            self.connect()
            keys, cursor, rounds = [], "0", 0
            while rounds < 60 and len(keys) < n:
                cursor, batch = self.r.call("SCAN", cursor, "MATCH", pat, "COUNT", "1000")
                keys += batch
                rounds += 1
                if str(cursor) == "0":
                    break
            pick = keys[:500]
            rep = self.r.pipe([["TYPE", k] for k in pick] + [["PTTL", k] for k in pick]) if pick else []
            types, ttls = rep[:len(pick)], rep[len(pick):]
            try:
                sizes = self.r.pipe([["MEMORY", "USAGE", k] for k in pick[:200]]) if pick else []
            except Exception:
                sizes = []
            hashes = [k for k, t in zip(pick, types) if t == "hash"][:150]
            fields = self.r.pipe([["HGETALL", k] for k in hashes]) if hashes else []
        ms = (time.perf_counter() - t0) * 1000
        hv = dict(zip(hashes, fields))

        def num(v):
            if isinstance(v, str) and re.fullmatch(r"-?\d{1,15}", v):
                return int(v)
            if isinstance(v, str) and re.fullmatch(r"-?\d+\.\d+", v):
                return float(v)
            return v

        docs = []
        for i, k in enumerate(pick):
            d = {"(type)": types[i] if not isinstance(types[i], RespError) else "?",
                 "(ttl s)": round(ttls[i] / 1000, 1) if isinstance(ttls[i], int) and ttls[i] >= 0 else None,
                 "(bytes)": sizes[i] if i < len(sizes) and isinstance(sizes[i], int) else MISSING}
            f = hv.get(k)
            if isinstance(f, list):
                for j in range(0, len(f) - 1, 2):
                    d[str(f[j])] = num(f[j + 1])
            docs.append(d)
        names = []
        for d in docs:
            for x in d:
                if x not in names:
                    names.append(x)
        cols = profile_columns(names, [[d.get(x, MISSING) for x in names] for d in docs])
        return profile_result(node, cols, len(docs), len(keys) if str(cursor) == "0" else None, ms, self.engine,
                              f"{len(keys)}{'' if str(cursor) == '0' else '+'} keys match {pat}" +
                              (f" · {len(hashes)} hashes read" if hashes else ""))

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        u = urlparse(self.url or "redis://127.0.0.1:6379/0")
        self.db = int((u.path or "/0").strip("/") or 0)
        self.r = Resp(u.hostname or "127.0.0.1", u.port or 6379, unquote(u.password or ""),
                      unquote(u.username or "") if u.password else "", self.db, u.scheme == "rediss", self.timeout)

    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            try:
                self.r.connect()
                info = self._info(self.r.call("INFO", "server"))
            except (OSError, RespError, ConnectionError) as e:
                self.r.close()
                raise DbError(f"{self.name}: {e}")
            self.version = info.get("redis_version") or info.get("valkey_version") or ""
            self.via = "resp"
            self.up = True
            return self.version

    def close(self):
        self.r.close()
        self.up = False

    @staticmethod
    def _info(text) -> Dict[str, str]:
        out = {}
        for ln in str(text or "").splitlines():
            if ":" in ln and not ln.startswith("#"):
                k, _, v = ln.partition(":")
                out[k.strip()] = v.strip()
        return out

    @staticmethod
    def _split(q: str) -> List[List[str]]:
        cmds = []
        for ln in str(q or "").strip().splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            try:
                cmds.append(shlex.split(ln))
            except ValueError:
                cmds.append(ln.split())
        return cmds

    def classify(self, q: str) -> Tuple[str, str]:
        worst, why = "read", ""
        rank = {"read": 0, "write": 1, "danger": 2}
        for c in self._split(q):
            name = c[0].upper()
            sub = c[1].upper() if len(c) > 1 else ""
            if name in REDIS_DANGER or sub in REDIS_DANGER_SUB.get(name, set()):
                lvl, w = "danger", f"{name} {sub}".strip()
            elif name == "KEYS":
                lvl, w = "write", "KEYS blocks the server on a big keyspace (prefer SCAN)"
            elif name in REDIS_READ or sub in REDIS_READ_SUB.get(name, set()):
                lvl, w = "read", ""
            else:
                lvl, w = "write", name
            if rank[lvl] > rank[worst]:
                worst, why = lvl, w
        return worst, why

    def fingerprint(self, q: str) -> str:
        out = []
        for c in self._split(q):
            name = c[0].upper()
            key = _key_pattern(c[1]) if len(c) > 1 and name not in ("INFO", "CONFIG", "SLOWLOG", "MEMORY", "CLIENT",
                                                                   "SCAN", "LATENCY") else " ".join(c[1:2])
            out.append(f"{name} {key}".strip() + (" …" if len(c) > 2 else ""))
        return " ; ".join(out)

    def objects(self, q: str) -> List[str]:
        out = []
        for c in self._split(q):
            if len(c) > 1 and c[0].upper() not in ("INFO", "CONFIG", "SLOWLOG", "MEMORY", "CLIENT", "SCAN", "LATENCY",
                                                   "PING", "ECHO", "COMMAND", "DBSIZE", "TIME"):
                out.append(f"db{self.db}:{_key_pattern(c[1])}")
        return list(dict.fromkeys(out))

    def run(self, q: str, write: bool = False) -> dict:
        cmds = self._split(q)
        if not cmds:
            raise DbError("no command")
        with self.lock:
            self.connect()
            t0 = time.perf_counter()
            try:
                replies = self.r.pipe(cmds)
            except (OSError, ConnectionError) as e:
                self.close()
                raise DbError(str(e))
            ms = (time.perf_counter() - t0) * 1000
        for x in replies:
            if isinstance(x, RespError):
                raise DbError(str(x))
        if len(cmds) > 1:
            rows = [[" ".join(c)[:120], self._flat(r)] for c, r in zip(cmds, replies)]
            return rows_result(["command", "reply"], ["text", "any"], rows, self.fetch, ms)
        return self._shape(cmds[0], replies[0], ms)

    @staticmethod
    def _flat(r):
        if isinstance(r, list):
            return [Redis._flat(x) for x in r]
        if isinstance(r, str) and len(r) > 2 and r[0] in "[{":
            try:
                return json.loads(r)
            except ValueError:
                return r
        return r

    def _shape(self, cmd: List[str], r, ms: float) -> dict:
        name = cmd[0].upper()
        sub = cmd[1].upper() if len(cmd) > 1 else ""
        up = [x.upper() for x in cmd]
        if r is None:
            return text_result("(nil)", ms)
        if name == "INFO" and isinstance(r, str):
            rows, sec = [], ""
            for ln in r.splitlines():
                if ln.startswith("#"):
                    sec = ln.strip("# ").lower()
                elif ":" in ln:
                    k, _, v = ln.partition(":")
                    rows.append([sec, k, self._num(v)])
            return rows_result(["section", "key", "value"], ["text", "text", "any"], rows, 2000, ms)
        if name == "CLIENT" and sub == "LIST" and isinstance(r, str):
            rows = []
            keys = ["id", "addr", "name", "age", "idle", "db", "cmd", "flags", "tot-mem"]
            for ln in r.splitlines():
                kv = dict(p.split("=", 1) for p in ln.split() if "=" in p)
                rows.append([self._num(kv.get(k, "")) for k in keys])
            return rows_result(keys, [], rows, self.fetch, ms)
        if name == "SLOWLOG" and sub == "GET" and isinstance(r, list):
            rows = []
            for e in r:
                if isinstance(e, list) and len(e) >= 4:
                    ts = datetime.fromtimestamp(int(e[1]), timezone.utc).replace(tzinfo=None).isoformat() + "Z"
                    rows.append([e[0], ts, int(e[2]) / 1000.0, " ".join(map(str, e[3]))[:200],
                                 e[4] if len(e) > 4 else ""])
            return rows_result(["id", "at", "ms", "command", "client"], ["int", "time", "num", "text", "text"], rows,
                               self.fetch, ms)
        if isinstance(r, list):
            pairs = name in ("HGETALL", "CONFIG", "XINFO") or (name in ("MEMORY",) and sub == "STATS") or \
                (name.startswith("Z") and "WITHSCORES" in up)
            if name in ("SCAN", "HSCAN", "SSCAN", "ZSCAN") and len(r) == 2 and isinstance(r[1], list):
                cursor, items = r
                if name in ("HSCAN", "ZSCAN"):
                    rows = [[items[i], self._num(items[i + 1])] for i in range(0, len(items) - 1, 2)]
                    res = rows_result(["field" if name == "HSCAN" else "member",
                                       "value" if name == "HSCAN" else "score"], [], rows, self.fetch, ms)
                else:
                    res = rows_result(["key" if name == "SCAN" else "member"], ["text"], [[x] for x in items],
                                      self.fetch, ms)
                res["note"] = f"cursor {cursor}" + (" (done)" if str(cursor) == "0" else " (more: SCAN " + str(cursor)
                                                                                         + ")")
                return res
            if pairs and len(r) % 2 == 0:
                rows = [[r[i], self._num(self._flat(r[i + 1]))] for i in range(0, len(r), 2)]
                k = "member" if name.startswith("Z") else "field"
                v = "score" if name.startswith("Z") else "value"
                return rows_result([k, v], [], rows, max(self.fetch, 2000), ms)
            if name in ("XRANGE", "XREVRANGE"):
                rows = [[e[0], dict(zip(e[1][::2], e[1][1::2]))] for e in r if isinstance(e, list) and len(e) == 2]
                return rows_result(["id", "fields"], ["text", "json"], rows, self.fetch, ms)
            rows = [[i, self._flat(x)] for i, x in enumerate(r)]
            return rows_result(["#", "value"], ["int", ""], rows, self.fetch, ms)
        if isinstance(r, (int, float)):
            return rows_result([name.lower()], [], [[r]], 1, ms)
        v = self._flat(r)
        if isinstance(v, (dict, list)):
            return {"kind": "docs", "columns": [], "rows": [v] if isinstance(v, dict) else
                    [{"#": i, "value": x} for i, x in enumerate(v)], "total": 1, "truncated": False,
                    "ms": round(ms, 3), "note": ""}
        return rows_result(["value"], ["text"], [[v]], 1, ms)

    @staticmethod
    def _num(v):
        if isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
            try:
                return int(v)
            except ValueError:
                return v
        if isinstance(v, str) and re.fullmatch(r"-?\d+\.\d+", v.strip()):
            return float(v)
        return v

    def _sample(self, limit: int = 3000) -> List[str]:
        keys, cursor, rounds = [], "0", 0
        while rounds < 20 and len(keys) < limit:
            cursor, batch = self.r.call("SCAN", cursor, "COUNT", "500")
            keys += batch
            rounds += 1
            if str(cursor) == "0":
                break
        return keys[:limit]

    def _patterns(self, keys: List[str], typed: int = 300, sized: int = 60) -> List[dict]:
        groups: Dict[str, list] = {}
        for k in keys:
            groups.setdefault(_key_pattern(k), []).append(k)
        pick = []
        for pat, ks in groups.items():
            pick += [(pat, k) for k in ks[: max(3, typed // max(1, len(groups)))]]
        pick = pick[:typed]
        replies = self.r.pipe([["TYPE", k] for _, k in pick] + [["PTTL", k] for _, k in pick]) if pick else []
        types, ttls = replies[:len(pick)], replies[len(pick):]
        sizes = []
        if pick:
            try:
                sizes = self.r.pipe([["MEMORY", "USAGE", k] for _, k in pick[:sized]])
            except Exception:
                sizes = []
        info: Dict[str, dict] = {}
        for i, (pat, k) in enumerate(pick):
            d = info.setdefault(pat, {"types": {}, "ttl": 0, "seen": 0, "bytes": [], "examples": []})
            t = types[i] if not isinstance(types[i], RespError) else "?"
            d["types"][t] = d["types"].get(t, 0) + 1
            d["seen"] += 1
            if isinstance(ttls[i], int) and ttls[i] >= 0:
                d["ttl"] += 1
            if i < len(sizes) and isinstance(sizes[i], int):
                d["bytes"].append(sizes[i])
            if len(d["examples"]) < 5:
                d["examples"].append(k)
        out = []
        for pat, ks in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            d = info.get(pat, {"types": {}, "ttl": 0, "seen": 0, "bytes": [], "examples": ks[:5]})
            out.append({"pattern": pat, "count": len(ks), "types": d["types"],
                        "ttl_pct": round(100.0 * d["ttl"] / d["seen"], 0) if d["seen"] else None,
                        "avg_bytes": round(sum(d["bytes"]) / len(d["bytes"])) if d["bytes"] else None,
                        "examples": d["examples"] or ks[:5]})
        return out

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            c = self.name
            ks = self._info(self.r.call("INFO", "keyspace"))
            mem = self._info(self.r.call("INFO", "memory"))
            keys = self._sample()
            pats = self._patterns(keys)
        nodes = [self.node(c, None, "conn", c, f"redis {self.version} · db{self.db} · "
                           f"{mem.get('used_memory_human', '?')} used", c, engine="redis", version=self.version,
                           used=mem.get("used_memory"), maxmemory=mem.get("maxmemory"),
                           policy=mem.get("maxmemory_policy"))]
        for dbname, v in sorted(ks.items()):
            kv = dict(p.split("=") for p in v.split(",") if "=" in p)
            n_db = int(dbname[2:]) if dbname[2:].isdigit() else -1
            did = f"{c}/db/{dbname}"
            nodes.append(self.node(did, c, "db", dbname, f"{human_n(kv.get('keys'))} keys · "
                                   f"{human_n(kv.get('expires'))} expire" + (" · sampled" if n_db == self.db else ""),
                                   dbname, keys=kv.get("keys"), expires=kv.get("expires")))
            if n_db != self.db:
                continue
            for p in pats[:200]:
                t = ", ".join(sorted(p["types"], key=lambda x: -p["types"][x])) or "?"
                path = f"{dbname}:{p['pattern']}"
                bits = [f"{human_n(p['count'])} sampled", t]
                if p["ttl_pct"] is not None:
                    bits.append(f"ttl {p['ttl_pct']:.0f}%")
                if p["avg_bytes"]:
                    bits.append(f"~{human_bytes(p['avg_bytes'])}")
                pid = f"{c}/pattern/{path}"
                nodes.append(self.node(pid, did, "pattern", p["pattern"], " · ".join(bits), path, count=p["count"],
                                       types=p["types"], ttl_pct=p["ttl_pct"], avg_bytes=p["avg_bytes"]))
                for k in p["examples"][:5]:
                    nodes.append(self.node(f"{c}/key/{dbname}:{k}", pid, "key", k, "", f"{dbname}:{k}"))
        if not ks:
            nodes.append(self.node(f"{c}/db/db{self.db}", c, "db", f"db{self.db}", "empty", f"db{self.db}"))
        return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "info").lower()
        with self.lock:
            self.connect()
            t0 = time.perf_counter()
            if topic == "info":
                rows = []
                for sec in ("server", "clients", "memory", "stats", "persistence", "replication", "keyspace"):
                    info = self._info(self.r.call("INFO", sec))
                    want = {"server": ("redis_version", "uptime_in_days", "process_id", "tcp_port"),
                            "clients": ("connected_clients", "blocked_clients", "maxclients"),
                            "memory": ("used_memory_human", "used_memory_peak_human", "maxmemory_human",
                                       "maxmemory_policy", "mem_fragmentation_ratio"),
                            "stats": ("total_commands_processed", "instantaneous_ops_per_sec", "keyspace_hits",
                                      "keyspace_misses", "evicted_keys", "expired_keys", "rejected_connections"),
                            "persistence": ("rdb_last_bgsave_status", "rdb_changes_since_last_save", "aof_enabled",
                                            "rdb_last_save_time"),
                            "replication": ("role", "connected_slaves")}.get(sec)
                    for k, v in info.items():
                        if want is None or k in want:
                            rows.append([sec, k, self._num(v)])
                    if sec == "stats":
                        h, m = int(info.get("keyspace_hits") or 0), int(info.get("keyspace_misses") or 0)
                        rows.append([sec, "hit_ratio_pct", round(100.0 * h / (h + m), 2) if h + m else None])
                r = rows_result(["section", "key", "value"], ["text", "text", "any"], rows, 500,
                                (time.perf_counter() - t0) * 1000)
            elif topic == "slow":
                r = self._shape(["SLOWLOG", "GET", "25"], self.r.call("SLOWLOG", "GET", "25"),
                                (time.perf_counter() - t0) * 1000)
            elif topic == "keys":
                pats = self._patterns(self._sample(5000), 600, 200)
                rows = [[p["pattern"], p["count"], ", ".join(p["types"]), p["ttl_pct"], p["avg_bytes"],
                         (p["avg_bytes"] or 0) * p["count"], p["examples"][0] if p["examples"] else ""] for p in pats]
                r = rows_result(["pattern", "sampled", "type", "ttl_pct", "avg_bytes", "est_bytes", "example"],
                                ["text", "int", "text", "num", "int", "int", "text"], rows, self.fetch,
                                (time.perf_counter() - t0) * 1000, "a SCAN sample of the keyspace")
            elif topic == "memory":
                r = self._shape(["MEMORY", "STATS"], self.r.call("MEMORY", "STATS"), (time.perf_counter() - t0) * 1000)
            elif topic == "clients":
                r = self._shape(["CLIENT", "LIST"], self.r.call("CLIENT", "LIST"), (time.perf_counter() - t0) * 1000)
            elif topic == "latency":
                lat = self.r.call("LATENCY", "LATEST") or []
                rows = [[e[0], datetime.fromtimestamp(int(e[1]), timezone.utc).replace(tzinfo=None).isoformat() + "Z",
                         e[2], e[3]] for e in lat if isinstance(e, list) and len(e) >= 4]
                r = rows_result(["event", "at", "latest_ms", "max_ms"], ["text", "time", "int", "int"], rows,
                                self.fetch, (time.perf_counter() - t0) * 1000,
                                "" if rows else "no latency events (CONFIG SET latency-monitor-threshold 100 to watch)")
            elif topic == "config":
                rows = []
                for p in ("maxmemory", "maxmemory-policy", "save", "appendonly", "appendfsync", "timeout",
                          "tcp-keepalive", "databases", "slowlog-log-slower-than", "slowlog-max-len",
                          "latency-monitor-threshold", "lazyfree-lazy-eviction", "hz", "io-threads"):
                    try:
                        v = self.r.call("CONFIG", "GET", p)
                        if isinstance(v, list) and len(v) >= 2:
                            rows.append([v[0], self._num(v[1])])
                    except RespError:
                        pass
                r = rows_result(["parameter", "value"], ["text", "any"], rows, 100, (time.perf_counter() - t0) * 1000)
            else:
                return super().stats(topic, obj)
        r["topic"] = topic
        return r

    def bench(self, q: str, n: int) -> List[float]:
        cmds = self._split(q)
        times = []
        with self.lock:
            self.connect()
            for _ in range(max(1, min(int(n), 1000))):
                t0 = time.perf_counter()
                self.r.pipe(cmds)
                times.append((time.perf_counter() - t0) * 1000)
        return times


# ---------------------------------------------------------------- memgraph / neo4j
class Graphdb(Adapter):
    EXPORT = "jsonl"
    engine = "memgraph"
    lang = "cypher"
    TOPICS = ("storage", "indexes", "labels", "activity", "constraints")
    PING = "RETURN 1"

    def sample_q(self, node: dict, n: int):
        path = str(node.get("path") or node.get("name") or "")
        if node.get("kind") == "edge":
            return f"MATCH ()-[r:`{path.lstrip('-')}`]->() RETURN properties(r) AS p LIMIT {int(n)}"
        return f"MATCH (n:`{path.lstrip(':')}`) RETURN properties(n) AS p LIMIT {int(n)}"

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.driver = None
        if self.cfg.get("engine") == "neo4j" or urlparse(self.url).scheme.startswith("neo4j"):
            self.engine = "neo4j"

    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            try:
                from neo4j import GraphDatabase
            except ImportError:
                raise DbError(f"{self.name}: pip install neo4j (the Bolt driver)")
            u = urlparse(self.url or "bolt://127.0.0.1:7687")
            auth = (unquote(u.username or ""), unquote(u.password or "")) if u.username else None
            clean = f"{u.scheme}://{u.hostname}:{u.port or 7687}"
            try:
                self.driver = GraphDatabase.driver(clean, auth=auth, connection_timeout=5,
                                                   max_transaction_retry_time=5)
                self.driver.verify_connectivity()
            except Exception as e:
                self.driver = None
                raise DbError(f"{self.name}: {line(e)}")
            self.via = "neo4j-driver"
            self.version = ""
            try:
                if self.engine == "memgraph":
                    rows = self._q("SHOW VERSION")[2]
                    self.version = str(rows[0][0]) if rows else ""
                else:
                    rows = self._q("CALL dbms.components() YIELD versions RETURN versions[0]")[2]
                    self.version = str(rows[0][0]) if rows else ""
            except Exception:
                pass
            self.up = True
            return self.version

    def close(self):
        if self.driver:
            try:
                self.driver.close()
            except Exception:
                pass
        self.driver, self.up = None, False

    def _q(self, q: str, limit: Optional[int] = None, params: Optional[dict] = None):
        limit = self.fetch if limit is None else limit
        t0 = time.perf_counter()
        try:
            with self.driver.session() as s:
                res = s.run(q, **(params or {}))
                names = list(res.keys())
                rows = []
                for rec in res:
                    rows.append(list(rec.values()))
                    if len(rows) > limit:
                        break
                summ = res.consume()
        except Exception as e:
            raise DbError(line(e))
        note = ""
        try:
            c = summ.counters
            if c.contains_updates:
                note = ", ".join(f"{k} {v}" for k, v in vars(c).items() if isinstance(v, int) and v and
                                 not k.startswith("_"))
        except Exception:
            pass
        return names, [], rows, (time.perf_counter() - t0) * 1000, note, summ

    def classify(self, q: str) -> Tuple[str, str]:
        return cypher_classify(q)

    def objects(self, q: str) -> List[str]:
        return cypher_labels(q)

    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        fmt = fmt or self.EXPORT
        with self.lock:
            self.connect()

        def write(s: Sink):
            try:
                with self.driver.session() as ses:
                    res = ses.run(str(q).strip().rstrip(";"))
                    names = list(res.keys())
                    if not names:
                        raise DbError("nothing to export: this returns no rows")
                    s.columns(names)
                    for rec in res:
                        s.row(names, list(rec.values()))
            except (ExportStop, DbError):
                raise
            except Exception as e:
                raise DbError(line(e))

        return export_run(Sink(path, fmt, max_rows, max_bytes, cancel), write)

    def run(self, q: str, write: bool = False) -> dict:
        with self.lock:
            self.connect()
            names, types, rows, ms, note, _ = self._q(q.strip().rstrip(";"))
        if not names:
            return text_result(note or "done", ms, note)
        r = rows_result(names, types, rows, self.fetch, ms, note)
        if r["truncated"]:
            r["note"] = f"first {self.fetch} rows"
        return r

    def explain(self, q: str, analyze: bool = False) -> dict:
        q = re.sub(r"^\s*(explain|profile)\s+", "", q.strip().rstrip(";"), flags=re.I)
        with self.lock:
            self.connect()
            if self.engine == "neo4j":
                _, _, _, ms, _, summ = self._q(("PROFILE " if analyze else "EXPLAIN ") + q, limit=0)
                tree = getattr(summ, "profile", None) or getattr(summ, "plan", None) or {}
                return {"kind": "plan", "engine": "neo4j", "plan": jsafe(tree), "ms": round(ms, 3),
                        "analyze": analyze}
            if not analyze:
                names, _, rows, ms, _, _ = self._q("EXPLAIN " + q, limit=500)
                return {"kind": "plan", "engine": "text", "text": "\n".join(str(r[0]) for r in rows),
                        "ms": round(ms, 3)}
            lvl = cypher_classify(q)[0]
            if lvl != "read":  # memgraph profiles only in an auto-commit transaction: the write would stay
                res = self.explain(q, analyze=False)
                res["note"] = ("PROFILE would commit this write (memgraph cannot profile inside a transaction that "
                               "is rolled back): the plan without timings")
                return res
            names, _, rows, ms, _, _ = self._q("PROFILE " + q, limit=1000)
            ops = [{"op": str(r[0]), "hits": r[1], "rel": r[2], "abs": r[3]} for r in rows if len(r) >= 4]
            return {"kind": "plan", "engine": "memgraph", "plan": ops, "ms": round(ms, 3), "analyze": True,
                    "columns": names}

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            c = self.name
            labels = self._q("MATCH (n) UNWIND labels(n) AS l RETURN l, count(*) AS n ORDER BY n DESC", 400)[2]
            total = self._q("MATCH (n) RETURN count(n)", 1)[2]
            etypes = self._q("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS n ORDER BY n DESC", 200)[2]
            idx, cons, storage = [], [], {}
            if self.engine == "memgraph":
                try:
                    idx = self._q("SHOW INDEX INFO", 500)[2]
                except DbError:
                    pass
                try:
                    cons = self._q("SHOW CONSTRAINT INFO", 500)[2]
                except DbError:
                    pass
                try:
                    storage = {str(r[0]): r[1] for r in self._q("SHOW STORAGE INFO", 100)[2]}
                except DbError:
                    pass
            else:
                try:
                    idx = [[r[0], r[1], r[2], None] for r in self._q(
                        "SHOW INDEXES YIELD type, labelsOrTypes, properties RETURN type, labelsOrTypes[0], "
                        "properties[0]", 500)[2]]
                except DbError:
                    pass
            nodes = [self.node(c, None, "conn", c, f"{self.engine} {self.version} · "
                               f"{human_n(total[0][0] if total else 0)} nodes · {len(labels)} labels"
                               + (f" · {storage.get('memory_res') or storage.get('memory_usage') or ''}"
                                  if storage else ""), c, engine=self.engine, version=self.version,
                               nodes=total[0][0] if total else 0, storage=storage)]
            lid = f"{c}/group/labels"
            nodes.append(self.node(lid, c, "group", "labels", f"{len(labels)}", "labels"))
            by_label: Dict[str, list] = {}
            idx = [[r[0], r[1], ", ".join(map(str, r[2])) if isinstance(r[2], (list, tuple)) else r[2]] + list(r[3:])
                   if len(r) > 2 else list(r) for r in idx]
            for r in idx:
                lab = r[1] if len(r) > 1 else None
                if lab:
                    by_label.setdefault(str(lab), []).append(r)
            for lab, n in labels[:150]:
                path = f":{lab}"
                props = []
                if len(props) < 1 and n:
                    try:
                        props = self._q(f"MATCH (n:`{lab}`) WITH n LIMIT 200 UNWIND keys(n) AS k "
                                        "RETURN k, count(*) AS c ORDER BY c DESC", 60)[2]
                    except DbError:
                        props = []
                ix = by_label.get(lab, [])
                ixs = [f"{r[2] or '(label)'}" for r in ix]
                xid = f"{c}/label/{path}"
                nodes.append(self.node(xid, lid, "label", lab, f"{human_n(n)} nodes" +
                                       (f" · index {', '.join(ixs)}" if ixs else ""), path, count=n,
                                       indexes=ixs, props=[p[0] for p in props]))
                for k, cnt in props:
                    nodes.append(self.node(f"{c}/prop/{path}.{k}", xid, "prop", k,
                                           f"{round(100.0 * cnt / min(200, n or 1))}%" + (" · indexed" if k in ixs else
                                                                                         ""),
                                           f"{path}.{k}", presence=cnt))
            eid = f"{c}/group/edges"
            nodes.append(self.node(eid, c, "group", "relationships", f"{len(etypes)}", "relationships"))
            for t, n in etypes[:150]:
                nodes.append(self.node(f"{c}/edge/-{t}", eid, "edge", t, f"{human_n(n)} edges", f"-{t}", count=n))
            if idx:
                gid_ = f"{c}/group/indexes"
                nodes.append(self.node(gid_, c, "group", "indexes", f"{len(idx)}", "indexes"))
                for r in idx:
                    nm = f":{r[1]}" + (f"({r[2]})" if len(r) > 2 and r[2] else "")
                    nodes.append(self.node(f"{c}/index/{nm}", gid_, "index", nm, f"{r[0]}" +
                                           (f" · {human_n(r[3])}" if len(r) > 3 and r[3] is not None else ""), nm))
            if cons:
                cid = f"{c}/group/constraints"
                nodes.append(self.node(cid, c, "group", "constraints", f"{len(cons)}", "constraints"))
                for r in cons:
                    nm = " ".join(str(x) for x in r if x is not None)
                    nodes.append(self.node(f"{c}/constraint/{nm}", cid, "constraint", nm, "", nm))
            return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "storage").lower()
        q = {"storage": "SHOW STORAGE INFO", "indexes": "SHOW INDEX INFO", "constraints": "SHOW CONSTRAINT INFO",
             "activity": "SHOW TRANSACTIONS",
             "labels": "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS nodes ORDER BY nodes DESC"}.get(
            topic)
        if self.engine == "neo4j":
            q = {"indexes": "SHOW INDEXES", "constraints": "SHOW CONSTRAINTS", "activity": "SHOW TRANSACTIONS",
                 "labels": "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS nodes ORDER BY nodes DESC",
                 "storage": "CALL dbms.queryJmx('org.neo4j:*') YIELD name, attributes RETURN name LIMIT 20"}.get(topic)
        if not q:
            return super().stats(topic, obj)
        r = self.run(q)
        if topic == "labels" and self.engine == "memgraph":
            try:
                idx = {str(x[1]) for x in self._q("SHOW INDEX INFO", 500)[2] if len(x) > 1}
                r["columns"].append({"name": "label_index", "type": "bool", "db_type": ""})
                for row in r["rows"]:
                    row.append(row[0] in idx)
            except DbError:
                pass
        r["topic"] = topic
        return r


def line(e) -> str:
    return re.sub(r"\s+", " ", str(e)).strip()[:400]


# ---------------------------------------------------------------- clickhouse (HTTP)
class Clickhouse(Adapter):
    engine = "clickhouse"
    TOPICS = ("tables", "slow", "activity", "merges", "size")

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        u = urlparse(self.url or "clickhouse://127.0.0.1:8123/default")
        https = u.scheme in ("clickhouses", "https")
        self.base = f"{'https' if https else 'http'}://{u.hostname or '127.0.0.1'}:{u.port or (8443 if https else 8123)}/"
        self.db = (u.path or "/default").strip("/") or "default"
        self.auth = (unquote(u.username or "default"), unquote(u.password or ""))

    def _post(self, q: str, read: bool, fmt: bool = True):
        import requests
        params = {"database": self.db, "max_execution_time": int(self.timeout),
                  "output_format_json_quote_64bit_integers": 0, "output_format_json_quote_denormals": 1}
        if read:
            params.update(readonly=2, max_result_rows=self.fetch + 1, result_overflow_mode="break")
        if fmt and not re.search(r"\bformat\s+\w+\s*$", q, re.I):
            q = q + " FORMAT JSONCompact"
        t0 = time.perf_counter()
        try:
            r = requests.post(self.base, params=params, data=q.encode(), auth=self.auth, timeout=self.timeout + 10)
        except Exception as e:
            self.up = False
            raise DbError(line(e))
        ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            raise DbError(line(r.text)[:400])
        return r, ms

    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            r, _ = self._post("SELECT version()", True)
            self.version = str(r.json()["data"][0][0])
            self.via = "http"
            self.up = True
            return self.version

    def run(self, q: str, write: bool = False) -> dict:
        q = q.strip().rstrip(";")
        head = sql_strip(q).strip().split(None, 1)[0].lower() if q else ""
        with self.lock:
            self.connect()
            fmt = head in ("select", "with", "show", "describe", "desc", "exists", "explain")
            r, ms = self._post(q, not write, fmt)
        if not fmt:
            return text_result(r.text.strip() or "done", ms)
        d = r.json()
        names = [m["name"] for m in d.get("meta") or []]
        types = [m["type"] for m in d.get("meta") or []]
        st = d.get("statistics") or {}
        res = rows_result(names, types, d.get("data") or [], self.fetch, ms,
                          f"read {human_n(st.get('rows_read'))} rows, {human_bytes(st.get('bytes_read'))} in "
                          f"{float(st.get('elapsed') or 0) * 1000:.1f} ms server" if st else "")
        res["server_ms"] = round(float(st.get("elapsed") or 0) * 1000, 3)
        return res

    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        import requests
        fmt = fmt or "csv"
        q = re.sub(r"\bformat\s+\w+\s*$", "", str(q).strip().rstrip(";"), flags=re.I).rstrip()
        q += " FORMAT " + ("CSVWithNames" if fmt == "csv" else "JSONEachRow")
        params = {"database": self.db, "max_execution_time": int(timeout), "readonly": 2,
                  "output_format_json_quote_64bit_integers": 0}
        if max_rows:
            params.update(max_result_rows=int(max_rows), result_overflow_mode="break")

        def write(s: Sink):
            try:
                r = requests.post(self.base, params=params, data=q.encode(), auth=self.auth, stream=True,
                                  timeout=(5, timeout + 30))
            except Exception as e:
                raise DbError(line(e))
            try:
                if r.status_code != 200:
                    raise DbError(line(r.text)[:400])
                for chunk in r.iter_content(65536):
                    s.raw(chunk)
            finally:
                r.close()

        return export_run(Sink(path, fmt, max_rows, max_bytes, cancel), write)

    def explain(self, q: str, analyze: bool = False) -> dict:
        q = re.sub(r"^\s*explain(\s+\w+)?\s+", "", q.strip().rstrip(";"), flags=re.I)
        r = self.run("EXPLAIN indexes = 1 " + q)
        text = "\n".join(str(x[0]) for x in r.get("rows") or [])
        res = {"kind": "plan", "engine": "text", "text": text, "ms": r.get("ms", 0)}
        if analyze and classify_sql(q)[0] == "read":
            rr = self.run(q)
            res["text"] += f"\n\n-- ran it: {rr.get('note')}"
            res["exec_ms"] = rr.get("server_ms")
        return res

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            c = self.name
            tabs = self.run("SELECT database, name, engine, total_rows, total_bytes FROM system.tables WHERE database "
                            "NOT IN ('system','INFORMATION_SCHEMA','information_schema') ORDER BY database, name "
                            "LIMIT 2000")["rows"]
            cols = self.run("SELECT database, table, name, type, is_in_primary_key, is_in_sorting_key FROM "
                            "system.columns WHERE database NOT IN ('system','INFORMATION_SCHEMA','information_schema') "
                            "LIMIT 20000")["rows"] if tabs else []
        nodes = [self.node(c, None, "conn", c, f"clickhouse {self.version} · {len(tabs)} tables", c,
                           engine="clickhouse", version=self.version)]
        dbs = []
        for t in tabs:
            if t[0] not in dbs:
                dbs.append(t[0])
        for db in dbs:
            did = f"{c}/schema/{db}"
            nodes.append(self.node(did, c, "schema", db, "", db))
            for t in tabs:
                if t[0] != db:
                    continue
                path = f"{db}.{t[1]}"
                tid = f"{c}/table/{path}"
                nodes.append(self.node(tid, did, "table", t[1], f"{t[2]} · {human_n(t[3])} rows · {human_bytes(t[4])}",
                                       path, engine=t[2], rows=t[3], bytes=t[4]))
                for x in cols:
                    if x[0] == db and x[1] == t[1]:
                        marks = (["PK"] if x[4] else []) + (["SORT"] if x[5] and not x[4] else [])
                        nodes.append(self.node(f"{c}/column/{path}.{x[2]}", tid, "column", x[2],
                                               " · ".join([x[3]] + marks), f"{path}.{x[2]}", type=x[3], marks=marks))
        return nodes

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "tables").lower()
        q = {"tables": "SELECT database||'.'||table AS \"table\", count() AS parts, sum(rows) AS rows, "
                       "sum(bytes_on_disk) AS bytes, max(modification_time) AS modified FROM system.parts WHERE active "
                       "GROUP BY database, table ORDER BY bytes DESC LIMIT 50",
             "slow": "SELECT event_time, query_duration_ms AS ms, read_rows, formatReadableSize(read_bytes) AS read, "
                     "formatReadableSize(memory_usage) AS mem, substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 300)"
                     " AS query FROM system.query_log WHERE type = 'QueryFinish' AND event_time > now() - INTERVAL 1 "
                     "DAY ORDER BY query_duration_ms DESC LIMIT 25",
             "activity": "SELECT query_id, user, elapsed, read_rows, formatReadableSize(memory_usage) AS mem, "
                         "substring(query, 1, 200) AS query FROM system.processes",
             "merges": "SELECT database||'.'||table AS \"table\", elapsed, progress, num_parts, "
                       "formatReadableSize(total_size_bytes_compressed) AS size FROM system.merges",
             "size": "SELECT database, sum(bytes_on_disk) AS bytes, sum(rows) AS rows, count() AS parts FROM "
                     "system.parts WHERE active GROUP BY database ORDER BY bytes DESC"}.get(topic)
        if not q:
            return super().stats(topic, obj)
        r = self.run(q)
        r["topic"] = topic
        return r


# ---------------------------------------------------------------- mongodb (pymongo, else mongosh)
MONGO_SCHEMA_JS = r"""
const out = {version: db.version(), dbs: []};
const want = %s;
let names = [];
try { names = db.adminCommand({listDatabases: 1}).databases; } catch (e) { names = [{name: db.getName(), sizeOnDisk: 0}]; }
for (const d of names) {
  if (['admin', 'config', 'local'].includes(d.name) && d.name !== want) continue;
  const D = db.getSiblingDB(d.name); const colls = [];
  let infos = [];
  try { infos = D.getCollectionInfos({}, {nameOnly: false}); } catch (e) { infos = []; }
  for (const c of infos.slice(0, 200)) {
    if (c.name.startsWith('system.')) continue;
    const C = D.getCollection(c.name); let n = 0, size = 0, idx = [], sample = [];
    if (c.type !== 'view') {
      try { const s = D.runCommand({collStats: c.name}); n = s.count; size = s.size; } catch (e) { try { n = C.estimatedDocumentCount(); } catch (e2) {} }
      try { idx = C.getIndexes().map(i => ({name: i.name, key: i.key, unique: !!i.unique})); } catch (e) {}
    }
    try { sample = C.aggregate([{$sample: {size: 100}}]).toArray(); } catch (e) {}
    const fields = {};
    for (const doc of sample) for (const [k, v] of Object.entries(doc)) {
      const ty = v === null ? 'null' : Array.isArray(v) ? 'array' : (v instanceof Date ? 'date' : (v && v._bsontype ? v._bsontype : typeof v));
      fields[k] = fields[k] || {}; fields[k][ty] = (fields[k][ty] || 0) + 1;
    }
    colls.push({name: c.name, type: c.type, count: n, size: size, sampled: sample.length, fields: fields, indexes: idx});
  }
  out.dbs.push({name: d.name, size: d.sizeOnDisk, colls: colls});
}
print(EJSON.stringify(out));
"""

MONGO_READ_OPS = {"find", "aggregate", "count", "countdocuments", "distinct", "indexes", "explain", "stats",
                  "estimateddocumentcount", "findone", "listcollections", "getindexes"}
MONGO_DANGER_OPS = {"drop", "dropdatabase", "deletemany_all", "dropindexes"}


class Mongo(Adapter):
    EXPORT = "jsonl"
    engine = "mongodb"
    lang = "mongo"
    TOPICS = ("collections", "indexes", "slow", "activity", "health")

    def ping(self):
        with self.lock:
            self.connect()
            try:
                if self.via == "pymongo":
                    self.client.admin.command("ping")
                else:
                    self._sh("print(EJSON.stringify(db.runCommand({ping: 1}).ok))", timeout=10)
            except Exception:
                self.close()
                raise

    def sample_q(self, node: dict, n: int):
        dbn, _, coll = str(node.get("path") or "").partition(".")
        return json.dumps({"db": dbn, "coll": coll, "op": "aggregate", "pipeline": [{"$sample": {"size": int(n)}}]})

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        u = urlparse(self.url or "mongodb://127.0.0.1:27017/test")
        self.db = (u.path or "/test").strip("/").split("?")[0] or "test"
        self.client = None

    def connect(self) -> str:
        with self.lock:
            if self.up:
                return self.version
            try:
                import pymongo
                self.client = pymongo.MongoClient(self.url, serverSelectionTimeoutMS=5000,
                                                  socketTimeoutMS=int(self.timeout * 1000))
                self.version = self.client.server_info().get("version", "")
                self.via = "pymongo"
            except ImportError:
                if not shutil.which(self.cfg.get("mongosh") or "mongosh"):
                    raise DbError(f"{self.name}: no mongodb driver (pip install pymongo) and no mongosh CLI")
                self.via = "mongosh"
                self.version = str(self._sh("print(EJSON.stringify(db.version()))")).strip('"')
            except Exception as e:
                raise DbError(f"{self.name}: {line(e)}")
            self.up = True
            return self.version

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client, self.up = None, False

    def _sh(self, js: str, timeout: Optional[float] = None):
        cmd = [self.cfg.get("mongosh") or "mongosh", self.url, "--quiet", "--norc", "--eval", js]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=(timeout or self.timeout) + 15)
        except subprocess.TimeoutExpired:
            raise DbError("mongosh timed out")
        if p.returncode != 0:
            raise DbError(line(p.stderr or p.stdout)[:400] or f"mongosh exit {p.returncode}")
        out = p.stdout.strip().splitlines()
        try:
            return json.loads(out[-1]) if out else None
        except ValueError:
            return p.stdout.strip()

    @staticmethod
    def parse(q) -> Tuple[Optional[dict], str]:
        """(a JSON request, or None and the shell text)."""
        if isinstance(q, dict):
            return q, ""
        s = str(q or "").strip()
        if s.startswith("{"):
            try:
                return json.loads(s), ""
            except ValueError:
                pass
        return None, s

    def classify(self, q) -> Tuple[str, str]:
        req, shell = self.parse(q)
        if req is not None:
            op = str(req.get("op") or "find").lower()
            if op == "aggregate" and any(("$out" in st or "$merge" in st) for st in req.get("pipeline") or []
                                         if isinstance(st, dict)):
                return "write", "$out / $merge writes"
            if op in ("deletemany", "updatemany") and not (req.get("filter") or {}):
                return "danger", f"{op} with an empty filter"
            if op in ("drop", "dropdatabase", "dropindexes"):
                return "danger", op
            if op == "command":
                cmd = next(iter((req.get("command") or {}).keys()), "").lower()
                if cmd in ("drop", "dropdatabase", "shutdown", "dropallusersfromdatabase"):
                    return "danger", cmd
                if cmd in ("collstats", "dbstats", "serverstatus", "listcollections", "listindexes", "count",
                           "distinct", "find", "aggregate", "explain", "currentop", "hostinfo", "buildinfo",
                           "getparameter", "ping", "validate", "top", "connectionstatus", "replsetgetstatus"):
                    return "read", ""
                return "write", f"command {cmd}"
            return ("read", "") if op in MONGO_READ_OPS else ("write", op)
        s = shell.lower()
        if re.search(r"\.(drop|dropdatabase|dropindexes)\s*\(", s) or re.search(r"\.(deletemany|remove)\s*\(\s*\{\s*\}",
                                                                                   s):
            return "danger", "drop / delete everything"
        if re.search(r"\.(insert\w*|update\w*|replace\w*|delete\w*|remove|createindex\w*|rename\w*|bulkwrite|"
                     r"findoneand\w*|createcollection|runcommand|admincommand)\s*\(", s) or "$out" in s or "$merge" in s:
            return "write", "a write method"
        return "read", ""

    def fingerprint(self, q) -> str:
        req, shell = self.parse(q)
        if req is not None:
            return json.dumps(json_fingerprint(req), sort_keys=True)
        return re.sub(r"(['\"]).*?\1|\b\d+(\.\d+)?\b", "?", shell)

    def objects(self, q) -> List[str]:
        req, shell = self.parse(q)
        if req is not None and req.get("coll"):
            return [f"{req.get('db') or self.db}.{req['coll']}"]
        m = re.search(r"db\.(?:getCollection\(['\"](\w[\w.]*)['\"]\)|(\w+))\.", shell)
        return [f"{self.db}.{m.group(1) or m.group(2)}"] if m else []

    def _js_request(self, req: dict, read: bool) -> str:
        db = req.get("db") or self.db
        coll = req.get("coll") or req.get("collection") or ""
        op = str(req.get("op") or "find").lower()
        P = lambda v: "EJSON.parse(" + json.dumps(json.dumps(v if v is not None else {})) + ")"  # noqa: E731
        limit = min(int(req.get("limit") or self.fetch), self.fetch) + (1 if read else 0)
        body = {
            "find": f"C.find({P(req.get('filter'))}, {P(req.get('projection'))}).sort({P(req.get('sort'))})"
                    f".skip({int(req.get('skip') or 0)}).limit({limit}).toArray()",
            "findone": f"[C.findOne({P(req.get('filter'))}, {P(req.get('projection'))})]",
            "aggregate": f"C.aggregate({P((req.get('pipeline') or []) + ([{'$limit': limit}] if read else []))})"
                         ".toArray()",
            "count": f"[{{count: C.countDocuments({P(req.get('filter'))})}}]",
            "countdocuments": f"[{{count: C.countDocuments({P(req.get('filter'))})}}]",
            "estimateddocumentcount": "[{count: C.estimatedDocumentCount()}]",
            "distinct": f"C.distinct({json.dumps(str(req.get('key') or '_id'))}, {P(req.get('filter'))})"
                        ".map(v => ({value: v}))",
            "indexes": "C.getIndexes()", "getindexes": "C.getIndexes()",
            "command": f"[D.runCommand({P(req.get('command'))})]",
            "insertone": f"[C.insertOne({P(req.get('doc'))})]",
            "insertmany": f"[C.insertMany({P(req.get('docs') or [])})]",
            "updateone": f"[C.updateOne({P(req.get('filter'))}, {P(req.get('update'))})]",
            "updatemany": f"[C.updateMany({P(req.get('filter'))}, {P(req.get('update'))})]",
            "deleteone": f"[C.deleteOne({P(req.get('filter'))})]",
            "deletemany": f"[C.deleteMany({P(req.get('filter'))})]",
            "createindex": f"[{{created: C.createIndex({P(req.get('keys'))}, {P(req.get('options'))})}}]",
            "dropindex": f"[C.dropIndex({json.dumps(str(req.get('name') or ''))})]",
            "drop": "[{dropped: C.drop()}]",
        }.get(op)
        if body is None:
            raise DbError(f"unknown mongodb op {op!r}: find, aggregate, count, distinct, indexes, command, insertOne, "
                          "updateMany, deleteMany, createIndex …")
        return (f"const D = db.getSiblingDB({json.dumps(db)}); const C = D.getCollection({json.dumps(coll)});"
                f"const t0 = Date.now(); const r = {body}; print(EJSON.stringify({{ms: Date.now() - t0, r: r}}));")

    def _drv_request(self, req: dict, read: bool):
        from bson import json_util
        D = self.client[req.get("db") or self.db]
        C = D[req.get("coll") or req.get("collection") or "x"]
        op = str(req.get("op") or "find").lower()
        J = lambda v: json_util.loads(json.dumps(v if v is not None else {}))  # noqa: E731
        limit = min(int(req.get("limit") or self.fetch), self.fetch) + (1 if read else 0)
        t0 = time.perf_counter()
        if op == "find":
            cur = C.find(J(req.get("filter")), J(req.get("projection")) or None).skip(int(req.get("skip") or 0))
            if req.get("sort"):
                cur = cur.sort(list(J(req["sort"]).items()))
            r = list(cur.limit(limit))
        elif op == "findone":
            r = [C.find_one(J(req.get("filter")))]
        elif op == "aggregate":
            r = list(C.aggregate(J(req.get("pipeline") or []) + ([{"$limit": limit}] if read else [])))
        elif op in ("count", "countdocuments"):
            r = [{"count": C.count_documents(J(req.get("filter")))}]
        elif op == "estimateddocumentcount":
            r = [{"count": C.estimated_document_count()}]
        elif op == "distinct":
            r = [{"value": v} for v in C.distinct(str(req.get("key") or "_id"), J(req.get("filter")))]
        elif op in ("indexes", "getindexes"):
            r = list(C.list_indexes())
        elif op == "command":
            r = [D.command(J(req.get("command")))]
        elif op == "insertone":
            r = [{"insertedId": C.insert_one(J(req.get("doc"))).inserted_id}]
        elif op == "insertmany":
            r = [{"inserted": len(C.insert_many(J(req.get("docs") or [])).inserted_ids)}]
        elif op in ("updateone", "updatemany"):
            f = C.update_one if op == "updateone" else C.update_many
            res = f(J(req.get("filter")), J(req.get("update")))
            r = [{"matched": res.matched_count, "modified": res.modified_count}]
        elif op in ("deleteone", "deletemany"):
            f = C.delete_one if op == "deleteone" else C.delete_many
            r = [{"deleted": f(J(req.get("filter"))).deleted_count}]
        elif op == "createindex":
            r = [{"created": C.create_index(list(J(req.get("keys")).items()), **(req.get("options") or {}))}]
        elif op == "dropindex":
            C.drop_index(str(req.get("name")))
            r = [{"dropped": req.get("name")}]
        elif op == "drop":
            C.drop()
            r = [{"dropped": True}]
        else:
            raise DbError(f"unknown mongodb op {op!r}")
        ms = (time.perf_counter() - t0) * 1000
        return json.loads(json_util.dumps(r, json_options=json_util.RELAXED_JSON_OPTIONS)), ms

    def run(self, q, write: bool = False) -> dict:
        req, shell = self.parse(q)
        with self.lock:
            self.connect()
            t0 = time.perf_counter()
            if req is not None:
                if self.via == "pymongo":
                    try:
                        docs, ms = self._drv_request(req, not write)
                    except DbError:
                        raise
                    except Exception as e:
                        raise DbError(line(e))
                else:
                    out = self._sh(self._js_request(req, not write))
                    docs, ms = (out or {}).get("r"), float((out or {}).get("ms") or 0)
            else:
                if self.via == "pymongo" and not shutil.which("mongosh"):
                    raise DbError('give mongodb requests as JSON: {"db":..,"coll":..,"op":"find","filter":{..}}')
                js = (f"const t0 = Date.now(); let r = ({shell}); if (r && typeof r.toArray === 'function') "
                      "r = r.toArray(); print(EJSON.stringify({ms: Date.now() - t0, r: r}));")
                out = self._sh(js)
                docs, ms = (out or {}).get("r"), float((out or {}).get("ms") or 0)
            if not ms:
                ms = (time.perf_counter() - t0) * 1000
        if not isinstance(docs, list):
            docs = [docs] if isinstance(docs, dict) else [{"value": docs}]
        docs = [d if isinstance(d, dict) else {"value": d} for d in docs]
        trunc = len(docs) > self.fetch
        docs = docs[: self.fetch]
        keys: List[str] = []
        for d in docs[:200]:
            for k in d:
                if k not in keys:
                    keys.append(k)
        cols = [{"name": k, "type": infer_type(d.get(k) for d in docs), "db_type": ""} for k in keys]
        return {"kind": "docs", "columns": cols, "rows": docs, "total": None if trunc else len(docs),
                "truncated": trunc, "ms": round(ms, 3), "note": f"first {self.fetch} documents" if trunc else ""}

    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        fmt = fmt or "jsonl"
        req, shell = self.parse(q)
        with self.lock:
            self.connect()
        op = str((req or {}).get("op") or "find").lower()
        if self.via != "pymongo" or req is None or op not in ("find", "aggregate"):
            return super().export(q, path, fmt, max_rows, max_bytes, timeout, cancel)
        from bson import json_util
        C = self.client[req.get("db") or self.db][req.get("coll") or req.get("collection") or "x"]
        J = lambda v: json_util.loads(json.dumps(v if v is not None else {}))  # noqa: E731
        rel = json_util.RELAXED_JSON_OPTIONS

        def write(s: Sink):
            try:
                if op == "find":
                    cur = C.find(J(req.get("filter")), J(req.get("projection")) or None).skip(int(req.get("skip") or 0))
                    if req.get("sort"):
                        cur = cur.sort(list(J(req["sort"]).items()))
                    if req.get("limit"):
                        cur = cur.limit(int(req["limit"]))
                    cur = cur.max_time_ms(int(timeout * 1000))
                else:
                    cur = C.aggregate(J(req.get("pipeline") or []), maxTimeMS=int(timeout * 1000), allowDiskUse=True)
                names = None
                for d in cur:
                    if fmt == "jsonl":
                        s.line(json_util.dumps(d, json_options=rel))
                        continue
                    d = json.loads(json_util.dumps(d, json_options=rel))
                    if names is None:
                        names = list(d.keys())
                        s.columns(names)
                    s.row(names, [d.get(n) for n in names])
            except (ExportStop, DbError):
                raise
            except Exception as e:
                raise DbError(line(e))

        return export_run(Sink(path, fmt, max_rows, max_bytes, cancel), write)

    def explain(self, q, analyze: bool = False) -> dict:
        req, shell = self.parse(q)
        if req is None:
            raise DbError("explain needs a JSON request (find or aggregate)")
        op = str(req.get("op") or "find").lower()
        coll = req.get("coll") or req.get("collection")
        verb = "executionStats" if analyze else "queryPlanner"
        if op == "find":
            cmd = {"explain": {"find": coll, "filter": req.get("filter") or {}, "sort": req.get("sort") or {},
                               "projection": req.get("projection") or {}, "limit": int(req.get("limit") or 0)},
                   "verbosity": verb}
        elif op == "aggregate":
            cmd = {"explain": {"aggregate": coll, "pipeline": req.get("pipeline") or [], "cursor": {}},
                   "verbosity": verb}
        elif op in ("count", "countdocuments"):
            cmd = {"explain": {"count": coll, "query": req.get("filter") or {}}, "verbosity": verb}
        else:
            raise DbError(f"explain works on find / aggregate / count, not {op}")
        r = self.run({"db": req.get("db") or self.db, "coll": coll, "op": "command", "command": cmd})
        raw = (r.get("rows") or [{}])[0]
        qp = raw.get("queryPlanner") or ((raw.get("stages") or [{}])[0].get("$cursor") or {}).get("queryPlanner") or {}
        es = raw.get("executionStats") or {}
        return {"kind": "plan", "engine": "mongodb", "plan": qp.get("winningPlan") or {}, "stats": es,
                "ms": r.get("ms"), "exec_ms": es.get("executionTimeMillis"), "analyze": analyze,
                "rejected": len(qp.get("rejectedPlans") or [])}

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
            if self.via == "mongosh":
                s = self._sh(MONGO_SCHEMA_JS % json.dumps(self.db), timeout=self.timeout * 2)
            else:
                s = self._drv_schema()
        c = self.name
        dbs = (s or {}).get("dbs") or []
        nodes = [self.node(c, None, "conn", c, f"mongodb {s.get('version') or self.version} · {len(dbs)} databases",
                           c, engine="mongodb", version=s.get("version"))]
        for d in dbs:
            did = f"{c}/db/{d['name']}"
            nodes.append(self.node(did, c, "db", d["name"], f"{len(d.get('colls') or [])} collections · "
                                   f"{human_bytes(d.get('size'))}", d["name"], bytes=d.get("size")))
            for col in d.get("colls") or []:
                path = f"{d['name']}.{col['name']}"
                cid = f"{c}/collection/{path}"
                ixs = col.get("indexes") or []
                nodes.append(self.node(cid, did, "collection", col["name"],
                                       f"{human_n(col.get('count'))} docs · {human_bytes(col.get('size'))}"
                                       + (" · view" if col.get("type") == "view" else ""), path,
                                       rows=col.get("count"), bytes=col.get("size"),
                                       indexes=[{"name": i["name"], "cols": list((i.get("key") or {}).keys()),
                                                 "uniq": i.get("unique")} for i in ixs]))
                n_s = max(1, int(col.get("sampled") or 1))
                for f, tys in sorted((col.get("fields") or {}).items(), key=lambda kv: -sum(kv[1].values())):
                    seen = sum(tys.values())
                    t = "/".join(sorted(tys, key=lambda x: -tys[x]))
                    indexed = any(f in (i.get("key") or {}) for i in ixs)
                    nodes.append(self.node(f"{c}/field/{path}.{f}", cid, "field", f,
                                           f"{t} · {round(100.0 * seen / n_s)}%" + (" · indexed" if indexed else ""),
                                           f"{path}.{f}", types=tys, presence=round(100.0 * seen / n_s)))
                for i in ixs:
                    nodes.append(self.node(f"{c}/index/{path}#{i['name']}", cid, "index", i["name"],
                                           json.dumps(i.get("key")) + (" · UNIQUE" if i.get("unique") else ""),
                                           f"{path}#{i['name']}", cols=list((i.get("key") or {}).keys())))
        return nodes

    def _drv_schema(self) -> dict:
        cl = self.client
        out = {"version": self.version, "dbs": []}
        try:
            names = cl.list_database_names()
        except Exception:
            names = [self.db]
        for dn in names:
            if dn in ("admin", "config", "local") and dn != self.db:
                continue
            D = cl[dn]
            colls = []
            for info in list(D.list_collections())[:200]:
                name = info["name"]
                if name.startswith("system."):
                    continue
                C = D[name]
                n = size = 0
                try:
                    st = D.command("collStats", name)
                    n, size = st.get("count", 0), st.get("size", 0)
                except Exception:
                    try:
                        n = C.estimated_document_count()
                    except Exception:
                        pass
                fields: Dict[str, Dict[str, int]] = {}
                sample = []
                try:
                    sample = list(C.aggregate([{"$sample": {"size": 100}}]))
                except Exception:
                    pass
                for doc in sample:
                    for k, v in doc.items():
                        ty = "null" if v is None else type(v).__name__
                        fields.setdefault(k, {})
                        fields[k][ty] = fields[k].get(ty, 0) + 1
                ixs = []
                try:
                    ixs = [{"name": i["name"], "key": dict(i["key"]), "unique": bool(i.get("unique"))}
                           for i in C.list_indexes()]
                except Exception:
                    pass
                colls.append({"name": name, "type": info.get("type"), "count": n, "size": size,
                              "sampled": len(sample), "fields": fields, "indexes": ixs})
            out["dbs"].append({"name": dn, "size": 0, "colls": colls})
        return out

    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "collections").lower()
        if topic == "collections":
            rows = []
            for n in self.schema():
                if n["kind"] == "collection":
                    m = n["meta"]
                    rows.append([n["path"], m.get("rows"), m.get("bytes"), len(m.get("indexes") or [])])
            r = rows_result(["collection", "docs", "bytes", "indexes"], ["text", "int", "int", "int"], rows,
                            self.fetch, 0)
        elif topic == "indexes":
            coll = obj.split(".")[-1] if obj else ""
            if not coll:
                return text_result("stats indexes needs object: <db>.<collection>")
            r = self.run({"db": obj.rsplit(".", 1)[0] if "." in obj else self.db, "coll": coll, "op": "aggregate",
                          "pipeline": [{"$indexStats": {}}, {"$project": {"name": 1, "key": 1, "ops": "$accesses.ops",
                                                                          "since": "$accesses.since"}}]})
        elif topic == "slow":
            r = self.run({"db": self.db, "coll": "system.profile", "op": "find", "sort": {"millis": -1}, "limit": 25,
                          "projection": {"op": 1, "ns": 1, "millis": 1, "planSummary": 1, "docsExamined": 1,
                                         "nreturned": 1, "ts": 1, "command": 1}})
            if not r.get("rows"):
                r["note"] = "the profiler is off here: db.setProfilingLevel(1, {slowms: 100}) turns it on"
        elif topic == "activity":
            r = self.run({"db": "admin", "coll": "x", "op": "command", "command": {"currentOp": 1, "active": True}})
        elif topic == "health":
            r = self.run({"db": "admin", "coll": "x", "op": "command", "command": {"serverStatus": 1}})
            st = (r.get("rows") or [{}])[0]
            wt = (st.get("wiredTiger") or {}).get("cache") or {}
            rows = [["connections", json.dumps(st.get("connections"))], ["opcounters", json.dumps(st.get("opcounters"))],
                    ["mem MB", json.dumps(st.get("mem"))], ["uptime s", st.get("uptime")],
                    ["cache used bytes", wt.get("bytes currently in the cache")],
                    ["cache max bytes", wt.get("maximum bytes configured")]]
            r = rows_result(["metric", "value"], ["text", "any"], rows, 100, r.get("ms") or 0)
        else:
            return super().stats(topic, obj)
        r["topic"] = topic
        return r

    def bench(self, q, n: int) -> List[float]:
        if self.via == "pymongo":
            return super().bench(q, n)
        req, shell = self.parse(q)
        n = max(1, min(int(n), 200))
        if req is not None:
            js = self._js_request(req, True).replace("const t0 = Date.now(); const r = ", "const once = () => ")
            js = js.split("; print(")[0] + ";"
        else:
            js = f"const once = () => {{ let r = ({shell}); if (r && r.toArray) r = r.toArray(); return r; }};"
        js += (f"const ts = []; for (let i = 0; i < {n}; i++) {{ const a = Date.now(); once(); ts.push(Date.now() - a); }}"
               " print(EJSON.stringify(ts));")
        with self.lock:
            self.connect()
            out = self._sh(js, timeout=self.timeout * 3)
        return [float(x) for x in out or []]


# ---------------------------------------------------------------- the registry
ADAPTERS = {"postgres": Postgres, "sqlite": Sqlite, "duckdb": Duckdb, "redis": Redis, "memgraph": Graphdb,
            "neo4j": Graphdb, "clickhouse": Clickhouse, "mongodb": Mongo}


def open_adapter(name: str, cfg: dict, timeout: float = 30.0, fetch: int = 500) -> Adapter:
    eng = engine_of(cfg)
    cfg = dict(cfg, engine=eng)
    a = ADAPTERS[eng](name, cfg, timeout=timeout, fetch=fetch)
    a.engine = eng if eng != "memgraph" or a.engine != "neo4j" else a.engine
    return a


def probe_local() -> Dict[str, dict]:
    """Database servers listening on this machine's usual ports (for a first connections.yaml)."""
    found = {}
    user = os.environ.get("USER") or "postgres"
    for port, name, cfg in ((5432, "pg", {"engine": "postgres", "url": f"postgresql://{user}@127.0.0.1:5432/{user}"}),
                            (27017, "mongo", {"engine": "mongodb", "url": "mongodb://127.0.0.1:27017/test"}),
                            (6379, "redis", {"engine": "redis", "url": "redis://127.0.0.1:6379/0"}),
                            (7687, "memgraph", {"engine": "memgraph", "url": "bolt://127.0.0.1:7687"}),
                            (8123, "clickhouse", {"engine": "clickhouse", "url": "clickhouse://127.0.0.1:8123/default"})):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                found[name] = cfg
        except OSError:
            pass
    return found
