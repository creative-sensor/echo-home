#!/usr/bin/env python
"""
dbxa's DATA pane: a stored result (dbxa_db's result dict + id, conn, query, ts, view, shown) rendered as lines with
highlight spans (byte columns, for nvim extmarks). Rendering is a pure function of the stored result, so a context's
results come back exactly as they were when you return to it (view and shown rows are part of the result).

  rows   a table: header names tinted by type, numbers right-aligned on a heat ramp (cool → hot per column), sizes in
         kB/MB, times in UTC, NULL as ∅, booleans ✔ ✘, JSON compact; a bar column for the main measure ▕████▍
         view "record": one row at a time, column : value (also for a single wide row)
  docs   mongodb documents: a table when they are flat, else JSON with coloured keys and values (view "doc")
  plan   a plan tree: postgres (self time bars, est vs actual rows, ⚠ seq scan / misestimate / disk sort), mongodb
         stages (COLLSCAN ⚠), memgraph PROFILE (bars by relative time), sqlite (SCAN ⚠ / SEARCH), text plans
  bench  p50 / p95 / min / max, a sparkline of the runs, before → after when there is a "before"
  text   lines · error: ✘ lines
  logs   a container's log: UTC time, then the line coloured by its level (error / warning / info / debug); the last
         LOG_LINES at first, + shows earlier ones
  export a big result's whole is written to a file: ⇩ its state under the rows (writing → / rows · size → the path)
llm_text(result) is the compact form the LLM reads (TSV rows, a plan's key numbers).
"""
import json
import os
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

BLOCKS = " ▏▎▍▌▋▊▉█"
SPARK = "▁▂▃▄▅▆▇█"
TABLE_ROWS = 50          # rows shown at first; + shows more (up to what was kept)
TEXT_W = 40              # a text cell's width at most
BAR_W = 14
LOG_LINES = 200          # a log's last lines shown at first

LEVEL = re.compile(r"\b(PANIC|FATAL|CRITICAL|CRIT|ERROR|ERR|WARNING|WARN|NOTICE|LOG|INFO|DEBUG|HINT|DETAIL|"
                   r"STATEMENT)\b|\"s\":\"([FEWID])\"|\s([#*])\s")
LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z?\s")


def log_level(line: str) -> str:
    """'err' · 'warn' · 'info' · 'debug' for a log line (postgres, mongodb JSON, redis, memgraph, clickhouse)."""
    m = LEVEL.search(line)
    if not m:
        return "info"
    w = (m.group(1) or m.group(2) or m.group(3) or "").upper()
    if w in ("PANIC", "FATAL", "CRITICAL", "CRIT", "ERROR", "ERR", "F", "E"):
        return "err"
    if w in ("WARNING", "WARN", "W", "#"):
        return "warn"
    if w in ("DEBUG", "D"):
        return "debug"
    return "info"


LOG_HL = {"err": "DbxaLogErr", "warn": "DbxaLogWarn", "debug": "DbxaDim", "info": None}


def logs(o: "Out", res: dict, shown: int):
    lines = res.get("lines") or []
    levels = [log_level(ln) for ln in lines]
    ne, nw = levels.count("err"), levels.count("warn")
    o.add(("  ▤ ", "DbxaDim"), (f"{res.get('target') or ''}", "DbxaConnName"),
          (f" · {len(lines)} lines", "DbxaMeta"), (f" · {ne} errors" if ne else "", "DbxaLogErr"),
          (f" · {nw} warnings" if nw else "", "DbxaLogWarn"),
          (f" · grep {res.get('grep')}" if res.get("grep") else "", "DbxaDim"))
    start = max(0, len(lines) - shown)
    if start:
        o.add((f"  ⋯ {start} earlier lines (+ shows more)", "DbxaDim"))
    for ln, lv in zip(lines[start:], levels[start:]):
        m = LOG_TS.match(ln)
        if m:
            o.add(("  ", None), (m.group(1)[11:19], "DbxaLogTime"), (" ", None),
                  (clipw(ln[m.end():], 400), LOG_HL[lv]))
        else:
            o.add(("  ", None), (clipw(ln, 400), LOG_HL[lv]))
    if not lines:
        o.add(("  (no lines)", "DbxaDim"))


def dw(s: str) -> int:
    """Display width (wide characters count 2)."""
    w = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def clipw(s: str, n: int) -> str:
    if dw(s) <= n:
        return s
    out, w = [], 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > n - 1:
            break
        out.append(ch)
        w += cw
    return "".join(out) + "…"


def human_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def home_path(p) -> str:
    p = str(p or "")
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if h and h != "~" and (p == h or p.startswith(h + os.sep)) else p


def export_unit(fmt) -> str:
    """What an export counts: lines of a raw output, else rows (records)."""
    return "lines" if fmt == "raw" else "rows"


def export_line(o: "Out", x: dict):
    st = x.get("state")
    path = home_path(x.get("path"))
    if st == "running":
        o.add(("  ⇩ ", "DbxaExport"), ("writing the whole result → ", "DbxaExport"), (path, "DbxaFile"))
    elif st == "done":
        bits = [f"{fmt_num(x.get('rows'))} {export_unit(x.get('format'))}", str(x.get("format") or ""),
                human_bytes(x.get("bytes")),
                fmt_ms(x.get("ms"))]
        o.add(("  ⇩ ", "DbxaExport"), (" · ".join(b for b in bits if b) + " → ", "DbxaExport"), (path, "DbxaFile"),
              ("" if x.get("complete") else f"  ⚠ partial: {x.get('note') or '?'}", "DbxaWarn"))
    elif st in ("failed", "interrupted"):
        o.add(("  ⇩ ", "DbxaErr"), (f"export {st}: {x.get('error') or '?'}", "DbxaErr"))


