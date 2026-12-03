#!/usr/bin/env python
"""
singletron 3.0 — an SDLC team (planner, builder, tester) for ONE git folder, any language, on a small local LLM.

The user's request becomes an OBJECTIVE: a node in Memgraph. singletron works toward it in ITERATIONS
(plan → build → test) of a few TURNS each — one JSON action per turn — so every prompt stays small. It watches its
progress, learns from failures and tests, keeps the objective current, and records what it learns or finds around
the objective node (lessons, facts, the user's steering, files, tests, iterations). On the last turn of an
iteration it prepares the next thing to do, so the work carries on in the next iteration or a later session.

  ====            a new objective: singletron leaves the current node, opens a new one with a TAIL link back to
                  it, and asks the graph for useful links (past objectives, lessons, facts, files — any repo)
  text            while it works: steering (it reads it at the next turn); when it is idle: steer and continue
  answers         when it asks (a question, or approval for a command), the next line is the answer

Usage:  singletron.py [PATH] [-f FILE] [--host H] [--port P] [--turns 12] [--iterations 4] [--no-commit] …
        PATH (or -f FILE, as before) is anywhere inside the git folder; the default is the current folder.
Memory: <repo>/.singletron/ (see tron_graph.py) · Memgraph bolt://127.0.0.1:7687 (SINGLETRON_MEMGRAPH)

sgtr's copy (~/echo-home/.vim/mimd/sgtr, the engine of the Neovim TUI): the original stays in
~/echo-home/workstation/lmstudio/singletron and shares the memory (<repo>/.singletron/) and the graph. Added here:
  · commands run live on a pseudo-terminal (tron_repo.run_live): their output streams to on_cmd, a line typed while
    one runs is its input, <C-c> interrupts it
  · alignment: an objective you come back to (===g, or each iteration) looks at what the other objectives did since it
    was last worked on — the thread after it (TAIL), objectives touching its files (TOUCHED), linked ones (RELATED),
    commits on its files — records it (card "aligned", RELATED edges of kind "aligned") and gets an [ALIGN] context
  · a line for an achieved objective is a follow-up request ([FOLLOW-UP]); [LAST TURNS] of the previous iteration
"""
import argparse
import collections
import json
import os
import re
import sys
import threading
import time
import traceback
from typing import Dict, List, Optional

import tron_graph as tg
from tron_graph import clip, line1, utc_now, when
from tron_llm import LLM, LLMDown, Cancelled, parse_json
from tron_repo import HOME_DIR, LiveCmd, Repo, RepoError, clip_mid, is_safe, lang_of

VERSION = "3.0"
EDITION = "sgtr"

# ---------------------------------------------------------------- the prompt
SYSTEM = """You are singletron, a small software team (planner, builder, tester) working in ONE git repository: @ROOT (@LANGS). You serve the user's OBJECTIVE in ITERATIONS of @TURNS turns; every iteration goes PLAN → BUILD → TEST. Each turn you send exactly ONE JSON object (an action) and then read its result.

HOW YOU WORK
- PLAN: for a new objective, first state it (objective): what will be true when it is done, with testable criteria. Ask the user (ask) only when something essential is missing and the repository cannot tell you. Then a plan of small steps (plan). Later iterations start from [NEXT] and [LESSONS].
- BUILD: look before you change: outline a file, then read only the symbol or the lines you need. Change code by symbol (replace: "code" is the WHOLE new symbol), by exact text (edit), insert, or write a new file. One small change at a time. Every change is syntax-checked and UNDONE when the check fails: read the error, fix it.
- TEST: after a change run the tests (test). With no tests yet, add one or run the program (test with a "cmd"). A failure is a lesson: record why it failed and what to do instead (learn), then fix it.
- Keep the objective current: revise it (objective) when the user steers or you discover the request means something else. Record what you find about the repository (note, describe): it is kept for later objectives.
- [USER] lines are the user steering you while you work: follow them at once.
- Base every claim on a result; never repeat an action whose result you already have.
- On the LAST turn reply with done: progress (where the work stands), next (the exact next thing to do, so the next iteration continues it), lessons. status "achieved" only when the criteria are met and the tests pass.

ACTIONS (each may also take "reason": one short sentence)
 {"action":"files","dir":"src"}                                       list files (dir optional)
 {"action":"outline","path":"src/app.py"}                             symbols and their line ranges
 {"action":"read","path":"src/app.py","symbol":"App.run"}             or "lines":"40-80"
 {"action":"grep","pattern":"def main","path":"src"}                  regex search (path optional)
 {"action":"objective","text":"..","criteria":["..",".."],"why":".."} set / revise the objective
 {"action":"plan","steps":["..",".."]}                                replace the plan
 {"action":"step","i":2,"status":"done|doing|blocked|todo","note":".."}
 {"action":"replace","path":"..","symbol":"App.run","code":".."}      the whole new symbol (or "lines":"a-b")
 {"action":"edit","path":"..","old":"exact text in the file","new":".."}
 {"action":"insert","path":"..","after":"App.run|line 12|end","code":".."}
 {"action":"write","path":"new/file.ext","content":".."}              a new file
 {"action":"run","cmd":".."}                                          a shell command in the repository root
 {"action":"test","cmd":".."}                                         run the tests ("cmd" once; it is remembered)
 {"action":"diff","path":".."}                                        your changes so far (path optional)
 {"action":"learn","text":".."}                                       a lesson from a failure
 {"action":"note","text":".."}                                        a fact found about the repository / environment
 {"action":"describe","path":"..","text":".."}                        what a file is for
 {"action":"recall","query":".."}                                     search past objectives, lessons, facts
 {"action":"ask","question":".."}                                     ask the user; waits for the answer
 {"action":"done","status":"continue|achieved","progress":"..","next":"..","lessons":[".."]}
Long code may follow the JSON in one ``` block (leave "code" empty). Output ONLY the JSON (and that block)."""

ACTIONS = ["files", "outline", "read", "grep", "objective", "plan", "step", "replace", "edit", "insert", "write",
           "run", "test", "diff", "learn", "note", "describe", "recall", "ask", "done"]
ALIASES = {"ls": "files", "list": "files", "list_files": "files", "tree": "files", "symbols": "outline",
           "outline_file": "outline", "read_file": "read", "open": "read", "cat": "read", "view": "read",
           "search": "grep", "find": "grep", "set_objective": "objective", "goal": "objective",
           "revise": "objective", "update_objective": "objective", "set_plan": "plan", "update_step": "step",
           "replace_symbol": "replace", "rewrite": "replace", "patch": "edit", "modify": "edit",
           "str_replace": "edit", "add": "insert", "append": "insert", "create": "write", "write_file": "write",
           "create_file": "write", "shell": "run", "bash": "run", "exec": "run", "command": "run",
           "run_tests": "test", "tests": "test", "lesson": "learn", "fact": "note", "remember": "note",
           "summarize": "describe", "question": "ask", "finish": "done", "end": "done", "complete": "done",
           "stop": "done", "git_diff": "diff"}
CODE_ACTIONS = ("replace", "insert", "write", "edit")

HELP = f"""singletron {VERSION} — type a request: it becomes the objective. While it works, text steers it.
  ====  [text]   a new objective (leaves the current node; the new one keeps a TAIL link to it)
  ===c  [text]   continue the current objective (another round of iterations), with steering text
  ===x           stop after this turn (the objective pauses, its next step kept)
  ===s [n]       status of the objective (n: another one)  ·  ===l  all objectives  ·  ===g n  go to objective n
  ===t [cmd]     show / set the test command        ·  ===r [words]  recall from the graph (all repos)
  ===i n  iterations per prompt  ·  ===n n  turns per iteration  ·  ===k  thinking on/off
  ===y  auto-approve commands on/off  ·  ===d  diff (stat)  ·  ===m  Memgraph sync  ·  ===h  help  ·  exit
Answers: when singletron asks, the next line answers; approvals: y / n / a (always, for this repo).
Commands: while one runs, a line is its input (===c text steers instead); Ctrl-C interrupts it.
Submit: [Meta+Enter] or [Esc] [Enter] (Enter alone when answering)."""

# ---------------------------------------------------------------- colours (the old shell's look)
RESET = "\033[0m"
COL = {"title": "\033[1;30;46m", "turn": "\033[38;5;244m", "act": "\033[38;5;110m", "reason": "\033[38;5;242m",
       "ok": "\033[38;5;114m", "err": "\033[38;5;203m", "warn": "\033[38;5;221m", "say": "\033[38;5;213m",
       "obj": "\033[1;30;43m", "ask": "\033[1;30;45m", "done": "\033[1;37;42m", "fail": "\033[1;37;41m",
       "dim": "\033[38;5;240m", "move": "\033[38;5;80m", "user": "\033[1m", "plain": ""}


def add_user(messages: List[dict], text: str):
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n" + text
    else:
        messages.append({"role": "user", "content": text})


def fenced(raw: str) -> str:
    blocks = re.findall(r"```[\w+\-.]*[ \t]*\n(.*?)\n[ \t]*```", raw or "", re.S)
    return max(blocks, key=len) if blocks else ""


def parse_action(raw: str) -> Optional[dict]:
    """The action of a reply. Small models break JSON inside long code: then the plain fields are taken one by one
    and the code comes from a ``` block."""
    act = parse_json(raw)
    if act is None:
        m = re.search(r'"action"\s*:\s*"(\w+)"', raw or "")
        if not m:
            return None
        act = {"action": m.group(1)}
        for key in ("path", "symbol", "lines", "cmd", "text", "after", "pattern", "status", "progress", "next",
                    "question", "dir", "query", "old", "new", "why", "reason"):
            mm = re.search(r'"' + key + r'"\s*:\s*"((?:\\.|[^"\\])*)"', raw)
            if mm:
                try:
                    act[key] = json.loads('"' + mm.group(1) + '"')
                except ValueError:
                    act[key] = mm.group(1)
    kind = str(act.get("action") or act.get("action_type") or "").strip().lower()
    kind = ALIASES.get(kind, kind)
    act["action"] = kind
    act.pop("action_type", None)
    if kind in ("replace", "insert") and not (act.get("code") or act.get("content")):
        act["code"] = fenced(raw)
    if kind == "write" and not (act.get("content") or act.get("code")):
        act["content"] = fenced(raw)
    return act


