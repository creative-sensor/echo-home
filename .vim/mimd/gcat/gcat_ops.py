#!/usr/bin/env python
"""
gcat's operations: every change to the repository goes through Ops.run, so it is backed up, snapshotted, logged and
undoable at the git level (not a revert commit: refs, HEAD, the index and the files come back as they were).

  Backup     before gcat's first change of a (UTC) day, the repository's .git folder (the common dir, so worktrees
             too) is copied to <backup dir>/<repo name>.YYYY-MM-DD (default ~/tmp/dotgit). A commit lost later
             (gc, a deleted branch) is fetched back from these copies when an undo needs it.
  Snapshot   before and after each change: every ref (branches, tags, the stash list), HEAD (attached or
             detached), the index (a tree) and the work tree (a tree of every file git would see, untracked included,
             ignored ones not). The trees and the blobs only they need are written to a side store in gcat's memory
             (repos/<key>/snap.git) — nothing is added to your repository: no refs, no objects.
  Op log     repos/<key>/ops.jsonl: k, when (UTC), by (gcat · you · plan · external · undo), the command, the branch,
             the snapshots before / after, the result. Changes made outside gcat (a terminal, an IDE) are seen by the
             watcher (refs, HEAD, the index) and logged as "external" with the refs before / after.
  Undo       Ops.undo(k): back to before op k (and every op after it). Exact (files too) when nothing changed since
             the last op; otherwise you choose: exact (your later edits stay in the undo's own snapshot) or keep
             (branches move back, files follow as a checkout would, your edits stay). An external commit comes back
             staged (like reset --soft). An undo is an op too: Ops.redo() undoes it. Remote-tracking branches are left
             alone (they mirror the remote: a push cannot be undone here).
  Plans      a chain of steps (git / gh commands, or manual ones) reviewed before it runs, run all at once or step by
             step; a conflict pauses it (resolve, then continue), a failure stops it; undo goes back to before it.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import gcat_git as gg
from gcat_graph import append_jsonl, clip, line1, load_yaml, read_jsonl, save_yaml, utc_now

SECRET = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|(?<=://)[^/\s:@]+:[^/\s@]+(?=@))")


def mask(text) -> str:
    return SECRET.sub("***", "" if text is None else str(text))


def utc_date() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def du(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def human(n) -> str:
    n = float(n or 0)
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


# ---------------------------------------------------------------- snapshots
class Snapshots:
    def __init__(self, repo: gg.Repo, rdir: str, max_file: int = 50 << 20):
        self.repo, self.rdir, self.max_file = repo, rdir, max_file
        self.sdir = os.path.join(rdir, "snaps")
        self.side = os.path.join(rdir, "snap.git")
        os.makedirs(self.sdir, exist_ok=True)
        if not os.path.isdir(os.path.join(self.side, "objects")):
            subprocess.run(["git", "init", "-q", "--bare", self.side], capture_output=True)
        self.main_objects = os.path.join(repo.common_dir, "objects")
        self.side_objects = os.path.join(self.side, "objects")
        self.seq = 0
        for f in os.listdir(self.sdir):
            m = re.match(r"s(\d+)\.json$", f)
            if m:
                self.seq = max(self.seq, int(m.group(1)))

    def _w(self) -> Dict[str, str]:       # write into the side store, reading the repository's objects too
        return {"GIT_OBJECT_DIRECTORY": self.side_objects, "GIT_ALTERNATE_OBJECT_DIRECTORIES": self.main_objects}

    def _r(self) -> Dict[str, str]:       # the repository reads the side store's objects too
        return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": self.side_objects}

    def _copy_objects(self, oids: List[str], to_side: bool) -> int:
        """Copy objects (blobs, trees) between the repository and the side store (a pack piped through)."""
        oids = [o for o in dict.fromkeys(oids) if o and not re.fullmatch(r"0+", o)]
        if not oids:
            return 0
        env = gg.Repo.env()
        if to_side:
            src = dict(env, GIT_DIR=self.repo.common_dir)
            dst = dict(env, GIT_DIR=self.side)
        else:
            src = dict(env, GIT_DIR=self.side, GIT_ALTERNATE_OBJECT_DIRECTORIES=self.main_objects)
            dst = dict(env, GIT_DIR=self.repo.common_dir)
        p1 = subprocess.Popen(["git", "pack-objects", "--stdout", "-q"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=src, cwd=self.repo.root)
        p2 = subprocess.Popen(["git", "unpack-objects", "-q"], stdin=p1.stdout, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env=dst, cwd=self.repo.root)
        p1.stdout.close()
        p1.stdin.write(("\n".join(oids) + "\n").encode())
        p1.stdin.close()
        p2.wait(300)
        p1.wait(300)
        return len(oids)

    def path(self, sid: str) -> str:
        return os.path.join(self.sdir, f"{sid}.json")

    def load(self, sid: Optional[str]) -> Optional[Dict]:
        if not sid:
            return None
        try:
            with open(self.path(sid), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def take(self, why: str = "", files: bool = True) -> Dict:
        """A snapshot of the refs, HEAD, the stash list, and (files) the index and the work tree."""
        repo = self.repo
        self.seq += 1
        sid = f"s{self.seq}"
        h = repo.head()
        snap = {"id": sid, "ts": utc_now(), "why": why, "head": {"sym": h["sym"], "oid": h["oid"]},
                "branch": repo.context_branch(), "refs": repo.refs(),
                "stash": [{"oid": s["oid"], "msg": s["msg"]} for s in repo.stashes()],
                "in_progress": repo.in_progress().get("op") or None, "index": None, "work": None, "skipped": []}
        if files and h["oid"] is not None or files and h["unborn"]:
            try:
                self._files(snap)
            except Exception as e:  # noqa: BLE001 — refs are still worth keeping
                snap["files_error"] = line1(e, 200)
        tmp = self.path(sid) + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, self.path(sid))
        return snap

    def _files(self, snap: Dict):
        repo = self.repo
        conflicted = bool(repo.run(["ls-files", "-u"], net=False).out.strip())
        snap["conflicted"] = conflicted
        if not conflicted:
            staged = repo.run(["diff", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames"], net=False).out
            oids = [rec.split(" ")[3] for rec in staged.split("\0") if rec.startswith(":") and len(rec.split(" ")) > 4]
            self._copy_objects(oids, to_side=True)
            r = repo.run(["write-tree"], env=self._w(), net=False)
            if r.rc == 0:
                snap["index"] = r.out.strip()
        fd, tmpidx = tempfile.mkstemp(prefix="gcat-idx-")
        os.close(fd)
        try:
            idx = os.path.join(repo.git_dir, "index")
            env = dict(self._w(), GIT_INDEX_FILE=tmpidx)
            if not conflicted and os.path.exists(idx):
                shutil.copyfile(idx, tmpidx)
            else:
                os.unlink(tmpidx)
                if repo.exists("HEAD"):
                    repo.run(["read-tree", "HEAD"], env=env, net=False)
            big = []
            others = repo.run(["ls-files", "-z", "--others", "--exclude-standard", "--modified"], net=False).out
            for f in others.split("\0"):
                if not f:
                    continue
                try:
                    if os.path.getsize(os.path.join(repo.root, f)) > self.max_file:
                        big.append(f)
                except OSError:
                    pass
            spec = ["--", "."] + [f":(exclude,literal){f}" for f in big[:200]]
            r = repo.run(["add", "-A", "--ignore-errors"] + spec, env=env, net=False, timeout=600)
            if r.rc not in (0, 1):
                raise gg.GitError("snapshot add: " + r.err.strip()[:200])
            w = repo.run(["write-tree"], env=env, net=False)
            if w.rc != 0:
                raise gg.GitError("snapshot write-tree: " + w.err.strip()[:200])
            snap["work"] = w.out.strip()
            snap["skipped"] = big
        finally:
            try:
                os.unlink(tmpidx)
            except OSError:
                pass

    def work_now(self) -> Optional[str]:
        """The work tree's tree right now (no snapshot file written)."""
        tmp = {"head": {}}
        try:
            self._files(tmp)
        except Exception:  # noqa: BLE001
            return None
        return tmp.get("work")

    # ----- restore
    def ensure_objects(self, oids: List[str], backups: List[str]) -> List[str]:
        """The commits named here, fetched back from the .git backups when the repository lost them; → missing."""
        repo = self.repo
        missing = [o for o in dict.fromkeys(oids) if o and not repo.ok(["cat-file", "-e", f"{o}^{{commit}}"])]
        for b in backups:
            if not missing:
                break
            if not os.path.isdir(b):
                continue
            for o in list(missing):
                repo.run(["-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "-q", "--no-tags",
                          "--no-write-fetch-head", b, o], net=False, timeout=600)
                if repo.ok(["cat-file", "-e", f"{o}^{{commit}}"]):
                    missing.remove(o)
        return missing

    def restore(self, snap: Dict, mode: str, backups: List[str]) -> List[str]:
        """Put refs, HEAD, the stash list (and, mode exact, the index and the files) back as in snap.
        mode: exact · keep (files follow like a checkout, local edits stay) · soft (refs only)."""
        repo = self.repo
        notes: List[str] = []
        ip = repo.in_progress()
        if ip.get("op"):
            verb = {"rebase": ["rebase", "--abort"], "merge": ["merge", "--abort"], "am": ["am", "--abort"],
                    "cherry-pick": ["cherry-pick", "--abort"], "revert": ["revert", "--abort"],
                    "bisect": ["bisect", "reset"]}[ip["op"]]
            r = repo.run(verb, net=False)
            if repo.in_progress().get("op"):
                raise gg.GitError(f"a {ip['op']} is in progress and would not stop ({r.text()[:200]})")
            notes.append(f"stopped the {ip['op']} in progress")
        target_refs = {k: v for k, v in (snap.get("refs") or {}).items()
                       if not k.startswith("refs/remotes/") and k != "refs/stash"}
        cur_refs = {k: v for k, v in repo.refs().items() if not k.startswith("refs/remotes/") and k != "refs/stash"}
        want = list(target_refs.values()) + [snap["head"].get("oid") or ""]
        lost = self.ensure_objects([o for o in want if o], backups)
        if lost:
            notes.append(f"⚠ {len(lost)} commits are gone (not in the repository nor in the backups): "
                         + ", ".join(gg.short(x) for x in lost[:5]))
        head_oid = snap["head"].get("oid")
        if mode == "keep":
            cur_head = repo.oid("HEAD")
            if head_oid and cur_head and head_oid != cur_head and head_oid not in lost:
                r = repo.run(["read-tree", "-m", "-u", cur_head, head_oid], net=False)
                if r.rc != 0:
                    raise gg.GitError("your local changes are in the way of the files of the target "
                                      f"(nothing was changed): {r.text()[:300]}")
                notes.append("files moved to the target commit (your local edits kept)")
        lines = []
        for ref, oid in target_refs.items():
            if oid in lost:
                continue
            if cur_refs.get(ref) != oid:
                lines.append(f"update {ref} {oid}")
        for ref in cur_refs:
            if ref not in target_refs:
                lines.append(f"delete {ref}")
        if lines:
            r = repo.run(["update-ref", "--stdin"], input_="\n".join(lines) + "\n", net=False)
            if r.rc != 0:
                raise gg.GitError("refs could not be put back: " + r.text()[:300])
            notes.append(f"{len(lines)} refs put back")
        sym = snap["head"].get("sym")
        if sym:
            repo.run(["symbolic-ref", "HEAD", sym], net=False)
        elif head_oid and head_oid not in lost:
            repo.run(["update-ref", "--no-deref", "HEAD", head_oid], net=False)
        # a stash made since holds changes: dropped only when the files come back from the snapshot (exact)
        self._stash(snap.get("stash") or [], notes, drop_ok=mode == "exact" and bool(snap.get("work")))
        if mode == "exact":
            w, i = snap.get("work"), snap.get("index")
            if w:
                r = repo.run(["read-tree", "--reset", "-u", w], env=self._r(), net=False)
                if r.rc != 0:
                    raise gg.GitError("files could not be put back: " + r.text()[:300])
                base = i or (head_oid and repo.oid(head_oid) and f"{head_oid}^{{tree}}") or w
                repo.run(["read-tree", base], env=self._r(), net=False)
                need = [ln.split()[1] for ln in repo.run(["ls-files", "-s"], net=False).out.splitlines()
                        if len(ln.split()) >= 4]
                miss = self._missing(need)
                if miss:
                    self._copy_objects(miss, to_side=False)
                repo.run(["update-index", "-q", "--refresh"], net=False)
                notes.append("files and index as they were" + (" (unmerged entries come back staged)"
                                                               if snap.get("conflicted") else ""))
                if snap.get("skipped"):
                    notes.append(f"{len(snap['skipped'])} big files were not in the snapshot: left as they are")
            else:
                notes.append("no files in that snapshot: files left as they are")
        repo._main = None
        return notes

    def _missing(self, oids: List[str]) -> List[str]:
        oids = list(dict.fromkeys(o for o in oids if o))
        if not oids:
            return []
        r = self.repo.run(["cat-file", "--batch-check"], input_="\n".join(oids) + "\n", net=False)
        return [ln.split()[0] for ln in r.out.splitlines() if ln.endswith(" missing")]

    def _stash(self, want: List[Dict], notes: List[str], drop_ok: bool = True):
        repo = self.repo
        have = repo.stashes()
        want_oids = [s["oid"] for s in want]
        drop = [s for s in have if s["oid"] not in want_oids]
        if drop and not drop_ok:
            notes.append(f"{len(drop)} newer stash entr{'y' if len(drop) == 1 else 'ies'} kept (their changes are not "
                         f"in the snapshot: Z in STATUS pops {drop[0]['ref']})")
            drop = []
        for s in sorted(drop, key=lambda x: -int(re.search(r"\{(\d+)\}", x["ref"]).group(1))):
            repo.run(["stash", "drop", "-q", s["ref"]], net=False)
        have_oids = [s["oid"] for s in repo.stashes()]
        add = [s for s in want if s["oid"] not in have_oids]
        for s in reversed(add):
            if repo.ok(["cat-file", "-e", s["oid"]]):
                repo.run(["stash", "store", "-m", s.get("msg") or "gcat: restored", s["oid"]], net=False)
        if drop or add:
            notes.append(f"stash list put back ({len(add)} back, {len(drop)} dropped)")


