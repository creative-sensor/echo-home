"""xpfi at home: the base conversation and the base's RESOURCE memory.

Resources: every endpoint xpfi accessed during a task (a fetch, a URL in a shell command, a database connection) is
kept in base/resource/.registry.json (masked: never a password or a token) and as base/resource/<class>/<instance>.md:
what it is, how it served, where it was used. A first guess classifies it at once (by scheme, host, path); xpfi
classifies it on its own afterwards (an LLM call at the end of a journey or a base chat) and may fix it later
(save_resource). A "## Notes" section of the file is the user's: kept when xpfi writes the file again. Recall: the
resources nearest a task go into its prompts ([RESOURCES]); the graph keeps :XpfiResource nodes, ACCESSED from the
sub-contexts that used them.

The base conversation: casual, at home. A line typed at base is handled right there in at most --base-turns (3)
turns (sub-context "base": evidence in base/chat/files/); a job too big for that gets a suggested journey (==== or y
launches it). What was said within the last hour (--base-chat-window, at most --base-chat-max entries) is the chat's
memory and goes into [BASE CHAT] when a journey perceives its situation. The COP pane gets a live report of all that.
"""
import hashlib
import json
import os
import queue
import re
import threading
import time
from typing import Dict, List, Optional
from urllib.parse import urlsplit

import xpfi_graph as dg
from xpfi_graph import clip, line1, utc_now, when
from xpfi_llm import Cancelled, LLMDown, parse_json

URI_RE = re.compile(r"((?:https?|ftp|sftp|ssh|git|s3|gs|wss?|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|"
                    r"bolt|neo4j(?:\+s)?|clickhouse|amqps?|mqtt|sqlite)://[^\s'\"<>`|;)\]}]+|git@[\w.-]+:[\w./~-]+)",
                    re.I)
SECRET_Q = re.compile(r"([?&;](?:[\w-]*(?:token|key|secret|password|passwd|pwd|sig|signature|auth|session|"
                      r"credential)[\w-]*)=)[^&#\s]+", re.I)
DB_SCHEMES = ("postgres", "postgresql", "mysql", "mariadb", "mongodb", "mongodb+srv", "redis", "rediss", "bolt", "neo4j",
              "neo4j+s", "clickhouse", "sqlite")
CODE_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "sr.ht")
REGISTRIES = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "npmjs.com", "crates.io", "hub.docker.com",
              "registry-1.docker.io", "ghcr.io", "quay.io", "rubygems.org", "pkg.go.dev", "proxy.golang.org")


def mask_uri(u: str) -> str:
    """No password, token or key in what is kept: user:secret@ → user:***@, ?token=… → ?token=***."""
    u = str(u or "").strip().rstrip(".,")
    u = re.sub(r"^([a-z][\w+.-]*://)([^/@:\s]*):([^/@\s]+)@", r"\1\2:***@", u, flags=re.I)
    return SECRET_Q.sub(r"\1***", u)


def endpoint(u: str) -> str:
    """The resource a URI belongs to: scheme://host[:port] plus the first path segment for the web (a site's or an
    API's section); a database or a repository: the URI without its query."""
    u = mask_uri(u)
    if u.lower().startswith("git@"):
        return re.sub(r"\.git$", "", u)
    try:
        p = urlsplit(u)
    except ValueError:
        return u
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").lower()
    if not host and scheme != "sqlite":
        return u
    port = f":{p.port}" if p.port else ""
    user = (p.username + "@") if p.username else ""
    if scheme in ("http", "https", "ws", "wss", "ftp"):
        segs = [x for x in (p.path or "").split("/") if x]
        seg = segs[:2] if host in CODE_HOSTS else segs[:1]
        if seg and host not in CODE_HOSTS and not re.match(r"^[A-Za-z][\w-]*$", seg[0]):
            seg = []        # a file (status.html), a number, an id: the site itself is the resource
        path = ("/" + "/".join(seg)) if seg else ""
        return f"{scheme}://{host}{port}{re.sub(r'.git$', '', path)}"
    path = p.path or ""
    return f"{scheme}://{user}{host}{port}{path}" if host else f"{scheme}://{path}"