def test_summary(out: str, rc: int) -> str:
    """The lines that say what failed (not the stack frames) and the counts."""
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    lines = [ln for ln in lines if not re.match(r'^(at\s|File "|\^+$|~+$|-->|\|)', ln)]
    counts = re.compile(r"(\d+\s+(passed|failed|errors?|tests?|skipped)\b|^ℹ (tests|pass|fail) \d+|^Ran \d+|"
                        r"test result:|^Tests?:|^OK\b|^ok\s+\S+\s+[\d.]+s)", re.I)
    fails = re.compile(r"(✖|✗|^not ok\b|^FAIL|^--- FAIL|^ERROR\b|\b\w*(Error|Exception)\b|panicked|^E\s+)")
    cnt = [ln for ln in lines if counts.search(ln)]
    if rc:
        bad = list(dict.fromkeys(ln for ln in lines if fails.search(ln) and not counts.search(ln)))
        pick = bad[:2] + cnt[-1:]
    else:
        pick = cnt[-2:]
    return clip(" · ".join(pick or lines[-1:]), 300) or f"exit {rc}"


class IterState:
    def __init__(self, k: int, turns: int):
        self.k, self.turns = k, turns
        self.turn = 0
        self.phase = "PLAN"
        self.files: List[str] = []
        self.edits_since_test = False
        self.last_ok: Optional[bool] = None
        self.last_summary = ""
        self.tests = 0
        self.lessons = 0
        self.rejects = 0
        self.last_kind = ""
        self.last_label = ""
        self.auto_tested = False
        self.chars = 0
        self.fail: Optional[dict] = None      # the last failing test, until a test passes again
        self.since_fail: List[str] = []       # the changes made since then


