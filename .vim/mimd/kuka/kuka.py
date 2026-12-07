#!/usr/bin/env python
"""
kuka: a Kubernetes cluster engineer as a mimd agent — the headless backend of kuka.lua (same folder).

kuka looks after the user's Kubernetes clusters (the contexts of their kubeconfig files): it keeps each cluster's
resource tree (nodes, namespaces, workloads, pods, services, storage), learns from diagnostics (problems, events,
nodes, top, rollouts …), troubleshoots from evidence (describe, logs, events), changes a cluster only with the user's
approval (a dry run and a diff first), backs up namespaces, and devises tools of its own. Its work lives in CONTEXTS
(nodes :Kuka:KukaContext in Memgraph): the panes show one context at a time — its console (KUKA), every result it
ever returned (DATA, reloaded exactly), its card (CONTEXT: goal, pinned resources, facts, benches, tools, the
neighbour contexts and what they found); RESOURCES is the tree of every cluster (a click pins a resource to the
context); CONTEXTS the tree of contexts (TAIL links). The engine: kuka_core.py (memory + agent), kuka_k8s.py (the
clusters: kubectl / helm), kuka_ops.py (the monitor, incidents, backups), kuka_render.py (results as coloured blocks),
kuka_graph.py (journal → Memgraph), kuka_iface.py (the Intelligence Network).

Protocol: newline-delimited JSON on stdin/stdout. stdout belongs to the protocol; print() goes to stderr.

backend -> nvim
  {"t":"w","b":"chat","text","hl","c":n|null,"seq":k?}    a console line of context c (null: shown where KUKA is, not
      kept) · seq: kept in contexts/c<n>/console.jsonl
  {"t":"w","b":"log"|"iface","text","hl"} · {..,"raw":true} · {..,"eos":true}    the LLM and IFACE panes
  {"t":"hist","c","lines","hls":[[row,cs,ce,group]..],"upto":seq}     context c's console (live lines seq <= upto in it)
  {"t":"data","c","lines","hls","marks":[{r,top,lines,body,nrows,cols,kind,view,query,conn,..}..],"upto":r}
      every result of context c, as blocks (live results with r <= upto are in it)
  {"t":"result","c","lines","hls","mark"}     a new result of context c: a block to add at the end
  {"t":"rerender","c","r","lines","hls","mark"}    result r's block, drawn again (another view, more rows)
  {"t":"schema","c","lines","hls","rows":{row:{"id","conn","kind","kids","open","pinned"}}}   the RESOURCES tree
      (pins: context c's)
  {"t":"card","c","title","status","lines","hls","rows":{row:{"n"|"id"|"r"|"file"}}}    the CONTEXT pane (file: an
      export's path, opened in the editor)
  {"t":"ctxs","lines","hls","rows":{row:{"n","chips"}},"cur","total"}     the CONTEXTS pane
  {"t":"ops","lines","hls","rows":{row:{"conn"?,"pod"?,"id"?,"i"?,"n"?,"b"?,"file"?}},"incidents","down","notwell"}
      the OPS pane: watched clusters (conn), pods not well (pod "ns/name", id: its resource), incidents (i, n: its
      context), backups (b, file), the latest audit records
  {"t":"state","busy","dbusy","cyc","pending","current","view","conns":[..],"llm","graph","space","auto_yes","think",
   "turns","jobs","net","exports","ops":{"up","clusters","down","notwell","nodes_bad","incidents","monitor",
   "magnets"}}
      exports: how many are being written · ops: the monitor's view (clusters watched, how many do not answer, pods
      not well, nodes not ready, open incidents, its period)
  {"t":"cell","title","text"} · {"t":"info","title","text"} · {"t":"ask","kind","text"} · {"t":"alert","text"} ·
  {"t":"exit"}
nvim -> backend
  {"t":"input","text","c":n|null}    typed under context c's console
  {"t":"cancel"} · {"t":"quit"} · {"t":"net","op":"join"|"leave",..}
  {"t":"op","op":"view","c"} the panes show c · "goto" c becomes current · "hist" c · "data" c · "refresh"
  {"t":"op","op":"pin","id","c"} · {"op":"fold","id"} · {"op":"describe","id"} (what it is, with its facts) ·
  {"op":"schema","conn"} · {"op":"obj","id","what":"describe"|"yaml","c"} (a resource's kubectl output in DATA)
  {"t":"op","op":"view_result","c","r"} · {"op":"more","c","r"} · {"op":"cell","c","r","row","col"}
  {"t":"op","op":"query","c","q","conn","kind":"query"|"explain"|"analyze"|"bench"} (q: a kubectl / helm command or a
      manifest) · {"op":"rerun","c","r","kind"}
  {"t":"op","op":"export","c","r","format"?}   result r's whole command output to a file (csv | jsonl | raw) ·
      {"op":"exports_stop","c"?}
  {"t":"op","op":"ops"} the OPS pane again · {"op":"ops_logs","id"|"name","conn"?,"c"} logs of a pod / workload ·
  {"op":"ops_inspect","id"|"name","conn"?,"c"} kubectl describe of it · {"op":"profile","id","c"} ·
  {"op":"backup","conn","id"?,"c"} (id: back up that resource's namespace) · {"op":"incident","i"} goes to its
  context · {"op":"hist","c","all":true} the whole console
Big results: a read with more rows than --fetch (or more bytes than --keep-bytes), a log or a text longer than DATA
keeps, keeps its first rows in DATA and is written whole to contexts/c<n>/exports/r<k>-<cluster>-<words>.csv|jsonl|
log|yaml|txt in the background; the result shows ⇩ the file (mark.file), the card lists it, the graph keeps it
(:KukaExport, EXPORTED from the context) for recall. ===f [csv|jsonl|raw] [@cluster] <cmd> exports on purpose.
The clusters: kuka_ops watches the clusters with watch: true (clusters.yaml; ===mon + <cluster>) every --monitor
seconds: the API (/readyz), nodes, pods, workloads, warning events, metrics-server's usage → the audit; a signal
(a node not ready, a pod crashing / OOMKilled / not pulling its image / pending, a workload unavailable, the API down)
opens an INCIDENT with a context of its own (evidence in its DATA), mitigated when the signal clears, resolved with a
cause, a fix and a lesson.
Magnets: kuka never leaves the current context by itself. Each step of it (a line, a turn, a request's end) moves the
other contexts' pull (ROUTE_Q in Memgraph); a strong one becomes a MAGNET pinned to the context (edge MAGNET): the loop
holds, the LLM looks aside in it, what helps goes into the context ([MAGNETS]), the loop resumes. Faded: let go.
"""
import collections
import json
import os
import queue
import re
import hashlib
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")  # LF to Neovim, on Windows too
os.dup2(2, 1)
sys.stdout = sys.stderr

HERE = os.path.dirname(os.path.abspath(__file__))
for _stream in (sys.stdin, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

_wlock = threading.Lock()


def emit(obj: dict):
    with _wlock:
        try:
            _PROTO.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            _PROTO.flush()
        except (OSError, ValueError):
            pass


def logw(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "log", "text": text, "hl": hl})


def iface_log(text: str = "", hl: Optional[str] = None):
    emit({"t": "w", "b": "iface", "text": text, "hl": hl})


if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    import kuka_core as core  # noqa: E402
    import kuka_k8s as k8s  # noqa: E402
    import kuka_graph as dg  # noqa: E402
    import kuka_render as rd  # noqa: E402
    from kuka_graph import clip, line1, utc_now, when  # noqa: E402
    from kuka_llm import LLM, parse_json  # noqa: E402
except Exception as _e:  # noqa: BLE001
    emit({"t": "w", "b": "chat", "text": f"✘ cannot load kuka from {HERE}: {type(_e).__name__}: {_e}",
          "hl": "ErrorMsg", "c": None})
    emit({"t": "exit"})
    sys.exit(2)

HL = {"title": "KukaTitle", "turn": "KukaTurn", "act": "KukaAct", "reason": "KukaReason", "ok": "KukaOk",
      "err": "KukaErr", "warn": "KukaWarn", "say": "KukaSay", "obj": "KukaObj", "ask": "KukaAsk", "done": "KukaDone",
      "dim": "KukaDim", "move": "KukaMove", "user": "KukaUser", "plain": None}
EDGE = {"idle": "Up", "working": "Run", "waiting": "Ask", "paused": "Warn", "open": "Old"}
ICON = {"conn": "⎈", "group": "▤", "node": "▣", "namespace": "◫", "deployment": "◇", "statefulset": "◆",
        "daemonset": "◈", "cronjob": "◷", "job": "◔", "pod": "▪", "service": "⇄", "ingress": "⇥", "configmap": "≡",
        "secret": "⊛", "pvc": "⛁", "pv": "⛃", "storageclass": "⛀", "hpa": "⇕", "crd": "⌘"}
KIND_HL = {"conn": "KukaSConn", "group": "KukaSGroup", "node": "KukaSDb", "namespace": "KukaSDb",
           "deployment": "KukaSTable", "statefulset": "KukaSTable", "daemonset": "KukaSTable", "cronjob": "KukaSView",
           "job": "KukaSView", "pod": "KukaSCol", "service": "KukaSView", "ingress": "KukaSView",
           "configmap": "KukaSIndex", "secret": "KukaSIndex", "pvc": "KukaSCol", "pv": "KukaSCol",
           "storageclass": "KukaSCol", "hpa": "KukaSIndex", "crd": "KukaSGroup"}
OPEN_KINDS = ("conn",)   # open in RESOURCES until the user folds them (see default_open: namespaces, groups)
WORKLOAD_KINDS = ("deployment", "statefulset", "daemonset")
FACT_HL = {"stat": "KukaWarn", "plan": "KukaWarn", "schema": "KukaSIndex", "lesson": "KukaMove", "change": "KukaOk",
           "fact": "KukaSay", "data": "KukaSCol"}
SEV_HL = {1: "KukaSev1", 2: "KukaSev2", 3: "KukaSev3"}
INC_HL = {"open": "KukaSev1", "investigating": "KukaWarn", "mitigated": "KukaOk", "resolved": "KukaDim"}
NET_CMDS = ("===nj", "===nl", "===ns", "===nw", "===net")
SCHEMA_KIDS = 400        # children of one tree node shown at most
UNSET = object()

TUI_HELP = """In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn
  RESOURCES <CR> or a click: pin the resource to the context (again: unpin) · o / a click on ▸▾: fold · K what it
            is (with its facts) · d kubectl describe → DATA · y its YAML → DATA · L logs (a pod, a workload's pods) ·
            P profile its pods (a workload, namespace, node, service) · B back up its namespace (on a cluster: the
            cluster's backup: namespaces) · R read the cluster again
  DATA      ]] [[ next/previous result · v another view (table / record / documents) · + more rows / lines · K the
            cell in full · yq yank the command · e / E a dry run and a diff of it · B bench it · R run it again ·
            X write its whole output to a file (csv for tables, jsonl for objects, raw for logs and text) · gX choose
            the format · o open the result's file
  CONTEXTS  the cursor shows that context (console, DATA, CONTEXT) · <CR> go to it (it becomes current)
  CONTEXT   <CR> on a neighbour or a magnet: show it · on a pinned resource: unpin · on a result: jump to it in DATA ·
            on an export: open the file · on an incident: its context · m on a magnet: let it go, on a neighbour:
            pull it in (a magnet now)
  OPS       (O) <CR> on a cluster: its tree in RESOURCES · on a pod: pin it · on an incident: go to its context · on a
            backup: open its file · L logs of the pod · K describe it · B back up (the pod's namespace; a cluster:
            its backup: namespaces) · r look again now
  KUKA      gH the whole console (it loads the last --console-lines)
  Q         the COMMAND editor: a kubectl / helm command or a YAML manifest; <C-s> (or <CR> in normal mode) runs it
            on the context's cluster (@cluster on the first line: another) · E a dry run and a diff · B bench
  any pane  n new context · c continue · x stop · / recall · r redraw"""


# ---------------------------------------------------------------- lines with spans
def spans(*parts) -> list:
    out, hls, col = [], [], 0
    for p in parts:
        text, hl = (p, None) if isinstance(p, str) else p
        text = str(text if text is not None else "").replace("\r", "").replace("\n", " ")
        b = len(text.encode("utf-8"))
        if hl and b:
            hls.append([col, col + b, hl])
        out.append(text)
        col += b
    return ["".join(out), hls]


class Doc:
    def __init__(self):
        self.lines: List[str] = []
        self.hls: List[list] = []
        self.rows: Dict[str, dict] = {}

    def add(self, *parts, row: Optional[dict] = None) -> int:
        r = len(self.lines)
        text, hls = spans(*parts)
        self.hls.extend([r] + h for h in hls)
        self.lines.append(text)
        if row:
            self.rows[str(r)] = row
        return r

    def para(self, text, hl: Optional[str] = None, first: str = "  ", indent: str = "    ", limit: int = 8,
             first_hl: Optional[str] = "KukaDim", row: Optional[dict] = None):
        lines = [x.rstrip() for x in str(text or "").strip().split("\n") if x.strip()] or [""]
        for i, x in enumerate(lines[:limit]):
            self.add((first if i == 0 else indent, first_hl if i == 0 else None), (clip(x, 600), hl), row=row)
        if len(lines) > limit:
            self.add((indent + f"… {len(lines) - limit} more lines", "KukaDim"), row=row)

    def sec(self, title: str, extra: str = ""):
        self.add((f"---- {title} ----", "KukaSection"), (f" {extra}" if extra else "", "KukaDim"))

    def msg(self, t: str, **kw) -> dict:
        return {"t": t, "lines": self.lines, "hls": self.hls, "rows": self.rows, **kw}


# ---------------------------------------------------------------- clusters.yaml
CONN_HEAD = """# kuka's clusters: name -> a kubeconfig context. This file stays on this machine (mode 600). kuka keeps no
# credentials: kubectl and helm read them from the kubeconfig (kubeconfig: omitted = $KUBECONFIG / ~/.kube/config).
#   context     the kubeconfig context                namespace  the default namespace of kuka's commands
#   guard       normal: writes ask y / n / a · prod: every write asks y / n, every time · readonly: no writes
#   watch       the monitor looks at it (===mon + / - <name>)  ·  auto: read its resources when kuka starts
#   backup      {every: 1d, keep: 7, namespaces: [shop], secrets: false}   scheduled namespace backups
#   minikube    <profile>: a minikube profile in a docker / podman container (kuka finds them by itself at each
#               start): kuka asks docker where its API is now and writes its own kubeconfig for it (kube/<profile>
#               .kubeconfig: minikube's certificate files by path); a stopped container is started on use (docker
#               start) unless start: false; minikube: off keeps an entry out of it (--no-minikube: no detection)
#   minikube: {context: minikube, namespace: default, guard: normal, watch: true, auto: true}
#   prod-eu:  {context: "arn:aws:eks:eu-west-1:123:cluster/prod", kubeconfig: ~/.kube/config.prod, guard: prod}
"""


