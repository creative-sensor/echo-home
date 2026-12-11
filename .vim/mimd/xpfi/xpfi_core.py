#!/usr/bin/env python
"""
xpfi's mind: the memory (contexts, results, schema snapshots, facts, tools, query shapes, measures — journal →
Memgraph through xpfi_graph) and the agent that works a request in one-JSON-action turns on the local LLM.

A CONTEXT is a thread of work kept as a node (:Xpfi:XpfiContext): a goal, the requests and answers, every result ever
returned (contexts/c<n>/results/r<k>.json, reloaded exactly), the schema items the user pinned, the facts found, the
benches measured, the tools made. ==== opens a new context with a TAIL link to the one you stand on; typing under any
context continues it. The contexts around it — its TAIL, the contexts that pinned or queried the same objects, the
ones recall links to — give it what they know ([NEIGHBOURS], [FACTS]).

xpfi never leaves the current context by itself. Each step of it (a line typed, a turn, a request's end) is scored
against the other contexts in Memgraph; a neighbour's pull grows with what matches and fades with each step that does
not. Strong enough, it becomes a MAGNET pinned to the context: the loop holds, the LLM looks aside in it and brings back
what helps ([MAGNETS]), the loop resumes. A magnet whose pull fades is let go (card.yaml "magnets", magnets.jsonl).

Memory (~/echo-home/memory/xpfi, XPFI_HOME):
  state.yaml          space, the current context, counters, trusted statements (per connection), the schema folds
  connections.yaml    name: {engine, url (${VAR} expanded; ~/.pgpass works), note} — passwords never leave this file
  journal.jsonl       every graph write (seq) → Memgraph (bolt://127.0.0.1:7687, labels :Xpfi…)
  contexts/c<n>/      card.yaml · console.jsonl (XPFI's lines) · trace.jsonl (turns) · results/r<k>.json ·
                      exports/r<k>-<conn>-<words>.csv|jsonl (a big result written whole; TAPE keeps its first rows)
  schema/<conn>.json  the latest snapshot (tree) · schema/<conn>.log.jsonl what changed between snapshots
                      (schema/containers.json: the containers, so they pin like tables)
  tools/<name>.yaml   tools xpfi devised (versions kept)
  contexts/c<n>/history.jsonl   requests archived out of the card (the card keeps the last --keep-requests and a
                      digest of the rest; the history action and ===hi search them)
  audit.jsonl         every operation on a database or a container: who, what (secrets masked), level, how it was
                      approved, ok, ms (rotated at 20 MB)
  incidents/i<k>.yaml an incident: signal, severity, status (open → investigating → mitigated → resolved), timeline,
                      cause, fix, lesson (a lesson fact: LEARNED); its own context handles it
  backups/<conn>/…    backups; backups/index.jsonl: what, where, sha256, size, how it was checked
  ops/metrics.jsonl   what the monitor saw each tick (a ring of ~4 MB)
  magnets.jsonl       each magnet step: the scores, what became a magnet, what was let go
"""
import calendar
import collections
import json
import os
import re
import threading
import time
import traceback
from typing import Callable, Dict, List, Optional, Tuple

import xpfi_db as db
import xpfi_graph as dg
import xpfi_ops as ops
import xpfi_journey as jn
import xpfi_render as rd
from xpfi_graph import clip, line1, sha8, utc_now, when
from xpfi_llm import LLM, LLMDown, Cancelled, parse_json

TIMEOUT = "\x00timeout"    # wait_user: the time to answer ran out

VERSION = "1.0"
HOME = os.path.expanduser(os.environ.get("XPFI_HOME") or "~/echo-home/memory/xpfi")
# xpfi's home: base/ (pocket · equipment · navigation), the journeys c<n>/ (c<n>.<k>/ for each sub-context), events/
TOOL_DIR = os.path.join("base", "equipment", "tool")
DOC_DIR = os.path.join("base", "equipment", "document")
SCHEMA_DIR = os.path.join("base", "equipment", "schema")
POCKET_DIR = os.path.join("base", "pocket")
TRAIL_DIR = os.path.join("base", "navigation", "trail")
RECALL_DIR = os.path.join("base", "navigation", "context-to-recall")
RES_DIR = os.path.join("base", "resource")           # <class>/<instance>.md: endpoints xpfi used, classified by it
CHAT_DIR = os.path.join("base", "chat")              # the base conversation (chat.jsonl) and its evidence (files/)
BASE_DIRS = (POCKET_DIR, TOOL_DIR, DOC_DIR, SCHEMA_DIR, TRAIL_DIR, RECALL_DIR, RES_DIR, CHAT_DIR)
BASE_README = """# xpfi's base

pocket/                      your notes for xpfi: tips, tricks, memos, a survival guide, the things you know but
                             struggle to recall (any .md / .txt / .yaml). xpfi sees each note's name and first line,
                             and reads a note in full when it needs it. It writes here only when you ask it to,
                             after your yes.
equipment/tool/              tools xpfi made (shell or database steps with {params}, versioned)
equipment/document/          documents: references, how-tos, manuals (yours or xpfi's)
equipment/connections.yaml   databases (mode 600; passwords never leave it) · equipment/schema/ their snapshots
navigation/trail/            trails: context points in order (c3.1 → c5.2) worth walking again
navigation/context-to-recall/  context points to recall on a topic (what helped, what failed)
resource/<class>/<instance>.md  every endpoint xpfi used (URLs, APIs, repositories, databases …), classified by
                             xpfi, with what it is, how it was used and where; a "## Notes" section is yours (kept)
chat/                        the base conversation (chat.jsonl) and the evidence of what xpfi did in it (files/)
cop.jsonl                    the COP pane's live report of what happens at base

Journeys live next to base/: c<n>/ (card.yaml: objective, situation, plan) and c<n>/c<n>.<k>/ for each sub-context
(sub.yaml, trace.jsonl, files/ = the evidence of every action). Drop a .yaml / .json / .txt / .md file into
events/inbox/ to dispatch xpfi on it.
"""

# ---------------------------------------------------------------- the prompt
# the prompts of a journey (perceive, pick, sub-context, retro) live in xpfi_journey.py; what follows is the database
# special case (dbxa's): the engines' languages, the gate that keeps a query on a connection that speaks it

# how to write for each engine: [FOCUS] gives the one the request works on, a refused query the one it ran on
ENGINE_GUIDE = {
    "postgres": "SQL (PostgreSQL): information_schema / pg_catalog for structure · LIMIT n · ILIKE · casts x::int · "
                "now(), interval '1 day' · jsonb ->> · writes and DDL go in change",
    "sqlite": "SQL (SQLite): sqlite_master · PRAGMA table_info(t) · LIMIT n · date('now') · no ILIKE (LIKE ignores ASCII "
              "case) · few ALTERs · writes go in change",
    "duckdb": "SQL (DuckDB): DESCRIBE t · SUMMARIZE t · information_schema · read_csv_auto('f.csv') · LIMIT n",
    "clickhouse": "SQL (ClickHouse): system.tables / system.columns / system.parts · LIMIT n · count() · toDate() · "
                  "updates are mutations (ALTER TABLE t UPDATE .. WHERE ..)",
    "memgraph": "Cypher (Memgraph): MATCH (n:Label) RETURN n LIMIT 20 · MATCH (a)-[r:TYPE]->(b) RETURN .. · "
                "SHOW INDEX INFO · SHOW STORAGE INFO · CREATE INDEX ON :Label(prop) · CREATE / MERGE / SET go in "
                "change; no SQL",
    "neo4j": "Cypher (Neo4j): MATCH (n:Label) RETURN n LIMIT 20 · CALL db.labels() · SHOW INDEXES · CREATE INDEX FOR "
             "(n:Label) ON (n.prop) · CREATE / MERGE / SET go in change; no SQL",
    "mongodb": 'a JSON request: {"db":"..","coll":"..","op":"find","filter":{},"projection":{},"sort":{},"limit":20} · '
               'op aggregate (+"pipeline":[..]) · count · distinct (+"key") · indexes · insertOne (+"doc") · '
               'insertMany (+"docs") · updateOne / updateMany (+"filter","update") · deleteOne / deleteMany · '
               'createIndex (+"keys"); no SQL',
    "redis": "redis commands, one per line, as redis-cli takes them: GET k · SET k v [EX secs] · DEL k · EXISTS k · "
             "TYPE k · TTL k · EXPIRE k secs · HSET k f v · HGETALL k · LPUSH k v · LRANGE k 0 -1 · SADD k m · "
             "SMEMBERS k · ZADD k score m · ZRANGE k 0 -1 WITHSCORES · SCAN 0 MATCH prefix:* COUNT 100 (not KEYS) · "
             "DBSIZE · INFO keyspace · MEMORY USAGE k; values are literal (no $(…), no functions: write dates "
             "yourself); no SQL, no LIMIT, no tables: a value lives under a key",
}
LANG_SHORT = {"sql": "SQL", "cypher": "Cypher", "redis": "redis commands", "mongo": "mongodb JSON requests"}
ENGINE_WORDS = {"redis": ("redis",), "valkey": ("redis",), "postgres": ("postgres",), "postgresql": ("postgres",),
                "psql": ("postgres",), "mongo": ("mongodb",), "mongodb": ("mongodb",), "memgraph": ("memgraph",),
                "neo4j": ("neo4j",), "cypher": ("memgraph", "neo4j"), "sqlite": ("sqlite",), "duckdb": ("duckdb",),
                "clickhouse": ("clickhouse",), "sql": ("postgres", "sqlite", "duckdb", "clickhouse")}


class WrongLang(db.DbError):
    """A query in another language than its connection's (route)."""

    def __init__(self, msg: str, what: str, conn: str, eng: str, fit: List[str]):
        super().__init__(msg)
        self.what, self.conn, self.eng, self.fit = what, conn, eng, fit


# what a request speaks of → the language it is about (a weak sign: focus_conn strength 1)
KEY_NOT = r"(?<!primary )(?<!foreign )(?<!unique )(?<!partition )(?<!sort )(?<!sorting )(?<!composite )" \
          r"(?<!surrogate )(?<!natural )(?<!candidate )(?<!shard )(?<!cluster )(?<!clustering )(?<!distribution )"
VOCAB = {"redis": re.compile(KEY_NOT + r"\bkeys?\b(?!\s+(columns?|constraints?|index))|\bttls?\b|\bexpir(e|es|y|ing)\b",
                             re.I),
         "cypher": re.compile(r"\b(nodes?|relationships?|edges?|vertex|vertices)\b", re.I),
         "mongo": re.compile(r"\b(documents?|collections?)\b", re.I),
         "sql": re.compile(r"\b(tables?|rows?|columns?|joins?)\b", re.I)}

WORK_KINDS = ("query", "export", "change", "explain", "stats", "bench", "tool", "profile")
GATED_KINDS = ("query", "export", "change", "explain", "bench")

ACTIONS = ["schema", "query", "explain", "stats", "bench", "change", "export", "tool", "make_tool", "note", "learn",
           "recall", "ask", "answer", "status", "logs", "container", "backup", "restore", "provision", "incident", "profile",
           "history", "audit"]
NO_REPEAT_CHECK = ("answer", "ask", "bench", "status", "logs")
ALIASES = {"describe": "schema", "structure": "schema", "inspect": "schema", "sql": "query", "run": "query",
           "cypher": "query", "select": "query", "execute": "query", "find": "query", "plan": "explain",
           "analyze": "explain", "docker": "container", "podman": "container", "docker_cmd": "container",
           "podman_cmd": "container", "container_cmd": "container", "cli": "container", "log": "logs",
           "tail": "logs", "container_logs": "logs", "health": "status", "monitor": "status", "ps": "status",
           "containers": "status", "snapshot": "backup", "dump_db": "backup", "restore_backup": "restore",
           "create_database": "provision", "new_database": "provision", "create_container": "provision",
           "postmortem": "incident", "resolve": "incident", "incident_note": "incident", "data_profile": "profile",
           "profile_data": "profile", "past": "history", "earlier": "history", "audit_log": "audit", "stat": "stats", "diagnose": "stats", "diagnostics": "stats",
           "measure": "bench", "benchmark": "bench", "time": "bench", "write": "change", "ddl": "change",
           "alter": "change", "create_index": "change", "apply": "change", "use_tool": "tool", "run_tool": "tool",
           "new_tool": "make_tool", "create_tool": "make_tool", "fact": "note", "remember": "note",
           "finding": "note", "lesson": "learn", "search": "recall", "question": "ask", "reply": "answer",
           "done": "answer", "finish": "answer", "final": "answer", "respond": "answer", "dump": "export",
           "download": "export", "to_file": "export", "export_csv": "export", "save_file": "export", "unload": "export"}

HELP = f"""xpfi {VERSION} — a free general-purpose agent. BASE is its home, with a conversation of its own (gb, or a
click on BASE): a casual chat at home. xpfi handles a line there at once, in at most 3 turns (--base-turns: a look, a
lookup, a small fix in the base); a bigger job gets a suggested journey: ==== (or y) launches it, ==== <goal> launches
your own (queued when one is at work). What was said at base within the last hour goes with a new journey into its
situation. ====c1 <text> or ====c1.6 <text> (at base or in any console) opens a journey BORN FROM c1, c1.6 naming the
step that gives birth to it (the emphasis; ====c1.6,c3 <text>: from several). The parent is never copied in: perceive
reads a capped digest of it ([LINEAGE]: the focus step whole, its answer, the user's words, its other steps nearest
the new words; --lineage-chars) and distils the conditions to keep (card "inherit"), pinned to every pick and step;
each step also gets the parent's lines nearest it ([FROM PARENT]). A step has FREE access to the whole lineage (the
parents, their parents …) with the "parent" action: the map, a search, or "open" a step or a context whole (full
result, facts, evidence paths, every turn). Each read is kept whole as evidence of the step and attached whole only
when it fits, else its path and a preview to peek through; its path leads, so it survives when old turns are cut.
Parents are READ-ONLY by default. A step that must change the lineage uses "amend" (a step's result, status or a fact;
a context's new step or fact): on a read-only parent (or any ancestor) it is COPY-ON-WRITE: the change goes to a copy in
the new context's own card, which it and the contexts born from it see (⎘ in CONTEXT); the parent stays as it was.
====c1.6w,c3 <text> makes c1.6 writable (c1w: all of c1): amend changes the parent itself, for everyone; the parent
keeps the history, its console says ✎ and its next pick sees [AMENDED].
====[c1,c4r,c8.5] <goal> opens a SCHEDULER: the LLM is a CPU and the scheduler its operating system. Its plan holds
each component (c1, step 5 of c8; c4r: read-only, only read) as an entry next to its own steps; it defines the
dispatching pattern, oversees the work and operates the components: it DISPATCHES the LLM to one at a time with a
slice of its own approved budget (no approval of the component's), and the LLM comes back to it on an interrupt:
the goal accomplished, the slice spent, the component asks for more turns (the scheduler grants them by dispatching
it again), the user cancels it (===x in its console), or the user speaks to the scheduler: the component pauses at
once (its LLM call cut) and the scheduler answers (reply). A line in any other context waits while the LLM is busy.
A command that asks (Name? · [y/N] · Password:) gets your answer typed in INPUT (a secret: hidden, never kept;
===ty <text> / ===eof feed a running command unasked). What needs privilege (sudo …), a long command or messy quoting
becomes a SCRIPT FOR YOU: c<n>/c<n>.<k>/files/<name>.sh, which logs itself; run `bash <path>` in your terminal and
xpfi reads the log when it ends (r: xpfi runs it here, never with sudo · n: skip). xpfi keeps the base: pocket, equipment, navigation, and RESOURCE: every endpoint it used in a task, in
base/resource/<class>/<instance>.md, classified by xpfi and recalled for later tasks (===re lists them, ===re
<class/instance> shows one in COP, ===re classify). For a journey, xpfi perceives the
situation, sets the context's title to the objective and plans a flat list of steps, each with a turn estimate. The
plan and its budget come to you first: y go · y 20 go with 20 turns · n no · your words change the plan (--approve-
timeout 60 s; then the plan waits: y in its console starts it). Then each step it delves into is a sub-context c<n>.<k>
with a turn quota (one extension), evidence files and a retro (+1 / 0 / -1, a directive). More turns than approved:
xpfi asks you (no answer in time = no).
A context's console steers that context only: a line while it works is read at its next turn; when it is idle, the
journey resumes on its plan (the estimate comes to you again). New journeys never start there.
  ===c  [text]   resume the context · ===x stop after this turn · ===gu give up the step at work (the journey goes on)
  c3.2: <text> / #2 <text> / ===i 2 <text>   words for plan item 2 (read when xpfi works on it)
  ===d <k>       delve into item k next · ===sub c3.2  a sub-context's card (evidence, retro)
  ===pk [name]   the pocket (a name: write that note) · ===eq equipment · ===tr navigation (trails, points to recall)
  ===ev [text|id|drop id]   events: the list · drop one into the inbox · dispatch one · drop one
  ===n [quota] [budget]   the default quota of a sub-context, the turns of a request · ===k thinking · ===y writes
                 without asking (destructive ones still ask) · ===l journeys · ===g n go to one · ===o <text> rename
  ===r [words]   recall · ===t tools · ===m Memgraph sync · ===home the base conversation
Databases and containers (the dbxa side: a special case):  !<query> · !@conn <query> · ===e / ===b / ===st · ===f ·
  ===a <name> <url> · ===s · ===u <conn> · ===ct <args> · ===lg · ===ps · ===mon · ===bk · ===rs · ===pv · ===in ·
  ===ir · ===pf · ===au · ===hi · ===mg
Approvals: shell commands that only read run at once; writes ask y / n / a (a: always this command, e.g. git commit);
  destructive ones (rm, sudo, kill, force pushes, prunes …) ask y / n every time; a fetch from a new host asks;
  files go freely into the sub-context's own files/."""


def add_user(messages: List[dict], text: str):
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n" + text
    else:
        messages.append({"role": "user", "content": text})


def fenced(raw: str) -> str:
    blocks = re.findall(r"```[\w+\-.]*[ \t]*\n(.*?)\n[ \t]*```", raw or "", re.S)
    return max(blocks, key=len) if blocks else ""


def parse_action(raw: str) -> Optional[dict]:
    act = parse_json(raw)
    if act is None:
        m = re.search(r'"action"\s*:\s*"(\w+)"', raw or "")
        if not m:
            return None
        act = {"action": m.group(1)}
        for key in ("conn", "q", "object", "topic", "label", "text", "next", "question", "query", "name", "why",
                    "description", "cmd", "target", "op", "cause", "fix", "lesson", "backup", "engine", "grep"):
            mm = re.search(r'"' + key + r'"\s*:\s*"((?:\\.|[^"\\])*)"', raw)
            if mm:
                try:
                    act[key] = json.loads('"' + mm.group(1) + '"')
                except ValueError:
                    act[key] = mm.group(1)
    kind = str(act.get("action") or act.get("action_type") or act.get("tool") and "tool" or "").strip().lower()
    kind = ALIASES.get(kind, kind)
    act["action"] = kind
    if kind in ("query", "change", "explain", "bench", "export") and not act.get("q") and not (
            kind == "export" and act.get("cmd")):     # export with "cmd": a container command's output
        act["q"] = act.get("query") or act.get("sql") or act.get("cypher") or act.get("command") or fenced(raw)
    if isinstance(act.get("q"), (dict, list)):
        act["q"] = json.dumps(act["q"], ensure_ascii=False)
    if kind == "container" and not act.get("cmd"):
        act["cmd"] = act.get("command") or act.get("args") or act.get("q") or fenced(raw)
    if isinstance(act.get("cmd"), list):
        act["cmd"] = " ".join(str(x) for x in act["cmd"])
    return act


def autopilot_allows() -> bool:
    try:
        import yaml
        data = yaml.safe_load(open(os.path.expanduser("~/echo-home/autopilot.yaml"))) or {}
        v = (data.get("xpfi") or {}).get("allow")
        return v is True or str(v).lower() in ("yes", "true", "on")
    except Exception:
        return False


# ---------------------------------------------------------------- knowledge from stats, plans and schemas
def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def stat_insights(engine: str, topic: str, res: dict, conn: str) -> List[dict]:
    """[{key, text, about: [schema ids], kind}] — what a stats result says, by rules (no LLM)."""
    out = []
    cols = [c["name"] for c in res.get("columns") or []]
    rows = [dict(zip(cols, r)) for r in res.get("rows") or []] if res.get("kind") == "rows" else []
    if engine == "postgres":
        if topic == "tables":
            for r in rows:
                t, n = r.get("table"), _num(r.get("rows"))
                about = [f"{conn}/table/{t}"]
                seq, idx = _num(r.get("seq_scan")), _num(r.get("idx_scan"))
                if n >= 10000 and seq >= 5 and seq > 10 * (idx + 1):
                    out.append({"key": f"stat:{conn}:tables:seq:{t}", "about": about,
                                "text": f"{t}: sequential scans dominate ({int(seq)} seq vs {int(idx)} index scans on "
                                        f"~{int(n)} rows) — some query filters on a column without an index"})
                if _num(r.get("dead_pct")) >= 20 and _num(r.get("dead")) >= 1000:
                    out.append({"key": f"stat:{conn}:tables:dead:{t}", "about": about,
                                "text": f"{t}: {r.get('dead_pct')}% dead tuples ({int(_num(r.get('dead')))}) — "
                                        "VACUUM (ANALYZE) it, check autovacuum"})
                if n >= 1000 and not r.get("analyzed"):
                    out.append({"key": f"stat:{conn}:tables:noanalyze:{t}", "about": about,
                                "text": f"{t}: never analyzed — the planner guesses its row counts (ANALYZE {t})"})
        elif topic == "indexes":
            seen: Dict[str, str] = {}
            for r in rows:
                t, ix = r.get("table"), r.get("index")
                sch = str(t).split(".")[0]
                about = [f"{conn}/index/{sch}.{ix}", f"{conn}/table/{t}"]
                if _num(r.get("scans")) == 0 and not r.get("uniq") and not r.get("pk") and \
                        _num(r.get("bytes")) >= 1024 * 1024:
                    out.append({"key": f"stat:{conn}:indexes:unused:{sch}.{ix}", "about": about,
                                "text": f"index {ix} on {t} was never used (0 scans, {rd.human_bytes(r.get('bytes'))})"
                                        " — it costs every write; drop it if this server's stats cover enough time"})
                m = re.search(r"USING \w+ \((.*)\)", str(r.get("def") or ""))
                if m:
                    sig = f"{t}({m.group(1)})"
                    if sig in seen:
                        out.append({"key": f"stat:{conn}:indexes:dup:{sch}.{ix}", "about": about,
                                    "text": f"indexes {seen[sig]} and {ix} on {t} cover the same columns "
                                            f"({m.group(1)}) — one of them is redundant"})
                    seen[sig] = ix
        elif topic == "health":
            for r in rows:
                if r.get("metric") == "cache hit %" and 0 < _num(r.get("value")) < 99:
                    out.append({"key": f"stat:{conn}:health:cache", "about": [conn],
                                "text": f"cache hit ratio {r.get('value')}% (< 99%): the working set does not fit "
                                        "shared_buffers, or queries read cold data"})
                if r.get("metric") == "idle in transaction" and _num(r.get("value")) >= 3:
                    out.append({"key": f"stat:{conn}:health:idletx", "about": [conn],
                                "text": f"{r.get('value')} sessions idle in transaction: they hold locks and block "
                                        "vacuum"})
        elif topic == "slow":
            for r in rows[:10]:
                if _num(r.get("mean_ms")) >= 100:
                    q = line1(r.get("query"), 120)
                    out.append({"key": f"stat:{conn}:slow:{sha8(q)}", "about": [conn],
                                "text": f"slow query shape: {r.get('mean_ms')} ms mean × {r.get('calls')} calls — {q}"})
        elif topic == "locks" and rows:
            out.append({"key": f"stat:{conn}:locks:now", "about": [conn],
                        "text": f"{len(rows)} sessions were blocked by locks at {when(utc_now())}"})
    elif engine == "redis":
        kv = {r.get("key"): r.get("value") for r in rows if "key" in r}
        if topic == "info":
            if str(kv.get("maxmemory_human")) in ("0B", "0") and kv.get("maxmemory_policy") == "noeviction":
                out.append({"key": f"stat:{conn}:info:maxmemory", "about": [conn],
                            "text": "redis has no maxmemory (and noeviction): it grows until the host runs out"})
            if _num(kv.get("evicted_keys")) > 0:
                out.append({"key": f"stat:{conn}:info:evicted", "about": [conn],
                            "text": f"redis evicted {kv.get('evicted_keys')} keys: memory is full for this workload"})
            hr = kv.get("hit_ratio_pct")
            if hr is not None and _num(hr) < 80 and _num(kv.get("keyspace_hits")) + _num(kv.get("keyspace_misses")) > 1000:
                out.append({"key": f"stat:{conn}:info:hits", "about": [conn],
                            "text": f"redis hit ratio {hr}%: many reads miss (cold cache, or keys expire too soon)"})
        elif topic == "keys":
            for r in rows[:30]:
                pat = r.get("pattern")
                if _num(r.get("sampled")) >= 100 and r.get("ttl_pct") == 0:
                    out.append({"key": f"stat:{conn}:keys:nottl:{pat}", "about": [f"{conn}/pattern/db{_db(conn)}:{pat}"],
                                "text": f"keys {pat}: none of {int(_num(r.get('sampled')))} sampled expire (no TTL)"})
                if _num(r.get("avg_bytes")) >= 1024 * 1024:
                    out.append({"key": f"stat:{conn}:keys:big:{pat}", "about": [f"{conn}/pattern/db{_db(conn)}:{pat}"],
                                "text": f"keys {pat} are big: ~{rd.human_bytes(r.get('avg_bytes'))} each"})
        elif topic == "slow" and rows:
            worst = max(rows, key=lambda r: _num(r.get("ms")))
            out.append({"key": f"stat:{conn}:slow:top", "about": [conn],
                        "text": f"redis slowlog: {len(rows)} entries, worst {worst.get('ms')} ms: "
                                f"{clip(worst.get('command'), 80)}"})
    elif engine == "memgraph" and topic == "labels":
        for r in rows:
            if _num(r.get("nodes")) >= 10000 and r.get("label_index") is False:
                out.append({"key": f"stat:{conn}:labels:noidx:{r.get('label')}", "about": [f"{conn}/label/:{r.get('label')}"],
                            "text": f":{r.get('label')} has {int(_num(r.get('nodes')))} nodes and no label index "
                                    f"(CREATE INDEX ON :{r.get('label')})"})
    elif engine == "clickhouse" and topic == "tables":
        for r in rows:
            if _num(r.get("parts")) >= 300:
                out.append({"key": f"stat:{conn}:tables:parts:{r.get('table')}", "about": [f"{conn}/table/{r.get('table')}"],
                            "text": f"{r.get('table')}: {int(_num(r.get('parts')))} active parts — inserts too small "
                                    "or merges behind"})
    return out


