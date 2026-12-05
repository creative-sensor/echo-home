#!/usr/bin/env python
"""
gcat's agent: the repository it works on (Work), the LLM loop (one JSON action per turn), approvals, the rule-based
planner (rebase, merge, pull, switch with a stash, cleanup …) and the plan executor (all at once or step by step,
paused by a conflict, continued after it is resolved, undone as a whole).

A chain of changes is never run blind: the LLM's "plan" action (and every rebase / merge / cherry-pick / reset /
force push / branch -D / history rewrite it wants) becomes a PLAN the user reviews in the PLAN pane — each step with
what it does, its risk, the conflicts git predicts (merge-tree) — and runs only when the user says so.
"""
import collections
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import gcat_core as core
import gcat_git as gg
from gcat_graph import clip, line1, utc_now, when
from gcat_llm import Cancelled, LLMDown, parse_json
from gcat_ops import Ops, Plans, make_step, mask

SYSTEM = """You are gcat, the git operator of ONE repository on the user's machine (details below). You run git and the
GitHub CLI for the user, read before you change, and keep the user from getting lost among branches.
Reply with ONE JSON object per turn, nothing else.

ACTIONS
{"action":"git","args":"log --oneline -8 main..HEAD","why":"…"}       git (without "git"). Reads run at once; a change
    asks the user. No pager, no editor, no prompt: commits need -m "…".
{"action":"plan","title":"…","why":"…","steps":[{"cmd":"git fetch origin","why":"…"},{"cmd":"git rebase origin/main","why":"…"}]}
    a chain of changes for the user to REVIEW in the PLAN pane (steps: git … / gh … commands, or a manual step in
    words). REQUIRED for rebase, merge, cherry-pick, revert, reset to another commit, force push, deleting
    branches, stash drop, clean, history rewrites, and for any 2 or more changes. The request ends there: the user
    runs the plan (or not); a conflict pauses it.
{"action":"find","query":"<sha | path | branch | words | -S text>"}  where a commit / file / branch stands against main
{"action":"gh","args":"pr list --state open"}                         GitHub CLI (without "gh"); reads run, changes ask
{"action":"resolve","path":"…","how":"ours|theirs|union|mark"}        one conflicted file (in a rebase "ours" is the new
    base and "theirs" is the commit being replayed); mark = you checked it has no conflict markers left
{"action":"note","text":"…","about":"<path or empty>"}               remember a fact about this repo / branch
{"action":"undo","op":12}                                             put the repository back as before op 12 (asks)
{"action":"ask","text":"…"}                                           a question to the user
{"action":"answer","text":"…","next":"…"}                             the final answer; ends the request

RULES
- The current branch is your context ([BRANCH]); [STATUS] is the state of the work tree right now.
- Never rewrite main/master or a published branch without a plan; use --force-with-lease, never --force.
- Every change is snapshotted and undoable (gcat's op log), and .git is backed up daily: say so when safety matters.
- Use the repository's conventions ([KNOW]: commit style, branch names, merge style).
- Names exactly as git prints them. Short answers. You have @TURNS turns."""

RESULT_CAP = 2600


def add_user(messages: List[Dict], text: str):
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n" + text
    else:
        messages.append({"role": "user", "content": text})


def parse_action(raw: str) -> Optional[Dict]:
    a = parse_json(raw)
    if not a:
        return None
    if "action" not in a:
        for k in ("git", "plan", "find", "gh", "answer", "ask", "note", "undo", "resolve"):
            if k in a:
                a["action"] = k
                if isinstance(a[k], str) and k in ("git", "gh"):
                    a["args"] = a[k]
                break
    a["action"] = str(a.get("action") or "").strip().lower()
    return a


# ---------------------------------------------------------------- the repository being worked on
class Work:
    def __init__(self, mem: core.Memory, path: str, args, gh, say, on_change, on_branch, ask):
        self.mem = mem
        self.repo = gg.Repo(path, token_env=gh.git_env())
        self.key = self.repo.key
        self.rdir = mem.rdir(self.key)
        mem.touch_repo(self.repo)
        self.ops = Ops(self.repo, self.rdir, args, say, on_change, on_branch, ask)
        self.plans = Plans(self.rdir)
        self.branch = self.repo.context_branch()
        self.ops.branch = self.branch
        mem.touch_branch(self.key, self.branch)

    @property
    def name(self) -> str:
        return self.repo.name


