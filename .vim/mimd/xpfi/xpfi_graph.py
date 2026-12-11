#!/usr/bin/env python
"""
xpfi's graph (adapted from sgtr/tron_graph.py): every write goes to journal.jsonl (numbered: the source of truth), an
in-memory mirror, and Memgraph when it is in step, so xpfi works with or without Memgraph and Memgraph can always be
replayed. Memgraph is shared with other projects: xpfi's nodes are only :Xpfi.

  (:Xpfi:XpfiContext {gid "<space>:c3", n, title, goal, conn, status, requests, results, summary, next, created, updated})
  (:Xpfi:XpfiConn    {gid "<space>:conn:shop", name, engine, version, where})            a database connection
  (:Xpfi:XpfiObject  {gid "<space>:obj:shop/table/public.orders", conn, kind, path, name, rows, size, detail})
  (:Xpfi:XpfiFact    {gid "<space>:f:<sha8 of key>" | "<space>:f12", text, kind, key, n, conn, seen, last})
                      kind: fact (the agent's note) · lesson · stat (from stats) · plan (from a plan) · schema
  (:Xpfi:XpfiQuery   {gid "<space>:q:<sha8>", fp, conn, engine, runs, avg_ms, max_ms, last_ms, last})  a query shape
  (:Xpfi:XpfiMeasure {gid "<space>:m7", label, p50, p95, min, max, n, fp, conn, ctx})        a bench
  (:Xpfi:XpfiTool    {gid "<space>:tool:<name>", name, engine, description, params, version})
  (:Xpfi:XpfiSteer   {gid "<space>:s4", text, kind})                                         the user's steering
  TAIL new→previous context · RELATED {weight, kinds, n} context→anything useful (recall, revisit)
  PINNED context→object (the user picked it) · TOUCHED {weight, n} context→object (its queries)
  FOUND context→fact · ABOUT fact→object · RAN {weight, n} context→query · USES query→object
  MEASURED context→measure · OF measure→query · MADE / USED context→tool · STEERED context→steer
  IN object→conn, context→conn · HAS object→object (table→column, table→index) · REFERS table→table (foreign key)
  (:Xpfi:XpfiExport  {gid "<space>:x12", path, format, rows, bytes, complete, conn, fp, ctx, r})  EXPORTED context→export
  (:Xpfi:XpfiIncident {gid "<space>:i3", id, title, sev, status, target, kind, conn, opened, mitigated, resolved, cause,
                      fix, lesson})  HANDLES context→incident · ON incident→object (a container) · LEARNED incident→fact
  (:Xpfi:XpfiBackup  {gid "<space>:b5", id, conn, engine, path, bytes, sha256, method, ok, verified})
                      BACKED_UP context→backup · IN backup→conn
  MAGNET {strength, since, state, why, pulled, extract} context→context: a related context pinned to this one while
                      its pull is strong (xpfi looked aside in it and brought back what helps); removed when let go
                      (a RELATED bump, kind "magnet", remembers it was one)
  SWITCHED {weight, n, how, why} context→context: (old journals) a router's jump or new context
  xpfi's journeys:
  (:Xpfi:XpfiSub      {gid "<space>:c3.2", id, n, k, item, mode, status, quota, used, extended, result, rate, retro,
                      objective, started, ended})  a sub-context: plan item k of context n once xpfi delved into it
                      PLANS context→sub · NEXT sub→sub (the order xpfi walked them) · FOUND / LEARNED sub→fact ·
                      USED / MADE sub→tool · STEERED sub→steer · NAVIGATED {weight, kinds} sub→sub (a context point of
                      another journey that guided it: navigation) · RELATED sub→sub
  (:Xpfi:XpfiEvidence {gid "<space>:c3.2:e4", path, action, bytes, lines, ok})  EVIDENCE sub→evidence
  (:Xpfi:XpfiEvent    {gid "<space>:e5", id, source, title, text, status})  DISPATCHED event→context
  (:Xpfi:XpfiTrail    {gid "<space>:trail:<name>", name, why, points})  WALKS {i} trail→sub · RECALLS {topic} trail→sub
                      (base/navigation/context-to-recall entries are trails with a topic)
  (:Xpfi:XpfiDoc      {gid "<space>:doc:<name>", name, title})  a document of base/equipment/document (MADE / USED)
  (:XpfiMeta {space, seq}): how far Memgraph has the journal
"""
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

