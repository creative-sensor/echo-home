#!/usr/bin/env python
"""
kuka's DATA pane: a stored result (kuka_k8s's result dict + id, conn, query, ts, view, shown) rendered as lines with
highlight spans (byte columns, for nvim extmarks). Rendering is a pure function of the stored result, so a context's
results come back exactly as they were when you return to it (view and shown rows are part of the result).

  rows   a table (kubectl's tables, stats, helm lists): header names tinted by type, numbers right-aligned on a heat
         ramp (cool → hot per column), sizes in kB/MB, times in UTC, null as ∅, booleans ✔ ✘; STATUS / READY /
         phase / problem cells coloured by what they say (Running, Bound ✔ green · CrashLoopBackOff, Error,
         ImagePullBackOff, OOMKilled red · Pending, ContainerCreating, Terminating yellow; 1/2 ready yellow, 0/1 red);
         a bar column for the main measure ▕████▍ · view "record": one row at a time, column : value
  docs   Kubernetes objects (-o json): JSON with coloured keys and values (view "doc"), a table when flat
  text   lines, coloured by "fmt": yaml (keys, values by type, --- between documents) · diff (+ green, - red, @@ dim:
         a server dry run against the live object) · describe (headers, Warning events, statuses) · the rest plain;
         the first LOG_LINES at first, + shows more
  bench  p50 / p95 / min / max, a sparkline of the runs, before → after when there is a "before"
  logs   kubectl logs: [pod/x/c] prefix (--prefix), UTC time, then the line coloured by its level (error / warning /
         info / debug; klog E/W/I, JSON "level"); the last LOG_LINES at first, + shows earlier ones
  error  ✘ lines
  export a big result's whole is written to a file: ⇩ its state under the rows (writing → / rows · size → the path)
llm_text(result) is the compact form the LLM reads (TSV rows, the text's first lines, a log's errors and last lines).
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
                   r"STATEMENT|panic|fatal|error|warning|warn|debug)\b|\"(?:s|level|severity|lvl)\":\s*\"([A-Za-z]+)\"|"
                   r"\blevel=([a-z]+)\b|^(?:\S+\s)?([EWIF])\d{4} \d\d:\d\d|\s([#*])\s")
LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z?\s")
LOG_PREFIX = re.compile(r"^(\[[^\]]+\]) ")      # kubectl logs --prefix: [pod/web-1/nginx]


def log_level(line: str) -> str:
    """'err' · 'warn' · 'info' · 'debug' for a log line (klog E/W/I, JSON level, level=, plain words)."""
    m = LEVEL.search(line)
    if not m:
        return "info"
    w = (m.group(1) or m.group(2) or m.group(3) or m.group(4) or m.group(5) or "").upper()
    if w in ("PANIC", "FATAL", "CRITICAL", "CRIT", "ERROR", "ERR", "F", "E"):
        return "err"
    if w in ("WARNING", "WARN", "W", "#"):
        return "warn"
    if w in ("DEBUG", "D", "TRACE"):
        return "debug"
    return "info"


LOG_HL = {"err": "KukaLogErr", "warn": "KukaLogWarn", "debug": "KukaDim", "info": None}


def logs(o: "Out", res: dict, shown: int):
    lines = res.get("lines") or []
    levels = [log_level(ln) for ln in lines]
    ne, nw = levels.count("err"), levels.count("warn")
    o.add(("  ▤ ", "KukaDim"), (f"{res.get('target') or ''}", "KukaConnName"),
          (f" · {len(lines)} lines", "KukaMeta"), (f" · {ne} errors" if ne else "", "KukaLogErr"),
          (f" · {nw} warnings" if nw else "", "KukaLogWarn"),
          (f" · grep {res.get('grep')}" if res.get("grep") else "", "KukaDim"))
    start = max(0, len(lines) - shown)
    if start:
        o.add((f"  ⋯ {start} earlier lines (+ shows more)", "KukaDim"))
    for ln, lv in zip(lines[start:], levels[start:]):
        px = LOG_PREFIX.match(ln)
        pre = (px.group(1) + " ", "KukaKind") if px else ("", None)
        body = ln[px.end():] if px else ln
        m = LOG_TS.match(body)
        if m:
            o.add(("  ", None), pre, (m.group(1)[11:19], "KukaLogTime"), (" ", None),
                  (clipw(body[m.end():], 400), LOG_HL[lv]))
        else:
            o.add(("  ", None), pre, (clipw(body, 400), LOG_HL[lv]))
    if not lines:
        o.add(("  (no lines)", "KukaDim"))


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
        o.add(("  ⇩ ", "KukaExport"), ("writing the whole result → ", "KukaExport"), (path, "KukaFile"))
    elif st == "done":
        bits = [f"{fmt_num(x.get('rows'))} {export_unit(x.get('format'))}", str(x.get("format") or ""),
                human_bytes(x.get("bytes")),
                fmt_ms(x.get("ms"))]
        o.add(("  ⇩ ", "KukaExport"), (" · ".join(b for b in bits if b) + " → ", "KukaExport"), (path, "KukaFile"),
              ("" if x.get("complete") else f"  ⚠ partial: {x.get('note') or '?'}", "KukaWarn"))
    elif st in ("failed", "interrupted"):
        o.add(("  ⇩ ", "KukaErr"), (f"export {st}: {x.get('error') or '?'}", "KukaErr"))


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


STATUS_COL = re.compile(r"^(status|problem|phase|state|rollout|reason|last_reason|ready|health|condition|"
                        r"progressing|available_cond|type)$", re.I)
OK_STATUS = {"running", "completed", "succeeded", "bound", "active", "ready", "true", "deployed", "available",
             "complete", "healthy", "ok", "normal", "newreplicasetavailable", "minimumreplicasavailable"}
BAD_STATUS = re.compile(r"(crashloop|backoff|err|fail|oomkilled|evicted|notready|not ready|lost|unknown|"
                        r"invalid|deadline|unhealthy|false|warning|down|denied|forbidden|killing|^init:)", re.I)
WARN_STATUS = re.compile(r"(pending|creating|terminating|initializing|restart|in progress|released|suspended|"
                         r"progress|waiting|pending-|cordoned|schedulingdisabled|unschedulable|uninstalling)", re.I)


def status_group(s: str) -> Optional[str]:
    """A Kubernetes status word's colour: well (Running, Bound …) · bad (CrashLoopBackOff, Error …) · warn."""
    t = str(s or "").strip()
    if not t or len(t) > 60:
        return None
    if t.lower() in OK_STATUS:
        return "KukaUp"
    if BAD_STATUS.search(t):
        return "KukaDown"
    if WARN_STATUS.search(t):
        return "KukaWarn"
    return None


