#!/usr/bin/env python
"""
gcat: a git operator as a mimd agent — the headless backend of gcat.lua (same folder).

gcat works on the git repository Neovim started in (or ===repo <path>): status, branches, commits, rebases, merges,
conflicts, stashes, GitHub; every change goes through gcat_ops (daily .git backup, snapshots, op log, undo at the git
level). The current branch is the context (console, card, the LLM's [BRANCH]); a switch changes it and is kept in the
trail. A chain of changes is a PLAN the user reviews before it runs. What gcat learns about each repository
(conventions, hot files, lessons) is kept and recalled across repositories (gcat_core; Memgraph optional).

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat","text","hl","c":branch|null,"seq":k?}   a console line of a branch's context (null: the
      current one) · {"t":"w","b":"log"|"iface","text","hl",("raw"|"eos")}   the LLM and IFACE panes
  {"t":"hist","c","lines","hls","upto"}       a branch's console
  {"t":"status"|"map"|"branches"|"github"|"plan","lines","hls","rows",…}     the panes (rows: what a line is)
  {"t":"state",…} · {"t":"info","title","text","ft"} · {"t":"ask","kind","text"} · {"t":"alert","text"}
  {"t":"open","path","line"} a file in the user's tab · {"t":"commit_draft","text"} the COMMIT editor, filled
  {"t":"repo","key"} another repository (consoles start again) · {"t":"exit"}
nvim -> backend
  {"t":"input","text","c"} · {"t":"cancel"} · {"t":"quit"} · {"t":"net","op":"join"|"leave",…}
  {"t":"op","op":…}  refresh · visible{on} · touch{path} · view{c} · stage / unstage / discard {path|all} · diff{path,
      staged} · commit{message, amend} · stash{act, ref} · undo{k} · redo · resolve{path, how} · locate{q} · map_back
      · switch{branch, how} · branch_new{name, from} · branch_delete{branch, remote} · merge{src} · rebase{onto} ·
      fold{id} · filter{text} · plan{act, n, steps, step} · plan_for{kind, …} · gh{act, …} · gh_token{token} ·
      draft_commit · repo{path} · op_show{k}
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

_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")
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
    import gcat_core as core  # noqa: E402
    import gcat_git as gg  # noqa: E402
    import gcat_graph as gr  # noqa: E402
    from gcat_agent import Agent, Work  # noqa: E402
    from gcat_gh import GitHub, checks_summary  # noqa: E402
    from gcat_graph import append_jsonl, clip, line1, read_jsonl, utc_now, when  # noqa: E402
    from gcat_llm import LLM  # noqa: E402
    from gcat_ops import human, mask  # noqa: E402
except Exception as _e:  # noqa: BLE001
    emit({"t": "w", "b": "chat", "text": f"✘ cannot load gcat from {HERE}: {type(_e).__name__}: {_e}",
          "hl": "ErrorMsg", "c": None})
    emit({"t": "exit"})
    sys.exit(2)

HL = {"title": "GcatTitle", "turn": "GcatTurn", "act": "GcatAct", "ok": "GcatOk", "err": "GcatErr",
      "warn": "GcatWarn", "say": "GcatSay", "obj": "GcatObj", "ask": "GcatAsk", "done": "GcatDone", "dim": "GcatDim",
      "move": "GcatMove", "user": "GcatUser", "plain": None}
NET_CMDS = ("===nj", "===nl", "===ns", "===nw", "===net")
TRANSIENT = object()
ST_CHIP = {"M": "MOD", "T": "TYPE", "A": "ADD", "D": "DEL", "R": "REN", "C": "COPY", "?": "NEW", "U": "CONF"}

HELP = """gcat — the git operator of this repository. Type a request (gcat plans, asks before a change, and every change
is undoable), or:
  !<git args>          run git yourself (no approval; still snapshotted, undoable) · !gh <args> the GitHub CLI
  ===u [k]  undo (back to before op k; none: the last change) · ===redo · ===ops [n] the op log · ===op k one op
  ===l <q>  locate a commit / file / branch / words (-S text: the pickaxe) in MAP · ===t the trail
  ===sw <b> switch (local changes: stashed with the branch) · ===nb <name> [from] new branch · ===del <b> delete
  ===rb <onto> rebase plan · ===mg <src> merge plan · ===pull · ===push · ===sq [msg] squash plan · ===clean
  ===main update local main · ===p [n] the plan · ===pa run all · ===ps one step · ===pc continue · ===pk skip
  ===px abort · ===pu undo the plan · ===pn drop it · ===cm draft a commit message (COMMIT editor)
  ===gh [args] GitHub (no args: refresh) · ===gh token [value|forget] the credential · ===know what gcat knows
  ===k learn the repository again · ===note <text> · ===rc <words> recall · ===bk backups (===bk now)
  ===repo [path] another repository · ===y auto-approve changes on/off · ===T thinking on/off · ===m Memgraph sync
  ===x stop · ===h this help · ===nj / ===nl / ===ns / ===nw the network
