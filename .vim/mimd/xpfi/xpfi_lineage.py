"""Derived contexts: ====c1 <text> / ====c1.6 <text> open a new journey born from c1 (c1.6: the step that gives birth
to it, the emphasis; ====c1.6,c3 <text>: from several). The parent is never copied in: its card and sub-contexts stay
where they are and the new context carries REFERENCES, each capped so the small LLM's context never floods:

  perceive   [LINEAGE]     a ranked digest (--lineage-chars): the focus step whole (result, facts, retro, evidence
                           paths), the parent's answer and the user's words in it, its other steps one line each,
                           nearest to the new words first. Perceive distils from it the conditions the new journey
                           must keep (card "inherit").
  each pick  [LINEAGE]     pinned: where it was born and those conditions (a few hundred chars).
  each step  [FROM PARENT] the parent's lines nearest the step being worked (refreshed at every step).
  on demand  "parent"      a sub-context action with FREE access to the whole lineage (the parents, their parents …):
                           no query = the map · "query" = search · "open":"c1.2" / "c1" = the whole of a step (full
                           result, facts, retro, the user's words, evidence paths, every turn) or of a context (card,
                           plan with results, requests with answers). The max case — a huge parent, a deep chain,
                           several parents, many reads — stays inside the LLM's context: each read is kept whole as an
                           evidence file of the step and attached whole only when it fits (else its path and a
                           preview, then peek pages through it); the path leads the result, so it survives when older
                           turns are cut; perceive is told when its digest was cut, to plan a step that reads it.

WRITES: a parent is READ-ONLY by default; ====c1.2w,c4.3 <text> makes c1.2 writable (c1w: the whole of c1). A step
changes the lineage with the "amend" action (a step's result, status or a fact; a context's new step or fact):
  writable    the parent itself changes, for everyone (its card keeps the history: item "amended", card "amended";
              its console says so; its next pick sees [AMENDED])
  read-only   COPY-ON-WRITE (user, 2026-12-11): the change goes to a copy in the deriving context's own card ("cow",
              keyed c1.2 / c1); it and the contexts born from it see the parent through that copy (the nearest copy
              wins, as a forked process sees its own pages); the parent and everyone else see the original.

Graph: XpfiContext -DERIVED_FROM-> XpfiSub (the focus) or XpfiContext (the whole parent); a step -AMENDS-> what it
changed (mode write | cow)."""
import copy
import json
import os
import re
from typing import Dict, List, Optional, Tuple

import xpfi_graph as dg
from xpfi_graph import clip, line1, when

MAX_PARENTS = 5         # ====c1.6,c3,… : at most this many parents
MAX_DEPTH = 8           # the lineage walked up to this many generations
DECAY = 0.7             # a grandparent's lines weigh 0.7 of a parent's (search, the step's nearest lines)
FOCUS_PRIO = {"step": 0.5, "fact": 0.55, "directive": 0.6, "evidence": 0.7}   # the focus step's lines, in that order

DERIVE_RE = re.compile(r"^====(c\d+(?:\.\d+)?[rw]?(?:,c\d+(?:\.\d+)?[rw]?)*)$")
MARK = {"done": "✔", "partial": "◐", "dead_end": "✘", "failed": "✘", "gave_up": "✘", "cut": "◐", "turns": "◐",
        "active": "▶", "todo": "○", "dropped": "·"}


def parse_derive(head: str) -> Optional[List[Tuple[int, Optional[int], bool]]]:
    """'====c1' → [(1, None, False)] · '====c1.6w' → [(1, 6, True)] (w: writable; read-only by default, r says so) ·
    '====c1.6,c3' → [(1, 6, False), (3, None, False)] · else None."""
    m = DERIVE_RE.match(str(head or "").strip())
    if not m:
        return None
    out: Dict[Tuple[int, Optional[int]], bool] = {}
    for ref in m.group(1).split(","):
        w = ref.endswith("w")
        n, _, k = ref[1:].rstrip("rw").partition(".")
        key = (int(n), int(k) if k else None)
        out[key] = out.get(key, False) or w
    return [(n, k, w) for (n, k), w in out.items()]