def _db(conn: str) -> str:
    return "0"


def plan_insights(engine: str, res: dict, conn: str, default_schema: str = "public") -> List[dict]:
    out = []
    if engine == "postgres":
        def walk(n):
            rel = n.get("Relation Name")
            path = f"{n.get('Schema') or default_schema}.{rel}" if rel else ""
            loops = _num(n.get("Actual Loops") or 1) or 1
            seen = (_num(n.get("Actual Rows")) + _num(n.get("Rows Removed by Filter"))) * loops if res.get("analyze") \
                else _num(n.get("Plan Rows"))
            if n.get("Node Type") == "Seq Scan" and rel and seen >= 10000 and n.get("Filter"):
                cols = sorted(set(re.findall(r"\(?(\w+)\s*(?:=|<|>|<=|>=|~~|IN|IS)\s", str(n.get("Filter")))))
                out.append({"key": f"plan:{conn}:seq:{path}:{','.join(cols)}", "about": [f"{conn}/table/{path}"],
                            "text": f"plan: Seq Scan on {path} reads ~{int(seen)} rows to filter "
                                    f"{clip(n.get('Filter'), 80)} — an index on ({', '.join(cols) or '?'}) would help"})
            if n.get("Node Type") in ("Index Scan", "Bitmap Heap Scan") and _num(n.get("Rows Removed by Filter")) * loops >= 10000:
                out.append({"key": f"plan:{conn}:idxfilter:{path}:{n.get('Index Name')}", "about": [f"{conn}/table/{path}"],
                            "text": f"plan: {n.get('Node Type')} on {path} via {n.get('Index Name')} then discards "
                                    f"{int(_num(n.get('Rows Removed by Filter')) * loops)} rows by filter "
                                    f"{clip(n.get('Filter'), 80)} — the index does not match the filter"})
            if res.get("analyze") and rel:
                ar, er = _num(n.get("Actual Rows")) * loops, _num(n.get("Plan Rows")) * loops
                if er and max(ar, er) >= 1000 and (ar / er > 10 or er / max(ar, 1) > 10):
                    out.append({"key": f"plan:{conn}:est:{path}", "about": [f"{conn}/table/{path}"],
                                "text": f"plan: estimates on {path} are off ×{max(ar / er, er / max(ar, 1)):.0f} "
                                        f"(est {int(er)}, actual {int(ar)}) — ANALYZE {path} / more statistics"})
            if "external" in str(n.get("Sort Method") or ""):
                out.append({"key": f"plan:{conn}:disksort", "about": [conn],
                            "text": f"plan: a sort spilled to disk ({n.get('Sort Space Used')} kB) — raise work_mem for "
                                    "this query or sort less"})
            for k in n.get("Plans") or []:
                walk(k)
        walk(res.get("plan") or {})
    elif engine == "mongodb":
        def walk(n):
            if n.get("stage") == "COLLSCAN":
                out.append({"key": f"plan:{conn}:collscan:{sha8(json.dumps(n.get('filter'), sort_keys=True))}",
                            "about": [conn], "text": f"plan: COLLSCAN (filter {clip(json.dumps(n.get('filter')), 80)})"
                                                     " — no index serves this query"})
            for k in ([n["inputStage"]] if n.get("inputStage") else []) + list(n.get("inputStages") or []):
                walk(k)
        walk(res.get("plan") or {})
    elif engine == "sqlite":
        for r in res.get("plan") or []:
            d = str(r.get("detail"))
            m = re.match(r"SCAN (\w+)", d)
            if m and "COVERING INDEX" not in d:
                out.append({"key": f"plan:{conn}:scan:{m.group(1)}", "about": [f"{conn}/table/{m.group(1)}"],
                            "text": f"plan: full scan of {m.group(1)} ({d})"})
    elif engine == "memgraph":
        for x in res.get("plan") or []:
            if re.search(r"ScanAll \(", str(x.get("op"))) and "ByLabel" not in str(x.get("op")):
                out.append({"key": f"plan:{conn}:scanall", "about": [conn],
                            "text": "plan: ScanAll — the query starts from every node; give the pattern a label "
                                    "(and index it)"})
    return out


def schema_insights(engine: str, nodes: List[dict], conn: str) -> List[dict]:
    out = []
    if engine == "postgres":
        for n in nodes:
            if n["kind"] != "table":
                continue
            m = n.get("meta") or {}
            path = n["path"]
            lead = {tuple(i.get("cols") or [])[:1] for i in m.get("indexes") or []}
            for f in m.get("fks") or []:
                cols = tuple(f.get("cols") or [])
                if cols and (cols[0],) not in lead:
                    out.append({"key": f"schema:{conn}:fknoidx:{path}:{','.join(cols)}", "kind": "schema",
                                "about": [n["id"], f"{conn}/column/{path}.{cols[0]}"],
                                "text": f"foreign key {path}({', '.join(cols)}) → {f.get('to')} has no index: lookups "
                                        f"by {cols[0]} and deletes on {f.get('to')} scan {path}"})
            if not m.get("pk") and _num(m.get("rows")) >= 1000:
                out.append({"key": f"schema:{conn}:nopk:{path}", "kind": "schema", "about": [n["id"]],
                            "text": f"{path} has no primary key (~{int(_num(m.get('rows')))} rows)"})
    elif engine == "mongodb":
        for n in nodes:
            if n["kind"] == "collection":
                m = n.get("meta") or {}
                if _num(m.get("rows")) >= 10000 and len(m.get("indexes") or []) <= 1:
                    out.append({"key": f"schema:{conn}:onlyid:{n['path']}", "kind": "schema", "about": [n["id"]],
                                "text": f"{n['path']}: {int(_num(m.get('rows')))} documents and only the _id index"})
    elif engine == "memgraph":
        for n in nodes:
            if n["kind"] == "label":
                m = n.get("meta") or {}
                if _num(m.get("count")) >= 10000 and not m.get("indexes"):
                    out.append({"key": f"schema:{conn}:noidx:{n['path']}", "kind": "schema", "about": [n["id"]],
                                "text": f"{n['path']}: {int(_num(m.get('count')))} nodes and no index"})
    return out


# ---------------------------------------------------------------- memory
def data_insights(conn: str, node: dict, prof: dict, mem) -> List[dict]:
    """What a data profile says that is worth knowing: always-NULL or mostly-NULL columns, constants, enum-like
    columns (their values), keys (unique in the sample), skew, ranges of dates, empty strings, negative amounts, keys
    without a TTL (redis). Each with a key data:<conn>:<object>:<column>:<rule> (found again: the same fact)."""
    out = []
    path = node.get("path")
    meta = node.get("meta") or {}
    pk = set(meta.get("pk") or [])
    n_sample = int(prof.get("sample") or 0)
    if n_sample < 20:
        return out
    for col in prof.get("cols") or []:
        name, n = col["name"], max(1, int(col.get("n") or 0))
        nulls = int(col.get("nulls") or 0) + int(col.get("missing") or 0)
        nn = n - nulls
        cn = mem.find_object(conn, f"{path}.{name}")
        about = [cn["id"]] if cn else [node["id"]]

        def add(rule: str, text: str):
            out.append({"key": f"data:{conn}:{path}:{name}:{rule}", "about": about,
                        "text": f"data of {path}.{name} on {conn}: {text} (profile of {n_sample} sampled, "
                                f"{utc_now()[:10]})"})
        if name.startswith("("):  # redis: (type) (ttl s) (bytes) of the sampled keys
            if name == "(ttl s)" and nulls / n >= 0.95 and n >= 20:
                out.append({"key": f"data:{conn}:{path}:ttl:none", "about": [node["id"]],
                            "text": f"data of {path} on {conn}: {100.0 * nulls / n:.0f}% of sampled keys have no TTL "
                                    f"(they never expire) ({utc_now()[:10]})"})
            if name == "(type)" and int(col.get("distinct") or 0) > 1:
                kinds = ", ".join(f"{v} {100.0 * k / n:.0f}%" for v, k in (col.get("top") or [])[:4])
                out.append({"key": f"data:{conn}:{path}:type:mixed", "about": [node["id"]],
                            "text": f"data of {path} on {conn}: keys of mixed types: {kinds} ({utc_now()[:10]})"})
            continue
        sn = col.get("stats_null")
        if nulls == n:
            add("null_all", "always NULL" + (" (missing from every document)" if col.get("missing") else ""))
            continue
        if nulls / n >= 0.5:
            add("null_most", f"NULL in {100.0 * nulls / n:.0f}% of rows" + (f" (pg_stats: {sn:.0f}%)" if sn is not None
                                                                              else ""))
        d = int(col.get("distinct") or 0)
        top = col.get("top") or []
        if d == 1 and nulls == 0:
            add("constant", f"one value only: {clip(json.dumps(top[0][0], default=str), 60)}")
            continue
        if 2 <= d <= 12 and nn >= 100 and col.get("type") in ("text", "int", "bool", "any"):
            vals = ", ".join(f"{clip(str(v), 30)} {100.0 * k / max(1, nn):.0f}%" for v, k in top[:6])
            add("enum", f"{d} values: {vals}" + (" …" if d > 6 else ""))
        if d == nn and nn >= 50 and name not in pk and col.get("type") not in ("num", "time", "json"):
            add("unique", "unique in the sample (a natural key? no unique index known)" if not pk else
                "unique in the sample (a candidate key)")
        if top and d > 1 and top[0][1] / max(1, nn) >= 0.9 and nn >= 50:
            add("skew", f"{100.0 * top[0][1] / nn:.0f}% of values are {clip(json.dumps(top[0][0], default=str), 40)}")
        if col.get("type") == "time" and col.get("min") and col.get("max"):
            add("range", f"spans {str(col['min'])[:19]} … {str(col['max'])[:19]}")
        if col.get("empty") and col["empty"] / max(1, nn) >= 0.2:
            add("empty", f"empty strings in {100.0 * col['empty'] / nn:.0f}% of rows")
        if col.get("neg") and re.search(r"amount|price|total|qty|quantity|cost|balance|count", name, re.I):
            add("negative", f"{col['neg']} negative values (min {col.get('min')})")
    return out


def ops_line(r: dict) -> str:
    """An audit record as one line."""
    return (f"{str(r.get('ts'))[:19]} {r.get('who')} {r.get('op')} {r.get('target') or ''} [{r.get('level')}"
            f"{' · ' + str(r.get('approval')) if r.get('approval') and r.get('approval') != 'read' else ''}] "
            f"{'ok' if r.get('ok') else 'FAILED'}" + (f" {rd.fmt_ms(r.get('ms'))}" if r.get("ms") else "")
            + f": {clip(line1(r.get('text')), 200)}" + (f" — {clip(r.get('error'), 160)}" if r.get("error") else ""))