try:
    from neo4j import GraphDatabase  # Memgraph speaks Bolt
except ImportError:
    GraphDatabase = None

DEFAULT_URI = os.environ.get("XPFI_MEMGRAPH", "bolt://127.0.0.1:7687")


# ---------------------------------------------------------------- small helpers
def utc_now(t: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def when(s) -> str:
    """2026-12-03 08:30Z"""
    if not s:
        return "?"
    s = str(s)
    return s[:10] + " " + s[11:16] + "Z" if len(s) >= 16 and s[10] == "T" else s


def clip(s, n: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def line1(s, n: int = 200) -> str:
    return clip(re.sub(r"\s+", " ", "" if s is None else str(s)).strip(), n)


def sha8(s: str) -> str:
    return hashlib.sha1(str(s).encode("utf-8", "replace")).hexdigest()[:8]


WINDOWS = os.name == "nt" or sys.platform.startswith(("cygwin", "msys"))


def replace(src: str, dst: str, wait: float = 2.0):
    """os.replace that rides out Windows locks: there a rename onto a file that another handle holds open (a reader in
    xpfi, Neovim, Defender scanning the fresh file, the indexer) fails with PermissionError (WinError 5 / 32) for a
    moment. Retried for up to `wait` s; elsewhere (or for good) the error is raised."""
    t0, pause = time.time(), 0.01
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not WINDOWS or time.time() - t0 >= wait:
                raise
            time.sleep(pause)
            pause = min(pause * 2, 0.2)


def atomic_write(path: str, text: str):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    try:
        replace(tmp, path)
    except PermissionError:
        # still locked: a handle that shares writing (Python's readers do) still lets the file be written in place;
        # never leave the temp file behind
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_yaml(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            v = yaml.safe_load(f)
        return default if v is None else v
    except Exception:
        return default


def save_yaml(path: str, obj):
    atomic_write(path, yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=110, default_flow_style=False))


def load_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, default=str))


def append_jsonl(path: str, obj: dict):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")