# ---------------------------------------------------------------- the team
class Team:
    def __init__(self, args, repo: Repo, mem: tg.Memory, llm: LLM, out, on_cmd=None):
        self.args, self.repo, self.mem, self.llm, self.out = args, repo, mem, llm, out
        self.on_cmd = on_cmd or self.print_cmd  # a command's live output (see run_cmd)
        self.proc: Optional[LiveCmd] = None     # the command running now
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs: collections.deque = collections.deque()
        self.steer: collections.deque = collections.deque()
        self.cancel = threading.Event()
        self.preempt = False
        self.busy = False
        self.quit = False
        self.pending: Optional[dict] = None
        self.awaiting_objective = False
        self.session_ok: set = set()
        self.auto_yes = bool(args.yes) or autopilot_allows()
        self.focus_hint: List[str] = []
        self.cyc: Dict = {}
        self.worker = threading.Thread(target=self.work, daemon=True, name="singletron-team")

    # ----- output
    def say(self, text: str, col: str = "plain"):
        self.out(text, col)

    # ----- the shell's side
    def submit(self, text: str):
        """Everything the user types comes here (the shell thread)."""
        t = text.strip()
        if not t:
            return
        if t.startswith("===="):
            rest = t[4:].strip()
            if rest:
                self.awaiting_objective = False
                self.new_objective(rest)
            else:
                self.awaiting_objective = True
                self.say("◆ new objective: type it (Meta+Enter submits) — or ===x to keep the current one", "obj")
            return
        if t.startswith("==="):
            self.command(t)
            return
        proc = self.proc
        if proc is not None:  # a command runs: the line is its input
            proc.feed(text.rstrip("\n"))
            return
        p = self.pending
        if p and not p["event"].is_set():
            p["answer"] = t
            p["event"].set()
            return
        if self.awaiting_objective:
            self.awaiting_objective = False
            self.new_objective(t)
            return
        cur = self.mem.current
        if not cur:
            self.new_objective(t)
        elif self.busy:
            self.steer.append(t)
            self.say("   ↳ steering noted: it reads it at the next turn", "dim")
        else:
            self.continue_(cur, t)

    def new_objective(self, text: str):
        with self.lock:
            if self.busy:
                self.preempt = True
                self.cancel.set()
            self.jobs = collections.deque(j for j in self.jobs if j[0] != "iterate")
            self.jobs.append(("new", text))
            self.cv.notify_all()

    def continue_(self, n: int, steer: str = ""):
        with self.lock:
            self.jobs.append(("iterate", n, "user", steer))
            self.cv.notify_all()

    def stop(self):
        with self.lock:
            self.jobs = collections.deque(j for j in self.jobs if j[0] != "iterate")
            if self.busy:
                self.cancel.set()
            p = self.pending
            if p and not p["event"].is_set():
                p["answer"] = None
                p["event"].set()

    def shutdown(self, wait: float = 15.0):
        self.awaiting_objective = False
        self.stop()
        if self.proc is not None:
            self.proc.kill()
        with self.lock:
            self.quit = True
            self.cv.notify_all()
        self.worker.join(wait)

    def idle(self) -> bool:
        with self.lock:
            return not self.busy and not self.jobs

    # ----- the worker
    def work(self):
        while True:
            with self.lock:
                while not self.jobs and not self.quit:
                    self.cv.wait(0.5)
                if self.quit and not self.jobs:
                    return
                job = self.jobs.popleft()
                self.busy = True
                self.cancel.clear()
                self.preempt = False
            try:
                if job[0] == "new":
                    n = self.open_objective(job[1])
                    if n:
                        self.set_auto(n)
                        self.run_iteration(n, "user")
                elif job[0] == "iterate":
                    n, origin = job[1], job[2]
                    if origin == "user":
                        if len(job) > 3 and job[3]:
                            c = self.mem.card(n)
                            if c.get("status") == "done":  # achieved: the line asks for more
                                self.mem.steer(n, job[3], "follow-up")
                                k1 = int(c.get("iterations") or 0) + 1
                                self.mem.update(n, lambda cc: cc.__setitem__(
                                    "follow_up", {"text": job[3], "it": k1, "ts": utc_now()}), graph=False)
                                self.say(f"   ↳ follow-up request recorded on o{n} (it was achieved)", "dim")
                            else:
                                self.mem.steer(n, job[3], "steer")
                                self.say(f"   ↳ steering recorded on o{n}", "dim")
                        self.set_auto(n)
                    self.run_iteration(n, origin)
            except Exception as e:
                self.say(f"✘ internal error: {type(e).__name__}: {e}", "err")
                if self.args.debug:
                    self.say(traceback.format_exc(), "dim")
            finally:
                with self.lock:
                    self.busy = False
                    self.cyc = {}
                    if self.quit:
                        self.jobs.clear()
                    self.cv.notify_all()

    def set_auto(self, n: int):
        self.mem.update(n, lambda c: c.__setitem__("auto_left", max(0, self.args.iterations - 1)), graph=False)

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    # ----- questions and approvals (the worker waits; the shell answers)
    def wait_user(self, kind: str, text: str) -> Optional[str]:
        ev = threading.Event()
        self.pending = {"kind": kind, "text": text, "event": ev, "answer": None}
        self.out("", "bell")
        try:
            while not ev.wait(0.2):
                if self.cancel.is_set():
                    raise Cancelled()
            return self.pending["answer"] if self.pending else None
        finally:
            self.pending = None

    def allowed(self, cmd: str, what: str = "run") -> bool:
        cmd = cmd.strip()
        trusted = set(self.mem.state.get("trusted") or [])
        if self.auto_yes or cmd in trusted or cmd in self.session_ok:
            return True
        if what == "run" and is_safe(cmd):
            return True
        if what == "test" and cmd in self.repo.guess_tests():
            return True
        self.say(f"⚠ approve {what}: {cmd}   [y]es / [n]o / [a]lways (this repo)", "ask")
        ans = self.wait_user("approve", f"{what}: {cmd}")
        a = (ans or "").strip().lower()
        if a in ("a", "always"):
            self.mem.state.setdefault("trusted", []).append(cmd)
            self.mem.save_state()
            return True
        if a in ("y", "yes", "ok", "sure"):
            self.session_ok.add(cmd)
            return True
        return False

    # ----- objectives
    def open_objective(self, text: str) -> Optional[int]:
        mem = self.mem
        prev = mem.current
        if prev and mem.exists(prev):
            if mem.card(prev).get("status") in ("working", "open", "waiting"):
                mem.update(prev, lambda c: c.__setitem__("status", "paused"))
        c = mem.new_objective(text, prev)
        n = c["n"]
        # files the request names, and the -f file of the old command line
        files = self.repo.files()
        named = list(dict.fromkeys(self.mentioned(text, files) + [f for f in self.focus_hint if f in files]))
        for f in named:
            mem.relate(n, mem.file_node(f, lang_of(f)), 1.0, "mentioned")
        q = text
        if prev and mem.exists(prev):
            q += " " + (mem.card(prev).get("title") or "")
        hits = mem.recall(q, n, k=self.args.links, exclude=[mem.file_gid(f) for f in named])
        links = []
        for h in hits:
            if prev and h["gid"] == mem.og(prev):
                continue
            mem.relate(n, h["gid"], 1.0, "recall")
            links.append({"gid": h["gid"], "line": h["line"], "why": h["why"], "kind": h["kind"]})
        mem.update(n, lambda cc: cc.update(links=links, files=[], mentioned=named))
        self.say("")
        self.say(f" ◆ objective o{n}: {clip(c['title'], 80)} · {when(c.get('created'))} ", "obj")
        self.say(f"» {clip(text, 2000)}", "user")
        if prev and mem.exists(prev):
            pc = mem.card(prev)
            self.say(f"   tail → o{prev} \"{clip(pc.get('title'), 60)}\" (left {pc.get('status')})", "move")
        if named:
            self.say(f"   names: {', '.join(named)}", "move")
        if links:
            self.say(f"   linked from the graph ({len(links)}):", "move")
            for ln in links[:6]:
                self.say(f"     · {clip(ln['line'], 150)}  ({ln['why']})", "dim")
        return n

    def goto(self, n: int, brief: bool = False) -> bool:
        """n becomes the current objective: the team stops after its turn (a running command finishes, or Ctrl-C),
        then n is aligned with what the other objectives did since it was last worked on."""
        mem = self.mem
        if not mem.exists(n):
            self.say(f"no objective o{n}", "err")
            return False
        cur = mem.current
        if cur == n:
            if not brief:
                self.show_status(n)
            return True
        if self.busy:
            self.stop()
            t0, told = time.time(), False
            while self.busy:
                if not told and time.time() - t0 > 3:
                    told = True
                    proc = self.proc
                    self.say(f"   … o{cur} finishes its turn first" +
                             (f" (`{clip(proc.cmd, 60)}` runs: Ctrl-C interrupts it)" if proc else ""), "dim")
                time.sleep(0.1)
        if cur and mem.exists(cur):
            mem.relate(n, mem.og(cur), 0.5, "revisit")
        mem.set_current(n)
        mem.trace(n, {"k": "goto", "from": cur})
        c = mem.card(n)
        k = int(c.get("iterations") or 0)
        self.say(f"→ back at o{n} \"{clip(c.get('title'), 70)}\" · {c.get('status')} · {k} iteration"
                 f"{'s' if k != 1 else ''} · {when(utc_now())}", "move")
        self.align(n, show=True)
        if brief:
            if c.get("next"):
                self.say(f"   ➜ next: {clip(c['next'], 300)}", "move")
            self.say("   type to continue it" + (" (a follow-up request: it was achieved)" if c.get("status") == "done"
                                                 else " (your line steers it)") + " · ===c continues as it is", "dim")
        else:
            self.show_status(n)
        return True

    # ----- alignment with the other objectives
    def last_worked(self, n: int) -> str:
        """When n was last worked on: its last iteration's end (or start), else its creation."""
        m = self.mem.graph.m
        og = self.mem.og(n)
        ts = [str(m.nodes.get(b, {}).get("ended") or m.nodes.get(b, {}).get("started") or "")
              for (t, b) in m.out.get(og, {}) if t == "ITERATED"]
        ts = [x for x in ts if x]
        return max(ts) if ts else str(self.mem.card(n).get("created") or "")

    def align(self, n: int, show: bool = False) -> List[dict]:
        """What the other objectives of this repository did since n was last worked on, through the graph: the
        objectives after it in the thread (TAIL), those touching its files (TOUCHED), those linked to it (RELATED),
        and commits on its files since it last looked at HEAD. Kept on the card ("aligned") and as RELATED edges of
        kind "aligned"; the iteration's context shows it as [ALIGN]."""
        mem, repo = self.mem, self.repo
        m = mem.graph.m
        og = mem.og(n)
        if og not in m.nodes:
            return []
        c = mem.card(n)
        since = self.last_worked(n)
        pre = mem.space + ":o"

        def objective(x: str) -> bool:
            return x != og and x.startswith(pre) and m.kind(x) == "objective"

        why: Dict[str, List[str]] = collections.defaultdict(list)
        shared: Dict[str, set] = collections.defaultdict(set)
        mine = {b for (t, b) in m.out.get(og, {}) if t == "TOUCHED"}
        mine |= {mem.file_gid(f) for f in c.get("files") or [] if mem.file_gid(f) in m.nodes}
        paths = {fg: (m.nodes.get(fg) or {}).get("path") or fg.split(":file:", 1)[-1] for fg in mine}
        for fg in mine:
            for (t, a) in m.inn.get(fg, {}):
                if t == "TOUCHED" and objective(a):
                    shared[a].add(paths[fg])
        frontier, seen = [og], {og}
        for _ in range(6):  # the thread after n: objectives whose TAIL leads back to it
            nxt = []
            for x in frontier:
                for (t, a) in m.inn.get(x, {}):
                    if t == "TAIL" and a not in seen and objective(a):
                        seen.add(a)
                        nxt.append(a)
                        why[a].append(f"came after o{n}" if x == og else f"came after o{mem.n_of(x)}")
            frontier = nxt
        for (t, b), p in m.out.get(og, {}).items():
            if t == "RELATED" and objective(b) and set(p.get("kinds") or []) - {"aligned", "revisit"}:
                why[b].append("linked from it")
        for (t, a), p in m.inn.get(og, {}).items():
            if t == "RELATED" and objective(a) and set(p.get("kinds") or []) - {"aligned", "revisit"}:
                why[a].append("links to it")
        commits: Dict[str, List[str]] = collections.defaultdict(list)
        user_commits: List[dict] = []
        my_paths = sorted(set(paths.values()))
        if c.get("seen_head") and my_paths:
            try:
                rows = repo.log_files(c["seen_head"], my_paths, 12)
            except Exception:  # noqa: BLE001
                rows = []
            for sha, subj, fs in rows:
                mm = re.match(r"singletron o(\d+)\.\d+:", subj)
                touched = [f for f in fs if f in my_paths]
                if mm and objective(mem.og(int(mm.group(1)))):
                    a = mem.og(int(mm.group(1)))
                    commits[a].append(sha)
                    shared[a].update(touched)
                elif not mm:
                    user_commits.append({"sha": sha, "subject": clip(subj, 100), "files": touched[:6]})
        for a, fs in shared.items():
            why[a].append("shares " + ", ".join(sorted(fs)[:4]) + (f" +{len(fs) - 4}" if len(fs) > 4 else ""))
        for a, shas in commits.items():
            why[a].append("committed " + " ".join(shas[:3]) + " on its files")
        out = []
        for a, ws in why.items():
            k = mem.n_of(a)
            if not k or not mem.exists(k):
                continue
            last = self.last_worked(k)
            if since and last <= since and a not in commits:
                continue  # nothing new since n was last worked on: its state is in what n saw
            ac = mem.card(k)
            t = ac.get("tests") or {}
            out.append({"n": k, "title": clip(ac.get("title"), 80), "status": ac.get("status"), "last": last,
                        "why": list(dict.fromkeys(ws)), "files": sorted(shared.get(a) or [])[:8],
                        "tests": ("pass" if t.get("ok") else "fail") if t else "",
                        "objective": clip(line1(ac.get("objective") or ac.get("request")), 240),
                        "progress": clip(line1((ac.get("progress") or [""])[-1]), 240)})
        out.sort(key=lambda x: x["last"], reverse=True)
        out = out[:8]
        old = c.get("aligned") or {}
        before = {x.get("n") for x in old.get("with") or []}
        sig = [[x["n"], x["why"], x["last"]] for x in out] + [[u["sha"]] for u in user_commits]
        if sig != old.get("sig"):
            for x in out:
                if x["n"] not in before:
                    mem.relate(n, mem.og(x["n"]), 0.6, "aligned")
            mem.update(n, lambda cc: cc.__setitem__("aligned", {"ts": utc_now(), "since": since, "with": out,
                                                                 "user_commits": user_commits[:8], "sig": sig}),
                       graph=False)
            mem.trace(n, {"k": "align", "since": since, "with": [x["n"] for x in out],
                          "user_commits": [u["sha"] for u in user_commits]})
        if show:
            if out or user_commits:
                self.say(f"   ⇄ since o{n} was last worked on ({when(since)}), around it:", "move")
                for x in out:
                    self.say(f"     o{x['n']} \"{clip(x['title'], 60)}\" · {x['status']}"
                             + (f" · tests {x['tests']}" if x["tests"] else "") + f" — {'; '.join(x['why'])}", "dim")
                for u in user_commits[:4]:
                    self.say(f"     {u['sha']} {u['subject']} (not singletron: {', '.join(u['files'])})", "dim")
                self.say("     its next iteration keeps its work consistent with theirs ([ALIGN])", "dim")
            else:
                self.say(f"   ⇄ no other objective changed anything around o{n} since it was last worked on "
                         f"({when(since)})", "dim")
        return out

    @staticmethod
    def mentioned(text: str, files: List[str]) -> List[str]:
        fs = set(files)
        by_base = collections.defaultdict(list)
        for f in files:
            by_base[os.path.basename(f)].append(f)
        out = []
        for tok in re.findall(r"[\w\-./]*\w\.\w+|[\w\-.]+/[\w\-./]+", text or ""):
            tok = tok[2:] if tok.startswith("./") else tok
            if tok in fs:
                out.append(tok)
            elif os.path.basename(tok) in by_base and len(by_base[os.path.basename(tok)]) <= 2:
                out.extend(by_base[os.path.basename(tok)])
        return list(dict.fromkeys(out))

    def refresh_links(self, n: int):
        mem = self.mem
        c = mem.card(n)
        steps = " ".join(s.get("text", "") for s in c.get("plan") or [] if s.get("status") != "done")
        q = " ".join([c.get("request") or "", c.get("objective") or "", c.get("next") or "", steps])
        own = {g for g, p in mem.graph.m.nodes.items()
               if p.get("n") == n and p.get("_k") in ("lesson", "fact", "steer", "iteration")}
        own |= {mem.file_gid(f) for f in (c.get("files") or []) + (c.get("mentioned") or [])}
        hits = mem.recall(q, n, k=self.args.links, exclude=own)
        known = {ln["gid"]: ln for ln in c.get("links") or [] if ln["gid"] not in own}
        tail_gid = mem.og(c["tail"]) if c.get("tail") else ""
        fresh = []
        for h in hits:
            if h["gid"] == tail_gid:
                continue
            if h["gid"] not in known:
                mem.relate(n, h["gid"], 1.0, "recall")
            fresh.append({"gid": h["gid"], "line": h["line"], "why": h["why"], "kind": h["kind"]})
        fresh_ids = {f["gid"] for f in fresh}
        merged = fresh + [ln for g, ln in known.items() if g not in fresh_ids]
        mem.update(n, lambda cc: cc.__setitem__("links", merged[:12]), graph=False)

    # ----- the environment between iterations
    def env_snapshot(self) -> Dict[str, list]:
        snap = {}
        for p, st in self.repo.dirty().items():
            try:
                mt = int(os.path.getmtime(os.path.join(self.repo.root, p)))
            except OSError:
                mt = 0
            snap[p] = [st, mt]
        return snap

    def env_changes(self, c: dict) -> str:
        notes = []
        head = self.repo.head()
        seen = c.get("seen_head")
        if seen and head and seen != head:
            log = self.repo.log(6, since=seen)
            notes.append(f"HEAD moved {seen}→{head}" + (": " + " | ".join(log) if log else ""))
        prev = c.get("seen_dirty")
        if prev is not None:
            now = self.env_snapshot()
            changed = [p for p in now if prev.get(p) != now[p]]
            gone = [p for p in prev if p not in now]
            if changed:
                notes.append("changed outside singletron: " + ", ".join(changed[:10]))
            if gone:
                notes.append("committed or reverted: " + ", ".join(gone[:10]))
        return "; ".join(notes)

    # ----- one iteration
    def run_iteration(self, n: int, origin: str):
        mem, args = self.mem, self.args
        if not self.llm.ready():
            mem.update(n, lambda c: c.__setitem__("status", "paused"))
            self.say(f"⚡ no LLM answers at {self.llm.host}:{self.llm.port}: o{n} waits (===c when it is up)", "warn")
            return
        c = mem.card(n)
        k = int(c.get("iterations") or 0) + 1
        env = self.env_changes(c)
        mem.update(n, lambda cc: cc.update(iterations=k, status="working"))
        self.refresh_links(n)
        try:
            aligned = self.align(n)
        except Exception as e:  # noqa: BLE001
            aligned = []
            self.say(f"   (alignment: {line1(e, 160)})", "dim")
        mem.iteration(n, k, started=utc_now(), origin=origin, end="running")
        mem.trace(n, {"k": "iteration", "it": k, "origin": origin, "env": env})
        turns = args.turns
        st = IterState(k, turns)
        self.cyc = {"n": n, "k": k, "turn": 0, "turns": turns, "phase": st.phase, "title": c.get("title")}
        langs = ", ".join(a for a, _ in self.repo.langs().most_common(5)) or "?"
        system = SYSTEM.replace("@ROOT", self.repo.root).replace("@TURNS", str(turns)).replace("@LANGS", langs)
        budget = self.llm.prompt_chars(args.max_prompt)
        ctx = self.context(n, k, turns, env, max(3000, budget - len(system) - 5000))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": ctx}]
        self.say("")
        self.say(f" o{n} · iteration {k} · {turns} turns · {origin} · prompt {len(system) + len(ctx)} chars "
                 f"(fits {budget}) · {when(utc_now())} ", "title")
        if aligned:
            self.say("   ⇄ aligned with " + ", ".join(f"o{x['n']}" for x in aligned) + " (what they did since o"
                     f"{n} was last worked on is in its context)", "dim")
        if env:
            self.say(f"   ⟲ since the last iteration: {clip(env, 300)}", "warn")
        if args.debug:
            self.say(ctx, "dim")
        seen: Dict[str, int] = {}
        end, out = "turns", {}
        try:
            for turn in range(1, turns + 1):
                self.check_cancel()
                st.turn = turn
                self.cyc.update(turn=turn, phase=st.phase)
                left = turns - turn
                while self.steer:
                    s = self.steer.popleft()
                    mem.steer(n, s, "steer")
                    mem.trace(n, {"k": "steer", "it": k, "turn": turn, "text": s})
                    add_user(messages, f"[USER] {s}")
                if left <= 1 and st.edits_since_test and self.test_cmd(n) and not st.auto_tested:
                    st.auto_tested = True
                    self.say("   ⚗ testing before the last turns", "dim")
                    add_user(messages, "[AUTO TEST of your changes]\n" + self.do_test(n, st))
                hdr = f"[turn {turn}/{turns} · {st.phase} · {left} left]"
                if left == 0:
                    hdr += (" LAST TURN: reply with done now — status, progress, next (the exact next thing to do), "
                            "lessons.")
                elif left == 2:
                    hdr += " Finish the change and test it; done comes on the last turn."
                add_user(messages, hdr)
                self.trim(messages, budget)
                self.say(f"── turn {turn}/{turns} · {st.phase} ──", "turn")
                raw = self.think(messages, st)
                self.check_cancel()
                act = parse_action(raw)
                messages.append({"role": "assistant", "content": (raw or "").strip()[-6000:] or "{}"})
                mem.trace(n, {"k": "turn", "it": k, "turn": turn, "raw": clip(raw, 4000)})
                if args.debug:
                    self.say(clip(raw, 3000), "dim")
                if not act or not act.get("action"):
                    add_user(messages, 'System: reply with ONE JSON object with "action" (see ACTIONS).')
                    self.say("   (unparsable reply; asked again)", "dim")
                    continue
                kind = act["action"]
                if kind not in ACTIONS:
                    add_user(messages, f"System: unknown action {kind!r}. Use one of: {', '.join(ACTIONS)}.")
                    self.say(f"   (unknown action {kind}; told the list)", "dim")
                    continue
                sig = json.dumps({k2: v for k2, v in act.items() if k2 != "reason"}, sort_keys=True,
                                 ensure_ascii=False)
                if kind not in ("done", "ask", "test", "diff") and sig in seen:
                    seen[sig] += 1
                    self.say(f"   ↻ {kind} again: told to use the result it has", "dim")
                    add_user(messages, "System: you already did exactly this; its result is above. Use it: another "
                                       "action, or done.")
                    if seen[sig] >= 3:
                        end, out = "loop", {"progress": f"kept repeating {kind}"}
                        break
                    continue
                seen[sig] = 1
                self.show_action(kind, act)
                if kind == "done":
                    end, out = "done", act
                    break
                if kind == "ask":
                    q = str(act.get("question") or act.get("text") or "?").strip()
                    mem.update(n, lambda cc: cc.__setitem__("status", "waiting"))
                    self.say(f" ❓ o{n} asks: {q} ", "ask")
                    ans = self.wait_user("ask", q)
                    mem.update(n, lambda cc: cc.__setitem__("status", "working"))
                    if ans:
                        mem.steer(n, f"Q: {q}\nA: {ans}", "answer")
                        result = f"[USER ANSWER] {ans}"
                    else:
                        result = ("[USER ANSWER] (none — the user is away: take the most reasonable choice and say "
                                  "which in progress)")
                    mem.trace(n, {"k": "ask", "it": k, "q": q, "a": ans})
                else:
                    st.last_kind = kind
                    st.last_label = self.action_label(kind, act)
                    try:
                        result = self.act(n, kind, act, st)
                    except Cancelled:
                        raise
                    except RepoError as e:
                        result = f"Error: {e}"
                        if kind in CODE_ACTIONS:
                            st.rejects += 1
                    except Exception as e:
                        result = f"Error: {type(e).__name__}: {line1(e, 400)}"
                    mem.trace(n, {"k": "act", "it": k, "turn": turn, "a": act, "r": clip(result, 3000)})
                    first = result.split("\n", 1)[0]
                    bad = result.startswith(("Error", "System: denied")) or "FAIL" in first[:60]
                    if not (kind in ("run", "test") and result.startswith("$ ")):  # its box showed it
                        self.say(f"     → {clip(first, 200)}" + (f"  (+{result.count(chr(10))} lines)"
                                                                  if "\n" in result else ""), "err" if bad else "ok")
                self.cyc["phase"] = st.phase
                add_user(messages, f"[RESULT of {kind}]\n{clip(result, args.max_output)}")
        except Cancelled:
            end = "preempted" if self.preempt else "cancel"
        except LLMDown as e:
            end, out = "llm", {"progress": str(e)}
        if end in ("turns", "loop"):
            out = self.wrap_up(n, messages, st) or out
        self.finish(n, k, end, out, st)

    def wrap_up(self, n: int, messages: List[dict], st: IterState) -> dict:
        """The turns ran out before done: one short call (no thinking) for progress, next and lessons — the
        thread the next iteration picks up."""
        if self.cancel.is_set():
            return {}
        msgs = [dict(m) for m in messages]
        add_user(msgs, "System: this iteration is over (no turns left). Reply ONLY with "
                       '{"action":"done","status":"continue","progress":"..","next":"..","lessons":[".."]}: '
                       "where the work stands, the exact next thing to do, what you learned.")
        self.trim(msgs, self.llm.prompt_chars(self.args.max_prompt))
        self.say("   ✎ preparing the next iteration (wrap-up)", "dim")
        try:
            raw = self.llm.chat(msgs, stop=self.cancel.is_set, think=False, max_tokens=700)
        except Exception:
            return {}
        act = parse_action(raw) or {}
        self.mem.trace(n, {"k": "wrapup", "it": st.k, "raw": clip(raw, 2000)})
        if act.get("action") != "done":
            return {}
        act.pop("status", None)  # running out of turns is never "achieved"
        return act

    @staticmethod
    def action_label(kind: str, a: dict) -> str:
        keys = ("path", "symbol", "lines", "cmd", "pattern", "query", "dir", "after")
        bits = [f"{k}={clip(a[k], 60)}" for k in keys if a.get(k)]
        return f"{kind} {' '.join(bits)}".strip()

    def think(self, messages: List[dict], st: IterState) -> str:
        st.chars = 0

        def delta(kind, text):
            st.chars += len(text)
            self.cyc["chars"] = st.chars
            self.cyc["streaming"] = kind

        for attempt in range(3):
            try:
                return self.llm.chat(messages, stop=self.cancel.is_set, on_delta=delta)
            except (LLMDown, Cancelled):
                raise
            except Exception as e:
                self.check_cancel()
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
            if len(m["content"]) > 400:
                total -= len(m["content"]) - 400
                m["content"] = m["content"][:400] + " …(older, cut)"
            i += 1

    def show_action(self, kind: str, a: dict):
        skip = ("action", "reason", "content", "code", "new", "old", "steps", "lessons", "criteria")
        label = " ".join(f"{k}={clip(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), 70)}"
                         for k, v in a.items() if k not in skip)
        body = a.get("content") or a.get("code") or a.get("new")
        if body:
            label += f" ({str(body).count(chr(10)) + 1} lines)"
        if a.get("steps"):
            label += f" ({len(a['steps'])} steps)"
        self.say(f"   ⚙ {kind} {label}", "act")
        if a.get("reason"):
            self.say(f"     {clip(a['reason'], 200)}", "reason")
        if kind == "plan":
            for i, s in enumerate(a.get("steps") or [], 1):
                self.say(f"     {i}. {clip(s if isinstance(s, str) else (s or {}).get('text', s), 150)}", "dim")
        if kind == "objective":
            self.say(f"     ◆ {clip(a.get('text'), 300)}", "say")

    # ----- actions
    def test_cmd(self, n: int) -> str:
        return (self.mem.card(n).get("test_cmd") or self.mem.state.get("test_cmd") or "").strip()

    def mtime(self, rel: str) -> float:
        try:
            return os.path.getmtime(os.path.join(self.repo.root, rel))
        except OSError:
            return 0.0

    def changed(self, n: int, rel: str, st: IterState, users: bool):
        """users: the file held uncommitted changes singletron did not make (the user's work)."""
        if rel not in st.files:
            st.files.append(rel)
        st.edits_since_test = True
        st.phase = "BUILD"
        self.mem.wrote(rel, self.mtime(rel))

        def upd(c):
            c["untested"] = True
            if users and rel not in (c.get("user_dirty") or []):
                c.setdefault("user_dirty", []).append(rel)  # never auto-committed
            if rel not in (c.get("files") or []):
                c.setdefault("files", []).append(rel)

        self.mem.update(n, upd, graph=False)
        self.mem.touch(n, rel, lang_of(rel))

    def act(self, n: int, kind: str, a: dict, st: IterState) -> str:
        repo, mem, args = self.repo, self.mem, self.args
        path = str(a.get("path") or a.get("file") or "").strip()
        if kind == "files":
            return repo.list_dir(str(a.get("dir") or path or ""))
        if kind == "outline":
            return repo.outline_text(path)
        if kind == "read":
            return repo.read(path, symbol=str(a.get("symbol") or a.get("name") or ""),
                             lines=a.get("lines") or a.get("range") or "", limit=args.max_read)
        if kind == "grep":
            return repo.grep(str(a.get("pattern") or a.get("query") or a.get("text") or ""), path)
        if kind == "objective":
            text = str(a.get("text") or a.get("objective") or "").strip()
            if not text:
                return "Error: objective needs \"text\""
            crit = a.get("criteria") or []
            if isinstance(crit, str):
                crit = [crit]
            crit = [str(x) for x in crit if str(x).strip()][:8]
            why = str(a.get("why") or a.get("reason") or "")

            def upd(c):
                if c.get("objective"):
                    c.setdefault("revisions", []).append({"ts": utc_now(), "it": st.k, "text": c["objective"],
                                                          "why": why})
                    c["revisions"] = c["revisions"][-10:]
                c["objective"] = text
                if crit:
                    c["criteria"] = crit
                if a.get("title"):
                    c["title"] = line1(a["title"], 80)

            c = mem.update(n, upd)
            rev = len(c.get("revisions") or [])
            return (f"objective {'revised (revision ' + str(rev) + ')' if rev else 'set'}: {clip(text, 300)}" +
                    (f" · {len(crit)} criteria" if crit else ""))
        if kind == "plan":
            steps = a.get("steps") or []
            if isinstance(steps, str):
                steps = [s.strip(" -•\t") for s in steps.split("\n") if s.strip()]
            steps = [s if isinstance(s, str) else str((s or {}).get("text") or s) for s in steps][:15]
            if not steps:
                return "Error: plan needs \"steps\": a list of short steps"
            mem.update(n, lambda c: c.__setitem__("plan", [{"text": clip(s, 300), "status": "todo"} for s in steps]),
                       graph=False)
            st.phase = "BUILD"
            return f"plan set: {len(steps)} steps (mark them with step as you go)"
        if kind == "step":
            try:
                i = int(a.get("i") or a.get("step") or 0)
            except (TypeError, ValueError):
                return "Error: step needs \"i\" (the step number)"
            status = str(a.get("status") or "done").lower()
            if status not in ("done", "doing", "blocked", "todo", "skip"):
                status = "done"
            res = {}

            def upd(c):
                plan = c.get("plan") or []
                if not 1 <= i <= len(plan):
                    res["err"] = f"Error: no step {i} (the plan has {len(plan)})"
                    return
                plan[i - 1]["status"] = status
                if a.get("note"):
                    plan[i - 1]["note"] = clip(a["note"], 300)
                res["ok"] = f"step {i} {status}: {clip(plan[i - 1]['text'], 120)}"

            mem.update(n, upd, graph=False)
            return res.get("err") or res.get("ok") or "Error: no plan"
        if kind in CODE_ACTIONS:
            dirty_before = repo.dirty()
            try:
                target = os.path.relpath(repo.resolve(path, must_exist=False), repo.root)
            except RepoError:
                target = ""
            users = bool(target) and target in dirty_before and not mem.owns(target, self.mtime(target))
            code = a.get("code") if a.get("code") is not None else a.get("content")
            if kind == "replace":
                msg, rel = repo.replace(path, str(code or ""), symbol=str(a.get("symbol") or a.get("name") or ""),
                                        lines=a.get("lines") or "")
            elif kind == "edit":
                msg, rel = repo.edit(path, str(a.get("old") or ""), str(a.get("new") or ""))
            elif kind == "insert":
                msg, rel = repo.insert(path, str(code or ""), str(a.get("after") or "end"))
            else:
                msg, rel = repo.write(path, str(a.get("content") or a.get("code") or ""))
            if "unchanged" not in msg and "no change" not in msg:
                self.changed(n, rel, st, users and rel == target)
                if st.fail is not None:
                    st.since_fail.append(self.action_label(kind, a))
            return msg
        if kind == "run":
            cmd = str(a.get("cmd") or a.get("command") or "").strip()
            if not cmd:
                return "Error: run needs \"cmd\""
            if not self.allowed(cmd, "run"):
                return "System: denied — the user chose not to run this. Do without it, or ask how they want it."
            rc, outp, secs = self.run_cmd(n, "run", cmd, args.run_timeout)
            return f"$ {cmd}\n(exit {rc}, {secs:.1f}s)\n{clip_mid(outp, args.max_output - 200) or '(no output)'}"
        if kind == "test":
            return self.do_test(n, st, str(a.get("cmd") or a.get("command") or "").strip())
        if kind == "diff":
            return repo.diff(path, limit=args.max_output - 200)
        if kind == "learn":
            text = str(a.get("text") or a.get("lesson") or "").strip()
            if not text:
                return "Error: learn needs \"text\""
            g = mem.lesson(n, text, "lesson", st.k)
            st.lessons += 1
            return f"lesson kept ({g.rsplit(':', 1)[-1]}): later iterations and objectives will see it"
        if kind == "note":
            text = str(a.get("text") or a.get("fact") or "").strip()
            if not text:
                return "Error: note needs \"text\""
            g = mem.fact(n, text, st.k)
            return f"fact kept ({g.rsplit(':', 1)[-1]})"
        if kind == "describe":
            text = str(a.get("text") or a.get("summary") or "").strip()
            full = repo.resolve(path)
            rel = os.path.relpath(full, repo.root)
            mem.describe_file(rel, text, lang_of(rel))
            return f"{rel}: described"
        if kind == "recall":
            q = str(a.get("query") or a.get("text") or "").strip()
            hits = mem.recall(q, n, k=8)
            if not hits:
                return f"nothing recalled for {q!r}"
            for h in hits[:3]:
                mem.relate(n, h["gid"], 0.5, "asked")
            return "\n".join(f"- {clip(h['line'], 300)} ({h['why']})" for h in hits)
        return f"Error: unknown action {kind}"

    def run_cmd(self, n: int, kind: str, cmd: str, timeout: int):
        """A command, live: on_cmd gets {"op": "open"|"out"|"state"|"close", "id", "n", "kind", "cmd", …} as it runs;
        a line the user types meanwhile is its input (submit), Ctrl-C interrupts it (proc.interrupt)."""
        ctl = LiveCmd(cmd, kind, timeout)
        ctl.n = n
        base = {"id": ctl.id, "n": n, "kind": kind, "cmd": cmd}

        def sink(ev):
            try:
                self.on_cmd({**base, **ev})
            except Exception:  # noqa: BLE001 — a display error never stops the command
                pass

        with self.lock:
            self.proc = ctl
        try:
            rc, outp, secs, _note = self.repo.run_live(cmd, timeout, ctl, sink)
        finally:
            with self.lock:
                self.proc = None
        return rc, outp, secs

    def print_cmd(self, ev: dict):
        """on_cmd of the terminal shell: the output as dim lines in a box."""
        op = ev.get("op")
        if op == "open":
            self.say(f"   ╭─ $ {ev.get('cmd')}", "dim")
        elif op == "out":
            for ln in ev.get("lines") or []:
                self.say(f"   │ {ln}", "dim")
        elif op == "close":
            rc = ev.get("rc")
            self.say(f"   ╰─ {'✔' if rc == 0 else '✘'} exit {rc} · {float(ev.get('secs') or 0):.1f}s"
                     + (f" · {ev['note']}" if ev.get("note") else ""), "ok" if rc == 0 else "err")

    def do_test(self, n: int, st: IterState, cmd: str = "") -> str:
        mem, repo = self.mem, self.repo
        cmd = (cmd or self.test_cmd(n)).strip()
        if not cmd:
            g = repo.guess_tests()
            return ("Error: no test command yet. " + (
                f"Candidates here: {' | '.join(g)} — run one with {{\"action\":\"test\",\"cmd\":\"...\"}}" if g else
                "None found: write a small test (or a check script) and run it with test + cmd."))
        if not self.allowed(cmd, "test"):
            return "System: denied — the user did not allow this test command; ask which command tests this repo."
        rc, outp, secs = self.run_cmd(n, "test", cmd, self.args.test_timeout)
        ok = rc == 0
        summary = test_summary(outp, rc)
        st.tests += 1
        st.last_ok, st.last_summary = ok, summary
        st.edits_since_test = False
        st.phase = "TEST"

        def upd(c):
            c["test_cmd"] = cmd
            c["untested"] = False
            c["tests"] = {"cmd": cmd, "ok": ok, "rc": rc, "summary": summary, "it": st.k, "ts": utc_now()}
            c["test_log"] = (c.get("test_log") or [])[-11:] + [f"i{st.k}{'✔' if ok else '✘'}"]

        mem.update(n, upd)
        if not mem.state.get("test_cmd") or ok:
            mem.state["test_cmd"] = cmd
            mem.save_state()
        mem.test_ran(n, cmd, ok, summary)
        self.say(f"   ⚗ {cmd}: {'PASS' if ok else 'FAIL'} — {clip(summary, 160)}", "ok" if ok else "err")
        if not ok:
            if st.fail is None:
                st.fail = {"cmd": cmd, "summary": summary, "lessons": st.lessons}
                st.since_fail = []
        elif st.fail is not None:
            if st.lessons == st.fail["lessons"] and st.since_fail:  # fixed, and the model kept no lesson: keep one
                text = (f"`{st.fail['cmd']}` failed ({clip(st.fail['summary'], 220)}); it passed after: "
                        f"{'; '.join(st.since_fail[-3:])}")
                mem.lesson(n, text, "fixed", st.k)
                st.lessons += 1
                self.say(f"   ✎ lesson kept: {clip(text, 160)}", "warn")
            st.fail = None
        return (f"$ {cmd}\n{'PASS' if ok else 'FAIL'} (exit {rc}, {secs:.1f}s): {summary}\n" +
                clip_mid(outp, self.args.max_output - 300))

    # ----- the end of an iteration
    def default_next(self, n: int, st: IterState) -> str:
        c = self.mem.card(n)
        if st.last_ok is False:
            return f"fix the failing test ({clip(st.last_summary, 160)})"
        for i, s in enumerate(c.get("plan") or [], 1):
            if s.get("status") in ("todo", "doing", "blocked"):
                return f"plan step {i}: {s.get('text')}"
        if st.edits_since_test:
            return "test the last changes"
        if st.last_label:
            return f"continue after `{st.last_label}` (iteration {st.k} ended there)"
        return "continue where the last actions left off"

    def finish(self, n: int, k: int, end: str, out: dict, st: IterState):
        mem, repo, args = self.mem, self.repo, self.args
        req = str(out.get("status") or "").lower()
        progress = str(out.get("progress") or out.get("reply") or "").strip()
        nxt = str(out.get("next") or "").strip()
        if nxt.lower() in ("none", "nothing", "n/a", "-", "done", "finished", "null"):
            nxt = ""
        lessons = out.get("lessons") or []
        if isinstance(lessons, str):
            lessons = [lessons]
        for ls in lessons:
            if str(ls).strip():
                mem.lesson(n, str(ls).strip(), "lesson", k)
                st.lessons += 1
        achieved = end == "done" and req in ("achieved", "done", "complete", "completed", "finished", "success")
        tcmd = self.test_cmd(n)
        c0 = mem.card(n)
        untested = bool(c0.get("untested"))
        last_fail = (c0.get("tests") or {}).get("ok") is False
        if achieved and tcmd and (untested or last_fail) and not self.cancel.is_set():
            self.say("   ⚗ checking “achieved” with the tests", "dim")
            try:
                self.do_test(n, st)
            except Cancelled:
                pass
            if st.last_ok is False:
                achieved = False
                nxt = nxt or f"fix the failing test ({clip(st.last_summary, 160)})"
        if st.last_ok is False and st.lessons == 0:
            mem.lesson(n, f"iteration {k}: `{tcmd}` failed — {st.last_summary}", "failure", k)
        if end == "turns":
            progress = progress or f"ran out of turns after {st.last_label or 'nothing'}"
        elif end == "loop":
            progress = progress or "the model kept repeating one action"
        elif end in ("preempted", "cancel"):
            progress = progress or f"stopped by the user after {st.last_label or 'the start'}"
        elif end == "llm":
            progress = f"the LLM stopped answering ({line1(progress, 100)})"
        if not achieved and not nxt and end in ("preempted", "cancel", "llm"):
            prev_next = (mem.card(n).get("next") or "").split(" (iteration ")[0]
            if prev_next and not st.files and st.last_ok is None:  # stopped before anything changed: keep the thread
                nxt = prev_next + (f" (iteration {k} stopped after `{st.last_label}`)" if st.last_label else "")
        if not achieved and not nxt:
            nxt = self.default_next(n, st)
        # commit what passes
        commit = ""
        c = mem.card(n)
        c_ok = (c.get("tests") or {}).get("ok") is True and not c.get("untested")
        can = c_ok or (achieved and not tcmd)
        if args.commit and can and end not in ("preempted", "cancel"):
            dirty = repo.dirty()
            files = [f for f in (c.get("files") or []) if f in dirty and f not in (c.get("user_dirty") or [])]
            if files:
                msg = f"singletron o{n}.{k}: {c.get('title')}\n\n{clip(progress, 600)}"
                ok, res = repo.commit(files, msg)
                if ok:
                    commit = res
                    self.say(f"   ⎇ committed {res}: {', '.join(files[:6])}", "ok")
                else:
                    self.say(f"   ⎇ not committed: {res}", "warn")
            skipped = [f for f in (c.get("user_dirty") or []) if f in dirty]
            if skipped:
                self.say(f"   ⎇ left uncommitted (they had your changes before): {', '.join(skipped)}", "warn")
        snap = self.env_snapshot()
        head = repo.head()
        cont = not achieved and end in ("done", "turns", "loop")

        def upd(cc):
            cc.setdefault("progress", []).append(f"i{k}: {clip(progress, 600)}")
            cc["progress"] = cc["progress"][-30:]
            cc["next"] = "" if achieved else nxt
            if commit:
                cc.setdefault("commits", []).append({"sha": commit, "it": k, "ts": utc_now()})
            cc["seen_head"], cc["seen_dirty"] = head, snap
            if achieved:
                cc["status"], cc["auto_left"] = "done", 0
                for s in cc.get("plan") or []:
                    if s.get("status") in ("todo", "doing"):
                        s["status"] = "done"
            elif end in ("preempted", "cancel", "llm"):
                cc["status"] = "paused"
                if end == "cancel":
                    cc["auto_left"] = 0
            else:
                left = int(cc.get("auto_left") or 0)
                if left > 0:
                    cc["auto_left"] = left - 1
                    cc["status"] = "open"
                else:
                    cc["status"] = "paused"

        c = mem.update(n, upd)
        tests = "none" if st.last_ok is None else ("pass" if st.last_ok else "fail")
        mem.iteration(n, k, end=end, ended=utc_now(), turns=st.turn, tests=tests, progress=clip(progress, 600),
                      next=clip(nxt, 400), files=st.files[:20], commit=commit, rejects=st.rejects)
        mem.trace(n, {"k": "end", "it": k, "end": end, "progress": progress, "next": nxt, "tests": tests,
                      "commit": commit})
        if achieved:
            self.say(f" ✔ o{n} achieved (iteration {k}) ", "done")
            self.say(f"   {clip(progress, 400)}", "ok")
            return
        self.say(f"   ◇ o{n} iteration {k} ({end}): {clip(progress, 300)}", "say")
        self.say(f"   ➜ next: {clip(nxt, 300)}", "move")
        if end == "preempted":
            return
        if end == "cancel":
            self.say(f"⏸ o{n} paused — type to steer and continue, ===c to continue as it is", "warn")
            return
        if end == "llm":
            self.say(f"⚡ the LLM stopped answering: o{n} paused (===c when it is back)", "warn")
            return
        if cont and c.get("status") == "open":
            with self.lock:
                if not self.quit and not any(j[0] == "new" for j in self.jobs):
                    self.jobs.append(("iterate", n, "auto"))
                    self.cv.notify_all()
            self.say(f"⟳ next iteration of o{n} ({int(c.get('auto_left') or 0)} more on its own after it; ===x stops)",
                     "move")
        else:
            self.say(f"⏸ o{n} paused after {args.iterations} iteration{'s' if args.iterations != 1 else ''} — type to "
                     f"steer and continue, ===c to continue as it is", "warn")

    # ----- the context of an iteration
    def focus_files(self, c: dict) -> List[str]:
        files = self.repo.files()
        text = " ".join([c.get("request") or "", c.get("objective") or "", c.get("next") or ""] +
                        [s.get("text", "") for s in c.get("plan") or []] +
                        [s.get("text", "") for s in (c.get("steer") or [])[-4:]])
        out = list(c.get("files") or []) + list(c.get("mentioned") or []) + self.mentioned(text, files)
        for ln in c.get("links") or []:
            if ln.get("kind") == "file":
                p = self.mem.graph.get(ln["gid"]).get("path")
                if p:
                    out.append(p)
        return list(dict.fromkeys(out))

    def context(self, n: int, k: int, turns: int, env: str, limit: int) -> str:
        mem = self.mem
        c = mem.card(n)
        parts: List[list] = []
        focus = self.focus_files(c)
        map_limit = self.args.map_chars
        parts.append(["repo", "[REPO]\n" + self.repo.map_text(focus, mem.summaries(), map_limit)])
        links = []
        aligned = {mem.og(x.get("n")) for x in (c.get("aligned") or {}).get("with") or []}
        for ln in (c.get("links") or [])[:10]:
            if ln.get("kind") == "file" or ln.get("gid") in aligned:
                continue  # files linked from the graph are in the map's focus; aligned objectives are in [ALIGN]
            g = ln["gid"]
            line = mem.describe(g) if g in mem.graph.m.nodes else ln.get("line")
            links.append(f" - {clip(line, 240)}")
        if links:
            parts.append(["links", "[LINKS] from the graph: past objectives, lessons, facts (recall for more)\n" +
                          "\n".join(links)])
        tail = c.get("tail")
        if tail and mem.exists(tail):
            tc = mem.card(tail)
            parts.append(["tail", f"[TAIL] this objective came after o{tail} \"{clip(tc.get('title'), 70)}\" "
                                  f"({tc.get('status')}): {clip((tc.get('progress') or ['-'])[-1], 300)}"])
        al = c.get("aligned") or {}
        if al.get("with") or al.get("user_commits"):
            rows = []
            for x in al.get("with") or []:
                rows.append(f" - o{x['n']} \"{clip(x.get('title'), 70)}\" ({x.get('status')}"
                            + (f", tests {x['tests']}" if x.get("tests") else "") + f"): {'; '.join(x.get('why') or [])}"
                            + (f" — objective: {clip(x.get('objective'), 200)}" if x.get("objective") else "")
                            + (f" — progress: {clip(x.get('progress'), 200)}" if x.get("progress") else ""))
            for u in al.get("user_commits") or []:
                rows.append(f" - commit {u.get('sha')} \"{u.get('subject')}\" by the user: {', '.join(u.get('files') or [])}")
            parts.append(["align", f"[ALIGN] since o{n} was last worked on ({when(al.get('since'))}) other work changed "
                                   "this repository around it. Keep your work consistent with theirs: do not undo it, "
                                   "re-read a shared file before you change it, keep their tests passing.\n" +
                          "\n".join(rows)])
        own = (c.get("lessons") or [])[-8:]
        if own:
            parts.append(["lessons", "[LESSONS] learned on this objective, latest last\n" +
                          "\n".join(f" - (i{x.get('it')}) {clip(x.get('text'), 300)}" for x in own)])
        found = sorted(((g, p) for g, p in mem.graph.m.nodes.items() if p.get("_k") == "fact" and p.get("n") == n),
                       key=lambda gp: int(re.sub(r"\D", "", gp[0].rsplit(":", 1)[-1]) or 0))[-6:]
        if found:
            parts.append(["found", "[FOUND] facts recorded on this objective\n" +
                          "\n".join(f" - {clip(p.get('text'), 300)}" for _, p in found)])
        t = c.get("tests") or {}
        tcmd = self.test_cmd(n)
        if t:
            parts.append(["tests", f"[TESTS] `{t.get('cmd')}`: last {'PASS' if t.get('ok') else 'FAIL'} "
                                   f"(iteration {t.get('it')}): {clip(t.get('summary'), 300)} · history: "
                                   f"{' '.join(c.get('test_log') or [])}"])
        elif tcmd:
            parts.append(["tests", f"[TESTS] `{tcmd}` (this repo's test command; not run for this objective yet)"])
        else:
            g = self.repo.guess_tests()
            parts.append(["tests", "[TESTS] no test command yet" + (f" — candidates: {' | '.join(g)}" if g else
                                                                     " and none found: add a test or a check")])
        dirty = self.repo.dirty()
        gl = f"[GIT] {self.repo.branch()} @{self.repo.head() or '-'}"
        if dirty:
            gl += " · uncommitted: " + ", ".join(f"{p} ({s.strip()})" for p, s in list(dirty.items())[:12])
        if c.get("commits"):
            gl += " · your commits: " + ", ".join(f"{x['sha']} (i{x['it']})" for x in c["commits"][-4:])
        parts.append(["git", gl])
        if env:
            parts.append(["env", f"[ENV] since the last iteration: {env}"])
        if c.get("progress"):
            parts.append(["progress", "[PROGRESS] latest last\n" +
                          "\n".join(" - " + clip(p, 400) for p in c["progress"][-5:])])
        plan = c.get("plan") or []
        if plan:
            parts.append(["plan", "[PLAN]\n" + "\n".join(
                f" {i}. [{s.get('status')}] {s.get('text')}" + (f" — {clip(s.get('note'), 140)}" if s.get("note")
                                                                else "")
                for i, s in enumerate(plan, 1))])
        said = (c.get("steer") or [])[-5:]
        if said:
            parts.append(["said", "[USER SAID] steering and answers, latest last\n" +
                          "\n".join(f" - ({s.get('kind')}) {clip(s.get('text'), 400)}" for s in said)])
        obj = c.get("objective") or ""
        head = f"[OBJECTIVE o{n}] \"{c.get('title')}\" · iteration {k} · created {when(c.get('created'))}"
        if obj:
            head += "\n" + obj
            if c.get("criteria"):
                head += "\ncriteria:\n" + "\n".join(f" - {x}" for x in c["criteria"])
            if c.get("revisions"):
                head += f"\n(revised {len(c['revisions'])}×; the request below is the user's own words)"
        else:
            head += "\n(not set yet — state it first with objective)"
        parts.append(["objective", head])
        parts.append(["request", "[REQUEST] the user's words\n" + clip(c.get("request"), 3000)])
        if k > 1:
            last = self.last_turns(n, k - 1)
            if last:
                parts.append(["last", f"[LAST TURNS] how iteration {k - 1} ended\n" + "\n".join(last)])
        if c.get("next") and k > 1:
            parts.append(["next", f"[NEXT] prepared by iteration {k - 1}: {c['next']}"])
        fu = c.get("follow_up") or {}
        if fu.get("it") == k and fu.get("text"):
            parts.append(["follow", f"[FOLLOW-UP] o{n} was achieved; the user now asks for more:\n{clip(fu['text'], 2000)}"
                                    "\nRevise the objective to include it (objective: text and criteria), plan the new "
                                    "work, build it and test it — keeping what was achieved working."])
        if fu.get("it") == k and fu.get("text"):
            start = "the follow-up request: revise the objective (objective), then plan, build and test."
        elif k == 1 and not obj:
            start = ("set the objective (objective, with testable criteria); ask only if something essential is "
                     "missing; then plan, build and test.")
        else:
            start = c.get("next") or self.default_next(n, IterState(k, turns))
        parts.append(["go", f"[ITERATION {k}] {turns} turns: PLAN → BUILD → TEST. Start: {start}"])
        text = "\n\n".join(p[1] for p in parts)
        if len(text) > limit:  # the map gives way first, then the links, then the middle
            over = len(text) - limit
            parts[0][1] = "[REPO]\n" + self.repo.map_text(focus, mem.summaries(), max(600, map_limit - over - 200))
            text = "\n\n".join(p[1] for p in parts)
        if len(text) > limit:
            parts = [p for p in parts if p[0] not in ("links", "tail", "last")]
            text = "\n\n".join(p[1] for p in parts)
        if len(text) > limit:
            tail_txt = "\n\n".join(p[1] for p in parts[-4:])
            head_txt = "\n\n".join(p[1] for p in parts[:-4])
            text = head_txt[: max(500, limit - len(tail_txt) - 40)] + " …(cut)\n\n" + tail_txt
        return text

    def last_turns(self, n: int, k: int, limit: int = 6) -> List[str]:
        """The last actions of iteration k and their results, from the trace."""
        rows = []
        for rec in tg.read_jsonl(os.path.join(self.mem.odir(n), "trace.jsonl")):
            if rec.get("it") != k:
                continue
            if rec.get("k") == "act":
                a = rec.get("a") or {}
                r = str(rec.get("r") or "").split("\n")
                said = r[1] if r[0].startswith("$ ") and len(r) > 1 else r[0]
                rows.append(f" - {self.action_label(str(a.get('action')), a)} → {clip(line1(said), 160)}")
            elif rec.get("k") == "ask":
                rows.append(f" - asked the user: {clip(rec.get('q'), 120)} → {clip(rec.get('a') or '(no answer)', 120)}")
        return rows[-limit:]

    # ----- the shell's commands
    def command(self, t: str):
        cmd, _, rest = t.partition(" ")
        rest = rest.strip()
        mem = self.mem
        cur = mem.current
        if cmd == "===x":
            if self.awaiting_objective:
                self.awaiting_objective = False
                self.say("(no new objective)", "dim")
            if self.busy:
                self.say("✖ stopping after this turn…", "warn")
            self.stop()
        elif cmd == "===c":
            if not cur:
                self.say("no objective yet: type a request", "warn")
            elif self.busy:
                if rest:
                    self.steer.append(rest)
                self.say("it is working on it already" + (" (steering noted)" if rest else ""), "dim")
            else:
                self.continue_(cur, rest)
        elif cmd == "===s":
            self.show_status(int(rest.lstrip("o")) if rest.lstrip("o").isdigit() else cur)
        elif cmd == "===l":
            self.list_objectives()
        elif cmd == "===g":
            if rest.lstrip("o").isdigit():
                self.goto(int(rest.lstrip("o")))
            else:
                self.say("===g <n>: go to objective n (===l lists them)", "warn")
        elif cmd == "===t":
            if rest:
                if cur:
                    mem.update(cur, lambda c: c.__setitem__("test_cmd", rest))
                mem.state["test_cmd"] = rest
                if rest not in (mem.state.get("trusted") or []):
                    mem.state.setdefault("trusted", []).append(rest)
                mem.save_state()
                self.say(f"test command: {rest} (trusted)", "ok")
            else:
                tc = self.test_cmd(cur) if cur else mem.state.get("test_cmd")
                self.say(f"test command: {tc or '(none yet)'} · candidates: "
                         f"{' | '.join(self.repo.guess_tests()) or '-'}")
        elif cmd == "===r":
            hits = mem.recall(rest or (mem.card(cur).get("request") if cur else ""), cur, k=10)
            if not hits:
                self.say("nothing recalled", "dim")
            for h in hits:
                self.say(f" · {clip(h['line'], 170)}  ({h['why']})", "move")
        elif cmd == "===i":
            if rest.isdigit() and int(rest) > 0:
                self.args.iterations = int(rest)
            self.say(f"iterations per prompt: {self.args.iterations}")
        elif cmd == "===n":
            if rest.isdigit() and int(rest) >= 3:
                self.args.turns = int(rest)
            self.say(f"turns per iteration: {self.args.turns} (from the next iteration)")
        elif cmd == "===k":
            self.llm.think = not self.llm.think
            self.say(f"LLM thinking {'on' if self.llm.think else 'off'}")
        elif cmd == "===y":
            self.auto_yes = not self.auto_yes
            self.say(f"auto-approve {'ON: commands run without asking' if self.auto_yes else 'off'}",
                     "warn" if self.auto_yes else "plain")
        elif cmd == "===d":
            self.say(self.repo.diff(stat=True))
        elif cmd == "===m":
            self.say(mem.graph.sync())
        elif cmd in ("===h", "===?"):
            self.say(HELP)
        else:
            self.say(f"unknown command {cmd} (===h for help)", "warn")

    def show_status(self, n: Optional[int]):
        mem = self.mem
        if not n or not mem.exists(n):
            self.say("no objective yet: type a request" if not n else f"no objective o{n}", "warn")
            return
        c = mem.card(n)
        k = int(c.get("iterations") or 0)
        self.say(f" o{n} \"{c.get('title')}\" · {c.get('status')} · {k} iteration{'s' if k != 1 else ''}"
                 + (f" · tail o{c['tail']}" if c.get("tail") else "") + f" · created {when(c.get('created'))} ", "obj")
        if c.get("objective"):
            self.say(f"objective: {c['objective']}", "say")
            for x in c.get("criteria") or []:
                self.say(f"  ✓? {x}", "dim")
        else:
            self.say(f"request: {clip(c.get('request'), 400)}", "say")
        for i, s in enumerate(c.get("plan") or [], 1):
            mark = {"done": "✔", "doing": "●", "todo": "○", "blocked": "✘", "skip": "–"}.get(s.get("status"), "·")
            self.say(f"  {mark} {i}. {clip(s.get('text'), 140)}", "dim")
        for p in (c.get("progress") or [])[-4:]:
            self.say(f"  ▸ {clip(p, 200)}")
        if c.get("next"):
            self.say(f"  ➜ next: {clip(c['next'], 200)}", "move")
        t = c.get("tests") or {}
        if t:
            self.say(f"  ⚗ `{t.get('cmd')}` {'PASS' if t.get('ok') else 'FAIL'}: {clip(t.get('summary'), 140)} · "
                     f"{' '.join(c.get('test_log') or [])}", "ok" if t.get("ok") else "err")
        for x in (c.get("lessons") or [])[-4:]:
            self.say(f"  ✎ {clip(x.get('text'), 160)}", "warn")
        for ln in (c.get("links") or [])[:4]:
            self.say(f"  ⤳ {clip(ln.get('line'), 160)}", "dim")
        if c.get("files"):
            self.say(f"  files: {', '.join(c['files'][:10])}" +
                     (f" · commits: {', '.join(x['sha'] for x in c.get('commits') or [])}" if c.get("commits") else ""),
                     "dim")

    def list_objectives(self):
        cards = self.mem.cards()
        if not cards:
            self.say("no objectives yet", "dim")
        cur = self.mem.current
        for c in cards[-25:]:
            mark = "▶" if c.get("n") == cur else " "
            t = c.get("tests") or {}
            ts = "" if not t else (" ✔" if t.get("ok") else " ✘")
            self.say(f" {mark} o{c['n']:<3} {c.get('status', '?'):<8} it {c.get('iterations', 0):<2}{ts:2} "
                     f"{clip(c.get('title'), 70)}" + (f"  ← o{c['tail']}" if c.get("tail") else ""),
                     "plain" if c.get("n") != cur else "say")

    def toolbar(self) -> str:
        cy = dict(self.cyc)
        cur = self.mem.current
        g = self.mem.graph.state()
        llm = self.llm.label() if self.llm.model else f"no LLM :{self.llm.port}"
        if cy:
            s = (f" o{cy['n']} {clip(cy.get('title'), 28)} │ it {cy['k']} · turn {cy['turn']}/{cy['turns']} · "
                 f"{cy['phase']}")
            if cy.get("streaming"):
                s += f" · {'💭' if cy['streaming'] == 'think' else '✍'} {cy.get('chars', 0)}"
        elif cur and self.mem.exists(cur):
            c = self.mem.card(cur)
            k = int(c.get("iterations") or 0)
            s = f" o{cur} {clip(c.get('title'), 34)} │ {c.get('status')} · {k} iteration{'s' if k != 1 else ''}"
        else:
            s = " no objective yet"
        if self.pending:
            s += " │ ❓ waiting for you"
        return f"{s} │ ⚡ {llm}{' 💭' if self.llm.think else ''} │ graph {g}{' │ auto-yes' if self.auto_yes else ''} "