def ready_group(s: str) -> Optional[str]:
    m = re.fullmatch(r"(\d+)/(\d+)", str(s or "").strip())
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return "KukaUp" if a == b and b > 0 else "KukaDown" if a == 0 and b > 0 else "KukaWarn"


def cell(v, typ: str, col: str = "") -> Tuple[str, Optional[str]]:
    """(text, group) of one value in a table cell."""
    if v is None:
        return "∅", "KukaNull"
    if isinstance(v, str) and col and STATUS_COL.search(col):
        g = ready_group(v) if col.lower() == "ready" else status_group(v)
        if g:
            return v.replace("\n", "⏎").replace("\t", " "), g
    if isinstance(v, str) and col and col.upper() in ("READY", "UP-TO-DATE", "AVAILABLE") and ready_group(v):
        return v, ready_group(v)
    if isinstance(v, bool):
        return ("✔", "KukaVTrue") if v else ("✘", "KukaVFalse")
    if isinstance(v, (int, float)):
        if BYTES_COL.search(col) and isinstance(v, (int, float)) and not ID_COL.search(col):
            return human_bytes(v), "KukaVNum"
        return fmt_num(v), "KukaVNum"
    if isinstance(v, dict):
        t = v.get("_t")
        if t == "node":
            labels = ":".join(v.get("labels") or [])
            props = v.get("props") or {}
            name = next((props[k] for k in ("name", "title", "gid", "mid", "id", "key") if k in props), None)
            return f"(:{labels}" + (f" {clipw(str(name), 24)}" if name is not None else "") + ")", "KukaLabel"
        if t == "rel":
            return f"[:{v.get('type')}]", "KukaRel"
        if t == "path":
            parts = []
            nodes, rels = v.get("nodes") or [], v.get("rels") or []
            for i, n in enumerate(nodes):
                parts.append("(:" + ":".join(n.get("labels") or []) + ")")
                if i < len(rels):
                    parts.append(f"-[:{rels[i].get('type')}]-")
            return "".join(parts), "KukaLabel"
        if "$oid" in v and len(v) == 1:
            return f"…{str(v['$oid'])[-8:]}", "KukaVId"
        if "$date" in v and len(v) == 1:
            d = v["$date"]
            return (time_short(d) if isinstance(d, str) else str(d)), "KukaVTime"
        if "$numberDecimal" in v and len(v) == 1:
            return str(v["$numberDecimal"]), "KukaVNum"
        return json.dumps(v, ensure_ascii=False, separators=(", ", ": ")), "KukaVJson"
    if isinstance(v, list):
        return json.dumps(v, ensure_ascii=False, separators=(", ", ": ")), "KukaVJson"
    s = str(v)
    if typ == "time" or re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", s):
        return time_short(s), "KukaVTime"
    if typ == "uuid":
        return s, "KukaVId"
    return s.replace("\n", "⏎").replace("\t", " "), None