def read_jsonl(path: str) -> Iterable[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
    except FileNotFoundError:
        return


# ---------------------------------------------------------------- words
_WORD = re.compile(r"\w[\w\-\.]*\w|\w", re.U)
STOP = frozenset("""a an and are as at be been but by can could did do does done for from had has have he her his how
i if in into is it its me my no not of on or our she so than that the their them then there these they this to too
us was we were what when where which who why will with would you your yes ok okay please just also any some all
should must make add use new get set show tell give find""".split())


def stem(w: str) -> str:
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 4 and w.endswith(("ses", "xes", "zes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def terms(text) -> List[str]:
    out = []
    for w in _WORD.findall(("" if text is None else str(text)).lower()):
        w = w.strip(".-_")
        if len(w) < 2 or w in STOP or (w.isdigit() and len(w) < 3):
            continue
        out.append(stem(w))
        if "." in w or "_" in w:  # public.orders → also public, orders; customer_id → customer, id
            out.extend(stem(p) for p in re.split(r"[._]", w) if len(p) > 1 and p not in STOP)
    return out


class BM25:
    def __init__(self, k1: float = 1.4, b: float = 0.7):
        self.k1, self.b = k1, b
        self.docs: Dict[str, Counter] = {}
        self.lens: Dict[str, int] = {}
        self.post: Dict[str, set] = defaultdict(set)
        self.total = 0

    def add(self, key: str, text: str):
        if key in self.docs:
            self.remove(key)
        c = Counter(terms(text))
        if not c:
            return
        self.docs[key] = c
        self.lens[key] = sum(c.values())
        self.total += self.lens[key]
        for t in c:
            self.post[t].add(key)

    def remove(self, key: str):
        c = self.docs.pop(key, None)
        if c is None:
            return
        self.total -= self.lens.pop(key, 0)
        for t in c:
            self.post[t].discard(key)

    def search(self, query: str, k: int = 20, keep=None) -> List[Tuple[str, float]]:
        q = set(terms(query))
        n = len(self.docs)
        if not q or not n:
            return []
        avg = self.total / n
        scores: Dict[str, float] = defaultdict(float)
        for t in q:
            keys = self.post.get(t)
            if not keys:
                continue
            idf = math.log(1 + (n - len(keys) + 0.5) / (len(keys) + 0.5))
            for key in keys:
                if keep and not keep(key):
                    continue
                tf = self.docs[key][t]
                scores[key] += idf * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * self.lens[key] / avg))
        return sorted(scores.items(), key=lambda kv: -kv[1])[:k]


# ---------------------------------------------------------------- the graph: journal → mirror (+ Memgraph)
LABELS = {"context": "XpfiContext", "conn": "XpfiConn", "object": "XpfiObject", "fact": "XpfiFact",
          "query": "XpfiQuery", "measure": "XpfiMeasure", "tool": "XpfiTool", "steer": "XpfiSteer",
          "export": "XpfiExport", "incident": "XpfiIncident", "backup": "XpfiBackup", "sub": "XpfiSub",
          "evidence": "XpfiEvidence", "event": "XpfiEvent", "trail": "XpfiTrail", "doc": "XpfiDoc",
          "resource": "XpfiResource", "base": "XpfiBase"}
EDGE_TYPES = {"TAIL", "RELATED", "PINNED", "TOUCHED", "FOUND", "ABOUT", "RAN", "USES", "MEASURED", "OF", "MADE", "USED",
              "STEERED", "IN", "HAS", "REFERS", "EXPORTED", "HANDLES", "ON", "BACKED_UP", "LEARNED", "SWITCHED",
              "MAGNET", "PLANS", "NEXT", "EVIDENCE", "DISPATCHED", "WALKS", "RECALLS", "NAVIGATED", "ACCESSED",
              "DERIVED_FROM", "SCHEDULES", "AMENDS"}
EDGE_W = {"TAIL": 1.2, "SCHEDULES": 1.3, "AMENDS": 1.2, "RELATED": 1.0, "PINNED": 1.5, "TOUCHED": 0.8, "FOUND": 1.0, "ABOUT": 1.0, "RAN": 0.5,
          "USES": 0.6, "MEASURED": 0.8, "OF": 0.5, "MADE": 1.0, "USED": 0.6, "STEERED": 0.6, "IN": 0.05, "HAS": 0.3,
          "REFERS": 0.4, "EXPORTED": 1.0, "HANDLES": 1.5, "ON": 1.0, "BACKED_UP": 0.8, "LEARNED": 1.2,
          "SWITCHED": 0.7, "MAGNET": 1.0, "PLANS": 1.0, "NEXT": 0.8, "EVIDENCE": 0.4, "DISPATCHED": 1.0,
          "WALKS": 1.0, "RECALLS": 1.2, "NAVIGATED": 0.9, "ACCESSED": 0.9, "DERIVED_FROM": 1.4}
HUBS = ("conn",)  # never walked through: everything of a database meets there


def _clean_props(props: dict) -> dict:
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, (list, tuple)):
            v = [x if isinstance(x, (str, int, float, bool)) else str(x) for x in v]
        elif isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False, default=str)
        elif v is not None and not isinstance(v, (str, int, float, bool)):
            v = str(v)
        out[k] = v
    return out