def autopilot_allows() -> bool:
    try:
        import yaml
        data = yaml.safe_load(open(os.path.expanduser("~/echo-home/autopilot.yaml"))) or {}
        v = (data.get("singletron") or {}).get("allow")
        return v is True or str(v).lower() in ("yes", "true", "on")
    except Exception:
        return False


# ---------------------------------------------------------------- the shell
class Console:
    """prompt_toolkit: output scrolls above the prompt; the toolbar shows where the team is."""

    def __init__(self, team_ref, history: str):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
        from prompt_toolkit.completion import WordCompleter
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.styles import Style
        self.team_ref = team_ref
        self.style = Style.from_dict({
            "llm": "bg:#408175 fg:#89D7B7 bold", "obj": "bg:#B9D175 fg:#000000 bold",
            "ask": "bg:#C678DD fg:#000000 bold", "prompt": "bg:#000000 fg:#89D7B7", "ws": "bg:#89D7B7 fg:#89D7B7",
            "bottom-toolbar": "bg:#1c1c1c fg:#8a8a8a noreverse"})
        cmds = ["====", "===c", "===x", "===s", "===l", "===g", "===t", "===r", "===i", "===n", "===k", "===y",
                "===d", "===m", "===h", "exit"]
        self.session = PromptSession(history=FileHistory(history), auto_suggest=AutoSuggestFromHistory(),
                                     completer=WordCompleter(cmds, ignore_case=True, sentence=True),
                                     multiline=Condition(lambda: not self.answering()),
                                     bottom_toolbar=lambda: self.team_ref().toolbar() if self.team_ref() else "",
                                     refresh_interval=0.5)

    def answering(self) -> bool:
        t = self.team_ref()
        return bool(t and t.pending)

    def out(self, text: str, col: str = "plain"):
        if col == "bell":
            try:
                self.session.app.invalidate()
            except Exception:
                pass
            return
        c = COL.get(col, "")
        print(f"{c}{text}{RESET}" if c else text, flush=True)

    def message(self):
        t = self.team_ref()
        if t and t.pending:
            kind = t.pending["kind"]
            return [("class:ask", " APPROVE y/n/a " if kind == "approve" else " ANSWER "), ("class:ws", " ")]
        if t and t.awaiting_objective:
            return [("class:obj", " NEW OBJECTIVE "), ("class:ws", " ")]
        cur = t.mem.current if t else None
        label = f" o{cur} " if cur else " - "
        return [("class:llm", " SINGLETRON "), ("class:prompt", f" {t.repo.name if t else ''}{label}"),
                ("class:ws", " ")]

    def loop(self, team: "Team"):
        from prompt_toolkit.patch_stdout import patch_stdout
        with patch_stdout(raw=True):
            while True:
                try:
                    text = self.session.prompt(self.message, style=self.style)
                except KeyboardInterrupt:
                    if team.proc is not None:
                        team.proc.interrupt()
                        continue
                    if team.busy or team.pending:
                        team.submit("===x")
                        continue
                    break
                except EOFError:
                    break
                if text.strip().lower() in ("exit", "quit", ":q"):
                    break
                team.submit(text)
            if team.busy:
                print("… saving where the work stands", flush=True)
            team.shutdown()