def ref_name(n, k=None, w=False) -> str:
    return (f"c{n}.{k}" if k else f"c{n}") + ("w" if w else "")


def ref_nk(r) -> Tuple[int, Optional[int], bool]:
    """(n, k) or (n, k, w) → (n, k, w)."""
    return int(r[0]), r[1], bool(r[2]) if len(r) > 2 else False


def overlap(q: set, text: str) -> int:
    return len(q & set(dg.terms(text))) if q else 0


class Lineage:
    def __init__(self, mem):
        self.mem = mem

    # ----- the parents
    def check(self, refs: List[Tuple[int, Optional[int]]]) -> str:
        """'' when every parent exists (and its step, when one is named), else what is wrong."""
        if len(refs) > MAX_PARENTS:
            return f"at most {MAX_PARENTS} parents"
        for n, k, _ in map(ref_nk, refs):
            if not self.mem.exists(n):
                return f"no context c{n} (===l lists them)"
            if k and not any(int(x.get("k") or 0) == k for x in self.mem.card(n).get("plan") or []):
                return f"c{n} has no step {k} (its plan: " + ", ".join(
                    f"c{n}.{x['k']}" for x in self.mem.card(n).get("plan") or []) + ")"
        return ""

    def describe(self, refs: List[Tuple[int, Optional[int]]]) -> List[dict]:
        out = []
        for n, k, w in map(ref_nk, refs):
            c = self.mem.card(n)
            it = next((x for x in c.get("plan") or [] if int(x.get("k") or 0) == k), {}) if k else {}
            out.append({"n": n, "k": k, "title": clip(c.get("title"), 90), "item": clip(it.get("text"), 160),
                        **({"w": True} if w else {})})
        return out

    # ----- writes: in place (a writable parent) or copy-on-write (anything else of the lineage)
    @staticmethod
    def grants(p: dict, k: Optional[int]) -> bool:
        """Does parent record p let its child write step k of it (k None: the context itself: its plan, its facts)?
        c1w: all of c1 · c1.2w: step 2 only."""
        return bool(p.get("w")) and (p.get("k") is None or (k is not None and int(k) == int(p["k"])))

    def overlay(self, c: dict) -> Dict[str, dict]:
        """The copy-on-write patches c sees: its own, then its ancestors' (nearest first; the nearest copy wins)."""
        ov: Dict[str, dict] = {}
        for x in [c] + [self.mem.card(int(p["n"])) for p in self.ancestors(c)]:
            for ref, patch in (x.get("cow") or {}).items():
                if ref not in ov:
                    ov[ref] = dict(patch, owner=f"c{x.get('n')}")
        return ov

    def pcard(self, n: int, ov: Optional[Dict[str, dict]]) -> dict:
        """Context n as the viewer sees it: the original, or a copy with the viewer's copy-on-write patches applied
        (items: "cow" = whose copy, "was" = the original result/status, "cow_facts"; the card: "cow_facts")."""
        c = self.mem.card(n)
        if not ov or not any(r == f"c{n}" or r.startswith(f"c{n}.") for r in ov):
            return c
        c = copy.deepcopy(c)
        plan = c.setdefault("plan", [])
        p = ov.get(f"c{n}")
        if p:
            top = max([int(x.get("k") or 0) for x in plan] or [0])
            for i, a in enumerate(p.get("add") or []):
                plan.append({"k": top + i + 1, "text": a.get("text"), "status": "todo", "cow": p["owner"],
                             "added": a.get("ts"), "by": a.get("by")})
            c["cow_facts"] = [dict(f, owner=p["owner"]) for f in p.get("facts") or []]
        for x in plan:
            q = ov.get(f"c{n}.{x.get('k')}")
            if not q:
                continue
            x["was"] = {"result": x.get("result"), "status": x.get("status")}
            if q.get("result") is not None:
                x["result"] = q["result"]
            if q.get("status"):
                x["status"] = q["status"]
            x["cow"] = q["owner"]
            x["cow_facts"] = [dict(f, owner=q["owner"]) for f in q.get("facts") or []]
        return c

    def cow_lines(self, c: dict, cap: int = 500) -> str:
        """c's own copies, one line each (its picks and steps keep them in view)."""
        rows = []
        for ref, p in (c.get("cow") or {}).items():
            bits = ([f"result → {clip(line1(p['result']), 120)}"] if p.get("result") else []) + \
                ([f"status → {p['status']}"] if p.get("status") else []) + \
                [f"+ step \"{clip(a.get('text'), 80)}\"" for a in p.get("add") or []] + \
                [f"+ fact {clip(f.get('text'), 80)}" for f in p.get("facts") or []]
            rows.append(f" ⎘ {ref}: " + "; ".join(bits))
        out = "\n".join(rows)
        return out if len(out) <= cap else out[:cap - 2] + " …"

    def parents(self, c: dict) -> List[dict]:
        return [p for p in (c.get("parents") or []) if self.mem.exists(int(p.get("n") or 0))]

    def born(self, c: dict) -> str:
        return " + ".join(ref_name(p["n"], p.get("k")) for p in self.parents(c))

    def ancestors(self, c: dict) -> List[dict]:
        """The whole lineage, nearest first: [{"n", "k", "title", "item", "depth"}] (a context once, at its nearest
        generation; a chain is walked up to MAX_DEPTH, never in a circle)."""
        out, seen = [], {int(c.get("n") or 0)}
        gen = [dict(p, depth=1) for p in self.parents(c)]
        while gen:
            nxt = []
            for p in gen:
                n = int(p["n"])
                if n in seen:
                    continue
                seen.add(n)
                out.append(p)
                if p["depth"] < MAX_DEPTH:
                    nxt += [dict(q, depth=p["depth"] + 1) for q in self.parents(self.mem.card(n))]
            gen = nxt
        return out

    def in_lineage(self, c: dict, n: int) -> Optional[dict]:
        return next((p for p in self.ancestors(c) if int(p["n"]) == int(n)), None)

    # ----- everything of a parent worth a reference: scored lines, never a file's content
    def records(self, p: dict, ov: Optional[Dict[str, dict]] = None) -> List[dict]:
        mem = self.mem
        n, k = int(p["n"]), p.get("k")
        c = self.pcard(n, ov)
        recs: List[dict] = []
        decay = DECAY ** (int(p.get("depth") or 1) - 1)

        def add(sid, kind, text, w, focus=False):
            text = line1(text, 400)
            if text:
                recs.append({"sid": sid, "kind": kind, "text": text, "w": w * decay, "focus": focus})

        for r in (c.get("requests") or [])[-3:]:
            if r.get("answer"):
                add(f"c{n}", "answer", r["answer"], 1.6)
        for s_ in (c.get("steers") or [])[-6:]:
            add(f"c{n}", "user", s_.get("text"), 1.6)
        for x in c.get("plan") or []:
            kk = int(x.get("k") or 0)
            sid = f"c{n}.{kk}"
            focus = bool(k) and kk == k
            w = 3.0 if focus else 1.0
            st = x.get("status") or "todo"
            add(sid, "step", f"{MARK.get(st, '·')} {x.get('text')}" + (f" → {x['result']}" if x.get("result") else "")
                + (f" [copy of {x['cow']}]" if x.get("cow") else ""), w, focus)
            for f in x.get("cow_facts") or []:
                add(sid, "fact", f"(fact, copy of {f.get('owner')}) {f.get('text')}", w * 1.2, focus)
            if x.get("retro") and x.get("rate") is not None:
                add(sid, "directive", f"({int(x['rate']):+d}) {x['retro']}", w * 0.9, focus)
            s = mem.sub(n, kk) if x.get("sub") else {}
            for g in (s.get("facts") or [])[-8:]:
                f = mem.graph.get(g) or {}
                if f.get("text") and not f.get("resolved"):
                    add(sid, "fact", f"({f.get('kind') or 'fact'}) {f['text']}", w * 1.2, focus)
            for e in (s.get("evidence") or [])[-8:]:
                add(sid, "evidence", f"e{e.get('e')} {e.get('action')}: {e.get('path')} ({e.get('lines')} lines)"
                                     + (f" {e['what']}" if e.get("what") else ""), w * 0.7, focus)
        for f in c.get("cow_facts") or []:
            add(f"c{n}", "fact", f"(fact, copy of {f.get('owner')}) {f.get('text')}", 1.2)
        return recs

    def all_records(self, c: dict, deep: bool = True) -> List[dict]:
        """The parents' records, and (deep) their ancestors' (weighed down by generation)."""
        out, ov = [], self.overlay(c)
        for p in (self.ancestors(c) if deep else [dict(q, depth=1) for q in self.parents(c)]):
            out += self.records(p, ov)
        return out

    # ----- perceive: the digest
    def pack(self, c: dict, text: str, budget: int = 4000) -> str:
        """[LINEAGE] for perceive: each parent's head, its focus step whole, its answer and the user's words in it,
        then its other lines nearest the new words — greedy by priority until the budget is spent."""
        mem = self.mem
        q = set(dg.terms(text))
        rows: List[Tuple[float, int, str]] = []     # (priority: lower first, order, line)
        # a line's length follows the budget: a tight one gives each focus line a share instead of one line taking all
        fcap, ocap = min(400, max(140, budget // 5)), min(220, max(110, budget // 8))
        order = 0
        ov = self.overlay(c)

        def put(prio, line):
            nonlocal order
            order += 1
            rows.append((prio, order, line))

        for i, p in enumerate(self.parents(c)):
            n, k = int(p["n"]), p.get("k")
            pc = self.pcard(n, ov)
            put(0, f"⤴ c{n} \"{clip(pc.get('title'), 80)}\"" + (f" · ★ the step that gives birth to this job: c{n}.{k} "
                                                                 f"\"{clip(p.get('item'), 120)}\"" if k else " (the whole context)")
                + (" · ✎ writable" if p.get("w") else ""))     # read-only: the default, said once in the prompts
            if pc.get("situation"):
                put(1, f"  situation: {clip(line1(pc['situation'], 900), fcap)}")
            gp = [ref_name(x["n"], x.get("k")) for x in pc.get("parents") or []]
            if gp:
                put(0.8, f"  (c{n} itself was born from {', '.join(gp)}: the parent action reads that too)")
            recs = self.records(p, ov)
            for r in recs:        # the focus step: its result first, then facts, retro, evidence
                if r["focus"]:
                    put(FOCUS_PRIO.get(r["kind"], 0.7), f"  ★ {r['sid']} {r['kind']}: {clip(r['text'], fcap)}")
            for r in recs:
                if r["kind"] in ("answer", "user"):
                    put(1.5 if r["kind"] == "user" else 1.2,
                        f"  {'the user said' if r['kind'] == 'user' else 'it answered'}: {clip(r['text'], fcap)}")
            rest = [r for r in recs if not r["focus"] and r["kind"] not in ("answer", "user")]
            rest.sort(key=lambda r: -(r["w"] * (1 + overlap(q, r["text"]))))
            for j, r in enumerate(rest[:24]):
                put(2 + j * 0.05, f"  {r['sid']} {r['kind']}: {clip(r['text'], ocap)}")
        if not rows:
            return ""
        head = ("[LINEAGE] this job is born from earlier work (references: the parent's detail stays there; a step can "
                "read any of it, whole, with the \"parent\" action)")
        took, size = [], len(head) + 40          # (+40: room for the "+N more lines" line)
        for prio, o, line in sorted(rows):
            if size + len(line) + 1 > budget:
                room = budget - size - 1
                if prio > 0.55 or room < 80:      # a head or the focus result is shortened to fit, never dropped
                    continue
                line = line[:room - 2] + " …"
            took.append((o, line))
            size += len(line) + 1
        cut = len(rows) - len(took)
        return head + "\n" + "\n".join(line for _, line in sorted(took)) + \
            (f"\n  (+{cut} more lines in the parent)" if cut else "")

    # ----- every pick / sub-context prompt: where it was born, what it must keep
    def pinned(self, c: dict, cap: int = 900) -> str:
        ps = self.parents(c)
        if not ps:
            return ""
        where = "; ".join((f"c{p['n']}.{p['k']} \"{clip(p.get('item'), 80)}\" of c{p['n']} \"{clip(p.get('title'), 60)}\""
                           if p.get("k") else f"c{p['n']} \"{clip(p.get('title'), 70)}\"")
                          + (" (✎ writable)" if p.get("w") else "") for p in ps)
        lines = [f"[LINEAGE] born from {where}"]
        inh = [x for x in c.get("inherit") or [] if str(x).strip()]
        if inh:
            lines.append("keep what it established:")
            lines += [f" - {clip(x, 170)}" for x in inh[:5]]
        else:        # perceive gave no conditions: the focus step's result stands in
            ov = self.overlay(c)
            for p in ps:
                if p.get("k"):
                    it = next((x for x in self.pcard(int(p["n"]), ov).get("plan") or []
                               if int(x.get("k") or 0) == p["k"]), {})
                    if it.get("result"):
                        lines.append(f" - c{p['n']}.{p['k']} found: {clip(line1(it['result']), 300)}")
        if c.get("cow"):     # its own copies of read-only parents (copy-on-write)
            lines.append("your copy-on-write changes (the originals stay as they were):\n" + self.cow_lines(c, 400))
        out = "\n".join(lines)
        return out if len(out) <= cap else out[:cap - 2] + " …"

    # ----- each step: the parent's lines nearest it
    def for_step(self, c: dict, step: str, top: int = 4, cap: int = 800) -> str:
        q = set(dg.terms(step + " " + str(c.get("title") or "")))
        recs = [r for r in self.all_records(c) if r["kind"] != "step" or r["focus"]]
        scored = [(r["w"] * overlap(q, r["text"]) + (0.5 if r["focus"] else 0), r) for r in recs]
        scored = [x for x in scored if x[0] > 0.5]
        if not scored:
            return ""
        scored.sort(key=lambda x: -x[0])
        lines = ["[FROM PARENT] the parent's lines nearest this step (\"parent\" searches the rest)"]
        for _, r in scored[:top]:
            lines.append(f" - {r['sid']} {r['kind']}: {clip(r['text'], 240)}")
        out = "\n".join(lines)
        return out if len(out) <= cap else out[:cap - 2] + " …"

    # ----- the "parent" action
    def search(self, c: dict, query: str, top: int = 10) -> str:
        ps = self.parents(c)
        if not ps:
            return "this context was not born from another one (no parent)"
        recs = self.all_records(c)
        q = set(dg.terms(query))
        if q:
            scored = [(r["w"] * overlap(q, r["text"]), r) for r in recs]
            hits = [r for s, r in sorted(scored, key=lambda x: -x[0]) if s > 0][:top]
        else:
            hits = [r for r in recs if r["focus"] or r["kind"] in ("step", "answer")][:top]
        if not hits:
            return f"nothing in the lineage of c{c.get('n')} for {query!r} (its steps: " + ", ".join(
                sorted({r["sid"] for r in recs if r["kind"] == "step"})) + ')· "open" one'
        return f"from {self.born(c)} and its lineage (\"open\":\"c1.2\" gives a step whole; evidence paths can be peeked):\n" \
            + "\n".join(f"- {r['sid']} {r['kind']}: {clip(r['text'], 300)}" for r in hits)

    # ----- free access: the map, a whole context, a whole step
    def map(self, c: dict) -> str:
        """Every context of the lineage, each step one line (status, result), what can be opened."""
        mem = self.mem
        ov = self.overlay(c)
        out = [f"the lineage of c{c.get('n')} (nearest first; \"open\":\"c<n>.<k>\" or \"c<n>\" gives one whole, "
               "\"query\" searches all; amend changes a ✎ writable parent, anything else copy-on-write):"]
        for p in self.ancestors(c):
            n = int(p["n"])
            pc = self.pcard(n, ov)
            gp = ", ".join(ref_name(q["n"], q.get("k")) for q in self.parents(pc))
            wr = (f" · ✎ writable{' (step ' + str(p['k']) + ' only)' if p.get('k') else ''}" if p.get("w") and
                  p["depth"] == 1 else " · read-only")
            out.append(f"c{n} \"{clip(pc.get('title'), 90)}\" · generation {p['depth']} · {pc.get('status') or '?'}"
                       + (f" · ★ c{n}.{p['k']}" if p.get("k") else "") + (f" · born from {gp}" if gp else "") + wr)
            for x in pc.get("plan") or []:
                kk = int(x.get("k") or 0)
                s = mem.sub(n, kk) if x.get("sub") else {}
                ev = len(s.get("evidence") or [])
                out.append(f"  {'★' if p.get('k') == kk else ' '} c{n}.{kk} {MARK.get(x.get('status') or 'todo', '·')} "
                           f"{clip(x.get('text'), 100)}" + (f" → {clip(line1(x['result']), 160)}" if x.get("result") else "")
                           + (f" · {ev} evidence" if ev else "") + (f" [copy of {x['cow']}]" if x.get("cow") else ""))
        return "\n".join(out)

    def open(self, c: dict, ref: str) -> Tuple[str, str]:
        """(text, label) of a whole step or context of the lineage; ("Error: …", "") when it is not in it."""
        mem = self.mem
        m = re.match(r"^\s*c?(\d+)(?:\.(\d+))?\s*$", str(ref or ""))
        if not m:
            return 'Error: "open" takes c<n>.<k> (a step) or c<n> (a context)', ""
        n, k = int(m.group(1)), int(m.group(2)) if m.group(2) else None
        if not self.in_lineage(c, n):
            names = ", ".join(f"c{p['n']}" for p in self.ancestors(c)) or "none"
            return (f"Error: c{n} is not in the lineage of c{c.get('n')} ({names}); recall finds other journeys"), ""
        pc = self.pcard(n, self.overlay(c))
        if k is None:
            return self.open_context(n, pc), f"c{n} whole"
        it = next((x for x in pc.get("plan") or [] if int(x.get("k") or 0) == k), None)
        if it is None:
            return f"Error: c{n} has no step {k} (its plan: " + ", ".join(
                f"c{n}.{x['k']}" for x in pc.get("plan") or []) + ")", ""
        return self.open_step(n, k, pc, it), f"c{n}.{k} whole"

    def open_context(self, n: int, pc: dict) -> str:
        out = [f"c{n} \"{pc.get('title')}\" · {pc.get('status')} · created {when(pc.get('created'))} · "
               f"updated {when(pc.get('updated'))}"]
        if pc.get("goal"):
            out.append(f"goal: {pc['goal']}")
        if pc.get("situation"):
            out.append(f"situation: {pc['situation']}")
        gp = ", ".join(ref_name(q["n"], q.get("k")) for q in self.parents(pc))
        if gp:
            out.append(f"born from {gp}")
        for x in pc.get("inherit") or []:
            out.append(f"  keeps: {x}")
        b = pc.get("budget") or {}
        if b.get("turns"):
            out.append(f"budget {b.get('used', 0)}/{b['turns']} turns")
        out.append("plan:")
        for x in pc.get("plan") or []:
            out.append(f" {MARK.get(x.get('status') or 'todo', '·')} c{n}.{x['k']} {x.get('text')} (est {x.get('est')})"
                       + (f"\n     → {x['result']}" if x.get("result") else "")
                       + (f"\n     [copy of {x['cow']}; the original: {MARK.get(x['was'].get('status') or 'todo', '·')} "
                          f"{clip(line1(x['was'].get('result')), 200) or '(no result)'}]" if x.get("was") else
                          f"\n     [a step in {x['cow']}'s copy]" if x.get("cow") else "")
                       + "".join(f"\n     fact (copy of {f.get('owner')}): {f.get('text')}" for f in x.get("cow_facts") or [])
                       + (f"\n     retro ({int(x['rate']):+d}): {x['retro']}" if x.get("retro") and
                          x.get("rate") is not None else ""))
        reqs = pc.get("requests") or []
        if reqs:
            out.append("requests:")
            for r in reqs:
                out.append(f" » {r.get('text')}\n   → {r.get('answer') or '(no answer)'}" + (f" [{r['end']}]" if r.get("end")
                                                                                         else ""))
        st = pc.get("steers") or []
        if st:
            out.append("the user's words:")
            out += [f" - {when(x.get('ts'))} {x.get('text')}" for x in st]
        if pc.get("next"):
            out.append(f"next: {pc['next']}")
        for f in pc.get("cow_facts") or []:
            out.append(f"fact (copy of {f.get('owner')}): {f.get('text')}")
        for a in (pc.get("amended") or [])[-8:]:
            out.append(f"✎ amended {when(a.get('ts'))} by {a.get('by')}: {a.get('target')} {a.get('what')}")
        return "\n".join(out)

    def open_step(self, n: int, k: int, pc: dict, it: dict) -> str:
        mem = self.mem
        s = mem.sub(n, k) if it.get("sub") else {}
        cow = it.get("was") is not None
        out = [f"c{n}.{k} \"{it.get('text')}\" — step {k} of c{n} \"{pc.get('title')}\" · "
               f"{(it.get('status') if cow else s.get('status') or it.get('status')) or 'todo'}"]
        if it.get("cow") and cow:
            out.append(f"[copy-on-write: {it['cow']}'s own copy of this step; the original c{n}.{k} is unchanged: "
                       f"{(it.get('was') or {}).get('status') or 'todo'} → "
                       f"{clip(line1((it.get('was') or {}).get('result')), 300) or '(no result)'}]")
        elif it.get("cow"):
            out.append(f"[a step in {it['cow']}'s copy only (copy-on-write): the original c{n} has no such step]")
        for f in it.get("cow_facts") or []:
            out.append(f"fact (copy of {f.get('owner')}): {f.get('text')}")
        for a in (it.get("amended") or [])[-5:]:
            out.append(f"✎ amended {when(a.get('ts'))} by {a.get('by')} (was: {a.get('status')} → "
                       f"{clip(line1(a.get('result')), 200) or '(no result)'})")
        if not s:
            if it.get("result"):
                out.append(f"result:\n{it['result']}")
            out.append("(never worked: no sub-context yet)")
            return "\n".join(out)
        out.append(f"quota {s.get('quota')} · used {s.get('used')} · extended {s.get('extended') or 0} · "
                   f"started {when(s.get('started'))} · ended {when(s.get('ended'))}")
        out.append(f"result:\n{(it.get('result') if cow else s.get('result') or it.get('result')) or '(none)'}")
        r = s.get("retro") or {}
        if r.get("comment"):
            out.append(f"retro ({int(r.get('rate') or 0):+d}): {r['comment']}")
        facts = [mem.graph.get(g) or {} for g in s.get("facts") or []]
        facts = [f for f in facts if f.get("text")]
        if facts:
            out.append("facts:")
            out += [f" - ({f.get('kind') or 'fact'}) {f['text']}" + (" (resolved)" if f.get("resolved") else "")
                    for f in facts]
        ev = s.get("evidence") or []
        if ev:
            out.append("evidence (peek at any path):")
            out += [f" - e{e.get('e')} {e.get('action')}: {e.get('path')} ({e.get('lines')} lines, {e.get('bytes')} B)"
                    + (f" {e['what']}" if e.get("what") else "") for e in ev]
        if it.get("steers"):
            out.append("the user's words on it:")
            out += [f" - {x}" for x in it["steers"]]
        turns = []
        try:
            with open(os.path.join(mem.sdir(n, k), "trace.jsonl"), encoding="utf-8") as f:
                for ln in f:
                    try:
                        t = json.loads(ln)
                    except ValueError:
                        continue
                    if t.get("k") == "act":
                        a = dict(t.get("a") or {})
                        kind = a.pop("action", "?")
                        a.pop("why", None)
                        turns.append(f" t{t.get('turn')} {kind} {clip(json.dumps(a, ensure_ascii=False), 240)}\n"
                                     f"    → {clip(line1(t.get('r'), 600), 600)}")
                    elif t.get("k") in ("steer", "extend", "ask"):
                        turns.append(f" ({t['k']}) {clip(t.get('text') or t.get('q') or t.get('why'), 300)}")
        except OSError:
            pass
        if turns:
            out.append(f"turns ({len(turns)}):")
            out += turns[-400:]
        return "\n".join(out)
