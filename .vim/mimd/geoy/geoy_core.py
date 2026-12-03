#!/usr/bin/env python
"""
geoy core: the memory of geoy — the agent that lives on this computer — and its life graph. UI-independent: the
daemon is geoyd.py, the senses geoy_sense.py, the Neovim TUI geoy.lua. Shell: python geoy_core.py help

geoy's life is a graph of NODES: every context geoy has been in. What geoy senses (the user's prompts, the
clipboard, screenshots, devices, networks, notifications, apps, the clock) ARRIVES at the node it is at; a prompt
(or something geoy is curious about) starts a new node, linked from the current one by MOVED, and geoy moves there.
Each node keeps its goal, plan, progress and conversation on disk, so the next cycle continues the same thread.
When geoy wakes (computer start, wake from sleep) it senses its surroundings and LOCATES itself: the node whose
environment (wifi, gateway, volumes, displays, time of day…) matches best becomes its first context.

Memory (GEOY_HOME, default ~/echo-home/memory/geoy/<host>/):
  life.yaml                 born, wakes, the node geoy is at, counters
  journal.jsonl             every graph write, numbered (seq): the source of truth; Memgraph is replayed from it
  trail.jsonl               every move: from, to, trigger, why
  events/YYYY/MM/DD.jsonl   everything sensed (UTC days)
  nodes/n<k>/               node.yaml (goal, plan, progress, …) · trace.jsonl (conversation, actions) · work/
  tools/<name>/             tool.yaml + run.sh | run.py: tools geoy made
  inbox/                    a .txt/.md/.json dropped here is a message geoy senses (`tell`); read ones go to inbox/read/
  seen/                     clip/YYYY/MM/<sha16>.png: images copied to the clipboard (screenshots and image files are
                            seen from their own path) · index.jsonl: what the eye (the multimodal LLM) saw, by sha256
  run/                      geoyd.sock · geoyd.pid · geoyd.log · panes.jsonl
Graph (Memgraph over Bolt, shared with memphia/disp: geoy's nodes are only :Geoy):
  (:Geoy:GeoyNode {gid: "<host>:n42", n, title, kind, status, goal, gist, created, last_visit, visits})
  (:Geoy:GeoyFact {gid: "<host>:f7", text}) · (:Geoy:GeoyTool {gid: "<host>:tool:<name>", doc})
  (:Geoy:GeoyFacet {gid: "facet:wifi:H264", key}) · (:Geoy:GeoyEvent {gid: "<host>:e…", sensor, text})
  MOVED {weight, n, last, trigger} node→node (the trail) · RELATED {weight, kinds, n, last} node→node|fact|tool
  SEEN {weight, n, last} node→facet (where/when it was lived) · ARRIVED event→node · LEARNED node→fact
  MADE / USED node→tool · (:GeoyMeta {host, seq}): how far the journal was replayed
"""
import argparse
import calendar
import hashlib
import json
import math
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

try:
    from neo4j import GraphDatabase  # Memgraph speaks Bolt; the neo4j driver works with it
except ImportError:
    GraphDatabase = None

HERE = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("GEOY_HOST") or (socket.gethostname() or "host").split(".")[0]  # GEOY_HOST: tests
DEFAULT_URI = os.environ.get("GEOY_MEMGRAPH", "bolt://127.0.0.1:7687")
LAUNCHD_LABEL = "com.echo-home.geoy"


def default_home() -> str:
    return os.environ.get("GEOY_HOME") or os.path.join(os.path.expanduser("~/echo-home/memory/geoy"), HOST)


class GeoyError(Exception):
    pass


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- time (UTC, with the year, always)
def utc_now(t: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def parse_utc(s) -> float:
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return float(calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        return 0.0


def when(s) -> str:
    """2026-12-01 08:30Z"""
    t = parse_utc(s) if s else 0
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t)) if t else "?"


def dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec}s"
    if sec < 5400:
        return f"{sec // 60}m"
    if sec < 172800:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m" if sec < 36000 else f"{sec // 3600}h"
    return f"{sec // 86400}d"


def ago(s) -> str:
    t = parse_utc(s) if s else 0
    return dur(time.time() - t) if t else "never"


def day_band(t: Optional[float] = None) -> str:
    """weekday-evening: the part of the user's day. Local hours on purpose (an evening is the user's evening);
    it is a facet, never shown as a time."""
    lt = time.localtime(time.time() if t is None else t)
    part = "night" if lt.tm_hour < 6 else "morning" if lt.tm_hour < 12 else "afternoon" if lt.tm_hour < 18 else "evening"
    return ("weekend" if lt.tm_wday >= 5 else "weekday") + "-" + part


# ---------------------------------------------------------------- text and files
def clip(s, n: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def line1(s, n: int = 200) -> str:
    return clip(re.sub(r"\s+", " ", "" if s is None else str(s)).strip(), n)


def tilde(p) -> str:
    p = str(p or "")
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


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
    except FileNotFoundError:
        return default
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
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
    except FileNotFoundError:
        return


def tail_jsonl(path: str, n: int, chunk: int = 65536) -> List[dict]:
    """The last n records of a JSONL file, read from its end."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            data, pos = b"", size
            while pos > 0 and data.count(b"\n") <= n:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
    except FileNotFoundError:
        return []
    out = []
    for raw in data.split(b"\n")[-(n + 1):]:
        raw = raw.strip()
        if raw:
            try:
                out.append(json.loads(raw.decode("utf-8", "replace")))
            except ValueError:
                pass
    return out[-n:]


_WORD = re.compile(r"\w[\w\-\.]*\w|\w", re.U)
STOP = frozenset("""a an and are as at be been but by can could did do does done for from had has have he her his how
i if in into is it its me my no not of on or our she so than that the their them then there these they this to too
us was we were what when where which who why will with would you your yes ok okay please just also any some all
geoy""".split())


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
    return out


class BM25:
    """A small in-memory BM25 over short texts (node gists, facts, tools, events)."""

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
LABELS = {"node": "GeoyNode", "fact": "GeoyFact", "facet": "GeoyFacet", "tool": "GeoyTool", "event": "GeoyEvent"}
EDGE_TYPES = {"MOVED", "RELATED", "SEEN", "ARRIVED", "LEARNED", "MADE", "USED"}
EDGE_W = {"MOVED": 1.0, "RELATED": 1.5, "LEARNED": 1.0, "MADE": 1.0, "USED": 0.7, "ARRIVED": 0.5, "SEEN": 0.2}


def _clean_props(props: dict) -> dict:
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, (list, tuple)):
            v = [x if isinstance(x, (str, int, float, bool)) else str(x) for x in v]
        elif v is not None and not isinstance(v, (str, int, float, bool)):
            v = str(v)
        out[k] = v
    return out


class Mirror:
    """The whole graph in memory, rebuilt from the journal at start: geoy works with or without Memgraph."""

    def __init__(self):
        self.nodes: Dict[str, dict] = {}
        self.out: Dict[str, Dict[tuple, dict]] = defaultdict(dict)
        self.inn: Dict[str, Dict[tuple, dict]] = defaultdict(dict)

    def apply(self, op: dict):
        o = op.get("op")
        if o == "node":
            n = self.nodes.setdefault(op["gid"], {})
            n["_k"] = op.get("kind", "node")
            for k, v in (op.get("props") or {}).items():
                if v is None:
                    n.pop(k, None)
                else:
                    n[k] = v
        elif o in ("edge", "bump"):
            a, b, t = op.get("a"), op.get("b"), op.get("type")
            if a not in self.nodes or b not in self.nodes:
                return  # as Memgraph's MATCH: an edge needs both ends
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
        """Nodes, facts and tools around gid (facets and events are not hops): (gid, score, why)."""
        skip = ("facet", "event")

        def w(t, p):
            return float(p.get("weight") or p.get("n") or 1.0) * EDGE_W.get(t, 1.0)

        out: Dict[str, float] = defaultdict(float)
        why: Dict[str, str] = {}
        for m, t, p, _ in self.adj(gid):
            if self.kind(m) in skip or m == gid:
                continue
            w1 = w(t, p)
            out[m] += w1
            why.setdefault(m, t.lower())
            if hops < 2:
                continue
            for b, t2, p2, _ in self.adj(m):
                if b == gid or self.kind(b) in skip:
                    continue
                out[b] += 0.5 * math.sqrt(w1 * w(t2, p2))
                why.setdefault(b, "2-hop")
        return [(g, round(s, 3), why[g]) for g, s in sorted(out.items(), key=lambda kv: -kv[1])[:limit]]


class Memgraph:
    """geoy's graph replayed into Memgraph (bolt): MERGE by gid, so a replay is idempotent."""

    def __init__(self, uri: str, user: str = "", password: str = ""):
        self.uri, self.user, self.password = uri, user, password
        self.driver = None
        self.error = "not connected yet"
        self.seq = -1  # how far Memgraph has the journal (GeoyMeta.seq); -1 = unknown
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
            d = GraphDatabase.driver(self.uri, auth=(self.user, self.password) if self.user else None,
                                     connection_timeout=3, max_transaction_retry_time=5)
            d.verify_connectivity()
            self.driver = d
            for q in ("CREATE INDEX ON :Geoy(gid);", "CREATE INDEX ON :GeoyMeta(host);"):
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
        rows = self.run("MATCH (m:GeoyMeta {host: $h}) RETURN m.seq AS seq", h=HOST)
        return int(rows[0]["seq"] or 0) if rows else 0

    @staticmethod
    def _shape(op: dict):
        o = op["op"]
        if o == "node":
            label = LABELS.get(op.get("kind"), "GeoyNode")
            q = f"UNWIND $rows AS r MERGE (n:Geoy {{gid: r.gid}}) SET n:{label} SET n += r.props"
            return (o, label), q, {"gid": op["gid"], "props": _clean_props(op.get("props"))}
        t = op.get("type")
        if t not in EDGE_TYPES:
            raise GeoyError(f"unknown edge type {t!r}")
        head = f"UNWIND $rows AS r MATCH (a:Geoy {{gid: r.a}}) MATCH (b:Geoy {{gid: r.b}}) MERGE (a)-[e:{t}]->(b) "
        row = {"a": op["a"], "b": op["b"], "props": _clean_props(op.get("props"))}
        if o == "edge":
            return (o, t), head + "SET e += r.props", row
        row.update(w=float(op.get("w", 1.0)), k=str(op.get("k") or ""))
        q = head + ("SET e.weight = coalesce(e.weight, 0.0) + r.w, e.n = coalesce(e.n, 0) + 1, "
                    "e.kinds = CASE WHEN r.k = '' OR r.k IN coalesce(e.kinds, []) THEN coalesce(e.kinds, []) "
                    "ELSE coalesce(e.kinds, []) + [r.k] END SET e += r.props")
        return (o, t), q, row

    def push(self, ops: List[dict]):
        """Ops in journal order: consecutive ops of one shape go in one UNWIND; one transaction; then GeoyMeta."""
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
            tx.run("MERGE (m:GeoyMeta {host: $h}) SET m.seq = $seq, m.updated = $ts", h=HOST, seq=last,
                   ts=utc_now()).consume()

        with self.lock:
            with self.driver.session() as s:
                s.execute_write(work)
        self.seq = last

    def neighbors(self, gid: str, limit: int = 20) -> List[Tuple[str, float, str]]:
        rows = self.run(
            "MATCH (a:Geoy {gid: $g})-[e1]-(m:Geoy) WHERE NOT m:GeoyFacet AND NOT m:GeoyEvent "
            "OPTIONAL MATCH (m)-[e2]-(b:Geoy) WHERE NOT b:GeoyFacet AND NOT b:GeoyEvent AND b.gid <> $g "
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

    def stats(self) -> dict:
        rows = self.run("MATCH (n:Geoy) WHERE n.gid STARTS WITH $p OR n:GeoyFacet RETURN count(n) AS n", p=HOST + ":")
        return {"nodes": rows[0]["n"] if rows else 0}


class Graph:
    """Every write goes to journal.jsonl (numbered), the in-memory mirror, and Memgraph when it is in step."""

    def __init__(self, home: str, uri: Optional[str] = None):
        self.path = os.path.join(home, "journal.jsonl")
        self.lock = threading.RLock()
        self.m = Mirror()
        self.seq = 0
        self.version = 0
        for op in read_jsonl(self.path):
            self.m.apply(op)
            self.seq = max(self.seq, int(op.get("seq") or 0))
        self.mg = Memgraph(uri) if uri else None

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

    def node(self, label_kind: str, gid: str, **props):
        cur = self.m.nodes.get(gid)
        if cur is not None and cur.get("_k") == label_kind and all(cur.get(k) == v for k, v in props.items()):
            return  # nothing new
        self.write({"op": "node", "kind": label_kind, "gid": gid, "props": props})

    def edge(self, _a: str, _t: str, _b: str, **props):
        self.write({"op": "edge", "a": _a, "type": _t, "b": _b, "props": props})

    def bump(self, _a: str, _t: str, _b: str, _w: float = 1.0, _kind: str = "", **props):
        self.write({"op": "bump", "a": _a, "type": _t, "b": _b, "w": float(_w), "k": _kind, "props": props})

    def get(self, gid: str) -> dict:
        return self.m.nodes.get(gid) or {}

    def sync(self) -> str:
        """Bring Memgraph up to the journal (replays what it misses; a wiped database gets everything)."""
        mg = self.mg
        if not mg:
            return "memgraph off (--no-memgraph)"
        if not mg.up and not mg.connect():
            return f"memgraph {mg.error}"
        try:
            with self.lock:
                ms = mg.meta_seq()
                if ms > self.seq:  # Memgraph knows a longer journal than ours: replay ours from scratch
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

    def mg_state(self) -> str:
        if not self.mg:
            return "off"
        if not self.mg.up:
            return "down"
        return "up" if self.mg.seq == self.seq else "sync"


# ---------------------------------------------------------------- memory
ICON = {"user": "🗣", "eye": "👁", "clipboard": "📋", "screen": "📸", "files": "📁", "net": "📶", "device": "🔌", "apps": "🪟",
        "notify": "🔔", "clock": "🕰", "presence": "👤", "power": "🔋", "inbox": "📨", "geoy": "🌱", "llm": "⚡"}
PLAN_MARK = {"done": "✔", "doing": "●", "todo": "○", "blocked": "✘", "skip": "–"}
STATUSES = ("open", "working", "waiting", "paused", "done", "dormant")


def event_line(ev: dict, n: int = 160) -> str:
    return f"{ICON.get(ev.get('sensor'), '·')} {line1(ev.get('text'), n)}"


class Memory:
    def __init__(self, home: Optional[str] = None, uri: Optional[str] = DEFAULT_URI):
        self.home = os.path.abspath(os.path.expanduser(home or default_home()))
        for d in ("nodes", "tools", "events", "inbox", "run"):
            os.makedirs(os.path.join(self.home, d), exist_ok=True)
        self.lock = threading.RLock()
        self.life_path = os.path.join(self.home, "life.yaml")
        self.life = load_yaml(self.life_path, None)
        self.newborn = not isinstance(self.life, dict) or not self.life.get("born")
        if self.newborn:
            self.life = {"name": "geoy", "host": HOST, "born": utc_now(), "wakes": 0, "here": None,
                         "seq": {"node": 0, "fact": 0, "event": 0}, "last_alive": None, "last_boot": None}
            self.save_life()
        self.life.setdefault("seq", {}).setdefault("event", 0)
        self.graph = Graph(self.home, uri)
        self._index = None
        self._index_v = -1
        self._cards: Dict[int, dict] = {}

    # ----- life
    def save_life(self):
        with self.lock:
            save_yaml(self.life_path, self.life)

    def next_id(self, kind: str) -> int:
        with self.lock:
            self.life["seq"][kind] = int(self.life["seq"].get(kind) or 0) + 1
            self.save_life()
            return self.life["seq"][kind]

    @property
    def here(self) -> Optional[int]:
        h = self.life.get("here")
        return int(h) if h else None

    def path(self, *parts) -> str:
        return os.path.join(self.home, *parts)

    # ----- nodes
    @staticmethod
    def gid(n: int) -> str:
        return f"{HOST}:n{int(n)}"

    @staticmethod
    def n_of(gid: str) -> Optional[int]:
        m = re.match(r"^.+:n(\d+)$", gid or "")
        return int(m.group(1)) if m else None

    def node_dir(self, n: int) -> str:
        return self.path("nodes", f"n{int(n)}")

    def work_dir(self, n: int) -> str:
        d = os.path.join(self.node_dir(n), "work")
        os.makedirs(d, exist_ok=True)
        return d

    def exists(self, n) -> bool:
        try:
            return os.path.isfile(os.path.join(self.node_dir(int(n)), "node.yaml"))
        except (TypeError, ValueError):
            return False

    def card(self, n: int) -> dict:
        n = int(n)
        with self.lock:
            c = self._cards.get(n)
            if c is None:
                c = load_yaml(os.path.join(self.node_dir(n), "node.yaml"), None)
                if not isinstance(c, dict):
                    raise GeoyError(f"no node #{n}")
                self._cards[n] = c
            return c

    def nodes(self) -> List[int]:
        out = []
        for name in os.listdir(self.path("nodes")):
            m = re.match(r"^n(\d+)$", name)
            if m and os.path.isfile(os.path.join(self.path("nodes"), name, "node.yaml")):
                out.append(int(m.group(1)))
        return sorted(out)

    @staticmethod
    def gist(c: dict) -> str:
        parts = []
        if c.get("summary"):
            parts.append(c["summary"])
        for s in (c.get("plan") or [])[:8]:
            parts.append(f"{PLAN_MARK.get(s.get('status'), '○')} {s.get('text')}")
        for p in (c.get("progress") or [])[-2:]:
            parts.append(re.sub(r"^\S+Z\s+", "", str(p)))
        return clip(" · ".join(line1(x, 200) for x in parts), 700)

    def save(self, c: dict):
        with self.lock:
            c["updated"] = utc_now()
            self._cards[int(c["n"])] = c
            save_yaml(os.path.join(self.node_dir(c["n"]), "node.yaml"), c)
            self.graph.node("node", c["gid"], n=int(c["n"]), host=HOST, title=clip(c.get("title"), 160),
                            kind=c.get("kind"), status=c.get("status"), goal=clip(c.get("goal"), 400),
                            gist=self.gist(c), created=c.get("created"), last_visit=c.get("last_visit"),
                            visits=int(c.get("visits") or 0))

    def new_node(self, kind: str, title: str, goal: str = "", from_n: Optional[int] = None, trigger: str = "",
                 facets: Optional[Dict[str, float]] = None, origin: str = "") -> dict:
        n = self.next_id("node")
        now = utc_now()
        c = {"n": n, "gid": self.gid(n), "kind": kind, "title": line1(title, 120) or f"node {n}", "goal": goal,
             "status": "open", "origin": origin or kind, "created": now, "updated": now, "from": from_n,
             "trigger": trigger, "visits": 0, "last_visit": now, "cycles": 0, "auto_left": None,
             "plan": [], "progress": [], "summary": "", "arrived": [], "made": [], "last_user": None}
        os.makedirs(os.path.join(self.node_dir(n), "work"), exist_ok=True)
        self.save(c)
        if facets:
            self.see(n, facets)
        return c

    def move(self, to: int, trigger: str, why: str = "") -> Optional[int]:
        """geoy moves to node #to (MOVED from where it is). Returns the node it left."""
        with self.lock:
            frm = self.here
            c = self.card(to)
            c["visits"] = int(c.get("visits") or 0) + 1
            c["last_visit"] = utc_now()
            if c.get("status") == "dormant":
                c["status"] = "open"
            self.save(c)
            if frm and frm != to and self.exists(frm):
                self.graph.bump(self.gid(frm), "MOVED", self.gid(to), 1.0, trigger, last=utc_now(), trigger=trigger)
            append_jsonl(self.path("trail.jsonl"), {"ts": utc_now(), "from": frm, "to": to, "trigger": trigger,
                                                     "why": line1(why, 200)})
            self.life["here"] = to
            self.save_life()
            return frm

    def trail(self, k: int = 20) -> List[dict]:
        return tail_jsonl(self.path("trail.jsonl"), k)

    def trace(self, n: int, rec: dict):
        rec = {"ts": utc_now(), **rec}
        append_jsonl(os.path.join(self.node_dir(n), "trace.jsonl"), rec)
        if rec.get("k") == "user":
            c = self.card(n)
            c["last_user"] = rec["ts"]

    def read_trace(self, n: int, kinds=None, limit: int = 40) -> List[dict]:
        recs = tail_jsonl(os.path.join(self.node_dir(n), "trace.jsonl"), max(limit * 4, 200))
        if kinds:
            recs = [r for r in recs if r.get("k") in kinds]
        return recs[-limit:]

    def conversation(self, n: int, limit: int = 8, chars: int = 600) -> List[str]:
        out = []
        for r in self.read_trace(n, ("user", "geoy"), limit):
            who = "user" if r["k"] == "user" else "geoy"
            out.append(f"{who}: {clip(r.get('text'), chars)}")
        return out

    def node_line(self, n: int, width: int = 90) -> str:
        try:
            c = self.card(n)
        except GeoyError:
            return f"#{n} (gone)"
        return f"#{n} {clip(c.get('title'), width)}"

    def open_nodes(self, limit: int = 12) -> List[dict]:
        """Nodes whose plan is not finished, most recent first."""
        out = []
        for n in reversed(self.nodes()):
            try:
                c = self.card(n)
            except GeoyError:
                continue
            todo = [s for s in c.get("plan") or [] if s.get("status") in ("todo", "doing", "blocked")]
            if todo and c.get("status") not in ("done", "dormant"):
                out.append(c)
            if len(out) >= limit:
                break
        return out

    def progress(self, n: int, text: str):
        c = self.card(n)
        c.setdefault("progress", []).append(f"{utc_now()} {line1(text, 600)}")
        c["progress"] = c["progress"][-30:]
        self.save(c)

    # ----- events
    def new_event_id(self) -> str:
        return f"e{self.next_id('event')}"

    def log_event(self, ev: dict):
        t = parse_utc(ev.get("ts")) or time.time()
        g = time.gmtime(t)
        append_jsonl(self.path("events", f"{g.tm_year:04d}", f"{g.tm_mon:02d}", f"{g.tm_mday:02d}.jsonl"), ev)

    def events(self, limit: int = 30, sensor: str = "", query: str = "", days: int = 3) -> List[dict]:
        out: List[dict] = []
        q = set(terms(query)) if query else None
        for d in range(days):
            g = time.gmtime(time.time() - 86400 * d)
            path = self.path("events", f"{g.tm_year:04d}", f"{g.tm_mon:02d}", f"{g.tm_mday:02d}.jsonl")
            recs = tail_jsonl(path, 4000) if (q or sensor) else tail_jsonl(path, limit)
            for ev in reversed(recs):
                if sensor and ev.get("sensor") != sensor:
                    continue
                if q and not (q & set(terms(ev.get("text", "") + " " + json.dumps(ev.get("data") or {})))):
                    continue
                out.append(ev)
                if len(out) >= limit:
                    return list(reversed(out))
        return list(reversed(out))

    def attach(self, n: int, ev: dict):
        """An event that came to node #n: in its card, and as (:GeoyEvent)-[:ARRIVED]->(node)."""
        c = self.card(n)
        d = ev.get("data") or {}
        entry = {"id": ev.get("id"), "ts": ev.get("ts"), "sensor": ev.get("sensor"), "kind": ev.get("kind"),
                 "text": line1(ev.get("text"), 300)}
        if d.get("seen"):  # an image the eye described
            entry.update(seen=clip(d["seen"], 1500), image=d.get("image"))
        c.setdefault("arrived", []).append(entry)
        c["arrived"] = c["arrived"][-40:]
        self.save(c)
        eg = f"{HOST}:{ev.get('id')}"
        self.graph.node("event", eg, sensor=ev.get("sensor"), kind=ev.get("kind"), text=line1(ev.get("text"), 300),
                        ts=ev.get("ts"), seen=clip(d.get("seen"), 1200) if d.get("seen") else None,
                        image=d.get("image"))
        self.graph.edge(eg, "ARRIVED", c["gid"], ts=ev.get("ts"))

    # ----- facets: where and when a node was lived
    def see(self, n: int, facets: Dict[str, float]):
        g = self.gid(n)
        for key, w in sorted(facets.items()):
            fg = "facet:" + key
            if fg not in self.graph.m.nodes:
                self.graph.node("facet", fg, key=key, kind=key.split(":", 1)[0])
            self.graph.bump(g, "SEEN", fg, 1.0, "", last=utc_now(), w=float(w))

    def locate(self, facets: Dict[str, float]) -> Tuple[Optional[int], float, List[str]]:
        """The node whose lived environment is most like these facets: cosine of idf-weighted facet vectors, then
        recency, and the node geoy fell asleep at (same surroundings → it wakes where it was).
        Returns (n, score, shared facet keys)."""
        m = self.graph.m
        node_gids = [g for g, p in m.nodes.items() if p.get("_k") == "node" and p.get("host") == HOST]
        if not node_gids:
            return None, 0.0, []
        total = len(node_gids)
        idf: Dict[str, float] = {}

        def idf_of(fg):
            if fg not in idf:
                df = sum(1 for (t, _a) in m.inn.get(fg, {}) if t == "SEEN")
                idf[fg] = math.log(1 + total / (1 + df))
            return idf[fg]

        q = {"facet:" + k: w * idf_of("facet:" + k) for k, w in facets.items()}
        qn = math.sqrt(sum(v * v for v in q.values())) or 1.0
        here = self.gid(self.here) if self.here else None
        best, best_s, best_shared = None, -1.0, []
        for g in node_gids:
            vec, shared = {}, []
            for (t, fg), p in m.out.get(g, {}).items():
                if t == "SEEN":
                    vec[fg] = float(p.get("w") or 1.0) * idf_of(fg)
            nn = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            dot = 0.0
            for fg, v in q.items():
                if fg in vec:
                    dot += v * vec[fg]
                    shared.append(fg[6:])
            p = m.nodes[g]
            age_h = (time.time() - parse_utc(p.get("last_visit"))) / 3600 if p.get("last_visit") else 1e6
            s = 0.65 * dot / (qn * nn) + 0.2 * math.exp(-age_h / 12) + 0.02 * math.log1p(float(p.get("visits") or 0))
            if g == here:
                s += 0.15
            if p.get("status") == "dormant":
                s -= 0.1
            if s > best_s:
                best, best_s, best_shared = g, s, shared
        return self.n_of(best), round(best_s, 3), best_shared

    # ----- facts
    def remember(self, n: Optional[int], text: str, tags: Optional[List[str]] = None) -> str:
        k = self.next_id("fact")
        g = f"{HOST}:f{k}"
        self.graph.node("fact", g, text=clip(text, 1000), ts=utc_now(), n=int(n or 0), tags=list(tags or []))
        if n:
            self.graph.edge(self.gid(n), "LEARNED", g, ts=utc_now())
            c = self.card(n)
            c.setdefault("made", []).append(f"fact f{k}")
            self.save(c)
        return f"f{k}"

    def facts(self, query: str = "", limit: int = 30) -> List[Tuple[str, dict]]:
        items = [(g, p) for g, p in self.graph.m.nodes.items() if p.get("_k") == "fact" and g.startswith(HOST + ":")]
        if query:
            hits = dict(self.index().search(query, 200, keep=lambda key: key.startswith(HOST + ":f")))
            items = sorted([x for x in items if x[0] in hits], key=lambda x: -hits[x[0]])
        else:
            items.sort(key=lambda x: x[1].get("ts") or "")
            items = items[::-1]
        return items[:limit]

    # ----- tools
    def tool_dir(self, name: str) -> str:
        return self.path("tools", name)

    def tools(self) -> List[dict]:
        out = []
        for name in sorted(os.listdir(self.path("tools"))):
            t = load_yaml(os.path.join(self.tool_dir(name), "tool.yaml"), None)
            if isinstance(t, dict):
                out.append(t)
        return out

    def tool(self, name: str) -> Optional[dict]:
        t = load_yaml(os.path.join(self.tool_dir(name), "tool.yaml"), None)
        return t if isinstance(t, dict) else None

    def tool_save(self, n: Optional[int], name: str, lang: str, code: str, doc: str) -> dict:
        if not re.match(r"^[a-z][a-z0-9_\-]{0,40}$", name or ""):
            raise GeoyError("a tool name is lowercase letters, digits, - or _ (max 41)")
        lang = "python" if str(lang).lower().startswith("py") else "sh"
        d = self.tool_dir(name)
        os.makedirs(d, exist_ok=True)
        old = self.tool(name) or {}
        file = "run.py" if lang == "python" else "run.sh"
        for f in ("run.py", "run.sh"):
            if f != file and os.path.exists(os.path.join(d, f)):
                os.remove(os.path.join(d, f))
        body = code if code.endswith("\n") else code + "\n"
        if lang == "sh" and not body.startswith("#!"):
            body = "#!/bin/sh\n" + body
        atomic_write(os.path.join(d, file), body)
        os.chmod(os.path.join(d, file), 0o755)
        t = {"name": name, "lang": lang, "file": file, "doc": line1(doc, 300), "created": old.get("created") or utc_now(),
             "updated": utc_now(), "node": n, "runs": int(old.get("runs") or 0), "ok": int(old.get("ok") or 0),
             "versions": int(old.get("versions") or 0) + 1}
        save_yaml(os.path.join(d, "tool.yaml"), t)
        g = f"{HOST}:tool:{name}"
        self.graph.node("tool", g, name=name, doc=t["doc"], lang=lang)
        if n:
            self.graph.edge(self.gid(n), "MADE", g, ts=utc_now())
            c = self.card(n)
            if f"tool {name}" not in c.setdefault("made", []):
                c["made"].append(f"tool {name}")
            self.save(c)
        return t

    def tool_ran(self, n: Optional[int], name: str, ok: bool):
        t = self.tool(name)
        if not t:
            return
        t["runs"] = int(t.get("runs") or 0) + 1
        t["ok"] = int(t.get("ok") or 0) + (1 if ok else 0)
        t["last_run"] = utc_now()
        save_yaml(os.path.join(self.tool_dir(name), "tool.yaml"), t)
        if n:
            self.graph.bump(self.gid(n), "USED", f"{HOST}:tool:{name}", 1.0, "run", last=utc_now())

    # ----- recall: words (BM25) + the graph around here, fused (RRF)
    def index(self) -> BM25:
        with self.lock:
            if self._index is not None and self._index_v == self.graph.version:
                return self._index
            ix = BM25()
            for g, p in list(self.graph.m.nodes.items()):
                k = p.get("_k")
                if k == "node":
                    ix.add(g, f"{p.get('title', '')} {p.get('goal', '')} {p.get('gist', '')}")
                elif k == "fact":
                    ix.add(g, p.get("text", "") + " " + " ".join(p.get("tags") or []))
                elif k == "tool":
                    ix.add(g, f"{p.get('name', '')} {p.get('doc', '')}")
                elif k == "event":
                    ix.add(g, p.get("text", "") + " " + (p.get("seen") or ""))
            self._index, self._index_v = ix, self.graph.version
            return ix

    def describe(self, g: str, width: int = 200) -> str:
        p = self.graph.get(g)
        k = p.get("_k")
        if k == "node":
            st = p.get("status") or "?"
            return (f"#{p.get('n')} \"{clip(p.get('title'), 80)}\" ({st}, {when(p.get('last_visit'))})"
                    + (f": {clip(p.get('gist') or p.get('goal'), width)}" if (p.get("gist") or p.get("goal")) else ""))
        if k == "fact":
            src = f" (from #{p.get('n')})" if p.get("n") else ""
            return f"fact {g.split(':')[-1]}: {clip(p.get('text'), width)}{src}"
        if k == "tool":
            return f"tool {p.get('name')}: {clip(p.get('doc'), width)}"
        if k == "event":
            to = [self.n_of(b) for (t, b) in self.graph.m.out.get(g, {}) if t == "ARRIVED"]
            at = f" (at #{to[0]})" if to and to[0] else ""
            return f"event {when(p.get('ts'))} {p.get('sensor')}: {clip(p.get('text'), width)}{at}"
        return g

    def recall(self, query: str, here: Optional[int] = None, k: int = 8, exclude=(), kinds=None) -> List[dict]:
        ix = self.index()
        excl = set(exclude)
        if here:
            excl.add(self.gid(here))

        def ok(g):
            if g in excl:
                return False
            if kinds and self.graph.m.kind(g) not in kinds:
                return False
            return g.startswith(HOST + ":") or g.startswith("facet:")

        lex = [g for g, _ in ix.search(query, 40, keep=ok)] if query else []
        graph_rank, src = [], ""
        if here:
            nb, src = self.graph.neighbors(self.gid(here), 30)
            graph_rank = [g for g, _, _ in nb if ok(g)]
            why_graph = {g: w for g, _, w in nb}
        else:
            why_graph = {}
        fused: Dict[str, float] = defaultdict(float)
        for rank, g in enumerate(lex):
            fused[g] += 1.0 / (60 + rank)
        for rank, g in enumerate(graph_rank):
            fused[g] += 0.8 / (60 + rank)
        lex_set = set(lex[:15])
        out = []
        for g, s in sorted(fused.items(), key=lambda kv: -kv[1])[:k]:
            why = []
            if g in lex_set:
                why.append("words")
            if g in why_graph:
                why.append(why_graph[g])
            out.append({"gid": g, "kind": self.graph.m.kind(g), "n": self.n_of(g), "score": round(s * 100, 2),
                        "why": "+".join(why) or "?", "line": self.describe(g), "src": src})
        return out

    def relate(self, a: int, b_gid: str, w: float, kind: str):
        if not b_gid or b_gid == self.gid(a) or b_gid not in self.graph.m.nodes:
            return
        self.graph.bump(self.gid(a), "RELATED", b_gid, w, kind, last=utc_now())

    # ----- counts
    def counts(self) -> dict:
        c = Counter(p.get("_k") for g, p in self.graph.m.nodes.items() if g.startswith(HOST + ":") or g.startswith("facet:"))
        return {"nodes": c.get("node", 0), "facts": c.get("fact", 0), "tools": c.get("tool", 0),
                "events": c.get("event", 0), "facets": c.get("facet", 0)}


# ---------------------------------------------------------------- daemon helpers (shared with the TUI and the shell)
def sock_path(home: str) -> str:
    """<home>/run/geoyd.sock, or a short one in /tmp when that is too long for AF_UNIX (104 bytes on macOS);
    geoyd writes the one it uses to <home>/run/geoyd.sockpath."""
    p = os.path.join(home, "run", "geoyd.sock")
    if len(p.encode()) < 100:
        return p
    return f"/tmp/geoy-{os.getuid()}-{hashlib.sha256(home.encode()).hexdigest()[:12]}.sock"


def find_sock(home: str) -> str:
    try:
        p = open(os.path.join(home, "run", "geoyd.sockpath")).read().strip()
        if p:
            return p
    except OSError:
        pass
    return sock_path(home)


def daemon_pid(home: str) -> Optional[int]:
    try:
        pid = int(open(os.path.join(home, "run", "geoyd.pid")).read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def tell(home: str, text: str, sender: str = "shell", kind: str = "message") -> str:
    """Drop a message into geoy's inbox (geoy senses it within seconds)."""
    name = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}-{sender}.json"
    path = os.path.join(home, "inbox", name)
    atomic_write(path, json.dumps({"from": sender, "kind": kind, "text": text, "ts": utc_now()}, ensure_ascii=False))
    return path


def launchd_plist(python: str, args: List[str], home: str) -> str:
    env = {"PATH": ":".join([os.path.expanduser("~/.local/bin"), "/usr/local/bin", "/opt/homebrew/bin", "/usr/bin",
                             "/bin", "/usr/sbin", "/sbin"]), "PYTHONIOENCODING": "utf-8", "GEOY_HOME": home}
    d = {"Label": LAUNCHD_LABEL, "ProgramArguments": [python, "-u", os.path.join(HERE, "geoyd.py")] + args,
         "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30, "ProcessType": "Background",
         "WorkingDirectory": home, "EnvironmentVariables": env,
         "StandardOutPath": os.path.join(home, "run", "launchd.log"),
         "StandardErrorPath": os.path.join(home, "run", "launchd.log")}
    return plistlib.dumps(d).decode()


# ---------------------------------------------------------------- shell
def _print_node(mem: Memory, n: int, trace: int):
    c = mem.card(n)
    print(f"#{n} {c.get('title')}  [{c.get('kind')} · {c.get('status')}]  created {when(c.get('created'))} · "
          f"visits {c.get('visits')} · cycles {c.get('cycles')} · from #{c.get('from') or '-'} ({c.get('trigger') or '-'})")
    if c.get("goal"):
        print("goal:", c["goal"])
    for i, s in enumerate(c.get("plan") or [], 1):
        print(f"  {PLAN_MARK.get(s.get('status'), '○')} {i}. {s.get('text')}" + (f"  — {s['note']}" if s.get("note") else ""))
    for p in (c.get("progress") or [])[-8:]:
        print("  ·", p)
    if c.get("summary"):
        print("summary:", c["summary"])
    for a in (c.get("arrived") or [])[-10:]:
        print(f"  ⇢ {when(a.get('ts'))} {event_line(a)}")
    if c.get("made"):
        print("made:", ", ".join(c["made"]))
    print("work:", tilde(mem.work_dir(n)))
    for r in mem.read_trace(n, None, trace):
        k = r.get("k")
        if k in ("user", "geoy"):
            print(f"  {when(r['ts'])} {k}: {clip(r.get('text'), 300)}")
        elif k == "act":
            print(f"  {when(r['ts'])} ⚙ {json.dumps(r.get('a'), ensure_ascii=False)[:160]} → {line1(r.get('r'), 120)}")
        elif k == "cycle":
            print(f"  {when(r['ts'])} ⟳ cycle {r.get('cycle')} {r.get('end') or 'start'} ({r.get('origin')})")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="geoy_core.py", description="geoy's memory from the shell")
    ap.add_argument("--memory", default=None, help=f"geoy's home (default {tilde(default_home())}; GEOY_HOME)")
    ap.add_argument("--memgraph", default=DEFAULT_URI, help="bolt URI ('' = none)")
    ap.add_argument("cmd", nargs="?", default="status")
    ap.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    home = os.path.abspath(os.path.expanduser(a.memory or default_home()))
    cmd, rest = a.cmd, a.rest
    if cmd in ("help", "-h"):
        print("""geoy_core.py [--memory DIR] [--memgraph URI] <command>
  status                 life, counts, where geoy is, the daemon, Memgraph
  nodes [words]          nodes (latest first) or those matching words
  node <n> [--trace N]   one node: goal, plan, progress, arrivals, conversation
  trail [N]              the last moves
  open                   nodes whose plan is not finished
  facts [words]          what geoy remembers · tools · events [--sensor S] [words]
  recall <words> [--at N]  what geoy's recall finds (words + graph around node N)
  locate                 sense now and say which node geoy would wake at (moves nothing)
  sync                   replay the journal into Memgraph
  tell <text> [--from NAME]   a message into geoy's inbox
  install [geoyd args…] / uninstall    start geoyd at login (macOS launchd: ~/Library/LaunchAgents)""")
        return 0
    if cmd == "tell":
        sender = "shell"
        if "--from" in rest:
            i = rest.index("--from")
            sender = rest[i + 1] if i + 1 < len(rest) else sender
            rest = rest[:i] + rest[i + 2:]
        print(tell(home, " ".join(rest), sender))
        return 0
    if cmd == "install":
        if sys.platform != "darwin":
            print("install: macOS launchd only (on Linux use a systemd --user unit running geoyd.py)")
            return 1
        dst = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
        args = rest or ["--port", os.environ.get("LMSH_PORT") or "8080"]
        atomic_write(dst, launchd_plist(sys.executable, args + ["--memory", home], home))
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", dst], capture_output=True, text=True)
        print(f"wrote {tilde(dst)}; launchctl bootstrap: {'ok' if r.returncode == 0 else r.stderr.strip()}")
        return r.returncode
    if cmd == "uninstall":
        dst = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], capture_output=True)
        if os.path.exists(dst):
            os.remove(dst)
        print(f"removed {tilde(dst)} (geoyd no longer starts at login)")
        return 0
    if not os.path.exists(os.path.join(home, "life.yaml")):
        print(f"geoy was never born here ({tilde(home)}): start geoyd.py first")
        return 1
    mem = Memory(home, a.memgraph or None)
    if cmd == "status":
        L = mem.life
        pid = daemon_pid(home)
        print(f"geoy · born {when(L.get('born'))} on {L.get('host')} · {L.get('wakes')} wakes · last alive "
              f"{when(L.get('last_alive'))}")
        print(f"here: {mem.node_line(mem.here) if mem.here else '-'} · " + " · ".join(f"{v} {k}" for k, v in mem.counts().items()))
        print(f"daemon: {'alive (pid %d)' % pid if pid else 'not running'} · journal seq {mem.graph.seq} · home {tilde(home)}")
        if mem.graph.mg:
            print(mem.graph.sync() if mem.graph.mg.connect() else f"memgraph {mem.graph.mg.error}")
    elif cmd == "nodes":
        q = " ".join(rest)
        ns = mem.nodes()
        if q:
            hits = mem.recall(q, None, 30, kinds={"node"})
            ns = [h["n"] for h in hits if h["n"]]
        else:
            ns = list(reversed(ns))[:40]
        for n in ns:
            c = mem.card(n)
            mark = "●" if n == mem.here else " "
            print(f"{mark} #{n:<4} {c.get('status', ''):8} {when(c.get('last_visit'))}  {clip(c.get('title'), 80)}")
    elif cmd == "node":
        if not rest:
            print("node <n>")
            return 1
        tr = int(rest[rest.index("--trace") + 1]) if "--trace" in rest else 20
        _print_node(mem, int(rest[0].lstrip("#n")), tr)
    elif cmd == "trail":
        for t in mem.trail(int(rest[0]) if rest else 20):
            print(f"{when(t['ts'])}  #{t.get('from') or '-'} → #{t['to']}  {t.get('trigger')}  {t.get('why') or ''}")
    elif cmd == "open":
        for c in mem.open_nodes(30):
            plan = c.get("plan") or []
            done = sum(1 for s in plan if s.get("status") == "done")
            print(f"#{c['n']:<4} {c.get('status'):8} {done}/{len(plan)}  {clip(c.get('title'), 80)}")
    elif cmd == "facts":
        for g, p in mem.facts(" ".join(rest), 50):
            print(f"{g.split(':')[-1]:>5}  {when(p.get('ts'))}  #{p.get('n')}  {clip(p.get('text'), 140)}")
    elif cmd == "tools":
        for t in mem.tools():
            print(f"{t['name']:<20} {t['lang']:<6} runs {t.get('runs', 0)} ok {t.get('ok', 0)}  {t.get('doc')}")
    elif cmd == "events":
        sensor = ""
        if "--sensor" in rest:
            i = rest.index("--sensor")
            sensor = rest[i + 1]
            rest = rest[:i] + rest[i + 2:]
        for ev in mem.events(40, sensor, " ".join(rest)):
            print(f"{when(ev.get('ts'))}  {ev.get('sal', 0)}  {event_line(ev, 140)}")
    elif cmd == "recall":
        at = None
        if "--at" in rest:
            i = rest.index("--at")
            at = int(rest[i + 1].lstrip("#n"))
            rest = rest[:i] + rest[i + 2:]
        if mem.graph.mg:
            mem.graph.sync()
        for h in mem.recall(" ".join(rest), at, 12):
            print(f"{h['score']:6.2f} {h['why']:<14} {h['line']}")
    elif cmd == "locate":
        import geoy_sense
        facets, env = geoy_sense.snapshot(geoy_sense.make_sensors(mem.home))
        n, s, shared = mem.locate(facets)
        print("env:", " · ".join(env))
        print("facets:", ", ".join(f"{k}({v})" for k, v in sorted(facets.items())))
        print(f"would wake at: {mem.node_line(n) if n else '(a new birth node)'} · score {s} · shared {', '.join(shared)}")
    elif cmd == "sync":
        print(mem.graph.sync())
    else:
        print(f"unknown command {cmd!r} (help)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