class Batch:
    """stdin is not a terminal: each line is one input, fed when the team is idle or waiting for an answer."""

    def __init__(self, color: bool):
        self.color = color

    def out(self, text: str, col: str = "plain"):
        if col == "bell":
            return
        c = COL.get(col, "") if self.color else ""
        print(f"{c}{text}{RESET}" if c else text, flush=True)

    @staticmethod
    def wait_ready(team: "Team"):
        while not (team.idle() or team.pending):
            time.sleep(0.1)

    def loop(self, team: "Team"):
        for line in sys.stdin:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            self.wait_ready(team)
            if line.strip().lower() in ("exit", "quit"):
                break
            self.out(f"» {line}", "dim")
            team.submit(line.replace("\\n", "\n"))
            time.sleep(0.3)
        while not team.idle():
            p = team.pending
            if p and not p["event"].is_set():
                self.out("» (no more input: no answer)", "dim")
                p["answer"] = None
                p["event"].set()
            time.sleep(0.2)
        team.shutdown()


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=f"singletron {VERSION}: an SDLC team for one git folder")
    ap.add_argument("path", nargs="?", default=None, help="a folder or file inside the git repository (default: .)")
    ap.add_argument("-f", "--script", "--file", dest="file", default=None,
                    help="a file to focus on (as in singletron 2): its git folder is the workspace")
    ap.add_argument("-C", "--repo", default=None, help="the git folder (same as PATH)")
    ap.add_argument("--host", default=os.getenv("HOST", "localhost"), help="LLM server host")
    ap.add_argument("--port", default=os.getenv("PORT", "8080"), help="LLM server port (first of a comma list)")
    ap.add_argument("--turns", type=int, default=12, help="turns per iteration (default 12)")
    ap.add_argument("--iterations", type=int, default=4, help="iterations per prompt before pausing (default 4)")
    ap.add_argument("--no-think", action="store_true", help="LLM thinking off")
    ap.add_argument("--max-tokens", type=int, default=3000, help="answer cap per turn (+ thinking room)")
    ap.add_argument("--max-prompt", type=int, default=40000, help="prompt chars at most (fitted to n_ctx)")
    ap.add_argument("--map-chars", type=int, default=5000, help="repo map chars in the context")
    ap.add_argument("--max-read", type=int, default=6000, help="chars of a read")
    ap.add_argument("--max-output", type=int, default=3500, help="chars of a result shown to the LLM")
    ap.add_argument("--links", type=int, default=8, help="links fetched from the graph per objective")
    ap.add_argument("--run-timeout", type=int, default=120, help="seconds for a run command")
    ap.add_argument("--test-timeout", type=int, default=600, help="seconds for a test command")
    ap.add_argument("--no-commit", dest="commit", action="store_false", help="never git commit")
    ap.add_argument("-y", "--yes", action="store_true", help="run every command without asking (autopilot)")
    ap.add_argument("--home", default=None, help=f"memory folder (default <repo>/{HOME_DIR})")
    ap.add_argument("--memgraph", default=tg.DEFAULT_URI, help="bolt URI of Memgraph")
    ap.add_argument("--no-memgraph", action="store_true", help="the journal only (no Memgraph)")
    ap.add_argument("--debug", action="store_true", help="print contexts and raw replies")
    ap.add_argument("--batch", action="store_true", help="read inputs from stdin lines (also when stdin is a pipe)")
    return ap


