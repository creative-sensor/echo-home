"""
disp_recall: disp's long-term recall — what it has seen and learnt about every image, found again just in time.

Two memories, searched together:
  gddr9b   the detail, per image (disp_map.py): map elements and text blocks, captions, summaries, questions answered,
           findings, deep looks. Searched here with BM25 over small documents, so a hit points at one element / one
           answer, not at a whole image.
  memgraph the associations, in the Memgraph graph memphia also uses (Bolt, --memgraph-uri). disp owns only its own
           nodes, all labelled :DispMemory (text index disp_memory_text):
             (:DispMemory:DispImage   {mid:"img:<sha>",  sha, name, text})     an image: caption, summary, topics
             (:DispMemory:DispNote    {mid:"note:<sha>:<kind>:<h>", sha, kind, text, ts})   qa | finding | look
             (:DispMemory:DispConcept {mid:"concept:<term>", name, text})       a salient term, topic or short label
           linked like memphia's :Uvian entries: [:RELATED {weight, kinds}] stored once per pair, used undirected.

Recall (search): the query is matched in both texts (gddr9b BM25, Memgraph's text index), the image in focus and the
hits seed a spreading activation over RELATED (2 hops, weight-normalised, hub-damped), and the three rankings are fused
(reciprocal rank fusion). The top items come back as short lines with where they come from: [RECALL] in every request,
and the recall action for a deeper look.

Consolidation (synapses): when an image is mapped, a question answered or a deep look done, its node is written with
its concepts, then random walks with restart from it run over the neighbourhood; memories the walks keep reaching that
also share words with it get linked (kind "synapse") — or strengthened when already linked. An answer that used
recalled memories is wired to them ("co-recall"): what fires together, wires together.
"""
import hashlib
import json
import math
import os
import queue
import random
import re
import threading
import time
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional, Tuple

from disp_map import when  # noqa: E402  (times shown with their year)

try:
    from neo4j import GraphDatabase  # Memgraph speaks Bolt
except ImportError:  # recall still works on gddr9b alone
    GraphDatabase = None

STOP = set("""a an and are as at be been but by can could did do does for from had has have how i if in into is it its
of on or our so than that the their them then there these they this those to was we were what when where which who
why will with would you your yes no not all any some more most other such only own same too very just also may might
must shall should over under again further once here both each few nor off out up down about above after before below
between during through until while image picture screenshot shows show shown showing displays display displayed
containing contains contain featuring features feature likely appears appear seems visible text me my mine myself us
i'm i've i'll tell get give find please let look see want need know""".split())
TOKEN = re.compile(r"[0-9a-zA-ZÀ-ɏЀ-ӿ一-鿿]+")


def stem(t: str) -> str:
    """A light English stemmer, enough for recall: tools/tool, buttons/button, opening/open, marked/mark, boxes/box."""
    if len(t) <= 3 or not t.isalpha():
        return t
    for suf, rep_, minlen in (("ies", "y", 5), ("sses", "ss", 5), ("ches", "ch", 5), ("shes", "sh", 5), ("xes", "x", 4),
                              ("ing", "", 6), ("ed", "", 5), ("s", "", 4)):
        if t.endswith(suf) and len(t) >= minlen and not (suf == "s" and t.endswith(("ss", "us", "is"))):
            return t[: -len(suf)] + rep_
    return t


def terms(text: str) -> List[str]:
    """Lower-case, lightly stemmed words of 2+ characters (numbers kept: 24h, 404), stop words out."""
    out = []
    for t in TOKEN.findall(str(text or "").lower()):
        if len(t) < 2 or t in STOP:
            continue
        out.append(stem(t))
    return out


def clip(s, n: int = 120) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def short_hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:10]


# ---------------------------------------------------------------- gddr9b text search (BM25)
class TextIndex:
    """BM25 over small documents (k1 1.2, b 0.75). Documents are grouped by image sha, refreshed per sha."""

    def __init__(self):
        self.docs: Dict[str, dict] = {}
        self.by_sha: Dict[str, List[str]] = defaultdict(list)
        self.post: Dict[str, set] = defaultdict(set)  # term -> documents holding it
        self.df: Counter = Counter()
        self.total_len = 0

    def remove_sha(self, sha: str):
        for did in self.by_sha.pop(sha, []):
            d = self.docs.pop(did, None)
            if d:
                for t in d["tf"]:
                    self.df[t] -= 1
                    self.post[t].discard(did)
                    if self.df[t] <= 0:
                        del self.df[t]
                        self.post.pop(t, None)
                self.total_len -= d["len"]

    def add(self, did: str, sha: str, text: str, meta: dict):
        tf = Counter(terms(text))
        if not tf:
            return
        n = sum(tf.values())
        self.docs[did] = dict(meta, id=did, sha=sha, text=text, tf=tf, len=n)
        self.by_sha[sha].append(did)
        for t in tf:
            self.df[t] += 1
            self.post[t].add(did)
        self.total_len += n

    def search(self, q: List[str], k: int = 30, phrase: str = "") -> List[Tuple[str, float]]:
        if not self.docs or not q:
            return []
        N = len(self.docs)
        avg = self.total_len / N
        scores: Dict[str, float] = defaultdict(float)
        for t in set(q):
            df = self.df.get(t, 0)
            if not df:
                continue
            idf = math.log(1 + (N - df + 0.5) / (df + 0.5))
            for did in self.post.get(t, ()):
                d = self.docs[did]
                f = d["tf"][t]
                scores[did] += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * d["len"] / avg))
        if phrase and len(phrase) >= 4:  # the exact words, in order, count extra
            p = phrase.lower()
            for did in list(scores):
                if p in self.docs[did]["text"].lower():
                    scores[did] *= 1.5
        return sorted(scores.items(), key=lambda kv: -kv[1])[:k]

    def idf(self, t: str) -> float:
        N = max(1, len(self.docs))
        return math.log(1 + (N - self.df.get(t, 0) + 0.5) / (self.df.get(t, 0) + 0.5))