class Mirror:
    """The space's graph in memory, rebuilt from the journal."""

    def __init__(self):
        self.nodes: Dict[str, dict] = {}
        self.out: Dict[str, Dict[tuple, dict]] = defaultdict(dict)
        self.inn: Dict[str, Dict[tuple, dict]] = defaultdict(dict)

    def apply(self, op: dict):
        o = op.get("op")
        if o == "node":
            n = self.nodes.setdefault(op["gid"], {})
            n["_k"] = op.get("kind", "context")
            for k, v in (op.get("props") or {}).items():
                if v is None:
                    n.pop(k, None)
                else:
                    n[k] = v
        elif o in ("edge", "bump"):
            a, b, t = op.get("a"), op.get("b"), op.get("type")
            if a not in self.nodes or b not in self.nodes:
                return
            e = self.out[a].get((t, b))
            if e is None:
                e = {}
                self.out[a][(t, b)] = e
                self.inn[b][(t, a)] = e
            if o == "bump":
                e["weight"] = round(float(e.get("weight", 0.0)) + float(op.get("w", 1.0)), 4)
                e["n"] = int(e.get("n", 0)) + 1
                kind = op.get("k") or ""
                if kind and kind not in e.setdefault("kinds", []):
                    e["kinds"] = e["kinds"] + [kind]
            for k, v in (op.get("props") or {}).items():
                if v is None:
                    e.pop(k, None)
                else:
                    e[k] = v
        elif o == "unedge":
            a, b, t = op.get("a"), op.get("b"), op.get("type")
            self.out.get(a, {}).pop((t, b), None)
            self.inn.get(b, {}).pop((t, a), None)

    def kind(self, gid: str) -> str:
        return (self.nodes.get(gid) or {}).get("_k", "")

    def adj(self, gid: str):
        for (t, b), p in self.out.get(gid, {}).items():
            yield b, t, p, "out"
        for (t, a), p in self.inn.get(gid, {}).items():
            yield a, t, p, "in"

    def neighbors(self, gid: str, limit: int = 20, hops: int = 2) -> List[Tuple[str, float, str]]:
        def w(t, p):
            return float(p.get("weight") or p.get("n") or 1.0) * EDGE_W.get(t, 1.0)

        out: Dict[str, float] = defaultdict(float)
        why: Dict[str, str] = {}
        for m, t, p, _ in self.adj(gid):
            if self.kind(m) in HUBS or m == gid:
                continue
            w1 = w(t, p)
            out[m] += w1
            why.setdefault(m, t.lower())
            if hops < 2:
                continue
            for b, t2, p2, _ in self.adj(m):
                if b == gid or self.kind(b) in HUBS:
                    continue
                out[b] += 0.5 * math.sqrt(w1 * w(t2, p2))
                why.setdefault(b, f"via {self.kind(m) or '?'}")
        return [(g, round(s, 3), why[g]) for g, s in sorted(out.items(), key=lambda kv: -kv[1])[:limit]]


class Memgraph:
    def __init__(self, uri: str, space: str):
        self.uri, self.space = uri, space
        self.driver = None
        self.error = "not connected yet"
        self.seq = -1
        self.lock = threading.Lock()

    @property
    def up(self) -> bool:
        return self.driver is not None

    def connect(self) -> bool:
        if self.driver:
            return True
        if GraphDatabase is None:
            self.error = "neo4j driver missing (pip install neo4j)"
            return False
        try:
            d = GraphDatabase.driver(self.uri, auth=None, connection_timeout=3, max_transaction_retry_time=5)
            d.verify_connectivity()
            self.driver = d
            for q in ("CREATE INDEX ON :Xpfi(gid);", "CREATE INDEX ON :XpfiMeta(space);"):
                try:
                    self.run(q)
                except Exception:
                    pass
            self.seq = self.meta_seq()
            self.error = ""
            return True
        except Exception as e:
            self.error = "unreachable: " + line1(e, 90)
            self.drop()
            return False

    def drop(self):
        d, self.driver, self.seq = self.driver, None, -1
        if d:
            try:
                d.close()
            except Exception:
                pass

    def run(self, q: str, **params) -> List[dict]:
        with self.lock:
            with self.driver.session() as s:
                return s.run(q, **params).data()

    def meta_seq(self) -> int:
        rows = self.run("MATCH (m:XpfiMeta {space: $s}) RETURN m.seq AS seq", s=self.space)
        return int(rows[0]["seq"] or 0) if rows else 0

    @staticmethod
    def _shape(op: dict):
        o = op["op"]
        if o == "node":
            label = LABELS.get(op.get("kind"), "XpfiContext")
            q = f"UNWIND $rows AS r MERGE (n:Xpfi {{gid: r.gid}}) SET n:{label} SET n += r.props"
            return (o, label), q, {"gid": op["gid"], "props": _clean_props(op.get("props"))}
        t = op.get("type")
        if t not in EDGE_TYPES:
            raise ValueError(f"unknown edge type {t!r}")
        if o == "unedge":
            q = f"UNWIND $rows AS r MATCH (a:Xpfi {{gid: r.a}})-[e:{t}]->(b:Xpfi {{gid: r.b}}) DELETE e"
            return (o, t), q, {"a": op["a"], "b": op["b"]}
        head = f"UNWIND $rows AS r MATCH (a:Xpfi {{gid: r.a}}) MATCH (b:Xpfi {{gid: r.b}}) MERGE (a)-[e:{t}]->(b) "
        row = {"a": op["a"], "b": op["b"], "props": _clean_props(op.get("props"))}
        if o == "edge":
            return (o, t), head + "SET e += r.props", row
        row.update(w=float(op.get("w", 1.0)), k=str(op.get("k") or ""))
        q = head + ("SET e.weight = coalesce(e.weight, 0.0) + r.w, e.n = coalesce(e.n, 0) + 1, "
                    "e.kinds = CASE WHEN r.k = '' OR r.k IN coalesce(e.kinds, []) THEN coalesce(e.kinds, []) "
                    "ELSE coalesce(e.kinds, []) + [r.k] END SET e += r.props")
        return (o, t), q, row

    def push(self, ops: List[dict]):
        if not ops:
            return
        runs: List[Tuple[tuple, str, list]] = []
        for op in ops:
            key, q, row = self._shape(op)
            if runs and runs[-1][0] == key:
                runs[-1][2].append(row)
            else:
                runs.append((key, q, [row]))
        last = int(ops[-1]["seq"])

        def work(tx):
            for _, q, rows in runs:
                tx.run(q, rows=rows).consume()
            tx.run("MERGE (m:XpfiMeta {space: $s}) SET m.seq = $seq, m.updated = $ts", s=self.space, seq=last,
                   ts=utc_now()).consume()

        with self.lock:
            with self.driver.session() as s:
                s.execute_write(work)
        self.seq = last

    def neighbors(self, gid: str, limit: int = 20) -> List[Tuple[str, float, str]]:
        hubs = " AND ".join(f"NOT {{v}}:{LABELS[h]}" for h in HUBS)
        rows = self.run(
            f"MATCH (a:Xpfi {{gid: $g}})-[e1]-(m:Xpfi) WHERE {hubs.format(v='m')} "
            f"OPTIONAL MATCH (m)-[e2]-(b:Xpfi) WHERE {hubs.format(v='b')} AND b.gid <> $g "
            "RETURN m.gid AS m, type(e1) AS t1, coalesce(e1.weight, toFloat(e1.n), 1.0) AS w1, "
            "collect([b.gid, type(e2), coalesce(e2.weight, toFloat(e2.n), 1.0)])[..30] AS bs", g=gid)
        out: Dict[str, float] = defaultdict(float)
        why: Dict[str, str] = {}
        for r in rows:
            w1 = float(r["w1"] or 1.0) * EDGE_W.get(r["t1"], 1.0)
            out[r["m"]] += w1
            why.setdefault(r["m"], str(r["t1"]).lower())
            for b, t2, w2 in r["bs"] or []:
                if not b:
                    continue
                out[b] += 0.5 * math.sqrt(w1 * float(w2 or 1.0) * EDGE_W.get(t2, 1.0))
                why.setdefault(b, "2-hop")
        return [(g, round(s, 3), why[g]) for g, s in sorted(out.items(), key=lambda kv: -kv[1])[:limit]]


