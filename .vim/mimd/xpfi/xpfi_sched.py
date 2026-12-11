"""xpfi's scheduler: a derived context that operates other contexts, the LLM as a CPU.

====[c1,c4r,c8.5] <goal> opens a scheduler over its components: c1 (a context), c8.5 (step 5 of c8) and c4r (c4,
read-only: never dispatched, only read with the parent action). Each component is an entry of the scheduler's plan,
next to its own steps (sub-contexts c<S>.<k>, oversight). The scheduler gives the LLM to one component at a time — a
DISPATCH with a slice of turns out of its own approved budget, no plan approval of the component's own — and the LLM
comes back to it on an interrupt:
  done     the component accomplished its goal
  slice    its slice is spent: paused by the scheduler (a timer interrupt)
  extend   it asks for more turns: the budget approval is the scheduler's (it dispatches it again, or moves on)
  cancel   the user cancelled it (===x in the component's console)
  paused   the user spoke to the scheduler: the component pauses (preemption), the scheduler answers (reply)
A line in any other context still WAITS while the LLM is busy; the scheduler alone preempts, and only its own
components (Agent.dispatch, Agent.interrupt)."""
import re
from typing import List, Optional, Tuple

from xpfi_graph import clip, line1, utc_now

MAX_COMPONENTS = 5      # as many as a derived context has parents (xpfi_lineage.MAX_PARENTS)
SCHED_RE = re.compile(r"^====\[([^\]]*)\]\s*(.*)$", re.S)
REF_RE = re.compile(r"^c(\d+)(?:\.(\d+))?([rw])?$", re.I)     # r: read-only · w (the default): writable
SIGNALS = ("done", "slice", "extend", "cancel", "paused")
SIGNAL_TEXT = {"done": "goal accomplished", "slice": "slice spent: paused by the scheduler",
               "extend": "asks for more turns", "cancel": "cancelled by the user",
               "paused": "paused: the user speaks to the scheduler", "llm": "the LLM stopped answering",
               "error": "an internal error", "picks": "ran out of picks", "loop": "kept repeating itself",
               "budget": "its budget ran out"}

PERCEIVE_SCHED = """
YOU ARE A SCHEDULER this time: the user made you the operator of [COMPONENTS], existing contexts (cN, or one step cN.K of one). Like an operating system's scheduler you give the LLM to ONE component at a time (a dispatch with a slice of turns out of your budget); the LLM comes back to you on an interrupt: the component's goal accomplished, its slice spent, it asks for more turns, the user cancels it, or you pause it to answer the user. A read-only component (marked r) is never dispatched: you only read it.
Plan the schedule: what each writable component must achieve for the objective (its goal, the turns of its first slice), the dispatching pattern (order, interleaving, what waits for what), and your own steps (oversight: check, compare, integrate, report; a step of yours may read the components). Reply ONLY with this JSON (it replaces the plan format above):
{"title":"the objective","situation":"..","pattern":"c1 first; then c8.5 with what c1 found; c4 is reference","components":[{"ref":"c1","goal":"what c1 achieves now","turns":6}],"plan":[{"step":"a step of your own","turns":3}],"inherit":["a condition from the components that steers the whole schedule"]}"""

SCHED_PICK = """You are xpfi, a SCHEDULER: [OBJECTIVE], [PLAN], [PATTERN]. This is the scheduler level: like an operating system's scheduler you give the LLM to one component context at a time, and it comes back to you on an interrupt ([LAST]: goal accomplished · slice spent · asks for more turns · cancelled by the user · paused by you for the user). You define the dispatching pattern, oversee the workflow and operate the components; [COMPONENTS] shows where each one stands. Each turn send ONE JSON action:
 {"action":"dispatch","item":1,"turns":6,"text":"what the component does now: its request","why":".."}   give the LLM to component item 1 for a slice of turns (◎ read-only items cannot be dispatched)
 {"action":"delve","item":4,"quota":3,"mode":"check","why":".."}   one of YOUR steps, in its own sub-context (it may read the components with the parent action)
 {"action":"reply","text":".."}                              answer the user's words ([STEERS] ★) right here, then go on
 {"action":"add","text":"a step of yours","why":".."}  ·  {"action":"revise","item":3,"text":".."}  ·  {"action":"drop","item":3,"why":".."}
 {"action":"ask","question":".."}                            only what you cannot find out yourself
 {"action":"extend","turns":10,"why":".."}                   ONCE per request: ask the user for more turns than the approved budget
 {"action":"done","text":"the answer for the user: what the components achieved, with numbers and paths","next":"what is left"}
- Slices come out of YOUR approved budget. A component that asks for more turns: grant them by dispatching it again (with the turns you grant), or move on.
- A paused or partial component continues where it stopped when you dispatch it again.
- [STEERS] are the user's words: they come first (reply, then go on with the work).
- done when the objective is reached, or when the rest is not worth it or not possible (say why).
Output ONLY the JSON."""