def type_group(typ: str) -> str:
    return {"int": "KukaTNum", "num": "KukaTNum", "time": "KukaTTime", "bool": "KukaTBool", "json": "KukaTJson",
            "list": "KukaTJson", "node": "KukaLabel", "rel": "KukaRel", "path": "KukaLabel", "uuid": "KukaTId",
            "bytes": "KukaTJson"}.get(typ, "KukaTText")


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
    o.add(("╭─ ", "KukaBoxEdge"), (bits[0], "KukaRid"), (" · ", "KukaDim"), (bits[1], "KukaConnName"),
          (" · ", "KukaDim"), (what, "KukaKind"), (f" · {stamp(res.get('ts'))}", "KukaWhen"),
          ((" · " + " · ".join(meta)) if meta else "", "KukaMeta"),
          ((" · " + str(res.get("by"))) if res.get("by") else "", "KukaWhen"))
    q = str(res.get("query") or "").strip()
    if q:
        ql = q.split("\n")
        for ln in ql[:6]:
            o.add(("│ ", "KukaBoxEdge"), (clipw(ln, 220), "KukaQuery"))
        if len(ql) > 6:
            o.add(("│ ", "KukaBoxEdge"), (f"… +{len(ql) - 6} lines", "KukaDim"))
    o.add(("╰─", "KukaBoxEdge"))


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
            lim = TEXT_W if g in (None, "KukaVJson", "KukaLabel") else 32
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
        parts.append((" │ " if i < len(names) - 1 else "", "KukaRule"))
    if m is not None:
        parts.append(("  ▕ " + names[m], "KukaBarHead"))
    o.add(*parts)
    o.cols, x = [], 1  # each column's display span [start, end) in a line: the DATA pane finds the cell under the cursor
    for w in widths:
        o.cols.append([x, x + w])
        x += w + 3
    rule = "─" + "─┼─".join("─" * w for w in widths) + "─"
    o.add((rule + ("─┼" + "─" * (BAR_W + 1) if m is not None else ""), "KukaRule"))
    first = len(o.lines)
    for ri, row in enumerate(texts):
        parts = [(" ", None)]
        for i, (t, g) in enumerate(row):
            pad = widths[i] - dw(t)
            grp = g
            if i in heat and g == "KukaVNum":
                lo, hi, fixed = heat[i]
                v = rows[ri][i]
                frac = (float(v) - lo) / (hi - lo) if hi > lo else 0.5
                grp = f"KukaHeat{1 + min(4, max(0, int(frac * 4.999)))}"
            elif g == "KukaVNum" and ID_COL.search(names[i]):
                grp = "KukaVId"
            parts.append(((" " * pad + t) if numeric[i] else (t + " " * pad), grp))
            parts.append((" │ " if i < len(row) - 1 else "", "KukaRule"))
        if m is not None:
            v = rows[ri][m] if m < len(rows[ri]) else None
            b = bar(float(v) / mmax) if isinstance(v, (int, float)) and not isinstance(v, bool) and mmax > 0 else ""
            parts.append(("  ▕", "KukaRule"))
            parts.append((b, "KukaBar"))
        o.add(*parts)
    return first, len(texts)


