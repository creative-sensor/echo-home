#!/usr/bin/env python
"""
xpfi's journeys: how a free general-purpose agent goes from its BASE to an objective and back.

A DISPATCH (a line the user types at base, or an event of the system: events/inbox/, an incident) opens a CONTEXT
c<n>. xpfi first PERCEIVES: it reads the dispatch and the environment (the machine, its pocket, equipment and
navigation) and sets the context's title to the objective it perceives, a short situation, and a FLAT PLAN of steps.

Then the journey: at the context level xpfi only sees the objective, the plan and what each visited step gave (an
event, a result, a retro comment), never the inner detail, so the context never carries more luggage as it goes. Each
pick is one JSON action: delve into an item, add / revise / drop one, ask the user, extend the budget once, or done.

To DELVE into item k opens (or reopens) the sub-context c<n>.<k> with a turn QUOTA xpfi chose: a session, a trial and
error, a data collection, a check. It works there freely, one JSON action a turn (shell, peek, write, fetch, notes,
lessons, the pocket, tools, documents, recall, trails, databases and containers as a special case) and can give up
early or late. Once per sub-context it may EXTEND the quota: a final attempt when a simple step turned out more
complex but worth it. Every action leaves EVIDENCE in c<n>/c<n>.<k>/files/ (the whole output; trace.jsonl the turns);
an output too big to attach (about half of the LLM's context) comes to the LLM as its path and a preview, and xpfi
peeks at it part by part. At the end of the sub-context a RETROSPECTIVE rates it +1 / 0 / -1 for the objective and
leaves a short directive; xpfi steps out, reviews the plan and picks the next item (any item: priority is its own).

Navigation: the sub-contexts are nodes in Memgraph (:XpfiSub, gid <space>:c<n>.<k>), linked to their context (PLANS),
to each other in walking order (NEXT), to the facts, lessons, tools and evidence they produced, and to the context
points of other journeys that guided them (NAVIGATED). When xpfi perceives or delves it recalls the points nearest
to the step (words + graph) with their rate and directive ([NAVIGATION]). Trails (base/navigation/trail) and points
to recall on a topic (base/navigation/context-to-recall) are kept by xpfi or written by the user.
"""
import fnmatch
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import traceback
from typing import Dict, List, Optional, Tuple

import xpfi_graph as dg
from xpfi_graph import clip, line1, sha8, utc_now, when
from xpfi_llm import Cancelled, LLMDown, parse_json
from xpfi_base import RES_CLASSIFY, URI_RE, BaseChat, Resources
from xpfi_lineage import Lineage
import xpfi_sched as sch

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

# ---------------------------------------------------------------- prompts
PERCEIVE = """You are xpfi, a free general-purpose agent on the user's machine. You are at your BASE and a job arrived: [DISPATCH] (the user's words, or an event of the system). Realize the situation from the dispatch and from [ENVIRONMENT], [POCKET] (the user's notes), [EQUIPMENT], [RESOURCES] (endpoints used before), [NAVIGATION] (what earlier journeys learned) and [BASE CHAT] (what the user said at base within the last hour: wishes, facts, constraints that bear on this job), then set the objective and plan the journey with a turn estimate per step.
Reply ONLY with JSON:
{"title":"the objective as you perceive it (at most 70 chars)","situation":"2-4 short lines: what is asked, what the environment shows, constraints, risks","plan":[{"step":"a step","turns":3},{"step":"another step","turns":2}]}
- plan: a FLAT list of 1-7 steps that together reach the objective, in the order you would do them; each step is doable in a few actions (look, collect data, try, check, decide, report). No sub-lists, no numbering.
- turns: the actions you expect the step to need, 2-@QMAX (a look or a check 2-3, collecting data 3-5, trial and error 5-@QMAX). The user approves their sum as the journey's budget before you start: estimate honestly, neither padded nor tight.
- A tiny job gets 1-2 steps. Collecting data, trials and checks are steps too.
- Follow what [NAVIGATION] says (✎ directives of earlier steps); a -1 point is a dead end someone already met."""

PERCEIVE_DERIVED = """
- [LINEAGE]: this job is born from earlier work (⤴ the parent context; ★ the step that gives birth to it, the emphasis). Build on what it established, never redo it: plan only what is new. Steps can read the parent and its own parents freely (any step or context, whole); when [LINEAGE] ends with "+N more lines", this digest is partial: if the job needs the parent's detail to be right, make the first step read it. Add to the JSON "inherit": 1-5 conditions this journey must keep from the parent (facts, numbers, paths, decisions, the user's constraints), one short line each (at most 160 chars). They stay pinned to every step; the parent's detail stays in the parent (a step can search it)."""

PLAN_REVISE = """You are xpfi. You proposed [PLAN] with a turn estimate for [OBJECTIVE], and instead of approving it the user answered [USER WORDS]. Change the plan the way the user wants, then reply ONLY with JSON:
{"title":"the objective (keep it unless the user changes it; at most 70 chars)","plan":[{"step":"a step","turns":3}]}
- plan: the steps still to do, with turns 2-@QMAX each (the ✔ done steps stay as they are: do not list them again).
- A FLAT list of 1-7 steps. The user approves the new sum as the budget."""

PICK = """You are xpfi on a journey: [OBJECTIVE], [PLAN]. This is the context level: you see the plan and what each visited step gave (✔ ◐ ✘ result, +1/0/-1 retro, ✎ directive), never the inner detail. Each turn send ONE JSON action:
 {"action":"delve","item":2,"quota":5,"mode":"collect|trial|session|check","why":".."}   work on plan item 2 in its own sub-context, with a turn quota you choose (2-@QMAX: a small step 2-4)
 {"action":"add","text":"a step the plan lacks","why":".."}
 {"action":"revise","item":3,"text":"the step, reworded"}
 {"action":"drop","item":3,"why":".."}                       a step that no longer makes sense
 {"action":"ask","question":".."}                            only what you cannot find out yourself
 {"action":"extend","turns":6,"why":".."}                    ONCE per request: ask the user for more turns than the approved budget, when the rest is worth it
 {"action":"done","text":"the answer for the user: what was found or done, with numbers and paths","next":"what is left, if anything"}
- Pick in the order that makes sense: a todo item, a new one, or a partial one again (it continues its sub-context). Follow the ✎ directives.
- [STEERS] are the user's words: they come first.
- done when the objective is reached, or when the rest is not worth it or not possible (say why); items may stay todo.
Output ONLY the JSON."""

SUB = """You are xpfi, a free general-purpose agent working ONE step of a journey in its own sub-context ([SUB]). Each turn send exactly ONE JSON action, then read its result. You have a turn quota ([turn t/q]): use it freely, stop early when the step is done or hopeless.
HOW YOU WORK
- Facts come from evidence: run, read, check. Every action's whole output is kept as a file of this sub-context; an output too big to attach comes as its path and a preview: peek at the part you need (lines, grep, tail), one part at a time, instead of dumping it all.
- [POCKET] holds the user's notes (tips, tricks, survival guide): read one when it may help. [EQUIPMENT] lists tools, documents and databases; [RESOURCES] the endpoints (sites, APIs, repositories, databases) used before: reuse what worked. [DIRECTIVES] are retro comments of earlier steps and journeys: follow them.
- Keep what matters: note a fact (kind fact|evidence), learn a lesson from a failure. A job you will repeat → make_tool once, then tool. Knowledge worth keeping → save_doc.
- Shell commands that only read run at once; the others ask the user. Never destroy data the user did not ask to.
- A command that asks a question (y/n, a name, a password) gets the user's typed answer: no need to avoid it.
- What needs privilege (sudo …), a long script, or a command whose quoting gets messy: write it with script: a file the USER runs in their own terminal; you get the log it writes. (A shell command like that becomes such a script by itself.)
- When the quota runs short and the rest is worth it: extend ONCE (a final attempt). When it does not work out, give_up: a dead end is a result too (say what you learned).
- End with result: outcome done|partial|dead_end|failed, text = what came out (numbers, paths), facts = what is worth keeping.
ACTIONS (each may take "why")
 {"action":"shell","cmd":"du -sh ~/Downloads","timeout":60}     a bash command (cwd: [ENVIRONMENT])
 {"action":"peek","path":"..","from":1,"lines":60}              part of a file; or "grep":"regex"; or "tail":40
 {"action":"write","path":"notes.md","text":"..","append":false} a file (a bare name: this sub-context's files/)
 {"action":"script","name":"fix_perms","text":"sudo chown -R me /srv/app\n..","why":".."}   a script the USER runs (privilege, long, messy quoting); you get its log
 {"action":"fetch","url":"https://..","save":"page.html"}        an HTTP GET (a new host asks the user)
 {"action":"note","text":"..","kind":"fact"}  ·  {"action":"learn","text":"a lesson: what failed and why"}
 {"action":"pocket","name":".."}                                 read a pocket note (no name: the list)
 {"action":"doc","name":".."}  ·  {"action":"save_doc","name":"snake_name","text":".."}   the equipment's documents
 {"action":"tool","name":"..","args":{"dir":".."}}
 {"action":"make_tool","name":"snake_name","description":"..","params":["dir"],"steps":["du -sh {dir}"]}
 {"action":"recall","query":".."}                                earlier journeys: context points, facts, tools
@PARENT {"action":"trail","name":"..","points":["c3.1","c5.2"],"why":".."}   keep a trail of context points worth walking again
 {"action":"remember","topic":"..","points":["c3.2"],"why":".."} a context point to recall on a topic
 {"action":"resource","name":"class/instance"}                   an endpoint used before ([RESOURCES]; no name: the list) · {"action":"save_resource","uri":"..","class":"..","instance":"..","what":"..","how":".."}   classify or fix one
@DB {"action":"ask","question":".."}
 {"action":"extend","turns":4,"why":".."}                        ONCE: more turns for this step (a final attempt)
 {"action":"give_up","why":"..","lesson":".."}                   stop this step: a dead end
 {"action":"result","outcome":"done","text":"..","facts":[".."]} end this step
Output ONLY the JSON."""

DB_BLOCK = """ {"action":"db","op":"query","conn":"shop","q":"SELECT .. LIMIT 20"}   databases (⛁ in [EQUIPMENT]): op query|schema|explain|stats|bench|change|export|profile (+ q, object, topic, analyze, n, label, format)
 {"action":"container","cmd":"ps -a"} · {"action":"status"} · {"action":"logs","target":"pg1","tail":200}   containers (docker / podman)
"""

RETRO = """You review one step of a journey that just ended ([STEP]) against the journey's [OBJECTIVE]. Rate how much it mattered: 1 = it moved the objective forward, 0 = little use, -1 = wasted or misleading (a dead end). Then ONE short directive (at most 160 chars) for what comes next: what to reuse, what to avoid, what to try instead. Reply ONLY with JSON: {"rate":1,"comment":".."}"""

SUB_ACTIONS = ["shell", "peek", "write", "fetch", "note", "learn", "pocket", "doc", "save_doc", "tool", "make_tool",
               "recall", "trail", "remember", "resource", "save_resource", "db", "container", "status", "logs", "ask",
               "extend", "give_up", "result", "parent", "amend", "script"]
DB_OPS = ("query", "schema", "explain", "stats", "bench", "change", "export", "profile", "backup", "restore",
          "provision", "incident", "history", "audit")
PICK_ACTIONS = ["delve", "add", "revise", "drop", "ask", "extend", "done"]
SUB_ALIASES = {"run": "shell", "bash": "shell", "sh": "shell", "exec": "shell", "command": "shell", "cmd": "shell",
               "terminal": "shell", "read": "peek", "cat": "peek", "head": "peek", "tail": "peek", "grep": "peek",
               "open": "peek", "view": "peek", "read_file": "peek", "look": "peek", "save": "write",
               "write_file": "write", "create_file": "write", "http": "fetch", "get": "fetch", "curl": "fetch",
               "download": "fetch", "fact": "note", "remember_fact": "note", "finding": "note", "evidence": "note",
               "lesson": "learn", "notes": "pocket", "memo": "pocket", "document": "doc", "read_doc": "doc",
               "write_doc": "save_doc", "new_doc": "save_doc", "use_tool": "tool", "run_tool": "tool",
               "new_tool": "make_tool", "create_tool": "make_tool", "search": "recall", "navigate": "recall",
               "past": "recall", "handoff": "script", "user_script": "script", "script_file": "script",
               "lineage": "parent", "origin": "parent", "parents": "parent", "amend_parent": "amend",
               "write_parent": "amend", "parent_write": "amend", "update_parent": "amend", "edit_parent": "amend",
               "change_parent": "amend", "fix_parent": "amend", "correct": "amend",
               "from_parent": "parent", "save_trail": "trail", "question": "ask", "more_turns": "extend",
               "extend_quota": "extend", "giveup": "give_up", "abandon": "give_up", "stop": "give_up",
               "dead_end": "give_up", "done": "result", "finish": "result", "answer": "result", "final": "result",
               "complete": "result", "docker": "container", "podman": "container", "ps": "status", "log": "logs",
               "sql": "db", "query": "db", "database": "db", "schema": "db", "explain": "db", "stats": "db",
               "bench": "db", "change": "db", "export": "db", "profile": "db", "resources": "resource",
               "read_resource": "resource", "classify": "save_resource", "update_resource": "save_resource",
               "endpoint": "resource"}
PICK_ALIASES = {"work": "delve", "enter": "delve", "start": "delve", "go": "delve", "do": "delve", "step": "delve",
                "new": "add", "add_step": "add", "edit": "revise", "rename": "revise", "update": "revise",
                "skip": "drop", "remove": "drop", "question": "ask", "more": "extend", "answer": "done",
                "finish": "done", "result": "done", "final": "done", "complete": "done", "reply": "done"}
OUTCOMES = ("done", "partial", "dead_end", "failed")
TIMEOUT = "\x00timeout"      # the same as xpfi_core.TIMEOUT: wait_user's time ran out
YES_RE = re.compile(r"^\s*(y|yes|ok|okay|go|approve[d]?|sure|👍)\s*[.!]?\s*$", re.I)
# a command that asks: its output stalls on a line like these (no newline after it, or a question)
PROMPT_RE = re.compile(r"([?:>»]\s*$|\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\(yes/no[^)]*\)|press (enter|return|any key)|"
                       r"continue\b.*\?|password|passphrase)", re.I)
ASK_SECRET_RE = re.compile(r"(password|passphrase|passcode|\bpin\b|token|secret|api[ _-]?key)[^\n]*[:?]?\s*$", re.I)
EOF_RE = re.compile(r"^\s*(\^d|eof|===eof|<eof>|ctrl-d)\s*$", re.I)
YN_RE = re.compile(r"(\[[yYnN]/[yYnN]\]|\([yYnN]/[yYnN]\)|\(yes/no[^)]*\))\s*$")
GONE = "\x00gone"        # the command went on (more output, or it ended) while the user was asked: not a question
# a command xpfi hands to the user as a script: it needs privilege (no terminal here to type a password), or it is
# long, or its quoting is messy (a file needs no escaping)
PRIV_RE = re.compile(r"(^|[\s;&|(`{])(sudo|doas|su|pkexec|gsudo|runas)(\s|$)")
RAN = "\x00ran"          # handoff: the script's log shows it ended (xpfi saw it, no need to say y)
HANDOFF_HEAD = """#!/usr/bin/env bash
# xpfi @SID · @NAME · written @TS
# why: @WHY
# run it yourself:  @RUN
# everything it prints also goes to @LOGSHOW — xpfi reads that log when it ends.
__xpfi_log=@LOG
exec > >(tee "$__xpfi_log") 2>&1
echo "== xpfi script @NAME · start $(date -u +%Y-%m-%dT%H:%M:%SZ) · $(id -un 2>/dev/null)@$(hostname 2>/dev/null)"
trap '__xpfi_rc=$?; echo "== xpfi script @NAME · exit $__xpfi_rc · $(date -u +%Y-%m-%dT%H:%M:%SZ)"' EXIT
# ---- the script ----
"""
NO_RE = re.compile(r"^\s*(n|no|nope|stop|cancel|reject)\s*[.!]?\s*$", re.I)
ENDED = ("done", "partial", "dead_end", "failed", "gave_up", "turns", "cut", "dropped")
REVISIT = ("partial", "dead_end", "failed", "gave_up", "turns", "cut")
ITEM_ICON = {"todo": "○", "active": "▶", "done": "✔", "partial": "◐", "dead_end": "✘", "failed": "✘",
             "gave_up": "⊘", "turns": "◐", "cut": "⏸", "dropped": "⊖", "ref": "◎"}
EVENT_EXT = (".yaml", ".yml", ".json", ".txt", ".md", ".event")

# ---------------------------------------------------------------- the shell: what only reads, what writes, what destroys
READ_CMDS = set("""ls cat head tail grep egrep fgrep rg ag find du df wc stat file which whereis type echo printf pwd date
uname sw_vers uptime whoami id env printenv ps pgrep vm_stat iostat netstat lsof ifconfig ipconfig scutil
system_profiler mount tree md5 md5sum shasum sha1sum sha256sum basename dirname realpath readlink test [ true false
seq column nl od xxd hexdump strings otool nm mdls mdfind pmset jq yq sort uniq cut tr awk sed less more diff cmp comm
getconf hostname arch sysctl locale tty last w users groups ulimit nproc free top cd hash command dig nslookup host
ping traceroute route arp lsblk blkid lscpu lsusb lspci dmesg journalctl xargs zcat gzcat bzcat xzcat unzip tar
fold fmt expand rev tac paste join split csplit look apropos man whatis info printf true colrm iconv base64 time
timeout nice sleep cal bc expr factor numfmt""".split())
SUBCMD_READ = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "blame", "describe", "tag",
            "config", "shortlog", "reflog", "grep", "ls-remote", "cat-file", "for-each-ref", "worktree", "stash"},
    "docker": {"ps", "images", "inspect", "logs", "stats", "version", "info", "top", "port", "history", "events",
               "volume", "network", "system", "compose", "context", "image", "container"},
    "podman": {"ps", "images", "inspect", "logs", "stats", "version", "info", "top", "port", "history", "events",
               "volume", "network", "system", "pod", "machine", "image", "container"},
    "kubectl": {"get", "describe", "logs", "top", "explain", "version", "api-resources", "cluster-info", "config"},
    "brew": {"list", "info", "outdated", "--prefix", "config", "doctor", "deps", "uses", "search", "leaves",
             "--version", "services"},
    "pip": {"list", "show", "freeze", "--version", "check"}, "pip3": {"list", "show", "freeze", "--version"},
    "npm": {"ls", "list", "view", "outdated", "--version", "-v", "config", "root", "bin", "prefix"},
    "launchctl": {"list", "print", "blame", "print-disabled"}, "diskutil": {"list", "info", "apfs"},
    "tmutil": {"listbackups", "latestbackup", "destinationinfo", "status", "listlocalsnapshots", "machinedirectory"},
    "defaults": {"read", "domains", "read-type"}, "networksetup": None, "softwareupdate": {"--list", "-l", "--history"},
    "systemctl": {"status", "list-units", "list-unit-files", "is-active", "is-enabled", "show", "cat"},
    "security": {"find-certificate", "list-keychains", "dump-trust-settings"},
    "go": {"version", "env", "list"}, "cargo": {"--version", "tree", "metadata"}, "rustc": {"--version"},
    "python": {"--version", "-V"}, "python3": {"--version", "-V"}, "node": {"--version", "-v"},
}
DANGER_RE = re.compile(
    r"(^|[\s;&|(])(sudo|doas|su|dd|mkfs\S*|fdisk|parted|shutdown|reboot|halt|poweroff|killall|pkill|kill|srm|shred|"
    r"wipefs|truncate|launchctl\s+(unload|remove|bootout|disable)|diskutil\s+(erase\S*|zero\S*|secureErase|"
    r"partitionDisk|unmountDisk|eject|apfs\s+delete\S*)|tmutil\s+(delete\S*|disable)|csrutil|nvram|crontab\s+-r|"
    r"git\s+(push\s+.*(-f|--force)|reset\s+--hard|clean\s+-\S*f|branch\s+-D|filter-branch|gc\s+--prune)|"
    r"docker\s+(system\s+prune|volume\s+(rm|prune)|rm\s+-f|rmi)|podman\s+(system\s+(prune|reset)|volume\s+(rm|prune)|"
    r"rm\s+-f|rmi)|kubectl\s+delete|brew\s+(uninstall|remove|cleanup)|chmod\s+-R|chown\s+-R)\b"
    r"|(^|[\s;&|(])(rm|rmdir|unlink)\s|find\s.*\s(-delete|-exec\s+rm)|>\s*/dev/(disk|sd|nvme|rdisk)"
    r"|[|]\s*(ba|z|da)?sh\b|curl[^|]*[|]\s*\S*sh\b|:\(\)\s*\{", re.I)
