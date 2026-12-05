#!/usr/bin/env python
"""
gcat's GitHub: the GitHub CLI (gh) with the credential the user set. gcat never logs in by itself.

Credential, first found:
  1. <gcat home>/github.yaml (mode 600): token: ghp_… | "${GITHUB_TOKEN}" · host: github.com (Enterprise: its host)
     ===gh token in GCAT (or T in GITHUB) asks for one (hidden input), checks it, and writes it there.
  2. GH_TOKEN / GITHUB_TOKEN in gcat's environment.
  3. gh's own login (gh auth login, in a terminal: ! gh auth login).
The token goes to gh (GH_TOKEN) and to git for https pushes / fetches to GitHub (gh as the credential helper). It
is never written to the logs, the console, the graph or a prompt (masked).

Reads (list / view / status / checks / diff, gh api GET) run at once; changes (create, merge, close, comment,
review, rerun, checkout …) ask y / n / a like git changes; deleting (repo / release / branch) asks every time.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional

import gcat_git as gg
from gcat_graph import load_yaml, save_yaml
from gcat_ops import mask

READ_VERBS = {"list", "view", "status", "checks", "diff", "search", "browse", "watch", "download", "ls"}
DANGER_VERBS = {"delete", "archive", "transfer", "lock"}


def expand(v: str) -> str:
    return re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: os.environ.get(m.group(1) or m.group(2), ""), str(v or ""))


class GitHub:
    def __init__(self, home: str, repo: Optional[gg.Repo]):
        self.home, self.repo = home, repo
        self.path = os.path.join(home, "github.yaml")
        self.exe = shutil.which("gh")
        self.lock = threading.Lock()
        self.cache: Dict[str, Dict] = {}
        self.login: Optional[str] = None
        self.auth_error = ""
        self.source = ""
        self.checked = 0.0
        self.data: Dict = {}
        self.data_t = 0.0
        self.refreshing = False

    # ----- credential
    def cfg(self) -> Dict:
        c = load_yaml(self.path, {}) or {}
        return c if isinstance(c, dict) else {}

    def token(self) -> str:
        t = expand(self.cfg().get("token") or "")
        if t:
            self.source = "github.yaml"
            return t
        for k in ("GH_TOKEN", "GITHUB_TOKEN"):
            if os.environ.get(k):
                self.source = k
                return os.environ[k]
        self.source = "gh login"
        return ""

    def host(self) -> str:
        return str(self.cfg().get("host") or "github.com")

    def env(self) -> Dict[str, str]:
        e = {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_PAGER": "cat",
             "PAGER": "cat", "GH_SPINNER_DISABLED": "1", "CLICOLOR": "0"}
        t = self.token()
        if t:
            e["GH_TOKEN"] = t
            if self.host() != "github.com":
                e["GH_HOST"] = self.host()
                e["GH_ENTERPRISE_TOKEN"] = t
        return e

    def git_env(self) -> Dict[str, str]:
        """What git needs to push / fetch over https as the user (gh as the credential helper)."""
        t = self.token()
        return {"GH_TOKEN": t} if t and self.exe else {}

    def set_token(self, token: str) -> str:
        token = (token or "").strip()
        c = self.cfg()
        if token:
            c["token"] = token
        else:
            c.pop("token", None)
        c.setdefault("host", "github.com")
        head = ("# gcat's GitHub credential (mode 600; never logged). token: a personal access token, or "
                "\"${GITHUB_TOKEN}\".\n")
        save_yaml(self.path, c)
        with open(self.path, encoding="utf-8") as f:
            body = f.read()
        with open(self.path, "w", encoding="utf-8", newline="\n") as f:
            f.write(head + body)
        os.chmod(self.path, 0o600)
        self.checked = 0
        self.login = None
        return self.check(force=True)

    # ----- running gh
    @staticmethod
    def classify(args: List[str]) -> Dict:
        args = [a for a in (args or [])]
        words = [a for a in args if not a.startswith("-")]
        group = words[0] if words else ""
        verb = words[1] if len(words) > 1 else ""
        if group == "api":
            m = None
            for i, a in enumerate(args):
                if a in ("-X", "--method") and i + 1 < len(args):
                    m = args[i + 1].upper()
                elif a.startswith("--method="):
                    m = a.split("=", 1)[1].upper()
            has_fields = any(a in ("-f", "-F", "--field", "--raw-field", "--input") for a in args)
            if (m or ("POST" if has_fields else "GET")) == "GET":
                return {"level": "read", "why": "reads the GitHub API", "sub": "api", "complex": False, "net": True}
            lvl = "danger" if m == "DELETE" else "write"
            return {"level": lvl, "why": f"{m or 'POST'} on the GitHub API", "sub": "api", "complex": False,
                    "net": True}
        if group in ("auth", "config", "extension", "alias", "completion", "help", "version", "status") and \
                verb in ("", "status", "list", "get", "token"):
            return {"level": "read", "why": "reads gh", "sub": group, "complex": False, "net": True}
        if verb in READ_VERBS or group in ("browse", "search") or (group == "repo" and verb in ("view", "list")):
            return {"level": "read", "why": f"reads GitHub ({group} {verb})".strip(), "sub": group,
                    "complex": False, "net": True}
        if verb in DANGER_VERBS or (group == "pr" and verb == "merge" and "--admin" in args):
            return {"level": "danger", "why": f"{group} {verb} on GitHub", "sub": group, "complex": True, "net": True}
        why = {"merge": "merges a pull request on GitHub", "create": f"creates a {group} on GitHub",
               "close": f"closes a {group}", "comment": "comments on GitHub", "review": "reviews a pull request",
               "checkout": "checks a pull request out here", "rerun": "runs a workflow again",
               "edit": f"edits a {group}", "reopen": f"reopens a {group}", "ready": "marks a pull request ready",
               "cancel": "cancels a run"}.get(verb, f"{group} {verb} changes GitHub")
        return {"level": "write", "why": why, "sub": group, "complex": verb == "merge", "net": True}

    def run(self, args: List[str], timeout: float = 60, cwd: Optional[str] = None) -> gg.Res:
        if not self.exe:
            return gg.Res(127, "", "gh (the GitHub CLI) is not installed: brew install gh", 0, args)
        t0 = time.time()
        env = dict(gg.Repo.env())
        env.update(self.env())
        try:
            p = subprocess.run([self.exe] + list(args), cwd=cwd or (self.repo.root if self.repo else None), env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            return gg.Res(p.returncode, mask(p.stdout), mask(p.stderr), (time.time() - t0) * 1000, list(args))
        except subprocess.TimeoutExpired:
            return gg.Res(124, "", f"gh timed out after {timeout:.0f} s", (time.time() - t0) * 1000, list(args))
        except OSError as e:
            return gg.Res(127, "", f"cannot run gh: {e}", 0, list(args))

    def json(self, args: List[str], timeout: float = 60):
        r = self.run(args, timeout=timeout)
        if r.rc != 0:
            raise gg.GitError(mask((r.err or r.out).strip().split("\n")[0][:300]) or f"gh exited {r.rc}")
        try:
            return json.loads(r.out or "null")
        except ValueError:
            raise gg.GitError("gh answered no JSON: " + r.out[:200])

    # ----- state
    def check(self, force: bool = False) -> str:
        if not self.exe:
            self.auth_error = "gh is not installed (brew install gh)"
            return self.auth_error
        if not force and time.time() - self.checked < 300:
            return f"@{self.login}" if self.login else self.auth_error
        self.checked = time.time()
        r = self.run(["api", "user", "--jq", ".login"], timeout=20)
        if r.rc == 0 and r.out.strip():
            self.login, self.auth_error = r.out.strip(), ""
            return f"@{self.login} ({self.source})"
        self.login = None
        err = (r.err or r.out).strip().split("\n")[0]
        if "401" in err or "Bad credentials" in err or "invalid" in err.lower():
            err = f"the token ({self.source}) is not valid: ===gh token sets one, or ! gh auth login"
        elif "not logged" in err.lower() or "gh auth login" in err:
            err = "no credential: ===gh token sets one (or ! gh auth login in a terminal)"
        self.auth_error = mask(err)[:200]
        return self.auth_error

    def slug(self) -> Optional[str]:
        return self.repo.github() if self.repo else None

    def refresh(self, branch: Optional[str]) -> Dict:
        """The GITHUB pane's data: the repo, this branch's PR, open PRs, issues, recent runs (each may fail alone)."""
        d: Dict = {"ts": time.time(), "slug": self.slug(), "login": self.login, "error": "", "branch": branch}
        if not d["slug"]:
            d["error"] = "no GitHub remote in this repository"
            self.data, self.data_t = d, time.time()
            return d
        who = self.check()
        if not self.login:
            d["error"] = who
            self.data, self.data_t = d, time.time()
            return d
        d["login"] = self.login
        jobs = {
            "repo": (["repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility,url,isFork,"
                      "viewerPermission,stargazerCount"], None),
            "prs": (["pr", "list", "-L", "20", "--json", "number,title,headRefName,baseRefName,author,isDraft,"
                     "updatedAt,reviewDecision,statusCheckRollup,url"], None),
            "issues": (["issue", "list", "-L", "12", "--json", "number,title,author,labels,updatedAt,url,assignees"],
                       None),
            "runs": (["run", "list", "-L", "10", "--json", "databaseId,displayTitle,status,conclusion,workflowName,"
                      "headBranch,createdAt,event,url"], None),
        }
        if branch and not branch.startswith("@"):
            jobs["mine"] = (["pr", "list", "--head", branch, "--state", "all", "-L", "3", "--json",
                             "number,title,state,url,reviewDecision,mergeable,statusCheckRollup,isDraft,headRefName,"
                             "baseRefName,additions,deletions,updatedAt,mergedAt"], None)
        out: Dict = {}

        def one(key, args):
            try:
                out[key] = self.json(args, timeout=40)
            except Exception as e:  # noqa: BLE001
                out[key + "_error"] = str(e)[:200]

        ts = [threading.Thread(target=one, args=(k, v[0]), daemon=True) for k, v in jobs.items()]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        d.update(out)
        mine = out.get("mine") or []
        d["pr"] = next((p for p in mine if p.get("state") == "OPEN"), mine[0] if mine else None)
        self.data, self.data_t = d, time.time()
        return d

    def merged_heads(self) -> Dict[str, int]:
        """Branch → PR number for pull requests merged on GitHub (squash merges git cannot see)."""
        try:
            rows = self.json(["pr", "list", "--state", "merged", "-L", "60", "--json", "number,headRefName"],
                             timeout=30)
            return {r["headRefName"]: r["number"] for r in rows or []}
        except Exception:  # noqa: BLE001
            return {}

    def pr_of_commit(self, sha: str) -> Optional[Dict]:
        try:
            rows = self.json(["pr", "list", "--search", sha, "--state", "all", "-L", "3", "--json",
                              "number,title,state,mergedAt,url"], timeout=20)
            return rows[0] if rows else None
        except Exception:  # noqa: BLE001
            return None


def checks_summary(rollup) -> Dict[str, int]:
    out = {"ok": 0, "bad": 0, "wait": 0}
    for c in rollup or []:
        concl = str(c.get("conclusion") or c.get("state") or "").upper()
        status = str(c.get("status") or "").upper()
        if concl in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            out["ok"] += 1
        elif concl in ("FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE"):
            out["bad"] += 1
        elif status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or concl in ("PENDING", ""):
            out["wait"] += 1
    return out
