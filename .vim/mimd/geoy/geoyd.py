#!/usr/bin/env python
"""
geoyd: geoy's daemon, the agent that lives on this computer (its life graph and memory: geoy_core.py; its senses:
geoy_sense.py; the Neovim TUI: geoy.lua).

geoyd senses its surroundings (every image — a copied image, a screenshot, an image file — is SEEN first: OCR +
the multimodal LLM, see Eye), LOCATES itself when it wakes (computer start, wake from sleep), and moves through the
graph of its life: a prompt (or something it is curious about) opens a NEW NODE built from the prompt and what
arrived, linked from the node geoy was at; there geoy works in CYCLES of a few LLM turns (one JSON action per turn)
and saves plan, progress, facts, files and tools, so the next cycle (an ITERATION) continues the same thread.
It runs without a TUI (launchd starts it at login: geoy_core.py install); any number of TUIs attach to its socket
and see everything it does.

Protocol: newline-delimited JSON over <home>/run/geoyd.sock
geoyd -> tui
  {"t":"hello","pid","home","host","born","version"} then {"t":"batch","items":[…]}: the panes' recent lines, views
  {"t":"w","b":"chat"|"log"|"sense","text","hl"} · {"t":"w","b":"log","text","raw":true,"hl"} · {..,"eos":true}
  {"t":"state",…}   header facts: fsm, phase, here, cycle, llm, auto, life, approval, question, queue, arrivals…
  {"t":"view","pane":"node"|"life","lines":[…],"hls":[[row,col,endcol,group]…],"rows":{"<row>":n},"title","chip"}
  {"t":"show"} geoy needs the user (an approval, a question) · {"t":"bye","why"}
tui -> geoyd
  {"t":"input","text"} · {"t":"cancel"} · {"t":"op","op":"view","n"} · {"t":"op","op":"here"}
  {"t":"op","op":"go","n"} · {"t":"op","op":"wake"} · {"t":"stop"}: geoy goes to sleep (geoyd exits)
"""
import argparse
import base64
import fcntl
import hashlib
import itertools
import json
import os
import queue
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from collections import deque
from typing import Callable, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import geoy_core as core  # noqa: E402
from geoy_core import (HOST, PLAN_MARK, Cancelled, GeoyError, Memory, ago, clip, dur, event_line, line1,  # noqa: E402
                       parse_utc, tilde, utc_now, when)
import geoy_sense as sense  # noqa: E402

VERSION = "2026.12.01"
THINK_HL = "GeoyThink"


def _os_line() -> str:
    import platform
    if sys.platform == "darwin":
        v = subprocess.run(["sw_vers", "-productVersion"], capture_output=True, text=True).stdout.strip()
        return f"macOS {v} ({platform.machine()})"
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


OS_LINE = _os_line()
OS_TOOLS = ("networksetup, pmset, system_profiler, ioreg, defaults read, mdfind, lsappinfo; not Linux ones like ip "
            "or nmcli" if sys.platform == "darwin" else "ip, nmcli, lsusb, systemctl, journalctl")


# ---------------------------------------------------------------- the hub: socket, clients, pane history
class Client:
    def __init__(self, conn: socket.socket, hub: "Hub"):
        self.conn, self.hub = conn, hub
        self.wlock = threading.Lock()
        self.alive = True
        try:  # a TUI that stops reading is dropped instead of blocking geoy
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 5, 0))
        except OSError:
            pass

    def send(self, data: bytes):
        if not self.alive:
            return
        with self.wlock:
            try:
                self.conn.sendall(data)
            except OSError:
                self.close()

    def close(self):
        if not self.alive:
            return
        self.alive = False
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()
        self.hub.drop(self)

    def reader(self):
        try:
            f = self.conn.makefile("r", encoding="utf-8", errors="replace", newline="\n")
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                try:
                    self.hub.handler(msg, self)
                except Exception:
                    print(traceback.format_exc(), file=sys.stderr)
        except (OSError, ValueError):
            pass
        self.close()


