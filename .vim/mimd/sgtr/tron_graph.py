#!/usr/bin/env python
"""
singletron's memory: OBJECTIVES as nodes of a graph, and everything learned or found while working on one
recorded around it. One graph per git folder (a SPACE), replayed into Memgraph where all spaces meet, so a new
objective in one repo can find lessons learned in another.

Home (<repo>/.singletron/, kept out of git by .git/info/exclude):
  state.yaml               the space, the current objective, counters, trusted commands
  journal.jsonl            every graph write, numbered (seq): the source of truth; Memgraph is replayed from it
  objectives/o<k>/         card.yaml (request, objective, criteria, plan, progress, next, …) · trace.jsonl
  history                  the shell's prompt history

Graph (Memgraph over Bolt; shared with other projects — singletron's nodes are only :Tron):
  (:Tron:TronObjective {gid: "<space>:o3", n, title, request, objective, criteria, status, iterations, progress,
                         next, tests, created, updated})
  (:Tron:TronIteration {gid: "<space>:o3:i2", k, end, tests, progress, next, files, commit})
  (:Tron:TronLesson {gid: "<space>:l7", text, kind})        learned from a failure (tests, checks, the user)
  (:Tron:TronFact   {gid: "<space>:f4", text})              found about the repo / the environment
  (:Tron:TronSteer  {gid: "<space>:s2", text, kind})        the user's steering and answers
  (:Tron:TronFile   {gid: "<space>:file:<path>", path, lang, summary})
  (:Tron:TronTest   {gid: "<space>:test:<sha8>", cmd, trusted, last_ok})
  (:Tron:TronRepo   {gid: "<space>:repo", path, name, langs})
  TAIL new→previous objective (the thread) · RELATED {weight, kinds, n} objective→anything useful (recall, mention)
  ITERATED objective→iteration · LEARNED →lesson · FOUND →fact · STEERED →steer · TOUCHED {weight, n} →file
  TESTED {weight, n, pass, fail} →test · IN objective→repo · (:TronMeta {space, seq}): how far Memgraph has it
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

DEFAULT_URI = os.environ.get("SINGLETRON_MEMGRAPH", "bolt://127.0.0.1:7687")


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


def append_jsonl(path: str, obj: dict):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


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


def space_of(root: str) -> str:
    env = os.environ.get("SINGLETRON_SPACE")
    if env:
        return env
    name = re.sub(r"[^\w\-]+", "-", os.path.basename(root)).strip("-") or "repo"
    return f"{name}-{hashlib.sha1(root.encode()).hexdigest()[:6]}"


# ---------------------------------------------------------------- words
_WORD = re.compile(r"\w[\w\-\.]*\w|\w", re.U)
STOP = frozenset("""a an and are as at be been but by can could did do does done for from had has have he her his how
i if in into is it its me my no not of on or our she so than that the their them then there these they this to too
us was we were what when where which who why will with would you your yes ok okay please just also any some all
should must make add use new get set file code""".split())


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
        if "." in w or "/" in w or "_" in w:  # src/app.py → also app, py; run_tests → run, tests
            out.extend(stem(p) for p in re.split(r"[./_]", w) if len(p) > 1 and p not in STOP)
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
LABELS = {"objective": "TronObjective", "iteration": "TronIteration", "lesson": "TronLesson", "fact": "TronFact",
          "steer": "TronSteer", "file": "TronFile", "test": "TronTest", "repo": "TronRepo"}
EDGE_TYPES = {"TAIL", "RELATED", "ITERATED", "LEARNED", "FOUND", "STEERED", "TOUCHED", "TESTED", "IN"}
EDGE_W = {"TAIL": 1.2, "RELATED": 1.0, "LEARNED": 1.0, "FOUND": 1.0, "STEERED": 0.8, "TOUCHED": 0.8,
          "TESTED": 0.3, "ITERATED": 0.3, "IN": 0.05}
HUBS = ("repo", "test", "iteration")  # never walked through: everything of a repo meets there


def _clean_props(props: dict) -> dict:
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, (list, tuple)):
            v = [x if isinstance(x, (str, int, float, bool)) else str(x) for x in v]
        elif isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False)
        elif v is not None and not isinstance(v, (str, int, float, bool)):
            v = str(v)
        out[k] = v
    return out


class Mirror:
    """The space's graph in memory, rebuilt from the journal: singletron works with or without Memgraph."""

    def __init__(self):
        self.nodes: Dict[str, dict] = {}
        self.out: Dict[str, Dict[tuple, dict]] = defaultdict(dict)
        self.inn: Dict[str, Dict[tuple, dict]] = defaultdict(dict)

    def apply(self, op: dict):
        o = op.get("op")
        if o == "node":
            n = self.nodes.setdefault(op["gid"], {})
            n["_k"] = op.get("kind", "objective")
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
        self._foreign: Tuple[float, List[dict]] = (0.0, [])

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
            for q in ("CREATE INDEX ON :Tron(gid);", "CREATE INDEX ON :TronMeta(space);"):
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
        rows = self.run("MATCH (m:TronMeta {space: $s}) RETURN m.seq AS seq", s=self.space)
        return int(rows[0]["seq"] or 0) if rows else 0

    @staticmethod
    def _shape(op: dict):
        o = op["op"]
        if o == "node":
            label = LABELS.get(op.get("kind"), "TronObjective")
            q = f"UNWIND $rows AS r MERGE (n:Tron {{gid: r.gid}}) SET n:{label} SET n += r.props"
            return (o, label), q, {"gid": op["gid"], "props": _clean_props(op.get("props"))}
        t = op.get("type")
        if t not in EDGE_TYPES:
            raise ValueError(f"unknown edge type {t!r}")
        head = f"UNWIND $rows AS r MATCH (a:Tron {{gid: r.a}}) MATCH (b:Tron {{gid: r.b}}) MERGE (a)-[e:{t}]->(b) "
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
            tx.run("MERGE (m:TronMeta {space: $s}) SET m.seq = $seq, m.updated = $ts", s=self.space, seq=last,
                   ts=utc_now()).consume()

        with self.lock:
            with self.driver.session() as s:
                s.execute_write(work)
        self.seq = last

    def neighbors(self, gid: str, limit: int = 20) -> List[Tuple[str, float, str]]:
        hubs = " AND ".join(f"NOT {{v}}:{LABELS[h]}" for h in HUBS)
        rows = self.run(
            f"MATCH (a:Tron {{gid: $g}})-[e1]-(m:Tron) WHERE {hubs.format(v='m')} "
            f"OPTIONAL MATCH (m)-[e2]-(b:Tron) WHERE {hubs.format(v='b')} AND b.gid <> $g "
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

    def foreign(self, limit: int = 3000, ttl: float = 120.0) -> List[dict]:
        """Objectives, lessons and facts of OTHER spaces (other repos): what a new objective may learn from."""
        t, rows = self._foreign
        if rows and time.time() - t < ttl:
            return rows
        rows = self.run(
            "MATCH (n:Tron) WHERE NOT n.gid STARTS WITH $p AND (n:TronLesson OR n:TronFact OR n:TronObjective) "
            "RETURN n.gid AS gid, CASE WHEN n:TronLesson THEN 'lesson' WHEN n:TronFact THEN 'fact' "
            "ELSE 'objective' END AS kind, n.text AS text, n.title AS title, n.objective AS objective, "
            "n.progress AS progress, n.status AS status, n.space AS space, n.n AS n, n.tests AS tests "
            "LIMIT $k", p=self.space + ":", k=limit)
        self._foreign = (time.time(), rows)
        return rows

    def props(self, gids: List[str]) -> Dict[str, dict]:
        """Nodes Memgraph has and the mirror does not (other spaces), with their kind as _k."""
        if not gids:
            return {}
        rows = self.run("MATCH (n:Tron) WHERE n.gid IN $g RETURN n.gid AS gid, properties(n) AS p, labels(n) AS l",
                        g=list(gids))
        back = {v: k for k, v in LABELS.items()}
        out = {}
        for r in rows:
            kind = next((back[x] for x in r["l"] if x in back), "")
            out[r["gid"]] = dict(r["p"] or {}, _k=kind)
        return out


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
        self.write({"op": "edge", "a": _a, "type": _t, "b": _b, "props": props})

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


# ---------------------------------------------------------------- memory: objectives and what surrounds them
STATUSES = ("open", "working", "waiting", "paused", "done", "dropped")


class Memory:
    def __init__(self, home: str, root: str, uri: Optional[str] = DEFAULT_URI, space: Optional[str] = None):
        self.home, self.root = home, root
        os.makedirs(os.path.join(home, "objectives"), exist_ok=True)
        self.state_path = os.path.join(home, "state.yaml")
        self.state = load_yaml(self.state_path, {}) or {}
        self.space = self.state.get("space") or space or space_of(root)
        self.state.setdefault("space", self.space)
        self.state.setdefault("root", root)
        self.state.setdefault("created", utc_now())
        self.state.setdefault("counters", {})
        self.state.setdefault("trusted", [])
        self.lock = threading.RLock()
        self.graph = Graph(home, self.space, uri)
        self._index: Optional[BM25] = None
        self._index_v = -1
        self.save_state()

    # ----- ids
    def save_state(self):
        save_yaml(self.state_path, self.state)

    def next_id(self, kind: str) -> int:
        with self.lock:
            c = self.state["counters"]
            c[kind] = int(c.get(kind) or 0) + 1
            self.save_state()
            return c[kind]

    def og(self, n: int) -> str:
        return f"{self.space}:o{n}"

    def n_of(self, gid: str) -> Optional[int]:
        m = re.match(r"^" + re.escape(self.space) + r":o(\d+)$", gid or "")
        return int(m.group(1)) if m else None

    @property
    def current(self) -> Optional[int]:
        v = self.state.get("current")
        return int(v) if v else None

    def set_current(self, n: Optional[int]):
        self.state["current"] = n
        self.save_state()

    def repo_gid(self) -> str:
        return f"{self.space}:repo"

    def file_gid(self, path: str) -> str:
        return f"{self.space}:file:{path}"

    def test_gid(self, cmd: str) -> str:
        return f"{self.space}:test:{hashlib.sha1(cmd.strip().encode()).hexdigest()[:8]}"

    # ----- objective cards
    def odir(self, n: int) -> str:
        return os.path.join(self.home, "objectives", f"o{n}")

    def exists(self, n) -> bool:
        try:
            return os.path.exists(os.path.join(self.odir(int(n)), "card.yaml"))
        except (TypeError, ValueError):
            return False

    def card(self, n: int) -> dict:
        return load_yaml(os.path.join(self.odir(n), "card.yaml"), {}) or {}

    def save(self, c: dict, graph: bool = True):
        n = int(c["n"])
        c["updated"] = utc_now()
        with self.lock:
            save_yaml(os.path.join(self.odir(n), "card.yaml"), c)
            if graph:
                t = c.get("tests") or {}
                self.graph.node("objective", self.og(n), n=n, space=self.space, title=c.get("title"),
                                request=clip(c.get("request"), 800), objective=clip(c.get("objective"), 800),
                                criteria=" · ".join(c.get("criteria") or []), status=c.get("status"),
                                iterations=int(c.get("iterations") or 0),
                                progress=clip((c.get("progress") or [""])[-1], 500), next=clip(c.get("next"), 400),
                                tests=("pass" if t.get("ok") else "fail") if t else "none",
                                commits=len(c.get("commits") or []), created=c.get("created"))

    def update(self, n: int, fn, graph: bool = True) -> dict:
        """Load-modify-save under the lock: the shell and the team both write cards."""
        with self.lock:
            c = self.card(n)
            if not c:
                return c
            fn(c)
            self.save(c, graph=graph)
            return c

    def cards(self) -> List[dict]:
        out = []
        base = os.path.join(self.home, "objectives")
        for d in os.listdir(base) if os.path.isdir(base) else []:
            m = re.match(r"^o(\d+)$", d)
            if m and self.exists(m.group(1)):
                out.append(self.card(int(m.group(1))))
        return sorted(out, key=lambda c: int(c.get("n") or 0))

    def trace(self, n: int, rec: dict):
        append_jsonl(os.path.join(self.odir(n), "trace.jsonl"), {"ts": utc_now(), **rec})

    def ensure_repo(self, name: str, langs: Dict[str, int]):
        self.graph.node("repo", self.repo_gid(), path=self.root, name=name, space=self.space,
                        langs=" ".join(f"{k}:{v}" for k, v in sorted(langs.items(), key=lambda kv: -kv[1])[:8]))

    def new_objective(self, request: str, tail: Optional[int]) -> dict:
        n = self.next_id("o")
        title = line1(request.strip().split("\n", 1)[0], 80)
        c = {"n": n, "title": title, "request": request.strip(), "objective": "", "criteria": [], "revisions": [],
             "status": "open", "created": utc_now(), "tail": tail, "iterations": 0, "plan": [], "progress": [],
             "next": "", "lessons": [], "steer": [], "files": [], "test_cmd": "", "tests": {}, "test_log": [],
             "commits": [], "links": [], "auto_left": 0}
        self.save(c)
        g = self.og(n)
        self.graph.edge(g, "IN", self.repo_gid())
        if tail and self.exists(tail):
            self.graph.edge(g, "TAIL", self.og(tail), ts=utc_now())
        self.set_current(n)
        return c

    # ----- what surrounds an objective
    def _note(self, _kind: str, _rel: str, _prefix: str, _n: int, _text: str, **props) -> str:
        gid = f"{self.space}:{_prefix}{self.next_id(_prefix)}"
        self.graph.node(_kind, gid, text=clip(_text.strip(), 1200), space=self.space, n=_n, created=utc_now(),
                        **props)
        self.graph.edge(self.og(_n), _rel, gid, ts=utc_now())
        return gid

    # ----- files singletron wrote last (a dirty file it did not write last holds the user's work)
    def wrote(self, path: str, mtime: float):
        w = self.state.setdefault("written", {})
        w[path] = round(mtime, 3)
        if len(w) > 500:
            for k in list(w)[: len(w) - 500]:
                w.pop(k, None)
        self.save_state()

    def owns(self, path: str, mtime: float) -> bool:
        return (self.state.get("written") or {}).get(path) == round(mtime, 3)

    def lesson(self, n: int, text: str, kind: str = "lesson", it: int = 0) -> str:
        gid = self._note("lesson", "LEARNED", "l", n, text, kind=kind, iteration=it)
        self.update(n, lambda c: c.setdefault("lessons", []).append(
            {"gid": gid, "text": clip(text, 600), "kind": kind, "it": it}), graph=False)
        return gid

    def fact(self, n: int, text: str, it: int = 0) -> str:
        return self._note("fact", "FOUND", "f", n, text, iteration=it)

    def steer(self, n: int, text: str, kind: str = "steer") -> str:
        gid = self._note("steer", "STEERED", "s", n, text, kind=kind)
        self.update(n, lambda c: c.setdefault("steer", []).append(
            {"ts": utc_now(), "kind": kind, "text": clip(text, 1200)}), graph=False)
        return gid

    def touch(self, n: int, path: str, lang: str = ""):
        fg = self.file_gid(path)
        if fg not in self.graph.m.nodes:
            self.graph.node("file", fg, path=path, lang=lang, space=self.space)
        self.graph.bump(self.og(n), "TOUCHED", fg, 1.0, "", last=utc_now())

    def file_node(self, path: str, lang: str = "") -> str:
        fg = self.file_gid(path)
        if fg not in self.graph.m.nodes:
            self.graph.node("file", fg, path=path, lang=lang, space=self.space)
        return fg

    def describe_file(self, path: str, text: str, lang: str = ""):
        self.graph.node("file", self.file_gid(path), path=path, lang=lang, space=self.space,
                        summary=clip(line1(text, 400), 400))

    def summaries(self) -> Dict[str, str]:
        out = {}
        for g, p in self.graph.m.nodes.items():
            if p.get("_k") == "file" and p.get("summary"):
                out[p.get("path")] = p["summary"]
        return out

    def test_ran(self, n: int, cmd: str, ok: bool, summary: str, trusted: Optional[bool] = None):
        tg = self.test_gid(cmd)
        props = {"cmd": cmd, "space": self.space, "last_ok": ok, "last": utc_now(), "summary": clip(summary, 300)}
        if trusted is not None:
            props["trusted"] = trusted
        self.graph.node("test", tg, **props)
        self.graph.bump(self.og(n), "TESTED", tg, 1.0, "pass" if ok else "fail", last=utc_now(), last_ok=ok)

    def iteration(self, n: int, k: int, **props):
        ig = f"{self.og(n)}:i{k}"
        new = ig not in self.graph.m.nodes
        self.graph.node("iteration", ig, k=k, n=n, space=self.space, **props)
        if new:
            self.graph.edge(self.og(n), "ITERATED", ig, k=k)
        return ig

    def relate(self, n: int, gid: str, w: float, kind: str):
        if not gid or gid == self.og(n):
            return
        if gid not in self.graph.m.nodes:
            if gid.startswith(self.space + ":"):
                return
            if not (self.graph.mg and self.graph.mg.up):
                return
            try:  # a node of another space: Memgraph has it; the edge goes straight there
                self.graph.mg.run("MATCH (a:Tron {gid: $a}) MATCH (b:Tron {gid: $b}) MERGE (a)-[e:RELATED]->(b) "
                                  "SET e.weight = coalesce(e.weight, 0.0) + $w, e.n = coalesce(e.n, 0) + 1, "
                                  "e.kinds = CASE WHEN $k IN coalesce(e.kinds, []) THEN coalesce(e.kinds, []) "
                                  "ELSE coalesce(e.kinds, []) + [$k] END, e.last = $ts",
                                  a=self.og(n), b=gid, w=float(w), k=kind, ts=utc_now())
            except Exception:
                pass
            return
        self.graph.bump(self.og(n), "RELATED", gid, w, kind, last=utc_now())

    # ----- recall
    def index(self) -> BM25:
        with self.lock:
            if self._index is not None and self._index_v == self.graph.version:
                return self._index
            ix = BM25()
            for g, p in list(self.graph.m.nodes.items()):
                k = p.get("_k")
                if k == "objective":
                    ix.add(g, f"{p.get('title', '')} {p.get('objective', '')} {p.get('request', '')} "
                              f"{p.get('progress', '')}")
                elif k in ("lesson", "fact", "steer"):
                    ix.add(g, p.get("text", ""))
                elif k == "file":
                    ix.add(g, f"{p.get('path', '')} {p.get('summary', '')}")
            self._index, self._index_v = ix, self.graph.version
            return ix

    def describe(self, g: str, width: int = 220, p: Optional[dict] = None) -> str:
        p = p or self.graph.get(g)
        k = p.get("_k") or p.get("kind")
        other = "" if g.startswith(self.space + ":") else f" [{g.split(':', 1)[0]}]"
        if k == "objective":
            n = p.get("n") or g.rsplit(":o", 1)[-1]
            text = p.get("objective") or p.get("request") or ""
            return (f"objective o{n}{other} \"{clip(p.get('title'), 70)}\" ({p.get('status') or '?'}"
                    + (f", tests {p['tests']}" if p.get("tests") and p.get("tests") != "none" else "") + ")"
                    + (f": {clip(line1(text), width // 2)}" if text and text != p.get("title") else "")
                    + (f" — {clip(line1(p.get('progress')), width // 2)}" if p.get("progress") else ""))
        if k == "lesson":
            return f"lesson{other} (o{p.get('n', '?')}): {clip(line1(p.get('text')), width)}"
        if k == "fact":
            return f"fact{other} (o{p.get('n', '?')}): {clip(line1(p.get('text')), width)}"
        if k == "steer":
            return f"user {p.get('kind') or 'said'} (o{p.get('n', '?')}): {clip(line1(p.get('text')), width)}"
        if k == "file":
            return f"file {p.get('path')}" + (f": {clip(p.get('summary'), width)}" if p.get("summary") else "")
        if k == "iteration":
            return f"iteration o{p.get('n')}.{p.get('k')}: {clip(line1(p.get('progress')), width)}"
        if k == "test":
            return f"test `{p.get('cmd')}` last {'pass' if p.get('last_ok') else 'fail'}"
        return g

    def recall(self, query: str, here: Optional[int] = None, k: int = 8, exclude=(), kinds=None,
               foreign: bool = True) -> List[dict]:
        """BM25 over this space + the graph around `here` + other spaces from Memgraph, fused by RRF."""
        ix = self.index()
        excl = set(exclude)
        if here:
            excl.add(self.og(here))

        def ok(g):
            if g in excl:
                return False
            kd = self.graph.m.kind(g)
            if kd in HUBS:
                return False
            return not kinds or kd in kinds

        lex = [g for g, _ in ix.search(query, 40, keep=ok)] if query else []
        graph_rank, why_graph, src = [], {}, ""
        if here:
            nb, src = self.graph.neighbors(self.og(here), 30)
            graph_rank = [g for g, _, _ in nb if g not in excl and (not kinds or self.graph.m.kind(g) in kinds
                                                                    or not self.graph.m.kind(g))]
            why_graph = {g: w for g, _, w in nb}
        far, far_props = [], {}
        mg = self.graph.mg
        if foreign and query and mg and mg.up:
            try:
                rows = mg.foreign()
                fx = BM25()
                for r in rows:
                    if kinds and r["kind"] not in kinds:
                        continue
                    fx.add(r["gid"], " ".join(str(r.get(x) or "") for x in ("text", "title", "objective",
                                                                            "progress")))
                    far_props[r["gid"]] = r
                far = [g for g, s in fx.search(query, 10) if s > 1.0 and g not in excl]
            except Exception:
                far = []
        fused: Dict[str, float] = defaultdict(float)
        for rank, g in enumerate(lex):
            fused[g] += 1.0 / (60 + rank)
        for rank, g in enumerate(graph_rank):
            fused[g] += 0.8 / (60 + rank)
        for rank, g in enumerate(far):
            fused[g] += 0.6 / (60 + rank)
        lex_set = set(lex[:15])
        out = []
        ranked = sorted(fused.items(), key=lambda kv: -kv[1])
        unknown = [g for g, _ in ranked[: k * 2] if g not in self.graph.m.nodes and g not in far_props]
        if unknown and mg and mg.up:  # graph neighbours in other spaces (reached through cross-repo links)
            try:
                for g, p in mg.props(unknown).items():
                    far_props[g] = dict(p, kind=p.get("_k"))
            except Exception:
                pass
        ranked = [(g, s) for g, s in ranked if (g in self.graph.m.nodes or g in far_props)
                  and (not kinds or (self.graph.m.kind(g) or (far_props.get(g) or {}).get("kind")) in kinds)
                  and (self.graph.m.kind(g) or (far_props.get(g) or {}).get("kind")) not in HUBS]
        for g, s in ranked[:k]:
            why = []
            if g in lex_set:
                why.append("words")
            if g in why_graph:
                why.append(why_graph[g])
            if g in far_props:
                why.append("other repo")
            p = self.graph.get(g) or dict(far_props.get(g) or {}, _k=(far_props.get(g) or {}).get("kind"))
            out.append({"gid": g, "kind": p.get("_k"), "score": round(s * 100, 2), "why": "+".join(why) or "?",
                        "line": self.describe(g, p=p), "src": src})
        return out

    def links(self, n: int, limit: int = 10) -> List[Tuple[str, dict]]:
        """What this objective is linked to (RELATED, TAIL) in this space, strongest first."""
        og = self.og(n)
        rows = []
        for (t, b), p in self.graph.m.out.get(og, {}).items():
            if t in ("RELATED", "TAIL"):
                rows.append((b, {**p, "type": t}))
        rows.sort(key=lambda r: (r[1]["type"] != "TAIL", -float(r[1].get("weight") or 1.0)))
        return rows[:limit]

    def counts(self) -> dict:
        c = Counter(p.get("_k") for p in self.graph.m.nodes.values())
        return dict(c)
