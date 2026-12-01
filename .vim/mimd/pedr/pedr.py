#!/usr/bin/env python
"""
pedr: pedrive's redundancy manager as an agent shell. Headless backend of pedr.lua (same folder); the engine is
pedr_core.py, the network interface pedr_iface.py.

It watches the extents (DATUM_XXXX drives) come and go, scans a drive when it is plugged in, hashes what was never
hashed, verifies, copies and repairs replicas (always read back from the medium), shows every sha256 entry with its
replicas, and answers requests through a local LLM (one JSON action per turn, approvals y/n/a).

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat"|"iface"|"log","text":..,"hl":..} · {"t":"w","b":"log","text":..,"raw":true} · {..,"eos":true}
  {"t":"state","busy":b,"phase":..,"job":{"what","pct","text"}|null,"queue":n,"auto":b,"approval":..,"net":{..},
   "llm":{"port","model","up"},"think":b,"mounted":n,"total":n,"filter":..}
  {"t":"marks","marks":{sha:[status,"1/2",flag|null]},"total":n,"path":pfi}        the PFI pane's chips, by sha256
  {"t":"filter","text":..,"shas":[..]|null} · {"t":"pfi_written","path":..}          ]] [[ targets · reload the file
  {"t":"entry","sha":..,"title":..,"chip":"1/2","st":..,"lines":[..],"hls":[[row,cs,ce,group]..],"locs":{row:loc}}
  {"t":"exts","lines":[..],"hls":[..],"rows":{row:{"label","chips":[[text,group]..]}},"mounted":n}
  {"t":"show"} · {"t":"exit"} · {"t":"alert","text":..}
nvim -> backend
  {"t":"input","text":..} · {"t":"cancel"} · {"t":"quit"} · {"t":"net",..}
  {"t":"op","op":"select","sha":..} · {"t":"op","op":"filter","text":..}
  {"t":"op","op":"pfi_buf","modified":b} · {"t":"op","op":"pfi_saved"}    the PFI buffer: unsaved edits hold pedr's writes
  {"t":"op","op":"verify"|"replicate"|"repair"|"fetch"|"forget"|"note"|"want"|"choose",..,"sha":..,"loc":..,"to":..,
   "text":..,"n":..}
  {"t":"op","op":"scan"|"scrub"|"adopt"|"device"|"location"|"pending","label":..,"text":..}
  {"t":"op","op":"plan"|"refresh"|"export"|"import"|"sync"|"volume"} · {"t":"op","op":"enroll","label":..}
"""
import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from typing import List, Optional

_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")  # LF to Neovim, on Windows too
os.dup2(2, 1)
sys.stdout = sys.stderr

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
for _stream in (sys.stdin, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import pedr_core as core  # noqa: E402
from pedr_core import Cancelled, PedrError, ago, clip, day, size_h, tilde, utc_now, when  # noqa: E402

# ---------------------------------------------------------------- protocol
_wlock = threading.Lock()


def emit(obj: dict):
    with _wlock:
        try:
            _PROTO.write(json.dumps(obj, ensure_ascii=False) + "\n")
            _PROTO.flush()
        except (OSError, ValueError):
            pass


def chat(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "chat", "text": text, "hl": hl})


def iface_log(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "iface", "text": text, "hl": hl})


def logw(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "log", "text": text, "hl": hl})


