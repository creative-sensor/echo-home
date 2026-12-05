#!/usr/bin/env python
"""
gcat's memory and knowledge.

  <home> = ~/echo-home/memory/gcat (GCAT_HOME / --home)
    state.yaml          repos seen (key → root, name, last seen), trusted command shapes per repo (a = always)
    github.yaml         the GitHub credential (mode 600; see gcat_gh.py)
    journal.jsonl       the graph's journal → Memgraph (optional; space GCAT_SPACE, default gcat)
    repos/<name>-<sha6 of the .git dir>/
      repo.yaml         root, git dir, main, remotes, GitHub slug, first / last seen
      knowledge.yaml    what gcat learned about the repository: conventions (branch names, commit style, merge
                        style, tags), hot files, CI, hooks, config — kind auto — plus notes (the user's, the LLM's)
                        and lessons (a plan that conflicted, a failure and what fixed it)
      ops.jsonl · snaps/ · snap.git · backups.jsonl · plans/p<n>.yaml        (gcat_ops.py)
      trail.jsonl       every branch switch: from, to, how (gcat · you · external · undo), the op
      branches/<branch, %-escaped>/card.yaml · console.jsonl · trace.jsonl
                        the branch's context: purpose, notes, requests and answers, its PR, when seen
The current branch is the context: the console, the card and the LLM's [BRANCH] follow it; a switch (in gcat or
outside) changes the context and is kept in the trail, which recall walks (the branches you came from and their work).
Recall: BM25 over the knowledge, notes, lessons, plans and branch cards of EVERY repository gcat has touched, fused
with the graph's neighbours of the current branch (Memgraph when it is up, else the journal's mirror).
"""
import collections
import os
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import gcat_git as gg
from gcat_graph import (BM25, Graph, append_jsonl, clip, line1, load_yaml, read_jsonl, save_yaml, sha8, utc_now,
                        when)

VERSION = "1.0"
HOME = os.path.abspath(os.path.expanduser(os.environ.get("GCAT_HOME") or "~/echo-home/memory/gcat"))
SPACE = os.environ.get("GCAT_SPACE") or "gcat"


def slug(name: str) -> str:
    return re.sub(r"[^\w.\-]", lambda m: "%%%02X" % ord(m.group()), str(name or "@"))[:180] or "@"