Keys: STATUS s stage · u unstage (on a section's header: all of it) · S stage everything · x discard (a stash: drop)
  · <CR> / = diff · c commit · C amend · gc draft · z stash · Z pop · o / t / b ours / theirs / both · e edit ·
  a resolved · U undo (an op line: back to before it) · R redo · f fetch · F pull · P push · L locate
  BRANCHES <CR> switch · n new · D delete · m merge into here · r rebase here onto it · L map · o fold · / filter ·
  C cleanup · v its console  ·  MAP <CR> locate what the line names · <BS> back · y yank sha · o open the file
  PLAN a all · s step · c continue · k skip · x abort · e edit · d drop step · U undo the plan
  GITHUB <CR> details · c checkout · m merge · R rerun · o browser · p new PR · T token · r refresh"""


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

    def sec(self, title: str, extra: str = "", row: Optional[dict] = None):
        self.add((f"---- {title} ----", "GcatSection"), (f" {extra}" if extra else "", "GcatDim"), row=row)

    def msg(self, t: str, **kw) -> dict:
        return {"t": t, "lines": self.lines, "hls": self.hls, "rows": self.rows, **kw}


def pad(s: str, n: int) -> str:
    s = str(s or "")
    w = len(s)
    return s + " " * max(1, n - w) if w < n else clip(s, n - 1) + " "


def refs_hl(refs: str) -> list:
    out = []
    for r in [x.strip() for x in (refs or "").split(",") if x.strip()]:
        hl = "GcatHeadRef" if r.startswith("HEAD") else "GcatTagRef" if r.startswith("tag:") else \
            "GcatRemoteRef" if "/" in r and r.split("/")[0] in ("origin", "upstream") else "GcatLocalRef"
        out.append((f"({r})" if not out else f" ({r})", hl))
    return out


# ---------------------------------------------------------------- the shell
class Shell:
    def __init__(self, args, mem: core.Memory, llm: LLM):
        self.args, self.mem, self.llm = args, mem, llm
        self.running = True
        self.gh = GitHub(mem.home, None)
        self.w: Optional[Work] = None
        self.clock = threading.RLock()
        self.seqs: Dict[str, int] = {}
        self.inputs: "queue.Queue" = queue.Queue()
        self.sent: Dict[str, str] = {}
        self.need = set(("status", "branches", "map", "github", "plan"))
        self.dirty_ev = threading.Event()
        self.visible = False
        self.view: Optional[str] = None
        self.map_stack: List[Dict] = [{"kind": "map", "q": "HEAD"}]
        self.folds = {"remote_only", "tags"}
        self.bfilter = ""
        self.status_cache: Optional[Dict] = None
        self.branches_cache: Optional[Dict] = None
        self.gh_merged: Dict[str, int] = {}
        self.gh_t = 0.0
        self.probe_t = 0.0
        self.last_poll = 0.0
        self.plan_n: Optional[int] = None
        self.awaiting: Optional[str] = None
        self.agent = Agent(args, mem, llm, self)
        self.raw_chat = llm.chat
        llm.chat = self.tee(llm.chat)
        from gcat_iface import IFace
        self.iface = IFace(self, args, self.json_call, iface_log)

    # ----- the repository
    def open_repo(self, path: str) -> bool:
        try:
            w = Work(self.mem, path, self.args, self.gh, self.ops_say, self.on_repo_change, self.on_branch,
                     self.agent.ask_any)
        except gg.GitError as e:
            self.say(f"✘ {e}", "GcatErr", c=TRANSIENT)
            return False
        old = self.w
        if old and old.key == w.key:
            return True
        self.w = w
        self.gh.repo = w.repo
        self.gh.data = {}
        self.gh_t = 0
        self.seqs.clear()
        self.view = None
        self.map_stack = [{"kind": "map", "q": "HEAD"}]
        self.status_cache = self.branches_cache = None
        w.ops.on_op = self.on_op_recorded
        w.ops.start_watch()
        emit({"t": "repo", "key": w.key, "name": w.name, "root": w.repo.root})
        self.need |= {"status", "branches", "map", "github", "plan"}
        threading.Thread(target=self.learn, args=(w,), daemon=True, name="gcat-learn").start()
        threading.Thread(target=self.gh_refresh, daemon=True).start()
        self.dirty()
        return True

    def learn(self, w: Work, force: bool = False):
        last = self.mem.learned_at(w.key)
        if not force and last and time.time() - time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ")) + \
                time.timezone < 6 * 3600:
            return
        try:
            new = core.learn(w.repo)
        except Exception as e:  # noqa: BLE001
            return self.say(f"✎ learning {w.name} failed: {type(e).__name__}: {line1(e, 200)}", "GcatWarn",
                            c=TRANSIENT)
        old = self.mem.knowledge(w.key)
        facts, changed = core.merge_learned(old, new)
        self.mem.save_knowledge(w.key, facts, utc_now())
        for k, f in new.items():
            gid = f"{self.mem.rg(w.key)}:f:{gr.sha8(k)}"
            self.mem.graph.node("fact", gid, key=k, text=f["text"], kind="auto")
            self.mem.graph.edge(self.mem.rg(w.key), "LEARNED", gid)
        for ch in changed:
            self.mem.note(w.key, f"changed since gcat last looked — {ch}", "change")
        first = not last
        self.say(f"✎ {'learned' if first else 'looked again at'} {w.name}: {len(new)} facts"
                 + (f" · {len(changed)} changed" if changed else "") + " (===know lists them)", "GcatDim",
                 c=TRANSIENT if not first else None)

    # ----- the console: every line belongs to a branch's context
    def ctx(self) -> str:
        return self.w.branch if self.w else "@none"

    def console_path(self, c: str) -> Optional[str]:
        return self.mem.console_path(self.w.key, c) if self.w else None

    def record(self, c, msg: dict):
        if c is TRANSIENT or not self.w:
            emit(dict(msg, c=None))
            return
        c = c or self.ctx()
        msg = dict(msg, c=c)
        with self.clock:
            path = self.console_path(c)
            if c not in self.seqs:
                n = 0
                for rec in read_jsonl(path):
                    n = max(n, int(rec.get("seq") or 0))
                self.seqs[c] = n
            self.seqs[c] += 1
            msg["seq"] = self.seqs[c]
            rec = {k: v for k, v in msg.items() if k != "c"}
            rec["ts"] = utc_now()
            try:
                append_jsonl(path, rec)
            except OSError:
                pass
            emit(msg)

    def say(self, text: str, hl: Optional[str] = None, c=None):
        self.record(c, {"t": "w", "b": "chat", "text": mask(text), "hl": hl})

    def out(self, text: str, col: str = "plain", c=None):
        if col == "bell":
            p = self.agent.pending
            self.emit_state()
            if p:
                emit({"t": "ask", "kind": p["kind"], "text": p["text"]})
                if self.iface.connected:
                    self.iface.set_state("waiting for the user")
            return
        self.say(text, HL.get(col, None), c)

    def ops_say(self, text: str, col: str = "dim"):
        self.say(text, HL.get(col), None)

    def hist(self, c: str):
        with self.clock:
            path = self.console_path(c)
            recs = list(read_jsonl(path)) if path else []
            upto = max([int(r.get("seq") or 0) for r in recs] or [0])
            lines, hls = [], []
            cap = int(self.args.console_lines or 2000)
            cut = max(0, len(recs) - cap)
            if cut:
                note = f"⋯ {cut} earlier lines in {path}"
                lines.append(note)
                hls.append([0, 0, len(note.encode()), "GcatDim"])
            for r in recs[cut:]:
                for ln in str(r.get("text") or "").split("\n"):
                    b = len(ln.encode("utf-8"))
                    if r.get("hl") and b:
                        hls.append([len(lines), 0, b, r["hl"]])
                    lines.append(ln)
            emit({"t": "hist", "c": c, "lines": lines, "hls": hls, "upto": upto})

    def dirty(self, *what):
        if what:
            self.need |= set(what)
        self.dirty_ev.set()

    # ----- callbacks from the op engine
    def on_repo_change(self):
        self.status_cache = None
        self.branches_cache = None
        self.dirty("status", "branches", "map", "plan")

    def on_op_recorded(self, op: Dict):
        w = self.w
        if not w:
            return
        gid = f"{self.mem.rg(w.key)}:op:{op['k']}"
        self.mem.graph.node("op", gid, k=op["k"], cmd=str(op.get("cmd"))[:200], by=op.get("by"), ok=bool(op.get("ok")),
                            ts=op.get("ts"), branch=op.get("branch"))
        self.mem.graph.edge(self.mem.bg(w.key, op.get("branch") or w.branch), "DID", gid)
        if op.get("plan"):
            self.mem.graph.edge(gid, "IN", f"{self.mem.rg(w.key)}:p:{op['plan']}")
        if op.get("by") == "undo" and op.get("of"):
            self.mem.graph.edge(gid, "UNDID", f"{self.mem.rg(w.key)}:op:{op['of']}")
        if op.get("by") == "external":
            self.say(f"↪ #{op['k']} {clip(op.get('cmd'), 160)}", "GcatDim", c=op.get("branch") or None)
        self.dirty("status", "branches", "map")

    def on_branch(self, a: str, b: str, how: str, k: Optional[int]):
        w = self.w
        if not w:
            return
        w.branch = b
        self.view = None
        self.mem.add_trail(w.key, a, b, how, k)
        card = self.mem.card(w.key, b)
        if not card.get("purpose") and not b.startswith("@"):
            first = w.repo.commits(["--reverse", f"{w.repo.main_ref()}..{b}"], 400)
            if first:
                self.mem.update_card(w.key, b, lambda c: c.__setitem__("purpose",
                                                                       f"first commit: {clip(first[0]['subject'], 120)}"))
        self.say(f"→ left for {b} ({how}{f', op #{k}' if k else ''})", "GcatMove", c=a)
        self.say(f"◆ on {b} · from {a} · {how} · {when(utc_now())}", "GcatObj", c=b)
        c2 = self.mem.card(w.key, b)
        last = next((r for r in reversed(c2.get("requests") or []) if r.get("answer")), None)
        if last:
            self.say(f"  last here: {clip(last.get('text'), 100)} → {clip(last.get('answer'), 160)}", "GcatDim", c=b)
        for s in w.repo.stashes():
            if s["msg"].endswith(f"gcat: left on {b} when switching to {a}") or f"gcat: left on {b} when" in s["msg"]:
                self.say(f"  ≡ {s['ref']} holds the changes you left here ({gg.ago_text(s['ts'])}): Z in STATUS pops "
                         "it", "GcatAsk", c=b)
                break
        self.map_stack = [{"kind": "map", "q": "HEAD"}]
        self.dirty("status", "branches", "map", "github", "plan")
        threading.Thread(target=self.gh_refresh, daemon=True).start()

    # ----- the LLM's calls, streamed to the LLM pane
    def tee(self, chat_fn):
        def call(messages, stop=lambda: False, on_delta=None, **kw):
            cy = dict(self.agent.cyc)
            head = (f"── {cy.get('c')} · request {cy.get('k')} · turn {cy.get('turn')}/{cy.get('turns')}" if cy
                    else "── call")
            logw("")
            logw(head + f" · {when(utc_now())} ──", "GcatTurn")
            st = {"buf": "", "mode": "say", "last": time.time()}

            def flush():
                if st["buf"]:
                    emit({"t": "w", "b": "log", "text": st["buf"], "raw": True,
                          "hl": "GcatThink" if st["mode"] == "think" else None})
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
        from gcat_llm import parse_json
        if not self.llm.ready():
            return None
        raw = self.raw_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                            think=False, max_tokens=600, temperature=0.1)
        return parse_json(raw)

    # ----- for the network interface
    def llm_ready(self) -> bool:
        return self.llm.ready()

    def conn_names(self) -> str:
        return f"{self.w.name} on {self.w.branch}" if self.w else "no repository yet"

    def describe_busy(self) -> str:
        cy = dict(self.agent.cyc)
        if cy:
            return f"working on {cy.get('c')}: request {cy.get('k')}, turn {cy.get('turn')}/{cy.get('turns')}"
        if self.agent.pbusy:
            return f"running plan {self.agent.pbusy}"
        return "idle"

    def has_net_work(self) -> bool:
        return bool(self.agent.busy or self.agent.pbusy)

    def dash_brief(self) -> str:
        if not self.w:
            return "no repository"
        st = self.status_cache or {}
        return (f"repo {self.w.name}, branch {self.w.branch}; " +
                f"{len(st.get('staged') or [])} staged, {len(st.get('unstaged') or [])} changed, "
                f"{len(st.get('conflicts') or [])} conflicts")

    def net_table(self) -> str:
        if not self.w:
            return ""
        return "Recent branches: " + ", ".join(b for b, _ in self.mem.recent_branches(self.w.key, 6))

    def net_steer(self, text: str, who: str) -> str:
        s = f"[from @{who}] {text}"
        if self.agent.busy:
            self.agent.steer.append(s)
            self.say(f"🌐 @{who} steers: {clip(text, 200)} (read at the next turn)", "GcatMove")
            return "passed to the running request"
        if self.w:
            self.mem.update_card(self.w.key, self.w.branch, lambda c: c.setdefault("notes", []).append(clip(s, 300)))
        self.say(f"🌐 @{who}: {clip(text, 200)} (kept as a note on {self.ctx()})", "GcatMove")
        return f"kept as a note on {self.ctx()}"

    # ================================================================ state + panes
    def emit_state(self):
        a, llm, w = self.agent, self.llm, self.w
        p = a.pending
        plan = w.plans.active() if w else None
        st = {"t": "state", "busy": bool(a.busy), "pbusy": a.pbusy, "cyc": dict(a.cyc) or None,
              "pending": {"kind": p["kind"], "text": p["text"]} if p and not p["event"].is_set() else None,
              "plan_wait": a.plan_wait, "auto_yes": bool(a.auto_yes), "think": bool(llm.think),
              "repo": {"name": w.name, "root": w.repo.root, "key": w.key} if w else None,
              "branch": w.branch if w else None, "view": self.view, "ops_busy": w.ops.busy if w else "",
              "plan": {"n": plan["n"], "status": plan["status"], "title": plan.get("title"),
                       "steps": len(plan.get("steps") or []),
                       "done": len([s for s in plan.get("steps") or [] if s.get("status") in ("done", "skipped")])}
              if plan else None,
              "in_progress": (self.status_cache or {}).get("in_progress") or {},
              "conflicts": len((self.status_cache or {}).get("conflicts") or []),
              "llm": {"port": llm.port, "model": llm.model or "", "up": bool(llm.up), "ctx": llm.n_ctx},
              "graph": self.mem.graph.state(), "space": self.mem.space, "net": self.iface.summary(),
              "gh": {"login": self.gh.login, "error": self.gh.auth_error, "slug": w.repo.github() if w else None},
              "backup": bool(w and w.ops.backed), "awaiting": self.awaiting}
        js = json.dumps(st, sort_keys=True, ensure_ascii=False, default=str)
        if js != self.sent.get("state"):
            self.sent["state"] = js
            emit(st)

    def send_doc(self, msg: Dict):
        js = json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str)
        if js != self.sent.get(msg["t"]):
            self.sent[msg["t"]] = js
            emit(msg)

    def render(self):
        need, self.need = self.need, set()
        for name in ("status", "branches", "map", "plan", "github"):
            if name not in need:
                continue
            try:
                msg = getattr(self, f"{name}_msg")()
            except Exception as e:  # noqa: BLE001
                d = Doc()
                d.add((f" {name}: {type(e).__name__}: {line1(e, 300)}", "GcatErr"))
                msg = d.msg(name)
                if self.args.debug:
                    import traceback
                    logw(traceback.format_exc(), "ErrorMsg")
            self.send_doc(msg)

    # ----- STATUS
    def status_msg(self) -> Dict:
        d = Doc()
        w = self.w
        if not w:
            d.add((" not in a git repository — ===repo <path> (or start Neovim in one)", "GcatDim"))
            return d.msg("status", branch=None)
        repo = w.repo
        st = repo.status()
        self.status_cache = st
        ip = st.get("in_progress") or {}
        name = st["branch"] or (f"{ip['branch']} ({ip['op']} in progress, HEAD at {gg.short(st.get('oid') or '')})"
                                if ip.get("branch") else "detached at " + gg.short(st.get("oid") or ""))
        d.add((" ⎇ ", "GcatDim"), (name, "GcatBranchName" if st["branch"] or ip.get("branch") else "GcatWarn"),
              row={"branch": st["branch"]} if st["branch"] else None)
        bits = []
        if st.get("upstream"):
            bits += [(f"   ⇅ {st['upstream']} ", "GcatRemoteRef"), (f"↑{st['ahead']}", "GcatAhead" if st["ahead"]
                                                                     else "GcatDim"),
                     (" ", None), (f"↓{st['behind']}", "GcatBehind" if st["behind"] else "GcatDim")]
        elif st["branch"]:
            bits += [("   ⇅ not pushed (P publishes it)", "GcatDim")]
        m = self.map_cache_head() if not ip.get("op") else None
        if m and not m.get("same") and m.get("fork"):
            bits += [("  · ", "GcatDim"), (f"{m['main_name']} ", "GcatMainRef"),
                     (f"↑{m['ahead']}", "GcatAhead" if m["ahead"] else "GcatDim"), (" ", None),
                     (f"↓{m['behind']}", "GcatBehind" if m["behind"] else "GcatDim")]
        elif m and m.get("same"):
            bits += [("  · = ", "GcatDim"), (m.get("main_name") or "main", "GcatMainRef")]
        if bits:
            d.add(*bits)
        gd = self.gh.data or {}
        pr = gd.get("pr") if gd.get("branch") == w.branch else None
        if pr:
            ck = checks_summary(pr.get("statusCheckRollup"))
            d.add(("   ⚇ ", "GcatDim"), (f"PR #{pr['number']} ", "GcatPR"), (f"{pr.get('state', '').lower()} ",
                                                                            "GcatDim"),
                  (f"✔{ck['ok']} ", "GcatOk" if ck["ok"] else "GcatDim"), (f"✘{ck['bad']} ", "GcatErr" if ck["bad"]
                                                                          else "GcatDim"),
                  (f"⧗{ck['wait']} ", "GcatWarn" if ck["wait"] else "GcatDim"), (clip(pr.get("title"), 50), None),
                  row={"pr": pr["number"]})
        if ip.get("op"):
            text = f"   ⚠ {ip['op'].upper()}"
            if ip.get("total"):
                text += f" {ip.get('step')}/{ip.get('total')}"
            if ip.get("onto_name"):
                text += f" onto {ip['onto_name']}"
            if ip.get("stopped"):
                c = repo.commits([ip["stopped"], "-1"], 1)
                if c:
                    text += f" · stopped at {c[0]['h']} “{clip(c[0]['subject'], 40)}”"
            d.add((text, "GcatInProgress"))
            hint = ("resolve the conflicts below, then c in PLAN (or ===pc) continues" if st["conflicts"] else
                    "===pc continues · ===px aborts")
            d.add(("     " + hint, "GcatDim"))
        if w.ops.backed:
            b = next((x for x in reversed(w.ops.backups) if x.get("day") == w.ops.backed), {})
            d.add(("   ⛃ ", "GcatDim"), (f".git backed up today → {b.get('path', '')}", "GcatDim"),
                  row={"file": b.get("path")} if b.get("path") else None)
        else:
            d.add(("   ⛃ no .git backup yet today: the first change makes one", "GcatDim"))
        d.add("")

        def files(title: str, items: List[Dict], kind: str, ns: Dict):
            if not items:
                return
            d.sec(f"{title} {len(items)}", row={"section": kind})
            for e in items[:300]:
                x = e.get("x") if kind == "staged" else e.get("y")
                if kind == "conflicts":
                    icon, hl, chip, edge = "⚔", "GcatConflict", e["xy"], "Bad"
                elif kind == "untracked":
                    icon, hl, chip, edge = "✚", "GcatUntracked", "NEW", "Run"
                else:
                    icon = {"D": "✘", "R": "⇄", "A": "✚"}.get(x, "●" if kind == "staged" else "✎")
                    hl = "GcatStaged" if kind == "staged" else ("GcatDeleted" if x == "D" else "GcatModified")
                    chip, edge = ST_CHIP.get(x, x), ("Up" if kind == "staged" else "Bad" if x == "D" else "Warn")
                st_ = ns.get(e["path"])
                val = (f"+{st_[0]} −{st_[1]}" if st_ and st_[0] != "-" else "bin") if st_ else e.get("word", "")
                text = e["path"] + (f"  ← {e['orig']}" if e.get("orig") else "")
                d.add((f" {icon} ", hl), (text, hl if kind != "staged" else "GcatFile"),
                      ("   " + e.get("word", "") if kind == "conflicts" else "", "GcatDim"),
                      row={"path": e["path"], "kind": kind, "chips": [[chip, val, edge]]})
            if len(items) > 300:
                d.add((f"   … {len(items) - 300} more", "GcatDim"))
        files("CONFLICTS", st["conflicts"], "conflicts", {})
        files("STAGED", st["staged"], "staged", st["numstat_staged"])
        files("NOT STAGED", st["unstaged"], "unstaged", st["numstat"])
        files("UNTRACKED", st["untracked"], "untracked", {})
        if not (st["conflicts"] or st["staged"] or st["unstaged"] or st["untracked"]):
            d.add((" ✔ nothing to commit — the work tree is clean", "GcatOk"))
        stashes = repo.stashes()
        if stashes:
            d.add("")
            d.sec(f"STASHES {len(stashes)}")
            for s in stashes[:12]:
                mine = f"left on {w.branch} when" in s["msg"]
                d.add((" ≡ ", "GcatAsk" if mine else "GcatDim"), (s["ref"], "GcatSha"), ("  ", None),
                      (clip(s["msg"], 70), "GcatAsk" if mine else None), (f"  {gg.ago(s['ts'])}", "GcatDim"),
                      row={"stash": s["ref"]})
        ops = w.ops.ops[-int(self.args.ops_shown):]
        if ops:
            und = w.ops.undone()
            lu, lr = w.ops.last_undoable(), w.ops.last_redoable()
            d.add("")
            d.sec("OPS", (f"U undoes #{lu['k']}" if lu else "") + (f" · R redoes #{lr['of']}" if lr else ""))
            for o in reversed(ops):
                k = int(o["k"])
                by = o.get("by")
                icon = "⟲" if by == "undo" else "↪" if by == "external" else ("✔" if o.get("ok") else "✘")
                hl = "GcatDim" if k in und else ("GcatErr" if not o.get("ok") else "GcatOpExt" if by == "external"
                                                 else "GcatOpUndo" if by == "undo" else None)
                edge = "Old" if k in und else "Run" if by == "external" else "Mag" if by == "undo" else \
                    "Bad" if not o.get("ok") else "Up"
                d.add((f" #{k:<4}", "GcatSha"), (f"{icon} ", hl or "GcatOk"),
                      (clip(o.get("cmd"), 64), hl), (f"  {str(o.get('ts'))[11:16]}Z", "GcatDim"),
                      row={"op": k, "chips": [[by.upper() if by != "you" else "YOU", "undone" if k in und else
                                               (o.get("branch") or "")[:18], edge]]})
        return d.msg("status", branch=w.branch)

    def map_cache_head(self) -> Optional[Dict]:
        repo = self.w.repo
        key = (repo.oid("HEAD"), repo.oid(repo.main_ref()), repo.run(["rev-parse", "-q", "--verify", "@{upstream}"],
                                                                      net=False).out.strip())
        if getattr(self, "_head_key", None) == key:
            return self._head_map
        try:
            m = repo.map("HEAD")
        except gg.GitError:
            return None
        self._head_key, self._head_map = key, m
        return m

    # ----- BRANCHES
    def branches_msg(self) -> Dict:
        d = Doc()
        w = self.w
        if not w:
            d.add((" no repository", "GcatDim"))
            return d.msg("branches", total=0)
        repo = w.repo
        info = repo.branches(with_ab=int(self.args.ab_branches))
        self.branches_cache = info
        main, cur = info["main"], repo.head().get("branch")
        flt = self.bfilter.lower()
        ok = (lambda n: flt in n.lower()) if flt else (lambda n: True)
        stale_s = float(self.args.stale_days) * 86400
        byname = {b["name"]: b for b in info["local"]}

        def chips(b: Dict) -> List[list]:
            out = []
            if b["name"] != main and ("ahead" in b):
                out.append(["↑" + str(b.get("ahead", 0)), "↓" + str(b.get("behind", 0)),
                            "Run" if b.get("ahead") else "Old"])
            if b.get("merged"):
                out.append(["MERGED", main, "Up"])
            elif b["name"] in self.gh_merged:
                out.append(["MERGED", f"PR #{self.gh_merged[b['name']]}", "Up"])
            if b.get("gone"):
                out.append(["GONE", "upstream", "Bad"])
            elif b.get("up_ahead") or b.get("up_behind"):
                out.append(["⇅", f"↑{b['up_ahead']} ↓{b['up_behind']}", "Warn"])
            if b.get("ts") and time.time() - float(b["ts"]) > stale_s and not b.get("merged"):
                out.append(["STALE", gg.ago(b["ts"]), "Old"])
            return out

        def line(b: Dict, icon: str, hl: str, indent: str = " ", remote: bool = False):
            name = b["name"]
            d.add((f"{indent}{icon} ", hl), (name, "GcatCurBranch" if name == cur else hl if icon != " " else
                                             "GcatBranch"),
                  (f"  {gg.ago(b.get('ts'))}", "GcatDim"),
                  row={"branch": name, "remote": remote, "chips": chips(b) if not remote else []})

        total = len(info["local"])
        if flt:
            d.add((f" / {self.bfilter}", "GcatAsk"), ("  (/ again: another filter · empty: all)", "GcatDim"))
        if cur and ok(cur) and cur in byname:
            d.sec("HERE")
            line(byname[cur], "▶", "GcatCurBranch")
        elif not cur:
            d.sec("HERE")
            d.add((f" ▶ detached at {gg.short(repo.head().get('oid') or '')}", "GcatWarn"))
        trail = [(b, t) for b, t in self.mem.recent_branches(w.key, int(self.args.trail_shown), exclude=cur)
                 if b in byname and ok(b)]
        if trail:
            d.sec("TRAIL", "where you came from")
            for b, t in trail:
                bb = byname[b]
                d.add(("  ↺ ", "GcatTrail"), (b, "GcatBranch"), (f"  {when(t)}", "GcatDim"),
                      row={"branch": b, "chips": chips(bb)})
        if main in byname and main != cur and ok(main):
            d.sec("MAIN")
            line(byname[main], "★", "GcatMainRef")
        rest = [b for b in info["local"] if b["name"] not in (cur, main) and ok(b["name"])]
        if rest:
            d.sec(f"LOCAL {len(rest)}")
            groups = collections.OrderedDict()
            for b in sorted(rest, key=lambda b: b["name"]):
                g = b["name"].split("/")[0] + "/" if "/" in b["name"] else ""
                groups.setdefault(g, []).append(b)
            for g, items in groups.items():
                if not g:
                    for b in items:
                        line(b, "·", "GcatBranch")
                    continue
                gid = "g:" + g
                folded = gid in self.folds and not flt
                d.add(("  " + ("▸ " if folded else "▾ "), "GcatFold"), (g, "GcatGroup"), (f" {len(items)}", "GcatDim"),
                      row={"fold": gid})
                if not folded:
                    for b in items:
                        line(b, "·", "GcatBranch", indent="    ")
        ro = [b for b in info["remote_only"] if ok(b["name"])]
        if ro:
            folded = "remote_only" in self.folds and not flt
            d.add(("  " + ("▸ " if folded else "▾ "), "GcatFold"), (f"REMOTE ONLY {len(ro)}", "GcatSection"),
                  ("  not checked out here (<CR> checks one out)", "GcatDim"), row={"fold": "remote_only"})
            if not folded:
                for b in ro[:200]:
                    line(b, "☁", "GcatRemoteRef", indent="    ", remote=True)
        tags = [t for t in info["tags"] if ok(t["name"])]
        if tags:
            folded = "tags" in self.folds and not flt
            d.add(("  " + ("▸ " if folded else "▾ "), "GcatFold"), (f"TAGS {len(tags)}", "GcatSection"),
                  row={"fold": "tags"})
            if not folded:
                for t in tags:
                    d.add(("    🏷 ", "GcatTagRef"), (t["name"], "GcatTagRef"), (f"  {gg.ago(t['ts'])}", "GcatDim"),
                          row={"tag": t["name"]})
        return d.msg("branches", total=total, cur=cur, filter=self.bfilter)

    # ----- MAP
    def map_msg(self) -> Dict:
        d = Doc()
        w = self.w
        if not w:
            d.add((" no repository", "GcatDim"))
            return d.msg("map", kind="none", title="")
        top = self.map_stack[-1]
        kind = top["kind"]
        try:
            if kind == "map":
                title = self.draw_map(d, w.repo.map(top.get("q") or "HEAD"))
            elif kind == "commit":
                title = self.draw_commit(d, w.repo.locate_commit(top["q"]))
            elif kind == "file":
                title = self.draw_file(d, w.repo.locate_file(top["q"]))
            elif kind == "search":
                title = self.draw_search(d, w.repo.search(top["q"]))
            elif kind == "diff":
                title = self.draw_diff(d, top)
            elif kind == "conflicts":
                title = self.draw_conflicts(d)
            elif kind == "pr":
                title = self.draw_pr(d, top["q"])
            elif kind == "op":
                title = self.draw_op(d, int(top["q"]))
            elif kind == "text":
                title = top.get("title") or ""
                for ln in top.get("lines") or []:
                    d.add(ln)
            else:
                title = kind
        except gg.GitError as e:
            d.add((f" ✘ {e}", "GcatErr"))
            title = f"{kind} {top.get('q')}"
        return d.msg("map", kind=kind, title=title, depth=len(self.map_stack))

    def draw_map(self, d: Doc, m: Dict) -> str:
        name, main = m.get("name"), m.get("main_name") or "main"
        if m.get("error"):
            d.add((f" {m['error']}", "GcatDim"))
            return name
        d.add((" ⎇ ", "GcatDim"), (name, "GcatBranchName"), ("  against  ", "GcatDim"), (m.get("main"), "GcatMainRef"),
              row={"branch": name})
        if m.get("same"):
            d.add(("   the same commit as ", "GcatDim"), (m["main"], "GcatMainRef"))
        elif m.get("fork"):
            fc = m.get("fork_c") or {}
            ahead, behind = m.get("ahead", 0), m.get("behind", 0)
            dots = lambda n, ch: (f"{ch}──" * min(n, 6)) + ("⋯──" if n > 6 else "")  # noqa: E731
            lab = max(len(main), len(name), 4) + 2
            d.add("")
            d.add(("  " + pad(main, lab), "GcatMainRef"), ("      ╭──", "GcatGraph"), (dots(behind, "○"), "GcatTheirs"),
                  (f" {m['main']}", "GcatMainRef"), (f"   ↓{behind} new on {main} since the fork" if behind else
                                                     f"   {main} has nothing new", "GcatBehind" if behind else "GcatDim"))
            d.add(("  " + pad("fork", lab), "GcatDim"), ("──◆──┤", "GcatGraph"),
                  (f"   {gg.short(m['fork'])} · {gg.utc_day(fc.get('ts'))} ({gg.ago(fc.get('ts'))}) · "
                   f"{clip(fc.get('subject'), 50)}", "GcatDim"), row={"sha": m["fork"]})
            d.add(("  " + pad(name, lab), "GcatBranchName"), ("      ╰──", "GcatGraph"), (dots(ahead, "●"), "GcatMine"),
                  (f" {name}", "GcatBranchName"), (f"   ↑{ahead} only here" if ahead else "   nothing of its own",
                                                   "GcatAhead" if ahead else "GcatDim"))
            if m.get("upstream"):
                d.add(("  " + pad("remote", lab), "GcatDim"), (f"      ⇅ {m['upstream']} ↑{m.get('up_ahead', 0)} "
                                                               f"↓{m.get('up_behind', 0)}", "GcatRemoteRef"))
            pr = m.get("predict")
            if pr is not None and behind:
                d.add("")
                if pr:
                    d.add((f"  ⚠ bringing {main} in (merge or rebase) would conflict in: ", "GcatWarn"),
                          (", ".join(pr[:8]) + (" …" if len(pr) > 8 else ""), "GcatConflict"))
                else:
                    d.add((f"  ✔ {main} comes in without conflicts (git merge-tree)", "GcatOk"))
            mine = m.get("mine") or []
            if mine:
                d.add("")
                d.sec(f"ON {name}, NOT IN {main} ({ahead})")
                for c in mine:
                    d.add(("  ● ", "GcatMine"), (c["h"] + " ", "GcatSha"), (clip(c["subject"], 64), None),
                          (f"  {gg.ago(c['ts'])} {clip(c['author'], 16)}", "GcatDim"),
                          row={"sha": c["oid"], "chips": [["UNPUSHED", "", "Warn"]] if c.get("unpushed") else []})
            theirs = m.get("theirs") or []
            if theirs:
                d.add("")
                d.sec(f"NEW ON {main} SINCE THE FORK ({behind})", "" if behind <= len(theirs) else
                      f"the last {len(theirs)}")
                for c in theirs:
                    d.add(("  ○ ", "GcatTheirs"), (c["h"] + " ", "GcatSha"), (clip(c["subject"], 64), None),
                          (f"  {gg.ago(c['ts'])} {clip(c['author'], 16)}", "GcatDim"), row={"sha": c["oid"]})
        d.add("")
        d.sec("GRAPH")
        for g in m.get("graph") or []:
            if "h" in g:
                d.add(("  " + g["g"], "GcatGraph"), (g["h"] + " ", "GcatSha"), *refs_hl(g.get("refs")),
                      (" " if g.get("refs") else "", None), (clip(g.get("subject"), 70), None),
                      (f"  {gg.ago(g.get('ts'))}", "GcatDim"), row={"sha": g["h"]})
            else:
                d.add(("  " + g["g"], "GcatGraph"))
        return f"{name} vs {main}"

    def draw_commit(self, d: Doc, c: Dict) -> str:
        main = c["main"]
        d.add((" ◉ ", "GcatMine"), (c["h"] + " ", "GcatSha"), (c["subject"], "GcatName"), row={"sha": c["oid"]})
        d.add((f"   {c['author']} · {gg.utc_day(c['ts'])} ({gg.ago(c['ts'])})"
               + (f" · committed by {c['committer']}" if c["committer"] != c["author"] else ""), "GcatDim"))
        d.add("")
        if c["in_main"]:
            mb = c.get("merged_by")
            if mb:
                d.add(("   ✔ IN ", "GcatOk"), (main, "GcatMainRef"), (f" — brought in by the merge {mb['h']} ", None),
                      (f"“{clip(mb['subject'], 50)}”", "GcatDim"), (f" ({gg.utc_day(mb['ts'])}, {c.get('main_dist')} "
                                                                    f"commits back on {main})", "GcatDim"),
                      row={"sha": mb["oid"]})
                d.add(("   ", None), (f"{main} ──○── ⋯ ──◆ {mb['h']} ── {c.get('main_dist')} ──○ {main}", "GcatGraph"))
                d.add(("   ", None), ("                ╰── ⋯ ──◉ " + c["h"], "GcatGraph"))
            else:
                d.add(("   ✔ IN ", "GcatOk"), (main, "GcatMainRef"), (f" — on its own line, {c.get('main_dist')} "
                                                                         "commits back", None))
                d.add(("   ", None), (f"{main} ──○── ⋯ ──◉ {c['h']} ── {c.get('main_dist')} ──○ {main}", "GcatGraph"))
            if c.get("name_rev"):
                d.add(("   name: ", "GcatDim"), (c["name_rev"], "GcatSha"))
        else:
            where = c.get("branches") or []
            d.add(("   ✘ NOT IN ", "GcatErr"), (main, "GcatMainRef"),
                  (f" — on {', '.join(where[:5])}" if where else " — on no branch (only in the reflog / op log)",
                   None))
            if c.get("fork") and where:
                d.add(("   ", None), (f"{main} ──○── ⋯ ──◆ {gg.short(c['fork'])} ── ⋯ ──○ {main}", "GcatGraph"))
                d.add(("   ", None), (f"                  ╰── {c.get('after_fork')} ──◉ {c['h']} ── "
                                      f"{c.get('to_tip', '?')} ──● {c.get('tip')}", "GcatGraph"))
        d.add(("   ✔ in HEAD" if c.get("head_has") else "   ✘ not in HEAD (your branch does not have it)",
               "GcatOk" if c.get("head_has") else "GcatWarn"))
        if c.get("first_tag"):
            d.add((f"   🏷 first in {c['first_tag']}" + (f" (+{c['ntags'] - 1} later tags)" if c["ntags"] > 1 else ""),
                   "GcatTagRef"))
        gd = self.gh
        if gd.login and self.args.gh_lookup:
            pr = gd.pr_of_commit(c["oid"])
            if pr:
                d.add(("   ⚇ ", "GcatDim"), (f"PR #{pr['number']}", "GcatPR"), (f" {pr.get('state', '').lower()} "
                                                                                f"“{clip(pr.get('title'), 60)}”", None),
                      row={"pr": pr["number"]})
        d.add("")
        d.sec(f"FILES {c['nfiles']}", c.get("shortstat") or "")
        for f in c["files"]:
            st = f[0][:1]
            path = f[-1]
            d.add((f"  {st} ", {"A": "GcatOk", "D": "GcatErr", "R": "GcatMove"}.get(st, "GcatWarn")),
                  (path, "GcatFile"), (f"  ← {f[1]}" if st == "R" and len(f) > 2 else "", "GcatDim"),
                  row={"path": path, "rev": c["oid"]})
        if c.get("body"):
            d.add("")
            d.sec("MESSAGE")
            for ln in c["body"].split("\n")[:30]:
                d.add(("  " + ln, None))
        if c.get("branches"):
            d.add("")
            d.sec(f"BRANCHES WITH IT {len(c['branches'])}")
            for b in c["branches"][:30]:
                d.add(("  ⎇ ", "GcatDim"), (b, "GcatBranch"), row={"branch": b})
        return f"commit {c['h']}"

    def draw_file(self, d: Doc, f: Dict) -> str:
        path, main = f["path"], f["main"]
        d.add((" 🗎 ", "GcatDim"), (path, "GcatFileName"), row={"path": path, "open": True})
        wt = f["worktree"]
        hl = "GcatOk" if wt == "clean" else "GcatErr" if wt.startswith("conflict") else "GcatWarn"
        d.add(("   work tree   ", "GcatLabel"), (("✔ " if wt == "clean" else "● ") + wt + ("" if f["exists"] else
                                                                                     " · not on disk"), hl))
        d.add(("   HEAD        ", "GcatLabel"), ("✔ tracked" if f["in_head"] else "✘ not in HEAD",
                                                 "GcatOk" if f["in_head"] else "GcatWarn"))
        ob, om = f.get("on_branch", ""), f.get("on_main", "")
        word = {"A": "added", "M": "changed", "D": "deleted", "R": "renamed", "T": "type changed"}
        if not f.get("fork"):
            d.add(("   " + pad(main, 12), "GcatLabel"), ("✔ present" if f["in_main"] else "✘ absent",
                                                       "GcatOk" if f["in_main"] else "GcatDim"))
        else:
            bs, ms = f.get("branch_stat"), f.get("main_stat")
            if ob and om:
                text, hl = (f"⚠ {word.get(ob[:1], ob)} here (+{bs[0]} −{bs[1]}) AND {word.get(om[:1], om)} on {main} "
                            f"(+{ms[0]} −{ms[1]}) since the fork: they may conflict" if bs and ms else
                            f"⚠ changed on both sides since the fork"), "GcatWarn"
            elif ob:
                text, hl = f"{word.get(ob[:1], ob)} on this branch only" + (f" (+{bs[0]} −{bs[1]})" if bs else "") + \
                    f" · {main} has it as at the fork", "GcatMine"
            elif om:
                text, hl = f"{word.get(om[:1], om)} on {main} since the fork" + (f" (+{ms[0]} −{ms[1]})" if ms else "") \
                    + " · this branch does not have that yet", "GcatTheirs"
            else:
                text, hl = ("the same here and on " + main) if f["in_main"] or f["in_head"] else "in neither", "GcatOk"
            d.add(("   " + pad(main, 12), "GcatLabel"), (("✔ present · " if f["in_main"] else "✘ absent · ") + text, hl))
        hist = f.get("history") or []
        if hist:
            d.add("")
            d.sec(f"HISTORY {len(hist)}", "● only on this branch · ○ in " + main)
            for c in hist:
                d.add(("  ● " if c.get("mine") else "  ○ ", "GcatMine" if c.get("mine") else "GcatTheirs"),
                      (c["h"] + " ", "GcatSha"), (f"{c.get('st', ' ')} ", "GcatDim"), (clip(c["subject"], 60), None),
                      (f"  {gg.utc_day(c['ts'])[:10]} {clip(c['author'], 14)}", "GcatDim"),
                      (f"  ← {c['from']}" if c.get("from") else "", "GcatMove"), row={"sha": c["oid"], "path": path})
        for c in f.get("deleted") or []:
            if c is (f.get("deleted") or [None])[0]:
                d.add("")
                d.sec("DELETED")
            d.add(("  ✘ ", "GcatErr"), (c["h"] + " ", "GcatSha"), (clip(c["subject"], 50), None),
                  (f"  {gg.utc_day(c['ts'])[:10]} {clip(c['author'], 14)}", "GcatDim"),
                  (f"  {'in ' + main if c['in_main'] else 'not in ' + main}", "GcatOk" if c["in_main"] else "GcatDim"),
                  row={"sha": c["oid"]})
            d.add((f"     its last content: git show {c['h']}^:{path} · back: !restore --source={c['h']}^ -- {path}",
                   "GcatDim"))
        for c in f.get("elsewhere") or []:
            if c is f["elsewhere"][0]:
                d.add("")
                d.sec("ON OTHER BRANCHES ONLY")
            d.add(("  · ", "GcatDim"), (c.get("h", "") + " ", "GcatSha"), (clip(c.get("subject"), 60), None),
                  row={"sha": c.get("oid")})
        if not hist and not f.get("deleted") and not f.get("elsewhere") and not f["exists"]:
            d.add(("   git has never seen this path", "GcatDim"))
        return f"file {path}"

    def draw_search(self, d: Doc, s: Dict) -> str:
        q = s["q"]
        if s.get("sha"):
            d.add(("  ◉ a commit: ", "GcatDim"), (gg.short(s["sha"]), "GcatSha"), ("  <CR> places it", "GcatDim"),
                  row={"sha": s["sha"]})
        any_ = False
        for title, key, icon, rowk, hl in (("BRANCHES", "branches", "⎇", "branch", "GcatBranch"),
                                           ("TAGS", "tags", "🏷", "tag", "GcatTagRef"),
                                           ("FILES", "files", "🗎", "path", "GcatFile"),
                                           ("DELETED FILES", "deleted", "✘", "path", "GcatErr")):
            items = s.get(key) or []
            if items:
                any_ = True
                d.sec(f"{title} {len(items)}")
                for x in items:
                    d.add((f"  {icon} ", "GcatDim"), (x, hl), row={rowk: x})
                d.add("")
        cs = s.get("commits") or []
        if cs:
            any_ = True
            mref = self.w.repo.main_ref()
            d.sec(f"COMMITS {len(cs)}", "pickaxe: " + s["pickaxe"] if s.get("pickaxe") else "message matches")
            for c in cs:
                inm = self.w.repo.is_ancestor(c["oid"], mref)
                d.add(("  ○ " if inm else "  ● ", "GcatTheirs" if inm else "GcatMine"), (c["h"] + " ", "GcatSha"),
                      (clip(c["subject"], 64), None), (f"  {gg.ago(c['ts'])} {clip(c['author'], 14)}", "GcatDim"),
                      row={"sha": c["oid"], "chips": [] if inm else [["NOT IN", self.w.repo.main_branch(), "Warn"]]})
        if not any_ and not s.get("sha"):
            d.add((f"  nothing found for “{q}”", "GcatDim"))
        return f"search “{clip(q, 40)}”"

    def draw_diff(self, d: Doc, top: Dict) -> str:
        repo = self.w.repo
        lines = repo.diff(top.get("q"), bool(top.get("staged")), top.get("rev"))
        path = cur = top.get("q")
        for ln in lines:
            if ln.startswith("diff --git"):
                cur = ln.split(" b/", 1)[-1]
                d.add((ln, "GcatDiffHead"), row={"path": cur, "open": True})
            elif ln.startswith(("+++", "---", "index ", "new file", "deleted file", "similarity", "rename ")):
                d.add((ln, "GcatDiffMeta"))
            elif ln.startswith("@@"):
                m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", ln)
                d.add((ln, "GcatDiffHunk"), row={"path": cur, "line": int(m.group(1)) if m else 1, "open": True}
                      if cur else None)
            elif ln.startswith("+"):
                d.add((ln, "GcatDiffAdd"))
            elif ln.startswith("-"):
                d.add((ln, "GcatDiffDel"))
            else:
                d.add(ln)
        if not lines or lines == [""]:
            d.add(("  no difference", "GcatDim"))
        what = "staged " if top.get("staged") else ""
        return f"{what}diff {path or ''}" + (f" @ {gg.short(top['rev'])}" if top.get("rev") else "")

    def draw_conflicts(self, d: Doc) -> str:
        repo = self.w.repo
        st = self.status_cache or repo.status()
        ip = st.get("in_progress") or {}
        ours, theirs = ("HEAD (the new base)", "the commit being replayed (yours)") if ip.get("op") == "rebase" \
            else ("HEAD (this branch)", "the incoming side")
        d.add((f" ⚔ {len(st['conflicts'])} conflicted files", "GcatConflict"),
              (f"  · {ip.get('op') or ''} in progress" if ip.get("op") else "", "GcatDim"))
        d.add(("   o = ours: ", "GcatDim"), (ours, "GcatOurs"), ("  ·  t = theirs: ", "GcatDim"), (theirs, "GcatTheirsC"))
        d.add(("   b both (union) · e edit the file · a mark resolved — in STATUS or here on a file", "GcatDim"))
        for c in st["conflicts"]:
            d.add("")
            h = repo.conflict_hunks(c["path"])
            d.add(("⚔ ", "GcatConflict"), (c["path"], "GcatFileName"), (f"  {c['word']} · {h.get('total', 0)} regions",
                                                                        "GcatDim"),
                  row={"path": c["path"], "kind": "conflicts", "open": True})
            for hk in h.get("hunks") or []:
                d.add((f"  line {hk['start']}", "GcatDim"), row={"path": c["path"], "line": hk["start"], "open": True,
                                                                 "kind": "conflicts"})
                d.add(("  <<<<<<< ", "GcatOurs"), (hk.get("ours_label") or "ours", "GcatOurs"))
                for ln in hk["ours"][:20]:
                    d.add(("  │ " + ln, "GcatOurs"))
                if len(hk["ours"]) > 20:
                    d.add((f"  │ … {len(hk['ours']) - 20} more", "GcatDim"))
                if hk["base"]:
                    d.add(("  ||||||| base", "GcatDim"))
                    for ln in hk["base"][:8]:
                        d.add(("  │ " + ln, "GcatDim"))
                d.add(("  =======", "GcatDim"))
                for ln in hk["theirs"][:20]:
                    d.add(("  │ " + ln, "GcatTheirsC"))
                if len(hk["theirs"]) > 20:
                    d.add((f"  │ … {len(hk['theirs']) - 20} more", "GcatDim"))
                d.add(("  >>>>>>> ", "GcatTheirsC"), (hk.get("theirs_label") or "theirs", "GcatTheirsC"))
        if not st["conflicts"]:
            d.add(("  ✔ no conflicts left", "GcatOk"))
        return "conflicts"

    def draw_pr(self, d: Doc, num) -> str:
        try:
            p = self.gh.json(["pr", "view", str(num), "--json", "number,title,body,state,author,headRefName,"
                              "baseRefName,reviewDecision,mergeable,statusCheckRollup,additions,deletions,files,"
                              "commits,url,isDraft,comments,reviews"], timeout=40)
        except gg.GitError as e:
            d.add((f" ✘ {e}", "GcatErr"))
            return f"PR #{num}"
        ck = checks_summary(p.get("statusCheckRollup"))
        d.add((" ⚇ ", "GcatDim"), (f"#{p['number']} ", "GcatPR"), (p.get("title") or "", "GcatName"),
              row={"pr": p["number"], "url": p.get("url")})
        d.add((f"   {p.get('state')}{' · draft' if p.get('isDraft') else ''} · @{(p.get('author') or {}).get('login')} "
               f"· {p.get('headRefName')} → {p.get('baseRefName')} · +{p.get('additions')} −{p.get('deletions')}",
               "GcatDim"), row={"branch": p.get("headRefName")})
        d.add(("   review ", "GcatLabel"), (str(p.get("reviewDecision") or "none"), "GcatOk" if p.get(
            "reviewDecision") == "APPROVED" else "GcatWarn"), ("   mergeable ", "GcatLabel"),
              (str(p.get("mergeable") or "?"), "GcatOk" if p.get("mergeable") == "MERGEABLE" else "GcatWarn"),
              (f"   checks ✔{ck['ok']} ✘{ck['bad']} ⧗{ck['wait']}", "GcatErr" if ck["bad"] else "GcatDim"))
        if p.get("statusCheckRollup"):
            d.add("")
            d.sec("CHECKS")
            for c in p["statusCheckRollup"][:30]:
                concl = str(c.get("conclusion") or c.get("state") or c.get("status") or "")
                ok = concl.upper() in ("SUCCESS", "NEUTRAL", "SKIPPED")
                d.add(("  ✔ " if ok else "  ✘ " if concl.upper() in ("FAILURE", "CANCELLED", "TIMED_OUT", "ERROR")
                       else "  ⧗ ", "GcatOk" if ok else "GcatErr" if not concl or concl.upper() != "PENDING" else
                       "GcatWarn"), (clip(c.get("name") or c.get("context") or "?", 50), None),
                      (f"  {concl.lower()}", "GcatDim"), row={"url": c.get("detailsUrl") or c.get("targetUrl")})
        if p.get("files"):
            d.add("")
            d.sec(f"FILES {len(p['files'])}")
            for f in p["files"][:60]:
                d.add(("  ", None), (f["path"], "GcatFile"), (f"  +{f.get('additions')} −{f.get('deletions')}",
                                                               "GcatDim"), row={"path": f["path"]})
        if p.get("body"):
            d.add("")
            d.sec("DESCRIPTION")
            for ln in str(p["body"]).split("\n")[:40]:
                d.add("  " + ln)
        for c in (p.get("comments") or [])[-6:]:
            if c is (p.get("comments") or [])[-6:][0]:
                d.add("")
                d.sec("COMMENTS")
            d.add((f"  @{(c.get('author') or {}).get('login')} ", "GcatPR"), (clip(line1(c.get("body"), 200), 200), None))
        return f"PR #{num}"

    def draw_op(self, d: Doc, k: int) -> str:
        w = self.w
        o = w.ops.get(k)
        if not o:
            d.add((f" no op #{k}", "GcatErr"))
            return f"op #{k}"
        und = k in w.ops.undone()
        d.add((f" #{k} ", "GcatSha"), (o.get("cmd") or "", "GcatName"), ("  (undone)" if und else "", "GcatDim"),
              row={"op": k})
        d.add((f"   {o.get('by')} · {when(o.get('ts'))} · on {o.get('branch')}"
               + (f" → {o['to']}" if o.get("to") else "") + f" · exit {o.get('rc')}"
               + (f" · plan p{o['plan']} step {o.get('step')}" if o.get("plan") else "")
               + (f" · {o.get('why')}" if o.get("why") else ""), "GcatDim"))
        a, b = w.ops.snaps.load(o.get("before")), w.ops.snaps.load(o.get("after"))
        if a and b:
            moved = [r for r in sorted(set(a["refs"]) | set(b["refs"])) if a["refs"].get(r) != b["refs"].get(r)]
            if moved or a["head"] != b["head"]:
                d.add("")
                d.sec("REFS")
                if a["head"] != b["head"]:
                    d.add(("  HEAD ", "GcatLabel"), (f"{a['head'].get('sym') or gg.short(a['head'].get('oid'))} → "
                                                     f"{b['head'].get('sym') or gg.short(b['head'].get('oid'))}",
                                                     "GcatMove"))
                for r in moved[:30]:
                    d.add(("  " + r.replace("refs/heads/", "").replace("refs/", ""), "GcatBranch"),
                          (f"  {gg.short(a['refs'].get(r) or '') or '∅'} → {gg.short(b['refs'].get(r) or '') or '∅'}",
                           "GcatSha"))
            if a.get("work") and b.get("work") and a["work"] != b["work"]:
                r = w.repo.run(["diff", "--stat=100", a["work"], b["work"]], env={
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES": w.ops.snaps.side_objects}, net=False)
                if r.rc == 0 and r.out.strip():
                    d.add("")
                    d.sec("FILES (work tree before → after)")
                    for ln in r.out.rstrip().split("\n")[-40:]:
                        d.add("  " + ln)
        if o.get("out"):
            d.add("")
            d.sec("OUTPUT")
            for ln in str(o["out"]).split("\n")[:60]:
                d.add("  " + ln)
        if o.get("refs_moved"):
            d.add(("  refs: " + ", ".join(o["refs_moved"][:10]), "GcatDim"))
        d.add("")
        d.add(("  U on this op in STATUS (or ===u " + str(k) + ") puts the repository back as before it", "GcatDim"))
        return f"op #{k}"

    # ----- PLAN
    def plan_msg(self) -> Dict:
        d = Doc()
        w = self.w
        if not w:
            return d.msg("plan", n=None, status=None)
        p = w.plans.get(self.plan_n) if self.plan_n else None
        p = p or w.plans.active()
        if not p:
            d.add((" no plan — gcat proposes one for any chain of changes (rebase, merge, cleanup …); "
                   "BRANCHES r / m make one too", "GcatDim"))
            recent = w.plans.recent(6)
            if recent:
                d.add("")
                d.sec("RECENT")
                for x in recent:
                    d.add((f" p{x['n']} ", "GcatSha"), (f"{x['status']:<9}", "GcatDim"), (clip(x.get("title"), 60), None),
                          (f"  {when(x.get('created'))}", "GcatDim"), row={"plan": x["n"]})
            return d.msg("plan", n=None, status=None)
        st = p["status"]
        stl = {"proposed": "GcatAsk", "running": "GcatMove", "paused": "GcatWarn", "failed": "GcatErr",
               "done": "GcatOk", "rejected": "GcatDim", "aborted": "GcatDim"}.get(st, None)
        d.add((f" ◆ p{p['n']} ", "GcatSha"), (p.get("title") or "", "GcatName"), row={"plan": p["n"]})
        d.add((f"   {st.upper()}", stl), (f" · by {p.get('by')} · {when(p.get('created'))} · on {p.get('branch')}",
                                         "GcatDim"))
        if p.get("why"):
            d.add(("   why: ", "GcatLabel"), (clip(p["why"], 300), None))
        hint = {"proposed": "review: a run all · s one step · e edit · d drop a step · x drop the plan",
                "running": "running … <C-c> / x stops after this step",
                "paused": "c continue · s next step · k skip · x abort · U undo all it did",
                "failed": "s retry the step · k skip it · d drop it · x end · U undo all it did",
                "done": "U undoes all it did", "aborted": "U undoes what it did" if p.get("first_op") else ""}.get(st, "")
        if hint:
            d.add(("   " + hint, "GcatDim"))
        if p.get("paused") and st == "paused":
            pz = p["paused"]
            d.add(("   ⚔ ", "GcatConflict"), (f"{pz.get('op')} stopped" + (f" {pz.get('step')}/{pz.get('total')}"
                                                                          if pz.get("total") else "")
                                             + (": conflicts in " + ", ".join(pz["files"][:6]) if pz.get("files")
                                                else ""), "GcatConflict"))
        d.add("")
        d.sec(f"STEPS {len(p['steps'])}")
        icon = {"done": "✔", "running": "▶", "paused": "⏸", "failed": "✘", "skipped": "↷", "waiting": "✋",
                "pending": "○"}
        sh = {"done": "GcatOk", "running": "GcatMove", "paused": "GcatWarn", "failed": "GcatErr", "skipped": "GcatDim",
              "waiting": "GcatAsk"}
        for i, s in enumerate(p["steps"], 1):
            risk = s.get("risk") or "write"
            edge = {"read": "Old", "write": "Run", "danger": "Bad", "manual": "Ask"}.get(risk, "Run")
            status = s.get("status") or "pending"
            d.add((f" {icon.get(status, '○')} ", sh.get(status, "GcatDim")), (f"{i:>2}  ", "GcatDim"),
                  (s["cmd"], "GcatStepCmd" if status == "pending" else sh.get(status)),
                  row={"step": i, "plan": p["n"], "chips": [[risk.upper(), (f"#{s['op']}" if s.get("op") else status),
                                                             edge]]})
            if s.get("why"):
                d.add(("        " + clip(s["why"], 160), "GcatDim"), row={"step": i, "plan": p["n"]})
            if s.get("note"):
                warn = "conflict" in s["note"] or "NOT" in s["note"] or "does not" in s["note"]
                d.add(("        " + ("⚠ " if warn else "✔ ") + s["note"], "GcatWarn" if warn else "GcatOk"),
                      row={"step": i, "plan": p["n"]})
            if s.get("out") and status in ("failed", "paused"):
                for ln in str(s["out"]).split("\n")[:6]:
                    d.add(("        │ " + ln, "GcatErr" if status == "failed" else "GcatDim"))
        d.add("")
        if p.get("first_op"):
            d.add(("   undo point: before op ", "GcatDim"), (f"#{p['first_op']}", "GcatSha"),
                  (" — U puts back everything this plan did", "GcatDim"))
        else:
            d.add(("   nothing has run yet: each step is snapshotted when it runs (undoable as a whole)", "GcatDim"))
        if p.get("outcome"):
            d.add(("   outcome: ", "GcatLabel"), (p["outcome"], None))
        others = [x for x in w.plans.recent(6) if x["n"] != p["n"]]
        if others:
            d.add("")
            d.sec("OTHER PLANS")
            for x in others:
                d.add((f" p{x['n']} ", "GcatSha"), (f"{x['status']:<9}", "GcatDim"), (clip(x.get("title"), 60), None),
                      row={"plan": x["n"]})
        return d.msg("plan", n=p["n"], status=st, title=p.get("title"),
                     steps=[{"cmd": x.get("cmd", ""), "why": x.get("why") or "", "status": x.get("status") or "pending"}
                            for x in p.get("steps") or []])

    # ----- GITHUB
    def github_msg(self) -> Dict:
        d = Doc()
        w = self.w
        gd = self.gh.data or {}
        if not w:
            d.add((" no repository", "GcatDim"))
            return d.msg("github", ok=False)
        if not gd:
            d.add((" ⚇ looking at GitHub …" if self.gh.exe else " ⚇ gh is not installed (brew install gh)", "GcatDim"))
            return d.msg("github", ok=False)
        repo = gd.get("repo") or {}
        head = gd.get("slug") or w.name
        d.add((" ⚇ ", "GcatDim"), (repo.get("nameWithOwner") or head, "GcatName"),
              (f"  {str(repo.get('visibility') or '').lower()}", "GcatDim"),
              (f"  @{gd.get('login')} ({self.gh.source})" if gd.get("login") else "", "GcatPR"),
              row={"url": repo.get("url")} if repo.get("url") else None)
        if gd.get("error"):
            d.add(("   ✘ " + gd["error"], "GcatErr"))
            if not gd.get("slug"):
                d.add(("   a GitHub remote: !remote add origin git@github.com:<owner>/<repo>.git", "GcatDim"))
            if "token" in gd["error"] or "credential" in gd["error"]:
                d.add(("   T sets a token (kept in github.yaml, mode 600) · or ! gh auth login in a terminal", "GcatDim"))
            return d.msg("github", ok=False)
        d.add("")
        d.sec("THIS BRANCH", w.branch)
        pr = gd.get("pr") if gd.get("branch") == w.branch else None
        if pr:
            ck = checks_summary(pr.get("statusCheckRollup"))
            d.add((f" #{pr['number']} ", "GcatPR"), (clip(pr.get("title"), 60), "GcatName"),
                  row={"pr": pr["number"], "url": pr.get("url"),
                       "chips": [[pr.get("state", "?"), f"✔{ck['ok']} ✘{ck['bad']} ⧗{ck['wait']}",
                                  "Up" if pr.get("state") == "MERGED" else "Bad" if ck["bad"] else "Run"]]})
            d.add((f"   → {pr.get('baseRefName')} · review {pr.get('reviewDecision') or 'none'} · "
                   f"{str(pr.get('mergeable') or '').lower()} · +{pr.get('additions')} −{pr.get('deletions')}",
                   "GcatDim"), row={"pr": pr["number"]})
        elif w.branch and not w.branch.startswith("@"):
            d.add((f"  no pull request for {w.branch} — p opens one", "GcatDim"))
        prs = gd.get("prs") or []
        d.add("")
        d.sec(f"PULL REQUESTS {len(prs)}", gd.get("prs_error", ""))
        for p in prs:
            ck = checks_summary(p.get("statusCheckRollup"))
            mine = p.get("headRefName") == w.branch
            d.add((f" #{p['number']:<5}", "GcatPR"), (clip(p.get("title"), 44), "GcatCurBranch" if mine else None),
                  (f"  {p.get('headRefName')}", "GcatBranch"), (f"  @{(p.get('author') or {}).get('login')}", "GcatDim"),
                  row={"pr": p["number"], "url": p.get("url"), "branch": p.get("headRefName"),
                       "chips": [["DRAFT" if p.get("isDraft") else (p.get("reviewDecision") or "OPEN")[:9],
                                  f"✔{ck['ok']} ✘{ck['bad']}" + (f" ⧗{ck['wait']}" if ck["wait"] else ""),
                                  "Bad" if ck["bad"] else "Up" if p.get("reviewDecision") == "APPROVED" else "Run"]]})
        issues = gd.get("issues") or []
        if issues or gd.get("issues_error"):
            d.add("")
            d.sec(f"ISSUES {len(issues)}", gd.get("issues_error", ""))
            for i in issues:
                labels = ", ".join(x.get("name") for x in (i.get("labels") or [])[:2])
                d.add((f" #{i['number']:<5}", "GcatPR"), (clip(i.get("title"), 50), None),
                      (f"  {labels}" if labels else "", "GcatTagRef"), (f"  {gg.ago_iso(i.get('updatedAt'))}", "GcatDim"),
                      row={"issue": i["number"], "url": i.get("url")})
        runs = gd.get("runs") or []
        if runs or gd.get("runs_error"):
            d.add("")
            d.sec("ACTIONS", gd.get("runs_error", ""))
            for r in runs:
                concl = r.get("conclusion") or r.get("status")
                ok = concl == "success"
                bad = concl in ("failure", "cancelled", "timed_out", "startup_failure")
                d.add(("  ✔ " if ok else "  ✘ " if bad else "  ⧗ ", "GcatOk" if ok else "GcatErr" if bad else "GcatWarn"),
                      (clip(r.get("workflowName"), 18) + " ", "GcatName"), (clip(r.get("displayTitle"), 36), None),
                      (f"  {r.get('headBranch')}", "GcatBranch"), (f"  {gg.ago_iso(r.get('createdAt'))}", "GcatDim"),
                      row={"run": r.get("databaseId"), "url": r.get("url"), "bad": bad})
        d.add("")
        d.add((f"  looked {gg.ago(gd.get('ts'))} ago · r again", "GcatDim"))
        return d.msg("github", ok=True)

    def gh_refresh(self, force: bool = False):
        w = self.w
        if not w or (self.gh.refreshing and not force):
            return
        self.gh.refreshing = True
        try:
            self.gh.refresh(w.branch)
            if self.gh.login and time.time() - self.gh_t > 600:
                self.gh_merged = self.gh.merged_heads()
            self.gh_t = time.time()
            pr = (self.gh.data or {}).get("pr")
            if pr and w and pr.get("headRefName") == w.branch:
                card = self.mem.card(w.key, w.branch)
                if card.get("pr") != pr.get("number"):
                    self.mem.update_card(w.key, w.branch, lambda c: c.update(pr=pr.get("number"),
                                                                            purpose=f"PR #{pr.get('number')}: "
                                                                                    f"{clip(pr.get('title'), 120)}"))
                    gid = f"{self.mem.rg(w.key)}:pr:{pr['number']}"
                    self.mem.graph.node("pr", gid, n=pr["number"], title=pr.get("title"), state=pr.get("state"),
                                        head=pr.get("headRefName"), base=pr.get("baseRefName"))
                    self.mem.graph.edge(self.mem.bg(w.key, w.branch), "PR", gid)
        except Exception as e:  # noqa: BLE001
            self.gh.data = {"error": f"{type(e).__name__}: {line1(e, 200)}", "slug": w.repo.github()}
        finally:
            self.gh.refreshing = False
            self.dirty("github", "status", "branches")

    def gh_dirty(self):
        threading.Thread(target=self.gh_refresh, args=(True,), daemon=True).start()

    # ----- hooks the agent calls
    def locate(self, q: str, ctx=None, summary: bool = False) -> str:
        w = self.w
        kind, val = w.repo.resolve(q)
        if kind == "branch":
            self.map_push({"kind": "map", "q": val})
            m = w.repo.map(val)
            return (f"branch {val}: vs {m.get('main')} ↑{m.get('ahead')} ↓{m.get('behind')}"
                    + (f", fork {gg.short(m['fork'])}" if m.get("fork") else "")
                    + (f", conflicts if main comes in: {m['predict']}" if m.get("predict") else "")
                    + "\n" + "\n".join(f"{c['h']} {c['subject']}" for c in (m.get("mine") or [])[:10]))
        if kind == "commit":
            self.map_push({"kind": "commit", "q": val})
            c = w.repo.locate_commit(val)
            return (f"commit {c['h']} \"{c['subject']}\" by {c['author']} {gg.utc_day(c['ts'])}: "
                    + (f"IN {c['main']} ({c.get('name_rev')})" if c["in_main"] else f"NOT in {c['main']}")
                    + f"; branches: {', '.join(c['branches'][:8]) or 'none'}; in HEAD: {c['head_has']}"
                    + (f"; first tag {c['first_tag']}" if c.get("first_tag") else "")
                    + f"; files: {', '.join(f[-1] for f in c['files'][:12])}")
        if kind == "file":
            self.map_push({"kind": "file", "q": val})
            f = w.repo.locate_file(val)
            return (f"file {f['path']}: work tree {f['worktree']}; in HEAD {f['in_head']}; in main {f['in_main']}; "
                    f"since the fork: here {f.get('on_branch') or '-'}, on main {f.get('on_main') or '-'}; history: "
                    + "; ".join(f"{c['h']} {c['subject']}" for c in (f.get("history") or [])[:6])
                    + ("; deleted in " + ", ".join(c["h"] for c in f["deleted"]) if f.get("deleted") else ""))
        self.map_push({"kind": "search", "q": q})
        s = w.repo.search(q)
        return (f"search {q}: branches {s['branches'][:10]}; files {s['files'][:12]}; deleted {s['deleted'][:6]}; "
                "commits: " + "; ".join(f"{c['h']} {c['subject']}" for c in s["commits"][:10]))

    def map_push(self, top: Dict):
        if self.map_stack and self.map_stack[-1] == top:
            self.dirty("map")
            return
        self.map_stack.append(top)
        if len(self.map_stack) > 30:
            self.map_stack = self.map_stack[:1] + self.map_stack[-29:]
        self.dirty("map")
        emit({"t": "focus", "pane": "map"})

    def show_conflicts(self):
        self.map_push({"kind": "conflicts"})

    def plan_shown(self, n: int):
        self.plan_n = n
        self.dirty("plan")
        emit({"t": "focus", "pane": "plan", "show": True})

    # ================================================================ threads
    def ticker(self):
        while self.running:
            self.dirty_ev.wait(0.3)
            self.dirty_ev.clear()
            try:
                if not self.llm.up and not self.agent.busy and time.time() - self.probe_t > 15:
                    self.probe_t = time.time()
                    self.llm.ready()
                self.render()
                self.emit_state()
            except Exception as e:  # noqa: BLE001
                logw(f"gcat: render error: {type(e).__name__}: {e}", "ErrorMsg")
                time.sleep(1)

    def watcher(self):
        while self.running:
            time.sleep(float(self.args.watch))
            w = self.w
            if not w:
                continue
            try:
                if w.ops.tick():
                    self.status_cache = None
                    self.dirty("status", "branches", "map", "plan")
                elif time.time() - self.last_poll > (float(self.args.poll) if self.visible else 30.0):
                    self.last_poll = time.time()
                    self.dirty("status")
                if self.visible and time.time() - self.gh_t > float(self.args.gh_every) and not self.gh.refreshing:
                    threading.Thread(target=self.gh_refresh, daemon=True).start()
            except Exception as e:  # noqa: BLE001
                logw(f"gcat: watcher: {type(e).__name__}: {e}", "ErrorMsg")

    def shell(self):
        while self.running:
            try:
                text, c = self.inputs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.on_input(text, c)
            except gg.GitError as e:
                self.say(f"✘ {e}", "GcatErr")
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {e}", "GcatErr")
                if self.args.debug:
                    import traceback
                    self.say(traceback.format_exc(), "GcatDim")
            self.dirty()

    # ================================================================ input
    def on_input(self, text: str, c=None):
        t = text.strip()
        if not t:
            return
        a = self.agent
        if a.pending and not a.pending["event"].is_set() and not t.startswith(("===", "!")):
            self.say(f"› {t}", "GcatUser")
            a.answer(t)
            return
        if self.awaiting:
            what, self.awaiting = self.awaiting, None
            if what == "token":
                return self.set_token(t)
        if a.plan_wait and t.lower() in ("y", "yes", "a", "all", "go", "ok", "s", "step", "n", "no", "x"):
            n = a.plan_wait
            act = {"s": "step", "step": "step", "n": "reject", "no": "reject", "x": "reject"}.get(t.lower(), "all")
            self.say(f"› {t}", "GcatUser")
            a.plan_act(n, act)
            return
        if t.startswith("==="):
            return self.command(t)
        if not self.w:
            return self.say("no repository: ===repo <path>", "GcatWarn", c=TRANSIENT)
        if t.startswith("!"):
            return self.direct(t[1:].strip())
        ctx = self.ctx()
        self.say(f"› {t}", "GcatUser", c=ctx)
        if a.busy:
            a.steer.append(t)
            self.say("  (read at the next turn)", "GcatDim", c=ctx)
            return
        a.submit(ctx, t)

    def direct(self, cmd: str):
        w = self.w
        args = gg.split_cmd(cmd)
        if not args:
            return
        if args[0] == "git":
            args = args[1:]
        is_gh = args[0] == "gh"
        self.say(f"› !{' '.join(gg_quote(x) for x in args)}", "GcatUser")

        def run():
            try:
                if is_gh:
                    info = self.gh.classify(args[1:])
                    if info["level"] == "read":
                        res, op = self.gh.run(args[1:]), None
                    else:
                        res, op = w.ops.run(args, by="you", gh=self.gh)
                    self.gh_dirty()
                else:
                    res, op = w.ops.run(args, by="you")
                text = mask(res.text())
                if text:
                    lines = text.split("\n")
                    self.say("\n".join(lines[:400]) + (f"\n… {len(lines) - 400} more lines" if len(lines) > 400 else ""),
                             None if res.rc == 0 else "GcatErr")
                if op:
                    self.say(f"  {'✔' if res.rc == 0 else '✘'} op #{op['k']}" + (" · U undoes it" if op.get("changed")
                                                                                 else " · nothing changed"),
                             "GcatOk" if res.rc == 0 else "GcatErr")
                elif res.rc != 0:
                    self.say(f"  ✘ exit {res.rc}", "GcatErr")
            except gg.GitError as e:
                self.say(f"✘ {e}", "GcatErr")
            self.dirty("status", "branches", "map")
        threading.Thread(target=run, daemon=True).start()

    def command(self, t: str):
        head, _, rest = t.partition(" ")
        rest = rest.strip()
        w, a = self.w, self.agent
        if head in NET_CMDS:
            return self.net_command(t)
        if head == "===h":
            return self.say(HELP, "GcatDim", c=TRANSIENT)
        if head == "===repo":
            if not rest:
                return self.say(f"repository: {w.repo.root if w else 'none'} · key {w.key if w else '-'}", "GcatDim",
                                c=TRANSIENT)
            if self.open_repo(os.path.expanduser(rest)):
                self.banner()
            return
        if head == "===x":
            a.stop()
            a.stop_plan()
            return self.say("✖ stops after this turn / step", "GcatWarn")
        if head == "===y":
            a.auto_yes = not a.auto_yes
            return self.say(f"auto-approve changes: {'ON (danger still asks)' if a.auto_yes else 'off'}", "GcatWarn")
        if head == "===T":
            self.llm.think = not self.llm.think
            return self.say(f"thinking {'on' if self.llm.think else 'off'}", "GcatDim")
        if head == "===m":
            return self.say("graph: " + self.mem.graph.sync(), "GcatDim")
        if head == "===gh":
            return self.gh_command(rest)
        if not w:
            return self.say("no repository: ===repo <path>", "GcatWarn", c=TRANSIENT)
        ctx = self.ctx()
        if head == "===u":
            def run():
                try:
                    m = re.match(r"^p(\d+)$", rest)
                    if m:
                        return a.plan_act(int(m.group(1)), "undo")
                    k = int(rest.lstrip("#")) if rest.lstrip("#").isdigit() else None
                    op = w.ops.undo(k)
                    if op.get("cancelled"):
                        return self.say("undo cancelled", "GcatDim")
                    self.say(f"⟲ #{op['k']} undid {', '.join('#' + str(x) for x in op.get('undid') or [])} "
                             f"({op.get('mode')}): {op.get('out')} · ===redo takes it back", "GcatOk")
                except gg.GitError as e:
                    self.say(f"✘ {e}", "GcatErr")
            threading.Thread(target=run, daemon=True).start()
            return
        if head in ("===redo", "===U"):
            def run():
                try:
                    op = w.ops.redo()
                    self.say(f"⟳ #{op['k']}: {op.get('out')}", "GcatOk")
                except gg.GitError as e:
                    self.say(f"✘ {e}", "GcatErr")
            threading.Thread(target=run, daemon=True).start()
            return
        if head == "===ops":
            n = int(rest) if rest.isdigit() else 15
            und = w.ops.undone()
            lines = [f"#{o['k']:<4} {when(o.get('ts'))} {o.get('by'):<8} {'⟲ ' if o['k'] in und else ''}"
                     f"{clip(o.get('cmd'), 90)} · {o.get('branch')}" + ("" if o.get("ok") else " ✘")
                     for o in w.ops.ops[-n:]]
            return self.say("op log (===op k: one op · ===u k: back to before it)\n" + "\n".join(lines) if lines else
                            "the op log is empty", "GcatDim")
        if head == "===op":
            if rest.lstrip("#").isdigit():
                return self.map_push({"kind": "op", "q": int(rest.lstrip("#"))})
            return
        if head in ("===l", "===find", "===s"):
            if rest:
                return self.say("⌕ " + clip(self.locate(rest), 400).split("\n")[0], "GcatDim")
            self.map_stack = [{"kind": "map", "q": "HEAD"}]
            return self.dirty("map")
        if head == "===t":
            rows = self.mem.trail(w.key, 20)
            return self.say("trail (latest last):\n" + "\n".join(
                f"  {when(r.get('ts'))}  {r.get('from')} → {r.get('to')}  ({r.get('how')}"
                + (f", op #{r['op']}" if r.get("op") else "") + ")" for r in rows) if rows else "no branch switch yet",
                "GcatDim")
        if head == "===b":
            self.bfilter = rest
            return self.dirty("branches")
        if head == "===sw":
            return self.switch(rest, "stash")
        if head == "===nb":
            parts = rest.split()
            if not parts:
                return self.say("===nb <name> [from]", "GcatWarn")
            return self.direct("switch -c " + " ".join(parts[:2]))
        if head == "===del":
            if rest:
                a.plan_for("delete", ctx, branch=rest.split()[0], remote="--remote" in rest)
            return
        if head == "===rb":
            return a.plan_for("rebase", ctx, onto=rest or w.repo.main_ref())
        if head == "===mg":
            return a.plan_for("merge", ctx, src=rest or w.repo.main_ref())
        if head == "===pull":
            return a.plan_for("pull", ctx)
        if head == "===push":
            return a.plan_for("push", ctx)
        if head == "===sq":
            return a.plan_for("squash", ctx, msg=rest or None)
        if head == "===clean":
            return a.plan_for("cleanup", ctx)
        if head == "===main":
            return a.plan_for("sync_main", ctx)
        plan_cmds = {"===pa": "all", "===ps": "step", "===pc": "continue", "===pk": "skip", "===px": "abort",
                     "===pu": "undo", "===pn": "reject"}
        if head in plan_cmds:
            ip = w.repo.in_progress()
            p = w.plans.active()
            if head == "===pc" and not p and ip.get("op"):     # a rebase / merge started outside a plan
                return self.direct(f"{ip['op']} --continue")
            if head == "===px" and not p and ip.get("op"):
                return self.direct(f"{ip['op']} --abort")
            n = int(rest.lstrip("p")) if rest.lstrip("p").isdigit() else None
            return a.plan_act(n, plan_cmds[head])
        if head == "===p":
            n = int(rest.lstrip("p")) if rest.lstrip("p").isdigit() else None
            self.plan_shown(n or (w.plans.active() or {}).get("n") or w.plans.n)
            return
        if head == "===cm":
            return threading.Thread(target=self.draft_commit, daemon=True).start()
        if head == "===k":
            return threading.Thread(target=self.learn, args=(w, True), daemon=True).start()
        if head == "===know":
            facts = self.mem.knowledge(w.key)
            lines = [f"  [{f.get('kind')}] {f.get('text')}" for _, f in sorted(facts.items(), key=lambda kv: (
                kv[1].get("kind") != "auto", kv[0]))]
            return self.say(f"what gcat knows about {w.name} (learned {when(self.mem.learned_at(w.key))}):\n"
                            + "\n".join(lines), "GcatDim")
        if head == "===note":
            if rest:
                self.mem.note(w.key, rest, "note", None, ctx)
                self.mem.update_card(w.key, ctx, lambda c: c.setdefault("notes", []).append(clip(rest, 300)))
                return self.say(f"✎ noted on {ctx}", "GcatMove")
            return
        if head == "===rc":
            rows = self.mem.recall(rest or ctx, w.key, ctx, 8)
            return self.say("recall:\n" + "\n".join(
                f"  [{r['kind']}{'' if r['here'] else ' · ' + str(r['name'])}{' · ' + str(r['branch']) if r.get('branch') else ''}]"
                f" {clip(r['text'], 200)}" for r in rows) if rows else "nothing recalled", "GcatDim")
        if head == "===bk":
            if rest == "now":
                def run():
                    try:
                        w.ops.ensure_backup(force=True)
                    except Exception as e:  # noqa: BLE001
                        self.say(f"✘ backup: {e}", "GcatErr")
                return threading.Thread(target=run, daemon=True).start()
            rows = w.ops.backups[-12:]
            return self.say(f"backups of .git ({w.ops.bdir}):\n" + "\n".join(
                f"  {b.get('day')}  {b.get('path')}  {human(b.get('bytes'))}" + (" (removed)" if b.get("removed") else
                                                                                  "") for b in rows)
                if rows else f"no backup yet ({w.ops.bdir}): the first change of the day makes one · ===bk now",
                "GcatDim")
        self.say(f"unknown command {head} (===h)", "GcatWarn", c=TRANSIENT)

    def switch(self, branch: str, how: str = "stash"):
        w = self.w
        branch = branch.strip()
        if not branch:
            return self.say("===sw <branch>", "GcatWarn")
        if branch == w.repo.head().get("branch"):
            return self.say(f"already on {branch}", "GcatDim")
        if w.repo.dirty() and how in ("stash", "plan"):
            return self.agent.plan_for("switch", self.ctx(), target=branch, how="stash")
        return self.direct(f"switch {branch}" if not branch.startswith("origin/") else
                           f"switch --track {branch}")

    def gh_command(self, rest: str):
        if not rest:
            self.say("⚇ GitHub: looking again …", "GcatDim", c=TRANSIENT)
            return self.gh_dirty()
        if rest.startswith("token"):
            val = rest[5:].strip()
            if val in ("forget", "-"):
                return self.set_token("")
            if val:
                return self.set_token(val)
            self.awaiting = "token"
            emit({"t": "secret", "prompt": "GitHub token (kept in github.yaml, mode 600; empty: no change): "})
            return
        return self.direct("gh " + rest)

    def set_token(self, token: str):
        def run():
            who = self.gh.set_token(token)
            if self.w:
                self.w.repo.token_env = self.gh.git_env()
            self.say(f"⚇ GitHub: {who}" if self.gh.login else f"⚇ GitHub: ✘ {who}",
                     "GcatOk" if self.gh.login else "GcatErr", c=TRANSIENT)
            self.gh_refresh(True)
        threading.Thread(target=run, daemon=True).start()

    def draft_commit(self):
        w = self.w
        diff = w.repo.run(["diff", "--cached", "--stat"], net=False).out
        body = w.repo.run(["diff", "--cached", "--no-ext-diff", "-U2"], net=False).out
        if not body.strip():
            return self.say("nothing staged to describe (s stages a file)", "GcatWarn")
        if not self.llm.ready():
            emit({"t": "commit_draft", "text": ""})
            return self.say("no LLM: the COMMIT editor opens empty", "GcatWarn")
        style = (self.mem.knowledge(w.key).get("commit_style") or {}).get("text") or ""
        recent = "\n".join(c["subject"] for c in w.repo.commits(["HEAD"], 8))
        prompt = (f"Write the commit message for the staged change below. First line ≤ 72 chars, imperative; then a "
                  f"blank line and at most 4 short lines if needed. Follow the repository's style. {style}\n"
                  f"Recent subjects:\n{recent}\n\nBranch: {w.branch}\n\n{diff}\n{clip(body, 7000)}\n\n"
                  "Reply with the message only.")
        self.say("✍ drafting a commit message …", "GcatDim")
        try:
            raw = self.raw_chat([{"role": "user", "content": prompt}], think=False, max_tokens=300, temperature=0.2)
        except Exception as e:  # noqa: BLE001
            raw = ""
            self.say(f"✘ {e}", "GcatErr")
        raw = re.sub(r"^```\w*\n|\n```$", "", (raw or "").strip()).strip().strip('"')
        emit({"t": "commit_draft", "text": raw})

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
            self.say(self.iface.net.who() if self.iface.connected else "not connected", "GcatDim", c=TRANSIENT)
        else:
            s = self.iface.summary()
            self.say(f"🌐 {'joined' if s['joined'] else 'not joined'} · {s['network'] or 'network'} {s['hub']} as "
                     f"@{s['name']} [{s['state']}]", "GcatDim", c=TRANSIENT)

    # ----- ops from the panes
    def on_op(self, msg: dict):
        op = msg.get("op")
        w, a = self.w, self.agent
        if op == "visible":
            self.visible = bool(msg.get("on"))
            if self.visible:
                self.dirty("status", "branches", "map")
            return
        if op == "refresh":
            self.status_cache = None
            self.sent.clear()
            self.dirty("status", "branches", "map", "plan", "github")
            return
        if op == "repo":
            p = str(msg.get("path") or "")
            if p and (not w or not os.path.realpath(p).startswith(w.repo.root + os.sep) and os.path.realpath(p) !=
                      w.repo.root):
                if self.open_repo(p):
                    self.banner()
            return
        if op == "gh_token":
            self.awaiting = None
            tok = str(msg.get("token") or "").strip()
            if msg.get("forget"):
                return self.set_token("")
            if not tok:
                return self.say("⚇ GitHub: the credential is unchanged", "GcatDim", c=TRANSIENT)
            return self.set_token(tok)
        if not w:
            return
        if op == "touch":
            self.dirty("status")
            return
        if op == "view":
            c = msg.get("c")
            self.view = str(c) if c else None
            return self.dirty()
        if op == "hist":
            return self.hist(str(msg.get("c") or self.ctx()))
        path = str(msg.get("path") or "")
        if op in ("stage", "unstage", "discard"):
            return self.stage_op(op, path, msg)
        if op == "diff":
            if msg.get("rev"):
                return self.map_push({"kind": "diff", "q": path or None, "rev": msg["rev"]})
            if msg.get("kind") == "conflicts":
                return self.map_push({"kind": "conflicts"})
            return self.map_push({"kind": "diff", "q": path or None, "staged": msg.get("kind") == "staged"})
        if op == "locate":
            q = str(msg.get("q") or "").strip()
            if q:
                threading.Thread(target=lambda: self.safe(self.locate, q), daemon=True).start()
            return
        if op == "map_back":
            if len(self.map_stack) > 1:
                self.map_stack.pop()
            else:
                self.map_stack = [{"kind": "map", "q": "HEAD"}]
            return self.dirty("map")
        if op == "map_home":
            self.map_stack = [{"kind": "map", "q": "HEAD"}]
            return self.dirty("map")
        if op == "op_show":
            return self.map_push({"kind": "op", "q": int(msg.get("k") or 0)})
        if op == "pr_show":
            return self.map_push({"kind": "pr", "q": int(msg.get("n") or 0)})
        if op == "conflicts":
            return self.show_conflicts()
        if op == "commit":
            m = str(msg.get("message") or "").strip()
            if not m and not msg.get("amend"):
                return self.say("an empty message: not committed", "GcatWarn")
            args = ["commit"] + (["--amend"] if msg.get("amend") else []) + (["-m", m] if m else ["--no-edit"])
            if not w.repo.run(["diff", "--cached", "--quiet"], net=False).rc and not msg.get("amend"):
                return self.say("nothing staged (s stages a file, S stages everything)", "GcatWarn")
            return self.direct(" ".join(gg_quote(x) for x in args))
        if op == "stash":
            act = msg.get("act") or "push"
            ref = msg.get("ref") or ""
            if act == "push":
                return self.direct(f"stash push -u -m {gg_quote('gcat: ' + (msg.get('message') or 'stashed on ' + w.branch))}")
            return self.direct(f"stash {act} {ref}".strip())
        if op == "undo":
            return self.command(f"===u {msg.get('k') or ''}".strip())
        if op == "redo":
            return self.command("===redo")
        if op == "resolve":
            how = str(msg.get("how") or "")
            threading.Thread(target=lambda: self.safe(a.resolve, self.ctx(), path, how, "you"), daemon=True).start()
            return
        if op == "edit":
            full = os.path.join(w.repo.root, path)
            emit({"t": "open", "path": full, "line": int(msg.get("line") or 1)})
            return
        if op == "switch":
            b = str(msg.get("branch") or "")
            how = str(msg.get("how") or "stash")
            if msg.get("remote") and "/" in b:
                local = b.split("/", 1)[1]
                if w.repo.exists(f"refs/heads/{local}"):
                    return self.switch(local, how)
                return self.direct(f"switch --track {b}") if not w.repo.dirty() else \
                    a.plan_for("switch", self.ctx(), target=f"--track {b}", how=how)
            return self.switch(b, how) if how != "carry" else self.direct(f"switch {b}")
        if op == "branch_new":
            name, frm = str(msg.get("name") or "").strip(), str(msg.get("from") or "").strip()
            if name:
                return self.direct(f"switch -c {name} {frm}".strip())
            return
        if op == "branch_delete":
            return a.plan_for("delete", self.ctx(), branch=str(msg.get("branch")), remote=bool(msg.get("remote")))
        if op == "merge":
            return a.plan_for("merge", self.ctx(), src=str(msg.get("src")))
        if op == "rebase":
            return a.plan_for("rebase", self.ctx(), onto=str(msg.get("onto")))
        if op == "plan_for":
            kw = {k: v for k, v in msg.items() if k not in ("t", "op", "kind")}
            return a.plan_for(str(msg.get("kind")), self.ctx(), **kw)
        if op == "fold":
            fid = str(msg.get("id") or "")
            self.folds ^= {fid}
            return self.dirty("branches")
        if op == "filter":
            self.bfilter = str(msg.get("text") or "")
            return self.dirty("branches")
        if op == "plan":
            act = str(msg.get("act") or "")
            n = msg.get("n")
            n = int(n) if isinstance(n, (int, float)) or str(n or "").isdigit() else None
            if act == "show":
                return self.plan_shown(n)
            if act == "stop":
                return a.stop_plan()
            return a.plan_act(n, act, {"steps": msg.get("steps") or [], "step": msg.get("step")})
        if op == "gh":
            return self.gh_op(msg)
        if op == "draft_commit":
            return threading.Thread(target=self.draft_commit, daemon=True).start()

    def safe(self, fn, *args):
        try:
            fn(*args)
        except gg.GitError as e:
            self.say(f"✘ {e}", "GcatErr")
        except Exception as e:  # noqa: BLE001
            self.say(f"✘ {type(e).__name__}: {e}", "GcatErr")

    def stage_op(self, op: str, path: str, msg: Dict):
        w = self.w
        allp = msg.get("all") or not path
        if op == "stage":
            if msg.get("kind") == "conflicts":
                return self.on_op({"op": "resolve", "path": path, "how": "mark"})
            return self.direct("add -A" if allp else f"add -- {gg_quote(path)}")
        if op == "unstage":
            if not w.repo.exists("HEAD"):
                return self.direct("rm --cached -r -q -- ." if allp else f"rm --cached -q -- {gg_quote(path)}")
            return self.direct("restore --staged -- ." if allp else f"restore --staged -- {gg_quote(path)}")
        if op == "discard":
            if msg.get("kind") == "untracked":
                def fn():
                    full = os.path.join(w.repo.root, path)
                    if os.path.isdir(full):
                        import shutil
                        shutil.rmtree(full)
                    else:
                        os.unlink(full)
                    return f"{path} deleted (it is in the snapshot: U brings it back)"
                o = w.ops.change(f"discard {path}", "you", fn)
                return self.say(f"  {'✔' if o.get('ok') else '✘'} {o.get('out')} · op #{o['k']}",
                                "GcatOk" if o.get("ok") else "GcatErr")
            return self.direct(f"restore --worktree -- {gg_quote(path)}" if path else "restore --worktree -- .")

    def gh_op(self, msg: Dict):
        act = msg.get("act")
        n = msg.get("n")
        if act == "refresh":
            return self.gh_dirty()
        if act == "checkout" and n:
            return self.direct(f"gh pr checkout {int(n)}")
        if act == "merge" and n:
            return self.agent.plan_for("pr_merge", self.ctx(), pr=int(n), method=msg.get("method") or "squash")
        if act == "rerun" and msg.get("run"):
            return self.direct(f"gh run rerun {int(msg['run'])} --failed")
        if act == "create":
            title, body = str(msg.get("title") or ""), str(msg.get("body") or "")
            args = ["gh", "pr", "create", "--title", title or self.w.branch, "--body", body or ""]
            if msg.get("draft"):
                args.append("--draft")
            if msg.get("base"):
                args += ["--base", str(msg["base"])]
            up = self.w.repo.run(["rev-parse", "--abbrev-ref", "@{upstream}"], net=False)
            if up.rc != 0:
                self.say(f"{self.w.branch} is not pushed yet: P pushes it first (gh would ask where)", "GcatWarn")
                return self.agent.plan_for("push", self.ctx())
            return self.direct(" ".join(gg_quote(x) for x in args))

    # ----- reading Neovim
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
                except gg.GitError as e:
                    self.say(f"✘ {e}", "GcatErr")
                except Exception as e:  # noqa: BLE001
                    self.say(f"✘ {msg.get('op')}: {type(e).__name__}: {e}", "GcatErr")
                    if self.args.debug:
                        import traceback
                        logw(traceback.format_exc(), "ErrorMsg")
                self.dirty()
            elif t == "cancel":
                self.awaiting = None
                if self.agent.busy or self.agent.pending:
                    self.agent.stop()
                    self.say("✖ stops after this turn", "GcatWarn")
                if self.agent.pbusy:
                    self.agent.stop_plan()
            elif t == "net":
                if msg.get("op") == "join":
                    self.iface.join(msg.get("name"), msg.get("purpose"), msg.get("hub"), msg.get("network"))
                elif msg.get("op") == "leave":
                    self.iface.leave()
            elif t == "quit":
                break
        self.stop()

    def stop(self):
        self.agent.shutdown(wait=10)
        self.running = False
        try:
            self.iface.net.close()
        except Exception:  # noqa: BLE001
            pass
        emit({"t": "exit"})

    def banner(self):
        mem, llm, args = self.mem, self.llm, self.args
        w = self.w
        s = lambda x, hl=None: self.say(x, hl, c=TRANSIENT)  # noqa: E731
        s("==========================================", "GcatTitle")
        s(f" gcat {core.VERSION} — git: status · branches · plans · conflicts · undo · GitHub", "GcatTitle")
        s(f" llm    {llm.label() if llm.ready() else f'none at {args.host}:{llm.port} (yet)'}"
          f"{' · thinking' if llm.think else ''}")
        s(f" memory {mem.home} · space {mem.space} · graph "
          f"{mem.graph.sync() if mem.graph.mg else 'journal only (--no-memgraph)'}")
        if w:
            s(f" repo   {w.name} · {w.repo.root} · main {w.repo.main_branch()} · on {w.branch}")
            bks = w.ops.backup_paths()
            s(f" safety every change snapshotted (U undoes) · .git copied daily before the first change → "
              f"{w.ops.bdir}" + (f" (latest {os.path.basename(bks[0])})" if bks else ""))
            nops = len(w.ops.ops)
            if nops:
                s(f" ops    {nops} in the log · last: #{w.ops.ops[-1]['k']} {clip(w.ops.ops[-1].get('cmd'), 80)}")
            p = w.plans.active()
            if p:
                s(f" plan   p{p['n']} {p['status']}: {clip(p.get('title'), 80)} (PLAN pane)", "GcatWarn")
        else:
            s(" repo   none: start Neovim in a git work tree, or ===repo <path>", "GcatWarn")
        who = self.gh.check() if self.gh.exe else "gh (the GitHub CLI) is not installed"
        s(f" github {who}" if self.gh.login else f" github ✘ {who}", None if self.gh.login else "GcatWarn")
        s("==========================================", "GcatTitle")
        s("Type a request (gcat reads, plans, asks before changing), !<git args> to run git yourself, ===h for help.",
          "GcatDim")


def gg_quote(a: str) -> str:
    return a if re.fullmatch(r"[\w@%+=:,./~^{}-]+", a or "x") else "'" + a.replace("'", "'\\''") + "'"


def _ago_iso(s) -> str:
    try:
        return gg.ago(time.mktime(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone)
    except (TypeError, ValueError):
        return "?"


gg.ago_iso = _ago_iso


def build_parser():
    import argparse
    ap = argparse.ArgumentParser(description=f"gcat {core.VERSION}: a git operator agent (backend of gcat.lua)")
    ap.add_argument("--repo", default=os.getcwd(), help="the repository (a path inside a work tree)")
    ap.add_argument("--host", default=os.getenv("HOST", "localhost"), help="LLM server host")
    ap.add_argument("--port", default=os.getenv("PORT", "8080"), help="LLM server port")
    ap.add_argument("--turns", type=int, default=8, help="turns per request (8)")
    ap.add_argument("--no-think", action="store_true", help="LLM thinking off")
    ap.add_argument("--max-tokens", type=int, default=1200, help="answer cap per turn (+ thinking room)")
    ap.add_argument("--max-prompt", type=int, default=30000, help="prompt chars at most (fitted to n_ctx)")
    ap.add_argument("-y", "--yes", action="store_true", help="changes without asking (danger still asks)")
    ap.add_argument("--yes-danger", action="store_true", help="dangerous changes without asking (careful)")
    ap.add_argument("--home", default=None, help=f"memory folder (default {core.HOME})")
    ap.add_argument("--memgraph", default=gr.DEFAULT_URI, help="bolt URI of Memgraph (optional)")
    ap.add_argument("--no-memgraph", action="store_true", help="the journal only (no Memgraph)")
    ap.add_argument("--backup-dir", default=os.environ.get("GCAT_BACKUP_DIR", "~/tmp/dotgit"),
                    help="where .git is copied before the first change of a day (~/tmp/dotgit)")
    ap.add_argument("--backup-keep", type=int, default=14, help="days gcat keeps its .git copies (14; 0: forever; "
                    "the 3 latest always stay)")
    ap.add_argument("--snap-max-file", type=int, default=50 << 20, help="bytes above which an untracked / changed "
                    "file is left out of snapshots (50M)")
    ap.add_argument("--watch", type=float, default=1.5, help="seconds between looks at .git (outside changes)")
    ap.add_argument("--poll", type=float, default=3.0, help="seconds between status looks while the tab shows")
    ap.add_argument("--gh-every", type=float, default=180, help="seconds between GitHub looks while the tab shows")
    ap.add_argument("--no-gh-lookup", dest="gh_lookup", action="store_false", help="no PR lookup when locating commits")
    ap.add_argument("--ab-branches", type=int, default=80, help="local branches that get ↑↓ against main (80)")
    ap.add_argument("--stale-days", type=float, default=60, help="a branch untouched this long is STALE (60)")
    ap.add_argument("--trail-shown", type=int, default=6, help="TRAIL entries in BRANCHES (6)")
    ap.add_argument("--ops-shown", type=int, default=12, help="op log entries in STATUS (12)")
    ap.add_argument("--keep-requests", type=int, default=8, help="requests a branch card keeps (8)")
    ap.add_argument("--console-lines", type=int, default=2000, help="console lines loaded per branch (2000)")
    ap.add_argument("--debug", action="store_true", help="prompts and tracebacks in the console")
    g = ap.add_argument_group("Intelligence Network (iFace)")
    g.add_argument("--net-hub", default=os.environ.get("GCAT_NET_HUB", "127.0.0.1:7788"))
    g.add_argument("--net-network", default="")
    g.add_argument("--net-name", default="")
    g.add_argument("--net-purpose", default="")
    g.add_argument("--net-max-depth", type=int, default=4)
    g.add_argument("--net-rate", type=int, default=6)
    return ap


def main():
    args = build_parser().parse_args()
    home = os.path.abspath(os.path.expanduser(args.home)) if args.home else core.HOME
    mem = core.Memory(home, None if args.no_memgraph else args.memgraph, core.SPACE)
    port = int(str(args.port).split(",")[0].strip())
    llm = LLM(args.host, port, think=not args.no_think, max_tokens=args.max_tokens)
    shell = Shell(args, mem, llm)
    logw(f"LLM — gcat's calls at {args.host}:{llm.port} (thinking dimmed)", "GcatTitle")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "GcatTitle")
    import gcat_iface
    if gcat_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + gcat_iface.INET_ERROR, "ErrorMsg")
    shell.open_repo(args.repo)
    shell.emit_state()
    shell.render()
    shell.banner()
    shell.agent.worker.start()
    shell.agent.pworker.start()
    threading.Thread(target=shell.ticker, daemon=True, name="gcat-ticker").start()
    threading.Thread(target=shell.shell, daemon=True, name="gcat-shell").start()
    threading.Thread(target=shell.watcher, daemon=True, name="gcat-watch").start()
    if args.net_name:
        shell.iface.join()
    shell.reader()
    return 0


if __name__ == "__main__":
    sys.exit(main())