# ---------------------------------------------------------------- the agent
class Agent:
    def __init__(self, args, mem: core.Memory, llm, host):
        self.args, self.mem, self.llm, self.host = args, mem, llm, host
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs: collections.deque = collections.deque()
        self.pjobs: collections.deque = collections.deque()
        self.pcv = threading.Condition(threading.Lock())
        self.steer: collections.deque = collections.deque()
        self.cancel = threading.Event()
        self.pcancel = threading.Event()
        self.busy = False
        self.pbusy = ""
        self.quit = False
        self.pending: Optional[Dict] = None
        self.plock = threading.Lock()
        self.plan_wait: Optional[int] = None    # a proposed plan the next y / s / n line answers
        self.last_plan_answer = ""
        self.session_ok: set = set()
        self.auto_yes = bool(getattr(args, "yes", False))
        self.cyc: Dict = {}
        self.worker = threading.Thread(target=self.work, daemon=True, name="gcat-agent")
        self.pworker = threading.Thread(target=self.pwork, daemon=True, name="gcat-plans")

    @property
    def w(self) -> Work:
        return self.host.w

    def say(self, text: str, col: str = "plain", ctx=None):
        self.host.out(text, col, ctx)

    # ----- the user's side
    def submit(self, ctx: str, text: str, origin: str = "user"):
        with self.lock:
            self.jobs.append(("ask", ctx, text, origin))
            self.cv.notify_all()

    def stop(self):
        with self.lock:
            self.jobs.clear()
            if self.busy:
                self.cancel.set()
            p = self.pending
            if p and not p["event"].is_set():
                p["answer"] = None
                p["event"].set()

    def stop_plan(self):
        self.pcancel.set()

    def shutdown(self, wait: float = 10.0):
        self.stop()
        self.pcancel.set()
        with self.lock:
            self.quit = True
            self.cv.notify_all()
        with self.pcv:
            self.pcv.notify_all()
        self.worker.join(wait)
        self.pworker.join(3)

    def answer(self, text: Optional[str]) -> bool:
        p = self.pending
        if p and not p["event"].is_set():
            p["answer"] = text
            p["event"].set()
            return True
        return False

    def wait_user(self, kind: str, text: str, ctx=None, cancel: bool = True) -> Optional[str]:
        with self.plock:
            ev = threading.Event()
            self.pending = {"kind": kind, "text": text, "event": ev, "answer": None, "c": ctx}
            self.host.out("", "bell", ctx)
            try:
                while not ev.wait(0.2):
                    if (cancel and self.cancel.is_set()) or self.quit:
                        raise Cancelled()
                return self.pending["answer"] if self.pending else None
            finally:
                self.pending = None
                self.host.dirty()

    def ask_any(self, kind: str, text: str) -> Optional[str]:
        """A question from any thread (the op engine's undo choice)."""
        self.say(f"❓ {text}", "ask", None)
        try:
            return self.wait_user(kind, text, None, cancel=False)
        except Cancelled:
            return None

    # ----- approvals
    def allowed(self, info: Dict, text: str, ctx, what: str = "git") -> bool:
        if info["level"] == "read":
            return True
        key = self.w.key
        shape = (what + " " + gg.shape(text)) if what == "git" else ("gh " + " ".join(
            a for a in gg.split_cmd(text)[:2]))
        trusted = set((self.mem.state.get("trusted") or {}).get(key) or [])
        if info["level"] == "write" and (self.auto_yes or shape in trusted or shape in self.session_ok):
            return True
        if info["level"] == "danger" and getattr(self.args, "yes_danger", False):
            return True
        tag = "⛔ DANGER" if info["level"] == "danger" else "⚠ change"
        self.say(f"{tag} ({info['why']}): {what} {clip(text, 300)}", "ask", ctx)
        self.say("   [y]es / [n]o" + (" / [a]lways (this kind of command in this repository)"
                                      if info["level"] == "write" else ""), "ask", ctx)
        ans = (self.wait_user("approve", f"{what} {clip(text, 160)}", ctx) or "").strip().lower()
        if ans in ("a", "always") and info["level"] == "write":
            self.mem.state.setdefault("trusted", {}).setdefault(key, []).append(shape)
            self.mem.save_state()
            return True
        if ans in ("y", "yes", "ok", "sure"):
            self.session_ok.add(shape)
            return True
        return False

    # ----- workers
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
            try:
                if job[0] == "ask":
                    self.run_request(job[1], job[2], job[3])
            except Cancelled:
                self.say("✖ stopped", "warn", job[1])
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {line1(e, 300)}", "err", job[1])
                if getattr(self.args, "debug", False):
                    import traceback
                    self.say(traceback.format_exc(), "dim", job[1])
            finally:
                with self.lock:
                    self.busy = False
                    self.cyc = {}
                self.host.dirty()

    def pwork(self):
        while True:
            with self.pcv:
                while not self.pjobs and not self.quit:
                    self.pcv.wait(0.5)
                if self.quit:
                    return
                job = self.pjobs.popleft()
            self.pcancel.clear()
            try:
                self.plan_job(*job)
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ plan: {type(e).__name__}: {line1(e, 300)}", "err", None)
            finally:
                self.pbusy = ""
                self.host.dirty("plan", "status", "branches", "map")

    def plan_act(self, n: Optional[int], act: str, extra: Optional[Dict] = None):
        with self.pcv:
            self.pjobs.append((n, act, extra or {}))
            self.pcv.notify_all()

    # ================================================================ the LLM loop
    def run_request(self, ctx: str, text: str, origin: str):
        w, mem, args = self.w, self.mem, self.args
        if not self.llm.ready():
            self.say(f"⚡ no LLM answers at {self.llm.host}:{self.llm.port}: gcat's own commands work without it "
                     "(!<git args>, ===h)", "warn", ctx)
            return
        card = mem.card(w.key, ctx)
        k = len(card.get("requests") or []) + int(card.get("archived") or 0) + 1
        mem.update_card(w.key, ctx, lambda c: c.setdefault("requests", []).append(
            {"k": k, "ts": utc_now(), "text": text, "origin": origin, "answer": ""}))
        turns = int(args.turns)
        self.cyc = {"c": ctx, "k": k, "turn": 0, "turns": turns, "act": ""}
        system = SYSTEM.replace("@TURNS", str(turns))
        budget = self.llm.prompt_chars(args.max_prompt)
        context = self.context(ctx, text, max(3000, budget - len(system) - 3000))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": context}]
        mem.trace(w.key, ctx, {"k": "request", "rk": k, "text": text})
        self.say("", "plain", ctx)
        self.say(f" {w.name} · {ctx} · request {k} · {turns} turns · prompt {len(system) + len(context)} chars · "
                 f"{when(utc_now())} ", "title", ctx)
        if getattr(args, "debug", False):
            self.say(context, "dim", ctx)
        seen: Dict[str, int] = {}
        answer, nxt = "", ""
        for turn in range(1, turns + 1):
            if self.cancel.is_set():
                raise Cancelled()
            self.cyc.update(turn=turn, act="")
            while self.steer:
                s = self.steer.popleft()
                add_user(messages, f"[USER] {s}")
                mem.trace(w.key, ctx, {"k": "steer", "rk": k, "text": s})
            left = turns - turn
            hdr = f"[turn {turn}/{turns}]" + (" LAST TURN: answer now." if left == 0 else "")
            add_user(messages, hdr)
            self.trim(messages, budget)
            self.say(f"── turn {turn}/{turns} ──", "turn", ctx)
            try:
                raw = self.llm.chat(messages, stop=self.cancel.is_set)
            except LLMDown as e:
                self.say(f"⚡ {e}", "err", ctx)
                break
            act = parse_action(raw)
            messages.append({"role": "assistant", "content": (raw or "").strip()[-3000:] or "{}"})
            mem.trace(w.key, ctx, {"k": "turn", "rk": k, "turn": turn, "raw": clip(raw, 3000)})
            if not act or not act.get("action"):
                add_user(messages, 'System: reply with ONE JSON object with "action" (see ACTIONS).')
                self.say("   (unparsable reply; asked again)", "dim", ctx)
                continue
            name = act["action"]
            self.cyc["act"] = name
            sig = json.dumps(act, sort_keys=True)
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] > 1 and name not in ("answer", "ask"):
                add_user(messages, "System: you already did exactly this; its result is above. Do something else or "
                                   "answer.")
                self.say("   (repeated action skipped)", "dim", ctx)
                continue
            if name == "answer":
                answer, nxt = str(act.get("text") or ""), str(act.get("next") or "")
                break
            try:
                result = self.dispatch(ctx, act)
            except Cancelled:
                raise
            except gg.GitError as e:
                result = f"error: {e}"
                self.say(f"   ✘ {line1(e, 300)}", "err", ctx)
            if result is None:     # a plan was proposed: the request ends, the user reviews it
                answer = self.last_plan_answer
                break
            mem.trace(w.key, ctx, {"k": "result", "rk": k, "turn": turn, "text": clip(result, 3000)})
            add_user(messages, f"[RESULT {name}]\n{clip(result, RESULT_CAP)}")
        else:
            answer = answer or "(out of turns)"
        if answer:
            self.say(f"◆ {answer}", "say", ctx)
        if nxt:
            self.say(f"➜ {nxt}", "dim", ctx)

        def fin(c):
            reqs = c.setdefault("requests", [])
            if reqs:
                reqs[-1].update(answer=clip(answer, 1500), next=nxt, done=utc_now())
            keep = int(getattr(args, "keep_requests", 8) or 8)
            if len(reqs) > keep:
                c["archived"] = int(c.get("archived") or 0) + len(reqs) - keep
                c["requests"] = reqs[-keep:]
        mem.update_card(w.key, ctx, fin)

    def trim(self, messages: List[Dict], budget: int):
        total = sum(len(m["content"]) for m in messages)
        i = 2
        while total > budget and i < len(messages) - 2:
            m = messages[i]
            if len(m["content"]) > 400:
                total -= len(m["content"]) - 300
                m["content"] = m["content"][:300] + " …(trimmed)"
            i += 1

    # ----- the prompt
    def context(self, ctx: str, text: str, room: int) -> str:
        w, mem = self.w, self.mem
        repo = w.repo
        parts = [f"[NOW] {when(utc_now())} (UTC)"]
        meta = mem.repo_meta(w.key)
        parts.append(f"[REPO] {repo.name} · {repo.root} · main {repo.main_branch()} ({repo.main_ref()})"
                     + (f" · GitHub {meta.get('github')}" if meta.get("github") else "")
                     + " · remotes: " + ", ".join(f"{k}" for k in (meta.get("remotes") or {})))
        facts = mem.knowledge(w.key)
        order = ["commit_style", "merge_style", "branch_names", "ci", "hooks", "config", "hot_files", "tags", "lfs",
                 "submodules", "worktrees"]
        kn = [facts[k]["text"] for k in order if k in facts]
        kn += [f"({f.get('kind')}) {f['text']}" for f in sorted(
            [f for f in facts.values() if f.get("kind") in ("note", "lesson")],
            key=lambda f: f.get("seen") or "", reverse=True)[:8]]
        if kn:
            parts.append("[KNOW]\n- " + "\n- ".join(clip(x, 260) for x in kn))
        parts.append("[BRANCH] " + self.branch_line(ctx))
        parts.append("[STATUS] " + self.status_text())
        p = w.plans.active()
        if p:
            parts.append("[PLAN] " + self.plan_text(p))
        ops = [o for o in w.ops.ops[-6:]]
        if ops:
            und = w.ops.undone()
            parts.append("[OPS] (op log; undo puts the repository back as before an op)\n" + "\n".join(
                f"#{o['k']} {o.get('by')}: {clip(o.get('cmd'), 100)} on {o.get('branch')}"
                f"{' ✘' if not o.get('ok') else ''}{' (undone)' if o['k'] in und else ''}" for o in ops))
        tr = mem.recent_branches(w.key, 6, exclude=ctx)
        if tr:
            parts.append("[TRAIL] branches you were on, latest first: " + ", ".join(
                f"{b} ({when(t)})" for b, t in tr))
        rec = mem.recall(text, w.key, ctx, 5)
        if rec:
            parts.append("[RECALL]\n" + "\n".join(
                f"- [{d.get('kind')}{'' if d.get('here') else ' · repo ' + str(d.get('name'))}"
                f"{' · ' + str(d.get('branch')) if d.get('branch') else ''}] {clip(d.get('text'), 240)}" for d in rec))
        card = mem.card(w.key, ctx)
        prev = [r for r in (card.get("requests") or [])[:-1] if r.get("answer")][-2:]
        if prev:
            parts.append("[EARLIER ON THIS BRANCH]\n" + "\n".join(
                f"- you: {clip(r.get('text'), 160)} → {clip(r.get('answer'), 260)}" for r in prev))
        if card.get("notes"):
            parts.append("[BRANCH NOTES] " + "; ".join(clip(n, 160) for n in card["notes"][-5:]))
        parts.append(f"[REQUEST] {text}")
        out = "\n".join(parts)
        if len(out) > room:
            head, req = out[: room - len(text) - 200], f"\n[REQUEST] {text}"
            out = head + " …" + req
        return out

    def branch_line(self, ctx: str) -> str:
        w = self.w
        repo = w.repo
        h = repo.head()
        bits = [ctx + (" (HEAD detached)" if h["detached"] else "")]
        try:
            m = repo.map("HEAD")
        except gg.GitError:
            m = {}
        if m.get("upstream"):
            bits.append(f"upstream {m['upstream']} ↑{m.get('up_ahead', 0)} ↓{m.get('up_behind', 0)}")
        elif h.get("branch"):
            bits.append("no upstream (not pushed)")
        if m.get("same"):
            bits.append(f"same commit as {m.get('main')}")
        elif m.get("fork"):
            bits.append(f"vs {m.get('main')}: ↑{m.get('ahead')} ↓{m.get('behind')} · fork {gg.short(m['fork'])}"
                        + (f" ({gg.ago_text((m.get('fork_c') or {}).get('ts'))})" if m.get("fork_c") else ""))
            if m.get("predict"):
                bits.append(f"merging {m.get('main')} would conflict in: {', '.join(m['predict'][:6])}")
        gd = self.host.gh.data or {}
        pr = gd.get("pr") if gd.get("branch") == ctx else None
        if pr:
            bits.append(f"PR #{pr.get('number')} {pr.get('state')} \"{clip(pr.get('title'), 60)}\"")
        card = self.mem.card(w.key, ctx)
        if card.get("purpose"):
            bits.append(f"purpose: {clip(card['purpose'], 160)}")
        return " · ".join(bits)

    def status_text(self) -> str:
        try:
            st = self.w.repo.status()
        except gg.GitError as e:
            return f"(status failed: {e})"
        out = []
        ip = st.get("in_progress") or {}
        if ip.get("op"):
            out.append(f"{ip['op'].upper()} IN PROGRESS" + (f" {ip.get('step')}/{ip.get('total')}" if ip.get("total")
                                                            else "") + (f" onto {ip.get('onto_name')}"
                                                                        if ip.get("onto_name") else ""))
        if st["conflicts"]:
            out.append("CONFLICTS: " + ", ".join(f"{c['path']} ({c['word']})" for c in st["conflicts"][:12]))
        for key, label in (("staged", "staged"), ("unstaged", "not staged")):
            items = st[key]
            if items:
                ns = st["numstat_staged" if key == "staged" else "numstat"]
                out.append(f"{label} {len(items)}: " + ", ".join(
                    f"{e['path']} ({e['word']}{' +' + ns[e['path']][0] + ' −' + ns[e['path']][1] if e['path'] in ns else ''})"
                    for e in items[:10]) + (" …" if len(items) > 10 else ""))
        if st["untracked"]:
            out.append(f"untracked {len(st['untracked'])}: " + ", ".join(e["path"] for e in st["untracked"][:8]))
        if st.get("stash"):
            out.append(f"{st['stash']} stashes")
        return " · ".join(out) or "clean (nothing to commit)"

    def plan_text(self, p: Dict) -> str:
        steps = p.get("steps") or []
        cur = next((i for i, s in enumerate(steps) if s.get("status") not in ("done", "skipped")), len(steps))
        return (f"p{p['n']} \"{p.get('title')}\" {p.get('status')} · step {min(cur + 1, len(steps))}/{len(steps)}: "
                + "; ".join(f"{i + 1}.{'✔' if s.get('status') == 'done' else '⏸' if s.get('status') == 'paused' else '✘' if s.get('status') == 'failed' else '○'} {clip(s.get('cmd'), 70)}"
                            for i, s in enumerate(steps[:10])))

    # ----- actions
    def dispatch(self, ctx: str, act: Dict) -> Optional[str]:
        name = act["action"]
        w = self.w
        why = clip(act.get("why") or "", 200)
        if name == "git":
            args = str(act.get("args") or act.get("cmd") or "").strip()
            if args.startswith("git "):
                args = args[4:]
            if not args:
                return "error: no args"
            info = gg.classify(args)
            self.say(f"⚙ git {clip(args, 200)}" + (f"  — {why}" if why else ""), "act", ctx)
            if info["level"] != "read" and info["complex"]:
                self.say(f"   ⤷ {info['why']}: this goes through a plan you review", "warn", ctx)
                act = {"action": "plan", "title": f"git {clip(args, 60)}", "why": why or info["why"],
                       "steps": [{"cmd": "git " + args, "why": why or info["why"]}]}
                return self.dispatch(ctx, act)
            if not self.allowed(info, args, ctx):
                self.say("   ✋ not run", "warn", ctx)
                return "the user said no: not run"
            res, op = w.ops.run(args, by="gcat", why=why)
            return self.show_res(res, op, ctx)
        if name == "gh":
            args = str(act.get("args") or "").strip()
            if args.startswith("gh "):
                args = args[3:]
            info = self.host.gh.classify(gg.split_cmd(args))
            self.say(f"⚙ gh {clip(args, 200)}" + (f"  — {why}" if why else ""), "act", ctx)
            if not self.allowed(info, args, ctx, "gh"):
                self.say("   ✋ not run", "warn", ctx)
                return "the user said no: not run"
            if info["level"] == "read":
                res = self.host.gh.run(gg.split_cmd(args))
                op = None
            else:
                res, op = w.ops.run(["gh"] + gg.split_cmd(args), by="gcat", why=why, gh=self.host.gh)
            self.host.gh_dirty()
            return self.show_res(res, op, ctx)
        if name == "plan":
            p = self.propose(ctx, str(act.get("title") or "plan"), act.get("steps") or [], "gcat",
                             str(act.get("why") or ""))
            if not p:
                return "error: a plan needs steps: [{\"cmd\":\"git …\",\"why\":\"…\"}, …]"
            self.last_plan_answer = (f"PLAN p{p['n']} \"{p['title']}\" ({len(p['steps'])} steps) is in the PLAN pane for your "
                              "review.")
            return None
        if name == "find":
            q = str(act.get("query") or act.get("q") or "").strip()
            self.say(f"⌕ find {clip(q, 120)}", "act", ctx)
            return self.host.locate(q, ctx, summary=True)
        if name == "resolve":
            return self.resolve(ctx, str(act.get("path") or ""), str(act.get("how") or ""), by="gcat")
        if name == "note":
            text = str(act.get("text") or "").strip()
            if not text:
                return "error: empty note"
            about = str(act.get("about") or "").strip() or None
            self.mem.note(w.key, text, "note", about, ctx)
            self.mem.update_card(w.key, ctx, lambda c: c.setdefault("notes", []).append(clip(text, 300)))
            self.say(f"✎ noted: {clip(text, 200)}", "move", ctx)
            return "noted"
        if name == "undo":
            k = act.get("op")
            k = int(k) if str(k or "").isdigit() else None
            target = w.ops.get(k) if k else w.ops.last_undoable()
            if not target:
                return "error: nothing to undo"
            self.say(f"⟲ undo #{target['k']} ({clip(target.get('cmd'), 80)})", "act", ctx)
            if not self.allowed({"level": "danger", "why": "puts the repository back"}, f"#{target['k']}", ctx,
                                "undo"):
                return "the user said no"
            op = w.ops.undo(target["k"])
            if op.get("cancelled"):
                return "cancelled by the user"
            self.say(f"   ⟲ #{op['k']}: {op.get('out')}", "ok", ctx)
            return f"done: op #{op['k']} undid {op.get('undid')}: {op.get('out')}"
        if name == "ask":
            q = str(act.get("text") or "").strip()
            self.say(f"❓ {q}", "ask", ctx)
            a = self.wait_user("ask", q, ctx)
            return f"the user answered: {a}" if a else "no answer"
        return f"error: unknown action {name!r}"

    def show_res(self, res: gg.Res, op: Optional[Dict], ctx) -> str:
        text = mask(res.text())
        shown = "\n".join(text.split("\n")[:40])
        if text:
            self.say("   " + shown.replace("\n", "\n   ") + (" …" if text.count("\n") >= 40 else ""),
                     "dim" if res.rc == 0 else "err", ctx)
        if op:
            self.say(f"   ✔ op #{op['k']}" + (" (undo: U in STATUS or ===u)" if op.get("changed") else "")
                     if res.rc == 0 else f"   ✘ exit {res.rc} · op #{op['k']}", "ok" if res.rc == 0 else "err", ctx)
        elif res.rc != 0:
            self.say(f"   ✘ exit {res.rc}", "err", ctx)
        return f"exit {res.rc}" + (f" · op #{op['k']}" if op else "") + "\n" + clip(text, RESULT_CAP)

    # ================================================================ conflicts
    def resolve(self, ctx, path: str, how: str, by: str = "you") -> str:
        w = self.w
        repo = w.repo
        path = repo.rel(path)
        how = how.lower().strip()
        stages = {ln.split()[2] for ln in repo.run(["ls-files", "-u", "--", path], net=False).out.splitlines()
                  if len(ln.split()) >= 4}
        if not stages and how != "mark":
            return f"error: {path} is not in conflict"
        if how in ("ours", "o", "theirs", "t"):
            side = "2" if how.startswith("o") else "3"
            word = "--ours" if side == "2" else "--theirs"

            def fn():
                if side in stages:
                    r = repo.run(["checkout", word, "--", path], net=False)
                    if r.rc != 0:
                        raise gg.GitError(r.text())
                    repo.run(["add", "--", path], net=False)
                    return f"{path}: {word[2:]} side kept"
                repo.run(["rm", "-q", "--", path], net=False)
                return f"{path}: deleted ({word[2:]} side has no file)"
            op = w.ops.change(f"resolve {path} ({word[2:]})", by, fn)
        elif how in ("union", "both", "u", "b"):
            def fn():
                tmp = tempfile.mkdtemp(prefix="gcat-merge-")
                files = {}
                for st, name in (("1", "base"), ("2", "ours"), ("3", "theirs")):
                    p = os.path.join(tmp, name)
                    r = repo.run(["show", f":{st}:{path}"], net=False)
                    with open(p, "w", encoding="utf-8", newline="") as f:
                        f.write(r.out if r.rc == 0 else "")
                    files[name] = p
                r = subprocess.run(["git", "merge-file", "-p", "--union", files["ours"], files["base"],
                                    files["theirs"]], capture_output=True, text=True, encoding="utf-8",
                                   errors="replace")
                with open(os.path.join(repo.root, path), "w", encoding="utf-8", newline="") as f:
                    f.write(r.stdout)
                repo.run(["add", "--", path], net=False)
                return f"{path}: both sides kept (union)"
            op = w.ops.change(f"resolve {path} (union)", by, fn)
        elif how in ("mark", "m", "resolved", "add"):
            hunks = repo.conflict_hunks(path)
            if hunks.get("total"):
                return f"error: {path} still has {hunks['total']} conflict regions (<<<<<<< … >>>>>>>)"

            def fn():
                r = repo.run(["add", "--", path], net=False)
                if r.rc != 0:
                    raise gg.GitError(r.text())
                return f"{path}: marked resolved"
            op = w.ops.change(f"resolve {path} (marked)", by, fn)
        else:
            return "error: how = ours | theirs | union | mark"
        self.say(("   ✔ " if op.get("ok") else "   ✘ ") + str(op.get("out")) + f" · op #{op['k']}",
                 "ok" if op.get("ok") else "err", ctx)
        self.mem.graph.node("file", f"{self.mem.rg(w.key)}:file:{path}", path=path)
        self.mem.graph.bump(self.mem.bg(w.key, ctx), "CONFLICTED", f"{self.mem.rg(w.key)}:file:{path}", 1.0, how)
        left = repo.run(["ls-files", "-u"], net=False).out.strip()
        if not left and repo.in_progress().get("op"):
            p = w.plans.active()
            self.say("   ✔ every conflict is resolved: " + (f"c in PLAN continues p{p['n']}" if p and p.get(
                "status") == "paused" else f"===pc continues the {repo.in_progress()['op']}"), "ok", ctx)
        return str(op.get("out"))

    # ================================================================ plans
    def propose(self, ctx: str, title: str, steps, by: str, why: str = "") -> Optional[Dict]:
        w = self.w
        out = []
        for s in steps if isinstance(steps, list) else []:
            if isinstance(s, str):
                s = {"cmd": s}
            if not isinstance(s, dict):
                continue
            cmd = str(s.get("cmd") or s.get("command") or s.get("args") or "").strip()
            if not cmd:
                continue
            if not cmd.startswith(("git ", "gh ")) and re.match(r"^(rebase|merge|push|fetch|pull|switch|checkout|"
                                                               r"commit|reset|branch|stash|cherry-pick|tag|add)\b", cmd):
                cmd = "git " + cmd
            out.append(make_step(cmd, clip(str(s.get("why") or ""), 200), todo=s.get("todo"),
                                 optional=bool(s.get("optional")) or None))
        if not out:
            return None
        self.annotate(out)
        p = w.plans.new(clip(title, 100), out, by, ctx, clip(why, 300))
        self.mem.graph.node("plan", f"{self.mem.rg(w.key)}:p:{p['n']}", n=p["n"], title=p["title"],
                            status="proposed", by=by, steps=" ; ".join(s["cmd"] for s in out)[:600])
        self.mem.graph.edge(self.mem.bg(w.key, ctx), "DID", f"{self.mem.rg(w.key)}:p:{p['n']}")
        self.say(f"◇ PLAN p{p['n']} · {p['title']} · {len(out)} steps — review it in PLAN: a runs all · s one step "
                 "· e edit · x drop (or y / s / n here)", "obj", ctx)
        for i, s in enumerate(out, 1):
            self.say(f"   {i}. {s['cmd']}" + (f"   ⚠ {s['note']}" if s.get("note") else ""),
                     "warn" if s.get("risk") == "danger" else "dim", ctx)
        self.plan_wait = p["n"]
        self.host.plan_shown(p["n"])
        return p

    def annotate(self, steps: List[Dict]):
        """What git predicts for each step: conflicts (merge-tree), a branch that does not exist, a dirty tree."""
        repo = self.w.repo
        cur = repo.context_branch()
        dirty = repo.dirty()
        for s in steps:
            args = gg.split_cmd(s["cmd"])
            if not args or args[0] != "git":
                continue
            sub, rest = gg._sub(args[1:])
            words = [a for a in rest if not a.startswith("-")]
            flags = [a for a in rest if a.startswith("-")]
            try:
                if sub in ("switch", "checkout") and words and not set(flags) & {"-b", "-c", "-B", "-C", "--"}:
                    cur = words[0]
                    if dirty and "stash" not in " ".join(x["cmd"] for x in steps[:steps.index(s)]):
                        s["note"] = "local changes go along (git refuses if they clash)"
                elif sub in ("switch", "checkout") and words:
                    cur = words[-1] if set(flags) & {"-c", "-b", "-C", "-B"} else cur
                elif sub == "stash" and (not words or words[0] in ("push", "save")):
                    dirty = False
                elif sub in ("rebase", "merge") and words and "--abort" not in flags and "--continue" not in flags:
                    other = words[-1] if sub == "merge" else (words[0] if "--onto" not in flags else words[0])
                    if not repo.exists(other):
                        s["note"] = f"{other} does not exist (yet: fetch first?)"
                        continue
                    pred = repo.predict(cur if repo.exists(cur) else "HEAD", other)
                    if pred is None:
                        s["note"] = "conflicts cannot be predicted by this git"
                    elif pred:
                        s["note"] = f"{'≈ ' if sub == 'rebase' else ''}conflicts predicted in: " + ", ".join(pred[:6]) \
                            + (" …" if len(pred) > 6 else "")
                        s["predict"] = pred[:30]
                    else:
                        s["note"] = "no conflict predicted"
                    if dirty:
                        s["note"] += " · the work tree has local changes (stash first?)"
                elif sub == "cherry-pick" and words:
                    oid = repo.oid(words[0])
                    if oid:
                        parent = repo.oid(oid + "^")
                        if parent and repo.version >= (2, 38):
                            r = repo.run(["merge-tree", "--write-tree", "--name-only", "--no-messages",
                                          f"--merge-base={parent}", "HEAD", oid], net=False)
                            if r.rc == 1:
                                s["note"] = "conflicts predicted in: " + ", ".join(r.out.split("\n")[1:7])
                elif sub == "push" and set(flags) & {"--force", "-f"}:
                    s["note"] = "--force: --force-with-lease is safer"
                elif sub == "branch" and set(flags) & {"-D"} and words:
                    if repo.exists(repo.main_ref()) and not repo.is_ancestor(words[-1], repo.main_ref()):
                        n = repo.count(f"{repo.main_ref()}..{words[-1]}")
                        s["note"] = f"{words[-1]} has {n} commits not in {repo.main_branch()} (kept in the op log)"
            except gg.GitError:
                pass

    def plan_job(self, n: Optional[int], act: str, extra: Dict):
        w = self.w
        p = w.plans.get(n) if n else w.plans.active()
        if not p:
            self.say("no plan", "warn", None)
            return
        n = p["n"]
        if self.plan_wait == n and act not in ("show", "edit", "drop_step"):
            self.plan_wait = None
        ctx = p.get("branch")
        if act in ("all", "step"):
            if p["status"] in ("done", "rejected", "aborted"):
                return self.say(f"p{n} is {p['status']}", "warn", None)
            if p["status"] == "paused" and w.repo.in_progress().get("op"):
                return self.continue_plan(p, act)
            self.execute(p, act)
        elif act == "continue":
            self.continue_plan(p, p.get("mode") or "all")
        elif act == "skip":
            self.skip(p)
        elif act == "abort":
            self.abort(p)
        elif act == "reject":
            if p["status"] in ("running",):
                return self.say("a running plan: x stops it first", "warn", None)
            p["status"] = "rejected" if p["status"] == "proposed" else "aborted"
            w.plans.save(p)
            self.say(f"◇ p{n} {p['status']}", "dim", ctx)
            self.plan_done(p)
        elif act == "undo":
            first = p.get("first_op")
            if not first:
                return self.say(f"p{n} changed nothing yet", "warn", None)
            if w.repo.in_progress().get("op"):
                self.say(f"   stopping the {w.repo.in_progress()['op']} in progress first", "dim", None)
            op = w.ops.undo(int(first), why=f"undo plan p{n}")
            if op.get("cancelled"):
                return
            p["status"] = "aborted" if p["status"] not in ("done",) else "done"
            p["undone"] = op["k"]
            w.plans.save(p)
            self.say(f"⟲ p{n} undone: back to before op #{first} · {op.get('out')}", "ok", ctx)
            self.plan_done(p)
        elif act == "edit":
            steps = extra.get("steps") or []
            done = [s for s in p["steps"] if s.get("status") in ("done", "skipped")]
            new = []
            for line in steps:
                line = str(line).strip()
                if not line or line.startswith("#"):
                    continue
                cmd, _, why = line.partition("  #")
                if " # " in line and not why:
                    cmd, _, why = line.partition(" # ")
                new.append(make_step(cmd.strip(), why.strip()))
            self.annotate(new)
            p["steps"] = done + new
            p["edited"] = utc_now()
            w.plans.save(p)
            self.say(f"◇ p{n} edited: {len(new)} steps to run", "obj", ctx)
        elif act == "drop_step":
            i = int(extra.get("step") or 0) - 1
            if 0 <= i < len(p["steps"]) and p["steps"][i].get("status") == "pending":
                p["steps"].pop(i)
                w.plans.save(p)

    def execute(self, p: Dict, mode: str):
        w = self.w
        n = p["n"]
        ctx = p.get("branch")
        p["status"], p["mode"] = "running", mode
        p.setdefault("started", utc_now())
        w.plans.save(p)
        self.say(f"▶ p{n} {p['title']} · {'all steps' if mode == 'all' else 'one step'}", "title", ctx)
        steps = p["steps"]
        for i, s in enumerate(steps):
            if s.get("status") in ("done", "skipped"):
                continue
            if self.pcancel.is_set():
                p["status"] = "paused"
                w.plans.save(p)
                return self.say(f"⏸ p{n} paused before step {i + 1}", "warn", ctx)
            self.pbusy = f"p{n} · step {i + 1}/{len(steps)}"
            self.host.dirty()
            if s.get("risk") == "manual":
                if s.get("status") != "waiting":
                    s["status"] = "waiting"
                    p["status"] = "paused"
                    w.plans.save(p)
                    return self.say(f"⏸ step {i + 1} is yours: {s['cmd']} — then c continues", "ask", ctx)
                s["status"] = "done"
                continue
            s["status"] = "running"
            w.plans.save(p)
            self.say(f"  {i + 1}. ⚙ {s['cmd']}", "act", ctx)
            env = None
            tmp = None
            if s.get("todo"):
                fd, tmp = tempfile.mkstemp(prefix="gcat-todo-")
                with os.fdopen(fd, "w") as f:
                    f.write("\n".join(str(x) for x in s["todo"]) + "\n")
                env = {"GIT_SEQUENCE_EDITOR": f"cp {tmp}"}
            args = gg.split_cmd(s["cmd"])
            try:
                res, op = w.ops.run(args, by="plan", why=s.get("why") or "", plan=n, step=i + 1, env=env,
                                    gh=self.host.gh)
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            if op:
                s["op"] = op["k"]
                if not p.get("first_op"):
                    p["first_op"] = op["k"]
                    self.mem.graph.node("op", f"{self.mem.rg(w.key)}:op:{op['k']}", k=op["k"], cmd=op["cmd"][:200])
                    self.mem.graph.edge(f"{self.mem.rg(w.key)}:p:{n}", "STEP", f"{self.mem.rg(w.key)}:op:{op['k']}")
            s["rc"], s["out"] = res.rc, clip(mask(res.text()), 1500)
            text = mask(res.text())
            if text:
                self.say("     " + "\n     ".join(text.split("\n")[:12]), "dim" if res.rc == 0 else "err", ctx)
            if self.stopped_mid(p, s, res, ctx):
                return
            s["status"] = "done"
            w.plans.save(p)
            if mode == "step":
                more = any(x.get("status") not in ("done", "skipped") for x in steps)
                if more:
                    p["status"] = "paused"
                    w.plans.save(p)
                    return self.say(f"⏸ p{n}: step {i + 1} done · s runs the next one, a the rest", "dim", ctx)
        self.finish_plan(p)

    def stopped_mid(self, p: Dict, s: Dict, res: gg.Res, ctx) -> bool:
        """After a step (or a --continue): a conflict or a stop pauses the plan, a failure stops it."""
        w = self.w
        ip = w.repo.in_progress()
        conflicts = [ln.split("\t")[-1] for ln in w.repo.run(["ls-files", "-u"], net=False).out.splitlines()]
        conflicts = list(dict.fromkeys(conflicts))
        if (ip.get("op") and ip["op"] != "bisect") or conflicts:
            ip = dict(ip) if ip.get("op") else {"op": "stash" if "stash" in s.get("cmd", "") else "merge of files"}
            s["status"] = "paused"
            p["status"] = "paused"
            p["paused"] = {"op": ip["op"], "files": conflicts[:40], "ts": utc_now(),
                           "step": ip.get("step"), "total": ip.get("total")}
            p.setdefault("conflicted", [])
            for f in conflicts:
                if f not in p["conflicted"]:
                    p["conflicted"].append(f)
                fg = f"{self.mem.rg(w.key)}:file:{f}"
                self.mem.graph.node("file", fg, path=f)
                self.mem.graph.bump(self.mem.bg(w.key, ctx), "CONFLICTED", fg, 1.0, ip["op"])
            w.plans.save(p)
            if conflicts:
                self.say(f"⚔ p{p['n']} paused: the {ip['op']} stopped on conflicts in " + ", ".join(conflicts[:8])
                         + " — resolve them (STATUS: o ours · t theirs · b both · e edit · a mark resolved, or ask "
                           "gcat), then c continues · x aborts · U undoes the whole plan"
                         + (" (git keeps the stash entry: drop it once you are happy)" if ip["op"] == "stash" else ""),
                         "ask", ctx)
                self.host.show_conflicts()
            else:
                self.say(f"⏸ p{p['n']} paused: the {ip['op']} stopped ({line1(res.text(), 160)}) — c continues "
                         "· k skips this commit · x aborts", "ask", ctx)
            return True
        if res.rc != 0:
            s["status"] = "failed"
            p["status"] = "failed"
            w.plans.save(p)
            self.say(f"✘ p{p['n']} stopped: step failed (exit {res.rc}). Fix it and s retries the step, d drops it, "
                     "x ends the plan, U undoes what it did", "err", ctx)
            self.mem.note(w.key, f"plan \"{p['title']}\" failed at `{s['cmd']}`: {line1(res.text(), 200)}", "lesson",
                          None, ctx)
            return True
        return False

    def continue_plan(self, p: Dict, mode: str):
        w = self.w
        ctx = p.get("branch")
        ip = w.repo.in_progress()
        s = next((x for x in p["steps"] if x.get("status") in ("paused", "waiting", "failed", "running")), None)
        if s and s.get("status") == "waiting":
            s["status"] = "done"
            w.plans.save(p)
            return self.execute(p, mode)
        left = w.repo.run(["ls-files", "-u"], net=False).out.strip()
        if not ip.get("op"):
            if left:
                files = sorted(set(ln.split("\t")[-1] for ln in left.splitlines()))
                return self.say(f"⚔ still in conflict: {', '.join(files[:8])} — resolve them first", "warn", ctx)
            if s:
                if s.get("status") == "paused":
                    self.learn_conflict(p, s)
                s["status"] = "done" if s.get("status") == "paused" else s["status"]
            w.plans.save(p)
            return self.execute(p, mode)
        if left:
            files = sorted(set(ln.split("\t")[-1] for ln in left.splitlines()))
            return self.say(f"⚔ still in conflict: {', '.join(files[:8])} — resolve them first", "warn", ctx)
        self.say(f"▶ p{p['n']}: git {ip['op']} --continue", "act", ctx)
        res, op = w.ops.run([ip["op"], "--continue"], by="plan", plan=p["n"],
                            step=(p["steps"].index(s) + 1) if s else None)
        text = mask(res.text())
        if text:
            self.say("     " + "\n     ".join(text.split("\n")[:12]), "dim" if res.rc == 0 else "err", ctx)
        if res.rc != 0 and not w.repo.run(["ls-files", "-u"], net=False).out.strip() and \
                re.search(r"nothing to commit|now empty|is empty|--allow-empty", text):
            self.say("   the commit is empty after the resolution: k skips it", "warn", ctx)
        if s and self.stopped_mid(p, s, res, ctx):
            return
        if s:
            s["status"] = "done"
            self.learn_conflict(p, s)
        p.pop("paused", None)
        w.plans.save(p)
        self.execute(p, mode)

    def skip(self, p: Dict):
        w = self.w
        ip = w.repo.in_progress()
        ctx = p.get("branch")
        if ip.get("op") in ("rebase", "cherry-pick", "revert", "am"):
            res, op = w.ops.run([ip["op"], "--skip"], by="plan", plan=p["n"])
            s = next((x for x in p["steps"] if x.get("status") == "paused"), None)
            if s and not self.stopped_mid(p, s, res, ctx):
                s["status"] = "done"
                w.plans.save(p)
                self.execute(p, p.get("mode") or "all")
            return
        s = next((x for x in p["steps"] if x.get("status") in ("failed", "paused", "waiting", "pending")), None)
        if s:
            s["status"] = "skipped"
            w.plans.save(p)
            self.say(f"↷ p{p['n']}: skipped {s['cmd']}", "dim", ctx)

    def abort(self, p: Dict):
        w = self.w
        ctx = p.get("branch")
        self.pcancel.set()
        ip = w.repo.in_progress()
        if ip.get("op"):
            verb = ["bisect", "reset"] if ip["op"] == "bisect" else [ip["op"], "--abort"]
            res, _ = w.ops.run(verb, by="plan", plan=p["n"])
            self.say(f"   {' '.join(verb)}: exit {res.rc}", "dim", ctx)
        p["status"] = "aborted"
        w.plans.save(p)
        self.say(f"■ p{p['n']} aborted" + (f" · U in PLAN (or ===pu) puts back everything it did (before op "
                                            f"#{p['first_op']})" if p.get("first_op") else ""), "warn", ctx)
        self.plan_done(p)

    def finish_plan(self, p: Dict):
        w = self.w
        p["status"] = "done"
        p["finished"] = utc_now()
        p["outcome"] = f"done; {len([s for s in p['steps'] if s.get('status') == 'done'])} steps" + (
            f"; conflicts resolved in {', '.join(p['conflicted'][:6])}" if p.get("conflicted") else "")
        w.plans.save(p)
        self.say(f"✔ p{p['n']} done · {p['outcome']} · U in PLAN undoes it all", "done", p.get("branch"))
        self.plan_done(p)

    def plan_done(self, p: Dict):
        w = self.w
        self.mem.graph.node("plan", f"{self.mem.rg(w.key)}:p:{p['n']}", n=p["n"], title=p.get("title"),
                            status=p.get("status"), outcome=p.get("outcome") or "")
        self.mem.bm = None

    def learn_conflict(self, p: Dict, s: Dict):
        files = (p.get("paused") or {}).get("files") or p.get("conflicted") or []
        if files:
            self.mem.note(self.w.key, f"`{s['cmd']}` on {p.get('branch')} conflicted in {', '.join(files[:6])}; "
                          "resolved and continued", "lesson", files[0], p.get("branch"))

    # ================================================================ the rule-based planner (no LLM)
    def plan_for(self, kind: str, ctx: str, **kw) -> Optional[Dict]:
        w = self.w
        repo = w.repo
        cur = repo.head().get("branch")
        dirty = repo.dirty()
        steps: List[Tuple[str, str]] = []
        stash_msg = f"gcat: before {kind} on {cur or 'HEAD'} {utc_now()}"
        if kind == "rebase":
            onto = kw["onto"]
            if "/" in onto and onto.split("/")[0] in repo.remotes():
                steps.append((f"git fetch {onto.split('/')[0]}", f"{onto} as the remote has it now"))
            if dirty:
                steps.append((f"git stash push -u -m \"{stash_msg}\"", "put local changes aside"))
            steps.append((f"git rebase {onto}", f"replay {cur}'s own commits on top of {onto}"))
            if dirty:
                steps.append(("git stash pop", "bring the local changes back"))
            up = repo.run(["rev-parse", "--abbrev-ref", "@{upstream}"], net=False)
            if up.rc == 0 and up.out.strip():
                steps.append((f"git push --force-with-lease", f"update {up.out.strip()} (rewritten history; drop this "
                                                              "step with d to keep the remote as it is)"))
            title = f"rebase {cur} onto {onto}"
        elif kind == "merge":
            src = kw["src"]
            if dirty:
                steps.append((f"git stash push -u -m \"{stash_msg}\"", "put local changes aside"))
            steps.append((f"git merge --no-edit {src}", f"bring {src} into {cur}"))
            if dirty:
                steps.append(("git stash pop", "bring the local changes back"))
            title = f"merge {src} into {cur}"
        elif kind == "pull":
            up = repo.run(["rev-parse", "--abbrev-ref", "@{upstream}"], net=False).out.strip()
            if not up:
                return self.say(f"{cur} has no upstream (push it first: P)", "warn", ctx)
            remote = up.split("/")[0]
            steps.append((f"git fetch {remote}", f"what {remote} has now"))
            rb = repo.run(["config", "--get", "pull.rebase"], net=False).out.strip() in ("true", "merges",
                                                                                         "interactive")
            if dirty:
                steps.append((f"git stash push -u -m \"{stash_msg}\"", "put local changes aside"))
            steps.append((f"git rebase {up}" if rb else f"git merge --ff-only {up}",
                          ("pull.rebase=true: replay your commits on top" if rb else
                           "fast-forward only (a diverged branch stops here: rebase or merge then)")))
            if dirty:
                steps.append(("git stash pop", "bring the local changes back"))
            title = f"update {cur} from {up}"
        elif kind == "switch":
            target, how = kw["target"], kw.get("how") or "stash"
            if how == "stash" and dirty:
                steps.append((f"git stash push -u -m \"gcat: left on {cur} when switching to {target}\"",
                              f"keep {cur}'s local changes with {cur} (gcat offers them back when you return)"))
            steps.append((f"git switch {target}", f"go to {target}"))
            title = f"switch {cur} → {target}" + (" (local changes stashed)" if how == "stash" and dirty else "")
        elif kind == "delete":
            b = kw["branch"]
            merged = repo.exists(repo.main_ref()) and repo.is_ancestor(b, repo.main_ref())
            steps.append((f"git branch {'-d' if merged else '-D'} {b}", "merged into main: nothing is lost" if merged
                          else "NOT merged into main: its commits stay reachable only through gcat's op log"))
            if kw.get("remote"):
                up = repo.run(["rev-parse", "--abbrev-ref", f"{b}@{{upstream}}"], net=False).out.strip()
                if up and "/" in up:
                    r, rb = up.split("/", 1)
                    steps.append((f"git push {r} --delete {rb}", f"delete {up} on the remote (undo cannot bring it "
                                                                  "back there)"))
            title = f"delete branch {b}"
        elif kind == "cleanup":
            info = repo.branches(with_ab=0)
            main = info["main"]
            gone = [b for b in info["local"] if (b.get("merged") or b.get("gone")) and b["name"] not in (main, cur)]
            if not gone:
                return self.say("no merged / gone local branches to clean up", "dim", ctx)
            for b in gone[:40]:
                steps.append((f"git branch {'-d' if b.get('merged') else '-D'} {b['name']}",
                              "merged into main" if b.get("merged") else "its upstream is gone"))
            title = f"delete {len(steps)} merged / gone branches"
        elif kind == "squash":
            fork = repo.merge_base("HEAD", repo.main_ref())
            n = repo.count(f"{repo.main_ref()}..HEAD")
            if not fork or n < 2:
                return self.say("nothing to squash (fewer than 2 commits on this branch)", "dim", ctx)
            msg = kw.get("msg") or (repo.commits([f"{repo.main_ref()}..HEAD"], 200) or [{}])[-1].get("subject") or cur
            steps.append((f"git reset --soft {fork[:12]}", f"keep the changes of {n} commits, staged"))
            steps.append((f"git commit -m \"{msg}\"", "one commit with all of them"))
            title = f"squash {n} commits of {cur}"
        elif kind == "sync_main":
            main = repo.main_branch()
            steps.append((f"git fetch origin {main}:{main}" if cur != main else "git pull --ff-only",
                          f"fast-forward local {main} to origin's (without leaving {cur})"))
            title = f"update local {main}"
        elif kind == "push":
            up = repo.run(["rev-parse", "--abbrev-ref", "@{upstream}"], net=False).out.strip()
            if up:
                a, b = repo.ahead_behind("HEAD", up)
                if b and a:
                    steps.append(("git push --force-with-lease", f"{up} has {b} commits you do not: they would be "
                                                                 "replaced (rebase or merge them first?)"))
                else:
                    steps.append(("git push", f"{a} commits to {up}"))
            else:
                steps.append((f"git push -u origin {cur}", f"publish {cur} (sets its upstream)"))
            title = f"push {cur}"
        elif kind == "pr_merge":
            num, method = kw["pr"], kw.get("method") or "squash"
            steps.append((f"gh pr merge {num} --{method} --delete-branch", f"merge PR #{num} on GitHub ({method})"))
            main = repo.main_branch()
            if cur != main:
                steps.append((f"git switch {main}", f"back to {main}"))
            steps.append(("git pull --ff-only", f"get the merge into local {main}"))
            title = f"merge PR #{num} ({method})"
        else:
            return None
        return self.propose(ctx, title, [{"cmd": c, "why": y} for c, y in steps], "gcat (rules)")
