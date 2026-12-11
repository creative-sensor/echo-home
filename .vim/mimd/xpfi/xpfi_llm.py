#!/usr/bin/env python
"""
xpfi's LLM (a copy of sgtr/tron_llm.py): an OpenAI-compatible server (llama-server, LM Studio) at host:port. Answers
are streamed so a turn can be cut at once (===x, a new context) and capped (a small model can run away), and the prompt
is fitted to the server's context (/props n_ctx per slot) so it stays within what consumer hardware holds.
"""
import json
import re
import threading
import time
from typing import Callable, List, Optional

import requests


class LLMDown(Exception):
    pass


class Cancelled(Exception):
    pass


def parse_json(raw: str) -> Optional[dict]:
    """The first JSON object in a reply (thinking blocks and ``` fences are skipped)."""
    if not raw:
        return None
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    raw = re.sub(r"<\|channel>thought.*?<channel\|>", "", raw, flags=re.S)
    for start in [m.start() for m in re.finditer(r"\{", raw)]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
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
    def __init__(self, host: str = "localhost", port: int = 8080, think: bool = True, max_tokens: int = 3000,
                 timeout: int = 900):
        self.host, self.port, self.think = host, int(port), think
        self.max_tokens, self.timeout = max_tokens, timeout
        self.base = f"http://{host}:{self.port}"
        self.model: Optional[str] = None
        self.n_ctx = 0
        self.up = False
        self.stats = {"calls": 0, "prompt_chars": 0, "answer_chars": 0, "secs": 0.0}

    # ----- the server
    def ready(self) -> bool:
        if self.up and self.model:
            return True
        try:
            r = requests.get(self.base + "/v1/models", timeout=5)
            r.raise_for_status()
            d = r.json()
            data = d.get("data") or d.get("models") or []
            self.model = (data[0].get("id") or data[0].get("name") or data[0].get("model")) if data else None
        except Exception:
            self.model = None
        self.up = bool(self.model)
        if self.up and not self.n_ctx:
            self.n_ctx = self._n_ctx()
        return self.up

    def _n_ctx(self) -> int:
        try:
            r = requests.get(self.base + "/props", timeout=3)
            n = int(((r.json() or {}).get("default_generation_settings") or {}).get("n_ctx") or 0)
            if n:
                return n
        except Exception:
            pass
        try:
            r = requests.get(self.base + "/slots", timeout=3)
            slots = r.json()
            if isinstance(slots, list) and slots:
                return int(slots[0].get("n_ctx") or 0)
        except Exception:
            pass
        return 0

    def label(self) -> str:
        m = (self.model or "?").replace(".gguf", "")
        return f"{m[:28]} :{self.port}" + (f" {self.n_ctx // 1024}k" if self.n_ctx else "")

    # ----- the budget
    def think_room(self) -> int:
        return min(4000, (self.n_ctx or 16384) // 4) if self.think else 0

    def cap(self) -> int:
        return self.max_tokens + self.think_room()

    def prompt_chars(self, limit: int) -> int:
        """Characters of prompt that fit one slot next to an answer (~2.8 chars a token)."""
        if not self.n_ctx:
            return limit
        return max(6000, min(limit, int((self.n_ctx - self.cap() - 300) * 2.8)))

    # ----- a call
    def post(self, body: dict, stop: Callable[[], bool]):
        """The request, its headers awaited in a helper thread: a server may hold them until it has read the whole
        prompt (llama.cpp does, to answer an error with its code), and a stop must not wait for that. Stopped: the
        request is left behind and its response closed when it comes."""
        box: dict = {}
        lk = threading.Lock()

        def go():
            try:
                r = requests.post(self.base + "/v1/chat/completions", json=body, stream=True, timeout=(5, self.timeout))
            except Exception as e:  # noqa: BLE001
                with lk:
                    box["e"] = e
                return
            with lk:
                box["r"] = r
                left = box.get("left")
            if left:
                r.close()

        th = threading.Thread(target=go, daemon=True, name="xpfi-llm-post")
        th.start()
        while True:
            th.join(0.2)
            if not th.is_alive():
                break
            if stop():
                with lk:
                    box["left"] = True
                    r = box.get("r")
                if r is not None:
                    r.close()
                raise Cancelled()
        e = box.get("e")
        if isinstance(e, requests.RequestException):
            self.up = False
            raise LLMDown(f"{self.host}:{self.port}: {e}")
        if e is not None:
            raise e
        return box["r"]

    def chat(self, messages: List[dict], stop: Callable[[], bool] = lambda: False,
             on_delta: Optional[Callable[[str, str], None]] = None, temperature: float = 0.2,
             think: Optional[bool] = None, max_tokens: Optional[int] = None) -> str:
        if not self.ready():
            raise LLMDown(f"no LLM answers at {self.host}:{self.port}")
        think = self.think if think is None else think
        body = {"model": self.model, "messages": messages, "temperature": temperature, "stream": True,
                "max_tokens": max_tokens or (self.max_tokens + (self.think_room() if think else 0)),
                "chat_template_kwargs": {"enable_thinking": bool(think)}}
        t0 = time.time()
        resp = self.post(body, stop)
        if resp.status_code >= 400:
            text = resp.text[:300]
            resp.close()
            if resp.status_code in (502, 503):
                self.up = False
                raise LLMDown(f"{self.host}:{self.port} answered {resp.status_code}: {text}")
            raise RuntimeError(f"LLM answered {resp.status_code}: {text}")
        done = threading.Event()
        cut = {"v": False}

        def watch():  # a long prompt read sends nothing for a while: close the stream from here to cancel
            while not done.wait(0.2):
                if stop():
                    cut["v"] = True
                    try:
                        resp.close()
                    except Exception:
                        pass
                    return

        threading.Thread(target=watch, daemon=True).start()
        content, reasoning = [], []
        try:
            for line in resp.iter_lines(decode_unicode=True):
                if cut["v"] or stop():
                    raise Cancelled()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    ch = (json.loads(data).get("choices") or [{}])[0]
                except ValueError:
                    continue
                d = ch.get("delta") or {}
                r = d.get("reasoning_content") or ""
                c = d.get("content") or ""
                if r:
                    reasoning.append(r)
                    if on_delta:
                        on_delta("think", r)
                if c:
                    content.append(c)
                    if on_delta:
                        on_delta("say", c)
        except Cancelled:
            raise
        except Exception as e:
            if cut["v"] or stop():
                raise Cancelled()
            raise RuntimeError(f"stream broke: {e}")
        finally:
            done.set()
            try:
                resp.close()
            except Exception:
                pass
        out = "".join(content).strip()
        if not out and reasoning:  # some templates put everything in reasoning: the JSON may be there
            out = "".join(reasoning).strip()
        self.stats["calls"] += 1
        self.stats["prompt_chars"] += sum(len(m.get("content") or "") for m in messages)
        self.stats["answer_chars"] += len(out)
        self.stats["secs"] += time.time() - t0
        return out