def guess(uri: str, how: str = "") -> tuple:
    """A first class / instance for an endpoint, before xpfi classifies it."""
    u = uri.lower()
    if u.startswith("git@"):
        repo = re.sub(r"^git@[^:]+:", "", u)
        return "git_repo", snake(repo.split("/")[-1] or repo)
    try:
        p = urlsplit(uri)
    except ValueError:
        return "endpoint", snake(uri)[:40]
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").lower()
    path = [x for x in (p.path or "").split("/") if x]
    base = snake(re.sub(r"^www\.", "", host).rsplit(".", 1)[0] if host.count(".") >= 1 else host) or "local"
    if scheme in DB_SCHEMES:
        name = path[-1] if path else (host or "db")
        return "database", snake(f"{scheme.split('+')[0]}_{os.path.splitext(name)[0]}")
    if scheme in ("ssh", "sftp"):
        return "ssh_host", base
    if scheme in ("s3", "gs"):
        return "object_storage", snake(host or "bucket")
    if scheme in ("amqp", "amqps", "mqtt"):
        return "message_broker", base
    if scheme in ("ws", "wss"):
        return "websocket", base
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        name = "localhost" if host in ("127.0.0.1", "::1") else host.split(".")[0]
        return "local_service", snake(f"{name}_{p.port or ''}_{path[0] if path else ''}")
    if host in CODE_HOSTS:
        return ("git_repo" if len(path) >= 2 else "code_host"), snake("_".join(path[:2]) or base)
    if host in REGISTRIES or any(host.endswith("." + r) for r in REGISTRIES):
        return "package_registry", base
    if "huggingface.co" in host:
        return "model_hub", snake("_".join(path[:2]) or "huggingface")
    if host.startswith("api.") or (path and re.match(r"^(api|v\d+|graphql|rest)$", path[0])) or "json" in how:
        return "rest_api", snake(base + ("_" + path[0] if path and not host.startswith("api.") else ""))
    if host.startswith(("docs.", "doc.", "developer.", "developers.")) or (path and path[0] in ("docs", "doc", "manual")):
        return "docs_site", base
    return "web_site", snake(base + ("_" + path[0] if path else ""))


def snake(s: str) -> str:
    s = re.sub(r"[^\w]+", "_", str(s or "").lower()).strip("_")
    return re.sub(r"_+", "_", s)[:48] or "x"