def conn_path(home: str) -> str:
    return os.path.join(home, "clusters.yaml")


def save_conns(home: str, conns: Dict[str, dict]):
    import yaml
    p = conn_path(home)
    body = yaml.safe_dump({"clusters": conns}, sort_keys=False, allow_unicode=True) if conns else "clusters: {}\n"
    dg.atomic_write(p, CONN_HEAD + body)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


MK_NOTES: List[str] = []      # what the minikube detection changed at this start (said in the banner)


def merge_minikube(home: str, conns: Dict[str, dict]) -> List[str]:
    """kuka always finds minikube: every minikube profile that runs in a container (docker / podman driver) is a
    cluster — added when new; the entry of its kubeconfig context (discover: ~/.kube/config's port goes stale at each
    container start) becomes it. An entry with minikube: off stays as it is. What changed, said once."""
    try:
        profs = k8s.minikube_profiles()
    except Exception:  # noqa: BLE001
        return []
    said = []
    hm = os.path.expanduser("~")
    for prof, info in profs.items():
        if any(str(v.get("minikube") or "") == prof for v in conns.values()):
            continue
        if any(v.get("minikube") in (False, "off", "false", "no") and (k == prof or v.get("context") == prof)
               for k, v in conns.items()):
            continue
        kc = os.path.join(home, "kube", f"{prof}.kubeconfig")
        kc = "~" + kc[len(hm):] if kc.startswith(hm + os.sep) else kc
        old = next((k for k, v in conns.items() if not v.get("minikube") and v.get("context") == prof and
                    (k8s.is_local(prof, str(v.get("server") or "")) or
                     str(v.get("server") or "").split(":")[0] == info.get("ip"))), None)
        if old:
            cfg = conns[old]
            cfg.update(context=prof, minikube=prof, kubeconfig=kc)
            cfg.pop("server", None)
            said.append(f"{old}: minikube profile {prof} ({info['driver']}) — kuka asks {info['driver']} where its "
                        f"API is and starts it when needed")
        else:
            name = prof if prof not in conns else f"{prof}-mk"
            conns[name] = {"context": prof, "minikube": prof, "kubeconfig": kc, "namespace": "default",
                           "guard": "normal", "watch": True, "auto": True}
            said.append(f"{name}: minikube profile {prof} found ({info['driver']} driver) — added (watch, auto)")
    return said


def load_conns(home: str, minikube: bool = True) -> Dict[str, dict]:
    """clusters.yaml; the first start writes it from the kubeconfig files' contexts (k8s.discover: names only);
    every start adds the minikube profiles (merge_minikube) unless --no-minikube."""
    p = conn_path(home)
    if not os.path.exists(p):
        try:
            found = k8s.discover()
        except Exception:  # noqa: BLE001
            found = {}
        os.makedirs(home, exist_ok=True)
        save_conns(home, found)
    data = dg.load_yaml(p, {}) or {}
    conns = data.get("clusters") if isinstance(data.get("clusters"), dict) else \
        {k: v for k, v in data.items() if isinstance(v, dict)}
    conns = {str(k): dict(v) for k, v in (conns or {}).items() if isinstance(v, dict)}
    if minikube:
        said = merge_minikube(home, conns)
        if said:
            save_conns(home, conns)
            MK_NOTES[:] = said
    return conns


def default_open(node: dict, cfg: Optional[dict] = None) -> bool:
    """Open in RESOURCES until the user folds it: the cluster; a namespace with pods not well (or the cluster's own
    namespace); the groups of a namespace but configmaps and secrets; nodes when there are few; cluster-wide shut."""
    kind, sid = node.get("kind"), str(node.get("id") or "")
    m = node.get("meta") or {}
    if kind in OPEN_KINDS:
        return True
    if kind == "namespace":
        ns = (cfg or {}).get("namespace") or "default"
        return bool(m.get("problems")) or (node.get("name") == ns and ns != "default")
    if kind == "group":
        if sid.endswith("/group/nodes"):
            try:
                return int(str(node.get("detail") or "").split(" of ")[1].split()[0]) <= 3
            except (IndexError, ValueError):
                return False
        if sid.endswith("/group/cluster"):
            return False
        return node.get("name") not in ("configmaps", "secrets")
    return False


def node_hl(node: dict) -> Optional[str]:
    """A pod's or a workload's status as a colour (its icon): well · not well · on its way."""
    kind, m = node.get("kind"), node.get("meta") or {}
    if kind == "pod":
        if m.get("problem"):
            return "KukaWarn" if re.search(r"Creating|Pending|Initializing|Terminating|restarted", str(m["problem"]))\
                else "KukaDown"
        return "KukaDim" if m.get("status") == "Completed" else "KukaUp"
    if kind in WORKLOAD_KINDS:
        des, rdy = m.get("desired"), m.get("ready")
        if isinstance(des, int) and isinstance(rdy, int):
            return "KukaUp" if rdy >= des else "KukaDown" if rdy == 0 and des > 0 else "KukaWarn"
    if kind == "job":
        return "KukaDown" if m.get("job_failed") else "KukaUp" if m.get("done") else "KukaWarn"
    if kind == "node":
        return "KukaDown" if m.get("ready") is False else "KukaWarn" if m.get("pressure") or m.get("unschedulable") \
            else None
    if kind == "pvc":
        return None if m.get("phase") in ("Bound", None) else "KukaWarn"
    if kind == "service" and m.get("selector") and m.get("ep_ready") == 0:
        return "KukaWarn"
    if kind == "namespace" and m.get("problems"):
        return "KukaWarn"
    return None


NAMESPACED = ("deployment", "statefulset", "daemonset", "cronjob", "job", "pod", "service", "ingress", "configmap",
              "secret", "pvc", "hpa")
LOGGABLE = ("pod", "deployment", "statefulset", "daemonset", "job", "cronjob", "service")


def id_parts(sid: str) -> Tuple[str, str, str, str]:
    """A RESOURCES id → (cluster, kind, namespace, name): c/pod/ns/name · c/node/name · c/namespace/ns ·
    c/group/… (kind "group") · c (kind "conn")."""
    parts = str(sid or "").split("/")
    if len(parts) < 2:
        return parts[0] if parts else "", "conn", "", ""
    conn, kind = parts[0], parts[1]
    if kind in NAMESPACED and len(parts) >= 4:
        return conn, kind, parts[2], "/".join(parts[3:])
    return conn, kind, "", "/".join(parts[2:])


def kubectl_ref(kind: str, ns: str, name: str) -> str:
    """kind/name [-n ns] as kubectl takes it."""
    return f"{kind}/{name}" + (f" -n {ns}" if ns else "")