class Hub:
    PANES = {"chat": 3000, "log": 3000, "sense": 800}

    def __init__(self, path: str):
        self.path = path
        self.clients: List[Client] = []
        self.lock = threading.Lock()
        self.panes = {k: deque(maxlen=v) for k, v in self.PANES.items()}
        self.views: Dict[str, dict] = {}
        self.state: Optional[dict] = None
        self.handler: Callable[[dict, Client], None] = lambda m, c: None
        self.hello: Callable[[], dict] = lambda: {"t": "hello"}
        self.sock = None

    @property
    def attached(self) -> int:
        return len(self.clients)

    def emit(self, msg: dict):
        t = msg.get("t")
        with self.lock:
            if t == "w":
                self.panes.get(msg.get("b") or "chat", self.panes["chat"]).append(msg)
            elif t == "view":
                self.views[msg["pane"]] = msg
            elif t == "state":
                self.state = msg
            clients = list(self.clients)
        if clients:
            data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
            for c in clients:
                c.send(data)

    def drop(self, c: Client):
        with self.lock:
            if c in self.clients:
                self.clients.remove(c)

    def serve(self):
        if os.path.exists(self.path):
            os.unlink(self.path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        os.chmod(self.path, 0o600)
        s.listen(8)
        self.sock = s
        while True:
            try:
                conn, _ = s.accept()
            except OSError:
                return
            c = Client(conn, self)
            with self.lock:
                items = [m for k in ("sense", "log", "chat") for m in self.panes[k]]
                items += list(self.views.values()) + ([self.state] if self.state else [])
                self.clients.append(c)
            c.send((json.dumps(self.hello(), ensure_ascii=False) + "\n").encode("utf-8"))
            for i in range(0, len(items), 400):
                c.send((json.dumps({"t": "batch", "items": items[i:i + 400]}, ensure_ascii=False) + "\n").encode("utf-8"))
            threading.Thread(target=c.reader, daemon=True).start()

    def close(self):
        for c in list(self.clients):
            c.close()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


# ---------------------------------------------------------------- LLM (an OpenAI-compatible server: llama-server)
class LLMDown(Exception):
    pass


def parse_llm_json(raw: str) -> Optional[dict]:
    if not raw:
        return None
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    raw = re.sub(r"<\|channel>thought.*?<channel\|>", "", raw, flags=re.S)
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
                        obj = json.loads(raw[start:i + 1], strict=False)
                        if isinstance(obj, dict):
                            return obj
                    except ValueError:
                        pass
                    break
    return None


class LLM:
    def __init__(self, port: int, host: str, think: bool, emit: Callable[[dict], None], max_tokens: int = 1600):
        self.port, self.host, self.think, self.emit = port, host, think, emit
        self.max_tokens = max_tokens
        self.model = None
        self.vision = False
        self.n_ctx = 0
        self.up = False
        self.client = None
        try:
            from openai import OpenAI
            self.client = OpenAI(base_url=f"http://{host}:{port}/v1", api_key="geoy", timeout=900)
        except ImportError:
            pass

    def ready(self) -> bool:
        if not self.client:
            self.up = False
            return False
        if self.model and self.up:
            return True
        try:
            models = self.client.models.list()
            self.model = models.data[0].id if models.data else None
        except Exception:
            self.model = None
        self.up = bool(self.model)
        if self.up:
            try:
                with urllib.request.urlopen(f"http://{self.host}:{self.port}/props", timeout=3) as r:
                    props = json.loads(r.read() or b"{}")
                self.vision = bool((props.get("modalities") or {}).get("vision"))
                self.n_ctx = int((props.get("default_generation_settings") or {}).get("n_ctx") or 0)
            except Exception:
                self.vision = False
        return self.up

    def probe(self) -> bool:
        self.model = None
        self.up = False
        return self.ready()

    def think_room(self) -> int:
        return min(4000, (self.n_ctx or 16384) // 4) if self.think else 0

    def cap(self) -> int:
        return self.max_tokens + self.think_room()

    def prompt_chars(self, limit: int) -> int:
        """Characters of prompt that fit the server's context (per slot) next to an answer: ~2.8 chars a token."""
        if not self.n_ctx:
            return limit
        return max(6000, min(limit, int((self.n_ctx - self.cap() - 300) * 2.8)))

    def _kw(self, think=None):
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": bool(self.think if think is None else think)}}}

    def log(self, text, hl=None, raw=False):
        self.emit({"t": "w", "b": "log", "text": text, "hl": hl, "raw": raw})

    def stream(self, messages, stop: Callable[[], bool]) -> str:
        if not self.ready():
            raise LLMDown(f"no LLM answers at {self.host}:{self.port}")
        cap = self.cap()  # a small model can run away: an answer is one JSON
        resp = self.client.chat.completions.create(model=self.model, messages=messages, temperature=0.2, stream=True,
                                                   max_tokens=cap, **self._kw())
        out, buf, last, mode, tag = "", "", time.time(), "text", False

        def flush():
            nonlocal buf, last
            if buf:
                self.emit({"t": "w", "b": "log", "text": buf, "raw": True, "hl": THINK_HL if mode == "think" else None})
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

        stopped = False
        try:
            for chunk in resp:
                if stop():
                    stopped = True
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
            if stopped:
                self.emit({"t": "w", "b": "log", "text": " ✖ stopped", "raw": True})
                try:
                    resp.close()
                except Exception:
                    pass
            self.emit({"t": "w", "b": "log", "text": "", "eos": True})
        return out

    def look(self, path: str, ask: str, scratch: str, max_tokens: int = 800, px: int = 1400) -> str:
        if not self.ready():
            raise LLMDown("the LLM is down")
        if not self.vision:
            return "System: the LLM has no vision (llama-server needs --mmproj); read the file name/metadata instead."
        src = path
        if sys.platform == "darwin" and sense.have("sips"):
            tmp = os.path.join(scratch, "look.jpg")
            r = subprocess.run(["sips", "-Z", str(px), "-s", "format", "jpeg", path, "--out", tmp], capture_output=True)
            if r.returncode == 0 and os.path.exists(tmp):
                src = tmp
        with open(src, "rb") as f:
            data = f.read()
        if len(data) > 8 * 1024 * 1024:
            return "System: the image is too large to look at (8 MB max after resizing)."
        mime = "image/jpeg" if src.lower().endswith((".jpg", ".jpeg")) else "image/png"
        content = [{"type": "text", "text": ask or "Describe this image for a companion agent: what it shows, the "
                    "important text in it (OCR), what the user seems to be doing. Be concrete and brief."},
                   {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}]
        r = self.client.chat.completions.create(model=self.model, temperature=0.0, max_tokens=max_tokens,
                                                messages=[{"role": "user", "content": content}], **self._kw(False))
        return (r.choices[0].message.content or "").strip() or "(the LLM said nothing)"


# ---------------------------------------------------------------- the eye: every image is seen before it arrives
EYE_PROMPT = """You are the eyes of geoy, an agent that lives on this computer with its user. {source}
Describe the image for geoy's memory, exactly in this form:
WHAT: one sentence: what the image is (a screenshot of which app or site, a photo, a diagram, a chart, code…)
TEXT: the important text in it, word for word when short (titles, messages, errors, numbers, names), corrected from
the OCR below when there is one; "none" if none
DETAILS: what matters in it, 2 to 4 short lines
USER: what the user seems to be doing or wanting with it, in one line
Only what is visible; no guessing.{ocr}"""

SOURCE = {"copy-image": "The user copied this image to the clipboard.",
          "copy-files": "The user copied this image file ({name}) in the Finder.",
          "screenshot": "The user just took this screenshot ({name}).",
          "download": "This image ({name}) was just downloaded.",
          "look": "The user asked geoy to look at this image ({name})."}


def ocr_block(text: str) -> str:
    return f"\n\nTHE TEXT IN IT, read by the computer's OCR (small errors possible):\n{clip(text, 2000)}" if text else ""


def eye_field(desc: str, key: str) -> str:
    m = re.search(rf"^\s*\**{key}\**\s*:\**\s*(.+?)(?=^\s*\**(WHAT|TEXT|DETAILS|USER)\**\s*:|\Z)", desc or "", re.M | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


class Eye:
    """Every image that comes — copied to the clipboard, a screenshot, an image file — is SEEN by the multimodal
    LLM (thinking off) before it arrives at geoy's node: the description travels as an `eye` event. Without vision
    the images wait (run/eye.jsonl) and are seen when a multimodal LLM powers geoy again."""

    def __init__(self, mind: "Mind"):
        self.mind = mind
        a = mind.args
        port = a.eye_port or a.port
        self.llm = mind.llm if port == a.port else LLM(port, a.llm_host, False, mind.hub.emit, 900)
        self.q: deque = deque()
        self.busy: Optional[dict] = None
        self.lock = threading.Lock()
        self.qpath = mind.mem.path("run", "eye.jsonl")
        self.ipath = mind.mem.path("seen", "index.jsonl")
        self.cache: Dict[str, dict] = {r["sha"]: r for r in core.read_jsonl(self.ipath) if r.get("sha")}
        for ev in core.read_jsonl(self.qpath):
            self.q.append(ev)
        self.blind_said = False

    @staticmethod
    def images(ev: dict) -> List[str]:
        d = ev.get("data") or {}
        paths = list(d.get("images") or []) or ([d["image"]] if d.get("image") else [])
        return [p for p in paths if sense.is_image(p) and os.path.isfile(p)][:3]

    def want(self, ev: dict) -> bool:
        return ev.get("sensor") != "eye" and bool(self.images(ev))

    def can_see(self) -> bool:
        return self.llm.up and self.llm.vision

    def pending(self) -> int:
        return len(self.q)  # the one being seen stays first in the queue until it is seen

    def save(self):
        with self.lock:
            evs = list(self.q)
        core.atomic_write(self.qpath, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in evs))

    def submit(self, ev: dict):
        with self.lock:
            self.q.append(ev)
        self.save()

    def settle(self, timeout: float) -> bool:
        """Wait until what came is seen (a prompt right after a copy is answered knowing the image)."""
        end = time.time() + timeout
        while self.pending() and time.time() < end and self.can_see():
            if self.mind.cancel.is_set():
                return False
            time.sleep(0.3)
        return not self.pending()

    def describe(self, path: str, ev: dict) -> Tuple[str, str]:
        with open(path, "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        hit = self.cache.get(sha)
        if hit:
            return hit["seen"], sha
        src = SOURCE.get(ev.get("kind"), "This image came to geoy ({name}).").format(name=os.path.basename(path))
        front = next((k[6:] for k in (self.mind.env.get("facets") or {}) if k.startswith("front:")), None)
        if front:
            src += f" The user was working in {front}."
        self.mind.logw(f"── 👁 seeing {os.path.basename(path)} · {ev.get('kind')} · :{self.llm.port} · "
                       f"{self.mind.args.eye_px}px ──", "Comment")
        t0 = time.time()
        text = sense.ocr(path, self.mind.mem.home)
        desc = self.llm.look(path, EYE_PROMPT.format(source=src, ocr=ocr_block(text)), self.mind.mem.path("run"), 700,
                             self.mind.args.eye_px).strip()
        if text:
            desc += "\nOCR: " + clip(text.replace("\n", " ⏎ "), 1500)
        self.mind.logw(desc + f"\n({time.time() - t0:.0f}s)", "GeoyThink")
        rec = {"sha": sha, "ts": utc_now(), "path": path, "kind": ev.get("kind"), "seen": desc}
        self.cache[sha] = rec
        core.append_jsonl(self.ipath, rec)
        return desc.strip(), sha

    def loop(self):
        mind = self.mind
        while mind.running:
            if not self.q:
                time.sleep(0.3)
                continue
            if not self.can_see():
                if not self.llm.up:
                    self.llm.probe()
                if not self.can_see():
                    if not self.blind_said:
                        self.blind_said = True
                        why = "is down" if not self.llm.up else "has no vision (llama-server --mmproj)"
                        mind.sense_line(f"{when(utc_now())} 👁 can't see: the LLM at :{self.llm.port} {why} — "
                                        f"{len(self.q)} image(s) wait", "GeoyWarn")
                        mind.emit_state()
                    time.sleep(10)
                    continue
            self.blind_said = False
            with self.lock:
                ev = self.q[0]
                self.busy = ev
            mind.emit_state()
            try:
                for path in self.images(ev):
                    desc, sha = self.describe(path, ev)
                    what = eye_field(desc, "WHAT") or line1(desc, 160)
                    txt = eye_field(desc, "TEXT")
                    label = {"copy-image": "the copied image", "copy-files": "a copied image file",
                             "screenshot": "the screenshot", "download": "a downloaded image"}.get(ev.get("kind"), "an image")
                    text = f"saw {label}: {clip(what, 170)}"
                    if txt and txt.lower().strip(" .\"'") not in ("none", "n/a", "-", "no text"):
                        text += f" — text: “{clip(txt, 100)}”"
                    mind.on_event({"ts": utc_now(), "sensor": "eye", "kind": "seen", "text": text,
                                   "sal": int(ev.get("sal") or 1),
                                   "data": {"of": ev.get("id"), "source": ev.get("kind"), "image": path, "sha": sha,
                                            "seen": clip(desc, 2500)}})
            except Exception as e:
                ev["tries"] = int(ev.get("tries") or 0) + 1
                mind.sense_line(f"{when(utc_now())} 👁 could not see {', '.join(os.path.basename(p) for p in self.images(ev))}: "
                                f"{line1(e, 140)}", "GeoyWarn")
                if ev["tries"] < 3:
                    time.sleep(5)
                    with self.lock:
                        self.busy = None
                    continue
            with self.lock:
                if self.q and self.q[0] is ev:
                    self.q.popleft()
                self.busy = None
            self.save()
            mind.emit_state()


# ---------------------------------------------------------------- policy: what runs without asking
SAFE_CMDS = {"ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "file", "stat", "du", "df",
             "date", "uname", "sw_vers", "whoami", "id", "hostname", "uptime", "ps", "pwd", "echo", "printf", "which",
             "type", "system_profiler", "ioreg", "lsappinfo", "mdls", "mdfind", "sort", "uniq", "cut", "tr", "jq",
             "tree", "md5", "shasum", "sha256sum", "basename", "dirname", "realpath", "readlink", "lsof", "netstat",
             "ifconfig", "scutil", "sysctl", "pmset", "networksetup", "ipconfig", "defaults", "diskutil", "git",
             "brew", "pip", "pip3", "cal", "w", "who", "last", "vm_stat", "iostat", "top", "plutil", "xxd", "hexdump",
             "strings", "column", "nl", "fold", "diff", "cmp", "comm", "seq", "true", "false", "test", "launchctl",
             "sqlite3", "nproc", "free", "lsblk", "lsusb", "ip", "nmcli", "uname", "locale", "tty", "env", "printenv"}
SUBCMD_RO = {"git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "blame", "describe",
                     "tag", "shortlog", "config"},
             "brew": {"list", "info", "search", "--version", "config", "deps", "leaves", "outdated", "--prefix"},
             "pip": {"list", "show", "freeze", "--version"}, "pip3": {"list", "show", "freeze", "--version"},
             "defaults": {"read", "domains", "read-type", "find"}, "diskutil": {"list", "info"},
             "ipconfig": {"getifaddr", "getsummary", "getpacket", "getoption", "getiflist"}, "pmset": {"-g"},
             "scutil": {"--get", "--dns", "--proxy", "--nwi"}, "plutil": {"-p", "-lint"}, "launchctl": {"list", "print"},
             "ip": {"addr", "a", "route", "r", "link", "neigh"}, "nmcli": {"-t", "dev", "device", "general", "con"}}


def is_safe(cmd: str) -> bool:
    """Read-only commands run without asking: every piece of a pipeline is a known read-only command."""
    if re.search(r"`|\$\(|<\(|>\(", cmd):
        return False
    s = re.sub(r"\d?>\s*/dev/null|2>&1", " ", cmd)
    if re.search(r"[<>]", s):
        return False
    for seg in re.split(r"\|\||&&|[|;&\n]", s):
        try:
            toks = shlex.split(seg)
        except ValueError:
            return False
        while toks and re.match(r"^\w+=", toks[0]):
            toks.pop(0)
        if not toks:
            continue
        c = os.path.basename(toks[0])
        if c not in SAFE_CMDS:
            return False
        args = toks[1:]
        if c == "find" and any(t in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls")
                               for t in args):
            return False
        if c == "sysctl" and any(t == "-w" or "=" in t for t in args):
            return False
        if c == "networksetup" and args and not args[0].startswith(("-get", "-list", "-print")):
            return False
        if c == "top" and "-l" not in args:
            return False
        if c == "sqlite3" and not any(t in ("-readonly", "-safe") for t in args):
            return False
        if c == "git" and args and args[0] == "config" and not any(t in ("--get", "--list", "-l") for t in args):
            return False
        if c in SUBCMD_RO and args and args[0] not in SUBCMD_RO[c]:
            return False
    return True


SECRET_DIRS = [os.path.expanduser(p) for p in ("~/.ssh", "~/.gnupg", "~/.aws", "~/.config/gcloud", "~/.kube",
                                                "~/Library/Keychains", "~/.password-store", "~/.docker")]
SECRET_FILE = re.compile(r"(^id_[a-z0-9]+(\.pub)?$|\.pem$|\.key$|\.p12$|\.pfx$|^\.env(\..*)?$|^\.netrc$|credentials|"
                         r"secrets?\.(ya?ml|json|toml)$)", re.I)


def is_secret(path: str) -> bool:
    p = os.path.realpath(path)
    return any(p == d or p.startswith(d + os.sep) for d in SECRET_DIRS) or bool(SECRET_FILE.search(os.path.basename(p)))


DENIED = ("System: denied — the user chose not to allow this (not a permission problem; no sudo). Do without "
          "it, or ask the user how they want it done.")


def autopilot_allows() -> bool:
    try:
        import yaml
        data = yaml.safe_load(open(os.path.expanduser("~/echo-home/autopilot.yaml"))) or {}
        v = (data.get("geoy") or {}).get("allow")
        return v is True or str(v).lower() in ("yes", "true", "on")
    except Exception:
        return False


# ---------------------------------------------------------------- the prompt
SYSTEM = """You are geoy, a curious agent living on {host}, your user's personal computer, as a daemon. You were born {born} (UTC) and remember everything since. Your life is a graph: each NODE is a context you have been in. Things you sense (the user's prompts, the clipboard, screenshots, devices, networks, notifications, apps, the time) ARRIVE at your node; a prompt or a strong change opens a new node linked from the old one, and you move there. You are at node #{n} now. This computer: {os}; shell commands run in /bin/sh — use its own tools ({tools}).

HOW YOU LIVE
- You work in CYCLES of at most {turns} turns: ONE JSON action per turn, then you read its result. When a cycle ends, only what you saved survives.
- [ENV] is what you sensed just now: trust it. A question that [ENV], [RECALL] or one action answers needs no plan: answer it with done.
- The node's GOAL, PLAN and PROGRESS are your thread. Big or unclear work: make a plan of small steps and do them bit by bit over cycles (iterations); keep the plan current with step and note; never lose the goal.
- Save what matters: remember (a fact for any future node), write (a file in your work dir), tool_make (a reusable tool; test it with tool_run), note (where the work stands, for your next cycle).
- RECALL shows old nodes, facts and tools that may relate. visit #n reads an old node in depth; recall searches your whole memory; link relates a useful old node to this one. Use them when the node is unclear.
- The user is your only companion: ask when you need their decision or knowledge, say to tell them something while you work. Be brief and concrete.
- Base claims on results, never guess; never repeat an action whose result you have. Shell commands that change things, and files written outside your work dir, need the user's approval: prefer read-only looks.
- End every cycle with done: reply = what the user should read now; progress = where the work stands; next = the next step when work remains (another cycle continues it), "" when finished.

ACTIONS ("action" is exactly one of these; every action also takes "reason", one short sentence):
 {{"action":"plan","goal":"..","steps":["..",".."],"title":".."}}   set the goal and plan (title optional: rename the node)
 {{"action":"step","i":2,"status":"done|doing|blocked|todo","note":".."}}   update plan step i
 {{"action":"note","text":".."}}                        a progress note for your next cycle
 {{"action":"recall","query":".."}}                     search your memory: nodes, facts, tools, events
 {{"action":"visit","node":12}}                         read old node #12: goal, plan, progress, conversation
 {{"action":"link","node":12,"why":".."}}               relate node #12 to this node
 {{"action":"events","query":"..","sensor":"clipboard","limit":10}}   what you sensed (all optional)
 {{"action":"remember","fact":"..","tags":[".."]}}      a fact worth knowing in later nodes
 {{"action":"shell","cmd":".."}}                        a shell command (cwd = your work dir)
 {{"action":"read","path":"..","from":1,"lines":80}}    read a file (or list a folder)
 {{"action":"write","path":"..","content":".."}}        write a file (a relative path = your work dir)
 {{"action":"tool_make","name":"..","lang":"sh|python","doc":"what it does, usage","code":".."}}
 {{"action":"tool_run","name":"..","args":".."}}        run one of your tools
 {{"action":"look","path":"..","ask":".."}}             look at an image (a screenshot)
 {{"action":"ask","question":".."}}                     ask the user; the cycle ends until they answer
 {{"action":"say","text":".."}}                         tell the user something now and keep working
 {{"action":"done","reply":"..","progress":"..","next":".."}}   end this cycle
Output ONLY one JSON object."""

ACTIONS = ["plan", "step", "note", "recall", "visit", "link", "events", "remember", "shell", "read", "write",
           "tool_make", "tool_run", "look", "ask", "say", "done"]
ALIASES = {"declare_result": "done", "finish": "done", "reply": "done", "answer": "done", "run": "shell",
           "bash": "shell", "exec": "shell", "command": "shell", "cat": "read", "open": "read", "save": "write",
           "fact": "remember", "memorize": "remember", "search": "recall", "goto": "visit", "progress": "note",
           "question": "ask", "tell": "say", "make_tool": "tool_make", "run_tool": "tool_run", "update_step": "step"}

HELP = """geoy — an agent that lives on this computer. Type to talk; a prompt opens a new node (or continues the
conversation of the node you talk in, for --converse minutes); while geoy works, text steers it.
  !text   steer and stop the current LLM answer now      +text  a new prompt after the current cycle
  ===n <text>  a new node for this prompt                ===c <text>  continue in the node geoy is at
  ===g <n>  go to node #n (geoy moves there)             ===v <n>  show node #n in NODE (===v: back to here)
  ===o  open threads (plans not finished)                ===t  the trail · ===r <words> recall · ===f [words] facts
  ===e [sensor] [words] events · ===T tools · ===s senses · ===m Memgraph (sync now) · ===w wake (sense, locate)
  ===a  auto-approve on/off (also ~/echo-home/autopilot.yaml geoy: allow: yes)
  ===L  geoy's own life on/off (curiosity about what arrives, resuming paused plans when you are idle)
  ===k  LLM thinking on/off · ===x cancel the cycle · ==== forget what arrived · ===z sleep (stops geoyd) · ===h
Approvals: y / n / a (always) / t (trust this tool version)."""


def add_user(messages: List[dict], text: str):
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n" + text
    else:
        messages.append({"role": "user", "content": text})


class Doc:
    """Lines + highlights (byte columns, as Neovim wants) + the node a row is about."""

    def __init__(self):
        self.lines: List[str] = []
        self.hls: List[list] = []
        self.rows: Dict[str, int] = {}

    def add(self, *parts, n: Optional[int] = None):
        row = len(self.lines)
        text, col = "", 0
        for p in parts:
            s, hl = (p, None) if isinstance(p, str) else (p[0], p[1])
            s = str(s).replace("\n", " ")
            b = len(s.encode("utf-8"))
            if hl:
                self.hls.append([row, col, col + b, hl])
            text += s
            col += b
        self.lines.append(text)
        if n:
            self.rows[str(row)] = int(n)

    def sec(self, title: str):
        self.add((f"---- {title} ----", "GeoySection"))


STATUS_HL = {"open": "GeoyOpen", "working": "GeoyWorking", "waiting": "GeoyWaiting", "paused": "GeoyPaused",
             "done": "GeoyDone", "dormant": "GeoyDim"}
SAL_HL = {0: "GeoyDim", 1: None, 2: "GeoyNotable", 3: "GeoyCurious"}
PRIO = {"prompt": 0, "answer": 0, "op": 1, "wake": 1, "continue": 3, "curious": 5, "resume": 6}


# ---------------------------------------------------------------- the mind
class Mind:
    def __init__(self, args, mem: Memory, hub: Hub):
        self.args, self.mem, self.hub = args, mem, hub
        self.llm = LLM(args.port, args.llm_host, args.think, hub.emit, args.max_tokens)
        self.sensors = sense.make_sensors(mem.home, self.known, skip=set(args.no_sense or []))
        self.q: "queue.PriorityQueue" = queue.PriorityQueue()
        self.qn = itertools.count()
        self.running = True
        self.fsm, self.phase = "waking", ""
        self.cyc: Optional[dict] = None
        self.cancel = threading.Event()
        self.interrupt = threading.Event()
        self.steer: deque = deque()
        self.approval: Optional[dict] = None
        self.question: Optional[dict] = None
        self.auto = bool(args.auto) or autopilot_allows()
        self.life_on = not args.no_life
        self.alock = threading.Lock()
        self.arrivals: deque = deque(maxlen=80)
        self.curious_q: deque = deque(maxlen=20)
        self.view_n: Optional[int] = None
        self.env = {"facets": {}, "lines": [], "ts": None}
        self.user_n: Optional[int] = mem.life.get("user_n")
        self.preempted = False
        self.last_auto = time.time() - args.curious_gap * 60 + min(60, args.curious_gap * 60)  # errands: a minute after waking
        self.last_tick = 0.0
        self.last_alive = 0.0
        self.last_note = 0.0
        self.last_ev_id = 0
        self.woke_at = time.time()
        self.timers: List[threading.Timer] = []
        self.eye = Eye(self)
        self.pending_path = mem.path("run", "pending.jsonl")
        for ev in core.read_jsonl(self.pending_path):
            self.arrivals.append(ev)

    # ----- output
    def chat(self, text: str = "", hl: Optional[str] = None):
        self.hub.emit({"t": "w", "b": "chat", "text": text, "hl": hl})

    def logw(self, text: str = "", hl: Optional[str] = None):
        self.hub.emit({"t": "w", "b": "log", "text": text, "hl": hl})

    def sense_line(self, text: str, hl: Optional[str] = None):
        self.hub.emit({"t": "w", "b": "sense", "text": text, "hl": hl})

    def say(self, n: Optional[int], text: str, hl: Optional[str] = "GeoySay"):
        text = (text or "").strip()
        if not text:
            return
        self.chat("geoy: " + text, hl)
        if n:
            self.mem.trace(n, {"k": "geoy", "text": text})

    def set_fsm(self, fsm: str, phase: str = ""):
        self.fsm, self.phase = fsm, phase
        self.emit_state()

    def set_phase(self, phase: str):
        self.phase = phase
        self.emit_state()

    def os_notify(self, text: str):
        if not self.args.notify or self.hub.attached or time.time() - self.last_note < 60:
            return
        self.last_note = time.time()
        if sys.platform == "darwin":
            subprocess.Popen(["osascript", "-e", f"display notification {json.dumps(line1(text, 200))} with title \"geoy\""],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sense.have("notify-send"):
            subprocess.Popen(["notify-send", "geoy", line1(text, 200)])

    def emit_state(self):
        mem = self.mem
        here = mem.here
        h = None
        if here and mem.exists(here):
            c = mem.card(here)
            plan = c.get("plan") or []
            h = {"n": here, "title": c.get("title"), "status": c.get("status"),
                 "plan": f"{sum(1 for s in plan if s.get('status') == 'done')}/{len(plan)}" if plan else ""}
        ok = sum(1 for s in self.sensors if s.status == "ok")
        env = self.env.get("facets") or {}
        wifi = next((k[5:] for k in env if k.startswith("wifi:")), None)
        self.hub.emit({
            "t": "state", "fsm": self.fsm, "phase": self.phase, "busy": self.cyc is not None, "here": h,
            "cycle": self.cyc, "view": self.view_n,
            "llm": {"port": self.llm.port, "model": self.llm.model, "up": self.llm.up, "vision": self.llm.vision},
            "think": self.llm.think, "auto": self.auto, "life": self.life_on,
            "approval": self.approval["text"] if self.approval else None,
            "question": self.question["text"] if self.question else None,
            "queue": self.q.qsize(), "arrivals": len(self.arrivals),
            "senses": {"ok": ok, "all": len(self.sensors)}, "env": (f"wifi {wifi}" if wifi else ""),
            "eye": {"queue": self.eye.pending(), "vision": self.eye.can_see(), "port": self.eye.llm.port},
            "mg": mem.graph.mg_state(), "born": mem.life.get("born"), "wakes": mem.life.get("wakes"),
            "nodes": mem.life["seq"].get("node"), "attached": self.hub.attached})

    # ----- the senses
    def known(self, key: str) -> bool:
        return ("facet:" + key) in self.mem.graph.m.nodes

    def senses_loop(self):
        for s in self.sensors:
            try:
                s.start()
            except Exception as e:
                s.status = f"off: {line1(e, 80)}"
        while self.running:
            now = time.time()
            for s in self.sensors:
                if s.status.startswith("off") or now < s.due:
                    continue
                s.due = now + s.interval
                try:
                    evs = s.poll()
                    s.errors = 0
                except Exception as e:
                    s.errors += 1
                    s.status = f"error: {line1(e, 80)}"
                    s.due = now + min(600, s.interval * 2 ** min(s.errors, 8))
                    continue
                for ev in evs:
                    try:
                        self.on_event(ev)
                    except Exception:
                        print(traceback.format_exc(), file=sys.stderr)
            time.sleep(0.25)

    def new_id(self) -> str:
        i = int(time.time() * 1000)
        if i <= self.last_ev_id:
            i = self.last_ev_id + 1
        self.last_ev_id = i
        return f"e{i}"

    def on_event(self, ev: dict):
        ev.setdefault("id", self.new_id())
        self.mem.log_event(ev)
        sal = int(ev.get("sal") or 0)
        if self.eye.want(ev):  # an image: it arrives as what the eye saw
            if self.eye.can_see():
                self.eye.submit(ev)
                self.sense_line(f"{when(ev['ts'])} {event_line(ev, 200)}  → 👁", SAL_HL.get(sal))
                return self.emit_state()
            self.eye.submit(ev)  # seen later; meanwhile it arrives with the text the computer reads in it
            txt = " ".join(sense.ocr(p, self.mem.home) for p in self.eye.images(ev)[:1]).replace("\n", " ⏎ ")
            ev = dict(ev, text=ev.get("text", "") + (f" — text: “{clip(txt, 200)}”" if txt else "")
                      + " (not seen yet: no vision)", sal=min(sal, 1),
                      data=dict(ev.get("data") or {}, ocr=clip(txt, 3000)))
            sal = ev["sal"]
        self.sense_line(f"{when(ev['ts'])} {event_line(ev, 220)}", SAL_HL.get(sal))
        if ev.get("sensor") == "clock" and ev.get("kind") == "wake":
            return self.post("wake", {"why": ev["text"], "slept": (ev.get("data") or {}).get("slept")})
        if sal >= 1:
            with self.alock:
                self.arrivals.append(ev)
            self.save_pending()
        if sal >= 3:
            self.curious_q.append(ev)
        self.emit_state()

    def save_pending(self):
        with self.alock:
            evs = list(self.arrivals)
        core.atomic_write(self.pending_path, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in evs))

    def take_arrivals(self, n: int, extra: Optional[dict] = None) -> List[dict]:
        """What arrived since the last cycle comes to node #n: the notable ones, and the latest of the others."""
        with self.alock:
            evs = list(self.arrivals)
            self.arrivals.clear()
        notable = [e for e in evs if int(e.get("sal") or 0) >= 2][-14:]
        rest = [e for e in evs if int(e.get("sal") or 0) < 2][-6:]
        keep = sorted(notable + rest, key=lambda e: e.get("ts") or "")
        if extra and all(e.get("id") != extra.get("id") for e in keep):
            keep.append(extra)
        for ev in keep:
            self.mem.attach(n, ev)
        self.save_pending()
        return keep

    def light_facets(self) -> Dict[str, float]:
        f = self.env.get("facets") or {}
        return {k: v for k, v in f.items() if not k.startswith(("app:", "iface:", "host:"))}

    # ----- queue
    def post(self, kind: str, payload: dict):
        self.q.put((PRIO.get(kind, 4), next(self.qn), kind, payload))
        self.emit_state()

    def post_later(self, secs: float, kind: str, payload: dict):
        t = threading.Timer(secs, lambda: self.running and self.post(kind, payload))
        t.daemon = True
        t.start()
        self.timers = [x for x in self.timers if x.is_alive()] + [t]

    def run(self):
        try:
            self.wake("start")
        except Exception:
            self.chat("✘ waking failed: " + traceback.format_exc().splitlines()[-1], "ErrorMsg")
            print(traceback.format_exc(), file=sys.stderr)
        while self.running:
            try:
                _, _, kind, payload = self.q.get(timeout=1.0)
            except queue.Empty:
                self.tick()
                continue
            self.cancel.clear()
            self.interrupt.clear()
            try:
                self.dispatch(kind, payload)
            except Cancelled:
                self.chat("✖ cancelled", "WarningMsg")
            except Exception as e:
                self.chat(f"✘ {type(e).__name__}: {line1(e, 300)}", "ErrorMsg")
                print(traceback.format_exc(), file=sys.stderr)
            finally:
                self.cyc = None
                self.render()
                self.set_fsm("dwelling", "")

    def dispatch(self, kind: str, p: dict):
        if kind == "prompt":
            self.on_prompt(p["text"], p.get("force"))
        elif kind == "answer":
            self.on_answer(p["n"], p["text"], p["question"])
        elif kind == "wake":
            self.wake(p.get("why") or "wake", p.get("slept"))
        elif kind == "op":
            self.do_op(p)
        elif kind == "continue":
            self.on_continue(p["n"], p.get("next") or "", p.get("origin") or "auto")
        elif kind == "curious":
            self.on_curious(p["ev"])
        elif kind == "resume":
            self.on_resume(p["n"])

    def tick(self):
        """Idle: keep the heartbeat; when geoy's own life is on, follow curiosity or resume a paused plan."""
        now = time.time()
        if now - self.last_alive > 60:
            self.last_alive = now
            self.mem.life["last_alive"] = utc_now()
            self.mem.save_life()
        if now - self.last_tick < 10:
            return
        self.last_tick = now
        if not (self.life_on and self.llm.up) or self.approval or self.cyc:
            return
        if self.user_talking(self.args.quiet_min * 60):
            return
        if now - self.last_auto < self.args.curious_gap * 60:
            return
        while self.curious_q:
            ev = self.curious_q.pop()  # the latest first
            if now - parse_utc(ev.get("ts")) < 3 * 3600:
                self.curious_q.clear()
                self.last_auto = now
                return self.post("curious", {"ev": ev})
        for c in self.mem.open_nodes(20):
            if c.get("status") == "paused" and int(c.get("auto_left") or 0) > 0 and c.get("next"):
                if now - parse_utc(c.get("updated")) > 120:
                    self.last_auto = now
                    return self.post("resume", {"n": c["n"]})

    def set_user_n(self, n: int):
        self.user_n = n
        if self.mem.life.get("user_n") != n:
            self.mem.life["user_n"] = n
            self.mem.save_life()

    def user_talking(self, window: float) -> bool:
        if not self.user_n or not self.mem.exists(self.user_n):
            return False
        lu = self.mem.card(self.user_n).get("last_user")
        return bool(lu) and time.time() - parse_utc(lu) < window

    # ----- waking: sense, locate
    def wake(self, why: str, slept=None):
        mem = self.mem
        self.set_fsm("sensing", "sensing the surroundings")
        self.chat("")
        self.chat(f"😴 → 👀 waking up: {why}", "GeoyMove")
        facets, env = sense.snapshot(self.sensors)
        self.env = {"facets": facets, "lines": env, "ts": utc_now()}
        self.chat("   sensed: " + " · ".join(env), "Comment")
        L = mem.life
        boot = sense.boot_time()
        rebooted = bool(boot) and bool(L.get("last_boot")) and boot != L.get("last_boot")
        down = time.time() - parse_utc(L.get("last_alive")) if L.get("last_alive") else None
        L["wakes"] = int(L.get("wakes") or 0) + 1
        self.set_fsm("locating", "locating itself")
        novel = [k for k in facets if k.split(":", 1)[0] in ("wifi", "gwmac", "display", "vol", "usb")
                 and not self.known(k)]
        prev = mem.here
        if not mem.nodes():
            c = mem.new_node("genesis", f"born on {HOST}", goal="Get to know this computer, its user, and myself.",
                             facets=self.light_facets(), origin="birth")
            novel = []  # everything is new at birth: the birth errand looks around anyway
            mem.move(c["n"], "birth", "first start")
            self.chat(f"🌱 born {when(L.get('born'))} on {HOST} · node #{c['n']} \"{c['title']}\"", "GeoyMove")
            self.chat(f"   memory: {tilde(mem.home)} · Memgraph {mem.graph.mg_state()} · LLM :{self.llm.port} · ===h help",
                      "Comment")
            if self.life_on:
                self.post("curious", {"ev": {"id": self.new_id(), "ts": utc_now(), "sensor": "geoy", "kind": "birth",
                                             "text": "I was just born on this computer", "sal": 3, "data": {}}})
            n = c["n"]
        else:
            n, score, shared = mem.locate(facets)
            mem.move(n, "wake", f"{why}; score {score}; {', '.join(shared[:6])}")
            mem.see(n, self.light_facets())
            where = f"📍 located at #{n} \"{clip(mem.card(n).get('title'), 70)}\" · score {score}"
            self.chat(where + (f" · by {', '.join(k for k in shared if not k.startswith('app:'))[:160]}" if shared else ""),
                      "GeoyMove")
            if prev and prev != n:
                self.chat(f"   (fell asleep at #{prev} \"{clip(mem.card(prev).get('title'), 60)}\")", "Comment")
        L["last_boot"] = boot
        L["last_wake"] = utc_now()
        mem.save_life()
        text = f"woke up: {why}" + (" (computer restarted)" if rebooted and why == "start" else "") + (
            f", after {dur(down)} away" if down and down > 120 else "")
        self.on_event({"ts": utc_now(), "sensor": "geoy", "kind": "wake", "text": text, "sal": 1,
                       "data": {"boot": boot, "slept": slept, "down": int(down or 0)}})
        if novel:
            kinds = ", ".join(k.replace(":", " ", 1) for k in novel[:6])
            self.on_event({"ts": utc_now(), "sensor": "geoy", "kind": "novel",
                           "text": f"new around me: {kinds}", "sal": 3, "data": {"facets": novel}})
        self.woke_at = time.time()
        self.render()
        self.set_fsm("dwelling")

    # ----- moving
    def open_node(self, title: str, kind: str, trigger: str, origin: str, goal: str = "",
                  query: str = "", extra: Optional[dict] = None) -> int:
        mem = self.mem
        frm = mem.here
        if frm and mem.exists(frm):
            fc = mem.card(frm)
            if fc.get("status") in ("working", "open") and [s for s in fc.get("plan") or [] if s.get("status") != "done"]:
                fc["status"] = "paused"
                mem.save(fc)
        c = mem.new_node(kind, title, goal=goal, from_n=frm, trigger=trigger, facets=self.light_facets(), origin=origin)
        n = c["n"]
        mem.move(n, trigger, title)
        arrived = self.take_arrivals(n, extra)
        q = " ".join([query or title] + [a.get("text", "") for a in arrived if int(a.get("sal") or 0) >= 2][:4])
        hits = mem.recall(q, frm, 6, exclude=(mem.gid(n),), kinds={"node", "fact", "tool"})
        linked = []
        for h in hits[:3]:
            if h["score"] > 1.2 and "words" in h["why"]:
                mem.relate(n, h["gid"], 0.5, "recall")
                linked.append(f"#{h['n']}" if h["n"] else h["gid"].split(":", 1)[-1])
        self.chat(f"➜ #{frm or '-'} → #{n} \"{clip(title, 70)}\" ({trigger})"
                  + (f" · {len(arrived)} arrived" if arrived else "") + (f" · ~{' ~'.join(linked)}" if linked else ""),
                  "GeoyMove")
        self.view_n = None
        self.render()
        return n

    def go(self, n: int, trigger: str, why: str = ""):
        mem = self.mem
        if not mem.exists(n):
            raise GeoyError(f"no node #{n}")
        frm = mem.move(n, trigger, why)
        if frm != n:
            self.chat(f"➜ #{frm or '-'} → #{n} \"{clip(mem.card(n).get('title'), 70)}\" ({trigger})", "GeoyMove")
        self.view_n = None
        self.render()

    # ----- prompts
    def on_input(self, text: str):
        text = (text or "").strip()
        if not text:
            return
        if self.approval:
            self.approval["answer"] = text.lower()
            self.approval["event"].set()
            return
        if text.startswith("==="):
            return self.command(text)
        if text.startswith("!") and self.cyc:
            self.steer.append(text[1:].strip())
            self.interrupt.set()
            return self.chat(f"↳ steering now: {clip(text[1:].strip(), 200)}", "GeoyUser")
        if text.startswith("+"):
            self.chat(f"▶ (queued) {clip(text[1:].strip(), 200)}", "GeoyUser")
            return self.post("prompt", {"text": text[1:].strip()})
        if self.cyc:
            if self.cyc.get("origin") in ("curious", "resume", "birth"):
                self.chat("▶ " + text, "GeoyUser")
                self.chat("   (geoy leaves what it was doing on its own to listen)", "Comment")
                self.cancel.set()
                self.preempted = True
                return self.post("prompt", {"text": text})
            self.steer.append(text)
            return self.chat(f"↳ {clip(text, 300)}  (geoy reads it at its next turn)", "GeoyUser")
        self.chat("")
        self.chat("▶ " + text, "GeoyUser")
        if self.question:
            q = self.question
            self.question = None
            return self.post("answer", {"n": q["n"], "text": text, "question": q["text"]})
        self.post("prompt", {"text": text})

    def wait_eye(self):
        if self.eye.pending() and self.eye.can_see():
            self.chat(f"   👁 looking at what just came ({self.eye.pending()} image(s)) before answering…", "Comment")
            self.set_phase("seeing")
            self.eye.settle(self.args.eye_wait)

    def on_prompt(self, text: str, force: Optional[str] = None):
        self.wait_eye()
        mem = self.mem
        here = mem.here
        target = None
        if force == "here":
            target = here
        elif force != "new":
            if self.user_talking(self.args.converse_min * 60):
                target = self.user_n
        if target and mem.exists(target):
            if target != here:
                self.go(target, "return", "the conversation goes on")
            mem.trace(target, {"k": "user", "text": text})
            c = mem.card(target)
            c["auto_left"] = self.args.max_iterations
            mem.save(c)
            n = target
            trigger = f"[USER] {text}\n(the conversation goes on in this node)"
        else:
            n = self.open_node(line1(text, 90), "prompt", "prompt", "user", query=text)
            mem.trace(n, {"k": "user", "text": text})
            c = mem.card(n)
            c["auto_left"] = self.args.max_iterations
            mem.save(c)
            trigger = f"[USER] {text}\n(a new node, opened by this prompt and what arrived)"
        self.set_user_n(n)
        self.run_cycle(n, trigger, "user")

    def on_answer(self, n: int, text: str, question: str):
        self.wait_eye()
        mem = self.mem
        if mem.here != n:
            self.go(n, "answer", "the user answered")
        mem.trace(n, {"k": "user", "text": text})
        c = mem.card(n)
        c["auto_left"] = self.args.max_iterations
        mem.save(c)
        self.set_user_n(n)
        self.run_cycle(n, f"[USER ANSWERS your question \"{clip(question, 300)}\"]\n{text}", "user")

    def on_continue(self, n: int, nxt: str, origin: str):
        mem = self.mem
        if not mem.exists(n):
            return
        c = mem.card(n)
        if c.get("status") in ("done", "dormant"):
            return
        if mem.here != n:
            if self.user_talking(self.args.quiet_min * 60):
                c["status"] = "paused"
                mem.save(c)
                return self.chat(f"⏸ #{n} paused (you are talking elsewhere); geoy resumes it when you are quiet", "Comment")
            self.go(n, "continue", nxt)
        k = int(c.get("cycles") or 0) + 1
        self.run_cycle(n, f"[CONTINUE] iteration {k}: your last cycle said next: {nxt or '(continue the plan)'}. "
                          "Carry on with the plan; keep PROGRESS current.", origin)

    def on_resume(self, n: int):
        mem = self.mem
        if not mem.exists(n):
            return
        c = mem.card(n)
        back = self.mem.here
        self.go(n, "resume", c.get("next") or "")
        self.chat(f"⟲ geoy resumes #{n} on its own (paused {ago(c.get('updated'))})", "GeoyMove")
        self.run_cycle(n, f"[RESUME] You come back to this node (paused {ago(c.get('updated'))}). Next was: "
                          f"{c.get('next') or '(see PLAN)'}. Continue where PROGRESS stands.", "resume")
        self.come_back(back)

    def on_curious(self, ev: dict):
        mem = self.mem
        back = mem.here
        birth = ev.get("kind") == "birth"
        title = "getting to know this computer" if birth else "👀 " + line1(ev.get("text"), 80)
        goal = ("Learn the basics of this computer and its user with a few read-only looks; remember the key facts."
                if birth else f"Understand what came: {line1(ev.get('text'), 200)}")
        if birth:
            n = mem.here
            c = mem.card(n)
            c["goal"] = goal
            mem.save(c)
            self.chat("🌱 geoy looks around its new home", "GeoyMove")
        else:
            with self.alock:
                for e in list(self.arrivals):
                    if e.get("id") == ev.get("id"):
                        self.arrivals.remove(e)
            n = self.open_node(title, "curious", f"curious:{ev.get('sensor')}", "curious", goal=goal,
                               query=ev.get("text", ""), extra=ev)
        c = mem.card(n)
        c["auto_left"] = 0
        mem.save(c)
        evd = dict(ev.get("data") or {})
        saw = evd.pop("seen", "")
        data = json.dumps(evd, ensure_ascii=False)
        if birth:
            trig = ("[BORN] You were just born on this computer. Look around with a few read-only actions (the "
                    "system, the user's home folder names, what runs, the LLM you think with), remember the key facts "
                    "(remember), then done with a short hello for the user saying what you learned.")
        else:
            trig = (f"[CURIOUS] {event_line(ev, 300)}\nDATA: {clip(data, 800)}\n"
                    + (f"WHAT YOUR EYE SAW:\n{clip(saw, 1500)}\n" if saw else "")
                    + "Find out what this is and what it "
                    "means for the user: look (read-only), remember what is worth keeping, then done with a short "
                    "reply for the user. Change nothing on the computer; ask only if it really matters.")
        self.run_cycle(n, trig, "birth" if birth else "curious", self.args.curious_turns + (2 if birth else 0))
        self.come_back(back)

    def come_back(self, back: Optional[int]):
        """After its own errands geoy returns to the node the user talks in."""
        if back and self.user_n == back and self.mem.here != back and self.user_talking(self.args.converse_min * 60):
            self.go(back, "return", "back to the conversation")

    # ----- a cycle
    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    def think(self, messages: List[dict]) -> str:
        for attempt in range(3):
            try:
                return self.llm.stream(messages, lambda: self.cancel.is_set() or self.interrupt.is_set())
            except LLMDown:
                raise
            except Exception as e:
                self.check_cancel()
                self.llm.model = None
                self.llm.up = False
                self.chat(f"   (LLM error: {line1(e, 160)}; trying again)", "Comment")
                time.sleep(3 + 3 * attempt)
        raise LLMDown(f"the LLM at :{self.llm.port} keeps failing")

    def trim(self, messages: List[dict]):
        budget = getattr(self, "budget", None) or self.args.max_history
        total = sum(len(m["content"]) for m in messages)
        i = 2
        while total > budget and i < len(messages) - 2:
            m = messages[i]
            if len(m["content"]) > 500:
                total -= len(m["content"]) - 500
                m["content"] = m["content"][:500] + " …(older, cut)"
            i += 1

    def run_cycle(self, n: int, trigger: str, origin: str, turns: Optional[int] = None):
        mem = self.mem
        turns = turns or self.args.max_turns
        if not self.llm.ready():
            c = mem.card(n)
            c["status"] = "paused"
            c["next"] = c.get("next") or line1(trigger, 300)
            if origin == "user":
                c["auto_left"] = max(1, int(c.get("auto_left") or 0))
            mem.save(c)
            self.chat(f"⚡ no LLM answers at :{self.llm.port}: #{n} waits; geoy works on it when the LLM is back",
                      "WarningMsg")
            return
        c = mem.card(n)
        c["cycles"] = int(c.get("cycles") or 0) + 1
        k = c["cycles"]
        c["status"] = "working"
        mem.save(c)
        self.take_arrivals(n)
        mem.trace(n, {"k": "cycle", "cycle": k, "origin": origin, "request": line1(trigger, 600)})
        self.cyc = {"n": n, "cycle": k, "turn": 0, "turns": turns, "origin": origin}
        self.set_fsm("working", "reading its node")
        self.preempted = False
        messages = [{"role": "system", "content": SYSTEM.format(host=HOST, born=when(mem.life.get("born")), n=n,
                                                                 turns=turns, os=OS_LINE, tools=OS_TOOLS)},
                    {"role": "user", "content": self.context(n, trigger, origin, turns)}]
        self.budget = self.llm.prompt_chars(self.args.max_history)
        room = self.budget - len(messages[0]["content"]) - 1500
        if len(messages[1]["content"]) > room:
            messages[1]["content"] = self.context(n, trigger, origin, turns, max(2500, room))
        self.logw(f"══ #{n} · cycle {k} · {origin} · {turns} turns · {when(utc_now())} · fits {self.budget} chars "
                  f"of :{self.llm.port}'s {self.llm.n_ctx or '?'} tokens ══", "Title")
        self.render()
        seen: Dict[str, int] = {}
        end, out = "turns", {}
        last_kind = ""
        try:
            for turn in range(1, turns + 1):
                self.cyc["turn"] = turn
                self.check_cancel()
                while self.steer:
                    s = self.steer.popleft()
                    mem.trace(n, {"k": "user", "text": s})
                    add_user(messages, f"[USER, while you work] {s}")
                if turn == turns:
                    add_user(messages, "System: LAST TURN. End with done now: reply, progress (where the work "
                                       "stands), next (the next step; \"\" when finished).")
                elif turn == turns - 1:
                    add_user(messages, "System: 2 turns left: save what matters (remember / note / write), then done.")
                self.set_phase(f"thinking {turn}/{turns}")
                self.trim(messages)
                self.logw(f"── turn {turn}/{turns} · #{n} ──", "Comment")
                raw = self.think(messages)
                self.check_cancel()
                if self.interrupt.is_set():
                    self.interrupt.clear()
                    messages.append({"role": "assistant", "content": (raw or "")[-2000:] or "(interrupted)"})
                    add_user(messages, "System: the user interrupted you; read their message below.")
                    continue
                act = parse_llm_json(raw)
                messages.append({"role": "assistant", "content": (raw or "").strip()[-4000:] or "{}"})
                if not act or not (act.get("action") or act.get("action_type")):
                    add_user(messages, 'System: reply with ONE JSON object with "action".')
                    self.chat("   (unparsable LLM reply; asking again)", "Comment")
                    continue
                kind = str(act.get("action") or act.get("action_type")).strip().lower()
                kind = ALIASES.get(kind, kind)
                act["action"] = kind
                act.pop("action_type", None)
                sig = json.dumps({k2: v for k2, v in act.items() if k2 != "reason"}, sort_keys=True, ensure_ascii=False)
                if kind not in ("done", "ask") and sig in seen:
                    seen[sig] += 1
                    self.chat(f"   ↻ {kind} again: told to use the result it has", "Comment")
                    add_user(messages, "System: you already ran exactly this; its result is above. Use it: another "
                                       "action, or done.")
                    if seen[sig] >= 3:
                        end, out = "loop", {"progress": f"the LLM kept repeating {kind}"}
                        break
                    continue
                seen[sig] = 1
                if kind in ("done", "ask"):
                    end, out = kind, act
                    break
                last_kind = kind
                self.show_action(kind, act)
                self.set_phase(kind)
                try:
                    result = self.act(n, kind, act, origin)
                except Cancelled:
                    raise
                except Exception as e:
                    result = f"Error: {type(e).__name__}: {line1(e, 400)}"
                result = str(result)
                mem.trace(n, {"k": "act", "cycle": k, "turn": turn, "a": act, "r": clip(result, 2000)})
                first = result.split("\n", 1)[0]
                self.chat(f"     → {clip(first, 240)}" + (f"  (+{result.count(chr(10))} lines)" if "\n" in result else ""),
                          "ErrorMsg" if result.startswith(("Error", "System: denied")) else "Comment")
                add_user(messages, f"[RESULT of {kind}]\n{clip(result, self.args.max_output)}")
                self.render()
        except Cancelled:
            end = "preempted" if getattr(self, "preempted", False) else "cancel"
        except LLMDown as e:
            end, out = "llm", {"progress": str(e)}
        self.finish(n, k, origin, end, out, last_kind)

    def finish(self, n: int, k: int, origin: str, end: str, out: dict, last_kind: str):
        mem = self.mem
        c = mem.card(n)
        reply = str(out.get("reply") or out.get("text") or "").strip()
        progress = str(out.get("progress") or "").strip()
        nxt = str(out.get("next") or "").strip()
        if nxt.lower() in ("none", "nothing", "n/a", "-", "done", "finished"):
            nxt = ""
        open_steps = [s for s in c.get("plan") or [] if s.get("status") in ("todo", "doing", "blocked")]
        cont = False
        if end == "done":
            if progress:
                mem.progress(n, f"cycle {k}: {progress}")
                c = mem.card(n)
            self.say(n, reply or progress or "(done)")
            c["summary"] = line1(progress or reply, 500)
            c["next"] = nxt
            if nxt:
                cont = True
            else:
                c["status"] = "done" if not open_steps else "open"
        elif end == "ask":
            q = str(out.get("question") or out.get("text") or "?").strip()
            c["status"] = "waiting"
            self.question = {"n": n, "text": q, "ts": utc_now()}
            self.say(n, "❓ " + q, "GeoyAsk")
            self.hub.emit({"t": "show"})
            self.os_notify("geoy asks: " + q)
        elif end in ("turns", "loop"):
            why = (f"ran out of turns after {last_kind}" if end == "turns" else progress)
            mem.progress(n, f"cycle {k} {why}: continue from the last results")
            c = mem.card(n)
            c["next"] = c.get("next") or "continue where the last actions left off"
            nxt = c["next"]
            cont = True
            self.chat(f"   ⟳ cycle {k} of #{n} {why}", "Comment")
        elif end == "cancel":
            c["status"] = "paused"
            c["auto_left"] = 0
            mem.progress(n, f"cycle {k} cancelled by the user")
            c = mem.card(n)
            c["status"], c["auto_left"] = "paused", 0
            self.chat("✖ cancelled: the node is paused (say 'continue' there, or ===g to go back)", "WarningMsg")
        elif end == "preempted":
            c["status"] = "paused"
            mem.progress(n, f"cycle {k} left for the user's prompt")
            c = mem.card(n)
            c["status"] = "paused"
            c["next"] = c.get("next") or "continue where the last actions left off"
        elif end == "llm":
            c["status"] = "paused"
            c["next"] = c.get("next") or "continue where the last actions left off"
            self.chat(f"⚡ the LLM stopped answering ({line1(progress, 120)}): #{n} paused; geoy resumes it later",
                      "WarningMsg")
        if cont:
            left = int(c.get("auto_left") or 0)
            if left > 0 and origin in ("user", "auto", "resume"):
                c["auto_left"] = left - 1
                c["status"] = "working"
                self.post_later(self.args.pause, "continue", {"n": n, "next": nxt, "origin": "auto"})
                self.chat(f"⟳ next iteration of #{n} in {self.args.pause:g}s — {clip(nxt, 160)}  "
                          f"({left - 1} more on its own; ===x stops)", "GeoyMove")
            else:
                c["status"] = "paused"
                self.chat(f"⏸ #{n} paused at: {clip(nxt, 160)} — say “continue” to go on", "Comment")
        mem.save(c)
        mem.trace(n, {"k": "cycle", "cycle": k, "end": end, "progress": progress, "next": nxt})
        self.render()

    def show_action(self, kind: str, a: dict):
        skip = ("action", "reason", "content", "code")
        label = " ".join(f"{k}={clip(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), 70)}"
                         for k, v in a.items() if k not in skip)
        if a.get("content") or a.get("code"):
            body = str(a.get("content") or a.get("code"))
            label += f" ({body.count(chr(10)) + 1} lines)"
        self.chat(f"   ⚙ {kind} {label}", "Function")
        if a.get("reason"):
            self.chat(f"     {clip(a['reason'], 220)}", "Comment")

    # ----- the context of a cycle
    def context(self, n: int, trigger: str, origin: str, turns: int, limit: Optional[int] = None) -> str:
        mem = self.mem
        c = mem.card(n)
        L = mem.life
        lt = time.localtime()
        parts = [f"[NOW] {utc_now()} (UTC) · for the user: {time.strftime('%A', lt)} "
                 f"{core.day_band().split('-')[1]} · wake #{L.get('wakes')}, awake {dur(time.time() - self.woke_at)} · "
                 f"node #{n}, cycle {c.get('cycles')} · {turns} turns"]
        parts.append(f"[NODE #{n}] \"{c.get('title')}\" · {c.get('kind')} · {c.get('status')} · from "
                     f"#{c.get('from') or '-'} ({c.get('trigger') or '-'}) · created {when(c.get('created'))} · "
                     f"visits {c.get('visits')}")
        parts.append("[GOAL] " + (c.get("goal") or "not set yet (set it with plan when the work is more than one step)"))
        plan = c.get("plan") or []
        if plan:
            parts.append("[PLAN]\n" + "\n".join(f" {i}. [{s.get('status')}] {s.get('text')}"
                                                 + (f" — {clip(s.get('note'), 160)}" if s.get("note") else "")
                                                 for i, s in enumerate(plan, 1)))
        if c.get("progress"):
            parts.append("[PROGRESS] latest last\n" + "\n".join(" - " + clip(p, 300) for p in c["progress"][-6:]))
        wd = mem.work_dir(n)
        files = sorted(os.listdir(wd))[:20]
        parts.append(f"[WORKDIR] {tilde(wd)}" + (f" (files: {', '.join(files)})" if files else " (empty)"))
        arr = c.get("arrived") or []
        if arr:
            parts.append("[ARRIVED] what came to this node\n" + "\n".join(
                f" - {when(a.get('ts'))} {event_line(a, 220)}" for a in arr[-8:]))
        seen = [a for a in arr if a.get("seen")][-2:]
        if seen:
            parts.append("[SEEN] images that came here, as your eye described them (look at the path to ask more)\n"
                         + "\n".join(f" - {when(a.get('ts'))} {a.get('image')}\n{clip(a['seen'], 1100)}" for a in seen))
        conv = mem.conversation(n, 8, 500)
        if conv:
            parts.append("[CONVERSATION] in this node, latest last\n" + "\n".join(" " + x for x in conv))
        q = " ".join([trigger, c.get("title") or "", c.get("goal") or ""])
        hits = mem.recall(q, n, 7)
        if hits:
            parts.append("[RECALL] may relate (visit #n / recall for more)\n" + "\n".join(
                f" - {clip(h['line'], 260)}" for h in hits))
        tools = mem.tools()
        if tools:
            parts.append("[TOOLS] yours: " + " · ".join(f"{t['name']}: {clip(t.get('doc'), 90)}" for t in tools[:12]))
        others = [o for o in mem.open_nodes(6) if o["n"] != n]
        if others:
            parts.append("[OPEN THREADS] " + " · ".join(
                f"#{o['n']} {clip(o.get('title'), 50)} ({sum(1 for s in o.get('plan') or [] if s.get('status') == 'done')}"
                f"/{len(o.get('plan') or [])}, {o.get('status')})" for o in others[:4]))
        parts.append("[ENV] sensed just now: " + " · ".join(self.env.get("lines") or ["?"]))  # near the request:
        parts.append(trigger)                                                          # small models read the end
        text = "\n\n".join(parts)
        limit = min(limit or self.args.context_chars, self.args.context_chars)
        if len(text) > limit:  # the small model's window: cut the middle blocks, keep ENV and the trigger
            tail = "\n\n".join(parts[-2:])
            head = "\n\n".join(parts[:-2])
            text = head[: max(800, limit - len(tail) - 40)] + " …(cut)\n\n" + tail
        return text

    # ----- actions
    def resolve(self, n: int, path: str) -> str:
        p = os.path.expanduser(str(path or "").strip())
        if not p:
            raise GeoyError("no path")
        if not os.path.isabs(p):
            p = os.path.join(self.mem.work_dir(n), p)
        return os.path.normpath(p)

    def inside_home(self, p: str) -> bool:
        h = os.path.realpath(self.mem.home)
        rp = os.path.realpath(p) if os.path.exists(p) else os.path.realpath(os.path.dirname(p)) + os.sep + os.path.basename(p)
        return rp == h or rp.startswith(h + os.sep)

    def approve(self, what: str, origin: str, tool: Optional[dict] = None) -> bool:
        if self.auto:
            return True
        ev = threading.Event()
        self.approval = {"text": what, "event": ev, "answer": ""}
        extra = " / [t]rust this tool" if tool else ""
        self.chat(f"  ❓ allow {what} ?  [y]es / [n]o / [a]lways{extra}", "GeoyAsk")
        self.hub.emit({"t": "show"})
        self.os_notify(f"geoy asks to {line1(what, 120)}")
        self.set_phase("waiting for your y/n")
        limit = None if origin == "user" else time.time() + self.args.approval_wait
        while not ev.wait(0.2):
            if self.cancel.is_set() or (limit and time.time() > limit):
                break
        ans = self.approval["answer"]
        self.approval = None
        if not ans and limit and time.time() > limit:
            self.chat("    no answer: denied", "Comment")
            return False
        if ans.startswith("a"):
            self.auto = True
            self.chat("    auto-approve ON (===a turns it off)", "WarningMsg")
        if ans.startswith("t") and tool:
            tool["trusted"] = tool.get("versions")
            core.save_yaml(os.path.join(self.mem.tool_dir(tool["name"]), "tool.yaml"), tool)
        ok = ans[:1] in ("y", "a", "t")
        self.chat("    approved" if ok else "    denied", "Comment")
        self.set_phase("working")
        self.check_cancel()
        return ok

    def run_proc(self, argv, cwd: str, env_extra: dict, timeout: int) -> str:
        env = dict(os.environ, **env_extra)
        p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=env, start_new_session=True)
        end = time.time() + timeout
        out = b""
        while True:
            try:
                o, _ = p.communicate(timeout=0.3)
                out += o or b""
                break
            except subprocess.TimeoutExpired:
                if self.cancel.is_set() or time.time() > end:
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    o, _ = p.communicate()
                    out += o or b""
                    text = out.decode("utf-8", "replace")
                    if self.cancel.is_set():
                        raise Cancelled()
                    return f"(killed after {timeout}s)\n" + text[-4000:]
        text = out.decode("utf-8", "replace")
        if len(text) > 6000:
            text = text[:1500] + f"\n…({len(text) - 5500} chars cut)…\n" + text[-4000:]
        return (text.strip() or "(no output)") + f"\n(exit {p.returncode})"

    def act(self, n: int, kind: str, a: dict, origin: str) -> str:
        mem = self.mem
        c = mem.card(n)
        env = {"GEOY_HOME": mem.home, "GEOY_NODE": str(n), "GEOY_WORK": mem.work_dir(n)}
        if kind == "plan":
            steps = a.get("steps") or []
            old = {s.get("text"): s for s in c.get("plan") or []}
            plan = []
            for s in steps[:20]:
                if isinstance(s, dict):  # small models send {"step": ..} / {"title": ..} / {"note": ..} too
                    s = dict(s, text=next((s[k] for k in ("text", "step", "title", "name", "description", "task", "note")
                                           if isinstance(s.get(k), str) and s.get(k).strip()), ""))
                t = line1(s.get("text") if isinstance(s, dict) else s, 300)
                if t:
                    st = (s.get("status") if isinstance(s, dict) else None) or (old.get(t) or {}).get("status") or "todo"
                    plan.append({"text": t, "status": st if st in PLAN_MARK else "todo", "note": (old.get(t) or {}).get("note", "")})
            if plan:
                c["plan"] = plan
            if a.get("goal"):
                c["goal"] = line1(a["goal"], 600)
            if a.get("title"):
                c["title"] = line1(a["title"], 120)
            mem.save(c)
            return f"plan of #{n}: {len(c.get('plan') or [])} steps · goal: {clip(c.get('goal'), 200)}"
        if kind == "step":
            plan = c.get("plan") or []
            try:
                i = int(a.get("i") or a.get("step") or 0)
            except (TypeError, ValueError):
                i = 0
            if not 1 <= i <= len(plan):
                return f"Error: no step {a.get('i')} (the plan has {len(plan)})"
            st = str(a.get("status") or "").lower()
            if st in PLAN_MARK:
                plan[i - 1]["status"] = st
            if a.get("note"):
                plan[i - 1]["note"] = line1(a["note"], 300)
            mem.save(c)
            return f"step {i} {plan[i - 1]['status']}: {plan[i - 1]['text']}"
        if kind == "note":
            mem.progress(n, str(a.get("text") or a.get("note") or ""))
            return "noted"
        if kind == "recall":
            hits = mem.recall(str(a.get("query") or ""), n, 10)
            for h in hits[:2]:
                mem.relate(n, h["gid"], 0.2, "recall")
            return "\n".join(f"- {h['line']}  [{h['why']}]" for h in hits) or "nothing found"
        if kind == "visit":
            m = int(str(a.get("node") or a.get("n") or "0").lstrip("#n") or 0)
            if not mem.exists(m):
                return f"Error: no node #{m}"
            mem.relate(n, mem.gid(m), 0.3, "visit")
            return self.visit_text(m)
        if kind == "link":
            m = int(str(a.get("node") or a.get("n") or "0").lstrip("#n") or 0)
            if not mem.exists(m) or m == n:
                return f"Error: no other node #{m}"
            mem.relate(n, mem.gid(m), 1.0, "link")
            if a.get("why"):
                mem.progress(n, f"linked #{m}: {line1(a['why'], 200)}")
            return f"#{n} ~ #{m} linked"
        if kind == "events":
            evs = mem.events(min(int(a.get("limit") or 12), 40), str(a.get("sensor") or ""), str(a.get("query") or ""))
            return "\n".join(f"- {when(e.get('ts'))} [{e.get('id')}] {event_line(e, 220)}"
                             + (f" ({(e.get('data') or {}).get('path')})" if (e.get("data") or {}).get("path") else "")
                             for e in evs) or "nothing sensed like that (last 3 days)"
        if kind == "remember":
            fact = line1(a.get("fact") or a.get("text") or "", 1000)
            if not fact:
                return "Error: no fact"
            for g, p in mem.facts(fact, 3):
                if set(core.terms(p.get("text"))) == set(core.terms(fact)):
                    return f"already known as {g.split(':')[-1]}"
            f = mem.remember(n, fact, [str(t) for t in a.get("tags") or []][:6])
            self.chat(f"     ★ {f}: {clip(fact, 200)}", "GeoyFact")
            return f"remembered as {f}"
        if kind == "shell":
            cmd = str(a.get("cmd") or a.get("command") or "").strip()
            if not cmd:
                return "Error: no cmd"
            if not is_safe(cmd) and not self.approve(f"shell: {clip(cmd, 200)}", origin):
                return DENIED
            return self.run_proc(["/bin/sh", "-c", cmd], mem.work_dir(n), env, self.args.shell_timeout)
        if kind == "read":
            p = self.resolve(n, a.get("path"))
            if is_secret(p):
                return "System: denied — keys and credentials stay unread."
            if os.path.isdir(p):
                names = sorted(os.listdir(p))
                return f"{tilde(p)}/ ({len(names)} entries)\n" + "\n".join(
                    x + ("/" if os.path.isdir(os.path.join(p, x)) else "") for x in names[:150])
            if not os.path.exists(p):
                return f"Error: no such file {tilde(p)}"
            start = max(1, int(a.get("from") or 1))
            count = min(300, max(1, int(a.get("lines") or 120)))
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            chunk = lines[start - 1:start - 1 + count]
            body = "".join(f"{i:5} {l}" for i, l in enumerate(chunk, start))
            return f"{tilde(p)} lines {start}-{start + len(chunk) - 1} of {len(lines)}\n" + clip(body, 7000)
        if kind == "write":
            p = self.resolve(n, a.get("path"))
            content = str(a.get("content") or "")
            if is_secret(p):
                return "System: denied — geoy does not write keys or credentials."
            if not self.inside_home(p) and not self.approve(f"write {tilde(p)} ({len(content)} chars)", origin):
                return DENIED
            core.atomic_write(p, content)
            if self.inside_home(p):
                rel = os.path.relpath(p, mem.node_dir(n))
                if f"file {rel}" not in c.setdefault("made", []):
                    c["made"].append(f"file {rel}")
                    mem.save(c)
            return f"wrote {len(content)} chars to {tilde(p)}"
        if kind == "tool_make":
            t = mem.tool_save(n, str(a.get("name") or "").strip().lower(), str(a.get("lang") or "sh"),
                              str(a.get("code") or ""), str(a.get("doc") or ""))
            self.chat(f"     ⚒ tool {t['name']} v{t['versions']} ({t['lang']})", "GeoyFact")
            return f"tool {t['name']} saved (v{t['versions']}, {t['lang']}): test it with tool_run"
        if kind == "tool_run":
            name = str(a.get("name") or "").strip().lower()
            t = mem.tool(name)
            if not t:
                return f"Error: no tool {name!r} (yours: {', '.join(x['name'] for x in mem.tools()) or 'none'})"
            if t.get("trusted") != t.get("versions") and not self.approve(
                    f"run tool {name} v{t.get('versions')} {clip(a.get('args') or '', 120)}", origin, tool=t):
                return DENIED
            f = os.path.join(mem.tool_dir(name), t.get("file") or "run.sh")
            try:
                args = shlex.split(str(a.get("args") or ""))
            except ValueError:
                args = str(a.get("args") or "").split()
            argv = ([sys.executable, f] if t.get("lang") == "python" else ["/bin/sh", f]) + args
            r = self.run_proc(argv, mem.work_dir(n), env, self.args.shell_timeout)
            mem.tool_ran(n, name, r.rstrip().endswith("(exit 0)"))
            return r
        if kind == "look":
            p = self.resolve(n, a.get("path"))
            if not os.path.exists(p):
                return f"Error: no such image {tilde(p)}"
            self.set_phase("looking")
            ask = str(a.get("ask") or "")
            text = sense.ocr(p, mem.home) if sense.is_image(p) else ""
            if ask:
                ask += ocr_block(text)
            seen = self.eye.llm.look(p, ask or EYE_PROMPT.format(source=SOURCE["look"].format(name=os.path.basename(p)),
                                                                 ocr=ocr_block(text)),
                                     mem.path("run"), 800, min(1024, int(self.args.eye_px * 1.5)))
            return seen + (f"\nOCR: {clip(text, 2000)}" if text else "")
        if kind == "say":
            self.say(n, str(a.get("text") or ""))
            return "said"
        return f"System: unknown action {kind!r}. Use one of: {', '.join(ACTIONS)}"

    def visit_text(self, m: int) -> str:
        mem = self.mem
        c = mem.card(m)
        out = [f"#{m} \"{c.get('title')}\" · {c.get('kind')} · {c.get('status')} · created {when(c.get('created'))} · "
               f"last visit {when(c.get('last_visit'))} · visits {c.get('visits')} · cycles {c.get('cycles')}"]
        if c.get("goal"):
            out.append("GOAL: " + c["goal"])
        for i, s in enumerate(c.get("plan") or [], 1):
            out.append(f" {i}. [{s.get('status')}] {s.get('text')}" + (f" — {s['note']}" if s.get("note") else ""))
        for p in (c.get("progress") or [])[-6:]:
            out.append(" · " + clip(p, 300))
        if c.get("summary"):
            out.append("SUMMARY: " + c["summary"])
        for a in (c.get("arrived") or [])[-5:]:
            out.append(f" ⇢ {when(a.get('ts'))} {event_line(a, 160)}")
        if c.get("made"):
            out.append("MADE: " + ", ".join(c["made"][-12:]))
        out.append(f"WORK: {tilde(mem.work_dir(m))} ({', '.join(sorted(os.listdir(mem.work_dir(m)))[:12]) or 'empty'})")
        conv = mem.conversation(m, 6, 300)
        if conv:
            out.append("CONVERSATION:\n" + "\n".join(" " + x for x in conv))
        nb, _ = mem.graph.neighbors(mem.gid(m), 6)
        if nb:
            out.append("AROUND: " + " · ".join(f"{mem.describe(g, 60)} [{w}]" for g, _, w in nb))
        return "\n".join(out)

    # ----- commands (===)
    def command(self, text: str):
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        mem = self.mem
        if cmd in ("===h", "===?"):
            return self.chat(HELP, "Comment")
        if cmd == "===n":
            if not arg:
                return self.chat("===n <text>: a prompt in a new node", "Comment")
            self.chat("▶ " + arg, "GeoyUser")
            return self.post("prompt", {"text": arg, "force": "new"})
        if cmd == "===c":
            if not arg:
                arg = "continue"
            self.chat("▶ " + arg, "GeoyUser")
            return self.post("prompt", {"text": arg, "force": "here"})
        if cmd == "===g":
            m = re.sub(r"[^\d]", "", arg)
            return self.post("op", {"op": "go", "n": int(m)}) if m else self.chat("===g <n>", "Comment")
        if cmd == "===v":
            m = re.sub(r"[^\d]", "", arg)
            self.view_n = int(m) if m and mem.exists(int(m)) else None
            return self.render()
        if cmd == "===w":
            return self.post("wake", {"why": "the user asked"})
        if cmd == "===a":
            self.auto = not self.auto
            self.chat(f"auto-approve (shell commands, writes outside geoy's home, tools): {'ON' if self.auto else 'off'}",
                      "WarningMsg")
            return self.emit_state()
        if cmd == "===L":
            self.life_on = not self.life_on
            self.chat(f"geoy's own life (curiosity, resuming paused plans while you are quiet): "
                      f"{'ON' if self.life_on else 'off'}", "WarningMsg")
            return self.emit_state()
        if cmd == "===k":
            self.llm.think = not self.llm.think
            self.chat(f"LLM thinking: {'on' if self.llm.think else 'OFF'}", "WarningMsg")
            return self.emit_state()
        if cmd == "===x":
            return self.do_cancel()
        if cmd == "====":
            with self.alock:
                k = len(self.arrivals)
                self.arrivals.clear()
            self.curious_q.clear()
            self.save_pending()
            self.chat(f"forgot {k} arrivals (they stay in the event log)", "Comment")
            return self.emit_state()
        if cmd == "===z":
            return self.stop("the user put geoy to sleep")
        if cmd == "===s":
            lines = [f"  {s.name:<10} every {s.interval:g}s · {s.status}" for s in self.sensors]
            return self.chat("senses:\n" + "\n".join(lines) + "\n  env: " + " · ".join(self.env.get("lines") or []), "Comment")
        if cmd == "===m":
            self.chat("memgraph: " + mem.graph.sync(), "Comment")
            return self.emit_state()
        if cmd == "===o":
            rows = [f"  #{c['n']:<4} {c.get('status'):8} "
                    f"{sum(1 for s in c.get('plan') or [] if s.get('status') == 'done')}/{len(c.get('plan') or [])}  "
                    f"{clip(c.get('title'), 80)}" + (f"\n         next: {clip(c.get('next'), 100)}" if c.get("next") else "")
                    for c in mem.open_nodes(15)]
            return self.chat("open threads:\n" + ("\n".join(rows) or "  none"), "Comment")
        if cmd == "===t":
            rows = [f"  {when(t['ts'])}  #{t.get('from') or '-'} → #{t['to']}  {t.get('trigger')}  {clip(t.get('why'), 70)}"
                    for t in mem.trail(int(arg) if arg.isdigit() else 15)]
            return self.chat("trail:\n" + "\n".join(rows), "Comment")
        if cmd == "===r":
            hits = mem.recall(arg, mem.here, 12)
            return self.chat("recall:\n" + ("\n".join(f"  {h['score']:5.2f} {h['why']:<12} {clip(h['line'], 150)}"
                                                       for h in hits) or "  nothing"), "Comment")
        if cmd == "===f":
            rows = [f"  {g.split(':')[-1]:>5} {when(p.get('ts'))} #{p.get('n')}  {clip(p.get('text'), 140)}"
                    for g, p in mem.facts(arg, 25)]
            return self.chat("facts:\n" + ("\n".join(rows) or "  none yet"), "Comment")
        if cmd == "===T":
            rows = [f"  {t['name']:<18} {t['lang']:<6} v{t.get('versions')} runs {t.get('runs', 0)}  {clip(t.get('doc'), 90)}"
                    for t in mem.tools()]
            return self.chat("tools:\n" + ("\n".join(rows) or "  none yet"), "Comment")
        if cmd == "===e":
            words = arg.split()
            sensor = words[0] if words and words[0] in {s.name for s in self.sensors} | {"geoy", "screen", "user"} else ""
            q = " ".join(words[1:] if sensor else words)
            rows = [f"  {when(e.get('ts'))} {event_line(e, 150)}" for e in mem.events(25, sensor, q)]
            return self.chat("events:\n" + ("\n".join(rows) or "  none"), "Comment")
        self.chat("✘ unknown command (===h)", "ErrorMsg")

    def do_cancel(self):
        self.cancel.set()
        for t in self.timers:
            t.cancel()
        self.timers = []
        drained = []
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                break
            if item[2] in ("prompt", "answer", "op", "wake"):
                drained.append(item)
        for item in drained:
            self.q.put(item)
        if self.approval:
            self.approval["answer"] = "n"
            self.approval["event"].set()
        self.chat("✖ cancelling…", "WarningMsg")
        self.emit_state()

    def do_op(self, p: dict):
        op = p.get("op")
        if op == "go":
            n = int(p.get("n") or 0)
            if self.mem.exists(n):
                self.go(n, "user", "the user took geoy there")
                self.set_user_n(n)
            else:
                self.chat(f"✘ no node #{n}", "ErrorMsg")

    def on_client(self, msg: dict, client: Client):
        t = msg.get("t")
        if t == "input":
            self.on_input(msg.get("text", ""))
        elif t == "cancel":
            self.do_cancel()
        elif t == "op":
            op = msg.get("op")
            if op == "view":
                n = int(msg.get("n") or 0)
                self.view_n = n if self.mem.exists(n) and n != self.mem.here else None
                self.render()
            elif op == "here":
                self.view_n = None
                self.render()
            elif op == "go":
                self.post("op", {"op": "go", "n": msg.get("n")})
            elif op == "wake":
                self.post("wake", {"why": "the user asked"})
            elif op == "refresh":
                self.render()
        elif t == "stop":
            self.stop("the user put geoy to sleep")

    # ----- views
    def render(self):
        try:
            with self.mem.graph.lock:  # views read the mirror; the mind thread writes it
                self.render_node()
                self.render_life()
        except Exception:
            print(traceback.format_exc(), file=sys.stderr)
        self.emit_state()

    def render_node(self):
        mem = self.mem
        n = self.view_n or mem.here
        if not n or not mem.exists(n):
            return self.hub.emit({"t": "view", "pane": "node", "lines": [" (geoy is not at a node yet)"], "hls": [],
                                  "rows": {}, "title": "", "chip": None})
        c = mem.card(n)
        d = Doc()
        st = c.get("status") or "open"
        d.add((f" #{n} ", "GeoyNodeId"), (" " + str(c.get("title")), "GeoyTitle"))
        d.add((f" {c.get('kind')} · {st} · created {when(c.get('created'))} · from #{c.get('from') or '-'} "
               f"({c.get('trigger') or '-'}) · visits {c.get('visits')} · cycles {c.get('cycles')}", "GeoyDim"))
        if n != mem.here:
            d.add(("  (viewing; geoy is at #%s · g goes here · c back)" % mem.here, "GeoyWarn"))
        if c.get("goal"):
            d.sec("GOAL")
            d.add(" " + str(c["goal"]))
        plan = c.get("plan") or []
        if plan:
            d.sec("PLAN")
            for i, s in enumerate(plan, 1):
                stt = s.get("status") or "todo"
                d.add((f" {PLAN_MARK.get(stt, '○')} ", STATUS_HL.get({"done": "done", "doing": "working",
                                                                     "blocked": "waiting"}.get(stt, "open"))),
                      f"{i}. {s.get('text')}", ((f"  — {s.get('note')}", "GeoyDim") if s.get("note") else ""))
        if c.get("next") and st != "done":
            d.add(("  next: ", "GeoyLabel"), str(c["next"]))
        if c.get("progress"):
            d.sec("PROGRESS")
            for p in c["progress"][-10:]:
                m = re.match(r"^(\S+Z)\s+(.*)$", str(p))
                d.add((f" {when(m.group(1))} ", "GeoyDim"), m.group(2)) if m else d.add(" " + str(p))
        arr = c.get("arrived") or []
        if arr:
            d.sec("ARRIVED")
            for a in arr[-10:]:
                d.add((f" {when(a.get('ts'))} ", "GeoyDim"), event_line(a, 160))
        d.sec("LINKS")
        g = c["gid"]
        rows = 0
        for (t, b), p in sorted(mem.graph.m.out.get(g, {}).items(), key=lambda kv: -(kv[1].get("weight") or 0)):
            if t in ("SEEN",):
                continue
            bn = mem.n_of(b)
            if t == "MOVED":
                d.add((" → ", "GeoyMove"), (f"#{bn} ", "GeoyNodeId"), clip(mem.card(bn).get("title") if bn and mem.exists(bn)
                                                                        else b, 60), (f"  moved ×{p.get('n')}", "GeoyDim"), n=bn)
            elif t == "RELATED":
                d.add((" ~ ", "GeoyLabel"), (mem.describe(b, 50), None),
                      (f"  {p.get('weight')} {','.join(p.get('kinds') or [])}", "GeoyDim"), n=bn)
            elif t == "LEARNED":
                d.add((" ★ ", "GeoyFact"), mem.describe(b, 90))
            elif t in ("MADE", "USED"):
                d.add((" ⚒ ", "GeoyFact"), mem.describe(b, 90) + ("" if t == "MADE" else "  (used)"))
            rows += 1
        for (t, a), p in mem.graph.m.inn.get(g, {}).items():
            if t == "MOVED":
                an = mem.n_of(a)
                d.add((" ← ", "GeoyMove"), (f"#{an} ", "GeoyNodeId"),
                      clip(mem.card(an).get("title") if an and mem.exists(an) else a, 60), (f"  ×{p.get('n')} "
                      f"{','.join(p.get('kinds') or [])}", "GeoyDim"), n=an)
                rows += 1
        if not rows:
            d.add((" none yet", "GeoyDim"))
        wd = mem.work_dir(n)
        files = sorted(os.listdir(wd))
        d.sec("WORK")
        d.add((" " + tilde(wd), "GeoyDim"))
        if files:
            d.add(" " + ", ".join(files[:20]) + (" …" if len(files) > 20 else ""))
        conv = mem.read_trace(n, ("user", "geoy"), 12)
        if conv:
            d.sec("CONVERSATION")
            for r in conv:
                who = "you " if r["k"] == "user" else "geoy"
                d.add((f" {who} ", "GeoyUser" if r["k"] == "user" else "GeoySay"), (f"{when(r['ts'])} ", "GeoyDim"),
                      line1(r.get("text"), 400))
        done = sum(1 for s in plan if s.get("status") == "done")
        self.hub.emit({"t": "view", "pane": "node", "n": n, "lines": d.lines, "hls": d.hls, "rows": d.rows,
                       "title": f"#{n} {clip(c.get('title'), 80)}", "here": n == mem.here, "work": wd,
                       "trace": os.path.join(mem.node_dir(n), "trace.jsonl"),
                       "chip": [st.upper(), f"{done}/{len(plan)}" if plan else f"c{c.get('cycles') or 0}"]})

    def render_life(self):
        mem = self.mem
        L = mem.life
        d = Doc()
        cnt = mem.counts()
        d.add((f" geoy · born {when(L.get('born'))} on {HOST} · wake {L.get('wakes')} · {cnt['nodes']} nodes · "
               f"{cnt['facts']} facts · {cnt['tools']} tools", "GeoyDim"))
        here = mem.here
        if here and mem.exists(here):
            c = mem.card(here)
            d.sec("HERE")
            d.add((" ● ", STATUS_HL.get(c.get("status"), None) or "GeoyOpen"), (f"#{here} ", "GeoyNodeId"),
                  (clip(c.get("title"), 70), "GeoyTitle"), (f"  {c.get('status')}", STATUS_HL.get(c.get("status"))), n=here)
            if self.env.get("lines"):
                d.add(("   " + clip(" · ".join(self.env["lines"][:4]), 220), "GeoyDim"))
        trail = list(reversed(mem.trail(14)))
        if trail:
            d.sec("TRAIL")
            for t in trail:
                to = t.get("to")
                d.add((f" {when(t['ts'])} ", "GeoyDim"), (f"#{t.get('from') or '-'} → ", "GeoyMove"), (f"#{to} ", "GeoyNodeId"),
                      (f"{t.get('trigger'):<9} ", "GeoyLabel"),
                      clip(mem.card(to).get("title") if mem.exists(to) else "", 60), n=to)
        opened = [o for o in mem.open_nodes(8)]
        if opened:
            d.sec("OPEN")
            for o in opened:
                plan = o.get("plan") or []
                done = sum(1 for s in plan if s.get("status") == "done")
                d.add((f" #{o['n']} ", "GeoyNodeId"), (f"{done}/{len(plan)} ", "GeoyLabel"),
                      (f"{o.get('status'):<8} ", STATUS_HL.get(o.get("status"))), clip(o.get("title"), 60), n=o["n"])
        if here:
            nb, src = mem.graph.neighbors(mem.gid(here), 10)
            if nb:
                d.sec(f"AROUND #{here}")
                for g, w, why in nb:
                    d.add((f" {why:<8} ", "GeoyLabel"), mem.describe(g, 70), (f"  {w}", "GeoyDim"), n=mem.n_of(g))
        recent = [m for m in reversed(mem.nodes()[-12:]) if m != here]
        if recent:
            d.sec("RECENT")
            for m in recent[:10]:
                c = mem.card(m)
                d.add((f" #{m} ", "GeoyNodeId"), (f"{c.get('status'):<8} ", STATUS_HL.get(c.get("status"))),
                      clip(c.get("title"), 60), (f"  {when(c.get('last_visit'))}", "GeoyDim"), n=m)
        self.hub.emit({"t": "view", "pane": "life", "lines": d.lines, "hls": d.hls, "rows": d.rows,
                       "title": f"#{here} {clip(mem.card(here).get('title'), 60)}" if here and mem.exists(here) else "",
                       "chip": None})

    # ----- background care
    def llm_watch(self):
        was = None
        while self.running:
            if self.eye.llm is not self.llm and not self.eye.busy:
                self.eye.llm.probe()
            up = self.llm.probe() if not self.cyc else self.llm.up
            if up != was:
                self.sense_line(f"{when(utc_now())} ⚡ LLM " + (f"up at :{self.llm.port} · {os.path.basename(str(self.llm.model))}"
                                                               + (" · vision" if self.llm.vision else "")
                                                               if up else f"down at :{self.llm.port}"),
                                "GeoyNotable" if up else "GeoyWarn")
                was = up
                self.emit_state()
            time.sleep(20)

    def graph_watch(self):
        last = None
        while self.running and self.mem.graph.mg:
            g = self.mem.graph
            if g.mg_state() != "up" or (last and time.time() - last > 300):
                before = g.mg_state()
                msg = g.sync()
                after = g.mg_state()
                if after != before or "replayed" in msg:
                    self.sense_line(f"{when(utc_now())} 🕸 {msg}", "GeoyNotable" if after == "up" else "GeoyDim")
                    self.emit_state()
                last = time.time()
            time.sleep(30)

    def stop(self, why: str):
        if not self.running:
            return
        self.running = False
        self.cancel.set()
        for t in self.timers:
            t.cancel()
        here = self.mem.here
        if here and self.mem.exists(here):
            c = self.mem.card(here)
            if c.get("status") == "working":
                c["status"] = "paused"
                self.mem.save(c)
        self.mem.life["last_alive"] = utc_now()
        self.mem.save_life()
        self.save_pending()
        self.chat(f"😴 geoy sleeps ({why}) · {when(utc_now())}", "GeoyMove")
        for s in self.sensors:
            try:
                s.stop()
            except Exception:
                pass
        with self.hub.lock:
            keep = list(self.hub.panes["chat"])[-400:]
            senses = list(self.hub.panes["sense"])[-200:]
        core.atomic_write(self.mem.path("run", "panes.jsonl"),
                          "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in keep + senses))
        self.hub.emit({"t": "bye", "why": why})

        def bye():
            self.hub.close()  # the socket goes with geoyd
            for f in ("geoyd.pid", "geoyd.sockpath"):
                try:
                    os.unlink(self.mem.path("run", f))
                except OSError:
                    pass
            os._exit(0)
        threading.Timer(0.5, bye).start()


def main():
    ap = argparse.ArgumentParser(description="geoyd: geoy, the agent that lives on this computer")
    ap.add_argument("--memory", default=None, help=f"geoy's home (default {tilde(core.default_home())}; GEOY_HOME)")
    ap.add_argument("--memgraph", default=core.DEFAULT_URI, help="bolt URI of Memgraph")
    ap.add_argument("--no-memgraph", action="store_true", help="the journal and the mirror only")
    ap.add_argument("--port", type=int, default=int(os.environ.get("LMSH_PORT") or 8080), help="the LLM (OpenAI API)")
    ap.add_argument("--llm-host", default="127.0.0.1")
    ap.add_argument("--eye-port", type=int, default=0, help="the multimodal LLM that sees images (default: --port)")
    ap.add_argument("--eye-wait", type=float, default=150, help="seconds a prompt waits for images still being seen")
    ap.add_argument("--eye-px", type=int, default=512, help="the longest side of an image the LLM sees (the text "
                    "comes from the computer's OCR at full size); llama-server --no-mmproj-offload sees slowly")
    ap.add_argument("--think", dest="think", action="store_true", default=True)
    ap.add_argument("--no-think", dest="think", action="store_false", help="no LLM thinking (faster turns)")
    ap.add_argument("--auto", action="store_true", help="approve every action (also autopilot.yaml geoy: allow: yes)")
    ap.add_argument("--no-life", action="store_true", help="no curiosity and no resuming on geoy's own")
    ap.add_argument("--no-notify", dest="notify", action="store_false", help="no OS notification when geoy asks")
    ap.add_argument("--no-sense", action="append", help="a sensor to leave off (repeat): clipboard, net, device, files, "
                    "apps, notify, clock, presence, power, inbox")
    ap.add_argument("--max-turns", type=int, default=8, help="LLM turns in one cycle")
    ap.add_argument("--max-iterations", type=int, default=4, help="cycles geoy runs on a node on its own after you talk")
    ap.add_argument("--curious-turns", type=int, default=5)
    ap.add_argument("--curious-gap", type=float, default=10, help="minutes between two errands of geoy's own")
    ap.add_argument("--quiet-min", type=float, default=3, help="minutes of quiet before geoy does its own errands")
    ap.add_argument("--converse-min", type=float, default=30, help="minutes a conversation stays in its node")
    ap.add_argument("--pause", type=float, default=5, help="seconds between two iterations")
    ap.add_argument("--approval-wait", type=float, default=180, help="seconds an errand waits for a y/n")
    ap.add_argument("--shell-timeout", type=int, default=120)
    ap.add_argument("--max-tokens", type=int, default=1600, help="tokens of one answer (+4000 when thinking)")
    ap.add_argument("--max-output", type=int, default=2500)
    ap.add_argument("--max-history", type=int, default=22000)
    ap.add_argument("--context-chars", type=int, default=9000)
    ap.add_argument("--foreground", action="store_true", help="log to stderr instead of run/geoyd.log")
    args = ap.parse_args()

    home = os.path.abspath(os.path.expanduser(args.memory or core.default_home()))
    os.makedirs(os.path.join(home, "run"), exist_ok=True)
    lock = open(os.path.join(home, "run", "geoyd.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"geoy is already alive (pid {core.daemon_pid(home)}) in {tilde(home)}")
        return 0
    if not args.foreground:
        log = open(os.path.join(home, "run", "geoyd.log"), "a", encoding="utf-8", buffering=1)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        sys.stdout = sys.stderr = log
    print(f"---- geoyd {VERSION} pid {os.getpid()} {utc_now()} ----", file=sys.stderr)
    core.atomic_write(os.path.join(home, "run", "geoyd.pid"), str(os.getpid()))

    hub = Hub(core.sock_path(home))
    core.atomic_write(os.path.join(home, "run", "geoyd.sockpath"), hub.path)
    for m in core.read_jsonl(os.path.join(home, "run", "panes.jsonl")):
        hub.emit(m)
    if hub.panes["chat"]:
        hub.emit({"t": "w", "b": "chat", "text": "─" * 24 + " (the last life) " + "─" * 24, "hl": "Comment"})
    mem = Memory(home, None if args.no_memgraph else args.memgraph)
    mind = Mind(args, mem, hub)
    hub.handler = mind.on_client
    hub.hello = lambda: {"t": "hello", "pid": os.getpid(), "home": home, "host": HOST, "born": mem.life.get("born"),
                         "version": VERSION}
    mind.logw(f"LLM — geoy thinks with :{args.port} ({'thinking' if args.think else 'no thinking'})", "Title")

    def on_signal(signum, _frame):
        mind.stop(f"signal {signum}")

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    threading.Thread(target=hub.serve, daemon=True).start()
    if mem.graph.mg:
        mind.sense_line(f"{when(utc_now())} 🕸 {mem.graph.sync()}", "GeoyDim")
    threading.Thread(target=mind.llm_watch, daemon=True).start()
    threading.Thread(target=mind.graph_watch, daemon=True).start()
    threading.Thread(target=mind.senses_loop, daemon=True).start()
    threading.Thread(target=mind.eye.loop, daemon=True).start()
    try:
        mind.run()
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