def image_text(mem) -> str:
    me, m = mem.meta, mem.map
    parts = [" ".join(me.get("names") or []), me.get("caption"), m.get("summary") or me.get("summary"), me.get("kind"),
             m.get("kind"), me.get("text"), " ".join(m.get("topics") or []),
             " ".join(g.get("name", "") for g in m.get("groups") or [] if g.get("by") != "geometry")]
    return " · ".join(str(p) for p in parts if p)


def documents(mem) -> List[Tuple[str, str, dict]]:
    """(id, text, meta) for one image: the image itself, its labelled elements, its text blocks, its notes."""
    sha, m, notes = mem.sha, mem.map, mem.notes
    out = [(f"img:{sha}", image_text(mem), {"kind": "image"})]
    for e in m.get("elements") or []:
        lab = str(e.get("label") or "")
        if len(lab) >= 2:
            out.append((f"el:{sha}:{e['id']}", f"{e.get('type')} {e.get('kind') or ''} {lab}",
                        {"kind": "element", "ref": e["id"], "box": e.get("box"), "type": e.get("type"), "label": lab}))
    for b in m.get("blocks") or []:
        out.append((f"blk:{sha}:{b['id']}", str(b.get("text") or ""), {"kind": "block", "ref": b["id"]}))
    for s in m.get("sentences") or []:
        out.append((f"sen:{sha}:{short_hash(s.get('text', ''))}", str(s.get("text") or ""), {"kind": "sentence",
                                                                                            "ref": " ".join(s.get("ids") or [])}))
    for kind, items in (("qa", notes.get("qa")), ("finding", notes.get("findings")), ("look", notes.get("looks"))):
        for q in items or []:
            text = f"{q.get('q', '')} → {q.get('a', '')}" if kind in ("qa", "look") else str(q.get("text") or "")
            out.append((f"{kind}:{sha}:{short_hash(text)}", text, {"kind": kind, "ts": q.get("ts"),
                                                                    "ref": " ".join(q.get("ids") or [])}))
    for a in (notes.get("associations") or [])[-3:]:  # what the graph associated with it (text only: not re-graphed)
        text = "associated with " + "; ".join(f"{r.get('key')} {r.get('text', '')}" for r in a.get("related") or [])
        out.append((f"assoc:{sha}:{short_hash(text)}", text, {"kind": "assoc", "ts": a.get("ts")}))
    return out