def sha8(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


def terms(s: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]{2,}", str(s or "").lower()) if t not in ("https", "http", "www", "com")]


# ================================================================ RESOURCE: the endpoints xpfi used
class Resources:
    def __init__(self, mem, core):
        self.mem = mem
        self.core = core
        self.lock = threading.RLock()
        self.dir = os.path.join(mem.home, core.RES_DIR)
        os.makedirs(self.dir, exist_ok=True)
        self.reg_path = os.path.join(self.dir, ".registry.json")
        self.reg: Dict[str, dict] = {}
        self.on_new = lambda rec: None          # the COP's live report
        try:
            self.reg = json.load(open(self.reg_path, encoding="utf-8")) or {}
        except (OSError, ValueError):
            self.reg = {}

    def save(self):
        with self.lock:
            dg.atomic_write(self.reg_path, json.dumps(self.reg, ensure_ascii=False, indent=1, default=str))

    def path_of(self, rec: dict) -> str:
        return os.path.join(self.dir, snake(rec.get("class")), snake(rec.get("instance")) + ".md")

    def gid(self, uri: str) -> str:
        return f"{self.mem.space}:res:{sha8(uri)}"

    # ----- an access during a task
    def access(self, raw: str, how: str, n: int, k: int, ok: bool = True, detail: str = "") -> Optional[dict]:
        uri = endpoint(raw)
        if not uri or len(uri) < 6:
            return None
        sid = self.mem.sid(n, k)
        title = (self.mem.card(n).get("title") if n else "base chat") or ""
        with self.lock:
            rec = self.reg.get(uri)
            new = rec is None
            if new:
                cls, inst = guess(uri, how)
                rec = {"uri": uri, "class": cls, "instance": self.free_instance(cls, inst, uri), "title": "",
                       "what": "", "how": "", "first": utc_now(), "uses": 0, "classified": False, "by": "guess",
                       "seen": [], "contexts": []}
                self.reg[uri] = rec
            rec["uses"] = int(rec.get("uses") or 0) + 1
            rec["last"] = utc_now()
            rec["ok"] = bool(ok)
            rec.setdefault("seen", []).append({"ts": utc_now(), "sid": sid, "how": how, "url": clip(mask_uri(raw), 300),
                                               "ok": bool(ok), "detail": clip(detail, 120), "task": clip(title, 100)})
            rec["seen"] = rec["seen"][-15:]
            cs = rec.setdefault("contexts", [])
            c = sid.split(".")[0]
            if c not in cs:
                cs.append(c)
                rec["contexts"] = cs[-20:]
            self.write(rec)
            self.save()
        g = self.gid(uri)
        self.mem.graph.node("resource", g, uri=uri, cls=rec["class"], instance=rec["instance"], space=self.mem.space,
                            title=clip(rec.get("title") or rec["instance"], 120), uses=rec["uses"], last=rec["last"],
                            what=clip(rec.get("what"), 300))
        self.mem.graph.bump(self.mem.sg(n, k), "ACCESSED", g, 1.0, how, last=utc_now())
        if new:
            self.on_new(rec)
        return rec

    def free_instance(self, cls: str, inst: str, uri: str) -> str:
        taken = {r["instance"] for u, r in self.reg.items() if r.get("class") == cls and u != uri}
        if inst not in taken:
            return inst
        i = 2
        while f"{inst}_{i}" in taken:
            i += 1
        return f"{inst}_{i}"

    # ----- the file: base/resource/<class>/<instance>.md (its "## Notes" section is the user's)
    def write(self, rec: dict, old_path: str = ""):
        path = self.path_of(rec)
        notes = ""
        for p in (old_path, path):
            if p and os.path.exists(p):
                try:
                    t = open(p, encoding="utf-8").read()
                except OSError:
                    continue
                m = re.search(r"^## Notes\s*\n(.*)\Z", t, re.S | re.M)
                if m and m.group(1).strip():
                    notes = m.group(1).rstrip() + "\n"
                    break
        lines = [f"# {rec.get('title') or rec['instance']}", "",
                 f"class: {rec['class']} · instance: {rec['instance']}" + ("" if rec.get("classified") else
                                                                          " (a first guess: xpfi classifies it)"),
                 f"uri: {rec['uri']}",
                 f"first: {rec.get('first')} · last: {rec.get('last')} · uses: {rec.get('uses')}"
                 + (f" · contexts: {', '.join(rec.get('contexts') or [])}" if rec.get("contexts") else ""), ""]
        if rec.get("what"):
            lines.append(f"what: {rec['what']}")
        if rec.get("how"):
            lines.append(f"how: {rec['how']}")
        lines += ["", "## Uses", ""]
        for s in reversed(rec.get("seen") or []):
            lines.append(f"- {s.get('ts')} {s.get('sid')} {s.get('how')}{'' if s.get('ok', True) else ' ✘'} "
                         f"{s.get('url')}" + (f" ({s['detail']})" if s.get("detail") else "")
                         + (f" — {s['task']}" if s.get("task") else ""))
        lines += ["", "## Notes", "", notes or "(yours: xpfi keeps this section when it writes the file again)", ""]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        dg.atomic_write(path, "\n".join(lines))
        if old_path and old_path != path and os.path.exists(old_path):
            try:
                os.remove(old_path)
                d = os.path.dirname(old_path)
                if not os.listdir(d):
                    os.rmdir(d)
            except OSError:
                pass

    def update(self, uri: str, by: str, **kw) -> Optional[dict]:
        """Classify or fix an entry (class, instance, title, what, how)."""
        with self.lock:
            rec = self.reg.get(uri) or self.reg.get(endpoint(uri))
            if not rec:
                return None
            old = self.path_of(rec)
            for key in ("class", "instance"):
                if kw.get(key):
                    kw[key] = snake(kw[key])
            if kw.get("class") or kw.get("instance"):
                cls = kw.get("class") or rec["class"]
                kw["instance"] = self.free_instance(cls, kw.get("instance") or rec["instance"], rec["uri"])
            for key in ("class", "instance", "title", "what", "how"):
                if kw.get(key):
                    rec[key] = clip(str(kw[key]), 400)
            rec["classified"], rec["by"] = True, by
            self.write(rec, old)
            self.save()
        self.mem.graph.node("resource", self.gid(rec["uri"]), uri=rec["uri"], cls=rec["class"],
                            instance=rec["instance"], title=clip(rec.get("title") or rec["instance"], 120),
                            what=clip(rec.get("what"), 300), space=self.mem.space)
        return rec

    def all(self) -> List[dict]:
        with self.lock:
            out = [dict(r, path=self.path_of(r)) for r in self.reg.values()]
        return sorted(out, key=lambda r: (r["class"], r["instance"]))

    def find(self, ref: str) -> Optional[dict]:
        ref = str(ref or "").strip()
        if not ref:
            return None
        with self.lock:
            if ref in self.reg:
                return dict(self.reg[ref], path=self.path_of(self.reg[ref]))
            ep = endpoint(ref)
            if ep in self.reg:
                return dict(self.reg[ep], path=self.path_of(self.reg[ep]))
            key = ref.lower().removesuffix(".md")
            for r in self.reg.values():
                if key in (f"{r['class']}/{r['instance']}", r["instance"], f"{r['class']}{r['instance']}"):
                    return dict(r, path=self.path_of(r))
        return None

    def unclassified(self) -> List[dict]:
        with self.lock:
            return [dict(r) for r in self.reg.values() if not r.get("classified")]

    def classes(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        with self.lock:
            for r in self.reg.values():
                out[r["class"]] = out.get(r["class"], 0) + 1
        return out

    # ----- recall: the resources nearest a task
    def near(self, text: str, k: int = 5) -> List[dict]:
        q = set(terms(text))
        if not q:
            return []
        scored = []
        with self.lock:
            for r in self.reg.values():
                body = " ".join(str(r.get(x) or "") for x in ("uri", "class", "instance", "title", "what", "how"))
                body += " " + " ".join(s.get("task") or "" for s in r.get("seen") or [])
                t = terms(body)
                hit = q & set(t)
                if hit:
                    scored.append((len(hit) + 0.1 * min(int(r.get("uses") or 0), 10), r))
        scored.sort(key=lambda x: -x[0])
        return [dict(r) for _, r in scored[:k]]

    def text(self, query: str, k: int = 5) -> str:
        hits = self.near(query, k)
        if not hits:
            return ""
        return "[RESOURCES] endpoints used before, near this (the resource action reads one)\n" + "\n".join(
            f" ◈ {r['class']}/{r['instance']}  {r['uri']}" + (f" — {clip(r['what'], 120)}" if r.get("what") else "")
            + (f" · how: {clip(r['how'], 120)}" if r.get("how") else "")
            + f" (used {r.get('uses')}×, last {(r.get('seen') or [{}])[-1].get('sid', '?')})" for r in hits)


RES_CLASSIFY = """You keep xpfi's RESOURCES: the endpoints it used during its tasks (URLs, APIs, repositories, databases, hosts). Classify each one of [NEW] by what it is: reuse a class of [CLASSES] when one fits, else a new short snake_case class (web_site, news_site, docs_site, rest_api, code_host, git_repo, database, package_registry, model_hub, local_service, object_storage …); name the instance (short snake_case: hacker_news, github_api, shop_db). Say in one line what it is, and in one line how it served the task and how to use it again (the paths or calls that worked; never a secret).
Reply ONLY with JSON: {"resources":[{"uri":"..","class":"..","instance":"..","title":"a short human title","what":"..","how":".."}]}"""

BASE_CHAT = """You are xpfi, at home in your BASE with the user: a casual conversation. [BASE CHAT] is what was said here within the last hour (oldest first); [USER] is the new line. Handle it right here, in at most @TURNS turns of ONE JSON action each. You are also the maintainer of everything in the base: [POCKET] (the user's notes), [EQUIPMENT] (tools, documents, databases), [NAVIGATION] (trails, points to recall), [RESOURCES] (endpoints used before), [EVENTS].
ACTIONS (each may take "why")
 {"action":"reply","text":".."}                                      answer the user: ends your turn
 {"action":"suggest","goal":"the objective of a journey","why":".."}   too big for a chat (a plan, several steps, more than @TURNS turns): suggest a journey, the user launches it; ends your turn
 {"action":"shell","cmd":"df -h ~"}                                   a bash command (reads run at once; the others ask the user)
 {"action":"peek","path":"..","from":1,"lines":60}                    part of a file; or "grep":"regex"; or "tail":40
 {"action":"fetch","url":"https://.."}                                an HTTP GET (a new host asks the user)
 {"action":"pocket","name":".."} · {"action":"pocket_write","name":"..","text":"..","append":true}   read / write a pocket note (write only when the user asks; they approve)
 {"action":"doc","name":".."} · {"action":"save_doc","name":"snake_name","text":".."}
 {"action":"tool","name":"..","args":{"dir":".."}} · {"action":"make_tool","name":"..","description":"..","params":["dir"],"steps":["du -sh {dir}"]}
 {"action":"resource","name":"class/instance"}                       read a resource entry (no name: the list) · {"action":"save_resource","uri":"..","class":"..","instance":"..","what":"..","how":".."}   classify or fix one
 {"action":"recall","query":".."}                                     earlier journeys: context points, facts, tools
 {"action":"trail","name":"..","points":["c3.1"],"why":".."} · {"action":"remember","topic":"..","points":["c3.2"],"why":".."}
- Quick jobs only: a look, a lookup, a small fix in the base. Your last turn must be reply or suggest.
- Short, friendly replies with the facts (numbers, paths). What the user says here is kept for an hour: a later journey reads it.
Output ONLY the JSON."""

BASE_ACTIONS = ["reply", "suggest", "shell", "peek", "fetch", "pocket", "pocket_write", "doc", "save_doc", "tool",
                "make_tool", "resource", "save_resource", "recall", "trail", "remember"]
BASE_ALIASES = {"answer": "reply", "say": "reply", "respond": "reply", "done": "reply", "result": "reply",
                "final": "reply", "message": "reply", "journey": "suggest", "launch": "suggest",
                "new_journey": "suggest", "open_context": "suggest", "new_context": "suggest", "propose": "suggest",
                "suggest_journey": "suggest", "write_pocket": "pocket_write", "pocket_save": "pocket_write",
                "note_pocket": "pocket_write", "resources": "resource", "read_resource": "resource",
                "classify": "save_resource", "update_resource": "save_resource", "ask": "reply", "question": "reply",
                "give_up": "suggest", "giveup": "suggest"}


# ================================================================ the base conversation
class BaseChat:
    def __init__(self, journey):
        self.j = journey
        self.a = journey.a
        self.mem = journey.mem
        self.args = journey.args
        self.cancel = threading.Event()
        self.q: "queue.Queue[Optional[str]]" = queue.Queue()
        self.busy = False
        self.thread: Optional[threading.Thread] = None
        self.suggestion: Optional[dict] = None
        self.turn: Optional[tuple] = None          # (turn, turns) while xpfi works on a line
        self.path = os.path.join(self.mem.home, journey.base.core.CHAT_DIR, "chat.jsonl")

    # ----- the conversation's memory: the last hour, at most --base-chat-max entries
    def log(self, who: str, kind: str, text: str, **kw):
        dg.append_jsonl(self.path, {"ts": utc_now(), "t": time.time(), "who": who, "kind": kind,
                                    "text": clip(self.j.mask(text), 1500), **kw})

    def window(self) -> List[dict]:
        span = float(getattr(self.args, "base_chat_window", 3600) or 3600)
        cap = int(getattr(self.args, "base_chat_max", 16) or 16)
        now = time.time()
        recs = [r for r in dg.read_jsonl(self.path) if now - float(r.get("t") or 0) <= span]
        return recs[-cap:]

    def window_text(self, title: str = "[BASE CHAT]") -> str:
        recs = self.window()
        if not recs:
            return ""
        out = []
        for r in recs:
            ago = int((time.time() - float(r.get("t") or 0)) // 60)
            who = {"user": "user", "xpfi": "xpfi"}.get(r.get("who"), r.get("who"))
            mark = {"act": "⚙ ", "suggest": "⤴ suggested a journey: ", "launch": "⤴ launched "}.get(r.get("kind"), "")
            out.append(f" {ago:>2} min ago · {who}: {mark}{clip(r.get('text'), 300)}")
        return f"{title} said at base within the last hour (oldest first)\n" + "\n".join(out)

    # ----- the base thread: one line after another, beside a journey at work
    def submit(self, text: str):
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self.loop, name="xpfi-base", daemon=True)
            self.thread.start()
        self.q.put(text)

    def stop(self) -> bool:
        if self.busy:
            self.cancel.set()
            return True
        return False

    def shutdown(self):
        self.cancel.set()
        self.q.put(None)

    def loop(self):
        while True:
            text = self.q.get()
            if text is None:
                return
            self.busy = True
            self.cancel.clear()
            self.a.tl.cancel = self.cancel
            try:
                self.chat(text)
            except Cancelled:
                self.say("   (stopped)", "warn")
            except LLMDown as e:
                self.say(f"   ⚡ {e}", "err")
            except Exception as e:  # noqa: BLE001
                self.say(f"   ✘ base chat: {type(e).__name__}: {line1(e, 200)}", "err")
            finally:
                self.busy = False
                self.turn = None
                self.a.tl.llm_head = ""
                self.a.on_cop({"kind": "state"})

    def say(self, text: str, col: str = "plain"):
        self.a.say(text, col, 0)

    def cop(self, kind: str, title: str, text: str = "", **kw):
        self.a.on_cop({"ts": utc_now(), "kind": kind, "title": title, "text": text, **kw})

    # ----- one line of the user: at most --base-turns turns
    def prompt(self, text: str) -> str:
        j = self.j
        parts = [j.environment(0), j.pocket_text(), j.equipment_text(False)]
        trails = j.base.trails()
        if trails:
            parts.append("[NAVIGATION] " + " · ".join(f"{t['kind']} {t['name']}" for t in trails[:12]))
        rs = j.res.text(text, 6)
        if rs:
            parts.append(rs)
        evs = j.base.events(("pending",), 6)
        if evs:
            parts.append("[EVENTS] waiting: " + " · ".join(f"e{e['id']} {clip(e.get('title'), 60)}" for e in evs))
        hits = j.navigate(text, 0, None, 4)
        nav = j.nav_text(hits)
        if nav:
            parts.append(nav)
        w = self.window_text()
        if w:
            parts.append(w)
        parts.append(f"[USER] {clip(text, 3000)}")
        return "\n\n".join(p for p in parts if p)

    def chat(self, text: str):
        j, a, mem = self.j, self.a, self.mem
        turns = max(1, int(getattr(self.args, "base_turns", 3) or 3))
        prev = self.window()
        self.log("user", "say", text)
        self.cop("chat", f"» {clip(text, 200)}")
        if not mem.sub(0, 0):
            mem.save_sub({"id": "base", "n": 0, "k": 0, "item": "the base conversation", "status": "active",
                          "evidence": [], "started": utc_now()})
        if not j.llm.ready():
            self.say(f"⚡ no LLM answers at {j.llm.host}:{j.llm.port} (=== commands work without it)", "warn")
            return
        system = BASE_CHAT.replace("@TURNS", str(turns))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": self.prompt(text)}]
        budget = j.llm.prompt_chars(getattr(self.args, "max_prompt", 30000))
        if len(messages[1]["content"]) + len(system) > budget:
            messages[1]["content"] = messages[1]["content"][-(budget - len(system) - 200):]
        before = len(j.res.unclassified())
        st = {"seen": {}, "extended": True, "facts": []}
        ended = False
        for turn in range(1, turns + 1):
            if self.cancel.is_set():
                raise Cancelled()
            last = turn == turns
            self.turn = (turn, turns)
            self.a.on_cop({"kind": "state"})
            j.add_user(messages, f"[turn {turn}/{turns}]" + (" LAST TURN: reply or suggest now." if last else ""))
            a.tl.llm_head = f"── ⌂ base · turn {turn}/{turns}"
            raw = j.llm.chat(messages, stop=self.cancel.is_set)
            if self.cancel.is_set():
                raise Cancelled()
            act = parse_json(raw)
            messages.append({"role": "assistant", "content": (raw or "").strip()[-3000:] or "{}"})
            if not act or not act.get("action"):
                j.strace(0, 0, {"k": "turn", "turn": turn, "raw": clip(j.mask(raw), 2000)})
                j.add_user(messages, 'System: reply with ONE JSON object with "action".')
                continue
            kind = str(act["action"]).strip().lower()
            kind = BASE_ALIASES.get(kind) or j.alias(kind)
            private = kind == "pocket_write"
            j.strace(0, 0, {"k": "turn", "turn": turn,
                            "raw": "(a pocket note: its text is not kept)" if private else clip(j.mask(raw), 2000)})
            if kind == "reply":
                reply = str(act.get("text") or act.get("answer") or "").strip() or "(no words)"
                self.say(" ⌂ xpfi:", "banswer_head")         # as before, on BASE's olive background
                for ln in reply.split("\n")[:40]:
                    self.say(f"   {ln}", "banswer")
                self.log("xpfi", "reply", reply)
                self.cop("reply", "⌂ xpfi: " + clip(line1(reply), 200), reply if "\n" in reply else "")
                ended = True
                break
            if kind == "suggest":
                goal = line1(act.get("goal") or act.get("text") or text, 200)
                why = clip(act.get("why") or "", 300)
                self.suggestion = {"goal": goal, "why": why, "ts": time.time(), "line": text}
                self.say(f" ⤴ a journey: {goal}", "obj")
                if why:
                    self.say(f"   {why}", "reason")
                self.say("   ==== (or y) launches it · ==== <your goal> launches another one", "dim")
                self.log("xpfi", "suggest", goal + (f" ({why})" if why else ""))
                self.cop("suggest", f"⤴ suggested a journey: {clip(goal, 160)}", why)
                ended = True
                break
            if kind not in BASE_ACTIONS:
                j.add_user(messages, f"System: unknown action {kind!r}. Use one of: {', '.join(BASE_ACTIONS)}.")
                continue
            if last:
                break          # no more actions: the closing words come below
            key = json.dumps(act, sort_keys=True, default=str)
            if key in st["seen"]:
                j.add_user(messages, "System: you did exactly this already; use its result.")
                continue
            st["seen"][key] = turn
            j.show(0, kind, {kk: v for kk, v in act.items() if not (private and kk in ("text", "content"))})
            try:
                result = j.act(0, 0, kind, act, st)
            except PermissionError:
                result = "System: denied: the user did not approve it."
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                result = f"Error: {type(e).__name__}: {line1(e, 300)}"
            first = result.split("\n", 1)[0]
            bad = result.startswith(("Error", "System: denied"))
            self.say(f" │     → {clip(first, 200)}" + (f"  (+{result.count(chr(10))} lines)" if "\n" in result else ""),
                     "err" if bad else "ok")
            what = clip(act.get("cmd") or act.get("url") or act.get("path") or act.get("name") or "", 120)
            self.log("xpfi", "act", f"{kind} {what} → {clip(first, 160)}")
            if kind not in ("shell", "fetch"):        # their output is in the COP already (show_data)
                self.cop("act", f"⚙ {kind} {what}", "" if (j.secret or private) else clip(result, 1200))
            shown_act = {kk: ("(not kept)" if private and kk in ("text", "content") else v) for kk, v in act.items()}
            j.strace(0, 0, {"k": "act", "turn": turn, "a": shown_act,
                            "r": "(pocket text, not kept)" if j.secret else clip(j.mask(result), 2000)})
            j.secret = False
            j.add_user(messages, f"[RESULT of {kind}]\n{result}")
        if not ended:
            goal = line1(text, 200)
            self.suggestion = {"goal": goal, "why": f"more than {turns} turns at base", "ts": time.time(), "line": text}
            self.say(f" ⤴ this needs more than {turns} turns: a journey? ==== (or y) launches it: {goal}", "obj")
            self.log("xpfi", "suggest", goal + f" (more than {turns} turns at base)")
            self.cop("suggest", f"⤴ more than {turns} turns: a journey? {clip(goal, 160)}")
        if len(j.res.unclassified()) > before or (j.res.unclassified() and not prev):
            j.classify_resources()

    def take_suggestion(self, fresh: float = 1800) -> Optional[dict]:
        s = self.suggestion
        if s and time.time() - float(s.get("ts") or 0) <= fresh:
            self.suggestion = None
            return s
        return None
