#!/usr/bin/env python
"""
sgtr: singletron 3.0 as a mimd agent — the headless backend of sgtr.lua (same folder).

The engine is sgtr's own copy of singletron (this folder: singletron.py, tron_graph.py, tron_repo.py, tron_llm.py; the
original stays in ~/echo-home/workstation/lmstudio/singletron and shares the memory <repo>/.singletron/ and the graph).
This file turns the Team's output into panes: the console (SGTR, one history per objective), the LLM stream (LLM), the
objective card (OBJECTIVE), every objective of the repository (OBJECTIVES), the graph around the objective node (GRAPH);
the network interface is sgtr_iface.py (IFACE). It takes every singletron option (singletron.py --help: PATH, --turns,
--iterations, --port, -y …) plus the --net-* group.

SGTR's history: every line and every command box of an objective is kept in objectives/o<n>/console.jsonl (with seq);
an objective worked on before (by sgtr or by singletron in a terminal) gets its iterations rebuilt from trace.jsonl.

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat","text","hl","o":n|null,"seq":k?}   o: the objective's history it belongs to (null: whatever SGTR
      shows now, not kept) · seq: kept in console.jsonl (absent: shown, not kept)
  {"t":"w","b":"log"|"iface","text","hl"} · {..,"raw":true} · {..,"eos":true}     the LLM and IFACE panes
  {"t":"box","op":"open","id","o","seq","row":[text,hls],"tint"}    a command's box: its top line, the box's colour
  {"t":"box","op":"out","id","o","seq"?,"rows":[[text,hls]..],"part":[text,hls]|null}   rows to add; part: the line
      being written (a prompt), replaced by the next out
  {"t":"box","op":"close","id","o","seq","row":[text,hls],"tint"}   hls: [[start byte, end byte, group]..]
  {"t":"hist","n","lines","hls":[[row,cs,ce,group]..],"tints":[[row0,row1,group]..],"open":[{"id","top","rows"}..],
   "upto":seq,"cut":rows}    the history of objective n (live messages with seq <= upto are in it)
  {"t":"state","busy","cyc":{"n","k","turn","turns","phase","title","chars","streaming"}|null,
   "pending":{"kind":"ask"|"approve","text"}|null,"cmd":{"id","cmd","kind","o","since","waiting","secret","pty"}|null,
   "awaiting","auto_yes","think","current","jobs","llm":{"port","model","up","ctx"},"graph","repo":{"name","root",
   "branch"},"space","turns","iterations","net":{..}}
  {"t":"card","n","title","status","lines","hls":[[row,cs,ce,group]..],"rows":{row:{"file"|"n"}}}
  {"t":"objs","lines","hls","rows":{row:{"n","chips":[[label,value,state]..]}},"cur","total","status":{n:status}}
  {"t":"graph","n","lines","hls","rows","count","src"}
  {"t":"ask","kind","text"} · {"t":"alert","text"} · {"t":"exit"}
nvim -> backend
  {"t":"input","text","o":n|null}   typed under objective n's history (null: no objective yet)
  {"t":"cmdin","text"} · {"t":"cmdin","eof":true} · {"t":"cmdin","signal":"int"}   the running command's input / <C-c>
  {"t":"cancel"} · {"t":"quit"} · {"t":"net","op":"join"|"leave",..}
  {"t":"op","op":"view","n":n|null} · {"t":"op","op":"goto","n"} · {"t":"op","op":"hist","n"} · {"t":"op","op":"refresh"}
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

# ---------------------------------------------------------------- protocol
_wlock = threading.Lock()


def emit(obj: dict):
    with _wlock:
        try:
            _PROTO.write(json.dumps(obj, ensure_ascii=False) + "\n")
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
    import singletron as sg  # noqa: E402 — sgtr's copy, in this folder
    import tron_graph as tg  # noqa: E402
    from tron_graph import clip, line1, utc_now, when  # noqa: E402
    from tron_llm import parse_json  # noqa: E402
    from tron_repo import RepoError  # noqa: E402
except Exception as _e:  # noqa: BLE001
    emit({"t": "w", "b": "chat", "text": f"✘ cannot load singletron from {HERE}: {type(_e).__name__}: {_e}",
          "hl": "ErrorMsg", "o": None})
    emit({"t": "exit"})
    sys.exit(2)

# singletron's colours -> highlight groups of sgtr.lua (text colours only, no background)
HL = {"title": "SgtrTitle", "turn": "SgtrTurn", "act": "SgtrAct", "reason": "SgtrReason", "ok": "SgtrOk",
      "err": "SgtrErr", "warn": "SgtrWarn", "say": "SgtrSay", "obj": "SgtrObj", "ask": "SgtrAsk", "done": "SgtrDone",
      "fail": "SgtrFail", "dim": "SgtrDim", "move": "SgtrMove", "user": "SgtrUser", "plain": None}
EDGE = {"done": "Up", "working": "Run", "waiting": "Ask", "paused": "Warn", "open": "Old", "dropped": "Old"}
MARK = {"done": ("✔", "SgtrOk"), "doing": ("●", "SgtrMove"), "todo": ("○", "SgtrDim"), "blocked": ("✘", "SgtrErr"),
        "skip": ("–", "SgtrDim")}
AROUND = [("ITERATED", "iteration", "iterations"), ("LEARNED", "lesson", "lessons"), ("FOUND", "fact", "facts"),
          ("STEERED", "steering", "steering"), ("TOUCHED", "file", "files"), ("TESTED", "test", "tests"),
          ("IN", "repository", "repositories")]
NET_CMDS = ("===nj", "===nl", "===ns", "===nw", "===net")
BOX_HEAD, BOX_TAIL = 200, 40      # a command's lines shown in SGTR: the first ones, then the last ones when it ends
HIST_ROWS = 6000                  # an objective's history in SGTR: the latest rows
UNSET = object()

TUI_HELP = """In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn
  OBJECTIVES  the cursor shows that objective in OBJECTIVE, SGTR (its whole history) and GRAPH · <CR> go to it
              (it becomes current, aligned with what the others did since) · . back to the current one
  SGTR        a line typed under an objective's history continues THAT objective (achieved: a follow-up request)
  a command runs (⌨ in SGTR's header, its output in a box): a line is its input · <C-d> end of input ·
              <C-c> interrupts it · ===c <text> steers the team instead · a password prompt asks with hidden input
  OBJECTIVE / GRAPH  <CR> on a file: open it in your tab · on an objective: show it
  any pane    n new objective · c continue · x stop · d diff (stat) · D the whole diff in your tab · / recall · r redraw
Network: ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · ===nw who (or :InetJoin sgtr / :InetLeave sgtr)"""


def spans(*parts) -> list:
    """[text, [[start byte, end byte, group]..]] from (text, group) parts."""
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


def stamp(ts: str) -> str:
    """2026-12-03 10:41:07Z"""
    ts = str(ts or "")
    return ts[:10] + " " + ts[11:19] + "Z" if len(ts) >= 19 and ts[10] == "T" else ts


def box_top(kind: str, cmd: str, ts: str) -> list:
    return spans(("╭─ ", "SgtrBoxEdge"), ("⚗ " if kind == "test" else "⚙ ", "SgtrBoxEdge"), (cmd, "SgtrBoxCmd"),
                 (f"   {kind}" + (f" · {stamp(ts)}" if ts else ""), "SgtrDim"))


def box_row(text: str, hl: Optional[str] = None) -> list:
    return spans(("│ ", "SgtrBoxEdge"), (text, hl))


def box_bottom(rc, secs, note: str = "") -> list:
    ok = rc == 0
    return spans(("╰─ ", "SgtrBoxEdge"), (f"{'✔' if ok else '✘'} exit {rc}", "SgtrOk" if ok else "SgtrErr"),
                 (f" · {float(secs or 0):.1f} s", "SgtrDim"),
                 ({"timeout": " · timed out", "interrupted": " · interrupted (C-c)", "killed": " · killed"}.get(note, ""),
                  "SgtrWarn"))


def box_tint(rc) -> str:
    return "SgtrBoxOk" if rc == 0 else "SgtrBoxBad"


class Doc:
    """Lines with highlight spans (byte columns, for nvim extmarks) and what a row points at."""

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
             first_hl: Optional[str] = "SgtrDim"):
        lines = [x.rstrip() for x in str(text or "").strip().split("\n") if x.strip()] or [""]
        for i, x in enumerate(lines[:limit]):
            self.add((first if i == 0 else indent, first_hl if i == 0 else None), (clip(x, 600), hl))
        if len(lines) > limit:
            self.add((indent + f"… {len(lines) - limit} more lines", "SgtrDim"))

    def sec(self, title: str, extra: str = ""):
        self.add((f"---- {title} ----", "SgtrSection"), (f" {extra}" if extra else "", "SgtrDim"))

    def msg(self, t: str, **kw) -> dict:
        return {"t": t, "lines": self.lines, "hls": self.hls, "rows": self.rows, **kw}


class Hist:
    """An objective's SGTR history from its records (console.jsonl, or rebuilt from trace.jsonl): blocks of rows — a
    line, or a command's box (which grows in place while other lines come after it, as in the live pane)."""

    def __init__(self, n: int = 0):
        self.n = n
        self.blocks: List[dict] = []
        self.open: Dict[str, dict] = {}

    def line(self, text, hl: Optional[str] = None):
        for ln in str(text if text is not None else "").split("\n"):
            b = len(ln.encode("utf-8"))
            self.blocks.append({"rows": [[ln, [[0, b, hl]] if hl and b else []]]})

    def _box(self, bid: str, row: Optional[list] = None) -> dict:
        blk = self.open.get(bid)
        if blk is None:  # its top is before the cut, or lost
            blk = {"rows": [row or box_top("run", "⋯", "")], "tint": "SgtrBoxRun", "id": bid}
            self.blocks.append(blk)
            self.open[bid] = blk
        return blk

    def apply(self, rec: dict):
        t = rec.get("t")
        if t == "w":
            self.line(rec.get("text"), rec.get("hl"))
        elif t == "box":
            bid, op = str(rec.get("id")), rec.get("op")
            if op == "open":
                self.open.pop(bid, None)
                self._box(bid, rec.get("row"))["tint"] = rec.get("tint") or "SgtrBoxRun"
            elif op == "out":
                self._box(bid)["rows"].extend(rec.get("rows") or [])
            elif op == "close":
                blk = self._box(bid)
                blk["rows"].append(rec.get("row") or box_bottom("?", 0))
                blk["tint"] = rec.get("tint") or "SgtrBoxOk"
                self.open.pop(bid, None)

    def build(self, max_rows: int = HIST_ROWS) -> dict:
        total = sum(len(b["rows"]) for b in self.blocks)
        i, cut = 0, 0
        while total > max_rows and i < len(self.blocks) - 1:
            total -= len(self.blocks[i]["rows"])
            cut += len(self.blocks[i]["rows"])
            i += 1
        lines: List[str] = []
        hls: List[list] = []
        tints: List[list] = []
        opened: List[dict] = []
        if cut:
            note = (f"⋯ {cut} earlier lines are not shown (the whole history: .singletron/objectives/o{self.n}/"
                    "console.jsonl)")
            lines.append(note)
            hls.append([0, 0, len(note.encode("utf-8")), "SgtrDim"])
        open_ids = {id(b) for b in self.open.values()}
        for b in self.blocks[i:]:
            r0 = len(lines)
            for text, hh in b["rows"]:
                r = len(lines)
                lines.append(text)
                hls.extend([r] + h for h in hh)
            if b.get("tint") and id(b) not in open_ids:
                tints.append([r0, len(lines) - 1, b["tint"]])
            if id(b) in open_ids:
                opened.append({"id": b.get("id"), "top": r0, "rows": len(lines) - r0})
        return {"lines": lines, "hls": hls, "tints": tints, "open": opened, "cut": cut}


_RESULT = re.compile(r"\$ ([^\n]*)\n(?:(PASS|FAIL) )?\(exit (-?\d+), ([\d.]+)s\)(?::\s*([^\n]*))?\n?(.*)", re.S)


def trace_records(n: int, card: dict, trace: List[dict], covered: set, with_head: bool) -> List[dict]:
    """SGTR records rebuilt from an objective's trace, for the iterations its console log does not have (worked on
    before sgtr kept one, or by singletron in a terminal)."""
    out: List[dict] = []

    def w(ts, text, hl=None):
        out.append({"t": "w", "b": "chat", "text": text, "hl": hl, "ts": ts})

    created = card.get("created") or ""
    if with_head:
        w(created, "")
        w(created, f" ◆ objective o{n}: {clip(card.get('title'), 80)} · {when(created)} ", "SgtrObj")
        w(created, f"» {clip(card.get('request'), 2000)}", "SgtrUser")
    for rec in trace:
        k, it, ts = rec.get("k"), rec.get("it"), rec.get("ts") or ""
        if it in covered or k not in ("iteration", "steer", "turn", "act", "ask", "end"):
            continue
        if k == "iteration":
            w(ts, "")
            w(ts, f" o{n} · iteration {it} · {rec.get('origin') or ''} · {when(ts)} ", "SgtrTitle")
            if rec.get("env"):
                w(ts, f"   ⟲ since the last iteration: {clip(rec['env'], 300)}", "SgtrWarn")
        elif k == "steer":
            w(ts, f"   ↳ [USER] {clip(rec.get('text'), 600)}", "SgtrUser")
        elif k == "turn":
            w(ts, f"── turn {rec.get('turn')} ──", "SgtrTurn")
        elif k == "ask":
            w(ts, f" ❓ o{n} asks: {clip(rec.get('q'), 600)} ", "SgtrAsk")
            w(ts, f"» {clip(rec.get('a') or '(no answer)', 600)}", "SgtrUser")
        elif k == "act":
            a = rec.get("a") or {}
            kind = str(a.get("action") or "?")
            w(ts, f"   ⚙ {sg.Team.action_label(kind, a)}", "SgtrAct")
            if a.get("reason"):
                w(ts, f"     {clip(a['reason'], 200)}", "SgtrReason")
            r = str(rec.get("r") or "")
            m = _RESULT.match(r) if kind in ("run", "test") else None
            if m:
                bid = f"t{it}.{rec.get('turn')}"
                rc = int(m.group(3))
                out.append({"t": "box", "op": "open", "id": bid, "row": box_top(kind, m.group(1), ts),
                            "tint": "SgtrBoxRun", "ts": ts})
                body = [x for x in m.group(6).split("\n")]
                out.append({"t": "box", "op": "out", "id": bid, "rows": [box_row(x) for x in body[:BOX_HEAD]],
                            "ts": ts})
                out.append({"t": "box", "op": "close", "id": bid, "row": box_bottom(rc, float(m.group(4))),
                            "tint": box_tint(rc), "ts": ts})
                if m.group(2):
                    w(ts, f"   ⚗ {m.group(1)}: {m.group(2)} — {clip(m.group(5), 160)}",
                      "SgtrOk" if m.group(2) == "PASS" else "SgtrErr")
            else:
                first = r.split("\n", 1)[0]
                bad = r.startswith(("Error", "System: denied")) or "FAIL" in first[:60]
                w(ts, f"     → {clip(first, 200)}" + (f"  (+{r.count(chr(10))} lines)" if "\n" in r else ""),
                  "SgtrErr" if bad else "SgtrOk")
        elif k == "end":
            if rec.get("end") == "done" and rec.get("tests") != "fail" and not rec.get("next"):
                w(ts, f" ✔ o{n} iteration {it}: {clip(rec.get('progress'), 400)} ", "SgtrDone")
            else:
                w(ts, f"   ◇ o{n} iteration {it} ({rec.get('end')}): {clip(rec.get('progress'), 300)}", "SgtrSay")
                if rec.get("next"):
                    w(ts, f"   ➜ next: {clip(rec.get('next'), 300)}", "SgtrMove")
            if rec.get("commit"):
                w(ts, f"   ⎇ committed {rec['commit']}", "SgtrOk")
    return out


class Shell:
    """singletron's Team behind the NDJSON protocol: the shell thread feeds it, a ticker keeps the panes current."""

    def __init__(self, args, repo, mem, llm, home: str):
        self.args, self.home = args, home
        self.running = True
        self.tl = threading.local()  # .o: the objective the shell thread's output belongs to (None: not kept)
        self.clock = threading.RLock()  # the console logs: a record is written, then sent, under it
        self.seqs: Dict[int, int] = {}
        self.boxes: Dict[int, dict] = {}
        self.team = sg.Team(args, repo, mem, llm, self.out, on_cmd=self.on_cmd)
        if args.file:
            try:
                self.team.focus_hint = [repo.rel(args.file)]
            except RepoError:
                pass
        self.raw_chat = llm.chat
        llm.chat = self.tee(llm.chat)  # the LLM pane sees every call the team makes
        self.view: Optional[int] = None  # the objective OBJECTIVE and GRAPH show; None: the current one
        self.inputs: "queue.Queue" = queue.Queue()
        self.sent: Dict[str, object] = {}
        self.dirty = threading.Event()
        self.branch, self.branch_t = "", 0.0
        self.probe_t = 0.0
        self.subjects: Dict[str, str] = {}
        from sgtr_iface import IFace
        self.iface = IFace(self, args, self.json_call, iface_log)

    # ----- SGTR: every line belongs to an objective's history
    def target(self) -> Optional[int]:
        o = getattr(self.tl, "o", UNSET)
        if o is not UNSET:
            return o
        cy = self.team.cyc
        n = cy.get("n") if cy else None
        return n or self.team.mem.current

    def console_path(self, n: int) -> str:
        return os.path.join(self.team.mem.odir(n), "console.jsonl")

    def record(self, o: Optional[int], msg: dict, keep: bool = True):
        """Send msg to SGTR under objective o's history; kept in its console.jsonl (with seq) unless keep is False
        or o is None (shown where SGTR is, not kept)."""
        msg = dict(msg, o=o)
        if o is None or not keep or not self.team.mem.exists(o):
            emit(msg)
            return
        with self.clock:
            if o not in self.seqs:
                n = 0
                for rec in tg.read_jsonl(self.console_path(o)):
                    n = max(n, int(rec.get("seq") or 0))
                self.seqs[o] = n
            self.seqs[o] += 1
            msg["seq"] = self.seqs[o]
            rec = {k: v for k, v in msg.items() if k not in ("o", "part")}
            rec["ts"] = utc_now()
            cy = self.team.cyc
            if cy and cy.get("n") == o:
                rec["it"] = cy.get("k")
            try:
                tg.append_jsonl(self.console_path(o), rec)
            except OSError:
                pass
            emit(msg)

    def say(self, text: str, hl: Optional[str] = None, o=UNSET):
        self.record(self.target() if o is UNSET else o, {"t": "w", "b": "chat", "text": text, "hl": hl})
        self.dirty.set()

    def hist(self, n: int):
        """Objective n's history for SGTR: its console log, and its trace for the iterations the log does not have."""
        mem = self.team.mem
        if not mem.exists(n):
            return emit({"t": "hist", "n": n, "lines": [], "hls": [], "tints": [], "open": [], "upto": 0, "cut": 0})
        with self.clock:
            recs = list(tg.read_jsonl(self.console_path(n)))
            upto = max([int(r.get("seq") or 0) for r in recs] or [0])
            card = mem.card(n)
            covered = {r.get("it") for r in recs if r.get("it")}
            first = recs[0].get("ts") if recs else ""
            created = str(card.get("created") or "")
            with_head = not recs or (first or "") > created[:19] and not any(
                r.get("t") == "w" and str(r.get("text") or "").startswith(f" ◆ objective o{n}:") for r in recs[:40])
            trace = list(tg.read_jsonl(os.path.join(mem.odir(n), "trace.jsonl")))
            rebuilt = trace_records(n, card, trace, covered, with_head)
            allr = sorted([(str(r.get("ts") or ""), 0, i, r) for i, r in enumerate(rebuilt)] +
                          [(str(r.get("ts") or ""), 1, i, r) for i, r in enumerate(recs)], key=lambda x: x[:3])
            h = Hist(n)
            for _, _, _, r in allr:
                h.apply(r)
            emit({"t": "hist", "n": n, "upto": upto, **h.build()})

    # ----- the team's output
    def out(self, text: str, col: str = "plain"):
        if col == "bell":  # a question or an approval waits for the user
            p = self.team.pending
            self.emit_state()
            if p:
                emit({"t": "ask", "kind": p["kind"], "text": p["text"]})
                if self.iface.connected:
                    self.iface.set_state("waiting for the user")
            return
        self.say(text, HL.get(col))

    def on_cmd(self, ev: dict):
        """A command's live output (Team.run_cmd, the worker): a box in SGTR — its first lines, then the last ones."""
        op = ev.get("op")
        if op == "state":
            self.dirty.set()
            return
        bid = ev.get("id")
        b = self.boxes.get(bid)
        if op == "open" or b is None:
            b = self.boxes[bid] = {"o": ev.get("n") or self.target(), "shown": 0, "skipped": 0, "part": None,
                                   "tail": collections.deque(maxlen=BOX_TAIL)}
            self.record(b["o"], {"t": "box", "op": "open", "id": bid, "tint": "SgtrBoxRun",
                                 "row": box_top(ev.get("kind") or "run", ev.get("cmd") or "", utc_now())})
            self.dirty.set()
        o = b["o"]
        if op == "out":
            rows = []
            for ln in ev.get("lines") or []:
                if b["shown"] < BOX_HEAD:
                    rows.append(box_row(ln))
                    b["shown"] += 1
                else:
                    b["skipped"] += 1
                    b["tail"].append(ln)
            part = ev.get("part")
            if b["skipped"]:
                last = part if part is not None else (b["tail"][-1] if b["tail"] else "")
                part_row = box_row(f"⋯ {b['skipped']} more lines (the last ones when it ends) · {clip(last, 120)}",
                                   "SgtrDim")
            else:
                part_row = box_row(part) if part is not None else None
            if rows or part_row != b["part"]:
                b["part"] = part_row
                self.record(o, {"t": "box", "op": "out", "id": bid, "rows": rows, "part": part_row}, keep=bool(rows))
        elif op == "close":
            rows = []
            if b["skipped"]:
                hidden = b["skipped"] - len(b["tail"])
                if hidden > 0:
                    rows.append(box_row(f"⋯ {hidden} lines not shown ⋯", "SgtrDim"))
                rows += [box_row(x) for x in b["tail"]]
            if rows or b["part"] is not None:
                self.record(o, {"t": "box", "op": "out", "id": bid, "rows": rows, "part": None}, keep=bool(rows))
            rc = ev.get("rc")
            self.record(o, {"t": "box", "op": "close", "id": bid, "row": box_bottom(rc, ev.get("secs"), ev.get("note")),
                            "tint": box_tint(rc)})
            self.boxes.pop(bid, None)
            self.dirty.set()

    def tee(self, chat_fn):
        """Wrap LLM.chat: every delta also goes to the LLM pane (thinking dimmed), a header per call."""

        def call(messages, stop=lambda: False, on_delta=None, **kw):
            cy = dict(self.team.cyc)
            head = (f"── o{cy.get('n')}.{cy.get('k')} · turn {cy.get('turn')}/{cy.get('turns')} · {cy.get('phase')}"
                    if cy else "── call")
            if kw.get("think") is False and cy:
                head += " · wrap-up"
            logw("")
            logw(head + " ──", "SgtrTurn")
            st = {"buf": "", "mode": "say", "last": time.time()}

            def flush():
                if st["buf"]:
                    emit({"t": "w", "b": "log", "text": st["buf"], "raw": True,
                          "hl": "SgtrThink" if st["mode"] == "think" else None})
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
        """One short call for the network interface (not shown in the LLM pane, no thinking)."""
        llm = self.team.llm
        if not llm.ready():
            return None
        raw = self.raw_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                            think=False, max_tokens=600, temperature=0.1)
        return parse_json(raw)

    # ----- what the team is doing, for the headers and the network
    def describe_busy(self) -> str:
        t = self.team
        cy = dict(t.cyc)
        if cy:
            return (f"working on o{cy.get('n')} \"{clip(cy.get('title'), 60)}\": iteration {cy.get('k')}, turn "
                    f"{cy.get('turn')}/{cy.get('turns')} ({cy.get('phase')})")
        if t.pending:
            return f"waiting for the user ({t.pending['kind']})"
        return "idle"

    def has_net_work(self) -> bool:
        return bool(self.team.busy)

    def dash_brief(self) -> str:
        mem = self.team.mem
        cur = mem.current
        if not (cur and mem.exists(cur)):
            return f"repository {self.team.repo.name}: no objective yet"
        c = mem.card(cur)
        t = c.get("tests") or {}
        bits = [f"repository {self.team.repo.name}", f"objective o{cur} \"{clip(c.get('title'), 70)}\" "
                f"({c.get('status')}, {c.get('iterations', 0)} iterations)"]
        if t:
            bits.append(f"tests {'pass' if t.get('ok') else 'fail'}: {clip(t.get('summary'), 120)}")
        if c.get("progress"):
            bits.append(f"progress: {clip(c['progress'][-1], 200)}")
        if c.get("next"):
            bits.append(f"next: {clip(c['next'], 160)}")
        return " · ".join(bits)

    def net_table(self) -> str:
        mem = self.team.mem
        rows = [f"o{c['n']} {c.get('status')} \"{clip(c.get('title'), 60)}\"" for c in mem.cards()[-6:]]
        return "Objectives: " + ("; ".join(rows) if rows else "none")

    def net_steer(self, text: str, who: str) -> str:
        """Steering from the network: read at the next turn while it works; else kept on the objective for the
        next iteration (a network message never starts work by itself)."""
        t = self.team
        cur = t.mem.current
        if not (cur and t.mem.exists(cur)):
            return "no objective yet"
        s = f"[from @{who}] {text}"
        if t.busy:
            t.steer.append(s)
            self.say(f"🌐 @{who} steers o{cur}: {clip(text, 200)} (it reads it at the next turn)", "SgtrMove", o=cur)
            return f"steering passed to o{cur}; it reads it at the next turn"
        t.mem.steer(cur, s, "net")
        self.say(f"🌐 @{who} steers o{cur}: {clip(text, 200)} (kept for the next iteration: ===c)", "SgtrMove", o=cur)
        return f"kept on o{cur} for its next iteration (the user starts it)"

    def emit_state(self):
        t = self.team
        llm, mem = t.llm, t.mem
        p = t.pending
        proc = t.proc
        now = time.time()
        if now - self.branch_t > 5:
            self.branch_t = now
            try:
                self.branch = t.repo.branch()
            except Exception:  # noqa: BLE001
                self.branch = ""
        st = {"t": "state", "busy": bool(t.busy), "cyc": dict(t.cyc) or None,
              "pending": {"kind": p["kind"], "text": p["text"]} if p and not p["event"].is_set() else None,
              "cmd": proc.info() if proc is not None else None,
              "awaiting": bool(t.awaiting_objective), "auto_yes": bool(t.auto_yes), "think": bool(llm.think),
              "current": mem.current, "jobs": len(t.jobs),
              "llm": {"port": llm.port, "model": llm.model or "", "up": bool(llm.up), "ctx": llm.n_ctx},
              "graph": mem.graph.state(), "space": mem.space,
              "repo": {"name": t.repo.name, "root": t.repo.root, "branch": self.branch},
              "turns": self.args.turns, "iterations": self.args.iterations, "net": self.iface.summary()}
        js = json.dumps(st, sort_keys=True, ensure_ascii=False)
        if js != self.sent.get("state"):
            self.sent["state"] = js
            emit(st)

    # ----- the panes
    def row_for(self, gid: str) -> Optional[dict]:
        mem = self.team.mem
        k = mem.graph.m.kind(gid)
        if k == "objective" and gid.startswith(mem.space + ":"):
            n = mem.n_of(gid)
            return {"n": n} if n else None
        if k == "file":
            p = (mem.graph.get(gid) or {}).get("path")
            return {"file": p} if p else None
        return None

    def describe(self, gid: str, p: Optional[dict] = None) -> str:
        mem = self.team.mem
        p = p or mem.graph.get(gid) or {}
        if (p.get("_k") or p.get("kind")) == "repo":
            return f"repository {p.get('name') or gid} · {p.get('langs') or ''}".rstrip(" ·")
        return mem.describe(gid, 160, p or None)

    def subject(self, sha: str) -> str:
        if sha not in self.subjects:
            try:
                rc, out = self.team.repo.git("log", "-1", "--format=%s", sha, timeout=10)
                self.subjects[sha] = line1(out, 100) if rc == 0 else ""
            except Exception:  # noqa: BLE001
                self.subjects[sha] = ""
        return self.subjects[sha]

    def card_msg(self, n: Optional[int]) -> dict:
        mem = self.team.mem
        d = Doc()
        c = mem.card(n) if n and mem.exists(n) else {}
        if not c:
            d.add((" no objective yet — type a request in SGTR (i): it becomes the objective", "SgtrDim"))
            return d.msg("card", n=None, title="", status="")
        d.add((f"o{n} ", "SgtrObjN"), (c.get("title") or "", "SgtrName"))
        k = int(c.get("iterations") or 0)
        meta = [f"created {when(c.get('created'))}"]
        if c.get("updated"):
            meta.append(f"updated {when(c.get('updated'))}")
        meta.append(f"{k} iteration{'s' if k != 1 else ''}")
        if c.get("auto_left"):
            meta.append(f"{c['auto_left']} more to go")
        if c.get("revisions"):
            meta.append(f"revised {len(c['revisions'])}×")
        d.add((" · ".join(meta), "SgtrDim"))
        if c.get("tail"):
            tc = mem.card(c["tail"]) if mem.exists(c["tail"]) else {}
            d.add(("tail ", "SgtrLabel"), (f"o{c['tail']} ", "SgtrObjN"), clip(tc.get("title"), 100),
                  row={"n": c["tail"]})
        d.sec("OBJECTIVE" if c.get("objective") else "REQUEST")
        d.para(c.get("objective") or c.get("request"), "SgtrSay", first="  ", indent="  ", limit=12)
        for x in c.get("criteria") or []:
            d.para(x, None, first="  ✓? ", indent="     ", limit=3)
        if c.get("objective") and (c.get("request") or "").strip() != (c.get("objective") or "").strip():
            d.sec("REQUEST")
            d.para(c.get("request"), "SgtrDim", first="  ", indent="  ", limit=6)
        plan = c.get("plan") or []
        if plan:
            d.sec("PLAN", f"{sum(1 for s in plan if s.get('status') == 'done')}/{len(plan)} done")
            for i, s in enumerate(plan, 1):
                mark, hl = MARK.get(s.get("status") or "todo", ("·", "SgtrDim"))
                d.add((f"  {mark} ", hl), (f"{i}. ", "SgtrDim"), clip(line1(s.get("text"), 400), 400),
                      (f"  — {clip(line1(s.get('note'), 200), 200)}" if s.get("note") else "", "SgtrDim"))
        prog = c.get("progress") or []
        if prog:
            d.sec("PROGRESS")
            for x in prog[-5:]:
                d.para(x, None, first="  ▸ ", limit=4)
        if c.get("next"):
            d.sec("NEXT")
            d.para(c["next"], "SgtrMove", first="  ➜ ", limit=6)
        t = c.get("tests") or {}
        if t or c.get("test_cmd"):
            d.sec("TESTS")
            if t:
                ok = bool(t.get("ok"))
                d.add(("  PASS " if ok else "  FAIL ", "SgtrOk" if ok else "SgtrErr"), (f"`{t.get('cmd')}`", "SgtrCode"),
                      (f"  iteration {t.get('it')} · {when(t.get('ts'))}", "SgtrDim"))
                d.para(t.get("summary"), "SgtrDim", first="    ", limit=4)
                if c.get("test_log"):
                    d.add(("    runs ", "SgtrDim"), " ".join(c["test_log"][-24:]))
            else:
                d.add("  ", (f"`{c['test_cmd']}`", "SgtrCode"), ("  not run yet", "SgtrDim"))
            if c.get("untested"):
                d.add(("  ⚠ changed since the last test", "SgtrWarn"))
        al = c.get("aligned") or {}
        if al.get("with") or al.get("user_commits"):
            d.sec("ALIGNED", f"what others did since {when(al.get('since'))}")
            for x in al.get("with") or []:
                d.add(("  ⇄ ", "SgtrMove"), (f"o{x.get('n')} ", "SgtrObjN"), clip(x.get("title"), 90),
                      (f"  {x.get('status')}" + (f" · tests {x['tests']}" if x.get("tests") else ""), "SgtrDim"),
                      row={"n": x.get("n")})
                d.para("; ".join(x.get("why") or []), "SgtrDim", first="     ", indent="     ", limit=2, first_hl=None)
            for u in al.get("user_commits") or []:
                d.add("  ", (str(u.get("sha")), "SgtrSha"), f" {u.get('subject')}",
                      (f"  not singletron · {', '.join(u.get('files') or [])}", "SgtrDim"))
        lessons = c.get("lessons") or []
        if lessons:
            d.sec("LESSONS", str(len(lessons)))
            for x in lessons[-8:]:
                d.para(x.get("text"), "SgtrWarn" if x.get("kind") != "fixed" else "SgtrOk", first="  ✎ ", limit=3)
        steer = c.get("steer") or []
        if steer:
            d.sec("STEERING", str(len(steer)))
            for x in steer[-6:]:
                d.para(x.get("text"), "SgtrUser", first=f"  {x.get('kind') or 'steer'}: ", limit=4)
        files = c.get("files") or []
        if files:
            mine = set(c.get("user_dirty") or [])
            d.sec("FILES", str(len(files)))
            for f in files[:40]:
                d.add("  ", (f, "SgtrFile"), ("  (your uncommitted edits: never auto-committed)" if f in mine else "",
                                              "SgtrWarn"), row={"file": f})
        commits = c.get("commits") or []
        if commits:
            d.sec("COMMITS", str(len(commits)))
            for x in commits[-8:]:
                sha = str(x.get("sha") or "")
                d.add("  ", (sha, "SgtrSha"), f" {self.subject(sha)}",
                      (f"  iteration {x.get('it')} · {when(x.get('ts'))}", "SgtrDim"))
        return d.msg("card", n=n, title=c.get("title") or "", status=c.get("status") or "")

    def objs_msg(self) -> dict:
        mem = self.team.mem
        cards = mem.cards()
        cur = mem.current
        d = Doc()
        status = {}
        if not cards:
            d.add((" no objectives yet", "SgtrDim"))
        for c in reversed(cards):
            n = int(c.get("n") or 0)
            st = str(c.get("status") or "?")
            status[str(n)] = st
            chips = [[st.upper(), f"it {c.get('iterations') or 0}", EDGE.get(st, "Old")]]
            t = c.get("tests") or {}
            if t:
                chips.append(["TEST", "PASS" if t.get("ok") else "FAIL", "Up" if t.get("ok") else "Bad"])
            d.add(("▶ " if n == cur else "  ", "SgtrCur"), (f"o{n:<3} ", "SgtrObjN"),
                  (clip(c.get("title"), 100), "SgtrName" if n == cur else None),
                  (f"  ← o{c['tail']}" if c.get("tail") else "", "SgtrDim"), row={"n": n, "chips": chips})
        return d.msg("objs", cur=cur, total=len(cards), status=status)

    def graph_msg(self, n: Optional[int]) -> dict:
        mem = self.team.mem
        g = mem.graph
        m = g.m
        d = Doc()
        og = mem.og(n) if n else ""
        if not og or og not in m.nodes:
            d.add((" no objective node yet", "SgtrDim"))
            return d.msg("graph", n=n, count=0, src="")
        shown = {og}
        d.add((og, "SgtrSha"), ("  :Tron:TronObjective", "SgtrDim"))
        chain, x = [], og
        while len(chain) < 8:
            nxt = [b for (t, b) in m.out.get(x, {}) if t == "TAIL" and b not in shown]
            if not nxt:
                break
            x = nxt[0]
            shown.add(x)
            chain.append(x)
        after = [a for (t, a) in m.inn.get(og, {}) if t == "TAIL"]
        if chain or after:
            d.sec("TAIL")
            for a in after:
                shown.add(a)
                d.add(("  ↑ ", "SgtrDim"), self.describe(a), ("  (came after)", "SgtrDim"), row=self.row_for(a))
            for i, x in enumerate(chain):
                d.add(("  " + "  " * i + "→ ", "SgtrMove"), self.describe(x), row=self.row_for(x))
        c = mem.card(n)
        edges = list(m.out.get(og, {}).items())
        al = [(b, p) for (t, b), p in edges if t == "RELATED" and "aligned" in (p.get("kinds") or [])]
        if al:
            d.sec("ALIGNED", f"{len(al)} objective{'s' if len(al) != 1 else ''} (RELATED · aligned)")
            for b, p in al:
                shown.add(b)
                d.add(("  ⇄ ", "SgtrMove"), self.describe(b), (f"  {when(p.get('last'))}", "SgtrDim"),
                      row=self.row_for(b))
        links = [ln for ln in c.get("links") or [] if str(ln.get("gid") or "") not in shown]
        if links:
            d.sec("LINKS", "recalled for this objective")
            for ln in links:
                gid = str(ln.get("gid") or "")
                shown.add(gid)
                d.add(("  ⤳ ", "SgtrMove"), clip(ln.get("line"), 220), (f"  {ln.get('why') or ''}", "SgtrDim"),
                      row=self.row_for(gid))
        for t, one, many in AROUND:
            items = [(b, p) for (tt, b), p in edges if tt == t]
            if not items:
                continue
            if t == "TOUCHED":
                items.sort(key=lambda bp: -float(bp[1].get("weight") or 0))
            d.sec(t, f"{len(items)} {one if len(items) == 1 else many}")
            for b, p in items[-12:] if t != "TOUCHED" else items[:12]:
                shown.add(b)
                times = f"  ×{p['n']}" if p.get("n") and int(p["n"]) > 1 else ""
                d.add("  ", self.describe(b), (times, "SgtrDim"), row=self.row_for(b))
        near, src = [], ""
        try:
            near, src = g.neighbors(og, 16)
        except Exception as e:  # noqa: BLE001
            d.add((f"  (neighbours: {line1(e, 120)})", "SgtrErr"))
        rest = [(b, s, why) for b, s, why in near if b not in shown]
        if rest:
            missing = [b for b, _, _ in rest if b not in m.nodes]
            props = {}
            if missing and g.mg and g.mg.up:
                try:
                    props = g.mg.props(missing)
                except Exception:  # noqa: BLE001
                    props = {}
            d.sec("NEAR", f"2 hops, from {src}")
            for b, s, why in rest[:12]:
                p = props.get(b)
                d.add(("  · ", "SgtrDim"), self.describe(b, p) if p or b in m.nodes else b,
                      (f"  {why} {s}", "SgtrDim"), row=self.row_for(b))
        count = len(m.out.get(og, {})) + len(m.inn.get(og, {}))
        return d.msg("graph", n=n, count=count, src=src or g.state())

    def render(self, force: bool = False):
        mem = self.team.mem
        base = os.path.join(mem.home, "objectives")
        sig = []
        try:
            for name in sorted(os.listdir(base)):
                p = os.path.join(base, name, "card.yaml")
                if os.path.isfile(p):
                    sig.append((name, os.path.getmtime(p)))
        except OSError:
            pass
        view = self.view if self.view and mem.exists(self.view) else mem.current
        key = json.dumps([sig, mem.current, view, mem.graph.version])
        if not force and key == self.sent.get("render"):
            return
        self.sent["render"] = key
        for msg in (self.objs_msg(), self.card_msg(view), self.graph_msg(view)):
            js = json.dumps(msg, sort_keys=True, ensure_ascii=False)
            if force or js != self.sent.get(msg["t"]):
                self.sent[msg["t"]] = js
                emit(msg)

    def ticker(self):
        last_cur = self.team.mem.current
        while self.running:
            self.dirty.wait(0.25)
            self.dirty.clear()
            try:
                cur = self.team.mem.current
                if cur != last_cur:  # ==== or ===g: the panes follow the new current objective
                    last_cur, self.view = cur, None
                t = self.team
                if not t.llm.up and not t.busy and time.time() - self.probe_t > 15:
                    self.probe_t = time.time()
                    t.llm.ready()
                self.emit_state()
                self.render()
            except Exception as e:  # noqa: BLE001
                logw(f"sgtr: render error: {type(e).__name__}: {e}", "ErrorMsg")
                time.sleep(1)

    # ----- input
    def shell(self):
        """The user's lines, in order (===g and switching objectives wait for the team: never in the reader)."""
        while self.running:
            try:
                text, o = self.inputs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.on_input(text, o)
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {e}", "ErrorMsg", o=None)
            finally:
                self.tl.__dict__.pop("o", None)
            self.dirty.set()

    def on_input(self, text: str, o: Optional[int] = None):
        """A line typed in SGTR under objective o's history (None: no objective yet)."""
        t = text.strip()
        if not t:
            return
        team, mem = self.team, self.team.mem
        cur = mem.current
        o = int(o) if isinstance(o, (int, float)) and mem.exists(int(o)) else None
        other = o is not None and o != cur  # typed under another objective: it continues THAT one
        head, _, rest = t.partition(" ")
        rest = rest.strip()
        self.tl.o = None

        def echo(where):
            self.say(f"» {t}", "SgtrUser", o=where)

        if t.lower() in ("exit", "quit", ":q"):
            echo(None)
            return self.say("(sgtrq or :SgtrQuit stops sgtr; q goes back to your tab)", "SgtrDim", o=None)
        if head in ("===h", "===?") or t == "?":
            echo(None)
            self.say("\n".join(x for x in sg.HELP.split("\n") if not x.startswith(("Submit:", "Commands:"))), None,
                     o=None)
            return self.say(TUI_HELP, "SgtrDim", o=None)
        if head in NET_CMDS:
            echo(None)
            return self.net_command(t)
        if head == "====":
            echo(None)
            if not rest and not team.pending:
                team.awaiting_objective = True
                return self.say("◆ new objective: type it — or ===x to keep the current one", "SgtrObj", o=None)
            return team.submit(t)
        if head == "===g":
            n = int(rest.lstrip("o")) if rest.lstrip("o").isdigit() else 0
            echo(None)
            if not n:
                return self.say("===g <n>: go to objective n (===l lists them)", "SgtrWarn", o=None)
            self.tl.o = n if mem.exists(n) else None
            team.goto(n, brief=True)
            return
        if head == "===c" and other:
            self.tl.o = o
            echo(o)
            return self.switch(o, rest)
        if head == "===s" and not rest and o:
            t = f"===s {o}"
        if head in ("===x", "===c"):
            self.tl.o = cur
            echo(cur)
            return team.submit(t)
        if head.startswith("==="):
            echo(None)
            return team.submit(t)
        # a plain line: an answer, a new objective, steering, or a request for objective o
        if team.awaiting_objective and not other:
            echo(None)
            return team.submit(t)
        if team.pending and not other:
            self.tl.o = cur
            echo(cur)
            return team.submit(t)
        if other:
            self.tl.o = o
            echo(o)
            return self.switch(o, t)
        if team.proc is not None:  # a command started meanwhile: the line is its input (its terminal echoes it)
            team.proc.feed(text)
            return
        self.tl.o = cur
        echo(cur)
        team.submit(t)

    def switch(self, o: int, text: str):
        """Continue objective o with text (a follow-up request when it was achieved): the team stops after its turn,
        o becomes current, aligned with what the other objectives did since it was last worked on."""
        team = self.team
        if team.busy:
            cy = dict(team.cyc)
            run = cy.get("n") or team.mem.current
            self.say(f"   ✖ o{run} stops after this turn, then o{o} continues with your line", "SgtrWarn")
            self.say(f"   ✖ o{run} stops after this turn: you continue o{o}", "SgtrWarn", o=run)
        if team.goto(o, brief=True) and team.mem.current == o:
            team.continue_(o, text)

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
            self.say(self.iface.net.who() if self.iface.connected else "not connected", "SgtrDim", o=None)
        else:
            s = self.iface.summary()
            self.say(f"🌐 {'joined' if s['joined'] else 'not joined'} · "
                     f"{'connected' if s['connected'] else 'disconnected'} · {s['network'] or 'network'} {s['hub']} as "
                     f"@{s['name']} [{s['state']}]\n   ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · "
                     "===nw who", "SgtrDim", o=None)

    def on_op(self, msg: dict):
        op = msg.get("op")
        n = msg.get("n")
        n = int(n) if isinstance(n, (int, float)) or (isinstance(n, str) and n.isdigit()) else None
        if op == "view":
            self.view = n
        elif op == "goto" and n:
            self.view = None
            self.inputs.put((f"===g {n}", None))
        elif op == "hist" and n:
            try:
                self.hist(n)
            except Exception as e:  # noqa: BLE001
                emit({"t": "hist", "n": n, "lines": [f"(history: {type(e).__name__}: {e})"], "hls": [], "tints": [],
                      "open": [], "upto": 0, "cut": 0})
            return
        elif op == "refresh":
            self.render(force=True)
            return
        self.dirty.set()

    def on_cmdin(self, msg: dict):
        proc = self.team.proc
        if proc is None:
            if msg.get("text"):
                self.say("(the command had ended: your line was not used — type it again)", "SgtrDim", o=None)
        elif msg.get("signal") == "int":
            proc.interrupt()
        elif msg.get("eof"):
            proc.eof()
        else:
            proc.feed(str(msg.get("text") or ""))

    def reader(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            t = msg.get("t")
            if t == "input":
                self.inputs.put((str(msg.get("text") or ""), msg.get("o")))
            elif t == "cmdin":
                self.on_cmdin(msg)
            elif t == "op":
                self.on_op(msg)
            elif t == "cancel":
                if self.team.busy or self.team.pending or self.team.jobs:
                    self.team.submit("===x")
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
        if self.team.busy:
            self.say("… saving where the work stands", "SgtrDim", o=None)
        self.team.shutdown(wait=20)
        self.running = False
        try:
            self.iface.net.close()
        except Exception:  # noqa: BLE001
            pass
        self.emit_state()
        emit({"t": "exit"})


def main():
    ap = sg.build_parser()
    ap.description = "sgtr: singletron as a mimd agent (backend of sgtr.lua); singletron's options and these:"
    g = ap.add_argument_group("Intelligence Network (iFace)")
    g.add_argument("--net-hub", default=os.environ.get("SGTR_NET_HUB", "127.0.0.1:7788"))
    g.add_argument("--net-network", default="")
    g.add_argument("--net-name", default="")
    g.add_argument("--net-purpose", default="")
    g.add_argument("--net-max-depth", type=int, default=4)
    g.add_argument("--net-rate", type=int, default=6)
    args = ap.parse_args()
    try:
        repo, mem, llm, home = sg.open_workspace(args)
    except RepoError as e:
        emit({"t": "w", "b": "chat", "text": f"✘ {e}", "hl": "ErrorMsg", "o": None})
        emit({"t": "w", "b": "chat", "text": "  start sgtr from a file or folder inside a git repository (or :Sgtr <path>)",
              "hl": "SgtrDim", "o": None})
        emit({"t": "exit"})
        return 2
    shell = Shell(args, repo, mem, llm, home)
    logw(f"LLM — singletron's calls at {args.host}:{llm.port} (thinking dimmed)", "SgtrTitle")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "SgtrTitle")
    import sgtr_iface
    if sgtr_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + sgtr_iface.INET_ERROR, "ErrorMsg")
    shell.emit_state()  # first: SGTR opens the current objective's history, the banner comes after it
    shell.render(force=True)
    shell.tl.o = None  # the banner is shown, not kept in a history
    sg.banner(shell.team, shell.out, home)
    shell.say("   i: type · ===h help · q back to your tab · the OBJECTIVES cursor shows an objective's whole history",
              "SgtrDim")
    shell.tl.__dict__.pop("o", None)
    shell.team.worker.start()
    threading.Thread(target=shell.ticker, daemon=True, name="sgtr-ticker").start()
    threading.Thread(target=shell.shell, daemon=True, name="sgtr-shell").start()
    if args.net_name:
        shell.iface.join()
    shell.reader()
    return 0


if __name__ == "__main__":
    sys.exit(main())