def record(o: Out, cols: List[dict], rows: List[list], shown: int):
    names = [c["name"] for c in cols]
    w = min(28, max([dw(n) for n in names] + [4]))
    for ri, r in enumerate(rows[:shown]):
        o.add((f"── row {ri + 1} ", "KukaRule"), ("─" * 30, "KukaRule"))
        for i, n in enumerate(names):
            v = r[i] if i < len(r) else None
            t, g = cell(v, cols[i].get("type") or "any", n)
            if isinstance(v, (dict, list)) and not (isinstance(v, dict) and v.get("_t")):
                t = json.dumps(v, ensure_ascii=False, separators=(", ", ": "))
            o.add(("  " + clipw(n, w) + " " * (w - dw(clipw(n, w))), type_group(cols[i].get("type") or "any")),
                  (" : ", "KukaRule"), (clipw(t, 400), g))


# ---------------------------------------------------------------- documents
def json_lines(o: Out, v, indent: int = 2, key: Optional[str] = None, depth: int = 0, last: bool = True):
    pad = " " * (indent + depth * 2)
    comma = "" if last else ","
    kpart = [(json.dumps(key, ensure_ascii=False), "KukaKey"), (": ", "KukaPunct")] if key is not None else []
    if isinstance(v, dict) and not (len(v) == 1 and next(iter(v)) in ("$oid", "$date", "$numberDecimal", "$numberLong")):
        if not v:
            o.add(pad, *kpart, ("{}" + comma, "KukaPunct"))
            return
        o.add(pad, *kpart, ("{", "KukaPunct"))
        items = list(v.items())
        for i, (k, x) in enumerate(items[:60]):
            json_lines(o, x, indent, k, depth + 1, i == len(items) - 1 and len(items) <= 60)
        if len(items) > 60:
            o.add(" " * (indent + (depth + 1) * 2), (f"… {len(items) - 60} more keys", "KukaDim"))
        o.add(pad, ("}" + comma, "KukaPunct"))
        return
    if isinstance(v, list):
        if not v:
            o.add(pad, *kpart, ("[]" + comma, "KukaPunct"))
            return
        if all(not isinstance(x, (dict, list)) for x in v) and len(json.dumps(v, ensure_ascii=False)) < 100:
            o.add(pad, *kpart, ("[", "KukaPunct"), *sum([[scalar(x), (", " if j < len(v) - 1 else "", "KukaPunct")]
                                                        for j, x in enumerate(v)], []), ("]" + comma, "KukaPunct"))
            return
        o.add(pad, *kpart, ("[", "KukaPunct"))
        for i, x in enumerate(v[:20]):
            json_lines(o, x, indent, None, depth + 1, i == len(v) - 1 and len(v) <= 20)
        if len(v) > 20:
            o.add(" " * (indent + (depth + 1) * 2), (f"… {len(v) - 20} more items", "KukaDim"))
        o.add(pad, ("]" + comma, "KukaPunct"))
        return
    o.add(pad, *kpart, scalar(v), (comma, "KukaPunct"))


def scalar(v) -> Tuple[str, str]:
    if v is None:
        return "null", "KukaNull"
    if isinstance(v, bool):
        return ("true", "KukaVTrue") if v else ("false", "KukaVFalse")
    if isinstance(v, (int, float)):
        return fmt_num(v), "KukaVNum"
    if isinstance(v, dict):
        t, g = cell(v, "any")
        return t, g or "KukaVJson"
    s = str(v)
    if re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", s):
        return json.dumps(time_short(s), ensure_ascii=False), "KukaVTime"
    return clipw(json.dumps(s, ensure_ascii=False), 300), "KukaStr"


def flat_docs(docs: List[dict]) -> bool:
    keys = set()
    for d in docs[:50]:
        for k, v in d.items():
            keys.add(k)
            if isinstance(v, dict) and not (len(v) == 1 and next(iter(v)).startswith("$")) or \
                    isinstance(v, list) and len(v) > 4:
                return False
    return len(keys) <= 10


# ---------------------------------------------------------------- kubernetes text: yaml, diff, describe
YAML_KEY = re.compile(r"^(\s*)(- )?([\w.\-/\"']+)(:)(\s+|$)(.*)$")
DESC_KEY = re.compile(r"^(\s*)([A-Z][\w\- ./()]*?):(\s+|$)(.*)$")