ROUTE_TEXT = ("title", "goal", "summary", "digest", "topics", "next")
# a word's weight: 0.5 (in every context) … 1.0 (in none: a new subject); text = the weights of the words a context has,
# textmax = of all the words (text / textmax: how much of the line the context covers)
ROUTE_OBJ = ("PINNED", "TOUCHED", "HANDLES", "BACKED_UP", "EXPORTED")
NEAR_EDGES = ("TAIL", "SWITCHED", "MAGNET")
ROUTE_Q = """
MATCH (c0:XpfiContext) WHERE c0.gid STARTS WITH $sp
WITH c0, toLower(coalesce(c0.title, '') + ' ' + coalesce(c0.goal, '') + ' ' + coalesce(c0.summary, '') + ' ' +
     coalesce(c0.digest, '') + ' ' + coalesce(c0.topics, '') + ' ' + coalesce(c0.next, '')) AS txt
WITH collect({c: c0, txt: txt}) AS cs
WITH cs, toFloat(size(cs)) AS N
WITH cs, N, [w IN $words | {w: w, df: size([x IN cs WHERE x.txt CONTAINS w])}] AS dfs
WITH cs, [d IN dfs | {w: d.w, idf: 0.5 + 0.5 * log(1.0 + (N - d.df + 0.5) / (d.df + 0.5)) / log(1.0 + (N + 0.5) / 0.5)}]
     AS ws
UNWIND cs AS x
WITH x.c AS c, [d IN ws WHERE x.txt CONTAINS d.w] AS hit, reduce(s = 0.0, d IN ws | s + d.idf) AS textmax
WITH c, [d IN hit | d.w] AS words, reduce(s = 0.0, d IN hit | s + d.idf) AS text, textmax
OPTIONAL MATCH (c)-[:PINNED|TOUCHED|HANDLES|BACKED_UP|EXPORTED]->(o:Xpfi) WHERE o.gid IN $objs
WITH c, words, text, textmax, collect(DISTINCT o.gid) AS shared
OPTIONAL MATCH (c)-[:FOUND]->(f:XpfiFact) WHERE f.resolved IS NULL AND any(w IN $words WHERE toLower(f.text) CONTAINS w)
WITH c, words, text, textmax, shared, count(DISTINCT f) AS facts
OPTIONAL MATCH (h:Xpfi {gid: $here})-[r:TAIL|SWITCHED|MAGNET]-(c)
WITH c, words, text, textmax, shared, facts, count(r) AS near1
OPTIONAL MATCH (h2:Xpfi {gid: $here})-[:TAIL|SWITCHED|MAGNET]-(:XpfiContext)-[r2:TAIL|SWITCHED|MAGNET]-(c)
WHERE c.gid <> $here
WITH c, words, text, textmax, shared, facts, near1, count(r2) AS near2
WHERE c.gid = $here OR text > 0 OR size(shared) > 0 OR facts > 0 OR near1 > 0 OR near2 > 0
RETURN c.gid AS gid, c.n AS n, c.title AS title, c.status AS status, c.conn AS conn, c.updated AS updated,
       c.incident AS incident, words, text, textmax, shared, facts,
       CASE WHEN near1 > 0 THEN 1 WHEN near2 > 0 THEN 2 ELSE null END AS hops
ORDER BY text + size(shared) DESC LIMIT $k
"""