class Memory:
    def __init__(self, home: str = HOME, uri: Optional[str] = dg.DEFAULT_URI, space: Optional[str] = None):
        self.home = home
        for d in BASE_DIRS + ("events/inbox", "events/done", "incidents", "backups", "ops"):
            os.makedirs(os.path.join(home, d), exist_ok=True)
        readme = os.path.join(home, "base", "README.md")
        if not os.path.exists(readme):
            dg.atomic_write(readme, BASE_README)
        self.state_path = os.path.join(home, "state.yaml")
        self.state = dg.load_yaml(self.state_path, {}) or {}
        self.space = os.environ.get("XPFI_SPACE") or space or self.state.get("space") or "xpfi"
        self.state["space"] = self.space
        self.state.setdefault("created", utc_now())
        self.state.setdefault("counters", {})
        self.state.setdefault("trusted", {})
        if not isinstance(self.state.get("folds"), dict):
            self.state["folds"] = {}  # schema id -> open (True) / closed (False); the SCHEMA pane's tree
        self.lock = threading.RLock()
        self.graph = dg.Graph(home, self.space, uri)
        self._index = None
        self._index_v = -1
        self._schemas: Dict[str, dict] = {}
        self.save_state()

    # ----- state
    def save_state(self):
        with self.lock:
            dg.save_yaml(self.state_path, self.state)

    def next_id(self, kind: str) -> int:
        with self.lock:
            c = self.state["counters"]
            c[kind] = int(c.get(kind) or 0) + 1
            self.save_state()
            return c[kind]

    @property
    def current(self) -> Optional[int]:
        v = self.state.get("current")
        return int(v) if v else None

    def set_current(self, n: Optional[int]):
        self.state["current"] = n
        self.save_state()

    # ----- gids
    def cg(self, n: int) -> str:
        return f"{self.space}:c{n}"

    def n_of(self, gid: str) -> Optional[int]:
        m = re.match(r"^" + re.escape(self.space) + r":c(\d+)$", gid or "")
        return int(m.group(1)) if m else None

    def conn_gid(self, name: str) -> str:
        return f"{self.space}:conn:{name}"

    def obj_gid(self, sid: str) -> str:
        return f"{self.space}:obj:{sid}"

    # ----- contexts
    def cdir(self, n: int) -> str:
        return os.path.join(self.home, f"c{n}")

    # ----- sub-contexts: c<n>.<k> = plan item k of context n, once xpfi delves into it
    @staticmethod
    def sid(n: int, k: int) -> str:
        return "base" if not n else f"c{n}.{k}"

    def sg(self, n: int, k: int) -> str:
        return f"{self.space}:base" if not n else f"{self.space}:c{n}.{k}"

    def sdir(self, n: int, k: int) -> str:
        """A sub-context's folder; n = 0: the base conversation's (base/chat)."""
        if not n:
            return os.path.join(self.home, CHAT_DIR)
        return os.path.join(self.cdir(n), f"c{n}.{k}")

    def files_dir(self, n: int, k: int) -> str:
        d = os.path.join(self.sdir(n, k), "files")
        os.makedirs(d, exist_ok=True)
        return d

    def sub(self, n: int, k: int) -> dict:
        return dg.load_yaml(os.path.join(self.sdir(n, k), "sub.yaml"), {}) or {}

    def subs(self, n: int) -> List[dict]:
        out = []
        for it in self.card(n).get("plan") or []:
            s = self.sub(n, int(it["k"])) if it.get("sub") else {}
            if s:
                out.append(s)
        return out

    def save_sub(self, s: dict):
        n, k = int(s["n"]), int(s["k"])
        s["updated"] = utc_now()
        if not n:                     # the base conversation: its evidence list (the latest 300), one graph node
            s["evidence"] = (s.get("evidence") or [])[-300:]
            with self.lock:
                dg.save_yaml(os.path.join(self.sdir(0, 0), "sub.yaml"), s)
                if not self.graph.get(self.sg(0, 0)):
                    self.graph.node("base", self.sg(0, 0), name="base", space=self.space, created=utc_now())
            return
        with self.lock:
            dg.save_yaml(os.path.join(self.sdir(n, k), "sub.yaml"), s)
            r = s.get("retro") or {}
            self.graph.node("sub", self.sg(n, k), id=s["id"], n=n, k=k, space=self.space, item=clip(s.get("item"), 400),
                            mode=s.get("mode") or "", status=s.get("status"), quota=int(s.get("quota") or 0),
                            used=int(s.get("used") or 0), extended=int(s.get("extended") or 0),
                            result=clip(s.get("result"), 600), rate=r.get("rate"), retro=clip(r.get("comment"), 300),
                            objective=clip(s.get("objective"), 200), started=s.get("started"), ended=s.get("ended"),
                            updated=s["updated"], evidence=len(s.get("evidence") or []))
            if ("PLANS", self.sg(n, k)) not in self.graph.m.out.get(self.cg(n), {}):
                self.graph.edge(self.cg(n), "PLANS", self.sg(n, k), k=k, ts=utc_now())

    def update_sub(self, n: int, k: int, fn) -> dict:
        with self.lock:
            s = self.sub(n, k)
            if not s:
                return s
            fn(s)
            self.save_sub(s)
            return s

    def parse_sid(self, ref) -> Optional[Tuple[int, int]]:
        m = re.match(r"^\s*c?(\d+)\.(\d+)\s*$", str(ref or ""))
        return (int(m.group(1)), int(m.group(2))) if m else None

    def exists(self, n) -> bool:
        try:
            return os.path.exists(os.path.join(self.cdir(int(n)), "card.yaml"))
        except (TypeError, ValueError):
            return False

    def card(self, n: int) -> dict:
        with self.lock:      # save() renames onto card.yaml under it: on Windows an open reader makes that rename fail
            return dg.load_yaml(os.path.join(self.cdir(n), "card.yaml"), {}) or {}

    def save(self, c: dict, graph: bool = True):
        n = int(c["n"])
        c["updated"] = utc_now()
        with self.lock:
            dg.save_yaml(os.path.join(self.cdir(n), "card.yaml"), c)
            if graph:
                last = (c.get("requests") or [{}])[-1]
                self.graph.node("context", self.cg(n), n=n, space=self.space, title=c.get("title"),
                                goal=clip(c.get("goal"), 800), conn=c.get("conn") or "", status=c.get("status"),
                                requests=int(c.get("archived") or 0) + len(c.get("requests") or []),
                                results=len(c.get("results") or []),
                                summary=clip(last.get("answer") or "", 600), next=clip(c.get("next"), 300),
                                created=c.get("created"), updated=c["updated"], digest=clip(c.get("digest"), 1200),
                                topics=self.topics(c), incident=c.get("incident"))

    @staticmethod
    def topics(c: dict, k: int = 30) -> str:
        """The words a context is about (stems): its vocabulary (archived requests), its requests, pins, title."""
        cnt = collections.Counter({str(w): int(v) for w, v in (c.get("vocab") or {}).items()})
        for r in c.get("requests") or []:
            cnt.update(dg.terms(r.get("text")))
            cnt.update(dg.terms(clip(r.get("answer"), 400)))
        for p in c.get("pinned") or []:
            cnt.update(dg.terms(p.get("path")) * 2)
        cnt.update(dg.terms(c.get("title")) * 2)
        return " ".join(w for w, _ in cnt.most_common(k))

    def update(self, n: int, fn, graph: bool = True) -> dict:
        with self.lock:
            c = self.card(n)
            if not c:
                return c
            fn(c)
            self.save(c, graph=graph)
            return c

    def cards(self) -> List[dict]:
        out = []
        base = self.home
        for d in os.listdir(base) if os.path.isdir(base) else []:
            m = re.match(r"^c(\d+)$", d)
            if m and self.exists(m.group(1)):
                out.append(self.card(int(m.group(1))))
        return sorted(out, key=lambda c: int(c.get("n") or 0))

    def new_context(self, goal: str, tail: Optional[int], conn: str = "", make_current: bool = True) -> dict:
        n = self.next_id("c")
        title = line1(goal.strip().split("\n", 1)[0], 80)
        c = {"n": n, "title": title, "goal": goal.strip(), "conn": conn, "status": "open", "created": utc_now(),
             "tail": tail, "requests": [], "results": [], "pinned": [], "facts": [], "measures": [], "tools": [],
             "links": [], "next": ""}
        self.save(c)
        if tail and self.exists(tail):
            self.graph.edge(self.cg(n), "TAIL", self.cg(tail), ts=utc_now())
        if conn:
            self.ensure_conn(conn)
            self.graph.edge(self.cg(n), "IN", self.conn_gid(conn))
        if make_current:
            self.set_current(n)
        return c

    def trace(self, n: int, rec: dict):
        dg.append_jsonl(os.path.join(self.cdir(n), "trace.jsonl"), {"ts": utc_now(), **rec})

    # ----- results: every result ever returned, kept to be shown again exactly
    def rpath(self, n: int, rid: int) -> str:
        return os.path.join(self.cdir(n), "results", f"r{rid}.json")

    def save_result(self, n: int, res: dict) -> dict:
        rid = self.next_id("r")
        res = dict(res, id=rid, c=n, ts=res.get("ts") or utc_now())
        dg.save_json(self.rpath(n, rid), res)
        self.update(n, lambda c: c.setdefault("results", []).append(rid), graph=False)
        return res

    def result(self, n: int, rid: int) -> Optional[dict]:
        return dg.load_json(self.rpath(n, rid))

    def results(self, n: int) -> List[dict]:
        d = os.path.join(self.cdir(n), "results")
        out = []
        try:
            names = os.listdir(d)
        except OSError:
            return out
        for name in names:
            m = re.match(r"^r(\d+)\.json$", name)
            if m:
                r = dg.load_json(os.path.join(d, name))
                if r:
                    out.append(r)
        return sorted(out, key=lambda r: int(r.get("id") or 0))

    def find_result(self, rid: int) -> Optional[dict]:
        base = self.home
        for d in os.listdir(base):
            if not re.match(r"^c\d+$", d):
                continue
            p = os.path.join(base, d, "results", f"r{rid}.json")
            if os.path.exists(p):
                return dg.load_json(p)
        return None

    def update_result(self, n: int, rid: int, fn) -> Optional[dict]:
        with self.lock:
            r = self.result(n, rid)
            if r is None:
                return None
            fn(r)
            dg.save_json(self.rpath(n, rid), r)
            return r

    # ----- exports: a big result written whole to a file of the context
    def exporting(self, rid: int, n: Optional[int] = None, path: str = ""):
        """Kept in state.yaml while an export runs (n given), dropped when it ends: what a crash left behind."""
        with self.lock:
            ex = self.state.setdefault("exporting", {})
            if n is None:
                ex.pop(str(rid), None)
            else:
                ex[str(rid)] = {"c": n, "path": path, "ts": utc_now()}
            self.save_state()

    def recover_exports(self) -> List[int]:
        """Exports a previous run left unfinished: their .part files go, their results say so."""
        out = []
        with self.lock:
            ex = dict(self.state.get("exporting") or {})
            for rid, x in ex.items():
                try:
                    os.remove(str(x.get("path") or "") + ".part")
                except OSError:
                    pass
                n = int(x.get("c") or 0)

                def fn(r):
                    e = r.get("export") or {}
                    if e.get("state") == "running":
                        r["export"] = dict(e, state="interrupted", error="xpfi stopped while it ran", done=utc_now())
                if n and self.update_result(n, int(rid), fn) is not None:
                    out.append(int(rid))
            self.state["exporting"] = {}
            self.save_state()
        return out

    def exported(self, n: int, rid: int, conn: str, fp: str, q: str, info: dict) -> str:
        """A finished export: a graph node (EXPORTED from the context, OF its query shape) and the card's list."""
        xg = f"{self.space}:x{rid}"
        self.graph.node("export", xg, path=info.get("path"), format=info.get("format"), rows=info.get("rows"),
                        bytes=info.get("bytes"), complete=bool(info.get("complete")), note=info.get("note") or "",
                        conn=conn, fp=clip(fp, 600), ctx=n, r=rid, space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "EXPORTED", xg, ts=utc_now())
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        if qg in self.graph.m.nodes:
            self.graph.edge(xg, "OF", qg)
        item = {"r": rid, "path": info.get("path"), "format": info.get("format"), "rows": info.get("rows"),
                "bytes": info.get("bytes"), "complete": bool(info.get("complete")), "note": info.get("note") or "",
                "conn": conn, "q": clip(q, 300), "ts": utc_now()}

        def upd(c):
            c["exports"] = [x for x in c.get("exports") or [] if x.get("path") != item["path"]] + [item]
        self.update(n, upd, graph=False)
        return xg

    def exports(self, n: Optional[int] = None) -> List[dict]:
        """A context's exports (n), else every context's, oldest first; each with its context n."""
        out = []
        for c in ([self.card(n)] if n else self.cards()):
            for x in c.get("exports") or []:
                out.append(dict(x, c=c.get("n")))
        return out

    # ----- connections
    def ensure_conn(self, name: str, engine: str = "", version: str = "", where: str = ""):
        props = {"name": name, "space": self.space}
        if engine:
            props["engine"] = engine
        if version:
            props["version"] = version
        if where:
            props["where"] = where
        cur = self.graph.get(self.conn_gid(name))
        if not cur or any(cur.get(k) != v for k, v in props.items()):
            self.graph.node("conn", self.conn_gid(name), **{**{k: v for k, v in cur.items() if not k.startswith("_")},
                                                           **props})

    # ----- schema snapshots
    def schema_path(self, conn: str, ext: str = ".json") -> str:
        return os.path.join(self.home, SCHEMA_DIR, re.sub(r"[^\w.-]+", "_", conn) + ext)

    def load_schema(self, conn: str) -> dict:
        if conn not in self._schemas:
            s = dg.load_json(self.schema_path(conn), None) or {}
            self._schemas[conn] = self._indexed(s)
        return self._schemas[conn]

    @staticmethod
    def _indexed(s: dict) -> dict:
        nodes = s.get("nodes") or []
        s["by_id"] = {x["id"]: x for x in nodes}
        kids: Dict[str, list] = collections.defaultdict(list)
        for x in nodes:
            if x.get("parent"):
                kids[x["parent"]].append(x["id"])
        s["kids"] = kids
        return s

    def save_schema(self, conn: str, engine: str, nodes: List[dict]) -> Tuple[List[str], List[str]]:
        """Keep the new snapshot; returns (added ids, removed ids) of the structural kinds."""
        old = self.load_schema(conn)
        old_ids = set((old.get("by_id") or {}).keys())
        s = {"conn": conn, "engine": engine, "ts": utc_now(), "nodes": nodes}
        dg.save_json(self.schema_path(conn), s)
        self._schemas[conn] = self._indexed(dict(s))
        kinds = ("table", "view", "column", "index", "collection", "label", "edge", "field")
        new_ids = {x["id"] for x in nodes if x["kind"] in kinds}
        old_ids = {i for i in old_ids if (old["by_id"][i]["kind"] in kinds)}
        added = sorted(new_ids - old_ids) if old_ids else []
        removed = sorted(old_ids - new_ids) if old_ids else []
        if added or removed:
            dg.append_jsonl(self.schema_path(conn, ".log.jsonl"),
                            {"ts": utc_now(), "added": added[:200], "removed": removed[:200]})
        return added, removed

    def find_object(self, conn: str, ref: str) -> Optional[dict]:
        """A schema node by id, path, or name (public.orders, orders, orders.customer_id, :Person, user:*)."""
        s = self.load_schema(conn)
        by = s.get("by_id") or {}
        ref = str(ref or "").strip().strip('"').strip("`")
        if not ref:
            return None
        if ref in by:
            return by[ref]
        nodes = list(by.values())
        order = {"table": 0, "collection": 0, "label": 0, "pattern": 0, "view": 1, "edge": 1, "column": 2, "field": 2,
                 "prop": 2, "index": 3, "key": 4, "schema": 5, "db": 5, "group": 6, "conn": 7}
        cands = [x for x in nodes if x["path"] == ref] or \
                [x for x in nodes if x["path"].endswith("." + ref) or x["path"].endswith(":" + ref)] or \
                [x for x in nodes if x["name"] == ref] or \
                [x for x in nodes if x["path"].lower() == ref.lower() or x["name"].lower() == ref.lower()]
        if not cands:
            return None
        return sorted(cands, key=lambda x: order.get(x["kind"], 9))[0]

    def children(self, conn: str, sid: str) -> List[dict]:
        s = self.load_schema(conn)
        return [s["by_id"][k] for k in (s.get("kids") or {}).get(sid, []) if k in s["by_id"]]

    def conn_of(self, sid: str) -> str:
        return str(sid).split("/", 1)[0]

    def ensure_object(self, sid: str) -> Optional[str]:
        """The object's node in the graph (made the first time it matters), with HAS from its table."""
        conn = self.conn_of(sid)
        node = (self.load_schema(conn).get("by_id") or {}).get(sid)
        gid = self.obj_gid(sid)
        if node is None:
            if gid in self.graph.m.nodes:
                return gid
            kind, _, path = sid.partition("/")[2].partition("/")
            if not kind:
                return None
            self.graph.node("object", gid, conn=conn, kind=kind, path=path, name=path, space=self.space)
            self.ensure_conn(conn)
            self.graph.edge(gid, "IN", self.conn_gid(conn))
            return gid
        if node["kind"] == "conn":
            self.ensure_conn(conn)
            return self.conn_gid(conn)
        m = node.get("meta") or {}
        props = {"conn": conn, "kind": node["kind"], "path": node["path"], "name": node["name"],
                 "detail": node.get("detail") or "", "space": self.space}
        for k in ("rows", "bytes", "count"):
            if m.get(k) is not None:
                props[k] = m[k]
        new = gid not in self.graph.m.nodes
        self.graph.node("object", gid, **props)
        if new:
            self.ensure_conn(conn)
            self.graph.edge(gid, "IN", self.conn_gid(conn))
            parent = node.get("parent")
            pnode = (self.load_schema(conn).get("by_id") or {}).get(parent) if parent else None
            if pnode is not None and pnode["kind"] in ("table", "view", "collection", "label") and \
                    node["kind"] in ("column", "index", "field", "prop"):
                pg_ = self.ensure_object(pnode["id"])
                if pg_:
                    self.graph.edge(pg_, "HAS", gid)
            for f in m.get("fks") or []:
                to = (self.find_object(conn, f.get("to")) or {}).get("id")
                if to and self.obj_gid(to) in self.graph.m.nodes:
                    self.graph.edge(gid, "REFERS", self.obj_gid(to), cols=",".join(f.get("cols") or []))
        return gid

    # ----- facts: idempotent by key; a rule that no longer fires resolves its fact
    def fact(self, text: str, kind: str = "fact", n: Optional[int] = None, conn: str = "",
             about: Optional[List[str]] = None, key: str = "") -> str:
        if key:
            gid = f"{self.space}:f:{sha8(key)}"
        else:
            gid = f"{self.space}:f{self.next_id('f')}"
        cur = self.graph.get(gid)
        props = {"text": clip(text.strip(), 1200), "kind": kind, "space": self.space, "conn": conn,
                 "key": key or "", "last": utc_now(), "seen": int(cur.get("seen") or 0) + 1,
                 "created": cur.get("created") or utc_now(), "resolved": None}
        if n:
            props["n"] = cur.get("n") or n
        self.graph.write({"op": "node", "kind": "fact", "gid": gid, "props": props})
        if n and self.exists(n):
            self.graph.edge(self.cg(n), "FOUND", gid, ts=utc_now())
            self.update(n, lambda c: c.setdefault("facts", []).append(gid) if gid not in (c.get("facts") or [])
                        else None, graph=False)
        for sid in about or []:
            og = self.ensure_object(sid)
            if og:
                self.graph.edge(gid, "ABOUT", og)
        return gid

    def resolve(self, prefix: str, keep: set):
        """Facts whose key starts with prefix and that the rules did not find again: resolved now."""
        for g, p in list(self.graph.m.nodes.items()):
            if p.get("_k") == "fact" and str(p.get("key") or "").startswith(prefix) and p.get("key") not in keep \
                    and not p.get("resolved"):
                self.graph.write({"op": "node", "kind": "fact", "gid": g, "props": {"resolved": utc_now()}})

    def facts_about(self, gids: List[str], limit: int = 10, include_resolved: bool = False) -> List[dict]:
        seen, out = set(), []
        for og in gids:
            for (t, f), _ in self.graph.m.inn.get(og, {}).items():
                if t == "ABOUT" and f not in seen:
                    p = self.graph.get(f)
                    if p and (include_resolved or not p.get("resolved")):
                        seen.add(f)
                        out.append(dict(p, gid=f))
        out.sort(key=lambda p: (str(p.get("last") or "")), reverse=True)
        return out[:limit]

    def steer(self, n: int, text: str, kind: str = "steer") -> str:
        gid = f"{self.space}:s{self.next_id('s')}"
        self.graph.node("steer", gid, text=clip(text, 1200), kind=kind, n=n, space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "STEERED", gid, ts=utc_now())
        return gid

    # ----- query shapes and measures
    def ran(self, n: int, conn: str, engine: str, fp: str, ms: float, objects: List[str]) -> str:
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        cur = self.graph.get(qg)
        runs = int(cur.get("runs") or 0) + 1
        avg = (float(cur.get("avg_ms") or 0) * (runs - 1) + float(ms or 0)) / runs
        self.graph.node("query", qg, fp=clip(fp, 1000), conn=conn, engine=engine, runs=runs, avg_ms=round(avg, 3),
                        max_ms=round(max(float(cur.get("max_ms") or 0), float(ms or 0)), 3),
                        last_ms=round(float(ms or 0), 3), last=utc_now(), space=self.space)
        if n and self.exists(n):
            self.graph.bump(self.cg(n), "RAN", qg, 1.0, "", last=utc_now(), ms=round(float(ms or 0), 3))
        for sid in objects:
            og = self.ensure_object(sid)
            if og:
                if (("USES", og) not in self.graph.m.out.get(qg, {})):
                    self.graph.edge(qg, "USES", og)
                if n and self.exists(n):
                    self.graph.bump(self.cg(n), "TOUCHED", og, 1.0, "", last=utc_now())
        return qg

    def measure(self, n: int, conn: str, fp: str, res: dict) -> str:
        mg = f"{self.space}:m{self.next_id('m')}"
        self.graph.node("measure", mg, label=res.get("label") or "", p50=res.get("p50"), p95=res.get("p95"),
                        min=res.get("min"), max=res.get("max"), n=res.get("n"), fp=clip(fp, 600), conn=conn, ctx=n,
                        r=res.get("id"), space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "MEASURED", mg, ts=utc_now())
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        if qg in self.graph.m.nodes:
            self.graph.edge(mg, "OF", qg)
        self.update(n, lambda c: c.setdefault("measures", []).append(
            {"gid": mg, "r": res.get("id"), "label": res.get("label") or "", "p50": res.get("p50"),
             "p95": res.get("p95"), "fp": clip(fp, 300), "conn": conn, "ts": utc_now()}), graph=False)
        return mg

    # ----- tools
    def tool_path(self, name: str) -> str:
        return os.path.join(self.home, TOOL_DIR, re.sub(r"[^\w-]+", "_", name) + ".yaml")

    def tools(self) -> List[dict]:
        out = []
        d = os.path.join(self.home, TOOL_DIR)
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if f.endswith(".yaml"):
                t = dg.load_yaml(os.path.join(d, f), {})
                if t and t.get("name"):
                    out.append(t)
        return out

    def tool(self, name: str) -> Optional[dict]:
        t = dg.load_yaml(self.tool_path(name), None)
        return t if t and t.get("name") else None

    def save_tool(self, n: int, spec: dict) -> dict:
        cur = self.tool(spec["name"]) or {}
        versions = list(cur.get("versions") or [])
        if cur:
            versions.append({k: cur.get(k) for k in ("version", "engine", "description", "params", "steps",
                                                     "created")})
        t = {"name": spec["name"], "engine": spec.get("engine") or "", "description": spec.get("description") or "",
             "params": list(spec.get("params") or []), "steps": list(spec.get("steps") or []),
             "version": int(cur.get("version") or 0) + 1, "created": utc_now(), "by": f"c{n}",
             "versions": versions[-10:]}
        dg.save_yaml(self.tool_path(t["name"]), t)
        tg_ = f"{self.space}:tool:{t['name']}"
        self.graph.node("tool", tg_, name=t["name"], engine=t["engine"], description=clip(t["description"], 400),
                        params=" ".join(t["params"]), version=t["version"], space=self.space, steps=len(t["steps"]))
        if n and self.exists(n):
            self.graph.edge(self.cg(n), "MADE", tg_, version=t["version"], ts=utc_now())
            self.update(n, lambda c: c.setdefault("tools", []).append({"name": t["name"], "v": t["version"],
                                                                        "made": True}), graph=False)
        return t

    def used_tool(self, n: int, name: str):
        tg_ = f"{self.space}:tool:{name}"
        if tg_ in self.graph.m.nodes and n and self.exists(n):
            self.graph.bump(self.cg(n), "USED", tg_, 1.0, "", last=utc_now())
            c = self.card(n)
            if not any(x.get("name") == name for x in c.get("tools") or []):
                self.update(n, lambda cc: cc.setdefault("tools", []).append({"name": name, "used": True}),
                            graph=False)

    # ----- pins
    def pin(self, n: int, sid: str) -> bool:
        """Toggle: True when sid is pinned now."""
        conn = self.conn_of(sid)
        node = (self.load_schema(conn).get("by_id") or {}).get(sid) or {}
        c = self.card(n)
        pinned = c.get("pinned") or []
        if any(p.get("id") == sid for p in pinned):
            self.update(n, lambda cc: cc.__setitem__("pinned", [p for p in pinned if p.get("id") != sid]),
                        graph=False)
            og = self.obj_gid(sid) if node.get("kind") != "conn" else self.conn_gid(conn)
            self.graph.unedge(self.cg(n), "PINNED", og)
            return False
        item = {"id": sid, "conn": conn, "kind": node.get("kind") or "", "path": node.get("path") or sid,
                "name": node.get("name") or sid, "ts": utc_now()}
        og = self.ensure_object(sid)

        def upd(cc):
            cc.setdefault("pinned", []).append(item)
            if not cc.get("conn"):
                cc["conn"] = conn
        self.update(n, upd)
        if og:
            self.graph.edge(self.cg(n), "PINNED", og, ts=utc_now())
        return True

    # ----- recall
    def index(self) -> dg.BM25:
        with self.lock:
            if self._index is not None and self._index_v == self.graph.version:
                return self._index
            ix = dg.BM25()
            for g, p in list(self.graph.m.nodes.items()):
                k = p.get("_k")
                if k == "context":
                    ix.add(g, f"{p.get('title', '')} {p.get('goal', '')} {p.get('summary', '')}")
                elif k in ("fact", "steer"):
                    ix.add(g, p.get("text", ""))
                elif k == "tool":
                    ix.add(g, f"{p.get('name', '')} {p.get('description', '')}")
                elif k == "query":
                    ix.add(g, p.get("fp", ""))
                elif k == "object":
                    ix.add(g, f"{p.get('path', '')} {p.get('kind', '')} {p.get('conn', '')}")
                elif k == "sub":
                    ix.add(g, f"{p.get('item', '')} {p.get('item', '')} {p.get('result', '')} {p.get('retro', '')} "
                              f"{p.get('objective', '')} {p.get('mode', '')}")
                elif k in ("trail", "doc", "event"):
                    ix.add(g, f"{p.get('name', '')} {p.get('topic', '')} {p.get('why', '')} {p.get('title', '')} "
                              f"{p.get('text', '')} {p.get('points', '')}")
                elif k == "export":
                    ix.add(g, f"export file {os.path.basename(str(p.get('path') or ''))} {p.get('format', '')} "
                              f"{p.get('conn', '')} {p.get('fp', '')}")
            self._index, self._index_v = ix, self.graph.version
            return ix

    def describe(self, g: str, width: int = 200) -> str:
        p = self.graph.get(g)
        k = p.get("_k")
        if k == "context":
            return (f"context c{p.get('n')} \"{clip(p.get('title'), 70)}\" ({p.get('status') or '?'})"
                    + (f": {clip(line1(p.get('summary')), width)}" if p.get("summary") else ""))
        if k == "fact":
            return (f"{p.get('kind') or 'fact'}{' (resolved)' if p.get('resolved') else ''}: "
                    f"{clip(line1(p.get('text')), width)}")
        if k == "tool":
            return f"tool {p.get('name')}({p.get('params') or ''}) v{p.get('version')}: {clip(p.get('description'), width)}"
        if k == "query":
            return (f"query shape on {p.get('conn')} ×{p.get('runs')} avg {rd.fmt_ms(p.get('avg_ms'))}: "
                    f"{clip(line1(p.get('fp')), width)}")
        if k == "object":
            return f"{p.get('kind')} {p.get('path')} ({p.get('conn')})" + (f" {p.get('detail')}" if p.get("detail")
                                                                          else "")
        if k == "measure":
            return f"bench {p.get('label') or ''} p50 {rd.fmt_ms(p.get('p50'))} p95 {rd.fmt_ms(p.get('p95'))}"
        if k == "steer":
            return f"user {p.get('kind') or 'said'}: {clip(line1(p.get('text')), width)}"
        if k == "conn":
            return f"connection {p.get('name')} ({p.get('engine')} {p.get('version') or ''})"
        if k == "sub":
            rate = p.get("rate")
            return (f"{p.get('id')} \"{clip(p.get('item'), 80)}\" ({str(p.get('status') or '?').replace('_', ' ')}"
                    + (f", {int(rate):+d}" if rate is not None else "") + f") in \"{clip(p.get('objective'), 50)}\""
                    + (f": {clip(line1(p.get('result')), width)}" if p.get("result") else "")
                    + (f" ✎ {clip(p.get('retro'), 160)}" if p.get("retro") else ""))
        if k == "trail":
            return f"{p.get('kind') or 'trail'} {p.get('name')}: {p.get('points')}" + (f" ({clip(p.get('why'), 100)})"
                                                                                       if p.get("why") else "")
        if k == "doc":
            return f"document {p.get('name')}: {clip(p.get('title'), width)}"
        if k == "event":
            return f"event e{p.get('id')} from {p.get('source')}: {clip(p.get('title'), width)} ({p.get('status')})"
        if k == "evidence":
            return f"evidence of {p.get('sub')}: {p.get('action')} {clip(p.get('what'), 100)} → {rd.home_path(p.get('path'))}"
        if k == "export":
            return (f"export r{p.get('r')} of c{p.get('ctx')}: {p.get('rows')} {rd.export_unit(p.get('format'))} {p.get('format')} "
                    f"{rd.human_bytes(p.get('bytes'))}{'' if p.get('complete') else ' (partial)'} → "
                    f"{rd.home_path(p.get('path'))} · {clip(line1(p.get('fp')), max(40, width - 80))}")
        return g

    def recall(self, query: str, here: Optional[int] = None, k: int = 8, kinds=None, exclude=()) -> List[dict]:
        ix = self.index()
        excl = set(exclude)
        if here:
            excl.add(self.cg(here))

        def ok(g):
            kd = self.graph.m.kind(g)
            return g not in excl and kd not in dg.HUBS and (not kinds or kd in kinds)

        lex = [g for g, _ in ix.search(query, 40, keep=ok)] if query else []
        graph_rank, why_graph = [], {}
        if here:
            nb, _ = self.graph.neighbors(self.cg(here), 30)
            graph_rank = [g for g, _, _ in nb if ok(g) and g in self.graph.m.nodes]
            why_graph = {g: w for g, _, w in nb}
        fused: Dict[str, float] = collections.defaultdict(float)
        for rank, g in enumerate(lex):
            fused[g] += 1.0 / (60 + rank)
        for rank, g in enumerate(graph_rank):
            fused[g] += 0.8 / (60 + rank)
        lex_set = set(lex[:15])
        out = []
        for g, s in sorted(fused.items(), key=lambda kv: -kv[1])[:k]:
            why = (["words"] if g in lex_set else []) + ([why_graph[g]] if g in why_graph else [])
            out.append({"gid": g, "kind": self.graph.m.kind(g), "score": round(s * 100, 2),
                        "why": "+".join(why) or "?", "line": self.describe(g)})
        return out

    # ----- what the contexts around one know
    def objects_of(self, n: int) -> Dict[str, float]:
        """The objects context n pinned (weight 3) or touched (its weight)."""
        out: Dict[str, float] = {}
        for (t, b), p in self.graph.m.out.get(self.cg(n), {}).items():
            if t == "PINNED":
                out[b] = out.get(b, 0) + 3.0
            elif t == "TOUCHED":
                out[b] = out.get(b, 0) + min(3.0, float(p.get("weight") or 1.0))
        return out

    def neighbours(self, n: int, limit: int = 6) -> List[dict]:
        cg_ = self.cg(n)
        m = self.graph.m
        score: Dict[int, float] = collections.defaultdict(float)
        why: Dict[int, List[str]] = collections.defaultdict(list)
        shared: Dict[int, List[str]] = collections.defaultdict(list)
        c = self.card(n)
        if c.get("tail") and self.exists(c["tail"]):
            score[c["tail"]] += 5
            why[c["tail"]].append("tail")
        for (t, a), _ in m.inn.get(cg_, {}).items():
            if t == "TAIL":
                k = self.n_of(a)
                if k:
                    score[k] += 4
                    why[k].append("came after")
        mine = self.objects_of(n)
        for og, w in mine.items():
            for (t, a), p in m.inn.get(og, {}).items():
                if t in ("PINNED", "TOUCHED") and a != cg_:
                    k = self.n_of(a)
                    if k:
                        score[k] += w * (3.0 if t == "PINNED" else min(3.0, float(p.get("weight") or 1.0))) * 0.3
                        nm = (m.nodes.get(og) or {}).get("path") or og
                        if nm not in shared[k]:
                            shared[k].append(nm)
        for (t, b), p in m.out.get(cg_, {}).items():
            if t == "RELATED":
                k = self.n_of(b)
                if k:
                    score[k] += float(p.get("weight") or 1.0)
                    why[k].append("+".join(p.get("kinds") or ["related"]))
        out = []
        for k, s in sorted(score.items(), key=lambda kv: -kv[1])[:limit]:
            if not self.exists(k) or k == n:
                continue
            kc = self.card(k)
            last = next((r for r in reversed(kc.get("requests") or []) if r.get("answer")), {})
            kog = {og for og in self.objects_of(k)}
            fs = [f for f in self.facts_about([og for og in mine if og in kog], 3)] if mine else []
            if not fs:
                fs = [dict(self.graph.get(g), gid=g) for g in (kc.get("facts") or [])[-2:] if self.graph.get(g)]
            best = None
            for ms in kc.get("measures") or []:
                if best is None or float(ms.get("p50") or 1e18) < float(best.get("p50") or 1e18):
                    best = ms
            exps = [{"r": x.get("r"), "path": x.get("path"), "rows": x.get("rows"), "format": x.get("format")}
                    for x in (kc.get("exports") or [])[-2:]]
            out.append({"n": k, "title": kc.get("title"), "status": kc.get("status"), "exports": exps,
                        "why": why.get(k) or
                        (["shares " + ", ".join(shared[k][:3])] if shared.get(k) else ["near"]),
                        "shared": shared.get(k, [])[:4], "answer": last.get("answer") or "", "next": kc.get("next"),
                        "facts": [f.get("text") for f in fs if f.get("text")][:2],
                        "tools": [t.get("name") for t in kc.get("tools") or [] if t.get("made")][:3],
                        "measure": best, "score": round(s, 2)})
        return out

    # ----- the chat history: old requests go to disk (history.jsonl), the card keeps the last ones and a digest
    def hpath(self, n: int) -> str:
        return os.path.join(self.cdir(n), "history.jsonl")

    def archive(self, n: int, keep: int) -> List[dict]:
        """Requests beyond the last keep move to history.jsonl; their words stay in the card's vocabulary."""
        with self.lock:
            c = self.card(n)
            reqs = c.get("requests") or []
            if not c or len(reqs) <= keep:
                return []
            old, c["requests"] = reqs[:-keep], reqs[-keep:]
            for r in old:
                dg.append_jsonl(self.hpath(n), r)
            voc = collections.Counter({str(w): int(v) for w, v in (c.get("vocab") or {}).items()})
            for r in old:
                voc.update(dg.terms(r.get("text")))
                voc.update(dg.terms(clip(r.get("answer"), 400)))
            c["vocab"] = dict(voc.most_common(60))
            c["archived"] = int(c.get("archived") or 0) + len(old)
            self.save(c)
            return old

    def history(self, n: int) -> List[dict]:
        return list(dg.read_jsonl(self.hpath(n)))

    def history_search(self, n: int, query: str, k: int = 6) -> List[str]:
        """The archived requests (and the turns of every request) of context n that match the words."""
        ix = dg.BM25()
        docs: Dict[str, str] = {}
        for r in self.history(n):
            key = f"q{r.get('k')}"
            docs[key] = (f"request {r.get('k')} ({when(r.get('ts'))[:16]}): » {clip(r.get('text'), 300)} → "
                         f"{clip(line1(r.get('answer') or '(no answer)'), 400)}")
            ix.add(key, f"{r.get('text')} {r.get('answer')}")
        for i, t in enumerate(dg.read_jsonl(os.path.join(self.cdir(n), "trace.jsonl"))):
            if t.get("k") == "act":
                a = t.get("a") or {}
                key = f"t{i}"
                docs[key] = (f"request {t.get('rk')} turn {t.get('turn')}: {a.get('action')} "
                             f"{clip(line1(a.get('q') or a.get('object') or a.get('text') or a.get('cmd') or ''), 160)}"
                             f" → {clip(line1(t.get('r')), 300)}")
                ix.add(key, f"{a.get('action')} {json.dumps(a, ensure_ascii=False)} {t.get('r')}")
        if not query.strip():
            return [docs[k] for k in list(docs)[-k:]]
        return [docs[key] for key, _ in ix.search(query, k)]

    # ----- the audit trail
    def audit(self, who: str = "xpfi", op: str = "", target: str = "", text: str = "", level: str = "read",
              ok: bool = True, c: Optional[int] = None, approval: str = "", ms=None, error: str = "", rows=None,
              ts: str = "", conn: str = ""):
        rec = {"ts": ts or utc_now(), "who": who, "op": op, "target": target, "conn": conn, "level": level,
               "approval": approval or ("read" if level == "read" else ""), "ok": bool(ok), "c": c, "ms": ms,
               "rows": rows, "text": clip(ops.mask_cmd(text), 1200), "error": clip(ops.mask_cmd(error), 400)}
        rec = {k: v for k, v in rec.items() if v not in (None, "")}
        path = os.path.join(self.home, "audit.jsonl")
        with self.lock:
            try:
                if os.path.getsize(path) > 20 * 1024 * 1024:
                    dg.replace(path, os.path.join(self.home, f"audit.{ops.stamp()}.jsonl"))
            except OSError:
                pass
            dg.append_jsonl(path, rec)

    def audit_tail(self, words: str = "", k: int = 100, c: Optional[int] = None) -> List[dict]:
        path = os.path.join(self.home, "audit.jsonl")
        tail: collections.deque = collections.deque(maxlen=20000)
        try:
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    tail.append(ln)
        except OSError:
            return []
        ws = [w.lower() for w in str(words or "").split()]
        out = []
        for ln in reversed(tail):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if c and r.get("c") != c:
                continue
            if ws:
                hay = " ".join(str(r.get(x) or "") for x in ("who", "op", "target", "conn", "level", "approval",
                                                              "text", "error")).lower()
                if "failed" in ws and r.get("ok"):
                    continue
                if not all(w in hay for w in ws if w != "failed"):
                    continue
            out.append(r)
            if len(out) >= k:
                break
        return list(reversed(out))

    def metrics(self, rec: dict):
        path = os.path.join(self.home, "ops", "metrics.jsonl")
        with self.lock:
            dg.append_jsonl(path, {"ts": utc_now(), **rec})
            try:
                if os.path.getsize(path) > 4 * 1024 * 1024:
                    with open(path, encoding="utf-8") as f:
                        lines = f.readlines()
                    dg.atomic_write(path, "".join(lines[len(lines) // 2:]))
            except OSError:
                pass

    # ----- incidents
    def ig(self, i: int) -> str:
        return f"{self.space}:i{i}"

    def incident_path(self, i: int) -> str:
        return os.path.join(self.home, "incidents", f"i{int(i)}.yaml")

    def incident(self, i) -> Optional[dict]:
        i = self.incident_id(i)
        return (dg.load_yaml(self.incident_path(i), None) or None) if i else None

    def incident_id(self, ref) -> Optional[int]:
        m = re.match(r"^\s*i?(\d+)\s*$", str(ref if ref is not None else ""))
        return int(m.group(1)) if m else None

    def incidents(self, statuses=None) -> List[dict]:
        out = []
        d = os.path.join(self.home, "incidents")
        for f in os.listdir(d) if os.path.isdir(d) else []:
            m = re.match(r"^i(\d+)\.yaml$", f)
            if m:
                x = dg.load_yaml(os.path.join(d, f), None)
                if x and (not statuses or x.get("status") in statuses):
                    out.append(x)
        return sorted(out, key=lambda x: int(x.get("id") or 0))

    def save_incident(self, inc: dict):
        with self.lock:
            dg.save_yaml(self.incident_path(inc["id"]), inc)
            self.graph.node("incident", self.ig(inc["id"]), id=inc["id"], title=inc.get("title"), sev=inc.get("sev"),
                            status=inc.get("status"), target=inc.get("target"), kind=inc.get("kind"),
                            kinds=list(inc.get("kinds") or []), conn=inc.get("conn") or "", opened=inc.get("opened"),
                            mitigated=inc.get("mitigated"), resolved=inc.get("resolved"),
                            cause=clip(inc.get("cause"), 600), fix=clip(inc.get("fix"), 600),
                            lesson=clip(inc.get("lesson"), 600), ctx=inc.get("context"), space=self.space)

    def target_gid(self, target: str) -> Optional[str]:
        """The graph node an incident is ON: a container (containers/container/<name>) or a connection."""
        if not target:
            return None
        if target.startswith("conn:"):
            self.ensure_conn(target[5:])
            return self.conn_gid(target[5:])
        return self.ensure_object(ops.obj_id(target))

    def open_incident(self, key: str, title: str, sev: int, target: str, kind: str, conn: str,
                      detail: str = "") -> Tuple[dict, str]:
        """(incident, "new" | "same" (one is open for this key: a line in its timeline) | "again" (mitigated in the
        last hour and back: reopened))."""
        with self.lock:
            for x in reversed(self.incidents(("open", "investigating", "mitigated", "resolved"))):
                if x.get("key") != key:
                    continue
                if x["status"] == "resolved":
                    # a lingering symptom (the connection, the health check) of the outage just resolved is its tail;
                    # the container dying again is a new incident (SEEN BEFORE shows this one)
                    if time.time() - ops.iso_ts(x.get("resolved")) > 90 or kind not in ("conn", "unhealthy",
                                                                                         "recovery", "restarting"):
                        continue
                    x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "signal", "who": "monitor",
                                                         "text": f"right after it was resolved: {title}"})
                    self.save_incident(x)
                    return x, "same"     # the tail of the outage just resolved, not a new one
                if x["status"] == "mitigated":
                    if time.time() - ops.iso_ts(x.get("mitigated")) > 3600:
                        continue
                    x["status"] = "open"
                    x["mitigated"] = None
                    x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "signal", "who": "monitor",
                                                         "text": f"again: {title}"})
                    x["sev"] = min(int(x.get("sev") or 3), int(sev))
                    x["count"] = int(x.get("count") or 1) + 1
                    self.save_incident(x)
                    return x, "again"
                tl = x.setdefault("timeline", [])
                recent = [e for e in tl[-6:] if e.get("kind") == "signal" and e.get("text") == title]
                if not recent:
                    tl.append({"ts": utc_now(), "kind": "signal", "who": "monitor", "text": title})
                if kind not in (x.get("kinds") or []):
                    x["kinds"] = list(x.get("kinds") or []) + [kind]
                x["sev"] = min(int(x.get("sev") or 3), int(sev))
                x["count"] = int(x.get("count") or 1) + 1
                x["last"] = utc_now()
                self.save_incident(x)
                return x, "same"
            i = self.next_id("i")
            inc = {"id": i, "key": key, "title": clip(title, 200), "sev": int(sev), "status": "open",
                   "target": target, "kind": kind, "kinds": [kind], "conn": conn, "opened": utc_now(),
                   "last": utc_now(), "count": 1, "detail": clip(detail, 2000), "context": None, "mitigated": None,
                   "resolved": None, "cause": "", "fix": "", "lesson": "",
                   "timeline": [{"ts": utc_now(), "kind": "signal", "who": "monitor", "text": title}]}
            self.save_incident(inc)
            tg = self.target_gid(target)
            if tg:
                self.graph.edge(self.ig(i), "ON", tg)
            return inc, "new"

    def incident_event(self, i: int, text: str, kind: str = "note", who: str = "xpfi"):
        with self.lock:
            x = self.incident(i)
            if not x:
                return
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": kind, "who": who, "text": clip(text, 1000)})
            self.save_incident(x)

    def set_incident(self, i: int, status: str, why: str = "", who: str = "xpfi"):
        with self.lock:
            x = self.incident(i)
            if not x or x.get("status") == status:
                return
            x["status"] = status
            if status == "mitigated":
                x["mitigated"] = utc_now()
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "status", "who": who,
                                                 "text": f"{status}" + (f": {why}" if why else "")})
            self.save_incident(x)
            n = x.get("context")
            if n and self.exists(n):
                self.update(n, lambda c: c.__setitem__("incident_status", status), graph=False)

    def resolve_incident(self, i: int, cause: str, fix: str, lesson: str, who: str = "xpfi",
                         n: Optional[int] = None) -> Optional[str]:
        """Resolved, with the post-mortem; the lesson becomes a fact (kind lesson) the next incident on the same
        target, or of the same kind, is shown ([SEEN BEFORE], LEARNED)."""
        with self.lock:
            x = self.incident(i)
            if not x:
                return None
            x.update(status="resolved", resolved=utc_now(), cause=clip(cause, 1500), fix=clip(fix, 1500),
                     lesson=clip(lesson, 1500))
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "status", "who": who,
                                                 "text": f"resolved: {clip(cause, 300)}"})
            self.save_incident(x)
        about = [ops.obj_id(x['target'])] if x.get("target") and not str(x["target"]).startswith("conn:") \
            else []
        fg = self.fact(f"lesson from incident i{i} ({x.get('target')}: {x.get('title')}): {lesson}"
                       + (f" — cause: {cause}" if cause else "") + (f" — fix: {fix}" if fix else ""), "lesson",
                       n=n or x.get("context"), conn=x.get("conn") or "", about=about, key=f"lesson:incident:{i}")
        self.graph.edge(self.ig(i), "LEARNED", fg, ts=utc_now())
        c = x.get("context")
        if c and self.exists(c):
            self.update(c, lambda cc: cc.update(incident_status="resolved", status="idle"))
        return fg

    def link_incident(self, i: int, n: int):
        with self.lock:
            x = self.incident(i)
            if not x:
                return
            x["context"] = n
            self.save_incident(x)
        self.graph.edge(self.cg(n), "HANDLES", self.ig(i), ts=utc_now())
        self.update(n, lambda c: c.update(incident=i, incident_status=x.get("status")), graph=True)

    def similar_incidents(self, i: int, limit: int = 5) -> List[dict]:
        """Earlier incidents on the same target or of the same kind, those with a cause first."""
        x = self.incident(i) or {}
        out = []
        for y in self.incidents():
            if y["id"] == i:
                continue
            same_t = y.get("target") == x.get("target")
            same_k = bool(set(y.get("kinds") or [y.get("kind")]) & set(x.get("kinds") or [x.get("kind")]))
            if same_t or same_k:
                out.append((2 * same_t + same_k + (1 if y.get("lesson") else 0), y.get("opened") or "", y))
        out.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [y for _, _, y in out[:limit]]

    def last_context_on(self, conn: str, ct: str) -> Optional[int]:
        """The latest incident context on the same container (incidents chain by target in CONTEXTS)."""
        for y in reversed(self.incidents()):
            if ct and y.get("target") == ct and y.get("context") and self.exists(y["context"]):
                return int(y["context"])
        return None

    # ----- backups
    def backup_dir(self, conn: str) -> str:
        d = os.path.join(self.home, "backups", re.sub(r"[^\w.-]+", "_", conn))
        os.makedirs(d, exist_ok=True)
        return d

    def _bindex(self) -> str:
        return os.path.join(self.home, "backups", "index.jsonl")

    def backups(self, conn: Optional[str] = None) -> List[dict]:
        by: Dict[int, dict] = {}
        for r in dg.read_jsonl(self._bindex()):
            if r.get("id"):
                by[int(r["id"])] = r
        out = [r for _, r in sorted(by.items()) if not conn or r.get("conn") == conn]
        return out

    def backup(self, ref) -> Optional[dict]:
        ref = str(ref or "").strip()
        m = re.match(r"^b?(\d+)$", ref)
        if m:
            return next((b for b in self.backups() if int(b["id"]) == int(m.group(1))), None)
        ok = [b for b in self.backups(ref or None) if b.get("ok") and not b.get("removed")]
        return ok[-1] if ok else None

    def _bnode(self, r: dict):
        v = r.get("verify") or {}
        self.graph.node("backup", f"{self.space}:b{r['id']}", id=r["id"], conn=r.get("conn"), engine=r.get("engine"),
                        path=r.get("path") or "", bytes=r.get("bytes"), sha256=r.get("sha256") or "",
                        method=r.get("method") or "", ok=bool(r.get("ok")), error=clip(r.get("error"), 400),
                        verified=v.get("ok"), check=clip(v.get("detail"), 300), container=r.get("container") or "",
                        removed=r.get("removed"), created=r.get("ts"), space=self.space)

    def add_backup(self, rec: dict) -> dict:
        with self.lock:
            r = dict(rec, id=self.next_id("b"), ts=utc_now())
            dg.append_jsonl(self._bindex(), r)
            self._bnode(r)
            bg = f"{self.space}:b{r['id']}"
            if r.get("conn"):
                self.ensure_conn(r["conn"])
                self.graph.edge(bg, "IN", self.conn_gid(r["conn"]))
            n = r.get("c")
            if n and self.exists(n):
                self.graph.edge(self.cg(n), "BACKED_UP", bg, ts=utc_now())
                item = {"b": r["id"], "conn": r.get("conn"), "ok": r.get("ok"), "path": r.get("path") or "",
                        "bytes": r.get("bytes"), "verified": (r.get("verify") or {}).get("ok"), "ts": r["ts"],
                        "error": clip(r.get("error"), 200)}
                self.update(n, lambda c: c.setdefault("backups", []).append(item), graph=False)
            return r

    def update_backup(self, bid: int, **kv):
        with self.lock:
            r = self.backup(bid)
            if not r:
                return
            r.update(kv)
            dg.append_jsonl(self._bindex(), r)
            self._bnode(r)



