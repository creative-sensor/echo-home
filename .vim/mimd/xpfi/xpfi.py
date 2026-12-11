#!/usr/bin/env python
"""
xpfi: a free general-purpose agent as a mimd agent — the headless backend of xpfi.lua (same folder).

xpfi lives at its BASE (memory/xpfi/base: pocket · equipment · navigation). A dispatch — a line the user types at
base, or an event of the system (a file in events/inbox/, an incident) — sends it on a JOURNEY: a CONTEXT c<n> whose
title is the objective it perceives, a situation, and a flat PLAN of steps; each step it delves into becomes a
SUB-CONTEXT c<n>.<k> with a turn quota (one extension), evidence files (c<n>/c<n>.<k>/files/) and a retrospective
(+1 / 0 / -1 and a directive). The panes: BASE (home: where xpfi is, events, pocket, equipment, navigation),
TAPE (every output a context produced), CONTEXT (objective, situation, the plan with each step's event, result and
retro), CONTEXTS (the journeys, the current one's sub-contexts under it), XPFI (the console; c0 = base), LLM, IFACE;
SCHEMA, QUERY and OPS on demand (databases and containers: xpfi's dbxa side, one special case among others). The
engine: xpfi_journey.py (perceive · pick · delve · retro · evidence · base), xpfi_core.py (memory + agent),
xpfi_db.py, xpfi_ops.py, xpfi_render.py, xpfi_graph.py (journal → Memgraph), xpfi_iface.py.

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat","text","hl","c":n|0|null,"seq":k?}    a console line of context c (0: base, kept in
      console.jsonl; null: shown where XPFI is, not kept) · seq: kept in c<n>/console.jsonl
  {"t":"base","lines","hls","rows":{row:{"file"|"ev"|"n"|"tool"|"doc"|"trail"}},"events","at"}   the BASE pane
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
  {"t":"input","text","c":n|0|null}    typed under context c's console (0: at base → a new journey)
  {"t":"op","op":"dispatch","ev"} an event leaves the inbox for a journey · {"op":"drop","ev"} · {"op":"item","c","k",
      "do":"delve"|"giveup"} · {"op":"pocket_new","name"} → {"t":"open","path"}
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
Big results: a read with more rows than --fetch (or more bytes than --keep-bytes) keeps its first rows in TAPE and is
written whole to contexts/c<n>/exports/r<k>-<conn>-<words>.csv|jsonl in the background (streamed by the engine:
COPY, cursors, HTTP); the result shows ⇩ the file (mark.file), the card lists it, the graph keeps it (:XpfiExport,
EXPORTED from the context) for recall. A container command's output goes the same way (===f [raw|csv|jsonl]
@container <cmd>, X on its result, or kept output cut short): raw = the bytes as printed (.log/.json/.txt), csv / jsonl
= records (logs: ts, level, line; ps / stats / images: their columns; events, inspect: one record each, secrets masked).
The machine: xpfi_ops watches the database containers (the container CLI: docker, or podman when there is no docker:
--engine auto; every --monitor seconds): state, health, cpu / mem, pings, the new log lines, the engine's events → the audit
(audit.jsonl); a signal opens an INCIDENT with a context of
its own (evidence in its TAPE), mitigated when the signal clears, resolved with a cause, a fix and a lesson.
Magnets: xpfi never leaves the current context by itself. Each step of it (a line, a turn, a request's end) moves the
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
    import xpfi_core as core  # noqa: E402
    import xpfi_db as db  # noqa: E402
    import xpfi_graph as dg  # noqa: E402
    import xpfi_journey as jn  # noqa: E402
    import xpfi_lineage as lin  # noqa: E402
    import xpfi_ops as ops  # noqa: E402
    import xpfi_render as rd  # noqa: E402
    import xpfi_sched as sch  # noqa: E402
    from xpfi_graph import clip, line1, utc_now, when  # noqa: E402
    from xpfi_llm import LLM, parse_json  # noqa: E402
except Exception as _e:  # noqa: BLE001
    emit({"t": "w", "b": "chat", "text": f"✘ cannot load xpfi from {HERE}: {type(_e).__name__}: {_e}",
          "hl": "ErrorMsg", "c": None})
    emit({"t": "exit"})
    sys.exit(2)

HL = {"title": "XpfiTitle", "turn": "XpfiTurn", "act": "XpfiAct", "reason": "XpfiReason", "ok": "XpfiOk",
      "err": "XpfiErr", "warn": "XpfiWarn", "say": "XpfiSay", "obj": "XpfiObj", "ask": "XpfiAsk", "done": "XpfiDone",
      "dim": "XpfiDim", "move": "XpfiMove", "user": "XpfiUser", "plain": None,
      # xpfi's answers: their text as before (the heading green, the lines magenta) on a background the frontend
      # fills to the window's edge: a journey's XPFI's blue, the base chat's BASE's olive
      "answer": "XpfiAns", "answer_head": "XpfiAnsHead", "banswer": "XpfiBAns", "banswer_head": "XpfiBAnsHead"}
EDGE = {"idle": "Up", "working": "Run", "waiting": "Ask", "paused": "Warn", "open": "Old", "done": "Up"}
ICON = {"conn": "⛁", "db": "◫", "schema": "▣", "group": "▤", "table": "▦", "view": "◰", "column": "", "index": "⚡",
        "constraint": "⚑", "collection": "▦", "field": "", "label": "◉", "edge": "⟶", "prop": "", "pattern": "⌗",
        "key": "·"}
KIND_HL = {"conn": "XpfiSConn", "db": "XpfiSDb", "schema": "XpfiSDb", "group": "XpfiSGroup", "table": "XpfiSTable",
           "view": "XpfiSView", "column": "XpfiSCol", "index": "XpfiSIndex", "constraint": "XpfiSIndex",
           "collection": "XpfiSTable", "field": "XpfiSCol", "label": "XpfiSTable", "edge": "XpfiSView",
           "prop": "XpfiSCol", "pattern": "XpfiSTable", "key": "XpfiSCol"}
OPEN_KINDS = ("conn", "db", "schema", "group")   # open in SCHEMA until the user folds them
FACT_HL = {"stat": "XpfiWarn", "plan": "XpfiWarn", "schema": "XpfiSIndex", "lesson": "XpfiMove", "change": "XpfiOk",
           "fact": "XpfiSay", "data": "XpfiSCol"}
SEV_HL = {1: "XpfiSev1", 2: "XpfiSev2", 3: "XpfiSev3"}
INC_HL = {"open": "XpfiSev1", "investigating": "XpfiWarn", "mitigated": "XpfiOk", "resolved": "XpfiDim"}
NET_CMDS = ("===nj", "===nl", "===ns", "===nw", "===net")
JOURNEY_CMDS = ("===d", "===gu", "===i", "===sub", "===pk", "===eq", "===tr", "===ev", "===re")
ITEM_HL = {"todo": "XpfiDim", "active": "XpfiWarn", "done": "XpfiOk", "partial": "XpfiWarn", "dead_end": "XpfiErr",
           "failed": "XpfiErr", "gave_up": "XpfiErr", "turns": "XpfiWarn", "cut": "XpfiWarn", "dropped": "XpfiDim"}
ITEM_EDGE = {"active": "Run", "done": "Up", "partial": "Warn", "turns": "Warn", "cut": "Warn", "dead_end": "Bad",
             "failed": "Bad", "gave_up": "Bad", "dropped": "Old", "todo": "Old"}
RATE_EDGE = {1: "Up", 0: "Old", -1: "Bad"}
SCHEMA_KIDS = 400        # children of one schema node shown at most
UNSET = object()

TUI_HELP = """In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn
  INPUT     under XPFI's console, a normal buffer you write in, dark: BASE's olive at base, XPFI's blue in a
            context (i from any pane; its chip: where it goes) · <CR>
            sends it all · <C-j> a new line · <Up>/<Down> a screen row; past its first / last row: the previous /
            next entry of the history (g:xpfi_history_file, default stdpath("data")/xpfi_history) · it grows with
            its text (g:xpfi_input_max rows, 8) · the console above it is a log; xpfi's answers stand out in it
            on a background (◆ c3: a journey's, XPFI's blue · ⌂ xpfi: the base chat's, BASE's olive)
  XPFI      at base (⌂ BASE on INPUT) a casual chat: xpfi answers or does it at once (3 turns at most), else it suggests
            a journey: ==== or y launches it · ==== <goal> launches one · in a context (↪ c3) a line steers it
            ====c1 <text> / ====c1.6 <text> (any console): a new journey born from c1 (c1.6: its step 6 is the
            emphasis; ====c1.6,c3: from several): the parent goes in as references, its conditions stay pinned
            parents are READ-ONLY: a step that must change one (amend) changes its own copy (copy-on-write, ⎘);
            ====c1.6w,c3: c1.6 writable, amend changes c1.6 itself for everyone (c1w: all of c1; ✎ in c1)
            ====[c1,c4r,c8.5] <goal>: a SCHEDULER over c1, c4 (r: read-only) and step 5 of c8: it gives the LLM to
            one of them at a time for a slice of its budget (⇄ dispatch); the LLM comes back to it when the slice
            is spent, the component asks for more turns, is done, or you cancel it (===x in its console) · a line
            at the scheduler pauses the component at once (preemption) and the scheduler answers you · elsewhere a
            line still waits while the LLM is busy · ===x at the scheduler stops it all
            a command asks (⌨ Name? · [y/N] …): type the answer in INPUT · 🔒 a secret: i (hidden input) ·
            ===ty <text> / ===eof: into the stdin of the command running there, asked or not
            📜 a script for you (sudo, a long or messy command): run bash <path> in your terminal; xpfi sees its
            log end (or y) and reads it · r: xpfi runs it here (never with sudo) · n: skip
  gb / BASE the base conversation (a click on BASE shows it too, and COP takes TAPE's place) · . back to a context
  BASE      a tree: <CR> / za / o on a section folds it · <CR> on CTX_Ops: the contexts at work, queued after it
            and blocked, in COP · <CR> on a resource: its file in COP · on an event:
            dispatch it (D drops it) · on a pocket note, a document or a trail: edit it in your tab · on a tool:
            what it is · on a database: SCHEMA · a: a new pocket note
  COP       the common operating picture of the base: the live report (chat, actions, new resources, events,
            journeys), CTX_Ops (every 60 s: the context at work, the queued, the blocked, the ones active today
            (UTC; older ones counted) — each as chips, c3 then its steps c3.2 with a cell per turn
            granted, bright = used, grey dots: not started; what waits for another is indented under it; one line each,
            not wrapped: zl / zh) or a file · <CR> on a line with a
            file: show it, on a context: that context · L / <BS> back to the live report · C CTX_Ops · r refresh ·
            e edit the file shown in your tab
  CONTEXT   <CR> on a plan item: its sub-context in the console · d: delve into it next · gu: give up the step at
            work · on evidence: open the file · on a neighbour: show it · m on a magnet: let it go / pull it in
  CONTEXTS  journeys (a flat list) and their sub-contexts · o / za open or close one's sub-contexts · the cursor
            shows that context · <CR> its console (on a sub-context: its place there)
  TAPE      ]] [[ next/previous output · v another view · + more rows · K / <CR> the cell in full (in XPFI) · yq
            yank the command or query · e explain · E explain analyze · B bench · R run again (databases) · X / gX
            write it whole · o open its file
  S         SCHEMA (databases, on demand) · Q the QUERY editor · O OPS (containers, incidents, backups)
  XPFI      gH the whole console
  any pane  n the base conversation · c resume · x stop · / recall · r redraw"""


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
             first_hl: Optional[str] = "XpfiDim", row: Optional[dict] = None):
        lines = [x.rstrip() for x in str(text or "").strip().split("\n") if x.strip()] or [""]
        for i, x in enumerate(lines[:limit]):
            self.add((first if i == 0 else indent, first_hl if i == 0 else None), (clip(x, 600), hl), row=row)
        if len(lines) > limit:
            self.add((indent + f"… {len(lines) - limit} more lines", "XpfiDim"), row=row)

    def sec(self, title: str, extra: str = ""):
        self.add((f"---- {title} ----", "XpfiSection"), (f" {extra}" if extra else "", "XpfiDim"))

    def msg(self, t: str, **kw) -> dict:
        return {"t": t, "lines": self.lines, "hls": self.hls, "rows": self.rows, **kw}


# ---------------------------------------------------------------- connections.yaml
CONN_HEAD = """# xpfi's connections: name -> engine and url. This file stays on this machine (mode 600); xpfi never puts a
# password in its graph, logs or prompts. Use ${VAR} for secrets (expanded from the environment) or ~/.pgpass.
# engines: postgres, mongodb, redis, memgraph, neo4j, clickhouse, sqlite, duckdb
#   pg:    {engine: postgres, url: "postgresql://me@127.0.0.1:5432/shop"}
#   cache: {engine: redis, url: "redis://:${REDIS_PASSWORD}@127.0.0.1:6379/0", note: "sessions"}
#   lite:  {engine: sqlite, url: "~/data/app.db"}
"""


def conn_path(home: str) -> str:
    return os.path.join(home, "base", "equipment", "connections.yaml")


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
        save_conns(home, db.probe_local() if os.environ.get("XPFI_DISCOVER") else {})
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
        self.folds: Dict[int, bool] = {}     # CONTEXTS: a context's sub-contexts shown (True) / hidden (False)
        self.inputs: "queue.Queue" = queue.Queue()
        self.sent: Dict[str, object] = {}
        self.dirty = threading.Event()
        self.schema_v = 0
        self.probe_t = 0.0
        self.awaiting = False
        from xpfi_iface import IFace
        self.iface = IFace(self, args, self.json_call, iface_log)
        self.agent.on_update = self.on_update
        self.recovered: List[int] = []
        self.agent.on_add_conn = self.conn_added
        self.ops_v = 0
        self.events_t = 0.0
        self.ops = self.agent.ops
        self.ops.on_change = self.on_ops
        self.ops.on_alert = self.on_alert
        self.bfolds: Dict[str, bool] = dict(mem.state.get("base_folds") or {})   # BASE: a section open / folded
        self.cop = {"mode": "live", "path": "", "unseen": 0}  # COP: the live report, or a file (a resource …)
        self.cop_v = 0
        self.cop_log: "collections.deque" = collections.deque(maxlen=300)
        self.cop_path = os.path.join(mem.home, "base", "cop.jsonl")
        for rec in list(dg.read_jsonl(self.cop_path))[-120:]:
            self.cop_log.append(rec)
        self.agent.on_cop = self.on_cop
        self.ops_gen = 0                                  # CTX_Ops: a new snapshot at each bump (open, r, every 60 s)
        self.ops_cache: Optional[tuple] = None
        self.ops_t = 0.0

    # ----- the console: every line belongs to a context's history
    def target(self) -> Optional[int]:
        c = getattr(self.tl, "c", UNSET)
        if c is not UNSET:
            return c
        cy = self.agent.cyc
        n = cy.get("n") if cy else None
        return n or self.mem.current

    def console_path(self, n: int) -> str:
        return os.path.join(self.mem.home, "console.jsonl") if n == 0 else os.path.join(self.mem.cdir(n), "console.jsonl")

    def record(self, c: Optional[int], msg: dict, keep: bool = True):
        msg = dict(msg, c=c)
        if c is None or not keep or (c != 0 and not self.mem.exists(c)):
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
        self.say(text, HL.get(col), 0 if c == 0 else self.target() if c is None else c)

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
                 "XpfiOk", c=None)
        threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(name, True), "XpfiDim", c=None),
                         daemon=True).start()

    def hist(self, n: int, whole: bool = False):
        with self.clock:
            recs = list(dg.read_jsonl(self.console_path(n))) if (n == 0 or self.mem.exists(n)) else []
            upto = max([int(r.get("seq") or 0) for r in recs] or [0])
            lines, hls = [], []
            cap = int(getattr(self.args, "console_lines", 2000) or 2000)
            cut = 0 if whole else max(0, len(recs) - cap)
            if cut:
                note = f"⋯ {cut} earlier lines on disk (gH loads them; ===hi searches the archived requests)"
                lines.append(note)
                hls.append([0, 0, len(note.encode()), "XpfiDim"])
            for r in recs[cut:]:
                for ln in str(r.get("text") or "").split("\n"):
                    b = len(ln.encode("utf-8"))
                    if r.get("hl") and b:
                        hls.append([len(lines), 0, b, r["hl"]])
                    lines.append(ln)
            emit({"t": "hist", "c": n, "lines": lines, "hls": hls, "upto": upto})

    # ----- results: TAPE
    def on_result(self, n: int, res: dict):
        b = rd.render(res)
        emit({"t": "result", "c": n, **b})
        self.dirty.set()

    def data(self, n: int):
        res = self.mem.results(n) if n and self.mem.exists(n) else []
        if not res:
            text = " no results in this context yet — ask xpfi, or !<query> runs one yourself"
            emit({"t": "data", "c": n, "lines": [text], "hls": [[0, 0, len(text.encode()), "XpfiDim"]], "marks": [],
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
            own = getattr(self.agent.tl, "llm_head", "")      # the base chat's thread names its calls itself
            if own:
                head = own
            elif cy and cy.get("sid"):
                head = f"── {cy.get('sid')} · turn {cy.get('turn')}/{cy.get('turns')} · {cy.get('act') or ''}"
            elif cy:
                head = f"── c{cy.get('n')} · {cy.get('act') or cy.get('level') or 'call'}" + \
                    (f" {cy.get('turn')}/{cy.get('turns')}" if cy.get("level") == "pick" else "")
            else:
                head = "── call"
            if kw.get("think") is False and cy and not own and cy.get("act") not in ("retro",):
                head += " · wrap-up"
            logw("")
            logw(head + f" · {when(utc_now())} ──", "XpfiTurn")
            st = {"buf": "", "mode": "say", "last": time.time()}

            def flush():
                if st["buf"]:
                    emit({"t": "w", "b": "log", "text": st["buf"], "raw": True,
                          "hl": "XpfiThink" if st["mode"] == "think" else None})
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
            self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (read at the next turn)", "XpfiMove", c=cur)
            return f"passed to c{cur}; read at the next turn"
        self.mem.steer(cur, s, "net")
        self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (kept for the next request: ===c)", "XpfiMove", c=cur)
        return f"kept on c{cur} for its next request (the user starts it)"

    # ----- state
    def viewed(self) -> Optional[int]:
        if self.view == 0:      # base
            return None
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
        dp = a.dispatch
        st = {"t": "state", "busy": bool(a.busy), "dbusy": bool(a.dbusy), "cyc": dict(a.cyc) or None,
              "dispatch": {"s": dp.get("s"), "n": dp.get("n"), "ref": dp.get("ref")} if dp else None,
              "pending": {"kind": p["kind"], "text": p["text"], "c": p.get("c"), "deadline": p.get("deadline"),
                          "left": max(0, int(p["deadline"] - time.time())) if p.get("deadline") else None}
              if p and not p["event"].is_set() else None, "awaiting": self.awaiting, "auto_yes": bool(a.auto_yes), "think": bool(llm.think),
              "current": mem.current, "view": self.viewed(), "jobs": len(a.jobs), "conns": self.conn_states(),
              "llm": {"port": llm.port, "model": llm.model or "", "up": bool(llm.up), "ctx": llm.n_ctx},
              "graph": mem.graph.state(), "space": mem.space, "turns": self.args.quota, "net": self.iface.summary(),
              "exports": len(a.exports), "ops": self.ops_state(), "at": mem.state.get("at") or "base",
              "events": len(self.events_waiting()), "quota": getattr(self.args, "quota", 6),
              "base": self.base_state(), "cop": self.cop["mode"],
              "budget": getattr(self.args, "budget", 36)}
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
            d.add((" no connections — ===a <name> <url> adds one (or edit ", "XpfiDim"),
                  (conn_path(mem.home), "XpfiFile"), (")", "XpfiDim"))

        def walk(node: dict, depth: int, kids: dict, by: dict, conn: str):
            sid = node["id"]
            ks = kids.get(sid) or []
            kind = node["kind"]
            is_open = bool(folds.get(sid, kind in OPEN_KINDS)) and bool(ks)
            marker = ("▾ " if is_open else "▸ ") if ks else "  "
            og = mem.obj_gid(sid) if kind != "conn" else mem.conn_gid(conn)
            pin = sid in pinned
            mark = ("● ", "XpfiPin") if pin else (("◦ ", "XpfiTouched") if og in touched else ("  ", None))
            icon = ICON.get(kind, "·")
            parts = [("  " * depth, None), (marker, "XpfiFold"), mark,
                     ((icon + " ") if icon else "", KIND_HL.get(kind, "XpfiSCol")),
                     (node["name"], ("XpfiPinned" if pin else KIND_HL.get(kind, None)))]
            if kind == "conn":
                st = self.agent.cstate.get(conn) or {}
                status = st.get("status") or "?"
                parts.append((f"  {node.get('detail') or st.get('engine') or ''}", "XpfiDim"))
                if status not in ("up",):
                    parts.append((f"  {status.upper()}", "XpfiErr" if status == "down" else "XpfiWarn"))
                    if st.get("error"):
                        parts.append((f" {clip(st['error'], 80)}", "XpfiDim"))
            elif node.get("detail"):
                parts.append((f"  {clip(node['detail'], 70)}", "XpfiDim"))
            if facts.get(og):
                parts.append((f"  ✎{facts[og]}", "XpfiInsight"))
            d.add(*parts, row={"id": sid, "conn": conn, "kind": kind, "kids": bool(ks), "open": is_open, "pinned": pin,
                               "d": depth})
            if is_open:
                for k in ks[:SCHEMA_KIDS]:
                    if k in by:
                        walk(by[k], depth + 1, kids, by, conn)
                if len(ks) > SCHEMA_KIDS:
                    d.add(("  " * (depth + 1) + f"    … {len(ks) - SCHEMA_KIDS} more (ask xpfi: schema)", "XpfiDim"))

        for name in self.conns:
            s = mem.load_schema(name)
            by, kids = s.get("by_id") or {}, s.get("kids") or {}
            roots = [x for x in s.get("nodes") or [] if x["kind"] == "conn"]
            if roots:
                walk(roots[0], 0, kids, by, name)
            else:
                walk({"id": name, "kind": "conn", "name": name, "detail": "", "path": name}, 0, {}, {}, name)
            if s.get("ts"):
                d.add(("    snapshot " + when(s["ts"]) + f" · {len(s.get('nodes') or [])} items", "XpfiWhen"))
        return d.msg("schema", c=n)

    # ----- CONTEXT
    def card_msg(self, n: Optional[int]) -> dict:
        mem = self.mem
        d = Doc()
        c = mem.card(n) if n else {}
        if not c:
            d.add((" ⌂ at base — type a request in XPFI (i): xpfi perceives it, sets the objective, plans the", "XpfiDim"))
            d.add(("   journey and delves into its steps (sub-contexts c<n>.<k>)", "XpfiDim"))
            d.add((" or drop a file into events/inbox/: an event dispatches it", "XpfiDim"))
            return d.msg("card", c=None, title="", status="")
        d.add((f"c{n} ", "XpfiCtxN"), (c.get("title") or "", "XpfiName"))
        meta = [f"created {when(c.get('created'))}"]
        if c.get("updated"):
            meta.append(f"updated {when(c.get('updated'))}")
        meta.append(f"{int(c.get('archived') or 0) + len(c.get('requests') or [])} requests"
                    + (f" ({c['archived']} archived)" if c.get("archived") else "")
                    + f" · {len(c.get('results') or [])} results")
        d.add((" · ".join(meta), "XpfiDim"))
        if c.get("conn"):
            st = self.agent.cstate.get(c["conn"]) or {}
            d.add(("connection ", "XpfiLabel"), (c["conn"], "XpfiConnName"),
                  (f"  {st.get('engine') or ''} {st.get('version') or ''}".rstrip(), "XpfiDim"),
                  (f"  {str(st.get('status')).upper()}" if st.get("status") not in (None, "up") else "",
                   "XpfiErr" if st.get("status") == "down" else "XpfiWarn"),
                  (f"  · {c['conn_why']}" if c.get("conn_why") else "", "XpfiDim"))
        if c.get("tail") and mem.exists(c["tail"]):
            tc = mem.card(c["tail"])
            d.add(("tail ", "XpfiLabel"), (f"c{c['tail']} ", "XpfiCtxN"), clip(tc.get("title"), 100),
                  row={"n": c["tail"]})
        for x in c.get("components") or []:     # ====[c1,c4r,c8.5]: a scheduler over them
            if mem.exists(int(x.get("n") or 0)):
                xc = mem.card(int(x["n"]))
                on = (self.agent.dispatch or {}).get("n") == int(x["n"]) and (self.agent.dispatch or {}).get("s") == c.get("n")
                d.add(("schedules ", "XpfiLabel"), (x["ref"] + ("r" if x.get("ro") else "") + " ", "XpfiCtxN"),
                      ("◎ read-only " if x.get("ro") else "", "XpfiDim"), ("⇄ at work " if on else "", "XpfiMove"),
                      (f"{xc.get('status')} ", {"done": "XpfiOk", "working": "XpfiWarn", "paused": "XpfiWarn",
                                                 "waiting": "XpfiAsk"}.get(str(xc.get("status")), "XpfiDim")),
                      clip(xc.get("title"), 90), row={"n": int(x["n"])})
        if c.get("pattern"):
            d.add(("  ⇄ ", "XpfiMove"), (clip(c["pattern"], 170), "XpfiSay"))
        for s2 in c.get("schedulers") or []:
            if mem.exists(int(s2)):
                at = c.get("dispatched_by") == s2
                d.add(("scheduled by ", "XpfiLabel"), (f"c{s2} ", "XpfiCtxN"), ("⇄ at work for it " if at else "",
                                                                                "XpfiMove"),
                      clip(mem.card(int(s2)).get("title"), 100), row={"n": int(s2)})
        for p in c.get("parents") or [] if not c.get("components") else []:   # ====c1.6 <text>: born from c1
            if mem.exists(int(p.get("n") or 0)):
                d.add(("born from ", "XpfiLabel"), (lin.ref_name(p["n"], p.get("k")) + " ", "XpfiCtxN"),
                      ("✎ writable " if p.get("w") else "", "XpfiWarn"),     # read-only: the default
                      clip(p.get("item") or p.get("title"), 100), row={"n": int(p["n"])})
        for ref, cp in (c.get("cow") or {}).items():     # its copies of read-only parents (copy-on-write)
            bits = ([f"result → {line1(cp.get('result'))}"] if cp.get("result") else []) \
                + ([f"status → {cp.get('status')}"] if cp.get("status") else []) \
                + [f"+ step {a_.get('text')}" for a_ in cp.get("add") or []] \
                + [f"+ fact {f_.get('text')}" for f_ in cp.get("facts") or []]
            d.add(("⎘ copy of ", "XpfiLabel"), (ref + " ", "XpfiCtxN"), (clip("; ".join(bits), 150), "XpfiSay"))
        for am in (c.get("amended") or [])[-3:]:         # written in place by a context derived with ====c<n>w
            d.add(("✎ amended by ", "XpfiLabel"), (f"{am.get('by')} ", "XpfiCtxN"), (f"{am.get('target')}: ", "XpfiDim"),
                  (clip(am.get("what"), 140), "XpfiSay"), (f"  {when(am.get('ts'))[5:]}", "XpfiWhen"))
        for x in c.get("inherit") or []:
            d.add(("  ⤴ ", "XpfiMove"), (clip(x, 170), "XpfiSay"))
        inc = mem.incident(c["incident"]) if c.get("incident") else None
        if inc:
            d.sec("INCIDENT", f"i{inc['id']} · sev{inc.get('sev')} · {inc.get('status')}")
            d.add(("  ⚠ " if inc.get("status") != "resolved" else "  ✔ ", INC_HL.get(inc.get("status"), "XpfiDim")),
                  (clip(inc.get("title"), 100), SEV_HL.get(inc.get("sev"))),
                  (f"  {inc.get('target')}", "XpfiConnName"), row={"i": inc["id"]})
            for e in (inc.get("timeline") or [])[-8:]:
                d.para(e.get("text"), "XpfiDim" if e.get("kind") != "status" else "XpfiMove",
                       first=f"    {str(e.get('ts'))[11:19]} {e.get('kind')}: ", limit=2)
            for k in ("cause", "fix", "lesson"):
                if inc.get(k):
                    d.para(inc[k], "XpfiMove" if k == "lesson" else "XpfiSay", first=f"  {k}: ", limit=3)
        self.journey_card(d, n, c)
        pins = c.get("pinned") or []
        if pins:
            d.sec("PINNED", f"{len(pins)} · <CR> unpins")
            for p in pins:
                node = (mem.load_schema(p.get("conn")).get("by_id") or {}).get(p.get("id")) or {}
                d.add(("  ● ", "XpfiPin"), (f"{ICON.get(p.get('kind'), '·') or '·'} ", KIND_HL.get(p.get("kind"))),
                      (p.get("path") or p.get("id"), "XpfiPinned"), (f"  {p.get('conn')}", "XpfiConnName"),
                      (f"  {clip(node.get('detail'), 60)}" if node else "  (gone from the schema)", "XpfiDim"),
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
                d.para(f.get("text"), "XpfiDim" if res else FACT_HL.get(kind, None),
                       first=f"  {'✔' if res else '✎'} {kind}{' (resolved)' if res else ''}: ", limit=3,
                       first_hl="XpfiDim" if res else "XpfiInsight")
        ms = c.get("measures") or []
        if ms:
            d.sec("BENCH", f"{len(ms)} measures · p50")
            top = max(float(x.get("p50") or 0) for x in ms) or 1.0
            for x in ms[-10:]:
                p50 = float(x.get("p50") or 0)
                d.add(("  ", None), (f"{clip(x.get('label') or '—', 8):<8} ", "XpfiLabel"),
                      (f"{rd.fmt_ms(p50):>9} ", "XpfiHeat5"), (rd.bar(p50 / top, 16) or "▏", "XpfiBar"),
                      (f"  p95 {rd.fmt_ms(x.get('p95'))}", "XpfiDim"), ("  ", None), (f" r{x.get('r')} ", "XpfiRTag"),
                      (f"  {clip(line1(x.get('fp')), 60)}", "XpfiQuery"), row={"r": x.get("r")})
        exps = c.get("exports") or []
        running = [(rid, j) for rid, j in list(self.agent.exports.items()) if j.get("n") == n]
        if exps or running:
            d.sec("EXPORTS", f"{len(exps)} files" + (f" · {len(running)} being written" if running else ""))
            for rid, j in running:
                d.add(("  ⇩ ", "XpfiExport"), (f" r{rid} ", "XpfiRTag"), (" writing… ", "XpfiExport"),
                      (rd.home_path(j.get("path")), "XpfiFile"), row={"r": rid})
            for x in exps[::-1][:12]:
                there = os.path.exists(str(x.get("path") or ""))
                d.add(("  ⇩ ", "XpfiExport"), (f" r{x.get('r')} ", "XpfiRTag"), (" ", None),
                      (f"{rd.fmt_num(x.get('rows'))} {rd.export_unit(x.get('format'))} · {x.get('format')} · "
                       f"{rd.human_bytes(x.get('bytes'))} ",
                       "XpfiMeta"), (rd.home_path(x.get("path")), "XpfiFile" if there else "XpfiDim"),
                      ("" if there else "  (gone)", "XpfiWarn"),
                      ("" if x.get("complete") else f"  ⚠ {x.get('note') or 'partial'}", "XpfiWarn"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
                d.add(("      ", None), (clip(line1(x.get("q")), 110), "XpfiQuery"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
        bks = c.get("backups") or []
        if bks:
            d.sec("BACKUPS", f"{len(bks)}")
            for b in bks[::-1][:8]:
                there = os.path.isfile(str(b.get("path") or ""))
                d.add(("  ⛃ ", "XpfiOk" if b.get("ok") else "XpfiErr"), (f"b{b.get('b')} ", "XpfiRid"),
                      (f"{b.get('conn')} ", "XpfiConnName"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else f"FAILED {clip(b.get('error'), 80)} ",
                       "XpfiMeta" if b.get("ok") else "XpfiErr"),
                      ("✔ checked " if b.get("verified") else "✘ check failed " if b.get("verified") is False else "",
                       "XpfiDim" if b.get("verified") is not False else "XpfiWarn"),
                      (rd.home_path(b.get("path")) if b.get("path") else "", "XpfiFile" if there else "XpfiDim"),
                      row={"file": b.get("path")} if there else None)
        tools = c.get("tools") or []
        if tools:
            d.sec("TOOLS")
            for t in tools:
                spec = mem.tool(t.get("name")) or {}
                d.add(("  ⚒ ", "XpfiAct"), (t.get("name") or "", "XpfiName"),
                      (f"({', '.join(spec.get('params') or [])}) v{spec.get('version')}", "XpfiDim"),
                      (f"  {'made here' if t.get('made') else 'used'} · {clip(spec.get('description'), 80)}",
                       "XpfiDim"))
        mags = {int(k): e for k, e in (c.get("magnets") or {}).items() if mem.exists(int(k))}
        live = sorted((k for k, e in mags.items() if e.get("state") == "magnet"), key=lambda k: -float(mags[k]["s"]))
        near = sorted((k for k, e in mags.items() if e.get("state") != "magnet"), key=lambda k: -float(mags[k]["s"]))
        if mags:
            d.sec("MAGNETS", f"{len(live)} pinned · {len(near)} pulling · <CR> shows · m pins / lets go")
            top = max([self.agent.mag_promote()] + [float(e.get("s") or 0) for e in mags.values()])
            for k in live:
                e = mags[k]
                d.add(("  🧲 ", "XpfiMagnet"), (f"c{k} ", "XpfiCtxN"), (clip(mem.card(k).get("title"), 60), "XpfiName"),
                      (f"  {float(e.get('s') or 0):.1f} ", "XpfiMagnet"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                          "XpfiMagnet"),
                      (f"  read {when(e.get('pulled'))[5:]}" if e.get("pulled") else "  not read yet", "XpfiWhen"),
                      row={"n": k, "mag": "magnet"})
                if e.get("why"):
                    d.add(("     ", None), (clip(e["why"], 110), "XpfiDim"), row={"n": k, "mag": "magnet"})
                for x in e.get("extract") or []:
                    d.para(x, "XpfiSay", first="     · ", indent="       ", limit=3, first_hl="XpfiMagnet",
                           row={"n": k, "mag": "magnet"})
            for k in near[:5]:
                e = mags[k]
                cool = " · cooled off" if e.get("cool") else ""
                d.add(("  ◌ ", "XpfiDim"), (f"c{k} ", "XpfiCtxN"), (clip(mem.card(k).get("title"), 60), None),
                      (f"  {float(e.get('s') or 0):.1f} ", "XpfiDim"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                       "XpfiDim"),
                      (f"  {clip(e.get('why'), 60)}{cool}", "XpfiDim"), row={"n": k, "mag": "near"})
        nb = [x for x in mem.neighbours(n, 6 + len(live)) if x["n"] not in live][:6]
        if nb:
            d.sec("NEIGHBOURS", "contexts around this one and what they found")
            for x in nb:
                d.add(("  ⇄ ", "XpfiMove"), (f"c{x['n']} ", "XpfiCtxN"), (clip(x.get("title"), 70), None),
                      (f"  {', '.join(x.get('why') or [])}", "XpfiDim"), row={"n": x["n"]})
                if x.get("shared"):
                    d.add(("     shares ", "XpfiDim"), (", ".join(x["shared"]), "XpfiSTable"), row={"n": x["n"]})
                if x.get("answer"):
                    d.para(line1(x["answer"], 300), None, first="     → ", indent="       ", limit=2,
                           row={"n": x["n"]})
                for f in x.get("facts") or []:
                    d.para(line1(f, 200), "XpfiInsight", first="     ✎ ", limit=1, first_hl="XpfiInsight",
                           row={"n": x["n"]})
                for e in x.get("exports") or []:
                    d.add(("     ⇩ ", "XpfiExport"), (f"r{e.get('r')} {rd.fmt_num(e.get('rows'))} {rd.export_unit(e.get('format'))} ", "XpfiMeta"),
                          (rd.home_path(e.get("path")), "XpfiFile"), row={"file": e.get("path"), "n": x["n"]})
                if x.get("measure"):
                    mm = x["measure"]
                    d.add(("     ⏱ ", "XpfiDim"), (f"{mm.get('label') or 'bench'} p50 {rd.fmt_ms(mm.get('p50'))}",
                                                   "XpfiHeat5"), (f"  {clip(line1(mm.get('fp')), 60)}", "XpfiQuery"),
                          row={"n": x["n"]})
        links = [ln for ln in c.get("links") or [] if not (mem.n_of(ln.get("gid")) and
                                                          any(x["n"] == mem.n_of(ln.get("gid")) for x in nb))]
        if links:
            d.sec("RECALLED", "when the context opened")
            for ln in links[:6]:
                k = mem.n_of(ln.get("gid"))
                d.add(("  ⤳ ", "XpfiMove"), clip(ln.get("line"), 200), (f"  {ln.get('why') or ''}", "XpfiDim"),
                      row={"n": k} if k else None)
        reqs = c.get("requests") or []
        if c.get("digest"):
            d.sec("DIGEST", f"{c.get('archived')} older requests archived (===hi searches them)")
            d.para(c["digest"], "XpfiDim", first="  ", indent="  ", limit=10)
        if reqs:
            d.sec("REQUESTS", str(len(reqs)))
            for r in reqs[-6:]:
                d.para(r.get("text"), "XpfiUser", first=f"  » {when(r.get('ts'))[5:]} ", limit=2)
                if r.get("answer"):
                    d.para(r.get("answer"), "XpfiSay" if r.get("end") == "done" else "XpfiWarn", first="    ◆ ",
                           indent="      ", limit=4, first_hl="XpfiDone")
                if r.get("results"):
                    d.add(("      results ", "XpfiDim"),
                          *[q for x in r["results"][-12:] for q in ((f" r{x} ", "XpfiRTag"), (" ", None))],
                          row={"r": r["results"][-1]})
        return d.msg("card", c=n, title=c.get("title") or "", status=c.get("status") or "", conn=c.get("conn") or "",
                     magnets=len(live))

    def journey_card(self, d: "Doc", n: int, c: dict):
        """The context level: the dispatch, the situation, the plan (each step: its event, result, retro), the
        sub-context at work (its evidence), the answer, the user's steers."""
        mem, a = self.mem, self.agent
        if c.get("event"):
            ev = a.journey.base.event(c["event"]) or {}
            d.add(("event ", "XpfiLabel"), (f"e{c['event']} ", "XpfiRid"), (clip(ev.get("title"), 90), None),
                  (f"  from {ev.get('source') or '?'} · {when(ev.get('ts'))}", "XpfiDim"),
                  row={"file": ev.get("file")} if ev.get("file") and os.path.exists(str(ev.get("file"))) else None)
        if c.get("cwd"):
            d.add(("cwd ", "XpfiLabel"), (rd.home_path(c["cwd"]), "XpfiFile"))
        d.sec("SITUATION" if c.get("situation") else "DISPATCH")
        d.para(c.get("situation") or c.get("goal"), "XpfiSay", first="  ", indent="  ", limit=8)
        plan = c.get("plan") or []
        b = c.get("budget") or {}
        cy = a.cyc if a.cyc.get("n") == n else {}
        if plan:
            done = sum(1 for x in plan if x.get("status") == "done")
            ap = c.get("approval") or {}
            est = sum(int(x.get("est") or a.journey.default_quota()) for x in plan
                      if (x.get("status") or "todo") == "todo")
            if ap.get("state") == "approved" and b.get("turns"):
                head = f"budget {b.get('used', 0)}/{b.get('turns')} turns (approved" + \
                    (f", estimate {ap.get('estimate')}" if ap.get("estimate") not in (None, b.get("turns")) else "") + \
                    ")" + (f" · +{b['extended']} extended" if b.get("extended") else "")
            elif ap.get("state") == "waiting":
                head = f"⏳ estimate {ap.get('turns')} turns: waiting for your approval (y / n / words)"
            elif ap.get("state") == "timeout":
                head = f"⏳ estimate {ap.get('turns')} turns: not approved yet (y in its console starts it)"
            elif ap.get("state") == "rejected":
                head = f"✖ estimate {ap.get('turns')} turns: not approved"
            elif b.get("turns"):     # a journey from before the approvals
                head = f"budget {b.get('used', 0)}/{b.get('turns')} turns · {est} turns of todo steps"
            else:
                head = f"estimate {est} turns"
            d.sec("PLAN", f"{done}/{len(plan)} done · {head} · <CR> its console · d delve")
            for it in plan:
                k = int(it["k"])
                st = str(it.get("status") or "todo")
                live = cy.get("sub") == k
                row = {"item": k, "n": n}
                if it.get("sub"):
                    row["sid"] = it["sub"]
                chips = []
                if st == "todo" and it.get("est"):
                    chips.append(["EST", f"{it['est']} turns", "Old"])
                if it.get("sub"):
                    sb = mem.sub(n, k)
                    if live:
                        chips.append(["TURN", f"{cy.get('turn')}/{cy.get('turns')}", "Run"])
                    else:
                        chips.append([st.replace("_", " ").upper(), f"{sb.get('used') or 0}/{sb.get('quota') or 0}"
                                      + ("+" if sb.get("extended") else ""), ITEM_EDGE.get(st, "Old")])
                    if it.get("rate") is not None:
                        r = int(it["rate"])
                        chips.append(["RETRO", f"{r:+d}", RATE_EDGE.get(r, "Old")])
                d.add(("  ", None), (f" {jn.ITEM_ICON.get('active' if live else st, '○')} {k}. ",
                                     f"XpfiEdge{'Run' if live else ITEM_EDGE.get(st, 'Old')}"), (" ", None),
                      (clip(it.get("text"), 110), "XpfiDim" if st == "dropped" else "XpfiName" if live else None),
                      (f"  {it['sub']}" if it.get("sub") else "", "XpfiCtxN"), row=dict(row, chips=chips))
                if st == "todo" and not it.get("steers"):
                    continue
                if it.get("event"):
                    d.add(("      ", None), (clip(it["event"], 110), "XpfiWhen"), row=row)
                if it.get("result") and st not in ("active",):
                    d.para(line1(it["result"], 300), "XpfiSay", first="      ↳ ", indent="        ", limit=2,
                           first_hl=ITEM_HL.get(st, "XpfiDim"), row=row)
                if it.get("retro"):
                    d.para(it["retro"], "XpfiMove", first="      ✎ ", indent="        ", limit=2,
                           first_hl="XpfiMove", row=row)
                for s_ in (it.get("steers") or [])[-2:]:
                    d.para(s_, "XpfiUser", first="      » ", indent="        ", limit=1, row=row)
        # the sub-context at work (else the last one walked): its evidence
        k_ev = cy.get("sub") or (mem.parse_sid((c.get("walk") or [""])[-1]) or (0, 0))[1]
        sb = mem.sub(n, k_ev) if k_ev else {}
        if sb:
            ev = sb.get("evidence") or []
            d.sec(f"SUB {sb.get('id')}", ("at work · " if cy.get("sub") == k_ev else f"{sb.get('status')} · ")
                  + f"{len(ev)} evidence · {rd.home_path(mem.sdir(n, k_ev))}")
            d.para(sb.get("item"), "XpfiName", first="  ", indent="  ", limit=2)
            for e in ev[-10:]:
                there = os.path.exists(str(e.get("path") or ""))
                d.add(("  ▸ ", "XpfiExport" if e.get("ok", True) else "XpfiErr"), (f"e{e.get('e')} ", "XpfiRid"),
                      (f"{e.get('action')} ", "XpfiAct"), (clip(e.get("what"), 60), "XpfiQuery"),
                      (f"  {rd.human_bytes(e.get('bytes'))} · {e.get('lines')} lines", "XpfiDim"),
                      ("" if there else "  (gone)", "XpfiWarn"), row={"file": e.get("path")} if there else None)
            for f in (sb.get("facts") or [])[-4:]:
                fp = mem.graph.get(f)
                if fp:
                    d.para(fp.get("text"), FACT_HL.get(fp.get("kind"), None), first=f"  ✎ {fp.get('kind')}: ",
                           limit=2, first_hl="XpfiInsight")
        if c.get("answer") and c.get("status") != "working":
            d.sec("ANSWER", when((c.get("requests") or [{}])[-1].get("ended")))
            d.para(c["answer"], "XpfiSay", first="  ◆ ", indent="    ", limit=10, first_hl="XpfiDone")
        if c.get("next"):
            d.para(c["next"], "XpfiMove", first="  ➜ ", limit=4)
        steers = c.get("steers") or []
        if steers:
            d.sec("STEERS", f"{len(steers)} · your words while it worked")
            for s_ in steers[-4:]:
                d.para(s_.get("text"), "XpfiUser", first=f"  » {s_.get('at') or ''} ", limit=2)

    # ----- BASE: xpfi's home
    def events_waiting(self) -> List[dict]:
        try:
            return self.agent.journey.base.events(("pending",), 50)
        except Exception:  # noqa: BLE001
            return []

    def base_msg(self) -> dict:
        """BASE: xpfi's home as a foldable tree (EVENTS · POCKET · EQUIPMENT · NAVIGATION · RESOURCE); xpfi keeps it."""
        mem, a = self.mem, self.agent
        j = a.journey
        bs = j.base
        bc = j.chat
        d = Doc()
        cy = a.cyc
        at = mem.state.get("at") or "base"
        if cy and cy.get("n"):
            where = (f"on {cy.get('sid')} · turn {cy.get('turn')}/{cy.get('turns')} · {cy.get('act') or ''}"
                     if cy.get("sid") else f"in c{cy.get('n')} · {cy.get('act') or cy.get('level') or ''}")
            d.add(("  ▶ ", "XpfiWarn"), (where, "XpfiName"), row={"n": cy.get("n")})
            d.add(("    ", None), (clip(cy.get("title"), 90), "XpfiDim"), row={"n": cy.get("n")})
        elif a.pending:
            d.add(("  ❓ ", "XpfiAsk"), (f"waits for you: {clip(a.pending.get('text'), 80)}", "XpfiAsk"))
        else:
            d.add(("  ⌂ ", "XpfiOk"), ("at base", "XpfiName"), (f"  · idle · last {at}" if at != "base" else "  · idle",
                                                              "XpfiDim"))
        if bc.busy:
            d.add(("  ⌂ ", "XpfiWarn"), ("chatting", "XpfiName"),
                  (f"  · turn {bc.turn[0]}/{bc.turn[1]}" if bc.turn else "", "XpfiDim"))
        if bc.suggestion:
            d.add(("  ⤴ ", "XpfiObj"), (clip(bc.suggestion.get("goal"), 70), "XpfiObj"), ("  ==== or y", "XpfiDim"))

        def fold(key: str, title: str, extra: str = "", depth: int = 0) -> bool:
            open_ = self.bfolds.get(key, True)
            pad = "  " * depth
            d.add((f"{pad}{'▾' if open_ else '▸'} ", "XpfiFold"), (title, "XpfiSection" if depth == 0 else "XpfiName"),
                  (f"  {extra}" if extra else "", "XpfiDim"), row={"bsec": key})
            return open_

        def leaf(key: str, *chunks, row: Optional[dict] = None):
            d.add(*chunks, row=dict(row or {}, under=key))

        o = self.ctxops()
        d.add(("◉ ", "XpfiFold"), ("CTX_Ops", "XpfiSection"), ("  contexts at work, queued, blocked · <CR> COP", "XpfiDim"),
              row={"cop": "ops", "chips": [["▶", str(o["ongoing"]), "Run"], ["⏳", str(o["scheduled"]), "Warn"],
                                           ["❓", str(o["blocked"]), "Ask"]]})
        evs = self.events_waiting()
        recent = [e for e in bs.events(None, 8) if e.get("status") != "pending"][-3:]
        if fold("EVENTS", "EVENTS", f"{len(evs)} waiting · {getattr(self.args, 'events', 'auto')} · events/inbox/"):
            if not evs and not recent:
                leaf("EVENTS", ("    (none: a .yaml / .json / .txt / .md file dropped into events/inbox/ dispatches xpfi)",
                                "XpfiDim"))
            for e in evs[-8:]:
                leaf("EVENTS", ("    ⚑ ", "XpfiWarn"), (f"e{e['id']} ", "XpfiRid"), (clip(e.get("title"), 70), None),
                     (f"  {e.get('source')} · {when(e.get('ts'))[5:]}", "XpfiDim"),
                     row={"ev": e["id"], "chips": [["EVENT", "waiting", "Ask"]]})
            for e in recent[::-1]:
                leaf("EVENTS", ("    ⚐ ", "XpfiDim"), (f"e{e['id']} ", "XpfiRid"), (clip(e.get("title"), 70), "XpfiDim"),
                     (f"  → c{e.get('c')}" if e.get("c") else f"  {e.get('status')}", "XpfiCtxN"),
                     row={"n": e.get("c")} if e.get("c") else None)
        notes = bs.pocket()
        if fold("POCKET", "POCKET", f"{len(notes)} notes · <CR> edit · a new"):
            if not notes:
                leaf("POCKET", ("    (empty: tips, tricks, memos, a survival guide: notes xpfi reads when they help)",
                                "XpfiDim"))
            for x in notes[:30]:
                leaf("POCKET", ("    ✎ ", "XpfiInsight"), (x["name"], "XpfiName"), (f"  {clip(x['first'], 60)}", "XpfiDim"),
                     row={"file": x["path"], "edit": True})
        tools, docs, cstates = mem.tools(), bs.documents(), self.conn_states()
        if fold("EQUIPMENT", "EQUIPMENT", f"{len(tools)} tools · {len(docs)} documents · {len(self.conns)} databases"):
            if not tools and not docs and not self.conns:
                leaf("EQUIPMENT", ("    (xpfi keeps its tools and documents here; ===a <name> <url> adds a database)",
                                   "XpfiDim"))
            if tools and fold("EQUIPMENT/tool", "tool", str(len(tools)), 1):
                for t in tools[:30]:
                    leaf("EQUIPMENT/tool", ("      ⚒ ", "XpfiAct"), (t["name"], "XpfiName"),
                         (f"({', '.join(t.get('params') or [])}) v{t.get('version')}", "XpfiDim"),
                         (f"  {t['engine']}" if t.get("engine") else "", "XpfiConnName"),
                         (f"  {clip(t.get('description'), 50)}", "XpfiDim"), row={"tool": t["name"]})
            if docs and fold("EQUIPMENT/document", "document", str(len(docs)), 1):
                for x in docs[:30]:
                    leaf("EQUIPMENT/document", ("      ▤ ", "XpfiExport"), (os.path.splitext(x["name"])[0], "XpfiName"),
                         (f"  {clip(x['first'], 60)}", "XpfiDim"), row={"file": x["path"], "edit": True})
            if cstates and fold("EQUIPMENT/database", "database", str(len(cstates)), 1):
                for cs in cstates:
                    leaf("EQUIPMENT/database", ("      ⛁ ", "XpfiSConn"), (cs["name"], "XpfiConnName"),
                         (f"  {cs['engine']} ", "XpfiDim"),
                         ("●" if cs["status"] == "up" else "✘" if cs["status"] == "down" else "…",
                          "XpfiUp" if cs["status"] == "up" else "XpfiErr" if cs["status"] == "down" else "XpfiDim"),
                         row={"schema": cs["name"]})
        trails = bs.trails()
        tr = [t for t in trails if t["kind"] == "trail"]
        rc = [t for t in trails if t["kind"] != "trail"]
        if fold("NAVIGATION", "NAVIGATION", f"{len(tr)} trails · {len(rc)} to recall"):
            if not trails:
                leaf("NAVIGATION", ("    (trails and context points to recall: kept by xpfi or written by you)", "XpfiDim"))
            for key, title, group in (("NAVIGATION/trail", "trail", tr), ("NAVIGATION/recall", "context-to-recall", rc)):
                if group and fold(key, title, str(len(group)), 1):
                    for t in sorted(group, key=lambda t: -t["mtime"])[:20]:
                        leaf(key, ("      ⤳ " if t["kind"] == "trail" else "      ⌖ ", "XpfiMove"), (t["name"], "XpfiName"),
                             (f"  {' → '.join(t['points'][:6])}", "XpfiCtxN"),
                             (f"  {clip(t['why'], 40)}" if t["why"] else "", "XpfiDim"),
                             row={"file": t["path"], "edit": True})
        res = j.res.all()
        byc: Dict[str, List[dict]] = {}
        for r in res:
            byc.setdefault(r["class"], []).append(r)
        if fold("RESOURCE", "RESOURCE", f"{len(res)} endpoints · {len(byc)} classes · <CR> COP"):
            if not res:
                leaf("RESOURCE", ("    (every endpoint xpfi uses in a task lands here, classified by xpfi: "
                                  "<class>/<instance>.md)", "XpfiDim"))
            for cls in sorted(byc):
                rs = byc[cls]
                key = f"RESOURCE/{cls}"
                if fold(key, cls, str(len(rs)), 1):
                    for r in sorted(rs, key=lambda r: r["instance"]):
                        u = re.sub(r"^[a-z+]+://", "", r["uri"])
                        last = (r.get("seen") or [{}])[-1].get("sid", "")
                        leaf(key, ("      ◈ ", "XpfiRes" if r.get("classified") else "XpfiDim"),
                             (r["instance"], "XpfiName"), (f"  {clip(u, 44)}", "XpfiCtxN"),
                             (f"  {r.get('uses')}×" + (f" · {last}" if last else ""), "XpfiDim"),
                             ("" if r.get("classified") else "  guess", "XpfiWarn"),
                             row={"res": r["path"]})
        return d.msg("base", events=len(evs), at=at, pocket=len(notes), resources=len(res))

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
        d.add((f"{o.cli.name} ", "XpfiLabel"), (o.cli.desc().split(" ", 1)[-1] if dk.get("ok") else
                                                   f"not available: {dk.get('error') or o.cli.error or '?'}",
                                                   "XpfiDim" if dk.get("ok") else "XpfiWarn"),
              (f"  · monitor every {o.interval():.0f} s" if o.thread is not None else "  · monitor off (===mon on)",
               "XpfiDim"), (f"  · seen {when(snap.get('ts'))}" if snap.get("ts") else "", "XpfiWhen"))
        cs = snap.get("containers") or {}
        links = snap.get("links") or {}
        by_ct = {v: k for k, v in links.items()}
        watched = [x for x in snap.get("watched") or [] if x in cs]
        d.sec("CONTAINERS", f"{len(watched)} · <CR> pins · L logs · K inspect · B backup")
        nw = min(32, max([18] + [len(x) for x in watched]))
        if not watched:
            d.add(("  no database containers seen", "XpfiDim"))
        for name in watched:
            c = cs[name]
            st = (snap.get("stats") or {}).get(name) or {}
            conn = by_ct.get(name, "")
            pg = (snap.get("pings") or {}).get(conn) or {}
            up = c["running"] and c.get("health") != "unhealthy"
            cpu = o.series.get((name, "cpu")) or []
            d.add((" ● " if up else " ✘ ", "XpfiUp" if up else "XpfiDown"), (f"{name:<{nw}} ", "XpfiName"),
                  (f"{clip(c['image'], 28):<28} ", "XpfiDim"),
                  (f"{ops.state_text(c):<28} ", "XpfiUp" if up else "XpfiDown"),
                  (f"cpu {st['cpu']:5.1f}% " if st.get("cpu") is not None else "", "XpfiMeta"),
                  (f"mem {rd.human_bytes(st.get('mem')):>8} " if st.get("mem") else "", "XpfiMeta"),
                  (ops.spark(cpu) + " " if cpu and c["running"] else "", "XpfiBar"),
                  (f"⇄ {conn} " if conn else "", "XpfiConnName"),
                  ((f"{rd.fmt_ms(pg.get('ms'))}" if pg.get("ok") else "DOWN") if conn and pg else "",
                   "XpfiDim" if pg.get("ok") else "XpfiDown"),
                  row={"ct": name, "conn": conn})
            if c.get("ports"):
                d.add(("     ", None), (ops.ports_text(c), "XpfiDim"),
                      ("  " + ", ".join(ops.vol_name(m) for m in c["mounts"][:2]) if c["mounts"] else "",
                       "XpfiDim"), row={"ct": name, "conn": conn})
        loose = [k for k in (snap.get("pings") or {}) if k not in links]
        for k in loose:
            pg = snap["pings"][k]
            d.add((" ● " if pg.get("ok") else " ✘ ", "XpfiUp" if pg.get("ok") else "XpfiDown"),
                  (f"{k:<{nw}} ", "XpfiConnName"), ("(no container) ", "XpfiDim"),
                  (rd.fmt_ms(pg.get("ms")) if pg.get("ok") else f"DOWN {clip(pg.get('error'), 60)}",
                   "XpfiDim" if pg.get("ok") else "XpfiDown"), row={"conn": k})
        incs = mem.incidents()
        live = [x for x in incs if x.get("status") != "resolved"]
        if incs:
            d.sec("INCIDENTS", f"{len(live)} not resolved · <CR> its context")
            for x in (live + [y for y in incs if y.get("status") == "resolved"][-5:])[::-1][:14]:
                d.add(("  ⚠ " if x.get("status") != "resolved" else "  ✔ ", INC_HL.get(x.get("status"), "XpfiDim")),
                      (f"i{x['id']} ", "XpfiRid"), (f"sev{x.get('sev')} ", SEV_HL.get(x.get("sev"), "XpfiDim")),
                      (f"{x.get('status'):<13} ", INC_HL.get(x.get("status"), "XpfiDim")),
                      (clip(x.get("title"), 70), None), (f"  {when(x.get('opened'))[5:]}", "XpfiWhen"),
                      (f"  c{x['context']}" if x.get("context") else "", "XpfiCtxN"),
                      row={"i": x["id"], "n": x.get("context")})
                if x.get("lesson"):
                    d.para(x["lesson"], "XpfiMove", first="      lesson: ", limit=2, row={"i": x["id"],
                                                                                         "n": x.get("context")})
        bks = mem.backups()
        if bks:
            d.sec("BACKUPS", f"{len(bks)} · <CR> opens the file")
            for b in bks[::-1][:8]:
                v = b.get("verify") or {}
                ok = b.get("ok") and v.get("ok") is not False
                there = b.get("ok") and not b.get("removed") and os.path.exists(str(b.get("path") or ""))
                d.add(("  ⛃ ", "XpfiOk" if ok else "XpfiErr"), (f"b{b['id']} ", "XpfiRid"),
                      (f"{b.get('conn')} ", "XpfiConnName"), (f"{when(b.get('ts'))[5:]} ", "XpfiWhen"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else "FAILED ", "XpfiMeta" if b.get("ok")
                       else "XpfiErr"),
                      (("✔ " if v.get("ok") else "✘ " if v.get("ok") is False else "") + clip(v.get("detail") or
                                                                                           b.get("error"), 60),
                       "XpfiDim" if ok else "XpfiWarn"),
                      ("  (removed)" if b.get("removed") else "", "XpfiDim"),
                      row={"b": b["id"], "file": b.get("path")} if there and os.path.isfile(str(b.get("path")))
                      else {"b": b["id"]})
        au = [r for r in mem.audit_tail("", 200) if r.get("level") != "read" or not r.get("ok")][-8:]
        if au:
            d.sec("AUDIT", "the latest writes and failures (===au)")
            for r in au[::-1]:
                d.add(("  ", None), (str(r.get("ts"))[11:19] + " ", "XpfiWhen"), (f"{r.get('who')} ", "XpfiLabel"),
                      (f"{r.get('op')} ", "XpfiAct"), (f"{r.get('target') or ''} ", "XpfiConnName"),
                      ("ok " if r.get("ok") else "FAILED ", "XpfiOk" if r.get("ok") else "XpfiErr"),
                      (f"[{r.get('approval')}] " if r.get("approval") and r.get("approval") != "read" else "",
                       "XpfiDim"), (clip(line1(r.get("text")), 90), "XpfiQuery"), row={"n": r.get("c")}
                      if r.get("c") else None)
        st = self.ops_state()
        return d.msg("ops", incidents=st["incidents"], down=st["down"])

    # ----- CONTEXTS
    def ctxs_msg(self) -> dict:
        mem = self.mem
        cards = mem.cards()
        cur = mem.current
        by = {int(c["n"]): c for c in cards}
        d = Doc()
        if not cards:
            d.add((" no contexts yet: a line typed at base launches a journey", "XpfiDim"))
        pull = {int(k): e for k, e in ((by.get(cur) or {}).get("magnets") or {}).items()
                if e.get("state") == "magnet"} if cur else {}
        viewed = self.viewed()
        # a flat list of contexts (newest first); the only nesting: a context's sub-contexts, folded like a folder
        for n in sorted(by, reverse=True):
            c = by[n]
            st = str(c.get("status") or "?")
            plan = c.get("plan") or []
            subs = [it for it in plan if it.get("sub")]
            chips = [[st.upper(), f"{len(c.get('results') or [])} r", EDGE.get(st, "Old")]]
            if plan:
                chips[0][1] = f"{sum(1 for x in plan if x.get('status') == 'done')}/{len(plan)}"
            if c.get("conn"):
                chips.append(["DB", str(c["conn"]), "Old"])
            if n in pull:
                chips.insert(0, ["🧲", f"{float(pull[n].get('s') or 0):.1f}", "Mag"])
            open_ = self.folds.get(n, n in (cur, viewed))
            fold = ("▾ " if open_ else "▸ ") if subs else "  "
            d.add(("▶ " if n == cur else "  ", "XpfiCur"), (fold, "XpfiRule"), (f"c{n:<3} ", "XpfiCtxN"),
                  ("⚑ " if c.get("event") else "", "XpfiWarn"), ("⇄ " if c.get("components") else "", "XpfiMove"),
                  (clip(c.get("title"), 90), "XpfiName" if n == cur else None),
                  (f"  {when(c.get('updated') or c.get('created'))[5:]}", "XpfiWhen"),
                  row={"n": n, "chips": chips, "fold": bool(subs)})
            if not (subs and open_):
                continue
            for i, it in enumerate(subs):
                st = str(it.get("status") or "")
                sc = [[st.replace("_", " ").upper(), f"{it.get('used') or 0}/{it.get('quota') or it.get('est') or '?'}",
                       ITEM_EDGE.get(st, "Old")]]
                if it.get("rate") is not None:
                    sc.append(["RETRO", f"{int(it['rate']):+d}", RATE_EDGE.get(int(it["rate"]), "Old")])
                d.add(("    ", None), ("└ " if i == len(subs) - 1 else "├ ", "XpfiRule"), (f"{it['sub']} ", "XpfiCtxN"),
                      (f"{jn.ITEM_ICON.get(st, '○')} ", ITEM_HL.get(st)), (clip(it.get("text"), 70), ITEM_HL.get(st)),
                      row={"n": n, "sid": it["sub"], "chips": sc})
        return d.msg("ctxs", cur=cur, total=len(cards))

    def render(self, force: bool = False):
        mem = self.mem
        base = mem.home
        sig = []
        try:
            for name in sorted(os.listdir(base)):
                if not re.match(r"^c\d+$", name):
                    continue
                p = os.path.join(base, name, "card.yaml")
                if os.path.isfile(p):
                    sig.append((name, os.path.getmtime(p)))
            for rel in (core.POCKET_DIR, core.TOOL_DIR, core.DOC_DIR, core.TRAIL_DIR, core.RECALL_DIR,
                        os.path.join("events", "done")):
                dd = os.path.join(base, rel)
                sig.append((rel, os.path.getmtime(dd) if os.path.isdir(dd) else 0,
                            sum(os.path.getmtime(os.path.join(dd, f)) for f in os.listdir(dd)) if os.path.isdir(dd)
                            else 0))
        except OSError:
            pass
        cy = self.agent.cyc
        sig.append(("cyc", cy.get("sid"), cy.get("turn"), cy.get("act"), bool(self.agent.pending)))
        sig.append(("ops", self.ops_gen, self.agent.busy, len(self.agent.jobs), str(self.agent.job_now)[:80]))
        bc = self.agent.journey.chat
        sig.append(("base", bc.busy, bc.turn, (bc.suggestion or {}).get("goal"), len(self.agent.journey.res.reg),
                    sorted(self.bfolds.items()), self.cop_v, self.cop["mode"], self.cop["path"], self.cop["unseen"],
                    os.path.getmtime(self.cop["path"]) if self.cop["path"] and os.path.exists(self.cop["path"]) else 0,
                    os.path.getmtime(self.agent.journey.res.reg_path)
                    if os.path.exists(self.agent.journey.res.reg_path) else 0))
        view = self.viewed()
        key = json.dumps([sig, mem.current, view, mem.graph.version, self.schema_v, self.ops_v, sorted(self.folds.items()),
                          [(k, (v or {}).get("status")) for k, v in self.agent.cstate.items()]], default=str)
        if not force and key == self.sent.get("render"):
            return
        self.sent["render"] = key
        for msg in (self.base_msg(), self.ctxs_msg(), self.card_msg(view), self.schema_msg(view), self.ops_msg(),
                    self.cop_msg()):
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
                if time.time() - self.events_t > 3:
                    self.events_t = time.time()
                    self.poll_events()
                if self.cop["mode"] == "ops" and \
                        time.time() - self.ops_t >= max(1.0, float(getattr(self.args, "ops_refresh", 60) or 60)):
                    self.ops_gen += 1
                if not self.llm.up and not self.agent.busy and time.time() - self.probe_t > 15:
                    self.probe_t = time.time()
                    self.llm.ready()
                self.emit_state()
                self.render()
            except Exception as e:  # noqa: BLE001
                logw(f"xpfi: render error: {type(e).__name__}: {e}", "ErrorMsg")
                time.sleep(1)

    # ----- events: a file in events/inbox/ (or ===ev) dispatches xpfi from base
    def poll_events(self):
        bs = self.agent.journey.base
        mode = str(getattr(self.args, "events", "auto") or "auto")
        if mode == "off":
            return
        for p in bs.inbox():
            ev = bs.take_event(p)
            self.say(f"⚑ event e{ev['id']} from {ev.get('source')}: {clip(ev.get('title'), 100)}", "XpfiWarn", c=0)
            self.on_cop({"ts": utc_now(), "kind": "event", "title": f"⚑ event e{ev['id']} from {ev.get('source')}: "
                                                                    f"{clip(ev.get('title'), 120)}"})
            emit({"t": "alert", "text": f"xpfi: event e{ev['id']}: {clip(ev.get('title'), 80)}"})
            self.dirty.set()
        if mode != "auto" or self.agent.busy or self.agent.jobs or self.agent.pending:
            return
        waiting = self.events_waiting()
        if waiting and str(waiting[0].get("dispatch") or "").lower() not in ("no", "false", "ask", "manual"):
            self.dispatch(waiting[0])

    def dispatch(self, ev: dict):
        ev = dict(ev, status="dispatching")
        self.agent.journey.base.save_event(ev)
        self.say(f"⌂ base → a journey for event e{ev['id']}: {clip(ev.get('title'), 100)}", "XpfiObj", c=0)
        self.view = None
        self.agent.dispatch_event(ev)

    # ----- input
    def shell(self):
        while self.running:
            try:
                item = self.inputs.get(timeout=0.5)
            except queue.Empty:
                continue
            text, c = item[0], item[1]
            try:
                self.on_input(text, c, item[2] if len(item) > 2 else "")
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {e}", "XpfiErr", c=None)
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
        self.say(f" ◆ context c{n}: {clip(text, 80)} · {when(utc_now())} ", "XpfiObj", c=n)
        return n

    def on_input(self, text: str, c: Optional[int] = None, cwd: str = ""):
        t = text.strip()
        if not t:
            return
        a, mem = self.agent, self.mem
        if cwd and os.path.isdir(os.path.expanduser(cwd)):
            a.cwd_hint = cwd
        cur = mem.current
        at_base = c == 0
        c = int(c) if isinstance(c, (int, float)) and mem.exists(int(c)) else None
        if c is None and not at_base and not cur:
            at_base = True           # no context yet: the line is for the base
        here = c or cur
        head, _, rest = t.partition(" ")
        rest = rest.strip()
        self.tl.c = None

        def echo(where):
            p_ = a.pending
            secret = bool(p_ and p_.get("kind") == "secret" and not head.startswith("==="))
            self.say("» " + ("•" * min(len(t), 12) + "  (hidden)" if secret else t), "XpfiUser", c=where)

        # ===ty <text> / ===eof: into the stdin of the command running here (a question it asked, or none it showed)
        if head in ("===ty", "===eof"):
            p = a.pending
            where = 0 if at_base else here
            if p and p.get("kind") in ("input", "secret") and p.get("c") in (where, None):
                echo(where)
                a.answer("^D" if head == "===eof" else rest)
                return
            self.say(f"» {head} " + ("•••" if head == "===ty" and rest else ""), "XpfiUser", c=where)
            r = a.journey.live_input(int(where or 0), None if head == "===eof" else rest)
            return self.say(f"   ⌨ {r}", "XpfiDim", c=where)

        # an answer to what xpfi asks: typed in the console of the context that asks (at base: y / n / a / a number)
        p = a.pending
        if p and not head.startswith("===") and not t.startswith("!"):
            pc = p.get("c")
            short = bool(jn.YES_RE.match(t) or jn.NO_RE.match(t) or re.match(r"^(a|always|(y\s+)?\d{1,3})$", t, re.I))
            free = p.get("kind") in ("input", "secret", "handoff") and not pc   # a question at base takes any line
            if (at_base and (short or free)) or (not at_base and (c is None or pc is None or c == pc)):
                chat = a.journey.chat
                if at_base and pc and jn.YES_RE.match(t) and chat.suggestion and not chat.busy:
                    pass                # at base, y is for xpfi's suggestion (a journey's question waits in its console)
                else:
                    echo(0 if at_base else (pc or here))
                    a.answer(t)
                    return
        if t.lower() in ("exit", "quit", ":q"):
            echo(None)
            return self.say("(xpfiq or :XpfiQuit stops xpfi; q goes back to your tab)", "XpfiDim", c=None)
        if head in ("===h", "===?") or t == "?":
            echo(None)
            self.say(core.HELP, None, c=None)
            return self.say(TUI_HELP, "XpfiDim", c=None)
        if head in NET_CMDS:
            echo(None)
            return self.net_command(t)
        if head in ("===home", "===base"):
            self.view = 0
            emit({"t": "view", "c": 0})
            return
        # ====c1 <text> / ====c1.6 <text>: a new journey born from c1 (c1.6: its step 6 is the emphasis), typed at
        # base or in any console (it names its parent)
        der = lin.parse_derive(head) if head.startswith("====c") else None
        if der is not None:
            return self.launch_derived(rest, der, 0 if at_base else here)
        # ====[c1,c4r,c8.5] <goal>: a scheduler over those contexts (r: read-only), typed at base or in any console
        sp = sch.parse(t) if t.startswith("====[") else None
        if sp is not None:
            return self.launch_scheduler(sp[0], sp[1], sp[2], 0 if at_base else here)
        # the base conversation: casual, at home: xpfi handles a line right here (at most --base-turns turns);
        # ==== <goal> launches a journey, ==== alone (or y) the one xpfi suggested
        if at_base and (head == "====" or (not head.startswith("===") and not t.startswith("!"))):
            chat = a.journey.chat
            self.say(f"» {t}", "XpfiUser", c=0)
            if head == "====" or (jn.YES_RE.match(t) and chat.suggestion and not chat.busy):
                sug = None if rest else chat.take_suggestion()
                goal = rest or (sug or {}).get("goal")
                if not goal:
                    return self.say("⌂ ==== <goal> launches a journey (or ==== / y right after xpfi suggests one)",
                                    "XpfiDim", c=0)
                return self.launch_from_base(goal, sug)
            if chat.busy:
                self.say("   (xpfi answers it after the line before)", "XpfiDim", c=0)
            chat.submit(t)
            return
        if head in JOURNEY_CMDS:
            return self.journey_command(t, head, rest, here)
        if head == "====":
            echo(here)
            return self.say("⌂ new journeys start at base (gb, or click BASE): a context's console steers that context "
                            "only — your line was not sent", "XpfiWarn", c=here)
        if head == "===x" and at_base and a.journey.chat.busy:
            echo(0)
            a.journey.chat.stop()
            return self.say("✖ the base chat stops", "XpfiWarn", c=0)
        if head == "===x":
            echo(here)
            self.awaiting = False
            d = a.dispatch
            if d and here == d.get("n") and a.interrupt("cancel"):
                return self.say(f"✖ {d['ref']} stops (cancelled by you): its scheduler c{d['s']} takes over",
                                "XpfiWarn", c=here)
            if a.busy or a.jobs:
                a.stop()
                return self.say("✖ stops after this turn", "XpfiWarn", c=here)
            return self.say("(nothing running)", "XpfiDim", c=here)
        if head == "===g":
            n = int(rest.lstrip("c")) if rest.lstrip("c").isdigit() else 0
            echo(None)
            if not n:
                return self.say("===g <n>: go to context n (===l lists them)", "XpfiWarn", c=None)
            self.view = None
            self.tl.c = n if mem.exists(n) else None
            a.goto(n)
            return
        if head == "===l":
            echo(None)
            for cc in mem.cards()[-30:]:
                self.say(f"  {'▶' if cc['n'] == cur else ' '} c{cc['n']:<3} {cc.get('status'):<8} "
                         f"{clip(cc.get('title'), 70)}" + (f"  ← c{cc['tail']}" if cc.get("tail") else "") +
                         f"  {when(cc.get('updated'))}", "XpfiDim", c=None)
            return
        if head == "===t":
            echo(None)
            tools = mem.tools()
            if not tools:
                return self.say("no tools yet: xpfi makes one (make_tool) when a job repeats", "XpfiDim", c=None)
            for tl in tools:
                self.say(f"  ⚒ {tl['name']}({', '.join(tl.get('params') or [])}) v{tl.get('version')} "
                         f"[{tl.get('engine') or 'any'}] {clip(tl.get('description'), 100)} · by {tl.get('by')}",
                         "XpfiAct", c=None)
                for i, s in enumerate(tl.get("steps") or [], 1):
                    self.say(f"      {i}. {clip(line1(s), 200)}", "XpfiQuery", c=None)
            return
        if head == "===r":
            echo(here)
            hits = mem.recall(rest or (mem.card(here).get("goal") if here else ""), here, k=10)
            if not hits:
                return self.say("nothing recalled", "XpfiDim", c=here)
            for h in hits:
                self.say(f"  ⤳ {clip(h['line'], 200)}  ({h['why']})", "XpfiMove", c=here)
            return
        if head == "===n":
            echo(None)
            parts = rest.split()
            if parts and parts[0].isdigit():
                self.args.quota = max(2, min(self.args.quota_max, int(parts[0])))
            if len(parts) > 1 and parts[1].isdigit():
                self.args.budget = max(4, min(400, int(parts[1])))
            return self.say(f"quota per sub-context: {self.args.quota} (xpfi picks 2-{self.args.quota_max}) · a request "
                            f"for more turns adds {self.args.budget} at most (you approve it) · a step's extension: "
                            f"once, +{self.args.extend} at most · approvals wait {int(self.args.approve_timeout)} s",
                            "XpfiDim", c=None)
        if head == "===k":
            echo(None)
            self.llm.think = not self.llm.think
            return self.say(f"thinking {'on' if self.llm.think else 'off'}", "XpfiDim", c=None)
        if head == "===y":
            echo(None)
            a.auto_yes = not a.auto_yes
            return self.say("writes: " + ("run without asking (destructive statements still ask)" if a.auto_yes
                                          else "ask first"), "XpfiWarn" if a.auto_yes else "XpfiDim", c=None)
        if head == "===m":
            echo(None)
            return self.say(f"graph: {mem.graph.sync()}", "XpfiDim", c=None)
        if head == "===a":
            echo(None)
            return self.add_conn(rest)
        if head == "===s":
            echo(None)
            names = [rest] if rest else list(self.conns)
            for nm in names:
                if nm not in self.conns:
                    self.say(f"no connection {nm}", "XpfiWarn", c=None)
                    continue
                threading.Thread(target=lambda x=nm: self.say("⛁ " + a.refresh_schema(x, True), "XpfiDim", c=None),
                                 daemon=True).start()
            return
        if head == "===u":
            echo(here)
            if not here:
                return self.say("no context yet", "XpfiWarn", c=None)
            if rest not in self.conns:
                return self.say(f"===u <conn>: one of {', '.join(self.conns) or '(none: ===a)'}", "XpfiWarn",
                                c=here)
            same = mem.card(here).get("conn") == rest
            a.set_conn(here, rest, "picked with ===u", by="you")   # it stays until a request names another one
            if same:
                self.say(f"c{here} works on {a.conn_line(rest)}", "XpfiMove", c=here)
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
                            "(no export running here; ===fx all: every context)", "XpfiWarn" if k else "XpfiDim",
                            c=here)
        if head == "===f" and (not rest or rest == "all"):
            echo(here)
            xs = mem.exports(None if rest == "all" or not here else here)
            run = [(rid, j) for rid, j in a.exports.items() if rest == "all" or j.get("n") == here]
            for rid, j in run:
                self.say(f"  ⇩ c{j['n']} r{rid} writing… → {rd.home_path(j['path'])}", "XpfiMove", c=here)
            for x in xs[-30:]:
                there = os.path.exists(str(x.get("path") or ""))
                self.say(f"  ⇩ c{x.get('c')} r{x.get('r')} · {rd.fmt_num(x.get('rows'))} "
                         f"{rd.export_unit(x.get('format'))} · {x.get('format')} · "
                         f"{rd.human_bytes(x.get('bytes'))} → {rd.home_path(x.get('path'))}"
                         + ("" if there else " (gone)") + ("" if x.get("complete") else f" ⚠ {x.get('note')}"),
                         "XpfiDim" if there else "XpfiWarn", c=here)
            if not xs and not run:
                self.say("no exports here yet: ===f [csv|jsonl] <query> writes a whole result to a file, ===f "
                         "[raw|csv|jsonl] @container <cmd> a container command's output; a big result goes to one by "
                         "itself" + ("" if rest == "all" else " · ===f all: every context"),
                         "XpfiDim", c=here)
            return
        if head in ("===ct", "===dk", "===lg", "===ps", "===bk", "===rs", "===pv", "===pf", "===mon", "===in", "===ir", "===au",
                    "===hi", "===mg"):
            return self.ops_command(t, head, rest, c, here)
        if head in ("===e", "===b", "===st", "===f") or t.startswith("!"):
            return self.direct(t, head, rest, c)
        if head == "===c":
            n = here
            if not n:
                return self.say("no context yet: type a goal at base", "XpfiWarn", c=None)
            return self.steer_context(n, rest or "y" if (mem.card(n).get("approval") or {}).get("state") == "timeout"
                                      else rest or "go on with the plan", t)
        if head.startswith("==="):
            echo(None)
            return self.say(f"unknown command {head} (===h)", "XpfiWarn", c=None)
        # a context's console: steering updates for that context only (never a new context or a new plan)
        self.tl.c = here
        m = re.match(r"^(?:c(\d+)\.|#)(\d+)[:\s]\s*(.+)$", t, re.S)
        if m and (not m.group(1) or int(m.group(1)) == here):
            return self.steer_item(here, int(m.group(2)), m.group(3).strip(), t)
        return self.steer_context(here, t, t)

    def steer_context(self, n: int, text: str, t: str):
        """Words for context n: read at its next turn while it works; else its journey resumes on its plan (the
        estimate goes to the user for approval first)."""
        a, mem = self.agent, self.mem
        self.say(f"» {t}", "XpfiUser", c=n)
        d = a.dispatch
        if a.busy and d and d.get("s") == n and a.interrupt("paused", text):
            return self.say(f"   ⇄ {d['ref']} pauses: c{n} takes the LLM back to answer you (preemption)", "XpfiMove",
                            c=n)
        if a.busy and (a.cyc or {}).get("n") == n:
            a.steer.append(text)
            where = (a.cyc or {}).get("sid") or "the plan"
            return self.say(f"   ↪ xpfi reads it at the next turn ({where})", "XpfiDim", c=n)
        run = self.at_work()
        self.view = None
        a.resume(n, text)
        if run:
            return self.say(f"   ↪ kept: c{n} resumes with it when c{run} ends (its plan comes to you for approval)",
                            "XpfiDim", c=n)
        return None

    # ----- the journey's commands
    def steer_item(self, n: int, k: int, text: str, t: str):
        mem, a = self.mem, self.agent
        it = a.journey.item(mem.card(n), k)
        self.say(f"» {t}", "XpfiUser", c=n)
        if not it:
            return self.say(f"no item {k} in c{n}'s plan", "XpfiWarn", c=n)
        mem.update(n, lambda cc: a.journey.item(cc, k).setdefault("steers", []).append(text))
        mem.steer(n, f"[item {k}] {text}", "steer")
        live = a.busy and (a.cyc or {}).get("n") == n
        self.say(f"   ↪ kept on item {k} ({it.get('sub') or 'not delved yet'}): "
                 + ("read at its next turn" if live and (a.cyc or {}).get("sub") == k else
                    "read when xpfi works on it" + ("" if live else " (===c to go on)")), "XpfiDim", c=n)

    def journey_command(self, t: str, head: str, rest: str, here: Optional[int]):
        """===d <k> delve next · ===gu give up the step at work · ===i <k> <text> steer an item · ===sub <c3.2> · ===pk
        pocket · ===eq equipment · ===tr navigation · ===ev events. None: not one of them."""
        mem, a = self.mem, self.agent
        bs = a.journey.base
        if head == "===d":
            if not (here and rest.strip().lstrip("#").isdigit()):
                return self.say("===d <item>: xpfi delves into that plan item next", "XpfiWarn", c=None)
            k = int(rest.strip().lstrip("#"))
            self.say(f"» {t}", "XpfiUser", c=here)
            msg = f"the user asks: delve into item {k} next"
            if a.busy and (a.cyc or {}).get("n") == here:
                a.steer.append(msg)
                return self.say("   ↪ read at the next pick", "XpfiDim", c=here)
            return a.submit(here, msg)
        if head == "===gu":
            self.say(f"» {t}", "XpfiUser", c=here)
            if not (a.busy and (a.cyc or {}).get("sid")):
                return self.say("(no sub-context at work)", "XpfiDim", c=here)
            a.giveup.set()
            return self.say(f"   ⊘ {(a.cyc or {}).get('sid')} ends at its next turn (given up by you); the journey goes on",
                            "XpfiWarn", c=here)
        if head == "===i":
            m = re.match(r"^#?(\d+)\s+(.+)$", rest, re.S)
            if not (here and m):
                return self.say("===i <item> <text>: words for that plan item (read when xpfi works on it)", "XpfiWarn",
                                c=None)
            return self.steer_item(here, int(m.group(1)), m.group(2).strip(), t)
        if head == "===sub":
            nk = mem.parse_sid(rest) or ((here, int(rest.lstrip("#"))) if here and rest.lstrip("#").isdigit() else None)
            self.say(f"» {t}", "XpfiUser", c=here)
            sb = mem.sub(*nk) if nk else {}
            if not sb:
                return self.say("===sub c<n>.<k>: a sub-context's card (no such one)", "XpfiWarn", c=here)
            r = sb.get("retro") or {}
            self.say(f"  {sb['id']} · {sb.get('item')}", "XpfiObj", c=here)
            self.say(f"    {sb.get('status')} · {sb.get('used')}/{sb.get('quota')} turns"
                     + (f" (+{sb['extended']} extended)" if sb.get("extended") else "") + f" · mode {sb.get('mode')}"
                     + f" · {len(sb.get('visits') or [])} visits · {when(sb.get('started'))} → {when(sb.get('ended'))}",
                     "XpfiDim", c=here)
            if sb.get("result"):
                self.say(f"    ↳ {clip(sb['result'], 600)}", "XpfiSay", c=here)
            if r:
                self.say(f"    retro {int(r.get('rate') or 0):+d} ✎ {r.get('comment')}", "XpfiMove", c=here)
            for e in sb.get("evidence") or []:
                self.say(f"    e{e.get('e')} {e.get('action')} {clip(e.get('what'), 70)} → {rd.home_path(e.get('path'))}"
                         f" ({rd.human_bytes(e.get('bytes'))})", "XpfiDim", c=here)
            return
        if head == "===re":            # RESOURCE: list, or show one in the COP; ===re classify: xpfi classifies now
            self.say(f"» {t}", "XpfiUser", c=None)
            res = a.journey.res
            if rest.strip() in ("classify", "c"):
                todo = len(res.unclassified())
                if not todo:
                    return self.say("◈ every resource is classified", "XpfiDim", c=None)
                self.say(f"◈ xpfi classifies {todo} resources…", "XpfiDim", c=None)

                def go():
                    got = a.journey.classify_resources(40)
                    self.say(f"◈ {got} of {todo} classified", "XpfiOk" if got else "XpfiWarn", c=None)
                threading.Thread(target=go, daemon=True).start()
                return
            if rest:
                path = self.cop_file(rest)
                if not path:
                    return self.say(f"no resource {rest!r} (===re lists them)", "XpfiWarn", c=None)
                self.cop.update(mode="file", path=path)
                self.dirty.set()
                return emit({"t": "view", "c": 0})
            rs = res.all()
            if not rs:
                return self.say("◈ no resource yet: every endpoint xpfi uses in a task lands in base/resource/",
                                "XpfiDim", c=None)
            for r in rs[:80]:
                self.say(f"  ◈ {r['class']}/{r['instance']:<24} {clip(r['uri'], 70)}  {r.get('uses')}×"
                         + ("" if r.get("classified") else "  (guess)"), "XpfiDim", c=None)
            return self.say("===re <class/instance> shows one in COP · ===re classify", "XpfiDim", c=None)
        if head == "===pk":
            self.say(f"» {t}", "XpfiUser", c=None)
            if rest:
                name = re.sub(r"[^\w.-]+", "_", rest).strip("_.") or "note"
                if not os.path.splitext(name)[1]:
                    name += ".md"
                path = os.path.join(mem.home, core.POCKET_DIR, name)
                if not os.path.exists(path):
                    dg.atomic_write(path, f"# {os.path.splitext(name)[0]}\n\n")
                emit({"t": "open", "path": path})
                return self.say(f"✎ pocket {name}: opened in your tab (xpfi reads its first line in every journey)",
                                "XpfiDim", c=None)
            notes = bs.pocket()
            for x in notes:
                self.say(f"  ✎ {x['name']} ({rd.human_bytes(x['bytes'])}) {clip(x['first'], 90)}", "XpfiDim", c=None)
            return self.say(f"{len(notes)} pocket notes in {rd.home_path(os.path.join(mem.home, core.POCKET_DIR))} · "
                            "===pk <name> writes one", "XpfiDim", c=None)
        if head == "===eq":
            self.say(f"» {t}", "XpfiUser", c=None)
            for tl in mem.tools():
                self.say(f"  ⚒ {tl['name']}({', '.join(tl.get('params') or [])}) v{tl.get('version')} "
                         f"[{tl.get('engine') or tl.get('kind') or 'shell'}] {clip(tl.get('description'), 90)}", "XpfiAct",
                         c=None)
            for x in bs.documents():
                self.say(f"  ▤ {x['name']} {clip(x['first'], 90)}", "XpfiDim", c=None)
            for cs in self.conn_states():
                self.say(f"  ⛁ {cs['name']} {cs['engine']} {cs['status']}", "XpfiDim", c=None)
            return
        if head == "===tr":
            self.say(f"» {t}", "XpfiUser", c=None)
            trails = bs.trails()
            for tr in trails:
                self.say(f"  {'⤳' if tr['kind'] == 'trail' else '⌖'} {tr['name']}: {' → '.join(tr['points'])}"
                         + (f" ({clip(tr['why'], 80)})" if tr["why"] else ""), "XpfiMove", c=None)
            return self.say(f"{len(trails)} trails / points to recall (base/navigation/)", "XpfiDim", c=None)
        if head == "===ev":
            self.say(f"» {t}", "XpfiUser", c=0)
            if rest.startswith("drop "):
                ev = bs.event(rest[5:].strip())
                if not ev:
                    return self.say("no such event", "XpfiWarn", c=0)
                bs.save_event(dict(ev, status="dropped"))
                return self.say(f"⚐ e{ev['id']} dropped", "XpfiDim", c=0)
            if rest.lstrip("e").isdigit():
                ev = bs.event(rest)
                if not ev:
                    return self.say("no such event", "XpfiWarn", c=0)
                if ev.get("c") and mem.exists(ev["c"]):
                    return self.say(f"e{ev['id']} went to c{ev['c']} (===g {ev['c']})", "XpfiDim", c=0)
                return self.dispatch(ev)
            if rest:
                p = os.path.join(mem.home, "events", "inbox", f"user-{int(time.time())}.txt")
                dg.atomic_write(p, rest + "\n")
                os.utime(p, (time.time() - 5, time.time() - 5))
                self.events_t = 0
                return self.say("⚑ event dropped into the inbox", "XpfiDim", c=0)
            for ev in bs.events(None, 20):
                self.say(f"  {'⚑' if ev.get('status') == 'pending' else '⚐'} e{ev['id']} {ev.get('status'):<10} "
                         f"{clip(ev.get('title'), 80)}" + (f" → c{ev['c']}" if ev.get("c") else ""), "XpfiDim", c=0)
            return self.say("===ev <text> drops an event · ===ev <id> dispatches it · ===ev drop <id>", "XpfiDim", c=0)
        return None

    def ops_command(self, t: str, head: str, rest: str, c: Optional[int], here: Optional[int]):
        """The machine, incidents, profiles, the audit, the archived history, routing."""
        a, mem, o = self.agent, self.mem, self.ops

        def target() -> int:
            n = self.ensure_context(t, c)
            self.tl.c = n
            self.say(f"» {t}", "XpfiUser", c=n)
            return n

        if head in ("===ct", "===dk"):   # ===dk: its old name
            if not rest:
                return self.say(f"===ct <{o.cli.name} args>: ps -a · inspect <name> · stats · logs --tail 50 <name> · "
                                "restart <name> … (writes run as you typed them; rm / kill / prune ask)"
                                + (" · podman: pod ps · healthcheck run <name> · generate systemd <name> · kube "
                                   "generate <name>" if o.cli.name == "podman" else ""), "XpfiWarn", c=None)
            return a.run_direct(target(), ops.ACTION, rest, "", {})
        if head == "===lg":
            parts = rest.split()
            ref = parts[0] if parts else (mem.card(here).get("conn") if here else "")
            if not ref:
                return self.say("===lg <container|conn> [tail] [grep words]", "XpfiWarn", c=None)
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
                return self.say("===pf [@conn] <object>: profile a table, collection, label or key pattern", "XpfiWarn",
                                c=None)
            return a.run_direct(target(), "profile", ref.strip(), conn, {})
        if head == "===bk":
            if not rest or rest in ("list", "all"):
                self.say(f"» {t}", "XpfiUser", c=None)
                bks = mem.backups()
                for b in bks[-25:]:
                    v = b.get("verify") or {}
                    self.say(f"  ⛃ b{b['id']} {b.get('conn')} {when(b.get('ts'))} · "
                             + (f"{rd.human_bytes(b.get('bytes'))} · {'✔' if v.get('ok') else '✘' if v.get('ok') is False else '·'}"
                                f" {clip(v.get('detail'), 60)} → {rd.home_path(b.get('path'))}" if b.get("ok") else
                                f"FAILED: {clip(b.get('error'), 120)}") + (" (removed)" if b.get("removed") else ""),
                             "XpfiDim" if b.get("ok") else "XpfiWarn", c=None)
                if not bks:
                    self.say("no backups yet: ===bk <conn> takes one (verified); connections.yaml backup: {every: 24h, "
                             "keep: 7} schedules them", "XpfiDim", c=None)
                return
            return a.run_direct(target(), "backup", rest.strip(), "", {})
        if head == "===rs":
            parts = rest.split()
            if not parts:
                return self.say("===rs <bN> [new|same]: new (default) restores beside the original; same over it",
                                "XpfiWarn", c=None)
            return a.run_direct(target(), "restore", parts[0], "", {"target": parts[1] if len(parts) > 1 else "new"})
        if head == "===pv":
            parts = rest.split()
            if len(parts) < 3 or not parts[2].isdigit():
                return self.say("===pv <engine> <name> <port> [version] [memory]: a database container on "
                                f"127.0.0.1:<port> ({', '.join(ops.PROVISION)})", "XpfiWarn", c=None)
            spec = {"engine": parts[0], "name": parts[1], "port": int(parts[2]),
                    "version": parts[3] if len(parts) > 3 else "", "memory": parts[4] if len(parts) > 4 else ""}
            return a.run_direct(target(), "provision", "", "", spec)
        if head == "===mon":
            self.say(f"» {t}", "XpfiUser", c=None)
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
                            + ("" if o.cli.check() else f" · {o.cli.name}: {o.cli.error}"), "XpfiDim", c=None)
        if head == "===in":
            self.say(f"» {t}", "XpfiUser", c=None)
            if rest.startswith("open"):
                text = rest[4:].strip()
                if not text:
                    return self.say("===in open <what is wrong>", "XpfiWarn", c=None)
                conn = (mem.card(here).get("conn") if here else "") or ""
                inc, _ = mem.open_incident(f"manual:{ops.sha(text)}", text, 2, "", "manual", conn, "")
                n = mem.new_context(f"INCIDENT i{inc['id']} (sev2): {text}\nFind the cause from the evidence, fix it "
                                    "(with approval), then resolve the incident with the cause, the fix and the lesson.",
                                    None, conn)["n"]
                mem.update(n, lambda cc: cc.update(title=clip(f"⚠ i{inc['id']} {text}", 80)))
                mem.link_incident(inc["id"], n)
                self.view = None
                self.say(f" ⚠ INCIDENT i{inc['id']} · sev2 · {text} · {when(utc_now())} ", "XpfiErr", c=n)
                self.say("   type here to investigate it (xpfi works it like any request)", "XpfiDim", c=n)
                return
            i = mem.incident_id(rest)
            if i:
                x = mem.incident(i)
                if not x:
                    return self.say(f"no incident i{i}", "XpfiWarn", c=None)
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
                         INC_HL.get(x.get("status"), "XpfiDim"), c=None)
            if not incs:
                self.say("no incidents (the monitor opens them; ===in open <text> opens one yourself)", "XpfiDim",
                         c=None)
            return
        if head == "===ir":
            i_s, _, body = rest.partition(" ")
            i = mem.incident_id(i_s)
            parts = [x.strip() for x in body.split("|")]
            if not i or len(parts) < 3 or not parts[0] or not parts[2]:
                return self.say("===ir <i> <cause> | <fix> | <lesson>", "XpfiWarn", c=None)
            x = mem.incident(i)
            if not x:
                return self.say(f"no incident i{i}", "XpfiWarn", c=None)
            n = x.get("context") or here
            self.say(f"» {t}", "XpfiUser", c=n)
            mem.resolve_incident(i, parts[0], parts[1], parts[2], "you", n)
            mem.audit(who="you", op="incident", target=x.get("target") or "", text=f"i{i} resolved: {parts[0]}",
                      level="info", ok=True, c=n)
            self.on_ops()
            return self.say(f"   ✔ i{i} resolved; the lesson is kept: {clip(parts[2], 160)}", "XpfiOk", c=n)
        if head == "===au":
            self.say(f"» {t}", "XpfiUser", c=None)
            recs = mem.audit_tail(rest, 40)
            for r in recs:
                self.say("  " + core.ops_line(r), "XpfiDim" if r.get("ok") else "XpfiWarn", c=None)
            if not recs:
                self.say("no audit records" + (f" with {rest!r}" if rest else ""), "XpfiDim", c=None)
            return
        if head == "===hi":
            if not here:
                return self.say("no context yet", "XpfiWarn", c=None)
            self.say(f"» {t}", "XpfiUser", c=here)
            hits = mem.history_search(here, rest, 12)
            for h in hits:
                self.say(f"  ⤺ {clip(h, 300)}", "XpfiMove", c=here)
            if not hits:
                self.say("nothing in this context's history" + (f" matches {rest!r}" if rest else ""), "XpfiDim",
                         c=here)
            return
        if head == "===mg":
            n = c or here
            self.say(f"» {t}", "XpfiUser", c=n)
            if rest in ("on", "off"):
                a.magnets_on = rest == "on"
                return self.say("magnets " + ("on: the related contexts pull; a strong one is pinned and read" if
                                              a.magnets_on else "off: the context works alone"), "XpfiDim", c=n)
            if not n:
                return self.say("no context yet", "XpfiWarn", c=None)
            m = re.match(r"^([+-])\s*c?(\d+)$", rest)
            if m:
                out = a.set_magnet(n, int(m.group(2)), m.group(1) == "+")
                self.say("   " + out, "XpfiMove" if m.group(1) == "+" else "XpfiDim", c=n)
                if m.group(1) == "+" and not a.busy:
                    a.pull_now(n)
                return
            if rest:
                return self.say("===mg · ===mg + c3 · ===mg - c3 · ===mg on|off", "XpfiWarn", c=n)
            mags = {int(k): e for k, e in (mem.card(n).get("magnets") or {}).items() if mem.exists(int(k))}
            if not mags:
                return self.say(f"   c{n} has no magnets or neighbours pulling yet" + ("" if a.magnets_on else
                                                                                    " (magnets are off)"), "XpfiDim", c=n)
            for k, e in sorted(mags.items(), key=lambda kv: (kv[1].get("state") != "magnet", -float(kv[1].get("s") or 0))):
                on = e.get("state") == "magnet"
                self.say(f"   {'🧲' if on else '◌'} c{k} \"{clip(mem.card(k).get('title'), 60)}\" pull "
                         f"{float(e.get('s') or 0):.1f}" + (f" · read {when(e.get('pulled'))}" if e.get("pulled") else "")
                         + (f" · {clip(e.get('why'), 80)}" if e.get("why") else ""), "XpfiMove" if on else "XpfiDim",
                         c=n)
                for x in (e.get("extract") or []) if on else []:
                    self.say(f"      · {clip(x, 200)}", "XpfiSay", c=n)
            return

    def new_context(self, text: str, tail: Optional[int]):
        self.view = None
        self.agent.new_context(text, tail)

    def launch_from_base(self, goal: str, sug: Optional[dict] = None):
        a = self.agent
        run = self.at_work()
        self.say(f"⌂ base → a new journey: {clip(goal, 160)}" + (f" (queued: it starts when c{run} ends)" if run else ""),
                 "XpfiObj", c=0)
        a.journey.chat.log("user", "launch", goal)
        self.on_cop({"ts": utc_now(), "kind": "launch", "title": f"⤴ a journey launched from base: {clip(goal, 160)}",
                     "text": "the base chat of the last hour goes with it" if a.journey.chat.window() else ""})
        return self.new_context(goal, None)

    def launch_derived(self, text: str, refs: list, where: Optional[int]):
        """====c1.6 <text>: a new journey born from c1, its step 6 the emphasis; the parent goes in as references."""
        a, L = self.agent, self.agent.journey.lineage
        names = ",".join(lin.ref_name(*lin.ref_nk(r)) for r in refs)     # c1.2w: writable (read-only by default)
        self.say(f"» ===={names} {text}".rstrip(), "XpfiUser", c=where)
        bad = L.check(refs)
        if bad:
            return self.say(f"✘ {bad}", "XpfiWarn", c=where)
        if not text:
            return self.say(f"⤴ ===={names} <what to do from it>: a new journey born from {names} (read-only; "
                            "c1.2w: writable — a read-only parent is amended copy-on-write)", "XpfiDim", c=where)
        parents = L.describe(refs)
        run = self.at_work()
        self.say(f"⤴ {names} → a new journey: {clip(text, 160)}" + (f" (queued: it starts when c{run} ends)" if run
                                                                     else ""), "XpfiObj", c=where)
        if where == 0:
            a.journey.chat.log("user", "launch", f"===={names} {text}")
        self.on_cop({"ts": utc_now(), "kind": "launch", "title": f"⤴ a journey born from {names}: {clip(text, 160)}",
                     "text": "; ".join(f"{lin.ref_name(p['n'], p['k'], p.get('w'))} \"{p['item'] or p['title']}\""
                                       for p in parents)})
        self.view = None
        a.new_context(text, None, parents)

    def at_work(self) -> Optional[int]:
        """The context whose job holds the LLM (a scheduler while one of its components works): queued work waits
        for it to end."""
        a = self.agent
        if not a.busy:
            return None
        d = a.dispatch
        return d.get("s") if d else (a.cyc or {}).get("n")

    def launch_scheduler(self, comps: list, text: str, err: str, where: Optional[int]):
        """====[c1,c4r,c8.5] <goal>: a scheduler over those contexts (r: read-only; c8.5: step 5 of c8)."""
        a = self.agent
        nm = sch.names(comps)
        self.say(f"» ====[{nm}] {text}".rstrip(), "XpfiUser", c=where)
        bad = err or a.journey.sched.check(comps)
        if bad:
            return self.say(f"✘ {bad}", "XpfiWarn", c=where)
        if not text:
            return self.say(f"⇄ ====[{nm}] <goal>: a scheduler that works through {nm} toward the goal (r: read-only)",
                            "XpfiDim", c=where)
        parents = a.journey.lineage.describe([(x["n"], x.get("k"), not x.get("ro")) for x in comps])
        run = self.at_work()
        self.say(f"⇄ [{nm}] → a scheduler: {clip(text, 160)}" + (f" (queued: it starts when c{run} ends)" if run
                                                                    else ""), "XpfiObj", c=where)
        if where == 0:
            a.journey.chat.log("user", "launch", f"====[{nm}] {text}")
        self.on_cop({"ts": utc_now(), "kind": "launch", "title": f"⇄ a scheduler over {nm}: {clip(text, 160)}",
                     "text": "; ".join(f"{x['ref']}{' (read-only)' if x.get('ro') else ''}" for x in comps)})
        self.view = None
        a.new_context(text, None, parents, comps)

    # ----- the base chat, the COP
    def base_state(self) -> dict:
        bc = self.agent.journey.chat
        return {"busy": bool(bc.busy), "turn": list(bc.turn) if bc.turn else None,
                "suggest": (bc.suggestion or {}).get("goal")}

    def on_cop(self, e: dict):
        """A line of the COP's live report: what happens at base (kept in base/cop.jsonl, never a pocket text)."""
        if e.get("kind") == "state":
            self.dirty.set()
            return
        e = dict(e, ts=e.get("ts") or utc_now())
        self.cop_log.append(e)
        keep = {k: v for k, v in e.items() if v not in (None, "")}
        if keep.get("secret"):
            keep["text"] = "(not kept)"
        else:
            keep["text"] = clip(jn.mask_text(str(keep.get("text") or "")), 4000)
        keep["title"] = jn.mask_text(str(keep.get("title") or ""))
        try:
            dg.append_jsonl(self.cop_path, keep)
        except OSError:
            pass
        self.cop_v += 1
        if self.cop["mode"] != "live":
            self.cop["unseen"] += 1
        self.dirty.set()

    # ----- CTX_Ops: the context at work, what is queued after it, what waits for the user
    def ctxops(self) -> dict:
        a = self.agent
        cards = {int(c["n"]): c for c in self.mem.cards()}
        cy = dict(a.cyc or {})
        run = cy.get("n") if a.busy else None
        queued = list(a.jobs)
        inq = {j[1] for j in queued if j[0] in ("resume", "ask", "pull") and isinstance(j[1], int)}
        blocked = sorted((n for n, c in cards.items() if c.get("status") in ("waiting", "paused")
                          and n != run and n not in inq), key=lambda n: str(cards[n].get("updated") or ""), reverse=True)
        p = a.pending if a.pending and not a.pending["event"].is_set() else None
        held = bool(p and run and p.get("c") == run)
        evs = self.events_waiting()
        today = utc_now()[:10]
        recent = sorted((n for n, c in cards.items() if n != run and n not in inq and n not in blocked
                         and str(c.get("updated") or c.get("created") or "")[:10] == today),
                        key=lambda n: str(cards[n].get("updated") or ""), reverse=True)
        return {"cards": cards, "cy": cy, "run": run, "busy": bool(a.busy), "queued": queued, "blocked_list": blocked,
                "recent": recent,
                "events": evs, "pending": p if held else None, "ongoing": 1 if a.busy else 0,
                "scheduled": len(queued) + len(evs), "blocked": len(blocked) + (1 if held else 0)}

    def ctx_bars(self, n: int, c: dict, live: Optional[dict] = None) -> list:
        """A context as chips: c3 (its status colour, as in CONTEXTS), then each step c3.2 with one cell per turn
        granted (bright: used); a step not delved into yet: grey dots, its estimate."""
        live = live or {}
        out = [(f" c{n} ", f"XpfiEdge{EDGE.get(str(c.get('status') or ''), 'Old')}")]
        dq = self.agent.journey.default_quota()
        for it in c.get("plan") or []:
            st = str(it.get("status") or "todo")
            if st == "dropped":
                continue
            k = int(it["k"])
            sid = f"c{n}.{k}"
            out.append((" ", None))
            if live.get("sub") == k:
                g, u, edge = int(live.get("turns") or 0), int(live.get("turn") or 0), "Run"
            elif it.get("sub"):
                g, u = int(it.get("quota") or 0), int(it.get("used") or 0)
                if not g:
                    sb = self.mem.sub(n, k)
                    g, u = int(sb.get("quota") or 0), int(sb.get("used") or 0)
                edge = ITEM_EDGE.get(st, "Old")
            else:
                out += [(f" {sid} ", "XpfiEdgeOld"), ("·" * min(24, int(it.get("est") or dq)), "XpfiEdgeOld")]
                continue
            g = min(24, max(g, u))
            u = min(u, g)
            out += [(f" {sid} ", f"XpfiEdge{edge}"), (" " * u, f"XpfiEdge{edge}Inv"), (" " * (g - u), f"XpfiEdge{edge}")]
        return out

    def ctxops_msg(self) -> dict:
        """CTX_Ops: one line per context, never wrapped: its chips (c3, then its steps as bars), then what it does,
        the info column aligned; a context that waits for another is indented under it."""
        a = self.agent
        o = self.ctxops()
        cards, cy, run = o["cards"], o["cy"], o["run"]
        now = utc_now()
        out: list = []           # ("line", chunks, row) · ("ctx", chips, info, row)

        def line(*chunks, row=None):
            out.append(("line", list(chunks), row))

        def ctx(chips, info, row=None):
            out.append(("ctx", list(chips), list(info), row))

        def title(c):
            return [(f" · {clip(c.get('title'), 70)}", "XpfiCopDim")] if c.get("title") else []

        def budget(c):
            b = c.get("budget") or {}
            return [(f" · budget {b.get('used', 0)}/{b['turns']}", "XpfiCopText")] if b.get("turns") else []

        line(("◉ ", "XpfiCopOk"), ("CTX_Ops", "XpfiCopHead"), (f"  {now[11:19]}Z", "XpfiCopDim"),
             ("   ", None), (f"▶ {o['ongoing']} ongoing", "XpfiCopOk" if o["ongoing"] else "XpfiCopDim"), (" · ", "XpfiCopDim"),
             (f"⏳ {o['scheduled']} scheduled", "XpfiCopWarn" if o["scheduled"] else "XpfiCopDim"), (" · ", "XpfiCopDim"),
             (f"❓ {o['blocked']} blocked", "XpfiCopErr" if o["blocked"] else "XpfiCopDim"),
             (f" · ✔ {len(o['recent'])} more today" if o["recent"] else "", "XpfiCopDim"),
             ("" if self.llm.up else "  · ⚡ no LLM", "XpfiCopErr"))
        line(("", None))
        prev, depth = "", 0
        if o["busy"]:
            if run and run in cards:
                c = cards[run]
                p = o["pending"]
                if p:
                    left = int(p["deadline"] - time.time()) if p.get("deadline") else None
                    info = [("❓ ", "XpfiCopErr"), (clip(p.get("text"), 90), "XpfiCopText"),
                            (f" · {max(0, left)} s" if left is not None else "", "XpfiCopWarn")]
                elif cy.get("sid"):
                    info = [("▶ ", "XpfiCopOk"), (f"{cy['sid']} turn {cy.get('turn')}/{cy.get('turns')}", "XpfiCopText"),
                            (f" · {cy.get('act')}" if cy.get("act") else "", "XpfiCopDim")]
                else:
                    info = [("▶ ", "XpfiCopOk"), (str(cy.get("act") or cy.get("level") or "at work"), "XpfiCopText")]
                ctx([(" ", None), *self.ctx_bars(run, c, cy if cy.get("sid") else {})], info + budget(c) + title(c),
                    row={"n": run})
                prev = f"c{run}"
            else:
                job = a.job_now or ("?",)
                ctx([(" ", None), (" new ", "XpfiEdgeRun")],
                    [("▶ ", "XpfiCopOk"),
                     (clip(job[1] if len(job) > 1 and isinstance(job[1], str) else job[0], 90), "XpfiCopText")])
                prev = "new"
            depth = 1
        bc = a.journey.chat
        if bc.busy:
            ctx([(" ", None), (" base ", "XpfiEdgeRun")],
                [("⌂", "XpfiCopOk"), (f" turn {bc.turn[0]}/{bc.turn[1]}" if bc.turn else "", "XpfiCopText")])
        bl = o["blocked_list"]
        if not (o["busy"] or o["queued"] or bc.busy or bl or o["recent"] or o["events"]):
            line(("  (none today)", "XpfiCopDim"))
        for i, job in enumerate(o["queued"][:12]):
            pad = [("    " * (depth + i - 1) + (" └ " if depth + i else " "), "XpfiCopKey")]
            after = [(f"⏳ after {prev}: ", "XpfiCopWarn")] if prev else [("⏳ next: ", "XpfiCopWarn")]
            kind = job[0]
            if kind in ("resume", "ask", "pull") and isinstance(job[1], int) and job[1] in cards:
                n = job[1]
                c = cards[n]
                words = str(job[2] if len(job) > 2 else "")
                what = {"resume": "resume", "ask": "request", "pull": "🧲"}[kind]
                ctx(pad + self.ctx_bars(n, c), after + [(what, "XpfiCopText"),
                    (f" · “{clip(words, 60)}”" if words and not jn.YES_RE.match(words) else "", "XpfiCopUser")]
                    + title(c), row={"n": n})
                prev = f"c{n}"
            elif kind == "event":
                ev = job[1] or {}
                ctx(pad + [(f" e{ev.get('id')} ", "XpfiEdgeWarn")],
                    after + [(f"⚑ {ev.get('source')}: ", "XpfiCopText"), (clip(ev.get("title"), 70), "XpfiCopDim")])
                prev = f"e{ev.get('id')}"
            else:
                text = job[1] if kind == "new" else job[2] if len(job) > 2 else ""
                ctx(pad + [(" new " if kind == "new" else f" {kind} ", "XpfiEdgeOld")],
                    after + [(clip(text, 80), "XpfiCopText")])
                prev = "new" if kind == "new" else kind
        if len(o["queued"]) > 12:
            line((f"   … {len(o['queued']) - 12} more queued", "XpfiCopDim"))
        for n in bl[:12]:
            c = cards[n]
            if c.get("status") == "waiting":
                ap = c.get("approval") or {}
                info = [("❓ plan approval", "XpfiCopErr"),
                        (f" · estimate {ap.get('turns')} turns" if ap.get("turns") else "", "XpfiCopText")]
            else:
                end = str(((c.get("requests") or [{}])[-1]).get("end") or "")
                why = {"cancel": "stopped by you", "llm": "the LLM stopped answering", "error": "an error"}.get(end, "paused")
                info = [("⏸ ", "XpfiCopWarn"), (why, "XpfiCopText")]
            ctx([(" ", None), *self.ctx_bars(n, c)], info + [(f" · since {when(c.get('updated'))[5:]}", "XpfiCopDim")] + title(c),
                row={"n": n})
        if len(bl) > 12:
            line((f"   … {len(bl) - 12} more", "XpfiCopDim"))
        evs = o["events"]
        if evs:
            mode = str(getattr(self.args, "events", "auto") or "auto")
            for e in evs[:12]:
                ctx([(" ", None), (f" e{e['id']} ", "XpfiEdgeWarn")],
                    [(f"⚑ {e.get('source')}: ", "XpfiCopWarn"), (clip(e.get("title"), 70), "XpfiCopText"),
                     (" · auto" if mode == "auto" else " · ask", "XpfiCopDim")])
        for n in o["recent"]:          # active today: done, or ended without done
            c = cards[n]
            end = str(((c.get("requests") or [{}])[-1]).get("end") or "")
            st = str(c.get("status") or "")
            mark = [("✔ done", "XpfiCopOk")] if st == "done" or end == "done" else \
                [("✖ not approved", "XpfiCopWarn")] if end == "rejected" else \
                [("◇ budget ran out", "XpfiCopWarn")] if end == "budget" else \
                [(f"◇ {end or st or 'idle'}", "XpfiCopText")]
            ctx([(" ", None), *self.ctx_bars(n, c)], mark + [(f" · {when(c.get('updated'))[11:]}", "XpfiCopDim")]
                + budget(c) + title(c), row={"n": n})
        rest = len(cards) - (1 if run in cards else 0) - \
            len({j[1] for j in o["queued"] if isinstance(j[1], int) and j[1] in cards}) - len(bl) - len(o["recent"])
        if rest > 0:
            line((f"  +{rest} older", "XpfiCopDim"))
        # one line each: the info column starts where the widest chips end (a very wide one just keeps a gap)
        def width(chunks):
            return sum(len(str(t)) for t, _ in chunks)
        cap = int(getattr(self.args, "ops_align", 72) or 72)
        col = max([width(e[1]) for e in out if e[0] == "ctx" and width(e[1]) <= cap] or [0])
        d = Doc()
        for e in out:
            if e[0] == "line":
                d.add(*e[1], row=e[2])
            else:
                gap = max(2, col - width(e[1]) + 2)
                d.add(*e[1], (" " * gap, None), *e[2], row=e[3])
        return d.msg("cop", mode="ops", title=f"CTX_Ops · refreshed {now[11:19]}Z", unseen=0,
                     counts=[o["ongoing"], o["scheduled"], o["blocked"]], nowrap=True)

    def cop_file(self, ref: str) -> str:
        """A file the COP may show: under xpfi's home (a resource entry, a pocket note, a document, evidence)."""
        ref = str(ref or "").strip()
        if not ref:
            return ""
        rec = self.agent.journey.res.find(ref)
        path = rec["path"] if rec else os.path.expanduser(ref)
        home = os.path.realpath(self.mem.home)
        rp = os.path.realpath(path)
        return rp if rp.startswith(home + os.sep) and os.path.isfile(rp) else ""

    def cop_msg(self) -> dict:
        if self.cop["mode"] == "ops":
            if self.ops_cache is None or self.ops_cache[0] != self.ops_gen:
                self.ops_cache = (self.ops_gen, self.ctxops_msg())
                self.ops_t = time.time()
            return dict(self.ops_cache[1], unseen=self.cop["unseen"])
        d = Doc()
        j = self.agent.journey
        if self.cop["mode"] == "file" and self.cop["path"]:
            path = self.cop["path"]
            try:
                text = open(path, encoding="utf-8", errors="replace").read()
            except OSError as e:
                text = f"(cannot read it: {e})"
            for ln in text.split("\n")[:2000]:
                if ln.startswith("# "):
                    d.add((ln, "XpfiCopHead"))
                elif ln.startswith("## "):
                    d.add((ln, "XpfiCopSec"))
                elif re.match(r"^(class|uri|first|what|how):", ln):
                    key, _, val = ln.partition(":")
                    d.add((key + ":", "XpfiCopKey"), (val, "XpfiCopText"))
                elif re.match(r"^- \d{4}-\d\d-\d\dT", ln):
                    ts, _, rest = ln[2:].partition(" ")
                    d.add(("- ", "XpfiCopDim"), (ts, "XpfiCopTime"), (" " + rest, "XpfiCopText"))
                else:
                    d.add((ln, "XpfiCopText"))
            rel = os.path.relpath(path, os.path.join(self.mem.home, "base"))
            return d.msg("cop", mode="file", title=rel if not rel.startswith("..") else short_path(path), path=path,
                         unseen=self.cop["unseen"])
        bc = j.chat
        cy = self.agent.cyc
        res = j.res.all()
        unc = sum(1 for r in res if not r.get("classified"))
        d.add(("◉ ", "XpfiCopOk"), ("COMMON OPERATING PICTURE", "XpfiCopHead"), (f"  ⌂ base · {when(utc_now())}", "XpfiCopDim"))
        if cy and cy.get("n"):
            d.add(("  ▶ journey  ", "XpfiCopKey"), (f"c{cy.get('n')} · {cy.get('sid') or cy.get('act') or ''}"
                                                   + (f" turn {cy.get('turn')}/{cy.get('turns')}" if cy.get("sid") else ""),
                                                   "XpfiCopText"), row={"n": cy.get("n")})
        else:
            d.add(("  ▷ journey  ", "XpfiCopKey"), ("none at work", "XpfiCopDim"))
        d.add(("  ⌂ chat     ", "XpfiCopKey"),
              (f"xpfi at work · turn {bc.turn[0]}/{bc.turn[1]}" if bc.busy and bc.turn else "idle", "XpfiCopText"),
              (f"  · {len(bc.window())} entries in the last hour", "XpfiCopDim"))
        if bc.suggestion:
            d.add(("  ⤴ suggest  ", "XpfiCopKey"), (clip(bc.suggestion.get("goal"), 120), "XpfiCopWarn"),
                  ("  (==== or y at base)", "XpfiCopDim"))
        d.add(("  ◈ resource ", "XpfiCopKey"), (f"{len(res)} endpoints · {len(j.res.classes())} classes", "XpfiCopText"),
              (f" · {unc} still a first guess" if unc else "", "XpfiCopDim"))
        evs = self.events_waiting()
        if evs:
            d.add(("  ⚑ events   ", "XpfiCopKey"), (f"{len(evs)} waiting", "XpfiCopWarn"))
        d.add(("", None))
        d.add(("── LIVE ", "XpfiCopSec"), ("what happens at base, newest last", "XpfiCopDim"))
        hl = {"chat": "XpfiCopUser", "reply": "XpfiCopOk", "suggest": "XpfiCopWarn", "launch": "XpfiCopWarn",
              "resource": "XpfiCopKey", "classify": "XpfiCopKey", "error": "XpfiCopErr", "event": "XpfiCopWarn",
              "journey": "XpfiCopOk", "pocket": "XpfiCopKey"}
        entries = list(self.cop_log)[-80:]
        if not entries:
            d.add(("  (quiet so far: the base chat, new resources, events and journeys show up here)", "XpfiCopDim"))
        for e in entries:
            row = {"file": e["path"]} if e.get("path") else None
            if e.get("kind") == "resource" and e.get("path"):
                row = {"res": e["path"]}
            d.add((f"{str(e.get('ts') or '')[11:19]} ", "XpfiCopTime"), (clip(e.get("title"), 240),
                                                                       hl.get(e.get("kind"), "XpfiCopText")), row=row)
            body = str(e.get("text") or "")
            lines = [x for x in body.split("\n") if x.strip()]
            lim = 14 if e.get("kind") in ("data", "error") else 6
            for x in lines[:lim]:
                d.add(("         ", None), (clip(x, 300), "XpfiCopErr" if e.get("kind") == "error" else "XpfiCopDim"),
                      row=row)
            if len(lines) > lim:
                d.add(("         ", None), (f"… {len(lines) - lim} more lines" + (f" · {e['note']}" if e.get("note") else ""),
                                            "XpfiCopDim"), row=row)
            elif e.get("note"):
                d.add(("         ", None), (e["note"], "XpfiCopDim"), row=row)
        return d.msg("cop", mode="live", title="live", unseen=0)

    def direct(self, t: str, head: str, rest: str, c: Optional[int]):
        """The user's own query, explain, bench or stats: no LLM, a result in TAPE."""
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
            return self.say(f"{head} needs a query" if kind != "stats" else "===st <topic> [object]", "XpfiWarn",
                            c=None)
        if kind == "export" and conn not in self.conns and (conn in (ops.ACTION, "ct", ops.OLD, "podman") or
                                                             (not conn and extra.get("format") == "raw")):
            # ===f [raw|csv|jsonl] @container <cmd>: a container command's whole output (raw: as printed)
            n = self.ensure_context(t, c)
            self.tl.c = n
            self.say(f"» {t}", "XpfiUser", c=n)
            return a.run_direct(n, ops.ACTION, q, "", {"export": extra.get("format") or "auto"})
        if kind == "export" and extra.get("format") == "raw":
            return self.say("===f raw is for a container command's output (===f raw @container logs <name>); "
                            "a query's result: ===f csv|jsonl", "XpfiWarn", c=None)
        if conn and conn not in self.conns:
            return self.say(f"no connection {conn} ({', '.join(self.conns)})", "XpfiWarn", c=None)
        n = self.ensure_context(t, c)
        self.tl.c = n
        self.say(f"» {t}", "XpfiUser", c=n)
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
                    return self.say(f"there is a connection {name} already", "XpfiWarn", c=None)
                return self.agent.add_conn(name, cfg)
        if not name or not url:
            return self.say("===a <name> <url>  e.g. ===a pg postgresql://me@127.0.0.1:5432/shop · "
                            "===a cache redis://127.0.0.1:6379/0 · ===a lite ~/data/app.db (passwords: ${VAR})",
                            "XpfiWarn", c=None)
        cfg = {"url": url}
        try:
            cfg["engine"] = db.engine_of(cfg)
        except Exception as e:  # noqa: BLE001
            return self.say(f"✘ {e}", "XpfiErr", c=None)
        if re.search(r"://[^/@]*:[^/@${}]+@", url):
            self.say("⚠ the url holds a password: it stays in connections.yaml (mode 600) only; ${VAR} keeps it "
                     "out of the file", "XpfiWarn", c=None)
        self.conns[name] = cfg
        self.agent.adapters.pop(name, None)
        save_conns(self.mem.home, self.conns)
        self.say(f"⛁ {name}: {cfg['engine']} {db.mask(url)} — reading its schema", "XpfiOk", c=None)
        threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(name, True), "XpfiDim", c=None),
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
            self.say(self.iface.net.who() if self.iface.connected else "not connected", "XpfiDim", c=None)
        else:
            s = self.iface.summary()
            self.say(f"🌐 {'joined' if s['joined'] else 'not joined'} · "
                     f"{'connected' if s['connected'] else 'disconnected'} · {s['network'] or 'network'} {s['hub']} as "
                     f"@{s['name']} [{s['state']}]\n   ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · "
                     "===nw who", "XpfiDim", c=None)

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
        elif op == "fold" and n:
            cy = self.folds.get(n, n in (mem.current, self.viewed()))
            self.folds[n] = not cy
            self.dirty.set()
        elif op == "bfold" and msg.get("key"):          # BASE: fold / open a section of the tree
            key = str(msg["key"])[:120]
            self.bfolds[key] = not self.bfolds.get(key, True)
            mem.state["base_folds"] = dict(self.bfolds)
            mem.save_state()
            self.dirty.set()
        elif op == "cop":                                 # COP: CTX_Ops, a file (a resource entry …), or the live report
            path = self.cop_file(msg.get("path") or msg.get("res") or "")
            if msg.get("view") == "ops":
                self.cop.update(mode="ops", path="")
                self.ops_gen += 1
            elif path:
                self.cop.update(mode="file", path=path)
            else:
                self.cop.update(mode="live", path="", unseen=0)
            self.dirty.set()
        elif op == "dispatch" and num("ev"):
            ev = self.agent.journey.base.event(num("ev"))
            if ev and ev.get("status") == "pending":
                self.dispatch(ev)
        elif op == "drop" and num("ev"):
            self.inputs.put((f"===ev drop {num('ev')}", 0))
        elif op == "item" and n and num("k"):
            if msg.get("do") == "delve":
                self.inputs.put((f"===d {num('k')}", n))
            elif msg.get("do") == "giveup":
                self.inputs.put(("===gu", n))
        elif op == "pocket_new":
            self.inputs.put((f"===pk {msg.get('name') or 'note'}", None))
        elif op == "tool":
            t = self.mem.tool(str(msg.get("name") or ""))
            if t:
                emit({"t": "info", "title": f"tool {t['name']} v{t.get('version')}",
                      "text": dg.yaml.safe_dump(t, allow_unicode=True, sort_keys=False)})
        elif op == "goto" and n:
            self.view = None
            self.inputs.put((f"===g {n}", None))
        elif op == "hist" and n is not None:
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
            self.ops_gen += 1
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
                self.say(f"» ===lg {name}", "XpfiUser", c=target)
                self.agent.run_direct(target, "logs", name, "", {"tail": 300})
            elif op == "ops_inspect" and name:
                self.say(f"» ===ct inspect {name}", "XpfiUser", c=target)
                self.agent.run_direct(target, ops.ACTION, f"inspect {name}", "", {})
            elif op == "backup" and name:
                self.say(f"» ===bk {name}", "XpfiUser", c=target)
                self.agent.run_direct(target, "backup", name, "", {})
            elif op == "profile":
                sid = str(msg.get("id") or "")
                conn = mem.conn_of(sid)
                node = (mem.load_schema(conn).get("by_id") or {}).get(sid)
                if node and node.get("kind") in db.PROFILABLE:
                    self.say(f"» ===pf @{conn} {node['path']}", "XpfiUser", c=target)
                    self.agent.run_direct(target, "profile", node["path"], conn, {})
                else:
                    self.say(f"   profile works on {', '.join(db.PROFILABLE)}", "XpfiDim", c=target)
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
                         "XpfiObj", c=target)
            on = mem.pin(target, sid)
            kind, _, path = sid.partition("/")[2].partition("/")
            self.say(f"   {'● pinned' if on else '○ unpinned'} {kind} {path or sid}", "XpfiMove" if on else "XpfiDim",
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
                threading.Thread(target=lambda: self.say("⛁ " + self.agent.refresh_schema(conn, True), "XpfiDim",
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
                         f"{clip(line1(q), 300)}", "XpfiUser", c=target)
                self.agent.run_direct(target, "explain" if kind == "analyze" else kind, q,
                                      str(msg.get("conn") or ""), extra)
        elif op == "export" and n and num("r"):
            fmt = str(msg.get("format") or "").lower()
            why = self.agent.export_result(n, num("r"), fmt)
            if why:
                self.say(f"   ⇩ {why}", "XpfiWarn", c=n)
        elif op == "exports_stop":
            k = self.agent.stop_exports("stopped by the user", n)
            self.say(f"   ⇩ {k} export{'s' if k != 1 else ''} stopped" if k else "   (no export running)",
                     "XpfiWarn" if k else "XpfiDim", c=n)
        elif op == "rerun" and n and num("r"):
            r = mem.result(n, num("r"))
            if r and r.get("query") and r.get("conn") in self.conns:
                kind = str(msg.get("kind") or "query")
                self.say(f"» {kind} r{r['id']} again: {clip(line1(r['query']), 200)}", "XpfiUser", c=n)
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
                self.inputs.put((str(msg.get("text") or ""), msg.get("c"), str(msg.get("cwd") or "")))
            elif t == "op":
                try:
                    self.on_op(msg)
                except Exception as e:  # noqa: BLE001
                    self.say(f"✘ {msg.get('op')}: {type(e).__name__}: {e}", "XpfiErr", c=None)
            elif t == "cancel":
                self.awaiting = False
                if self.agent.busy or self.agent.pending or self.agent.jobs:
                    self.agent.stop()
                    self.say("✖ stops after this turn", "XpfiWarn", c=None)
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
            self.say("… saving where the work stands", "XpfiDim", c=None)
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
        w("==========================================", "XpfiTitle")
        w(f" xpfi {core.VERSION} — a free general-purpose agent: base · journeys · sub-contexts · evidence · retros",
          "XpfiTitle")
        w(f" llm    {llm.label() if llm.ready() else f'none at {args.host}:{llm.port} (yet)'}"
          f"{' · thinking' if llm.think else ''}")
        w(f" memory {mem.home} · space {mem.space}")
        bs = self.agent.journey.base
        w(f" base   {len(bs.pocket())} pocket notes · {len(mem.tools())} tools · {len(bs.documents())} documents · "
          f"{len(bs.trails())} trails · events {self.args.events}")
        w(f" journey the plan's estimate is the budget you approve ({int(self.args.approve_timeout)} s) · quota "
          f"{self.args.quota} (2-{self.args.quota_max}, one extension of ≤ {self.args.extend}) · outputs over "
          f"{self.agent.journey.inline_cap()} chars go as a path")
        w(f" graph  {mem.graph.sync() if mem.graph.mg else 'journal only (--no-memgraph)'}")
        if self.conns:
            for name, cfg in self.conns.items():
                try:
                    eng = db.engine_of(cfg)
                except Exception:  # noqa: BLE001
                    eng = "?"
                w(f" db     {name}: {eng} {db.mask(db.expand(str(cfg.get('url') or cfg.get('path') or '')))}")
        else:
            w(f" db     none (a special case: ===a <name> <url>, or {rd.home_path(conn_path(mem.home))})", "XpfiDim")
        o = self.ops
        if not o.interval() and not self.args.incident_auto:
            pass
        elif o.cli.check(force=True):
            o.refresh()
            w(f" host   {o.cli.desc()} · {len(o.snap.get('watched') or [])} database containers · "
              + (f"monitor every {o.interval():.0f} s" if o.interval() > 0 else "monitor off (===mon on)")
              + (f" · {len(mem.incidents(('open', 'investigating')))} open incidents"
                 if mem.incidents(("open", "investigating")) else ""))
            for x in o.cli.notes:
                w(f"        podman: {x}", "XpfiDim")
        else:
            w(f" host   {o.cli.name}: {o.cli.error or 'not available'} (the monitor pings the connections)",
              "XpfiDim")
        w(f" magnet {'on: related contexts pull; strong ones are pinned and read (===mg)' if self.agent.magnets_on else 'off'}")
        if self.recovered:
            w(f" ⇩ cut short when xpfi stopped: {', '.join(f'r{x}' for x in self.recovered)} (X in TAPE writes them "
              "again)", "XpfiWarn")
        w("==========================================", "XpfiTitle")
        cur = mem.current
        if cur and mem.exists(cur):
            c = mem.card(cur)
            plan = c.get("plan") or []
            w(f"▶ last journey c{cur} \"{clip(c.get('title'), 70)}\" · {c.get('status')} · "
              f"{sum(1 for x in plan if x.get('status') == 'done')}/{len(plan)} steps done"
              + (f" · next: {clip(c.get('next'), 120)}" if c.get("next") else ""), "XpfiSay")
            w("  ⌂ at base (gb): a line here starts a new journey · under a context's console it continues that one",
              "XpfiDim")
        else:
            w("⌂ at base: type a request — xpfi perceives it, sets the objective and plans the journey. ===h help.",
              "XpfiDim")

    def warm(self):
        """Connect every connection and take its schema (when missing or older than --schema-age), one by one."""
        for name in list(self.conns):
            if not self.running:
                return
            try:
                msg = self.agent.refresh_schema(name)
                self.say("⛁ " + msg, "XpfiDim", c=None)
            except Exception as e:  # noqa: BLE001
                self.say(f"⛁ {name}: {type(e).__name__}: {line1(e, 160)}", "XpfiWarn", c=None)
            self.dirty.set()


def size_arg(v: str) -> int:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", str(v), re.I)
    if not m:
        raise ValueError(f"a size: {v}")
    return int(float(m.group(1)) * 1024 ** " kmgt".index((m.group(2) or " ").lower()))


def build_parser():
    import argparse
    ap = argparse.ArgumentParser(description=f"xpfi {core.VERSION}: a database engineer agent (backend of xpfi.lua)")
    ap.add_argument("--host", default=os.getenv("HOST", "localhost"), help="LLM server host")
    ap.add_argument("--port", default=os.getenv("PORT", "8080"), help="LLM server port (first of a comma list)")
    j = ap.add_argument_group("journeys")
    j.add_argument("--quota", "--turns", dest="quota", type=int, default=6, help="a sub-context's turn quota when "
                   "xpfi gives none (6); it picks 2..--quota-max")
    j.add_argument("--quota-max", type=int, default=12, help="the biggest quota xpfi may give a sub-context (12)")
    j.add_argument("--extend", type=int, default=6, help="turns the one extension of a sub-context adds at most (6)")
    j.add_argument("--ops-refresh", type=float, default=60, help="seconds between two snapshots of CTX_Ops in COP (60)")
    j.add_argument("--base-turns", type=int, default=3, help="turns xpfi has for one line of the base chat (3); more "
                   "than that: it suggests a journey")
    j.add_argument("--base-chat-window", type=float, default=3600, help="seconds of base chat xpfi keeps in mind for "
                   "its decisions and for a journey's situation (3600: the last hour)")
    j.add_argument("--base-chat-max", type=int, default=16, help="entries of that base chat at most (16)")
    j.add_argument("--input-wait", type=float, default=2.0,
                   help="seconds a command's output stalls on a question before you are asked to type the answer (2)")
    j.add_argument("--input-timeout", type=float, default=300,
                   help="seconds to answer a command's question; then its input is closed (300)")
    j.add_argument("--handoff-timeout", type=float, default=3600,
                   help="seconds xpfi waits for you to run a script it hands you (3600)")
    j.add_argument("--handoff-lines", type=int, default=12,
                   help="a shell command of this many lines becomes a script you run (12)")
    j.add_argument("--handoff-chars", type=int, default=1500,
                   help="a shell command of this many chars becomes a script you run (1500)")
    j.add_argument("--lineage-chars", type=int, default=4000,
                   help="====c1.6 <text>: the parent's digest at perceive, in chars at most (4000)")
    j.add_argument("--approve-timeout", type=float, default=86400, help="seconds the user has to approve a plan's budget "
                   "(or a request for more turns) (60); no answer: the plan waits, the extra turns are refused")
    j.add_argument("--budget", type=int, default=36, help="the most turns one request for more turns may add (36); a "
                   "journey's budget is the plan's estimate the user approves")
    j.add_argument("--picks", type=int, default=16, help="context-level decisions per request (16)")
    j.add_argument("--inline", type=int, default=0, help="chars of an output attached as is (0: about half the "
                   "LLM's context); a bigger one goes as its path and a preview")
    j.add_argument("--shell-timeout", type=float, default=120, help="seconds a shell command may run by default (120)")
    j.add_argument("--shell-timeout-max", type=float, default=1800, help="the most xpfi may give one (1800)")
    j.add_argument("--fetch-max-bytes", type=size_arg, default=20 << 20, help="bytes a fetch keeps (20M)")
    j.add_argument("--events", choices=("auto", "ask", "off"), default="auto", help="events/inbox/: auto = a journey "
                   "for each when xpfi is free · ask = they wait in BASE (<CR>) · off = not read")
    j.add_argument("--cwd", default="", help="the folder a journey works in (default: the folder you type from)")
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
    m.add_argument("--monitor", type=float, default=0, help="seconds between the container monitor's looks (0: off, "
                   "the default for xpfi; 30 is dbxa's)")
    m.add_argument("--engine", "--docker", dest="engine", default="auto", help="the container engine: auto (docker "
                   "when its daemon answers, else podman), docker, podman, or a CLI's path (this machine's only; "
                   "--docker: its old name)")
    m.add_argument("--incident-auto", action="store_true", help="xpfi investigates a new incident by itself")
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
    g.add_argument("--net-hub", default=os.environ.get("XPFI_NET_HUB", "127.0.0.1:7788"))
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
    logw(f"LLM — xpfi's calls at {args.host}:{llm.port} (thinking dimmed)", "XpfiTitle")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "XpfiTitle")
    import xpfi_iface
    if xpfi_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + xpfi_iface.INET_ERROR, "ErrorMsg")
    shell.emit_state()
    shell.render(force=True)
    shell.banner()
    shell.agent.worker.start()
    shell.agent.dworker.start()
    threading.Thread(target=shell.ticker, daemon=True, name="xpfi-ticker").start()
    threading.Thread(target=shell.shell, daemon=True, name="xpfi-shell").start()
    threading.Thread(target=shell.warm, daemon=True, name="xpfi-warm").start()
    shell.ops.start()
    if args.net_name:
        shell.iface.join()
    shell.reader()
    return 0


if __name__ == "__main__":
    sys.exit(main())