def route_mirror(m: "Mirror", sp: str, words: List[str], here: Optional[str], objs: List[str],
                 k: int = 12) -> List[dict]:
    """ROUTE_Q on the mirror (Memgraph down or behind)."""
    cs = [(g, p) for g, p in m.nodes.items() if p.get("_k") == "context" and g.startswith(sp)]
    txt = {g: " ".join(str(p.get(f) or "") for f in ROUTE_TEXT).lower() for g, p in cs}
    n = float(len(cs))
    ws = []
    for w in words:
        df = sum(1 for g in txt if w in txt[g])
        ws.append((w, 0.5 + 0.5 * math.log(1.0 + (n - df + 0.5) / (df + 0.5)) / math.log(1.0 + (n + 0.5) / 0.5)))
    textmax = sum(i for _, i in ws)
    objset = set(objs)
    near1, near2 = set(), set()
    if here:
        for b, t, _, _ in m.adj(here):
            if t in NEAR_EDGES and m.kind(b) == "context":
                near1.add(b)
        for a in list(near1):
            for b, t, _, _ in m.adj(a):
                if t in NEAR_EDGES and m.kind(b) == "context" and b != here:
                    near2.add(b)
    out = []
    for g, p in cs:
        hit = [(w, i) for w, i in ws if w in txt[g]]
        shared = sorted({b for (t, b) in m.out.get(g, {}) if t in ROUTE_OBJ and b in objset})
        facts = 0
        if words:
            for (t, b) in m.out.get(g, {}):
                fp = m.nodes.get(b) or {}
                if t == "FOUND" and not fp.get("resolved") and any(w in str(fp.get("text") or "").lower()
                                                                   for w in words):
                    facts += 1
        hops = 1 if g in near1 else 2 if g in near2 else None
        text = sum(i for _, i in hit)
        if g != here and not (text > 0 or shared or facts or hops):
            continue
        out.append({"gid": g, "n": p.get("n"), "title": p.get("title"), "status": p.get("status"),
                    "conn": p.get("conn"), "updated": p.get("updated"), "incident": p.get("incident"),
                    "words": [w for w, _ in hit], "text": text, "textmax": textmax, "shared": shared, "facts": facts,
                    "hops": hops})
    out.sort(key=lambda r: -(r["text"] + len(r["shared"])))
    return out[:k]