# ---------------------------------------------------------------- the op log, undo, backups, the watcher
class Ops:
    def __init__(self, repo: gg.Repo, rdir: str, args, say: Callable[[str, str], None],
                 on_change: Callable[[], None], on_branch: Callable[[str, str, str, Optional[int]], None],
                 ask: Callable[[str, str], Optional[str]]):
        self.repo, self.rdir, self.args = repo, rdir, args
        self.say, self.on_change, self.on_branch, self.ask = say, on_change, on_branch, ask
        self.snaps = Snapshots(repo, rdir, int(getattr(args, "snap_max_file", 50 << 20) or (50 << 20)))
        self.path = os.path.join(rdir, "ops.jsonl")
        self.bpath = os.path.join(rdir, "backups.jsonl")
        self.lock = threading.RLock()
        self.busy = ""
        self.ops: List[Dict] = list(read_jsonl(self.path))
        self.k = max([int(o.get("k") or 0) for o in self.ops] or [0])
        self.backed = ""
        self.backups: List[Dict] = list(read_jsonl(self.bpath))
        self.bdir = os.path.expanduser(getattr(args, "backup_dir", "") or "~/tmp/dotgit")
        self.known: Dict = {}
        self.known_sid: Optional[str] = None
        self.sig = None
        self.on_op: Callable[[Dict], None] = lambda op: None
        self.branch = repo.context_branch()

    # ----- backups of .git
    def backup_paths(self) -> List[str]:
        out = [b["path"] for b in sorted(self.backups, key=lambda b: b.get("ts") or "", reverse=True)]
        prefix = self.repo.name + "."
        try:
            for f in sorted(os.listdir(self.bdir), reverse=True):
                p = os.path.join(self.bdir, f)
                if f.startswith(prefix) and p not in out and os.path.isdir(p):
                    out.append(p)
        except OSError:
            pass
        return out

    def _same_repo(self, path: str) -> bool:
        roots = self.repo.run(["rev-list", "--max-parents=0", "-n", "3", "--all"], net=False).out.split()
        if not roots:
            return False
        r = subprocess.run(["git", "--git-dir", path, "cat-file", "-e", roots[0]], capture_output=True,
                           env=gg.Repo.env())
        return r.returncode == 0

    def ensure_backup(self, force: bool = False) -> Optional[Dict]:
        """Today's copy of .git, made before the first change of the (UTC) day."""
        day = utc_date()
        if self.backed == day and not force:
            return None
        for b in self.backups:
            if b.get("day") == day and os.path.isdir(b.get("path") or "") and not force:
                self.backed = day
                return None
        os.makedirs(self.bdir, exist_ok=True)
        dst = os.path.join(self.bdir, f"{self.repo.name}.{day}")
        n = 1
        while os.path.exists(dst):
            if not force and self._same_repo(dst):
                self.backed = day
                rec = {"day": day, "path": dst, "ts": utc_now(), "bytes": du(dst), "found": True}
                self.backups.append(rec)
                append_jsonl(self.bpath, rec)
                return None
            n += 1
            dst = os.path.join(self.bdir, f"{self.repo.name}.{day}.{n}")
        size = du(self.repo.common_dir)
        self.say(f"⛃ backing up .git ({human(size)}) to {dst} — before today's first change", "dim")
        t0 = time.time()
        ign = shutil.ignore_patterns("*.lock", "gc.pid")
        shutil.copytree(self.repo.common_dir, dst, symlinks=True, ignore=ign)
        rec = {"day": day, "path": dst, "ts": utc_now(), "bytes": size, "secs": round(time.time() - t0, 1),
               "root": self.repo.root}
        self.backups.append(rec)
        append_jsonl(self.bpath, rec)
        self.backed = day
        self.say(f"⛃ {dst} · {human(size)} · {rec['secs']} s", "ok")
        self._prune_backups()
        return rec

    def _prune_backups(self):
        keep_days = int(getattr(self.args, "backup_keep", 14) or 0)
        if keep_days <= 0:
            return
        mine = sorted([b for b in self.backups if not b.get("found") and not b.get("removed")],
                      key=lambda b: b.get("day") or "")
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - keep_days * 86400))
        for b in mine[:-3]:
            if (b.get("day") or "") < cutoff and os.path.isdir(b["path"]):
                shutil.rmtree(b["path"], ignore_errors=True)
                b["removed"] = utc_now()
                append_jsonl(self.bpath, {"day": b["day"], "path": b["path"], "removed": b["removed"]})

    # ----- the op log
    def record(self, op: Dict) -> Dict:
        with self.lock:
            self.k += 1
            op = {"k": self.k, "ts": utc_now(), **op}
            op["out"] = clip(mask(op.get("out") or ""), 2500)
            append_jsonl(self.path, op)
            self.ops.append(op)
        try:
            self.on_op(op)
        except Exception:  # noqa: BLE001
            pass
        return op

    def get(self, k: int) -> Optional[Dict]:
        for o in self.ops:
            if int(o.get("k") or 0) == int(k):
                return o
        return None

    def undone(self) -> set:
        """ops currently undone: undid by an undo that was not redone (undone itself)."""
        out: set = set()
        for o in self.ops:
            if o.get("by") == "undo":
                if o.get("redo"):
                    out -= set(o.get("redid") or [])
                else:
                    out |= set(o.get("undid") or [])
        return out

    def last_undoable(self) -> Optional[Dict]:
        und = self.undone()
        for o in reversed(self.ops):
            if o.get("by") != "undo" and int(o["k"]) not in und and o.get("before") and o.get("changed", True):
                return o
        return None

    def last_redoable(self) -> Optional[Dict]:
        redone = set(o.get("of") for o in self.ops if o.get("redo"))
        for o in reversed(self.ops):
            if o.get("by") == "undo" and not o.get("redo") and o["k"] not in redone and o.get("undid"):
                return o
            if o.get("by") not in ("undo",) and o.get("changed", True):
                return None   # a new change after the undo: redo would throw it away (undo k still works)
        return None

    # ----- running a change
    def run(self, cmd, by: str, why: str = "", plan: Optional[int] = None, step: Optional[int] = None,
            env: Optional[Dict[str, str]] = None, timeout: float = 600, gh=None) -> Tuple[gg.Res, Optional[Dict]]:
        """Run one git (or gh) command. A read just runs. A change: backup (today's first), snapshot, run, snapshot,
        op log; the branch it ends on becomes the context."""
        args = gg.split_cmd(cmd)
        is_gh = bool(args) and args[0] == "gh"
        if args and args[0] == "git":
            args = args[1:]
        info = gh.classify(args[1:]) if is_gh else gg.classify(args)
        if info["level"] == "read":
            res = gh.run(args[1:], timeout=timeout) if is_gh else self.repo.run(args, env=env, timeout=timeout)
            return res, None
        with self.lock:
            self.busy = ("gh " if is_gh else "git ") + " ".join(args)[:80]
            try:
                if not is_gh:
                    try:
                        self.ensure_backup()
                    except Exception as e:  # noqa: BLE001
                        self.say(f"⚠ backup of .git failed: {type(e).__name__}: {line1(e, 200)}", "warn")
                        if not getattr(self.args, "no_backup_ok", False):
                            raise gg.GitError("no change without today's .git backup (fix the backup folder, or "
                                              "--backup-dir)")
                b_branch = self.repo.context_branch()
                files = not is_gh or "checkout" in args
                before = self.snaps.take(f"before {'gh' if is_gh else 'git'} {info['sub']}", files=files)
                t0 = time.time()
                res = gh.run(args[1:], timeout=timeout) if is_gh else self.repo.run(args, env=env, timeout=timeout)
                after = self.snaps.take(f"after {info['sub']}", files=files)
                a_branch = self.repo.context_branch()
                changed = self._differs(before, after)
                op = self.record({"by": by, "cmd": ("gh " if is_gh else "git ") + mask(" ".join(
                    _quote(a) for a in args)), "sub": info["sub"], "level": info["level"], "why": why,
                    "branch": b_branch, "to": a_branch if a_branch != b_branch else None, "before": before["id"],
                    "after": after["id"], "rc": res.rc, "ok": res.rc == 0, "ms": round((time.time() - t0) * 1000),
                    "out": res.text(), "plan": plan, "step": step, "changed": changed,
                    "in_progress": after.get("in_progress")})
                self._know(after)
                if a_branch != b_branch:
                    self.branch = a_branch
                    self.on_branch(b_branch, a_branch, "gcat" if by != "you" else "you", op["k"])
                return res, op
            finally:
                self.busy = ""
                self.on_change()

    def change(self, desc: str, by: str, fn: Callable[[], str], why: str = "", plan: Optional[int] = None,
               step: Optional[int] = None) -> Dict:
        """A change gcat makes itself (writes a file, several commands): backup, snapshots, one op."""
        with self.lock:
            self.busy = desc[:80]
            try:
                self.ensure_backup()
                b_branch = self.repo.context_branch()
                before = self.snaps.take(f"before {desc}")
                t0 = time.time()
                ok, out = True, ""
                try:
                    out = fn() or ""
                except Exception as e:  # noqa: BLE001
                    ok, out = False, f"{type(e).__name__}: {e}"
                after = self.snaps.take(f"after {desc}")
                op = self.record({"by": by, "cmd": desc, "sub": desc.split(" ")[0], "level": "write", "why": why,
                                  "branch": b_branch, "before": before["id"], "after": after["id"],
                                  "rc": 0 if ok else 1, "ok": ok, "ms": round((time.time() - t0) * 1000),
                                  "out": out, "plan": plan, "step": step, "changed": self._differs(before, after)})
                self._know(after)
                return op
            finally:
                self.busy = ""
                self.on_change()

    @staticmethod
    def _differs(a: Dict, b: Dict) -> bool:
        keys = ("refs", "head", "stash", "index", "work", "in_progress")
        return any(a.get(k) != b.get(k) for k in keys)

    def _know(self, snap: Dict):
        self.known = {"refs": snap.get("refs") or {}, "head": snap.get("head") or {}, "work": snap.get("work")}
        self.known_sid = snap["id"]

    # ----- undo / redo
    def undo(self, k: Optional[int] = None, mode: Optional[str] = None, why: str = "") -> Dict:
        with self.lock:
            target = self.get(k) if k else self.last_undoable()
            if not target:
                raise gg.GitError("nothing to undo" if not k else f"no op #{k}")
            if target.get("by") == "undo" and not k:
                raise gg.GitError("the last op is an undo: redo puts it back")
            snap = self.snaps.load(target.get("before"))
            if not snap:
                raise gg.GitError(f"op #{target['k']} has no snapshot to go back to")
            self.busy = f"undo #{target['k']}"
            try:
                now = self.snaps.take(f"before undo #{target['k']}")
                if mode is None:
                    mode = self._mode_for(target, snap, now)
                if mode == "cancel":
                    return {"cancelled": True}
                self.ensure_backup()
                notes = self.snaps.restore(snap, mode, self.backup_paths())
                after = self.snaps.take(f"after undo #{target['k']}", files=True)
                undid = [int(o["k"]) for o in self.ops if int(o["k"]) >= int(target["k"]) and o.get("by") != "undo"
                         and int(o["k"]) not in self.undone()]
                remote = [o for o in self.ops if int(o["k"]) in undid and o.get("ok")
                          and (o.get("sub") == "push" or str(o.get("cmd", "")).startswith("gh "))]
                for o in remote:
                    notes.append(f"#{o['k']} {o.get('cmd', '')[:60]} reached the remote: not undone there"
                                 + (" (a push --force-with-lease puts it back)" if o.get("sub") == "push" else ""))
                b0 = now.get("branch") or ""
                op = self.record({"by": "undo", "cmd": f"undo #{target['k']} ({mode})", "sub": "undo",
                                  "level": "write", "why": why, "branch": b0, "before": now["id"],
                                  "after": after["id"], "rc": 0, "ok": True, "out": "\n".join(notes),
                                  "of": target["k"], "undid": undid, "mode": mode, "changed": True})
                self._know(after)
                b1 = self.repo.context_branch()
                if b1 != b0:
                    self.branch = b1
                    self.on_branch(b0, b1, "undo", op["k"])
                return op
            finally:
                self.busy = ""
                self.on_change()

    def _mode_for(self, target: Dict, snap: Dict, now: Dict) -> str:
        if target.get("by") == "external":
            return "soft" if str(target.get("sub") or "").startswith("commit") else "keep"
        if not snap.get("work"):
            return "keep"
        last = next((o for o in reversed(self.ops) if o.get("after")), None)
        last_snap = self.snaps.load(last.get("after")) if last else None
        if last_snap and last_snap.get("work") == now.get("work") and last_snap.get("index") == now.get("index"):
            return "exact"
        ans = (self.ask("undo", f"files changed since op #{last['k'] if last else '?'}: [y] exact (your later edits "
                        f"stay in snapshot {now['id']}: redo brings them back) · [k]eep your edits (branches move "
                        "back, files follow like a checkout) · [n] cancel") or "").strip().lower()
        return {"y": "exact", "yes": "exact", "e": "exact", "k": "keep", "keep": "keep"}.get(ans, "cancel")

    def redo(self) -> Dict:
        with self.lock:
            u = self.last_redoable()
            if not u:
                raise gg.GitError("nothing to redo")
            snap = self.snaps.load(u.get("before"))
            if not snap:
                raise gg.GitError(f"undo #{u['k']} has no snapshot")
            self.busy = f"redo #{u['k']}"
            try:
                now = self.snaps.take(f"before redo #{u['k']}")
                notes = self.snaps.restore(snap, "exact" if snap.get("work") else "keep", self.backup_paths())
                after = self.snaps.take(f"after redo #{u['k']}")
                b0 = now.get("branch") or ""
                op = self.record({"by": "undo", "redo": True, "cmd": f"redo (undo #{u['k']} taken back)",
                                  "sub": "redo", "level": "write", "branch": b0, "before": now["id"],
                                  "after": after["id"], "rc": 0, "ok": True, "out": "\n".join(notes), "of": u["k"],
                                  "redid": u.get("undid") or [], "changed": True})
                self._know(after)
                b1 = self.repo.context_branch()
                if b1 != b0:
                    self.branch = b1
                    self.on_branch(b0, b1, "redo", op["k"])
                return op
            finally:
                self.busy = ""
                self.on_change()

    # ----- the watcher: changes made outside gcat
    def signature(self):
        g, c = self.repo.git_dir, self.repo.common_dir
        sig = []
        for p in (os.path.join(g, "HEAD"), os.path.join(g, "index"), os.path.join(c, "packed-refs"),
                  os.path.join(g, "MERGE_HEAD"), os.path.join(g, "rebase-merge"), os.path.join(g, "rebase-apply"),
                  os.path.join(g, "CHERRY_PICK_HEAD"), os.path.join(c, "FETCH_HEAD")):
            try:
                st = os.stat(p)
                sig.append((p[-24:], st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((p[-24:], 0, 0))
        logs = os.path.join(c, "logs")
        n = total = 0
        for root, _, files in os.walk(logs):
            for f in files:
                try:
                    st = os.stat(os.path.join(root, f))
                    n += 1
                    total += st.st_size + st.st_mtime_ns % 1000003
                except OSError:
                    pass
        sig.append(("logs", n, total))
        return tuple(sig)

    def start_watch(self):
        snap = self.snaps.take("gcat started", files=False)
        self._know(snap)
        self.sig = self.signature()

    def tick(self) -> bool:
        """→ True when the repository changed (the panes need drawing again)."""
        if self.busy or not self.lock.acquire(blocking=False):
            return False
        try:
            sig = self.signature()
            if sig == self.sig:
                return False
            self.sig = sig
            refs = self.repo.refs()
            h = self.repo.head()
            local = lambda d: {k: v for k, v in d.items() if not k.startswith("refs/remotes/")}  # noqa: E731
            old_refs = self.known.get("refs") or {}
            moved = local(refs) != local(old_refs) or {"sym": h["sym"], "oid": h["oid"]} != \
                {"sym": (self.known.get("head") or {}).get("sym"), "oid": (self.known.get("head") or {}).get("oid")}
            fetched = {k: v for k, v in refs.items() if k.startswith("refs/remotes/")} != \
                {k: v for k, v in old_refs.items() if k.startswith("refs/remotes/")}
            b_branch = self.branch
            if moved or fetched:
                after = self.snaps.take("seen after an outside change", files=False)
                what = self._describe(old_refs, refs, h, self.known.get("head"))
                op = self.record({"by": "external", "cmd": what["text"], "sub": what["sub"], "level": "write",
                                  "branch": b_branch, "before": self.known_sid, "after": after["id"], "rc": 0,
                                  "ok": True, "out": what.get("detail", ""), "changed": bool(moved),
                                  "refs_moved": what.get("moved", [])})
                self._know(after)
                a_branch = self.repo.context_branch()
                if a_branch != b_branch:
                    self.branch = a_branch
                    self.on_branch(b_branch, a_branch, "external", op["k"])
            return True
        finally:
            self.lock.release()

    def _describe(self, old: Dict, new: Dict, h: Dict, old_head: Optional[Dict] = None) -> Dict:
        """What an outside change did, in words: HEAD's reflog when HEAD (or its branch) moved, else the refs."""
        moved = [k for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)]
        local = [m for m in moved if not m.startswith("refs/remotes/")]
        oh = old_head or {}
        cur = h.get("sym") or ""
        head_moved = (oh.get("sym"), oh.get("oid")) != (h.get("sym"), h.get("oid")) or cur in local
        name = lambda r: r.replace("refs/heads/", "").replace("refs/tags/", "tag ").replace("refs/stash", "the stash")  # noqa: E731
        sub, text = "change", ""
        if head_moved:
            gs = self.repo.run(["reflog", "-1", "--format=%gs", "HEAD"], net=False).out.strip()
            if gs:
                sub = gs.split(":", 1)[0].split(" ")[0].strip() or "change"
                text = gs
        if not text and local:
            parts = []
            for m in local[:4]:
                if not old.get(m):
                    parts.append(f"created {name(m)} at {gg.short(new[m])}")
                    sub = "branch" if m.startswith("refs/heads/") else "tag" if m.startswith("refs/tags/") else sub
                elif not new.get(m):
                    parts.append(f"deleted {name(m)} (was {gg.short(old[m])})")
                    sub = "branch" if m.startswith("refs/heads/") else "tag" if m.startswith("refs/tags/") else \
                        "stash" if m == "refs/stash" else sub
                else:
                    parts.append(f"{name(m)} moved {gg.short(old[m])} → {gg.short(new[m])}")
                    sub = "stash" if m == "refs/stash" else "update-ref" if sub == "change" else sub
            text = ", ".join(parts) + (f" (+{len(local) - 4} more)" if len(local) > 4 else "")
        if not text and moved:
            sub = "fetch"
            text = f"fetch: {len(moved)} remote-tracking refs moved"
        detail = "\n".join(f"{m}: {gg.short(old.get(m) or '') or '∅'} → {gg.short(new.get(m) or '') or '∅'}"
                           for m in moved[:20])
        return {"text": clip("(outside) " + (text or "HEAD moved"), 160), "sub": sub, "detail": detail,
                "moved": moved[:40]}


def _quote(a: str) -> str:
    return a if re.fullmatch(r"[\w@%+=:,./~^{}-]+", a or "x") else "'" + a.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------- plans
PLAN_STATES = ("proposed", "running", "paused", "failed", "done", "rejected", "aborted")


class Plans:
    """plans/p<n>.yaml: steps reviewed by the user, run all at once or one by one."""

    def __init__(self, rdir: str):
        self.dir = os.path.join(rdir, "plans")
        os.makedirs(self.dir, exist_ok=True)
        self.n = 0
        for f in os.listdir(self.dir):
            m = re.match(r"p(\d+)\.yaml$", f)
            if m:
                self.n = max(self.n, int(m.group(1)))
        self.lock = threading.RLock()

    def path(self, n: int) -> str:
        return os.path.join(self.dir, f"p{n}.yaml")

    def get(self, n: Optional[int]) -> Optional[Dict]:
        if not n:
            return None
        p = load_yaml(self.path(n), None)
        return p if isinstance(p, dict) else None

    def save(self, p: Dict):
        p["updated"] = utc_now()
        save_yaml(self.path(int(p["n"])), p)

    def new(self, title: str, steps: List[Dict], by: str, branch: str, why: str = "") -> Dict:
        with self.lock:
            self.n += 1
            p = {"n": self.n, "title": title, "why": why, "by": by, "branch": branch, "created": utc_now(),
                 "status": "proposed", "steps": steps}
            self.save(p)
            return p

    def active(self) -> Optional[Dict]:
        """The latest plan that is not finished (proposed, running, paused, failed)."""
        for n in range(self.n, max(0, self.n - 30), -1):
            p = self.get(n)
            if p and p.get("status") in ("proposed", "running", "paused", "failed"):
                return p
        return None

    def recent(self, k: int = 8) -> List[Dict]:
        out = []
        for n in range(self.n, max(0, self.n - k), -1):
            p = self.get(n)
            if p:
                out.append(p)
        return out


def make_step(cmd: str, why: str = "", **extra) -> Dict:
    cmd = str(cmd or "").strip()
    args = gg.split_cmd(cmd) if cmd.startswith(("git ", "gh ")) else []
    st = {"cmd": cmd, "why": why, "status": "pending"}
    if args and args[0] == "git":
        info = gg.classify(args[1:])
        st.update(risk=info["level"], what=info["why"])
    elif args and args[0] == "gh":
        st.update(risk="write", what="GitHub")
    else:
        st.update(risk="manual", what="you do this one, then continue")
    st.update({k: v for k, v in extra.items() if v is not None})
    return st