SECRET_RE = re.compile(r"((?:pass(?:word)?|passwd|token|secret|api[_-]?key|auth)[\w-]*\s*[=:]\s*)(\S+)", re.I)


def mask_text(s: str) -> str:
    return SECRET_RE.sub(lambda m: m.group(1) + "***", str(s or ""))


def split_cmds(cmd: str) -> List[str]:
    """The simple commands of a line: split on ; && || | and newlines (quotes respected roughly)."""
    out, cur, q, i = [], "", "", 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            cur += ch
            if ch == q:
                q = ""
            elif ch == "\\" and q == '"' and i + 1 < len(cmd):
                cur += cmd[i + 1]
                i += 1
        elif ch in "'\"":
            q = ch
            cur += ch
        elif ch in ";\n" or (ch in "&|" and cmd[i:i + 2] in ("&&", "||")):
            out.append(cur)
            cur = ""
            if cmd[i:i + 2] in ("&&", "||"):
                i += 1
        elif ch == "|":
            out.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    out.append(cur)
    return [c.strip() for c in out if c.strip()]


def classify_shell(cmd: str) -> Tuple[str, str]:
    """read · write · danger, and why."""
    c = str(cmd or "")
    m = DANGER_RE.search(c)
    if m:
        return "danger", f"destructive: {m.group(0).strip()[:40]}"
    bare = re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "''", c)      # quoted strings out
    if re.search(r">", re.sub(r"[0-9]?>&[0-9]|[0-9]?>\s*/dev/null|&>\s*/dev/null", "", bare)):
        return "write", "writes a file (>)"
    if re.search(r"\$\(|`", c):
        inner = re.findall(r"\$\(([^)]*)\)|`([^`]*)`", c)
        for a, b in inner:
            lv, why = classify_shell(a or b)
            if lv != "read":
                return lv, why
    for part in split_cmds(c):
        try:
            words = shlex.split(part, posix=True)
        except ValueError:
            words = part.split()
        while words and re.match(r"^\w+=", words[0]):
            words = words[1:]
        while words and words[0] in ("do", "then", "else", "elif", "if", "while", "until", "!", "{", "("):
            words = words[1:]
        if words and words[0] in ("for", "done", "fi", "esac", "}", ")", "case", "select", "function"):
            continue
        if len(words) > 1 and words[0] == "command" and words[1] in ("-v", "-V"):
            continue                                       # command -v x: a lookup
        while words and words[0] in ("time", "nice", "timeout", "command", "env", "xargs", "nohup", "exec"):
            words = words[1:]
            while words and (words[0].startswith("-") or re.match(r"^[\d.]+[smhd]?$", words[0])):
                words = words[1:]
        if not words:
            continue
        w0 = os.path.basename(words[0])
        rest = words[1:]
        if w0 in SUBCMD_READ:
            allowed = SUBCMD_READ[w0]
            sub = next((x for x in rest if not x.startswith("-") or x in ("--version", "-v", "-V", "--prefix", "--list",
                                                                          "-l", "--history")), "")
            if allowed is None:
                if not re.match(r"^-(get|list|show|print)", (rest or [""])[0]):
                    return "write", f"{w0} {sub}".strip()
                continue
            if sub in allowed or (not sub and w0 in ("git", "docker", "podman", "brew", "pip", "pip3", "npm")):
                if w0 in ("docker", "podman") and sub in ("volume", "network", "system", "compose", "context",
                                                          "image", "container", "pod", "machine"):
                    sub2 = next((x for x in rest[rest.index(sub) + 1:] if not x.startswith("-")), "")
                    if sub2 not in ("ls", "list", "inspect", "df", "info", "ps", "logs", "config", "show", "version"):
                        return "write", f"{w0} {sub} {sub2}".strip()
                if w0 == "git" and sub in ("config", "stash", "tag", "branch", "remote", "worktree") and \
                        any(not x.startswith("-") for x in rest[rest.index(sub) + 1:]) and \
                        not any(x in ("--list", "-l", "--get", "--show-toplevel", "-v", "-a", "list", "show")
                                for x in rest):
                    return "write", f"git {sub} …"
                continue
            return "write", f"{w0} {sub}".strip()
        if w0 == "sed" and any(x.startswith("-i") or x == "--in-place" for x in rest):
            return "write", "sed -i"
        if w0 in ("awk", "gawk") and re.search(r"system\s*\(|>\s*\"", part):
            return "write", "awk writes"
        if w0 == "find" and re.search(r"-exec|-ok|-fprint|-delete", part):
            return "write", "find -exec"
        if w0 == "xargs":
            continue
        if w0 == "tar" and not re.search(r"\s-?t\w*f?\b|--list", part):
            return "write", "tar extracts / creates"
        if w0 == "unzip" and not re.search(r"\s-l\b|\s-Z\b", part):
            return "write", "unzip extracts"
        if w0 == "sysctl" and re.search(r"\w=\S", part):
            return "write", "sysctl sets"
        if w0 == "date" and re.search(r"\s-s\b|\s\d{6,}", part):
            return "write", "date sets the clock"
        if w0 in READ_CMDS:
            continue
        if any(x in ("--version", "-V", "--help") for x in rest) and len(rest) == 1:
            continue
        return "write", w0
    return "read", "reads"


def shell_head(cmd: str) -> str:
    """What `a` (always) trusts: a command and its subcommand (git commit, brew install, mkdir …)."""
    parts = split_cmds(cmd)
    heads = []
    for p in parts:
        try:
            w = shlex.split(p)
        except ValueError:
            w = p.split()
        while w and re.match(r"^\w+=", w[0]):
            w = w[1:]
        if not w:
            continue
        h = os.path.basename(w[0])
        if h in SUBCMD_READ or h in ("npm", "pip", "pip3", "cargo", "go", "make", "uv", "yarn", "pnpm"):
            sub = next((x for x in w[1:] if not x.startswith("-")), "")
            sub = sub if re.match(r"^[a-z][\w-]*$", sub) else ""
            h += f" {sub}" if sub else ""
        heads.append(h)
    return " | ".join(dict.fromkeys(heads))


def slug(text: str, n: int = 32) -> str:
    text = re.sub(r"\S*/(\S+)", lambda m: os.path.basename(m.group(0).rstrip("/")), str(text or ""))   # paths: names
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9_]*", text.lower())
    words = [w for w in words if w not in ("the", "a", "an", "of", "and", "to", "in", "on", "for", "with", "sh", "bash",
                                           "c", "http", "https", "www", "com")]
    return re.sub(r"_+", "_", "-".join(dict.fromkeys(words))[:n]).strip("-_") or "out"


def human(n) -> str:
    n = float(n or 0)
    for u in ("B", "K", "M", "G"):
        if n < 1024 or u == "G":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}G"