def yaml_value(v: str) -> Optional[str]:
    t = v.strip()
    if not t:
        return None
    if t == "'***'" or t == "***" or t == "(…)":
        return "KukaDim"
    if re.fullmatch(r"-?\d+(\.\d+)?", t) or t in ("true", "false", "null", "~"):
        return "KukaVNum" if t[0].isdigit() or t[0] == "-" else ("KukaVTrue" if t == "true" else
                                                                   "KukaVFalse" if t == "false" else "KukaNull")
    if re.match(r"^'?\d{4}-\d\d-\d\dT\d\d:\d\d", t):
        return "KukaVTime"
    return "KukaStr"


def text_line(o: "Out", ln: str, fmt: str):
    """One line of a text result in the colours of its kind (yaml keys, diff +/-, describe headers, events)."""
    ln = clipw(ln, 400)
    if fmt == "diff":
        if ln.startswith(("+++", "---")):
            return o.add(("  ", None), (ln, "KukaLabel"))
        if ln.startswith("@@"):
            return o.add(("  ", None), (ln, "KukaDim"))
        if ln.startswith("+"):
            return o.add(("  ", None), (ln, "KukaOk"))
        if ln.startswith("-"):
            return o.add(("  ", None), (ln, "KukaErr"))
        if ln.startswith("diff "):
            return o.add(("  ", None), (ln, "KukaKind"))
        return o.add(("  ", None), (ln, None))
    if fmt == "yaml":
        if ln.strip() == "---":
            return o.add(("  ", None), (ln, "KukaRule"))
        if ln.lstrip().startswith("#"):
            return o.add(("  ", None), (ln, "KukaDim"))
        m = YAML_KEY.match(ln)
        if m:
            return o.add(("  ", None), (m.group(1), None), (m.group(2) or "", "KukaPunct"), (m.group(3), "KukaKey"),
                         (m.group(4), "KukaPunct"), (m.group(5), None), (m.group(6), yaml_value(m.group(6))))
        if ln.lstrip().startswith("- "):
            i = len(ln) - len(ln.lstrip())
            return o.add(("  ", None), (ln[:i], None), ("- ", "KukaPunct"), (ln[i + 2:], yaml_value(ln[i + 2:])))
        return o.add(("  ", None), (ln, None))
    if fmt == "describe":
        if re.match(r"^\s+(Warning)\s", ln):
            return o.add(("  ", None), (ln, "KukaLogWarn"))
        if re.match(r"^\s+(Normal)\s", ln):
            return o.add(("  ", None), (ln, "KukaDim"))
        if re.match(r"^\s+(Type|----)\s", ln):
            return o.add(("  ", None), (ln, "KukaLabel"))
        m = DESC_KEY.match(ln)
        if m:
            val = m.group(4)
            g = status_group(val.strip()) or (None if val.strip() not in ("<none>", "<unset>") else "KukaNull")
            return o.add(("  ", None), (m.group(1), None),
                         (m.group(2) + ":", "KukaSection" if not m.group(1) and not val else
                          "KukaKey" if not m.group(1) else "KukaLabel"), (m.group(3), None), (val, g))
        return o.add(("  ", None), (ln, None))
    return o.add(("  ", None), (ln, status_group(ln.strip()) if len(ln) < 40 else None))


def text_block(o: "Out", res: dict, shown: int):
    tl = str(res.get("text") or "").split("\n")
    fmt = str(res.get("fmt") or "")
    for ln in tl[:shown]:
        text_line(o, ln, fmt)
    if len(tl) > shown:
        o.add((f"  … {len(tl) - shown} more lines (+ shows more)", "KukaDim"))