# ---------------------------------------------------------------- memgraph
class Graph:
    """disp's nodes in the shared Memgraph. Every call is guarded: no graph, no error, recall goes on with text."""

    def __init__(self, uri: Optional[str], user: str = "", password: str = "", log: Callable = print):
        self.uri, self.log = uri, log
        self.driver, self.error = None, "" if uri else "disabled"
        self.lock = threading.Lock()
        self.user, self.password = user, password

    def connect(self) -> bool:
        if self.driver or not self.uri:
            return bool(self.driver)
        if GraphDatabase is None:
            self.error = "neo4j driver missing (pip install neo4j)"
            return False
        try:
            d = GraphDatabase.driver(self.uri, auth=(self.user, self.password) if self.user else None,
                                     connection_timeout=4, max_connection_lifetime=3600)
            d.verify_connectivity()
            self.driver = d
            for q in ("CREATE INDEX ON :DispMemory(mid);", "CREATE INDEX ON :DispMemory(sha);",
                      "CREATE TEXT INDEX disp_memory_text ON :DispMemory;"):
                try:
                    self.run(q)
                except Exception:
                    pass  # there already
            self.error = ""
            return True
        except Exception as e:
            self.error = f"unreachable ({type(e).__name__})"
            self.driver = None
            return False

    @property
    def on(self) -> bool:
        return self.driver is not None

    def run(self, cypher: str, **p) -> List[dict]:
        with self.lock:
            with self.driver.session() as s:
                return s.run(cypher, **p).data()

    def safe(self, cypher: str, **p) -> List[dict]:
        if not self.on:
            return []
        try:
            return self.run(cypher, **p)
        except Exception as e:
            self.log(f"graph: {type(e).__name__}: {clip(e, 200)}")
            if "ServiceUnavailable" in type(e).__name__ or "SessionExpired" in type(e).__name__:
                self.driver = None
                self.error = "lost"
            return []

    def upsert(self, mid: str, label: str, props: dict):
        if "text" in props:  # searched by the text index: the same stemmed words as the queries
            props = dict(props, terms=" ".join(terms(props["text"])))
        self.safe(f"MERGE (n:DispMemory:{label} {{mid: $mid}}) ON CREATE SET n.created = timestamp() "
                  "SET n += $p, n.updated = timestamp()", mid=mid, p=props)

    def link(self, a: str, b: str, kind: str, w: float = 1.0):
        if not a or not b or a == b:
            return
        x, y = sorted((a, b))
        self.safe("MATCH (x:DispMemory {mid: $x}), (y:DispMemory {mid: $y}) "
                  "MERGE (x)-[r:RELATED]->(y) "
                  "ON CREATE SET r.weight = $w, r.kinds = [$k], r.created = timestamp() "
                  "ON MATCH SET r.weight = r.weight + $w, "
                  "  r.kinds = CASE WHEN $k IN r.kinds THEN r.kinds ELSE r.kinds + [$k] END "
                  "SET r.updated = timestamp()", x=x, y=y, w=float(w), k=kind)

    def bond(self, a: str, b: str, kind: str, w: float = 1.0):
        """A structural link (image-concept, note-image): its weight is set, not added — writing it again changes
        nothing. Learning links (synapse, co-recall) use link() and grow with use."""
        if not a or not b or a == b:
            return
        x, y = sorted((a, b))
        self.safe("MATCH (x:DispMemory {mid: $x}), (y:DispMemory {mid: $y}) "
                  "MERGE (x)-[r:RELATED]->(y) "
                  "ON CREATE SET r.weight = $w, r.kinds = [$k], r.created = timestamp() "
                  "ON MATCH SET r.weight = CASE WHEN r.weight < $w THEN $w ELSE r.weight END, "
                  "  r.kinds = CASE WHEN $k IN r.kinds THEN r.kinds ELSE r.kinds + [$k] END", x=x, y=y, w=float(w), k=kind)

    def text_search(self, query_terms: List[str], limit: int = 20) -> List[Tuple[str, float]]:
        if not query_terms:
            return []
        q = " OR ".join(f"data.terms:{t}" for t in query_terms[:12] if re.fullmatch(r"[0-9a-z]+", t))
        if not q:
            return []
        rows = self.safe("CALL text_search.search('disp_memory_text', $qs) YIELD node, score "
                         "RETURN node.mid AS mid, score ORDER BY score DESC LIMIT $lim", qs=q, lim=limit)
        return [(r["mid"], float(r["score"] or 0)) for r in rows]

    def neighbourhood(self, mids: List[str], limit: int = 3000) -> List[dict]:
        """The RELATED edges around some nodes, 2 hops, with each node's degree (to damp hubs)."""
        return self.safe(
            "MATCH (s:DispMemory) WHERE s.mid IN $m "
            "MATCH (s)-[r1:RELATED]-(a:DispMemory) "
            "OPTIONAL MATCH (a)-[r2:RELATED]-(b:DispMemory) "
            "RETURN s.mid AS s, a.mid AS a, r1.weight AS w1, labels(a) AS la, b.mid AS b, r2.weight AS w2, labels(b) AS lb "
            "LIMIT $lim", m=mids, lim=limit)

    def nodes(self, mids: List[str]) -> Dict[str, dict]:
        rows = self.safe("MATCH (n:DispMemory) WHERE n.mid IN $m "
                         "OPTIONAL MATCH (n)-[r:RELATED]-() "
                         "RETURN n.mid AS mid, labels(n) AS l, n.text AS text, n.sha AS sha, n.kind AS kind, "
                         "n.name AS name, count(r) AS deg", m=mids)
        return {r["mid"]: r for r in rows}

    def stats(self) -> dict:
        r = self.safe("MATCH (n:DispMemory) WITH count(n) AS n "
                      "OPTIONAL MATCH (:DispMemory)-[r:RELATED]-(:DispMemory) RETURN n, count(r) / 2 AS e")
        return r[0] if r else {"n": 0, "e": 0}


def kind_of(labels) -> str:
    labels = labels or []
    return "image" if "DispImage" in labels else "note" if "DispNote" in labels else "concept" if "DispConcept" in labels else "?"


