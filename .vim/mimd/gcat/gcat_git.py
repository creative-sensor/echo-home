#!/usr/bin/env python
"""
gcat's git layer: one repository, read through git itself (porcelain v2, for-each-ref, name-rev, merge-tree …), never
through an editor, a pager or a prompt. Nothing here changes the repository except Repo.run of a command the caller
decided to run (gcat_ops.py snapshots before every change).

  Repo(path)                       the work tree that holds path (root, git_dir, common_dir, name, key)
  repo.run(args) / repo.out(args)  git with gcat's environment (GIT_EDITOR=true, no prompts, C locale)
  repo.status()                    branch, upstream ↑↓, the operation in progress, conflicts, staged, unstaged,
                                   untracked (+ lines added/removed), stashes
  repo.branches()                  local (↑↓ vs main and upstream, merged, gone, stale), remote-only, tags
  repo.map(ref)                    where ref stands against main: fork point, commits only on it, new on main, graph
  repo.locate_commit / locate_file / search    a commit, a path (even deleted) or words, placed against main
  repo.predict(ours, theirs)       the files a merge / rebase would conflict on (git merge-tree, git >= 2.38)
  classify(args)                   read · write · danger, complex (a plan) and net (credentials) for a git command
"""
import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
from typing import Dict, List, Optional, Tuple

US = "\x1f"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
FMT_C = US.join(["%H", "%h", "%an", "%at", "%s", "%D", "%P"])

UNMERGED = {"DD": "both deleted", "AU": "added by us", "UD": "deleted by them", "UA": "added by them",
            "DU": "deleted by us", "AA": "both added", "UU": "both modified"}
XY_WORD = {"M": "modified", "T": "type changed", "A": "added", "D": "deleted", "R": "renamed", "C": "copied",
           "U": "unmerged", "?": "untracked", "!": "ignored"}


class GitError(Exception):
    pass


class Res:
    __slots__ = ("rc", "out", "err", "ms", "args")

    def __init__(self, rc: int, out: str, err: str, ms: float, args: List[str]):
        self.rc, self.out, self.err, self.ms, self.args = rc, out, err, ms, args

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def text(self) -> str:
        t = (self.out + ("\n" if self.out and self.err else "") + self.err).strip()
        return ANSI.sub("", t).replace("\r\n", "\n").replace("\r", "\n")


def ago(ts) -> str:
    try:
        d = max(0, time.time() - float(ts))
    except (TypeError, ValueError):
        return "?"
    for size, unit in ((31536000, "y"), (2592000, "mo"), (604800, "w"), (86400, "d"), (3600, "h"), (60, "m")):
        if d >= size:
            return f"{int(d // size)}{unit}"
    return "now"


def ago_text(ts) -> str:
    """'5m ago', 'just now' — for sentences (ago() is for columns)."""
    a = ago(ts)
    return "just now" if a == "now" else a if a == "?" else a + " ago"