def pv_spec(parts: List[str]) -> Optional[dict]:
    """===pv <image|repo/chart> <name> [port] [namespace] → ops.provision's spec. An image has a tag (nginx:1.27), a
    registry (ghcr.io/…) or no slash (nginx); repo/chart without a tag is a helm chart; image: / chart: say it."""
    if len(parts) < 2 or not re.match(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", parts[1]):
        return None
    ref = parts[0]
    if ref.startswith(("image:", "chart:")):
        what, ref = ref.split(":", 1)
    elif ref.startswith("oci://"):
        what = "chart"
    elif "/" not in ref or ":" in ref.rsplit("/", 1)[-1] or "@" in ref or "." in ref.split("/", 1)[0]:
        what = "image"
    else:
        what = "chart" if ref.count("/") == 1 else "image"
    spec: dict = {what: ref, "name": parts[1], "replicas": 1}
    for x in parts[2:]:
        if x.isdigit():
            spec["port"] = int(x)
        elif re.match(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", x):
            spec["namespace"] = x
        else:
            return None
    return spec


def spark_of(xs, n: int = 20) -> str:
    """The last n numbers of a series as a sparkline (gaps: no metrics then); "" with fewer than two."""
    ys = [float(x) for x in (xs or [])[-n:] if isinstance(x, (int, float))]
    return rd.spark(ys) + " " if len(ys) > 1 else ""


def obj_ref(node: dict) -> Tuple[str, str, str]:
    """(kind, name, namespace) of a resource node, for kubectl."""
    kind = node.get("kind") or ""
    path = str(node.get("path") or node.get("name") or "")
    ns = ""
    if kind not in ("node", "namespace", "pv", "storageclass", "crd") and "/" in path:
        ns, _, name = path.partition("/")
    else:
        name = node.get("name") or path
    return kind, name, ns


# ---------------------------------------------------------------- the shell
class Shell:
    def __init__(self, args, mem: core.Memory, llm: LLM, conns: Dict[str, dict]):
        self.args, self.mem, self.llm = args, mem, llm
        self.conns = conns
        self.running = True
        self.tl = threading.local()
        self.clock = threading.RLock()
        self.seqs: Dict[int, int] = {}
        self.agent = core.Agent(args, mem, llm, self.out, self.on_result, self.on_schema, conns)
        self.raw_chat = llm.chat
        llm.chat = self.tee(llm.chat)
        self.view: Optional[int] = None
        self.inputs: "queue.Queue" = queue.Queue()
        self.sent: Dict[str, object] = {}
        self.dirty = threading.Event()
        self.schema_v = 0
        self.probe_t = 0.0
        self.awaiting = False
        from kuka_iface import IFace
        self.iface = IFace(self, args, self.json_call, iface_log)
        self.agent.on_update = self.on_update
        self.recovered: List[int] = []
        self.agent.on_add_conn = self.conn_added
        self.cfg_seen: Dict[str, dict] = {k: dict(v) for k, v in conns.items()}   # what clusters.yaml said last
        self.ops_v = 0
        self.ops = self.agent.ops
        self.ops.on_change = self.on_ops
        self.ops.on_alert = self.on_alert

    # ----- the console: every line belongs to a context's history
    def target(self) -> Optional[int]:
        c = getattr(self.tl, "c", UNSET)
        if c is not UNSET:
            return c
        cy = self.agent.cyc
        n = cy.get("n") if cy else None
        return n or self.mem.current

    def console_path(self, n: int) -> str:
        return os.path.join(self.mem.cdir(n), "console.jsonl")

    def record(self, c: Optional[int], msg: dict, keep: bool = True):
        msg = dict(msg, c=c)
        if c is None or not keep or not self.mem.exists(c):
            emit(msg)
            return
        with self.clock:
            if c not in self.seqs:
                n = 0
                for rec in dg.read_jsonl(self.console_path(c)):
                    n = max(n, int(rec.get("seq") or 0))
                self.seqs[c] = n
            self.seqs[c] += 1
            msg["seq"] = self.seqs[c]
            rec = {k: v for k, v in msg.items() if k != "c"}
            rec["ts"] = utc_now()
            try:
                dg.append_jsonl(self.console_path(c), rec)
            except OSError:
                pass
            emit(msg)

    def say(self, text: str, hl: Optional[str] = None, c=UNSET):
        self.record(self.target() if c is UNSET else c, {"t": "w", "b": "chat", "text": text, "hl": hl})
        self.dirty.set()

    def out(self, text: str, col: str = "plain", c=None):
        if col == "bell":
            p = self.agent.pending
            self.emit_state()
            if p:
                emit({"t": "ask", "kind": p["kind"], "text": p["text"]})
                if self.iface.connected:
                    self.iface.set_state("waiting for the user")
            return
        self.say(text, HL.get(col), None if c == 0 else self.target() if c is None else c)

    def on_ops(self):
        self.ops_v += 1
        self.dirty.set()

    def on_alert(self, text: str, n: Optional[int] = None):
        emit({"t": "alert", "text": text})
        self.dirty.set()

    def conn_added(self, name: str, cfg: dict):
        """A cluster the agent added or changed (===a, ===mon + / -, a guard): saved to clusters.yaml, read again."""
        prev = self.cfg_seen.get(name)
        fresh = prev is None or {k: v for k, v in prev.items() if k != "watch"} != \
            {k: v for k, v in dict(cfg).items() if k != "watch"}
        self.cfg_seen[name] = dict(cfg)
        self.conns[name] = dict(cfg)
        save_conns(self.mem.home, self.conns)
        if not fresh:
            return
        self.say(f"⎈ {name}: context {cfg.get('context')}" + (f" · {cfg['kubeconfig']}" if cfg.get("kubeconfig") else "")
                 + f" · guard {cfg.get('guard') or 'normal'} — reading its resources", "KukaOk", c=None)
        threading.Thread(target=lambda: self.say("⎈ " + self.agent.refresh_schema(name, True), "KukaDim", c=None),
                         daemon=True).start()

    def hist(self, n: int, whole: bool = False):
        with self.clock:
            recs = list(dg.read_jsonl(self.console_path(n))) if self.mem.exists(n) else []
            upto = max([int(r.get("seq") or 0) for r in recs] or [0])
            lines, hls = [], []
            cap = int(getattr(self.args, "console_lines", 2000) or 2000)
            cut = 0 if whole else max(0, len(recs) - cap)
            if cut:
                note = f"⋯ {cut} earlier lines on disk (gH loads them; ===hi searches the archived requests)"
                lines.append(note)
                hls.append([0, 0, len(note.encode()), "KukaDim"])
            for r in recs[cut:]:
                for ln in str(r.get("text") or "").split("\n"):
                    b = len(ln.encode("utf-8"))
                    if r.get("hl") and b:
                        hls.append([len(lines), 0, b, r["hl"]])
                    lines.append(ln)
            emit({"t": "hist", "c": n, "lines": lines, "hls": hls, "upto": upto})

    # ----- results: DATA
    def on_result(self, n: int, res: dict):
        b = rd.render(res)
        emit({"t": "result", "c": n, **b})
        self.dirty.set()

    def data(self, n: int):
        res = self.mem.results(n) if n and self.mem.exists(n) else []
        if not res:
            text = " no results in this context yet — ask kuka, or !<kubectl args> runs one yourself (!get pods -A)"
            emit({"t": "data", "c": n, "lines": [text], "hls": [[0, 0, len(text.encode()), "KukaDim"]], "marks": [],
                  "upto": 0})
            return
        b = rd.render_many(res)
        emit({"t": "data", "c": n, "upto": max(int(r.get("id") or 0) for r in res), **b})

    def on_update(self, n: int, rid: int):
        """Result rid changed outside the panes (an export started or ended): its block again, the card too."""
        r = self.mem.result(n, rid)
        if r is not None:
            emit({"t": "rerender", "c": n, "r": rid, **rd.render(r)})
        self.dirty.set()

    def rerender(self, n: int, rid: int, fn):
        r = self.mem.update_result(n, rid, fn)
        if r is not None:
            emit({"t": "rerender", "c": n, "r": rid, **rd.render(r)})

    def cell(self, n: int, rid: int, row: int, col: int):
        r = self.mem.result(n, rid)
        if not r:
            return
        rows = r.get("rows") or []
        if not (0 <= row < len(rows)):
            return
        v = rows[row]
        title = f"r{rid} row {row + 1}"
        if r.get("kind") == "rows":
            cols = r.get("columns") or []
            if 0 <= col < len(cols):
                title += f" · {cols[col]['name']} ({cols[col].get('db_type') or cols[col].get('type')})"
                v = v[col] if col < len(v) else None
            else:
                v = {c["name"]: (v[i] if i < len(v) else None) for i, c in enumerate(cols)}
        elif r.get("kind") == "docs" and isinstance(v, dict):
            cols = r.get("columns") or [{"name": k} for k in (rows[0] or {})]
            if 0 <= col < len(cols) and (r.get("view") or rd.default_view(r)) == "table":
                title += f" · {cols[col]['name']}"
                v = v.get(cols[col]["name"])
        if isinstance(v, (dict, list)):
            text = json.dumps(v, ensure_ascii=False, indent=2, default=str)
        else:
            text = "∅ (null)" if v is None else str(v)
        emit({"t": "cell", "title": title, "text": text})

    # ----- the agent's LLM calls, streamed to the LLM pane
    def tee(self, chat_fn):
        def call(messages, stop=lambda: False, on_delta=None, **kw):
            cy = dict(self.agent.cyc)
            head = (f"── c{cy.get('n')}.{cy.get('k')} · turn {cy.get('turn')}/{cy.get('turns')}" if cy else "── call")
            if kw.get("think") is False and cy:
                head += " · wrap-up"
            logw("")
            logw(head + f" · {when(utc_now())} ──", "KukaTurn")
            st = {"buf": "", "mode": "say", "last": time.time()}

            def flush():
                if st["buf"]:
                    emit({"t": "w", "b": "log", "text": st["buf"], "raw": True,
                          "hl": "KukaThink" if st["mode"] == "think" else None})
                    st["buf"], st["last"] = "", time.time()

            def delta(kind, text):
                if text:
                    if kind != st["mode"]:
                        if st["mode"] == "think":
                            st["buf"] += "\n"
                        flush()
                        st["mode"] = kind
                        if kind == "think":
                            st["buf"] = "💭 "
                    st["buf"] += text
                    if "\n" in st["buf"] or len(st["buf"]) > 160 or time.time() - st["last"] > 0.1:
                        flush()
                if on_delta:
                    on_delta(kind, text)

            try:
                return chat_fn(messages, stop=stop, on_delta=delta, **kw)
            finally:
                if st["mode"] == "think":
                    st["buf"] += "\n"
                flush()
                if stop():
                    emit({"t": "w", "b": "log", "text": " ✖ cancelled", "raw": True})
                emit({"t": "w", "b": "log", "text": "", "eos": True})

        return call

    def json_call(self, system: str, user: str) -> Optional[dict]:
        if not self.llm.ready():
            return None
        raw = self.raw_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                            think=False, max_tokens=600, temperature=0.1)
        return parse_json(raw)

    # ----- for the network interface
    def llm_ready(self) -> bool:
        return self.llm.ready()

    def conn_names(self) -> str:
        return ", ".join(f"{k} (kubernetes{', ' + str(v.get('guard')) if v.get('guard') not in (None, 'normal') else ''})"
                         for k, v in self.conns.items()) or "none configured yet"

    def describe_busy(self) -> str:
        cy = dict(self.agent.cyc)
        if cy:
            return (f"working on c{cy.get('n')} \"{clip(cy.get('title'), 60)}\": request {cy.get('k')}, turn "
                    f"{cy.get('turn')}/{cy.get('turns')} ({cy.get('act') or 'thinking'})")
        if self.agent.pending:
            return f"waiting for the user ({self.agent.pending['kind']})"
        return "idle"

    def has_net_work(self) -> bool:
        return bool(self.agent.busy)

    def dash_brief(self) -> str:
        mem = self.mem
        cur = mem.current
        bits = [f"clusters: {self.conn_names()}"]
        if cur and mem.exists(cur):
            c = mem.card(cur)
            last = next((r for r in reversed(c.get("requests") or []) if r.get("answer")), {})
            bits.append(f"context c{cur} \"{clip(c.get('title'), 70)}\" ({c.get('status')})")
            if last:
                bits.append(f"last answer: {clip(line1(last.get('answer')), 240)}")
            if c.get("next"):
                bits.append(f"next: {clip(c['next'], 160)}")
        return " · ".join(bits)

    def net_table(self) -> str:
        rows = [f"c{c['n']} {c.get('status')} \"{clip(c.get('title'), 60)}\"" for c in self.mem.cards()[-6:]]
        return "Contexts: " + ("; ".join(rows) if rows else "none")

    def net_steer(self, text: str, who: str) -> str:
        cur = self.mem.current
        if not (cur and self.mem.exists(cur)):
            return "no context yet"
        s = f"[from @{who}] {text}"
        if self.agent.busy:
            self.agent.steer.append(s)
            self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (read at the next turn)", "KukaMove", c=cur)
            return f"passed to c{cur}; read at the next turn"
        self.mem.steer(cur, s, "net")
        self.say(f"🌐 @{who} steers c{cur}: {clip(text, 200)} (kept for the next request: ===c)", "KukaMove", c=cur)
        return f"kept on c{cur} for its next request (the user starts it)"

    # ----- state
    def viewed(self) -> Optional[int]:
        v = self.view if self.view and self.mem.exists(self.view) else self.mem.current
        return v if v and self.mem.exists(v) else None

    def conn_states(self) -> List[dict]:
        out = []
        for name, cfg in self.conns.items():
            st = self.agent.cstate.get(name) or {}
            out.append({"name": name, "engine": st.get("engine") or "kubernetes", "status": st.get("status") or "?",
                        "version": st.get("version") or "", "error": st.get("error") or "", "via": st.get("via") or "",
                        "guard": cfg.get("guard") or "normal", "watch": bool(cfg.get("watch")),
                        "context": cfg.get("context") or ""})
        return out

    def emit_state(self):
        a, llm, mem = self.agent, self.llm, self.mem
        p = a.pending
        st = {"t": "state", "busy": bool(a.busy), "dbusy": bool(a.dbusy), "cyc": dict(a.cyc) or None,
              "pending": {"kind": p["kind"], "text": p["text"], "c": p.get("c")} if p and not p["event"].is_set()
              else None, "awaiting": self.awaiting, "auto_yes": bool(a.auto_yes), "think": bool(llm.think),
              "current": mem.current, "view": self.viewed(), "jobs": len(a.jobs), "conns": self.conn_states(),
              "llm": {"port": llm.port, "model": llm.model or "", "up": bool(llm.up), "ctx": llm.n_ctx},
              "graph": mem.graph.state(), "space": mem.space, "turns": self.args.turns, "net": self.iface.summary(),
              "exports": len(a.exports), "ops": self.ops_state()}
        js = json.dumps(st, sort_keys=True, ensure_ascii=False, default=str)
        if js != self.sent.get("state"):
            self.sent["state"] = js
            emit(st)

    # ----- RESOURCES (the clusters' trees; internally still "schema")
    def on_schema(self, conn: str):
        self.schema_v += 1
        self.dirty.set()

    def schema_msg(self, n: Optional[int]) -> dict:
        mem = self.mem
        m = mem.graph.m
        c = mem.card(n) if n else {}
        pinned = {p.get("id") for p in c.get("pinned") or []}
        touched = set()
        if n:
            for (t, b), _ in m.out.get(mem.cg(n), {}).items():
                if t == "TOUCHED":
                    touched.add(b)
        facts: Dict[str, int] = collections.Counter()
        for g, p in m.nodes.items():
            if p.get("_k") == "fact" and not p.get("resolved"):
                for (t, b), _ in m.out.get(g, {}).items():
                    if t == "ABOUT":
                        facts[b] += 1
        folds = mem.state.get("folds") or {}
        d = Doc()
        if not self.conns:
            d.add((" no clusters — ===a <name> <context> [kubeconfig] adds one (or edit ", "KukaDim"),
                  (conn_path(mem.home), "KukaFile"), (")", "KukaDim"))

        def walk(node: dict, depth: int, kids: dict, by: dict, conn: str):
            sid = node["id"]
            ks = kids.get(sid) or []
            kind = node["kind"]
            is_open = bool(folds.get(sid, default_open(node, self.conns.get(conn)))) and bool(ks)
            marker = ("▾ " if is_open else "▸ ") if ks else "  "
            og = mem.obj_gid(sid) if kind != "conn" else mem.conn_gid(conn)
            pin = sid in pinned
            mark = ("● ", "KukaPin") if pin else (("◦ ", "KukaTouched") if og in touched else ("  ", None))
            icon = ICON.get(kind, "·")
            shl = node_hl(node)
            parts = [("  " * depth, None), (marker, "KukaFold"), mark,
                     ((icon + " ") if icon else "", shl or KIND_HL.get(kind, "KukaSCol")),
                     (node["name"], ("KukaPinned" if pin else KIND_HL.get(kind, None)))]
            if kind == "conn":
                st = self.agent.cstate.get(conn) or {}
                cfg = self.conns.get(conn) or {}
                status = st.get("status") or "?"
                parts.append((f"  {node.get('detail') or cfg.get('context') or ''}", "KukaDim"))
                if cfg.get("guard") in ("prod", "readonly"):
                    parts.append((f"  {cfg['guard'].upper()}", "KukaWarn"))
                if status not in ("up",):
                    parts.append((f"  {status.upper()}" if status != "?" else "  not read yet (R)",
                                  "KukaErr" if status == "down" else "KukaWarn" if status != "?" else "KukaDim"))
                    if st.get("error"):
                        parts.append((f" {clip(st['error'], 80)}", "KukaDim"))
            elif node.get("detail"):
                parts.append((f"  {clip(node['detail'], 70)}", shl if shl in ("KukaDown", "KukaWarn") and
                              kind in ("pod", "node", "pvc") else "KukaDim"))
            if facts.get(og):
                parts.append((f"  ✎{facts[og]}", "KukaInsight"))
            d.add(*parts, row={"id": sid, "conn": conn, "kind": kind, "kids": bool(ks), "open": is_open, "pinned": pin,
                               "d": depth})
            if is_open:
                for k in ks[:SCHEMA_KIDS]:
                    if k in by:
                        walk(by[k], depth + 1, kids, by, conn)
                if len(ks) > SCHEMA_KIDS:
                    d.add(("  " * (depth + 1) + f"    … {len(ks) - SCHEMA_KIDS} more (ask kuka, or !get … -n …)",
                           "KukaDim"))

        for name in self.conns:
            s = mem.load_schema(name)
            by, kids = s.get("by_id") or {}, s.get("kids") or {}
            roots = [x for x in s.get("nodes") or [] if x["kind"] == "conn"]
            if roots:
                walk(roots[0], 0, kids, by, name)
            else:
                walk({"id": name, "kind": "conn", "name": name, "detail": "", "path": name}, 0, {}, {}, name)
            if s.get("ts"):
                d.add(("    read " + when(s["ts"]) + f" · {len(s.get('nodes') or [])} resources", "KukaWhen"))
        return d.msg("schema", c=n)

    # ----- CONTEXT
    def card_msg(self, n: Optional[int]) -> dict:
        mem = self.mem
        d = Doc()
        c = mem.card(n) if n else {}
        if not c:
            d.add((" no context yet — type a request in KUKA (i): it becomes the first context's goal", "KukaDim"))
            d.add((" or click resources in RESOURCES first: they are pinned to the context you start", "KukaDim"))
            return d.msg("card", c=None, title="", status="")
        d.add((f"c{n} ", "KukaCtxN"), (c.get("title") or "", "KukaName"))
        meta = [f"created {when(c.get('created'))}"]
        if c.get("updated"):
            meta.append(f"updated {when(c.get('updated'))}")
        meta.append(f"{int(c.get('archived') or 0) + len(c.get('requests') or [])} requests"
                    + (f" ({c['archived']} archived)" if c.get("archived") else "")
                    + f" · {len(c.get('results') or [])} results")
        d.add((" · ".join(meta), "KukaDim"))
        if c.get("conn"):
            st = self.agent.cstate.get(c["conn"]) or {}
            d.add(("cluster ", "KukaLabel"), (c["conn"], "KukaConnName"),
                  (f"  k8s {st.get('version')}" if st.get("version") else "", "KukaDim"),
                  (f"  {(self.conns.get(c['conn']) or {}).get('guard', '').upper()}"
                   if (self.conns.get(c["conn"]) or {}).get("guard") in ("prod", "readonly") else "", "KukaWarn"),
                  (f"  {str(st.get('status')).upper()}" if st.get("status") not in (None, "up") else "",
                   "KukaErr" if st.get("status") == "down" else "KukaWarn"),
                  (f"  · {c['conn_why']}" if c.get("conn_why") else "", "KukaDim"))
        if c.get("tail") and mem.exists(c["tail"]):
            tc = mem.card(c["tail"])
            d.add(("tail ", "KukaLabel"), (f"c{c['tail']} ", "KukaCtxN"), clip(tc.get("title"), 100),
                  row={"n": c["tail"]})
        inc = mem.incident(c["incident"]) if c.get("incident") else None
        if inc:
            d.sec("INCIDENT", f"i{inc['id']} · sev{inc.get('sev')} · {inc.get('status')}")
            d.add(("  ⚠ " if inc.get("status") != "resolved" else "  ✔ ", INC_HL.get(inc.get("status"), "KukaDim")),
                  (clip(inc.get("title"), 100), SEV_HL.get(inc.get("sev"))),
                  (f"  {inc.get('target')}", "KukaConnName"), row={"i": inc["id"]})
            for e in (inc.get("timeline") or [])[-8:]:
                d.para(e.get("text"), "KukaDim" if e.get("kind") != "status" else "KukaMove",
                       first=f"    {str(e.get('ts'))[11:19]} {e.get('kind')}: ", limit=2)
            for k in ("cause", "fix", "lesson"):
                if inc.get(k):
                    d.para(inc[k], "KukaMove" if k == "lesson" else "KukaSay", first=f"  {k}: ", limit=3)
        d.sec("GOAL")
        d.para(c.get("goal"), "KukaSay", first="  ", indent="  ", limit=10)
        if c.get("next"):
            d.sec("NEXT")
            d.para(c["next"], "KukaMove", first="  ➜ ", limit=5)
        pins = c.get("pinned") or []
        if pins:
            d.sec("PINNED", f"{len(pins)} · <CR> unpins")
            for p in pins:
                node = (mem.load_schema(p.get("conn")).get("by_id") or {}).get(p.get("id")) or {}
                d.add(("  ● ", "KukaPin"), (f"{ICON.get(p.get('kind'), '·') or '·'} ", KIND_HL.get(p.get("kind"))),
                      (p.get("path") or p.get("id"), "KukaPinned"), (f"  {p.get('conn')}", "KukaConnName"),
                      (f"  {clip(node.get('detail'), 60)}" if node else "  (gone from the cluster)", "KukaDim"),
                      row={"id": p.get("id"), "pin": True})
        objs = list(mem.objects_of(n).keys())
        facts = mem.facts_about(objs, 10)
        own = [dict(mem.graph.get(g), gid=g) for g in (c.get("facts") or [])[-10:] if mem.graph.get(g)]
        allf, seen = [], set()
        for f in own[::-1] + facts:
            if f["gid"] not in seen:
                seen.add(f["gid"])
                allf.append(f)
        if allf:
            d.sec("FACTS", f"{len(allf)} · what is known about this context's resources")
            for f in allf[:14]:
                kind = f.get("kind") or "fact"
                res = bool(f.get("resolved"))
                d.para(f.get("text"), "KukaDim" if res else FACT_HL.get(kind, None),
                       first=f"  {'✔' if res else '✎'} {kind}{' (resolved)' if res else ''}: ", limit=3,
                       first_hl="KukaDim" if res else "KukaInsight")
        ms = c.get("measures") or []
        if ms:
            d.sec("BENCH", f"{len(ms)} measures · p50")
            top = max(float(x.get("p50") or 0) for x in ms) or 1.0
            for x in ms[-10:]:
                p50 = float(x.get("p50") or 0)
                d.add(("  ", None), (f"{clip(x.get('label') or '—', 8):<8} ", "KukaLabel"),
                      (f"{rd.fmt_ms(p50):>9} ", "KukaHeat5"), (rd.bar(p50 / top, 16) or "▏", "KukaBar"),
                      (f"  p95 {rd.fmt_ms(x.get('p95'))}", "KukaDim"), (f"  r{x.get('r')}", "KukaRid"),
                      (f"  {clip(line1(x.get('fp')), 60)}", "KukaQuery"), row={"r": x.get("r")})
        exps = c.get("exports") or []
        running = [(rid, j) for rid, j in list(self.agent.exports.items()) if j.get("n") == n]
        if exps or running:
            d.sec("EXPORTS", f"{len(exps)} files" + (f" · {len(running)} being written" if running else ""))
            for rid, j in running:
                d.add(("  ⇩ ", "KukaExport"), (f"r{rid} ", "KukaRid"), ("writing… ", "KukaExport"),
                      (rd.home_path(j.get("path")), "KukaFile"), row={"r": rid})
            for x in exps[::-1][:12]:
                there = os.path.exists(str(x.get("path") or ""))
                d.add(("  ⇩ ", "KukaExport"), (f"r{x.get('r')} ", "KukaRid"),
                      (f"{rd.fmt_num(x.get('rows'))} {rd.export_unit(x.get('format'))} · {x.get('format')} · "
                       f"{rd.human_bytes(x.get('bytes'))} ",
                       "KukaMeta"), (rd.home_path(x.get("path")), "KukaFile" if there else "KukaDim"),
                      ("" if there else "  (gone)", "KukaWarn"),
                      ("" if x.get("complete") else f"  ⚠ {x.get('note') or 'partial'}", "KukaWarn"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
                d.add(("      ", None), (clip(line1(x.get("q")), 110), "KukaQuery"),
                      row={"file": x.get("path"), "r": x.get("r")} if there else {"r": x.get("r")})
        bks = c.get("backups") or []
        if bks:
            d.sec("BACKUPS", f"{len(bks)}")
            for b in bks[::-1][:8]:
                there = os.path.isfile(str(b.get("path") or ""))
                d.add(("  ⛃ ", "KukaOk" if b.get("ok") else "KukaErr"), (f"b{b.get('b')} ", "KukaRid"),
                      (f"{b.get('conn')} ", "KukaConnName"),
                      (f"{','.join(b.get('namespaces') or [])} " if b.get("namespaces") else "", "KukaSDb"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else f"FAILED {clip(b.get('error'), 80)} ",
                       "KukaMeta" if b.get("ok") else "KukaErr"),
                      ("✔ checked " if b.get("verified") else "✘ check failed " if b.get("verified") is False else "",
                       "KukaDim" if b.get("verified") is not False else "KukaWarn"),
                      (rd.home_path(b.get("path")) if b.get("path") else "", "KukaFile" if there else "KukaDim"),
                      row={"file": b.get("path")} if there else None)
        tools = c.get("tools") or []
        if tools:
            d.sec("TOOLS")
            for t in tools:
                spec = mem.tool(t.get("name")) or {}
                d.add(("  ⚒ ", "KukaAct"), (t.get("name") or "", "KukaName"),
                      (f"({', '.join(spec.get('params') or [])}) v{spec.get('version')}", "KukaDim"),
                      (f"  {'made here' if t.get('made') else 'used'} · {clip(spec.get('description'), 80)}",
                       "KukaDim"))
        mags = {int(k): e for k, e in (c.get("magnets") or {}).items() if mem.exists(int(k))}
        live = sorted((k for k, e in mags.items() if e.get("state") == "magnet"), key=lambda k: -float(mags[k]["s"]))
        near = sorted((k for k, e in mags.items() if e.get("state") != "magnet"), key=lambda k: -float(mags[k]["s"]))
        if mags:
            d.sec("MAGNETS", f"{len(live)} pinned · {len(near)} pulling · <CR> shows · m pins / lets go")
            top = max([self.agent.mag_promote()] + [float(e.get("s") or 0) for e in mags.values()])
            for k in live:
                e = mags[k]
                d.add(("  🧲 ", "KukaMagnet"), (f"c{k} ", "KukaCtxN"), (clip(mem.card(k).get("title"), 60), "KukaName"),
                      (f"  {float(e.get('s') or 0):.1f} ", "KukaMagnet"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                          "KukaMagnet"),
                      (f"  read {when(e.get('pulled'))[5:]}" if e.get("pulled") else "  not read yet", "KukaWhen"),
                      row={"n": k, "mag": "magnet"})
                if e.get("why"):
                    d.add(("     ", None), (clip(e["why"], 110), "KukaDim"), row={"n": k, "mag": "magnet"})
                for x in e.get("extract") or []:
                    d.para(x, "KukaSay", first="     · ", indent="       ", limit=3, first_hl="KukaMagnet",
                           row={"n": k, "mag": "magnet"})
            for k in near[:5]:
                e = mags[k]
                cool = " · cooled off" if e.get("cool") else ""
                d.add(("  ◌ ", "KukaDim"), (f"c{k} ", "KukaCtxN"), (clip(mem.card(k).get("title"), 60), None),
                      (f"  {float(e.get('s') or 0):.1f} ", "KukaDim"), (rd.bar(float(e.get("s") or 0) / top, 8),
                                                                       "KukaDim"),
                      (f"  {clip(e.get('why'), 60)}{cool}", "KukaDim"), row={"n": k, "mag": "near"})
        nb = [x for x in mem.neighbours(n, 6 + len(live)) if x["n"] not in live][:6]
        if nb:
            d.sec("NEIGHBOURS", "contexts around this one and what they found")
            for x in nb:
                d.add(("  ⇄ ", "KukaMove"), (f"c{x['n']} ", "KukaCtxN"), (clip(x.get("title"), 70), None),
                      (f"  {', '.join(x.get('why') or [])}", "KukaDim"), row={"n": x["n"]})
                if x.get("shared"):
                    d.add(("     shares ", "KukaDim"), (", ".join(x["shared"]), "KukaSTable"), row={"n": x["n"]})
                if x.get("answer"):
                    d.para(line1(x["answer"], 300), None, first="     → ", indent="       ", limit=2,
                           row={"n": x["n"]})
                for f in x.get("facts") or []:
                    d.para(line1(f, 200), "KukaInsight", first="     ✎ ", limit=1, first_hl="KukaInsight",
                           row={"n": x["n"]})
                for e in x.get("exports") or []:
                    d.add(("     ⇩ ", "KukaExport"), (f"r{e.get('r')} {rd.fmt_num(e.get('rows'))} {rd.export_unit(e.get('format'))} ", "KukaMeta"),
                          (rd.home_path(e.get("path")), "KukaFile"), row={"file": e.get("path"), "n": x["n"]})
                if x.get("measure"):
                    mm = x["measure"]
                    d.add(("     ⏱ ", "KukaDim"), (f"{mm.get('label') or 'bench'} p50 {rd.fmt_ms(mm.get('p50'))}",
                                                   "KukaHeat5"), (f"  {clip(line1(mm.get('fp')), 60)}", "KukaQuery"),
                          row={"n": x["n"]})
        links = [ln for ln in c.get("links") or [] if not (mem.n_of(ln.get("gid")) and
                                                          any(x["n"] == mem.n_of(ln.get("gid")) for x in nb))]
        if links:
            d.sec("RECALLED", "when the context opened")
            for ln in links[:6]:
                k = mem.n_of(ln.get("gid"))
                d.add(("  ⤳ ", "KukaMove"), clip(ln.get("line"), 200), (f"  {ln.get('why') or ''}", "KukaDim"),
                      row={"n": k} if k else None)
        reqs = c.get("requests") or []
        if c.get("digest"):
            d.sec("DIGEST", f"{c.get('archived')} older requests archived (===hi searches them)")
            d.para(c["digest"], "KukaDim", first="  ", indent="  ", limit=10)
        if reqs:
            d.sec("REQUESTS", str(len(reqs)))
            for r in reqs[-6:]:
                d.para(r.get("text"), "KukaUser", first=f"  » {when(r.get('ts'))[5:]} ", limit=2)
                if r.get("answer"):
                    d.para(r.get("answer"), "KukaSay" if r.get("end") == "done" else "KukaWarn", first="    ◆ ",
                           indent="      ", limit=4, first_hl="KukaDone")
                if r.get("results"):
                    d.add(("      results ", "KukaDim"), (" ".join(f"r{x}" for x in r["results"][-12:]), "KukaRid"),
                          row={"r": r["results"][-1]})
        return d.msg("card", c=n, title=c.get("title") or "", status=c.get("status") or "", conn=c.get("conn") or "",
                     magnets=len(live))

    # ----- OPS: the clusters
    def ops_interval(self) -> float:
        """The monitor's period in seconds (0: off)."""
        o = self.ops
        if getattr(o, "thread", None) is None:
            return 0.0
        iv = getattr(o, "interval", 0)
        try:
            return float(iv() if callable(iv) else iv or 0)
        except (TypeError, ValueError):
            return 0.0

    def ops_wake(self):
        """Look at the clusters again now (ops.refresh: in the monitor's thread, or one of its own when it is off)."""
        w = getattr(self.ops, "wake", None)
        try:
            if callable(getattr(self.ops, "refresh", None)):
                self.ops.refresh()
            elif callable(w):
                w()
            elif w is not None and hasattr(w, "set"):
                w.set()
        except Exception:  # noqa: BLE001
            pass

    def ops_watched(self) -> List[str]:
        try:
            return [x for x in self.ops.watched() if x in self.conns]
        except Exception:  # noqa: BLE001
            return [k for k, v in self.conns.items() if v.get("watch")]

    def ops_state(self) -> dict:
        snap = dict(getattr(self.ops, "snap", None) or {})
        watched = self.ops_watched()
        looks = [snap[c] for c in watched if isinstance(snap.get(c), dict)]
        return {"clusters": len(watched), "up": sum(1 for x in looks if x.get("up")),
                "down": sum(1 for x in looks if not x.get("up") and not x.get("stopped")),
                "notwell": sum(len(x.get("problems") or []) for x in looks),
                "workloads": sum(len(x.get("workloads_down") or []) for x in looks),
                "nodes_bad": sum(1 for x in looks for nd in x.get("nodes") or [] if not nd.get("ready")),
                "incidents": len(self.mem.incidents(("open", "investigating"))),
                "monitor": self.ops_interval(), "magnets": bool(self.agent.magnets_on),
                "ts": max([str(x.get("ts") or "") for x in looks] or [""]) or None}

    def ops_msg(self) -> dict:
        o, mem = self.ops, self.mem
        snap = dict(getattr(o, "snap", None) or {})
        series = dict(getattr(o, "series", None) or {})
        st = self.ops_state()
        watched = self.ops_watched()
        d = Doc()
        iv = st["monitor"]
        d.add(("monitor ", "KukaLabel"), (f"every {iv:.0f} s" if iv else "off (===mon on)", "KukaDim" if iv else
                                          "KukaWarn"),
              (f" · watching {len(watched)} of {len(self.conns)} clusters", "KukaDim"),
              (f" · seen {when(st['ts'])}" if st.get("ts") else "", "KukaWhen"))
        names = watched + [k for k in self.conns if k not in watched]
        d.sec("CLUSTERS", f"{len(watched)} watched · <CR> its tree · B back up · ===mon + / - <cluster>")
        nw = min(28, max([12] + [len(x) for x in names]))
        if not names:
            d.add(("  no clusters — ===a <name> <context> [kubeconfig]", "KukaDim"))
        for name in names:
            cfg = self.conns.get(name) or {}
            x = snap.get(name) if name in watched else None
            row = {"conn": name}
            guard = ("  " + str(cfg.get("guard")).upper()) if cfg.get("guard") in ("prod", "readonly") else ""
            if not isinstance(x, dict):
                cst = self.agent.cstate.get(name) or {}
                d.add((" ○ ", "KukaDim"), (f"{name:<{nw}} ", "KukaConnName"),
                      ("not looked at yet" if name in watched else "not watched", "KukaDim"),
                      (f"  {cst.get('status')}" if cst.get("status") else "", "KukaDim"), (guard, "KukaWarn"),
                      row=row)
                continue
            up = bool(x.get("up"))
            nodes = x.get("nodes") or []
            pods = x.get("pods") or {}
            sr = series.get(name) or {}
            nbad = sum(1 for nd in nodes if not nd.get("ready"))
            notwell = len(x.get("problems") or [])
            wdown = len(x.get("workloads_down") or [])
            if not up and x.get("stopped"):        # a minikube container stopped on purpose: started on use
                d.add((" ⏸ ", "KukaDim"), (f"{name:<{nw}} ", "KukaConnName"), ("stopped ", "KukaWarn"),
                      (f"minikube {cfg.get('minikube')}: started when you use it", "KukaDim"), (guard, "KukaWarn"),
                      row=row)
                continue
            if not up:
                d.add((" ✘ ", "KukaDown"), (f"{name:<{nw}} ", "KukaConnName"), ("DOWN ", "KukaDown"),
                      (clip(x.get("error") or "the API does not answer", 90), "KukaDim"), (guard, "KukaWarn"),
                      row=row)
                continue
            well = not (nbad or notwell or wdown)
            d.add((" ● " if well else " ◐ ", "KukaUp" if well else "KukaWarn"), (f"{name:<{nw}} ", "KukaConnName"),
                  (f"k8s {x.get('version') or '?'} ", "KukaDim"),
                  (f"nodes {len(nodes) - nbad}/{len(nodes)} ", "KukaDown" if nbad else "KukaMeta"),
                  (f"pods {pods.get('running', '?')}/{pods.get('total', '?')} ", "KukaMeta"),
                  (f"⚠ {notwell} not well " if notwell else "", "KukaWarn"),
                  (f"⚠ {wdown} unavailable " if wdown else "", "KukaWarn"),
                  (f"cpu {x['cpu_pct']:.0f}% " if isinstance(x.get("cpu_pct"), (int, float)) else "", "KukaMeta"),
                  (spark_of(sr.get("cpu")), "KukaBar"),
                  (f"mem {x['mem_pct']:.0f}% " if isinstance(x.get("mem_pct"), (int, float)) else "", "KukaMeta"),
                  (spark_of(sr.get("mem")), "KukaBar"),
                  (rd.fmt_ms(x.get("ms")) if x.get("ms") is not None else "", "KukaDim"), (guard, "KukaWarn"),
                  row=row)
            for nd in nodes:
                if not nd.get("ready") or nd.get("pressure") or nd.get("unschedulable"):
                    d.add(("     ▣ ", "KukaDown" if not nd.get("ready") else "KukaWarn"), (nd.get("name") or "?", None),
                          ("  NOT READY" if not nd.get("ready") else "", "KukaDown"),
                          ("  " + ",".join(nd.get("pressure") or []) if nd.get("pressure") else "", "KukaWarn"),
                          ("  cordoned" if nd.get("unschedulable") else "", "KukaWarn"),
                          row={"conn": name, "id": f"{name}/node/{nd.get('name')}"})
        bad = [(c, p) for c in watched if isinstance(snap.get(c), dict) for p in snap[c].get("problems") or []]
        wl = [(c, w) for c in watched if isinstance(snap.get(c), dict) for w in snap[c].get("workloads_down") or []]
        evs = sorted(((c, e) for c in watched if isinstance(snap.get(c), dict) for e in snap[c].get("events") or []),
                     key=lambda ce: str(ce[1].get("ts") or ""), reverse=True)
        if bad or wl or evs:
            d.sec("NOT WELL", f"{len(bad)} pods · {len(wl)} workloads · <CR> pins · L logs · K describe")
            many = len(watched) > 1
            pw = min(48, max([10] + [len(f"{p.get('ns')}/{p.get('name')}") for _, p in bad[:30]]))
            for c, p in bad[:30]:
                ref = f"{p.get('ns')}/{p.get('name')}"
                d.add(("  ▪ ", node_hl({"kind": "pod", "meta": {"problem": p.get("problem")}}) or "KukaDown"),
                      (f"{ref:<{pw}} ", None),
                      (f"{clip(p.get('problem'), 40):<22} ", node_hl({"kind": "pod", "meta": {"problem": p.get(
                          "problem")}}) or "KukaDown"),
                      (f"↻{p.get('restarts')} " if p.get("restarts") else "", "KukaWarn"),
                      (f"{p.get('owner')} " if p.get("owner") else "", "KukaDim"),
                      (f"on {p.get('node')} " if p.get("node") else "", "KukaDim"),
                      (f"{p.get('age')} " if p.get("age") else "", "KukaWhen"),
                      (f"  {c}" if many else "", "KukaConnName"),
                      row={"conn": c, "pod": ref, "id": f"{c}/pod/{ref}", "ref": f"pod/{p.get('name')}",
                           "ns": p.get("ns")})
            if len(bad) > 30:
                d.add((f"    … {len(bad) - 30} more (===st problems)", "KukaDim"))
            for c, w in wl[:12]:
                ref = f"{w.get('ns')}/{w.get('name')}"
                d.add(("  " + ICON.get(str(w.get("kind")), "◇") + " ", "KukaWarn"),
                      (f"{w.get('kind')} {ref} ", None),
                      (f"{w.get('ready')}/{w.get('desired')} ready", "KukaWarn"),
                      (f"  {c}" if many else "", "KukaConnName"),
                      row={"conn": c, "id": f"{c}/{w.get('kind')}/{ref}", "ref": f"{w.get('kind')}/{w.get('name')}",
                           "ns": w.get("ns")})
            for c, e in evs[:6]:
                d.add(("    ", None), (str(e.get("ts") or "")[11:19] + " ", "KukaWhen"),
                      (f"{e.get('reason')} ", "KukaLogWarn"), (f"{e.get('ns')}/{e.get('object')} ", "KukaDim"),
                      (clip(line1(e.get("message")), 80), None),
                      (f" ×{e.get('count')}" if (e.get("count") or 0) > 1 else "", "KukaDim"),
                      (f"  {c}" if many else "", "KukaConnName"), row={"conn": c})
        incs = mem.incidents()
        live = [x for x in incs if x.get("status") != "resolved"]
        if incs:
            d.sec("INCIDENTS", f"{len(live)} not resolved · <CR> its context")
            for x in (live + [y for y in incs if y.get("status") == "resolved"][-5:])[::-1][:14]:
                d.add(("  ⚠ " if x.get("status") != "resolved" else "  ✔ ", INC_HL.get(x.get("status"), "KukaDim")),
                      (f"i{x['id']} ", "KukaRid"), (f"sev{x.get('sev')} ", SEV_HL.get(x.get("sev"), "KukaDim")),
                      (f"{x.get('status'):<13} ", INC_HL.get(x.get("status"), "KukaDim")),
                      (clip(x.get("title"), 70), None), (f"  {x.get('target')}" if x.get("target") else "",
                                                         "KukaConnName"),
                      (f"  {when(x.get('opened'))[5:]}", "KukaWhen"),
                      (f"  c{x['context']}" if x.get("context") else "", "KukaCtxN"),
                      row={"i": x["id"], "n": x.get("context")})
                if x.get("lesson"):
                    d.para(x["lesson"], "KukaMove", first="      lesson: ", limit=2, row={"i": x["id"],
                                                                                         "n": x.get("context")})
        bks = mem.backups()
        if bks:
            d.sec("BACKUPS", f"{len(bks)} · <CR> opens the file · ===rs <bN> [new|same] restores")
            for b in bks[::-1][:8]:
                v = b.get("verify") or {}
                ok = b.get("ok") and v.get("ok") is not False
                there = b.get("ok") and not b.get("removed") and os.path.isfile(str(b.get("path") or ""))
                d.add(("  ⛃ ", "KukaOk" if ok else "KukaErr"), (f"b{b['id']} ", "KukaRid"),
                      (f"{b.get('conn')} ", "KukaConnName"),
                      (f"{','.join(b.get('namespaces') or [])} " if b.get("namespaces") else "", "KukaSDb"),
                      (f"{when(b.get('ts'))[5:]} ", "KukaWhen"),
                      (f"{rd.human_bytes(b.get('bytes'))} " if b.get("ok") else "FAILED ", "KukaMeta" if b.get("ok")
                       else "KukaErr"),
                      (f"{b.get('objects')} objects " if b.get("objects") else "", "KukaDim"),
                      (("✔ " if v.get("ok") else "✘ " if v.get("ok") is False else "") + clip(v.get("detail") or
                                                                                           b.get("error"), 60),
                       "KukaDim" if ok else "KukaWarn"),
                      ("  (removed)" if b.get("removed") else "", "KukaDim"),
                      row={"b": b["id"], "file": b.get("path")} if there else {"b": b["id"]})
        au = [r for r in mem.audit_tail("", 200) if r.get("level") != "read" or not r.get("ok")][-8:]
        if au:
            d.sec("AUDIT", "the latest writes and failures (===au)")
            for r in au[::-1]:
                d.add(("  ", None), (str(r.get("ts"))[11:19] + " ", "KukaWhen"), (f"{r.get('who')} ", "KukaLabel"),
                      (f"{r.get('op')} ", "KukaAct"), (f"{r.get('target') or ''} ", "KukaConnName"),
                      ("ok " if r.get("ok") else "FAILED ", "KukaOk" if r.get("ok") else "KukaErr"),
                      (f"[{r.get('approval')}] " if r.get("approval") and r.get("approval") != "read" else "",
                       "KukaDim"), (clip(line1(r.get("text")), 90), "KukaQuery"), row={"n": r.get("c")}
                      if r.get("c") else None)
        return d.msg("ops", incidents=st["incidents"], down=st["down"], notwell=st["notwell"])

    # ----- CONTEXTS
    def ctxs_msg(self) -> dict:
        mem = self.mem
        cards = mem.cards()
        cur = mem.current
        by = {int(c["n"]): c for c in cards}
        kids: Dict[int, List[int]] = collections.defaultdict(list)
        roots = []
        for c in cards:
            t = c.get("tail")
            if t and int(t) in by:
                kids[int(t)].append(int(c["n"]))
            else:
                roots.append(int(c["n"]))
        d = Doc()
        if not cards:
            d.add((" no contexts yet", "KukaDim"))
        pull = {int(k): e for k, e in ((by.get(cur) or {}).get("magnets") or {}).items()
                if e.get("state") == "magnet"} if cur else {}

        def walk(n: int, depth: int):
            c = by[n]
            st = str(c.get("status") or "?")
            chips = [[st.upper(), f"{len(c.get('results') or [])} r", EDGE.get(st, "Old")]]
            if c.get("conn"):
                chips.append(["K8S", str(c["conn"]), "Old"])
            if n in pull:
                chips.insert(0, ["🧲", f"{float(pull[n].get('s') or 0):.1f}", "Mag"])
            d.add(("▶ " if n == cur else "  ", "KukaCur"), ("  " * depth + ("└ " if depth else ""), "KukaRule"),
                  (f"c{n:<3} ", "KukaCtxN"), (clip(c.get("title"), 90), "KukaName" if n == cur else None),
                  (f"  {when(c.get('updated') or c.get('created'))[5:]}", "KukaWhen"), row={"n": n, "chips": chips})
            for k in sorted(kids.get(n, []), reverse=True):
                walk(k, depth + 1)

        for r in sorted(roots, reverse=True):
            walk(r, 0)
        return d.msg("ctxs", cur=cur, total=len(cards))

    def render(self, force: bool = False):
        mem = self.mem
        base = os.path.join(mem.home, "contexts")
        sig = []
        try:
            for name in sorted(os.listdir(base)):
                p = os.path.join(base, name, "card.yaml")
                if os.path.isfile(p):
                    sig.append((name, os.path.getmtime(p)))
        except OSError:
            pass
        view = self.viewed()
        key = json.dumps([sig, mem.current, view, mem.graph.version, self.schema_v, self.ops_v,
                          [(k, (v or {}).get("status")) for k, v in self.agent.cstate.items()]], default=str)
        if not force and key == self.sent.get("render"):
            return
        self.sent["render"] = key
        for msg in (self.ctxs_msg(), self.card_msg(view), self.schema_msg(view), self.ops_msg()):
            js = json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str)
            if force or js != self.sent.get(msg["t"]):
                self.sent[msg["t"]] = js
                emit(msg)

    def ticker(self):
        last_cur = self.mem.current
        while self.running:
            self.dirty.wait(0.25)
            self.dirty.clear()
            try:
                cur = self.mem.current
                if cur != last_cur:
                    last_cur, self.view = cur, None
                if not self.llm.up and not self.agent.busy and time.time() - self.probe_t > 15:
                    self.probe_t = time.time()
                    self.llm.ready()
                self.emit_state()
                self.render()
            except Exception as e:  # noqa: BLE001
                logw(f"kuka: render error: {type(e).__name__}: {e}", "ErrorMsg")
                time.sleep(1)

    # ----- input
    def shell(self):
        while self.running:
            try:
                text, c = self.inputs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.on_input(text, c)
            except Exception as e:  # noqa: BLE001
                self.say(f"✘ {type(e).__name__}: {e}", "KukaErr", c=None)
            finally:
                self.tl.__dict__.pop("c", None)
            self.dirty.set()

    def ensure_context(self, text: str, c: Optional[int]) -> int:
        """A context for the user's own query when there is none yet (no LLM run)."""
        if c and self.mem.exists(c):
            return c
        cur = self.mem.current
        if cur and self.mem.exists(cur):
            return cur
        conn = next(iter(self.conns)) if len(self.conns) == 1 else ""
        n = self.mem.new_context(text, None, conn)["n"]
        self.say(f" ◆ context c{n}: {clip(text, 80)} · {when(utc_now())} ", "KukaObj", c=n)
        return n

    def on_input(self, text: str, c: Optional[int] = None):
        t = text.strip()
        if not t:
            return
        a, mem = self.agent, self.mem
        cur = mem.current
        c = int(c) if isinstance(c, (int, float)) and mem.exists(int(c)) else None
        here = c or cur
        other = c is not None and c != cur
        head, _, rest = t.partition(" ")
        rest = rest.strip()
        self.tl.c = None

        def echo(where):
            self.say(f"» {t}", "KukaUser", c=where)

        # an answer to what kuka asks
        if a.pending and not head.startswith("===") and not t.startswith("!"):
            echo(a.pending.get("c") or here)
            a.answer(t)
            return
        if t.lower() in ("exit", "quit", ":q"):
            echo(None)
            return self.say("(kukaq or :KukaQuit stops kuka; q goes back to your tab)", "KukaDim", c=None)
        if head in ("===h", "===?") or t == "?":
            echo(None)
            self.say(core.HELP, None, c=None)
            return self.say(TUI_HELP, "KukaDim", c=None)
        if head in NET_CMDS:
            echo(None)
            return self.net_command(t)
        if head == "====":
            if not rest:
                echo(None)
                self.awaiting = True
                return self.say("◆ new context: type its goal — or ===x to stay on this one", "KukaObj", c=None)
            self.awaiting = False
            return self.new_context(rest, here)
        if head == "===x":
            echo(here)
            self.awaiting = False
            if a.busy or a.jobs:
                a.stop()
                return self.say("✖ stops after this turn", "KukaWarn", c=here)
            return self.say("(nothing running)", "KukaDim", c=here)
        if self.awaiting and not head.startswith("==="):
            self.awaiting = False
            return self.new_context(t, here)
        if head == "===g":
            n = int(rest.lstrip("c")) if rest.lstrip("c").isdigit() else 0
            echo(None)
            if not n:
                return self.say("===g <n>: go to context n (===l lists them)", "KukaWarn", c=None)
            self.view = None
            self.tl.c = n if mem.exists(n) else None
            a.goto(n)
            return
        if head == "===l":
            echo(None)
            for cc in mem.cards()[-30:]:
                self.say(f"  {'▶' if cc['n'] == cur else ' '} c{cc['n']:<3} {cc.get('status'):<8} "
                         f"{clip(cc.get('title'), 70)}" + (f"  ← c{cc['tail']}" if cc.get("tail") else "") +
                         f"  {when(cc.get('updated'))}", "KukaDim", c=None)
            return
        if head == "===t":
            echo(None)
            tools = mem.tools()
            if not tools:
                return self.say("no tools yet: kuka makes one (make_tool) when a job repeats", "KukaDim", c=None)
            for tl in tools:
                self.say(f"  ⚒ {tl['name']}({', '.join(tl.get('params') or [])}) v{tl.get('version')} "
                         f"[{tl.get('engine') or 'any'}] {clip(tl.get('description'), 100)} · by {tl.get('by')}",
                         "KukaAct", c=None)
                for i, s in enumerate(tl.get("steps") or [], 1):
                    self.say(f"      {i}. {clip(line1(s), 200)}", "KukaQuery", c=None)
            return
        if head == "===r":
            echo(here)
            hits = mem.recall(rest or (mem.card(here).get("goal") if here else ""), here, k=10)
            if not hits:
                return self.say("nothing recalled", "KukaDim", c=here)
            for h in hits:
                self.say(f"  ⤳ {clip(h['line'], 200)}  ({h['why']})", "KukaMove", c=here)
            return
        if head == "===n":
            echo(None)
            if rest.isdigit():
                self.args.turns = max(1, min(40, int(rest)))
            return self.say(f"turns per request: {self.args.turns}", "KukaDim", c=None)
        if head == "===k":
            echo(None)
            self.llm.think = not self.llm.think
            return self.say(f"thinking {'on' if self.llm.think else 'off'}", "KukaDim", c=None)
        if head == "===y":
            echo(None)
            a.auto_yes = not a.auto_yes
            return self.say("changes: " + ("run without asking (dangerous ones and guard: prod clusters still ask)"
                                           if a.auto_yes else "ask first"), "KukaWarn" if a.auto_yes else "KukaDim",
                            c=None)
        if head == "===m":
            echo(None)
            return self.say(f"graph: {mem.graph.sync()}", "KukaDim", c=None)
        if head == "===a":
            echo(None)
            return self.add_conn(rest)
        if head == "===s":
            echo(None)
            names = [rest] if rest else list(self.conns)
            for nm in names:
                if nm not in self.conns:
                    self.say(f"no cluster {nm} ({', '.join(self.conns) or 'none: ===a'})", "KukaWarn", c=None)
                    continue
                threading.Thread(target=lambda x=nm: self.say("⎈ " + a.refresh_schema(x, True), "KukaDim", c=None),
                                 daemon=True).start()
            return
        if head == "===u":
            echo(here)
            if not here:
                return self.say("no context yet", "KukaWarn", c=None)
            if rest not in self.conns:
                return self.say(f"===u <cluster>: one of {', '.join(self.conns) or '(none: ===a)'}", "KukaWarn",
                                c=here)
            same = mem.card(here).get("conn") == rest
            a.set_conn(here, rest, "picked with ===u", by="you")   # it stays until a request names another one
            if same:
                self.say(f"c{here} works on {a.conn_line(rest)}", "KukaMove", c=here)
            return
        if head == "===o":
            echo(here)
            if here and rest:
                mem.update(here, lambda cc: cc.__setitem__("title", clip(rest, 80)))
            return
        if head == "===fx":
            echo(here)
            k = a.stop_exports("stopped by the user", None if rest == "all" else here)
            return self.say(f"⇩ {k} export{'s' if k != 1 else ''} stop{'s' if k == 1 else ''}" if k else
                            "(no export running here; ===fx all: every context)", "KukaWarn" if k else "KukaDim",
                            c=here)
        if head == "===f" and (not rest or rest == "all"):
            echo(here)
            xs = mem.exports(None if rest == "all" or not here else here)
            run = [(rid, j) for rid, j in a.exports.items() if rest == "all" or j.get("n") == here]
            for rid, j in run:
                self.say(f"  ⇩ c{j['n']} r{rid} writing… → {rd.home_path(j['path'])}", "KukaMove", c=here)
            for x in xs[-30:]:
                there = os.path.exists(str(x.get("path") or ""))
                self.say(f"  ⇩ c{x.get('c')} r{x.get('r')} · {rd.fmt_num(x.get('rows'))} "
                         f"{rd.export_unit(x.get('format'))} · {x.get('format')} · "
                         f"{rd.human_bytes(x.get('bytes'))} → {rd.home_path(x.get('path'))}"
                         + ("" if there else " (gone)") + ("" if x.get("complete") else f" ⚠ {x.get('note')}"),
                         "KukaDim" if there else "KukaWarn", c=here)
            if not xs and not run:
                self.say("no exports here yet: ===f [csv|jsonl|raw] [@cluster] <cmd> writes a command's whole output "
                         "to a file (get … → csv, -o json → jsonl, logs / text → raw); a big result goes to one by "
                         "itself" + ("" if rest == "all" else " · ===f all: every context"),
                         "KukaDim", c=here)
            return
        if head in ("===ct", "===dk"):
            echo(None)
            return self.say(f"{head} is gone: kuka works on Kubernetes — !<kubectl command> (!get pods -A), ===lg "
                            "<pod|kind/name>, ===ps", "KukaWarn", c=None)
        if head in ("===lg", "===ps", "===bk", "===rs", "===pv", "===pf", "===mon", "===in", "===ir", "===au",
                    "===hi", "===mg"):
            return self.ops_command(t, head, rest, c, here)
        if head in ("===e", "===b", "===st", "===f") or t.startswith("!"):
            return self.direct(t, head, rest, c)
        if head == "===c":
            n = here
            if not n:
                return self.say("no context yet: type a request", "KukaWarn", c=None)
            self.tl.c = n
            echo(n)
            cc = mem.card(n)
            text = rest or (f"continue: {cc['next']}" if cc.get("next") else "continue where you stopped")
            return self.switch(n, text) if other else a.ask(n, text)
        if head.startswith("==="):
            echo(None)
            return self.say(f"unknown command {head} (===h)", "KukaWarn", c=None)
        # a plain line: the first goal, a request for context c, or steering while it works
        if not here:
            return self.new_context(t, None)
        if other:
            self.tl.c = c
            echo(c)
            return self.switch(c, t)
        self.tl.c = here
        if a.busy and (a.cyc or {}).get("n") == here:
            echo(here)
            a.steer.append(t)
            return self.say("   ↪ kuka reads it at the next turn", "KukaDim", c=here)
        return a.submit(here, t)   # it stays here: the worker echoes it, moves the magnets, works it

    def ops_command(self, t: str, head: str, rest: str, c: Optional[int], here: Optional[int]):
        """The clusters: logs, status, profiles, backups, restores, provisioning, the monitor, incidents, the audit,
        the archived history, routing."""
        a, mem, o = self.agent, self.mem, self.ops

        def target() -> int:
            n = self.ensure_context(t, c)
            self.tl.c = n
            self.say(f"» {t}", "KukaUser", c=n)
            return n

        def at(text: str) -> Tuple[str, str]:
            """@cluster first: (cluster, the rest)."""
            m = re.match(r"^@([\w.-]+)\s*(.*)$", text, re.S)
            return (m.group(1), m.group(2).strip()) if m else ("", text.strip())

        if head == "===lg":
            conn, body = at(rest)
            parts = body.split()
            if not parts:
                return self.say("===lg [@cluster] <pod|kind/name|ns/kind/name> [tail] [grep words]  e.g. ===lg "
                                "deploy/web 300 error · ===lg shop/pod/web-7d9f-x2", "KukaWarn", c=None)
            if conn and conn not in self.conns:
                return self.say(f"no cluster {conn} ({', '.join(self.conns)})", "KukaWarn", c=None)
            tail = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
            grep = " ".join(parts[2:] if len(parts) > 1 and parts[1].isdigit() else parts[1:])
            ref = parts[0]
            on = conn or (mem.card(here).get("conn") if here else "") or \
                (next(iter(self.conns)) if len(self.conns) == 1 else "")
            if ref.count("/") <= 1 and on in self.conns:     # no namespace given: the tree knows where it is
                try:
                    node = mem.find_object(on, ref)
                except Exception:  # noqa: BLE001
                    node = None
                ns = ((node or {}).get("meta") or {}).get("ns")
                if node and ns and node.get("kind") in LOGGABLE:
                    ref = f"{ns}/{node['kind']}/{node['name']}"
            n = target()
            if ref != parts[0]:
                self.say(f"   ({parts[0]} → {ref})", "KukaDim", c=n)
            return a.run_direct(n, "logs", ref, conn, {"tail": tail, "grep": grep})
        if head == "===ps":
            return a.run_direct(target(), "status", "", "", {})
        if head == "===pf":
            conn, ref = at(rest)
            if not ref:
                return self.say("===pf [@cluster] <resource>: what its pods look like (restarts, resources, images, "
                                f"nodes) — a {', '.join(k8s.PROFILABLE)}", "KukaWarn", c=None)
            return a.run_direct(target(), "profile", ref, conn, {})
        if head == "===bk":
            if not rest or rest in ("list", "all"):
                self.say(f"» {t}", "KukaUser", c=None)
                bks = mem.backups()
                for b in bks[-25:]:
                    v = b.get("verify") or {}
                    self.say(f"  ⛃ b{b['id']} {b.get('conn')} {','.join(b.get('namespaces') or [])} "
                             f"{when(b.get('ts'))} · "
                             + (f"{b.get('objects') or '?'} objects · {rd.human_bytes(b.get('bytes'))} · "
                                f"{'✔' if v.get('ok') else '✘' if v.get('ok') is False else '·'}"
                                f" {clip(v.get('detail'), 60)} → {rd.home_path(b.get('path'))}" if b.get("ok") else
                                f"FAILED: {clip(b.get('error'), 120)}") + (" (removed)" if b.get("removed") else ""),
                             "KukaDim" if b.get("ok") else "KukaWarn", c=None)
                if not bks:
                    self.say("no backups yet: ===bk [cluster] [namespace …] takes one (the manifests, checked); "
                             "clusters.yaml backup: {every: 1d, keep: 7, namespaces: [shop]} schedules them", "KukaDim",
                             c=None)
                return
            words = rest.split()
            conn = words[0] if words[0] in self.conns else ""
            nss = words[1:] if conn else words
            if not conn:
                conn = (mem.card(here).get("conn") if here else "") or \
                    (next(iter(self.conns)) if len(self.conns) == 1 else "")
            if not conn:
                return self.say(f"===bk <cluster> [namespace …]: one of {', '.join(self.conns) or '(none: ===a)'}",
                                "KukaWarn", c=None)
            return a.run_direct(target(), "backup", conn, conn, {"namespaces": nss or None})
        if head == "===rs":
            parts = rest.split()
            if not parts or (len(parts) > 1 and parts[1] not in ("new", "same")):
                return self.say("===rs <bN> [new|same]: new (default) applies the backup into <namespace>-r<N> beside "
                                "the original; same over the original (asks every time)", "KukaWarn", c=None)
            return a.run_direct(target(), "restore", parts[0], "", {"target": parts[1] if len(parts) > 1 else "new"})
        if head == "===pv":
            conn, body = at(rest)
            parts = body.split()
            spec = pv_spec(parts)
            if not spec:
                return self.say("===pv [@cluster] <image|repo/chart> <name> [port] [namespace]  e.g. ===pv nginx:1.27 "
                                "web 80 kt-demo (a Deployment + Service) · ===pv bitnami/redis cache kt-demo (helm "
                                "install) · image:<ref> / chart:<ref> say which it is", "KukaWarn", c=None)
            if conn and conn not in self.conns:
                return self.say(f"no cluster {conn} ({', '.join(self.conns)})", "KukaWarn", c=None)
            return a.run_direct(target(), "provision", "", conn, spec)
        if head == "===mon":
            self.say(f"» {t}", "KukaUser", c=None)
            m = re.match(r"^([+-])\s*([\w.-]+)$", rest)
            if m:
                name, on = m.group(2), m.group(1) == "+"
                if name not in self.conns:
                    return self.say(f"no cluster {name} ({', '.join(self.conns) or 'none: ===a'})", "KukaWarn", c=None)
                try:
                    said = o.set_watch(name, on)
                except Exception as e:  # noqa: BLE001
                    return self.say(f"✘ {type(e).__name__}: {e}", "KukaErr", c=None)
                if said:
                    self.say(f"⎈ {said}", "KukaMove", c=None)
            elif rest in ("off", "0"):
                self.args.monitor = 0
            elif rest == "on" or not rest:
                self.args.monitor = self.args.monitor or 30
            elif re.match(r"^\d+(\.\d+)?$", rest):
                self.args.monitor = max(5.0, float(rest))
            else:
                return self.say("===mon on|off|<seconds> · ===mon + <cluster> / - <cluster>: watch it or not",
                                "KukaWarn", c=None)
            o.start()
            self.ops_wake()
            self.on_ops()
            iv = self.ops_interval()
            w = self.ops_watched()
            return self.say(f"monitor: {'every %.0f s' % iv if iv > 0 else 'off'} · watching "
                            + (", ".join(w) if w else "no cluster (===mon + <cluster>)"), "KukaDim", c=None)
        if head == "===in":
            self.say(f"» {t}", "KukaUser", c=None)
            if rest.startswith("open"):
                text = rest[4:].strip()
                if not text:
                    return self.say("===in open <what is wrong>", "KukaWarn", c=None)
                conn = (mem.card(here).get("conn") if here else "") or ""
                key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
                inc, _ = mem.open_incident(f"manual:{key}", text, 2, "", "manual", conn, "")
                n = mem.new_context(f"INCIDENT i{inc['id']} (sev2): {text}\nFind the cause from the evidence, fix it "
                                    "(with approval), then resolve the incident with the cause, the fix and the lesson.",
                                    None, conn)["n"]
                mem.update(n, lambda cc: cc.update(title=clip(f"⚠ i{inc['id']} {text}", 80)))
                mem.link_incident(inc["id"], n)
                self.view = None
                self.say(f" ⚠ INCIDENT i{inc['id']} · sev2 · {text} · {when(utc_now())} ", "KukaErr", c=n)
                self.say("   type here to investigate it (kuka works it like any request)", "KukaDim", c=n)
                return
            i = mem.incident_id(rest)
            if i:
                x = mem.incident(i)
                if not x:
                    return self.say(f"no incident i{i}", "KukaWarn", c=None)
                if x.get("context") and mem.exists(x["context"]):
                    self.view = None
                    a.goto(int(x["context"]))
                return
            incs = mem.incidents()
            for x in incs[-20:]:
                self.say(f"  {'⚠' if x.get('status') != 'resolved' else '✔'} i{x['id']} sev{x.get('sev')} "
                         f"{x.get('status'):<13} {when(x.get('opened'))[:16]} {clip(x.get('title'), 80)}"
                         + (f" · c{x['context']}" if x.get("context") else "")
                         + (f" · lesson: {clip(x.get('lesson'), 100)}" if x.get("lesson") else ""),
                         INC_HL.get(x.get("status"), "KukaDim"), c=None)
            if not incs:
                self.say("no incidents (the monitor opens them; ===in open <text> opens one yourself)", "KukaDim",
                         c=None)
            return
        if head == "===ir":
            i_s, _, body = rest.partition(" ")
            i = mem.incident_id(i_s)
            parts = [x.strip() for x in body.split("|")]
            if not i or len(parts) < 3 or not parts[0] or not parts[2]:
                return self.say("===ir <i> <cause> | <fix> | <lesson>", "KukaWarn", c=None)
            x = mem.incident(i)
            if not x:
                return self.say(f"no incident i{i}", "KukaWarn", c=None)
            n = x.get("context") or here
            self.say(f"» {t}", "KukaUser", c=n)
            mem.resolve_incident(i, parts[0], parts[1], parts[2], "you", n)
            mem.audit(who="you", op="incident", target=x.get("target") or "", text=f"i{i} resolved: {parts[0]}",
                      level="info", ok=True, c=n)
            self.on_ops()
            return self.say(f"   ✔ i{i} resolved; the lesson is kept: {clip(parts[2], 160)}", "KukaOk", c=n)
        if head == "===au":
            self.say(f"» {t}", "KukaUser", c=None)
            recs = mem.audit_tail(rest, 40)
            for r in recs:
                self.say("  " + core.ops_line(r), "KukaDim" if r.get("ok") else "KukaWarn", c=None)
            if not recs:
                self.say("no audit records" + (f" with {rest!r}" if rest else ""), "KukaDim", c=None)
            return
        if head == "===hi":
            if not here:
                return self.say("no context yet", "KukaWarn", c=None)
            self.say(f"» {t}", "KukaUser", c=here)
            hits = mem.history_search(here, rest, 12)
            for h in hits:
                self.say(f"  ⤺ {clip(h, 300)}", "KukaMove", c=here)
            if not hits:
                self.say("nothing in this context's history" + (f" matches {rest!r}" if rest else ""), "KukaDim",
                         c=here)
            return
        if head == "===mg":
            n = c or here
            self.say(f"» {t}", "KukaUser", c=n)
            if rest in ("on", "off"):
                a.magnets_on = rest == "on"
                return self.say("magnets " + ("on: the related contexts pull; a strong one is pinned and read" if
                                              a.magnets_on else "off: the context works alone"), "KukaDim", c=n)
            if not n:
                return self.say("no context yet", "KukaWarn", c=None)
            m = re.match(r"^([+-])\s*c?(\d+)$", rest)
            if m:
                out = a.set_magnet(n, int(m.group(2)), m.group(1) == "+")
                self.say("   " + out, "KukaMove" if m.group(1) == "+" else "KukaDim", c=n)
                if m.group(1) == "+" and not a.busy:
                    a.pull_now(n)
                return
            if rest:
                return self.say("===mg · ===mg + c3 · ===mg - c3 · ===mg on|off", "KukaWarn", c=n)
            mags = {int(k): e for k, e in (mem.card(n).get("magnets") or {}).items() if mem.exists(int(k))}
            if not mags:
                return self.say(f"   c{n} has no magnets or neighbours pulling yet" + ("" if a.magnets_on else
                                                                                    " (magnets are off)"), "KukaDim", c=n)
            for k, e in sorted(mags.items(), key=lambda kv: (kv[1].get("state") != "magnet", -float(kv[1].get("s") or 0))):
                on = e.get("state") == "magnet"
                self.say(f"   {'🧲' if on else '◌'} c{k} \"{clip(mem.card(k).get('title'), 60)}\" pull "
                         f"{float(e.get('s') or 0):.1f}" + (f" · read {when(e.get('pulled'))}" if e.get("pulled") else "")
                         + (f" · {clip(e.get('why'), 80)}" if e.get("why") else ""), "KukaMove" if on else "KukaDim",
                         c=n)
                for x in (e.get("extract") or []) if on else []:
                    self.say(f"      · {clip(x, 200)}", "KukaSay", c=n)
            return

    def new_context(self, text: str, tail: Optional[int]):
        self.view = None
        self.agent.new_context(text, tail)

    def switch(self, n: int, text: str):
        a = self.agent
        if a.busy:
            run = (a.cyc or {}).get("n") or self.mem.current
            self.say(f"   ✖ c{run} stops after this turn: you continue c{n}", "KukaWarn", c=run)
        if a.goto(n) and self.mem.current == n:
            a.ask(n, text)

    def direct(self, t: str, head: str, rest: str, c: Optional[int]):
        """The user's own command, dry run, bench, diagnostics or export: no LLM, a result in DATA."""
        a = self.agent
        conn = ""
        kind, extra = "query", {}
        if t.startswith("!"):
            q = t[1:].strip()
            m = re.match(r"^@([\w.-]+)\s+(.*)$", q, re.S)
            if m:
                conn, q = m.group(1), m.group(2)
        else:
            q = rest
            if head == "===f":
                kind = "export"
                mm = re.match(r"^(raw|csv|jsonl)\s+(.*)$", q, re.S | re.I)
                if mm:
                    extra["format"] = mm.group(1).lower()
                    q = mm.group(2)
            m = re.match(r"^@([\w.-]+)\s+(.*)$", q, re.S)
            if m:
                conn, q = m.group(1), m.group(2)
            if head == "===e":
                kind = "explain"
                if q.lower().startswith("analyze "):     # dbxa's habit: the dry run is the same
                    q = q[8:].strip()
            elif head == "===b":
                kind = "bench"
                mm = re.match(r"^(\d+)\s+(.*)$", q, re.S)
                if mm:
                    extra["n"] = max(1, min(int(mm.group(1)), 100))
                    q = mm.group(2)
            elif head == "===st":
                kind = "stats"
                topic, _, obj = q.partition(" ")
                q, extra["object"] = topic.strip().lower(), obj.strip()
        q = re.sub(r"^kubectl\s+", "", q.strip()) if not q.lstrip().startswith(("apiVersion", "---", "kind:")) else q
        if not q:
            return self.say({"stats": "===st <topic> [object]  (health nodes problems pods workloads events top "
                                      "capacity services storage …)",
                             "explain": "===e <command>: a dry run (server side) and the diff it would make",
                             "bench": "===b [n] <command>: how long it takes, n times",
                             "export": "===f [csv|jsonl|raw] [@cluster] <command>"}.get(kind, f"{head} needs a command"),
                            "KukaWarn", c=None)
        if conn and conn not in self.conns:
            return self.say(f"no cluster {conn} ({', '.join(self.conns)})", "KukaWarn", c=None)
        n = self.ensure_context(t, c)
        self.tl.c = n
        self.say(f"» {t}", "KukaUser", c=n)
        a.run_direct(n, kind, q, conn, extra)

    def add_conn(self, rest: str):
        """===a <name> <context> [kubeconfig]: a cluster (a kubeconfig context; kuka keeps no credentials)."""
        parts = rest.split()
        if len(parts) < 2 or not re.match(r"^[\w.-]+$", parts[0]):
            have = ""
            try:
                found = {v.get("context") for v in k8s.discover().values()} - \
                    {v.get("context") for v in self.conns.values()}
                have = (" · contexts not added yet: " + ", ".join(sorted(str(x) for x in found if x)[:8])) if found \
                    else ""
            except Exception:  # noqa: BLE001
                pass
            return self.say("===a <name> <context> [kubeconfig]  e.g. ===a mini minikube · ===a prod-eu "
                            "arn:aws:eks:eu-west-1:123:cluster/prod ~/.kube/config.prod" + have, "KukaWarn", c=None)
        name, ctx = parts[0], parts[1]
        kc = parts[2] if len(parts) > 2 else ""
        if kc and not os.path.isfile(os.path.expanduser(kc)):
            return self.say(f"✘ no kubeconfig {kc}", "KukaErr", c=None)
        old = self.conns.get(name) or {}
        cfg = dict(old, context=ctx)
        if kc:
            cfg["kubeconfig"] = kc
        cfg.setdefault("namespace", "default")
        cfg.setdefault("guard", "prod" if re.search(r"prod|prd|live", f"{name} {ctx}", re.I) else "normal")
        cfg.setdefault("watch", False)
        cfg.setdefault("auto", False)
        if old:
            self.say(f"⎈ {name}: context {old.get('context')} → {ctx}", "KukaMove", c=None)
        if cfg["guard"] == "prod" and not old:
            self.say(f"⚠ {name} looks like production: guard: prod (every change asks; clusters.yaml changes it)",
                     "KukaWarn", c=None)
        self.agent.add_conn(name, cfg)     # saved by conn_added, its resources read

    def net_command(self, t: str):
        cmd, _, arg = t.partition(" ")
        arg = arg.strip()
        if cmd == "===nj":
            name, _, purpose = arg.partition(" ")
            self.iface.join(name or None, purpose.strip() or None)
        elif cmd == "===nl":
            self.iface.leave()
        elif cmd == "===ns" and arg:
            self.iface.say(arg)
        elif cmd == "===nw":
            self.say(self.iface.net.who() if self.iface.connected else "not connected", "KukaDim", c=None)
        else:
            s = self.iface.summary()
            self.say(f"🌐 {'joined' if s['joined'] else 'not joined'} · "
                     f"{'connected' if s['connected'] else 'disconnected'} · {s['network'] or 'network'} {s['hub']} as "
                     f"@{s['name']} [{s['state']}]\n   ===nj [name] [purpose] join · ===nl leave · ===ns <text> say · "
                     "===nw who", "KukaDim", c=None)

    # ----- ops from the panes
    def on_op(self, msg: dict):
        op = msg.get("op")

        def num(k):
            v = msg.get(k)
            return int(v) if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()) else None

        n = num("c")
        mem = self.mem
        if op == "view":
            self.view = n
        elif op == "goto" and n:
            self.view = None
            self.inputs.put((f"===g {n}", None))
        elif op == "hist" and n:
            try:
                self.hist(n, bool(msg.get("all")))
            except Exception as e:  # noqa: BLE001
                emit({"t": "hist", "c": n, "lines": [f"(history: {type(e).__name__}: {e})"], "hls": [], "upto": 0})
            return
        elif op == "data" and n:
            try:
                self.data(n)
            except Exception as e:  # noqa: BLE001
                emit({"t": "data", "c": n, "lines": [f"(results: {type(e).__name__}: {e})"], "hls": [], "marks": [],
                      "upto": 0})
            return
        elif op == "refresh":
            self.sent.pop("state", None)
            self.render(force=True)
            return
        elif op == "ops":
            self.ops_wake()
            emit(self.ops_msg())
            return
        elif op in ("ops_logs", "ops_inspect", "profile", "backup", "obj"):
            return self.resource_op(op, msg, n)
        elif op == "incident":
            x = mem.incident(msg.get("i"))
            if x and x.get("context") and mem.exists(x["context"]):
                self.view = None
                self.inputs.put((f"===g {x['context']}", None))
        elif op == "pin":
            sid = str(msg.get("id") or "")
            target = n or self.viewed()
            if not sid:
                return
            if not target:
                kind, _, path = sid.partition("/")[2].partition("/")
                target = mem.new_context(f"work on {path or sid}", None, mem.conn_of(sid))["n"]
                self.say(f" ◆ context c{target}: work on {path or sid} (type its goal to start) · {when(utc_now())}",
                         "KukaObj", c=target)
            on = mem.pin(target, sid)
            kind, _, path = sid.partition("/")[2].partition("/")
            self.say(f"   {'● pinned' if on else '○ unpinned'} {kind} {path or sid}", "KukaMove" if on else "KukaDim",
                     c=target)
            self.schema_v += 1
        elif op == "fold":
            sid = str(msg.get("id") or "")
            if sid:
                conn = mem.conn_of(sid)
                node = (mem.load_schema(conn).get("by_id") or {}).get(sid) or {"kind": "conn"}
                folds = mem.state.setdefault("folds", {})
                folds[sid] = not bool(folds.get(sid, default_open(node, self.conns.get(conn))))
                mem.save_state()
                self.schema_v += 1
        elif op == "describe":
            sid = str(msg.get("id") or "")
            conn = mem.conn_of(sid)
            node = (mem.load_schema(conn).get("by_id") or {}).get(sid)
            if node:
                text = self.agent.describe_object(conn, node, full=True)
                fs = mem.facts_about([mem.obj_gid(sid)], 8, include_resolved=True)
                if fs:
                    text += "\n\nfacts:\n" + "\n".join(f"  {'✔' if f.get('resolved') else '✎'} ({f.get('kind')}) "
                                                       f"{f.get('text')}" for f in fs)
                emit({"t": "info", "title": f"{node['kind']} {node['path']}", "text": text})
        elif op == "schema":
            conn = str(msg.get("conn") or "")
            if conn in self.conns:
                threading.Thread(target=lambda: self.say("⎈ " + self.agent.refresh_schema(conn, True), "KukaDim",
                                                         c=None), daemon=True).start()
        elif op in ("view_result", "more") and n and num("r"):
            rid = num("r")

            def fn(r):
                if op == "more" and r.get("kind") in ("logs", "text"):
                    total = len(r.get("lines") or []) if r.get("kind") == "logs" else \
                        len(str(r.get("text") or "").split("\n"))
                    r["shown"] = min(total, int(r.get("shown") or rd.LOG_LINES) + 500)
                elif op == "more":
                    r["shown"] = min(len(r.get("rows") or []), int(r.get("shown") or rd.TABLE_ROWS) + 100)
                else:
                    cur = r.get("view") or rd.default_view(r)
                    cyc = {"rows": ["table", "record"], "docs": ["doc", "table"]}.get(r.get("kind"), [cur])
                    r["view"] = cyc[(cyc.index(cur) + 1) % len(cyc)] if cur in cyc else cyc[0]
            self.rerender(n, rid, fn)
            return
        elif op == "cell" and n and num("r") is not None:
            self.cell(n, num("r"), int(msg.get("row") or 0), int(msg.get("col") if msg.get("col") is not None
                                                                  else -1))
            return
        elif op == "query":
            q = str(msg.get("q") or "").strip()
            if q:
                kind = str(msg.get("kind") or "query")
                kind = "explain" if kind == "analyze" else kind if kind in ("query", "explain", "bench") else "query"
                conn = str(msg.get("conn") or "")
                if conn and conn not in self.conns:
                    return self.say(f"no cluster {conn} ({', '.join(self.conns)})", "KukaWarn", c=None)
                target = self.ensure_context(q, n)
                self.say(f"» {({'explain': '===e ', 'bench': '===b '}).get(kind, '!')}"
                         + (f"@{conn} " if conn else "") + clip(line1(q), 300)
                         + (f"  (+{q.count(chr(10))} lines)" if "\n" in q else ""), "KukaUser", c=target)
                self.agent.run_direct(target, kind, q, conn, {})
        elif op == "export" and n and num("r"):
            fmt = str(msg.get("format") or "").lower()
            why = self.agent.export_result(n, num("r"), fmt)
            if why:
                self.say(f"   ⇩ {why}", "KukaWarn", c=n)
        elif op == "exports_stop":
            k = self.agent.stop_exports("stopped by the user", n)
            self.say(f"   ⇩ {k} export{'s' if k != 1 else ''} stopped" if k else "   (no export running)",
                     "KukaWarn" if k else "KukaDim", c=n)
        elif op == "rerun" and n and num("r"):
            r = mem.result(n, num("r"))
            if r and r.get("query") and r.get("conn") in self.conns:
                kind = str(msg.get("kind") or "query")
                kind = "explain" if kind == "analyze" else kind if kind in ("query", "explain", "bench") else "query"
                self.say(f"» {kind} r{r['id']} again: {clip(line1(r['query']), 200)}", "KukaUser", c=n)
                self.agent.run_direct(n, kind, r["query"], r["conn"], {})
            elif r and str(r.get("what") or "").startswith("stats"):
                topic = str(r["what"]).split(" ", 1)[1] if " " in str(r["what"]) else ""
                self.agent.run_direct(n, "stats", topic, r.get("conn") or "", {})
        self.dirty.set()

    def resource_op(self, op: str, msg: dict, n: Optional[int]):
        """A key on a resource (RESOURCES, OPS): logs (L), describe (K / d), its YAML (y), profile (P), back up (B)."""
        mem = self.mem
        sid = str(msg.get("id") or "")
        conn = str(msg.get("conn") or "")
        if not sid and msg.get("pod") and conn:                   # OPS: "ns/name"
            sid = f"{conn}/pod/{msg['pod']}"
        if sid:
            conn, kind, ns, name = id_parts(sid)
        else:
            kind, ns, name = "conn", "", ""
        if conn not in self.conns:
            return self.say(f"no cluster {conn or '?'} ({', '.join(self.conns) or 'none: ===a'})", "KukaWarn", c=None)
        target = self.ensure_context(f"{op} {sid or conn}", n or self.viewed())
        self.tl.c = target
        if op == "backup":
            nss = [name] if kind == "namespace" else [ns] if ns else []
            self.say(f"» ===bk {conn}" + "".join(" " + x for x in nss), "KukaUser", c=target)
            self.agent.run_direct(target, "backup", conn, conn, {"namespaces": nss or None})
        elif op == "ops_logs":
            if kind not in LOGGABLE:
                return self.say("   L: logs of a pod or a workload (deployment, statefulset, daemonset, job, service)",
                                "KukaDim", c=target)
            ref = f"{ns}/{kind}/{name}" if ns else f"{kind}/{name}"
            self.say(f"» ===lg @{conn} {ref}", "KukaUser", c=target)
            self.agent.run_direct(target, "logs", ref, conn, {"tail": int(msg.get("tail") or 300)})
        elif op == "profile":
            node = (mem.load_schema(conn).get("by_id") or {}).get(sid) or {}
            if (node.get("kind") or kind) not in k8s.PROFILABLE:
                return self.say(f"   P: profile works on a {', '.join(k8s.PROFILABLE)}", "KukaDim", c=target)
            ref = f"{ns}/{kind}/{name}" if ns else f"{kind}/{name}"
            self.say(f"» ===pf @{conn} {ref}", "KukaUser", c=target)
            self.agent.run_direct(target, "profile", sid, conn, {})
        else:                                                          # ops_inspect · obj (describe / yaml)
            what = "describe" if op == "ops_inspect" else str(msg.get("what") or "describe")
            if kind in ("group", "conn") or not name:
                return self.say("   d / y / K: on a resource (a pod, a deployment, a node, a namespace …)", "KukaDim",
                                c=target)
            q = f"describe {kubectl_ref(kind, ns, name)}" if what == "describe" else \
                f"get {kubectl_ref(kind, ns, name)} -o yaml"
            self.say(f"» !@{conn} {q}", "KukaUser", c=target)
            self.agent.run_direct(target, "query", q, conn, {})
        self.dirty.set()

    def reader(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            t = msg.get("t")
            if t == "input":
                self.inputs.put((str(msg.get("text") or ""), msg.get("c")))
            elif t == "op":
                try:
                    self.on_op(msg)
                except Exception as e:  # noqa: BLE001
                    self.say(f"✘ {msg.get('op')}: {type(e).__name__}: {e}", "KukaErr", c=None)
            elif t == "cancel":
                self.awaiting = False
                if self.agent.busy or self.agent.pending or self.agent.jobs:
                    self.agent.stop()
                    self.say("✖ stops after this turn", "KukaWarn", c=None)
            elif t == "net":
                op = msg.get("op")
                if op == "join":
                    self.iface.join(msg.get("name"), msg.get("purpose"), msg.get("hub"), msg.get("network"))
                elif op == "leave":
                    self.iface.leave()
            elif t == "quit":
                break
        self.stop()

    def stop(self):
        if self.agent.busy:
            self.say("… saving where the work stands", "KukaDim", c=None)
        self.agent.shutdown(wait=20)
        self.running = False
        try:
            self.iface.net.close()
        except Exception:  # noqa: BLE001
            pass
        self.emit_state()
        emit({"t": "exit"})

    # ----- start
    def banner(self):
        mem, llm, args = self.mem, self.llm, self.args
        w = lambda s, hl=None: self.say(s, hl, c=None)  # noqa: E731
        w("==========================================", "KukaTitle")
        w(f" kuka {core.VERSION} — clusters · resources · diagnostics · dry runs · benches · tools · incidents · "
          "backups", "KukaTitle")
        w(f" llm    {llm.label() if llm.ready() else f'none at {args.host}:{llm.port} (yet)'}"
          f"{' · thinking' if llm.think else ''}")
        w(f" memory {mem.home} · space {mem.space}")
        w(f" graph  {mem.graph.sync() if mem.graph.mg else 'journal only (--no-memgraph)'}")
        if self.conns:
            nw = max(len(k) for k in self.conns)
            for name, cfg in self.conns.items():
                flags = [x for x in ("watch", "auto") if cfg.get(x)]
                guard = str(cfg.get("guard") or "normal")
                w(f" k8s    {name:<{nw}}  {clip(str(cfg.get('context') or '?'), 70)}"
                  + (f" ({cfg['kubeconfig']})" if cfg.get("kubeconfig") else "")
                  + f" · ns {cfg.get('namespace') or 'default'}" + (f" · guard {guard}" if guard != "normal" else "")
                  + (f" · {' '.join(flags)}" if flags else ""), "KukaWarn" if guard == "prod" else None)
            w(f"        {conn_path(mem.home)} · auto: read at start · watch: the monitor looks at it "
              "(===mon + / - <cluster>)", "KukaDim")
        else:
            w(f" k8s    no clusters — ===a <name> <context> [kubeconfig] (or edit {conn_path(mem.home)})", "KukaWarn")
        iv = float(getattr(args, "monitor", 0) or 0)
        watched = self.ops_watched()
        incs = mem.incidents(("open", "investigating"))
        w(" ops    " + (f"monitor every {iv:.0f} s on " + (", ".join(watched) if watched else "no cluster (===mon + "
                                                              "<cluster>)") if iv > 0 else "monitor off (===mon on)")
          + (f" · {len(incs)} open incidents" if incs else ""), "KukaWarn" if incs else None)
        w(f" magnet {'on: related contexts pull; strong ones are pinned and read (===mg)' if self.agent.magnets_on else 'off'}")
        if self.recovered:
            w(f" ⇩ cut short when kuka stopped: {', '.join(f'r{x}' for x in self.recovered)} (X in DATA writes them "
              "again)", "KukaWarn")
        w("==========================================", "KukaTitle")
        cur = mem.current
        if cur and mem.exists(cur):
            c = mem.card(cur)
            w(f"▶ c{cur} \"{clip(c.get('title'), 70)}\" · {c.get('status')} · {len(c.get('results') or [])} results"
              + (f" · next: {clip(c.get('next'), 120)}" if c.get("next") else ""), "KukaSay")
            w("  type to continue it · ==== a new context from here · CONTEXTS: <CR> goes to another", "KukaDim")
        else:
            w("Type a request: it becomes the first context's goal. Click RESOURCES to pin them. ===h help.",
              "KukaDim")

    def warm(self):
        """Read the resource tree (when missing or older than --schema-age) of the clusters with auto: true, one by
        one; the others on first use (===u, ===s <cluster>, R in RESOURCES, a request that names them)."""
        later = [k for k, v in self.conns.items() if not v.get("auto")]
        for name in [k for k, v in self.conns.items() if v.get("auto")]:
            if not self.running:
                return
            try:
                msg = self.agent.refresh_schema(name)
                self.say("⎈ " + msg, "KukaDim", c=None)
            except Exception as e:  # noqa: BLE001
                self.say(f"⎈ {name}: {type(e).__name__}: {line1(e, 160)}", "KukaWarn", c=None)
            self.dirty.set()
        if later:
            self.say(f"⎈ read on first use: {', '.join(later)} (===s <cluster> reads one now)", "KukaDim", c=None)


def size_arg(v: str) -> int:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", str(v), re.I)
    if not m:
        raise ValueError(f"a size: {v}")
    return int(float(m.group(1)) * 1024 ** " kmgt".index((m.group(2) or " ").lower()))


def build_parser():
    import argparse
    ap = argparse.ArgumentParser(description=f"kuka {core.VERSION}: a Kubernetes cluster engineer agent (backend of "
                                 "kuka.lua)")
    ap.add_argument("--host", default=os.getenv("HOST", "localhost"), help="LLM server host")
    ap.add_argument("--port", default=os.getenv("PORT", "8080"), help="LLM server port (first of a comma list)")
    ap.add_argument("--turns", type=int, default=8, help="turns per request (default 8)")
    ap.add_argument("--no-think", action="store_true", help="LLM thinking off")
    ap.add_argument("--max-tokens", type=int, default=1200, help="answer cap per turn (+ thinking room)")
    ap.add_argument("--max-prompt", type=int, default=30000, help="prompt chars at most (fitted to n_ctx)")
    ap.add_argument("--max-output", type=int, default=2500, help="chars of a result shown to the LLM")
    ap.add_argument("--links", type=int, default=6, help="links recalled when a context opens")
    ap.add_argument("--fetch", type=int, default=500, help="rows (objects, lines) kept per result")
    ap.add_argument("--timeout", type=float, default=30, help="seconds a kubectl / helm command may take")
    ap.add_argument("--schema-age", type=float, default=12, help="hours a cluster's resource tree is fresh at start")
    ap.add_argument("-y", "--yes", action="store_true", help="changes without asking (dangerous ones and guard: prod "
                    "clusters still ask)")
    ap.add_argument("--yes-danger", action="store_true", help="dangerous commands without asking (delete, drain …; "
                    "careful; guard: prod still asks)")
    ap.add_argument("--tools-auto", action="store_true", help="with -y: keep new tools without asking")
    ap.add_argument("--home", default=None, help=f"memory folder (default {core.HOME})")
    ap.add_argument("--memgraph", default=dg.DEFAULT_URI, help="bolt URI of Memgraph")
    ap.add_argument("--no-memgraph", action="store_true", help="the journal only (no Memgraph)")
    ap.add_argument("--no-minikube", action="store_true",
                    help="do not add minikube's profiles to clusters.yaml by themselves (entries with minikube: keep "
                         "working)")
    ap.add_argument("--debug", action="store_true", help="contexts and tracebacks in the console")
    x = ap.add_argument_group("exports (a big result written whole to a file)")
    x.add_argument("--no-export", action="store_true", help="a big result keeps its first rows only (X still exports)")
    x.add_argument("--export-dir", default="", help="folder for exports (default: the context's folder, exports/)")
    x.add_argument("--export-max-rows", type=int, default=5000000, help="rows an export writes at most (0: all)")
    x.add_argument("--export-max-bytes", type=size_arg, default=1 << 30, help="bytes an export writes at most "
                   "(1G, 500M; 0: no limit)")
    x.add_argument("--export-timeout", type=float, default=600, help="seconds an export may run")
    x.add_argument("--keep-bytes", type=size_arg, default=1 << 20, help="bytes of rows a result keeps (1M); the "
                   "rest goes to the file")
    m = ap.add_argument_group("the clusters (the monitor, incidents, backups)")
    m.add_argument("--monitor", type=float, default=30, help="seconds between the monitor's looks at the watched "
                   "clusters (0: off)")
    m.add_argument("--incident-auto", action="store_true", help="kuka investigates a new incident by itself")
    m.add_argument("--mem-alert", type=float, default=90, help="memory %% of a pod's limit that is an incident")
    m.add_argument("--pending-alert", type=float, default=300, help="seconds a pod may stay Pending before it is an "
                   "incident")
    m.add_argument("--restart-alert", type=int, default=3, help="restarts between two looks that are an incident")
    m.add_argument("--ping-timeout", type=float, default=5, help="seconds the monitor's /readyz may take")
    m.add_argument("--backup-timeout", type=float, default=3600, help="seconds a backup may take")
    m.add_argument("--backup-secrets", action="store_true", help="backups keep Secrets too (the file stays mode 600; "
                   "a cluster's backup: {secrets: true} does it for one)")
    m.add_argument("--profile-rows", type=int, default=5000, help="pods a profile looks at most")
    c = ap.add_argument_group("conversation")
    c.add_argument("--no-magnets", action="store_true", help="no magnets: the context works alone")
    c.add_argument("--magnet-at", type=float, default=2.4, help="the pull that makes a neighbour a magnet (2.4)")
    c.add_argument("--magnets", type=int, default=3, help="magnets a context keeps at most (3)")
    c.add_argument("--keep-requests", type=int, default=6, help="requests a context keeps in its card; older ones go "
                   "to history.jsonl with a digest")
    c.add_argument("--console-lines", type=int, default=2000, help="console lines loaded when a context is shown "
                   "(gH: all)")
    g = ap.add_argument_group("Intelligence Network (iFace)")
    g.add_argument("--net-hub", default=os.environ.get("KUKA_NET_HUB", "127.0.0.1:7788"))
    g.add_argument("--net-network", default="")
    g.add_argument("--net-name", default="")
    g.add_argument("--net-purpose", default="")
    g.add_argument("--net-max-depth", type=int, default=4)
    g.add_argument("--net-rate", type=int, default=6)
    return ap


def main():
    args = build_parser().parse_args()
    home = os.path.abspath(os.path.expanduser(args.home)) if args.home else core.HOME
    mem = core.Memory(home, None if args.no_memgraph else args.memgraph)
    cur = mem.current
    if cur and mem.exists(cur) and mem.card(cur).get("status") in ("working", "waiting"):
        mem.update(cur, lambda c: c.__setitem__("status", "paused"))
    port = int(str(args.port).split(",")[0].strip())
    llm = LLM(args.host, port, think=not args.no_think, max_tokens=args.max_tokens)
    conns = load_conns(home, minikube=not args.no_minikube)
    shell = Shell(args, mem, llm, conns)
    shell.recovered = mem.recover_exports()
    logw(f"LLM — kuka's calls at {args.host}:{llm.port} (thinking dimmed)", "KukaTitle")
    iface_log("IFACE — Intelligence Network traffic and decisions (shown while joined)", "KukaTitle")
    import kuka_iface
    if kuka_iface.INET_ERROR:
        iface_log("⚠️ Intelligence Network driver not loaded: " + kuka_iface.INET_ERROR, "ErrorMsg")
    shell.emit_state()
    shell.render(force=True)
    shell.banner()
    for t in MK_NOTES:
        shell.say("⎈ " + t, "KukaDim", c=None)
    shell.agent.worker.start()
    shell.agent.dworker.start()
    threading.Thread(target=shell.ticker, daemon=True, name="kuka-ticker").start()
    threading.Thread(target=shell.shell, daemon=True, name="kuka-shell").start()
    threading.Thread(target=shell.warm, daemon=True, name="kuka-warm").start()
    shell.ops.start()
    if args.net_name:
        shell.iface.join()
    shell.reader()
    return 0


if __name__ == "__main__":
    sys.exit(main())