class Memory:
    def __init__(self, home: str = HOME, uri: Optional[str] = None, space: str = SPACE):
        self.home, self.space = home, space
        os.makedirs(os.path.join(home, "repos"), exist_ok=True)
        self.graph = Graph(home, space, uri)
        self.state_path = os.path.join(home, "state.yaml")
        self.state = load_yaml(self.state_path, {}) or {}
        self.lock = threading.RLock()
        self.bm: Optional[BM25] = None
        self.bm_docs: Dict[str, Dict] = {}

    def save_state(self):
        with self.lock:
            save_yaml(self.state_path, self.state)

    # ----- ids
    def rg(self, key: str) -> str:
        return f"{self.space}:r:{key}"

    def bg(self, key: str, branch: str) -> str:
        return f"{self.space}:r:{key}:b:{branch}"

    def rdir(self, key: str) -> str:
        d = os.path.join(self.home, "repos", key)
        os.makedirs(d, exist_ok=True)
        return d

    def bdir(self, key: str, branch: str) -> str:
        d = os.path.join(self.rdir(key), "branches", slug(branch))
        os.makedirs(d, exist_ok=True)
        return d

    # ----- repositories
    def touch_repo(self, repo: gg.Repo) -> Dict:
        key = repo.key
        p = os.path.join(self.rdir(key), "repo.yaml")
        meta = load_yaml(p, {}) or {}
        meta.setdefault("first_seen", utc_now())
        meta.update(key=key, name=repo.name, root=repo.root, git_dir=repo.common_dir, last_seen=utc_now(),
                    main=repo.main_branch(), remotes=repo.remotes(), github=repo.github())
        save_yaml(p, meta)
        with self.lock:
            repos = self.state.setdefault("repos", {})
            repos[key] = {"name": repo.name, "root": repo.root, "last_seen": meta["last_seen"]}
            self.state["last_repo"] = key
            self.save_state()
        self.graph.node("repo", self.rg(key), key=key, name=repo.name, root=repo.root, main=meta["main"],
                        github=meta.get("github") or "", last_seen=meta["last_seen"][:10])
        return meta

    def repo_meta(self, key: str) -> Dict:
        return load_yaml(os.path.join(self.rdir(key), "repo.yaml"), {}) or {}

    # ----- knowledge
    def knowledge(self, key: str) -> Dict[str, Dict]:
        k = load_yaml(os.path.join(self.rdir(key), "knowledge.yaml"), {}) or {}
        return k.get("facts") if isinstance(k.get("facts"), dict) else {}

    def save_knowledge(self, key: str, facts: Dict[str, Dict], learned: Optional[str] = None):
        p = os.path.join(self.rdir(key), "knowledge.yaml")
        k = load_yaml(p, {}) or {}
        k["facts"] = facts
        if learned:
            k["learned"] = learned
        save_yaml(p, k)
        self.bm = None

    def learned_at(self, key: str) -> str:
        return str((load_yaml(os.path.join(self.rdir(key), "knowledge.yaml"), {}) or {}).get("learned") or "")

    def fact(self, key: str, fkey: str, text: str, kind: str = "note", about: Optional[str] = None,
             branch: Optional[str] = None) -> Dict:
        with self.lock:
            facts = self.knowledge(key)
            f = facts.get(fkey) or {"first": utc_now(), "n": 0}
            f.update(text=clip(text, 600), kind=kind, seen=utc_now(), n=int(f.get("n") or 0) + 1)
            if about:
                f["about"] = about
            if branch:
                f["branch"] = branch
            facts[fkey] = f
            self.save_knowledge(key, facts)
        gid = f"{self.rg(key)}:f:{sha8(fkey)}"
        self.graph.node("fact", gid, key=fkey, text=f["text"], kind=kind, about=about or "", n=f["n"])
        self.graph.edge(self.bg(key, branch) if branch else self.rg(key), "LEARNED", gid)
        if about and kind != "auto":
            fg = f"{self.rg(key)}:file:{about}"
            self.graph.node("file", fg, path=about)
            self.graph.edge(gid, "ABOUT", fg)
        return f

    def note(self, key: str, text: str, kind: str = "note", about: Optional[str] = None,
             branch: Optional[str] = None) -> Dict:
        return self.fact(key, f"{kind}:{sha8(text.lower().strip())}", text, kind, about, branch)

    # ----- branch contexts
    def card_path(self, key: str, branch: str) -> str:
        return os.path.join(self.bdir(key, branch), "card.yaml")

    def card(self, key: str, branch: str) -> Dict:
        c = load_yaml(self.card_path(key, branch), {}) or {}
        c.setdefault("branch", branch)
        return c

    def update_card(self, key: str, branch: str, fn) -> Dict:
        with self.lock:
            c = self.card(key, branch)
            c.setdefault("first_seen", utc_now())
            fn(c)
            c["updated"] = utc_now()
            save_yaml(self.card_path(key, branch), c)
            self.bm = None
            return c

    def console_path(self, key: str, branch: str) -> str:
        return os.path.join(self.bdir(key, branch), "console.jsonl")

    def trace(self, key: str, branch: str, rec: Dict):
        append_jsonl(os.path.join(self.bdir(key, branch), "trace.jsonl"), {"ts": utc_now(), **rec})

    def touch_branch(self, key: str, branch: str, **props):
        gid = self.bg(key, branch)
        self.graph.node("branch", gid, repo=key, name=branch, last_seen=utc_now()[:10], **props)
        self.graph.edge(self.rg(key), "HAS", gid)
        return gid

    # ----- the trail
    def trail_path(self, key: str) -> str:
        return os.path.join(self.rdir(key), "trail.jsonl")

    def add_trail(self, key: str, a: str, b: str, how: str, op: Optional[int]):
        append_jsonl(self.trail_path(key), {"ts": utc_now(), "from": a, "to": b, "how": how, "op": op})
        ga, gb = self.touch_branch(key, a), self.touch_branch(key, b)
        self.graph.bump(ga, "TRAIL", gb, 1.0, how, last=utc_now())
        for br in (a, b):
            self.update_card(key, br, lambda c: c.__setitem__("last_seen", utc_now()))

    def trail(self, key: str, k: int = 30) -> List[Dict]:
        rows = list(read_jsonl(self.trail_path(key)))
        return rows[-k:]

    def recent_branches(self, key: str, k: int = 8, exclude: Optional[str] = None) -> List[Tuple[str, str]]:
        """Branches you were on, the most recent first (name, when you left / came)."""
        out: Dict[str, str] = {}
        for r in reversed(self.trail(key, 200)):
            for b in (r.get("from"), r.get("to")):
                if b and b != exclude and b not in out and not str(b).startswith("@"):
                    out[b] = r.get("ts") or ""
            if len(out) >= k:
                break
        return list(out.items())[:k]

    # ----- recall
    def _index(self):
        bm, docs = BM25(), {}
        for key in os.listdir(os.path.join(self.home, "repos")):
            rd = os.path.join(self.home, "repos", key)
            if not os.path.isdir(rd):
                continue
            name = (self.repo_meta(key).get("name") or key)
            for fk, f in self.knowledge(key).items():
                if f.get("kind") == "auto" and fk not in ("commit_style", "branch_names", "merge_style"):
                    continue
                did = f"f|{key}|{fk}"
                docs[did] = {"repo": key, "name": name, "kind": f.get("kind"), "text": f.get("text"),
                             "branch": f.get("branch"), "about": f.get("about")}
                bm.add(did, f"{f.get('text')} {f.get('about') or ''} {f.get('branch') or ''}")
            bd = os.path.join(rd, "branches")
            if os.path.isdir(bd):
                for s in os.listdir(bd):
                    c = load_yaml(os.path.join(bd, s, "card.yaml"), {}) or {}
                    if not c:
                        continue
                    reqs = c.get("requests") or []
                    text = " ".join([str(c.get("branch") or ""), str(c.get("purpose") or "")] +
                                    [f"{r.get('text')} {r.get('answer')}" for r in reqs[-6:]] +
                                    [str(n) for n in c.get("notes") or []])
                    did = f"b|{key}|{c.get('branch')}"
                    docs[did] = {"repo": key, "name": name, "kind": "branch", "branch": c.get("branch"),
                                 "text": clip(line1(" · ".join(x for x in [c.get("purpose") or ""] +
                                                   [str(r.get("answer") or "") for r in reqs[-2:]] if x), 400), 400)}
                    bm.add(did, text)
            pd = os.path.join(rd, "plans")
            if os.path.isdir(pd):
                for f in sorted(os.listdir(pd))[-60:]:
                    p = load_yaml(os.path.join(pd, f), {}) or {}
                    if not p:
                        continue
                    steps = " ".join(str(s.get("cmd")) for s in p.get("steps") or [])
                    did = f"p|{key}|{p.get('n')}"
                    docs[did] = {"repo": key, "name": name, "kind": "plan", "branch": p.get("branch"),
                                 "text": f"p{p.get('n')} {p.get('title')} [{p.get('status')}] "
                                         f"{clip(p.get('outcome') or '', 200)}"}
                    bm.add(did, f"{p.get('title')} {p.get('why')} {steps} {p.get('outcome') or ''}")
        self.bm, self.bm_docs = bm, docs

    def recall(self, words: str, key: str, branch: str, k: int = 6) -> List[Dict]:
        with self.lock:
            if self.bm is None:
                self._index()
            hits = self.bm.search(words, k * 3)
        scores: Dict[str, float] = collections.defaultdict(float)
        for i, (did, _) in enumerate(hits):
            scores[did] += 1.0 / (60 + i)
        try:
            nb, _ = self.graph.neighbors(self.bg(key, branch), 20)
        except Exception:  # noqa: BLE001
            nb = []
        for i, (gid, _, _) in enumerate(nb):
            n = self.graph.get(gid)
            if n.get("_k") == "branch" and n.get("name") != branch:
                did = f"b|{n.get('repo')}|{n.get('name')}"
                if did in self.bm_docs:
                    scores[did] += 1.0 / (60 + i)
            elif n.get("_k") == "fact":
                for did, d in self.bm_docs.items():
                    if d.get("text") == n.get("text"):
                        scores[did] += 1.0 / (60 + i)
                        break
        out = []
        for did, s in sorted(scores.items(), key=lambda kv: -kv[1]):
            d = self.bm_docs.get(did)
            if not d or (d.get("kind") == "branch" and d.get("repo") == key and d.get("branch") == branch):
                continue
            out.append(dict(d, score=round(s * 1000, 1), here=d.get("repo") == key))
            if len(out) >= k:
                break
        return out