def parse_llm_json(raw: str) -> Optional[dict]:
    if not raw:
        return None
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    for start in [m.start() for m in re.finditer(r"\{", raw)]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(raw[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except ValueError:
                        pass
                    break
    return None


# ---------------------------------------------------------------- LLM (an OpenAI-compatible server: llama-server)
THINK_HL = "PedrThink"


class LLM:
    def __init__(self, port: int, host: str = "127.0.0.1", think: bool = True):
        self.port, self.host, self.think = port, host, think
        self.model = None
        self.client = None
        if port:
            try:
                from openai import OpenAI
                self.client = OpenAI(base_url=f"http://{host}:{port}/v1", api_key="pedr", timeout=600)
            except ImportError:
                self.client = None

    def ready(self) -> bool:
        if not self.client:
            return False
        if self.model:
            return True
        try:
            models = self.client.models.list()
            self.model = models.data[0].id if models.data else None
        except Exception:
            self.model = None
        return bool(self.model)

    def _kw(self):
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": bool(self.think)}}}

    def stream(self, messages, cancel: threading.Event) -> str:
        if not self.ready():
            raise RuntimeError(f"no LLM answers at {self.host}:{self.port}")
        resp = self.client.chat.completions.create(model=self.model, messages=messages, temperature=0.0, stream=True,
                                                   **self._kw())
        out, buf, last, mode, tag = "", "", time.time(), "text", False

        def flush():
            nonlocal buf, last
            if buf:
                emit({"t": "w", "b": "log", "text": buf, "raw": True, "hl": THINK_HL if mode == "think" else None})
                buf, last = "", time.time()

        def put(text, m):
            nonlocal buf, mode
            if not text:
                return
            if m != mode:
                if mode == "think":
                    buf += "\n"
                flush()
                mode = m
                if m == "think":
                    buf = "💭 "
            buf += text
        try:
            for chunk in resp:
                if cancel.is_set():
                    break
                if not chunk.choices:
                    continue
                d = chunk.choices[0].delta
                put(getattr(d, "reasoning_content", None) or getattr(d, "reasoning", None) or "", "think")
                txt = d.content or ""
                while txt:
                    if tag:
                        i = txt.find("</think>")
                        put(txt if i < 0 else txt[:i], "think")
                        txt, tag = ("", True) if i < 0 else (txt[i + 8:], False)
                    else:
                        i = txt.find("<think>")
                        piece = txt if i < 0 else txt[:i]
                        out += piece
                        put(piece, "text")
                        txt, tag = ("", False) if i < 0 else (txt[i + 7:], True)
                if "\n" in buf or len(buf) > 160 or time.time() - last > 0.1:
                    flush()
        finally:
            if mode == "think":
                buf += "\n"
            flush()
            if cancel.is_set():
                emit({"t": "w", "b": "log", "text": " ✖ cancelled", "raw": True})
                try:
                    resp.close()
                except Exception:
                    pass
            emit({"t": "w", "b": "log", "text": "", "eos": True})
        return out

    def json_call(self, system: str, user: str) -> Optional[dict]:
        if not self.ready():
            raise RuntimeError("no LLM is up")
        r = self.client.chat.completions.create(model=self.model, temperature=0.0, messages=[
            {"role": "system", "content": system}, {"role": "user", "content": user}], **self._kw())
        content = r.choices[0].message.content or ""
        think = getattr(r.choices[0].message, "reasoning_content", None) or ""
        logw("── 🌐 network attention ──", "Comment")
        if think.strip():
            logw("💭 " + think.strip()[-3000:], THINK_HL)
        logw((content.strip()[-1500:] or "(empty)") + "\n", "Comment")
        return parse_llm_json(content)


# ---------------------------------------------------------------- prompt
SYSTEM_PROMPT = """You are pedr, the redundancy manager of pedrive, the user's data kept on EXTENTS: file systems labelled DATUM_XXXX on physical drives that are plugged in now and then, never all at once. You work in the user's Neovim (the pedr tab).

WORDS
- ENTRY: one content, named by its sha256 (ref = 8+ hex of it, or part of its path). REPLICA: a copy of it at <EXTENT>/<path>.
- A replica is verified only when pedr hashed it from the drive; "claimed" = an index (the legacy pfi.yson.yaml, a manifest) says so, never checked.
- Copies count per DEVICE (failure domain): two partitions of one disk are one device. Wanted copies: 2 unless set.
- LOCATION: where a drive is kept (extents.yaml "location", optional). Copies at one location die together (fire, flood, theft).
- STATUS: BAD (a replica is corrupt: its hash changed while size and mtime did not) · LOST (no copy left) · UNDER (fewer devices than wanted; 1DISK: enough copies but on one disk) · 1LOC (enough devices, but all at one location: a copy at another location is missing) · MVER (the latest of several versions found at one path) · OK · OLD (an older version: its paths hold a newer one, or it is kept in an attic; no copies needed).
- A replica is "ok" when pedr hashed it, "claim" when only an index says so: verify the claims.
- Only MOUNTED extents can be read or written. When work needs an offline extent, say which one to plug in.
- PFI: the index file pfi.yson.yaml (one line per entry: <sha256>: {"pfi":[replicas],"date":..}); pedr keeps it current.
- VOLUME: the folders to store (the volume cache); sync stores those with .properd/pedrive.yaml (bundle or manifest) on extents of distinct devices, verified; an unchanged folder only gets the copies it lacks.

RULES
1. ONE action per turn, then read its result. Base every claim on results, never on guesses.
2. Questions get read-only actions (status, extents, entries, entry, plan, history) then declare_result.
3. Change something (scan, verify, scrub, replicate, repair, put, fetch, note, want, forget, local) only when the request asks for it or for a fix. Copies are always verified; nothing is ever deleted (old versions and bad copies go to an attic).
4. Finish with declare_result as soon as the results answer: "reply" = the concrete answer (entries, extents, states, what changed, what to plug in). Never repeat an action whose result you have.
5. Output ONLY one JSON object with only the fields the action needs.

ACTIONS — "action_type" is exactly one of:
  {"action_type":"status"}                                    counts, extents mounted, unhashed files
  {"action_type":"extents"}                                   every extent: mounted, free, files, device, location
  {"action_type":"entries","query":"Pictures","status":"UNDER","extent":"DATUM_GRXX","limit":20}  (all optional)
  {"action_type":"entry","ref":"884f43f6"}                    one entry: replicas, problems, history
  {"action_type":"plan"}                                      what can be done now, which extents to plug in
  {"action_type":"scan","extent":"DATUM_GRXX"}                list a mounted extent's files (new, changed, gone)
  {"action_type":"verify","ref":"884f43f6"}                   hash copies: ref = an entry, an extent, or "pending"
  {"action_type":"scrub","gb":20}                             re-verify the least recently verified copies
  {"action_type":"replicate","ref":"884f43f6","to":"DATUM_P2DQ"}   copy to another device ("to" optional)
  {"action_type":"repair","ref":"884f43f6"}                   rewrite corrupt copies from a good one
  {"action_type":"volume"}                                    the volume's folders: new, changed, synced
  {"action_type":"sync"}                                      store every new or changed folder of the volume
  {"action_type":"put","path":"Pictures/2022-trip","copies":2}    store one folder of the volume on extents
  {"action_type":"fetch","ref":"884f43f6"}                    a verified copy into the volume cache
  {"action_type":"note","ref":"884f43f6","text":".."}         {"action_type":"want","ref":"884f43f6","copies":3}
  {"action_type":"history","ref":"884f43f6"}                  {"action_type":"local","command":".."}
  {"action_type":"who"}  {"action_type":"ask_agent","to":"gml8","text":"..","wait":120}  {"action_type":"post","text":".."}
  {"action_type":"declare_result","status":"SUCCESS|FAILED","reply":".."}
Every action also takes "reason": one short sentence why."""

ACTION_NAMES = ["status", "extents", "entries", "entry", "plan", "scan", "verify", "scrub", "replicate", "repair",
                "put", "sync", "volume", "fetch", "note", "want", "history", "local", "who", "ask_agent", "wait_agent", "post",
                "declare_result"]
ACTION_ALIASES = {"list": "entries", "search": "entries", "find": "entries", "show": "entry", "inspect": "entry",
                  "copy": "replicate", "replicas": "entry", "hash": "verify", "check": "verify", "fix": "repair",
                  "write": "put", "store": "put", "backup": "sync", "sync_all": "sync", "folders": "volume", "read": "fetch", "get": "fetch", "drives": "extents",
                  "disks": "extents", "shell": "local", "result": "declare_result", "finish": "declare_result",
                  "answer": "declare_result", "report": "plan", "todo": "plan"}
MUTATING = {"scan", "verify", "scrub", "replicate", "repair", "put", "sync", "fetch", "note", "want", "local"}
ASK = {"replicate", "repair", "put", "sync", "local"}  # the user approves these (y/n/a) when the LLM decides them

HELP_TEXT = """pedr — pedrive's redundancy manager: every sha256 entry, its replicas on the extents, verified copies
  <text>  a request: "what is at risk?", "which drives should I plug in?", "copy everything under-replicated",
          "is Pictures/2022 safe?", "verify what DATUM_GRXX holds"
  ===s [EXTENT] scan (all mounted) · ===v <ref|EXTENT|pending> verify · ===S [GB] scrub · ===P plan
  ===c <ref> [EXTENT] copy · ===R <ref> repair · ===o <ref> fetch
  ===V the volume's folders · ===p sync them all (new and changed; unchanged ones get missing copies) ·
  ===p <subpath> [copies] put one folder
  ===f <filter> what ]] / [[ jump to in PFI: words, a status (bad lost under 1disk 1loc mver ok old), an EXTENT ·
  ===f alone: the entries at risk (BAD LOST UNDER 1LOC MVER)
  ===W <ref|*> <n> copies wanted · ===N <ref> <text> note · ===A <EXTENT> adopt (give it an id)
  ===e write pfi.yson.yaml now · ===i import it again · ===a auto-approve · ===T thinking · ==== reset · ===x cancel
  ===n network   ===nj [name] [purpose] join   ===nl leave   ===ns <text> say   ===nw who
  PFI:     pfi.yson.yaml itself (edit it, :w) · the cursor picks the entry · <CR> ENTRY · ]] / [[ next / previous
           entry at risk (or matching ===f)
  ENTRY:   v verify · c copy (best target) · C choose the target · R repair · o fetch · m note · # copies wanted ·
           x forget the replica under the cursor · y yank the sha256 · a ask about it
  EXTENTS: s scan · v hash its unhashed files · S scrub it · a adopt (makes a bare DATUM folder an extent) · + put
           it in extents.yaml · d device · L location · <CR> its entries (]] / [[ in PFI)
  <Tab> next pane · <S-Tab> previous · i input · <C-c> cancel · q back to your tab"""

STATUS_HL = {"BAD": "PedrBad", "LOST": "PedrLost", "UNDER": "PedrWarn", "1LOC": "PedrLoc", "MVER": "PedrOk", "OK": "PedrOk",
             "OLD": "PedrDim"}
STATUS_WORDS = {s.lower(): s for s in core.STATUS_ORDER}
STATUS_WORDS.update({"1disk": "1DISK", "corrupt": "BAD", "risk": "BAD LOST UNDER 1LOC MVER", "versions": "MVER",
                     "location": "1LOC", "loc": "1LOC"})


def normalize_action(act: dict) -> dict:
    kind = str(act.get("action_type") or act.get("action") or "").strip().lower()
    act["action_type"] = ACTION_ALIASES.get(kind, kind)
    return act


class Doc:
    """Lines with highlight spans (byte columns, for nvim extmarks)."""

    def __init__(self):
        self.lines: List[str] = []
        self.hls: List[list] = []

    def add(self, *parts):
        row, col, out = len(self.lines), 0, []
        for p in parts:
            text, hl = (p, None) if isinstance(p, str) else p
            text = str(text)
            b = len(text.encode("utf-8"))
            if hl and b:
                self.hls.append([row, col, col + b, hl])
            out.append(text)
            col += b
        self.lines.append("".join(out))
        return row

    def sec(self, title: str, hl: str = "PedrSection"):
        self.add((f"---- {title} ----", hl))

    def kv(self, label: str, *parts):
        return self.add((f" {label:<8s} ", "PedrLabel"), *parts)


def bar(used, free, cells: int = 12) -> str:
    if used is None or free is None or used + free <= 0:
        return "▕" + "·" * cells + "▏"
    n = round(cells * used / (used + free))
    return "▕" + "█" * n + "░" * (cells - n) + "▏"


def parse_filter(text: str, labels) -> dict:
    f = {"q": [], "status": [], "ext": "", "text": (text or "").strip()}
    for w in (text or "").split():
        lw = w.lower()
        if lw in STATUS_WORDS:
            f["status"] += STATUS_WORDS[lw].split()
        elif core.LABEL_RE.match(w.upper()) and (w.upper() in labels or core.LABEL_RE.match(w)):
            f["ext"] = w.upper()
        else:
            f["q"].append(w)
    return f


# ---------------------------------------------------------------- agent
class Agent:
    def __init__(self, args):
        self.args = args
        self.p = core.Pedr(args.home, args.memory, mounts=dict(x.split("=", 1) for x in (args.mount or []) if "=" in x),
                           copies=args.copies, stale_days=args.stale_days, pfi=args.pfi)
        self.pfi_modified = False  # the PFI buffer has unsaved edits: pedr does not write the file then
        self.llm = LLM(args.port, args.llm_host, args.think)
        self.running = True
        self.tasks: "queue.Queue" = queue.Queue()
        self.ops: "queue.Queue" = queue.Queue()
        self.pending = 0
        self.current = None
        self.phase = "idle"
        self.job = None
        self.cancel = threading.Event()
        self.job_lock = threading.Lock()
        self.auto = args.auto or autopilot_allows()
        self.approval = None
        self.recent: deque = deque(maxlen=6)
        self.dirty = threading.Event()
        self.filter = parse_filter("", [])
        self.sel = None
        self.ents: List[dict] = []
        self.last_list = self.last_entry = self.last_exts = None
        self.synced = {}
        self.llm_up = None
        self.events_path = os.path.join(self.p.dir, "events.jsonl")
        from pedr_iface import IFace
        self.iface = IFace(self, args, self.llm.json_call, iface_log)

    # ----- state
    @property
    def busy(self):
        return self.current is not None or self.job is not None

    def has_net_work(self):
        return bool(self.current and self.current[1]) or self.pending > 0

    def describe_busy(self):
        return (f"busy with: {clip(self.current[0], 160)}" if self.current else
                f"running {self.job['what']}" if self.job else "idle") + f"; {self.pending} queued"

    def counts(self) -> dict:
        return self.p.counts(self.ents)

    def dash_brief(self) -> str:
        c = self.counts()
        return " · ".join(f"{k} {v}" for k, v in c.items() if v) + f" · mounted: {', '.join(sorted(self.p.mounts)) or 'none'}"

    def net_table(self) -> str:
        return self.risk_text(8)

    def emit_state(self):
        emit({"t": "state", "busy": self.busy, "phase": self.phase, "job": self.job, "queue": self.pending + self.ops.qsize(),
              "auto": self.auto, "approval": self.approval["text"] if self.approval else None,
              "net": self.iface.summary(), "think": bool(self.llm.think),
              "llm": {"port": self.llm.port, "model": self.llm.model or "", "up": bool(self.llm_up)},
              "mounted": len(self.p.mounts), "total": len(self.ents), "filter": self.filter["text"],
              "pfi": self.p.legacy, "xbase": tilde(self.p.xbase) if self.p.xbase else None,
              "home": tilde(self.p.home)})

    def set_phase(self, p):
        self.phase = p
        self.emit_state()

    def event(self, ev: str, **kw):
        rec = {"at": utc_now(), "ev": ev}
        rec.update({k: v for k, v in kw.items() if v is not None})
        try:
            with open(self.events_path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ----- progress of long jobs
    def progress(self, d: dict):
        what = d.get("what", "job")
        if d.get("total"):
            pct = int(100 * d["done"] / max(1, d["total"]))
            rate = d["done"] / max(0.1, d.get("secs") or 0.1)
            eta = (d["total"] - d["done"]) / rate if rate > 0 else 0
            text = f"{size_h(d['done'])}/{size_h(d['total'])} · {size_h(rate)}/s" + \
                   (f" · {int(eta // 60)}m{int(eta % 60):02d}s left" if eta > 5 else "") + \
                   (f" · {d['i']}/{d['n']} files" if d.get("n") else "")
        else:
            pct, text = None, f"{d.get('files', 0)} files · {int(d.get('secs') or 0)}s"
        self.job = {"what": what, "pct": pct, "text": text}
        self.emit_state()

    # ----- the panes
    def recompute(self):
        self.ents = self.p.entries()

    def render_marks(self):
        """The chips of the PFI pane, by sha256 (the pane is the file: its lines may move as you edit)."""
        marks = {e["sha"]: [e["status"], f"{e['domains']}/{e['want']}", "1disk" if "1disk" in e["flags"] else None]
                 for e in self.ents}
        # the header's stats: entries per edge label (1DISK apart from UNDER, as their chips), in the ladder's order
        count: dict = {}
        for st, _val, flag in marks.values():
            key = ("1DISK", st) if flag == "1disk" else (st, st)
            count[key] = count.get(key, 0) + 1
        order = ["BAD", "LOST", "UNDER", "1DISK", "1LOC", "MVER", "OK", "OLD"]
        stats = [[label, st, n] for (label, st), n in sorted(count.items(), key=lambda kv: order.index(kv[0][0]))]
        msg = {"t": "marks", "marks": marks, "total": len(self.ents), "stats": stats, "path": self.p.legacy}
        key = json.dumps(msg, sort_keys=True)
        if key != self.last_list:
            self.last_list = key
            emit(msg)

    def emit_filter(self):
        f = self.filter
        shas = None
        if f["text"]:
            shas = [e["sha"] for e in self.p.entries(" ".join(f["q"]), " ".join(f["status"]), f["ext"])]
        emit({"t": "filter", "text": f["text"], "shas": shas})

    def pfi_writeback(self, force=False):
        """pfi.yson.yaml follows the catalog (as the legacy write kept it): not while its buffer has unsaved edits."""
        if (self.args.pfi_readonly and not force) or self.pfi_modified:
            return
        try:
            with self.p.lock:
                w, u, n = self.p.pfi_sync()
        except OSError as e:
            return logw(f"pfi.yson.yaml: {e}", "ErrorMsg")
        if w:
            what = ", ".join(x for x in (f"{u} line{'s' if u > 1 else ''} updated" if u else "",
                                         f"{n} entr{'ies' if n > 1 else 'y'} added" if n else "") if x)
            chat(f"📝 {os.path.basename(self.p.legacy)}: {what} (the old one in {tilde(self.p.bak)})", "Comment")
            emit({"t": "pfi_written", "path": self.p.legacy})
        elif force:
            chat(f"📝 {os.path.basename(self.p.legacy)} says what the catalog knows already", "Comment")

    def entry_doc(self, sha: str):
        p = self.p
        e = p.entry(sha)
        d = Doc()
        locs, shas = {}, {}
        st = e["status"]
        d.sec("ENTRY", STATUS_HL.get(st, "PedrSection"))
        d.kv("sha256", (sha, "PedrSha"))
        d.kv("name", (e["name"], "PedrName"), (f"  +{len(e['names']) - 1} names" if len(e["names"]) > 1 else "", "PedrDim"))
        for n in e["names"][1:4]:
            d.kv("", (n, "PedrDim"))
        d.kv("size", (size_h(e["size"]), "PedrVal"), (f" · first seen {when(e['first'])}", "PedrDim"))
        verified = sum(1 for r in e["reps"] if r["state"] == "ok")
        locs_txt = ""
        if e["locations"]:
            locs_txt = (f" · {len(e['locations'])} location{'s' if len(e['locations']) > 1 else ''}: "
                        + ", ".join(e["locations"]) + ("" if e["loc_known"] else " (+ unknown)"))
        if e["versions"]:
            n = max(len(v) for v in e["versions"].values())
            d.kv("version", (f"the latest of {n} versions" if st == "MVER" else
                             "an older version" if st == "OLD" else f"one of {n} versions", STATUS_HL.get(st)),
                 (" of " + ", ".join(e["versions"]), "PedrDim"))
        d.kv("copies", (f"{e['domains']} of {e['want']} devices", STATUS_HL.get(st)),
             (locs_txt, "PedrLoc" if st == "1LOC" else "PedrDim"),
             (f" · {len(e['reps'])} replicas, {verified} verified" + (" · two or more on ONE disk" if "1disk" in e["flags"] else "")
              + (" · want set for it" if sha in p.cat.wants else ""), "PedrDim"))
        if e["note"]:
            d.kv("note", (e["note"], "PedrNote"))
        d.add("")
        d.sec("REPLICAS")
        if not e["reps"]:
            d.add(("  none", "PedrDim"))
        for r in sorted(e["reps"], key=lambda r: (not r["mounted"], r["ext"])):
            icon, hl = {"ok": ("✔", "PedrOk"), "stale": ("⟲", "PedrLoading"), "claim": ("?", "PedrLoading")}[r["state"]]
            how = (f"verified {when(r['verified'])}" if r["state"] != "claim" else f"claimed by {r.get('src') or 'an index'}")
            if r["state"] == "stale":
                how += " (stale)"
            row = d.add((f" {icon} ", hl), (f"{r['ext']:<11s}", "PedrExt" if r["mounted"] else "PedrDim"),
                        (f" {clip(r['domain'], 14):<14s}", "PedrDim"),
                        (f" @{clip(r['location'], 10):<10s}" if r["location"] else " " * 12, "PedrLoc" if st == "1LOC" else "PedrDim"),
                        (" mounted " if r["mounted"] else " offline ", "PedrOk" if r["mounted"] else "PedrDim"),
                        (f" {how}", "PedrDim"),
                        (f"  {r['path']}" if r["path"] != e["name"] else "", "PedrDim"),
                        ("  ⇄ disputed" if r["disputed"] else "", "PedrWarn"))
            locs[row] = r["loc"]
        probs = []
        for loc, i in sorted(e["lost"].items(), key=lambda kv: kv[1]["at"], reverse=True):
            probs.append((loc, i))
        for loc in e["disputed"]:
            probs.append((loc, {"why": "disputed", "at": "", "now": p.cat.locs.get(loc, {}).get("sha")}))
        if probs:
            d.add("")
            d.sec("PROBLEMS" if (e["corrupt"] or st == "LOST") else "HISTORY OF ITS PLACES")
            texts = {"corrupt": ("✘", "PedrBad", "corrupt: the same size and mtime, other bytes"),
                     "gone": ("⌫", "PedrLost", "gone: no longer on the drive"),
                     "changed": ("↻", "PedrDim", "rewritten (size or mtime changed)"),
                     "replaced": ("↻", "PedrDim", "a newer version took its path"),
                     "differs": ("≠", "PedrWarn", "claimed, but the drive holds other bytes"),
                     "moved": ("→", "PedrDim", "moved"),
                     "disputed": ("⇄", "PedrWarn", "two indexes claim different contents here: verify")}
            for loc, i in probs[:12]:
                icon, hl, text = texts.get(i["why"], ("·", "PedrDim", i["why"]))
                row = d.add((f" {icon} ", hl), (loc, "PedrExt" if p.usable(core.loc_split(loc)[0]) else "PedrDim"),
                            (f"  {text}", hl if i["why"] == "corrupt" else "PedrDim"),
                            (f" · now {i['now'][:10]}" if i.get("now") else "", "PedrDim"),
                            (f" · {when(i['at'])}" if i.get("at") else "", "PedrDim"))
                locs[row] = loc
        for vpath, vs in e["versions"].items():  # the versions of its path(s), the latest first
            d.add("")
            d.sec(f"VERSIONS {vpath}", STATUS_HL.get(st, "PedrSection"))
            for v in vs:
                mark, hl = ("★", "PedrOk") if v["latest"] else ("·", "PedrDim")
                when_s = when(v["time"]) if v["time"] else "overwritten, kept nowhere" if not v["live"] else "?"
                where = (f"{v['copies']} cop{'ies' if v['copies'] > 1 else 'y'} here" if v["live"] else
                         "in an attic" if v["sha"] in p.cat.by_sha and p.cat.by_sha[v["sha"]] else "gone")
                row = d.add((f" {mark} ", hl), (v["sha"][:10], "PedrSha"), (f"  {when_s:<20s}", "PedrVal" if v["latest"] else "PedrDim"),
                            (f"  {where:<14s}", "PedrDim"), ("  latest" if v["latest"] else "  older", hl),
                            ("  ◀ this one" if v["sha"] == sha else "", "PedrName"))
                shas[row] = v["sha"]
        # what can be done now
        nxt = []
        size = int(e["size"] or 0)
        srcs = p.sources(e)
        if e["corrupt"]:
            bad_ext = sorted({core.loc_split(l)[0] for l in e["corrupt"]})
            off = [x for x in bad_ext if not p.usable(x)]
            if srcs and not off:
                nxt.append(("R", "repairs it from " + srcs[0]["loc"] + " (the bad file goes to the attic)"))
            else:
                nxt.append(("⏏", "plug in " + ", ".join(off or sorted(e["exts"])) + " to repair it"))
        if st in ("UNDER", "LOST") or (e["domains"] < e["want"]):
            tg = p.pick_targets(e, max(1, e["want"] - e["domains"]), size) if srcs else []
            if srcs and tg:
                nxt.append(("c", f"copies it to {', '.join(tg)} (another device, {size_h(p.usage(tg[0])[0])} free)"))
            elif not srcs and e["exts"]:
                nxt.append(("⏏", "plug in " + " or ".join(sorted(e["exts"])) + " (it holds a copy)"))
            elif srcs:
                off = p.offline_targets(e, size)[:2]
                nxt.append(("⏏", ("plug in " + " or ".join(off) + " to copy it to another device") if off
                            else "no extent on another device has room for it"))
        if st == "1LOC":
            tg = p.pick_targets(e, 1, size, other_location=True) if srcs else []
            here = ", ".join(e["locations"])
            if tg:
                nxt.append(("c", f"copies it to {tg[0]} @{p.location(tg[0])} (every copy is @{here} now)"))
            elif not srcs:
                nxt.append(("⏏", "plug in " + " or ".join(sorted(e["exts"])) + " (it holds a copy), and a drive of "
                            f"another location than {here}"))
            else:
                off = p.offline_targets(e, size, other_location=True)[:2]
                nxt.append(("⏏", ("plug in " + " or ".join(f"{x} @{p.location(x)}" for x in off) + f" (not @{here})") if off
                            else f"no extent with another location than {here} has room: L in EXTENTS sets a drive's location"))
        if any(r["state"] != "ok" and r["mounted"] for r in e["reps"]) or (e["disputed"] and any(
                p.usable(core.loc_split(l)[0]) for l in e["disputed"])):
            nxt.append(("v", "hashes the mounted copies never verified"))
        if nxt:
            d.add("")
            d.sec("NEXT")
            for k, t in nxt:
                d.add(" ", (f" {k} ", "PedrKeyChip"), (f" {t}", "PedrVal"))
        if e["hist"] or e["notes"]:
            d.add("")
            d.sec("HISTORY")
            items = [(at, t) for at, t in e["hist"]] + [(at, f"✎ {t}" + (f" ({by})" if by else "")) for at, t, by in e["notes"]]
            for at, t in sorted(items)[-14:]:
                d.add((f" {when(at)}  ", "PedrDim"), (t, "PedrVal"))
        return e, d, locs, shas

    def render_entry(self, force=False):
        sha = self.sel
        if not sha or sha not in self.p.cat.by_sha and sha not in self.p.cat.lost and sha not in self.p.cat.disputed:
            msg = {"t": "entry", "sha": None, "title": "", "chip": "", "st": None,
                   "lines": [" ENTRY — move the cursor to an entry in PFI"], "hls": [], "locs": {}}
        else:
            e, d, locs, shas = self.entry_doc(sha)
            msg = {"t": "entry", "sha": sha, "title": f"{sha[:10]} {e['name']}", "chip": f"{e['domains']}/{e['want']}",
                   "st": e["status"], "lines": d.lines, "hls": d.hls, "locs": {str(k): v for k, v in locs.items()},
                   "shas": {str(k): v for k, v in shas.items()}}
        key = json.dumps(msg, sort_keys=True)
        if force or key != self.last_entry:
            self.last_entry = key
            emit(msg)

    def render_exts(self):
        p = self.p
        d = Doc()
        rows = {}
        labels = p.labels()
        for label in sorted(labels, key=lambda l: (l not in p.mounts, labels.index(l))):  # the mounted ones first
            i = p.ext_info(label)
            used, free = i["used"], i["free"]
            free_s = size_h(free) if free is not None else "?"
            size_s = f"{size_h((used or 0) + (free or 0)):>5s}" if free is not None else "    ?"  # the chip tells the free
            extra = [f"{i['files']} files"]
            if i["pending"]:
                extra.append(f"{i['pending']} unhashed")
            if i["device"]:
                extra.append(i["device"])
            if i["location"]:
                extra.append("@" + i["location"])
            if i["mounted"] and i["model"]:
                extra.append(i["model"])
            if i["mounted"] and i["legacy"] and not i["why"]:
                extra.append("no id")
            if not i["known"]:
                extra.append("not listed (+)")  # + puts it in extents.yaml
            row = d.add((f" {label:<11s}", "PedrExt" if i["mounted"] else "PedrDim"),
                        (f" {bar(used, free)} ", "PedrBar" if i["mounted"] else "PedrDim"),
                        (size_s, "PedrVal" if i["mounted"] else "PedrDim"),
                        ("  " + " · ".join(extra), "PedrDim"))
            chips = []
            if i["mounted"] and i["bare"]:
                chips = [[" MARKER ", "PedrEdgeWarn"], [" ✗ ", "PedrEdgeWarnInv"]]
            elif i["mounted"] and i["idok"] is False:
                chips = [[" ID ", "PedrEdgeBad"], [" ≠ ", "PedrEdgeBadInv"]] if "its id" in i["why"] else \
                        [[" DUP ", "PedrEdgeBad"], [" 2 ", "PedrEdgeBadInv"]] if "two mounts" in i["why"] else \
                        [[" WID ", "PedrEdgeBad"], [" ≠ ", "PedrEdgeBadInv"]]
            elif i["mounted"]:
                chips = [[" ON ", "PedrEdgeUp"], [f" {free_s} ", "PedrEdgeUpInv"]]
            elif i["touched"] or i["newest"]:
                last = i["newest"] or core.iso(i["touched"])
                chips = [[" OFF ", "PedrEdgeOff"], [f" {day(last)} ", "PedrEdgeOffInv"]]
            rows[str(row)] = {"label": label, "chips": chips}
            if i["mounted"] and i["why"]:
                d.add(("   ⚠ " + i["why"], "PedrWarn" if i["bare"] else "PedrBad"))
        if not p.mounts:
            d.add((" nothing mounted in " + " · ".join(f"{tilde(b)}/DATUM_XXXX" for b, _ in p.probe_bases())
                   + " (a drive mounted elsewhere: PEDRIVE_BASEDIR, PEDR_XBASE or --mount)", "PedrDim"))
        if not d.lines:
            d.add((" no extent known: .properd/extents.yaml is empty and nothing is mounted", "PedrDim"))
        msg = {"t": "exts", "lines": d.lines, "hls": d.hls, "rows": rows, "mounted": len(p.mounts)}
        key = json.dumps(msg, sort_keys=True)
        if key != self.last_exts:
            self.last_exts = key
            emit(msg)

    def render(self, force=False):
        with self.p.lock:
            self.recompute()
            self.render_marks()
            self.render_exts()
            self.render_entry(force)
        self.pfi_writeback()
        self.emit_state()

    # ----- the live picture
    def watcher(self):
        last_look = 0.0
        while self.running:
            try:
                now = time.time()
                if now - last_look >= self.args.interval:
                    last_look = now
                    self.look()
                if self.dirty.is_set():
                    self.dirty.clear()
                    self.render()
            except Exception as e:
                logw(f"watch error: {type(e).__name__}: {e}", "ErrorMsg")
            time.sleep(0.25)

    def look(self):
        p = self.p
        plugged, unplugged = p.refresh_mounts()
        for label in plugged:
            m = p.mounts[label]
            chat(f"🔌 {label} plugged in at {tilde(m['mount'])}" + (f" — ⚠ {m['why']}" if m["why"] else ""),
                 "WarningMsg" if m["why"] else "Special")
            self.event("plugged", label=label, mount=m["mount"])
            if self.args.autoscan and m["idok"]:
                self.on_op({"op": "scan", "label": label, "auto": True})
        for label in unplugged:
            chat(f"⏏ {label} is gone", "Comment")
            self.event("unplugged", label=label)
        if plugged or unplugged:
            self.dirty.set()
        if p.cat.changed():
            with p.lock:
                p.cat.load()
            self.dirty.set()
        if p.conf.reload_if_changed():
            self.dirty.set()
        if p.import_pfi():
            chat("📥 pfi.yson.yaml changed: its claims are in the catalog", "Comment")
            self.dirty.set()
        own = p.cat.sizes.get(p.cat.own)
        for label in list(p.mounts):  # the drives carry the catalog as it is now
            if p.usable(label) and self.synced.get(label) != own and time.time() - self.synced.get(label + "@", 0) > 60:
                self.synced[label], self.synced[label + "@"] = own, time.time()
                try:
                    p.sync_extent(label)
                except OSError as e:
                    logw(f"sync {label}: {e}", "ErrorMsg")
        up = self.llm.ready() if self.llm.client else False
        if up != self.llm_up:
            self.llm_up = up
            self.emit_state()

    # ----- ops (keys in the panes, === commands): one at a time
    def on_op(self, msg):
        self.ops.put(msg)
        self.emit_state()

    def op_worker(self):
        while self.running:
            try:
                msg = self.ops.get(timeout=0.5)
            except queue.Empty:
                continue
            op = msg.get("op")
            if op in ("select", "filter", "refresh", "plan", "pfi_buf", "pfi_saved", "volume"):
                try:
                    self.quick_op(msg)
                except Exception as e:
                    chat(f"✘ {op}: {type(e).__name__}: {e}", "ErrorMsg")
                self.emit_state()
                continue
            self.cancel.clear()
            try:
                self.run_op(msg)
            except Cancelled:
                chat("  ✖ cancelled", "WarningMsg")
            except PedrError as e:
                chat(f"  ✘ {e}", "ErrorMsg")
            except Exception as e:
                chat(f"  ✘ {op}: {type(e).__name__}: {e}", "ErrorMsg")
            finally:
                self.job = None
                self.dirty.set()
                self.emit_state()

    def quick_op(self, msg):
        op = msg.get("op")
        if op == "select":
            self.sel = msg.get("sha") or None
            with self.p.lock:
                self.render_entry()
            self.emit_state()
        elif op == "filter":
            self.filter = parse_filter(msg.get("text") or "", self.p.labels())
            self.emit_filter()
            self.emit_state()
        elif op == "pfi_buf":
            was, self.pfi_modified = self.pfi_modified, bool(msg.get("modified"))
            if was and not self.pfi_modified:
                self.dirty.set()
        elif op == "pfi_saved":
            self.pfi_modified = False
            n = self.p.import_pfi(force=True)
            if n:
                chat(f"📥 {n} new claims from your edit of {os.path.basename(self.p.legacy)}", "Comment")
            self.dirty.set()
        elif op == "volume":
            chat(self.volume_text(), "Comment")
        elif op == "refresh":
            self.look()
            self.render(force=True)
        elif op == "plan":
            chat(self.plan_text(), "Comment")

    def run_op(self, msg) -> str:
        op, p = msg.get("op"), self.p
        sha = msg.get("sha")
        if not sha and msg.get("ref") and op in ("replicate", "repair", "fetch", "note") or \
                (op == "want" and msg.get("ref") not in (None, "*") and not msg.get("all")):
            sha = p.one(msg["ref"])
        with self.job_lock:
            if op == "scan":
                labels = [msg["label"]] if msg.get("label") else sorted(l for l in p.mounts if p.usable(l))
                out = []
                for label in labels:
                    self.job = {"what": f"scan {label}", "pct": None, "text": ""}
                    self.emit_state()
                    r = p.scan(label, self.cancel, self.progress)
                    out.append(self.scan_line(r))
                    chat(("  🔎 " if msg.get("auto") else "🔎 ") + out[-1], "Comment")
                    self.event("scan", label=label, files=r["files"], new=r["new"], changed=r["changed"], gone=r["gone"])
                    if r["pending"] and self.args.autohash and msg.get("auto"):
                        self.ops.put({"op": "verify", "ref": "pending", "label": label, "auto": True})
                return "\n".join(out) or "no extent is mounted"
            if op in ("verify", "pending"):
                if op == "pending" or msg.get("ref") == "pending":
                    locs = [l for l in p.targets("pending") if not msg.get("label") or l.startswith(msg["label"] + "/")]
                    what = f"the unhashed files{' of ' + msg['label'] if msg.get('label') else ''}"
                elif msg.get("loc"):
                    locs, what = [msg["loc"]], msg["loc"]
                elif msg.get("label") and not sha:
                    locs, what = p.targets(msg["label"]), msg["label"]
                else:
                    locs, what = p.targets(sha or msg.get("ref", "")), (sha[:10] if sha else msg.get("ref"))
                self.job = {"what": "verify", "pct": 0, "text": ""}
                self.emit_state()
                r = p.verify(locs, self.cancel, self.progress)
                text = self.verify_line(r, what)
                chat(("  " if msg.get("auto") else "") + text, "ErrorMsg" if r["corrupt"] else "Comment")
                self.event("verify", what=what, ok=r["ok"], hashed=r["hashed"], corrupt=len(r["corrupt"]))
                return text
            if op == "scrub":
                gb = float(msg.get("gb") or self.args.scrub_gb)
                locs = p.scrub_targets(msg.get("label") or "")
                self.job = {"what": "scrub", "pct": 0, "text": ""}
                self.emit_state()
                r = p.verify(locs, self.cancel, self.progress, max_bytes=gb * (1 << 30))
                text = self.verify_line(r, f"the least recently verified copies ({gb:g}G)")
                chat("🧽 " + text, "ErrorMsg" if r["corrupt"] else "Comment")
                self.event("scrub", gb=gb, ok=r["ok"], corrupt=len(r["corrupt"]))
                return text
            if op == "replicate":
                sha = sha or p.one(msg.get("ref", ""))
                self.job = {"what": "copy", "pct": 0, "text": ""}
                self.emit_state()
                to = [msg["to"]] if msg.get("to") else None
                r = p.replicate(sha, to, self.cancel, self.progress)
                text = self.result_line("📀", r, sha)
                chat(text, "ErrorMsg" if r["errors"] and not r["copied"] else "Comment")
                self.event("replicate", sha=sha, copied=r["copied"], errors=r["errors"])
                return text
            if op == "repair":
                sha = sha or p.one(msg.get("ref", ""))
                self.job = {"what": "repair", "pct": None, "text": ""}
                self.emit_state()
                r = p.repair(sha, self.cancel, self.progress)
                text = f"🩹 {sha[:10]}: " + (f"repaired {', '.join(r['repaired'])}" if r["repaired"] else "nothing repaired") + \
                       (" · " + "; ".join(r["errors"]) if r["errors"] else "")
                chat(text, "ErrorMsg" if r["errors"] and not r["repaired"] else "Comment")
                self.event("repair", sha=sha, repaired=r["repaired"], errors=r["errors"])
                return text
            if op == "fetch":
                sha = sha or p.one(msg.get("ref", ""))
                self.job = {"what": "fetch", "pct": None, "text": ""}
                self.emit_state()
                r = p.fetch(sha, unpack=bool(msg.get("unpack", True)), cancel=self.cancel)
                text = f"📥 {sha[:10]} → {tilde(r['dest'])} (from {r['from']})" + \
                       (f" · unpacked in {tilde(r['unpacked'])}" if r.get("unpacked") else "") + \
                       (f" · the file there before is now {tilde(r['aside'])}" if r.get("aside") else "") + \
                       (" · " + "; ".join(r["errors"]) if r["errors"] else "")
                chat(text, "Comment")
                self.event("fetch", sha=sha, dest=r["dest"])
                return text
            if op == "put":
                self.job = {"what": "put", "pct": 0, "text": ""}
                self.emit_state()
                to = [t for t in re.split(r"[,\s]+", msg.get("to") or "") if t] or None
                r = p.put(msg["path"], msg.get("copies"), to, self.cancel, self.progress, bool(msg.get("force")))
                text = "💾 " + self.put_line(msg["path"], r)
                chat(text, "ErrorMsg" if r.get("errors") else "Comment")
                self.event("put", path=msg["path"], targets=r["targets"], copied=r["copied"], errors=r["errors"][:5])
                return text
            if op == "sync":
                self.job = {"what": "sync", "pct": None, "text": ""}
                self.emit_state()
                rows = p.sync_volume(self.cancel, self.progress)
                lines = [self.put_line(path, r) for path, r in rows]
                text = (f"💾 sync {tilde(p.volume)}:" + "".join("\n  " + x for x in lines)) if lines else \
                    f"💾 sync: no folder of {tilde(p.volume)} has a .properd/pedrive.yaml with bundle: true or manifest: true"
                chat(text, "ErrorMsg" if any(r.get("errors") or r.get("error") for _, r in rows) else "Comment")
                self.event("sync", items=len(rows), copied=sum(int(r.get("copied") or 0) for _, r in rows))
                return text
        # quick changes (no job)
        if op == "note":
            p.note(sha, msg.get("text") or "")
            return f"✎ noted on {sha[:10]}"
        if op == "want":
            target = "*" if msg.get("ref") == "*" or msg.get("all") else sha
            n = int(msg.get("n") or 0)
            p.want(target, n)
            who = "every entry (the default)" if target == "*" else target[:10]
            chat(f"want {n} copies for {who}" if n > 0 else f"{who}: back to {p.default_want()} copies", "Comment")
            return "ok"
        if op == "forget":
            p.forget(msg["loc"])
            chat(f"forgot {msg['loc']} (the file, if any, is untouched)", "Comment")
            return "ok"
        if op == "adopt":
            text = p.adopt(msg["label"], bool(msg.get("force")))
            chat("🪪 " + text, "Comment")
            return text
        if op == "enroll":
            text = p.enroll(msg["label"])
            chat(text, "Comment")
            return text
        if op in ("device", "location", "site"):
            text = p.set_conf(msg["label"], "device" if op == "device" else "location", msg.get("text") or "")
            chat(text, "Comment")
            return text
        if op == "export":
            self.pfi_writeback(force=True)
            return p.legacy
        if op == "import":
            n = p.import_pfi(force=True)
            chat(f"📥 {n} new claims from pfi.yson.yaml", "Comment")
            return str(n)
        raise PedrError(f"unknown op {op}")

    # ----- texts (chat lines, LLM results)
    @staticmethod
    def scan_line(r: dict) -> str:
        return (f"{r['label']}: {r['files']} files · {r['new']} new · {r['changed']} changed · {r['gone']} gone"
                + (f" · {r['claims']} claims from manifests" if r["claims"] else "")
                + (f" · {r['pending']} to hash (v in EXTENTS)" if r["pending"] else "")
                + (f" · ⚠ {len(r['parts'])} interrupted copies (*.pedr-part)" if r["parts"] else "")
                + (f" · ⚠ {len(r['unreadable'])} folders unreadable (their files kept as they were)" if r.get("unreadable") else "")
                + f" · {r['secs']}s")

    @staticmethod
    def verify_line(r: dict, what) -> str:
        parts = [f"✔ {r['ok']} ok"]
        if r["hashed"]:
            parts.append(f"{r['hashed']} hashed for the first time")
        if r["corrupt"]:
            parts.append(f"✘ {len(r['corrupt'])} CORRUPT: " + ", ".join(r["corrupt"][:4]))
        if r["changed"]:
            parts.append(f"{len(r['changed'])} changed since (rewritten)")
        if r["gone"]:
            parts.append(f"{len(r['gone'])} gone")
        if r["offline"]:
            parts.append(f"{r['offline']} offline")
        if r["left"]:
            parts.append(f"{r['left']} left for next time")
        if r["errors"]:
            parts.append(f"{len(r['errors'])} errors: " + "; ".join(r["errors"][:2]))
        return f"verify {what}: " + " · ".join(parts) + f" · {size_h(r['bytes'])} in {r['secs']}s"

    @staticmethod
    def result_line(icon, r, sha) -> str:
        bits = []
        if r["copied"]:
            bits.append("copied to " + ", ".join(r["copied"]) + " (read back, verified)")
        if r["already"]:
            bits.append("already on " + ", ".join(r["already"]))
        if r["moved"]:
            bits.append("another version moved to the attic: " + ", ".join(r["moved"]))
        if r["errors"]:
            bits.append("✘ " + "; ".join(r["errors"]))
        return f"{icon} {sha[:10]}: " + (" · ".join(bits) or "nothing to do")

    @staticmethod
    def put_line(path: str, r: dict) -> str:
        if r.get("error"):
            return f"{path}: ✘ {r['error']}"
        if r.get("unchanged"):
            head = f"{path}: unchanged" + (f", {r['copied']} missing cop{'ies' if r['copied'] > 1 else 'y'} made on "
                                           f"{', '.join(r['targets'])}" if r["copied"] else ", every copy in place")
        else:
            head = (f"{path} ({r['mode']}, {r['files']} files, {size_h(r['bytes'])}) → {', '.join(r['targets'])}: "
                    f"{r['copied']} copied, {r['same']} already there")
        return (head + (f" · {len(r['moved'])} older versions to the attic" if r["moved"] else "")
                + (f" · fewer devices than {r['want']}: plug in {', '.join(r['need'])}" if r["need"] else "")
                + "".join(f" · {x}" for x in r.get("extra") or []) + "".join(f" · ✘ {x}" for x in r["errors"][:5]))

    def volume_text(self) -> str:
        items = self.p.volume_items()
        if not items:
            return (f"volume {tilde(self.p.volume)}: no folder with .properd/pedrive.yaml (bundle: true or "
                    "manifest: true)")
        return f"volume {tilde(self.p.volume)}:\n" + "\n".join(
            f"  {it['state']:<7s} {it['mode']:<6s} {it['path']} · {it['files']} files {size_h(it['bytes'])}"
            + (f" · last put {when(it['at'])}" if it["at"] else "") for it in items)

    def risk_text(self, limit=10) -> str:
        bad = [e for e in self.ents if e["status"] in ("BAD", "LOST", "UNDER", "1LOC", "MVER")][:limit]
        return "\n".join(f"{e['status']} {e['domains']}/{e['want']} {e['sha'][:10]} {clip(e['name'], 70)}"
                         for e in bad) or "(nothing at risk)"

    def status_text(self) -> str:
        p = self.p
        c = p.counts()
        pend = len(p.targets("pending"))
        return (" · ".join(f"{k} {v}" for k, v in c.items()) + f" · want {p.default_want()} copies by default\n"
                f"mounted: {', '.join(sorted(p.mounts)) or 'none'} · {pend} files listed but never hashed\n"
                f"catalog: {p.cat.n_events} events from {len(p.cat.journals())} journal(s) in {tilde(p.dir)}")

    def extents_text(self) -> str:
        out = []
        for label in self.p.labels():
            i = self.p.ext_info(label)
            out.append(f"{label} {'MOUNTED' if i['mounted'] else 'offline'}" + (f" ⚠ {i['why']}" if i["why"] else "")
                       + f" free {size_h(i['free'])} · {i['files']} files · {i['pending']} unhashed"
                       + f" · device {i['device'] or label}" + (f" · location {i['location']}" if i["location"] else "")
                       + (f" · last verified {day(i['newest'])}" if i["newest"] else ""))
        return "\n".join(out) or "(no extent known)"

    def entries_text(self, query="", status="", ext="", limit=20) -> str:
        st = " ".join(STATUS_WORDS.get(w.lower(), w.upper()) for w in (status or "").split())
        ents = self.p.entries(query or "", st, (ext or "").upper(), 0)
        lines = [f"{e['status']} {e['domains']}/{e['want']} {e['sha'][:10]} {clip(e['name'], 80)}"
                 + (f" (+{len(e['names']) - 1})" if len(e["names"]) > 1 else "") for e in ents[:int(limit or 20)]]
        return f"{len(ents)} entries" + (f", the first {len(lines)}:\n" if lines else "") + "\n".join(lines)

    def entry_text(self, sha: str) -> str:
        e = self.p.entry(sha)
        out = [f"{e['status']} {sha} {size_h(e['size'])} · {e['domains']} of {e['want']} devices"
               + (" · copies on ONE disk" if "1disk" in e["flags"] else "")
               + (f" · locations: {', '.join(e['locations'])}" if e["locations"] else ""), "names: " + "; ".join(e["names"][:4])]
        for vpath, vs in e["versions"].items():
            out.append(f"versions of {vpath}: " + "; ".join(
                f"{v['sha'][:10]}{' (this)' if v['sha'] == sha else ''} {'latest' if v['latest'] else 'older'}"
                + (f" {day(v['time'])}" if v["time"] else "") for v in vs))
        if e["note"]:
            out.append("note: " + e["note"])
        for r in e["reps"]:
            out.append(f"  {r['state']} {r['loc']} [device {r['domain']}{' @' + r['location'] if r['location'] else ''}] "
                       f"{'mounted' if r['mounted'] else 'offline'}"
                       + (f" verified {day(r['verified'])}" if r["verified"] else ""))
        for l, i in e["lost"].items():
            out.append(f"  {i['why']} {l} {day(i['at'])}")
        for l in e["disputed"]:
            out.append(f"  disputed {l}")
        return "\n".join(out)

    def plan_text(self) -> str:
        pl = self.p.plan()
        out = ["plan:"]
        for k, label in (("repair", "repair"), ("replicate", "copy to another device"), ("verify", "verify")):
            v = pl["now"][k]
            if v:
                out.append(f"  now: {label} {len(v)} — " + ", ".join(f"{s[:8]}" for s in v[:6]) + (" …" if len(v) > 6 else ""))
        if pl["pending"]:
            out.append(f"  now: hash {pl['pending']} files listed but never hashed (===v pending)")
        for x, v in list(pl["plug"].items())[:6]:
            out.append(f"  plug in {x}: unblocks {len(v)} entr{'y' if len(v) == 1 else 'ies'}")
        if pl["lost"]:
            out.append(f"  {len(pl['lost'])} LOST: no copy left anywhere known")
        if len(out) == 1:
            out.append("  nothing to do: every entry is OK")
        return "\n".join(out)

    # ----- input
    def submit(self, text, origin=None, ctx=None):
        self.pending += 1
        self.tasks.put((text, origin, ctx))
        self.emit_state()

    def on_input(self, text: str):
        text = (text or "").strip()
        if not text:
            return
        if self.approval:
            self.approval["answer"] = text.lower()
            self.approval["event"].set()
            return
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        args = arg.split()
        if text in ("===h", "?", ":help"):
            return chat(HELP_TEXT, "Comment")
        if text == "===a":
            self.auto = not self.auto
            chat(f"auto-approve (copies, repairs, puts, shell from the LLM): {'ON' if self.auto else 'off'}", "WarningMsg")
            return self.emit_state()
        if text == "===x":
            return self.do_cancel()
        if text == "====":
            self.recent.clear()
            return chat("context reset: earlier requests forgotten", "Comment")
        if text == "===T":
            self.llm.think = not self.llm.think
            chat(f"LLM thinking: {'on' if self.llm.think else 'OFF'}", "WarningMsg")
            return self.emit_state()
        if cmd == "===s":
            return self.on_op({"op": "scan", "label": arg.upper() or None})
        if cmd == "===v":
            a = arg or "pending"
            if core.LABEL_RE.match(a.upper()):
                return self.on_op({"op": "verify", "label": a.upper()})
            return self.on_op({"op": "verify", "ref": a})
        if cmd == "===S":
            return self.on_op({"op": "scrub", "gb": float(args[0]) if args and re.match(r"^[\d.]+$", args[0]) else None})
        if cmd == "===P":
            return self.on_op({"op": "plan"})
        if cmd == "===c" and args:
            return self.on_op({"op": "replicate", "ref": args[0], "to": args[1].upper() if len(args) > 1 else None})
        if cmd == "===R" and args:
            return self.on_op({"op": "repair", "ref": args[0]})
        if cmd == "===o" and args:
            return self.on_op({"op": "fetch", "ref": args[0]})
        if text == "===p":
            return self.on_op({"op": "sync"})
        if text == "===V":
            return self.on_op({"op": "volume"})
        if cmd == "===p" and args:
            return self.on_op({"op": "put", "path": args[0], "copies": int(args[1]) if len(args) > 1 and args[1].isdigit() else None,
                               "force": "--force" in args})
        if cmd == "===f":
            return self.on_op({"op": "filter", "text": arg})
        if cmd == "===W" and len(args) == 2 and args[1].isdigit():
            return self.on_op({"op": "want", "ref": args[0], "n": int(args[1]), "all": args[0] == "*"})
        if cmd == "===N" and len(args) >= 2:
            return self.on_op({"op": "note", "ref": args[0], "text": " ".join(args[1:])})
        if cmd == "===A" and args:
            return self.on_op({"op": "adopt", "label": args[0].upper(), "force": "--force" in args})
        if text == "===e":
            return self.on_op({"op": "export"})
        if text == "===i":
            return self.on_op({"op": "import"})
        if text.startswith("===n"):
            return self.net_command(text[4:])
        if text.startswith("==="):
            return chat("✘ unknown command (===h)", "ErrorMsg")
        chat("")
        chat("▶ " + text, "Title")
        if self.current:
            chat("  (queued after the current task)", "Comment")
        self.submit(text)

    def do_cancel(self):
        self.cancel.set()
        if self.approval:
            self.approval["answer"] = "n"
            self.approval["event"].set()
        while True:
            try:
                self.ops.get_nowait()
            except queue.Empty:
                break
        chat("✖ cancelling…", "WarningMsg")

    def net_command(self, rest):
        sub, _, arg = rest.strip().partition(" ")
        if sub == "j":
            name, _, purpose = arg.strip().partition(" ")
            self.iface.join(name or None, purpose.strip() or None)
        elif sub == "l":
            self.iface.leave()
        elif sub == "s" and arg.strip():
            self.iface.say(arg.strip())
        elif sub == "w":
            chat(self.iface.net.who() if self.iface.connected else "not connected", "Comment")
        else:
            s = self.iface.summary()
            chat(f"🌐 {'joined' if s['joined'] else 'not joined'} · {'connected' if s['connected'] else 'disconnected'} "
                 f"· {s['network'] or 'network'} {s['hub']} as @{s['name']} [{s['state']}]\n"
                 "   ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · ===nw who", "Comment")

    def approve(self, what: str) -> bool:
        if self.auto:
            return True
        ev = threading.Event()
        self.approval = {"text": what, "event": ev, "answer": ""}
        chat(f"  ❓ allow {what} ?  [y]es / [n]o / [a]lways", "WarningMsg")
        emit({"t": "show"})
        self.set_phase("approval")
        while not ev.wait(0.2):
            if self.cancel.is_set():
                break
        ans = self.approval["answer"]
        self.approval = None
        if ans.startswith("a"):
            self.auto = True
        ok = ans[:1] in ("y", "a")
        chat("    approved" if ok else "    denied", "Comment")
        self.set_phase("working")
        return ok

    # ----- the LLM loop
    def worker(self):
        while self.running:
            try:
                text, origin, ctx = self.tasks.get(timeout=0.5)
            except queue.Empty:
                continue
            self.pending = max(0, self.pending - 1)
            self.current = (text, origin)
            self.cancel.clear()
            self.set_phase("working")
            if origin:
                chat("")
                chat(f"🌐 network request #{origin.get('id')} from @{origin.get('from')}: {clip(text, 300)}", "Special")
            logw(f"▶ {clip(text, 200)}", "Title")
            status, reply = "FAILED", ""
            try:
                if not self.llm.ready():
                    raise RuntimeError(f"no LLM answers at {self.llm.host}:{self.llm.port} (the === commands and the "
                                       "pane keys work without it)")
                status, reply = self._run_task(text, origin)
            except Cancelled:
                status, reply = "CANCELLED", "Cancelled."
            except Exception as e:
                status, reply = "FAILED", f"{type(e).__name__}: {e}"
            chat(f"{'✔' if status == 'SUCCESS' else '✖'} {status}", "DiagnosticOk" if status == "SUCCESS" else "ErrorMsg")
            if reply:
                chat(reply)
            if status == "SUCCESS" and not origin:
                self.recent.append(f"- {clip(text, 160)} → {clip(reply, 200)}")
            if origin:
                self.iface.answer(origin, status, reply)
            self.current = None
            self.set_phase("idle")
            if self.iface.connected:
                self.iface.set_state(self.iface.idle_state())

    def context_block(self, origin) -> str:
        p = self.p
        mounted = []
        for label in sorted(p.mounts):
            i = p.ext_info(label)
            mounted.append(f"{label} ({i['device'] or 'own device'}, {size_h(i['free'])} free, {i['files']} files, "
                           f"{i['pending']} unhashed{', ⚠ ' + i['why'] if i['why'] else ''})")
        offline = [l for l in p.labels() if l not in p.mounts]
        parts = [f"[TODAY] {utc_now()} (UTC)",
                 f"[PEDRIVE] {tilde(p.home)} · copies wanted by default: {p.default_want()}",
                 "[MOUNTED] " + ("; ".join(mounted) or "none"),
                 f"[OFFLINE] {len(offline)}: " + ", ".join(offline[:16]) + (" …" if len(offline) > 16 else ""),
                 "[ENTRIES] " + " · ".join(f"{k} {v}" for k, v in p.counts().items()) + f" (PFI: {tilde(p.legacy)})",
                 "[VOLUME] " + (", ".join(f"{it['path']} {it['state']}" for it in p.volume_items()[:12]) or
                                f"no folder to store in {tilde(p.volume)}"),
                 "[AT RISK]\n" + self.risk_text(8)]
        if self.sel and not origin:
            e = p.entry(self.sel)
            parts.append(f"[SELECTED] the entry in ENTRY (\"this\", \"it\"): {e['status']} {self.sel[:12]} {e['name']} "
                         f"{e['domains']}/{e['want']} devices")
        if origin:
            parts.append(f"[REQUESTER] @{origin.get('from')} on the network.")
        elif self.recent:
            parts.append("[EARLIER SUCCESSFUL REQUESTS]\n" + "\n".join(self.recent))
        parts.append(f"[NETWORK] {self.iface.net.network} as @{self.iface.net.name}; members: {self.iface.net.who()}"
                     if self.iface.connected else "[NETWORK] not joined")
        return "\n\n".join(parts)

    def _run_task(self, text, origin):
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": self.context_block(origin) + f"\n\n[REQUEST]\n{text}"}]
        seen = {}
        for turn in range(1, self.args.max_turns + 1):
            if turn == self.args.max_turns - 1:
                messages.append({"role": "user", "content": "System: two turns left: declare_result now with what you know."})
            if self.cancel.is_set():
                raise Cancelled()
            self.set_phase(f"thinking {turn}/{self.args.max_turns}")
            logw(f"── turn {turn}/{self.args.max_turns} · :{self.llm.port} ──", "Comment")
            self.trim(messages)
            try:
                raw = self.llm.stream(messages, self.cancel)
            except Exception as e:
                if self.cancel.is_set():
                    raise Cancelled()
                self.llm.model = None
                chat(f"  (LLM error: {clip(str(e), 160)}; trying again)", "Comment")
                time.sleep(2)
                continue
            if self.cancel.is_set():
                raise Cancelled()
            act = parse_llm_json(raw)
            messages.append({"role": "assistant", "content": raw})
            if not act or not (act.get("action_type") or act.get("action")):
                messages.append({"role": "user", "content": "System: reply with ONE JSON object with \"action_type\"."})
                chat("  (unparsable LLM reply, asking again)", "Comment")
                continue
            act = normalize_action(act)
            kind = act["action_type"]
            sig = json.dumps({k: v for k, v in act.items() if k not in ("reason",)}, sort_keys=True)
            if kind != "declare_result" and sig in seen:
                seen[sig] += 1
                chat(f"  ↻ {kind} again: told to use the result it has", "Comment")
                messages.append({"role": "user", "content": "System: you already ran exactly this; its result is above. "
                                 "Use it: run a different action, or declare_result now."})
                if seen[sig] >= 3:
                    return "FAILED", "The LLM kept repeating " + kind + "; its last results are in the PEDR pane."
                continue
            seen[sig] = 1
            if kind == "declare_result":
                st = str(act.get("status") or "SUCCESS").upper()
                return ("SUCCESS" if st == "SUCCESS" else "FAILED"), str(act.get("reply") or "")
            label = " ".join(f"{k}={clip(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), 60)}"
                             for k, v in act.items() if k not in ("action_type", "reason"))
            chat(f"  ⚙ {kind} {label}", "Function")
            if act.get("reason"):
                chat(f"    {clip(act['reason'], 200)}", "Comment")
            self.set_phase(kind)
            try:
                evidence = self.do_action(kind, act, origin)
            except Cancelled:
                raise
            except Exception as e:
                evidence = f"Error: {type(e).__name__}: {e}"
            evidence = str(evidence)
            first = evidence.split("\n", 1)[0]
            chat(f"    → {clip(first, 240)}" + (f"  (+{evidence.count(chr(10))} lines)" if "\n" in evidence else ""),
                 "ErrorMsg" if evidence.startswith(("Error", "System: denied", "✘")) else "Comment")
            messages.append({"role": "user", "content": f"[RESULT of {kind}]\n{evidence[:self.args.max_output]}"})
            self.dirty.set()
        return "FAILED", f"Stopped after {self.args.max_turns} turns without a result."

    def trim(self, messages):
        budget = self.args.max_history
        total = sum(len(m["content"]) for m in messages)
        i = 2
        while total > budget and i < len(messages) - 2:
            m = messages[i]
            if m["role"] == "user" and len(m["content"]) > 400:
                total -= len(m["content"]) - 400
                m["content"] = m["content"][:400] + " …(older result cut)"
            i += 1

    def do_action(self, kind, a, origin) -> str:
        p = self.p
        ref = str(a.get("ref") or a.get("sha") or a.get("entry") or "").strip()
        if kind not in ACTION_NAMES:
            return f"System: unknown action {kind!r}. Use one of: {', '.join(ACTION_NAMES)}"
        if self.args.net_readonly and origin and kind in MUTATING:
            return "System: denied — network requests are read-only here."
        if kind == "status":
            return self.status_text()
        if kind == "extents":
            return self.extents_text()
        if kind == "entries":
            return self.entries_text(a.get("query", ""), a.get("status", ""), a.get("extent", ""), a.get("limit", 20))
        if kind in ("entry", "history"):
            return self.entry_text(p.one(ref))
        if kind == "plan":
            return self.plan_text()
        if kind == "volume":
            return self.volume_text()
        if kind in ASK and not self.approve(f"{kind} {clip(json.dumps({k: v for k, v in a.items() if k not in ('action_type', 'reason')}, ensure_ascii=False), 120)}"):
            return "System: denied by the user."
        if kind == "scan":
            label = str(a.get("extent") or a.get("label") or "").upper() or None
            return self.run_op({"op": "scan", "label": label})
        if kind == "verify":
            r = ref or str(a.get("extent") or "pending")
            if core.LABEL_RE.match(r.upper()):
                return self.run_op({"op": "verify", "label": r.upper()})
            return self.run_op({"op": "verify", "ref": r})
        if kind == "scrub":
            return self.run_op({"op": "scrub", "gb": a.get("gb")})
        if kind == "replicate":
            return self.run_op({"op": "replicate", "sha": p.one(ref), "to": (a.get("to") or "").upper() or None})
        if kind == "repair":
            return self.run_op({"op": "repair", "sha": p.one(ref)})
        if kind == "put":
            return self.run_op({"op": "put", "path": str(a.get("path") or ""), "copies": a.get("copies"),
                                "to": a.get("to")})
        if kind == "fetch":
            return self.run_op({"op": "fetch", "sha": p.one(ref)})
        if kind == "sync":
            return self.run_op({"op": "sync"})
        if kind == "note":
            sha = p.one(ref)
            p.note(sha, str(a.get("text") or ""))
            return f"noted on {sha[:10]}"
        if kind == "want":
            sha = "*" if ref in ("*", "all", "default") else p.one(ref)
            p.want(sha, int(a.get("copies") or a.get("n") or 2))
            return f"want {a.get('copies') or a.get('n')} copies for {'every entry' if sha == '*' else sha[:10]}"
        if kind == "local":
            cmd = str(a.get("command") or "")
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300, cwd=p.home)
            return (r.stdout + r.stderr)[-self.args.max_output:] or f"(exit {r.returncode}, no output)"
        if kind == "who":
            return self.iface.net.who() if self.iface.connected else "System: not connected to the network."
        if kind == "ask_agent":
            return self.iface.ask(str(a.get("to") or ""), str(a.get("text") or ""), a.get("wait") or 120, self.cancel)
        if kind == "wait_agent":
            return self.iface.wait(str(a.get("to") or a.get("from") or ""), a.get("wait") or 120, self.cancel)
        if kind == "post":
            return "posted" if self.iface.say(str(a.get("text") or "")) else "System: not posted (not connected)."
        return f"System: {kind} is not available"


def autopilot_allows() -> bool:
    try:
        import yaml
        data = yaml.safe_load(open(os.path.expanduser("~/echo-home/autopilot.yaml"))) or {}
        v = (data.get("pedr") or {}).get("allow")
        return v is True or str(v).lower() in ("yes", "true", "on")
    except Exception:
        return False


def reader(agent: Agent):
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        t = msg.get("t")
        if t == "input":
            agent.on_input(msg.get("text", ""))
        elif t == "op":
            if msg.get("op") in ("select", "filter", "pfi_buf"):
                agent.quick_op(msg)  # instant: never behind a long job
            else:
                agent.on_op(msg)
        elif t == "net":
            op = msg.get("op")
            if op == "join":
                agent.iface.join(msg.get("name"), msg.get("purpose"), msg.get("hub"), msg.get("network"))
            elif op == "leave":
                agent.iface.leave()
        elif t == "cancel":
            agent.do_cancel()
        elif t == "quit":
            break
    agent.running = False
    agent.cancel.set()
    agent.iface.net.close()
    emit({"t": "exit"})


def main():
    ap = argparse.ArgumentParser(description="pedr: pedrive's redundancy manager (backend of pedr.lua)")
    ap.add_argument("--home", default=os.environ.get("PEDRIVE_HOME"), help="the pedrive folder (~/echo-home/agilite/pedrive)")
    ap.add_argument("--memory", default=os.environ.get("PEDR_HOME"), help="~/echo-home/memory/pedr")
    ap.add_argument("--mount", action="append", help="LABEL=PATH, an extent mounted somewhere (repeat); otherwise "
                    "extents are found only in $PEDR_XBASE/DATUM_XXXX")
    ap.add_argument("--pfi", help="the index the PFI pane shows and pedr keeps (default: <home>/pfi.yson.yaml)")
    ap.add_argument("--pfi-readonly", action="store_true", help="never write pfi.yson.yaml (===e still does)")
    ap.add_argument("--copies", type=int, help="copies wanted by default (2; ===W * <n> changes it for every host)")
    ap.add_argument("--stale-days", type=float, default=365, help="a verification older than this counts as stale")
    ap.add_argument("--interval", type=float, default=5.0, help="seconds between two looks for plugged extents")
    ap.add_argument("--no-autoscan", dest="autoscan", action="store_false", help="do not scan an extent when it is plugged in")
    ap.add_argument("--autohash", action="store_true", help="hash the new files an automatic scan finds")
    ap.add_argument("--scrub-gb", type=float, default=20, help="GB a scrub (===S) reads by default")
    ap.add_argument("--port", type=int, default=int(os.environ.get("LMSH_PORT") or 8080), help="the LLM (OpenAI API)")
    ap.add_argument("--llm-host", default="127.0.0.1")
    ap.add_argument("--think", dest="think", action="store_true", default=True)
    ap.add_argument("--no-think", dest="think", action="store_false")
    ap.add_argument("--auto", action="store_true", help="auto-approve (also autopilot.yaml pedr.allow)")
    ap.add_argument("--max-turns", type=int, default=12)
    ap.add_argument("--max-output", type=int, default=2500)
    ap.add_argument("--max-history", type=int, default=16000)
    g = ap.add_argument_group("Intelligence Network (iFace)")
    g.add_argument("--net-hub", default=os.environ.get("PEDR_NET_HUB", "127.0.0.1:7788"))
    g.add_argument("--net-network", default="")
    g.add_argument("--net-name", default="")
    g.add_argument("--net-purpose", default="")
    g.add_argument("--net-max-depth", type=int, default=4)
    g.add_argument("--net-rate", type=int, default=6)
    g.add_argument("--net-readonly", action="store_true")
    args = ap.parse_args()

    agent = Agent(args)
    p = agent.p
    chat(f"pedr · pedrive's redundancy manager on {p.host}", "Title")
    chat(f"   pedrive {tilde(p.home)} · wid {p.wid} · catalog {tilde(p.dir)} ({p.cat.n_events} events)", "Comment")
    n = p.import_pfi()
    if n:
        chat(f"   📥 {n} claims imported from pfi.yson.yaml (unverified until pedr hashes them)", "Comment")
    chat("   extents: probing " + " · ".join(f"{tilde(b)}/DATUM_XXXX ({why})" for b, why in p.probe_bases())
         + f" · volume {tilde(p.volume)} · pfi {tilde(p.legacy)}", "Comment")
    chat(f"   mounted: {', '.join(sorted(p.mounts)) or 'none'} · copies wanted: {p.default_want()} · ===h help", "Comment")
    logw(f"LLM — pedr's own LLM at {args.llm_host}:{args.port}", "Title")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "Title")
    import pedr_iface
    if pedr_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + pedr_iface.INET_ERROR, "ErrorMsg")
    agent.render(force=True)
    if args.autoscan:
        for label in sorted(p.mounts):
            if p.usable(label):
                agent.on_op({"op": "scan", "label": label, "auto": True})
    threading.Thread(target=agent.worker, daemon=True).start()
    threading.Thread(target=agent.op_worker, daemon=True).start()
    threading.Thread(target=agent.watcher, daemon=True).start()
    if args.net_name:
        agent.iface.join()
    agent.emit_state()
    reader(agent)


if __name__ == "__main__":
    main()
