#!/usr/bin/env python
"""
gcat's graph (adapted from dbxa/dbxa_graph.py): every write goes to journal.jsonl (numbered: the source of truth), an
in-memory mirror, and Memgraph when it is in step, so gcat works with or without Memgraph (optional) and Memgraph can
always be replayed. Memgraph is shared with other projects: gcat's nodes are only :Gcat, in one space (GCAT_SPACE,
default gcat) that holds every repository gcat has touched, so what it learned in one repo is found from another.

  (:Gcat:GcatRepo   {gid "<space>:r:<key>", key, name, root, main, remotes, github, first_seen, last_seen})
  (:Gcat:GcatBranch {gid "<space>:r:<key>:b:<branch>", repo, name, purpose, first_seen, last_seen, pr})  a context
  (:Gcat:GcatOp     {gid "<space>:r:<key>:op:<k>", k, kind, cmd, branch, by, ok, ts, summary})       a change
  (:Gcat:GcatPlan   {gid "<space>:r:<key>:p:<n>", n, title, status, steps, by, outcome})
  (:Gcat:GcatFact   {gid "<space>:r:<key>:f:<sha8 of key>", key, text, kind, about, n, seen})   learned knowledge
  (:Gcat:GcatFile   {gid "<space>:r:<key>:file:<path>", path})            a file an op, a plan or a conflict touched
  (:Gcat:GcatPR     {gid "<space>:r:<key>:pr:<n>", n, title, state, head, base})
  (:Gcat:GcatBackup {gid "<space>:r:<key>:bk:<date>", path, bytes, date})
  (:Gcat:GcatSteer  {gid "<space>:r:<key>:s:<k>", text, kind})
  HAS repo→branch · TRAIL {weight, n, last} branch→branch (the user went from one to the other) · DID branch→op ·
  IN op→plan · STEP plan→op · LEARNED repo|branch→fact · ABOUT fact→file|branch · TOUCHED op|plan→file ·
  CONFLICTED {weight, n} branch→file (a conflict there) · PR branch→pr · BACKED_UP repo→backup · UNDID op→op ·
  FOUND branch→fact (recalled and used) · STEERED branch→steer · RELATED {weight, kinds} anything useful
  (:GcatMeta {space, seq}): how far Memgraph has the journal
"""
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

try:
    from neo4j import GraphDatabase  # Memgraph speaks Bolt
except ImportError:
    GraphDatabase = None

DEFAULT_URI = os.environ.get("GCAT_MEMGRAPH", "bolt://127.0.0.1:7687")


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


def atomic_write(path: str, text: str):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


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
LABELS = {"repo": "GcatRepo", "branch": "GcatBranch", "op": "GcatOp", "plan": "GcatPlan", "fact": "GcatFact",
          "file": "GcatFile", "commit": "GcatCommit", "pr": "GcatPR", "backup": "GcatBackup", "steer": "GcatSteer"}
EDGE_TYPES = {"HAS", "TRAIL", "DID", "IN", "STEP", "LEARNED", "ABOUT", "TOUCHED", "CONFLICTED", "RELATED", "PR",
              "BACKED_UP", "UNDID", "FOUND", "STEERED", "ON"}
EDGE_W = {"HAS": 0.2, "TRAIL": 1.2, "DID": 0.8, "IN": 0.6, "STEP": 0.5, "LEARNED": 1.2, "ABOUT": 1.0, "TOUCHED": 0.8,
          "CONFLICTED": 1.5, "RELATED": 1.0, "PR": 1.0, "BACKED_UP": 0.3, "UNDID": 0.8, "FOUND": 1.0, "STEERED": 0.6,
          "ON": 0.4}
HUBS = ("repo",)  # never walked through: everything of a repository meets there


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
            n["_k"] = op.get("kind", "branch")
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
            for q in ("CREATE INDEX ON :Gcat(gid);", "CREATE INDEX ON :GcatMeta(space);"):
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
        rows = self.run("MATCH (m:GcatMeta {space: $s}) RETURN m.seq AS seq", s=self.space)
        return int(rows[0]["seq"] or 0) if rows else 0

    @staticmethod
    def _shape(op: dict):
        o = op["op"]
        if o == "node":
            label = LABELS.get(op.get("kind"), "GcatBranch")
            q = f"UNWIND $rows AS r MERGE (n:Gcat {{gid: r.gid}}) SET n:{label} SET n += r.props"
            return (o, label), q, {"gid": op["gid"], "props": _clean_props(op.get("props"))}
        t = op.get("type")
        if t not in EDGE_TYPES:
            raise ValueError(f"unknown edge type {t!r}")
        if o == "unedge":
            q = f"UNWIND $rows AS r MATCH (a:Gcat {{gid: r.a}})-[e:{t}]->(b:Gcat {{gid: r.b}}) DELETE e"
            return (o, t), q, {"a": op["a"], "b": op["b"]}
        head = f"UNWIND $rows AS r MATCH (a:Gcat {{gid: r.a}}) MATCH (b:Gcat {{gid: r.b}}) MERGE (a)-[e:{t}]->(b) "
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
            tx.run("MERGE (m:GcatMeta {space: $s}) SET m.seq = $seq, m.updated = $ts", s=self.space, seq=last,
                   ts=utc_now()).consume()

        with self.lock:
            with self.driver.session() as s:
                s.execute_write(work)
        self.seq = last

    def neighbors(self, gid: str, limit: int = 20) -> List[Tuple[str, float, str]]:
        hubs = " AND ".join(f"NOT {{v}}:{LABELS[h]}" for h in HUBS)
        rows = self.run(
            f"MATCH (a:Gcat {{gid: $g}})-[e1]-(m:Gcat) WHERE {hubs.format(v='m')} "
            f"OPTIONAL MATCH (m)-[e2]-(b:Gcat) WHERE {hubs.format(v='b')} AND b.gid <> $g "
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

    def state(self) -> str:
        if not self.mg:
            return "off"
        if not self.mg.up:
            return "down"
        return "up" if self.mg.seq == self.seq else "sync"