def utc_day(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


def short(sha: str) -> str:
    return (sha or "")[:8]


# ---------------------------------------------------------------- what a command does
READ_SUB = {"status", "log", "show", "diff", "blame", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
            "describe", "name-rev", "merge-base", "for-each-ref", "shortlog", "grep", "whatchanged", "cherry",
            "range-diff", "count-objects", "check-ignore", "check-attr", "var", "help", "version", "show-ref",
            "merge-tree", "diff-tree", "diff-index", "diff-files", "verify-commit", "verify-tag", "show-branch",
            "annotate", "fsck", "ls-remote", "check-ref-format", "hash-object", "for-each-repo"}
NET_SUB = {"fetch", "pull", "push", "ls-remote", "clone", "remote"}
COMPLEX_SUB = {"rebase", "merge", "cherry-pick", "revert", "am", "pull", "filter-branch", "filter-repo"}


def split_cmd(cmd) -> List[str]:
    if isinstance(cmd, (list, tuple)):
        return [str(x) for x in cmd]
    return shlex.split(str(cmd or ""))


def _sub(args: List[str]) -> Tuple[str, List[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):   # git -c x=y / -C dir … before the subcommand
        i += 2 if args[i] in ("-c", "-C") else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


def classify(args) -> Dict:
    """read | write | danger for `git <args>`; complex = it must be a reviewed plan when the LLM wants it; net = it
    talks to a remote. why says what makes it so."""
    args = split_cmd(args)
    if args and args[0] == "git":
        args = args[1:]
    sub, rest = _sub(args)
    flags = set(a for a in rest if a.startswith("-"))
    words = [a for a in rest if not a.startswith("-")]
    level, why, complex_ = "write", "changes the repository", sub in COMPLEX_SUB
    if any(a in ("-c", "-C") for a in args[:2]) and sub == "":
        return {"level": "danger", "why": "unknown form", "complex": True, "net": False, "sub": sub}
    if sub in READ_SUB:
        level, why = "read", "reads"
        if sub == "fsck" and flags & {"--lost-found"}:
            level = "write"
    elif sub == "branch":
        if "-D" in flags or (flags & {"-d", "--delete"} and flags & {"-f", "--force"}) or "-f" in flags:
            level, why, complex_ = "danger", "deletes or moves a branch by force (its commits may be lost)", True
        elif flags & {"-d", "--delete"}:
            level, why = "write", "deletes a merged branch"
        elif flags & {"-m", "-M", "-c", "-C", "--move", "--copy", "-u", "--set-upstream-to", "--unset-upstream",
                      "--edit-description"} or (words and not flags & {"-l", "--list", "--contains", "--merged",
                                                                      "--no-merged", "--points-at", "-a", "-r",
                                                                      "--all", "--remotes", "--show-current"}):
            level, why = "write", "creates / renames a branch"
        else:
            level, why = "read", "lists branches"
    elif sub == "tag":
        if flags & {"-d", "--delete"}:
            level, why = "danger", "deletes a tag"
        elif words and not flags & {"-l", "--list", "--contains", "--points-at", "--merged", "--no-merged", "-n"}:
            level, why = "write", "creates a tag"
        else:
            level, why = "read", "lists tags"
    elif sub == "stash":
        verb = words[0] if words else "push"
        if verb in ("list", "show"):
            level, why = "read", "reads stashes"
        elif verb in ("drop", "clear"):
            level, why, complex_ = "danger", "throws stashed changes away", True
        elif verb in ("pop", "apply"):
            level, why = "write", "puts stashed changes back (may conflict)"
        else:
            level, why = "write", "stashes changes"
    elif sub == "remote":
        verb = words[0] if words else ""
        if verb in ("", "show", "get-url") or flags & {"-v", "--verbose"} and not words:
            level, why = "read", "reads remotes"
        elif verb in ("remove", "rm", "prune"):
            level, why = "danger", "removes a remote / its branches"
        else:
            level, why = "write", "changes remotes"
    elif sub == "config":
        if flags & {"--get", "--get-all", "--list", "-l", "--get-regexp", "--show-origin"} or len(words) <= 1:
            level, why = "read", "reads config"
        else:
            level, why = "write", "changes config"
    elif sub == "reflog":
        verb = words[0] if words else "show"
        if verb in ("expire", "delete"):
            level, why, complex_ = "danger", "drops reflog entries (undo history)", True
        else:
            level, why = "read", "reads the reflog"
    elif sub == "worktree":
        verb = words[0] if words else "list"
        level = "read" if verb == "list" else "danger" if verb == "remove" and flags & {"-f", "--force"} else "write"
        why = {"read": "lists worktrees", "write": "changes worktrees", "danger": "removes a worktree by force"}[level]
    elif sub == "reset":
        first = words[0] if words else ""
        if flags & {"--hard", "--merge"}:
            level, why, complex_ = "danger", "overwrites files and moves the branch (uncommitted work is lost)", True
        elif "--" in rest or (first == "HEAD" and len(words) > 1) or ("." in first and not re.search(r"[~^@]", first)):
            level, why = "write", "unstages paths"
        elif first and first != "HEAD" or flags & {"--soft", "--keep"}:
            level, why, complex_ = "write", "moves the branch to another commit", True
        else:
            level, why = "write", "unstages"
    elif sub == "checkout":
        if "--" in rest or flags & {"-f", "--force", "--ours", "--theirs", "-p", "--patch"} or \
                (words and words[0] == "."):
            level, why, complex_ = "danger", "overwrites files in the work tree", "--ours" not in flags and \
                "--theirs" not in flags
        else:
            level, why = "write", "switches HEAD"
    elif sub == "restore":
        if flags & {"--staged", "-S"} and not flags & {"--worktree", "-W"}:
            level, why = "write", "unstages"
        else:
            level, why, complex_ = "danger", "overwrites files in the work tree", True
    elif sub == "switch":
        level, why = ("danger", "throws local changes away") if flags & {"--discard-changes", "-f", "--force"} \
            else ("write", "switches branch")
        if flags & {"-C", "--force-create"}:
            level, why, complex_ = "danger", "resets an existing branch", True
    elif sub == "clean":
        if flags & {"-n", "--dry-run"}:
            level, why = "read", "lists what clean would delete"
        else:
            level, why, complex_ = "danger", "deletes untracked files (not in any snapshot if ignored)", True
    elif sub == "rm":
        level, why = ("write", "untracks files") if "--cached" in flags else ("danger", "deletes files")
    elif sub == "push":
        if flags & {"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--prune"} or \
                any(w.startswith("+") for w in words):
            level, why, complex_ = "danger", "rewrites branches on the remote", True
        elif flags & {"-d", "--delete"} or any(w.startswith(":") for w in words):
            level, why, complex_ = "danger", "deletes a branch on the remote", True
        else:
            level, why = "write", "publishes commits to the remote"
    elif sub in ("fetch",):
        level, why = ("danger", "prunes remote branches") if flags & {"--prune-tags"} else \
            ("write", "updates remote-tracking branches")
    elif sub in ("gc", "prune", "repack"):
        if sub == "gc" and not any(f.startswith("--prune") for f in flags):
            level, why = "write", "packs objects"
        else:
            level, why, complex_ = "danger", "removes unreachable objects (lost commits cannot come back)", True
    elif sub in ("filter-branch", "filter-repo", "replace", "update-ref", "symbolic-ref"):
        if sub == "symbolic-ref" and len(words) <= 1 and not flags & {"-d", "--delete"}:
            level, why = "read", "reads a symbolic ref"
        else:
            level, why, complex_ = "danger", "rewrites refs directly", True
    elif sub == "commit":
        level, why = "write", "records a commit"
        if "--amend" in flags:
            why = "rewrites the last commit"
    elif sub in ("rebase", "merge", "cherry-pick", "revert", "am", "pull"):
        if flags & {"--abort", "--quit"}:
            level, why, complex_ = "write", f"stops the {sub} in progress", False
        elif flags & {"--continue", "--skip"}:
            level, why, complex_ = "write", f"continues the {sub} in progress", False
        else:
            level, why = "write", {"rebase": "rewrites commits onto another base", "merge": "merges branches",
                                   "cherry-pick": "copies commits", "revert": "adds commits undoing others",
                                   "am": "applies patches", "pull": "fetches and merges / rebases"}[sub]
    elif sub in ("bisect",):
        verb = words[0] if words else ""
        level, why = ("read", "reads the bisect") if verb in ("log", "visualize", "view") else \
            ("write", "bisects")
    elif sub in ("notes",):
        verb = words[0] if words else "list"
        level, why = ("read", "reads notes") if verb in ("list", "show") else ("write", "changes notes")
    elif sub in ("submodule",):
        verb = words[0] if words else "status"
        level, why = ("read", "reads submodules") if verb in ("status", "summary", "foreach") else \
            ("write", "changes submodules")
    elif sub in ("add", "mv", "apply", "init", "update-index", "sparse-checkout", "lfs", "archive", "format-patch",
                 "clone", "maintenance", "rerere", "switch"):
        level, why = "write", f"{sub} changes files or the index"
    elif sub == "":
        level, why = "read", "nothing"
    return {"level": level, "why": why, "complex": bool(complex_), "net": sub in NET_SUB and level != "read" or
            sub in ("fetch", "pull", "push", "ls-remote", "clone"), "sub": sub}


def shape(args) -> str:
    """A command's shape for 'always': its subcommand, its verb (stash pop, remote add …) and flags — no paths, refs
    or messages."""
    args = split_cmd(args)
    if args and args[0] == "git":
        args = args[1:]
    sub, rest = _sub(args)
    out, skip = [sub], False
    words = [a for a in rest if not a.startswith("-")]
    if sub in ("stash", "remote", "worktree", "notes", "bisect", "submodule", "reflog", "lfs") and words:
        out.append(words[0])
    for a in rest:
        if skip:
            skip = False
            continue
        if a in ("-m", "--message", "-F", "--file"):
            out.append(a)
            skip = True
        elif a.startswith("-"):
            out.append(a.split("=")[0])
    return " ".join(out)


# ---------------------------------------------------------------- the repository
class Repo:
    def __init__(self, path: str, token_env: Optional[Dict[str, str]] = None):
        path = os.path.abspath(os.path.expanduser(path or "."))
        if os.path.isfile(path):
            path = os.path.dirname(path)
        r = self._raw(["rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"], cwd=path)
        if r.rc != 0:
            raise GitError(f"not a git work tree: {path} ({r.err.strip()[:200]})")
        top, gdir, common = (r.out.strip().split("\n") + ["", "", ""])[:3]
        self.root = os.path.realpath(top)
        self.git_dir = os.path.realpath(gdir)
        self.common_dir = os.path.realpath(common if os.path.isabs(common) else os.path.join(self.root, common))
        main_root = os.path.dirname(self.common_dir) if os.path.basename(self.common_dir) == ".git" else self.root
        self.name = os.path.basename(main_root.rstrip(os.sep)) or "repo"
        self.key = f"{self.name}-{hashlib.sha1(self.common_dir.encode()).hexdigest()[:6]}"
        self.token_env = token_env or {}
        self.lock = threading.RLock()
        self._main: Optional[str] = None
        self._ab: Dict[Tuple[str, str], Tuple[int, int]] = {}
        self.version = self._version()

    # ----- running git
    @staticmethod
    def env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        e = dict(os.environ)
        e.update({"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true",
                  "GIT_MERGE_AUTOEDIT": "no", "GIT_PAGER": "cat", "PAGER": "cat", "LC_ALL": "C", "LANG": "C",
                  "GCM_INTERACTIVE": "never", "GIT_OPTIONAL_LOCKS": "0", "SSH_ASKPASS_REQUIRE": "never",
                  "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND") or "ssh -o BatchMode=yes"})
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            e.pop(k, None)
        if extra:
            e.update(extra)
        return e

    @classmethod
    def _raw(cls, args: List[str], cwd: str, env: Optional[Dict[str, str]] = None, input_: Optional[str] = None,
             timeout: float = 60) -> Res:
        t0 = time.time()
        full = ["git", "-c", "core.quotepath=false", "-c", "color.ui=never"] + list(args)
        try:
            p = subprocess.run(full, cwd=cwd, env=cls.env(env), input=input_, capture_output=True, timeout=timeout,
                               text=True, encoding="utf-8", errors="replace")
            return Res(p.returncode, p.stdout, p.stderr, (time.time() - t0) * 1000, list(args))
        except subprocess.TimeoutExpired as e:
            return Res(124, (e.stdout or "") if isinstance(e.stdout, str) else "",
                       f"timed out after {timeout:.0f} s", (time.time() - t0) * 1000, list(args))
        except OSError as e:
            return Res(127, "", f"cannot run git: {e}", 0, list(args))

    def run(self, args, env: Optional[Dict[str, str]] = None, input_: Optional[str] = None,
            timeout: float = 120, net: Optional[bool] = None) -> Res:
        args = split_cmd(args)
        if args and args[0] == "git":
            args = args[1:]
        e = dict(env or {})
        if net is None:
            net = classify(args)["net"]
        if net and self.token_env.get("GH_TOKEN"):
            e.update(self.token_env)   # gh answers as the credential helper for github https remotes
            args = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"] + args
        return self._raw(args, self.root, e, input_, timeout)

    def out(self, args, timeout: float = 60) -> str:
        r = self.run(args, timeout=timeout, net=False)
        if r.rc != 0:
            raise GitError(f"git {' '.join(split_cmd(args))[:120]}: {(r.err or r.out).strip()[:300]}")
        return r.out

    def ok(self, args) -> bool:
        return self.run(args, net=False).rc == 0

    def _version(self) -> Tuple[int, int]:
        m = re.search(r"(\d+)\.(\d+)", self._raw(["version"], self.root).out)
        return (int(m.group(1)), int(m.group(2))) if m else (2, 0)

    # ----- refs
    def head(self) -> Dict:
        sym = self.run(["symbolic-ref", "-q", "HEAD"], net=False).out.strip()
        oid = self.run(["rev-parse", "-q", "--verify", "HEAD"], net=False).out.strip()
        branch = sym[len("refs/heads/"):] if sym.startswith("refs/heads/") else None
        return {"branch": branch, "sym": sym or None, "oid": oid or None, "detached": not sym,
                "unborn": bool(sym) and not oid}

    def refs(self) -> Dict[str, str]:
        out = {}
        for line in self.run(["for-each-ref", "--format=%(objectname) %(refname)"], net=False).out.splitlines():
            oid, _, name = line.partition(" ")
            if name and not name.startswith("refs/gcat/"):
                out[name] = oid
        return out

    def exists(self, ref: str) -> bool:
        return self.ok(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"])

    def oid(self, ref: str) -> Optional[str]:
        r = self.run(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], net=False)
        return r.out.strip() if r.rc == 0 else None

    def main_branch(self, refresh: bool = False) -> str:
        """main's name: origin/HEAD, else main / master / trunk / develop, else the current branch."""
        if self._main and not refresh:
            return self._main
        name = ""
        r = self.run(["symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"], net=False)
        if r.rc == 0 and r.out.strip():
            name = r.out.strip().split("/", 1)[-1]
        if not name:
            for cand in ("main", "master", "trunk", "develop", "development"):
                if self.ok(["show-ref", "-q", "--verify", f"refs/heads/{cand}"]) or \
                        self.ok(["show-ref", "-q", "--verify", f"refs/remotes/origin/{cand}"]):
                    name = cand
                    break
        if not name:
            name = self.head().get("branch") or "main"
        self._main = name
        return name

    def main_ref(self) -> str:
        """The ref main stands for: the local branch, else origin/<main>."""
        m = self.main_branch()
        if self.ok(["show-ref", "-q", "--verify", f"refs/heads/{m}"]):
            return m
        if self.ok(["show-ref", "-q", "--verify", f"refs/remotes/origin/{m}"]):
            return f"origin/{m}"
        return m

    def ahead_behind(self, a: str, b: str) -> Tuple[int, int]:
        """(commits on a not on b, commits on b not on a)"""
        oa, ob = self.oid(a), self.oid(b)
        if not oa or not ob:
            return (0, 0)
        key = (oa, ob)
        if key in self._ab:
            return self._ab[key]
        r = self.run(["rev-list", "--left-right", "--count", f"{oa}...{ob}"], net=False)
        try:
            x, y = r.out.split()
            v = (int(x), int(y))
        except ValueError:
            v = (0, 0)
        if len(self._ab) > 4000:
            self._ab.clear()
        self._ab[key] = v
        return v

    def remotes(self) -> Dict[str, str]:
        out = {}
        for line in self.run(["remote", "-v"], net=False).out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] not in out:
                out[parts[0]] = parts[1]
        return out

    def github(self) -> Optional[str]:
        """owner/name of the first GitHub remote (origin first)."""
        rem = self.remotes()
        for name in sorted(rem, key=lambda n: (n != "origin", n != "upstream", n)):
            m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", rem[name])
            if m:
                return f"{m.group(1)}/{m.group(2)}"
        return None

    # ----- the operation in progress (per work tree)
    def _read(self, *parts) -> str:
        try:
            with open(os.path.join(self.git_dir, *parts), encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except OSError:
            return ""

    def in_progress(self) -> Dict:
        g = self.git_dir
        if os.path.isdir(os.path.join(g, "rebase-merge")):
            d = "rebase-merge"
            info = {"op": "rebase", "step": self._read(d, "msgnum"), "total": self._read(d, "end"),
                    "onto": self._read(d, "onto"), "head_name": self._read(d, "head-name"),
                    "stopped": self._read(d, "stopped-sha"), "interactive": os.path.exists(os.path.join(g, d,
                                                                                                      "interactive"))}
        elif os.path.isdir(os.path.join(g, "rebase-apply")):
            d = "rebase-apply"
            am = os.path.exists(os.path.join(g, d, "applying"))
            info = {"op": "am" if am else "rebase", "step": self._read(d, "next"), "total": self._read(d, "last"),
                    "onto": self._read(d, "onto"), "head_name": self._read(d, "head-name"), "stopped": ""}
        elif os.path.exists(os.path.join(g, "MERGE_HEAD")):
            info = {"op": "merge", "theirs": self._read("MERGE_HEAD").split("\n")[0],
                    "msg": self._read("MERGE_MSG").split("\n")[0]}
        elif os.path.exists(os.path.join(g, "CHERRY_PICK_HEAD")):
            info = {"op": "cherry-pick", "theirs": self._read("CHERRY_PICK_HEAD")}
        elif os.path.exists(os.path.join(g, "REVERT_HEAD")):
            info = {"op": "revert", "theirs": self._read("REVERT_HEAD")}
        elif os.path.exists(os.path.join(g, "BISECT_LOG")):
            info = {"op": "bisect", "start": self._read("BISECT_START")}
        else:
            return {}
        hn = info.get("head_name") or ""
        if hn.startswith("refs/heads/"):
            info["branch"] = hn[len("refs/heads/"):]
        if info.get("onto"):
            info["onto_name"] = self.name_of(info["onto"])
        return info

    def name_of(self, oid: str) -> str:
        r = self.run(["name-rev", "--name-only", "--no-undefined", "--exclude=refs/tags/*", oid], net=False)
        return r.out.strip() if r.rc == 0 else short(oid)

    def context_branch(self) -> str:
        """The branch the work is on: HEAD's branch, the branch a rebase in progress rewrites, else @<sha>."""
        h = self.head()
        if h["branch"]:
            return h["branch"]
        ip = self.in_progress()
        if ip.get("branch"):
            return ip["branch"]
        return "@" + short(h.get("oid") or "") if h.get("oid") else "@detached"

    # ----- status
    def status(self) -> Dict:
        r = self.run(["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--show-stash"],
                     net=False)
        if r.rc != 0:
            raise GitError(r.err.strip()[:300])
        st = {"branch": None, "oid": None, "upstream": None, "ahead": 0, "behind": 0, "stash": 0,
              "staged": [], "unstaged": [], "untracked": [], "conflicts": []}
        recs = r.out.split("\0")
        i = 0
        while i < len(recs):
            rec = recs[i]
            i += 1
            if not rec:
                continue
            if rec.startswith("# "):
                k, _, v = rec[2:].partition(" ")
                if k == "branch.oid":
                    st["oid"] = None if v == "(initial)" else v
                elif k == "branch.head":
                    st["branch"] = None if v == "(detached)" else v
                elif k == "branch.upstream":
                    st["upstream"] = v
                elif k == "branch.ab":
                    m = re.match(r"\+(\d+) -(\d+)", v)
                    if m:
                        st["ahead"], st["behind"] = int(m.group(1)), int(m.group(2))
                elif k == "stash":
                    st["stash"] = int(v or 0)
                continue
            kind = rec[0]
            if kind == "?":
                st["untracked"].append({"path": rec[2:], "x": "?", "y": "?", "word": "untracked"})
            elif kind in ("1", "2"):
                parts = rec.split(" ", 8 if kind == "1" else 9)
                xy = parts[1]
                path = parts[-1]
                orig = None
                if kind == "2":
                    orig = recs[i] if i < len(recs) else None
                    i += 1
                e = {"path": path, "orig": orig, "x": xy[0], "y": xy[1], "sub": parts[2] != "N..."}
                if xy[0] != ".":
                    st["staged"].append(dict(e, word=XY_WORD.get(xy[0], xy[0])))
                if xy[1] != ".":
                    st["unstaged"].append(dict(e, word=XY_WORD.get(xy[1], xy[1])))
            elif kind == "u":
                parts = rec.split(" ", 10)
                st["conflicts"].append({"path": parts[-1], "xy": parts[1],
                                        "word": UNMERGED.get(parts[1], parts[1])})
        st["numstat_staged"] = self.numstat(True)
        st["numstat"] = self.numstat(False)
        st["in_progress"] = self.in_progress()
        st["detached"] = st["branch"] is None
        return st

    def numstat(self, cached: bool) -> Dict[str, Tuple[str, str]]:
        r = self.run(["diff", "--numstat", "-z", "--no-renames"] + (["--cached"] if cached else []), net=False)
        out = {}
        for rec in r.out.split("\0"):
            parts = rec.split("\t")
            if len(parts) == 3:
                out[parts[2].strip()] = (parts[0], parts[1])
        return out

    def stashes(self) -> List[Dict]:
        out = []
        r = self.run(["stash", "list", f"--format=%gd{US}%H{US}%ct{US}%gs"], net=False)
        for line in r.out.splitlines():
            p = line.split(US)
            if len(p) >= 4:
                out.append({"ref": p[0], "oid": p[1], "ts": p[2], "msg": p[3]})
        return out

    def dirty(self) -> bool:
        r = self.run(["status", "--porcelain", "--untracked-files=normal"], net=False)
        return bool(r.out.strip())

    # ----- branches
    def branches(self, with_ab: int = 80) -> Dict:
        main = self.main_branch()
        mref = self.main_ref()
        fmt = US.join(["%(refname)", "%(objectname)", "%(upstream)", "%(upstream:track)", "%(committerdate:unix)",
                       "%(subject)", "%(authorname)", "%(HEAD)", "%(symref)"])
        r = self.run(["for-each-ref", f"--format={fmt}", "--sort=-committerdate", "refs/heads", "refs/remotes"],
                     net=False)
        local, remote = [], []
        for line in r.out.splitlines():
            p = line.split(US)
            if len(p) < 9:
                continue
            ref, oid, up, track, ts, subj, author, head, symref = p[:9]
            if symref:
                continue
            item = {"ref": ref, "oid": oid, "upstream": up[len("refs/remotes/"):] if up.startswith("refs/remotes/")
                    else up[len("refs/heads/"):] if up.startswith("refs/heads/") else up,
                    "track": track, "ts": ts, "subject": subj, "author": author, "head": head == "*"}
            m = re.search(r"ahead (\d+)", track)
            item["up_ahead"] = int(m.group(1)) if m else 0
            m = re.search(r"behind (\d+)", track)
            item["up_behind"] = int(m.group(1)) if m else 0
            item["gone"] = "gone" in track
            if ref.startswith("refs/heads/"):
                item["name"] = ref[len("refs/heads/"):]
                local.append(item)
            else:
                item["name"] = ref[len("refs/remotes/"):]
                remote.append(item)
        merged = set(x.strip() for x in self.run(["branch", "--format=%(refname:short)", "--merged", mref],
                                                 net=False).out.splitlines() if x.strip()) if self.exists(mref) else set()
        for k, b in enumerate(local):
            b["merged"] = b["name"] in merged and b["name"] != main
            if k < with_ab and b["name"] != main and self.exists(mref):
                b["ahead"], b["behind"] = self.ahead_behind(b["ref"], mref)
        tracked = {b["upstream"] for b in local if b.get("upstream")}
        names = {b["name"] for b in local}
        rem_only = [x for x in remote if x["name"] not in tracked and x["name"].split("/", 1)[-1] not in names]
        tags = []
        tr = self.run(["for-each-ref", "--sort=-creatordate", "--count=40",
                       f"--format=%(refname:short){US}%(objectname){US}%(creatordate:unix){US}%(subject)",
                       "refs/tags"], net=False)
        for line in tr.out.splitlines():
            p = line.split(US)
            if len(p) >= 4:
                tags.append({"name": p[0], "oid": p[1], "ts": p[2], "subject": p[3]})
        return {"main": main, "main_ref": mref, "local": local, "remote": remote, "remote_only": rem_only,
                "tags": tags}

    # ----- commits
    def commits(self, rev_args: List[str], n: int = 40) -> List[Dict]:
        r = self.run(["log", f"--format={FMT_C}", f"-n{n}"] + rev_args, net=False)
        out = []
        for line in r.out.splitlines():
            p = line.split(US)
            if len(p) >= 7:
                out.append({"oid": p[0], "h": p[1], "author": p[2], "ts": p[3], "subject": p[4], "refs": p[5],
                            "parents": p[6].split()})
        return out

    def count(self, rev: str) -> int:
        r = self.run(["rev-list", "--count", rev], net=False)
        try:
            return int(r.out.strip())
        except ValueError:
            return 0

    def graph(self, rev_args: List[str], n: int = 60) -> List[Dict]:
        """git log --graph, each line split into its graph part and its commit (sha, refs, subject, age, author)."""
        fmt = US.join(["%h", "%D", "%s", "%at", "%an"])
        r = self.run(["log", "--graph", f"--format={US}{fmt}", f"-n{n}"] + rev_args, net=False)
        out = []
        for line in r.out.splitlines():
            if US in line:
                g, _, rest = line.partition(US)
                p = rest.split(US)
                out.append({"g": g, "h": p[0], "refs": p[1] if len(p) > 1 else "", "subject": p[2] if len(p) > 2
                            else "", "ts": p[3] if len(p) > 3 else "", "author": p[4] if len(p) > 4 else ""})
            else:
                out.append({"g": line})
        return out

    def merge_base(self, a: str, b: str) -> Optional[str]:
        r = self.run(["merge-base", a, b], net=False)
        return r.out.strip() if r.rc == 0 and r.out.strip() else None

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.ok(["merge-base", "--is-ancestor", a, b])

    def map(self, ref: Optional[str] = None) -> Dict:
        """Where ref (HEAD) stands against main."""
        mref = self.main_ref()
        h = self.head()
        ref = ref or "HEAD"
        name = ref if ref != "HEAD" else (h.get("branch") or ("@" + short(h.get("oid") or "")))
        d = {"ref": ref, "name": name, "main": mref, "main_name": self.main_branch()}
        if not self.exists(ref):
            d["error"] = f"{ref} has no commit yet"
            return d
        if not self.exists(mref) or self.oid(mref) == self.oid(ref):
            d["same"] = self.exists(mref)
            d["graph"] = self.graph([ref], 40)
            d["ahead"] = d["behind"] = 0
            return d
        fork = self.merge_base(mref, ref)
        d["fork"] = fork
        if fork:
            fc = self.commits([fork, "-1"], 1)
            d["fork_c"] = fc[0] if fc else None
        d["ahead"], d["behind"] = self.ahead_behind(ref, mref)
        d["mine"] = self.commits([f"{mref}..{ref}"], 40)
        d["theirs"] = self.commits([f"{ref}..{mref}"], 15)
        d["graph"] = self.graph(["--boundary", f"{mref}...{ref}"], 60)
        up = self.run(["rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{ref}@{{upstream}}"], net=False)
        if up.rc == 0 and up.out.strip():
            d["upstream"] = up.out.strip()
            d["up_ahead"], d["up_behind"] = self.ahead_behind(ref, d["upstream"])
            unpushed = set(c["oid"] for c in self.commits([f"{d['upstream']}..{ref}"], 200))
            for c in d["mine"]:
                c["unpushed"] = c["oid"] in unpushed
        if fork:
            d["predict"] = self.predict(ref, mref)
        return d

    # ----- conflicts
    def predict(self, ours: str, theirs: str) -> Optional[List[str]]:
        """Files merging theirs into ours would conflict on (None: this git cannot tell, git < 2.38)."""
        if self.version < (2, 38):
            return None
        r = self.run(["merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs], net=False)
        if r.rc == 0:
            return []
        if r.rc == 1:
            lines = r.out.strip().split("\n")
            return [x for x in lines[1:] if x.strip()]
        return None

    def conflict_hunks(self, path: str, limit: int = 12) -> Dict:
        """The conflict regions of a file in the work tree (markers), with their line numbers."""
        full = os.path.join(self.root, path)
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                lines = f.read().split("\n")
        except OSError as e:
            return {"path": path, "error": str(e), "hunks": []}
        hunks, cur = [], None
        for i, ln in enumerate(lines, 1):
            if ln.startswith("<<<<<<< "):
                cur = {"start": i, "ours_label": ln[8:], "ours": [], "base": [], "theirs": [], "part": "ours"}
            elif cur and ln.startswith("||||||| "):
                cur["part"] = "base"
            elif cur and ln == "=======":
                cur["part"] = "theirs"
            elif cur and ln.startswith(">>>>>>> "):
                cur["end"], cur["theirs_label"] = i, ln[8:]
                cur.pop("part")
                hunks.append(cur)
                cur = None
            elif cur:
                cur[cur["part"]].append(ln)
        return {"path": path, "lines": len(lines), "hunks": hunks[:limit], "total": len(hunks)}

    # ----- locate
    def _name_rev(self, oid: str, ref: str) -> str:
        full = ref if ref.startswith("refs/") else (f"refs/heads/{ref}" if self.ok(
            ["show-ref", "-q", "--verify", f"refs/heads/{ref}"]) else f"refs/remotes/{ref}")
        r = self.run(["name-rev", "--name-only", f"--refs={full}", oid], net=False)
        v = r.out.strip()
        return "" if r.rc != 0 or v in ("undefined", "") else v

    def locate_commit(self, rev: str) -> Dict:
        oid = self.oid(rev)
        if not oid:
            raise GitError(f"no commit {rev}")
        mref = self.main_ref()
        fmt = "%x00".join(["%H", "%h", "%an", "%at", "%cn", "%ct", "%P", "%s", "%b"])
        p = self.out(["show", "-s", f"--format={fmt}", oid]).split("\0")
        d = {"oid": p[0], "h": p[1], "author": p[2], "ts": p[3], "committer": p[4], "cts": p[5],
             "parents": p[6].split(), "subject": p[7], "body": (p[8] if len(p) > 8 else "").strip(), "main": mref}
        base = d["parents"][0] if d["parents"] else None
        ns = self.run(["diff", "--name-status", "--find-renames", base, oid] if base else
                      ["show", "--name-status", "--format=", oid], net=False)
        d["files"] = [ln.split("\t") for ln in ns.out.splitlines() if "\t" in ln][:60]
        d["nfiles"] = len([ln for ln in ns.out.splitlines() if "\t" in ln])
        st = self.run(["diff", "--shortstat", base, oid] if base else ["show", "--shortstat", "--format=", oid],
                      net=False)
        d["shortstat"] = st.out.strip()
        d["in_main"] = self.exists(mref) and self.is_ancestor(oid, mref)
        d["head_has"] = self.is_ancestor(oid, "HEAD") if self.exists("HEAD") else False
        if d["in_main"]:
            nr = self._name_rev(oid, mref)
            d["name_rev"] = nr
            m = re.match(r"^([^\^]+?)(\^2.*)?$", nr or "")
            if m and m.group(2):     # came into main through a merge: main~N is that merge
                mc = self.commits([m.group(1), "-1"], 1)
                d["merged_by"] = mc[0] if mc else None
            dist = re.search(r"~(\d+)", (m.group(1) if m else "") or "")
            d["main_dist"] = int(dist.group(1)) if dist else 0
        else:
            d["main_dist"] = None
        br = self.run(["branch", "-a", "--contains", oid, "--format=%(refname:short)"], net=False)
        d["branches"] = [x.strip() for x in br.out.splitlines() if x.strip() and "HEAD" not in x][:40]
        tg = self.run(["tag", "--contains", oid, "--sort=creatordate"], net=False)
        tags = [x.strip() for x in tg.out.splitlines() if x.strip()]
        d["first_tag"], d["ntags"] = (tags[0] if tags else None), len(tags)
        if not d["in_main"]:
            fork = self.merge_base(oid, mref) if self.exists(mref) else None
            d["fork"] = fork
            d["after_fork"] = self.count(f"{fork}..{oid}") if fork else None
            if d["branches"]:
                tip = d["branches"][0]
                d["to_tip"] = self.count(f"{oid}..{tip}")
                d["tip"] = tip
        d["reachable"] = bool(d["branches"]) or d["in_main"] or d["ntags"] > 0
        return d

    def rel(self, path: str) -> str:
        p = os.path.expanduser(str(path or "").strip())
        if os.path.isabs(p):
            rp = os.path.realpath(p)
            if rp.startswith(self.root + os.sep) or rp == self.root:
                return os.path.relpath(rp, self.root)
            return os.path.relpath(p, self.root)
        p = os.path.normpath(p)
        return p[2:] if p.startswith("./") else p

    def locate_file(self, path: str) -> Dict:
        rel = self.rel(path)
        mref = self.main_ref()
        d = {"path": rel, "main": mref, "exists": os.path.exists(os.path.join(self.root, rel))}
        st = self.run(["status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignored=matching", "--", rel],
                      net=False)
        wt = "clean"
        for rec in st.out.split("\0"):
            if not rec:
                continue
            if rec[0] == "?":
                wt = "untracked"
            elif rec[0] == "!":
                wt = "ignored"
            elif rec[0] == "u":
                wt = "conflict: " + UNMERGED.get(rec.split(" ")[1], "unmerged")
            elif rec[0] in "12":
                xy = rec.split(" ")[1]
                bits = []
                if xy[0] != ".":
                    bits.append("staged " + XY_WORD.get(xy[0], xy[0]))
                if xy[1] != ".":
                    bits.append(XY_WORD.get(xy[1], xy[1]) + " (not staged)")
                wt = ", ".join(bits) or "clean"
            break
        d["worktree"] = wt
        has = lambda ref: self.ok(["cat-file", "-e", f"{ref}:{rel}"])  # noqa: E731
        d["in_head"] = self.exists("HEAD") and has("HEAD")
        d["in_main"] = self.exists(mref) and has(mref)
        fork = self.merge_base("HEAD", mref) if self.exists(mref) and self.exists("HEAD") else None
        d["fork"] = fork
        d["at_fork"] = bool(fork) and has(fork)
        if fork:
            a = self.run(["diff", "--name-status", "--find-renames", fork, "HEAD", "--", rel], net=False).out.strip()
            b = self.run(["diff", "--name-status", "--find-renames", fork, mref, "--", rel], net=False).out.strip()
            d["on_branch"] = a.split("\t")[0] if a else ""
            d["on_main"] = b.split("\t")[0] if b else ""
            na = self.run(["diff", "--numstat", fork, "HEAD", "--", rel], net=False).out.split()
            nb = self.run(["diff", "--numstat", fork, mref, "--", rel], net=False).out.split()
            d["branch_stat"] = na[:2] if len(na) >= 2 else None
            d["main_stat"] = nb[:2] if len(nb) >= 2 else None
        branch_only = set(x for x in self.run(["rev-list", f"{mref}..HEAD"], net=False).out.split()) \
            if fork else set()
        fmt = US.join(["%H", "%h", "%at", "%an", "%s"])
        hist = []
        lg = self.run(["log", "--follow", "--name-status", f"--format={US}{fmt}", "-n", "12", "--", rel], net=False)
        cur = None
        for line in lg.out.splitlines():
            if line.startswith(US):
                p = line[1:].split(US)
                cur = {"oid": p[0], "h": p[1], "ts": p[2], "author": p[3], "subject": p[4] if len(p) > 4 else "",
                       "mine": p[0] in branch_only}
                hist.append(cur)
            elif cur is not None and "\t" in line:
                parts = line.split("\t")
                cur["st"] = parts[0][:1]
                if parts[0].startswith("R") and len(parts) >= 3:
                    cur["from"] = parts[1]
        d["history"] = hist
        if not d["in_head"]:
            dl = self.run(["log", "--all", "--diff-filter=D", f"--format={fmt}", "-n", "3", "--", rel], net=False)
            dels = []
            for line in dl.out.splitlines():
                p = line.split(US)
                if len(p) >= 5:
                    c = {"oid": p[0], "h": p[1], "ts": p[2], "author": p[3], "subject": p[4]}
                    c["in_main"] = self.exists(mref) and self.is_ancestor(p[0], mref)
                    c["in_head"] = self.is_ancestor(p[0], "HEAD")
                    dels.append(c)
            d["deleted"] = dels
            if not dels and not hist:
                al = self.run(["log", "--all", f"--format={fmt}", "-n", "5", "--", rel], net=False)
                d["elsewhere"] = [dict(zip(("oid", "h", "ts", "author", "subject"), ln.split(US)))
                                  for ln in al.out.splitlines() if ln.count(US) >= 4]
        return d

    def search(self, q: str, limit: int = 30) -> Dict:
        """Words → branches, tags, files (also deleted ones), commit messages; -S <text> → the pickaxe."""
        q = (q or "").strip()
        out = {"q": q, "branches": [], "tags": [], "files": [], "deleted": [], "commits": []}
        if not q:
            return out
        if q.startswith("-S ") or q.startswith("-G "):
            flag, text = q[:2], q[3:].strip()
            out["commits"] = self.commits(["--all", flag + text], limit)
            out["pickaxe"] = text
            return out
        low = q.lower()
        for line in self.run(["for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes"],
                             net=False).out.splitlines():
            if low in line.lower() and not line.endswith("/HEAD"):
                out["branches"].append(line)
        for line in self.run(["tag", "-l"], net=False).out.splitlines():
            if low in line.lower():
                out["tags"].append(line)
        out["branches"], out["tags"] = out["branches"][:limit], out["tags"][:15]
        files = self.run(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], net=False).out.split("\0")
        pat = low.replace("*", "")
        out["files"] = [f for f in files if f and pat in f.lower()][:limit]
        if len(out["files"]) < limit:
            known = set(f for f in files if f)
            dl = self.run(["log", "--all", "--diff-filter=D", "--name-only", "--format=", "-n", "3000"], net=False)
            seen = set()
            for f in dl.out.splitlines():
                if f and pat in f.lower() and f not in known and f not in seen:
                    seen.add(f)
                    out["deleted"].append(f)
                    if len(seen) >= 15:
                        break
        out["commits"] = self.commits(["--all", "-i", f"--grep={q}"], limit)
        if re.fullmatch(r"[0-9a-fA-F]{4,40}", q):
            oid = self.oid(q)
            if oid:
                out["sha"] = oid
        return out

    def resolve(self, q: str) -> Tuple[str, str]:
        """What q names: ("commit", oid) · ("branch", name) · ("file", path) · ("search", q)."""
        q = (q or "").strip()
        if not q:
            return "search", q
        for pfx in ("refs/heads/", "refs/remotes/"):
            if self.ok(["show-ref", "-q", "--verify", pfx + q]):
                return "branch", q
        if self.ok(["show-ref", "-q", "--verify", "refs/tags/" + q]):
            return "commit", self.oid(q) or q
        if re.fullmatch(r"[0-9a-fA-F]{4,40}", q) or re.match(r"^(HEAD|@|[\w./-]+)([~^]\d*)+$", q):
            oid = self.oid(q)
            if oid:
                return "commit", oid
        rel = self.rel(q)
        if os.path.exists(os.path.join(self.root, rel)) or self.ok(["cat-file", "-e", f"HEAD:{rel}"]) or \
                ("/" in q or "." in q) and self.run(["log", "--all", "-n", "1", "--format=%h", "--", rel],
                                                    net=False).out.strip():
            return "file", rel
        return "search", q

    # ----- diffs for the MAP pane
    def diff(self, path: Optional[str] = None, staged: bool = False, rev: Optional[str] = None,
             limit: int = 1500) -> List[str]:
        args = ["diff", "--no-ext-diff", "--find-renames"]
        if rev:
            args = ["show", "--no-ext-diff", "--format=", "--find-renames", rev]
        elif staged:
            args.append("--cached")
        if path:
            args += ["--", path]
        r = self.run(args, net=False)
        lines = r.out.split("\n")
        if not r.out.strip() and path and not rev and not staged:
            full = os.path.join(self.root, path)
            if os.path.isfile(full):    # untracked: the file itself, as an addition
                try:
                    with open(full, encoding="utf-8", errors="replace") as f:
                        body = f.read(200000).split("\n")
                    lines = [f"+++ {path} (untracked)"] + ["+" + x for x in body]
                except OSError:
                    pass
        if len(lines) > limit:
            lines = lines[:limit] + [f"… {len(lines) - limit} more lines"]
        return lines