SCHED_ACTIONS = ["dispatch", "delve", "reply", "add", "revise", "drop", "ask", "extend", "done"]
SCHED_ALIASES = {"switch": "dispatch", "schedule": "dispatch", "run": "dispatch", "resume": "dispatch",
                 "give": "dispatch", "context_switch": "dispatch", "say": "reply", "answer": "reply",
                 "respond": "reply", "chat": "reply", "tell": "reply"}


def parse(t: str) -> Optional[Tuple[List[dict], str, str]]:
    """====[c1,c4r,c8.5] <goal> → (components, goal, error); None when t is not one. A component:
    {"ref": "c8.5", "n": 8, "k": 5, "ro": False}."""
    m = SCHED_RE.match((t or "").strip())
    if not m:
        return None
    comps, err = [], ""
    for x in [x for x in re.split(r"[,\s]+", m.group(1).strip()) if x]:
        mm = REF_RE.match(x)
        if not mm:
            err = err or f"not a component: {x!r} (cN, cN.K; r after it: read-only, w: writable, the default)"
            continue
        n, k = int(mm.group(1)), int(mm.group(2)) if mm.group(2) else None
        comps.append({"ref": f"c{n}" + (f".{k}" if k else ""), "n": n, "k": k, "ro": (mm.group(3) or "").lower() == "r"})
    return comps, m.group(2).strip(), err


def names(comps: List[dict]) -> str:
    return ",".join(c["ref"] + ("r" if c.get("ro") else "") for c in comps)


