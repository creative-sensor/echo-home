#!/usr/bin/env python
"""
dbxa: a database engineer as a mimd agent — the headless backend of dbxa.lua (same folder).

dbxa looks after the user's databases (postgres, mongodb, redis, memgraph/neo4j, clickhouse, sqlite, duckdb): it keeps
their schemas, learns from stats, plans and benches, troubleshoots, measures and optimizes, and devises tools of its
own. Its work lives in CONTEXTS (nodes :Dbxa:DbxaContext in Memgraph): the panes show one context at a time — its
console (DBXA), every result it ever returned (DATA, reloaded exactly), its card (CONTEXT: goal, pinned objects, facts,
benches, tools, the neighbour contexts and what they found); SCHEMA is the structure of every connection (a click pins
an object to the context); CONTEXTS the tree of contexts (TAIL links). The engine: dbxa_core.py (memory + agent),
dbxa_db.py (one adapter per engine), dbxa_render.py (results as coloured blocks), dbxa_graph.py (journal → Memgraph),
dbxa_iface.py (the Intelligence Network).

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat","text","hl","c":n|null,"seq":k?}    a console line of context c (null: shown where DBXA is, not
      kept) · seq: kept in contexts/c<n>/console.jsonl
  {"t":"w","b":"log"|"iface","text","hl"} · {..,"raw":true} · {..,"eos":true}    the LLM and IFACE panes
  {"t":"hist","c","lines","hls":[[row,cs,ce,group]..],"upto":seq}     context c's console (live lines seq <= upto in it)
  {"t":"data","c","lines","hls","marks":[{r,top,lines,body,nrows,cols,kind,view,query,conn,..}..],"upto":r}
      every result of context c, as blocks (live results with r <= upto are in it)
  {"t":"result","c","lines","hls","mark"}     a new result of context c: a block to add at the end
  {"t":"rerender","c","r","lines","hls","mark"}    result r's block, drawn again (another view, more rows)
  {"t":"schema","c","lines","hls","rows":{row:{"id","conn","kind","kids","open","pinned"}}}   the SCHEMA tree (pins:
      context c's)
  {"t":"card","c","title","status","lines","hls","rows":{row:{"n"|"id"|"r"|"file"}}}    the CONTEXT pane (file: an
      export's path, opened in the editor)
  {"t":"ctxs","lines","hls","rows":{row:{"n","chips"}},"cur","total"}     the CONTEXTS pane
  {"t":"ops","lines","hls","rows":{row:{"ct"?,"conn"?,"i"?,"n"?,"b"?,"file"?}},"incidents","down"}    the OPS pane:
      containers (ct), incidents (i, n: its context), backups (b, file), the latest audit records
  {"t":"state","busy","dbusy","cyc","pending","current","view","conns":[..],"llm","graph","space","auto_yes","think",
   "turns","jobs","net","exports","ops":{"up","engine","version","containers","down","incidents","monitor",
   "magnets"}}
      exports: how many are being written · ops: the machine (up: the container engine answers; engine: docker or
      podman; containers watched /
      down, open incidents)
  {"t":"cell","title","text"} · {"t":"info","title","text"} · {"t":"ask","kind","text"} · {"t":"alert","text"} ·
  {"t":"exit"}
nvim -> backend
  {"t":"input","text","c":n|null}    typed under context c's console
  {"t":"cancel"} · {"t":"quit"} · {"t":"net","op":"join"|"leave",..}
  {"t":"op","op":"view","c"} the panes show c · "goto" c becomes current · "hist" c · "data" c · "refresh"
  {"t":"op","op":"pin","id","c"} · {"op":"fold","id"} · {"op":"describe","id"} · {"op":"schema","conn"}
  {"t":"op","op":"view_result","c","r"} · {"op":"more","c","r"} · {"op":"cell","c","r","row","col"}
  {"t":"op","op":"query","c","q","conn","kind":"query"|"explain"|"analyze"|"bench"} · {"op":"rerun","c","r","kind"}
  {"t":"op","op":"export","c","r","format"?}   result r's whole query to a file (format csv|jsonl; a container
      result: its command's whole output, raw|csv|jsonl) · {"op":"exports_stop","c"?}
  {"t":"op","op":"ops"} the OPS pane again · {"op":"ops_logs","name","c"} · {"op":"ops_inspect","name","c"} ·
  {"op":"profile","id","c"} · {"op":"backup","conn","c"} · {"op":"incident","i"} goes to its context ·
  {"op":"hist","c","all":true} the whole console
Big results: a read with more rows than --fetch (or more bytes than --keep-bytes) keeps its first rows in DATA and is
written whole to contexts/c<n>/exports/r<k>-<conn>-<words>.csv|jsonl in the background (streamed by the engine:
COPY, cursors, HTTP); the result shows ⇩ the file (mark.file), the card lists it, the graph keeps it (:DbxaExport,
EXPORTED from the context) for recall. A container command's output goes the same way (===f [raw|csv|jsonl]
@container <cmd>, X on its result, or kept output cut short): raw = the bytes as printed (.log/.json/.txt), csv / jsonl
= records (logs: ts, level, line; ps / stats / images: their columns; events, inspect: one record each, secrets masked).
The machine: dbxa_ops watches the database containers (the container CLI: docker, or podman when there is no docker:
--engine auto; every --monitor seconds): state, health, cpu / mem, pings, the new log lines, the engine's events → the audit
(audit.jsonl); a signal opens an INCIDENT with a context of
its own (evidence in its DATA), mitigated when the signal clears, resolved with a cause, a fix and a lesson.
Magnets: dbxa never leaves the current context by itself. Each step of it (a line, a turn, a request's end) moves the
other contexts' pull (ROUTE_Q in Memgraph); a strong one becomes a MAGNET pinned to the context (edge MAGNET): the loop
holds, the LLM looks aside in it, what helps goes into the context ([MAGNETS]), the loop resumes. Faded: let go.
"""
import collections
import json
import os
import queue
import re
import sys
import threading
import time
from typing import Dict, List, Optional

_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")  # LF to Neovim, on Windows too
os.dup2(2, 1)
sys.stdout = sys.stderr

HERE = os.path.dirname(os.path.abspath(__file__))
for _stream in (sys.stdin, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

_wlock = threading.Lock()


def emit(obj: dict):
    with _wlock:
        try:
            _PROTO.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            _PROTO.flush()
        except (OSError, ValueError):
            pass


def logw(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "log", "text": text, "hl": hl})


def iface_log(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "iface", "text": text, "hl": hl})


if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    import dbxa_core as core  # noqa: E402
    import dbxa_db as db  # noqa: E402
    import dbxa_graph as dg  # noqa: E402
    import dbxa_ops as ops  # noqa: E402
    import dbxa_render as rd  # noqa: E402
    from dbxa_graph import clip, line1, utc_now, when  # noqa: E402
    from dbxa_llm import LLM, parse_json  # noqa: E402
except Exception as _e:  # noqa: BLE001
    emit({"t": "w", "b": "chat", "text": f"✘ cannot load dbxa from {HERE}: {type(_e).__name__}: {_e}",
          "hl": "ErrorMsg", "c": None})
    emit({"t": "exit"})
    sys.exit(2)

HL = {"title": "DbxaTitle", "turn": "DbxaTurn", "act": "DbxaAct", "reason": "DbxaReason", "ok": "DbxaOk",
      "err": "DbxaErr", "warn": "DbxaWarn", "say": "DbxaSay", "obj": "DbxaObj", "ask": "DbxaAsk", "done": "DbxaDone",
      "dim": "DbxaDim", "move": "DbxaMove", "user": "DbxaUser", "plain": None}
EDGE = {"idle": "Up", "working": "Run", "waiting": "Ask", "paused": "Warn", "open": "Old"}
ICON = {"conn": "⛁", "db": "◫", "schema": "▣", "group": "▤", "table": "▦", "view": "◰", "column": "", "index": "⚡",
        "constraint": "⚑", "collection": "▦", "field": "", "label": "◉", "edge": "⟶", "prop": "", "pattern": "⌗",
        "key": "·"}
KIND_HL = {"conn": "DbxaSConn", "db": "DbxaSDb", "schema": "DbxaSDb", "group": "DbxaSGroup", "table": "DbxaSTable",
           "view": "DbxaSView", "column": "DbxaSCol", "index": "DbxaSIndex", "constraint": "DbxaSIndex",
           "collection": "DbxaSTable", "field": "DbxaSCol", "label": "DbxaSTable", "edge": "DbxaSView",
           "prop": "DbxaSCol", "pattern": "DbxaSTable", "key": "DbxaSCol"}
OPEN_KINDS = ("conn", "db", "schema", "group")   # open in SCHEMA until the user folds them
FACT_HL = {"stat": "DbxaWarn", "plan": "DbxaWarn", "schema": "DbxaSIndex", "lesson": "DbxaMove", "change": "DbxaOk",
           "fact": "DbxaSay", "data": "DbxaSCol"}
SEV_HL = {1: "DbxaSev1", 2: "DbxaSev2", 3: "DbxaSev3"}
INC_HL = {"open": "DbxaSev1", "investigating": "DbxaWarn", "mitigated": "DbxaOk", "resolved": "DbxaDim"}
NET_CMDS = ("===nj", "===nl", "===ns", "===nw", "===net")
SCHEMA_KIDS = 400        # children of one schema node shown at most
UNSET = object()

TUI_HELP = """In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn
  SCHEMA    <CR> or a click: pin the object to the context (again: unpin) · o / a click on ▸▾: fold · K what it is ·
            R refresh the schema
  DATA      ]] [[ next/previous result · v another view (table / record / documents) · + more rows · K the cell in
            full · yq yank the query · e explain it · E explain analyze · B bench it · R run it again ·
            X write the whole result to a file (csv; jsonl for documents and graphs; a container result: its
            command's whole output, raw logs / csv tables / jsonl documents) · gX choose the format · o open the
            result's file
  CONTEXTS  the cursor shows that context (console, DATA, CONTEXT) · <CR> go to it (it becomes current)
  CONTEXT   <CR> on a neighbour or a magnet: show it · on a pinned object: unpin · on a result: jump to it in DATA ·
            on an export: open the file · on an incident: its context · m on a magnet: let it go, on a neighbour:
            pull it in (a magnet now)
  OPS       (O) <CR> on a container: pin it · on an incident: go to its context · on a backup: open its file ·
            L its logs · K inspect · B back up its connection · r refresh
  SCHEMA    P profile the object's data · B back up the connection · L the connection's container logs
  DBXA      gH the whole console (it loads the last --console-lines)
  Q         the QUERY editor: write a query, <C-s> (or <CR> in normal mode) runs it on the context's connection
  any pane  n new context · c continue · x stop · / recall · r redraw"""


# ---------------------------------------------------------------- lines with spans
def spans(*parts) -> list:
    out, hls, col = [], [], 0
    for p in parts:
        text, hl = (p, None) if isinstance(p, str) else p
        text = str(text if text is not None else "").replace("\r", "").replace("\n", " ")
        b = len(text.encode("utf-8"))
        if hl and b:
            hls.append([col, col + b, hl])
        out.append(text)
        col += b
    return ["".join(out), hls]


class Doc:
    def __init__(self):
        self.lines: List[str] = []
        self.hls: List[list] = []
        self.rows: Dict[str, dict] = {}

    def add(self, *parts, row: Optional[dict] = None) -> int:
        r = len(self.lines)
        text, hls = spans(*parts)
        self.hls.extend([r] + h for h in hls)
        self.lines.append(text)
        if row:
            self.rows[str(r)] = row
        return r

    def para(self, text, hl: Optional[str] = None, first: str = "  ", indent: str = "    ", limit: int = 8,
             first_hl: Optional[str] = "DbxaDim", row: Optional[dict] = None):
        lines = [x.rstrip() for x in str(text or "").strip().split("\n") if x.strip()] or [""]
        for i, x in enumerate(lines[:limit]):
            self.add((first if i == 0 else indent, first_hl if i == 0 else None), (clip(x, 600), hl), row=row)
        if len(lines) > limit:
            self.add((indent + f"… {len(lines) - limit} more lines", "DbxaDim"), row=row)

    def sec(self, title: str, extra: str = ""):
        self.add((f"---- {title} ----", "DbxaSection"), (f" {extra}" if extra else "", "DbxaDim"))

    def msg(self, t: str, **kw) -> dict:
        return {"t": t, "lines": self.lines, "hls": self.hls, "rows": self.rows, **kw}