# ---------------------------------------------------------------- recall + consolidation
class Recall:
    def __init__(self, store, root: str, graph: Graph, log: Callable = print):
        self.store, self.root, self.graph, self.log = store, root, graph, log
        self.index = TextIndex()
        self.sig: Dict[str, float] = {}  # sha -> mtime of its memory files when indexed
        self.keys: Dict[str, Tuple[int, str]] = {}  # sha -> (pad number, name), from the pad's catalog
        self.keys_mtime = 0.0
        self.ilock = threading.Lock()
        self.jobs: "queue.Queue" = queue.Queue()
        self.synced: Dict[str, str] = {}  # sha -> signature written to the graph
        self.after: Optional[Callable] = None  # after(sha): a memory of that image is in the graph now
        threading.Thread(target=self._worker, daemon=True).start()

    # ----- the pad's numbers (catalog.jsonl: the order first loaded)
    def key(self, sha: str) -> str:
        p = os.path.join(self.root, "catalog.jsonl")
        try:
            mt = os.path.getmtime(p)
        except OSError:
            mt = 0
        if mt != self.keys_mtime:
            keys, order = {}, 0
            try:
                for line in open(p, encoding="utf-8"):
                    try:
                        v = json.loads(line)
                    except ValueError:
                        continue
                    if v.get("sha") and v["sha"] not in keys:
                        order += 1
                        keys[v["sha"]] = (order, v.get("name") or "")
                    elif v.get("sha"):
                        keys[v["sha"]] = (keys[v["sha"]][0], v.get("name") or keys[v["sha"]][1])
            except OSError:
                pass
            self.keys, self.keys_mtime = keys, mt
        n = self.keys.get(sha, (None, ""))[0]
        return f"{sha[:4]}#{n}" if n else sha[:4]  # not on the pad's strip: the sha prefix alone

    def name(self, sha: str) -> str:
        self.key(sha)
        n = self.keys.get(sha, (0, ""))[1]
        if not n:
            mem = self.store.get(sha)
            n = ((mem.meta.get("names") or [""])[-1]) if mem else ""
        return n

    # ----- gddr9b index, refreshed per image when its memory files change
    def shas(self) -> List[str]:
        out = []
        for d1 in os.listdir(self.root) if os.path.isdir(self.root) else []:
            if len(d1) != 1:
                continue
            for d2 in os.listdir(os.path.join(self.root, d1)):
                p2 = os.path.join(self.root, d1, d2)
                if len(d2) != 1 or not os.path.isdir(p2):
                    continue
                for d34 in os.listdir(p2):
                    p34 = os.path.join(p2, d34)
                    if not os.path.isdir(p34):
                        continue
                    out += [s for s in os.listdir(p34) if len(s) == 64]
        return out

    def refresh(self) -> int:
        changed = 0
        with self.ilock:
            seen = set()
            for sha in self.shas():
                seen.add(sha)
                d = self.store.dir_of(sha)
                mt = max((os.path.getmtime(os.path.join(d, f)) for f in ("meta.yaml", "map.yaml", "notes.yaml")
                          if os.path.exists(os.path.join(d, f))), default=0)
                if self.sig.get(sha) == mt:
                    continue
                mem = self.store.get(sha)
                if mem is None:
                    continue
                self.index.remove_sha(sha)
                for did, text, meta in documents(mem):
                    self.index.add(did, sha, text, meta)
                self.sig[sha] = mt
                changed += 1
            for sha in set(self.sig) - seen:
                self.index.remove_sha(sha)
                self.sig.pop(sha, None)
        return changed

    def concepts(self, mem, n: int = 10) -> List[Tuple[str, float]]:
        """An image's salient words (tf-idf against all memory), its topics and its short labels (exact phrases)."""
        text = image_text(mem)
        tf = Counter(terms(text))
        scored = sorted(((t, c * self.index.idf(t)) for t, c in tf.items()), key=lambda x: -x[1])[:n]
        out = [(t, round(min(2.0, s / 3), 3)) for t, s in scored if s > 0]
        for t in mem.map.get("topics") or []:
            t = " ".join(terms(t))
            if t:
                out.append((t, 1.5))
        for b in (mem.map.get("blocks") or [])[:40]:
            words = terms(b.get("text"))
            if 1 <= len(words) <= 4 and len(" ".join(words)) >= 4:
                out.append((" ".join(words), 0.6))
        best: Dict[str, float] = {}
        for t, w in out:
            best[t] = max(best.get(t, 0), w)
        return sorted(best.items(), key=lambda x: -x[1])[: n + 8]

    # ----- the graph: written in the background (a job queue), never in the way of a request
    def submit(self, job: str, **kw):
        self.jobs.put((job, kw))

    def _worker(self):
        while True:
            job, kw = self.jobs.get()
            try:
                if not self.graph.on and not self.graph.connect():
                    continue
                if job == "sync":
                    self._sync(kw["sha"], kw.get("walk", False))
                elif job == "note":
                    self._note(**kw)
                elif job == "backfill":
                    self.refresh()
                    for sha in self.shas():
                        self._sync(sha, walk=False)
                if self.after and kw.get("sha"):
                    self.after(kw["sha"])
            except Exception as e:
                self.log(f"recall: {job} failed: {type(e).__name__}: {clip(e, 200)}")
            finally:
                self.jobs.task_done()

    def wait(self, timeout: float = 60.0) -> bool:
        """Until the graph has every job written (or timeout): disp waits for it when quitting."""
        end = time.time() + timeout
        while self.jobs.unfinished_tasks and time.time() < end:
            time.sleep(0.1)
        return not self.jobs.unfinished_tasks

    def _sync(self, sha: str, walk: bool):
        """An image and its notes into the graph (only what changed since the last time), then synapses."""
        mem = self.store.get(sha)
        if mem is None:
            return
        sig = f"{mem.map.get('updated')}|{len(mem.notes.get('qa') or [])}|{len(mem.notes.get('findings') or [])}|" \
              f"{len(mem.notes.get('looks') or [])}|{mem.meta.get('caption') and 1}"
        if self.synced.get(sha) == sig and not walk:
            return
        self.refresh()
        mid = f"img:{sha}"
        text = image_text(mem)
        if not text.strip():
            return
        self.graph.upsert(mid, "DispImage", {"sha": sha, "name": self.name(sha) or (mem.meta.get("names") or [""])[-1],
                                             "text": text[:2000], "kind": mem.map.get("kind") or ""})
        for term, w in self.concepts(mem):
            cm = f"concept:{term}"
            self.graph.upsert(cm, "DispConcept", {"name": term, "text": term})
            self.graph.bond(mid, cm, "about", w)
        for kind, items in (("qa", mem.notes.get("qa")), ("finding", mem.notes.get("findings")),
                            ("look", mem.notes.get("looks"))):
            for q in items or []:
                self._note(sha=sha, kind=kind, q=q, walk=False)
        self.synced[sha] = sig
        if walk:
            self.synapse(mid)

    def _note(self, sha: str, kind: str, q: dict, walk: bool = True, used: Optional[List[str]] = None):
        text = f"{q.get('q', '')} → {q.get('a', '')}" if kind in ("qa", "look") else str(q.get("text") or "")
        nid = f"note:{sha}:{kind}:{short_hash(text)}"
        exists = self.graph.safe("MATCH (n:DispMemory {mid: $m}) RETURN n.mid AS m", m=nid)
        self.graph.upsert(nid, "DispNote", {"sha": sha, "kind": kind, "text": text[:1500], "ts": str(q.get("ts") or "")})
        if not exists:
            self.graph.bond(nid, f"img:{sha}", "of", 2.0)
            tf = Counter(terms(text))
            for t, s in sorted(((t, c * self.index.idf(t)) for t, c in tf.items()), key=lambda x: -x[1])[:6]:
                cm = f"concept:{t}"
                self.graph.upsert(cm, "DispConcept", {"name": t, "text": t})
                self.graph.bond(nid, cm, "about", round(min(1.5, s / 3), 3))
        for u in used or []:  # co-recall: the memories this answer was built on
            self.graph.link(nid, u, "co-recall", 0.5)
        if walk:
            self.synapse(nid)

    def synapse(self, mid: str, walks: int = 16, length: int = 4, restart: float = 0.15, top: int = 5,
                gate: float = 0.08) -> List[Tuple[str, float]]:
        """Random walks with restart from a fresh memory over its 2-hop neighbourhood (a step's chance ∝ edge weight,
        damped at busy hubs). Images and notes reached often, not yet linked to it and sharing words with it, get a
        synapse; already-linked ones a little more weight."""
        rows = self.graph.neighbourhood([mid])
        if not rows:
            return []
        adj: Dict[str, Dict[str, float]] = defaultdict(dict)
        label: Dict[str, str] = {}
        for r in rows:
            for x, y, w, ly in ((r["s"], r["a"], r["w1"], r["la"]), (r["a"], r["b"], r["w2"], r["lb"])):
                if x and y and w is not None:
                    adj[x][y] = float(w)
                    adj[y][x] = float(w)
                    label[y] = kind_of(ly)
        deg = {n: len(v) for n, v in adj.items()}
        direct = set(adj.get(mid, {}))
        visits: Counter = Counter()
        rnd = random.Random(hash(mid) & 0xffffffff)
        for _ in range(walks):
            cur = mid
            for step in range(length):
                nb = adj.get(cur)
                if not nb or (step and rnd.random() < restart):
                    cur = mid
                    continue
                cands = list(nb.items())
                weights = [w / (1 + math.log1p(deg.get(n, 1))) for n, w in cands]
                cur = rnd.choices([n for n, _ in cands], weights=weights)[0]
                if cur != mid and label.get(cur) in ("image", "note"):
                    visits[cur] += 1.0 / (step + 1)
        if not visits:
            return []
        info = self.graph.nodes([mid] + [m for m, _ in visits.most_common(top * 3)])
        mine = set(terms((info.get(mid) or {}).get("text")))
        made = []
        for cand, v in visits.most_common(top * 3):
            other = set(terms((info.get(cand) or {}).get("text")))
            sim = len(mine & other) / max(1, len(mine | other))
            if cand in direct:
                self.graph.link(mid, cand, "synapse", round(0.1 * v, 3))  # used again: a little stronger
                continue
            if sim >= gate:
                w = round(min(1.0, 0.25 * v * (0.5 + sim)), 3)
                self.graph.link(mid, cand, "synapse", w)
                made.append((cand, w))
            if len(made) >= top:
                break
        if made:
            self.log(f"🧠 synapses from {mid[:16]}: " + ", ".join(f"{m[:18]} +{w}" for m, w in made))
        return made

    # ----- recall
    def search(self, query: str, focus_sha: Optional[str] = None, limit: int = 6, refs: Optional[List[str]] = None):
        """[(score, line, mid-or-doc, why)] — gddr9b BM25 + Memgraph text + spreading activation, fused (RRF)."""
        self.refresh()
        q = terms(query)
        fused: Dict[str, float] = defaultdict(float)
        why: Dict[str, set] = defaultdict(set)
        self.doc_of: Dict[str, str] = {}  # canonical id -> the gddr9b document it was found as
        K = 30.0

        # 1 gddr9b: the detail (a note found here and in the graph is one item: its graph id)
        with self.ilock:
            text_hits = self.index.search(q, k=40, phrase=" ".join(TOKEN.findall(query.lower()))[:60])
            hit_sha = {did: self.index.docs[did]["sha"] for did, _ in text_hits}
        for rank, (did, _) in enumerate(text_hits):
            cid = self.mid_of(did) if did.split(":")[0] in ("qa", "finding", "look") else did
            self.doc_of[cid] = did
            fused[cid] += 1.0 / (K + rank)
            why[cid].add("text")
        # 2 memgraph: its own text index, then activation spreading from the hits and the image in focus
        seeds: Dict[str, float] = {}
        if self.graph.on:
            for rank, (mid, _) in enumerate(self.graph.text_search(q, 20)):
                seeds[mid] = max(seeds.get(mid, 0), 1.0 / (1 + rank))
            for rank, (did, _) in enumerate(text_hits[:10]):
                sha = hit_sha[did]
                seeds[f"img:{sha}"] = max(seeds.get(f"img:{sha}", 0), 0.6 / (1 + rank))
            if focus_sha:
                seeds[f"img:{focus_sha}"] = max(seeds.get(f"img:{focus_sha}", 0), 0.5)
            act = self.spread(seeds)
            for rank, (mid, a) in enumerate(sorted(act.items(), key=lambda kv: -kv[1])[:30]):
                fused[mid] += 1.0 / (K + rank)
                why[mid].add("graph" if mid not in seeds else "graph text")
        # the image in focus is already in front of the LLM ([MAP]): its elements, blocks and summary are not
        # recalled again, its notes (questions, findings, looks) are — and nudged up, they are about what is in view
        if focus_sha:
            for cid in list(fused):
                d = self.index.docs.get(self.doc_of.get(cid, cid)) or {}
                if cid == f"img:{focus_sha}" or (d.get("sha") == focus_sha and d.get("kind") in ("image", "element",
                                                                                                  "block", "sentence")):
                    fused.pop(cid)
                elif focus_sha in cid:
                    fused[cid] *= 1.15
        return self.items(fused, why, limit)

    def spread(self, seeds: Dict[str, float], hops: int = 2, decay: float = 0.6) -> Dict[str, float]:
        act = dict(seeds)
        frontier = dict(seeds)
        for _ in range(hops):
            if not frontier:
                break
            rows = self.graph.safe(
                "MATCH (s:DispMemory)-[r:RELATED]-(n:DispMemory) WHERE s.mid IN $m "
                "WITH s, r, n MATCH (n)-[x:RELATED]-() "
                "RETURN s.mid AS s, n.mid AS n, labels(n) AS l, r.weight AS w, count(x) AS deg",
                m=list(frontier)[:60])
            nxt: Dict[str, float] = defaultdict(float)
            for r in rows:
                w = float(r["w"] or 0)
                gain = frontier.get(r["s"], 0) * decay * (w / (w + 1.0)) / (1 + math.log1p(r["deg"] or 1))
                if kind_of(r["l"]) == "concept":
                    nxt[r["n"]] += gain  # passes on, is not returned
                else:
                    nxt[r["n"]] += gain
            frontier = {}
            for n, g in nxt.items():
                if g > 0.01:
                    act[n] = act.get(n, 0) + g
                    frontier[n] = g
        return {m: a for m, a in act.items() if not m.startswith("concept:")}

    def items(self, fused, why, limit, per_image: int = 3):
        """Turn fused ids into lines: notes and elements say what they hold and where (at most per_image items from
        one image, so one richly mapped image does not crowd out the others)."""
        out, seen, per = [], set(), Counter()
        gnodes = self.graph.nodes([m for m in fused if m.startswith(("img:", "note:"))]) if self.graph.on else {}
        for did, score in sorted(fused.items(), key=lambda kv: -kv[1]):
            line, key = self.line(did, gnodes.get(did))
            if not line or key in seen:
                continue
            img = line.split(" ", 1)[0]
            if per[img] >= per_image:
                continue
            per[img] += 1
            seen.add(key)
            out.append((round(score * 100, 2), line, did, "+".join(sorted(why[did]))))
            if len(out) >= limit:
                break
        return out

    def line(self, did: str, gnode: Optional[dict]) -> Tuple[str, str]:
        d = self.index.docs.get(getattr(self, "doc_of", {}).get(did, did))
        if d:
            sha = d["sha"]
            k = self.key(sha)
            kind = d.get("kind")
            if kind == "image":
                return f"{k} {self.name(sha)}: {clip(d['text'], 150)}", f"img:{sha}"
            if kind == "element":
                b = [round(v) for v in (d.get("box") or [0, 0, 0, 0])]
                return f"{k} {d['ref']} {d.get('type')} \"{clip(d.get('label'), 60)}\" [{b[0]},{b[1]} {b[2]}×{b[3]}]", d["id"]
            if kind in ("block", "sentence"):
                return f"{k} {d['ref']} text \"{clip(d['text'], 120)}\"", d["id"]
            if kind == "assoc":
                return f"{k} ⇄ {when(d.get('ts'))} {clip(d['text'], 160)}", d["id"]
            if kind in ("qa", "finding", "look"):
                tag = {"qa": "Q", "finding": "K", "look": "👁"}[kind]
                return f"{k} {tag} {when(d.get('ts'))} {clip(d['text'], 160)}", \
                    f"note:{sha}:{kind}:{short_hash(d['text'])}"
        if gnode:  # reached through the graph only
            sha = gnode.get("sha") or ""
            k = self.key(sha) if sha else "?"
            if did.startswith("img:"):
                return f"{k} {gnode.get('name') or ''}: {clip(gnode.get('text'), 150)}", did
            if did.startswith("note:"):
                tag = {"qa": "Q", "finding": "K", "look": "👁"}.get(gnode.get("kind"), "·")
                return f"{k} {tag} {clip(gnode.get('text'), 160)}", did
        return "", did

    def block(self, query: str, focus_sha: Optional[str], limit: int = 6, budget: int = 1400):
        """The [RECALL] lines for a request, the ids they came from (for co-recall) and the images they belong to
        with their R numbers (for the pad's strip)."""
        items = self.search(query, focus_sha, limit)
        lines, used, size, kept = [], [], 0, []
        for i, (score, line, did, w) in enumerate(items, 1):
            s = f"R{i} {line}  ({w})"
            if size + len(s) > budget:
                break
            lines.append(s)
            size += len(s)
            used.append(self.mid_of(did))
            kept.append(items[i - 1])
        return "\n".join(lines), list(dict.fromkeys(u for u in used if u)), self.images(kept)

    def rank_images(self, query: str, limit: int = 12) -> List[Tuple[str, float, List[int]]]:
        """Which images the request is about: the recall (nothing excluded, the image in focus competes too) summed
        per image over its best three memories -> [(sha, score, R numbers)], best first."""
        agg: Dict[str, list] = {}
        for i, (score, line, did, why) in enumerate(self.search(query, None, limit=limit), 1):
            sha = self.sha_of(did)
            if not sha:
                continue
            a = agg.setdefault(sha, [0.0, []])
            if len(a[1]) < 3:
                a[0] += score
            a[1].append(i)
        return sorted(((sha, round(s, 2), r) for sha, (s, r) in agg.items()), key=lambda x: -x[1])

    @staticmethod
    def sha_of(did: str) -> str:
        """The image a recalled item belongs to: img:<sha>, note:<sha>:…, el:<sha>:…, qa:<sha>:… all carry it."""
        parts = did.split(":")
        return parts[1] if len(parts) > 1 and len(parts[1]) == 64 else ""

    def images(self, items) -> List[Tuple[str, List[int]]]:
        """[(sha, [R numbers])] in recall order: the images to bring up on the pad."""
        out: Dict[str, List[int]] = {}
        for i, it in enumerate(items, 1):
            sha = self.sha_of(it[2])
            if sha:
                out.setdefault(sha, []).append(i)
        return list(out.items())

    def mid_of(self, did: str) -> str:
        """The graph node a recalled item belongs to (an element or block: its image)."""
        if did.startswith(("img:", "note:")):
            return did
        parts = did.split(":")
        if parts[0] in ("qa", "finding", "look") and len(parts) == 3:
            return f"note:{parts[1]}:{parts[0]}:{parts[2]}"
        if len(parts) >= 2:
            return f"img:{parts[1]}"
        return ""

    # ----- the GRAPH pane: the memory graph around the image in focus, steered by the current context
    def explore(self, seeds: Dict[str, float], hops: int = 3, decay: float = 0.6):
        """Spreading activation that remembers how each node was reached: {mid: {act, via: (from, kinds, w), label}}."""
        seen = {m: {"act": a, "via": None, "label": ""} for m, a in seeds.items()}
        frontier = dict(seeds)
        for _ in range(hops):
            if not frontier:
                break
            rows = self.graph.safe(
                "MATCH (s:DispMemory)-[r:RELATED]-(n:DispMemory) WHERE s.mid IN $m "
                "WITH s, r, n MATCH (n)-[x:RELATED]-() "
                "RETURN s.mid AS s, n.mid AS n, labels(n) AS l, r.weight AS w, r.kinds AS k, count(x) AS deg",
                m=list(frontier)[:80])
            nxt: Dict[str, float] = defaultdict(float)
            best: Dict[str, tuple] = {}
            for r in rows:
                w = float(r["w"] or 0)
                gain = frontier.get(r["s"], 0) * decay * (w / (w + 1.0)) / (1 + math.log1p(r["deg"] or 1))
                nxt[r["n"]] += gain
                if r["n"] not in best or gain > best[r["n"]][3]:
                    best[r["n"]] = (r["s"], r["k"] or [], w, gain, kind_of(r["l"]))
            frontier = {}
            for n, g in nxt.items():
                if g <= 0.005:
                    continue
                if n not in seen:
                    seen[n] = {"act": 0.0, "via": best[n][:3], "label": best[n][4]}
                    frontier[n] = g
                seen[n]["act"] += g
        return seen

    def graph_view(self, root_sha: str, context: str = "", limit: int = 10) -> Optional[dict]:
        """The image in focus as root: its concepts, its own knowledge, and the memories the graph associates with it —
        activation spreading from the root and from what the context matches — each with the path that links it."""
        if not self.graph.on or not root_sha:
            return None
        root = f"img:{root_sha}"
        if not self.graph.safe("MATCH (n:DispMemory {mid: $m}) RETURN n.mid AS m", m=root):
            return {"root": root, "sha": root_sha, "missing": True, "context": context}
        seeds = {root: 1.0}
        for rank, (mid, _) in enumerate(self.graph.text_search(terms(context), 8) if context else []):
            seeds.setdefault(mid, 0.5 / (1 + rank))
        seen = self.explore(seeds)
        concepts = self.graph.safe(
            "MATCH (r:DispMemory {mid: $m})-[e:RELATED]-(c:DispConcept) RETURN c.name AS name, e.weight AS w "
            "ORDER BY w DESC LIMIT 12", m=root)
        own = self.graph.safe(
            "MATCH (r:DispMemory {mid: $m})-[e:RELATED]-(n:DispNote) WHERE n.sha = $s "
            "RETURN n.mid AS mid, n.kind AS kind, n.text AS text, n.ts AS ts ORDER BY ts DESC LIMIT 6", m=root, s=root_sha)
        own_mids = {o["mid"] for o in own}
        cands = [(m, v) for m, v in seen.items() if m != root and m not in own_mids and not m.startswith("concept:")
                 and not (m.startswith("note:") and m.split(":")[1] == root_sha)]
        cands.sort(key=lambda mv: -mv[1]["act"])
        cands = cands[:limit]
        info = self.graph.nodes([m for m, _ in cands])
        assoc = []
        for m, v in cands:
            n = info.get(m) or {}
            assoc.append({"mid": m, "sha": n.get("sha") or "", "kind": kind_of(n.get("l")), "note": n.get("kind"),
                          "text": n.get("text") or "", "name": n.get("name") or "", "score": round(v["act"], 3),
                          "path": self.path(m, seen, root)})
        return {"root": root, "sha": root_sha, "context": context, "concepts": concepts, "own": own, "assoc": assoc,
                "seeds": [m for m in seeds if m != root]}

    def path(self, mid: str, seen: dict, root: str) -> List[Tuple[str, str, float]]:
        """How a memory was reached, from the root (or a context seed): [(node, kinds, weight)] root first."""
        steps, cur, guard = [], mid, 0
        while cur in seen and seen[cur]["via"] and guard < 5:
            frm, kinds, w = seen[cur]["via"]
            steps.append((cur, "/".join(kinds), w))
            cur, guard = frm, guard + 1
        steps.append((cur, "", 0.0))
        return list(reversed(steps))

    def node_label(self, mid: str, info: Optional[dict] = None) -> str:
        if mid.startswith("concept:"):
            return f"[{mid[8:]}]"
        sha = mid.split(":")[1] if ":" in mid else ""
        k = self.key(sha) if len(sha) == 64 else mid[:12]
        if mid.startswith("note:"):
            return f"{k} {mid.split(':')[2]}"
        return k

    def graph_lines(self, view: Optional[dict], name: str = "") -> List[str]:
        """The GRAPH pane."""
        if view is None:
            return ["GRAPH", "", f"no memory graph: {self.graph.error or 'off'} (recall works from gddr9b text alone)"]
        k = self.key(view["sha"])
        out = [f"{k} {name} · root of the graph view" + (f" · context: \"{clip(view['context'], 80)}\"" if view.get("context") else ""),
               self.status()]
        if view.get("missing"):
            return out + ["", "not in the memory graph yet: it joins when it is mapped, glanced at or asked about"]
        if view.get("concepts"):
            out += ["", "ABOUT (its concepts, by weight)"]
            out.append("  " + " · ".join(f"[{c['name']}] {float(c['w']):.2f}" for c in view["concepts"]))
        if view.get("own"):
            out += ["", "ITS KNOWLEDGE (notes linked to it)"]
            tag = {"qa": "Q", "finding": "K", "look": "👁"}
            for o in view["own"]:
                out.append(f"  {tag.get(o['kind'], '·')} {when(o.get('ts'))} {clip(o['text'], 140)}")
        out += ["", "ASSOCIATED MEMORIES (activation from the root" + (" and the context" if view.get("seeds") else "") + ")"]
        if not view.get("assoc"):
            out.append("  none yet — links grow as images are mapped, asked about and looked at (synapses)")
        for a in view.get("assoc") or []:
            ak = self.key(a["sha"]) if a["sha"] else "?"
            what = (f"{ {'qa': 'Q', 'finding': 'K', 'look': '👁'}.get(a.get('note'), '·') } {clip(a['text'], 110)}"
                    if a["kind"] == "note" else f"{a['name']}: {clip(a['text'], 110)}")
            out.append(f"  {a['score']:.3f}  {ak} {what}")
            chain = []
            for node, kinds, w in a["path"]:
                chain.append((f"—{kinds} {w:.2f}— " if kinds else "") + self.node_label(node))
            from_ctx = a["path"] and a["path"][0][0] != view["root"]
            out.append("         " + ("context ⇢ " if from_ctx else "") + " ".join(chain)
                       + ("  (matches the request)" if from_ctx and len(a["path"]) == 1 else ""))
        return out

    def graph_block(self, view: Optional[dict], budget: int = 900) -> str:
        """[GRAPH] for the LLM: the root's concepts and the associated memories with how they connect."""
        if not view or view.get("missing"):
            return ""
        parts = []
        if view.get("concepts"):
            parts.append("about: " + ", ".join(c["name"] for c in view["concepts"][:8]))
        for a in (view.get("assoc") or [])[:5]:
            ak = self.key(a["sha"]) if a["sha"] else "?"
            if a["path"] and a["path"][0][0] != view["root"]:
                via = "matches the request" + ("" if len(a["path"]) == 1 else
                                               " → " + " ".join(self.node_label(n) for n, _, _ in a["path"][:-1]))
            else:
                via = " ".join(self.node_label(n) for n, _, _ in a["path"][1:-1]) or "direct link"
            parts.append(f"{ak} {clip(a['text'], 110)} (via {via}, {a['score']:.2f})")
        s = "\n".join(parts)
        return s if len(s) <= budget else s[: budget - 1] + "…"

    def status(self) -> str:
        if not self.graph.on:
            return f"memgraph off ({self.graph.error or 'not connected'}) · {len(self.index.docs)} texts indexed"
        s = self.graph.stats()
        return f"memgraph {self.graph.uri}: {s.get('n')} memories, {s.get('e')} links · {len(self.index.docs)} texts indexed"