def fmt_ms(ms) -> str:
    try:
        ms = float(ms)
    except (TypeError, ValueError):
        return "?"
    if ms >= 10000:
        return f"{ms / 1000:.1f} s"
    if ms >= 100:
        return f"{ms:.0f} ms"
    if ms >= 1:
        return f"{ms:.1f} ms"
    return f"{ms:.2f} ms"


def fmt_num(v) -> str:
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return str(v)
        if abs(v) >= 1e12 or (v != 0 and abs(v) < 1e-4):
            return f"{v:.3g}"
        s = f"{v:.4f}".rstrip("0").rstrip(".")
        return s if s not in ("-0", "") else "0"
    return str(v)


def stamp(ts: str) -> str:
    ts = str(ts or "")
    return ts[:10] + " " + ts[11:19] + "Z" if len(ts) >= 19 and ts[10] == "T" else ts


def time_short(v: str) -> str:
    m = re.match(r"^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d(:?\d\d)?)?$", v)
    if not m:
        return v
    tz = m.group(4) or ""
    return f"{m.group(1)} {m.group(2)}" + ("Z" if tz in ("Z", "+00", "+00:00", "+0000") else tz)


def bar(frac: float, width: int = BAR_W) -> str:
    frac = max(0.0, min(1.0, frac))
    units = frac * width * 8
    full, part = int(units // 8), int(units % 8)
    s = "█" * full + (BLOCKS[part] if part and full < width else "")
    if not s and frac > 0:
        s = "▏"
    return s


def spark(xs: List[float]) -> str:
    if not xs:
        return ""
    lo, hi = min(xs), max(xs)
    if hi - lo < 1e-9:
        return SPARK[3] * len(xs)
    return "".join(SPARK[min(7, int((x - lo) / (hi - lo) * 7.999))] for x in xs)


class Out:
    """Lines with highlight spans [row, start byte, end byte, group]."""

    def __init__(self):
        self.lines: List[str] = []
        self.hls: List[list] = []
        self.cols: Optional[List[list]] = None

    def add(self, *parts) -> int:
        r = len(self.lines)
        text, col = [], 0
        for p in parts:
            s, g = (p, None) if isinstance(p, str) else p
            s = str(s if s is not None else "").replace("\n", "⏎").replace("\r", "")
            b = len(s.encode("utf-8"))
            if g and b:
                self.hls.append([r, col, col + b, g])
            text.append(s)
            col += b
        self.lines.append("".join(text))
        return r


# ---------------------------------------------------------------- cells
ID_COL = re.compile(r"^(id|pid|oid|_id|#)$|_id$|^id_", re.I)
BYTES_COL = re.compile(r"(^|_)(bytes|size)$|^size_|bytes", re.I)
PCT_COL = re.compile(r"(_pct|pct_|percent|%|ratio_pct|hit_pct)$", re.I)


def cell(v, typ: str, col: str = "") -> Tuple[str, Optional[str]]:
    """(text, group) of one value in a table cell."""
    if v is None:
        return "∅", "DbxaNull"
    if isinstance(v, bool):
        return ("✔", "DbxaVTrue") if v else ("✘", "DbxaVFalse")
    if isinstance(v, (int, float)):
        if BYTES_COL.search(col) and isinstance(v, (int, float)) and not ID_COL.search(col):
            return human_bytes(v), "DbxaVNum"
        return fmt_num(v), "DbxaVNum"
    if isinstance(v, dict):
        t = v.get("_t")
        if t == "node":
            labels = ":".join(v.get("labels") or [])
            props = v.get("props") or {}
            name = next((props[k] for k in ("name", "title", "gid", "mid", "id", "key") if k in props), None)
            return f"(:{labels}" + (f" {clipw(str(name), 24)}" if name is not None else "") + ")", "DbxaLabel"
        if t == "rel":
            return f"[:{v.get('type')}]", "DbxaRel"
        if t == "path":
            parts = []
            nodes, rels = v.get("nodes") or [], v.get("rels") or []
            for i, n in enumerate(nodes):
                parts.append("(:" + ":".join(n.get("labels") or []) + ")")
                if i < len(rels):
                    parts.append(f"-[:{rels[i].get('type')}]-")
            return "".join(parts), "DbxaLabel"
        if "$oid" in v and len(v) == 1:
            return f"…{str(v['$oid'])[-8:]}", "DbxaVId"
        if "$date" in v and len(v) == 1:
            d = v["$date"]
            return (time_short(d) if isinstance(d, str) else str(d)), "DbxaVTime"
        if "$numberDecimal" in v and len(v) == 1:
            return str(v["$numberDecimal"]), "DbxaVNum"
        return json.dumps(v, ensure_ascii=False, separators=(", ", ": ")), "DbxaVJson"
    if isinstance(v, list):
        return json.dumps(v, ensure_ascii=False, separators=(", ", ": ")), "DbxaVJson"
    s = str(v)
    if typ == "time" or re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", s):
        return time_short(s), "DbxaVTime"
    if typ == "uuid":
        return s, "DbxaVId"
    return s.replace("\n", "⏎").replace("\t", " "), None


def type_group(typ: str) -> str:
    return {"int": "DbxaTNum", "num": "DbxaTNum", "time": "DbxaTTime", "bool": "DbxaTBool", "json": "DbxaTJson",
            "list": "DbxaTJson", "node": "DbxaLabel", "rel": "DbxaRel", "path": "DbxaLabel", "uuid": "DbxaTId",
            "bytes": "DbxaTJson"}.get(typ, "DbxaTText")


# ---------------------------------------------------------------- the header of a result
def header(o: Out, res: dict):
    kind = res.get("kind")
    what = res.get("what") or kind
    bits = [f"r{res.get('id')}", str(res.get("conn") or "")]
    meta = []
    if kind in ("rows", "docs"):
        n = len(res.get("rows") or [])
        meta.append(f"{n}{'+' if res.get('truncated') else ''} {'docs' if kind == 'docs' else 'rows'}")
    if kind == "bench":
        meta.append(f"×{res.get('n')}")
    if res.get("ms") is not None and kind != "bench":
        meta.append(fmt_ms(res.get("ms")))
    o.add(("╭─ ", "DbxaBoxEdge"), (bits[0], "DbxaRid"), (" · ", "DbxaDim"), (bits[1], "DbxaConnName"),
          (" · ", "DbxaDim"), (what, "DbxaKind"), (f" · {stamp(res.get('ts'))}", "DbxaWhen"),
          ((" · " + " · ".join(meta)) if meta else "", "DbxaMeta"),
          ((" · " + str(res.get("by"))) if res.get("by") else "", "DbxaWhen"))
    q = str(res.get("query") or "").strip()
    if q:
        ql = q.split("\n")
        for ln in ql[:6]:
            o.add(("│ ", "DbxaBoxEdge"), (clipw(ln, 220), "DbxaQuery"))
        if len(ql) > 6:
            o.add(("│ ", "DbxaBoxEdge"), (f"… +{len(ql) - 6} lines", "DbxaDim"))
    o.add(("╰─", "DbxaBoxEdge"))


# ---------------------------------------------------------------- tables
def pick_measure(cols: List[dict], rows: List[list]) -> Optional[int]:
    best, score = None, -1.0
    for i, c in enumerate(cols):
        if c.get("type") not in ("int", "num") or ID_COL.search(c["name"]):
            continue
        vals = [r[i] for r in rows if i < len(r) and isinstance(r[i], (int, float)) and not isinstance(r[i], bool)]
        if len(vals) < 2 or max(vals) <= 0 or len(set(vals)) < 2:
            continue
        s = 1.0
        if re.search(r"bytes|size|ms|time|rows|count|total|n$|calls|scans|sampled|nodes|docs|keys|value|score|dead",
                     c["name"], re.I):
            s += 2.0
        if PCT_COL.search(c["name"]):
            s += 0.5
        s -= i * 0.05
        if s > score:
            best, score = i, s
    return best


def table(o: Out, cols: List[dict], rows: List[list], shown: int) -> Tuple[int, int]:
    """Renders rows[:shown]; returns (first data line, data lines)."""
    rows = rows[:shown]
    names = [c["name"] for c in cols]
    types = [c.get("type") or "any" for c in cols]
    texts: List[List[Tuple[str, Optional[str]]]] = []
    for r in rows:
        texts.append([cell(r[i] if i < len(r) else None, types[i], names[i]) for i in range(len(cols))])
    for row in texts:
        for i, (t, g) in enumerate(row):
            lim = TEXT_W if g in (None, "DbxaVJson", "DbxaLabel") else 32
            row[i] = (clipw(t, lim), g)
    widths = [max([dw(n)] + [dw(row[i][0]) for row in texts]) for i, n in enumerate(names)]
    numeric = [types[i] in ("int", "num") for i in range(len(cols))]
    # heat per numeric column (not ids)
    heat: Dict[int, Tuple[float, float, bool]] = {}
    for i in range(len(cols)):
        if numeric[i] and not ID_COL.search(names[i]):
            vals = [r[i] for r in rows if i < len(r) and isinstance(r[i], (int, float)) and not isinstance(r[i], bool)]
            if PCT_COL.search(names[i]):
                heat[i] = (0.0, 100.0, True)
            elif len(vals) >= 2 and max(vals) > min(vals):
                heat[i] = (float(min(vals)), float(max(vals)), False)
    m = pick_measure(cols, rows) if len(rows) >= 2 else None
    mmax = 0.0
    if m is not None:
        mmax = max(float(r[m]) for r in rows if m < len(r) and isinstance(r[m], (int, float)) and
                   not isinstance(r[m], bool))
    # header
    parts = [(" ", None)]
    for i, n in enumerate(names):
        pad = widths[i] - dw(n)
        txt = (" " * pad + n) if numeric[i] else (n + " " * pad)
        parts.append((txt, type_group(types[i])))
        parts.append((" │ " if i < len(names) - 1 else "", "DbxaRule"))
    if m is not None:
        parts.append(("  ▕ " + names[m], "DbxaBarHead"))
    o.add(*parts)
    o.cols, x = [], 1  # each column's display span [start, end) in a line: the DATA pane finds the cell under the cursor
    for w in widths:
        o.cols.append([x, x + w])
        x += w + 3
    rule = "─" + "─┼─".join("─" * w for w in widths) + "─"
    o.add((rule + ("─┼" + "─" * (BAR_W + 1) if m is not None else ""), "DbxaRule"))
    first = len(o.lines)
    for ri, row in enumerate(texts):
        parts = [(" ", None)]
        for i, (t, g) in enumerate(row):
            pad = widths[i] - dw(t)
            grp = g
            if i in heat and g == "DbxaVNum":
                lo, hi, fixed = heat[i]
                v = rows[ri][i]
                frac = (float(v) - lo) / (hi - lo) if hi > lo else 0.5
                grp = f"DbxaHeat{1 + min(4, max(0, int(frac * 4.999)))}"
            elif g == "DbxaVNum" and ID_COL.search(names[i]):
                grp = "DbxaVId"
            parts.append(((" " * pad + t) if numeric[i] else (t + " " * pad), grp))
            parts.append((" │ " if i < len(row) - 1 else "", "DbxaRule"))
        if m is not None:
            v = rows[ri][m] if m < len(rows[ri]) else None
            b = bar(float(v) / mmax) if isinstance(v, (int, float)) and not isinstance(v, bool) and mmax > 0 else ""
            parts.append(("  ▕", "DbxaRule"))
            parts.append((b, "DbxaBar"))
        o.add(*parts)
    return first, len(texts)


def record(o: Out, cols: List[dict], rows: List[list], shown: int):
    names = [c["name"] for c in cols]
    w = min(28, max([dw(n) for n in names] + [4]))
    for ri, r in enumerate(rows[:shown]):
        o.add((f"── row {ri + 1} ", "DbxaRule"), ("─" * 30, "DbxaRule"))
        for i, n in enumerate(names):
            v = r[i] if i < len(r) else None
            t, g = cell(v, cols[i].get("type") or "any", n)
            if isinstance(v, (dict, list)) and not (isinstance(v, dict) and v.get("_t")):
                t = json.dumps(v, ensure_ascii=False, separators=(", ", ": "))
            o.add(("  " + clipw(n, w) + " " * (w - dw(clipw(n, w))), type_group(cols[i].get("type") or "any")),
                  (" : ", "DbxaRule"), (clipw(t, 400), g))


# ---------------------------------------------------------------- documents
def json_lines(o: Out, v, indent: int = 2, key: Optional[str] = None, depth: int = 0, last: bool = True):
    pad = " " * (indent + depth * 2)
    comma = "" if last else ","
    kpart = [(json.dumps(key, ensure_ascii=False), "DbxaKey"), (": ", "DbxaPunct")] if key is not None else []
    if isinstance(v, dict) and not (len(v) == 1 and next(iter(v)) in ("$oid", "$date", "$numberDecimal", "$numberLong")):
        if not v:
            o.add(pad, *kpart, ("{}" + comma, "DbxaPunct"))
            return
        o.add(pad, *kpart, ("{", "DbxaPunct"))
        items = list(v.items())
        for i, (k, x) in enumerate(items[:60]):
            json_lines(o, x, indent, k, depth + 1, i == len(items) - 1 and len(items) <= 60)
        if len(items) > 60:
            o.add(" " * (indent + (depth + 1) * 2), (f"… {len(items) - 60} more keys", "DbxaDim"))
        o.add(pad, ("}" + comma, "DbxaPunct"))
        return
    if isinstance(v, list):
        if not v:
            o.add(pad, *kpart, ("[]" + comma, "DbxaPunct"))
            return
        if all(not isinstance(x, (dict, list)) for x in v) and len(json.dumps(v, ensure_ascii=False)) < 100:
            o.add(pad, *kpart, ("[", "DbxaPunct"), *sum([[scalar(x), (", " if j < len(v) - 1 else "", "DbxaPunct")]
                                                        for j, x in enumerate(v)], []), ("]" + comma, "DbxaPunct"))
            return
        o.add(pad, *kpart, ("[", "DbxaPunct"))
        for i, x in enumerate(v[:20]):
            json_lines(o, x, indent, None, depth + 1, i == len(v) - 1 and len(v) <= 20)
        if len(v) > 20:
            o.add(" " * (indent + (depth + 1) * 2), (f"… {len(v) - 20} more items", "DbxaDim"))
        o.add(pad, ("]" + comma, "DbxaPunct"))
        return
    o.add(pad, *kpart, scalar(v), (comma, "DbxaPunct"))


def scalar(v) -> Tuple[str, str]:
    if v is None:
        return "null", "DbxaNull"
    if isinstance(v, bool):
        return ("true", "DbxaVTrue") if v else ("false", "DbxaVFalse")
    if isinstance(v, (int, float)):
        return fmt_num(v), "DbxaVNum"
    if isinstance(v, dict):
        t, g = cell(v, "any")
        return t, g or "DbxaVJson"
    s = str(v)
    if re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", s):
        return json.dumps(time_short(s), ensure_ascii=False), "DbxaVTime"
    return clipw(json.dumps(s, ensure_ascii=False), 300), "DbxaStr"


def flat_docs(docs: List[dict]) -> bool:
    keys = set()
    for d in docs[:50]:
        for k, v in d.items():
            keys.add(k)
            if isinstance(v, dict) and not (len(v) == 1 and next(iter(v)).startswith("$")) or \
                    isinstance(v, list) and len(v) > 4:
                return False
    return len(keys) <= 10


# ---------------------------------------------------------------- plans
def pg_plan(o: Out, res: dict):
    root = res.get("plan") or {}
    analyze = bool(res.get("analyze"))

    def total(n):
        if analyze:
            return float(n.get("Actual Total Time") or 0) * float(n.get("Actual Loops") or 1)
        return float(n.get("Total Cost") or 0)

    def selfv(n):
        kids = n.get("Plans") or []
        return max(0.0, total(n) - sum(total(k) for k in kids if k.get("Parent Relationship") != "InitPlan"))

    whole = total(root) or 1.0
    if analyze:
        o.add(("  ⏱ ", "DbxaPlanHot"), (f"planning {fmt_ms(res.get('planning_ms'))} · execution "
                                       f"{fmt_ms(res.get('exec_ms'))}", "DbxaMeta"),
              ("   rolled back" if res.get("rolled_back") else "", "DbxaWarn"))
    else:
        o.add(("  ≈ ", "DbxaDim"), (f"estimated cost {root.get('Total Cost')} · rows {root.get('Plan Rows')} "
                                   "(explain analyze: real times)", "DbxaMeta"))

    def walk(n, prefix: str, last: bool, top: bool):
        name = n.get("Node Type", "?")
        if n.get("Join Type") and "Join" in name or name in ("Hash Join", "Merge Join", "Nested Loop"):
            name = f"{n.get('Join Type', '')} {name}".strip()
        if n.get("Relation Name"):
            name += f" on {n['Relation Name']}" + (f" {n['Alias']}" if n.get("Alias") and n.get("Alias") !=
                                                   n.get("Relation Name") else "")
        if n.get("Index Name"):
            name += f" using {n['Index Name']}"
        conn = "" if top else ("└─ " if last else "├─ ")
        sv = selfv(n)
        frac = sv / whole if whole else 0
        grp = "DbxaPlanHot" if frac >= 0.5 else "DbxaPlanWarm" if frac >= 0.15 else "DbxaPlanCool"
        bits = []
        warn = []
        if analyze:
            ar = float(n.get("Actual Rows") or 0) * float(n.get("Actual Loops") or 1)
            er = float(n.get("Plan Rows") or 0) * float(n.get("Actual Loops") or 1)
            bits.append(f"rows {fmt_num(int(ar))}")
            if er and (ar / er > 10 or (ar and er / ar > 10)) and max(ar, er) >= 1000:
                warn.append(f"est {fmt_num(int(er))} ×{max(ar / er, er / max(ar, 1)):.0f} off")
            else:
                bits.append(f"est {fmt_num(int(er))}")
            if int(n.get("Actual Loops") or 1) > 1:
                bits.append(f"loops {n.get('Actual Loops')}")
            bits.append(f"self {fmt_ms(sv)}")
            if n.get("Shared Hit Blocks") or n.get("Shared Read Blocks"):
                bits.append(f"buf hit {n.get('Shared Hit Blocks', 0)} read {n.get('Shared Read Blocks', 0)}")
        else:
            bits.append(f"rows≈{fmt_num(int(n.get('Plan Rows') or 0))} cost {n.get('Total Cost')}")
        rows_seen = float(n.get("Actual Rows") or n.get("Plan Rows") or 0) * float(n.get("Actual Loops") or 1) + \
            float(n.get("Rows Removed by Filter") or 0) * float(n.get("Actual Loops") or 1)
        if n.get("Node Type") == "Seq Scan" and rows_seen >= 10000:
            warn.append("seq scan")
        if "external" in str(n.get("Sort Method") or "") or str(n.get("Sort Space Type")) == "Disk":
            warn.append("sort on disk")
        if int(n.get("Hash Batches") or 1) > 1:
            warn.append(f"hash {n.get('Hash Batches')} batches")
        o.add(("  " + prefix + conn, "DbxaRule"), (name, "DbxaPlanOp"), ("  " + " · ".join(bits), "DbxaMeta"),
              ("  " + bar(frac, 12) if frac > 0.001 else "", grp),
              (("  ⚠ " + ", ".join(warn)) if warn else "", "DbxaWarn"))
        cont = prefix + ("" if top else ("   " if last else "│  "))
        for key in ("Index Cond", "Filter", "Hash Cond", "Join Filter", "Merge Cond", "Recheck Cond", "Sort Key",
                    "Group Key", "Sort Method"):
            if n.get(key):
                val = n[key] if isinstance(n[key], str) else ", ".join(map(str, n[key]))
                extra = ""
                if key == "Filter" and n.get("Rows Removed by Filter"):
                    extra = f"  (removed {fmt_num(int(float(n['Rows Removed by Filter']) * float(n.get('Actual Loops') or 1)))})"
                o.add(("  " + cont + "   ", "DbxaRule"), (f"{key.lower()}: ", "DbxaDim"), (clipw(val, 160), "DbxaQuery"),
                      (extra, "DbxaDim"))
        kids = n.get("Plans") or []
        for i, k in enumerate(kids):
            walk(k, cont, i == len(kids) - 1, False)

    walk(root, "", True, True)


def mongo_plan(o: Out, res: dict):
    es = res.get("stats") or {}
    root = es.get("executionStages") if res.get("analyze") and es.get("executionStages") else res.get("plan") or {}
    if es:
        o.add(("  ⏱ ", "DbxaPlanHot"), (f"{es.get('executionTimeMillis')} ms · returned {es.get('nReturned')} · "
                                       f"docs examined {es.get('totalDocsExamined')} · keys examined "
                                       f"{es.get('totalKeysExamined')}", "DbxaMeta"),
              (f" · {res.get('rejected')} plans rejected" if res.get("rejected") else "", "DbxaDim"))

    def walk(n, prefix, last, top):
        st = n.get("stage", "?")
        conn = "" if top else ("└─ " if last else "├─ ")
        bits = []
        if n.get("indexName"):
            bits.append(f"index {n['indexName']}")
        if n.get("keyPattern"):
            bits.append(json.dumps(n["keyPattern"]))
        for k, lab in (("nReturned", "returned"), ("docsExamined", "docs"), ("keysExamined", "keys"),
                       ("executionTimeMillisEstimate", "ms")):
            if n.get(k) is not None:
                bits.append(f"{lab} {n[k]}")
        if n.get("filter"):
            bits.append("filter " + clipw(json.dumps(n["filter"]), 80))
        warn = "  ⚠ collection scan" if st == "COLLSCAN" else ""
        o.add(("  " + prefix + conn, "DbxaRule"), (st, "DbxaPlanOp" if st != "COLLSCAN" else "DbxaWarn"),
              ("  " + " · ".join(bits), "DbxaMeta"), (warn, "DbxaWarn"))
        kids = ([n["inputStage"]] if n.get("inputStage") else []) + list(n.get("inputStages") or [])
        cont = prefix + ("" if top else ("   " if last else "│  "))
        for i, k in enumerate(kids):
            walk(k, cont, i == len(kids) - 1, False)

    walk(root, "", True, True)


def mg_plan(o: Out, res: dict):
    ops = res.get("plan") or []
    o.add(("  ⏱ ", "DbxaPlanHot"), (f"PROFILE · {fmt_ms(res.get('ms'))}", "DbxaMeta"))
    w = max([dw(str(x.get("op"))) for x in ops] + [8])
    for x in ops:
        try:
            rel = float(str(x.get("rel")).strip().rstrip("%").strip() or 0)
        except ValueError:
            rel = 0.0
        grp = "DbxaPlanHot" if rel >= 50 else "DbxaPlanWarm" if rel >= 15 else "DbxaPlanCool"
        op = str(x.get("op"))
        warn = "  ⚠ scans every node" if re.search(r"ScanAll \(", op) and "ByLabel" not in op else ""
        o.add(("  ", None), (op + " " * (w - dw(op)), "DbxaPlanOp"), (f"  hits {x.get('hits')}", "DbxaMeta"),
              (f"  {rel:5.1f}%  {str(x.get('abs')).strip()}", "DbxaMeta"), ("  " + bar(rel / 100.0, 12), grp),
              (warn, "DbxaWarn"))


def sqlite_plan(o: Out, res: dict):
    rows = res.get("plan") or []
    kids: Dict[int, list] = {}
    for r in rows:
        kids.setdefault(int(r.get("parent") or 0), []).append(r)
    if res.get("exec_ms") is not None:
        o.add(("  ⏱ ", "DbxaPlanHot"), (f"ran in {fmt_ms(res['exec_ms'])} · {res.get('rows')} rows", "DbxaMeta"))

    def walk(pid, prefix):
        ch = kids.get(pid, [])
        for i, r in enumerate(ch):
            last = i == len(ch) - 1
            d = str(r.get("detail"))
            scan = d.startswith("SCAN") and "COVERING INDEX" not in d
            o.add(("  " + prefix + ("└─ " if last else "├─ "), "DbxaRule"),
                  (d, "DbxaWarn" if scan else "DbxaPlanOp"), ("  ⚠ full scan" if scan else "", "DbxaWarn"))
            walk(int(r.get("id")), prefix + ("   " if last else "│  "))

    walk(0, "")


def neo4j_plan(o: Out, res: dict):
    def walk(n, prefix, last, top):
        if not isinstance(n, dict):
            return
        conn = "" if top else ("└─ " if last else "├─ ")
        op = str(n.get("operatorType") or n.get("operator_type") or "?")
        bits = [f"{k} {n[k]}" for k in ("rows", "dbHits", "db_hits") if n.get(k) is not None]
        o.add(("  " + prefix + conn, "DbxaRule"), (op, "DbxaPlanOp"), ("  " + " · ".join(bits), "DbxaMeta"))
        kids = n.get("children") or []
        cont = prefix + ("" if top else ("   " if last else "│  "))
        for i, k in enumerate(kids):
            walk(k, cont, i == len(kids) - 1, False)
    walk(res.get("plan") or {}, "", True, True)


def plan(o: Out, res: dict):
    eng = res.get("engine")
    if eng == "postgres":
        pg_plan(o, res)
    elif eng == "mongodb":
        mongo_plan(o, res)
    elif eng == "memgraph":
        mg_plan(o, res)
    elif eng == "sqlite":
        sqlite_plan(o, res)
    elif eng == "neo4j":
        neo4j_plan(o, res)
    else:
        for ln in str(res.get("text") or "").split("\n"):
            scan = re.search(r"ScanAll \(|Seq Scan|SEQ_SCAN|ReadFromMergeTree.*Granules: \d+/\d+", ln)
            o.add(("  ", None), (ln, "DbxaWarn" if scan and "ScanAll (" in ln else "DbxaPlanOp"))


# ---------------------------------------------------------------- bench
def bench(o: Out, res: dict):
    runs = res.get("runs") or []
    o.add(("  ⏱ ", "DbxaPlanHot"), (f"{res.get('n')} runs", "DbxaMeta"), ("  p50 ", "DbxaDim"),
          (fmt_ms(res.get("p50")), "DbxaHeat5"), ("  p95 ", "DbxaDim"), (fmt_ms(res.get("p95")), "DbxaHeat4"),
          (f"  min {fmt_ms(res.get('min'))} · max {fmt_ms(res.get('max'))} · mean {fmt_ms(res.get('mean'))}",
           "DbxaMeta"), (f"   {res.get('label')}" if res.get("label") else "", "DbxaKind"))
    if runs:
        o.add(("  runs ", "DbxaDim"), (spark(runs[:120]), "DbxaBar"),
              (f"  {fmt_ms(min(runs))} … {fmt_ms(max(runs))}", "DbxaDim"))
    cmp_ = res.get("compare") or {}
    if cmp_.get("p50"):
        a, b = float(cmp_["p50"]), float(res.get("p50") or 0)
        if b > 0 and a > 0:
            faster = a / b
            word = f"{faster:.1f}× faster" if faster >= 1.05 else (f"{1 / faster:.1f}× slower" if faster <= 0.95
                                                                   else "about the same")
            o.add(("  vs ", "DbxaDim"), (f"r{cmp_.get('r')} {cmp_.get('label') or 'before'}", "DbxaRid"),
                  (f": p50 {fmt_ms(a)} → {fmt_ms(b)}  ", "DbxaMeta"),
                  (word, "DbxaOk" if faster >= 1.05 else "DbxaErr" if faster <= 0.95 else "DbxaMeta"))
            o.add(("  before ", "DbxaDim"), (bar(1.0, 24), "DbxaPlanWarm"), (f" {fmt_ms(a)}", "DbxaMeta"))
            o.add(("  after  ", "DbxaDim"), (bar(min(1.0, b / a), 24) or "▏", "DbxaOk"), (f" {fmt_ms(b)}", "DbxaMeta"))


# ---------------------------------------------------------------- the whole block
def default_view(res: dict) -> str:
    if res.get("kind") == "docs":
        return "table" if flat_docs(res.get("rows") or []) else "doc"
    if res.get("kind") == "rows":
        cols = res.get("columns") or []
        if len(res.get("rows") or []) == 1 and len(cols) > 6:
            return "record"
    return "table"


def render(res: dict) -> dict:
    """{"lines", "hls", "mark"}: one result as a block of the DATA pane."""
    o = Out()
    header(o, res)
    kind = res.get("kind")
    view = res.get("view") or default_view(res)
    shown = int(res.get("shown") or (LOG_LINES if kind == "logs" else TABLE_ROWS))
    body, nrows = -1, 0
    rows = res.get("rows") or []
    if kind == "rows":
        cols = res.get("columns") or []
        if not rows:
            o.add(("  (no rows)", "DbxaDim"))
        elif view == "record":
            record(o, cols, rows, min(shown, 30) if shown == TABLE_ROWS else shown)
        else:
            body, nrows = table(o, cols, rows, shown)
    elif kind == "docs":
        if not rows:
            o.add(("  (no documents)", "DbxaDim"))
        elif view == "table":
            cols = res.get("columns") or [{"name": k, "type": "any"} for k in rows[0]]
            body, nrows = table(o, cols, [[d.get(c["name"]) for c in cols] for d in rows], shown)
        else:
            for i, d in enumerate(rows[: min(shown, 20) if shown == TABLE_ROWS else shown]):
                o.add((f"── doc {i + 1} ", "DbxaRule"), ("─" * 30, "DbxaRule"))
                json_lines(o, d)
    elif kind == "plan":
        plan(o, res)
    elif kind == "bench":
        bench(o, res)
    elif kind == "error":
        for ln in str(res.get("error") or "").split("\n")[:12]:
            o.add(("  ✘ ", "DbxaErr"), (ln, "DbxaErr"))
    elif kind == "logs":
        logs(o, res, shown)
    else:
        tl = str(res.get("text") or "").split("\n")
        for ln in tl[:200]:
            o.add(("  ", None), (ln, None))
        if len(tl) > 200:
            o.add((f"  … {len(tl) - 200} more lines", "DbxaDim"))
    if kind in ("rows", "docs") and rows:
        n_view = nrows if body >= 0 else min(len(rows), shown if not (view in ("record", "doc") and
                                                                       shown == TABLE_ROWS) else
                                             (30 if view == "record" else 20))
        more = len(rows) - n_view
        if more > 0 or res.get("truncated"):
            o.add(("  … ", "DbxaDim"), (f"{more} more here" if more > 0 else "", "DbxaMeta"),
                  ((" · " if more > 0 else "") + ("more in the database (kept the first "
                                                   f"{len(rows)})" if res.get("truncated") else ""), "DbxaDim"))
    if res.get("note"):
        o.add(("  ⓘ ", "DbxaDim"), (str(res["note"]), "DbxaDim"))
    x = res.get("export") or {}
    if x:
        export_line(o, x)
    for ins in res.get("insights") or []:
        o.add(("  ✎ ", "DbxaInsight"), (str(ins.get("text") if isinstance(ins, dict) else ins), "DbxaInsight"))
    o.add("")
    mark = {"r": res.get("id"), "kind": kind, "view": view, "body": body, "nrows": nrows, "lines": len(o.lines),
            "query": res.get("query") or "", "conn": res.get("conn") or "", "ms": res.get("ms"),
            "rows": len(rows) if kind in ("rows", "docs") else None, "what": res.get("what") or kind,
            "label": res.get("label") or "", "cols": o.cols if body >= 0 else None,
            "shown": shown, "total": len(rows), "export": x.get("state") or None,
            "file": x.get("path") if x.get("state") == "done" else None}
    return {"lines": o.lines, "hls": o.hls, "mark": mark}


def render_many(results: List[dict]) -> dict:
    lines, hls, marks = [], [], []
    for res in results:
        b = render(res)
        top = len(lines)
        lines += b["lines"]
        hls += [[h[0] + top] + h[1:] for h in b["hls"]]
        marks.append(dict(b["mark"], top=top))
    return {"lines": lines, "hls": hls, "marks": marks}


# ---------------------------------------------------------------- for the LLM
def short(v, n: int = 60) -> str:
    t, _ = cell(v, "any")
    if isinstance(v, dict) and not v.get("_t") and not any(k.startswith("$") for k in v):
        t = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return clipw(t, n).replace("\t", " ")


def llm_text(res: dict, limit: int = 1600, rows_max: int = 15) -> str:
    kind = res.get("kind")
    head = f"r{res.get('id')}"
    out: List[str] = []
    if kind in ("rows", "docs"):
        rows = res.get("rows") or []
        n = len(rows)
        head += f" · {n}{'+' if res.get('truncated') else ''} {'docs' if kind == 'docs' else 'rows'}" + \
            (f" (first {min(n, rows_max)})" if n > rows_max else "") + f" · {fmt_ms(res.get('ms'))}"
        out.append(head)
        if kind == "docs":
            for d in rows[:min(rows_max, 8)]:
                out.append(clipw(json.dumps(d, ensure_ascii=False, separators=(",", ":"), default=str), 240))
        else:
            cols = res.get("columns") or []
            out.append("\t".join(c["name"] for c in cols))
            for r in rows[:rows_max]:
                out.append("\t".join(short(r[i] if i < len(r) else None, 48) for i in range(len(cols))))
    elif kind == "plan":
        out.append(head + f" · plan ({res.get('engine')})")
        o = Out()
        plan(o, res)
        out += [re.sub(r"[█▉▊▋▌▍▎▏]+", "", ln).rstrip() for ln in o.lines[:30]]
    elif kind == "bench":
        out.append(f"{head} · bench n={res.get('n')} p50 {fmt_ms(res.get('p50'))} p95 {fmt_ms(res.get('p95'))} "
                   f"min {fmt_ms(res.get('min'))} max {fmt_ms(res.get('max'))}" +
                   (f" · label {res.get('label')}" if res.get("label") else ""))
        c = res.get("compare") or {}
        if c.get("p50") and res.get("p50"):
            out.append(f"vs r{c.get('r')} ({c.get('label')}): p50 {fmt_ms(c['p50'])} → {fmt_ms(res['p50'])} "
                       f"({float(c['p50']) / max(float(res['p50']), 1e-6):.1f}× faster)")
    elif kind == "error":
        out.append(f"{head} · ERROR: {res.get('error')}")
    elif kind == "logs":
        lines = res.get("lines") or []
        lv = [log_level(ln) for ln in lines]
        out.append(f"{head} · logs of {res.get('target')} · {len(lines)} lines · {lv.count('err')} errors · "
                   f"{lv.count('warn')} warnings" + (f" · grep {res.get('grep')}" if res.get("grep") else ""))
        bad = [ln for ln, x in zip(lines, lv) if x in ("err", "warn")][-12:]
        if bad:
            out.append("errors and warnings (latest):")
            out += [clipw(ln, 220) for ln in bad]
        out.append("last lines:")
        out += [clipw(ln, 220) for ln in lines[-10:]]
    else:
        out.append(f"{head} · {clipw(str(res.get('text') or ''), limit - 40)}")
    if res.get("note"):
        out.append(f"note: {res['note']}")
    x = res.get("export") or {}
    xl = []     # the export right under the head: a long output's last lines must not cut it off
    if x.get("state") == "running":
        xl.append(f"the whole result is being written to {x.get('path')} ({x.get('format')})")
    elif x.get("state") == "done":
        xl.append(f"exported: {x.get('rows')} {export_unit(x.get('format'))} {x.get('format')} "
                  f"{human_bytes(x.get('bytes'))} → {x.get('path')}"
                  + ("" if x.get("complete") else f" (partial: {x.get('note')})"))
    elif x:
        xl.append(f"export {x.get('state')}: {x.get('error') or x.get('note') or ''}")
    out[1:1] = xl
    for ins in (res.get("insights") or [])[:5]:
        out.append("insight: " + str(ins.get("text") if isinstance(ins, dict) else ins))
    text = "\n".join(out)
    return text if len(text) <= limit else text[: limit - 12] + "\n…(cut)"