# ---------------------------------------------------------------- connections.yaml
CONN_HEAD = """# dbxa's connections: name -> engine and url. This file stays on this machine (mode 600); dbxa never puts a
# password in its graph, logs or prompts. Use ${VAR} for secrets (expanded from the environment) or ~/.pgpass.
# engines: postgres, mongodb, redis, memgraph, neo4j, clickhouse, sqlite, duckdb
#   pg:    {engine: postgres, url: "postgresql://me@127.0.0.1:5432/shop"}
#   cache: {engine: redis, url: "redis://:${REDIS_PASSWORD}@127.0.0.1:6379/0", note: "sessions"}
#   lite:  {engine: sqlite, url: "~/data/app.db"}
"""


def conn_path(home: str) -> str:
    return os.path.join(home, "connections.yaml")


def save_conns(home: str, conns: Dict[str, dict]):
    import yaml
    p = conn_path(home)
    body = yaml.safe_dump({"connections": conns}, sort_keys=False, allow_unicode=True) if conns else \
        "connections: {}\n"
    dg.atomic_write(p, CONN_HEAD + body)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def load_conns(home: str) -> Dict[str, dict]:
    p = conn_path(home)
    if not os.path.exists(p):
        save_conns(home, db.probe_local())
    data = dg.load_yaml(p, {}) or {}
    conns = data.get("connections") if isinstance(data.get("connections"), dict) else \
        {k: v for k, v in data.items() if isinstance(v, dict)}
    return {str(k): dict(v) for k, v in (conns or {}).items() if isinstance(v, dict)}