def read_output(path: str, limit: int) -> Tuple[str, int, Optional[List[str]]]:
    """A command's output file: its first `limit` bytes as text, its real line count, and its last lines when the
    text is only its beginning."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(min(size, limit))
            nl = data.count(b"\n")
            chunk = f.read(1 << 20)
            while chunk:
                nl += chunk.count(b"\n")
                chunk = f.read(1 << 20)
            tail = None
            if size > len(data):
                f.seek(max(0, size - 8192))
                tail = f.read().decode("utf-8", "replace").split("\n")[1:]
                if tail and tail[-1] == "":
                    tail.pop()
        with open(path, "rb") as f:
            f.seek(max(0, size - 1))
            last = f.read(1)
        nlines = nl + (1 if size and last != b"\n" else 0)
        return data.decode("utf-8", "replace"), nlines, tail
    except OSError:
        return "", 0, None


def short_path(p: str) -> str:
    h = os.path.expanduser("~")
    p = str(p or "")
    return "~" + p[len(h):] if p.startswith(h + os.sep) else p


def as_int(v, default: int) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- the base: pocket · equipment · navigation · events
class Base:
    def __init__(self, mem):
        self.mem = mem
        self.home = mem.home
        import xpfi_core as core
        self.core = core

    def path(self, rel: str) -> str:
        return os.path.join(self.home, rel)

    @staticmethod
    def _first(path: str) -> str:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    ln = ln.strip().lstrip("#").strip()
                    if ln and not ln.startswith("---"):
                        return ln
        except OSError:
            pass
        return ""

    def _notes(self, rel: str, exts=(".md", ".txt", ".yaml", ".yml", ".json", ".org", ".rst", "")) -> List[dict]:
        d = self.path(rel)
        out = []
        for root, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for f in sorted(files):
                if f.startswith(".") or f.endswith(("~", ".swp", ".tmp")):
                    continue
                if os.path.splitext(f)[1].lower() not in exts:
                    continue
                p = os.path.join(root, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                name = os.path.relpath(p, d)
                out.append({"name": name, "path": p, "bytes": st.st_size, "mtime": st.st_mtime,
                            "first": clip(self._first(p), 120)})
        return sorted(out, key=lambda x: x["name"].lower())

    def find(self, rel: str, name: str) -> Optional[dict]:
        name = str(name or "").strip()
        notes = self._notes(rel)
        if not name:
            return None
        for x in notes:
            if x["name"] == name:
                return x
        low = name.lower()
        for x in notes:
            if os.path.splitext(x["name"])[0].lower() == low or os.path.basename(x["name"]).lower() == low:
                return x
        hits = [x for x in notes if low in x["name"].lower()]
        return hits[0] if len(hits) == 1 else None

    # pocket: the user's notes (xpfi reads, never writes)
    def pocket(self) -> List[dict]:
        return self._notes(self.core.POCKET_DIR)

    # equipment
    def documents(self) -> List[dict]:
        return self._notes(self.core.DOC_DIR)

    def save_doc(self, name: str, text: str) -> str:
        name = re.sub(r"[^\w.-]+", "_", str(name or "").strip()).strip("_.") or "doc"
        if not os.path.splitext(name)[1]:
            name += ".md"
        p = os.path.join(self.path(self.core.DOC_DIR), name)
        if os.path.exists(p):
            vd = os.path.join(self.path(self.core.DOC_DIR), ".versions")
            os.makedirs(vd, exist_ok=True)
            try:
                dg.replace(p, os.path.join(vd, f"{name}.{utc_now().replace(':', '')}"))
            except OSError:
                pass
        dg.atomic_write(p, text if text.endswith("\n") else text + "\n")
        return p

    # navigation
    def trails(self) -> List[dict]:
        out = []
        for rel, kind in ((self.core.TRAIL_DIR, "trail"), (self.core.RECALL_DIR, "recall")):
            for x in self._notes(rel, (".yaml", ".yml", ".json", ".md", ".txt")):
                t = dg.load_yaml(x["path"], None) if x["path"].endswith((".yaml", ".yml", ".json")) else None
                if not isinstance(t, dict):
                    t = {"name": os.path.splitext(x["name"])[0], "why": x["first"]}
                pts = t.get("points") or []
                ids = []
                for pt in pts if isinstance(pts, list) else [pts]:
                    pid = pt.get("id") if isinstance(pt, dict) else pt
                    if pid:
                        ids.append(str(pid))
                if not ids:
                    ids = re.findall(r"\bc\d+\.\d+\b", open(x["path"], encoding="utf-8", errors="replace").read()
                                     if os.path.getsize(x["path"]) < 200000 else "")
                out.append({"kind": kind, "name": str(t.get("name") or t.get("topic") or os.path.splitext(x["name"])[0]),
                            "topic": str(t.get("topic") or ""), "why": str(t.get("why") or ""), "points": ids,
                            "path": x["path"], "mtime": x["mtime"]})
        return out

    def save_trail(self, kind: str, name: str, points: List[str], why: str, by: str, topic: str = "") -> dict:
        rel = self.core.TRAIL_DIR if kind == "trail" else self.core.RECALL_DIR
        fname = re.sub(r"[^\w.-]+", "_", (topic or name).strip().lower()).strip("_.")[:60] or "trail"
        p = os.path.join(self.path(rel), fname + ".yaml")
        cur = dg.load_yaml(p, {}) or {}
        pts = list(cur.get("points") or [])
        have = {(x.get("id") if isinstance(x, dict) else x) for x in pts}
        for pid in points:
            if pid in have:
                continue
            nk = self.mem.parse_sid(pid)
            s = self.mem.sub(*nk) if nk else {}
            pts.append({"id": pid, "item": clip(s.get("item"), 160), "rate": (s.get("retro") or {}).get("rate"),
                        "retro": clip((s.get("retro") or {}).get("comment"), 200)} if s else {"id": pid})
        t = {"name": cur.get("name") or name or topic, "topic": topic or cur.get("topic") or "",
             "why": why or cur.get("why") or "", "points": pts, "created": cur.get("created") or utc_now(),
             "updated": utc_now(), "by": by}
        if kind != "trail":
            t["kind"] = "context-to-recall"
        dg.save_yaml(p, t)
        t["path"] = p
        return t

    # events: a file dropped into events/inbox/ dispatches xpfi
    def inbox(self) -> List[str]:
        d = self.path(os.path.join("events", "inbox"))
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return []
        out = []
        for f in names:
            p = os.path.join(d, f)
            if f.startswith(".") or not os.path.isfile(p) or not f.lower().endswith(EVENT_EXT):
                continue
            try:
                if time.time() - os.path.getmtime(p) < 1.0:     # still being written
                    continue
            except OSError:
                continue
            out.append(p)
        return out

    def take_event(self, p: str) -> dict:
        """An inbox file → an event record (events/done/e<k>-<name> keeps the file, e<k>.yaml the record)."""
        f = os.path.basename(p)
        try:
            raw = open(p, encoding="utf-8", errors="replace").read(200000)
        except OSError as e:
            raw = f"(unreadable: {e})"
        ev = {}
        if f.lower().endswith((".yaml", ".yml", ".json", ".event")):
            try:
                v = json.loads(raw) if f.lower().endswith(".json") else dg.yaml.safe_load(raw)
                if isinstance(v, dict):
                    ev = v
            except Exception:  # noqa: BLE001
                ev = {}
        if not ev:
            lines = raw.strip().split("\n")
            ev = {"title": lines[0].lstrip("# ").strip() if lines else f, "text": raw.strip()}
        i = self.mem.next_id("e")
        title = str(ev.get("title") or ev.get("subject") or ev.get("summary") or line1(ev.get("text"), 80) or f)
        text = ev.get("text") or ev.get("body") or ev.get("message") or ev.get("detail") or ""
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        done = self.path(os.path.join("events", "done"))
        os.makedirs(done, exist_ok=True)
        keep = os.path.join(done, f"e{i}-{f}")
        try:
            dg.replace(p, keep)
        except OSError:
            keep = p
        rec = {"id": i, "ts": utc_now(), "source": str(ev.get("source") or "inbox"), "title": clip(title, 160),
               "text": clip(text, 4000), "file": keep, "status": "pending", "priority": ev.get("priority") or "",
               "dispatch": str(ev.get("dispatch") or "")}
        self.save_event(rec)
        return rec

    def event_path(self, i: int) -> str:
        return self.path(os.path.join("events", "done", f"e{i}.yaml"))

    def save_event(self, rec: dict):
        dg.save_yaml(self.event_path(int(rec["id"])), rec)
        self.mem.graph.node("event", f"{self.mem.space}:e{rec['id']}", id=rec["id"], source=rec.get("source"),
                            title=rec.get("title"), text=clip(rec.get("text"), 600), status=rec.get("status"),
                            space=self.mem.space, ts=rec.get("ts"), c=rec.get("c"))

    def event(self, i) -> Optional[dict]:
        try:
            return dg.load_yaml(self.event_path(int(str(i).lstrip("e"))), None)
        except (TypeError, ValueError):
            return None

    def events(self, statuses=None, limit: int = 30) -> List[dict]:
        d = self.path(os.path.join("events", "done"))
        out = []
        try:
            names = os.listdir(d)
        except OSError:
            return out
        for f in names:
            m = re.match(r"^e(\d+)\.yaml$", f)
            if m:
                r = dg.load_yaml(os.path.join(d, f), None)
                if r and (not statuses or r.get("status") in statuses):
                    out.append(r)
        out.sort(key=lambda r: int(r.get("id") or 0))
        return out[-limit:]


# ---------------------------------------------------------------- the journey
class Journey:
    """Bound to the agent (xpfi_core.Agent): its memory, LLM, approvals, console and database actions."""

    def __init__(self, agent):
        self.a = agent
        self.mem = agent.mem
        self.args = agent.args
        self.base = Base(agent.mem)
        self.env_cache: Tuple[float, str] = (0.0, "")
        self._tls = threading.local()   # per thread: a journey and the base chat work side by side
        self.res = Resources(agent.mem, self.base.core)
        self.res.on_new = lambda r: agent.on_cop({"ts": utc_now(), "kind": "resource",
                                                 "title": f"◈ new resource {r['class']}/{r['instance']}",
                                                 "text": r["uri"], "path": self.res.path_of(r)})
        self.chat = BaseChat(self)
        self.lineage = Lineage(agent.mem)
        self.sched = sch.Scheduler(self)    # ====[c1,c4r,c8.5]: a scheduler's plan, its level, its dispatches
        self.lives: Dict[int, dict] = {}    # context n (0: base) → the command running there (its stdin: ===ty, ===eof)

    @property
    def secret(self) -> bool:
        """The last action of this thread read a pocket note: its text stays out of the trace."""
        return getattr(self._tls, "secret", False)

    @secret.setter
    def secret(self, v: bool):
        self._tls.secret = bool(v)

    @staticmethod
    def alias(kind: str) -> str:
        return SUB_ALIASES.get(kind, kind)

    def mask(self, text) -> str:
        return mask_text(str(text or ""))

    # ----- small helpers
    def say(self, text: str, col: str = "plain", n=None):
        self.a.say(text, col, n)

    @property
    def llm(self):
        return self.a.llm

    def qmax(self) -> int:
        return max(2, int(getattr(self.args, "quota_max", 12) or 12))

    def inline_cap(self) -> int:
        """Chars of an output attached as is: about half of the LLM's context (the prompt's room, when that is less);
        a bigger one goes as its path and a preview (xpfi peeks at it)."""
        v = int(getattr(self.args, "inline", 0) or 0)
        if v > 0:
            return v
        budget = self.llm.prompt_chars(getattr(self.args, "max_prompt", 30000))
        half = int((self.llm.n_ctx or 0) * 2.8 * 0.45) if self.llm.n_ctx else int(budget * 0.45)
        return max(1500, min(half, int(budget * 0.45)))

    def card_cwd(self, n: int) -> str:
        c = self.mem.card(n)
        d = os.path.expanduser(str(c.get("cwd") or getattr(self.args, "cwd", "") or os.getcwd()))
        return d if os.path.isdir(d) else os.path.expanduser("~")

    # ----- what xpfi perceives around it
    def environment(self, n: Optional[int] = None) -> str:
        t, txt = self.env_cache
        if time.time() - t > 300 or not txt:
            bits = []
            try:
                u = os.uname()
                bits.append(f"host {u.nodename.split('.')[0]} ({u.sysname} {u.release} {u.machine})")
            except Exception:  # noqa: BLE001
                pass
            try:
                if os.path.exists("/usr/bin/sw_vers"):
                    v = subprocess.run(["sw_vers", "-productVersion"], capture_output=True, text=True, timeout=3)
                    if v.stdout.strip():
                        bits.append(f"macOS {v.stdout.strip()}")
                elif os.path.exists("/etc/os-release"):
                    for ln in open("/etc/os-release"):
                        if ln.startswith("PRETTY_NAME="):
                            bits.append(ln.split("=", 1)[1].strip().strip('"'))
            except Exception:  # noqa: BLE001
                pass
            bits.append(f"user {os.environ.get('USER') or '?'}, shell {os.path.basename(os.environ.get('SHELL') or 'sh')}")
            try:
                st = os.statvfs(os.path.expanduser("~"))
                bits.append(f"home disk free {human(st.f_bavail * st.f_frsize)} of {human(st.f_blocks * st.f_frsize)}")
            except Exception:  # noqa: BLE001
                pass
            txt = " · ".join(bits)
            self.env_cache = (time.time(), txt)
        cwd = self.card_cwd(n) if n else os.path.expanduser(str(getattr(self.args, "cwd", "") or os.getcwd()))
        return f"[ENVIRONMENT] now {utc_now()} (UTC) · {txt} · cwd {short_path(cwd)}"

    def pocket_text(self, limit: int = 12) -> str:
        notes = self.base.pocket()
        if not notes:
            return "[POCKET] (empty: the user keeps notes in base/pocket/)"
        return "[POCKET] the user's notes (pocket action reads one)\n" + "\n".join(
            f" - {x['name']} ({human(x['bytes'])}): {clip(x['first'], 100)}" for x in notes[:limit]) + \
            (f"\n … {len(notes) - limit} more" if len(notes) > limit else "")

    def equipment_text(self, db_too: bool = True) -> str:
        rows = []
        tools = self.mem.tools()
        if tools:
            rows.append(" tools: " + " · ".join(f"{t['name']}({', '.join(t.get('params') or [])})"
                                                + (f" [{t['engine']}]" if t.get("engine") else "")
                                                + f": {clip(t.get('description'), 60)}" for t in tools[:10]))
        docs = self.base.documents()
        if docs:
            rows.append(" documents: " + " · ".join(f"{os.path.splitext(d['name'])[0]}: {clip(d['first'], 50)}"
                                                    for d in docs[:10]))
        if db_too and self.a.conns:
            rows.append(" databases ⛁: " + " · ".join(self.a.conn_line(x) for x in self.a.conns))
        return "[EQUIPMENT]\n" + "\n".join(rows) if rows else "[EQUIPMENT] (no tools or documents yet)"

    def db_flavoured(self, *texts) -> bool:
        if not self.a.conns and not self.a.ops.cli:
            return False
        t = " ".join(str(x or "") for x in texts).lower()
        words = r"\b(db|database|databases|sql|postgres\w*|mysql|redis|mongo\w*|memgraph|neo4j|clickhouse|sqlite|duckdb|" \
                r"table|tables|query|queries|index|indexes|schema|rows|container|containers|docker|podman|backup|" \
                r"restore|cypher|collection)\b"
        return bool(re.search(words, t)) or any(re.search(r"\b" + re.escape(c) + r"\b", t) for c in self.a.conns)

    # ----- navigation: the context points of other journeys nearest to a step
    def navigate(self, text: str, n: int, k_sub: Optional[int] = None, k: int = 6) -> List[dict]:
        mem = self.mem
        ix = mem.index()
        own = f"{mem.space}:c{n}."
        m = mem.graph.m

        def ok(g):
            kd = m.kind(g)
            return kd in ("sub", "fact", "tool", "doc", "trail") and not g.startswith(own) and \
                not (kd == "fact" and (m.nodes.get(g) or {}).get("resolved"))

        lex = [g for g, _ in ix.search(text, 30, keep=ok)] if text.strip() else []
        nb_rank = []
        anchor = mem.sg(n, k_sub) if k_sub else mem.cg(n)
        if anchor in m.nodes:
            nb, _ = mem.graph.neighbors(anchor, 30)
            nb_rank = [g for g, _, _ in nb if ok(g) and g in m.nodes]
        fused: Dict[str, float] = {}
        for rank, g in enumerate(lex):
            fused[g] = fused.get(g, 0.0) + 1.0 / (60 + rank)
        for rank, g in enumerate(nb_rank):
            fused[g] = fused.get(g, 0.0) + 0.8 / (60 + rank)
        out = []
        for g, s in sorted(fused.items(), key=lambda kv: -kv[1])[:k]:
            p = m.nodes.get(g) or {}
            # a point rated -1 still guides (a warning); one rated +1 counts a little more
            bonus = {1: 0.002, -1: 0.001}.get(as_int(p.get("rate"), 0), 0.0) if p.get("_k") == "sub" else 0.0
            out.append({"gid": g, "kind": p.get("_k"), "score": s + bonus, "line": mem.describe(g, 160),
                        "id": p.get("id") or ""})
        out.sort(key=lambda r: -r["score"])
        return out

    def nav_text(self, hits: List[dict]) -> str:
        if not hits:
            return ""
        return "[NAVIGATION] context points of earlier journeys near this (+1 helped · -1 dead end · ✎ directive)\n" + \
            "\n".join(f" - {clip(h['line'], 300)}" for h in hits)

    def mark_navigated(self, n: int, k: int, hits: List[dict], w: float, kind: str):
        g = self.mem.sg(n, k)
        for h in hits:
            if h["kind"] == "sub" and h["gid"] != g:
                self.mem.graph.bump(g, "NAVIGATED", h["gid"], w, kind, last=utc_now())

    # ----- the LLM, one JSON object
    def ask_json(self, system: str, user: str, max_tokens: int = 900, think: Optional[bool] = None) -> Optional[dict]:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for attempt in range(2):
            raw = self.a.think(msgs) if think is None else self.llm.chat(msgs, stop=self.a.stopped,
                                                                         think=think, max_tokens=max_tokens)
            if self.a.stopped():
                raise Cancelled()
            obj = parse_json(raw)
            if obj:
                return obj
            msgs.append({"role": "assistant", "content": (raw or "")[-2000:] or "{}"})
            msgs.append({"role": "user", "content": "System: reply with ONE JSON object only, as asked."})
        return None

    # ================================================================ a dispatch: perceive, then the journey
    def run(self, n: int, text: str, origin: str = "user", grant: Optional[int] = None):
        """A request of context n: perceive (a fresh one), the plan approved, the walk, the end. grant: a scheduler
        dispatched it with a slice of that many turns (xpfi_sched): no approval of its own."""
        a, mem, args = self.a, self.mem, self.args
        if not self.llm.ready():
            mem.update(n, lambda c: c.__setitem__("status", "paused"))
            self.say(f"⚡ no LLM answers at {self.llm.host}:{self.llm.port}: c{n} waits (===c when it is up). "
                     "Your === commands work without it.", "warn", n)
            return
        c = mem.card(n)
        k = int(c.get("archived") or 0) + len(c.get("requests") or []) + 1
        fresh = not (c.get("plan") or [])
        waited = (c.get("approval") or {}).get("state") == "timeout"

        def upd(cc):
            cc.setdefault("requests", []).append({"k": k, "ts": utc_now(), "text": text, "origin": origin,
                                                  "answer": "", "subs": []})
            cc["status"] = "working"
            cc["budget"] = {"turns": 0, "used": 0, "extended": 0, "k": k, "picks": 0}
            if origin == "steer" and text and not YES_RE.match(text):
                cc.setdefault("steers", []).append({"text": text, "ts": utc_now(), "at": "resume"})
        mem.update(n, upd)
        if origin == "steer" and text and not YES_RE.match(text):
            mem.steer(n, text, "steer")
        a.cyc = {"n": n, "k": k, "turn": 0, "turns": 0, "act": "perceive", "title": c.get("title"), "level": "base"}
        st = {"subs": [], "results": []}
        end, out = "picks", {}
        try:
            try:
                a.mag_safe(n, text, "line", 1.0)
            except Exception:  # noqa: BLE001
                pass
            if fresh and not self.perceive(n, text, origin):
                end, out = "llm", {"text": "could not perceive the situation (no JSON plan)"}
            else:
                # the plan and its turn estimate go to the user first: no sub-context before an approval
                quick = origin == "steer" and waited and bool(YES_RE.match(text or ""))
                verdict = self.granted(n, k, grant) if grant else \
                    self.approve(n, k, resume=not fresh, quick=quick, words=text if origin == "steer" else "")
                if verdict == "approved":
                    end, out = self.walk(n, k, st)
                else:
                    end, out = verdict, {}
        except Cancelled:
            end = "cancel"
            d = a.dispatch
            if d and d.get("n") == n and a.preempt.is_set() and not a.cancel.is_set():
                end = d.get("why") or "paused"     # interrupted: the user cancels it, or speaks to its scheduler
        except LLMDown as e:
            end, out = "llm", {"text": str(e)}
        except Exception as e:  # noqa: BLE001 — the card ends cleanly; the trace keeps it
            end, out = "error", {"text": f"internal error: {type(e).__name__}: {line1(e, 300)}"}
            mem.trace(n, {"k": "error", "tb": traceback.format_exc()[-3000:]})
            if getattr(args, "debug", False):
                self.say(traceback.format_exc(), "dim", n)
        self.finish(n, k, end, out, st)

    # ----- perceive
    def perceive(self, n: int, text: str, origin: str) -> bool:
        mem = self.mem
        c = mem.card(n)
        self.a.cyc.update(act="perceive", level="base")
        parts = [self.environment(n)]
        if origin == "event" and c.get("event"):
            ev = self.base.event(c["event"]) or {}
            parts.append(f"[EVENT e{ev.get('id')}] from {ev.get('source')} at {when(ev.get('ts'))}: {ev.get('title')}")
        if c.get("tail") and mem.exists(c["tail"]):
            tc = mem.card(c["tail"])
            last = next((r for r in reversed(tc.get("requests") or []) if r.get("answer")), {})
            parts.append(f"[TAIL] came from c{c['tail']} \"{clip(tc.get('title'), 70)}\""
                         + (f": {clip(line1(last.get('answer')), 300)}" if last else ""))
        parts.append(self.pocket_text())
        parts.append(self.equipment_text(self.db_flavoured(text)))
        rs = self.res.text(text + " " + str(c.get("title") or ""), 6)
        if rs:
            parts.append(rs)
        bc = self.chat.window_text()
        if bc:
            parts.append(bc)
        hits = self.navigate(text + " " + str(c.get("title") or ""), n, None, 6)
        nav = self.nav_text(hits)
        if nav:
            parts.append(nav)
        trails = [t for t in self.base.trails() if set(dg.terms(t["name"] + " " + t["topic"] + " " + t["why"]))
                  & set(dg.terms(text))]
        if trails:
            parts.append("[TRAILS] kept trails on this\n" + "\n".join(
                f" - {t['kind']} {t['name']}: {' → '.join(t['points'][:8])}" + (f" ({clip(t['why'], 100)})" if t['why']
                                                                               else "") for t in trails[:4]))
        system = PERCEIVE.replace("@QMAX", str(self.qmax()))
        derived = bool(self.lineage.parents(c))
        if derived:
            system += PERCEIVE_DERIVED
            lin = self.lineage.pack(c, text, int(getattr(self.args, "lineage_chars", 4000) or 4000))
            if lin:
                parts.append(lin)
        sched = c.get("kind") == "scheduler"
        if sched:                       # ====[c1,c4r,c8.5]: its components, where each one stands
            system += sch.PERCEIVE_SCHED
            ct = self.sched.components_text(c)
            if ct:
                parts.append(ct)
        parts.append("[DISPATCH] " + ("an event of the system" if origin == "event" else "the user's words") +
                     "\n" + clip(text, 3000))
        user = "\n\n".join(parts)
        budget = self.llm.prompt_chars(getattr(self.args, "max_prompt", 30000))
        if len(user) + len(system) > budget:
            user = user[-(budget - len(system) - 200):]
        self.say("   ⌂ perceiving the situation…", "dim", n)
        obj = self.ask_json(system, user)
        if not obj:
            self.say("   ✘ no plan came back (the LLM did not answer in JSON)", "err", n)
            return False
        title = line1(obj.get("title") or obj.get("objective") or c.get("title") or text, 90)
        situation = clip(str(obj.get("situation") or "").strip(), 900)
        items = self.clean_items(obj.get("plan") or obj.get("steps") or [])
        if not items and not sched:
            items = [{"text": line1(text, 120), "est": self.default_quota()}]
        comp_items = self.sched.items(c, obj) if sched else []      # a scheduler: its components first
        pattern = clip(line1(obj.get("pattern") or obj.get("dispatching") or "", 600), 600) if sched else ""
        inherit = (obj.get("inherit") or obj.get("conditions") or []) if derived else []
        if isinstance(inherit, str):
            inherit = [x for x in re.split(r"\n|;\s", inherit) if x.strip()]
        inherit = [clip(line1(x), 160) for x in inherit if str(x).strip()][:5] if isinstance(inherit, list) else []

        def upd(cc):
            cc["title"] = title or cc.get("title")
            if inherit:
                cc["inherit"] = inherit
            cc["objective"] = cc["title"]
            if situation:
                cc["situation"] = situation
            plan = cc.setdefault("plan", [])
            if pattern:
                cc["pattern"] = pattern
            have_comp = {x.get("comp") for x in plan if x.get("comp")}
            for x in comp_items:
                if x["comp"] not in have_comp:
                    plan.append(dict(x, k=len(plan) + 1, added=utc_now(), by="perceive"))
            have = {str(x.get("text")).strip().lower() for x in plan}
            for x in items:
                if x["text"].strip().lower() in have:
                    continue
                plan.append({"k": len(plan) + 1, "text": x["text"], "est": x["est"], "status": "todo",
                             "added": utc_now(), "by": "perceive"})
        mem.update(n, upd)
        c = mem.card(n)
        self.a.cyc["title"] = c.get("title")
        self.say(f" ◆ c{n} · {c.get('title')} ", "obj", n)
        if situation:
            for ln in situation.split("\n")[:5]:
                self.say(f"   ⌂ {ln}", "reason", n)
        for x in inherit:
            self.say(f"   ⤴ keeps: {x}", "move", n)
        if pattern:
            self.say(f"   ⇄ pattern: {pattern}", "move", n)
        for h in hits[:3]:
            self.say(f"   ⤳ {clip(h['line'], 160)}", "dim", n)
        mem.trace(n, {"k": "perceive", "title": title, "situation": situation, "items": comp_items + items,
                      "nav": [h["gid"] for h in hits], **({"inherit": inherit, "lineage": self.lineage.born(c)}
                                                         if derived else {})})
        return True

    # ----- the estimate and its approval: the plan goes to the user before any sub-context
    def default_quota(self) -> int:
        return max(2, min(int(getattr(self.args, "quota", 6) or 6), self.qmax()))

    def estimate(self, c: dict, resume: bool) -> dict:
        """The turns the todo steps need (their estimates; none left: a step's worth for the user's words), the LLM
        calls and the time that makes. Steps to visit again are xpfi's call within that budget."""
        todo = [x for x in c.get("plan") or [] if (x.get("status") or "todo") == "todo"]
        rows = [(x, max(2, min(as_int(x.get("est"), self.default_quota()),     # a scheduler's component: a slice
                               self.qmax() * (2 if x.get("comp") else 1)))) for x in todo]
        turns = sum(t for _, t in rows)
        if not rows:                     # everything is done: a step's worth for what the user's words ask
            turns = self.default_quota()
        steps = max(1, len(rows))
        calls = turns + 2 * steps + 1    # the turns, a pick and a retro per step, the last pick
        st = getattr(self.llm, "stats", None) or {}
        secs = (float(st.get("secs") or 0) / int(st.get("calls") or 1)) if int(st.get("calls") or 0) >= 2 else 0.0
        return {"rows": rows, "turns": turns, "steps": steps, "calls": calls, "secs": round(calls * secs)}

    def present(self, n: int, c: dict, est: dict, timeout: float, rnd: int):
        mins = est["secs"] / 60.0
        took = (f" (≈ {mins:.0f} min at this LLM's pace)" if mins >= 1.5 else f" (≈ {est['secs']} s)") if est["secs"] \
            else ""
        self.say(f" ☰ PLAN c{n}{' (revised)' if rnd > 1 else ''} · estimate {est['turns']} turns · {len(est['rows'])} "
                 f"steps · ≈ {est['calls']} LLM calls{took} ", "obj", n)
        for x in c.get("plan") or []:
            stx = x.get("status") or "todo"
            e = next((t for y, t in est["rows"] if y is x), None)
            mark = ITEM_ICON.get(stx, "○")
            tail = f"{e:>3} turns" + ("  (again)" if stx in REVISIT else "") if e is not None else \
                f"     {stx.replace('_', ' ')}"
            self.say(f"   {mark} {x['k']}. {clip(x['text'], 76):<78} {tail}", "move" if e is not None else "dim", n)
        if not est["rows"]:
            self.say(f"   (every step is done: {est['turns']} turns for what your words ask)", "dim", n)
        self.say(f" ❓ approve the plan and its budget? y: go · y 20: go with 20 turns · n: no · or type what to "
                 f"change ({int(timeout)} s; then it waits for you here)", "ask", n)

    def granted(self, n: int, k: int, turns: int) -> str:
        """Dispatched by a scheduler: its slice is the approved budget (the user approved the scheduler's)."""
        d = self.a.dispatch or {}
        self.mem.update(n, lambda cc: (cc.update(status="working", approval={
            "state": "granted", "by": f"c{d.get('s')}", "turns": turns, "ts": utc_now()}),
            cc["budget"].update(turns=turns, slice=turns, sched=d.get("s"))))
        self.mem.trace(n, {"k": "approval", "rk": k, "state": "granted", "turns": turns, "by": f"c{d.get('s')}"})
        self.say(f" ⇄ c{n}: dispatched by its scheduler c{d.get('s')} · slice {turns} turns", "ok", n)
        return "approved"

    def approve(self, n: int, k: int, resume: bool, quick: bool = False, words: str = "") -> str:
        """approved · rejected · timeout · cancel (the user stopped it)."""
        a, mem = self.a, self.mem
        timeout = float(getattr(self.args, "approve_timeout", 60) or 60)
        if words and not YES_RE.match(words) and resume:
            self.say(f"   ↪ your words: {clip(words, 200)}", "reason", n)
        for rnd in range(1, 7):
            c = mem.card(n)
            est = self.estimate(c, resume)
            if quick and rnd == 1:
                ans = "y"
                self.say(f" ✔ c{n}: plan approved · {est['turns']} turns (you said yes after the wait)", "ok", n)
            else:
                self.present(n, c, est, timeout, rnd)
                mem.update(n, lambda cc: cc.update(status="waiting", approval={
                    "state": "waiting", "turns": est["turns"], "ts": utc_now(), "round": rnd,
                    "deadline": utc_now(time.time() + timeout)}))
                a.cyc.update(act="approval", level="base", turn=0, turns=0)
                ans = a.wait_user("plan", f"c{n}: approve the plan · {est['turns']} turns · {est['steps']} steps", n,
                                  timeout=timeout)
            if ans == TIMEOUT:
                mem.update(n, lambda cc: cc.update(status="waiting", approval={
                    "state": "timeout", "turns": est["turns"], "ts": utc_now(), "round": rnd}))
                mem.trace(n, {"k": "approval", "rk": k, "state": "timeout", "turns": est["turns"]})
                self.say(f" ⏳ c{n}: not approved within {int(timeout)} s — the plan waits: y in c{n}'s console starts "
                         f"it ({est['turns']} turns), your words change it", "warn", n)
                return "timeout"
            if ans is None:
                return "cancel"
            t = str(ans).strip()
            m = re.match(r"^(?:(?:y|yes|ok|go|approve)\s+)?(\d{1,3})(?:\s*turns?)?$", t, re.I)
            if YES_RE.match(t) or m:
                turns = max(2, min(int(m.group(1)), 400)) if m else est["turns"]
                mem.update(n, lambda cc: (cc.update(status="working", approval={
                    "state": "approved", "turns": turns, "estimate": est["turns"], "ts": utc_now(), "round": rnd}),
                    cc["budget"].update(turns=turns, estimate=est["turns"])))
                mem.trace(n, {"k": "approval", "rk": k, "state": "approved", "turns": turns, "estimate": est["turns"]})
                self.say(f" ✔ c{n}: budget {turns} turns approved" + (f" (estimate {est['turns']})"
                                                                      if turns != est["turns"] else ""), "ok", n)
                return "approved"
            if NO_RE.match(t):
                mem.update(n, lambda cc: cc.update(status="idle", approval={
                    "state": "rejected", "turns": est["turns"], "ts": utc_now(), "round": rnd}))
                mem.trace(n, {"k": "approval", "rk": k, "state": "rejected"})
                self.say(f" ✖ c{n}: plan not approved — it stays here; type in c{n}'s console to steer it again",
                         "warn", n)
                return "rejected"
            # other words: the plan changes the way the user says, then it is presented again
            mem.steer(n, t, "plan")
            mem.update(n, lambda cc: cc.setdefault("steers", []).append({"text": t, "ts": utc_now(), "at": "plan"}))
            if not self.revise_plan(n, t):
                self.say("   (the plan could not be changed: the LLM gave no plan back; say it again, y or n)", "dim", n)
        return "rejected"

    def revise_plan(self, n: int, words: str) -> bool:
        mem = self.mem
        c = mem.card(n)
        user = "\n\n".join([f"[OBJECTIVE c{n}] {c.get('title')}\n{clip(c.get('situation'), 600)}",
                             "[PLAN]\n" + "\n".join(
                                 f" {ITEM_ICON.get(x.get('status') or 'todo', '○')} {x['k']}. {x.get('text')}"
                                 + (f" ({x.get('est')} turns)" if (x.get("status") or "todo") == "todo" else
                                    f" [{x.get('status')}]") for x in c.get("plan") or []),
                             f"[USER WORDS] {clip(words, 1500)}"])
        self.say("   ✎ changing the plan…", "dim", n)
        obj = self.ask_json(PLAN_REVISE.replace("@QMAX", str(self.qmax())), user)
        items = self.clean_items((obj or {}).get("plan") or (obj or {}).get("steps") or [])
        if not items:
            return False
        title = line1((obj or {}).get("title") or "", 90)

        def upd(cc):
            if title:
                cc["title"] = cc["objective"] = title
            kept = [x for x in cc.get("plan") or [] if (x.get("status") or "todo") != "todo"]
            for x in cc.get("plan") or []:
                if (x.get("status") or "todo") == "todo":
                    x["status"] = "dropped"
                    x["event"] = "replaced when the plan was revised"
                    kept.append(x)
            kept.sort(key=lambda x: int(x.get("k") or 0))
            nxt = max([int(x.get("k") or 0) for x in kept] or [0]) + 1
            for i, x in enumerate(items):
                kept.append({"k": nxt + i, "text": x["text"], "est": x["est"], "status": "todo", "added": utc_now(),
                             "by": "revise"})
            cc["plan"] = kept
        mem.update(n, upd)
        mem.trace(n, {"k": "revise", "words": words, "items": items})
        return True

    def clean_items(self, raw) -> List[dict]:
        """Plan steps as {"text", "est"}: est = the turns the step is expected to need (2..quota-max)."""
        if isinstance(raw, str):
            raw = [x for x in re.split(r"\n+|;\s*", raw) if x.strip()]
        out = []
        for x in raw or []:
            est = None
            if isinstance(x, dict):
                est = x.get("turns") or x.get("est") or x.get("estimate") or x.get("quota")
                x = x.get("step") or x.get("text") or x.get("title") or ""
            t = re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", str(x or "")).strip()
            m = re.search(r"\s*[(\[]~?(\d{1,2})\s*turns?[)\]]\s*$", t)
            if m and est is None:
                est, t = m.group(1), t[:m.start()].strip()
            if t:
                out.append({"text": line1(t, 160),
                            "est": max(2, min(as_int(est, self.default_quota()), self.qmax()))})
        return out[:10]

    # ----- the plan as the context level sees it
    def plan_lines(self, c: dict, detail: bool = True) -> str:
        rows = []
        for it in c.get("plan") or []:
            st = it.get("status") or "todo"
            line = f" {ITEM_ICON.get(st, '○')} {it['k']}. {it.get('text')}"
            if st == "todo" and it.get("est"):
                line += f"  [~{it['est']} turns]"
            if st != "todo":
                line += f"  [{st.replace('_', ' ')}"
                if it.get("sub"):
                    line += f" · {it['sub']}"
                if it.get("used"):
                    line += f" · {it.get('used')} turns"
                if it.get("rate") is not None:
                    line += f" · {int(it['rate']):+d}"
                line += "]"
            if detail:
                if it.get("event"):
                    line += f"\n     event: {clip(it['event'], 160)}"
                if it.get("result"):
                    line += f"\n     result: {clip(line1(it['result']), 300)}"
                if it.get("retro"):
                    line += f"\n     ✎ {clip(it['retro'], 180)}"
                if it.get("steers"):
                    line += "\n     user: " + " | ".join(clip(s, 120) for s in it["steers"][-2:])
            rows.append(line)
        return "\n".join(rows) or " (empty)"

    def item(self, c: dict, k) -> Optional[dict]:
        kk = as_int(k, -1)
        return next((x for x in c.get("plan") or [] if int(x.get("k") or 0) == kk), None)

    # ----- the journey at the context level
    def walk(self, n: int, k: int, st: dict) -> Tuple[str, dict]:
        a, mem, args = self.a, self.mem, self.args
        picks = int(getattr(args, "picks", 16) or 16)
        sched = mem.card(n).get("kind") == "scheduler"     # ====[…]: the scheduler level (xpfi_sched)
        if sched:
            picks *= 2                  # every dispatch is a pick
        last = ""
        bad = 0
        for p in range(1, picks + 1):
            if a.stopped():
                raise Cancelled()
            c = mem.card(n)
            b = c.get("budget") or {}
            left = int(b.get("turns") or 0) - int(b.get("used") or 0)
            under = bool(a.dispatch and a.dispatch.get("n") == n)   # a component its scheduler dispatched
            if under and left < 2:
                return "slice", {}      # its slice is spent: the scheduler pauses it (a timer interrupt)
            new_steers = self.drain_steers(n, None)
            a.cyc.update(level="pick", act="pick", turn=p, turns=picks, sub=None, sid="",
                         budget=f"{b.get('used')}/{b.get('turns')}")
            mem.update(n, lambda cc: cc["budget"].__setitem__("picks", p), graph=False)
            user = (self.sched.pick_prompt if sched else self.pick_prompt)(n, last, new_steers, p, picks)
            self.say(f"── {'schedule' if sched else 'pick'} {p} · budget {b.get('used')}/{b.get('turns')} turns ──",
                     "turn", n)
            act = self.ask_json((sch.SCHED_PICK if sched else PICK).replace("@QMAX", str(self.qmax())), user)
            if not act:
                bad += 1
                last = "System: your last reply was not a JSON action."
                if bad >= 3:
                    return "loop", {}
                continue
            kind = str(act.get("action") or "").strip().lower()
            if sched:                   # its own actions first (a journey's aliases make reply a done)
                kind = kind if kind in sch.SCHED_ACTIONS else sch.SCHED_ALIASES.get(kind) or PICK_ALIASES.get(kind, kind)
            else:
                kind = PICK_ALIASES.get(kind, kind)
            mem.trace(n, {"k": "pick", "rk": k, "p": p, "a": act})
            why = clip(act.get("why") or "", 200)
            if kind == "done":
                return "done", act
            if sched and kind in ("dispatch", "reply", "delve"):
                r = self.sched.act(n, k, kind, act, c, left, st)
                if isinstance(r, tuple):
                    return r
                if r is not None:
                    last, bad = r, 0
                    continue
            if kind == "delve":
                it = self.item(c, act.get("item") or act.get("k") or act.get("step"))
                if not it:
                    last = f"System: no plan item {act.get('item')!r}; items are 1..{len(c.get('plan') or [])}."
                    bad += 1
                    continue
                if it.get("status") == "done" and not act.get("again"):
                    last = (f"System: item {it['k']} is done already (result: {clip(it.get('result'), 160)}); pick "
                            'another, add one, or done. ("again":true to work on it anyway)')
                    continue
                if it.get("status") == "dropped":
                    last = f"System: item {it['k']} was dropped; revise it first, or pick another."
                    continue
                if left < 2:
                    if not b.get("extended") and not b.get("denied"):
                        last = (f"System: the approved budget is spent ({b.get('used')}/{b.get('turns')} turns): done "
                                "now, or extend ONCE (the user decides) when the rest is worth it.")
                    else:
                        return "budget", {}
                    continue
                quota = max(2, min(as_int(act.get("quota"), as_int(it.get("est"), self.default_quota())),
                                   self.qmax(), left))
                mode = str(act.get("mode") or "session").strip().lower()[:20]
                self.say(f" ⤷ delve {it['k']}. {clip(it['text'], 90)} · quota {quota} · {mode}", "act", n)
                if why:
                    self.say(f"     {why}", "reason", n)
                out = self.delve(n, int(it["k"]), quota, mode, why, k)
                st["subs"].append(out.get("id"))
                last = (f"[LAST] {out.get('id')} ({clip(it['text'], 80)}) ended: {out.get('status')} after "
                        f"{out.get('used')} turns · result: {clip(line1(out.get('result')), 400)}"
                        + (f" · retro {int(out['rate']):+d} ✎ {clip(out.get('comment'), 200)}"
                           if out.get("rate") is not None else ""))
                bad = 0
                continue
            if kind == "add":
                t = re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", line1(act.get("text") or act.get("step") or "", 160))
                if not t:
                    last = 'System: add needs "text".'
                    continue
                kk = len(c.get("plan") or []) + 1
                mem.update(n, lambda cc: cc.setdefault("plan", []).append(
                    {"k": kk, "text": t, "status": "todo", "added": utc_now(), "by": "xpfi"}))
                self.say(f" ＋ item {kk}. {clip(t, 100)}" + (f" — {why}" if why else ""), "move", n)
                last = f"[LAST] item {kk} added."
                continue
            if kind in ("revise", "drop"):
                it = self.item(c, act.get("item") or act.get("k"))
                if not it:
                    last = f"System: no plan item {act.get('item')!r}."
                    continue
                kk = int(it["k"])
                if kind == "revise":
                    t = re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", line1(act.get("text") or "", 160))
                    if not t:
                        last = 'System: revise needs "text".'
                        continue

                    def rv(cc, kk=kk, t=t):
                        x = self.item(cc, kk)
                        x["was"] = x.get("text")
                        x["text"] = t
                        if x.get("status") == "dropped":
                            x["status"] = "todo"
                    mem.update(n, rv)
                    if it.get("sub"):
                        mem.update_sub(n, kk, lambda s, t=t: s.__setitem__("item", t))
                    self.say(f" ✎ item {kk}: {clip(t, 100)}", "move", n)
                    last = f"[LAST] item {kk} revised."
                else:
                    def dr(cc, kk=kk):
                        x = self.item(cc, kk)
                        x["status"] = "dropped"
                        x["event"] = f"dropped: {why}" if why else "dropped"
                    mem.update(n, dr)
                    self.say(f" ⊖ item {kk} dropped" + (f": {why}" if why else ""), "move", n)
                    last = f"[LAST] item {kk} dropped."
                continue
            if kind == "ask":
                q = str(act.get("question") or act.get("text") or "?").strip()
                ans = self.ask_user(n, q, k)
                last = f"[USER ANSWER] {ans}" if ans else "[USER ANSWER] (none: take the most reasonable choice)"
                continue
            if kind == "extend" and under:  # the budget approval is its scheduler's: back to it
                add = max(2, min(as_int(act.get("turns"), 6), int(getattr(args, "budget", 36) or 36)))
                return "extend", {"text": f"asks for +{add} turns" + (f": {why}" if why else ""), "turns": add,
                                  "why": why}
            if kind == "extend":
                if b.get("extended") or b.get("denied"):
                    last = "System: the budget was extended (or refused) once already: done with what you have."
                    continue
                add = max(2, min(as_int(act.get("turns"), 6), int(getattr(args, "budget", 36) or 36)))
                timeout = float(getattr(args, "approve_timeout", 60) or 60)
                self.say(f" ⏩ xpfi asks for +{add} turns over the approved {b.get('turns')} ({b.get('used')} used)"
                         + (f" — {why}" if why else ""), "ask", n)
                self.say(f" ❓ y: allow · y 4: allow 4 · n: no ({int(timeout)} s; no answer = no)", "ask", n)
                ans = a.wait_user("extend", f"c{n}: +{add} turns ({b.get('used')}/{b.get('turns')} used)", n,
                                  timeout=timeout)
                t = str(ans or "").strip()
                m = re.match(r"^(?:(?:y|yes|ok|go)\s+)?(\d{1,3})(?:\s*turns?)?$", t, re.I)
                if ans != TIMEOUT and (YES_RE.match(t) or m):
                    add = max(1, min(int(m.group(1)), 400)) if m else add
                    mem.update(n, lambda cc: cc["budget"].update(turns=int(cc["budget"]["turns"]) + add,
                                                                 extended=add), graph=False)
                    mem.trace(n, {"k": "extend", "rk": k, "turns": add, "by": "you"})
                    self.say(f" ✔ budget +{add} turns (approved; the last extension)", "ok", n)
                    last = f"[LAST] the user approved +{add} turns (the last extension)."
                else:
                    mem.update(n, lambda cc: cc["budget"].update(denied=True), graph=False)
                    mem.trace(n, {"k": "extend", "rk": k, "turns": 0, "by": "timeout" if ans == TIMEOUT else "you"})
                    self.say(" ✖ no more turns" + (" (no answer in time)" if ans == TIMEOUT else ""), "warn", n)
                    last = ("System: the user did not approve more turns: done now with what you have (say what is "
                            "left in next).")
                continue
            last = f"System: unknown action {kind!r}. Use one of: {', '.join(sch.SCHED_ACTIONS if sched else PICK_ACTIONS)}."
            bad += 1
            if bad >= 4:
                return "loop", {}
        return "picks", {}

    def pick_prompt(self, n: int, last: str, new_steers: List[str], p: int, picks: int) -> str:
        c = self.mem.card(n)
        b = c.get("budget") or {}
        parts = [f"[OBJECTIVE c{n}] {c.get('title')}\n{clip(c.get('situation'), 700)}",
                 self.lineage.pinned(c),
                 f"[REQUEST] {clip((c.get('requests') or [{}])[-1].get('text'), 1200)}",
                 "[PLAN]\n" + self.plan_lines(c)]
        parts = [x for x in parts if x]
        steers = c.get("steers") or []
        if steers:
            parts.append("[STEERS] the user's words (latest last; ★ = new)\n" + "\n".join(
                f" {'★' if s.get('text') in new_steers else '-'} {clip(s.get('text'), 300)}" for s in steers[-5:]))
        am = (c.get("amended") or [])[-5:]
        if am:              # written by contexts derived from it with ====c<n>w (xpfi_lineage: in place)
            parts.append("[AMENDED] contexts derived from this one changed it (it is theirs to write: ====c<n>w)\n"
                         + "\n".join(f" ✎ {when(x.get('ts'))} {x.get('by')} → {x.get('target')}: {clip(x.get('what'), 240)}"
                                      for x in am))
        reqs = (c.get("requests") or [])[:-1][-2:]
        if reqs:
            parts.append("[EARLIER] requests of this context\n" + "\n".join(
                f" » {clip(r.get('text'), 160)} → {clip(line1(r.get('answer') or '(no answer)'), 260)}" for r in reqs))
        left = int(b.get("turns") or 0) - int(b.get("used") or 0)
        parts.append(f"[BUDGET] approved by the user: {b.get('used')}/{b.get('turns')} sub-context turns used, {left} "
                     "left" + (" (extended once already)" if b.get("extended") else " (no more: refused)" if
                               b.get("denied") else " (extend: once, the user decides)")
                     + f" · pick {p}/{picks}" + (" · LAST PICK: done now" if p == picks else ""))
        if last:
            parts.append(last)
        return "\n\n".join(parts)

    # ----- steering: the user's lines while xpfi works
    def drain_steers(self, n: int, k_item: Optional[int]) -> List[str]:
        a, mem = self.a, self.mem
        got = []
        while a.steer:
            s = a.steer.popleft()
            got.append(s)
            g = mem.steer(n, s, "steer")
            mem.update(n, lambda cc, s=s: cc.setdefault("steers", []).append(
                {"text": s, "ts": utc_now(), "at": a.cyc.get("sid") or "pick"}), graph=False)
            if k_item:
                mem.graph.edge(mem.sg(n, k_item), "STEERED", g, ts=utc_now())
        return got

    def item_steers(self, n: int, k: int, since: int = 0) -> List[str]:
        it = self.item(self.mem.card(n), k) or {}
        return list(it.get("steers") or [])[since:]

    def ask_user(self, n: int, q: str, rk: int) -> str:
        a, mem = self.a, self.mem
        mem.update(n, lambda cc: cc.__setitem__("status", "waiting"))
        self.say(f" ❓ c{n} asks: {q} ", "ask", n)
        ans = a.wait_user("ask", q, n)
        mem.update(n, lambda cc: cc.__setitem__("status", "working"))
        if ans:
            mem.steer(n, f"Q: {q}\nA: {ans}", "answer")
        mem.trace(n, {"k": "ask", "rk": rk, "q": q, "a": ans})
        return ans or ""

    # ================================================================ a sub-context
    def delve(self, n: int, k: int, quota: int, mode: str, why: str, rk: int) -> dict:
        a, mem, args = self.a, self.mem, self.args
        c = mem.card(n)
        it = self.item(c, k)
        sid = mem.sid(n, k)
        s = mem.sub(n, k)
        revisit = bool(s)
        if not s:
            s = {"id": sid, "n": n, "k": k, "item": it["text"], "objective": c.get("title"), "mode": mode,
                 "status": "active", "quota": 0, "used": 0, "extended": 0, "visits": [], "evidence": [],
                 "facts": [], "started": utc_now(), "result": "", "retro": {}}
        s["status"] = "active"
        s["mode"] = mode or s.get("mode")
        s.setdefault("visits", []).append({"ts": utc_now(), "quota": quota, "why": why, "rk": rk})
        s["quota"] = int(s.get("quota") or 0) + quota
        os.makedirs(mem.sdir(n, k), exist_ok=True)
        mem.save_sub(s)
        walk = list(c.get("walk") or [])
        if walk and walk[-1] != sid:
            pn = mem.parse_sid(walk[-1])
            if pn and mem.sub(*pn):
                mem.graph.bump(mem.sg(*pn), "NEXT", mem.sg(n, k), 1.0, "walk", last=utc_now())

        def upd(cc):
            x = self.item(cc, k)
            x["status"] = "active"
            x["sub"] = sid
            x["visits"] = int(x.get("visits") or 0) + 1
            x["quota"] = int(s["quota"])
            x["event"] = f"{'revisited' if revisit else 'delved'} {when(utc_now())} · quota {quota} · {mode}"
            cc.setdefault("walk", []).append(sid)
            cc["requests"][-1].setdefault("subs", []).append(sid)
        mem.update(n, upd)
        title = c.get("title")
        a.cyc.update(level="sub", sub=k, sid=sid, act="delve", turn=0, turns=quota)
        self.say(f" ┌─ {sid} · {clip(it['text'], 80)} · {quota} turns{' (again)' if revisit else ''} ", "title", n)
        hits = self.navigate(f"{it['text']} {title}", n, k, 5)
        self.mark_navigated(n, k, hits, 0.3, "shown")
        db_on = self.db_flavoured(it["text"], title, c.get("situation"))
        system = SUB.replace("@DB", DB_BLOCK if db_on else "").replace(
            "@PARENT", ' {"action":"parent","open":"c1.2"}                              the context this one was born from '
                       '([LINEAGE]) and ITS parents, freely: "open" a step (c1.2: its full result, facts, evidence paths, '
                       'every turn) or a context (c1) whole · "query" searches them all · no argument: the map\n'
                       ' {"action":"amend","target":"c1.2","result":"..","status":"done","fact":".."}   change a step of the '
                       'lineage (or "target":"c1" with "add":"a new step" / "fact"), only when the work proves it: a ✎ '
                       'writable parent changes for everyone; anything else is copy-on-write: your own copy changes, the '
                       'original stays\n'
            if self.lineage.parents(mem.card(n)) else "")
        ctx = self.sub_context(n, k, quota, hits, db_on, revisit)
        messages = [{"role": "system", "content": system}, {"role": "user", "content": ctx}]
        mem.trace(n, {"k": "delve", "sub": sid, "quota": quota, "mode": mode, "why": why})
        self.strace(n, k, {"k": "visit", "quota": quota, "mode": mode, "why": why, "nav": [h["gid"] for h in hits]})
        st = {"seen": {}, "extended": int(s.get("extended") or 0) > 0, "facts": [], "steer_at": len(it.get("steers") or [])}
        used, limit = 0, quota
        end, out = "turns", {}
        grace = False
        try:
            a.giveup.clear()
            while True:
                if a.stopped():
                    raise Cancelled()
                if a.giveup.is_set():       # ===gu: the user ends this step; the journey goes on
                    a.giveup.clear()
                    end, out = "gave_up", {"why": "the user gave up this step"}
                    self.say(" │   ⊘ given up by you", "warn", n)
                    break
                if used >= limit:
                    if grace:
                        break
                    grace = True        # the quota is spent: one free turn to decide (result, give_up, extend)
                turn = used + 1
                a.cyc.update(turn=min(turn, limit), turns=limit, act="think")
                for s_ in self.drain_steers(n, k) + self.item_steers(n, k, st["steer_at"]):
                    self.add_user(messages, f"[USER] {s_}")
                    self.strace(n, k, {"k": "steer", "text": s_})
                st["steer_at"] = len(self.item_steers(n, k, 0))
                left = limit - used - 1
                if grace:
                    hdr = (f"[quota spent: {used}/{limit} turns] Reply now with result, or give_up"
                           + ("." if st["extended"] else ", or extend ONCE (a final attempt) when the rest is worth it."))
                else:
                    hdr = f"[turn {turn}/{limit} · {left} left]"
                    if left == 0:
                        hdr += " LAST TURN: result now" + ("." if st["extended"] else " (or extend once).")
                    elif left == 1:
                        hdr += " Next turn is the last."
                self.add_user(messages, hdr)
                a.trim(messages, self.llm.prompt_chars(getattr(args, "max_prompt", 30000)))
                self.say(f" │ ── decide ({used}/{limit} turns spent) ──" if grace else f" │ ── turn {turn}/{limit} ──",
                         "turn", n)
                raw = a.think(messages)
                if a.stopped():
                    raise Cancelled()
                if a.giveup.is_set():       # ===gu while it thought: the action it chose does not run
                    self.strace(n, k, {"k": "turn", "turn": turn, "raw": clip(mask_text(raw), 2500), "skipped": "gave up"})
                    continue
                act = parse_json(raw)
                messages.append({"role": "assistant", "content": (raw or "").strip()[-4000:] or "{}"})
                self.strace(n, k, {"k": "turn", "turn": turn, "raw": clip(mask_text(raw), 2500)})
                if not grace:
                    used += 1
                if not act or not act.get("action"):
                    self.add_user(messages, 'System: reply with ONE JSON object with "action" (see ACTIONS).')
                    self.say(" │   (unparsable reply; asked again)", "dim", n)
                    continue
                kind = str(act["action"]).strip().lower()
                if kind in DB_OPS:
                    act = dict(act, op=kind)
                    kind = "db"
                kind = SUB_ALIASES.get(kind, kind)
                if kind not in SUB_ACTIONS:
                    self.add_user(messages, f"System: unknown action {kind!r}. Use one of: {', '.join(SUB_ACTIONS)}.")
                    self.say(f" │   (unknown action {kind}; told the list)", "dim", n)
                    continue
                if grace and kind not in ("result", "give_up", "extend"):
                    self.say(" │   (quota spent: no more actions)", "dim", n)
                    break
                sig = json.dumps({x: v for x, v in act.items() if x not in ("why", "reason")}, sort_keys=True,
                                 ensure_ascii=False, default=str)
                if kind not in ("ask", "result", "give_up", "extend") and sig in st["seen"]:
                    st["seen"][sig] += 1
                    self.say(f" │   ↻ {kind} again: told to use the result it has", "dim", n)
                    self.add_user(messages, "System: you did exactly this already; its result is above. Use it: "
                                            "another action, or result.")
                    if st["seen"][sig] >= 3:
                        end = "loop"
                        break
                    continue
                st["seen"][sig] = 1
                a.cyc["act"] = kind
                self.show(n, kind, act)
                if kind == "result":
                    end, out = "result", act
                    break
                if kind == "give_up":
                    end, out = "gave_up", act
                    break
                if kind == "extend":
                    if st["extended"]:
                        self.add_user(messages, "System: this step was extended once already (the final attempt): "
                                                "result or give_up now.")
                        self.say(" │   (extended once already)", "dim", n)
                        if grace:
                            break
                        continue
                    b = mem.card(n).get("budget") or {}
                    room = int(b.get("turns") or 0) - int(b.get("used") or 0) - used
                    add = max(1, min(as_int(act.get("turns"), 3), int(getattr(args, "extend", 6) or 6)))
                    if room < 1:
                        self.add_user(messages, "System: the journey's budget has no turns left: result now.")
                        continue
                    add = min(add, room)
                    st["extended"] = True
                    limit += add
                    grace = False
                    mem.update_sub(n, k, lambda s_: s_.update(extended=add, quota=int(s_.get("quota") or 0) + add))
                    self.say(f" │ ⏩ {sid} extended once: +{add} turns — {clip(act.get('why'), 160)}", "warn", n)
                    self.strace(n, k, {"k": "extend", "turns": add, "why": act.get("why")})
                    self.add_user(messages, f"[EXTENDED +{add} turns: the final attempt; no more extensions]")
                    continue
                if kind == "ask":
                    q = str(act.get("question") or act.get("text") or "?").strip()
                    ans = self.ask_user(n, q, rk)
                    result = f"[USER ANSWER] {ans}" if ans else \
                        "[USER ANSWER] (none: take the most reasonable choice and say which)"
                else:
                    try:
                        self.secret = False
                        result = self.act(n, k, kind, act, st)
                    except Cancelled:
                        raise
                    except PermissionError:
                        result = "System: denied: the user did not approve it. Do without it, or ask."
                    except Exception as e:  # noqa: BLE001
                        result = f"Error: {type(e).__name__}: {line1(e, 400)}"
                        if getattr(args, "debug", False):
                            self.say(traceback.format_exc(), "dim", n)
                    first = result.split("\n", 1)[0]
                    badr = result.startswith(("Error", "System: denied"))
                    self.say(f" │     → {clip(first, 200)}" + (f"  (+{result.count(chr(10))} lines)" if "\n" in result
                                                              else ""), "err" if badr else "ok", n)
                # a pocket note's text reaches the LLM, never the trace (it may hold secrets); the rest is masked
                self.strace(n, k, {"k": "act", "turn": turn, "a": act,
                                   "r": f"(pocket text, not kept: {len(result)} chars)" if self.secret
                                   else clip(mask_text(result), 2500)})
                self.secret = False
                self.add_user(messages, f"[RESULT of {kind}]\n{result}")
        except Cancelled:
            end = "cut"
        if end in ("turns", "loop"):
            out = self.wrap_sub(n, k, messages) or {}
            if out:
                end = "result"
        return self.close_sub(n, k, end, out, used, st, rk)

    @staticmethod
    def add_user(messages: List[dict], text: str):
        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"] += "\n\n" + text
        else:
            messages.append({"role": "user", "content": text})

    def in_pocket(self, path: str) -> bool:
        root = os.path.realpath(os.path.join(self.mem.home, self.base.core.POCKET_DIR))
        try:
            return os.path.realpath(path).startswith(root + os.sep)
        except (OSError, ValueError):
            return False

    def strace(self, n: int, k: int, rec: dict):
        dg.append_jsonl(os.path.join(self.mem.sdir(n, k), "trace.jsonl"), {"ts": utc_now(), **rec})

    def show(self, n: int, kind: str, act: dict):
        bits = []
        for key in ("op", "conn", "name", "path", "url", "topic", "object", "target", "outcome"):
            if act.get(key) not in (None, "", []):
                bits.append(f"{key}={clip(act[key], 60)}")
        for key in ("cmd", "q", "query", "grep", "text", "question"):
            if act.get(key):
                bits.append(clip(line1(mask_text(act[key])), 160))
                break
        self.say(f" │   ⚙ {kind} {' '.join(bits)}".rstrip(), "act", n)
        why = act.get("why") or act.get("reason")
        if why:
            self.say(f" │     {clip(why, 200)}", "reason", n)

    def sub_context(self, n: int, k: int, quota: int, hits: List[dict], db_on: bool, revisit: bool) -> str:
        mem = self.mem
        c = mem.card(n)
        it = self.item(c, k)
        s = mem.sub(n, k)
        parts = [self.environment(n),
                 f"[OBJECTIVE c{n}] {c.get('title')}\n{clip(c.get('situation'), 500)}",
                 "[PLAN] (where this step sits)\n" + "\n".join(
                     f" {'→' if int(x['k']) == k else ITEM_ICON.get(x.get('status') or 'todo', '○')} {x['k']}. "
                     f"{clip(x.get('text'), 100)}" + (f" — {clip(line1(x.get('result')), 120)}" if x.get("result") and
                                                      int(x['k']) != k else "") for x in c.get("plan") or []),
                 f"[SUB {mem.sid(n, k)}] {it['text']}\nmode {s.get('mode') or 'session'} · quota {quota} turns"
                 f" · your files: {short_path(mem.files_dir(n, k))}"]
        if self.lineage.parents(c):
            parts.insert(2, self.lineage.pinned(c))
            near = self.lineage.for_step(c, str(it.get("text") or ""))
            if near:
                parts.append(near)
        if revisit:
            vis = s.get("visits") or []
            parts.append(f"[EARLIER VISITS] {len(vis) - 1} before: last result ({s.get('status')}): "
                         f"{clip(line1(s.get('result')), 500)}" + (f"\n✎ {s['retro'].get('comment')}" if
                                                                     (s.get("retro") or {}).get("comment") else ""))
            ev = s.get("evidence") or []
            if ev:
                parts.append("[EVIDENCE] files of earlier visits\n" + "\n".join(
                    f" - e{e.get('e')} {e.get('action')}: {short_path(e.get('path'))} ({human(e.get('bytes'))}, "
                    f"{e.get('lines')} lines) {clip(e.get('what'), 80)}" for e in ev[-8:]))
        dirs = [f" - {x['sub']} ({int(x['rate']):+d}): {clip(x['retro'], 180)}" for x in c.get("plan") or []
                if x.get("retro") and x.get("rate") is not None and int(x["k"]) != k]
        if dirs:
            parts.append("[DIRECTIVES] retro comments of this journey's steps\n" + "\n".join(dirs[-5:]))
        nav = self.nav_text(hits)
        if nav:
            parts.append(nav)
        steers = [s_.get("text") for s_ in (c.get("steers") or [])[-3:]]
        if steers or it.get("steers"):
            parts.append("[STEERS] the user's words\n" + "\n".join(f" - {clip(x, 240)}" for x in
                                                                   (it.get("steers") or [])[-3:] + steers))
        parts.append(self.pocket_text(10))
        parts.append(self.equipment_text(db_on))
        rs = self.res.text(f"{it['text']} {c.get('title') or ''}", 5)
        if rs:
            parts.append(rs)
        if db_on and self.a.conns:
            try:
                parts.append(self.a.focus_text(n))
            except Exception:  # noqa: BLE001
                pass
        text = "\n\n".join(parts)
        lim = max(2500, self.llm.prompt_chars(getattr(self.args, "max_prompt", 30000)) - len(SUB) - 3000)
        return text if len(text) <= lim else text[:lim] + " …(cut)"

    def wrap_sub(self, n: int, k: int, messages: List[dict]) -> dict:
        if self.a.stopped():
            return {}
        msgs = [dict(m) for m in messages]
        self.add_user(msgs, 'System: the turns are spent. Reply ONLY with {"action":"result","outcome":"partial|done|'
                            'dead_end|failed","text":"what came out, with numbers and paths","facts":[".."]}.')
        self.a.trim(msgs, self.llm.prompt_chars(getattr(self.args, "max_prompt", 30000)))
        self.say(" │   ✎ wrapping up (turns spent)", "dim", n)
        try:
            raw = self.llm.chat(msgs, stop=self.a.stopped, think=False, max_tokens=700)
        except Exception:  # noqa: BLE001
            return {}
        act = parse_json(raw) or {}
        return act if act.get("action") in ("result", "done", "give_up") else {}

    def close_sub(self, n: int, k: int, end: str, out: dict, used: int, st: dict, rk: int) -> dict:
        a, mem = self.a, self.mem
        sid = mem.sid(n, k)
        if end == "result":
            status = str(out.get("outcome") or out.get("status") or "done").strip().lower().replace(" ", "_")
            status = {"success": "done", "ok": "done", "complete": "done", "fail": "failed", "dead": "dead_end",
                      "deadend": "dead_end", "incomplete": "partial"}.get(status, status)
            if status not in OUTCOMES:
                status = "done"
        else:
            status = {"gave_up": "gave_up", "cut": "cut", "loop": "turns"}.get(end, "turns")
        text = str(out.get("text") or out.get("result") or out.get("why") or "").strip()
        if not text:
            text = {"turns": "the turns ran out before a result", "cut": "stopped by the user",
                    "gave_up": "gave up"}.get(status, "no result")
        facts = out.get("facts") or []
        if isinstance(facts, str):
            facts = [facts]
        fgids = []
        for f in facts[:8]:
            if isinstance(f, dict):
                f = f.get("text") or json.dumps(f, ensure_ascii=False)
            f = str(f or "").strip()
            if f:
                g = mem.fact(f, "fact", n=n)
                mem.graph.edge(mem.sg(n, k), "FOUND", g, ts=utc_now())
                fgids.append(g)
        lesson = str(out.get("lesson") or "").strip()
        if status in ("gave_up", "dead_end", "failed") and (lesson or text):
            g = mem.fact(f"{sid} ({status.replace('_', ' ')}): {lesson or text}", "lesson", n=n)
            mem.graph.edge(mem.sg(n, k), "LEARNED", g, ts=utc_now())
            fgids.append(g)
        mem.update(n, lambda cc: cc["budget"].__setitem__("used", int(cc["budget"].get("used") or 0) + used),
                   graph=False)
        retro = {}
        if status != "cut" and not a.stopped():
            try:
                retro = self.retro(n, k, status, text, used)
            except Cancelled:
                retro = {}
            except Exception:  # noqa: BLE001
                retro = {}

        def us(s):
            s["status"] = status
            s["used"] = int(s.get("used") or 0) + used
            s["result"] = clip(text, 2000)
            s["facts"] = list(dict.fromkeys((s.get("facts") or []) + fgids))
            s["ended"] = utc_now()
            if retro:
                s["retro"] = retro
            (s.get("visits") or [{}])[-1].update(used=used, end=status, ended=utc_now())
        s = mem.update_sub(n, k, us)

        def ui(cc):
            x = self.item(cc, k)
            x["status"] = status
            x["used"] = int(s.get("used") or 0)
            x["quota"] = int(s.get("quota") or 0)
            x["result"] = clip(text, 600)
            x["event"] = f"{status.replace('_', ' ')} {when(utc_now())} · {used} turns" + \
                (f" (+{s.get('extended')} extended)" if s.get("extended") else "")
            if retro:
                x["rate"] = retro.get("rate")
                x["retro"] = retro.get("comment")
        mem.update(n, ui)
        if retro.get("rate") == 1:     # the points that guided a +1 step guided well
            for (t, g2), _ in list(mem.graph.m.out.get(mem.sg(n, k), {}).items()):
                if t == "NAVIGATED":
                    mem.graph.bump(mem.sg(n, k), "NAVIGATED", g2, 0.5, "helped", last=utc_now())
        hl = "ok" if status == "done" else "warn" if status in ("partial", "turns", "cut") else "err"
        self.say(f" └─ {sid} {ITEM_ICON.get(status, '·')} {status.replace('_', ' ')} · {used} turns"
                 + (f" · retro {int(retro['rate']):+d}" if retro.get("rate") is not None else "")
                 + f" · {len(s.get('evidence') or [])} evidence", hl, n)
        self.say(f"     ↳ {clip(line1(text), 300)}", "say", n)
        if retro.get("comment"):
            self.say(f"     ✎ {clip(retro['comment'], 200)}", "move", n)
        self.strace(n, k, {"k": "end", "status": status, "used": used, "result": clip(text, 2000), "retro": retro})
        mem.trace(n, {"k": "sub", "rk": rk, "sub": sid, "status": status, "used": used, "result": clip(text, 600),
                      "retro": retro})
        a.cyc.update(level="pick", sub=None, sid="")
        return {"id": sid, "status": status, "used": used, "result": text, "rate": retro.get("rate"),
                "comment": retro.get("comment")}

    def retro(self, n: int, k: int, status: str, text: str, used: int) -> dict:
        mem = self.mem
        c = mem.card(n)
        s = mem.sub(n, k)
        self.a.cyc.update(act="retro")
        ev = s.get("evidence") or []
        user = (f"[OBJECTIVE] {c.get('title')}\n\n[PLAN]\n" + self.plan_lines(c, detail=False) +
                f"\n\n[STEP {s.get('id')}] {s.get('item')}\noutcome: {status} after {used} turns"
                f" (quota {s.get('quota')}{', extended once' if s.get('extended') else ''})\nresult: {clip(text, 1200)}"
                + (f"\nevidence: {len(ev)} files ({', '.join(os.path.basename(str(e.get('path'))) for e in ev[-5:])})"
                   if ev else ""))
        obj = self.ask_json(RETRO, user, max_tokens=300, think=False) or {}
        rate = obj.get("rate", obj.get("score"))
        try:
            rate = max(-1, min(1, int(round(float(str(rate).replace("+", ""))))))
        except (TypeError, ValueError):
            rate = 1 if status == "done" else -1 if status in ("dead_end", "failed", "gave_up") else 0
        comment = clip(line1(obj.get("comment") or obj.get("directive") or ""), 200)
        return {"rate": rate, "comment": comment, "ts": utc_now()}

    # ================================================================ the end of a dispatch
    def finish(self, n: int, k: int, end: str, out: dict, st: dict):
        a, mem = self.a, self.mem
        d = a.dispatch if a.dispatch and a.dispatch.get("n") == n else None   # a component: back to its scheduler
        text = str(out.get("text") or out.get("answer") or "").strip()
        nxt = str(out.get("next") or "").strip()
        if nxt.lower() in ("n/a", "-", "null", "none", "") or re.match(r"^(nothing|no (further|more|other)\b)", nxt,
                                                                         re.I):
            nxt = ""
        if not text and end in ("picks", "loop", "budget") and not a.stopped():
            text = self.wrap_journey(n)
            if text:
                end = "done"
        if not text:
            text = {"picks": "ran out of picks before done", "loop": "kept repeating itself",
                    "budget": "the budget ran out", "cancel": "stopped by the user",
                    "timeout": "the plan waits for your approval (y in this console starts it)",
                    "rejected": "the plan was not approved",
                    "llm": f"the LLM stopped answering ({clip(out.get('text'), 100)})",
                    "slice": f"its slice is spent: paused by its scheduler c{(d or {}).get('s')}",
                    "paused": f"paused: the user speaks to its scheduler c{(d or {}).get('s')}"}.get(end, "no answer")
            if d and end == "cancel":
                text = "cancelled by the user: " + ("its scheduler stops too" if a.cancel.is_set() else
                                                    "its scheduler goes on")
            subs = st.get("subs") or []
            if subs:
                text += " — sub-contexts so far: " + ", ".join(subs[-8:])

        def upd(cc):
            req = (cc.get("requests") or [{}])[-1]
            req.update(answer=clip(text, 3000), end=end, ended=utc_now())
            if end == "extend":
                req["asks"] = {"turns": out.get("turns"), "why": out.get("why")}
            cc["next"] = nxt
            cc["answer"] = clip(text, 3000)
            cc["status"] = "paused" if end in ("cancel", "llm", "error", "slice", "extend", "paused") else \
                "done" if end == "done" else "waiting" if end == "timeout" else "idle"
            for x in cc.get("plan") or []:
                if x.get("status") == "active":
                    x["status"] = "cut"
        mem.update(n, upd)
        mem.trace(n, {"k": "end", "rk": k, "end": end, "answer": text, "next": nxt})
        ev_id = (mem.card(n) or {}).get("event")
        ev = self.base.event(ev_id) if ev_id else None
        if ev and ev.get("c") == n:     # the event that dispatched this journey: what came of it
            self.base.save_event(dict(ev, status="done" if end == "done" else "waiting" if end == "timeout" else "ended",
                                      end=end, answer=clip(text, 600), ended=utc_now()))
        if end == "done":
            self.say(f" ◆ c{n}: ", "answer_head", n)     # as before, on XPFI's blue background
            for ln in text.split("\n"):
                self.say(f"   {ln}", "answer", n)
        elif end not in ("timeout", "rejected"):        # approve() said it already
            self.say(f"   ◇ c{n} ({end}): {clip(text, 600)}", "warn", n)
        if nxt:
            self.say(f"   ➜ next: {clip(nxt, 300)}", "move", n)
        if d:
            self.say(f" ⇠ c{n} {sch.SIGNAL_TEXT.get(end, end)}: back to its scheduler c{d['s']} · {when(utc_now())}",
                     "move", n)
        elif end == "cancel":
            self.say(f"⏸ c{n} paused: type to continue it", "warn", n)
        elif end != "llm":
            self.say(f" ⌂ back at base · {when(utc_now())}", "dim", n)
            try:
                a.mag_safe(n, f"{text} {nxt}", "end", 1.0, [])
            except Exception:  # noqa: BLE001
                pass
        if not d:
            mem.state["at"] = "base"
            mem.save_state()
        title = mem.card(n).get("title") or ""
        a.on_cop({"ts": utc_now(), "kind": "journey" if end == "done" else "event",
                  "title": f"{'◆' if end == 'done' else '◇'} c{n} {end}: {clip(title, 120)} · "
                           + (f"back to its scheduler c{d['s']}" if d else "back at base"),
                  "text": clip(text, 600)})
        if not d and end not in ("cancel", "llm") and not a.stopped() and self.res.unclassified():
            try:
                self.classify_resources()
            except Exception as e:  # noqa: BLE001
                self.say(f"   (resources not classified: {line1(e, 120)})", "dim", n)
        keep = max(2, int(getattr(self.args, "keep_requests", 6) or 6))
        if len(mem.card(n).get("requests") or []) > keep + 2:
            a.compact(n, keep)

    def wrap_journey(self, n: int) -> str:
        c = self.mem.card(n)
        user = (f"[OBJECTIVE] {c.get('title')}\n\n[PLAN]\n{self.plan_lines(c)}\n\nSystem: the journey ends here. "
                'Reply ONLY with {"action":"done","text":"the answer for the user: what was found or done, with numbers '
                'and paths; what was not done and why","next":".."}')
        try:
            obj = self.ask_json(PICK.replace("@QMAX", str(self.qmax())), user, max_tokens=700, think=False) or {}
        except Exception:  # noqa: BLE001
            return ""
        nxt = str(obj.get("next") or "").strip()
        if nxt:
            self.mem.update(n, lambda cc: cc.__setitem__("next", nxt), graph=False)
        return str(obj.get("text") or "").strip()

    # ================================================================ evidence: every action leaves a file
    def evidence(self, n: int, k: int, action: str, text: str, what: str = "", ext: str = ".txt", ok: bool = True,
                 path: str = "", **extra) -> dict:
        """Write (or point at) an action's whole output; the sub-context's evidence list and the graph keep it."""
        mem = self.mem
        s = mem.sub(n, k)
        e = max([int(x.get("e") or 0) for x in s.get("evidence") or []] or [0]) + 1
        if not path:
            path = os.path.join(mem.files_dir(n, k), f"e{e}-{action}-{slug(what)}{ext}")
            dg.atomic_write(path, text)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = len(text.encode("utf-8", "replace"))
        lines = extra.pop("nlines", None)
        if lines is None:
            lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        rec = {"e": e, "action": action, "path": path, "bytes": size, "lines": lines, "what": clip(mask_text(what), 200),
               "ok": ok, "ts": utc_now(), **extra}
        mem.update_sub(n, k, lambda s_: s_.setdefault("evidence", []).append(rec))
        g = f"{mem.sg(n, k)}:e{e}"
        mem.graph.node("evidence", g, path=path, action=action, bytes=size, lines=lines, ok=ok, space=mem.space,
                       what=clip(what, 300), sub=mem.sid(n, k))
        mem.graph.edge(mem.sg(n, k), "EVIDENCE", g, ts=utc_now())
        return rec

    def attach(self, text: str, rec: dict, head: str = "", tail: Optional[List[str]] = None) -> str:
        """What the LLM gets of an output: all of it when it fits (about half the context), else its path and a
        preview to peek from (tail: the file's real last lines, when text is only its beginning)."""
        cap = self.inline_cap()
        p = short_path(rec.get("path"))
        if len(text) <= cap and not tail:
            return (head + "\n" if head else "") + (text if text.strip() else "(no output)") + f"\n(evidence e{rec['e']}: {p})"
        lines = text.split("\n")
        nh, nt = 30, 8
        top = [clip(ln, 300) for ln in lines[:nh]]
        if tail:
            bot = [clip(ln, 300) for ln in tail[-nt:]]
        else:
            bot = [clip(ln, 300) for ln in lines[-nt:]] if len(lines) > nh + nt else []
        total = rec.get("lines") or len(lines)
        return ((head + "\n" if head else "") +
                f"[output too big to attach: {total} lines, {human(rec['bytes'])} → {p}] its first {len(top)}"
                + (f" and last {len(bot)}" if bot else "") + " lines; peek at the rest (from/lines, grep, tail):\n"
                + "\n".join(top) + ("\n   ⋯\n" + "\n".join(bot) if bot else ""))

    def show_data(self, n: int, k: int, text: str, what: str, query: str, rec: dict, ms: float = None,
                  error: bool = False):
        """The output in TAPE too (its first lines; the file holds all); at base (n = 0): in the COP."""
        lines = text.split("\n")
        if not n:
            self.a.on_cop({"ts": utc_now(), "kind": "error" if error else "data", "title": f"⚙ {what} {clip(query, 160)}",
                           "text": "\n".join(lines[:60]), "path": rec.get("path"), "ms": ms,
                           "note": f"e{rec['e']} → {short_path(rec['path'])} ({human(rec['bytes'])}, {rec['lines']} lines)"})
            return
        shown = "\n".join(lines[:200])
        note = f"{mem_sid(n, k)} · e{rec['e']} → {short_path(rec['path'])} ({human(rec['bytes'])}, {rec['lines']} lines)"
        res = {"kind": "error" if error else "text", "text": shown, "error": shown if error else None,
               "ms": ms, "note": note, "sub": mem_sid(n, k)}
        res = {kk: v for kk, v in res.items() if v is not None}
        try:
            self.a.keep(n, res, "", query, what, "xpfi")
        except Exception:  # noqa: BLE001
            pass

    # ================================================================ the actions of a sub-context
    def act(self, n: int, k: int, kind: str, act: dict, st: dict) -> str:
        fn = getattr(self, f"do_{kind}", None)
        if fn is None:
            return f"Error: unknown action {kind}"
        return fn(n, k, act, st)

    # ----- shell
    def allowed_shell(self, n: int, cmd: str, level: str, why: str, what: str = "shell") -> bool:
        a = self.a
        a.tl.approval = ""
        if level == "read":
            a.tl.approval = "read"
            return True
        head = shell_head(cmd)
        trusted = set((self.mem.state.get("trusted") or {}).get("shell") or [])
        if level == "write":
            for ok, how in ((a.auto_yes, "auto (===y)"), (head in trusted, "trusted (always)"),
                            (("shell", cmd) in a.session_ok, "approved earlier this session")):
                if ok:
                    a.tl.approval = how
                    return True
        if level == "danger" and getattr(self.args, "yes_danger", False):
            a.tl.approval = "--yes-danger"
            return True
        tag = "⛔ DESTRUCTIVE" if level == "danger" else "⚠ write"
        self.say(f"{tag} ({why}): {clip(mask_text(cmd), 500)}", "ask", n)
        self.say("   [y]es / [n]o" + (f" / [a]lways ({head})" if level == "write" else ""), "ask", n)
        ans = (a.wait_user("approve", f"{what}: {clip(line1(mask_text(cmd)), 200)}", n) or "").strip().lower()
        if ans in ("a", "always") and level == "write":
            self.mem.state.setdefault("trusted", {}).setdefault("shell", []).append(head)
            self.mem.save_state()
            a.tl.approval = "user: always"
            return True
        if ans in ("y", "yes", "ok", "sure"):
            a.session_ok.add(("shell", cmd))
            a.tl.approval = "user: yes"
            return True
        a.tl.approval = "user: no"
        return False

    def run_shell(self, n: int, cmd: str, cwd: str, timeout: float, out_path: str) -> Tuple[int, float, bool]:
        """Run cmd (bash -c) with its output streamed to out_path; returns (code, ms, timed_out). <C-c> kills it.
        It has no terminal (its own session: a password prompt on /dev/tty fails at once instead of grabbing the
        user's screen), but its stdin is open: when its output stalls on a question (--input-wait s), the user's
        typed answer goes in (time spent waiting for it does not count against the timeout); ===ty / ===eof feed
        it at any time."""
        t0 = time.time()
        env = dict(os.environ)
        env.setdefault("TERM", "dumb")
        env["PAGER"] = "cat"
        env["GIT_PAGER"] = "cat"
        cap = int(getattr(self.args, "shell_max_bytes", 64 << 20) or (64 << 20))
        stall = max(0.3, float(getattr(self.args, "input_wait", 2.0) or 2.0))
        timed_out, waited = False, 0.0
        with open(out_path, "wb") as out:
            p = subprocess.Popen(["bash", "-c", cmd], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, start_new_session=True)
            live = {"p": p, "n": n, "cmd": cmd, "lock": threading.Lock(), "out": out, "total": 0, "last": time.time(),
                    "tail": b"", "closed": False}
            self.lives[n] = live

            def pump():
                while True:
                    chunk = p.stdout.read1(65536)       # what there is: a prompt comes without a newline
                    if not chunk:
                        break
                    with live["lock"]:
                        if live["total"] < cap:
                            out.write(chunk[:cap - live["total"]])
                            out.flush()
                        live["total"] += len(chunk)
                        live["tail"] = (live["tail"] + chunk)[-600:]
                        live["last"] = time.time()

            th = threading.Thread(target=pump, daemon=True)
            th.start()
            asked = -1
            try:
                while p.poll() is None:
                    if self.a.stopped() or time.time() - t0 - waited > timeout:
                        timed_out = not self.a.stopped()
                        break
                    if not live["closed"] and live["total"] != asked and time.time() - live["last"] >= stall:
                        tail = live["tail"].decode("utf-8", "replace").replace("\r", "")
                        line = tail.rstrip("\n").rsplit("\n", 1)[-1].strip()
                        # a question: a prompt-like line with no newline after it, or an explicit y/n one
                        if line and ((not tail.endswith("\n") and PROMPT_RE.search(line)) or YN_RE.search(line)):
                            asked = live["total"]
                            w0 = time.time()
                            self.ask_input(n, cmd, line, live)
                            waited += time.time() - w0
                            live["last"] = time.time()
                            continue
                    time.sleep(0.05)
            finally:
                if p.poll() is None:
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(p.pid, sig)
                        except (OSError, AttributeError):
                            try:
                                p.kill()
                            except OSError:
                                pass
                        try:
                            p.wait(2)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                th.join(3)
                self.lives.pop(n, None)
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass
            if live["total"] > cap:
                out.write(f"\n…(output cut at {human(cap)} of {human(live['total'])})\n".encode())
        if self.a.stopped():
            raise Cancelled()
        return (p.returncode if p.returncode is not None else -9), (time.time() - t0) * 1000, timed_out

    def ask_input(self, n: int, cmd: str, line: str, live: dict):
        """The command's output stalled on a question: the user types the answer in INPUT (a secret one is
        never shown, logged or kept: the output gets a marker instead)."""
        secret = bool(ASK_SECRET_RE.search(line))
        wait = float(getattr(self.args, "input_timeout", 300) or 300)
        self.say(f" │   {'🔒' if secret else '⌨'} its command asks: {clip(mask_text(line), 200)}", "ask", n)
        self.say(" │     type the answer in INPUT" + (" (hidden: i opens a hidden input)" if secret else "")
                 + " · ^D closes its input · ===x stops it", "dim", n)
        stop, seen = threading.Event(), live["total"]

        def watch():          # it went on by itself (more output, or it ended): it was not waiting for an answer
            while not stop.wait(0.3):
                if live["p"].poll() is not None or live["total"] != seen:
                    p = self.a.pending
                    if p and p.get("live") is live:
                        self.a.answer(GONE)
                    return

        th = threading.Thread(target=watch, daemon=True)
        th.start()
        try:
            ans = self.a.wait_user("secret" if secret else "input", f"{clip(line1(mask_text(cmd)), 80)} asks: "
                                                                    f"{clip(mask_text(line), 160)}", n, timeout=wait,
                                   live=live)
        finally:
            stop.set()
        if ans == GONE:
            self.say(" │     (it went on by itself: no answer needed)", "dim", n)
        elif ans == TIMEOUT:
            self.feed(live, None, f"⟨no answer within {int(wait)} s: its input was closed⟩")
        elif ans is None or EOF_RE.match(ans):
            self.feed(live, None, "⟨you closed its input (EOF)⟩")
        else:
            self.feed(live, ans, "⟨hidden answer typed (not kept)⟩" if secret else f"⟨you typed: {ans}⟩")

    def feed(self, live: dict, text: Optional[str], mark: str):
        """text + newline into the command's stdin (None: close it); the output file gets mark instead of the text."""
        with live["lock"]:
            try:
                live["out"].write(("\n" + mark + "\n").encode())
                live["out"].flush()
            except (OSError, ValueError):
                pass
            try:
                if text is None:
                    live["p"].stdin.close()
                    live["closed"] = True
                else:
                    live["p"].stdin.write((text + "\n").encode())
                    live["p"].stdin.flush()
            except (OSError, ValueError):
                live["closed"] = True

    def live_input(self, n: int, text: Optional[str]) -> str:
        """===ty <text> / ===eof: into the stdin of the command running in context n (0: base), unasked."""
        live = self.lives.get(n)
        if not live or live["p"].poll() is not None:
            return "no command is running there"
        if live["closed"]:
            return "its input is closed already"
        self.feed(live, text, "⟨you closed its input (EOF)⟩" if text is None else f"⟨you typed: {text}⟩")
        return "its input is closed (EOF)" if text is None else "sent to its input"

    def do_shell(self, n: int, k: int, act: dict, st: dict, what: str = "shell") -> str:
        cmd = str(act.get("cmd") or act.get("command") or act.get("q") or "").strip()
        if not cmd:
            return 'Error: shell needs "cmd"'
        cwd = os.path.expanduser(str(act.get("cwd") or "")) or self.card_cwd(n)
        if not os.path.isdir(cwd):
            return f"Error: no folder {cwd}"
        reason = self.handoff_reason(cmd)
        if reason:
            return self.handoff(n, k, cmd, str(act.get("name") or slug(cmd, 24)), str(act.get("why") or ""), reason)
        level, why = classify_shell(cmd)
        if not self.allowed_shell(n, cmd, level, why, what):
            self.mem.audit(who="xpfi", c=n, op="shell", target=short_path(cwd), text=mask_text(cmd), level=level,
                           approval="user: no", ok=False)
            raise PermissionError("denied")
        timeout = max(1.0, min(float(act.get("timeout") or getattr(self.args, "shell_timeout", 120) or 120),
                               float(getattr(self.args, "shell_timeout_max", 1800) or 1800)))
        s = self.mem.sub(n, k)
        e = max([int(x.get("e") or 0) for x in s.get("evidence") or []] or [0]) + 1
        path = os.path.join(self.mem.files_dir(n, k), f"e{e}-{what.split()[0]}-{slug(cmd)}.log")
        code, ms, timed_out = self.run_shell(n, cmd, cwd, timeout, path)
        text, nlines, tail = read_output(path, self.inline_cap() * 4 + 65536)
        ok = code == 0 and not timed_out
        self.mem.audit(who="xpfi", c=n, op="shell", target=short_path(cwd), text=mask_text(cmd), level=level,
                       approval=self.a.approval(), ok=ok, ms=round(ms, 1),
                       error="" if ok else ("timeout" if timed_out else f"exit {code}"))
        rec = self.evidence(n, k, what.split()[0], text, cmd, ok=ok, path=path, exit=code, ms=round(ms, 1),
                            cwd=short_path(cwd), timeout=timed_out or None, nlines=nlines)
        self.note_uris(n, k, cmd, what.split()[0], ok, f"exit {code}")
        self.show_data(n, k, text, what, cmd, rec, ms, error=not ok and not text.strip())
        head = f"exit {code}{' (timed out after ' + str(int(timeout)) + ' s)' if timed_out else ''} · {ms:.0f} ms · " \
               f"{rec['lines']} lines"
        return self.attach(text, rec, head, tail)

    # ----- a script the user runs (privilege, long, messy quoting); xpfi reads the log it writes
    def handoff_reason(self, cmd: str) -> str:
        if PRIV_RE.search(cmd):
            return "it needs privilege"
        lines = cmd.count("\n") + 1
        if lines >= int(getattr(self.args, "handoff_lines", 12) or 12):
            return f"a long script ({lines} lines)"
        if len(cmd) >= int(getattr(self.args, "handoff_chars", 1500) or 1500):
            return f"a long command ({len(cmd)} chars)"
        if cmd.count("'\"'\"'") + cmd.count('\\\\"') + cmd.count("\\'") + cmd.count('\\\\\\') >= 3:
            return "its quoting is messy"
        return ""

    def do_script(self, n: int, k: int, act: dict, st: dict) -> str:
        body = str(act.get("text") or act.get("script") or act.get("cmd") or act.get("body") or "").strip()
        if not body:
            return 'Error: script needs "text" (the script itself)'
        why = str(act.get("why") or act.get("reason") or "")
        reason = "it needs privilege" if PRIV_RE.search(body) else (why or "a script for you to run")
        return self.handoff(n, k, body, str(act.get("name") or "script"), why if why != reason else "", reason)

    def handoff(self, n: int, k: int, body: str, name: str, why: str, reason: str) -> str:
        """Write the script down (it logs itself), show it, and ask the user to run it in their own terminal; the
        log's end marker (or y) brings its output back. r: xpfi runs it here (never when it needs privilege)."""
        a, mem = self.a, self.mem
        priv = bool(PRIV_RE.search(body))
        name = slug(name, 40) or "script"
        d = mem.files_dir(n, k)
        path = os.path.join(d, f"{name}.sh")
        i = 1
        while os.path.exists(path):
            i += 1
            path = os.path.join(d, f"{name}-{i}.sh")
        log = path[:-3] + ".log"
        run = f"bash {shlex.quote(path)}"
        inner = ""
        lines = body.split("\n")
        if lines and lines[0].startswith("#!"):
            interp = lines[0][2:].strip()
            if re.search(r"(^|/)(env\s+)?(ba|z|k|da)?sh\b", interp):
                body = "\n".join(lines[1:])          # a shell script: it goes under the head as is
            else:                                    # another language: its file, run by the head
                inner = path[:-3] + ".body"
                dg.atomic_write(inner, body + "\n")
                body = f"{interp} {shlex.quote(inner)} \"$@\""
        sid = mem.sid(n, k) if n else "base"
        head = (HANDOFF_HEAD.replace("@SID", sid).replace("@NAME", name).replace("@TS", utc_now())
                .replace("@WHY", line1(reason + (f"; {why}" if why else ""), 200)).replace("@RUN", run)
                .replace("@LOGSHOW", short_path(log)).replace("@LOG", shlex.quote(log)))
        script = head + body.rstrip() + "\n"
        dg.atomic_write(path, script)
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass
        rec = self.evidence(n, k, "script", script, name, path=path, reason=reason)
        self.show_data(n, k, script, "script (you run it)", name, rec)
        mem.audit(who="xpfi", c=n, op="handoff", target=short_path(path), text=mask_text(clip(body, 600)), level="user",
                  approval="the user runs it", ok=True)
        self.say(f" │ 📜 {'base' if not n else sid} hands you a script ({reason})" + (f": {clip(why, 160)}" if why else ""),
                 "ask", n)
        self.say(f" │    run it yourself in a terminal:  {run}", "ask", n)
        self.say(f" │    it logs to {short_path(log)}; xpfi reads that log when it ends (TAPE shows the script)", "dim", n)
        self.say(" │    y / done: it ran · " + ("" if priv else "r: xpfi runs it here · ") + "n: skip · or your words",
                 "ask", n)
        wait = float(getattr(self.args, "handoff_timeout", 3600) or 3600)
        for _ in range(4):
            since = time.time() - 1
            stop = threading.Event()

            def watch():                     # the log's end marker: the user ran it, no need to say y
                while not stop.wait(1.0):
                    try:
                        if os.path.getmtime(log) >= since and re.search(r"^== xpfi script .* · exit -?\d+", open(
                                log, encoding="utf-8", errors="replace").read()[-4000:], re.M):
                            p = a.pending
                            if p and p.get("kind") == "handoff" and p.get("path") == path:
                                a.answer(RAN)
                            return
                    except OSError:
                        continue

            th = threading.Thread(target=watch, daemon=True)
            th.start()
            try:
                ans = a.wait_user("handoff", f"run {short_path(path)} ({reason})", n, timeout=wait, path=path)
            finally:
                stop.set()
            if ans == TIMEOUT:
                return (f"System: the user has not run the script within {int(wait)} s. It stays at {path} (its log: "
                        f"{log}): go on without it, or end with result and say the user must run it.")
            t = (ans or "").strip()
            if t == RAN or YES_RE.match(t) or t.lower() in ("done", "ran", "ran it", "finished"):
                return self.handoff_log(n, k, name, path, log, "the user" if t != RAN else "the user (its log ended)")
            if t.lower() in ("r", "run", "run it", "run it here"):
                if priv:
                    self.say(" │    it needs privilege: xpfi cannot run it here — run it yourself (y when done) or n",
                             "warn", n)
                    continue
                self.say(f" │    ▶ xpfi runs {short_path(path)} (you said r)", "move", n)
                mem.audit(who="xpfi", c=n, op="shell", target=short_path(self.card_cwd(n)), text=run, level="write",
                          approval="user: r (handoff)", ok=True)
                tmo = float(getattr(self.args, "shell_timeout_max", 1800) or 1800)
                self.run_shell(n, run, self.card_cwd(n), tmo, os.devnull)
                return self.handoff_log(n, k, name, path, log, "xpfi (you said r)")
            if NO_RE.match(t) or t.lower() in ("skip", "later"):
                return f"System: the user did not run the script (it stays at {path})."
            return f"[USER] {t}\n(the script was not run; it stays at {path})"
        return f"System: the script was not run (it stays at {path})."

    def handoff_log(self, n: int, k: int, name: str, path: str, log: str, who: str) -> str:
        if not os.path.exists(log):
            return (f"System: {who} says it ran, but there is no log at {log} (run elsewhere, or its output went "
                    "somewhere else?). Ask the user, or go on without it.")
        time.sleep(0.3)                                # tee writes the last lines just after the script ends
        text, nlines, tail = read_output(log, self.inline_cap() * 4 + 65536)
        m = re.findall(r"^== xpfi script .* · exit (-?\d+)", text + "\n" + "\n".join(tail or []), re.M)
        code = int(m[-1]) if m else None
        rec = self.evidence(n, k, "script-log", text, name, ok=code == 0, path=log, exit=code, nlines=nlines)
        self.show_data(n, k, text, "script log", name, rec, error=code not in (0, None))
        head = f"[script {name} · run by {who} · " + (f"exit {code}" if code is not None else "still running or "
                                                       "killed: no exit line yet") + f" · its log {short_path(log)}]"
        return self.attach(text, rec, head, tail)

    # ----- peek: a file part by part
    def resolve_path(self, n: int, k: int, p: str) -> str:
        p = os.path.expanduser(str(p or "").strip())
        if not p:
            return ""
        if os.path.isabs(p):
            return p
        m = re.match(r"^e(\d+)$", p)          # e3: evidence 3 of this sub-context
        if m:
            for e in self.mem.sub(n, k).get("evidence") or []:
                if int(e.get("e") or 0) == int(m.group(1)):
                    return e["path"]
        for base in (self.mem.files_dir(n, k), self.card_cwd(n)):
            q = os.path.join(base, p)
            if os.path.exists(q):
                return q
        return os.path.join(self.card_cwd(n), p)

    def do_peek(self, n: int, k: int, act: dict, st: dict) -> str:
        path = self.resolve_path(n, k, act.get("path") or act.get("file") or act.get("name") or "")
        if not path:
            return 'Error: peek needs "path"'
        if os.path.isdir(path):
            try:
                names = sorted(os.listdir(path))
            except OSError as e:
                return f"Error: {e}"
            listing = []
            for f in names[:300]:
                q = os.path.join(path, f)
                try:
                    sz = os.path.getsize(q) if os.path.isfile(q) else None
                except OSError:
                    sz = None
                listing.append(f"{f}{'/' if os.path.isdir(q) else ''}" + (f"  {human(sz)}" if sz is not None else ""))
            self.strace(n, k, {"k": "peek", "path": path, "dir": True})
            return f"{short_path(path)}/: {len(names)} entries\n" + "\n".join(listing) + \
                (f"\n… {len(names) - 300} more" if len(names) > 300 else "")
        if not os.path.exists(path):
            return f"Error: no file {short_path(path)}"
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(8192)
        if b"\0" in head:
            try:
                ft = subprocess.run(["file", "-b", path], capture_output=True, text=True, timeout=5).stdout.strip()
            except Exception:  # noqa: BLE001
                ft = "binary"
            return f"{short_path(path)}: a binary file ({human(size)}; {ft}): use a shell tool to read it"
        cap = self.inline_cap()
        out: List[str] = []
        total = 0
        what = ""
        if act.get("grep"):
            pat = str(act["grep"])
            try:
                rx = re.compile(pat, re.I if act.get("i", True) else 0)
            except re.error:
                rx = re.compile(re.escape(pat), re.I)
            ctx = max(0, min(as_int(act.get("context"), 0), 5))
            maxm = max(1, min(as_int(act.get("max"), 60), 400))
            buf: List[Tuple[int, str]] = []
            hits = 0
            after = 0
            last_printed = 0
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, ln in enumerate(f, 1):
                    ln = ln.rstrip("\n")
                    if rx.search(ln):
                        hits += 1
                        if hits <= maxm:
                            if buf and buf[0][0] > last_printed + 1 and out:
                                out.append("   ⋯")
                            for j, b in buf:
                                if j > last_printed:
                                    out.append(f"{j:>6}  {clip(b, 400)}")
                            out.append(f"{i:>6}: {clip(ln, 400)}")
                            last_printed = i
                            after = ctx
                        buf = []
                    elif after > 0 and hits <= maxm:
                        out.append(f"{i:>6}  {clip(ln, 400)}")
                        last_printed = i
                        after -= 1
                    else:
                        buf.append((i, ln))
                        buf = buf[-ctx:] if ctx else []
                    total = i
            what = f"grep {pat!r}: {hits} matching lines of {total}" + (f" (first {maxm})" if hits > maxm else "")
        elif act.get("tail"):
            nt = max(1, min(as_int(act.get("tail"), 40), 2000))
            import collections as _c
            dq = _c.deque(maxlen=nt)
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, ln in enumerate(f, 1):
                    dq.append((i, ln.rstrip("\n")))
                    total = i
            out = [f"{i:>6}  {clip(ln, 400)}" for i, ln in dq]
            what = f"last {len(dq)} of {total} lines"
        else:
            start = max(1, as_int(act.get("from") or act.get("start") or act.get("line"), 1))
            nl = max(1, min(as_int(act.get("lines") or act.get("n") or act.get("count"), 80), 2000))
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, ln in enumerate(f, 1):
                    if start <= i < start + nl:
                        out.append(f"{i:>6}  {clip(ln.rstrip(chr(10)), 400)}")
                    total = i
            what = f"lines {start}-{min(start + nl - 1, total)} of {total}"
        text = "\n".join(out)
        if len(text) > cap:
            keep, acc = [], 0
            for ln in out:
                if acc + len(ln) + 1 > cap:
                    break
                keep.append(ln)
                acc += len(ln) + 1
            text = "\n".join(keep) + f"\n…(cut at about half the context: peek from line " \
                                     f"{keep[-1].split()[0].rstrip(':') if keep else '?'} on)"
        self.mem.update_sub(n, k, lambda s_: s_.setdefault("peeks", []).append(
            {"path": path, "what": what, "ts": utc_now()}) if len(s_.get("peeks") or []) < 200 else None)
        if self.in_pocket(path):
            self.secret = True
            self.strace(n, k, {"k": "peek", "path": path, "what": what})
        else:
            self.strace(n, k, {"k": "peek", "path": path, "what": what, "text": clip(mask_text(text), 2000)})
        return f"{short_path(path)} · {human(size)} · {what}\n{text or '(nothing)'}"

    # ----- write a file
    def do_write(self, n: int, k: int, act: dict, st: dict) -> str:
        raw = str(act.get("path") or act.get("name") or act.get("file") or "").strip()
        text = act.get("text") if act.get("text") is not None else act.get("content")
        if not raw or text is None:
            return 'Error: write needs "path" and "text"'
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False, indent=2)
        own = self.mem.files_dir(n, k)
        p = os.path.expanduser(raw)
        if not os.path.isabs(p) and os.sep not in p.strip("./"):
            p = os.path.join(own, p)
        elif not os.path.isabs(p):
            p = os.path.join(self.card_cwd(n), p)
        p = os.path.abspath(p)
        inside = p.startswith(os.path.abspath(own) + os.sep)
        exists = os.path.exists(p)
        if not inside:
            d = os.path.dirname(p)
            trusted = set((self.mem.state.get("trusted") or {}).get("write") or [])
            if not (self.a.auto_yes and not exists) and d not in trusted and ("write", p) not in self.a.session_ok:
                self.say(f"⚠ write {'(overwrites) ' if exists and not act.get('append') else ''}{short_path(p)} "
                         f"({len(text)} chars)", "ask", n)
                self.say(f"   [y]es / [n]o / [a]lways (files in {short_path(d)})", "ask", n)
                ans = (self.a.wait_user("approve", f"write {short_path(p)}", n) or "").strip().lower()
                if ans in ("a", "always"):
                    self.mem.state.setdefault("trusted", {}).setdefault("write", []).append(d)
                    self.mem.save_state()
                elif ans in ("y", "yes", "ok"):
                    self.a.session_ok.add(("write", p))
                else:
                    self.mem.audit(who="xpfi", c=n, op="write", target=short_path(p), text=f"{len(text)} chars",
                                   level="write", approval="user: no", ok=False)
                    raise PermissionError("denied")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if act.get("append"):
            with open(p, "a", encoding="utf-8") as f:
                f.write(text)
        else:
            dg.atomic_write(p, text)
        self.mem.audit(who="xpfi", c=n, op="write", target=short_path(p), text=f"{len(text)} chars"
                       + (" appended" if act.get("append") else ""), level="read" if inside else "write",
                       approval="own files" if inside else (self.a.approval() or "user"), ok=True)
        rec = self.evidence(n, k, "write", text, os.path.basename(p), path=p)
        return f"wrote {short_path(p)} ({human(rec['bytes'])}, {rec['lines']} lines){' appended' if act.get('append') else ''}"

    # ----- fetch a URL
    def do_fetch(self, n: int, k: int, act: dict, st: dict) -> str:
        url = str(act.get("url") or act.get("q") or "").strip()
        if not re.match(r"^https?://", url):
            return 'Error: fetch needs "url" (http:// or https://)'
        if requests is None:
            return "Error: python requests is missing"
        host = re.sub(r"^https?://([^/:?#]+).*$", r"\1", url).lower()
        local = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local")
        trusted = set((self.mem.state.get("trusted") or {}).get("fetch") or [])
        if not local and host not in trusted and ("fetch", host) not in self.a.session_ok:
            self.say(f"⚠ fetch from {host}: {clip(url, 300)}", "ask", n)
            self.say(f"   [y]es / [n]o / [a]lways ({host})", "ask", n)
            ans = (self.a.wait_user("approve", f"fetch {clip(url, 160)}", n) or "").strip().lower()
            if ans in ("a", "always"):
                self.mem.state.setdefault("trusted", {}).setdefault("fetch", []).append(host)
                self.mem.save_state()
            elif ans in ("y", "yes", "ok"):
                self.a.session_ok.add(("fetch", host))
            else:
                raise PermissionError("denied")
        t0 = time.time()
        s = self.mem.sub(n, k)
        e = max([int(x.get("e") or 0) for x in s.get("evidence") or []] or [0]) + 1
        name = re.sub(r"[^\w.-]+", "_", str(act.get("save") or "")).strip("_.") or slug(url) + ".txt"
        path = os.path.join(self.mem.files_dir(n, k), f"e{e}-fetch-{name}")
        cap = int(getattr(self.args, "fetch_max_bytes", 20 << 20) or (20 << 20))
        try:
            r = requests.get(url, timeout=(10, 60), stream=True, headers={"User-Agent": "xpfi/1.0"})
        except Exception as ex:  # noqa: BLE001
            self.mem.audit(who="xpfi", c=n, op="fetch", target=host, text=url, level="read", ok=False, error=str(ex))
            return f"Error: {type(ex).__name__}: {line1(ex, 300)}"
        got = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(65536):
                if self.a.stopped():
                    r.close()
                    raise Cancelled()
                f.write(chunk[:max(0, cap - got)])
                got += len(chunk)
                if got >= cap:
                    break
        r.close()
        ms = (time.time() - t0) * 1000
        ctype = r.headers.get("content-type", "")
        text = ""
        if re.search(r"text|json|xml|javascript|yaml|csv", ctype) or not ctype:
            text = open(path, encoding="utf-8", errors="replace").read(self.inline_cap() * 4 + 65536)
            if "html" in ctype:
                plain = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
                plain = re.sub(r"(?s)<[^>]+>", " ", plain)
                plain = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", plain)).strip()
                tp = path + ".txt"
                dg.atomic_write(tp, plain)
                text = plain
        self.mem.audit(who="xpfi", c=n, op="fetch", target=host, text=url, level="read", ok=r.status_code < 400,
                       ms=round(ms, 1), approval=self.a.approval() or ("local" if local else "trusted"))
        rec = self.evidence(n, k, "fetch", text or f"({ctype}, {human(got)})", url, ok=r.status_code < 400, path=path)
        self.res_access(url, "fetch", n, k, r.status_code < 400, f"{r.status_code} {ctype.split(';')[0]}")
        head = f"HTTP {r.status_code} · {ctype or '?'} · {human(got)}{' (cut)' if got >= cap else ''} · {ms:.0f} ms"
        if not text:
            return f"{head} → {short_path(path)} (not text: use a shell tool on it)"
        self.show_data(n, k, text, "fetch", url, rec, ms)
        return self.attach(text, rec, head + (" · html → text" if "html" in ctype else ""))

    # ----- knowledge
    def do_note(self, n: int, k: int, act: dict, st: dict) -> str:
        text = str(act.get("text") or act.get("fact") or "").strip()
        if not text:
            return 'Error: note needs "text"'
        kind = str(act.get("kind") or "fact").strip().lower()
        kind = kind if kind in ("fact", "evidence", "data", "change") else "fact"
        about = []
        if self.a.conns and act.get("about"):
            try:
                conn = self.a.conn_for(n, act)
                for ref in ([act["about"]] if isinstance(act["about"], str) else list(act["about"])):
                    node = self.mem.find_object(conn, ref)
                    if node:
                        about.append(node["id"])
            except Exception:  # noqa: BLE001
                pass
        g = self.mem.fact(text, kind, n=n, about=about)
        self.mem.graph.edge(self.mem.sg(n, k), "FOUND", g, ts=utc_now())
        self.mem.update_sub(n, k, lambda s_: s_.setdefault("facts", []).append(g))
        st["facts"].append(g)
        return f"{kind} kept ({g.rsplit(':', 1)[-1]})"

    def do_learn(self, n: int, k: int, act: dict, st: dict) -> str:
        text = str(act.get("text") or act.get("lesson") or "").strip()
        if not text:
            return 'Error: learn needs "text"'
        g = self.mem.fact(text, "lesson", n=n)
        self.mem.graph.edge(self.mem.sg(n, k), "LEARNED", g, ts=utc_now())
        self.mem.update_sub(n, k, lambda s_: s_.setdefault("facts", []).append(g))
        return f"lesson kept ({g.rsplit(':', 1)[-1]})"

    def read_note(self, n: int, k: int, x: dict, kind: str) -> str:
        try:
            text = open(x["path"], encoding="utf-8", errors="replace").read()
        except OSError as e:
            return f"Error: {e}"
        self.strace(n, k, {"k": kind, "name": x["name"], "bytes": x["bytes"]})   # never the text: it may hold secrets
        if kind == "pocket note":
            self.secret = True
        cap = self.inline_cap()
        if len(text) <= cap:
            return f"{kind} {x['name']} ({human(x['bytes'])}):\n{text}"
        lines = text.split("\n")
        return (f"{kind} {x['name']}: {len(lines)} lines, {human(x['bytes'])}: too big to attach → {x['path']}; its "
                "first 40 lines (peek at the rest):\n" + "\n".join(lines[:40]))

    def do_pocket(self, n: int, k: int, act: dict, st: dict) -> str:
        name = str(act.get("name") or act.get("note") or "").strip()
        if not name:
            notes = self.base.pocket()
            return "pocket: " + (f"{len(notes)} notes\n" + "\n".join(
                f" - {x['name']} ({human(x['bytes'])}): {x['first']}" for x in notes) if notes else
                "empty (the user keeps notes in base/pocket/)")
        x = self.base.find(self.base.core.POCKET_DIR, name)
        if not x:
            return f"Error: no pocket note {name!r} (pocket: {', '.join(y['name'] for y in self.base.pocket()) or 'empty'})"
        self.say(f" │   📒 pocket {x['name']} ({human(x['bytes'])})", "dim", n)
        return self.read_note(n, k, x, "pocket note")

    def do_doc(self, n: int, k: int, act: dict, st: dict) -> str:
        name = str(act.get("name") or "").strip()
        if not name:
            docs = self.base.documents()
            return "documents: " + ("\n".join(f" - {d['name']}: {d['first']}" for d in docs) if docs else "none yet")
        x = self.base.find(self.base.core.DOC_DIR, name)
        if not x:
            return f"Error: no document {name!r} (documents: {', '.join(d['name'] for d in self.base.documents()) or 'none'})"
        self.mem.graph.node("doc", f"{self.mem.space}:doc:{x['name']}", name=x["name"], title=x["first"],
                            space=self.mem.space, path=x["path"])
        self.mem.graph.bump(self.mem.sg(n, k), "USED", f"{self.mem.space}:doc:{x['name']}", 1.0, "read",
                            last=utc_now())
        return self.read_note(n, k, x, "document")

    def do_save_doc(self, n: int, k: int, act: dict, st: dict) -> str:
        name = str(act.get("name") or "").strip()
        text = str(act.get("text") or act.get("content") or "")
        if not name or not text.strip():
            return 'Error: save_doc needs "name" and "text"'
        p = self.base.save_doc(name, text)
        nm = os.path.basename(p)
        g = f"{self.mem.space}:doc:{nm}"
        self.mem.graph.node("doc", g, name=nm, title=clip(Base._first(p), 160), space=self.mem.space, path=p,
                            updated=utc_now())
        self.mem.graph.edge(self.mem.sg(n, k), "MADE", g, ts=utc_now())
        self.evidence(n, k, "save_doc", text, nm, path=p)
        self.say(f" │   ▤ document {nm} saved in the equipment", "move", n)
        return f"document {nm} saved → {short_path(p)}"

    # ----- tools (shell steps, or database queries for one engine)
    def do_make_tool(self, n: int, k: int, act: dict, st: dict) -> str:
        steps = act.get("steps") or ([act.get("cmd")] if act.get("cmd") else [])
        if isinstance(steps, str):
            steps = [steps]
        steps = [x if isinstance(x, str) else json.dumps(x) for x in steps if x]
        eng = str(act.get("engine") or "")
        if not eng and self.a.conns and steps:     # database steps: the dbxa way (checked for the engine)
            import xpfi_db as db
            langs = set()
            for x in steps:
                langs |= set(db.lang_of(x))
            if langs and not any(re.match(r"^\s*(ls|du|df|find|grep|cat|git|cd|echo|curl|python|bash)\b", x)
                                 for x in steps) and self.a.conns:
                return self.a.make_tool(n, act)
        if eng:
            return self.a.make_tool(n, act)
        name = re.sub(r"[^\w]+", "_", str(act.get("name") or "").strip().lower()).strip("_")
        if not name or not steps:
            return 'Error: make_tool needs "name" and "steps" (shell commands with {param} placeholders)'
        params = act.get("params") or sorted(set(re.findall(r"\{(\w+)\}", " ".join(steps))))
        if isinstance(params, str):
            params = [p.strip() for p in params.split(",") if p.strip()]
        cur = self.mem.tool(name)
        if cur and cur.get("steps") == steps and cur.get("params") == params:
            return f"tool {name} v{cur.get('version')} exists with these steps: use it (tool)"
        self.say(f" │ ⚒ new tool{' version' if cur else ''}: {name}({', '.join(params)}) — "
                 f"{clip(act.get('description'), 200)}", "ask", n)
        for i, x in enumerate(steps, 1):
            self.say(f" │      {i}. {clip(line1(x), 300)}", "dim", n)
        if not (self.a.auto_yes and getattr(self.args, "tools_auto", False)):
            self.say("   keep it? [y]es / [n]o", "ask", n)
            ans = (self.a.wait_user("approve", f"keep tool {name}", n) or "").strip().lower()
            if ans not in ("y", "yes", "a", "ok"):
                return "System: the user did not keep this tool. Do the job with shell actions."
        t = self.mem.save_tool(n, {"name": name, "engine": "", "description": str(act.get("description") or ""),
                                   "params": params, "steps": steps})
        dg.save_yaml(self.mem.tool_path(name), dict(self.mem.tool(name), kind="shell"))
        self.mem.graph.edge(self.mem.sg(n, k), "MADE", f"{self.mem.space}:tool:{name}", version=t["version"],
                            ts=utc_now())
        return f"tool {name} v{t['version']} kept: {{\"action\":\"tool\",\"name\":\"{name}\",\"args\":{{" + \
            ", ".join(f'"{p}":".."' for p in params) + "}}"

    def do_tool(self, n: int, k: int, act: dict, st: dict) -> str:
        name = str(act.get("name") or "").strip()
        t = self.mem.tool(name)
        if not t:
            names = [x["name"] for x in self.mem.tools()]
            return f"Error: no tool {name!r} (tools: {', '.join(names) or 'none yet: make_tool'})"
        self.mem.graph.bump(self.mem.sg(n, k), "USED", f"{self.mem.space}:tool:{name}", 1.0, "", last=utc_now())
        if t.get("engine"):     # a database tool
            st2 = {"results": [], "conn_now": ""}
            conn = self.a.conn_for(n, act)
            return self.a.use_tool(n, conn, act, st2)
        args = act.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {t["params"][0]: args} if t.get("params") else {}
        outs = []
        steps = t.get("steps") or []
        for i, step in enumerate(steps, 1):
            missing = [p for p in re.findall(r"\{(\w+)\}", step) if p not in args]
            if missing:
                return f"Error: tool {name} needs {', '.join(missing)}"
            cmd = re.sub(r"\{(\w+)\}", lambda m: shlex.quote(str(args[m.group(1)])), step)
            try:
                outs.append(f"step {i}/{len(steps)}: " + self.do_shell(n, k, {"cmd": cmd, "timeout": act.get("timeout")},
                                                                       st, what=f"tool {name}"))
            except PermissionError:
                outs.append(f"step {i}: denied by the user")
                break
        self.mem.used_tool(n, name)
        return "\n".join(outs)

    # ----- navigation
    def do_parent(self, n: int, k: int, act: dict, st: dict) -> str:
        """Free access to the lineage (the parents, their parents …): no query = the map, "query" = search, "open" =
        a whole step or context. Each read is kept whole as evidence of this step and attached whole only when it
        fits (else its path and a preview: peek pages through it); the path leads, so it survives when old turns
        are cut."""
        L = self.lineage
        c = self.mem.card(n)
        if not L.parents(c):
            return "this context was not born from another one (no parent)"
        ref = str(act.get("open") or act.get("ref") or act.get("sub") or act.get("step") or "").strip()
        q = str(act.get("query") or act.get("text") or act.get("q") or "").strip()
        if ref:
            text, label = L.open(c, ref)
            if text.startswith("Error"):
                return text
        elif q:
            text, label = L.search(c, q, top=12), f"search {clip(q, 40)}"
        else:
            text, label = L.map(c), "map"
        text = mask_text(text)
        rec = self.evidence(n, k, "parent", text, what=label)
        self.strace(n, k, {"k": "parent", "what": label, "e": rec["e"]})
        return self.attach(text, rec, head=f"[lineage · {label} · kept whole as e{rec['e']}: {short_path(rec['path'])}]")

    def do_amend(self, n: int, k: int, act: dict, st: dict) -> str:
        """Change the lineage: a step's result / status / a fact (target c1.2), a context's new step / fact (target c1).
        A writable parent (====c1.2w / c1w) changes in place, for everyone; anything else of the lineage is
        COPY-ON-WRITE: the change goes to a copy in this context's card ("cow"), which it and the contexts born from it
        see (xpfi_lineage.Lineage.pcard); the original stays as it was."""
        L, mem = self.lineage, self.mem
        c = mem.card(n)
        sid = f"c{n}.{k}"
        if not L.parents(c):
            return "Error: this context was not born from another one: nothing to amend (no parent)"
        ref = str(act.get("target") or act.get("to") or act.get("ref") or act.get("step") or act.get("open") or "")
        m = re.match(r"^\s*c?(\d+)(?:\.(\d+))?\s*$", ref)
        if not m:
            return 'Error: amend needs "target": "c1.2" (a step: result, status, fact) or "c1" (a context: add, fact)'
        tn, tk = int(m.group(1)), int(m.group(2)) if m.group(2) else None
        if not L.in_lineage(c, tn):
            names = ", ".join(f"c{p['n']}" for p in L.ancestors(c))
            return f"Error: c{tn} is not in the lineage of c{n} ({names}): only the lineage can be amended"
        result = str(act.get("result") or act.get("text") or "").strip() if tk else ""
        status = str(act.get("status") or act.get("outcome") or "").strip().lower()
        fact = str(act.get("fact") or act.get("note") or "").strip()
        add = "" if tk else str(act.get("add") or act.get("new_step") or act.get("add_step") or "").strip()
        if tk and status and status not in ("done", "partial", "dead_end", "failed", "todo"):
            return "Error: status is one of done, partial, dead_end, failed, todo (todo reopens the step)"
        if tk and not (result or status or fact):
            return 'Error: amend a step with "result" (and "status") or "fact"'
        if not tk and not (add or fact):
            return 'Error: amend a context with "add" (a new step for it) or "fact"'
        p = next((q for q in L.parents(c) if int(q["n"]) == tn), None)
        write = bool(p and L.grants(p, tk))
        view = L.pcard(tn, None if write else L.overlay(c))
        it = self.item(view, tk) if tk else None
        if tk and not it:
            return f"Error: c{tn} has no step {tk} (its plan: " + ", ".join(
                f"c{tn}.{x['k']}" for x in view.get("plan") or []) + ")"
        what = "; ".join([f"result → {clip(line1(result), 160)}"] * bool(result) + [f"status → {status}"] * bool(status)
                         + [f"+ step \"{clip(add, 100)}\""] * bool(add) + [f"+ fact {clip(fact, 160)}"] * bool(fact))
        target = f"c{tn}.{tk}" if tk else f"c{tn}"
        rec = {"ts": utc_now(), "by": sid, "target": target, "what": what}
        if write:                       # in place: the parent itself, for everyone
            g = mem.fact(fact, "fact", n=tn) if fact else ""

            def upd(cc):
                if tk:
                    x = self.item(cc, tk)
                    x.setdefault("amended", []).append(dict(rec, result=x.get("result"), status=x.get("status")))
                    if result:
                        x["result"] = clip(result, 1500)
                    if status:
                        x["status"] = status
                    x["event"] = f"amended by {sid} {when(utc_now())}"
                elif add:
                    plan = cc.setdefault("plan", [])
                    plan.append({"k": max([int(y.get("k") or 0) for y in plan] or [0]) + 1, "text": clip(add, 160),
                                 "status": "todo", "added": utc_now(), "by": sid})
                cc.setdefault("amended", []).append(rec)
            mem.update(tn, upd)
            if tk and it.get("sub"):
                def us(s_):
                    if result:
                        s_["result"] = clip(result, 2000)
                    if status:
                        s_["status"] = status
                    if g:
                        s_.setdefault("facts", []).append(g)
                    s_.setdefault("amended", []).append(rec)
                mem.update_sub(tn, tk, us)
                if g:
                    mem.graph.edge(mem.sg(tn, tk), "FOUND", g, ts=utc_now())
            mem.trace(tn, {"k": "amended", **rec})
            self.say(f" ✎ {sid} amends {target}: {what}", "move", tn)
            self.a.on_cop({"ts": utc_now(), "kind": "event", "title": f"✎ {sid} amends {target}", "text": what})
            dst = mem.sg(tn, tk) if tk and it.get("sub") else mem.cg(tn)
            out = f"{target} amended in place (c{tn} is writable for c{n}; everyone sees it): {what}"
        else:                           # copy-on-write: this context's own copy; the original stays
            g = mem.fact(fact, "fact", n=n) if fact else ""

            def cw(cc):
                p_ = cc.setdefault("cow", {}).setdefault(target, {"since": utc_now()})
                if tk:
                    p_.setdefault("was", {"result": it.get("result"), "status": it.get("status")})
                    if result:
                        p_["result"] = clip(result, 1500)
                    if status:
                        p_["status"] = status
                if add:
                    p_.setdefault("add", []).append({"text": clip(add, 160), "ts": utc_now(), "by": sid})
                if fact:
                    p_.setdefault("facts", []).append({"text": clip(fact, 600), "gid": g, "by": sid})
                p_.setdefault("edits", []).append(rec)
            mem.update(n, cw)
            if g:
                mem.graph.edge(mem.sg(n, k), "FOUND", g, ts=utc_now())
            self.say(f" │   ⎘ {target} copied on write: {what} (c{tn} itself unchanged)", "move", n)
            dst = mem.sg(tn, tk) if tk and it.get("sub") else mem.cg(tn)
            why = (f"c{tn} is a read-only parent" if p else f"c{tn} is an ancestor (always read-only)") + \
                (f" (only c{tn}.{p['k']} is writable)" if p and p.get("w") else "")
            out = (f"{target} copy-on-write: {why}, so the change went to c{n}'s own copy ({what}); c{n} and the "
                   f"contexts born from it see {target} that way, c{tn} itself and everyone else see the original")
        mem.graph.edge(mem.sg(n, k), "AMENDS", dst, ts=utc_now(), mode="write" if write else "cow", what=clip(what, 300))
        self.strace(n, k, {"k": "amend", "mode": "write" if write else "cow", **rec})
        for sig in [x for x in st.get("seen") or {} if '"action": "parent"' in x]:
            del st["seen"][sig]         # the lineage changed: reading it again is no repeat
        return out

    def do_recall(self, n: int, k: int, act: dict, st: dict) -> str:
        q = str(act.get("query") or act.get("text") or "").strip()
        hits = self.navigate(q, n, k, 8)
        self.mark_navigated(n, k, hits[:4], 0.6, "asked")
        trails = [t for t in self.base.trails() if set(dg.terms(t["name"] + " " + t["topic"] + " " + t["why"]))
                  & set(dg.terms(q))]
        rows = [f"- {clip(h['line'], 300)}" for h in hits]
        rows += [f"- {t['kind']} {t['name']}: {' → '.join(t['points'][:10])} ({clip(t['why'], 120)})" for t in trails[:4]]
        return "\n".join(rows) or f"nothing recalled for {q!r}"

    def _points(self, act: dict) -> List[str]:
        pts = act.get("points") or act.get("point") or []
        if isinstance(pts, str):
            pts = re.findall(r"c\d+\.\d+", pts) or [pts]
        out = []
        for p in pts:
            nk = self.mem.parse_sid(p)
            if nk:
                out.append(self.mem.sid(*nk))
        return list(dict.fromkeys(out))

    def do_trail(self, n: int, k: int, act: dict, st: dict, kind: str = "trail") -> str:
        name = str(act.get("name") or act.get("topic") or "").strip()
        topic = str(act.get("topic") or "").strip() if kind != "trail" else ""
        pts = self._points(act) or [self.mem.sid(n, k)]
        if not name:
            return f'Error: {"trail" if kind == "trail" else "remember"} needs "{"name" if kind == "trail" else "topic"}"'
        t = self.base.save_trail(kind, name, pts, str(act.get("why") or ""), self.mem.sid(n, k), topic)
        g = f"{self.mem.space}:trail:{os.path.splitext(os.path.basename(t['path']))[0]}"
        self.mem.graph.node("trail", g, name=t["name"], topic=t.get("topic") or "", why=clip(t.get("why"), 300),
                            kind=kind, points=" ".join(x.get("id") if isinstance(x, dict) else str(x)
                                                       for x in t["points"]), space=self.mem.space, path=t["path"])
        for i, x in enumerate(t["points"], 1):
            pid = x.get("id") if isinstance(x, dict) else x
            nk = self.mem.parse_sid(pid)
            if nk and self.mem.sg(*nk) in self.mem.graph.m.nodes:
                self.mem.graph.edge(g, "WALKS" if kind == "trail" else "RECALLS", self.mem.sg(*nk), i=i,
                                    topic=topic)
        self.say(f" │   ⤳ {'trail' if kind == 'trail' else 'to recall on'} {t['name']}: "
                 f"{' → '.join(x.get('id') if isinstance(x, dict) else str(x) for x in t['points'])}", "move", n)
        return f"{'trail' if kind == 'trail' else 'context-to-recall'} {t['name']} kept → {short_path(t['path'])}"

    def do_remember(self, n: int, k: int, act: dict, st: dict) -> str:
        if not act.get("topic"):
            act = dict(act, topic=act.get("name") or act.get("text") or "")
        return self.do_trail(n, k, act, st, kind="recall")

    # ----- RESOURCE: the endpoints xpfi used (base/resource/<class>/<instance>.md)
    def res_access(self, uri: str, how: str, n: int, k: int, ok: bool = True, detail: str = ""):
        try:
            self.res.access(uri, how, n, k, ok, detail)
        except Exception as e:  # noqa: BLE001  (a memory of it, never a reason for the action to fail)
            self.say(f"   (resource not kept: {line1(e, 120)})", "dim", n)

    def note_uris(self, n: int, k: int, text: str, how: str, ok: bool, detail: str = ""):
        for u in dict.fromkeys(m if isinstance(m, str) else m[0] for m in URI_RE.findall(str(text or ""))):
            self.res_access(u, how, n, k, ok, detail)

    def do_resource(self, n: int, k: int, act: dict, st: dict) -> str:
        name = str(act.get("name") or act.get("uri") or act.get("url") or act.get("query") or "").strip()
        if not name:
            rs = self.res.all()
            return "resources: " + (f"{len(rs)}\n" + "\n".join(
                f" - {r['class']}/{r['instance']}: {r['uri']}" + (f" — {clip(r['what'], 100)}" if r.get("what") else "")
                for r in rs[:60]) if rs else "none yet")
        r = self.res.find(name)
        if not r:
            near = self.res.near(name, 5)
            return f"Error: no resource {name!r}" + (" (near: " + ", ".join(f"{x['class']}/{x['instance']}" for x in near)
                                                      + ")" if near else "")
        g = self.res.gid(r["uri"])
        self.mem.graph.bump(self.mem.sg(n, k), "USED", g, 1.0, "read", last=utc_now())
        try:
            return open(r["path"], encoding="utf-8").read()[:6000]
        except OSError as e:
            return f"Error: {e}"

    def do_save_resource(self, n: int, k: int, act: dict, st: dict) -> str:
        ref = str(act.get("uri") or act.get("url") or act.get("name") or "").strip()
        if not ref:
            return 'Error: save_resource needs "uri" (or "name": class/instance)'
        r = self.res.find(ref)
        if not r and "://" in ref:
            r = self.res.access(ref, "noted", n, k)
        if not r:
            return f"Error: no resource {ref!r} (a uri adds one)"
        kw = {key: act.get(key) for key in ("class", "instance", "title", "what", "how") if act.get(key)}
        if act.get("cls") and not kw.get("class"):
            kw["class"] = act["cls"]
        r = self.res.update(r["uri"], "xpfi", **kw)
        self.a.on_cop({"ts": utc_now(), "kind": "classify", "title": f"◈ {r['class']}/{r['instance']} kept",
                       "text": f"{r['uri']}" + (f" — {r['what']}" if r.get("what") else ""), "path": self.res.path_of(r)})
        return f"resource {r['class']}/{r['instance']} kept → {short_path(self.res.path_of(r))}"

    def classify_resources(self, limit: int = 12) -> int:
        """xpfi classifies the endpoints still on a first guess (one LLM call)."""
        todo = self.res.unclassified()[:limit]
        if not todo or not self.llm.ready() or self.a.stopped():
            return 0
        classes = self.res.classes()
        rows = []
        for i, r in enumerate(todo, 1):
            uses = "; ".join(f"{x.get('sid')} {x.get('how')} {x.get('url')}" + (f" ({x['detail']})" if x.get("detail") else "")
                             + (f" — task: {x['task']}" if x.get("task") else "") for x in (r.get("seen") or [])[-3:])
            rows.append(f"{i}. {r['uri']} · first guess {r['class']}/{r['instance']} · used: {uses}")
        user = ("[CLASSES] " + (", ".join(f"{c_} ({v})" for c_, v in sorted(classes.items())) or "none yet")
                + "\n\n[NEW]\n" + "\n".join(rows))
        self.a.tl.llm_head = "── ◈ resources · classify"
        try:
            obj = self.ask_json(RES_CLASSIFY, user, max_tokens=1200, think=False) or {}
        except (Cancelled, LLMDown):
            return 0
        finally:
            self.a.tl.llm_head = ""
        got = []
        out = [x for x in obj.get("resources") or [] if isinstance(x, dict)]
        for i, x in enumerate(out):
            kw = {key: x.get(key) for key in ("class", "instance", "title", "what", "how") if x.get(key)}
            rec = self.res.update(str(x.get("uri") or ""), "xpfi", **kw) if x.get("uri") else None
            if not rec and len(out) == len(todo):          # the uri came back changed: by position
                rec = self.res.update(todo[i]["uri"], "xpfi", **kw)
            if rec:
                got.append(rec)
        if got:
            self.a.on_cop({"ts": utc_now(), "kind": "classify", "title": f"◈ xpfi classified {len(got)} resources",
                           "text": "\n".join(f"{r['class']}/{r['instance']}  {r['uri']}" for r in got)})
        return len(got)

    # ----- the base: pocket notes written on the user's word
    def do_pocket_write(self, n: int, k: int, act: dict, st: dict) -> str:
        name = re.sub(r"[^\w.-]+", "_", str(act.get("name") or "").strip()).strip("_.")
        text = str(act.get("text") or act.get("content") or "")
        if not name or not text.strip():
            return 'Error: pocket_write needs "name" and "text"'
        if not os.path.splitext(name)[1]:
            name += ".md"
        path = os.path.join(self.mem.home, self.base.core.POCKET_DIR, name)
        append = bool(act.get("append")) and os.path.exists(path)
        self.a.on_cop({"ts": utc_now(), "kind": "pocket", "secret": True, "text": text[:3000],
                       "title": f"✎ pocket {name}: xpfi wants to {'append' if append else 'write'} this"})
        self.say(f" │   ✎ {'append to' if append else 'write'} pocket note {name} ({len(text)} chars, "
                 f"{text.count(chr(10)) + 1} lines: the text is in COP)?  [y]es / [n]o", "ask", n)
        ans = (self.a.wait_user("approve", f"pocket {name}", n) or "").strip().lower()
        if not YES_RE.match(ans) and ans not in ("a", "always"):
            raise PermissionError("denied")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if append:
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if text.startswith("\n") else "\n") + text.rstrip() + "\n")
        else:
            dg.atomic_write(path, text.rstrip() + "\n")
        self.secret = True
        self.a.on_cop({"ts": utc_now(), "kind": "pocket", "title": f"✎ pocket {name} {'appended' if append else 'written'}",
                       "path": path})
        return f"pocket note {name} {'appended' if append else 'written'} ({len(text)} chars)"

    # ----- databases and containers: the dbxa special case
    def do_db(self, n: int, k: int, act: dict, st: dict) -> str:
        op = str(act.get("op") or act.get("kind") or "query").strip().lower()
        op = {"sql": "query", "select": "query", "run": "query", "write": "change", "ddl": "change", "plan": "explain",
              "stat": "stats", "describe": "schema", "structure": "schema"}.get(op, op)
        if op not in DB_OPS:
            return f"Error: db op is one of {', '.join(DB_OPS)}"
        if not self.a.conns and op not in ("provision", "incident", "history", "audit"):
            return "Error: no database connections (the user adds one with ===a <name> <url>)"
        return self._db_act(n, k, op, dict(act, action=op), st)

    def _db_act(self, n: int, k: int, op: str, act: dict, st: dict) -> str:
        st2 = {"results": [], "last": "", "step": "", "touched": [], "conn_now": ""}
        out = self.a.act(n, op, act, st2)
        conn = act.get("conn") or st2.get("conn_now")
        if op in DB_OPS and conn in (self.a.conns or {}):
            cfg = self.a.conns[conn] or {}
            url = str(cfg.get("url") or "")
            if url and "://" not in url:
                url = f"{cfg.get('engine') or 'sqlite'}://{os.path.expanduser(url)}"
            if url:
                self.res_access(url, f"db {op} ({conn})", n, k, not str(out).startswith("Error"), conn)
        rids = st2["results"]
        if rids:
            rows = []
            for rid in rids:
                r = self.mem.result(n, rid) or {}
                body = json.dumps(r, ensure_ascii=False, default=str, indent=1)
                rec = self.evidence(n, k, op, body, f"r{rid} {r.get('conn') or ''} {line1(r.get('query'), 60)}",
                                    ext=".json")
                self.a.mem.update_result(n, rid, lambda rr: rr.update(sub=self.mem.sid(n, k)))
                x = r.get("export") or {}
                rows.append(f"(evidence e{rec['e']}: {short_path(rec['path'])}"
                            + (f"; whole result → {short_path(x.get('path'))}" if x.get("path") else "") + ")")
            out += "\n" + "\n".join(rows)
        else:
            self.evidence(n, k, op, out, f"{op} {act.get('conn') or ''} {line1(act.get('q') or act.get('object') or '', 60)}")
        return out

    def do_container(self, n: int, k: int, act: dict, st: dict) -> str:
        return self._db_act(n, k, "container", dict(act, action="container"), st)

    def do_status(self, n: int, k: int, act: dict, st: dict) -> str:
        return self._db_act(n, k, "status", dict(act, action="status"), st)

    def do_logs(self, n: int, k: int, act: dict, st: dict) -> str:
        return self._db_act(n, k, "logs", dict(act, action="logs"), st)


def mem_sid(n: int, k: int) -> str:
    return f"c{n}.{k}"