class Graph:
    """Every write goes to journal.jsonl (numbered), the mirror, and Memgraph when it is in step."""

    def __init__(self, home: str, space: str, uri: Optional[str] = None):
        self.path = os.path.join(home, "journal.jsonl")
        self.lock = threading.RLock()
        self.m = Mirror()
        self.seq = 0
        self.version = 0
        for op in read_jsonl(self.path):
            self.m.apply(op)
            self.seq = max(self.seq, int(op.get("seq") or 0))
        self.mg = Memgraph(uri, space) if uri else None

    def write(self, op: dict) -> dict:
        with self.lock:
            self.seq += 1
            op = {"seq": self.seq, "ts": utc_now(), **op}
            append_jsonl(self.path, op)
            self.m.apply(op)
            self.version += 1
            mg = self.mg
            if mg and mg.up and mg.seq == self.seq - 1:
                try:
                    mg.push([op])
                except Exception as e:
                    mg.error = "write failed: " + line1(e, 90)
                    mg.drop()
        return op

    def node(self, _kind: str, _gid: str, **props):
        cur = self.m.nodes.get(_gid)
        if cur is not None and cur.get("_k") == _kind and all(cur.get(k) == v for k, v in props.items()):
            return
        self.write({"op": "node", "kind": _kind, "gid": _gid, "props": props})

    def edge(self, _a: str, _t: str, _b: str, **props):
        cur = self.m.out.get(_a, {}).get((_t, _b))
        if cur is not None and all(cur.get(k) == v for k, v in props.items() if k != "ts"):
            return
        self.write({"op": "edge", "a": _a, "type": _t, "b": _b, "props": props})

    def unedge(self, _a: str, _t: str, _b: str):
        if (_t, _b) in self.m.out.get(_a, {}):
            self.write({"op": "unedge", "a": _a, "type": _t, "b": _b})

    def bump(self, _a: str, _t: str, _b: str, _w: float = 1.0, _kind: str = "", **props):
        self.write({"op": "bump", "a": _a, "type": _t, "b": _b, "w": float(_w), "k": _kind, "props": props})

    def get(self, gid: str) -> dict:
        return self.m.nodes.get(gid) or {}

    def sync(self) -> str:
        mg = self.mg
        if not mg:
            return "memgraph off"
        if not mg.up and not mg.connect():
            return f"memgraph {mg.error}"
        try:
            with self.lock:
                ms = mg.meta_seq()
                if ms > self.seq:
                    ms = 0
                mg.seq = ms
            sent = 0
            for _ in range(1000):
                with self.lock:
                    if mg.seq >= self.seq:
                        break
                    start = mg.seq
                pending = [op for op in read_jsonl(self.path) if int(op.get("seq") or 0) > start]
                for i in range(0, len(pending), 400):
                    chunk = pending[i:i + 400]
                    with self.lock:
                        if mg.seq != int(chunk[0]["seq"]) - 1:
                            break
                        mg.push(chunk)
                        sent += len(chunk)
            return f"memgraph in step (seq {mg.seq})" + (f", replayed {sent} ops" if sent else "")
        except Exception as e:
            mg.error = "sync failed: " + line1(e, 90)
            mg.drop()
            return f"memgraph {mg.error}"

    def neighbors(self, gid: str, limit: int = 20) -> Tuple[List[Tuple[str, float, str]], str]:
        mg = self.mg
        if mg and mg.up and mg.seq == self.seq:
            try:
                return mg.neighbors(gid, limit), "memgraph"
            except Exception as e:
                mg.error = "query failed: " + line1(e, 90)
                mg.drop()
        return self.m.neighbors(gid, limit), "mirror"

    def route(self, sp: str, words: List[str], here: Optional[str], objs: List[str],
              k: int = 12) -> Tuple[List[dict], str]:
        """The contexts the words, the objects and the nearness to here point at (ROUTE_Q): Memgraph when it is in
        step, else the mirror. Each row: gid, n, title, status, conn, updated, words, text, textmax, shared, facts,
        hops."""
        mg = self.mg
        if mg and mg.up and mg.seq == self.seq:
            try:
                rows = mg.run(ROUTE_Q, sp=sp, words=list(words), here=here or "", objs=list(objs), k=int(k))
                for r in rows:
                    r["text"] = float(r.get("text") or 0.0)
                    r["textmax"] = float(r.get("textmax") or 0.0)
                    r["shared"] = list(r.get("shared") or [])
                    r["words"] = list(r.get("words") or [])
                return rows, "memgraph"
            except Exception as e:
                mg.error = "route failed: " + line1(e, 120)
        return route_mirror(self.m, sp, words, here, objs, k), "mirror"

    def state(self) -> str:
        if not self.mg:
            return "off"
        if not self.mg.up:
            return "down"
        return "up" if self.mg.seq == self.seq else "sync"