def open_workspace(args):
    """(repo, mem, llm, home) for parsed args. Raises RepoError when the path is not inside a git folder."""
    where = args.repo or args.path or (os.path.dirname(os.path.abspath(args.file)) if args.file else ".")
    repo = Repo(where)
    home = os.path.abspath(args.home) if args.home else os.path.join(repo.root, HOME_DIR)
    if not args.home:
        repo.exclude_home()
    mem = tg.Memory(home, repo.root, None if args.no_memgraph else args.memgraph)
    mem.ensure_repo(repo.name, dict(repo.langs()))
    port = int(str(args.port).split(",")[0].strip())
    llm = LLM(args.host, port, think=not args.no_think, max_tokens=args.max_tokens)
    cur = mem.current  # it stopped in the middle last time: what was working is paused
    if cur and mem.exists(cur) and mem.card(cur).get("status") in ("working", "waiting"):
        mem.update(cur, lambda c: c.__setitem__("status", "paused"))
    return repo, mem, llm, home


def banner(team: "Team", out, home: str, hint: bool = True):
    repo, mem, llm, args = team.repo, team.mem, team.llm, team.args
    out("==========================================")
    out(f" singletron {VERSION} — plan · build · test")
    out(f" repo   {repo.root} ({repo.branch()} @{repo.head() or '-'})")
    langs = repo.langs()
    out(f" langs  {', '.join(f'{k} {v}' for k, v in langs.most_common(6)) or '-'}")
    out(f" llm    {llm.label() if llm.ready() else f'none at {args.host}:{llm.port} (yet)'}"
        f"{' · thinking' if llm.think else ''}")
    out(f" memory {home} · space {mem.space}")
    out(f" graph  {mem.graph.sync() if mem.graph.mg else 'journal only (--no-memgraph)'}")
    out("==========================================")
    cur = mem.current
    if cur and mem.exists(cur):
        c = mem.card(cur)
        k = int(c.get("iterations") or 0)
        out(f"▶ o{cur} \"{clip(c.get('title'), 70)}\" · {c.get('status')} · {k} iteration{'s' if k != 1 else ''}"
            + (f" · next: {clip(c.get('next'), 120)}" if c.get("next") else ""), "say")
        out("  type to steer and continue it, ===c to continue as it is, ==== for a new objective", "dim")
    elif hint:
        out("Type a request: it becomes the first objective. ===h for help.", "dim")


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        repo, mem, llm, home = open_workspace(args)
    except RepoError as e:
        print(f"✘ {e}", file=sys.stderr)
        return 2
    batch = args.batch or not sys.stdin.isatty()
    holder: Dict[str, Team] = {}
    ui = Batch(sys.stdout.isatty()) if batch else Console(lambda: holder.get("team"), os.path.join(home, "history"))
    team = Team(args, repo, mem, llm, ui.out)
    holder["team"] = team
    if args.file:
        try:
            team.focus_hint = [repo.rel(args.file)]
        except RepoError:
            pass
    banner(team, ui.out, home, hint=not batch)
    team.worker.start()
    ui.loop(team)
    s = llm.stats
    if s["calls"]:
        ui.out(f"LLM: {s['calls']} calls · {s['prompt_chars'] // 1000}k prompt chars · {int(s['secs'])}s", "dim")
    return 0


if __name__ == "__main__":
    sys.exit(main())