# ---------------------------------------------------------------- the agent
class Agent:
    """Works requests of a context in turns (one JSON action each); a second worker runs the user's own queries."""

    def __init__(self, args, mem: Memory, llm: LLM, out: Callable, on_result: Callable, on_schema: Callable,
                 conns: Dict[str, dict]):
        self.args, self.mem, self.llm = args, mem, llm
        self.out = out                  # out(text, col, c)
        self.on_result = on_result      # on_result(c, res)
        self.on_schema = on_schema      # on_schema(conn)
        self.on_update: Callable = lambda n, rid: None   # result rid of context n changed (an export's progress)
        self.exports: Dict[int, dict] = {}  # rid -> {"n", "cancel", "thread", "path", "why"}: exports running
        self.conns = conns              # name -> cfg (connections.yaml)
        self.adapters: Dict[str, db.Adapter] = {}
        self.cstate: Dict[str, dict] = {}   # name -> {"status", "error", "version", "engine"}
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs: collections.deque = collections.deque()
        self.direct: "collections.deque" = collections.deque()
        self.dcv = threading.Condition(threading.Lock())
        self.steer: collections.deque = collections.deque()
        self.cancel = threading.Event()
        self.giveup = threading.Event()     # ===gu: the user ends the sub-context at work (the journey goes on)
        self.dispatch: Optional[dict] = None   # a scheduler's component at work: {"s", "n", "ref", "why", "steers"}
        self.preempt = threading.Event()       # … interrupted (the user cancels it, or speaks to its scheduler)
        self.on_cop: Callable[[dict], None] = lambda e: None   # the COP pane's live report (set by the panes)
        self.job_now: Optional[tuple] = None                    # the job at work (CTX_Ops: before its context opens)
        self.busy = False
        self.dbusy = False
        self.quit = False
        self.pending: Optional[dict] = None
        self.plock = threading.Lock()
        self.awaiting = False
        self.session_ok: set = set()
        self.auto_yes = bool(getattr(args, "yes", False)) or autopilot_allows()
        self.cyc: Dict = {}
        self.worker = threading.Thread(target=self.work, daemon=True, name="xpfi-agent")
        self.dworker = threading.Thread(target=self.dwork, daemon=True, name="xpfi-direct")
        self.tl = threading.local()     # .approval: how the last statement of this thread was approved (the audit)
        self.on_add_conn: Callable = lambda name, cfg: None   # the shell saves connections.yaml
        self.magnets_on = not bool(getattr(args, "no_magnets", False))
        self.turn_objs: List[str] = []      # objects the current turn's queries touched (a magnet step)
        self.req_objs: List[str] = []       # … the current request's
        self.ops = ops.Ops(self)
        self.cwd_hint = ""                  # the user's folder (the TUI sends it with a line): a new context works there
        self.journey = jn.Journey(self)

    # ----- output
    def say(self, text: str, col: str = "plain", c=None):
        self.out(text, col, c)

    def stopped(self) -> bool:
        """Stop asked for the work of this thread: the base chat has its own stop (tl.cancel), a journey the agent's;
        a scheduler's component at work stops on an interrupt too (Agent.interrupt: its scheduler takes over)."""
        tc = getattr(self.tl, "cancel", None)
        if tc is not None:
            return tc.is_set()
        return self.cancel.is_set() or (self.dispatch is not None and self.preempt.is_set()   # the journey's
                                        and threading.current_thread() is not self.dworker)   # (its LLM watcher too)

    # ----- a scheduler's dispatch (xpfi_sched): the LLM at one of its components until an interrupt
    def begin_dispatch(self, s: int, n: int, ref: str):
        with self.lock:
            self.preempt.clear()
            self.dispatch = {"s": s, "n": n, "ref": ref, "why": "", "steers": []}

    def end_dispatch(self) -> dict:
        with self.lock:
            d, self.dispatch = self.dispatch or {}, None
            self.preempt.clear()
            return d

    def interrupt(self, why: str, steer: str = "") -> Optional[dict]:
        """Interrupt the component at work: "paused" (the user speaks to its scheduler: steer is for the scheduler)
        or "cancel" (the user cancels it). It stops at once (its LLM call too); its scheduler takes the LLM back."""
        with self.lock:
            d = self.dispatch
            if not d:
                return None
            if not d.get("why") or why == "cancel":
                d["why"] = why
            if steer:
                d["steers"].append(steer)
            self.preempt.set()          # a question of the component waiting for the user: cut too (wait_user)
            return dict(d)

    # ----- connections
    def adapter(self, name: str) -> db.Adapter:
        with self.lock:
            a = self.adapters.get(name)
            if a is None:
                cfg = self.conns.get(name)
                if cfg is None:
                    raise db.DbError(f"no connection {name!r} (connections: {', '.join(self.conns) or 'none'}; "
                                     "===a <name> <url> adds one)")
                a = db.open_adapter(name, cfg, timeout=self.args.timeout, fetch=self.args.fetch)
                self.adapters[name] = a
        return a

    def connect(self, name: str) -> Tuple[bool, str]:
        st = self.cstate.setdefault(name, {})
        try:
            a = self.adapter(name)
            st["engine"] = a.engine
            v = a.connect()
            st.update(status="up", version=v, error="", via=a.via, where=a.where())
            self.mem.ensure_conn(name, a.engine, v, a.where())
            return True, v
        except Exception as e:
            st.update(status="down", error=line1(e, 200))
            try:
                st.setdefault("engine", db.engine_of(self.conns.get(name) or {}))
            except Exception:
                pass
            return False, str(e)

    def refresh_schema(self, name: str, force: bool = False) -> str:
        """Connect, take a schema snapshot (when missing, old, or forced), record what changed and what it says."""
        ok, v = self.connect(name)
        snap = self.mem.load_schema(name)
        age_h = (time.time() - calendar.timegm(time.strptime(snap["ts"], "%Y-%m-%dT%H:%M:%SZ"))) / 3600 \
            if snap.get("ts") else 1e9
        if not ok:
            self.on_schema(name)
            return f"{name}: {line1(v, 160)}"
        if not force and age_h < self.args.schema_age and snap.get("nodes"):
            self.on_schema(name)
            return f"{name}: schema from {when(snap['ts'])}"
        a = self.adapter(name)
        st = self.cstate[name]
        st["status"] = "reading"
        self.on_schema(name)
        try:
            t0 = time.time()
            nodes = a.schema()
            added, removed = self.mem.save_schema(name, a.engine, nodes)
            st["status"] = "up"
        except Exception as e:
            st.update(status="up", error=f"schema: {line1(e, 160)}")
            self.on_schema(name)
            return f"{name}: schema failed: {line1(e, 160)}"
        by = self.mem.load_schema(name).get("by_id") or {}
        for sid in added[:20]:
            x = by.get(sid) or {}
            if x.get("kind") in ("table", "index", "collection", "label", "column"):
                self.mem.fact(f"schema change on {name}: {x.get('kind')} {x.get('path')} appeared ({x.get('detail')})",
                              "schema", conn=name, about=[sid], key=f"change:{name}:+{sid}:{utc_now()[:10]}")
        for sid in removed[:20]:
            kind, _, path = sid.partition("/")[2].partition("/")
            self.mem.fact(f"schema change on {name}: {kind} {path} disappeared", "schema", conn=name,
                          key=f"change:{name}:-{sid}:{utc_now()[:10]}")
        ins = schema_insights(a.engine, nodes, name)
        keep = set()
        for x in ins:
            keep.add(x["key"])
            self.mem.fact(x["text"], "schema", conn=name, about=x.get("about"), key=x["key"])
        self.mem.resolve(f"schema:{name}:", keep)
        self.resolve_plan_facts(name, nodes)
        self.on_schema(name)
        return (f"{name}: {len(nodes)} schema items in {time.time() - t0:.1f} s" +
                (f" · {len(added)} new, {len(removed)} gone since the last snapshot" if added or removed else ""))

    def resolve_plan_facts(self, name: str, nodes: List[dict]):
        """A plan fact "Seq Scan on t … an index on (c) would help" is resolved once an index on t leads with c."""
        lead: Dict[str, set] = collections.defaultdict(set)
        for x in nodes:
            for i in (x.get("meta") or {}).get("indexes") or []:
                if i.get("cols"):
                    lead[x["path"]].add(str(i["cols"][0]))
        for g, p in list(self.mem.graph.m.nodes.items()):
            key = str(p.get("key") or "")
            if p.get("_k") != "fact" or p.get("resolved") or not key.startswith(f"plan:{name}:seq:"):
                continue
            path, _, cols = key[len(f"plan:{name}:seq:"):].rpartition(":")
            if cols and any(c in lead.get(path, ()) for c in cols.split(",")):
                self.mem.graph.write({"op": "node", "kind": "fact", "gid": g, "props": {"resolved": utc_now()}})

    def mentioned(self, conn: str, text: str, limit: int = 3) -> List[str]:
        """Schema objects (tables, collections, labels, key patterns) the text names."""
        s = self.mem.load_schema(conn) if conn else {}
        names: Dict[str, str] = {}
        for x in s.get("nodes") or []:
            if x["kind"] in ("table", "view", "collection", "label", "pattern"):
                nm = x["name"].lower().lstrip(":").rstrip(":*")
                names.setdefault(nm, x["id"])
                names.setdefault(x["path"].lower(), x["id"])
        out = []
        for w in re.findall(r"[A-Za-z_][\w.:]*", text or ""):
            w = w.lower().strip(".:")
            for cand in (w, w + "s", w[:-1] if w.endswith("s") else "", w + "es"):
                sid = names.get(cand) if cand else None
                if sid and sid not in out:
                    out.append(sid)
                    break
            if len(out) >= limit:
                break
        return out

    def add_conn(self, name: str, cfg: dict):
        """A new connection (a provisioned container, a suggested one): kept in connections.yaml by the shell."""
        self.conns[name] = dict(cfg)
        self.adapters.pop(name, None)
        self.on_add_conn(name, dict(cfg))

    def conn_line(self, name: str) -> str:
        st = self.cstate.get(name) or {}
        s = self.mem.load_schema(name)
        top = [x for x in s.get("nodes") or [] if x["kind"] == "conn"]
        detail = top[0]["detail"] if top else (st.get("engine") or self.engine_of(name))
        lang = LANG_SHORT.get(db.LANG.get(self.engine_of(name), ""), "")
        return f"{name} ({detail}" + (f" → {lang}" if lang else "") + \
            ("" if st.get("status") in ("up", "reading", None) else f"; DOWN: {clip(st.get('error'), 80)}") + ")"

    def engine_of(self, conn: str) -> str:
        e = (self.cstate.get(conn) or {}).get("engine")
        if e:
            return e
        try:
            return db.engine_of(self.conns.get(conn) or {}) if conn in self.conns else ""
        except db.DbError:
            return ""

    # ----- the connection a request is about (the context's connection follows the work)
    def focus_conn(self, n: int, text: str) -> Tuple[str, str, int]:
        """(conn, why, strength) for a request: 3 named in it · 2 its engine named, or objects only that connection
        has · 1 the context's pins are all on it · 0 the context's own connection."""
        c = self.mem.card(n)
        home = c.get("conn") if c.get("conn") in self.conns else ""
        conns = list(self.conns)
        if not conns:
            return "", "", 0
        named = [x for x in conns if re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", text, re.I)]
        if named:
            pick = home if home in named else named[0]
            return pick, "named in the request", 3
        words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)}
        engines = {e for w in words & set(ENGINE_WORDS) for e in ENGINE_WORDS[w]}
        if engines:
            cands = [x for x in conns if self.engine_of(x) in engines]
            said = next(w for w in sorted(words & set(ENGINE_WORDS)))
            if home in cands:
                return home, f"the request says {said}", 0
            if len(cands) == 1:
                return cands[0], f"the request says {said}", 2
        hits = {x: self.mentioned(x, text, 5) for x in conns}
        if home and hits.get(home):
            return home, "", 0
        withobj = [x for x in conns if hits.get(x)]
        if len(withobj) == 1:
            obj = hits[withobj[0]][0].split("/", 2)[-1]
            return withobj[0], f"the request names {obj}, which is there", 2
        spoken = {lang: m.group(0) for lang, rx in VOCAB.items() for m in [rx.search(text)] if m}
        if spoken and db.LANG.get(self.engine_of(home)) not in spoken:
            cands = [x for x in conns if db.LANG.get(self.engine_of(x)) in spoken]
            if len(cands) == 1:
                word = spoken[db.LANG[self.engine_of(cands[0])]]
                return cands[0], f"the request speaks of {word.lower()} ({self.engine_of(cands[0])})", 1
        pins = [p for p in c.get("pinned") or [] if p.get("conn") in self.conns]
        pconns = {p["conn"] for p in pins}
        if pins and home not in pconns and len(pconns) == 1:
            return pins[-1]["conn"], f"the context's pins are there ({pins[-1].get('path') or pins[-1].get('id')})", 1
        if home:
            return home, "", 0
        return (conns[0], "the only connection", 1) if len(conns) == 1 else ("", "", 0)

    def set_conn(self, n: int, conn: str, why: str, by: str = "xpfi"):
        """The context works on conn from now on (its default "conn", [FOCUS], the card)."""
        mem = self.mem
        old = mem.card(n).get("conn") or ""
        mem.update(n, lambda cc: cc.update(conn=conn, conn_why=why, conn_set=by))
        mem.ensure_conn(conn)
        mem.graph.edge(mem.cg(n), "IN", mem.conn_gid(conn))
        if old != conn:
            self.say(f"   ⛁ c{n} works on {self.conn_line(conn)}" + (f", not {old}" if old else "") + f": {why}",
                     "move", n)

    def refocus(self, n: int, text: str) -> int:
        """Before a request: a strong sign that it is about another connection moves the context there (pins only
        when the user did not pick the connection with ===u). The sign's strength (focus_conn)."""
        conn, why, k = self.focus_conn(n, text)
        c = self.mem.card(n)
        home = c.get("conn") if c.get("conn") in self.conns else ""
        if conn and conn != home and (not home or k >= 2 or (k == 1 and c.get("conn_set") != "you")):
            self.set_conn(n, conn, why)
        elif conn == home and (c.get("conn_why") or "") != why:     # the reason of this request (or none)
            self.mem.update(n, lambda cc: cc.__setitem__("conn_why", why), graph=False)
        return k if why else 0

    def route(self, conn: str, q, explicit: bool) -> Tuple[str, str]:
        """(the connection a query runs on, a note): it must be in that connection's language. Not: a read that only
        one other connection speaks goes there (unless "conn" was given), else refused with how to write it."""
        langs = db.lang_of(q)
        eng = self.engine_of(conn)
        want = db.LANG.get(eng, "")
        if want == "redis" and "redis" in langs and re.search(r"\$\(|\$\{|`[^`]+`", str(q)):
            raise WrongLang("redis runs no shell: $(…) / ${…} / `…` would be stored as they are. Put the literal "
                            "value (now is in [CONTEXT]: write the date yourself)", "a redis command with shell "
                            "substitution", conn, eng, [])
        if not langs or not want or want in langs:
            return conn, ""
        what = " or ".join(db.LANG_LABEL[x] for x in sorted(langs))
        fit = [x for x in self.conns if db.LANG.get(self.engine_of(x)) in langs]
        if len(fit) == 1 and not explicit:
            try:
                level = self.adapter(fit[0]).classify(q)[0]
            except Exception:  # noqa: BLE001
                level = "write"
            if level == "read":
                return fit[0], (f"(ran on {fit[0]} ({self.engine_of(fit[0])}): this is {what}, which {conn} "
                                f"({eng}) does not speak)")
        hint = (f'or give "conn":"{fit[0]}" ({self.engine_of(fit[0])})' if len(fit) == 1 else
                f'or give "conn": one of {", ".join(f"{x} ({self.engine_of(x)})" for x in fit)}' if fit else
                "(no connection here speaks it)")
        raise WrongLang(f"this is {what}, but {conn} is {eng}: write it for {conn} in "
                        f"{ENGINE_GUIDE.get(eng, LANG_SHORT.get(want, want))} — {hint}", what, conn, eng, fit)

    # ----- the user's side
    def ask(self, n: int, text: str, origin: str = "user"):
        with self.lock:
            self.jobs.append(("ask", n, text, origin))
            self.cv.notify_all()

    def submit(self, here: int, text: str, origin: str = "user"):
        """A line typed at context here: it stays there (the magnets move with it), then it is worked."""
        with self.lock:
            self.jobs.append(("line", here, text, origin))
            self.cv.notify_all()

    def pull_now(self, n: int):
        """Look aside at n's magnets now (the user pulled one in while xpfi was idle)."""
        with self.lock:
            self.jobs.append(("pull", n))
            self.cv.notify_all()

    def new_context(self, text: str, tail: Optional[int], parents: Optional[List[dict]] = None,
                    comps: Optional[List[dict]] = None):
        """A new journey (from base, or ====c1.6 <text>: born from c1, its step 6 the emphasis; ====[c1,c4r] <text>:
        a scheduler over c1 and c4, read-only): queued behind the one at work, never cutting it."""
        with self.lock:
            self.jobs.append(("new", text, tail, list(parents or []), list(comps or [])))
            self.cv.notify_all()

    def resume(self, n: int, text: str):
        """A context's console line while it is idle: its journey resumes on the plan it has (approval first)."""
        with self.lock:
            self.jobs.append(("resume", n, text))
            self.cv.notify_all()

    def run_direct(self, n: Optional[int], kind: str, q: str, conn: str = "", extra: Optional[dict] = None):
        with self.dcv:
            self.direct.append((n, kind, q, conn, extra or {}))
            self.dcv.notify_all()

    def stop(self):
        with self.lock:
            self.jobs = collections.deque(j for j in self.jobs if j[0] != "ask")
            if self.busy:
                self.cancel.set()
            p = self.pending
            if p and not p["event"].is_set():
                p["answer"] = None
                p["event"].set()

    def shutdown(self, wait: float = 10.0):
        self.awaiting = False
        self.ops.stop()
        self.stop_exports("xpfi stopped")
        self.stop()
        with self.lock:
            self.quit = True
            self.cv.notify_all()
        with self.dcv:
            self.dcv.notify_all()
        self.worker.join(wait)
        for x in list(self.exports.values()):
            x["thread"].join(3)
        for a in list(self.adapters.values()):
            try:
                a.close()
            except Exception:
                pass

    def answer(self, text: Optional[str]) -> bool:
        p = self.pending
        if p and not p["event"].is_set():
            p["answer"] = text
            p["event"].set()
            return True
        return False

    def wait_user(self, kind: str, text: str, c: Optional[int] = None, cancel: bool = True,
                  timeout: Optional[float] = None, **extra) -> Optional[str]:
        """The user's answer; TIMEOUT when a timeout (s) passes without one (extra: kept in the pending, e.g. the
        handoff script's path)."""
        with self.plock:
            ev = threading.Event()
            deadline = time.time() + timeout if timeout else None
            self.pending = {"kind": kind, "text": text, "event": ev, "answer": None, "c": c, "deadline": deadline,
                            **extra}
            self.out("", "bell", c)
            try:
                while not ev.wait(0.2):
                    if (cancel and self.stopped()) or self.quit:
                        raise Cancelled()
                    if deadline and time.time() >= deadline:
                        return TIMEOUT
                return self.pending["answer"] if self.pending else None
            finally:
                self.pending = None


    def approval(self) -> str:
        return getattr(self.tl, "approval", "") or ""

    def allowed(self, conn: str, level: str, why: str, q: str, c: Optional[int], what: str = "run",
                cancel: bool = True, fp: Optional[str] = None) -> bool:
        """May it run? read: yes · write: ===y, a trusted statement, one approved this session, else the user (y/n/a)
        · danger: --yes-danger, else the user (y/n). How it was decided goes to the audit (self.approval())."""
        self.tl.approval = ""
        if level == "read":
            self.tl.approval = "read"
            return True
        if fp is None:
            fp = self.adapter(conn).fingerprint(q)
        trusted = set((self.mem.state.get("trusted") or {}).get(conn) or [])
        if level == "write":
            for ok, how in ((self.auto_yes, "auto (===y)"), (fp in trusted, "trusted (always)"),
                            ((conn, fp) in self.session_ok, "approved earlier this session")):
                if ok:
                    self.tl.approval = how
                    return True
        if level == "danger" and getattr(self.args, "yes_danger", False):
            self.tl.approval = "--yes-danger"
            return True
        tag = "⛔ DESTRUCTIVE" if level == "danger" else "⚠ write"
        self.say(f"{tag} on {conn} ({why}): {clip(line1(q, 400), 400)}", "ask", c)
        self.say("   [y]es / [n]o" + (" / [a]lways (this statement on this connection)" if level == "write" else ""),
                 "ask", c)
        ans = (self.wait_user("approve", f"{what} on {conn}: {clip(line1(q), 200)}", c, cancel) or "").strip().lower()
        if ans in ("a", "always") and level == "write":
            self.mem.state.setdefault("trusted", {}).setdefault(conn, []).append(fp)
            self.mem.save_state()
            self.tl.approval = "user: always"
            return True
        if ans in ("y", "yes", "ok", "sure"):
            self.session_ok.add((conn, fp))
            self.tl.approval = "user: yes"
            return True
        self.tl.approval = "user: no"
        return False

    def audit_db(self, n: Optional[int], by: str, op: str, conn: str, q, level: str, ok: bool, ms=None,
                 error: str = "", rows=None):
        appr = self.approval() or ("typed by the user" if by == "you" else "read" if level == "read" else "")
        self.mem.audit(who=by, c=n, op=op, target=conn, conn=conn, text=q if isinstance(q, str) else json.dumps(q),
                       level=level, approval=appr, ok=ok, ms=ms, error=error, rows=rows)

    # ----- the workers
    def work(self):
        while True:
            with self.lock:
                while not self.jobs and not self.quit:
                    self.cv.wait(0.5)
                if self.quit and not self.jobs:
                    return
                job = self.jobs.popleft()
                self.job_now = job
                self.busy = True
                self.cancel.clear()
            try:
                if job[0] == "new":
                    tail = job[2]
                    c = self.open_context(job[1], tail, parents=job[3] if len(job) > 3 else None,
                                          comps=job[4] if len(job) > 4 else None)
                    if c:
                        self.run_request(c, job[1], "user")
                elif job[0] == "event":
                    ev = job[1]
                    text = f"{ev.get('title')}\n{ev.get('text') or ''}".strip()
                    c = self.open_context(text, None, origin="event", event=ev)
                    if c:
                        self.run_request(c, text, "event")
                elif job[0] == "ask":
                    self.run_request(job[1], job[2], job[3])
                elif job[0] == "resume" and self.mem.exists(job[1]):
                    n = job[1]
                    if self.mem.current != n:
                        self.mem.set_current(n)
                    self.run_request(n, job[2], "steer")
                elif job[0] == "line":
                    n = self.attend(job[1], job[2])
                    if n:
                        self.run_request(n, job[2], job[3])
                elif job[0] == "pull" and self.mem.exists(job[1]):
                    c = self.mem.card(job[1])
                    last = (c.get("requests") or [{}])[-1]
                    self.cyc = {"n": job[1], "k": self.req_k(job[1]), "turn": 0, "turns": 0, "act": "🧲",
                                "title": c.get("title")}
                    try:
                        self.pull_magnets(job[1], str(last.get("text") or c.get("goal") or ""))
                    except Cancelled:
                        self.say("   (look aside stopped)", "dim", job[1])
            except Exception as e:
                self.say(f"✘ internal error: {type(e).__name__}: {e}", "err")
                if self.args.debug:
                    self.say(traceback.format_exc(), "dim")
            finally:
                with self.lock:
                    self.busy = False
                    self.job_now = None
                    self.cyc = {}
                    if self.quit:
                        self.jobs.clear()
                    self.cv.notify_all()

    def dwork(self):
        while not self.quit:
            with self.dcv:
                while not self.direct and not self.quit:
                    self.dcv.wait(0.5)
                if self.quit:
                    return
                n, kind, q, conn, extra = self.direct.popleft()
            self.dbusy = True
            try:
                self.do_direct(n, kind, q, conn, extra)
            except Cancelled:
                self.say("   (not run)", "dim", n)
            except Exception as e:
                self.say(f"✘ {type(e).__name__}: {line1(e, 300)}", "err", n)
            finally:
                self.dbusy = False

    # ----- contexts
    def guess_conn(self, text: str) -> str:
        """The connection a text is about: named, or the one whose schema (or container) it names most."""
        named = [c for c in self.conns if re.search(r"\b" + re.escape(c) + r"\b", text)]
        if named:
            return named[0]
        hits = collections.Counter()
        for c in self.conns:
            hits[c] = len(self.mentioned(c, text, 5))
            ct = self.ops.container_of_conn(c)
            if ct and re.search(r"\b" + re.escape(ct) + r"\b", text):
                hits[c] += 3
            try:
                eng = db.engine_of(self.conns[c])
            except db.DbError:
                eng = ""
            if eng and re.search(r"\b" + re.escape(eng) + r"\b", text, re.I):
                hits[c] += 1
        best = hits.most_common(2)
        if best and best[0][1] > 0 and (len(best) == 1 or best[0][1] > best[1][1]):
            return best[0][0]
        return ""

    def dispatch_event(self, ev: dict):
        """An event of the system: xpfi leaves base for it (a new context) when it is free."""
        with self.lock:
            self.jobs.append(("event", ev))
            self.cv.notify_all()

    def open_context(self, text: str, tail: Optional[int], origin: str = "user", event: Optional[dict] = None,
                     parents: Optional[List[dict]] = None, comps: Optional[List[dict]] = None) -> Optional[int]:
        mem = self.mem
        prev = tail if tail and mem.exists(tail) else None
        parents = [p for p in parents or [] if mem.exists(int(p.get("n") or 0))]
        pc = mem.card(prev) if prev else mem.card(int(parents[0]["n"])) if parents else {}
        conn = self.guess_conn(text)
        if not conn and pc.get("conn"):
            conn = pc["conn"]
        elif not conn and len(self.conns) == 1:
            conn = next(iter(self.conns))
        c = mem.new_context(text, prev, conn)
        n = c["n"]
        cwd = os.path.expanduser(self.cwd_hint or getattr(self.args, "cwd", "") or os.getcwd())

        def first(cc):
            cc.update(origin=origin, cwd=cwd, plan=[], situation="", walk=[], steers=[])
            if event:
                cc["event"] = event.get("id")
            if parents:
                cc["parents"] = parents
            if comps:                   # ====[c1,c4r,c8.5]: a scheduler; its components are its parents too
                cc.update(kind="scheduler", components=[dict(x) for x in comps], pattern="")
        mem.update(n, first)
        for x in comps or []:
            if mem.exists(int(x["n"])):
                mem.update(int(x["n"]), lambda cc: cc.__setitem__("schedulers", sorted(
                    set(cc.get("schedulers") or []) | {n})), graph=False)
                mem.graph.edge(mem.cg(n), "SCHEDULES", mem.cg(int(x["n"])), ts=utc_now(), ref=x["ref"],
                               ro=bool(x.get("ro")))
        for p in parents:      # born from: the focus step (a sub-context node) or the whole parent
            pk = p.get("k")
            to = mem.sg(int(p["n"]), int(pk)) if pk and mem.graph.get(mem.sg(int(p["n"]), int(pk))) else mem.cg(int(p["n"]))
            mem.graph.edge(mem.cg(n), "DERIVED_FROM", to, ts=utc_now(), focus=f"c{p['n']}.{pk}" if pk else "")
        if event:
            mem.graph.edge(f"{mem.space}:e{event.get('id')}", "DISPATCHED", mem.cg(n), ts=utc_now())
            ev = dict(event, status="dispatched", c=n)
            self.journey.base.save_event(ev)
        mem.state["at"] = f"c{n}"
        mem.save_state()
        hits = mem.recall(text + " " + (pc.get("title") or ""), n, k=self.args.links)
        links = []
        born = {mem.cg(int(p["n"])) for p in parents}
        for h in hits:
            if (prev and h["gid"] == mem.cg(prev)) or h["gid"] in born:
                continue
            if h["kind"] in ("context", "fact", "tool"):
                mem.graph.bump(mem.cg(n), "RELATED", h["gid"], 1.0, "recall", last=utc_now())
                links.append({"gid": h["gid"], "line": h["line"], "why": h["why"], "kind": h["kind"]})
        mem.update(n, lambda cc: cc.__setitem__("links", links[:10]), graph=False)
        self.say("", "plain", n)
        self.say(f" ⌂ base → context c{n} · {when(c.get('created'))}" + (f" · event e{event.get('id')} from "
                                                                         f"{event.get('source')}" if event else ""), "title", n)
        self.say(f"» {clip(text, 2000)}", "user", n)
        if prev:
            self.say(f"   tail → c{prev} \"{clip(pc.get('title'), 60)}\"", "move", n)
        for p in parents if not comps else []:
            self.say(f"   ⤴ born from c{p['n']}" + (f".{p['k']} \"{clip(p.get('item'), 70)}\" of" if p.get("k") else "")
                     + f" c{p['n']} \"{clip(p.get('title'), 60)}\""
                     + (" · ✎ writable" if p.get("w") else " · read-only (copy-on-write)"), "move", n)
        for x in comps or []:
            pc2 = mem.card(int(x["n"]))
            self.say(f"   {'◎' if x.get('ro') else '⇄'} schedules {x['ref']}{' (read-only)' if x.get('ro') else ''} "
                     f"\"{clip(pc2.get('title'), 70)}\" · {pc2.get('status')}", "move", n)
        if conn:
            self.say(f"   connection {self.conn_line(conn)}", "move", n)
        for ln in links[:5]:
            self.say(f"   ⤳ {clip(ln['line'], 150)}  ({ln['why']})", "dim", n)
        return n

    def goto(self, n: int) -> bool:
        mem = self.mem
        if not mem.exists(n):
            self.say(f"no context c{n}", "err")
            return False
        cur = mem.current
        if cur == n:
            return True
        if self.busy:
            self.stop()
            t0 = time.time()
            while self.busy and time.time() - t0 < 120:
                time.sleep(0.1)
        if cur and mem.exists(cur):
            mem.graph.bump(mem.cg(n), "RELATED", mem.cg(cur), 0.3, "revisit", last=utc_now())
        mem.set_current(n)
        c = mem.card(n)
        self.say(f"→ back at c{n} \"{clip(c.get('title'), 70)}\" · {len(c.get('requests') or [])} requests · "
                 f"{len(c.get('results') or [])} results · {when(utc_now())}", "move", n)
        if c.get("next"):
            self.say(f"   ➜ next: {clip(c['next'], 300)}", "move", n)
        return True


    # ----- magnets: xpfi never leaves the current context by itself. Each step of the context's development (a line
    # the user types, a turn of the loop, a request's end) is scored against the other contexts in Memgraph (ROUTE_Q);
    # their pull grows with what matches and fades with each step that does not. A neighbour whose pull gets strong
    # enough becomes a MAGNET pinned to the context (a MAGNET edge): the loop holds, the LLM looks aside in it and
    # brings back what helps (the card keeps it, the prompt's [MAGNETS] shows it), and the loop resumes with it. A
    # magnet whose pull fades as the context moves on is let go; one the LLM finds useless cools off.
    FOLLOW = re.compile(r"^\s*(and|also|then|why|how come|what about|how about|same|again|more|another|it|that|this|"
                        r"those|these|them|they|its|do it|go on|continue|retry|try again|instead|yes|no|ok|okay|"
                        r"sure|thanks|y|n)\b", re.I)
    ANAPHORA = re.compile(r"\b(it|that|this|those|these|them|the same|the result|the query|above|previous|the last one|"
                          r"there|again)\b", re.I)
    MAG_FLOOR = 0.9     # a score under this pulls nothing (being near, or recent, alone stays under it)
    MAG_NEAR = 0.6      # a neighbour's pull kept per step (a line, a request's end)
    MAG_HOLD = 0.8      # a magnet's pull kept per step
    MAG_CAP = 2.0       # a pull never grows over this × --magnet-at (a magnet that stops mattering fades in a few requests)
    MAG_DROP = 1.0      # a magnet under this is let go
    MAG_TURN = 0.3      # a turn's weight (it adds pull; it does not fade anything)

    def follow_up(self, text: str, words: List[str]) -> bool:
        """Does the line lean on what was just said (a pronoun, 'and', 'why', 'again')?"""
        if len(words) <= 1:
            return True
        if self.FOLLOW.match(text) and len(words) <= 6:
            return True
        return bool(self.ANAPHORA.search(text)) and len(words) <= 4

    def mag_promote(self) -> float:
        return float(getattr(self.args, "magnet_at", 2.4) or 2.4)

    def mag_keep(self) -> int:
        return max(1, int(getattr(self.args, "magnets", 3) or 3))

    def req_k(self, n: int) -> int:
        c = self.mem.card(n)
        return int(c.get("archived") or 0) + len(c.get("requests") or [])

    def work_sig(self, m: int) -> str:
        """What context m has done (requests, facts, results, files, benches): a magnet is read again when it moves."""
        c = self.mem.card(m)
        return ":".join(str(x) for x in (int(c.get("archived") or 0) + len(c.get("requests") or []),
                                         len(c.get("facts") or []), len(c.get("results") or []),
                                         len(c.get("exports") or []), len(c.get("measures") or [])))

    def score_side(self, here: int, text: str, extra_objs=()) -> dict:
        """The contexts scored against a text: Memgraph's ROUTE_Q (the words against each context's title, goal,
        summary, digest and topics, weighted by idf; the objects named — or touched in this step — that it pinned,
        touched, backed up, exported or handles; facts it found with those words; its nearness to here by TAIL /
        MAGNET), then the connection it names, its age, a c<N> named."""
        mem = self.mem
        words = list(dict.fromkeys(dg.terms(text)))[:24]
        objs: List[str] = [mem.obj_gid(sid) for sid in dict.fromkeys(extra_objs)]
        named_conns = [c for c in self.conns if re.search(r"\b" + re.escape(c) + r"\b", text)]
        for conn in self.conns:
            for sid in self.mentioned(conn, text, 4):
                objs.append(mem.obj_gid(sid))
        for name in (self.ops.snap.get("containers") or {}):
            if re.search(r"\b" + re.escape(name) + r"\b", text):
                objs.append(mem.obj_gid(ops.obj_id(name)))
        for i in re.findall(r"\bi(\d+)\b", text):
            objs.append(mem.ig(int(i)))
        for bk in re.findall(r"\bb(\d+)\b", text):
            objs.append(f"{mem.space}:b{bk}")
        objs = list(dict.fromkeys(objs))
        refs = [int(x) for x in re.findall(r"\bc(\d+)\b", text) if mem.exists(int(x))]
        rows, src = mem.graph.route(f"{mem.space}:", words, mem.cg(here), objs, 12)
        now = time.time()
        scored = []
        for r in rows:
            n = r.get("n") or mem.n_of(r.get("gid"))
            try:
                n = int(n)
            except (TypeError, ValueError):
                continue
            if not mem.exists(n):
                continue
            textn = (r["text"] / r["textmax"]) if r.get("textmax") else 0.0
            sh = len(r.get("shared") or [])
            sc = 3.0 * textn + 1.2 * min(sh, 3) + 0.4 * min(int(r.get("facts") or 0), 3)
            if r.get("conn") and r.get("conn") in named_conns:
                sc += 0.6
            if n != here:
                sc += {1: 0.4, 2: 0.2}.get(r.get("hops") or 0, 0.0)
                age = now - ops.iso_ts(r.get("updated")) if r.get("updated") else 1e9
                sc += 0.3 if age < 3600 else 0.15 if age < 86400 else 0.0
            if n in refs:
                sc += 4.0
            why = []
            if r.get("words"):
                why.append("words " + " ".join(r["words"][:5]))
            if sh:
                why.append("shares " + ", ".join(str(g).split(":", 2)[-1].replace("obj:", "") for g in
                                                 (r.get("shared") or [])[:3]))
            if r.get("facts"):
                why.append(f"{r['facts']} facts")
            if n in refs:
                why.append(f"c{n} named")
            scored.append({"n": n, "s": round(sc, 3), "title": r.get("title"), "why": "; ".join(why),
                           "text": round(textn, 3), "shared": sh, "facts": r.get("facts"), "hops": r.get("hops")})
        mine = next((x for x in scored if x["n"] == here), None)
        others = sorted((x for x in scored if x["n"] != here), key=lambda x: -x["s"])
        return {"src": src, "words": words, "mine": mine, "others": others, "refs": refs,
                "follow": self.follow_up(text, words)}

    def magnet_event(self, here: int, text: str, kind: str, w: float = 1.0, objs=(), fade: bool = True) -> dict:
        """One step of context here's development: the neighbours' pull grows with what matches (w × the score over
        MAG_FLOOR), everything fades (fade: a line, a request's end; a turn only adds). Strong enough → a magnet; a
        magnet that faded under MAG_DROP → let go; more than --magnets → the weakest goes."""
        mem = self.mem
        if not (self.magnets_on and here and mem.exists(here)):
            return {}
        t0 = time.time()
        d = self.score_side(here, text, objs)
        gains = {x["n"]: (max(0.0, x["s"] - self.MAG_FLOOR), x) for x in d["others"] if x["n"] != here}
        now = utc_now()
        k = self.req_k(here)
        top, keep = self.mag_promote(), self.mag_keep()
        res: Dict = {"up": [], "down": [], "mags": {}}

        def upd(c):
            mags = {int(m): dict(e) for m, e in (c.get("magnets") or {}).items() if mem.exists(int(m))}
            if fade:
                for e in mags.values():
                    e["s"] = round(float(e.get("s") or 0) * ((self.MAG_HOLD if e.get("state") == "magnet"
                                                               else self.MAG_NEAR) ** w), 3)
            for m, (g, x) in gains.items():
                if g <= 0:
                    continue
                e = mags.setdefault(m, {"n": m, "s": 0.0, "state": "near", "first": now, "hits": 0})
                e["s"] = round(min(float(e.get("s") or 0) + w * g, self.MAG_CAP * top), 3)
                e["hits"] = int(e.get("hits") or 0) + 1
                e["last"] = now
                e["why"] = clip(x.get("why"), 200) or e.get("why") or ""
                e["peak"] = round(max(float(e.get("peak") or 0), e["s"]), 3)
            for m, e in mags.items():
                cool = e.get("cool") or {}
                cold = cool and int(cool.get("k") or 0) > k and cool.get("sig") == self.work_sig(m)
                if e.get("state") != "magnet" and e["s"] >= top and not cold:
                    e.update(state="magnet", since=now)
                    e.pop("cool", None)
                    res["up"].append(m)
                elif e.get("state") == "magnet" and e["s"] < self.MAG_DROP:
                    e.update(state="near", let_go=now)
                    res["down"].append((m, "its pull faded"))
            live = sorted((m for m, e in mags.items() if e.get("state") == "magnet"), key=lambda m: -mags[m]["s"])
            for m in live[keep:]:
                mags[m].update(state="near", let_go=now)
                if m in res["up"]:
                    res["up"].remove(m)
                else:
                    res["down"].append((m, f"{keep} stronger ones"))
            for m in [m for m, e in mags.items() if e.get("state") != "magnet" and e["s"] < 0.15]:
                del mags[m]
            for m in sorted((m for m, e in mags.items() if e.get("state") != "magnet"),
                            key=lambda m: -mags[m]["s"])[12:]:
                del mags[m]
            c["magnets"] = mags
            res["mags"] = mags
        mem.update(here, upd, graph=False)
        mags = res["mags"]
        for m in res["up"]:
            e = mags[m]
            mem.graph.edge(mem.cg(here), "MAGNET", mem.cg(m), strength=e["s"], since=now, state="magnet",
                           why=clip(e.get("why"), 300))
            mem.trace(here, {"k": "magnet", "n": m, "how": "up", "s": e["s"], "why": e.get("why"), "by": kind})
            self.say(f"   🧲 c{m} \"{clip(mem.card(m).get('title'), 60)}\" pulls hard enough ({e['s']:.1f}"
                     + (f": {clip(e.get('why'), 100)}" if e.get("why") else "") + f"): a magnet of c{here}", "move",
                     here)
        for m, why in res["down"]:
            e = mags.get(m) or {}
            mem.graph.unedge(mem.cg(here), "MAGNET", mem.cg(m))
            mem.graph.bump(mem.cg(here), "RELATED", mem.cg(m), 0.5, "magnet", last=now)
            mem.trace(here, {"k": "magnet", "n": m, "how": "down", "s": e.get("s"), "why": why, "by": kind})
            self.say(f"   ◌ c{m} \"{clip(mem.card(m).get('title'), 60)}\" let go ({why}: {float(e.get('s') or 0):.1f})",
                     "dim", here)
        dg.append_jsonl(os.path.join(mem.home, "magnets.jsonl"),
                        {"ts": now, "here": here, "kind": kind, "w": w, "text": clip(text, 300), "src": d.get("src"),
                         "ms": round((time.time() - t0) * 1000, 1), "scores": d["others"][:5],
                         "up": res["up"], "down": [m for m, _ in res["down"]],
                         "pull": {m: e["s"] for m, e in mags.items()}})
        d.update(up=res["up"], down=[m for m, _ in res["down"]], mags=mags)
        return d

    def mag_safe(self, *a, **kw) -> dict:
        """magnet_event, never in the way of the work."""
        try:
            return self.magnet_event(*a, **kw)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            self.say(f"   (magnets: {type(e).__name__}: {line1(e, 160)})", "dim", a[0] if a else None)
            if self.args.debug:
                self.say(traceback.format_exc(), "dim")
            return {}

    def attend(self, here: Optional[int], text: str) -> Optional[int]:
        """A typed line stays in the context it was typed at (xpfi never leaves it by itself): it moves the neighbours'
        pull; a line about nothing here or nearby gets a hint (==== opens a context for a new subject)."""
        mem = self.mem
        if not here or not mem.exists(here):
            return self.open_context(text, None)
        self.say(f"» {text}", "user", here)
        d = self.mag_safe(here, text, "line", 1.0)
        if d:
            mine, others = d.get("mine"), d.get("others") or []
            here_raw = mine["s"] if mine else 0.0
            best = others[0]["s"] if others else 0.0
            if (len(d.get("words") or []) >= 3 and not d.get("follow") and here_raw < 0.6 and best < 1.2
                    and self.req_k(here) >= 1):
                self.say(f"   ↪ nothing in c{here} or near it is about this: xpfi stays in c{here} "
                         "(==== <text> opens a context for a new subject)", "dim", here)
        return here

    def set_magnet(self, here: int, m: int, on: bool) -> str:
        """The user pulls a context in (it becomes a magnet now; it fades like any other) or lets one go (it cools
        off: no pull until it moves or three requests pass)."""
        mem = self.mem
        if not (mem.exists(here) and mem.exists(m)) or m == here:
            return f"no context c{m} to pull into c{here}"
        now = utc_now()
        k = self.req_k(here)
        sig = self.work_sig(m)
        was = {}

        def upd(c):
            mags = {int(x): dict(e) for x, e in (c.get("magnets") or {}).items()}
            e = mags.setdefault(m, {"n": m, "s": 0.0, "state": "near", "first": now, "hits": 0})
            was.update(e)
            if on:
                e.update(s=round(max(float(e.get("s") or 0), self.mag_promote() * 1.5), 3), state="magnet", since=now,
                         why="pulled in by the user")
                e.pop("cool", None)
                e.pop("pulled", None)
            else:
                e.update(s=round(min(float(e.get("s") or 0), 0.5), 3), state="near", let_go=now,
                         cool={"k": k + 3, "sig": sig})
            c["magnets"] = mags
        mem.update(here, upd, graph=False)
        title = clip(mem.card(m).get("title"), 60)
        if on:
            mem.graph.edge(mem.cg(here), "MAGNET", mem.cg(m), strength=self.mag_promote() * 1.5, since=now,
                           state="magnet", why="pulled in by the user")
            mem.trace(here, {"k": "magnet", "n": m, "how": "up", "by": "user"})
            return f"🧲 c{m} \"{title}\" is a magnet of c{here}: xpfi looks aside in it at the next turn or request"
        if was.get("state") == "magnet":
            mem.graph.unedge(mem.cg(here), "MAGNET", mem.cg(m))
        mem.trace(here, {"k": "magnet", "n": m, "how": "down", "by": "user"})
        return f"◌ c{m} \"{title}\" let go: it cools off (no pull until it moves, or three requests pass)"

    def side_text(self, m: int, limit: int = 4500) -> str:
        """What context m holds, for a look aside: goal, digest, the last requests and answers, facts, an incident's
        cause / fix / lesson, benches, tools, results and files."""
        mem = self.mem
        s = mem.card(m)
        out = [f"[SIDE c{m}] \"{s.get('title')}\" · {s.get('status')} · connection {s.get('conn') or '?'} · "
               f"updated {when(s.get('updated'))}", f"goal: {clip(s.get('goal'), 500)}"]
        if s.get("digest"):
            out.append(f"digest of older requests: {clip(s['digest'], 800)}")
        for r in (s.get("requests") or [])[-4:]:
            out.append(f" » {clip(r.get('text'), 240)} → {clip(r.get('answer') or '(no answer)', 500)}")
        if s.get("next"):
            out.append(f"next: {clip(s['next'], 240)}")
        fs = [mem.graph.get(g) for g in (s.get("facts") or [])[-8:]]
        fs = [f for f in fs if f and not f.get("resolved")]
        if fs:
            out.append("facts:\n" + "\n".join(f" - ({f.get('kind')}) {clip(f.get('text'), 240)}" for f in fs))
        inc = mem.incident(s["incident"]) if s.get("incident") else None
        if inc:
            out.append(f"incident i{inc['id']} {inc.get('status')}: {clip(inc.get('title'), 120)}"
                       + "".join(f"; {k} {clip(inc.get(k), 200)}" for k in ("cause", "fix", "lesson") if inc.get(k)))
        ms = (s.get("measures") or [])[-4:]
        if ms:
            out.append("benches: " + "; ".join(f"{x.get('label') or 'bench'} p50 {rd.fmt_ms(x.get('p50'))} "
                                              f"({clip(line1(x.get('fp')), 80)})" for x in ms))
        tools = [t.get("name") for t in s.get("tools") or [] if t.get("made")]
        if tools:
            out.append("tools made: " + ", ".join(tools))
        res = mem.results(m)[-6:]
        if res:
            out.append("results:\n" + "\n".join(f" - r{r.get('id')} {r.get('what')} on {r.get('conn')}"
                                                 + (f": {clip(line1(r.get('query')), 160)}" if r.get("query") else "")
                                                 for r in res))
        for x in (s.get("exports") or [])[-3:]:
            out.append(f"file r{x.get('r')}: {x.get('rows')} rows → {rd.home_path(x.get('path'))}")
        return clip("\n".join(out), limit)

    def look_aside(self, n: int, m: int, request: str, messages: Optional[List[dict]] = None) -> dict:
        """The LLM reads magnet m for context n's request: {"relevant", "notes" (≤ 5), "why", "by": llm | rules}."""
        mem = self.mem
        c = mem.card(n)
        side = self.side_text(m)
        recent = ""
        if messages and len(messages) > 2:
            recent = "\n".join(f"{x['role']}: {clip(x['content'], 300)}" for x in messages[2:][-6:])
        if self.llm.ready():
            user = (f"[CURRENT c{n}] \"{c.get('title')}\" · connection {c.get('conn') or '?'}\n"
                    f"goal: {clip(c.get('goal'), 400)}\n"
                    + (f"digest: {clip(c.get('digest'), 400)}\n" if c.get("digest") else "")
                    + f"now: {clip(request, 600)}\n"
                    + (f"[SO FAR in this request]\n{clip(recent, 1500)}\n" if recent else "")
                    + f"\n{side}\n\n"
                    "What in SIDE helps CURRENT now? Facts, numbers, names, queries, decisions, warnings, files: only "
                    "what bears on CURRENT's goal and request, nothing about SIDE's other work. Reply ONLY JSON "
                    '{"relevant":true|false,"notes":["one short note each, with its numbers"],"why":"few words"} '
                    "with at most 5 notes.")
            try:
                raw = self.llm.chat([{"role": "system", "content": "You look aside at another thread of work and bring "
                                                                   "back only what helps the current one."},
                                     {"role": "user", "content": user}],
                                    stop=self.stopped, think=False, max_tokens=500)
                j = parse_json(raw)
                if isinstance(j, dict) and ("notes" in j or "relevant" in j):
                    notes = [clip(str(x).strip(), 300) for x in (j.get("notes") or []) if str(x).strip()][:5]
                    rel = j.get("relevant")
                    rel = bool(notes) if rel is None else (rel is True or str(rel).strip().lower() in ("true", "yes"))
                    return {"relevant": bool(rel and notes), "notes": notes, "why": clip(str(j.get("why") or ""), 120),
                            "by": "llm"}
            except Cancelled:
                raise
            except Exception:  # noqa: BLE001
                pass
        # no LLM (or no JSON): the rules take its facts that share words with the request, its last answer, its next
        s = mem.card(m)
        words = set(dg.terms(request + " " + str(c.get("goal") or "")))
        notes = []
        for g in (s.get("facts") or [])[::-1]:
            f = mem.graph.get(g)
            if f and not f.get("resolved") and words & set(dg.terms(f.get("text"))):
                notes.append(f"({f.get('kind')}) {clip(f.get('text'), 240)}")
        last = next((r for r in reversed(s.get("requests") or []) if r.get("answer")), None)
        if last and words & set(dg.terms(str(last.get("text")) + " " + str(last.get("answer")))):
            notes.append(f"c{m} found: {clip(line1(last.get('answer')), 240)}")
        return {"relevant": bool(notes), "notes": notes[:4], "why": "by rules (no LLM reply)", "by": "rules"}

    def pull_magnets(self, n: int, request: str, messages: Optional[List[dict]] = None) -> int:
        """Hold the loop and look aside: each magnet of n not read yet (or that moved since, or read three requests
        ago) is read by the LLM for this request; what helps goes into the card ([MAGNETS] in the prompt) and, in the
        middle of a request, into the loop's messages. A magnet with nothing useful cools off and is let go."""
        mem = self.mem
        if not (self.magnets_on and mem.exists(n)):
            return 0
        mags = {int(m): e for m, e in (mem.card(n).get("magnets") or {}).items()}
        k = self.req_k(n)
        todo = [m for m, e in mags.items() if e.get("state") == "magnet" and mem.exists(m) and
                (not e.get("pulled") or e.get("sig") != self.work_sig(m) or   # new, or it moved since
                 (int(e.get("pulled_k") or 0) + 3 <= k and float(e.get("s") or 0) >= self.mag_promote()))]
        # (read three requests ago and still pulling hard: read again for what the context does now)
        if not todo:
            return 0
        todo.sort(key=lambda m: -float(mags[m].get("s") or 0))
        held = self.cyc.get("act", "")
        mid = messages is not None
        names = ", ".join(f"🧲 c{m}" for m in todo)
        self.say(f"   ⏸ c{n} holds its loop: looking aside at {names}" if mid else
                 f"   🧲 c{n} looks aside first: {names}", "move", n)
        pulled = 0
        try:
            for m in todo:
                if self.stopped():
                    raise Cancelled()
                self.cyc["act"] = f"🧲 c{m}"
                title = clip(mem.card(m).get("title"), 60)
                sig = self.work_sig(m)
                got = self.look_aside(n, m, request, messages)
                now = utc_now()
                if got["relevant"]:
                    def upd(cc, m=m, got=got, now=now, sig=sig):
                        x = (cc.get("magnets") or {}).get(m)
                        if x is not None:
                            x.update(pulled=now, pulled_k=k, sig=sig, extract=got["notes"], by=got["by"],
                                     pwhy=got["why"])
                    mem.update(n, upd, graph=False)
                    mem.graph.edge(mem.cg(n), "MAGNET", mem.cg(m), pulled=now,
                                   extract=clip(" | ".join(got["notes"]), 600))
                    mem.trace(n, {"k": "pull", "n": m, "notes": got["notes"], "by": got["by"], "why": got["why"]})
                    self.say(f"   🧲 c{m} \"{title}\" → c{n}" + (f" ({got['why']})" if got["why"] else ""), "move", n)
                    for x in got["notes"]:
                        self.say(f"      · {clip(x, 300)}", "say", n)
                    if mid:
                        add_user(messages, f"[MAGNET c{m} \"{title}\"] xpfi looked aside at this related context; what "
                                           "it brings for this request:\n" + "\n".join(f" - {x}" for x in got["notes"]))
                    pulled += 1
                else:
                    def upd(cc, m=m, now=now, sig=sig):
                        x = (cc.get("magnets") or {}).get(m)
                        if x is not None:
                            x.update(state="near", s=round(min(float(x.get("s") or 0), self.mag_promote()) * 0.4, 3),
                                     let_go=now, pulled=now,
                                     pulled_k=k, sig=sig, extract=[], cool={"k": k + 3, "sig": sig})
                    mem.update(n, upd, graph=False)
                    mem.graph.unedge(mem.cg(n), "MAGNET", mem.cg(m))
                    mem.graph.bump(mem.cg(n), "RELATED", mem.cg(m), 0.2, "magnet-checked", last=now)
                    mem.trace(n, {"k": "pull", "n": m, "notes": [], "by": got["by"], "why": got["why"]})
                    self.say(f"   ◌ c{m} \"{title}\": nothing in it helps c{n}"
                             + (f" ({got['why']})" if got["why"] else "") + " — let go", "dim", n)
        finally:
            self.cyc["act"] = held
        if mid:
            self.say(f"   ▶ c{n} resumes" + (" with what it brought" if pulled else ""), "move", n)
        return pulled

    # ----- one request
    def conn_for(self, n: int, act: Optional[dict] = None) -> str:
        want = str((act or {}).get("conn") or "").strip()
        if want and want in self.conns:
            return want
        c = self.mem.card(n)
        if c.get("conn") in self.conns:
            return c["conn"]
        if len(self.conns) == 1:
            return next(iter(self.conns))
        if want:
            raise db.DbError(f"no connection {want!r}; connections: {', '.join(self.conns)}")
        raise db.DbError(f"which connection? give \"conn\": one of {', '.join(self.conns) or '(none: ===a)'}")

    def run_request(self, n: int, text: str, origin: str):
        """A dispatch (or a line under context n): the journey perceives, plans, delves into sub-contexts, reviews
        each one and answers (xpfi_journey.Journey)."""
        self.journey.run(n, text, origin)

    def compact(self, n: int, keep: int):
        """The chat grew long: the older requests go to history.jsonl, a digest of them stays in the card (and the
        prompt); history / ===hi search them when needed."""
        mem = self.mem
        old = mem.archive(n, keep)
        if not old:
            return
        prev = mem.card(n).get("digest") or ""
        digest = ""
        items = "\n".join(f"» {clip(r.get('text'), 300)}\n→ {clip(r.get('answer'), 500)}" for r in old)
        if self.llm.ready() and not self.stopped():
            try:
                raw = self.llm.chat([{"role": "system", "content": "You keep a work log short and exact."},
                                     {"role": "user", "content": (f"[DIGEST SO FAR]\n{prev or '(none)'}\n\n"
                                                                  f"[MORE REQUESTS AND ANSWERS]\n{clip(items, 5000)}\n\n"
                                                                  "Write the new digest: at most 8 short lines of what "
                                                                  "was asked, found (with the numbers), changed, and "
                                                                  "left open. Plain text, no preamble.")}],
                                    think=False, max_tokens=400)
                digest = (raw or "").strip()
            except Exception:  # noqa: BLE001
                digest = ""
        if not digest or len(digest) < 20:
            lines = [ln for ln in prev.split("\n") if ln.strip()] + \
                    [f"- {clip(line1(r.get('text')), 120)} → {clip(line1(r.get('answer') or '(no answer)'), 180)}"
                     for r in old]
            while len("\n".join(lines)) > 1500 and len(lines) > 3:
                lines.pop(0)
            digest = "\n".join(lines)
        mem.update(n, lambda c: c.update(digest=clip(digest, 1600)))
        self.say(f"   ⇣ {len(old)} older requests archived to history.jsonl ({int(mem.card(n).get('archived') or 0)} "
                 "in all); a digest stays in the card — history (===hi) searches them", "dim", n)

    # ----- turn helpers
    def think(self, messages: List[dict]) -> str:
        def delta(kind, text):
            self.cyc["chars"] = self.cyc.get("chars", 0) + len(text)
            self.cyc["streaming"] = kind

        self.cyc["chars"] = 0
        for attempt in range(3):
            try:
                return self.llm.chat(messages, stop=self.stopped, on_delta=delta)
            except (LLMDown, Cancelled):
                raise
            except Exception as e:
                if self.stopped():
                    raise Cancelled()
                self.llm.up = False
                self.say(f"   (LLM error: {line1(e, 160)}; trying again)", "warn")
                time.sleep(2 + 3 * attempt)
            finally:
                self.cyc["streaming"] = ""
        raise LLMDown(f"the LLM at :{self.llm.port} keeps failing")

    @staticmethod
    def trim(messages: List[dict], budget: int):
        total = sum(len(m["content"]) for m in messages)
        i = 2
        while total > budget and i < len(messages) - 2:
            m = messages[i]
            if len(m["content"]) > 300:
                total -= len(m["content"]) - 300
                m["content"] = m["content"][:300] + " …(older, cut)"
            i += 1

    @staticmethod
    def label(kind: str, a: dict) -> str:
        bits = []
        for key in ("conn", "object", "topic", "name", "label", "n"):
            if a.get(key) not in (None, ""):
                bits.append(f"{key}={clip(a[key], 50)}")
        if a.get("analyze"):
            bits.append("analyze")
        if a.get("q"):
            bits.append(clip(line1(a["q"]), 140))
        return f"{kind} {' '.join(bits)}".strip()

    def show_action(self, n: int, kind: str, a: dict):
        self.say(f"   ⚙ {self.label(kind, a)}", "act", n)
        why = a.get("why") or a.get("reason")
        if why:
            self.say(f"     {clip(why, 200)}", "reason", n)

    # ----- results
    def fit(self, res: dict) -> dict:
        """A result kept within --keep-bytes: its first rows (the whole goes to a file); one huge row is cut."""
        limit = int(getattr(self.args, "keep_bytes", 0) or 0)
        rows = res.get("rows") or []
        if limit <= 0 or res.get("kind") not in ("rows", "docs") or not rows:
            return res
        total, k = 0, 0
        for r in rows:
            b = len(json.dumps(r, ensure_ascii=False, default=str))
            if total + b > limit and k:
                break
            total += b
            k += 1
        if k == len(rows) and total <= limit:
            return res
        kept = rows[:k]
        if total > limit:  # one row bigger than all we keep: its long values cut
            cap = max(200, limit // max(1, len(kept[0]) if isinstance(kept[0], (list, dict)) else 1))

            def cut(v):
                return v[:cap] + f"…(cut {len(v) - cap} chars)" if isinstance(v, str) and len(v) > cap else v
            kept = [{kk: cut(vv) for kk, vv in kept[0].items()} if isinstance(kept[0], dict) else
                    [cut(vv) for vv in kept[0]]]
        note = f"kept the first {k} of {len(rows)} rows ({rd.human_bytes(min(total, limit))}, --keep-bytes)"
        return dict(res, rows=kept, truncated=True, note=(str(res.get("note")) + " · " if res.get("note") else "") +
                    note)

    def keep(self, n: Optional[int], res: dict, conn: str, query: str, what: str, by: str = "xpfi") -> dict:
        """Store a result in context n (TAPE shows it), record the query's shape and the objects it touched."""
        res = self.fit(res)
        a = self.adapters.get(conn)
        res = dict(res, conn=conn, query=query if isinstance(query, str) else json.dumps(query), what=what, by=by,
                   engine=a.engine if a else "")
        if n and self.mem.exists(n):
            res = self.mem.save_result(n, res)
            self.on_result(n, res)
        return res

    def touch(self, n: Optional[int], conn: str, q: str, ms: float):
        a = self.adapters.get(conn)
        if not a or not n:
            return
        try:
            fp = a.fingerprint(q)
            sids = []
            for ref in a.objects(q):
                node = self.mem.find_object(conn, ref)
                if node:
                    sids.append(node["id"])
            self.mem.ran(n, conn, a.engine, fp, ms, sids)
            if self.cyc.get("n") == n:
                self.turn_objs.extend(sids)
                self.req_objs.extend(sids)
        except Exception:
            pass

    def run_query(self, n: Optional[int], conn: str, q: str, by: str, approve: bool = True, what: str = "query",
                  cancel: bool = True, export: str = "", wait: bool = False) -> dict:
        """export: "" a big read goes to a file by itself (unless --no-export) · "auto" / "csv" / "jsonl" always ·
        wait: until the file is written (the LLM's export action)."""
        a = self.adapter(conn)
        self.connect(conn)
        level, why = a.classify(q)
        if approve and not self.allowed(conn, level, why, q, n, what, cancel):
            raise PermissionError("denied")
        op = "change" if level != "read" else ("export" if what == "export" else "query")
        try:
            res = a.run(q, write=level != "read")
        except db.DbError as e:
            self.audit_db(n, by, op, conn, q, level, False, error=str(e))
            res = {"kind": "error", "error": str(e), "ms": None}
            self.keep(n, res, conn, q, what, by)
            raise
        self.audit_db(n, by, op, conn, q, level, True, ms=res.get("ms"),
                      rows=len(res.get("rows") or []) if res.get("kind") in ("rows", "docs") else None)
        res = self.keep(n, res, conn, q, what if level == "read" else "change", by)
        self.touch(n, conn, q, float(res.get("ms") or 0))
        if (level == "read" and n and res.get("id") and res.get("kind") in ("rows", "docs") and
                (export or (res.get("truncated") and not getattr(self.args, "no_export", False)))):
            x = self.start_export(n, res, conn, q, "" if export in ("", "auto") else export, wait=wait)
            if x:
                res = dict(res, export=x)
        if level != "read" and re.search(r"^\s*(create|alter|drop|reindex)\b|createIndex|dropIndex|CREATE INDEX",
                                         str(q), re.I):
            threading.Thread(target=self.refresh_schema, args=(conn, True), daemon=True).start()
        return res

    def act(self, n: int, kind: str, a: dict, st: dict) -> str:
        """An action; a query goes to a connection that speaks its language (route)."""
        note = ""
        if kind in WORK_KINDS and not (kind == "export" and a.get("cmd") and not a.get("q")):
            explicit = str(a.get("conn") or "").strip() in self.conns
            conn = self.conn_for(n, a)
            q = str(a.get("q") or "").strip()
            if kind in GATED_KINDS and q:
                conn, note = self.route(conn, q, explicit)
                if note:
                    self.say(f"   ↪ {note}", "move", n)
                a = dict(a, conn=conn)
            st["conn_now"] = conn      # a tool may still go to a connection of its engine (use_tool)
        out = self._act(n, kind, a, st)
        return f"{note}\n{out}" if note else out

    def _act(self, n: int, kind: str, a: dict, st: dict) -> str:
        mem, args = self.mem, self.args
        if kind == "recall":
            q = str(a.get("query") or a.get("text") or "").strip()
            hits = mem.recall(q, n, k=8)
            for h in hits[:3]:
                mem.graph.bump(mem.cg(n), "RELATED", h["gid"], 0.5, "asked", last=utc_now())
            return "\n".join(f"- {clip(h['line'], 260)} ({h['why']})" for h in hits) or f"nothing recalled for {q!r}"
        if kind == "learn":
            text = str(a.get("text") or "").strip()
            if not text:
                return "Error: learn needs \"text\""
            g = mem.fact(text, "lesson", n=n, conn=mem.card(n).get("conn") or "")
            return f"lesson kept ({g.rsplit(':', 1)[-1]})"
        if kind == "make_tool":
            return self.make_tool(n, a)
        if kind in ("status", "logs", "container", "backup", "restore", "provision", "incident", "history", "audit"):
            return self.act_ops(n, kind, a, st)
        if kind == "export" and a.get("cmd") and not a.get("q"):
            fmt = str(a.get("format") or "").strip().lower()
            if fmt and fmt not in ops.CMD_FORMATS:
                return f"Error: format of a command's output: {' | '.join(ops.CMD_FORMATS)}"
            try:
                res = self.ops.run_container(n, str(a["cmd"]), "xpfi", export=fmt or "auto", wait=True)
            except ops.ContainerError as e:
                return f"Error: {e}"
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, 900, rows_max=5)
        conn = self.conn_for(n, a)
        adp = self.adapter(conn)
        self.connect(conn)
        if kind == "note":
            text = str(a.get("text") or "").strip()
            if not text:
                return "Error: note needs \"text\""
            about = []
            for ref in ([a.get("about")] if isinstance(a.get("about"), str) else list(a.get("about") or [])):
                node = mem.find_object(conn, ref)
                if node:
                    about.append(node["id"])
            g = mem.fact(text, "fact", n=n, conn=conn, about=about)
            return f"fact kept ({g.rsplit(':', 1)[-1]})" + (f" about {', '.join(about)}" if about else "")
        if kind == "schema":
            ref = str(a.get("object") or a.get("table") or a.get("name") or "")
            if ref in self.conns and ref != conn:      # a connection's name: its object list
                return self.schema_text(ref, "")
            if ref and not mem.find_object(conn, ref) and str(a.get("conn") or "") not in self.conns:
                there = [x for x in self.conns if x != conn and mem.find_object(x, ref)]
                if len(there) == 1:     # the object lives on one other connection: show it from there
                    return (f"({ref} is on {there[0]} ({self.engine_of(there[0])}), not on {conn}: give "
                            f"\"conn\":\"{there[0]}\" to query it, in its language)\n" + self.schema_text(there[0], ref))
            return self.schema_text(conn, ref)
        if kind == "profile":
            ref = str(a.get("object") or a.get("table") or a.get("name") or a.get("collection") or "")
            res = self.profile(n, conn, ref, "xpfi")
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, args.max_output - 200) + "".join(
                f"\n- data fact: {x['text']}" for x in res.get("insights") or [])
        q = str(a.get("q") or "").strip()
        if kind == "query":
            if not q:
                return "Error: query needs \"q\""
            try:
                res = self.run_query(n, conn, q, "xpfi")
            except PermissionError:
                return "System: denied — the user did not approve this write. Do without it, or ask."
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, args.max_output - 200)
        if kind == "export":
            if not q:
                return "Error: export needs \"q\" (a read) or \"cmd\" (a container command)"
            if adp.classify(q)[0] != "read":
                return "Error: export writes a read's result only"
            fmt = str(a.get("format") or "").strip().lower()
            if fmt and fmt not in db.EXPORT_FORMATS:
                return f"Error: format: {' or '.join(db.EXPORT_FORMATS)}"
            res = self.run_query(n, conn, q, "xpfi", what="export", export=fmt or "auto", wait=True)
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, 900, rows_max=5)
        if kind == "change":
            if not q:
                return "Error: change needs \"q\""
            level, why = adp.classify(q)
            if level == "read":
                return self.act(n, "query", a, st)
            try:
                res = self.run_query(n, conn, q, "xpfi", what="change")
            except PermissionError:
                return "System: denied — the user did not approve this change. Do without it, or ask."
            st["results"].append(res["id"]) if res.get("id") else None
            mem.fact(f"change on {conn} (approved): {clip(line1(q), 300)}" + (f" — {a.get('why')}" if a.get("why") else ""),
                     "change", n=n, conn=conn, about=[x["id"] for x in [mem.find_object(conn, r) for r in adp.objects(q)]
                                                      if x])
            return rd.llm_text(res, 800)
        if kind == "explain":
            if not q:
                return "Error: explain needs \"q\""
            analyze = bool(a.get("analyze"))
            level, why = adp.classify(q)
            if analyze and level != "read" and not self.allowed(conn, level, "EXPLAIN ANALYZE runs it (rolled back)",
                                                                q, n, "explain analyze"):
                return "System: denied — explain without analyze, or ask."
            try:
                res = adp.explain(q, analyze)
            except db.DbError as e:
                self.audit_db(n, "xpfi", "explain analyze" if analyze else "explain", conn, q, level if analyze
                              else "read", False, error=str(e))
                self.keep(n, {"kind": "error", "error": str(e)}, conn, q, "explain")
                raise
            self.audit_db(n, "xpfi", "explain analyze" if analyze else "explain", conn, q,
                          level if analyze else "read", True, ms=res.get("exec_ms") or res.get("ms"))
            ins = plan_insights(adp.engine, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, q, "explain analyze" if analyze else "explain")
            st["results"].append(res["id"]) if res.get("id") else None
            for x in ins:
                mem.fact(x["text"], "plan", n=n, conn=conn, about=x.get("about"), key=x["key"])
            self.touch(n, conn, q, float(res.get("exec_ms") or res.get("ms") or 0))
            return rd.llm_text(res, args.max_output - 200)
        if kind == "stats":
            topic = str(a.get("topic") or "").strip().lower() or (adp.TOPICS[0] if adp.TOPICS else "")
            res = adp.stats(topic, str(a.get("object") or ""))
            ins = stat_insights(adp.engine, topic, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, "", f"stats {topic}")
            st["results"].append(res["id"]) if res.get("id") else None
            keep = set()
            for x in ins:
                keep.add(x["key"])
                mem.fact(x["text"], "stat", n=n, conn=conn, about=x.get("about"), key=x["key"])
            if not a.get("object"):
                mem.resolve(f"stat:{conn}:{topic}:", keep)
            return rd.llm_text(res, args.max_output - 200)
        if kind == "bench":
            if not q:
                return "Error: bench needs \"q\""
            level, why = adp.classify(q)
            if level != "read":
                return "Error: bench times reads only (a write would change the data every run)"
            nruns = max(1, min(int(a.get("n") or 10), 50))
            times = adp.bench(q, nruns)
            self.audit_db(n, "xpfi", "bench", conn, q, "read", True, ms=round(sum(times), 3), rows=len(times))
            res = db.bench_result(times, str(a.get("label") or ""))
            fp = adp.fingerprint(q)
            prev = self.prev_bench(n, conn, fp, res["label"])
            if prev:
                res["compare"] = prev
            res = self.keep(n, res, conn, q, f"bench ×{len(times)}" + (f" {res['label']}" if res["label"] else ""))
            st["results"].append(res["id"]) if res.get("id") else None
            self.touch(n, conn, q, res["p50"])
            mem.measure(n, conn, fp, res)
            return rd.llm_text(res, 600)
        if kind == "tool":
            return self.use_tool(n, conn, a, st)
        return f"Error: unknown action {kind}"

    # ----- the machine: containers, logs, backups, incidents (no database connection needed)
    def act_ops(self, n: int, kind: str, a: dict, st: dict) -> str:
        mem, args, o = self.mem, self.args, self.ops
        c = mem.card(n)
        try:
            if kind == "status":
                res = o.status(n, "xpfi")
                st["results"].append(res["id"]) if res.get("id") else None
                return rd.llm_text(res, args.max_output - 200)
            if kind == "logs":
                ref = str(a.get("target") or a.get("container") or a.get("conn") or c.get("conn") or "")
                if not ref:
                    return "Error: logs needs \"target\": a container or a connection"
                res = o.logs(n, ref, int(a.get("tail") or 200), str(a.get("since") or ""), str(a.get("grep") or ""),
                             "xpfi")
                st["results"].append(res["id"]) if res.get("id") else None
                return rd.llm_text(res, args.max_output - 200)
            if kind == "container":
                cmd = str(a.get("cmd") or "").strip()
                if not cmd:
                    return "Error: container needs \"cmd\" (e.g. \"ps -a\", \"inspect pg1\", \"restart pg1\")"
                res = o.run_container(n, cmd, "xpfi")
                st["results"].append(res["id"]) if res.get("id") else None
                return rd.llm_text(res, args.max_output - 200)
            if kind == "backup":
                conn = str(a.get("conn") or c.get("conn") or "")
                if not conn:
                    return f"Error: backup needs \"conn\" ({', '.join(self.conns)})"
                b = o.backup(n, conn, "xpfi", cancel=self.cancel)
                v = b.get("verify") or {}
                return (f"backup b{b['id']} of {conn}: {rd.human_bytes(b.get('bytes'))} in {rd.fmt_ms(b.get('ms'))} · "
                        f"{b.get('method')} · check: {'ok' if v.get('ok') else 'FAILED' if v.get('ok') is False else 'none'}"
                        f" ({v.get('detail')}) → {rd.home_path(b.get('path'))}")
            if kind == "restore":
                ref = str(a.get("backup") or a.get("id") or a.get("conn") or c.get("conn") or "")
                return o.restore(n, ref, str(a.get("target") or "new"), "xpfi")
            if kind == "provision":
                out = o.provision(n, a, "xpfi")
                if str(a.get("name") or "") in self.conns:
                    st["conn_now"] = str(a.get("name"))
                return out
            if kind == "incident":
                return o.incident_act(n, a)
            if kind == "history":
                q = str(a.get("query") or a.get("text") or "")
                hits = mem.history_search(n, q, 8)
                return "\n".join(f"- {h}" for h in hits) or "nothing in this context's history matches"
            if kind == "audit":
                q = str(a.get("query") or a.get("text") or "")
                recs = mem.audit_tail(q, 25)
                return "\n".join(ops_line(r) for r in recs) or "no audit records match"
        except PermissionError:
            return "System: denied — the user did not approve it. Do without it, or ask."
        except ops.ContainerError as e:
            return f"Error: {e}"
        return f"Error: unknown action {kind}"

    def profile(self, n: Optional[int], conn: str, ref: str, by: str = "xpfi") -> dict:
        """A data profile of an object; what stands out becomes data facts about its columns."""
        adp = self.adapter(conn)
        self.connect(conn)
        node = self.mem.find_object(conn, ref) if ref else None
        if node is None:
            raise db.DbError(f"no object {ref!r} on {conn} (the schema has tables, collections, labels, key patterns)")
        t0 = time.time()
        try:
            res = adp.profile(node, int(getattr(self.args, "profile_rows", 5000) or 5000))
        except db.DbError as e:
            self.audit_db(n, by, "profile", conn, node["path"], "read", False, error=str(e))
            raise
        self.audit_db(n, by, "profile", conn, node["path"], "read", True, ms=round((time.time() - t0) * 1000, 1),
                      rows=(res.get("profile") or {}).get("sample"))
        ins = data_insights(conn, node, res.get("profile") or {}, self.mem)
        res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
        res = self.keep(n, res, conn, f"profile {node['path']}", f"profile {node['path']}", by)
        keep = set()
        for x in ins:
            keep.add(x["key"])
            self.mem.fact(x["text"], "data", n=n, conn=conn, about=x.get("about"), key=x["key"])
        self.mem.resolve(f"data:{conn}:{node['path']}:", keep)
        return res

    # ----- exports
    def export_path(self, n: int, rid: int, conn: str, q: str, fmt: str, ext: str = "") -> str:
        base = getattr(self.args, "export_dir", "") or ""
        sub = self.cyc.get("sub") if self.cyc.get("n") == n else None   # in a sub-context: its evidence (files/)
        if base:
            d = os.path.join(os.path.expanduser(base), f"c{n}")
        elif sub:
            d = self.mem.files_dir(n, int(sub))
        else:
            d = os.path.join(self.mem.cdir(n), "exports")
        words = [w for w in re.findall(r"[A-Za-z_][\w]*", str(q).lower()) if w not in (
            "select", "from", "where", "and", "or", "as", "by", "on", "the", "limit", "order", "group", "with", "match",
            "return", "db", "coll", "op", "filter", "find", "aggregate", "pipeline", "not", "null", "is", "in",
            "join", "left", "inner", "outer", "desc", "asc", "count", "distinct", "having", "case", "when", "then",
            "else", "end", "public", "true", "false", "sort", "projection", "skip")]
        slug = re.sub(r"_+", "_", "-".join(dict.fromkeys(words))[:40]).strip("-_") or "result"
        safe = re.sub(r"[^\w.-]+", "_", conn)
        return os.path.join(d, f"r{rid}-{safe}-{slug}.{ext or fmt}")

    def start_export(self, n: int, res: dict, conn: str, q: str, fmt: str = "", wait: bool = False,
                     src: Optional[dict] = None) -> Optional[dict]:
        """Write result res's whole query to a file in a thread of its own; the result shows its progress.
        conn = the container group (ops.ACTION): src says what to write (ops.Ops.export_src / export_out): a command
        run again, its output in memory, or the kept result; raw (as printed) or csv / jsonl records."""
        rid = int(res.get("id") or 0)
        if not rid or not q:
            return None
        if rid in self.exports:
            return (self.mem.result(n, rid) or {}).get("export")
        if conn == ops.ACTION:
            if not src:
                return None
            kind = src.get("kind") or ("rows" if (src.get("result") or {}).get("kind") == "rows" else "text")
            fmt = fmt or ops.default_format(kind)
            path = self.export_path(n, rid, conn, src.get("slug") or q, fmt, ops.export_ext(kind, fmt))
        else:
            a = self.adapter(conn)
            fmt = fmt or a.EXPORT
            path = self.export_path(n, rid, conn, q, fmt)
        x = {"state": "running", "path": path, "format": fmt, "started": utc_now()}
        self.mem.update_result(n, rid, lambda r: r.__setitem__("export", x))
        self.mem.exporting(rid, n, path)
        ev = threading.Event()
        job = {"n": n, "cancel": ev, "path": path, "why": "", "conn": conn}
        job["thread"] = threading.Thread(target=self._export, args=(n, rid, conn, q, fmt, path, ev, src), daemon=True,
                                         name=f"xpfi-export-r{rid}")
        self.exports[rid] = job
        self.on_update(n, rid)
        self.say(f"   ⇩ r{rid}: the whole {'output' if conn == ops.ACTION else 'result'} → {rd.home_path(path)}", "dim", n)
        job["thread"].start()
        if not wait:
            return x
        while job["thread"].is_alive():
            job["thread"].join(0.3)
            if self.stopped() and not ev.is_set():
                job["why"] = "stopped with the request"
                ev.set()
        return (self.mem.result(n, rid) or {}).get("export") or x

    def _export(self, n: int, rid: int, conn: str, q: str, fmt: str, path: str, ev: threading.Event,
                src: Optional[dict] = None):
        args = self.args
        try:
            lim = dict(max_rows=int(getattr(args, "export_max_rows", 0) or 0),
                       max_bytes=int(getattr(args, "export_max_bytes", 0) or 0),
                       timeout=float(getattr(args, "export_timeout", 600) or 600), cancel=ev)
            if conn == ops.ACTION:
                a = None
                info = self.ops.export_out(src or {}, path, fmt, **lim)
            else:
                a = self.adapter(conn)
                info = a.export(q, path, fmt, **lim)
            why = (self.exports.get(rid) or {}).get("why")
            if why and info.get("note") == "stopped by the user":
                info["note"] = why
            x = {"state": "done", **info, "done": utc_now()}
            self.mem.update_result(n, rid, lambda r: r.__setitem__("export", dict(r.get("export") or {}, **x)))
            try:
                fp = (src or {}).get("fp") or a.fingerprint(q)
            except Exception:
                fp = str(q)
            self.mem.exported(n, rid, conn, fp, q, info)
            self.say(f"   ⇩ r{rid} · {info['rows']} {rd.export_unit(fmt)} · {fmt} · {rd.human_bytes(info['bytes'])} · "
                     f"{rd.fmt_ms(info['ms'])}{'' if info['complete'] else ' · ' + (info['note'] or 'partial')} → "
                     f"{rd.home_path(path)}", "ok" if info["complete"] else "warn", n)
        except Exception as e:  # noqa: BLE001 — a failed export is shown on its result
            err = line1(e, 400)
            self.mem.update_result(n, rid, lambda r: r.__setitem__(
                "export", dict(r.get("export") or {}, state="failed", error=err, done=utc_now())))
            self.say(f"   ✘ r{rid} export: {err}", "err", n)
        finally:
            self.mem.exporting(rid)
            self.exports.pop(rid, None)
            self.on_update(n, rid)

    def export_result(self, n: int, rid: int, fmt: str = "") -> str:
        """The whole result of a kept result's query to a file (TAPE's X); '' when it started, else why not."""
        r = self.mem.result(n, rid)
        if not r:
            return f"no result r{rid} in c{n}"
        q, conn = r.get("query") or "", r.get("conn") or ""
        if conn == ops.ACTION:
            return self.export_container_result(n, r, fmt)
        if r.get("kind") not in ("rows", "docs") or not q or not conn:
            return f"r{rid} is not a query's rows: nothing to export"
        if conn not in self.conns:
            return f"r{rid}: no connection {conn} now"
        if rid in self.exports:
            return f"r{rid} is being exported"
        a = self.adapter(conn)
        ok, err = self.connect(conn)
        if not ok:
            return err
        if a.classify(q)[0] != "read":
            return f"r{rid} is a write: only a read's result is exported"
        self.start_export(n, r, conn, q, fmt if fmt in db.EXPORT_FORMATS else "")
        return ""

    def export_container_result(self, n: int, r: dict, fmt: str = "") -> str:
        """X on a container result: its command again, whole (logs without --tail, grep kept), streamed to a file;
        a result without a command (status, evidence) or with a masked secret: written as it was kept."""
        rid = int(r.get("id") or 0)
        if rid in self.exports:
            return f"r{rid} is being exported"
        if r.get("kind") == "error":
            return f"r{rid} is an error: nothing to export"
        fmt = fmt if fmt in ops.CMD_FORMATS else ""
        cmd = str(r.get("cmd") or "")
        try:
            if cmd and "***" not in cmd:
                src = self.ops.export_src(cmd, str(r.get("grep") or ""), fmt)
            else:
                src = {"result": r, "kind": {"rows": "rows", "docs": "docs", "logs": "logs"}.get(r.get("kind"), "text"),
                       "slug": ops.slug_of(str(r.get("what") or r.get("query") or "result").split()), "fp": r.get("query")}
        except ops.ContainerError as e:
            return f"r{rid}: {e}"
        self.start_export(n, r, ops.ACTION, src.get("q") or r.get("query") or cmd or "result", fmt, src=src)
        return ""

    def stop_exports(self, why: str = "stopped by the user", n: Optional[int] = None) -> int:
        k = 0
        for rid, job in list(self.exports.items()):
            if n is None or job["n"] == n:
                job["why"] = why
                job["cancel"].set()
                k += 1
        return k

    def prev_bench(self, n: int, conn: str, fp: str, label: str) -> Optional[dict]:
        c = self.mem.card(n)
        cands = [m for m in c.get("measures") or [] if m.get("conn") == conn and m.get("fp") == clip(fp, 300)]
        if not cands:
            return None
        before = [m for m in cands if m.get("label") == "before"]
        m = (before or cands)[-1] if label != "before" else cands[-1]
        return {"r": m.get("r"), "p50": m.get("p50"), "p95": m.get("p95"), "label": m.get("label") or "earlier"}

    # ----- schema text for the LLM
    def schema_text(self, conn: str, ref: str) -> str:
        mem = self.mem
        s = mem.load_schema(conn)
        if not s.get("nodes"):
            self.refresh_schema(conn, True)
            s = mem.load_schema(conn)
        if not ref:
            tops = [x for x in s.get("nodes") or [] if x["kind"] in ("table", "view", "collection", "label", "edge",
                                                                    "pattern")]
            lines = [f"{conn}: {len(tops)} objects (schema object=<name> for one)"]
            for x in tops[:60]:
                lines.append(f" - {x['kind']} {x['path']}: {x.get('detail') or ''}")
            return "\n".join(lines)
        node = mem.find_object(conn, ref)
        if not node:
            return f"Error: no object {ref!r} on {conn}; schema without object lists them"
        return self.describe_object(conn, node, full=True)

    def describe_object(self, conn: str, node: dict, full: bool = False) -> str:
        mem = self.mem
        k, m = node["kind"], node.get("meta") or {}
        kids = mem.children(conn, node["id"])
        head = f"{k} {node['path']} ({conn})"
        if k in ("table", "view"):
            cols = [x for x in kids if x["kind"] == "column"]
            ix = m.get("indexes") or []
            bits = [head + (f": ~{m.get('rows')} rows, {rd.human_bytes(m.get('bytes'))}" if m.get("rows") is not None
                            else "")]
            bits.append("columns: " + ", ".join(f"{x['name']} {x['detail']}" for x in cols[: 40 if full else 16]) +
                        (f", … {len(cols) - 16} more" if not full and len(cols) > 16 else ""))
            if ix:
                bits.append("indexes: " + ", ".join(f"{i['name']}({', '.join(i.get('cols') or [])})"
                                                    + (" PK" if i.get("pk") else " UNIQUE" if i.get("uniq") else "")
                                                    + (f" {i.get('scans')} scans" if i.get("scans") is not None else "")
                                                    for i in ix))
            if m.get("fks"):
                bits.append("foreign keys: " + ", ".join(f"({', '.join(f['cols'])})→{f['to']}" for f in m["fks"]))
            return "; ".join(bits) if not full else "\n".join(bits)
        if k == "collection":
            fields = [x for x in kids if x["kind"] == "field"]
            return (f"{head}: ~{m.get('rows')} docs, {rd.human_bytes(m.get('bytes'))}; fields: "
                    + ", ".join(f"{x['name']} {x['detail']}" for x in fields[:30])
                    + "; indexes: " + ", ".join(f"{i['name']}({', '.join(i.get('cols') or [])})"
                                                for i in m.get("indexes") or []))
        if k == "label":
            return (f"{head}: {m.get('count')} nodes; properties: "
                    + ", ".join(f"{x['name']} {x['detail']}" for x in kids[:30])
                    + (f"; indexed: {', '.join(m.get('indexes') or [])}" if m.get("indexes") else "; no index"))
        if k == "pattern":
            return (f"keys {node['path']} ({conn}): {node.get('detail')}; e.g. "
                    + ", ".join(x["name"] for x in kids[:5]))
        if k == "container":
            return self.ops.container_line(node["name"]) or f"container {node['name']}: {node.get('detail') or ''}"
        if k in ("column", "field", "prop"):
            parent = (mem.load_schema(conn).get("by_id") or {}).get(node.get("parent")) or {}
            return f"{head}: {node.get('detail')}" + (f" (in {parent.get('kind')} {parent.get('path')}: "
                                                      f"{parent.get('detail')})" if parent else "")
        return f"{head}: {node.get('detail') or ''}"

    # ----- tools
    def make_tool(self, n: int, a: dict) -> str:
        name = re.sub(r"[^\w]+", "_", str(a.get("name") or "").strip().lower()).strip("_")
        steps = a.get("steps") or ([a.get("q")] if a.get("q") else [])
        if isinstance(steps, str):
            steps = [steps]
        steps = [s if isinstance(s, str) else json.dumps(s) for s in steps if s]
        if not name or not steps:
            return "Error: make_tool needs \"name\" and \"steps\" (queries with {param} placeholders)"
        params = a.get("params") or sorted(set(re.findall(r"\{(\w+)\}", " ".join(steps))))
        if isinstance(params, str):
            params = [p.strip() for p in params.split(",") if p.strip()]
        conn = ""
        try:
            conn = self.conn_for(n, a)
        except db.DbError:
            pass
        engine = str(a.get("engine") or self.engine_of(conn) or "")
        wrong = [i for i, x in enumerate(steps, 1) if engine and not db.fits(engine, x)]
        if wrong:
            langs = db.lang_of(steps[wrong[0] - 1])
            return (f"Error: step {wrong[0]} is {' or '.join(db.LANG_LABEL[x] for x in sorted(langs))}, but the tool "
                    f"is for {engine}: write its steps in {ENGINE_GUIDE.get(engine, engine)} (or give \"engine\" and "
                    "\"conn\" of the engine they are for)")
        cur = self.mem.tool(name)
        if cur and cur.get("steps") == steps and cur.get("params") == params:
            return f"tool {name} v{cur.get('version')} exists with these steps: use it (tool)"
        self.say(f"⚒ new tool{' version' if cur else ''}: {name}({', '.join(params)}) for {engine or 'any engine'} — "
                 f"{clip(a.get('description'), 200)}", "ask", n)
        for i, s in enumerate(steps, 1):
            self.say(f"     {i}. {clip(line1(s), 300)}", "dim", n)
        if not (self.auto_yes and getattr(self.args, "tools_auto", False)):
            self.say("   keep it? [y]es / [n]o", "ask", n)
            ans = (self.wait_user("approve", f"keep tool {name}", n) or "").strip().lower()
            if ans not in ("y", "yes", "a", "ok"):
                return "System: the user did not keep this tool. Do the job with query actions."
        t = self.mem.save_tool(n, {"name": name, "engine": engine, "description": str(a.get("description") or ""),
                                   "params": params, "steps": steps})
        return f"tool {name} v{t['version']} kept: {{\"action\":\"tool\",\"name\":\"{name}\",\"args\":{{" + \
            ", ".join(f'"{p}":".."' for p in params) + "}}"

    @staticmethod
    def fill(step: str, args: dict) -> str:
        """{p} → a plain name or number (checked); '{p}' → a quoted literal."""
        def sub(m):
            k = m.group(2)
            if k not in args:
                raise db.DbError(f"tool argument {k!r} missing")
            v = str(args[k])
            if m.group(1) == "'" and m.group(3) == "'":
                return "'" + v.replace("'", "''") + "'"
            if not re.fullmatch(r"[\w.\-:*/#]+", v):
                raise db.DbError(f"tool argument {k}={v!r} is not a plain name or number (quote it in the step: "
                                 f"'{{{k}}}')")
            return m.group(1) + v + m.group(3)
        return re.sub(r"('?)\{(\w+)\}('?)", sub, step)

    def use_tool(self, n: int, conn: str, a: dict, st: dict) -> str:
        name = str(a.get("name") or "").strip()
        t = self.mem.tool(name)
        if not t:
            names = [x["name"] for x in self.mem.tools()]
            return f"Error: no tool {name!r} (tools: {', '.join(names) or 'none yet — make_tool'})"
        args = a.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {t["params"][0]: args} if t.get("params") else {}
        outs = []
        teng = str(t.get("engine") or "")
        if teng and self.engine_of(conn) != teng and db.LANG.get(teng) != db.LANG.get(self.engine_of(conn)):
            fit = [x for x in self.conns if self.engine_of(x) == teng]
            if len(fit) == 1 and str(a.get("conn") or "") not in self.conns:
                outs.append(f"(ran on {fit[0]}: tool {name} is for {teng}, {conn} is {self.engine_of(conn)})")
                conn = fit[0]
                st["conn_now"] = conn
            else:
                return (f"Error: tool {name} is for {teng}, but {conn} is {self.engine_of(conn)}"
                        + (f': give "conn": {", ".join(fit)}' if fit else ": no connection here is " + teng))
        for i, step in enumerate(t.get("steps") or [], 1):
            q = self.fill(step, args)
            try:
                res = self.run_query(n, conn, q, f"tool {name}", what=f"tool {name}" +
                                     (f" {i}/{len(t['steps'])}" if len(t["steps"]) > 1 else ""))
            except PermissionError:
                outs.append(f"step {i}: denied by the user")
                break
            st["results"].append(res["id"]) if res.get("id") else None
            outs.append(rd.llm_text(res, max(600, (self.args.max_output - 200) // max(1, len(t["steps"])))))
        self.mem.used_tool(n, name)
        return "\n".join(outs)

    # ----- the user's own queries (no LLM)
    def do_direct(self, n: Optional[int], kind: str, q: str, conn: str, extra: dict):
        self.tl.approval = ""
        if kind in ("container", "logs", "status", "backup", "restore", "provision"):
            return self.direct_ops(n, kind, q, extra)
        explicit = bool(conn)
        if not conn:
            conn = self.conn_for(n) if n else (next(iter(self.conns)) if len(self.conns) == 1 else "")
        if not conn:
            raise db.DbError(f"which connection? !@<conn> <query> (connections: {', '.join(self.conns)})")
        if kind in ("query", "explain", "bench", "export") and q:
            try:
                conn2, note = self.route(conn, q, explicit)
            except WrongLang as e:
                self.say(f"   ✘ this is {e.what}; {e.conn} is {e.eng}: not run"
                         + (f" · !@{e.fit[0]} <query> runs it there" if len(e.fit) == 1 else
                            f" · !@<conn> <query> on one of {', '.join(e.fit)}" if e.fit else
                            " · no connection here speaks it"), "warn", n)
                return
            if note:
                self.say(f"   ↪ {note}", "move", n)
                conn = conn2
        adp = self.adapter(conn)
        ok, err = self.connect(conn)
        if not ok:
            raise db.DbError(err)
        if n and self.mem.exists(n) and not self.mem.card(n).get("conn"):
            self.mem.update(n, lambda c: c.__setitem__("conn", conn))
        if kind == "query":
            level, why = adp.classify(q)
            if level == "danger" and not self.allowed(conn, "danger", why, q, n, "run", cancel=False):
                self.say("   (not run)", "dim", n)
                return
            try:
                res = self.run_query(n, conn, q, "you", approve=False, cancel=False)
            except db.DbError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
        elif kind == "explain":
            op = "explain analyze" if extra.get("analyze") else "explain"
            lvl = adp.classify(q)[0] if extra.get("analyze") else "read"
            try:
                res = adp.explain(q, bool(extra.get("analyze")))
            except db.DbError as e:
                self.audit_db(n, "you", op, conn, q, lvl, False, error=str(e))
                self.keep(n, {"kind": "error", "error": str(e)}, conn, q, "explain", "you")
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            self.audit_db(n, "you", op, conn, q, lvl, True, ms=res.get("exec_ms") or res.get("ms"))
            ins = plan_insights(adp.engine, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, q, "explain analyze" if extra.get("analyze") else "explain", "you")
            for x in ins:
                self.mem.fact(x["text"], "plan", n=n, conn=conn, about=x.get("about"), key=x["key"])
        elif kind == "bench":
            if adp.classify(q)[0] != "read":
                self.say("   bench times reads only", "warn", n)
                return
            times = adp.bench(q, int(extra.get("n") or 10))
            self.audit_db(n, "you", "bench", conn, q, "read", True, ms=round(sum(times), 3), rows=len(times))
            res = db.bench_result(times, str(extra.get("label") or ""))
            fp = adp.fingerprint(q)
            prev = self.prev_bench(n, conn, fp, res["label"]) if n else None
            if prev:
                res["compare"] = prev
            res = self.keep(n, res, conn, q, f"bench ×{len(times)}", "you")
            if n:
                self.mem.measure(n, conn, fp, res)
        elif kind == "stats":
            res = adp.stats(q, str(extra.get("object") or ""))
            ins = stat_insights(adp.engine, q, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, "", f"stats {q}", "you")
            keep = set()
            for x in ins:
                keep.add(x["key"])
                self.mem.fact(x["text"], "stat", n=n, conn=conn, about=x.get("about"), key=x["key"])
            if not extra.get("object"):
                self.mem.resolve(f"stat:{conn}:{q}:", keep)
        elif kind == "profile":
            try:
                res = self.profile(n, conn, q, "you")
            except db.DbError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            for x in res.get("insights") or []:
                self.say(f"   ◇ {clip(x['text'], 220)}", "move", n)
        elif kind == "export":
            if adp.classify(q)[0] != "read":
                self.say("   ===f exports a read's result only", "warn", n)
                return
            try:
                res = self.run_query(n, conn, q, "you", approve=False, cancel=False, what="export",
                                     export=str(extra.get("format") or "auto"))
            except db.DbError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
        else:
            raise db.DbError(f"unknown direct kind {kind}")
        kind_s = res.get("what") or kind
        meta = []
        if res.get("kind") in ("rows", "docs"):
            meta.append(f"{len(res.get('rows') or [])}{'+' if res.get('truncated') else ''} rows")
        if res.get("kind") == "bench":
            meta.append(f"p50 {rd.fmt_ms(res.get('p50'))} · p95 {rd.fmt_ms(res.get('p95'))}")
        elif res.get("ms") is not None:
            meta.append(rd.fmt_ms(res.get("ms")))
        self.say(f"   ⛁ {conn} · {kind_s} → r{res.get('id')} · {' · '.join(meta)}", "ok", n)

    def direct_ops(self, n: Optional[int], kind: str, q: str, extra: dict):
        """The user's own container / logs / status / backup / restore / provision (no LLM)."""
        o = self.ops
        try:
            if kind == "container":
                res = o.run_container(n, q, "you", approve=False, cancel=False, export=str(extra.get("export") or ""))
                meta = (f"{len(res.get('rows') or [])} rows" if res.get("kind") in ("rows", "docs") else
                        f"{len(res.get('lines') or [])} lines" if res.get("kind") == "logs" else res.get("kind"))
                self.say(f"   {ops.ICON.get(o.cli.name, '▣')} {o.cli.name} → r{res.get('id')} · {meta} · "
                         f"{rd.fmt_ms(res.get('ms'))}",
                         "err" if res.get("kind") == "error" else "ok", n)
            elif kind == "logs":
                res = o.logs(n, q, int(extra.get("tail") or 200), str(extra.get("since") or ""),
                             str(extra.get("grep") or ""), "you")
                errs = sum(1 for ln in res.get("lines") or [] if ops.log_level(ln) == "err")
                self.say(f"   ▤ logs {res.get('target')} → r{res.get('id')} · {len(res.get('lines') or [])} lines"
                         + (f" · {errs} errors" if errs else ""), "ok", n)
            elif kind == "status":
                o.tick()
                res = o.status(n, "you")
                self.say(f"   ◉ status → r{res.get('id')} · {res.get('note')}", "ok", n)
            elif kind == "backup":
                b = o.backup(n, q, "you")
                if not (b.get("verify") or {}).get("ok", True):
                    self.say(f"   ⚠ b{b['id']}: the check failed: {(b.get('verify') or {}).get('detail')}", "warn", n)
            elif kind == "restore":
                self.say("   ⛃ " + o.restore(n, q, str(extra.get("target") or "new"), "you", cancel=False), "ok", n)
            elif kind == "provision":
                self.say("   ⛁ " + o.provision(n, extra, "you", cancel=False), "ok", n)
        except PermissionError:
            self.say("   (not run)", "dim", n)
        except (ops.ContainerError, db.DbError) as e:
            self.say(f"   ✘ {kind}: {line1(e, 400)}", "err", n)

    # ----- the context of a request
    def focus_text(self, n: int) -> str:
        """[FOCUS]: the connection this request works on, how to write for it; the others' languages."""
        c = self.mem.card(n)
        conn = c.get("conn") if c.get("conn") in self.conns else ""
        if not conn:
            return ("[FOCUS] no connection yet: give \"conn\", one of " +
                    (" · ".join(f"{x} ({self.engine_of(x)})" for x in self.conns) or "(none: ===a, or provision)"))
        eng = self.engine_of(conn)
        ver = (self.cstate.get(conn) or {}).get("version") or ""
        lines = [f"[FOCUS] this request works on {conn}: {eng} {ver}".rstrip()
                 + (f" ({c['conn_why']})" if c.get("conn_why") else "") + '; "conn" defaults to it.',
                 f" write for {conn}: {ENGINE_GUIDE.get(eng, LANG_SHORT.get(db.LANG.get(eng, ''), eng))}"]
        others = [x for x in self.conns if x != conn]
        if others:
            lines.append(' other connections (give "conn" and write in THEIR language): ' + " · ".join(
                f"{x}: {self.engine_of(x)} → {LANG_SHORT.get(db.LANG.get(self.engine_of(x), ''), '?')}" for x in others))
        return "\n".join(lines)

    def context(self, n: int, request: str, limit: int) -> str:
        mem = self.mem
        c = mem.card(n)
        parts: List[list] = []
        parts.append(["conns", "[CONNECTIONS] " + (" · ".join(self.conn_line(x) for x in self.conns) or
                                                   "none (the user adds one with ===a)")])
        head = (f"[CONTEXT c{n}] \"{c.get('title')}\" · connection "
                + (f"{c['conn']} ({self.engine_of(c['conn'])})" if c.get("conn") else "(none yet: give conn)")
                + f" · created {when(c.get('created'))} · now {utc_now()} (UTC)\ngoal: {clip(c.get('goal'), 600)}")
        parts.append(["head", head])
        parts.append(["focus", self.focus_text(n)])
        pins = []
        for p in c.get("pinned") or []:
            node = (mem.load_schema(p.get("conn")).get("by_id") or {}).get(p.get("id"))
            pins.append(" - " + (self.describe_object(p["conn"], node) if node else f"{p.get('kind')} {p.get('path')} "
                                 f"({p.get('conn')}, gone from the schema)"))
        if pins:
            parts.append(["pins", "[PINNED] the user picked these\n" + "\n".join(clip(x, 900) for x in pins[:8])])
        pinned_ids = {p.get("id") for p in c.get("pinned") or []}
        named = [sid for sid in self.mentioned(c.get("conn") or "", request + " " + str(c.get("goal") or ""))
                 if sid not in pinned_ids]
        if named:
            by = mem.load_schema(c.get("conn")).get("by_id") or {}
            parts.append(["named", "[OBJECTS] named in the request\n" + "\n".join(
                " - " + clip(self.describe_object(c["conn"], by[sid]), 700) for sid in named if sid in by)])
        objs = list(mem.objects_of(n).keys()) + [mem.obj_gid(sid) for sid in named]
        facts = mem.facts_about(objs, 8)
        facts += [dict(mem.graph.get(ln["gid"]), gid=ln["gid"]) for ln in c.get("links") or []
                  if ln.get("kind") == "fact" and mem.graph.get(ln["gid"])]
        own = [dict(mem.graph.get(g), gid=g) for g in (c.get("facts") or [])[-6:] if mem.graph.get(g)]
        allf, seen = [], set()
        for f in facts + own:
            if f["gid"] not in seen and not f.get("resolved"):
                seen.add(f["gid"])
                allf.append(f)
        if allf:
            parts.append(["facts", "[FACTS] known about these objects, latest first\n" +
                          "\n".join(f" - ({f.get('kind')}) {clip(f.get('text'), 260)}" for f in allf[:10])])
        mags = {int(m): e for m, e in (c.get("magnets") or {}).items() if e.get("state") == "magnet" and mem.exists(int(m))}
        if mags:
            rows = []
            for m, e in sorted(mags.items(), key=lambda kv: -float(kv[1].get("s") or 0)):
                notes = e.get("extract") or []
                rows.append(f" - c{m} \"{clip(mem.card(m).get('title'), 60)}\" (pull {float(e.get('s') or 0):.1f}"
                            + (f"; {clip(e.get('why'), 80)}" if e.get("why") else "") + ")"
                            + (":\n" + "\n".join(f"    · {clip(x, 260)}" for x in notes) if notes else ": not read yet"))
            parts.append(["mag", "[MAGNETS] related contexts pinned to this one, and what they bring\n" + "\n".join(rows)])
        nb = [x for x in mem.neighbours(n, 4 + len(mags)) if x["n"] not in mags][:4]
        if nb:
            rows = []
            for x in nb:
                s = f" - c{x['n']} \"{clip(x['title'], 60)}\" ({', '.join(x['why'])})"
                if x.get("answer"):
                    s += f": {clip(line1(x['answer']), 220)}"
                if x.get("facts"):
                    s += " | " + "; ".join(clip(f, 140) for f in x["facts"])
                if x.get("tools"):
                    s += f" | tools {', '.join(x['tools'])}"
                if x.get("exports"):
                    s += " | files " + ", ".join(f"r{e['r']} {e.get('rows')} rows → {rd.home_path(e.get('path'))}"
                                                for e in x["exports"])
                rows.append(s)
            parts.append(["nb", "[NEIGHBOURS] nearby contexts and what they found\n" + "\n".join(rows)])
        lessons = mem.recall(request, n, k=4, kinds=("fact",))
        ls = [h for h in lessons if (mem.graph.get(h["gid"]).get("kind") == "lesson")]
        if ls:
            parts.append(["lessons", "[LESSONS]\n" + "\n".join(f" - {clip(h['line'], 220)}" for h in ls)])
        eng = {(self.cstate.get(x) or {}).get("engine") for x in self.conns}
        tools = [t for t in mem.tools() if not t.get("engine") or t.get("engine") in eng]
        if tools:
            parts.append(["tools", "[TOOLS] tool name(params): what it does\n" +
                          "\n".join(f" - {t['name']}({', '.join(t.get('params') or [])}) [{t.get('engine') or 'any'}]: "
                                    f"{clip(t.get('description'), 120)}" for t in tools[:10])])
        inc = mem.incident(c["incident"]) if c.get("incident") else None
        if inc:
            tl = inc.get("timeline") or []
            parts.insert(2, ["incident", f"[INCIDENT i{inc['id']}] sev{inc.get('sev')} · {inc.get('status')} · "
                             f"{inc.get('title')} · target {inc.get('target')}"
                             + (f" (connection {inc['conn']})" if inc.get("conn") else "")
                             + f" · opened {when(inc.get('opened'))} · signals {inc.get('count') or 1}\n"
                             + (f"detail: {clip(inc.get('detail'), 500)}\n" if inc.get("detail") else "")
                             + "\n".join(f" {str(e.get('ts'))[11:19]} {e.get('kind')}: {clip(e.get('text'), 200)}"
                                         for e in tl[-8:])])
            seen = [x for x in mem.similar_incidents(inc["id"], 4) if x.get("cause") or x.get("lesson")]
            if seen:
                parts.append(["seen", "[SEEN BEFORE] earlier incidents like this one\n" + "\n".join(
                    f" - i{x['id']} {str(x.get('opened'))[:10]} {clip(x.get('title'), 90)}: cause {clip(x.get('cause'), 160)}"
                    + (f"; fix {clip(x.get('fix'), 120)}" if x.get("fix") else "")
                    + (f"; lesson {clip(x.get('lesson'), 160)}" if x.get("lesson") else "") for x in seen)])
        host = self.ops.host_text(c.get("conn") or "", inc)
        if host:
            parts.append(["host", host])
        reqs = (c.get("requests") or [])[:-1][-3:]
        if reqs or c.get("digest"):
            parts.append(["hist", "[HISTORY] earlier in this context\n"
                          + (f"({int(c.get('archived') or 0)} older requests archived; history searches them) digest:\n"
                             f"{clip(c.get('digest'), 1200)}\n" if c.get("digest") else "") + "\n".join(
                f" » {clip(r.get('text'), 200)} → {clip(line1(r.get('answer') or '(no answer)'), 300)}" for r in reqs)])
        res = mem.results(n)[-5:]
        if res:
            parts.append(["results", "[RESULTS] latest here (the user sees them in TAPE)\n" + "\n".join(
                f" - r{r.get('id')} {r.get('what')} on {r.get('conn')}"
                + (f" ({self.engine_of(r.get('conn'))})" if r.get("conn") in self.conns else "")
                + (f" {len(r.get('rows') or [])} rows" if r.get("kind") in ("rows", "docs") else "")
                + (f" p50 {rd.fmt_ms(r.get('p50'))}" if r.get("kind") == "bench" else "")
                + (f": {clip(line1(r.get('query')), 140)}" if r.get("query") else "") for r in res)])
        exps = (c.get("exports") or [])[-4:]
        if exps:
            parts.append(["exports", "[EXPORTS] whole results written to files here\n" + "\n".join(
                f" - r{x.get('r')} {x.get('rows')} {rd.export_unit(x.get('format'))} {x.get('format')} {rd.human_bytes(x.get('bytes'))}"
                + ("" if x.get("complete") else f" (partial: {x.get('note') or '?'})")
                + f" → {rd.home_path(x.get('path'))}: {clip(line1(x.get('q')), 120)}" for x in exps)])
        if c.get("next") and reqs:
            parts.append(["next", f"[NEXT] prepared last time: {c['next']}"])
        parts.append(["req", "[REQUEST] the user's words\n" + clip(request, 2500)])
        text = "\n\n".join(p[1] for p in parts)
        for drop in ("lessons", "exports", "results", "tools", "named", "seen", "host", "nb", "mag", "hist", "facts"):
            if len(text) <= limit:
                break
            parts = [p for p in parts if p[0] != drop]
            text = "\n\n".join(p[1] for p in parts)
        if len(text) > limit:
            text = text[: max(500, limit - 2600)] + " …(cut)\n\n" + parts[-1][1][:2500]
        return text