# ---------------------------------------------------------------- bench
def bench(o: Out, res: dict):
    runs = res.get("runs") or []
    o.add(("  ⏱ ", "KukaPlanHot"), (f"{res.get('n')} runs", "KukaMeta"), ("  p50 ", "KukaDim"),
          (fmt_ms(res.get("p50")), "KukaHeat5"), ("  p95 ", "KukaDim"), (fmt_ms(res.get("p95")), "KukaHeat4"),
          (f"  min {fmt_ms(res.get('min'))} · max {fmt_ms(res.get('max'))} · mean {fmt_ms(res.get('mean'))}",
           "KukaMeta"), (f"   {res.get('label')}" if res.get("label") else "", "KukaKind"))
    if runs:
        o.add(("  runs ", "KukaDim"), (spark(runs[:120]), "KukaBar"),
              (f"  {fmt_ms(min(runs))} … {fmt_ms(max(runs))}", "KukaDim"))
    cmp_ = res.get("compare") or {}
    if cmp_.get("p50"):
        a, b = float(cmp_["p50"]), float(res.get("p50") or 0)
        if b > 0 and a > 0:
            faster = a / b
            word = f"{faster:.1f}× faster" if faster >= 1.05 else (f"{1 / faster:.1f}× slower" if faster <= 0.95
                                                                   else "about the same")
            o.add(("  vs ", "KukaDim"), (f"r{cmp_.get('r')} {cmp_.get('label') or 'before'}", "KukaRid"),
                  (f": p50 {fmt_ms(a)} → {fmt_ms(b)}  ", "KukaMeta"),
                  (word, "KukaOk" if faster >= 1.05 else "KukaErr" if faster <= 0.95 else "KukaMeta"))
            o.add(("  before ", "KukaDim"), (bar(1.0, 24), "KukaPlanWarm"), (f" {fmt_ms(a)}", "KukaMeta"))
            o.add(("  after  ", "KukaDim"), (bar(min(1.0, b / a), 24) or "▏", "KukaOk"), (f" {fmt_ms(b)}", "KukaMeta"))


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
    shown = int(res.get("shown") or (LOG_LINES if kind in ("logs", "text") else TABLE_ROWS))
    body, nrows = -1, 0
    rows = res.get("rows") or []
    if kind == "rows":
        cols = res.get("columns") or []
        if not rows:
            o.add(("  (no rows)", "KukaDim"))
        elif view == "record":
            record(o, cols, rows, min(shown, 30) if shown == TABLE_ROWS else shown)
        else:
            body, nrows = table(o, cols, rows, shown)
    elif kind == "docs":
        if not rows:
            o.add(("  (no documents)", "KukaDim"))
        elif view == "table":
            cols = res.get("columns") or [{"name": k, "type": "any"} for k in rows[0]]
            body, nrows = table(o, cols, [[d.get(c["name"]) for c in cols] for d in rows], shown)
        else:
            for i, d in enumerate(rows[: min(shown, 20) if shown == TABLE_ROWS else shown]):
                o.add((f"── doc {i + 1} ", "KukaRule"), ("─" * 30, "KukaRule"))
                json_lines(o, d)
    elif kind == "bench":
        bench(o, res)
    elif kind == "error":
        for ln in str(res.get("error") or "").split("\n")[:12]:
            o.add(("  ✘ ", "KukaErr"), (ln, "KukaErr"))
    elif kind == "logs":
        logs(o, res, shown)
    else:
        text_block(o, res, shown)
    if kind in ("rows", "docs") and rows:
        n_view = nrows if body >= 0 else min(len(rows), shown if not (view in ("record", "doc") and
                                                                       shown == TABLE_ROWS) else
                                             (30 if view == "record" else 20))
        more = len(rows) - n_view
        if more > 0 or res.get("truncated"):
            o.add(("  … ", "KukaDim"), (f"{more} more here" if more > 0 else "", "KukaMeta"),
                  ((" · " if more > 0 else "") + ("more in the cluster (kept the first "
                                                   f"{len(rows)})" if res.get("truncated") else ""), "KukaDim"))
    if res.get("note"):
        o.add(("  ⓘ ", "KukaDim"), (str(res["note"]), "KukaDim"))
    x = res.get("export") or {}
    if x:
        export_line(o, x)
    for ins in res.get("insights") or []:
        o.add(("  ✎ ", "KukaInsight"), (str(ins.get("text") if isinstance(ins, dict) else ins), "KukaInsight"))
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
        fmt = str(res.get("fmt") or "")
        body = str(res.get("text") or "")
        out.append(f"{head}" + (f" · {fmt}" if fmt else "") + (":\n" if "\n" in body.strip() else " · ") +
                   body[:max(200, limit - 60)].rstrip())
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