class Scheduler:
    def __init__(self, journey):
        self.j = journey

    @property
    def a(self):
        return self.j.a

    @property
    def mem(self):
        return self.j.mem

    # ----- what the user typed
    def check(self, comps: List[dict]) -> str:
        """'' when the scheduler can be made over comps, else what is wrong."""
        if not comps:
            return "name its components: ====[c1,c4r,c8.5] <goal> (r: read-only)"
        if len(comps) > MAX_COMPONENTS:
            return f"at most {MAX_COMPONENTS} components"
        seen = set()
        for c in comps:
            key = (c["n"], c.get("k"))
            if key in seen:
                return f"{c['ref']} is named twice"
            seen.add(key)
        bad = self.j.lineage.check([(c["n"], c.get("k")) for c in comps])
        if bad:
            return bad
        for c in comps:
            if not c.get("ro") and self.mem.card(c["n"]).get("kind") == "scheduler":
                return f"c{c['n']} is a scheduler: it can only be a read-only component (c{c['n']}r)"
        if all(c.get("ro") for c in comps):
            return "every component is read-only: a scheduler needs one it may work on (====c1,c4 <text> only reads)"
        return ""

    # ----- the plan: a component is an entry of it
    def components(self, c: dict) -> List[dict]:
        return [x for x in c.get("components") or [] if self.mem.exists(int(x.get("n") or 0))]

    def comp_line(self, x: dict) -> str:
        """Where a component stands: its status, plan progress, last request's end and answer."""
        cc = self.mem.card(int(x["n"]))
        plan = cc.get("plan") or []
        done = sum(1 for y in plan if y.get("status") == "done")
        req = (cc.get("requests") or [{}])[-1]
        s = f"\"{clip(cc.get('title'), 70)}\" · {cc.get('status') or '?'} · plan {done}/{len(plan)} done"
        if x.get("k"):
            it = next((y for y in plan if int(y.get("k") or 0) == int(x["k"])), {})
            s += f" · its step {x['k']}: \"{clip(it.get('text'), 70)}\" [{it.get('status') or 'todo'}]"
        if req.get("end"):
            s += f" · last: {req.get('end')}"
        if req.get("answer"):
            s += f" · {clip(line1(req.get('answer')), 200)}"
        return s

    def components_text(self, c: dict) -> str:
        rows = []
        for x in self.components(c):
            mark = "◎" if x.get("ro") else "⇄"
            rows.append(f" {mark} {x['ref']}{' (read-only)' if x.get('ro') else ''}: {self.comp_line(x)}")
        return "[COMPONENTS] (live)\n" + "\n".join(rows) if rows else ""

    def items(self, c: dict, obj: dict) -> List[dict]:
        """The component entries of a new scheduler's plan (each writable one with its goal and first slice; a
        read-only one as a reference), in the order the user named them."""
        got = {}
        for g in obj.get("components") or []:
            if isinstance(g, dict):
                ref = str(g.get("ref") or g.get("context") or g.get("c") or "").strip().lower().rstrip("r")
                got[ref] = g
        out = []
        for x in self.components(c):
            g = got.get(x["ref"].lower()) or {}
            cc = self.mem.card(int(x["n"]))
            goal = line1(g.get("goal") or g.get("text") or cc.get("title") or "", 140)
            est = max(2, min(int(g.get("turns") or g.get("est") or self.j.default_quota()), self.j.qmax() * 2))
            out.append({"text": f"{'◎' if x.get('ro') else '⇄'} {x['ref']} · {goal}", "comp": x["ref"],
                        "n": int(x["n"]), "kk": x.get("k"), "ro": bool(x.get("ro")), "est": None if x.get("ro") else est,
                        "status": "ref" if x.get("ro") else "todo"})
        return out

    # ----- the scheduler level
    def pick_prompt(self, n: int, last: str, new_steers: List[str], p: int, picks: int) -> str:
        c = self.mem.card(n)
        base = self.j.pick_prompt(n, last, new_steers, p, picks)
        extra = [x for x in (f"[PATTERN] {clip(c.get('pattern'), 600)}" if c.get("pattern") else "",
                             self.components_text(c)) if x]
        cut = base.find("[REQUEST]")
        return base[:cut] + "\n\n".join(extra) + "\n\n" + base[cut:] if extra and cut >= 0 else base

    def act(self, n: int, rk: int, kind: str, act: dict, c: dict, left: int, st: dict):
        """The scheduler's own actions: dispatch, reply (and a delve into a component entry, which is a dispatch).
        A text for [LAST], or None when the action is not the scheduler's."""
        j = self.j
        it = j.item(c, act.get("item") or act.get("k") or act.get("step")) if kind != "reply" else None
        if kind == "reply":
            text = str(act.get("text") or act.get("answer") or "").strip()
            if not text:
                return 'System: reply needs "text".'
            j.say(f" ⇄ c{n}:", "answer_head", n)
            for ln in text.split("\n")[:30]:
                j.say(f"   {ln}", "answer", n)
            self.mem.trace(n, {"k": "reply", "rk": rk, "text": text})
            self.mem.update(n, lambda cc: cc.setdefault("replies", []).append({"ts": utc_now(), "text": clip(text, 600)}),
                            graph=False)
            return "[LAST] you replied to the user. Go on with the work (or done)."
        if kind == "delve" and not (it and it.get("comp")):
            return None                 # one of its own steps: the journey's delve
        if not it:
            ref = str(act.get("to") or act.get("context") or "").strip().lower()
            it = next((x for x in c.get("plan") or [] if str(x.get("comp") or "").lower() == ref), None) if ref else None
        if not it:
            return (f"System: no component item {act.get('item')!r}; the components are items "
                    + ", ".join(str(x["k"]) for x in c.get("plan") or [] if x.get("comp")) + ".")
        if not it.get("comp"):
            return f"System: item {it['k']} is your own step: delve into it (dispatch is for the components)."
        if it.get("ro"):
            return (f"System: {it['comp']} is read-only: never dispatched. Read it in a step of yours (the parent "
                    "action), or dispatch a writable component.")
        if left < 2:
            b = c.get("budget") or {}
            if not b.get("extended") and not b.get("denied"):
                return (f"System: your approved budget is spent ({b.get('used')}/{b.get('turns')} turns): done now, "
                        "or extend ONCE (the user decides) when the rest is worth it.")
            return ("budget", {})
        turns = act.get("turns") or act.get("quota") or act.get("slice") or it.get("est") or j.default_quota()
        try:
            turns = int(turns)
        except (TypeError, ValueError):
            turns = j.default_quota()
        turns = max(2, min(turns, left, j.qmax() * 4))
        text = str(act.get("text") or act.get("request") or act.get("goal") or "").strip()
        return self.dispatch(n, rk, it, turns, text, clip(act.get("why") or "", 200), st)

    def dispatch(self, s: int, rk: int, it: dict, turns: int, text: str, why: str, st: dict) -> str:
        """A context switch: the LLM goes to the component for a slice of turns and comes back on an interrupt."""
        a, mem, j = self.a, self.mem, self.j
        n, k, ref = int(it["n"]), it.get("kk"), it["comp"]
        if not mem.exists(n):
            return f"System: {ref} no longer exists."
        goal = text or re.sub(r"^[⇄◎]\s*\S+\s*·\s*", "", str(it.get("text") or ""))
        if k:
            goal = f"work on your step {k} (c{n}.{k}) only: {goal}"
        req = f"[scheduler c{s}] {goal}"
        unread = list(it.get("unread") or [])       # the user's words to it that it had no turn to read
        if unread:
            req += "\n[the user told you while you were paused] " + " | ".join(unread)
        j.say(f" ⇄ dispatch {ref} · slice {turns} turns · {clip(goal, 140)}", "act", s)
        if why:
            j.say(f"     {why}", "reason", s)
        kk = int(it["k"])

        def mark(cc, status, **kv):
            x = j.item(cc, kk)
            if x:
                x["status"] = status
                x.update(kv)
        mem.update(s, lambda cc: (mark(cc, "active", dispatched=utc_now()), (j.item(cc, kk) or {}).pop("unread", None)))
        mem.update(n, lambda cc: cc.__setitem__("dispatched_by", s), graph=False)
        mem.trace(s, {"k": "dispatch", "rk": rk, "to": ref, "turns": turns, "text": req})
        a.on_cop({"ts": utc_now(), "kind": "event", "title": f"⇄ c{s} dispatches {ref} · slice {turns} turns",
                  "text": clip(goal, 300)})
        saved = dict(a.cyc)
        a.begin_dispatch(s, n, ref)
        try:
            j.run(n, req, origin="scheduler", grant=turns)
        finally:
            left = []                   # lines typed in the component's console it had no turn to read: its own
            while a.steer:
                left.append(a.steer.popleft())
            a.cyc = saved               # the scheduler's again: a line typed now steers it (never WAITING)
            d = a.end_dispatch()        # … and words that came while its component stopped are kept (d["steers"])
            mem.update(n, lambda cc: cc.pop("dispatched_by", None), graph=False)
        cc = mem.card(n)
        last = (cc.get("requests") or [{}])[-1]
        end = str(last.get("end") or "error")
        used = int((cc.get("budget") or {}).get("used") or 0)
        answer = str(last.get("answer") or "")
        status = "done" if end == "done" else "partial"
        for w in left:
            mem.steer(n, w, "steer")
            mem.update(n, lambda cc, w=w: cc.setdefault("steers", []).append({"text": w, "ts": utc_now(), "at": "unread"}),
                       graph=False)
        mem.update(s, lambda c2: (c2["budget"].__setitem__("used", int(c2["budget"].get("used") or 0) + used),
                                  mark(c2, status, used=int((j.item(c2, kk) or {}).get("used") or 0) + used,
                                       signal=end, result=clip(answer, 600),
                                       visits=int((j.item(c2, kk) or {}).get("visits") or 0) + 1,
                                       **({"unread": left} if left else {}))))
        mem.trace(s, {"k": "back", "rk": rk, "from": ref, "end": end, "used": used, "answer": clip(answer, 600)})
        sig = SIGNAL_TEXT.get(end, end)
        j.say(f" ⇠ {ref} back · {sig} · {used}/{turns} turns" + (f" · {clip(line1(answer), 160)}" if answer else ""),
              "ok" if end == "done" else "warn", s)
        st.setdefault("subs", []).append(ref)
        for w in reversed(d.get("steers") or []):      # the user's words that paused it: the scheduler's, ★ new
            a.steer.appendleft(w)
        head = f"[LAST] {ref} came back after {used} of its {turns} turns: "
        if left:
            head = (f"[USER TO {ref}] the user told {ref} (it had no turn to read it; it gets it with its next "
                    f"dispatch): " + " | ".join(clip(w, 300) for w in left) + "\n" + head)
        if end == "done":
            return head + f"goal accomplished. Its answer: {clip(answer, 900)}"
        if end == "slice":
            return head + ("its slice is spent: you paused it there (its plan keeps its progress; dispatch it again "
                           f"to go on). Where it stands: {self.comp_line({'n': n, 'k': k})}")
        if end == "extend":
            return head + (f"it {clip(answer, 300)} — the budget approval is yours: dispatch it again with the turns "
                           "you grant, or move on.")
        if end == "cancel":
            return head + "the user cancelled its work. Do not dispatch it again unless the user asks."
        if end == "paused":
            return head + ("you paused it because the user speaks to you: their words are ★ in [STEERS]. Reply first, "
                           "then go on (dispatch it again to continue it).")
        return head + f"{sig}: {clip(answer, 400)}"