# ---------------------------------------------------------------- learning a repository (no LLM)
CONV = re.compile(r"^(feat|fix|chore|docs|refactor|test|tests|ci|build|perf|style|revert|release)(\([^)]*\))?!?:")
TICKET = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b")
PRNUM = re.compile(r"\(#\d+\)\s*$|^Merge pull request #\d+")


def learn(repo: gg.Repo) -> Dict[str, Dict]:
    """Conventions and facts read from the repository itself."""
    now = utc_now()
    facts: Dict[str, Dict] = {}

    def put(key: str, text: str):
        if text:
            facts[key] = {"text": clip(text, 500), "kind": "auto", "seen": now}

    main = repo.main_branch(refresh=True)
    mref = repo.main_ref()
    put("main", f"main branch: {main}" + (f" (compared through {mref})" if mref != main else ""))
    rem = repo.remotes()
    if rem:
        put("remotes", "remotes: " + ", ".join(f"{k} = {gg_mask(v)}" for k, v in list(rem.items())[:4])
            + (f" · GitHub {repo.github()}" if repo.github() else ""))
    n = repo.count("HEAD") if repo.exists("HEAD") else 0
    first = repo.run(["log", "--reverse", "--format=%at", "--max-parents=0", "HEAD", "-n", "1"], net=False).out.split()
    put("size", f"{n} commits on HEAD" + (f", since {time.strftime('%Y-%m-%d', time.gmtime(int(first[0])))}"
                                          if first else ""))
    sl = repo.run(["shortlog", "-sn", "--no-merges", "-n", "-e", "HEAD"], net=False).out.splitlines()
    people = [re.sub(r"\s*<[^>]*>", "", x).strip() for x in sl[:5]]
    if people:
        put("authors", "most commits: " + ", ".join(re.sub(r"^(\d+)\s+(.*)$", r"\2 (\1)", p) for p in people)
            + f" · {len(sl)} authors")
    names = [x.strip() for x in repo.run(["for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads"],
                                         net=False).out.splitlines()]
    names += [x.strip().split("/", 1)[-1] for x in repo.run(["for-each-ref", "--format=%(refname:lstrip=2)",
                                                             "refs/remotes"], net=False).out.splitlines()]
    pre = collections.Counter(x.split("/")[0] + "/" for x in set(names) if "/" in x)
    if pre:
        put("branch_names", "branch names: " + ", ".join(f"{p} ({c})" for p, c in pre.most_common(6))
            + f" · {len(set(names))} branches")
    if repo.exists(mref):
        subj = repo.run(["log", "--first-parent", "--format=%s", "-n", "300", mref], net=False).out.splitlines()
        pars = repo.run(["log", "--first-parent", "--format=%P", "-n", "300", mref], net=False).out.splitlines()
        if subj:
            conv = sum(1 for s in subj if CONV.match(s)) / len(subj)
            tick = sum(1 for s in subj if TICKET.search(s)) / len(subj)
            prs = sum(1 for s in subj if PRNUM.search(s)) / len(subj)
            avg = sum(len(s) for s in subj) / len(subj)
            bits = []
            if conv >= 0.3:
                kinds = collections.Counter(CONV.match(s).group(1) for s in subj if CONV.match(s))
                bits.append(f"conventional commits ({conv:.0%}: " + ", ".join(k for k, _ in kinds.most_common(5)) + ")")
            if tick >= 0.2:
                ex = next((TICKET.search(s).group(0) for s in subj if TICKET.search(s)), "")
                bits.append(f"ticket ids like {ex} ({tick:.0%})")
            bits.append(f"subjects ~{avg:.0f} chars")
            put("commit_style", "commit messages on main: " + ", ".join(bits) + f" · e.g. \"{clip(subj[0], 80)}\"")
            merges = sum(1 for p in pars if len(p.split()) > 1) / max(1, len(pars))
            if merges >= 0.25:
                put("merge_style", f"main gets merge commits ({merges:.0%} of its first-parent history): pull requests "
                    "are merged, not squashed")
            elif prs >= 0.25:
                put("merge_style", f"main is linear; {prs:.0%} of its commits end with (#PR): pull requests are "
                    "squash-merged")
            else:
                put("merge_style", f"main is mostly linear ({merges:.0%} merge commits): rebased or direct commits")
        hot = collections.Counter(f for f in repo.run(["log", "--format=", "--name-only", "-n", "300", mref],
                                                      net=False).out.splitlines() if f.strip())
        if hot:
            put("hot_files", "changed most (last 300 commits of main): " + ", ".join(
                f"{f} ({c})" for f, c in hot.most_common(8)))
    tags = repo.run(["for-each-ref", "--sort=-creatordate", "--count=60", "--format=%(refname:short) %(creatordate:unix)",
                     "refs/tags"], net=False).out.splitlines()
    if tags:
        semv = [t for t in tags if re.match(r"^v?\d+\.\d+", t.split()[0])]
        latest = tags[0].split()
        put("tags", f"{len(tags)}{'+' if len(tags) >= 60 else ''} tags"
            + (f", releases like {semv[0].split()[0]}" if semv else "")
            + (f" · latest {latest[0]} ({time.strftime('%Y-%m-%d', time.gmtime(int(latest[1])))})"
               if len(latest) > 1 and latest[1].isdigit() else ""))
    files = repo.run(["ls-files"], net=False).out.splitlines()
    if files:
        ext = collections.Counter(os.path.splitext(f)[1].lower() or os.path.basename(f) for f in files)
        top = sorted(set(f.split("/")[0] + ("/" if "/" in f else "") for f in files))[:24]
        put("layout", f"{len(files)} tracked files · top level: " + " ".join(top) + " · kinds: " + ", ".join(
            f"{e} ({c})" for e, c in ext.most_common(6)))
        wf = [f for f in files if f.startswith(".github/workflows/")]
        if wf:
            put("ci", "GitHub Actions: " + ", ".join(os.path.basename(f) for f in wf[:8]))
        hooks = [f for f in files if f.startswith(".husky/") or f in (".pre-commit-config.yaml", "lefthook.yml",
                                                                       ".lefthook.yml")]
        hd = os.path.join(repo.common_dir, "hooks")
        local_hooks = [f for f in (os.listdir(hd) if os.path.isdir(hd) else []) if not f.endswith(".sample")]
        if hooks or local_hooks:
            put("hooks", "hooks: " + ", ".join(sorted(set(h.split("/")[0] for h in hooks)) + local_hooks)
                + " (commits run them)")
        if ".gitmodules" in files:
            put("submodules", "has submodules (.gitmodules)")
        try:
            with open(os.path.join(repo.root, ".gitattributes"), encoding="utf-8", errors="replace") as f:
                if "filter=lfs" in f.read():
                    put("lfs", "uses Git LFS (.gitattributes filter=lfs)")
        except OSError:
            pass
    cfg = []
    for k in ("pull.rebase", "pull.ff", "rerere.enabled", "commit.gpgsign", "merge.ff", "core.hooksPath",
              "init.defaultBranch", "push.autoSetupRemote"):
        v = repo.run(["config", "--get", k], net=False).out.strip()
        if v:
            cfg.append(f"{k}={v}")
    if cfg:
        put("config", "config: " + ", ".join(cfg))
    wt = [x for x in repo.run(["worktree", "list", "--porcelain"], net=False).out.splitlines() if x.startswith("worktree ")]
    if len(wt) > 1:
        put("worktrees", f"{len(wt)} worktrees: " + ", ".join(x[9:] for x in wt[:4]))
    return facts


def gg_mask(url: str) -> str:
    return re.sub(r"(?<=://)[^/@]+@", "", str(url or ""))


def merge_learned(old: Dict[str, Dict], new: Dict[str, Dict]) -> Tuple[Dict[str, Dict], List[str]]:
    """New auto facts replace old ones (what changed is kept as a 'change' fact); notes and lessons stay."""
    out = {k: v for k, v in old.items() if v.get("kind") != "auto" or k in new}
    changed = []
    for k, v in new.items():
        o = old.get(k)
        if o and o.get("kind") == "auto" and o.get("text") != v.get("text") and k in ("main", "merge_style",
                                                                                      "commit_style", "ci", "hooks"):
            changed.append(f"{k}: was \"{clip(o.get('text'), 120)}\"")
        v = dict(v, first=(o or {}).get("first") or v.get("seen"))
        out[k] = v
    return out, changed