# ---------------------------------------------------------------- the shell
class Shell:
    def __init__(self, args, mem: core.Memory, llm: LLM, conns: Dict[str, dict]):
        self.args, self.mem, self.llm = args, mem, llm
        self.conns = conns
        self.running = True
        self.tl = threading.local()
        self.clock = threading.RLock()
        self.seqs: Dict[int, int] = {}
        self.agent = core.Agent(args, mem, llm, self.out, self.on_result, self.on_schema, conns)
        self.raw_chat = llm.chat
        llm.chat = self.tee(llm.chat)
        self.view: Optional[int] = None
        self.inputs: "queue.Queue" = queue.Queue()
        self.sent: Dict[str, object] = {}
        self.dirty = threading.Event()
        self.schema_v = 0
        self.probe_t = 0.0
        self.awaiting = False
        from dbxa_iface import IFace
        self.iface = IFace(self, args, self.json_call, iface_log)
        self.agent.on_update = self.on_update
        self.recovered: List[int] = []
        self.agent.on_add_conn = self.conn_added
        self.ops_v = 0
        self.ops = self.agent.ops
        self.ops.on_change = self.on_ops
        self.ops.on_alert = self.on_alert

    # ----- the console: every line belongs to a context's history
    def target(self) -> Optional[int]:
        c = getattr(self.tl, "c", UNSET)
        if c is not UNSET:
            return c
        cy = self.agent.cyc
        n = cy.get("n") if cy else None
        return n or self.mem.current

    def console_path(self, n: int) -> str:
        return os.path.join(self.mem.cdir(n), "console.jsonl")

    def record(self, c: Optional[int], msg: dict, keep: bool = True):
        msg = dict(msg, c=c)
        if c is None or not keep or not self.mem.exists(c):
            emit(msg)
            return
        with self.clock:
            if c not in self.seqs:
                n = 0
                for rec in dg.read_jsonl(self.console_path(c)):
                    n = max(n, int(rec.get("seq") or 0))
                self.seqs[c] = n
            self.seqs[c] += 1
            msg["seq"] = self.seqs[c]
            rec = {k: v for k, v in msg.items() if k != "c"}
            rec["ts"] = utc_now()
            try:
                dg.append_jsonl(self.console_path(c), rec)
            except OSError:
                pass
            emit(msg)

    def say(self, text: str, hl: Optional[str] = None, c=UNSET):
        self.record(self.target() if c is UNSET else c, {"t": "w", "b": "chat", "text": text, "hl": hl})
        self.dirty.set()

    def out(self, text: str, col: str = "plain", c=None):
        if col == "bell":
            p = self.agent.pending
            self.emit_state()
            if p:
                emit({"t": "ask", "kind": p["kind"], "text": p["text"]})
                if self.iface.connected:
                    self.iface.set_state("waiting for the user")
            return
        self.say(text, HL.get(col), None if c == 0 else self.target() if c is None else c)

    def on_ops(self):
        self.ops_v += 1
        self.dirty.set()

    def on_alert(self, text: str, n: Optional[int] = None):
        emit({"t": "alert", "text": text})
        self.dirty.set()

    def conn_added(self, name: str, cfg: dict):
        """A connection the agent added (a provisioned or suggested container): saved, its schema read."""
        self.conns[name] = dict(cfg)
        save_conns(self.mem.home, self.conns)
        self.say(f"⛁ {name}: {cfg.get('engine')} {db.mask(db.expand(str(cfg.get('url') or '')))}"
                 + (f" (container {cfg['container']})" if cfg.get("container") else "") + " — reading its schema",
                 "DbxaOk", c=None)
        threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(name, True), "DbxaDim", c=None),
                         daemon=True).start()

    def hist(self, n: int, whole: bool = False):
        with self.clock:
            recs = list(dg.read_jsonl(self.console_path(n))) if self.mem.exists(n) else []
            upto = max([int(r.get("seq") or 0) for r in recs] or [0])
            lines, hls = [], []
            cap = int(getattr(self.args, "console_lines", 2000) or 2000)
            cut = 0 if whole else max(0, len(recs) - cap)
            if cut:
                note = f"⋯ {cut} earlier lines on disk (gH loads them; ===hi searches the archived requests)"
                lines.append(note)
                hls.append([0, 0, len(note.encode()), "DbxaDim"])
            for r in recs[cut:]:
                for ln in str(r.get("text") or "").split("\n"):
                    b = len(ln.encode("utf-8"))
                    if r.get("hl") and b:
                        hls.append([len(lines), 0, b, r["hl"]])
                    lines.append(ln)
            emit({"t": "hist", "c": n, "lines": lines, "hls": hls, "upto": upto})

    # ----- results: DATA
    def on_result(self, n: int, res: dict):
        b = rd.render(res)
        emit({"t": "result", "c": n, **b})
        self.dirty.set()

    def data(self, n: int):
        res = self.mem.results(n) if n and self.mem.exists(n) else []
        if not res:
            text = " no results in this context yet — ask dbxa, or !<query> runs one yourself"
            emit({"t": "data", "c": n, "lines": [text], "hls": [[0, 0, len(text.encode()), "DbxaDim"]], "marks": [],
                  "upto": 0})
            return
        b = rd.render_many(res)
        emit({"t": "data", "c": n, "upto": max(int(r.get("id") or 0) for r in res), **b})

    def on_update(self, n: int, rid: int):
        """Result rid changed outside the panes (an export started or ended): its block again, the card too."""
        r = self.mem.result(n, rid)
        if r is not None:
            emit({"t": "rerender", "c": n, "r": rid, **rd.render(r)})
        self.dirty.set()

    def rerender(self, n: int, rid: int, fn):
        r = self.mem.update_result(n, rid, fn)
        if r is not None:
            emit({"t": "rerender", "c": n, "r": rid, **rd.render(r)})

    def cell(self, n: int, rid: int, row: int, col: int):
        r = self.mem.result(n, rid)
        if not r:
            return
        rows = r.get("rows") or []
        if not (0 <= row < len(rows)):
            return
        v = rows[row]
        title = f"r{rid} row {row + 1}"
        if r.get("kind") == "rows":
            cols = r.get("columns") or []
            if 0 <= col < len(cols):
                title += f" · {cols[col]['name']} ({cols[col].get('db_type') or cols[col].get('type')})"
                v = v[col] if col < len(v) else None
            else:
                v = {c["name"]: (v[i] if i < len(v) else None) for i, c in enumerate(cols)}
        elif r.get("kind") == "docs" and isinstance(v, dict):
            cols = r.get("columns") or [{"name": k} for k in (rows[0] or {})]
            if 0 <= col < len(cols) and (r.get("view") or rd.default_view(r)) == "table":
                title += f" · {cols[col]['name']}"
                v = v.get(cols[col]["name"])
        if isinstance(v, (dict, list)):
            text = json.dumps(v, ensure_ascii=False, indent=2, default=str)
        else:
            text = "∅ (null)" if v is None else str(v)
        emit({"t": "cell", "title": title, "text": text})

    # ----- the agent's LLM calls, streamed to the LLM pane
    def tee(self, chat_fn):
        def call(messages, stop=lambda: False, on_delta=None, **kw):
            cy = dict(self.agent.cyc)
            head = (f"── c{cy.get('n')}.{cy.get('k')} · turn {cy.get('turn')}/{cy.get('turns')}" if cy else "── call")
            if kw.get("think") is False and cy:
                head += " · wrap-up"
            logw("")
            logw(head + f" · {when(utc_now())} ──", "DbxaTurn")
            st = {"buf": "", "mode": "say", "last": time.time()}

            def flush():
                if st["buf"]:
                    emit({"t": "w", "b": "log", "text": st["buf"], "raw": True,
                          "hl": "DbxaThink" if st["mode"] == "think" else None})
                    st["buf"], st["last"] = "", time.time()

            def delta(kind, text):
                if text:
                    if kind != st["mode"]:
                        if st["mode"] == "think":
                            st["buf"] += "\n"
                        flush()
                        st["mode"] = kind
                        if kind == "think":
                            st["buf"] = "💭 "
                    st["buf"] += text
                    if "\n" in st["buf"] or len(st["buf"]) > 160 or time.time() - st["last"] > 0.1:
                        flush()
                if on_delta:
                    on_delta(kind, text)

            try:
                return chat_fn(messages, stop=stop, on_delta=delta, **kw)
            finally:
                if st["mode"] == "think":
                    st["buf"] += "\n"
                flush()
                if stop():
                    emit({"t": "w", "b": "log", "text": " ✖ cancelled", "raw": True})
                emit({"t": "w", "b": "log", "text": "", "eos": True})

        return call

    def json_call(self, system: str, user: str) -> Optional[dict]:
        if not self.llm.ready():
            return None
        raw = self.raw_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                            think=False, max_tokens=600, temperature=0.1)
        return parse_json(raw)

    # ----- for the network interface
    def llm_ready(self) -> bool:
        return self.llm.ready()

    def conn_names(self) -> str:
        return ", ".join(f"{k} ({(self.agent.cstate.get(k) or {}).get('engine') or db.engine_of(v)})"
                         for k, v in self.conns.items()) or "none configured yet"

    def describe_busy(self) -> str:
        cy = dict(self.agent.cyc)
        if cy:
            return (f"working on c{cy.get('n')} \"{clip(cy.get('title'), 60)}\": request {cy.get('k')}, turn "
                    f"{cy.get('turn')}/{cy.get('turns')} ({cy.get('act') or 'thinking'})")
        if self.agent.pending:
            return f"waiting for the user ({self.agent.pending['kind']})"
        return "idle"

    def has_net_work(self) -> bool:
        return bool(self.agent.busy)

    def dash_brief(self) -> str:
        mem = self.mem
        cur = mem.current
        bits = [f"connections: {self.conn_names()}"]
        if cur and mem.exists(cur):
            c = mem.card(cur)
            last = next((r for r in reversed(c.get("requests") or []) if r.get("answer")), {})
            bits.append(f"context c{cur} \"{clip(c.get('title'), 70)}\" ({c.get('status')})")
            if last:
                bits.append(f"last answer: {clip(line1(last.get('answer')), 240)}")
            if c.get("next"):
                bits.append(f"next: {clip(c['next'], 160)}")
        return " · ".join(bits)

    def net_table(self) -> str:
        rows = [f"c{c['n']} {c.get('status')} \"{clip(c.get('title'), 60)}\"" for c in self.mem.cards()[-6:]]
        return "Contexts: " + ("; ".join(rows) if rows else "none")

    def net_steer(self, text: str, who: str) -> str:
        cur = self.mem.current
        if not (cur and self.mem.exists(cur)):
            return "no context yet"
        s = f"[from @{who}] {text}"
        if self.agent.busy:
            self.agent.steer.append(s)
            self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (read at the next turn)", "DbxaMove", c=cur)
            return f"passed to c{cur}; read at the next turn"
        self.mem.steer(cur, s, "net")
        self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (kept for the next request: ===c)", "DbxaMove", c=cur)
        return f"kept on c{cur} for its next request (the user starts it)"

    # ----- state
    def viewed(self) -> Optional[int]:
        v = self.view if self.view and self.mem.exists(self.view) else self.mem.current
        return v if v and self.mem.exists(v) else None

    def conn_states(self) -> List[dict]:
        out = []
        for name, cfg in self.conns.items():
            st = self.agent.cstate.get(name) or {}
            try:
                eng = st.get("engine") or db.engine_of(cfg)
            except Exception:  # noqa: BLE001
                eng = "?"
            out.append({"name": name, "engine": eng, "status": st.get("status") or "?",
                        "version": st.get("version") or "", "error": st.get("error") or "", "via": st.get("via") or ""})
        return out

    def emit_state(self):
        a, llm, mem = self.agent, self.llm, self.mem
        p = a.pending
        st = {"t": "state", "busy": bool(a.busy), "dbusy": bool(a.dbusy), "cyc": dict(a.cyc) or None,
              "pending": {"kind": p["kind"], "text": p["text"], "c": p.get("c")} if p and not p["event"].is_set()
              else None, "awaiting": self.awaiting, "auto_yes": bool(a.auto_yes), "think": bool(llm.think),
              "current": mem.current, "view": self.viewed(), "jobs": len(a.jobs), "conns": self.conn_states(),
              "llm": {"port": llm.port, "model": llm.model or "", "up": bool(llm.up), "ctx": llm.n_ctx},
              "graph": mem.graph.state(), "space": mem.space, "turns": self.args.turns, "net": self.iface.summary(),
              "exports": len(a.exports), "ops": self.ops_state()}
        js = json.dumps(st, sort_keys=True, ensure_ascii=False, default=str)
        if js != self.sent.get("state"):
            self.sent["state"] = js
            emit(st)

    # ----- SCHEMA
    def on_schema(self, conn: str):
        self.schema_v += 1
        self.dirty.set()

    def schema_msg(self, n: Optional[int]) -> dict:
        mem = self.mem
        m = mem.graph.m
        c = mem.card(n) if n else {}
        pinned = {p.get("id") for p in c.get("pinned") or []}
        touched = set()
        if n:
            for (t, b), _ in m.out.get(mem.cg(n), {}).items():
                if t == "TOUCHED":
                    touched.add(b)
        facts: Dict[str, int] = collections.Counter()
        for g, p in m.nodes.items():
            if p.get("_k") == "fact" and not p.get("resolved"):
                for (t, b), _ in m.out.get(g, {}).items():
                    if t == "ABOUT":
                        facts[b] += 1
        folds = mem.state.get("folds") or {}
        d = Doc()
        if not self.conns:
            d.add((" no connections — ===a <name> <url> adds one (or edit ", "DbxaDim"),
                  (conn_path(mem.home), "DbxaFile"), (")", "DbxaDim"))

        def walk(node: dict, depth: int, kids: dict, by: dict, conn: str):
            sid = node["id"]
            ks = kids.get(sid) or []
            kind = node["kind"]
            is_open = bool(folds.get(sid, kind in OPEN_KINDS)) and bool(ks)
            marker = ("▾ " if is_open else "▸ ") if ks else "  "
            og = mem.obj_gid(sid) if kind != "conn" else mem.conn_gid(conn)
            pin = sid in pinned
            mark = ("● ", "DbxaPin") if pin else (("◦ ", "DbxaTouched") if og in touched else ("  ", None))
            icon = ICON.get(kind, "·")
            parts = [("  " * depth, None), (marker, "DbxaFold"), mark,
                     ((icon + " ") if icon else "", KIND_HL.get(kind, "DbxaSCol")),
                     (node["name"], ("DbxaPinned" if pin else KIND_HL.get(kind, None)))]
            if kind == "conn":
                st = self.agent.cstate.get(conn) or {}
                status = st.get("status") or "?"
                parts.append((f"  {node.get('detail') or st.get('engine') or ''}", "DbxaDim"))
                if status not in ("up",):
                    parts.append((f"  {status.upper()}", "DbxaErr" if status == "down" else "DbxaWarn"))
                    if st.get("error"):
                        parts.append((f" {clip(st['error'], 80)}", "DbxaDim"))
            elif node.get("detail"):
                parts.append((f"  {clip(node['detail'], 70)}", "DbxaDim"))
            if facts.get(og):
                parts.append((f"  ✎{facts[og]}", "DbxaInsight"))
            d.add(*parts, row={"id": sid, "conn": conn, "kind": kind, "kids": bool(ks), "open": is_open, "pinned": pin,
                               "d": depth})
            if is_open:
                for k in ks[:SCHEMA_KIDS]:
                    if k in by:
                        walk(by[k], depth + 1, kids, by, conn)
                if len(ks) > SCHEMA_KIDS:
                    d.add(("  " * (depth + 1) + f"    … {len(ks) - SCHEMA_KIDS} more (ask dbxa: schema)", "DbxaDim"))

        for name in self.conns:
            s = mem.load_schema(name)
            by, kids = s.get("by_id") or {}, s.get("kids") or {}
            roots = [x for x in s.get("nodes") or [] if x["kind"] == "conn"]
            if roots:
                walk(roots[0], 0, kids, by, name)
            else:
                walk({"id": name, "kind": "conn", "name": name, "detail": "", "path": name}, 0, {}, {}, name)
            if s.get("ts"):
                d.add(("    snapshot " + when(s["ts"]) + f" · {len(s.get('nodes') or [])} items", "DbxaWhen"))
        return d.msg("schema", c=n)

    # ----- CONTEXT
    def card_msg(self, n: Optional[int]) -> dict:
        mem = self.mem
        d = Doc()
        c = mem.card(n) if n else {}
        if not c:
            d.add((" no context yet — type a request in DBXA (i): it becomes the first context's goal", "DbxaDim"))
            d.add((" or click objects in SCHEMA first: they are pinned to the context you start", "DbxaDim"))
            return d.msg("card", c=None, title="", status="")
        d.add((f"c{n} ", "DbxaCtxN"), (c.get("title") or "", "DbxaName"))
        meta = [f"created {when(c.get('created'))}"]
        if c.get("updated"):
            meta.append(f"updated {when(c.get('updated'))}")
        meta.append(f"{int(c.get('archived') or 0) + len(c.get('requests') or [])} requests"
                    + (f" ({c['archived']} archived)" if c.get("archived") else "")
                    + f" · {len(c.get('results') or [])} results")
        d.add((" · ".join(meta), "DbxaDim"))
        if c.get("conn"):
            st = self.agent.cstate.get(c["conn"]) or {}
            d.add(("connection ", "DbxaLabel"), (c["conn"], "DbxaConnName"),
                  (f"  {st.get('engine') or ''} {st.get('version') or ''}".rstrip(), "DbxaDim"),
                  (f"  {str(st.get('status')).upper()}" if st.get("status") not in (None, "up") else "",
                   "DbxaErr" if st.get("status") == "down" else "DbxaWarn"),
                  (f"  · {c['conn_why']}" if c.get("conn_why") else "", "DbxaDim"))
        if c.get("tail") and mem.exists(c["tail"]):
            tc = mem.card(c["tail"])
            d.add(("tail ", "DbxaLabel"), (f"c{c['tail']} ", "DbxaCtxN"), clip(tc.get("title"), 100),
                  row={"n": c["tail"]})
        inc = mem.incident(c["incident"]) if c.get("incident") else None
        if inc:
            d.sec("INCIDENT", f"i{inc['id']} · sev{inc.get('sev')} · {inc.get('status')}")
            d.add(("  ⚠ " if inc.get("status") != "resolved" else "  ✔ ", INC_HL.get(inc.get("status"), "DbxaDim")),
                  (clip(inc.get("title"), 100), SEV_HL.get(inc.get("sev"))),
                  (f"  {inc.get('target')}", "DbxaConnName"), row={"i": inc["id"]})
            for e in (inc.get("timeline") or [])[-8:]:
                d.para(e.get("text"), "DbxaDim" if e.get("kind") != "status" else "DbxaMove",
                       first=f"    {str(e.get('ts'))[11:19]} {e.get('kind')}: ", limit=2)
            for k in ("cause", "fix", "lesson"):
                if inc.get(k):
                    d.para(inc[k], "DbxaMove" if k == "lesson" else "DbxaSay", first=f"  {k}: ", limit=3)
        d.sec("GOAL")
        d.para(c.get("goal"), "DbxaSay", first="  ", indent="  ", limit=10)
        if c.get("next"):
            d.sec("NEXT")
            d.para(c["next"], "DbxaMove", first="  ➜ ", limit=5)
        pins = c.get("pinned") or []
        if pins:
            d.sec("PINNED", f"{len(pins)} · <CR> unpins")
            for p in pins:
                node = (mem.load_schema(p.get("conn")).get("by_id") or {}).get(p.get("id")) or {}
                d.add(("  ● ", "DbxaPin"), (f"{ICON.get(p.get('kind'), '·') or '·'} ", KIND_HL.get(p.get("kind"))),
                      (p.get("path") or p.get("id"), "DbxaPinned"), (f"  {p.get('conn')}", "DbxaConnName"),
                      (f"  {clip(node.get('detail'), 60)}" if node else "  (gone from the schema)", "DbxaDim"),
                      row={"id": p.get("id"), "pin": True})
        objs = list(mem.objects_of(n).keys())
        facts = mem.facts_about(objs, 10)
        own = [dict(mem.graph.get(g), gid=g) for g in (c.get("facts") or [])[-10:] if mem.graph.get(g)]
        allf, seen = [], set()
        for f in own[::-1] + facts:
            if f["gid"] not in seen:
                seen.add(f["gid"])
                allf.append(f)
        if allf:
            d.sec("FACTS", f"{len(allf)} · what is known about this context's objects")
            for f in allf[:14]:
                kind = f.get("kind") or "fact"
                res = bool(f.get("resolved"))
                d.para(f.get("text"), "DbxaDim" if res else FACT_HL.get(kind, None),
                       first=f"  {'✔' if res else '✎'} {kind}{' (resolved)' if res else ''}: ", limit=3,
                       first_hl="DbxaDim" if res else "DbxaInsight")
        ms = c.get("measures") or []
        if ms:
            d.sec("BENCH", f"{len(ms)} measures · p50")
            top = max(float(x.get("p50") or 0) for x in ms) or 1.0
            for x in ms[-10:]:
                p50 = float(x.get("p50") or 0)
                d.add(("  ", None), (f"{clip(x.get('label') or '—', 8):<8} ", "DbxaLabel"),
                      (f"{rd.fmt_ms(p50):>9} ", "DbxaHeat5"), (rd.bar(p50 / top, 16) or "▏", "DbxaBar"),
                      (f"  p95 {rd.fmt_ms(x.get('p95'))}", "DbxaDim"), (f"  r{x.get('r')}", "DbxaRid"),
                      (f"  {clip(line1(x.get('fp')), 60)}", "DbxaQuery"), row={"r": x.get("r")})
        exps = c.get("exports") or []
        running = [(rid, j) for rid, j in list(self.agent.exports.items()) if j.get("n") == n]
        if exps or running:
            d.sec("EXPORTS", f"{len(exps)} files" + (f" · {len(running)} being written" if running else ""))
            for rid, j in running:
                d.add(("  ⇩ ", "DbxaExport"), (f"r{rid} ", "DbxaRid"), ("writing… ", "DbxaExport"),
                      (rd.home_path(j.get("path")), "DbxaFile"), row={"r": rid})
            for x in exps[::-1][:12]:
                there = os.path.exists(str(x.get("path") or ""))
                d.add(("  ⇩ ", "DbxaExport"), (f"r{x.get('r')} ", "DbxaRid"),
                      (f"{rd.fmt_num(x.get('rows'))} {rd.export_unit(x.get('format'))} · {x.get('format')} · "
                       f"{rd.human_bytes(x.get('bytes'))} ",
                       "DbxaMeta"), (rd.home_path(x.get("path")), "DbxaFile" if there else "DbxaDim"),
                      ("" if there else "  (gone)", "DbxaWarn"),
                      ("" if x.get("complete") else f"  ⚠ {x.get('note') or 'partial'}", "DbxaWarn"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
                d.add(("      ", None), (clip(line1(x.get("q")), 110), "DbxaQuery"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
        bks = c.get("backups") or []
        if bks:
            d.sec("BACKUPS", f"{len(bks)}")
            for b in bks[::-1][:8]:
                there = os.path.isfile(str(b.get("path") or ""))
                d.add(("  ⛃ ", "DbxaOk" if b.get("ok") else "DbxaErr"), (f"b{b.get('b')} ", "DbxaRid"),
                      (f"{b.get('conn')} ", "DbxaConnName"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else f"FAILED {clip(b.get('error'), 80)} ",
                       "DbxaMeta" if b.get("ok") else "DbxaErr"),
                      ("✔ checked " if b.get("verified") else "✘ check failed " if b.get("verified") is False else "",
                       "DbxaDim" if b.get("verified") is not False else "DbxaWarn"),
                      (rd.home_path(b.get("path")) if b.get("path") else "", "DbxaFile" if there else "DbxaDim"),
                      row={"file": b.get("path")} if there else None)
        tools = c.get("tools") or []
        if tools:
            d.sec("TOOLS")
            for t in tools:
                spec = mem.tool(t.get("name")) or {}
                d.add(("  ⚒ ", "DbxaAct"), (t.get("name") or "", "DbxaName"),
                      (f"({', '.join(spec.get('params') or [])}) v{spec.get('version')}", "DbxaDim"),
                      (f"  {'made here' if t.get('made') else 'used'} · {clip(spec.get('description'), 80)}",
                       "DbxaDim"))
        mags = {int(k): e for k, e in (c.get("magnets") or {}).items() if mem.exists(int(k))}
        live = sorted((k for k, e in mags.items() if e.get("state") == "magnet"), key=lambda k: -float(mags[k]["s"]))
        near = sorted((k for k, e in mags.items() if e.get("state") != "magnet"), key=lambda k: -float(mags[k]["s"]))
        if mags:
            d.sec("MAGNETS", f"{len(live)} pinned · {len(near)} pulling · <CR> shows · m pins / lets go")
            top = max([self.agent.mag_promote()] + [float(e.get("s") or 0) for e in mags.values()])
            for k in live:
                e = mags[k]
                d.add(("  🧲 ", "DbxaMagnet"), (f"c{k} ", "DbxaCtxN"), (clip(mem.card(k).get("title"), 60), "DbxaName"),
                      (f"  {float(e.get('s') or 0):.1f} ", "DbxaMagnet"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                          "DbxaMagnet"),
                      (f"  read {when(e.get('pulled'))[5:]}" if e.get("pulled") else "  not read yet", "DbxaWhen"),
                      row={"n": k, "mag": "magnet"})
                if e.get("why"):
                    d.add(("     ", None), (clip(e["why"], 110), "DbxaDim"), row={"n": k, "mag": "magnet"})
                for x in e.get("extract") or []:
                    d.para(x, "DbxaSay", first="     · ", indent="       ", limit=3, first_hl="DbxaMagnet",
                           row={"n": k, "mag": "magnet"})
            for k in near[:5]:
                e = mags[k]
                cool = " · cooled off" if e.get("cool") else ""
                d.add(("  ◌ ", "DbxaDim"), (f"c{k} ", "DbxaCtxN"), (clip(mem.card(k).get("title"), 60), None),
                      (f"  {float(e.get('s') or 0):.1f} ", "DbxaDim"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                       "DbxaDim"),
                      (f"  {clip(e.get('why'), 60)}{cool}", "DbxaDim"), row={"n": k, "mag": "near"})
        nb = [x for x in mem.neighbours(n, 6 + len(live)) if x["n"] not in live][:6]
        if nb:
            d.sec("NEIGHBOURS", "contexts around this one and what they found")
            for x in nb:
                d.add(("  ⇄ ", "DbxaMove"), (f"c{x['n']} ", "DbxaCtxN"), (clip(x.get("title"), 70), None),
                      (f"  {', '.join(x.get('why') or [])}", "DbxaDim"), row={"n": x["n"]})
                if x.get("shared"):
                    d.add(("     shares ", "DbxaDim"), (", ".join(x["shared"]), "DbxaSTable"), row={"n": x["n"]})
                if x.get("answer"):
                    d.para(line1(x["answer"], 300), None, first="     → ", indent="       ", limit=2,
                           row={"n": x["n"]})
                for f in x.get("facts") or []:
                    d.para(line1(f, 200), "DbxaInsight", first="     ✎ ", limit=1, first_hl="DbxaInsight",
                           row={"n": x["n"]})
                for e in x.get("exports") or []:
                    d.add(("     ⇩ ", "DbxaExport"), (f"r{e.get('r')} {rd.fmt_num(e.get('rows'))} {rd.export_unit(e.get('format'))} ", "DbxaMeta"),
                          (rd.home_path(e.get("path")), "DbxaFile"), row={"file": e.get("path"), "n": x["n"]})
                if x.get("measure"):
                    mm = x["measure"]
                    d.add(("     ⏱ ", "DbxaDim"), (f"{mm.get('label') or 'bench'} p50 {rd.fmt_ms(mm.get('p50'))}",
                                                   "DbxaHeat5"), (f"  {clip(line1(mm.get('fp')), 60)}", "DbxaQuery"),
                          row={"n": x["n"]})
        links = [ln for ln in c.get("links") or [] if not (mem.n_of(ln.get("gid")) and
                                                          any(x["n"] == mem.n_of(ln.get("gid")) for x in nb))]
        if links:
            d.sec("RECALLED", "when the context opened")
            for ln in links[:6]:
                k = mem.n_of(ln.get("gid"))
                d.add(("  ⤳ ", "DbxaMove"), clip(ln.get("line"), 200), (f"  {ln.get('why') or ''}", "DbxaDim"),
                      row={"n": k} if k else None)
        reqs = c.get("requests") or []
        if c.get("digest"):
            d.sec("DIGEST", f"{c.get('archived')} older requests archived (===hi searches them)")
            d.para(c["digest"], "DbxaDim", first="  ", indent="  ", limit=10)
        if reqs:
            d.sec("REQUESTS", str(len(reqs)))
            for r in reqs[-6:]:
                d.para(r.get("text"), "DbxaUser", first=f"  » {when(r.get('ts'))[5:]} ", limit=2)
                if r.get("answer"):
                    d.para(r.get("answer"), "DbxaSay" if r.get("end") == "done" else "DbxaWarn", first="    ◆ ",
                           indent="      ", limit=4, first_hl="DbxaDone")
                if r.get("results"):
                    d.add(("      results ", "DbxaDim"), (" ".join(f"r{x}" for x in r["results"][-12:]), "DbxaRid"),
                          row={"r": r["results"][-1]})
        return d.msg("card", c=n, title=c.get("title") or "", status=c.get("status") or "", conn=c.get("conn") or "",
                     magnets=len(live))

    # ----- OPS: the machine
    def ops_state(self) -> dict:
        o = self.ops
        snap = o.snap
        cs = snap.get("containers") or {}
        watched = snap.get("watched") or []
        links = snap.get("links") or {}
        down = [k for k, v in (snap.get("pings") or {}).items() if not v.get("ok")]   # connections that do not answer
        down += [x for x in watched if x in cs and not cs[x]["running"] and x not in links.values() and
                 (cs[x].get("exit_code") not in (0, None) or cs[x].get("oom"))]     # crashed, not ours
        return {"up": bool(o.cli.ok), "engine": o.cli.name, "version": o.cli.version,
                "containers": len(watched),
                "down": len(down), "incidents": len(self.mem.incidents(("open", "investigating"))),
                "monitor": o.interval() if o.thread is not None else 0, "magnets": bool(self.agent.magnets_on),
                "ts": snap.get("ts")}

    def ops_msg(self) -> dict:
        o, mem = self.ops, self.mem
        snap = o.snap
        d = Doc()
        dk = snap.get("cli") or {"ok": o.cli.ok, "version": o.cli.version, "error": o.cli.error}
        d.add((f"{o.cli.name} ", "DbxaLabel"), (o.cli.desc().split(" ", 1)[-1] if dk.get("ok") else
                                                   f"not available: {dk.get('error') or o.cli.error or '?'}",
                                                   "DbxaDim" if dk.get("ok") else "DbxaWarn"),
              (f"  · monitor every {o.interval():.0f} s" if o.thread is not None else "  · monitor off (===mon on)",
               "DbxaDim"), (f"  · seen {when(snap.get('ts'))}" if snap.get("ts") else "", "DbxaWhen"))
        cs = snap.get("containers") or {}
        links = snap.get("links") or {}
        by_ct = {v: k for k, v in links.items()}
        watched = [x for x in snap.get("watched") or [] if x in cs]
        d.sec("CONTAINERS", f"{len(watched)} · <CR> pins · L logs · K inspect · B backup")
        nw = min(32, max([18] + [len(x) for x in watched]))
        if not watched:
            d.add(("  no database containers seen", "DbxaDim"))
        for name in watched:
            c = cs[name]
            st = (snap.get("stats") or {}).get(name) or {}
            conn = by_ct.get(name, "")
            pg = (snap.get("pings") or {}).get(conn) or {}
            up = c["running"] and c.get("health") != "unhealthy"
            cpu = o.series.get((name, "cpu")) or []
            d.add((" ● " if up else " ✘ ", "DbxaUp" if up else "DbxaDown"), (f"{name:<{nw}} ", "DbxaName"),
                  (f"{clip(c['image'], 28):<28} ", "DbxaDim"),
                  (f"{ops.state_text(c):<28} ", "DbxaUp" if up else "DbxaDown"),
                  (f"cpu {st['cpu']:5.1f}% " if st.get("cpu") is not None else "", "DbxaMeta"),
                  (f"mem {rd.human_bytes(st.get('mem')):>8} " if st.get("mem") else "", "DbxaMeta"),
                  (ops.spark(cpu) + " " if cpu and c["running"] else "", "DbxaBar"),
                  (f"⇄ {conn} " if conn else "", "DbxaConnName"),
                  ((f"{rd.fmt_ms(pg.get('ms'))}" if pg.get("ok") else "DOWN") if conn and pg else "",
                   "DbxaDim" if pg.get("ok") else "DbxaDown"),
                  row={"ct": name, "conn": conn})
            if c.get("ports"):
                d.add(("     ", None), (ops.ports_text(c), "DbxaDim"),
                      ("  " + ", ".join(ops.vol_name(m) for m in c["mounts"][:2]) if c["mounts"] else "",
                       "DbxaDim"), row={"ct": name, "conn": conn})
        loose = [k for k in (snap.get("pings") or {}) if k not in links]
        for k in loose:
            pg = snap["pings"][k]
            d.add((" ● " if pg.get("ok") else " ✘ ", "DbxaUp" if pg.get("ok") else "DbxaDown"),
                  (f"{k:<{nw}} ", "DbxaConnName"), ("(no container) ", "DbxaDim"),
                  (rd.fmt_ms(pg.get("ms")) if pg.get("ok") else f"DOWN {clip(pg.get('error'), 60)}",
                   "DbxaDim" if pg.get("ok") else "DbxaDown"), row={"conn": k})
        incs = mem.incidents()
        live = [x for x in incs if x.get("status") != "resolved"]
        if incs:
            d.sec("INCIDENTS", f"{len(live)} not resolved · <CR> its context")
            for x in (live + [y for y in incs if y.get("status") == "resolved"][-5:])[::-1][:14]:
                d.add(("  ⚠ " if x.get("status") != "resolved" else "  ✔ ", INC_HL.get(x.get("status"), "DbxaDim")),
                      (f"i{x['id']} ", "DbxaRid"), (f"sev{x.get('sev')} ", SEV_HL.get(x.get("sev"), "DbxaDim")),
                      (f"{x.get('status'):<13} ", INC_HL.get(x.get("status"), "DbxaDim")),
                      (clip(x.get("title"), 70), None), (f"  {when(x.get('opened'))[5:]}", "DbxaWhen"),
                      (f"  c{x['context']}" if x.get("context") else "", "DbxaCtxN"),
                      row={"i": x["id"], "n": x.get("context")})
                if x.get("lesson"):
                    d.para(x["lesson"], "DbxaMove", first="      lesson: ", limit=2, row={"i": x["id"],
                                                                                         "n": x.get("context")})
        bks = mem.backups()
        if bks:
            d.sec("BACKUPS", f"{len(bks)} · <CR> opens the file")
            for b in bks[::-1][:8]:
                v = b.get("verify") or {}
                ok = b.get("ok") and v.get("ok") is not False
                there = b.get("ok") and not b.get("removed") and os.path.exists(str(b.get("path") or ""))
                d.add(("  ⛃ ", "DbxaOk" if ok else "DbxaErr"), (f"b{b['id']} ", "DbxaRid"),
                      (f"{b.get('conn')} ", "DbxaConnName"), (f"{when(b.get('ts'))[5:]} ", "DbxaWhen"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else "FAILED ", "DbxaMeta" if b.get("ok")
                       else "DbxaErr"),
                      (("✔ " if v.get("ok") else "✘ " if v.get("ok") is False else "") + clip(v.get("detail") or
                                                                                           b.get("error"), 60),
                       "DbxaDim" if ok else "DbxaWarn"),
                      ("  (removed)" if b.get("removed") else "", "DbxaDim"),
                      row={"b": b["id"], "file": b.get("path")} if there and os.path.isfile(str(b.get("path")))
                      else {"b": b["id"]})
        au = [r for r in mem.audit_tail("", 200) if r.get("level") != "read" or not r.get("ok")][-8:]
        if au:
            d.sec("AUDIT", "the latest writes and failures (===au)")
            for r in au[::-1]:
                d.add(("  ", None), (str(r.get("ts"))[11:19] + " ", "DbxaWhen"), (f"{r.get('who')} ", "DbxaLabel"),
                      (f"{r.get('op')} ", "DbxaAct"), (f"{r.get('target') or ''} ", "DbxaConnName"),
                      ("ok " if r.get("ok") else "FAILED ", "DbxaOk" if r.get("ok") else "DbxaErr"),
                      (f"[{r.get('approval')}] " if r.get("approval") and r.get("approval") != "read" else "",
                       "DbxaDim"), (clip(line1(r.get("text")), 90), "DbxaQuery"), row={"n": r.get("c")}
                      if r.get("c") else None)
        st = self.ops_state()
        return d.msg("ops", incidents=st["incidents"], down=st["down"])

    # ----- CONTEXTS
    def ctxs_msg(self) -> dict:
        mem = self.mem
        cards = mem.cards()
        cur = mem.current
        by = {int(c["n"]): c for c in cards}
        kids: Dict[int, List[int]] = collections.defaultdict(list)
        roots = []
        for c in cards:
            t = c.get("tail")
            if t and int(t) in by:
                kids[int(t)].append(int(c["n"]))
            else:
                roots.append(int(c["n"]))
        d = Doc()
        if not cards:
            d.add((" no contexts yet", "DbxaDim"))
        pull = {int(k): e for k, e in ((by.get(cur) or {}).get("magnets") or {}).items()
                if e.get("state") == "magnet"} if cur else {}

        def walk(n: int, depth: int):
            c = by[n]
            st = str(c.get("status") or "?")
            chips = [[st.upper(), f"{len(c.get('results') or [])} r", EDGE.get(st, "Old")]]
            if c.get("conn"):
                chips.append(["DB", str(c["conn"]), "Old"])
            if n in pull:
                chips.insert(0, ["🧲", f"{float(pull[n].get('s') or 0):.1f}", "Mag"])
            d.add(("▶ " if n == cur else "  ", "DbxaCur"), ("  " * depth + ("└ " if depth else ""), "DbxaRule"),
                  (f"c{n:<3} ", "DbxaCtxN"), (clip(c.get("title"), 90), "DbxaName" if n == cur else None),
                  (f"  {when(c.get('updated') or c.get('created'))[5:]}", "DbxaWhen"), row={"n": n, "chips": chips})
            for k in sorted(kids.get(n, []), reverse=True):
                walk(k, depth + 1)

        for r in sorted(roots, reverse=True):
            walk(r, 0)
        return d.msg("ctxs", cur=cur, total=len(cards))

    def render(self, force: bool = False):
        mem = self.mem
        base = os.path.join(mem.home, "contexts")
        sig = []
        try:
            for name in sorted(os.listdir(base)):
                p = os.path.join(base, name, "card.yaml")
                if os.path.isfile(p):
                    sig.append((name, os.path.getmtime(p)))
        except OSError:
            pass
        view = self.viewed()
        key = json.dumps([sig, mem.current, view, mem.graph.version, self.schema_v, self.ops_v,
                          [(k, (v or {}).get("status")) for k, v in self.agent.cstate.items()]], default=str)
        if not force and key == self.sent.get("render"):
            return
        self.sent["render"] = key
        for msg in (self.ctxs_msg(), self.card_msg(view), self.schema_msg(view), self.ops_msg()):
            js = json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str)
            if force or js != self.sent.get(msg["t"]):
                self.sent[msg["t"]] = js
                emit(msg)

    def ticker(self):
        last_cur = self.mem.current
        while self.running:
            self.dirty.wait(0.25)
            self.dirty.clear()
            try:
                cur = self.mem.current
                if cur != last_cur:
                    last_cur, self.view = cur, None
                if not self.llm.up and not self.agent.busy and time.time() - self.probe_t > 15:
                    self.probe_t = time.time()
                    self.llm.ready()
                self.emit_state()
                self.render()
            except Exception as e:  # noqa: BLE001
                logw(f"dbxa: render error: {type(e).__name__}: {e}", "ErrorMsg")
                time.sleep(1)

    # ----- input
    def shell(self):
        while self.running:
            try:
                text, c = self.inputs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.on_input(text, c)
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {e}", "DbxaErr", c=None)
            finally:
                self.tl.__dict__.pop("c", None)
            self.dirty.set()

    def ensure_context(self, text: str, c: Optional[int]) -> int:
        """A context for the user's own query when there is none yet (no LLM run)."""
        if c and self.mem.exists(c):
            return c
        cur = self.mem.current
        if cur and self.mem.exists(cur):
            return cur
        conn = next(iter(self.conns)) if len(self.conns) == 1 else ""
        n = self.mem.new_context(text, None, conn)["n"]
        self.say(f" ◆ context c{n}: {clip(text, 80)} · {when(utc_now())} ", "DbxaObj", c=n)
        return n

    def on_input(self, text: str, c: Optional[int] = None):
        t = text.strip()
        if not t:
            return
        a, mem = self.agent, self.mem
        cur = mem.current
        c = int(c) if isinstance(c, (int, float)) and mem.exists(int(c)) else None
        here = c or cur
        other = c is not None and c != cur
        head, _, rest = t.partition(" ")
        rest = rest.strip()
        self.tl.c = None

        def echo(where):
            self.say(f"» {t}", "DbxaUser", c=where)

        # an answer to what dbxa asks
        if a.pending and not head.startswith("===") and not t.startswith("!"):
            echo(a.pending.get("c") or here)
            a.answer(t)
            return
        if t.lower() in ("exit", "quit", ":q"):
            echo(None)
            return self.say("(dbxaq or :DbxaQuit stops dbxa; q goes back to your tab)", "DbxaDim", c=None)
        if head in ("===h", "===?") or t == "?":
            echo(None)
            self.say(core.HELP, None, c=None)
            return self.say(TUI_HELP, "DbxaDim", c=None)
        if head in NET_CMDS:
            echo(None)
            return self.net_command(t)
        if head == "====":
            if not rest:
                echo(None)
                self.awaiting = True
                return self.say("◆ new context: type its goal — or ===x to stay on this one", "DbxaObj", c=None)
            self.awaiting = False
            return self.new_context(rest, here)
        if head == "===x":
            echo(here)
            self.awaiting = False
            if a.busy or a.jobs:
                a.stop()
                return self.say("✖ stops after this turn", "DbxaWarn", c=here)
            return self.say("(nothing running)", "DbxaDim", c=here)
        if self.awaiting and not head.startswith("==="):
            self.awaiting = False
            return self.new_context(t, here)
        if head == "===g":
            n = int(rest.lstrip("c")) if rest.lstrip("c").isdigit() else 0
            echo(None)
            if not n:
                return self.say("===g <n>: go to context n (===l lists them)", "DbxaWarn", c=None)
            self.view = None
            self.tl.c = n if mem.exists(n) else None
            a.goto(n)
            return
        if head == "===l":
            echo(None)
            for cc in mem.cards()[-30:]:
                self.say(f"  {'▶' if cc['n'] == cur else ' '} c{cc['n']:<3} {cc.get('status'):<8} "
                         f"{clip(cc.get('title'), 70)}" + (f"  ← c{cc['tail']}" if cc.get("tail") else "") +
                         f"  {when(cc.get('updated'))}", "DbxaDim", c=None)
            return
        if head == "===t":
            echo(None)
            tools = mem.tools()
            if not tools:
                return self.say("no tools yet: dbxa makes one (make_tool) when a job repeats", "DbxaDim", c=None)
            for tl in tools:
                self.say(f"  ⚒ {tl['name']}({', '.join(tl.get('params') or [])}) v{tl.get('version')} "
                         f"[{tl.get('engine') or 'any'}] {clip(tl.get('description'), 100)} · by {tl.get('by')}",
                         "DbxaAct", c=None)
                for i, s in enumerate(tl.get("steps") or [], 1):
                    self.say(f"      {i}. {clip(line1(s), 200)}", "DbxaQuery", c=None)
            return
        if head == "===r":
            echo(here)
            hits = mem.recall(rest or (mem.card(here).get("goal") if here else ""), here, k=10)
            if not hits:
                return self.say("nothing recalled", "DbxaDim", c=here)
            for h in hits:
                self.say(f"  ⤳ {clip(h['line'], 200)}  ({h['why']})", "DbxaMove", c=here)
            return
        if head == "===n":
            echo(None)
            if rest.isdigit():
                self.args.turns = max(1, min(40, int(rest)))
            return self.say(f"turns per request: {self.args.turns}", "DbxaDim", c=None)
        if head == "===k":
            echo(None)
            self.llm.think = not self.llm.think
            return self.say(f"thinking {'on' if self.llm.think else 'off'}", "DbxaDim", c=None)
        if head == "===y":
            echo(None)
            a.auto_yes = not a.auto_yes
            return self.say("writes: " + ("run without asking (destructive statements still ask)" if a.auto_yes
                                          else "ask first"), "DbxaWarn" if a.auto_yes else "DbxaDim", c=None)
        if head == "===m":
            echo(None)
            return self.say(f"graph: {mem.graph.sync()}", "DbxaDim", c=None)
        if head == "===a":
            echo(None)
            return self.add_conn(rest)
        if head == "===s":
            echo(None)
            names = [rest] if rest else list(self.conns)
            for nm in names:
                if nm not in self.conns:
                    self.say(f"no connection {nm}", "DbxaWarn", c=None)
                    continue
                threading.Thread(target=lambda x=nm: self.say("⛁ " + a.refresh_schema(x, True), "DbxaDim", c=None),
                                 daemon=True).start()
            return
        if head == "===u":
            echo(here)
            if not here:
                return self.say("no context yet", "DbxaWarn", c=None)
            if rest not in self.conns:
                return self.say(f"===u <conn>: one of {', '.join(self.conns) or '(none: ===a)'}", "DbxaWarn",
                                c=here)
            same = mem.card(here).get("conn") == rest
            a.set_conn(here, rest, "picked with ===u", by="you")   # it stays until a request names another one
            if same:
                self.say(f"c{here} works on {a.conn_line(rest)}", "DbxaMove", c=here)
            return
        if head == "===o":
            echo(here)
            if here and rest:
                mem.update(here, lambda cc: cc.__setitem__("title", clip(rest, 80)))
            return
        if head == "===fx":
            echo(here)
            k = a.stop_exports("stopped by the user", None if rest == "all" else here)
            return self.say(f"⇩ {k} export{'s' if k != 1 else ''} stop{'s' if k == 1 else ''}" if k else
                            "(no export running here; ===fx all: every context)", "DbxaWarn" if k else "DbxaDim",
                            c=here)
        if head == "===f" and (not rest or rest == "all"):
            echo(here)
            xs = mem.exports(None if rest == "all" or not here else here)
            run = [(rid, j) for rid, j in a.exports.items() if rest == "all" or j.get("n") == here]
            for rid, j in run:
                self.say(f"  ⇩ c{j['n']} r{rid} writing… → {rd.home_path(j['path'])}", "DbxaMove", c=here)
            for x in xs[-30:]:
                there = os.path.exists(str(x.get("path") or ""))
                self.say(f"  ⇩ c{x.get('c')} r{x.get('r')} · {rd.fmt_num(x.get('rows'))} "
                         f"{rd.export_unit(x.get('format'))} · {x.get('format')} · "
                         f"{rd.human_bytes(x.get('bytes'))} → {rd.home_path(x.get('path'))}"
                         + ("" if there else " (gone)") + ("" if x.get("complete") else f" ⚠ {x.get('note')}"),
                         "DbxaDim" if there else "DbxaWarn", c=here)
            if not xs and not run:
                self.say("no exports here yet: ===f [csv|jsonl] <query> writes a whole result to a file, ===f "
                         "[raw|csv|jsonl] @container <cmd> a container command's output; a big result goes to one by "
                         "itself" + ("" if rest == "all" else " · ===f all: every context"),
                         "DbxaDim", c=here)
            return
        if head in ("===ct", "===dk", "===lg", "===ps", "===bk", "===rs", "===pv", "===pf", "===mon", "===in", "===ir", "===au",
                    "===hi", "===mg"):
            return self.ops_command(t, head, rest, c, here)
        if head in ("===e", "===b", "===st", "===f") or t.startswith("!"):
            return self.direct(t, head, rest, c)
        if head == "===c":
            n = here
            if not n:
                return self.say("no context yet: type a request", "DbxaWarn", c=None)
            self.tl.c = n
            echo(n)
            cc = mem.card(n)
            text = rest or (f"continue: {cc['next']}" if cc.get("next") else "continue where you stopped")
            return self.switch(n, text) if other else a.ask(n, text)
        if head.startswith("==="):
            echo(None)
            return self.say(f"unknown command {head} (===h)", "DbxaWarn", c=None)
        # a plain line: the first goal, a request for context c, or steering while it works
        if not here:
            return self.new_context(t, None)
        if other:
            self.tl.c = c
            echo(c)
            return self.switch(c, t)
        self.tl.c = here
        if a.busy and (a.cyc or {}).get("n") == here:
            echo(here)
            a.steer.append(t)
            return self.say("   ↪ dbxa reads it at the next turn", "DbxaDim", c=here)
        return a.submit(here, t)   # it stays here: the worker echoes it, moves the magnets, works it

    def ops_command(self, t: str, head: str, rest: str, c: Optional[int], here: Optional[int]):
        """The machine, incidents, profiles, the audit, the archived history, routing."""
        a, mem, o = self.agent, self.mem, self.ops

        def target() -> int:
            n = self.ensure_context(t, c)
            self.tl.c = n
            self.say(f"» {t}", "DbxaUser", c=n)
            return n

        if head in ("===ct", "===dk"):   # ===dk: its old name
            if not rest:
                return self.say(f"===ct <{o.cli.name} args>: ps -a · inspect <name> · stats · logs --tail 50 <name> · "
                                "restart <name> … (writes run as you typed them; rm / kill / prune ask)"
                                + (" · podman: pod ps · healthcheck run <name> · generate systemd <name> · kube "
                                   "generate <name>" if o.cli.name == "podman" else ""), "DbxaWarn", c=None)
            return a.run_direct(target(), ops.ACTION, rest, "", {})
        if head == "===lg":
            parts = rest.split()
            ref = parts[0] if parts else (mem.card(here).get("conn") if here else "")
            if not ref:
                return self.say("===lg <container|conn> [tail] [grep words]", "DbxaWarn", c=None)
            tail = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
            grep = " ".join(parts[2:] if len(parts) > 1 and parts[1].isdigit() else parts[1:])
            return a.run_direct(target(), "logs", ref, "", {"tail": tail, "grep": grep})
        if head == "===ps":
            return a.run_direct(target(), "status", "", "", {})
        if head == "===pf":
            conn, ref = "", rest
            if ref.startswith("@"):
                conn, _, ref = ref[1:].partition(" ")
            if not ref.strip():
                return self.say("===pf [@conn] <object>: profile a table, collection, label or key pattern", "DbxaWarn",
                                c=None)
            return a.run_direct(target(), "profile", ref.strip(), conn, {})
        if head == "===bk":
            if not rest or rest in ("list", "all"):
                self.say(f"» {t}", "DbxaUser", c=None)
                bks = mem.backups()
                for b in bks[-25:]:
                    v = b.get("verify") or {}
                    self.say(f"  ⛃ b{b['id']} {b.get('conn')} {when(b.get('ts'))} · "
                             + (f"{rd.human_bytes(b.get('bytes'))} · {'✔' if v.get('ok') else '✘' if v.get('ok') is False else '·'}"
                                f" {clip(v.get('detail'), 60)} → {rd.home_path(b.get('path'))}" if b.get("ok") else
                                f"FAILED: {clip(b.get('error'), 120)}") + (" (removed)" if b.get("removed") else ""),
                             "DbxaDim" if b.get("ok") else "DbxaWarn", c=None)
                if not bks:
                    self.say("no backups yet: ===bk <conn> takes one (verified); connections.yaml backup: {every: 24h, "
                             "keep: 7} schedules them", "DbxaDim", c=None)
                return
            return a.run_direct(target(), "backup", rest.strip(), "", {})
        if head == "===rs":
            parts = rest.split()
            if not parts:
                return self.say("===rs <bN> [new|same]: new (default) restores beside the original; same over it",
                                "DbxaWarn", c=None)
            return a.run_direct(target(), "restore", parts[0], "", {"target": parts[1] if len(parts) > 1 else "new"})
        if head == "===pv":
            parts = rest.split()
            if len(parts) < 3 or not parts[2].isdigit():
                return self.say("===pv <engine> <name> <port> [version] [memory]: a database container on "
                                f"127.0.0.1:<port> ({', '.join(ops.PROVISION)})", "DbxaWarn", c=None)
            spec = {"engine": parts[0], "name": parts[1], "port": int(parts[2]),
                    "version": parts[3] if len(parts) > 3 else "", "memory": parts[4] if len(parts) > 4 else ""}
            return a.run_direct(target(), "provision", "", "", spec)
        if head == "===mon":
            self.say(f"» {t}", "DbxaUser", c=None)
            if rest in ("off", "0"):
                self.args.monitor = 0
            elif rest == "on" or not rest:
                self.args.monitor = self.args.monitor or 30
            elif re.match(r"^\d+(\.\d+)?$", rest):
                self.args.monitor = max(5.0, float(rest))
            o.start()
            o.wake.set()
            self.on_ops()
            return self.say(f"monitor: {'every %.0f s' % o.interval() if o.interval() > 0 else 'off'}"
                            + ("" if o.cli.check() else f" · {o.cli.name}: {o.cli.error}"), "DbxaDim", c=None)
        if head == "===in":
            self.say(f"» {t}", "DbxaUser", c=None)
            if rest.startswith("open"):
                text = rest[4:].strip()
                if not text:
                    return self.say("===in open <what is wrong>", "DbxaWarn", c=None)
                conn = (mem.card(here).get("conn") if here else "") or ""
                inc, _ = mem.open_incident(f"manual:{ops.sha(text)}", text, 2, "", "manual", conn, "")
                n = mem.new_context(f"INCIDENT i{inc['id']} (sev2): {text}\nFind the cause from the evidence, fix it "
                                    "(with approval), then resolve the incident with the cause, the fix and the lesson.",
                                    None, conn)["n"]
                mem.update(n, lambda cc: cc.update(title=clip(f"⚠ i{inc['id']} {text}", 80)))
                mem.link_incident(inc["id"], n)
                self.view = None
                self.say(f" ⚠ INCIDENT i{inc['id']} · sev2 · {text} · {when(utc_now())} ", "DbxaErr", c=n)
                self.say("   type here to investigate it (dbxa works it like any request)", "DbxaDim", c=n)
                return
            i = mem.incident_id(rest)
            if i:
                x = mem.incident(i)
                if not x:
                    return self.say(f"no incident i{i}", "DbxaWarn", c=None)
                if x.get("context") and mem.exists(x["context"]):
                    self.view = None
                    a.goto(int(x["context"]))
                return
            incs = mem.incidents()
            for x in incs[-20:]:
                self.say(f"  {'⚠' if x.get('status') != 'resolved' else '✔'} i{x['id']} sev{x.get('sev')} "
                         f"{x.get('status'):<13} {when(x.get('opened'))[:16]} {clip(x.get('title'), 80)}"
                         + (f" · c{x['context']}" if x.get("context") else "")
                         + (f" · lesson: {clip(x.get('lesson'), 100)}" if x.get("lesson") else ""),
                         INC_HL.get(x.get("status"), "DbxaDim"), c=None)
            if not incs:
                self.say("no incidents (the monitor opens them; ===in open <text> opens one yourself)", "DbxaDim",
                         c=None)
            return
        if head == "===ir":
            i_s, _, body = rest.partition(" ")
            i = mem.incident_id(i_s)
            parts = [x.strip() for x in body.split("|")]
            if not i or len(parts) < 3 or not parts[0] or not parts[2]:
                return self.say("===ir <i> <cause> | <fix> | <lesson>", "DbxaWarn", c=None)
            x = mem.incident(i)
            if not x:
                return self.say(f"no incident i{i}", "DbxaWarn", c=None)
            n = x.get("context") or here
            self.say(f"» {t}", "DbxaUser", c=n)
            mem.resolve_incident(i, parts[0], parts[1], parts[2], "you", n)
            mem.audit(who="you", op="incident", target=x.get("target") or "", text=f"i{i} resolved: {parts[0]}",
                      level="info", ok=True, c=n)
            self.on_ops()
            return self.say(f"   ✔ i{i} resolved; the lesson is kept: {clip(parts[2], 160)}", "DbxaOk", c=n)
        if head == "===au":
            self.say(f"» {t}", "DbxaUser", c=None)
            recs = mem.audit_tail(rest, 40)
            for r in recs:
                self.say("  " + core.ops_line(r), "DbxaDim" if r.get("ok") else "DbxaWarn", c=None)
            if not recs:
                self.say("no audit records" + (f" with {rest!r}" if rest else ""), "DbxaDim", c=None)
            return
        if head == "===hi":
            if not here:
                return self.say("no context yet", "DbxaWarn", c=None)
            self.say(f"» {t}", "DbxaUser", c=here)
            hits = mem.history_search(here, rest, 12)
            for h in hits:
                self.say(f"  ⤺ {clip(h, 300)}", "DbxaMove", c=here)
            if not hits:
                self.say("nothing in this context's history" + (f" matches {rest!r}" if rest else ""), "DbxaDim",
                         c=here)
            return
        if head == "===mg":
            n = c or here
            self.say(f"» {t}", "DbxaUser", c=n)
            if rest in ("on", "off"):
                a.magnets_on = rest == "on"
                return self.say("magnets " + ("on: the related contexts pull; a strong one is pinned and read" if
                                              a.magnets_on else "off: the context works alone"), "DbxaDim", c=n)
            if not n:
                return self.say("no context yet", "DbxaWarn", c=None)
            m = re.match(r"^([+-])\s*c?(\d+)$", rest)
            if m:
                out = a.set_magnet(n, int(m.group(2)), m.group(1) == "+")
                self.say("   " + out, "DbxaMove" if m.group(1) == "+" else "DbxaDim", c=n)
                if m.group(1) == "+" and not a.busy:
                    a.pull_now(n)
                return
            if rest:
                return self.say("===mg · ===mg + c3 · ===mg - c3 · ===mg on|off", "DbxaWarn", c=n)
            mags = {int(k): e for k, e in (mem.card(n).get("magnets") or {}).items() if mem.exists(int(k))}
            if not mags:
                return self.say(f"   c{n} has no magnets or neighbours pulling yet" + ("" if a.magnets_on else
                                                                                    " (magnets are off)"), "DbxaDim", c=n)
            for k, e in sorted(mags.items(), key=lambda kv: (kv[1].get("state") != "magnet", -float(kv[1].get("s") or 0))):
                on = e.get("state") == "magnet"
                self.say(f"   {'🧲' if on else '◌'} c{k} \"{clip(mem.card(k).get('title'), 60)}\" pull "
                         f"{float(e.get('s') or 0):.1f}" + (f" · read {when(e.get('pulled'))}" if e.get("pulled") else "")
                         + (f" · {clip(e.get('why'), 80)}" if e.get("why") else ""), "DbxaMove" if on else "DbxaDim",
                         c=n)
                for x in (e.get("extract") or []) if on else []:
                    self.say(f"      · {clip(x, 200)}", "DbxaSay", c=n)
            return

    def new_context(self, text: str, tail: Optional[int]):
        self.view = None
        self.agent.new_context(text, tail)

    def switch(self, n: int, text: str):
        a = self.agent
        if a.busy:
            run = (a.cyc or {}).get("n") or self.mem.current
            self.say(f"   ✖ c{run} stops after this turn: you continue c{n}", "DbxaWarn", c=run)
        if a.goto(n) and self.mem.current == n:
            a.ask(n, text)

    def direct(self, t: str, head: str, rest: str, c: Optional[int]):
        """The user's own query, explain, bench or stats: no LLM, a result in DATA."""
        a = self.agent
        conn = ""
        kind, extra = "query", {}
        if t.startswith("!"):
            q = t[1:].strip()
            m = re.match(r"^@([\w.-]+)\s+(.*)$", q, re.S)
            if m:
                conn, q = m.group(1), m.group(2)
        else:
            q = rest
            if head == "===f":
                kind = "export"
                mm = re.match(r"^(raw|csv|jsonl)\s+(.*)$", q, re.S | re.I)
                if mm:
                    extra["format"] = mm.group(1).lower()
                    q = mm.group(2)
            m = re.match(r"^@([\w.-]+)\s+(.*)$", q, re.S)
            if m:
                conn, q = m.group(1), m.group(2)
            if head == "===e":
                kind = "explain"
                if q.lower().startswith("analyze "):
                    extra["analyze"] = True
                    q = q[8:].strip()
            elif head == "===b":
                kind = "bench"
                mm = re.match(r"^(\d+)\s+(.*)$", q, re.S)
                if mm:
                    extra["n"] = max(1, min(int(mm.group(1)), 100))
                    q = mm.group(2)
            elif head == "===st":
                kind = "stats"
                topic, _, obj = q.partition(" ")
                q, extra["object"] = topic.strip().lower(), obj.strip()
        if not q:
            return self.say(f"{head} needs a query" if kind != "stats" else "===st <topic> [object]", "DbxaWarn",
                            c=None)
        if kind == "export" and conn not in self.conns and (conn in (ops.ACTION, "ct", ops.OLD, "podman") or
                                                             (not conn and extra.get("format") == "raw")):
            # ===f [raw|csv|jsonl] @container <cmd>: a container command's whole output (raw: as printed)
            n = self.ensure_context(t, c)
            self.tl.c = n
            self.say(f"» {t}", "DbxaUser", c=n)
            return a.run_direct(n, ops.ACTION, q, "", {"export": extra.get("format") or "auto"})
        if kind == "export" and extra.get("format") == "raw":
            return self.say("===f raw is for a container command's output (===f raw @container logs <name>); "
                            "a query's result: ===f csv|jsonl", "DbxaWarn", c=None)
        if conn and conn not in self.conns:
            return self.say(f"no connection {conn} ({', '.join(self.conns)})", "DbxaWarn", c=None)
        n = self.ensure_context(t, c)
        self.tl.c = n
        self.say(f"» {t}", "DbxaUser", c=n)
        a.run_direct(n, kind, q, conn, extra)

    def add_conn(self, rest: str):
        name, _, url = rest.partition(" ")
        url = url.strip()
        if name and not url:
            self.ops.refresh()
            ct = self.ops.container(name)
            cfg = ops.suggest_conn(ct) if ct else None
            if cfg:
                if name in self.conns:
                    return self.say(f"there is a connection {name} already", "DbxaWarn", c=None)
                return self.agent.add_conn(name, cfg)
        if not name or not url:
            return self.say("===a <name> <url>  e.g. ===a pg postgresql://me@127.0.0.1:5432/shop · "
                            "===a cache redis://127.0.0.1:6379/0 · ===a lite ~/data/app.db (passwords: ${VAR})",
                            "DbxaWarn", c=None)
        cfg = {"url": url}
        try:
            cfg["engine"] = db.engine_of(cfg)
        except Exception as e:  # noqa: BLE001
            return self.say(f"✘ {e}", "DbxaErr", c=None)
        if re.search(r"://[^/@]*:[^/@${}]+@", url):
            self.say("⚠ the url holds a password: it stays in connections.yaml (mode 600) only; ${VAR} keeps it "
                     "out of the file", "DbxaWarn", c=None)
        self.conns[name] = cfg
        self.agent.adapters.pop(name, None)
        save_conns(self.mem.home, self.conns)
        self.say(f"⛁ {name}: {cfg['engine']} {db.mask(url)} — reading its schema", "DbxaOk", c=None)
        threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(name, True), "DbxaDim", c=None),
                         daemon=True).start()

    def net_command(self, t: str):
        cmd, _, arg = t.partition(" ")
        arg = arg.strip()
        if cmd == "===nj":
            name, _, purpose = arg.partition(" ")
            self.iface.join(name or None, purpose.strip() or None)
        elif cmd == "===nl":
            self.iface.leave()
        elif cmd == "===ns" and arg:
            self.iface.say(arg)
        elif cmd == "===nw":
            self.say(self.iface.net.who() if self.iface.connected else "not connected", "DbxaDim", c=None)
        else:
            s = self.iface.summary()
            self.say(f"🌐 {'joined' if s['joined'] else 'not joined'} · "
                     f"{'connected' if s['connected'] else 'disconnected'} · {s['network'] or 'network'} {s['hub']} as "
                     f"@{s['name']} [{s['state']}]\n   ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · "
                     "===nw who", "DbxaDim", c=None)

    # ----- ops from the panes
    def on_op(self, msg: dict):
        op = msg.get("op")

        def num(k):
            v = msg.get(k)
            return int(v) if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()) else None

        n = num("c")
        mem = self.mem
        if op == "view":
            self.view = n
        elif op == "goto" and n:
            self.view = None
            self.inputs.put((f"===g {n}", None))
        elif op == "hist" and n:
            try:
                self.hist(n, bool(msg.get("all")))
            except Exception as e:  # noqa: BLE001
                emit({"t": "hist", "c": n, "lines": [f"(history: {type(e).__name__}: {e})"], "hls": [], "upto": 0})
            return
        elif op == "data" and n:
            try:
                self.data(n)
            except Exception as e:  # noqa: BLE001
                emit({"t": "data", "c": n, "lines": [f"(results: {type(e).__name__}: {e})"], "hls": [], "marks": [],
                      "upto": 0})
            return
        elif op == "refresh":
            self.sent.pop("state", None)
            self.render(force=True)
            return
        elif op == "ops":
            self.ops.wake.set()
            emit(self.ops_msg())
            return
        elif op in ("ops_logs", "ops_inspect", "profile", "backup"):
            name = str(msg.get("name") or msg.get("conn") or "")
            target = self.ensure_context(f"{op} {name or msg.get('id')}", n or self.viewed())
            if op == "ops_logs" and name:
                self.say(f"» ===lg {name}", "DbxaUser", c=target)
                self.agent.run_direct(target, "logs", name, "", {"tail": 300})
            elif op == "ops_inspect" and name:
                self.say(f"» ===ct inspect {name}", "DbxaUser", c=target)
                self.agent.run_direct(target, ops.ACTION, f"inspect {name}", "", {})
            elif op == "backup" and name:
                self.say(f"» ===bk {name}", "DbxaUser", c=target)
                self.agent.run_direct(target, "backup", name, "", {})
            elif op == "profile":
                sid = str(msg.get("id") or "")
                conn = mem.conn_of(sid)
                node = (mem.load_schema(conn).get("by_id") or {}).get(sid)
                if node and node.get("kind") in db.PROFILABLE:
                    self.say(f"» ===pf @{conn} {node['path']}", "DbxaUser", c=target)
                    self.agent.run_direct(target, "profile", node["path"], conn, {})
                else:
                    self.say(f"   profile works on {', '.join(db.PROFILABLE)}", "DbxaDim", c=target)
        elif op == "incident":
            x = mem.incident(msg.get("i"))
            if x and x.get("context") and mem.exists(x["context"]):
                self.view = None
                self.inputs.put((f"===g {x['context']}", None))
        elif op == "pin":
            sid = str(msg.get("id") or "")
            target = n or self.viewed()
            if not sid:
                return
            if not target:
                kind, _, path = sid.partition("/")[2].partition("/")
                target = mem.new_context(f"work on {path or sid}", None, mem.conn_of(sid))["n"]
                self.say(f" ◆ context c{target}: work on {path or sid} (type its goal to start) · {when(utc_now())}",
                         "DbxaObj", c=target)
            on = mem.pin(target, sid)
            kind, _, path = sid.partition("/")[2].partition("/")
            self.say(f"   {'● pinned' if on else '○ unpinned'} {kind} {path or sid}", "DbxaMove" if on else "DbxaDim",
                     c=target)
            self.schema_v += 1
        elif op == "fold":
            sid = str(msg.get("id") or "")
            if sid:
                conn = mem.conn_of(sid)
                node = (mem.load_schema(conn).get("by_id") or {}).get(sid) or {"kind": "conn"}
                folds = mem.state.setdefault("folds", {})
                folds[sid] = not bool(folds.get(sid, node["kind"] in OPEN_KINDS))
                mem.save_state()
                self.schema_v += 1
        elif op == "describe":
            sid = str(msg.get("id") or "")
            conn = mem.conn_of(sid)
            node = (mem.load_schema(conn).get("by_id") or {}).get(sid)
            if node:
                text = self.agent.describe_object(conn, node, full=True)
                fs = mem.facts_about([mem.obj_gid(sid)], 8, include_resolved=True)
                if fs:
                    text += "\n\nfacts:\n" + "\n".join(f"  {'✔' if f.get('resolved') else '✎'} ({f.get('kind')}) "
                                                       f"{f.get('text')}" for f in fs)
                emit({"t": "info", "title": f"{node['kind']} {node['path']}", "text": text})
        elif op == "schema":
            conn = str(msg.get("conn") or "")
            if conn in self.conns:
                threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(conn, True), "DbxaDim",
                                                         c=None), daemon=True).start()
        elif op in ("view_result", "more") and n and num("r"):
            rid = num("r")

            def fn(r):
                if op == "more" and r.get("kind") == "logs":
                    r["shown"] = min(len(r.get("lines") or []), int(r.get("shown") or rd.LOG_LINES) + 500)
                elif op == "more":
                    r["shown"] = min(len(r.get("rows") or []), int(r.get("shown") or rd.TABLE_ROWS) + 100)
                else:
                    cur = r.get("view") or rd.default_view(r)
                    cyc = {"rows": ["table", "record"], "docs": ["doc", "table"]}.get(r.get("kind"), [cur])
                    r["view"] = cyc[(cyc.index(cur) + 1) % len(cyc)] if cur in cyc else cyc[0]
            self.rerender(n, rid, fn)
            return
        elif op == "cell" and n and num("r") is not None:
            self.cell(n, num("r"), int(msg.get("row") or 0), int(msg.get("col") if msg.get("col") is not None
                                                                  else -1))
            return
        elif op == "query":
            q = str(msg.get("q") or "").strip()
            if q:
                kind = str(msg.get("kind") or "query")
                extra = {"analyze": True} if kind == "analyze" else {}
                target = self.ensure_context(q, n)
                self.say(f"» {('explain analyze ' if kind == 'analyze' else kind + ' ' if kind != 'query' else '!')}"
                         f"{clip(line1(q), 300)}", "DbxaUser", c=target)
                self.agent.run_direct(target, "explain" if kind == "analyze" else kind, q,
                                      str(msg.get("conn") or ""), extra)
        elif op == "export" and n and num("r"):
            fmt = str(msg.get("format") or "").lower()
            why = self.agent.export_result(n, num("r"), fmt)
            if why:
                self.say(f"   ⇩ {why}", "DbxaWarn", c=n)
        elif op == "exports_stop":
            k = self.agent.stop_exports("stopped by the user", n)
            self.say(f"   ⇩ {k} export{'s' if k != 1 else ''} stopped" if k else "   (no export running)",
                     "DbxaWarn" if k else "DbxaDim", c=n)
        elif op == "rerun" and n and num("r"):
            r = mem.result(n, num("r"))
            if r and r.get("query") and r.get("conn") in self.conns:
                kind = str(msg.get("kind") or "query")
                self.say(f"» {kind} r{r['id']} again: {clip(line1(r['query']), 200)}", "DbxaUser", c=n)
                self.agent.run_direct(n, "explain" if kind == "analyze" else kind, r["query"], r["conn"],
                                      {"analyze": kind == "analyze"})
            elif r and str(r.get("what") or "").startswith("stats"):
                topic = str(r["what"]).split(" ", 1)[1] if " " in str(r["what"]) else ""
                self.agent.run_direct(n, "stats", topic, r.get("conn") or "", {})
        self.dirty.set()

    def reader(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            t = msg.get("t")
            if t == "input":
                self.inputs.put((str(msg.get("text") or ""), msg.get("c")))
            elif t == "op":
                try:
                    self.on_op(msg)
                except Exception as e:  # noqa: BLE001
                    self.say(f"✘ {msg.get('op')}: {type(e).__name__}: {e}", "DbxaErr", c=None)
            elif t == "cancel":
                self.awaiting = False
                if self.agent.busy or self.agent.pending or self.agent.jobs:
                    self.agent.stop()
                    self.say("✖ stops after this turn", "DbxaWarn", c=None)
            elif t == "net":
                op = msg.get("op")
                if op == "join":
                    self.iface.join(msg.get("name"), msg.get("purpose"), msg.get("hub"), msg.get("network"))
                elif op == "leave":
                    self.iface.leave()
            elif t == "quit":
                break
        self.stop()

    def stop(self):
        if self.agent.busy:
            self.say("… saving where the work stands", "DbxaDim", c=None)
        self.agent.shutdown(wait=20)
        self.running = False
        try:
            self.iface.net.close()
        except Exception:  # noqa: BLE001
            pass
        self.emit_state()
        emit({"t": "exit"})

    # ----- start
    def banner(self):
        mem, llm, args = self.mem, self.llm, self.args
        w = lambda s, hl=None: self.say(s, hl, c=None)  # noqa: E731
        w("==========================================", "DbxaTitle")
        w(f" dbxa {core.VERSION} — schemas · stats · plans · benches · tools · containers · incidents · backups",
          "DbxaTitle")
        w(f" llm    {llm.label() if llm.ready() else f'none at {args.host}:{llm.port} (yet)'}"
          f"{' · thinking' if llm.think else ''}")
        w(f" memory {mem.home} · space {mem.space}")
        w(f" graph  {mem.graph.sync() if mem.graph.mg else 'journal only (--no-memgraph)'}")
        if self.conns:
            for name, cfg in self.conns.items():
                try:
                    eng = db.engine_of(cfg)
                except Exception:  # noqa: BLE001
                    eng = "?"
                w(f" db     {name}: {eng} {db.mask(db.expand(str(cfg.get('url') or cfg.get('path') or '')))}")
        else:
            w(f" db     none found — ===a <name> <url> (or edit {conn_path(mem.home)})", "DbxaWarn")
        o = self.ops
        if o.cli.check(force=True):
            o.refresh()
            w(f" host   {o.cli.desc()} · {len(o.snap.get('watched') or [])} database containers · "
              + (f"monitor every {o.interval():.0f} s" if o.interval() > 0 else "monitor off (===mon on)")
              + (f" · {len(mem.incidents(('open', 'investigating')))} open incidents"
                 if mem.incidents(("open", "investigating")) else ""))
            for x in o.cli.notes:
                w(f"        podman: {x}", "DbxaDim")
        else:
            w(f" host   {o.cli.name}: {o.cli.error or 'not available'} (the monitor pings the connections)",
              "DbxaDim")
        w(f" magnet {'on: related contexts pull; strong ones are pinned and read (===mg)' if self.agent.magnets_on else 'off'}")
        if self.recovered:
            w(f" ⇩ cut short when dbxa stopped: {', '.join(f'r{x}' for x in self.recovered)} (X in DATA writes them "
              "again)", "DbxaWarn")
        w("==========================================", "DbxaTitle")
        cur = mem.current
        if cur and mem.exists(cur):
            c = mem.card(cur)
            w(f"▶ c{cur} \"{clip(c.get('title'), 70)}\" · {c.get('status')} · {len(c.get('results') or [])} results"
              + (f" · next: {clip(c.get('next'), 120)}" if c.get("next") else ""), "DbxaSay")
            w("  type to continue it · ==== a new context from here · CONTEXTS: <CR> goes to another", "DbxaDim")
        else:
            w("Type a request: it becomes the first context's goal. Click SCHEMA objects to pin them. ===h help.",
              "DbxaDim")

    def warm(self):
        """Connect every connection and take its schema (when missing or older than --schema-age), one by one."""
        for name in list(self.conns):
            if not self.running:
                return
            try:
                msg = self.agent.refresh_schema(name)
                self.say("⛁ " + msg, "DbxaDim", c=None)
            except Exception as e:  # noqa: BLE001
                self.say(f"⛁ {name}: {type(e).__name__}: {line1(e, 160)}", "DbxaWarn", c=None)
            self.dirty.set()


def size_arg(v: str) -> int:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", str(v), re.I)
    if not m:
        raise ValueError(f"a size: {v}")
    return int(float(m.group(1)) * 1024 ** " kmgt".index((m.group(2) or " ").lower()))


def build_parser():
    import argparse
    ap = argparse.ArgumentParser(description=f"dbxa {core.VERSION}: a database engineer agent (backend of dbxa.lua)")
    ap.add_argument("--host", default=os.getenv("HOST", "localhost"), help="LLM server host")
    ap.add_argument("--port", default=os.getenv("PORT", "8080"), help="LLM server port (first of a comma list)")
    ap.add_argument("--turns", type=int, default=8, help="turns per request (default 8)")
    ap.add_argument("--no-think", action="store_true", help="LLM thinking off")
    ap.add_argument("--max-tokens", type=int, default=1200, help="answer cap per turn (+ thinking room)")
    ap.add_argument("--max-prompt", type=int, default=30000, help="prompt chars at most (fitted to n_ctx)")
    ap.add_argument("--max-output", type=int, default=2500, help="chars of a result shown to the LLM")
    ap.add_argument("--links", type=int, default=6, help="links recalled when a context opens")
    ap.add_argument("--fetch", type=int, default=500, help="rows kept per result")
    ap.add_argument("--timeout", type=float, default=30, help="seconds for a statement")
    ap.add_argument("--schema-age", type=float, default=12, help="hours a schema snapshot is fresh at start")
    ap.add_argument("-y", "--yes", action="store_true", help="writes without asking (destructive ones still ask)")
    ap.add_argument("--yes-danger", action="store_true", help="destructive statements without asking (careful)")
    ap.add_argument("--tools-auto", action="store_true", help="with -y: keep new tools without asking")
    ap.add_argument("--home", default=None, help=f"memory folder (default {core.HOME})")
    ap.add_argument("--memgraph", default=dg.DEFAULT_URI, help="bolt URI of Memgraph")
    ap.add_argument("--no-memgraph", action="store_true", help="the journal only (no Memgraph)")
    ap.add_argument("--debug", action="store_true", help="contexts and tracebacks in the console")
    x = ap.add_argument_group("exports (a big result written whole to a file)")
    x.add_argument("--no-export", action="store_true", help="a big result keeps its first rows only (X still exports)")
    x.add_argument("--export-dir", default="", help="folder for exports (default: the context's folder, exports/)")
    x.add_argument("--export-max-rows", type=int, default=5000000, help="rows an export writes at most (0: all)")
    x.add_argument("--export-max-bytes", type=size_arg, default=1 << 30, help="bytes an export writes at most "
                   "(1G, 500M; 0: no limit)")
    x.add_argument("--export-timeout", type=float, default=600, help="seconds an export may run")
    x.add_argument("--keep-bytes", type=size_arg, default=1 << 20, help="bytes of rows a result keeps (1M); the "
                   "rest goes to the file")
    m = ap.add_argument_group("the machine (database containers, incidents, backups)")
    m.add_argument("--monitor", type=float, default=30, help="seconds between the monitor's looks (0: off)")
    m.add_argument("--engine", "--docker", dest="engine", default="auto", help="the container engine: auto (docker "
                   "when its daemon answers, else podman), docker, podman, or a CLI's path (this machine's only; "
                   "--docker: its old name)")
    m.add_argument("--incident-auto", action="store_true", help="dbxa investigates a new incident by itself")
    m.add_argument("--auto-restart", action="store_true", help="start a database container that crashed (once per "
                   "10 min; audited)")
    m.add_argument("--mem-alert", type=float, default=90, help="memory %% of a container's limit that is an incident")
    m.add_argument("--ping-timeout", type=float, default=5, help="seconds a monitor ping may take")
    m.add_argument("--container-timeout", "--docker-timeout", dest="container_timeout", type=float, default=300,
                   help="seconds a container command may take")
    m.add_argument("--backup-timeout", type=float, default=3600, help="seconds a backup may take")
    m.add_argument("--profile-rows", type=int, default=5000, help="rows (documents, keys) a data profile samples")
    c = ap.add_argument_group("conversation")
    c.add_argument("--no-magnets", action="store_true", help="no magnets: the context works alone")
    c.add_argument("--magnet-at", type=float, default=2.4, help="the pull that makes a neighbour a magnet (2.4)")
    c.add_argument("--magnets", type=int, default=3, help="magnets a context keeps at most (3)")
    c.add_argument("--keep-requests", type=int, default=6, help="requests a context keeps in its card; older ones go "
                   "to history.jsonl with a digest")
    c.add_argument("--console-lines", type=int, default=2000, help="console lines loaded when a context is shown "
                   "(gH: all)")
    g = ap.add_argument_group("Intelligence Network (iFace)")
    g.add_argument("--net-hub", default=os.environ.get("DBXA_NET_HUB", "127.0.0.1:7788"))
    g.add_argument("--net-network", default="")
    g.add_argument("--net-name", default="")
    g.add_argument("--net-purpose", default="")
    g.add_argument("--net-max-depth", type=int, default=4)
    g.add_argument("--net-rate", type=int, default=6)
    return ap


def main():
    args = build_parser().parse_args()
    home = os.path.abspath(os.path.expanduser(args.home)) if args.home else core.HOME
    mem = core.Memory(home, None if args.no_memgraph else args.memgraph)
    cur = mem.current
    if cur and mem.exists(cur) and mem.card(cur).get("status") in ("working", "waiting"):
        mem.update(cur, lambda c: c.__setitem__("status", "paused"))
    port = int(str(args.port).split(",")[0].strip())
    llm = LLM(args.host, port, think=not args.no_think, max_tokens=args.max_tokens)
    conns = load_conns(home)
    shell = Shell(args, mem, llm, conns)
    shell.recovered = mem.recover_exports()
    logw(f"LLM — dbxa's calls at {args.host}:{llm.port} (thinking dimmed)", "DbxaTitle")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "DbxaTitle")
    import dbxa_iface
    if dbxa_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + dbxa_iface.INET_ERROR, "ErrorMsg")
    shell.emit_state()
    shell.render(force=True)
    shell.banner()
    shell.agent.worker.start()
    shell.agent.dworker.start()
    threading.Thread(target=shell.ticker, daemon=True, name="dbxa-ticker").start()
    threading.Thread(target=shell.shell, daemon=True, name="dbxa-shell").start()
    threading.Thread(target=shell.warm, daemon=True, name="dbxa-warm").start()
    shell.ops.start()
    if args.net_name:
        shell.iface.join()
    shell.reader()
    return 0


if __name__ == "__main__":
    sys.exit(main())
