#!/usr/bin/env python
"""
kuka's mind: the memory (contexts, results, resource snapshots, facts, tools, command shapes, measures — journal →
Memgraph through kuka_graph) and the agent that works a request in one-JSON-action turns on the local LLM.

A CONTEXT is a thread of work kept as a node (:Kuka:KukaContext): a goal, the requests and answers, every result ever
returned (contexts/c<n>/results/r<k>.json, reloaded exactly), the resources the user pinned, the facts found, the
benches measured, the tools made. ==== opens a new context with a TAIL link to the one you stand on; typing under any
context continues it. The contexts around it — its TAIL, the contexts that pinned or touched the same resources, the
ones recall links to — give it what they know ([NEIGHBOURS], [FACTS]).

kuka never leaves the current context by itself. Each step of it (a line typed, a turn, a request's end) is scored
against the other contexts in Memgraph; a neighbour's pull grows with what matches and fades with each step that does
not. Strong enough, it becomes a MAGNET pinned to the context: the loop holds, the LLM looks aside in it and brings back
what helps ([MAGNETS]), the loop resumes. A magnet whose pull fades is let go (card.yaml "magnets", magnets.jsonl).

Memory (~/echo-home/memory/kuka, KUKA_HOME):
  state.yaml          space, the current context, counters, trusted commands (per cluster), the tree's folds
  clusters.yaml       name: {context, kubeconfig, namespace, guard, watch, auto, note, backup} — no credentials: kubectl
                      reads them from the kubeconfig itself
  journal.jsonl       every graph write (seq) → Memgraph (bolt://127.0.0.1:7687, labels :Kuka…)
  contexts/c<n>/      card.yaml · console.jsonl (KUKA's lines) · trace.jsonl (turns) · results/r<k>.json ·
                      exports/r<k>-<cluster>-<words>.csv|jsonl|log|yaml|txt (a big output written whole)
  schema/<cluster>.json  the latest resource tree · schema/<cluster>.log.jsonl what appeared / went between snapshots
  tools/<name>.yaml   tools kuka devised (versions kept)
  contexts/c<n>/history.jsonl   requests archived out of the card (the card keeps the last --keep-requests and a
                      digest of the rest; the history action and ===hi search them)
  audit.jsonl         every command on a cluster: who, what (secrets masked), level, how it was approved, ok, ms
  incidents/i<k>.yaml an incident: signal, severity, status (open → investigating → mitigated → resolved), timeline,
                      cause, fix, lesson (a lesson fact: LEARNED); its own context handles it
  backups/<cluster>/… backups (a namespace's manifests); backups/index.jsonl: what, where, sha256, size, the check
  ops/metrics.jsonl   what the monitor saw each look (a ring of ~4 MB)
  magnets.jsonl       each magnet step: the scores, what became a magnet, what was let go
"""
import calendar
import collections
import json
import os
import re
import threading
import time
import traceback
from typing import Callable, Dict, List, Optional, Tuple

import kuka_k8s as k8s
import kuka_graph as dg
import kuka_ops as ops
import kuka_render as rd
from kuka_graph import clip, line1, sha8, utc_now, when
from kuka_llm import LLM, LLMDown, Cancelled, parse_json

VERSION = "1.0"
HOME = os.path.expanduser(os.environ.get("KUKA_HOME") or "~/echo-home/memory/kuka")

# ---------------------------------------------------------------- the prompt
SYSTEM = """You are kuka, a Kubernetes engineer for the user's clusters. You work in CONTEXTS (threads of work kept in a graph); this is [CONTEXT]. Each turn send exactly ONE JSON action, then read its result. At most @TURNS turns per request.
HOW YOU WORK
- Look before you act: [PINNED] are the resources the user picked, [FACTS] what is known about them, [MONITOR] what the monitor sees now, [MAGNETS] what related contexts bring to this request (read for it), [NEIGHBOURS] what nearby contexts found. schema shows a resource: its spec in short, its state, its facts. A [MAGNET …] message in the middle of a request is such a look aside: use it.
- Work on the cluster the request is about: [FOCUS] names it and its namespace; "conn" defaults to it. Give "conn" for another cluster ([CLUSTERS]).
- A command is kubectl's without the word kubectl: get pods -n shop -o wide · describe deploy/web -n shop · logs deploy/web -n shop --tail 100 · logs <pod> -n shop --previous · top pods -n shop · get events -n shop --sort-by=.lastTimestamp · rollout history deploy/web -n shop · auth can-i list pods; or helm's: helm list -A · helm history web -n shop. Give -n <namespace> (none: the [FOCUS] namespace; -A: all). Never --context or --kubeconfig; no watch, no logs -f, no -it, no edit, no port-forward. Not SQL, not shell.
- Troubleshoot with evidence: stats problems or events, then describe the resource and its logs (--previous for a container that crashed), then a hypothesis, then a check.
- Change with care: explain first (a server dry run and its diff), then change (the user approves; on a prod cluster every change is asked). A change is a kubectl write (scale, set image, rollout restart|undo, patch, label, apply …) or a manifest: {"action":"change","manifest":"apiVersion: ..\\nkind: ..\\n.."} is applied. After a change, check it took (rollout status, get, events).
- Measure: stats top / nodes / capacity give usage against requests and limits; bench times a read (API latency); before / after labels compare.
- Keep what you learn: note (a fact about a resource, with "about"), learn (a lesson). For a job that repeats, make_tool once, then tool.
- A read keeps its first rows or lines; when there are more, the whole output goes to a file by itself ([EXPORTS]). export writes a whole output when the user wants the data, not a look at it.
- You also operate the clusters: status, logs, backup (a namespace's manifests, verified), restore (into a new namespace by default), provision (an image as a Deployment + Service, or a helm chart). [INCIDENT]: the incident this context handles; [SEEN BEFORE]: what earlier ones taught. When it is fixed: incident op resolve with cause, fix and lesson.
- profile a workload, namespace, node or service: what its pods look like (status, restarts, spread over nodes, usage against requests). [HISTORY] digests older requests; history searches them.
- Every number you state comes from a result. Never delete, drain or scale to zero what the user did not ask for. Secret values are masked (***): never try to read them.
- End with answer: short and concrete, with the numbers; next: what to do next, if anything.
ACTIONS ("conn" defaults to the [FOCUS] cluster; each may take "why")
 {"action":"schema","object":"shop/deployment/web"}            a resource: spec in short, state, facts (no object: the namespaces)
 {"action":"query","q":"get pods -n shop -o wide"}               a read (get, describe, logs, top, events, rollout status|history, helm list|status|history) → DATA
 {"action":"explain","q":"set image deploy/web nginx=nginx:1.27 -n shop"}   what a write would change (dry run + diff)
 {"action":"stats","topic":"@TOPICS","object":"shop"}            built-in diagnostics (object: a namespace or a resource)
 {"action":"bench","q":"get pods -A","n":10,"label":"before"}    time a read n times: p50 / p95
 {"action":"change","q":"scale deploy/web --replicas 3 -n shop"}  a write: asks the user (or "manifest":"<yaml>")
 {"action":"export","q":"logs deploy/web -n shop --since 24h","format":"raw"}   a read's WHOLE output to a file (raw|csv|jsonl)
 {"action":"tool","name":"..","args":{"ns":".."}}                a tool from [TOOLS]
 {"action":"make_tool","name":"snake_name","description":"..","params":["ns"],"steps":["get pods -n {ns} .."]}
 {"action":"note","text":"..","about":"shop/deployment/web"}
 {"action":"learn","text":".."}
 {"action":"recall","query":".."}                                past contexts, facts, tools
 {"action":"status"}                                             the watched clusters: nodes, pods not well, incidents
 {"action":"logs","target":"deploy/web","ns":"shop","tail":200,"grep":"error"}   a pod's / workload's log (all containers)
 {"action":"backup","namespaces":["shop"]} · {"action":"restore","backup":"b3","target":"new|same"}
 {"action":"provision","image":"nginx:alpine","name":"web2","port":80,"namespace":"shop"}   (or "chart":"bitnami/redis")
 {"action":"incident","op":"note|resolve|status|open|list","text":"..","cause":"..","fix":"..","lesson":".."}
 {"action":"profile","object":"shop/deployment/web"}
 {"action":"history","query":".."} · {"action":"audit","query":".."}   older requests here · the operations log
 {"action":"ask","question":".."}
 {"action":"answer","text":"..","next":".."}                     the reply to the user; ends the request
Output ONLY the JSON."""

# how to write for the cluster: [FOCUS] gives it, a refused command too
ENGINE_GUIDE = {
    "kubernetes": "kubectl commands without the word kubectl: get <kind> [name] -n <ns> [-o wide|yaml|json] [-l k=v] · "
                  "describe <kind>/<name> -n <ns> · logs <pod>|deploy/<name> -n <ns> --tail 200 [--previous] [-c c] · "
                  "top pods|nodes · get events -n <ns> --sort-by=.lastTimestamp · rollout status|history|restart|undo "
                  "deploy/<name> · scale deploy/<name> --replicas N · set image deploy/<name> <container>=<image> · "
                  "patch … --type merge -p '{..}' · a YAML manifest is applied · helm list -A / status / history; "
                  "no SQL, no shell, no --context",
}
LANG_SHORT = {"kubectl": "kubectl commands", "helm": "helm commands", "manifest": "manifests"}
ENGINE_WORDS: Dict[str, Tuple[str, ...]] = {}
VOCAB: Dict[str, "re.Pattern"] = {}


class WrongLang(k8s.KubeError):
    """A query that is not a kubectl / helm command or a manifest (route)."""

    def __init__(self, msg: str, what: str, conn: str, eng: str, fit: List[str]):
        super().__init__(msg)
        self.what, self.conn, self.eng, self.fit = what, conn, eng, fit


WORK_KINDS = ("query", "export", "change", "explain", "stats", "bench", "tool", "profile")
GATED_KINDS = ("query", "export", "change", "explain", "bench")

ACTIONS = ["schema", "query", "explain", "stats", "bench", "change", "export", "tool", "make_tool", "note", "learn",
           "recall", "ask", "answer", "status", "logs", "backup", "restore", "provision", "incident", "profile",
           "history", "audit"]
NO_REPEAT_CHECK = ("answer", "ask", "bench", "status", "logs")
ALIASES = {"describe": "schema", "structure": "schema", "inspect": "schema", "resource": "schema", "kubectl": "query",
           "run": "query", "get": "query", "execute": "query", "read": "query", "command": "query", "cmd": "query",
           "helm": "query", "dry_run": "explain", "dryrun": "explain", "diff": "explain", "plan": "explain",
           "log": "logs", "tail": "logs", "pod_logs": "logs", "health": "status", "monitor": "status",
           "cluster_status": "status", "snapshot": "backup", "restore_backup": "restore", "deploy": "provision",
           "create_deployment": "provision", "install": "provision", "postmortem": "incident", "resolve": "incident",
           "incident_note": "incident", "data_profile": "profile", "past": "history", "earlier": "history",
           "audit_log": "audit", "stat": "stats", "diagnose": "stats", "diagnostics": "stats", "measure": "bench",
           "benchmark": "bench", "time": "bench", "write": "change", "apply": "change", "scale": "change",
           "patch": "change", "rollout": "change", "use_tool": "tool", "run_tool": "tool", "new_tool": "make_tool",
           "create_tool": "make_tool", "fact": "note", "remember": "note", "finding": "note", "lesson": "learn",
           "search": "recall", "question": "ask", "reply": "answer", "done": "answer", "finish": "answer",
           "final": "answer", "respond": "answer", "dump": "export", "download": "export", "to_file": "export",
           "save_file": "export"}

HELP = f"""kuka {VERSION} — type a request: it becomes the context's goal (the first one, or after ====); later lines continue it.
  ====  [text]   a new context, branching from the one you stand on (TAIL link)
  ===c  [text]   continue the context (from its next step)  ·  ===x  stop after this turn
  !<command>     run a kubectl / helm command (or a manifest) yourself on the context's cluster (!@cluster <cmd> on another)
  ===e <cmd>  what a write would change (server dry run + diff)  ·  ===b [n] <cmd>  bench  ·  ===st <topic> [object]  diagnostics
  ===f [csv|jsonl|raw] [@cluster] <cmd>  the whole output to a file  ·  ===f  the context's files  ·  ===fx  stop exports
  ===u <cluster> the context's cluster (it also follows a request that names another one)  ·
                 ===a <name> <context> [kubeconfig]  add a cluster  ·  ===s [cluster]  read the resources again
  ===l  contexts  ·  ===g n  go to context n  ·  ===o <text>  rename the context  ·  ===t  tools  ·  ===r [words] recall
  ===n n  turns per request  ·  ===k  thinking on/off  ·  ===y  auto-approve writes on/off  ·  ===m  Memgraph sync
Operating:  ===lg <pod|kind/name> [tail] [grep]  logs  ·  ===ps  status  ·  ===mon [on|off|<secs>|+ <cluster>|- <cluster>]
  the monitor  ·  ===bk [cluster] [ns …]  a backup (no cluster: the list)  ·  ===rs <bN> [new|same]  restore  ·
  ===pv <image|repo/chart> <name> [port] [ns]  deploy something new
Incidents:  ===in  the list  ·  ===in <i>  go to its context  ·  ===in open <text>  ·  ===ir <i> <cause> | <fix> | <lesson>
Knowledge:  ===pf <object>  profile a workload / namespace / node  ·  ===au [words]  the audit trail  ·  ===hi [words]
  this context's archived history  ·  ===mg  magnets: the related contexts pulled into this one (===mg + c3 pull c3 in
  · ===mg - c3 let it go · ===mg on|off); kuka never leaves the context you are in by itself
Approvals: y / n / a (always: this command shape on this cluster); destructive ones (delete, drain, scale to 0, helm
  uninstall …) and every write on a guard: prod cluster take y / n only.
minikube: found by itself (its docker / podman profiles); docker tells kuka where its API is now, and kuka starts a
  stopped one when you use it (docker start + the kubelet inside). start: false in clusters.yaml: never."""


def add_user(messages: List[dict], text: str):
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n" + text
    else:
        messages.append({"role": "user", "content": text})


def fenced(raw: str) -> str:
    blocks = re.findall(r"```[\w+\-.]*[ \t]*\n(.*?)\n[ \t]*```", raw or "", re.S)
    return max(blocks, key=len) if blocks else ""


def parse_action(raw: str) -> Optional[dict]:
    act = parse_json(raw)
    if act is None:
        m = re.search(r'"action"\s*:\s*"(\w+)"', raw or "")
        if not m:
            return None
        act = {"action": m.group(1)}
        for key in ("conn", "q", "object", "topic", "label", "text", "next", "question", "query", "name", "why",
                    "description", "cmd", "target", "op", "cause", "fix", "lesson", "backup", "image", "chart",
                    "grep", "ns", "namespace", "manifest", "format"):
            mm = re.search(r'"' + key + r'"\s*:\s*"((?:\\.|[^"\\])*)"', raw)
            if mm:
                try:
                    act[key] = json.loads('"' + mm.group(1) + '"')
                except ValueError:
                    act[key] = mm.group(1)
    kind = str(act.get("action") or act.get("action_type") or act.get("tool") and "tool" or "").strip().lower()
    kind = ALIASES.get(kind, kind)
    act["action"] = kind
    if kind in ("query", "change", "explain", "bench", "export") and not act.get("q"):
        act["q"] = act.get("cmd") or act.get("command") or act.get("query") or act.get("kubectl") or ""
        if not act["q"] and not act.get("manifest"):
            act["q"] = fenced(raw)
    if isinstance(act.get("q"), list):
        act["q"] = " ".join(str(x) for x in act["q"])
    if isinstance(act.get("q"), dict):
        act["q"] = json.dumps(act["q"], ensure_ascii=False)
    if isinstance(act.get("manifest"), (dict, list)):
        try:
            import yaml
            docs = act["manifest"] if isinstance(act["manifest"], list) else [act["manifest"]]
            act["manifest"] = "---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)
        except Exception:
            act["manifest"] = json.dumps(act["manifest"])
    if act.get("manifest") and kind in ("query", "change", "explain"):
        q = str(act.get("q") or "").strip()
        if not q or q.split()[0:1] in (["apply"], ["create"], ["replace"], ["diff"]):
            verb = q.split()[0] if q else "apply"
            act["q"] = f"{verb} -f -\n{str(act['manifest']).strip()}\n"
        if kind == "query":
            act["action"] = "change"
    if isinstance(act.get("q"), str):
        q = act["q"].strip()
        if q.startswith("kubectl "):
            act["q"] = q[len("kubectl "):]
    return act


def autopilot_allows() -> bool:
    try:
        import yaml
        data = yaml.safe_load(open(os.path.expanduser("~/echo-home/autopilot.yaml"))) or {}
        v = (data.get("kuka") or {}).get("allow")
        return v is True or str(v).lower() in ("yes", "true", "on")
    except Exception:
        return False


# ---------------------------------------------------------------- knowledge from diagnostics and the resource tree
def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


BAD = re.compile(r"CrashLoopBackOff|OOMKilled|ImagePullBackOff|ErrImagePull|InvalidImageName|CreateContainerConfigError|"
                 r"CreateContainerError|RunContainerError|Evicted|Error|ContainerStatusUnknown|Unschedulable|"
                 r"Init:", re.I)
SYSTEM_NS = re.compile(r"^(kube-|local-path-storage$|ingress-nginx$|cert-manager$)")


def oid(conn: str, kind: str, ns: str, name: str) -> str:
    """The resource tree id of an object."""
    kind = k8s.kind_of(kind)
    return f"{conn}/{kind}/{ns}/{name}" if ns and k8s.namespaced(kind) else f"{conn}/{kind}/{name}"


def owner_id(conn: str, ns: str, owner: str, pod: str) -> str:
    """A pod's fact goes to its workload (deployment/web) when it has one."""
    if owner and "/" in owner:
        k, _, nm = owner.partition("/")
        return oid(conn, k, ns, nm)
    return oid(conn, "pod", ns, pod)


def problem_class(why: str) -> str:
    w = str(why or "")
    for k in ("CrashLoopBackOff", "OOMKilled", "ImagePullBackOff", "ErrImagePull", "Evicted", "Unschedulable",
              "Pending", "CreateContainerConfigError", "Init:", "not ready", "restarted", "Error", "Terminating"):
        if k.lower() in w.lower():
            return k.rstrip(":").lower().replace(" ", "")
    return re.sub(r"\W+", "", w.lower())[:20] or "problem"


def stat_insights(engine: str, topic: str, res: dict, conn: str) -> List[dict]:
    """[{key, text, about: [tree ids]}] — what a diagnostics result says, by rules (no LLM). A key fires again while
    the rule holds; a whole-cluster call resolves the facts whose rules no longer fire."""
    out = []
    cols = [c["name"] for c in res.get("columns") or []]
    rows = [dict(zip(cols, r)) for r in res.get("rows") or []] if res.get("kind") == "rows" else []

    def add(key: str, about: List[str], text: str):
        out.append({"key": f"stat:{conn}:{topic}:{key}", "about": about, "text": text})
    if topic == "health":
        for r in rows:
            if r.get("ok") is False:
                add(f"{r.get('probe')}:{r.get('check')}", [conn], f"{conn}: api {r.get('probe')} check {r.get('check')} "
                                                                  f"fails ({clip(r.get('detail'), 120)})")
    elif topic == "nodes":
        for r in rows:
            n = r.get("node")
            about = [oid(conn, "node", "", n)]
            if r.get("ready") is False:
                add(f"notready:{n}", about, f"node {n} is NOT Ready")
            if r.get("pressure"):
                add(f"pressure:{n}", about, f"node {n} reports {r.get('pressure')}")
            if r.get("cordoned"):
                add(f"cordoned:{n}", about, f"node {n} is cordoned (no new pods)")
            if _num(r.get("cpu_req_pct")) >= 90:
                add(f"cpureq:{n}", about, f"node {n}: {r.get('cpu_req_pct')}% of its CPU is requested — new pods "
                                          "that need CPU will not fit")
            if _num(r.get("mem_req_pct")) >= 90:
                add(f"memreq:{n}", about, f"node {n}: {r.get('mem_req_pct')}% of its memory is requested")
            if _num(r.get("mem_used_pct")) >= 90:
                add(f"memused:{n}", about, f"node {n} uses {r.get('mem_used_pct')}% of its allocatable memory")
            if _num(r.get("mem_lim_pct")) >= 150:
                add(f"memover:{n}", about, f"node {n}: memory limits add up to {r.get('mem_lim_pct')}% of what it has "
                                           "(overcommitted: OOM kills when they all grow)")
    elif topic in ("problems", "pods"):
        for r in rows:
            why = r.get("problem") if topic == "problems" else (r.get("status") if BAD.search(str(r.get("status")))
                                                                 else "")
            if not why:
                continue
            ns, pod = r.get("namespace"), r.get("pod")
            own = r.get("owner") or ""
            target = own or f"pod/{pod}"
            cls = problem_class(why)
            extra = f", last {r.get('last_reason')}" if r.get("last_reason") else ""
            extra += f", exit {r.get('exit_code')}" if r.get("exit_code") not in (None, "") else ""
            add(f"{ns}/{target}:{cls}", [owner_id(conn, ns, own, pod)],
                f"{ns}/{target}: pod {pod} {why} ({r.get('restarts') or 0} restarts{extra})" +
                (f" — {clip(r.get('message'), 120)}" if r.get("message") else ""))
    elif topic == "events":
        seen = set()
        for r in rows:
            reason = str(r.get("reason") or "")
            if reason not in ("FailedScheduling", "FailedMount", "FailedAttachVolume", "Unhealthy", "BackOff",
                              "OOMKilling", "Evicted", "FailedCreate", "Failed", "FailedPull", "NodeNotReady",
                              "FailedCreatePodSandBox", "ProvisioningFailed", "FailedGetScale",
                              "FailedComputeMetricsReplicas", "SystemOOM", "Rebooted"):
                continue
            obj = str(r.get("object") or "")
            k, _, nm = obj.partition("/")
            key = f"{r.get('namespace')}/{obj}:{reason}"
            if key in seen:
                continue
            seen.add(key)
            add(key, [oid(conn, k, r.get("namespace") or "", nm)],
                f"{r.get('namespace')}/{obj}: {reason} ×{r.get('count')} — {clip(r.get('message'), 160)}")
    elif topic == "top":
        for r in rows:
            ns, pod = r.get("namespace"), r.get("pod")
            if _num(r.get("mem_of_lim_pct")) >= 90:
                add(f"memlim:{ns}/{pod}", [oid(conn, "pod", ns, pod)],
                    f"pod {ns}/{pod} uses {r.get('mem_of_lim_pct')}% of its memory limit ({r.get('mem_mi')} Mi of "
                    f"{r.get('mem_lim_mi')} Mi): an OOM kill is near")
            if _num(r.get("cpu_of_req_pct")) >= 300:
                add(f"cpuover:{ns}/{pod}", [oid(conn, "pod", ns, pod)],
                    f"pod {ns}/{pod} uses {r.get('cpu_of_req_pct')}% of its CPU request: requests too low (the "
                    "scheduler packs it with others)")
    elif topic == "capacity":
        for r in rows:
            if _num(r.get("pods_without_requests")) > 0 and not SYSTEM_NS.match(str(r.get("namespace"))):
                add(f"noreq:{r.get('namespace')}", [oid(conn, "namespace", "", r.get("namespace"))],
                    f"namespace {r.get('namespace')}: {int(_num(r.get('pods_without_requests')))} of "
                    f"{r.get('pods')} pods run without CPU / memory requests (BestEffort: evicted first)")
    elif topic == "services":
        for r in rows:
            if r.get("selector") and r.get("endpoints_ready") in (0, None) and r.get("type") != "ExternalName":
                add(f"noep:{r.get('namespace')}/{r.get('service')}", [oid(conn, "service", r.get("namespace"),
                                                                          r.get("service"))],
                    f"service {r.get('namespace')}/{r.get('service')} has no ready endpoints (selector "
                    f"{r.get('selector')} matches no ready pod)")
    elif topic == "storage":
        for r in rows:
            if r.get("status") not in ("Bound", None):
                add(f"pvc:{r.get('namespace')}/{r.get('pvc')}", [oid(conn, "pvc", r.get("namespace"), r.get("pvc"))],
                    f"pvc {r.get('namespace')}/{r.get('pvc')} is {r.get('status')} (class {r.get('class')})")
    elif topic == "rollouts":
        for r in rows:
            if r.get("rollout") != "complete" and r.get("reason") in ("ProgressDeadlineExceeded",
                                                                      "ReplicaSetCreateError"):
                add(f"stuck:{r.get('namespace')}/{r.get('name')}", [oid(conn, r.get("kind"), r.get("namespace"),
                                                                        r.get("name"))],
                    f"{r.get('kind')} {r.get('namespace')}/{r.get('name')}: rollout stuck ({r.get('reason')}: "
                    f"{clip(r.get('message'), 120)})")
    elif topic == "images":
        for r in rows:
            if r.get("floating_tag") and not any(SYSTEM_NS.match(x.strip()) for x in str(r.get("namespaces")).split(",")):
                add(f"float:{r.get('image')}", [conn], f"image {r.get('image')} has a floating tag ({r.get('tag')}): "
                                                       f"{r.get('pods')} pods may run different builds")
    elif topic == "jobs":
        for r in rows:
            if r.get("state") == "failed":
                add(f"failed:{r.get('namespace')}/{r.get('name')}", [oid(conn, "job", r.get("namespace"),
                                                                         r.get("name"))],
                    f"job {r.get('namespace')}/{r.get('name')} failed ({r.get('failed')} failed pods)")
    elif topic == "quota":
        for r in rows:
            if _num(r.get("used_pct")) >= 90:
                add(f"quota:{r.get('namespace')}/{r.get('name')}:{r.get('resource')}",
                    [oid(conn, "namespace", "", r.get("namespace"))],
                    f"namespace {r.get('namespace')}: quota {r.get('name')} {r.get('resource')} at "
                    f"{r.get('used_pct')}% ({r.get('used')} of {r.get('hard')})")
    return out


def schema_insights(engine: str, nodes: List[dict], conn: str) -> List[dict]:
    """What the resource tree says: specs without requests / limits / probes, floating image tags, privileged
    containers; and states: pods not well (on their workload), workloads short of replicas, services without
    endpoints, pending claims, nodes not ready, autoscalers at their max."""
    out = []

    def add(key: str, about: List[str], text: str):
        out.append({"key": f"schema:{conn}:{key}", "kind": "schema", "about": about, "text": text})
    for n in nodes:
        k, m, path = n["kind"], n.get("meta") or {}, n.get("path") or ""
        ns = m.get("ns") or ""
        system = bool(SYSTEM_NS.match(ns))
        if k in ("deployment", "statefulset", "daemonset", "cronjob") and not system:
            for c in m.get("containers") or []:
                cn = c.get("name")
                if not (c.get("req") or {}).get("cpu") and not (c.get("req") or {}).get("memory"):
                    add(f"noreq:{n['id']}:{cn}", [n["id"]], f"{k} {path}: container {cn} has no CPU / memory requests "
                                                            "(the scheduler places it blind; it is evicted first)")
                if not (c.get("lim") or {}).get("memory"):
                    add(f"nolim:{n['id']}:{cn}", [n["id"]], f"{k} {path}: container {cn} has no memory limit (it can "
                                                            "take the node's memory)")
                if k in ("deployment", "statefulset") and not c.get("readiness"):
                    add(f"noready:{n['id']}:{cn}", [n["id"]], f"{k} {path}: container {cn} has no readiness probe "
                                                              "(traffic reaches it before it is ready)")
                img = str(c.get("image") or "")
                last = img.split("/")[-1]
                if "@" not in img and (":" not in last or last.endswith(":latest")):
                    add(f"latest:{n['id']}:{cn}", [n["id"]], f"{k} {path}: container {cn} runs {img} — a floating tag "
                                                             "(pin a version or a digest)")
                if c.get("privileged"):
                    add(f"priv:{n['id']}:{cn}", [n["id"]], f"{k} {path}: container {cn} is privileged")
        if k in ("deployment", "statefulset", "daemonset"):
            want, ready = _num(m.get("desired")), _num(m.get("ready"))
            if want and ready < want:
                add(f"short:{n['id']}", [n["id"]], f"{k} {path}: {int(ready)} of {int(want)} replicas ready")
            cond = (m.get("conditions") or {}).get("Progressing") or {}
            if cond.get("reason") == "ProgressDeadlineExceeded":
                add(f"stuck:{n['id']}", [n["id"]], f"{k} {path}: rollout stuck (ProgressDeadlineExceeded)")
        elif k == "pod" and m.get("problem"):
            own = m.get("owner") or ""
            about = owner_id(conn, ns, own, n["name"])
            add(f"pod:{ns}/{own or n['name']}:{problem_class(m['problem'])}", [about],
                f"{ns}/{own or 'pod/' + n['name']}: pod {n['name']} {m['problem']}" +
                (f" (restarts {m.get('restarts')}" + (f", last {m.get('last_reason')}" if m.get("last_reason") else "")
                 + ")" if m.get("restarts") else ""))
        elif k == "service" and m.get("selector") and m.get("ep_ready") in (0, None) and m.get("type") != "ExternalName":
            add(f"noep:{n['id']}", [n["id"]], f"service {path} has no ready endpoints (selector {m.get('selector')})")
        elif k == "pvc" and m.get("phase") not in ("Bound", None):
            add(f"pvc:{n['id']}", [n["id"]], f"pvc {path} is {m.get('phase')}")
        elif k == "node":
            if m.get("ready") is False:
                add(f"node:{n['id']}", [n["id"]], f"node {n['name']} is NOT Ready")
            for p in m.get("pressure") or []:
                add(f"press:{n['id']}:{p}", [n["id"]], f"node {n['name']}: {p}")
        elif k == "hpa" and m.get("max") and _num(m.get("current")) >= _num(m.get("max")):
            add(f"hpamax:{n['id']}", [n["id"]], f"autoscaler {path} is at its max ({m.get('max')} replicas)")
        elif k == "job" and m.get("job_failed"):
            add(f"jobfail:{n['id']}", [n["id"]], f"job {path} failed ({m.get('failed')} failed pods)")
    return out


def profile_insights(conn: str, node: dict, prof: dict, mem=None) -> List[dict]:
    """What a workload's pods show: spread over nodes, restarts, readiness, usage against requests and limits. Keys
    data:<conn>:<path>:<rule> (found again: the same fact)."""
    out = []
    path = node.get("path")
    pods = prof.get("pods") or []
    n = len(pods)
    if not n:
        return out
    day = utc_now()[:10]

    def add(rule: str, text: str):
        out.append({"key": f"data:{conn}:{path}:{rule}", "about": [node["id"]],
                    "text": f"{node.get('kind')} {path} on {conn}: {text} (profile of {n} pods, {day})"})
    nodes_ = collections.Counter(p.get("node") for p in pods if p.get("node"))
    if n >= 2 and len(nodes_) == 1 and node.get("kind") not in ("node",) and int(prof.get("cluster_nodes") or 2) > 1:
        add("spread", f"all {n} pods run on one node ({next(iter(nodes_))}): that node going down takes them all")
    zones = collections.Counter(p.get("zone") for p in pods if p.get("zone"))
    if n >= 3 and len(zones) == 1 and int(prof.get("cluster_nodes") or 2) > 1:
        add("zone", f"all {n} pods are in one zone ({next(iter(zones))})")
    rs = [p for p in pods if _num(p.get("restarts")) > 0]
    if rs:
        last = collections.Counter(p.get("last_reason") for p in rs if p.get("last_reason"))
        add("restarts", f"{len(rs)} of {n} pods restarted (max {int(max(_num(p.get('restarts')) for p in rs))})" +
            (f", last reasons: {', '.join(f'{k} ×{v}' for k, v in last.most_common(3))}" if last else ""))
    bad = [p for p in pods if p.get("status") not in ("Running", "Completed")]
    if bad:
        st = collections.Counter(p.get("status") for p in bad)
        add("status", f"{len(bad)} of {n} pods not running: {', '.join(f'{k} ×{v}' for k, v in st.most_common(4))}")
    nolim = [p for p in pods if p.get("mem_lim_mi") in (None, 0)]
    if nolim and len(nolim) == n and node.get("kind") in k8s.WORKLOADS:
        add("nolimit", "no memory limit on any pod")
    near = [p for p in pods if p.get("mem_lim_mi") and p.get("mem_mi") and _num(p["mem_mi"]) >= 0.9 * _num(p["mem_lim_mi"])]
    if near:
        add("memlim", f"{len(near)} pods use ≥ 90% of their memory limit (max {max(_num(p['mem_mi']) for p in near)} Mi)")
    over = [p for p in pods if p.get("cpu_req_m") and p.get("cpu_m") is not None and _num(p["cpu_m"]) > 2 * _num(p["cpu_req_m"])]
    if over:
        add("cpuover", f"{len(over)} pods use over twice their CPU request")
    idle = [p for p in pods if p.get("cpu_req_m") and _num(p["cpu_req_m"]) >= 100 and p.get("cpu_m") is not None and
            _num(p["cpu_m"]) < 0.1 * _num(p["cpu_req_m"])]
    if idle and len(idle) == n and n >= 1:
        add("cpuidle", f"every pod uses under 10% of its CPU request ({int(_num(idle[0]['cpu_req_m']))}m requested): "
                       "requests could shrink")
    return out


data_insights = profile_insights     # the old name (ops and the shell may call it)


def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def iso_ts(s) -> float:
    """An ISO UTC time (…Z) → epoch seconds (0 when absent)."""
    if not s:
        return 0.0
    try:
        return float(calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


def ops_line(r: dict) -> str:
    """An audit record as one line."""
    return (f"{str(r.get('ts'))[:19]} {r.get('who')} {r.get('op')} {r.get('target') or ''} [{r.get('level')}"
            f"{' · ' + str(r.get('approval')) if r.get('approval') and r.get('approval') != 'read' else ''}] "
            f"{'ok' if r.get('ok') else 'FAILED'}" + (f" {rd.fmt_ms(r.get('ms'))}" if r.get("ms") else "")
            + f": {clip(line1(r.get('text')), 200)}" + (f" — {clip(r.get('error'), 160)}" if r.get("error") else ""))


STRUCT_KINDS = ("namespace", "node", "deployment", "statefulset", "daemonset", "cronjob", "service", "ingress",
                "configmap", "secret", "pvc", "hpa", "pv", "storageclass", "crd")


class Memory:
    def __init__(self, home: str = HOME, uri: Optional[str] = dg.DEFAULT_URI, space: Optional[str] = None):
        self.home = home
        for d in ("contexts", "schema", "tools", "incidents", "backups", "ops"):
            os.makedirs(os.path.join(home, d), exist_ok=True)
        self.state_path = os.path.join(home, "state.yaml")
        self.state = dg.load_yaml(self.state_path, {}) or {}
        self.space = os.environ.get("KUKA_SPACE") or space or self.state.get("space") or "kuka"
        self.state["space"] = self.space
        self.state.setdefault("created", utc_now())
        self.state.setdefault("counters", {})
        self.state.setdefault("trusted", {})
        if not isinstance(self.state.get("folds"), dict):
            self.state["folds"] = {}  # schema id -> open (True) / closed (False); the SCHEMA pane's tree
        self.lock = threading.RLock()
        self.graph = dg.Graph(home, self.space, uri)
        self._index = None
        self._index_v = -1
        self._schemas: Dict[str, dict] = {}
        self.save_state()

    # ----- state
    def save_state(self):
        with self.lock:
            dg.save_yaml(self.state_path, self.state)

    def next_id(self, kind: str) -> int:
        with self.lock:
            c = self.state["counters"]
            c[kind] = int(c.get(kind) or 0) + 1
            self.save_state()
            return c[kind]

    @property
    def current(self) -> Optional[int]:
        v = self.state.get("current")
        return int(v) if v else None

    def set_current(self, n: Optional[int]):
        self.state["current"] = n
        self.save_state()

    # ----- gids
    def cg(self, n: int) -> str:
        return f"{self.space}:c{n}"

    def n_of(self, gid: str) -> Optional[int]:
        m = re.match(r"^" + re.escape(self.space) + r":c(\d+)$", gid or "")
        return int(m.group(1)) if m else None

    def conn_gid(self, name: str) -> str:
        return f"{self.space}:conn:{name}"

    def obj_gid(self, sid: str) -> str:
        return f"{self.space}:obj:{sid}"

    # ----- contexts
    def cdir(self, n: int) -> str:
        return os.path.join(self.home, "contexts", f"c{n}")

    def exists(self, n) -> bool:
        try:
            return os.path.exists(os.path.join(self.cdir(int(n)), "card.yaml"))
        except (TypeError, ValueError):
            return False

    def card(self, n: int) -> dict:
        return dg.load_yaml(os.path.join(self.cdir(n), "card.yaml"), {}) or {}

    def save(self, c: dict, graph: bool = True):
        n = int(c["n"])
        c["updated"] = utc_now()
        with self.lock:
            dg.save_yaml(os.path.join(self.cdir(n), "card.yaml"), c)
            if graph:
                last = (c.get("requests") or [{}])[-1]
                self.graph.node("context", self.cg(n), n=n, space=self.space, title=c.get("title"),
                                goal=clip(c.get("goal"), 800), conn=c.get("conn") or "", status=c.get("status"),
                                requests=int(c.get("archived") or 0) + len(c.get("requests") or []),
                                results=len(c.get("results") or []),
                                summary=clip(last.get("answer") or "", 600), next=clip(c.get("next"), 300),
                                created=c.get("created"), updated=c["updated"], digest=clip(c.get("digest"), 1200),
                                topics=self.topics(c), incident=c.get("incident"))

    @staticmethod
    def topics(c: dict, k: int = 30) -> str:
        """The words a context is about (stems): its vocabulary (archived requests), its requests, pins, title."""
        cnt = collections.Counter({str(w): int(v) for w, v in (c.get("vocab") or {}).items()})
        for r in c.get("requests") or []:
            cnt.update(dg.terms(r.get("text")))
            cnt.update(dg.terms(clip(r.get("answer"), 400)))
        for p in c.get("pinned") or []:
            cnt.update(dg.terms(p.get("path")) * 2)
        cnt.update(dg.terms(c.get("title")) * 2)
        return " ".join(w for w, _ in cnt.most_common(k))

    def update(self, n: int, fn, graph: bool = True) -> dict:
        with self.lock:
            c = self.card(n)
            if not c:
                return c
            fn(c)
            self.save(c, graph=graph)
            return c

    def cards(self) -> List[dict]:
        out = []
        base = os.path.join(self.home, "contexts")
        for d in os.listdir(base) if os.path.isdir(base) else []:
            m = re.match(r"^c(\d+)$", d)
            if m and self.exists(m.group(1)):
                out.append(self.card(int(m.group(1))))
        return sorted(out, key=lambda c: int(c.get("n") or 0))

    def new_context(self, goal: str, tail: Optional[int], conn: str = "", make_current: bool = True) -> dict:
        n = self.next_id("c")
        title = line1(goal.strip().split("\n", 1)[0], 80)
        c = {"n": n, "title": title, "goal": goal.strip(), "conn": conn, "status": "open", "created": utc_now(),
             "tail": tail, "requests": [], "results": [], "pinned": [], "facts": [], "measures": [], "tools": [],
             "links": [], "next": ""}
        self.save(c)
        if tail and self.exists(tail):
            self.graph.edge(self.cg(n), "TAIL", self.cg(tail), ts=utc_now())
        if conn:
            self.ensure_conn(conn)
            self.graph.edge(self.cg(n), "IN", self.conn_gid(conn))
        if make_current:
            self.set_current(n)
        return c

    def trace(self, n: int, rec: dict):
        dg.append_jsonl(os.path.join(self.cdir(n), "trace.jsonl"), {"ts": utc_now(), **rec})

    # ----- results: every result ever returned, kept to be shown again exactly
    def rpath(self, n: int, rid: int) -> str:
        return os.path.join(self.cdir(n), "results", f"r{rid}.json")

    def save_result(self, n: int, res: dict) -> dict:
        rid = self.next_id("r")
        res = dict(res, id=rid, c=n, ts=res.get("ts") or utc_now())
        dg.save_json(self.rpath(n, rid), res)
        self.update(n, lambda c: c.setdefault("results", []).append(rid), graph=False)
        return res

    def result(self, n: int, rid: int) -> Optional[dict]:
        return dg.load_json(self.rpath(n, rid))

    def results(self, n: int) -> List[dict]:
        d = os.path.join(self.cdir(n), "results")
        out = []
        try:
            names = os.listdir(d)
        except OSError:
            return out
        for name in names:
            m = re.match(r"^r(\d+)\.json$", name)
            if m:
                r = dg.load_json(os.path.join(d, name))
                if r:
                    out.append(r)
        return sorted(out, key=lambda r: int(r.get("id") or 0))

    def find_result(self, rid: int) -> Optional[dict]:
        base = os.path.join(self.home, "contexts")
        for d in os.listdir(base):
            p = os.path.join(base, d, "results", f"r{rid}.json")
            if os.path.exists(p):
                return dg.load_json(p)
        return None

    def update_result(self, n: int, rid: int, fn) -> Optional[dict]:
        with self.lock:
            r = self.result(n, rid)
            if r is None:
                return None
            fn(r)
            dg.save_json(self.rpath(n, rid), r)
            return r

    # ----- exports: a big result written whole to a file of the context
    def exporting(self, rid: int, n: Optional[int] = None, path: str = ""):
        """Kept in state.yaml while an export runs (n given), dropped when it ends: what a crash left behind."""
        with self.lock:
            ex = self.state.setdefault("exporting", {})
            if n is None:
                ex.pop(str(rid), None)
            else:
                ex[str(rid)] = {"c": n, "path": path, "ts": utc_now()}
            self.save_state()

    def recover_exports(self) -> List[int]:
        """Exports a previous run left unfinished: their .part files go, their results say so."""
        out = []
        with self.lock:
            ex = dict(self.state.get("exporting") or {})
            for rid, x in ex.items():
                try:
                    os.remove(str(x.get("path") or "") + ".part")
                except OSError:
                    pass
                n = int(x.get("c") or 0)

                def fn(r):
                    e = r.get("export") or {}
                    if e.get("state") == "running":
                        r["export"] = dict(e, state="interrupted", error="kuka stopped while it ran", done=utc_now())
                if n and self.update_result(n, int(rid), fn) is not None:
                    out.append(int(rid))
            self.state["exporting"] = {}
            self.save_state()
        return out

    def exported(self, n: int, rid: int, conn: str, fp: str, q: str, info: dict) -> str:
        """A finished export: a graph node (EXPORTED from the context, OF its query shape) and the card's list."""
        xg = f"{self.space}:x{rid}"
        self.graph.node("export", xg, path=info.get("path"), format=info.get("format"), rows=info.get("rows"),
                        bytes=info.get("bytes"), complete=bool(info.get("complete")), note=info.get("note") or "",
                        conn=conn, fp=clip(fp, 600), ctx=n, r=rid, space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "EXPORTED", xg, ts=utc_now())
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        if qg in self.graph.m.nodes:
            self.graph.edge(xg, "OF", qg)
        item = {"r": rid, "path": info.get("path"), "format": info.get("format"), "rows": info.get("rows"),
                "bytes": info.get("bytes"), "complete": bool(info.get("complete")), "note": info.get("note") or "",
                "conn": conn, "q": clip(q, 300), "ts": utc_now()}

        def upd(c):
            c["exports"] = [x for x in c.get("exports") or [] if x.get("path") != item["path"]] + [item]
        self.update(n, upd, graph=False)
        return xg

    def exports(self, n: Optional[int] = None) -> List[dict]:
        """A context's exports (n), else every context's, oldest first; each with its context n."""
        out = []
        for c in ([self.card(n)] if n else self.cards()):
            for x in c.get("exports") or []:
                out.append(dict(x, c=c.get("n")))
        return out

    # ----- connections
    def ensure_conn(self, name: str, engine: str = "", version: str = "", where: str = ""):
        props = {"name": name, "space": self.space}
        if engine:
            props["engine"] = engine
        if version:
            props["version"] = version
        if where:
            props["where"] = where
        cur = self.graph.get(self.conn_gid(name))
        if not cur or any(cur.get(k) != v for k, v in props.items()):
            self.graph.node("conn", self.conn_gid(name), **{**{k: v for k, v in cur.items() if not k.startswith("_")},
                                                           **props})

    # ----- schema snapshots
    def schema_path(self, conn: str, ext: str = ".json") -> str:
        return os.path.join(self.home, "schema", re.sub(r"[^\w.-]+", "_", conn) + ext)

    def load_schema(self, conn: str) -> dict:
        if conn not in self._schemas:
            s = dg.load_json(self.schema_path(conn), None) or {}
            self._schemas[conn] = self._indexed(s)
        return self._schemas[conn]

    @staticmethod
    def _indexed(s: dict) -> dict:
        nodes = s.get("nodes") or []
        s["by_id"] = {x["id"]: x for x in nodes}
        kids: Dict[str, list] = collections.defaultdict(list)
        for x in nodes:
            if x.get("parent"):
                kids[x["parent"]].append(x["id"])
        s["kids"] = kids
        return s

    def save_schema(self, conn: str, engine: str, nodes: List[dict]) -> Tuple[List[str], List[str]]:
        """Keep the new snapshot; returns (added ids, removed ids) of the structural kinds."""
        old = self.load_schema(conn)
        old_ids = set((old.get("by_id") or {}).keys())
        s = {"conn": conn, "engine": engine, "ts": utc_now(), "nodes": nodes}
        dg.save_json(self.schema_path(conn), s)
        self._schemas[conn] = self._indexed(dict(s))
        kinds = STRUCT_KINDS      # pods and jobs come and go: what appears / goes among these is a change
        new_ids = {x["id"] for x in nodes if x["kind"] in kinds}
        old_ids = {i for i in old_ids if (old["by_id"][i]["kind"] in kinds)}
        added = sorted(new_ids - old_ids) if old_ids else []
        removed = sorted(old_ids - new_ids) if old_ids else []
        if added or removed:
            dg.append_jsonl(self.schema_path(conn, ".log.jsonl"),
                            {"ts": utc_now(), "added": added[:200], "removed": removed[:200]})
        return added, removed

    def find_object(self, conn: str, ref: str) -> Optional[dict]:
        """A tree node by id or by what people call it: shop/deployment/web · deployment/web · deploy/web -n shop ·
        shop/web · web · node/minikube · namespace/shop · shop (a namespace)."""
        s = self.load_schema(conn)
        by = s.get("by_id") or {}
        ref = str(ref or "").strip().strip('"').strip("`")
        if not ref:
            return None
        if ref in by:
            return by[ref]
        if f"{conn}/{ref}" in by:
            return by[f"{conn}/{ref}"]
        m = re.match(r"^(\S+)\s+(?:-n|--namespace)[ =](\S+)$", ref)       # deploy/web -n shop
        ns_hint = ""
        if m:
            ref, ns_hint = m.group(1), m.group(2)
        nodes = list(by.values())
        parts = [p for p in ref.split("/") if p]
        cands: List[dict] = []
        if len(parts) == 3:                     # ns/kind/name or kind/ns/name
            for ns, kind, name in ((parts[0], parts[1], parts[2]), (parts[1], parts[0], parts[2])):
                x = by.get(f"{conn}/{k8s.kind_of(kind)}/{ns}/{name}")
                if x:
                    return x
        if len(parts) == 2:
            k = k8s.kind_of(parts[0])
            if k in k8s.KINDS:                  # kind/name (the namespace: the hint, the cluster's, else any)
                cands = [x for x in nodes if x["kind"] == k and x["name"] == parts[1]]
                want = ns_hint or (self.cluster_ns(conn) if k8s.namespaced(k) else "")
                pick = [x for x in cands if (x.get("meta") or {}).get("ns", "") == want] if want else []
                cands = pick or cands
            else:                               # ns/name
                cands = [x for x in nodes if x["path"] == ref and x["kind"] not in ("group",)]
        if not cands and len(parts) == 1:
            cands = [x for x in nodes if x["name"] == ref and x["kind"] not in ("group",)]
            if ns_hint:
                cands = [x for x in cands if (x.get("meta") or {}).get("ns") == ns_hint] or cands
        if not cands:
            low = ref.lower()
            cands = [x for x in nodes if x["kind"] != "group" and (x["path"].lower() == low or x["name"].lower() == low)]
        if not cands:
            return None
        order = {"deployment": 0, "statefulset": 0, "daemonset": 0, "cronjob": 1, "service": 1, "namespace": 2,
                 "node": 2, "ingress": 3, "job": 3, "pvc": 3, "configmap": 4, "secret": 4, "hpa": 4, "pod": 5,
                 "pv": 6, "storageclass": 6, "crd": 7, "conn": 9}
        return sorted(cands, key=lambda x: order.get(x["kind"], 8))[0]

    def cluster_ns(self, conn: str) -> str:
        """The cluster's namespace (clusters.yaml) — Memory knows it once the agent told it (set_conns)."""
        return str((getattr(self, "conns", {}).get(conn) or {}).get("namespace") or "default")

    def children(self, conn: str, sid: str) -> List[dict]:
        s = self.load_schema(conn)
        return [s["by_id"][k] for k in (s.get("kids") or {}).get(sid, []) if k in s["by_id"]]

    def conn_of(self, sid: str) -> str:
        return str(sid).split("/", 1)[0]

    def ensure_object(self, sid: str) -> Optional[str]:
        """The object's node in the graph (made the first time it matters), with HAS from its workload (a pod)."""
        conn = self.conn_of(sid)
        node = (self.load_schema(conn).get("by_id") or {}).get(sid)
        gid = self.obj_gid(sid)
        if node is None:
            if gid in self.graph.m.nodes:
                return gid
            kind, _, path = sid.partition("/")[2].partition("/")
            if not kind:
                return None
            self.graph.node("object", gid, conn=conn, kind=kind, path=path, name=path, space=self.space)
            self.ensure_conn(conn)
            self.graph.edge(gid, "IN", self.conn_gid(conn))
            return gid
        if node["kind"] == "conn":
            self.ensure_conn(conn)
            return self.conn_gid(conn)
        m = node.get("meta") or {}
        props = {"conn": conn, "kind": node["kind"], "path": node["path"], "name": node["name"],
                 "detail": node.get("detail") or "", "space": self.space}
        for k in ("ns", "status", "desired", "ready", "type"):
            if m.get(k) is not None and not isinstance(m.get(k), (dict, list)):
                props[k] = m[k]
        new = gid not in self.graph.m.nodes
        self.graph.node("object", gid, **props)
        if new:
            self.ensure_conn(conn)
            self.graph.edge(gid, "IN", self.conn_gid(conn))
            owner = str(m.get("owner") or "")       # a pod → its workload (HAS), when that is in the graph
            if node["kind"] == "pod" and "/" in owner:
                k, _, nm = owner.partition("/")
                ow = oid(conn, k, m.get("ns") or "", nm)
                if self.obj_gid(ow) in self.graph.m.nodes:
                    self.graph.edge(self.obj_gid(ow), "HAS", gid)
        return gid

    # ----- facts: idempotent by key; a rule that no longer fires resolves its fact
    def fact(self, text: str, kind: str = "fact", n: Optional[int] = None, conn: str = "",
             about: Optional[List[str]] = None, key: str = "") -> str:
        if key:
            gid = f"{self.space}:f:{sha8(key)}"
        else:
            gid = f"{self.space}:f{self.next_id('f')}"
        cur = self.graph.get(gid)
        props = {"text": clip(text.strip(), 1200), "kind": kind, "space": self.space, "conn": conn,
                 "key": key or "", "last": utc_now(), "seen": int(cur.get("seen") or 0) + 1,
                 "created": cur.get("created") or utc_now(), "resolved": None}
        if n:
            props["n"] = cur.get("n") or n
        self.graph.write({"op": "node", "kind": "fact", "gid": gid, "props": props})
        if n and self.exists(n):
            self.graph.edge(self.cg(n), "FOUND", gid, ts=utc_now())
            self.update(n, lambda c: c.setdefault("facts", []).append(gid) if gid not in (c.get("facts") or [])
                        else None, graph=False)
        for sid in about or []:
            og = self.ensure_object(sid)
            if og:
                self.graph.edge(gid, "ABOUT", og)
        return gid

    def resolve(self, prefix: str, keep: set):
        """Facts whose key starts with prefix and that the rules did not find again: resolved now."""
        for g, p in list(self.graph.m.nodes.items()):
            if p.get("_k") == "fact" and str(p.get("key") or "").startswith(prefix) and p.get("key") not in keep \
                    and not p.get("resolved"):
                self.graph.write({"op": "node", "kind": "fact", "gid": g, "props": {"resolved": utc_now()}})

    def facts_about(self, gids: List[str], limit: int = 10, include_resolved: bool = False) -> List[dict]:
        seen, out = set(), []
        for og in gids:
            for (t, f), _ in self.graph.m.inn.get(og, {}).items():
                if t == "ABOUT" and f not in seen:
                    p = self.graph.get(f)
                    if p and (include_resolved or not p.get("resolved")):
                        seen.add(f)
                        out.append(dict(p, gid=f))
        out.sort(key=lambda p: (str(p.get("last") or "")), reverse=True)
        return out[:limit]

    def steer(self, n: int, text: str, kind: str = "steer") -> str:
        gid = f"{self.space}:s{self.next_id('s')}"
        self.graph.node("steer", gid, text=clip(text, 1200), kind=kind, n=n, space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "STEERED", gid, ts=utc_now())
        return gid

    # ----- query shapes and measures
    def ran(self, n: int, conn: str, engine: str, fp: str, ms: float, objects: List[str]) -> str:
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        cur = self.graph.get(qg)
        runs = int(cur.get("runs") or 0) + 1
        avg = (float(cur.get("avg_ms") or 0) * (runs - 1) + float(ms or 0)) / runs
        self.graph.node("query", qg, fp=clip(fp, 1000), conn=conn, engine=engine, runs=runs, avg_ms=round(avg, 3),
                        max_ms=round(max(float(cur.get("max_ms") or 0), float(ms or 0)), 3),
                        last_ms=round(float(ms or 0), 3), last=utc_now(), space=self.space)
        if n and self.exists(n):
            self.graph.bump(self.cg(n), "RAN", qg, 1.0, "", last=utc_now(), ms=round(float(ms or 0), 3))
        for sid in objects:
            og = self.ensure_object(sid)
            if og:
                if (("USES", og) not in self.graph.m.out.get(qg, {})):
                    self.graph.edge(qg, "USES", og)
                if n and self.exists(n):
                    self.graph.bump(self.cg(n), "TOUCHED", og, 1.0, "", last=utc_now())
        return qg

    def measure(self, n: int, conn: str, fp: str, res: dict) -> str:
        mg = f"{self.space}:m{self.next_id('m')}"
        self.graph.node("measure", mg, label=res.get("label") or "", p50=res.get("p50"), p95=res.get("p95"),
                        min=res.get("min"), max=res.get("max"), n=res.get("n"), fp=clip(fp, 600), conn=conn, ctx=n,
                        r=res.get("id"), space=self.space, created=utc_now())
        self.graph.edge(self.cg(n), "MEASURED", mg, ts=utc_now())
        qg = f"{self.space}:q:{sha8(conn + '|' + fp)}"
        if qg in self.graph.m.nodes:
            self.graph.edge(mg, "OF", qg)
        self.update(n, lambda c: c.setdefault("measures", []).append(
            {"gid": mg, "r": res.get("id"), "label": res.get("label") or "", "p50": res.get("p50"),
             "p95": res.get("p95"), "fp": clip(fp, 300), "conn": conn, "ts": utc_now()}), graph=False)
        return mg

    # ----- tools
    def tool_path(self, name: str) -> str:
        return os.path.join(self.home, "tools", re.sub(r"[^\w-]+", "_", name) + ".yaml")

    def tools(self) -> List[dict]:
        out = []
        d = os.path.join(self.home, "tools")
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if f.endswith(".yaml"):
                t = dg.load_yaml(os.path.join(d, f), {})
                if t and t.get("name"):
                    out.append(t)
        return out

    def tool(self, name: str) -> Optional[dict]:
        t = dg.load_yaml(self.tool_path(name), None)
        return t if t and t.get("name") else None

    def save_tool(self, n: int, spec: dict) -> dict:
        cur = self.tool(spec["name"]) or {}
        versions = list(cur.get("versions") or [])
        if cur:
            versions.append({k: cur.get(k) for k in ("version", "engine", "description", "params", "steps",
                                                     "created")})
        t = {"name": spec["name"], "engine": spec.get("engine") or "", "description": spec.get("description") or "",
             "params": list(spec.get("params") or []), "steps": list(spec.get("steps") or []),
             "version": int(cur.get("version") or 0) + 1, "created": utc_now(), "by": f"c{n}",
             "versions": versions[-10:]}
        dg.save_yaml(self.tool_path(t["name"]), t)
        tg_ = f"{self.space}:tool:{t['name']}"
        self.graph.node("tool", tg_, name=t["name"], engine=t["engine"], description=clip(t["description"], 400),
                        params=" ".join(t["params"]), version=t["version"], space=self.space, steps=len(t["steps"]))
        if n and self.exists(n):
            self.graph.edge(self.cg(n), "MADE", tg_, version=t["version"], ts=utc_now())
            self.update(n, lambda c: c.setdefault("tools", []).append({"name": t["name"], "v": t["version"],
                                                                        "made": True}), graph=False)
        return t

    def used_tool(self, n: int, name: str):
        tg_ = f"{self.space}:tool:{name}"
        if tg_ in self.graph.m.nodes and n and self.exists(n):
            self.graph.bump(self.cg(n), "USED", tg_, 1.0, "", last=utc_now())
            c = self.card(n)
            if not any(x.get("name") == name for x in c.get("tools") or []):
                self.update(n, lambda cc: cc.setdefault("tools", []).append({"name": name, "used": True}),
                            graph=False)

    # ----- pins
    def pin(self, n: int, sid: str) -> bool:
        """Toggle: True when sid is pinned now."""
        conn = self.conn_of(sid)
        node = (self.load_schema(conn).get("by_id") or {}).get(sid) or {}
        c = self.card(n)
        pinned = c.get("pinned") or []
        if any(p.get("id") == sid for p in pinned):
            self.update(n, lambda cc: cc.__setitem__("pinned", [p for p in pinned if p.get("id") != sid]),
                        graph=False)
            og = self.obj_gid(sid) if node.get("kind") != "conn" else self.conn_gid(conn)
            self.graph.unedge(self.cg(n), "PINNED", og)
            return False
        item = {"id": sid, "conn": conn, "kind": node.get("kind") or "", "path": node.get("path") or sid,
                "name": node.get("name") or sid, "ts": utc_now()}
        og = self.ensure_object(sid)

        def upd(cc):
            cc.setdefault("pinned", []).append(item)
            if not cc.get("conn"):
                cc["conn"] = conn
        self.update(n, upd)
        if og:
            self.graph.edge(self.cg(n), "PINNED", og, ts=utc_now())
        return True

    # ----- recall
    def index(self) -> dg.BM25:
        with self.lock:
            if self._index is not None and self._index_v == self.graph.version:
                return self._index
            ix = dg.BM25()
            for g, p in list(self.graph.m.nodes.items()):
                k = p.get("_k")
                if k == "context":
                    ix.add(g, f"{p.get('title', '')} {p.get('goal', '')} {p.get('summary', '')}")
                elif k in ("fact", "steer"):
                    ix.add(g, p.get("text", ""))
                elif k == "tool":
                    ix.add(g, f"{p.get('name', '')} {p.get('description', '')}")
                elif k == "query":
                    ix.add(g, p.get("fp", ""))
                elif k == "object":
                    ix.add(g, f"{p.get('path', '')} {p.get('kind', '')} {p.get('conn', '')}")
                elif k == "export":
                    ix.add(g, f"export file {os.path.basename(str(p.get('path') or ''))} {p.get('format', '')} "
                              f"{p.get('conn', '')} {p.get('fp', '')}")
            self._index, self._index_v = ix, self.graph.version
            return ix

    def describe(self, g: str, width: int = 200) -> str:
        p = self.graph.get(g)
        k = p.get("_k")
        if k == "context":
            return (f"context c{p.get('n')} \"{clip(p.get('title'), 70)}\" ({p.get('status') or '?'})"
                    + (f": {clip(line1(p.get('summary')), width)}" if p.get("summary") else ""))
        if k == "fact":
            return (f"{p.get('kind') or 'fact'}{' (resolved)' if p.get('resolved') else ''}: "
                    f"{clip(line1(p.get('text')), width)}")
        if k == "tool":
            return f"tool {p.get('name')}({p.get('params') or ''}) v{p.get('version')}: {clip(p.get('description'), width)}"
        if k == "query":
            return (f"query shape on {p.get('conn')} ×{p.get('runs')} avg {rd.fmt_ms(p.get('avg_ms'))}: "
                    f"{clip(line1(p.get('fp')), width)}")
        if k == "object":
            return f"{p.get('kind')} {p.get('path')} ({p.get('conn')})" + (f" {p.get('detail')}" if p.get("detail")
                                                                          else "")
        if k == "measure":
            return f"bench {p.get('label') or ''} p50 {rd.fmt_ms(p.get('p50'))} p95 {rd.fmt_ms(p.get('p95'))}"
        if k == "steer":
            return f"user {p.get('kind') or 'said'}: {clip(line1(p.get('text')), width)}"
        if k == "conn":
            return f"cluster {p.get('name')} (kubernetes {p.get('version') or ''})"
        if k == "export":
            return (f"export r{p.get('r')} of c{p.get('ctx')}: {p.get('rows')} {rd.export_unit(p.get('format'))} {p.get('format')} "
                    f"{rd.human_bytes(p.get('bytes'))}{'' if p.get('complete') else ' (partial)'} → "
                    f"{rd.home_path(p.get('path'))} · {clip(line1(p.get('fp')), max(40, width - 80))}")
        return g

    def recall(self, query: str, here: Optional[int] = None, k: int = 8, kinds=None, exclude=()) -> List[dict]:
        ix = self.index()
        excl = set(exclude)
        if here:
            excl.add(self.cg(here))

        def ok(g):
            kd = self.graph.m.kind(g)
            return g not in excl and kd not in dg.HUBS and (not kinds or kd in kinds)

        lex = [g for g, _ in ix.search(query, 40, keep=ok)] if query else []
        graph_rank, why_graph = [], {}
        if here:
            nb, _ = self.graph.neighbors(self.cg(here), 30)
            graph_rank = [g for g, _, _ in nb if ok(g) and g in self.graph.m.nodes]
            why_graph = {g: w for g, _, w in nb}
        fused: Dict[str, float] = collections.defaultdict(float)
        for rank, g in enumerate(lex):
            fused[g] += 1.0 / (60 + rank)
        for rank, g in enumerate(graph_rank):
            fused[g] += 0.8 / (60 + rank)
        lex_set = set(lex[:15])
        out = []
        for g, s in sorted(fused.items(), key=lambda kv: -kv[1])[:k]:
            why = (["words"] if g in lex_set else []) + ([why_graph[g]] if g in why_graph else [])
            out.append({"gid": g, "kind": self.graph.m.kind(g), "score": round(s * 100, 2),
                        "why": "+".join(why) or "?", "line": self.describe(g)})
        return out

    # ----- what the contexts around one know
    def objects_of(self, n: int) -> Dict[str, float]:
        """The objects context n pinned (weight 3) or touched (its weight)."""
        out: Dict[str, float] = {}
        for (t, b), p in self.graph.m.out.get(self.cg(n), {}).items():
            if t == "PINNED":
                out[b] = out.get(b, 0) + 3.0
            elif t == "TOUCHED":
                out[b] = out.get(b, 0) + min(3.0, float(p.get("weight") or 1.0))
        return out

    def neighbours(self, n: int, limit: int = 6) -> List[dict]:
        cg_ = self.cg(n)
        m = self.graph.m
        score: Dict[int, float] = collections.defaultdict(float)
        why: Dict[int, List[str]] = collections.defaultdict(list)
        shared: Dict[int, List[str]] = collections.defaultdict(list)
        c = self.card(n)
        if c.get("tail") and self.exists(c["tail"]):
            score[c["tail"]] += 5
            why[c["tail"]].append("tail")
        for (t, a), _ in m.inn.get(cg_, {}).items():
            if t == "TAIL":
                k = self.n_of(a)
                if k:
                    score[k] += 4
                    why[k].append("came after")
        mine = self.objects_of(n)
        for og, w in mine.items():
            for (t, a), p in m.inn.get(og, {}).items():
                if t in ("PINNED", "TOUCHED") and a != cg_:
                    k = self.n_of(a)
                    if k:
                        score[k] += w * (3.0 if t == "PINNED" else min(3.0, float(p.get("weight") or 1.0))) * 0.3
                        nm = (m.nodes.get(og) or {}).get("path") or og
                        if nm not in shared[k]:
                            shared[k].append(nm)
        for (t, b), p in m.out.get(cg_, {}).items():
            if t == "RELATED":
                k = self.n_of(b)
                if k:
                    score[k] += float(p.get("weight") or 1.0)
                    why[k].append("+".join(p.get("kinds") or ["related"]))
        out = []
        for k, s in sorted(score.items(), key=lambda kv: -kv[1])[:limit]:
            if not self.exists(k) or k == n:
                continue
            kc = self.card(k)
            last = next((r for r in reversed(kc.get("requests") or []) if r.get("answer")), {})
            kog = {og for og in self.objects_of(k)}
            fs = [f for f in self.facts_about([og for og in mine if og in kog], 3)] if mine else []
            if not fs:
                fs = [dict(self.graph.get(g), gid=g) for g in (kc.get("facts") or [])[-2:] if self.graph.get(g)]
            best = None
            for ms in kc.get("measures") or []:
                if best is None or float(ms.get("p50") or 1e18) < float(best.get("p50") or 1e18):
                    best = ms
            exps = [{"r": x.get("r"), "path": x.get("path"), "rows": x.get("rows"), "format": x.get("format")}
                    for x in (kc.get("exports") or [])[-2:]]
            out.append({"n": k, "title": kc.get("title"), "status": kc.get("status"), "exports": exps,
                        "why": why.get(k) or
                        (["shares " + ", ".join(shared[k][:3])] if shared.get(k) else ["near"]),
                        "shared": shared.get(k, [])[:4], "answer": last.get("answer") or "", "next": kc.get("next"),
                        "facts": [f.get("text") for f in fs if f.get("text")][:2],
                        "tools": [t.get("name") for t in kc.get("tools") or [] if t.get("made")][:3],
                        "measure": best, "score": round(s, 2)})
        return out

    # ----- the chat history: old requests go to disk (history.jsonl), the card keeps the last ones and a digest
    def hpath(self, n: int) -> str:
        return os.path.join(self.cdir(n), "history.jsonl")

    def archive(self, n: int, keep: int) -> List[dict]:
        """Requests beyond the last keep move to history.jsonl; their words stay in the card's vocabulary."""
        with self.lock:
            c = self.card(n)
            reqs = c.get("requests") or []
            if not c or len(reqs) <= keep:
                return []
            old, c["requests"] = reqs[:-keep], reqs[-keep:]
            for r in old:
                dg.append_jsonl(self.hpath(n), r)
            voc = collections.Counter({str(w): int(v) for w, v in (c.get("vocab") or {}).items()})
            for r in old:
                voc.update(dg.terms(r.get("text")))
                voc.update(dg.terms(clip(r.get("answer"), 400)))
            c["vocab"] = dict(voc.most_common(60))
            c["archived"] = int(c.get("archived") or 0) + len(old)
            self.save(c)
            return old

    def history(self, n: int) -> List[dict]:
        return list(dg.read_jsonl(self.hpath(n)))

    def history_search(self, n: int, query: str, k: int = 6) -> List[str]:
        """The archived requests (and the turns of every request) of context n that match the words."""
        ix = dg.BM25()
        docs: Dict[str, str] = {}
        for r in self.history(n):
            key = f"q{r.get('k')}"
            docs[key] = (f"request {r.get('k')} ({when(r.get('ts'))[:16]}): » {clip(r.get('text'), 300)} → "
                         f"{clip(line1(r.get('answer') or '(no answer)'), 400)}")
            ix.add(key, f"{r.get('text')} {r.get('answer')}")
        for i, t in enumerate(dg.read_jsonl(os.path.join(self.cdir(n), "trace.jsonl"))):
            if t.get("k") == "act":
                a = t.get("a") or {}
                key = f"t{i}"
                docs[key] = (f"request {t.get('rk')} turn {t.get('turn')}: {a.get('action')} "
                             f"{clip(line1(a.get('q') or a.get('object') or a.get('text') or a.get('cmd') or ''), 160)}"
                             f" → {clip(line1(t.get('r')), 300)}")
                ix.add(key, f"{a.get('action')} {json.dumps(a, ensure_ascii=False)} {t.get('r')}")
        if not query.strip():
            return [docs[k] for k in list(docs)[-k:]]
        return [docs[key] for key, _ in ix.search(query, k)]

    # ----- the audit trail
    def audit(self, who: str = "kuka", op: str = "", target: str = "", text: str = "", level: str = "read",
              ok: bool = True, c: Optional[int] = None, approval: str = "", ms=None, error: str = "", rows=None,
              ts: str = "", conn: str = ""):
        rec = {"ts": ts or utc_now(), "who": who, "op": op, "target": target, "conn": conn, "level": level,
               "approval": approval or ("read" if level == "read" else ""), "ok": bool(ok), "c": c, "ms": ms,
               "rows": rows, "text": clip(k8s.mask_cmd(text), 1200), "error": clip(k8s.mask_cmd(error), 400)}
        rec = {k: v for k, v in rec.items() if v not in (None, "")}
        path = os.path.join(self.home, "audit.jsonl")
        with self.lock:
            try:
                if os.path.getsize(path) > 20 * 1024 * 1024:
                    os.replace(path, os.path.join(self.home, f"audit.{stamp()}.jsonl"))
            except OSError:
                pass
            dg.append_jsonl(path, rec)

    def audit_tail(self, words: str = "", k: int = 100, c: Optional[int] = None) -> List[dict]:
        path = os.path.join(self.home, "audit.jsonl")
        tail: collections.deque = collections.deque(maxlen=20000)
        try:
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    tail.append(ln)
        except OSError:
            return []
        ws = [w.lower() for w in str(words or "").split()]
        out = []
        for ln in reversed(tail):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if c and r.get("c") != c:
                continue
            if ws:
                hay = " ".join(str(r.get(x) or "") for x in ("who", "op", "target", "conn", "level", "approval",
                                                              "text", "error")).lower()
                if "failed" in ws and r.get("ok"):
                    continue
                if not all(w in hay for w in ws if w != "failed"):
                    continue
            out.append(r)
            if len(out) >= k:
                break
        return list(reversed(out))

    def metrics(self, rec: dict):
        path = os.path.join(self.home, "ops", "metrics.jsonl")
        with self.lock:
            dg.append_jsonl(path, {"ts": utc_now(), **rec})
            try:
                if os.path.getsize(path) > 4 * 1024 * 1024:
                    with open(path, encoding="utf-8") as f:
                        lines = f.readlines()
                    dg.atomic_write(path, "".join(lines[len(lines) // 2:]))
            except OSError:
                pass

    # ----- incidents
    def ig(self, i: int) -> str:
        return f"{self.space}:i{i}"

    def incident_path(self, i: int) -> str:
        return os.path.join(self.home, "incidents", f"i{int(i)}.yaml")

    def incident(self, i) -> Optional[dict]:
        i = self.incident_id(i)
        return (dg.load_yaml(self.incident_path(i), None) or None) if i else None

    def incident_id(self, ref) -> Optional[int]:
        m = re.match(r"^\s*i?(\d+)\s*$", str(ref if ref is not None else ""))
        return int(m.group(1)) if m else None

    def incidents(self, statuses=None) -> List[dict]:
        out = []
        d = os.path.join(self.home, "incidents")
        for f in os.listdir(d) if os.path.isdir(d) else []:
            m = re.match(r"^i(\d+)\.yaml$", f)
            if m:
                x = dg.load_yaml(os.path.join(d, f), None)
                if x and (not statuses or x.get("status") in statuses):
                    out.append(x)
        return sorted(out, key=lambda x: int(x.get("id") or 0))

    def save_incident(self, inc: dict):
        with self.lock:
            dg.save_yaml(self.incident_path(inc["id"]), inc)
            self.graph.node("incident", self.ig(inc["id"]), id=inc["id"], title=inc.get("title"), sev=inc.get("sev"),
                            status=inc.get("status"), target=inc.get("target"), kind=inc.get("kind"),
                            kinds=list(inc.get("kinds") or []), conn=inc.get("conn") or "", opened=inc.get("opened"),
                            mitigated=inc.get("mitigated"), resolved=inc.get("resolved"),
                            cause=clip(inc.get("cause"), 600), fix=clip(inc.get("fix"), 600),
                            lesson=clip(inc.get("lesson"), 600), ctx=inc.get("context"), space=self.space)

    def target_gid(self, target: str) -> Optional[str]:
        """The graph node an incident is ON: a resource (its tree id: kukat/deployment/shop/web, kukat/node/n1) or a
        cluster (conn:<name>)."""
        if not target:
            return None
        if target.startswith("conn:"):
            self.ensure_conn(target[5:])
            return self.conn_gid(target[5:])
        return self.ensure_object(target)

    def open_incident(self, key: str, title: str, sev: int, target: str, kind: str, conn: str,
                      detail: str = "") -> Tuple[dict, str]:
        """(incident, "new" | "same" (one is open for this key: a line in its timeline) | "again" (mitigated in the
        last hour and back: reopened))."""
        with self.lock:
            for x in reversed(self.incidents(("open", "investigating", "mitigated", "resolved"))):
                if x.get("key") != key:
                    continue
                if x["status"] == "resolved":
                    # a lingering symptom (the api, a workload still short) of the outage just resolved is its tail;
                    # a pod crashing again is a new incident (SEEN BEFORE shows this one)
                    if time.time() - iso_ts(x.get("resolved")) > 90 or kind not in ("api", "unavailable", "notready",
                                                                                     "restarts", "endpoints"):
                        continue
                    x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "signal", "who": "monitor",
                                                         "text": f"right after it was resolved: {title}"})
                    self.save_incident(x)
                    return x, "same"     # the tail of the outage just resolved, not a new one
                if x["status"] == "mitigated":
                    if time.time() - iso_ts(x.get("mitigated")) > 3600:
                        continue
                    x["status"] = "open"
                    x["mitigated"] = None
                    x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "signal", "who": "monitor",
                                                         "text": f"again: {title}"})
                    x["sev"] = min(int(x.get("sev") or 3), int(sev))
                    x["count"] = int(x.get("count") or 1) + 1
                    self.save_incident(x)
                    return x, "again"
                tl = x.setdefault("timeline", [])
                recent = [e for e in tl[-6:] if e.get("kind") == "signal" and e.get("text") == title]
                if not recent:
                    tl.append({"ts": utc_now(), "kind": "signal", "who": "monitor", "text": title})
                if kind not in (x.get("kinds") or []):
                    x["kinds"] = list(x.get("kinds") or []) + [kind]
                x["sev"] = min(int(x.get("sev") or 3), int(sev))
                x["count"] = int(x.get("count") or 1) + 1
                x["last"] = utc_now()
                self.save_incident(x)
                return x, "same"
            i = self.next_id("i")
            inc = {"id": i, "key": key, "title": clip(title, 200), "sev": int(sev), "status": "open",
                   "target": target, "kind": kind, "kinds": [kind], "conn": conn, "opened": utc_now(),
                   "last": utc_now(), "count": 1, "detail": clip(detail, 2000), "context": None, "mitigated": None,
                   "resolved": None, "cause": "", "fix": "", "lesson": "",
                   "timeline": [{"ts": utc_now(), "kind": "signal", "who": "monitor", "text": title}]}
            self.save_incident(inc)
            tg = self.target_gid(target)
            if tg:
                self.graph.edge(self.ig(i), "ON", tg)
            return inc, "new"

    def incident_event(self, i: int, text: str, kind: str = "note", who: str = "kuka"):
        with self.lock:
            x = self.incident(i)
            if not x:
                return
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": kind, "who": who, "text": clip(text, 1000)})
            self.save_incident(x)

    def set_incident(self, i: int, status: str, why: str = "", who: str = "kuka"):
        with self.lock:
            x = self.incident(i)
            if not x or x.get("status") == status:
                return
            x["status"] = status
            if status == "mitigated":
                x["mitigated"] = utc_now()
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "status", "who": who,
                                                 "text": f"{status}" + (f": {why}" if why else "")})
            self.save_incident(x)
            n = x.get("context")
            if n and self.exists(n):
                self.update(n, lambda c: c.__setitem__("incident_status", status), graph=False)

    def resolve_incident(self, i: int, cause: str, fix: str, lesson: str, who: str = "kuka",
                         n: Optional[int] = None) -> Optional[str]:
        """Resolved, with the post-mortem; the lesson becomes a fact (kind lesson) the next incident on the same
        target, or of the same kind, is shown ([SEEN BEFORE], LEARNED)."""
        with self.lock:
            x = self.incident(i)
            if not x:
                return None
            x.update(status="resolved", resolved=utc_now(), cause=clip(cause, 1500), fix=clip(fix, 1500),
                     lesson=clip(lesson, 1500))
            x.setdefault("timeline", []).append({"ts": utc_now(), "kind": "status", "who": who,
                                                 "text": f"resolved: {clip(cause, 300)}"})
            self.save_incident(x)
        about = [x['target']] if x.get("target") and not str(x["target"]).startswith("conn:") else []
        fg = self.fact(f"lesson from incident i{i} ({x.get('target')}: {x.get('title')}): {lesson}"
                       + (f" — cause: {cause}" if cause else "") + (f" — fix: {fix}" if fix else ""), "lesson",
                       n=n or x.get("context"), conn=x.get("conn") or "", about=about, key=f"lesson:incident:{i}")
        self.graph.edge(self.ig(i), "LEARNED", fg, ts=utc_now())
        c = x.get("context")
        if c and self.exists(c):
            self.update(c, lambda cc: cc.update(incident_status="resolved", status="idle"))
        return fg

    def link_incident(self, i: int, n: int):
        with self.lock:
            x = self.incident(i)
            if not x:
                return
            x["context"] = n
            self.save_incident(x)
        self.graph.edge(self.cg(n), "HANDLES", self.ig(i), ts=utc_now())
        self.update(n, lambda c: c.update(incident=i, incident_status=x.get("status")), graph=True)

    def similar_incidents(self, i: int, limit: int = 5) -> List[dict]:
        """Earlier incidents on the same target or of the same kind, those with a cause first."""
        x = self.incident(i) or {}
        out = []
        for y in self.incidents():
            if y["id"] == i:
                continue
            same_t = y.get("target") == x.get("target")
            same_k = bool(set(y.get("kinds") or [y.get("kind")]) & set(x.get("kinds") or [x.get("kind")]))
            if same_t or same_k:
                out.append((2 * same_t + same_k + (1 if y.get("lesson") else 0), y.get("opened") or "", y))
        out.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [y for _, _, y in out[:limit]]

    def last_context_on(self, conn: str, ct: str) -> Optional[int]:
        """The latest incident context on the same resource (incidents chain by target in CONTEXTS)."""
        for y in reversed(self.incidents()):
            if ct and y.get("target") == ct and y.get("context") and self.exists(y["context"]):
                return int(y["context"])
        return None

    # ----- backups
    def backup_dir(self, conn: str) -> str:
        d = os.path.join(self.home, "backups", re.sub(r"[^\w.-]+", "_", conn))
        os.makedirs(d, exist_ok=True)
        return d

    def _bindex(self) -> str:
        return os.path.join(self.home, "backups", "index.jsonl")

    def backups(self, conn: Optional[str] = None) -> List[dict]:
        by: Dict[int, dict] = {}
        for r in dg.read_jsonl(self._bindex()):
            if r.get("id"):
                by[int(r["id"])] = r
        out = [r for _, r in sorted(by.items()) if not conn or r.get("conn") == conn]
        return out

    def backup(self, ref) -> Optional[dict]:
        ref = str(ref or "").strip()
        m = re.match(r"^b?(\d+)$", ref)
        if m:
            return next((b for b in self.backups() if int(b["id"]) == int(m.group(1))), None)
        ok = [b for b in self.backups(ref or None) if b.get("ok") and not b.get("removed")]
        return ok[-1] if ok else None

    def _bnode(self, r: dict):
        v = r.get("verify") or {}
        self.graph.node("backup", f"{self.space}:b{r['id']}", id=r["id"], conn=r.get("conn"), engine=r.get("engine"),
                        path=r.get("path") or "", bytes=r.get("bytes"), sha256=r.get("sha256") or "",
                        method=r.get("method") or "", ok=bool(r.get("ok")), error=clip(r.get("error"), 400),
                        verified=v.get("ok"), check=clip(v.get("detail"), 300), namespaces=" ".join(r.get("namespaces") or []),
                        removed=r.get("removed"), created=r.get("ts"), space=self.space)

    def add_backup(self, rec: dict) -> dict:
        with self.lock:
            r = dict(rec, id=self.next_id("b"), ts=utc_now())
            dg.append_jsonl(self._bindex(), r)
            self._bnode(r)
            bg = f"{self.space}:b{r['id']}"
            if r.get("conn"):
                self.ensure_conn(r["conn"])
                self.graph.edge(bg, "IN", self.conn_gid(r["conn"]))
            n = r.get("c")
            if n and self.exists(n):
                self.graph.edge(self.cg(n), "BACKED_UP", bg, ts=utc_now())
                item = {"b": r["id"], "conn": r.get("conn"), "ok": r.get("ok"), "path": r.get("path") or "",
                        "bytes": r.get("bytes"), "verified": (r.get("verify") or {}).get("ok"), "ts": r["ts"],
                        "error": clip(r.get("error"), 200)}
                self.update(n, lambda c: c.setdefault("backups", []).append(item), graph=False)
            return r

    def update_backup(self, bid: int, **kv):
        with self.lock:
            r = self.backup(bid)
            if not r:
                return
            r.update(kv)
            dg.append_jsonl(self._bindex(), r)
            self._bnode(r)



# ---------------------------------------------------------------- the agent
class Agent:
    """Works requests of a context in turns (one JSON action each); a second worker runs the user's own queries."""

    def __init__(self, args, mem: Memory, llm: LLM, out: Callable, on_result: Callable, on_schema: Callable,
                 conns: Dict[str, dict]):
        self.args, self.mem, self.llm = args, mem, llm
        self.out = out                  # out(text, col, c)
        self.on_result = on_result      # on_result(c, res)
        self.on_schema = on_schema      # on_schema(conn)
        self.on_update: Callable = lambda n, rid: None   # result rid of context n changed (an export's progress)
        self.exports: Dict[int, dict] = {}  # rid -> {"n", "cancel", "thread", "path", "why"}: exports running
        self.conns = conns              # name -> cfg (clusters.yaml)
        mem.conns = conns               # Memory reads a cluster's namespace from it
        self.adapters: Dict[str, k8s.Cluster] = {}
        self.cstate: Dict[str, dict] = {}   # name -> {"status", "error", "version", "engine"}
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs: collections.deque = collections.deque()
        self.direct: "collections.deque" = collections.deque()
        self.dcv = threading.Condition(threading.Lock())
        self.steer: collections.deque = collections.deque()
        self.cancel = threading.Event()
        self.busy = False
        self.dbusy = False
        self.quit = False
        self.pending: Optional[dict] = None
        self.plock = threading.Lock()
        self.awaiting = False
        self.session_ok: set = set()
        self.auto_yes = bool(getattr(args, "yes", False)) or autopilot_allows()
        self.cyc: Dict = {}
        self.worker = threading.Thread(target=self.work, daemon=True, name="kuka-agent")
        self.dworker = threading.Thread(target=self.dwork, daemon=True, name="kuka-direct")
        self.tl = threading.local()     # .approval: how the last statement of this thread was approved (the audit)
        self.on_add_conn: Callable = lambda name, cfg: None   # the shell saves clusters.yaml
        self.magnets_on = not bool(getattr(args, "no_magnets", False))
        self.turn_objs: List[str] = []      # objects the current turn's queries touched (a magnet step)
        self.req_objs: List[str] = []       # … the current request's
        self.ops = ops.Ops(self)

    # ----- output
    def say(self, text: str, col: str = "plain", c=None):
        self.out(text, col, c)

    # ----- clusters
    def adapter(self, name: str) -> k8s.Cluster:
        with self.lock:
            a = self.adapters.get(name)
            if a is None:
                cfg = self.conns.get(name)
                if cfg is None:
                    raise k8s.KubeError(f"no cluster {name!r} (clusters: {', '.join(self.conns) or 'none'}; "
                                        "===a <name> <context> [kubeconfig] adds one)")
                if cfg.get("minikube") and not cfg.get("kubeconfig"):    # kuka's own kubeconfig, in its home
                    cfg = dict(cfg, kubeconfig=os.path.join(self.mem.home, "kube", f"{cfg['minikube']}.kubeconfig"))
                a = k8s.open_adapter(name, cfg, timeout=self.args.timeout, fetch=self.args.fetch)
                # what kuka does for a minikube container (docker start, a new port) shows where the work is
                a.on_note = lambda t: self.say(f"   ⎈ {t}", "dim", (self.cyc or {}).get("n"))
                self.adapters[name] = a
        return a

    def connect(self, name: str) -> Tuple[bool, str]:
        st = self.cstate.setdefault(name, {})
        try:
            a = self.adapter(name)
            st["engine"] = a.engine
            v = a.connect()
            st.update(status="up", version=v, error="", via=a.via, where=a.where())
            self.mem.ensure_conn(name, a.engine, v, a.where())
            return True, v
        except Exception as e:
            st.update(status="down", error=line1(e, 200))
            try:
                st.setdefault("engine", k8s.engine_of(self.conns.get(name) or {}))
            except Exception:
                pass
            return False, str(e)

    def refresh_schema(self, name: str, force: bool = False) -> str:
        """Connect, take a schema snapshot (when missing, old, or forced), record what changed and what it says."""
        ok, v = self.connect(name)
        snap = self.mem.load_schema(name)
        age_h = (time.time() - calendar.timegm(time.strptime(snap["ts"], "%Y-%m-%dT%H:%M:%SZ"))) / 3600 \
            if snap.get("ts") else 1e9
        if not ok:
            self.on_schema(name)
            return f"{name}: {line1(v, 160)}"
        if not force and age_h < self.args.schema_age and snap.get("nodes"):
            self.on_schema(name)
            return f"{name}: resources read {when(snap['ts'])}"
        a = self.adapter(name)
        st = self.cstate[name]
        st["status"] = "reading"
        self.on_schema(name)
        try:
            t0 = time.time()
            nodes = a.schema()
            added, removed = self.mem.save_schema(name, a.engine, nodes)
            st["status"] = "up"
        except Exception as e:
            st.update(status="up", error=f"schema: {line1(e, 160)}")
            self.on_schema(name)
            return f"{name}: reading its resources failed: {line1(e, 160)}"
        by = self.mem.load_schema(name).get("by_id") or {}
        for sid in added[:20]:
            x = by.get(sid) or {}
            if x.get("kind") in ("namespace", "node", "deployment", "statefulset", "daemonset", "cronjob", "service",
                                 "ingress", "pvc", "hpa", "crd"):
                self.mem.fact(f"change on {name}: {x.get('kind')} {x.get('path')} appeared ({clip(x.get('detail'), 120)})",
                              "schema", conn=name, about=[sid], key=f"change:{name}:+{sid}:{utc_now()[:10]}")
        for sid in removed[:20]:
            kind, _, path = sid.partition("/")[2].partition("/")
            if kind in ("namespace", "node", "deployment", "statefulset", "daemonset", "cronjob", "service",
                        "ingress", "pvc", "hpa", "crd"):
                self.mem.fact(f"change on {name}: {kind} {path} is gone", "schema", conn=name,
                              key=f"change:{name}:-{sid}:{utc_now()[:10]}")
        ins = schema_insights(a.engine, nodes, name)
        keep = set()
        for x in ins:
            keep.add(x["key"])
            self.mem.fact(x["text"], "schema", conn=name, about=x.get("about"), key=x["key"])
        self.mem.resolve(f"schema:{name}:", keep)
        self.on_schema(name)
        return (f"{name}: {len(nodes)} resources in {time.time() - t0:.1f} s" +
                (f" · {len(added)} new, {len(removed)} gone since the last snapshot" if added or removed else ""))

    def mentioned(self, conn: str, text: str, limit: int = 3) -> List[str]:
        """Resources the text names (workloads, services, namespaces, nodes, …): kind/name, ns/name or a name long
        enough to mean something (pods only by their full name)."""
        s = self.mem.load_schema(conn) if conn else {}
        names: Dict[str, str] = {}
        for x in s.get("nodes") or []:
            if x["kind"] in ("group", "conn", "secret", "configmap"):
                continue
            nm = x["name"].lower()
            if x["kind"] != "pod" and len(nm) >= 3:
                names.setdefault(nm, x["id"])
            names.setdefault(x["path"].lower(), x["id"])
            names.setdefault(f"{x['kind']}/{nm}", x["id"])
        out = []
        for w in re.findall(r"[A-Za-z0-9][\w.\-/]*", text or ""):
            w = w.lower().strip(".:/-")
            if "/" in w:
                k, _, nm = w.rpartition("/")
                w2 = f"{k8s.kind_of(k)}/{nm}" if k8s.kind_of(k) in k8s.KINDS else w
            else:
                w2 = w
            for cand in (w2, w):
                sid = names.get(cand) if cand else None
                if sid and sid not in out:
                    out.append(sid)
                    break
            if len(out) >= limit:
                break
        return out

    def add_conn(self, name: str, cfg: dict):
        """A new or changed cluster (===a, a watch switched): kept in clusters.yaml by the shell."""
        self.conns[name] = dict(cfg)
        self.adapters.pop(name, None)
        self.on_add_conn(name, dict(cfg))

    def conn_line(self, name: str) -> str:
        st = self.cstate.get(name) or {}
        cfg = self.conns.get(name) or {}
        s = self.mem.load_schema(name)
        top = [x for x in s.get("nodes") or [] if x["kind"] == "conn"]
        detail = top[0]["detail"] if top else (f"k8s {st.get('version')}" if st.get("version") else "not read yet")
        guard = str(cfg.get("guard") or "normal")
        return f"{name} ({clip(detail, 90)} · ns {cfg.get('namespace') or 'default'}" + \
            (f" · guard {guard}" if guard != "normal" else "") + \
            ("" if st.get("status") in ("up", "reading", None) else f"; DOWN: {clip(st.get('error'), 80)}") + ")"

    def engine_of(self, conn: str) -> str:
        e = (self.cstate.get(conn) or {}).get("engine")
        if e:
            return e
        try:
            return k8s.engine_of(self.conns.get(conn) or {}) if conn in self.conns else ""
        except k8s.KubeError:
            return ""

    # ----- the cluster a request is about (the context's cluster follows the work)
    def focus_conn(self, n: int, text: str) -> Tuple[str, str, int]:
        """(cluster, why, strength) for a request: 3 named in it (its name or its context's) · 2 resources only that
        cluster has · 1 the context's pins are all on it · 0 the context's own cluster."""
        c = self.mem.card(n)
        home = c.get("conn") if c.get("conn") in self.conns else ""
        conns = list(self.conns)
        if not conns:
            return "", "", 0

        def said(x: str) -> bool:
            words = {x, str((self.conns.get(x) or {}).get("context") or "")}
            return any(w and re.search(r"(?<![\w-])" + re.escape(w) + r"(?![\w-])", text, re.I) for w in words)
        named = [x for x in conns if said(x)]
        if named:
            pick = home if home in named else max(named, key=len)
            return pick, "named in the request", 3
        hits = {x: self.mentioned(x, text, 5) for x in conns if self.mem.load_schema(x).get("nodes")}
        if home and hits.get(home):
            return home, "", 0
        withobj = [x for x in conns if hits.get(x)]
        if len(withobj) == 1:
            obj = hits[withobj[0]][0].split("/", 1)[-1]
            return withobj[0], f"the request names {obj}, which is there", 2
        pins = [p for p in c.get("pinned") or [] if p.get("conn") in self.conns]
        pconns = {p["conn"] for p in pins}
        if pins and home not in pconns and len(pconns) == 1:
            return pins[-1]["conn"], f"the context's pins are there ({pins[-1].get('path') or pins[-1].get('id')})", 1
        if home:
            return home, "", 0
        if len(conns) == 1:
            return conns[0], "the only cluster", 1
        auto = [x for x in conns if (self.conns.get(x) or {}).get("auto")]
        return (auto[0], "the cluster read at start", 1) if len(auto) == 1 else ("", "", 0)

    def set_conn(self, n: int, conn: str, why: str, by: str = "kuka"):
        """The context works on conn from now on (its default "conn", [FOCUS], the card)."""
        mem = self.mem
        old = mem.card(n).get("conn") or ""
        mem.update(n, lambda cc: cc.update(conn=conn, conn_why=why, conn_set=by))
        mem.ensure_conn(conn)
        mem.graph.edge(mem.cg(n), "IN", mem.conn_gid(conn))
        if old != conn:
            self.say(f"   ⛁ c{n} works on {self.conn_line(conn)}" + (f", not {old}" if old else "") + f": {why}",
                     "move", n)

    def refocus(self, n: int, text: str) -> int:
        """Before a request: a strong sign that it is about another cluster moves the context there (pins only
        when the user did not pick the cluster with ===u). The sign's strength (focus_conn)."""
        conn, why, k = self.focus_conn(n, text)
        c = self.mem.card(n)
        home = c.get("conn") if c.get("conn") in self.conns else ""
        if conn and conn != home and (not home or k >= 2 or (k == 1 and c.get("conn_set") != "you")):
            self.set_conn(n, conn, why)
        elif conn == home and (c.get("conn_why") or "") != why:     # the reason of this request (or none)
            self.mem.update(n, lambda cc: cc.__setitem__("conn_why", why), graph=False)
        return k if why else 0

    def route(self, conn: str, q, explicit: bool) -> Tuple[str, str]:
        """(the cluster a command runs on, a note): it must be a kubectl / helm command or a manifest."""
        langs = k8s.lang_of(q)
        if "other" in langs:
            raise WrongLang("this is not a kubectl or helm command, nor a manifest: write "
                            f"{ENGINE_GUIDE['kubernetes']}", "not a kubectl command", conn, k8s.ENGINE, [])
        return conn, ""

    # ----- the user's side
    def ask(self, n: int, text: str, origin: str = "user"):
        with self.lock:
            self.jobs.append(("ask", n, text, origin))
            self.cv.notify_all()

    def submit(self, here: int, text: str, origin: str = "user"):
        """A line typed at context here: it stays there (the magnets move with it), then it is worked."""
        with self.lock:
            self.jobs.append(("line", here, text, origin))
            self.cv.notify_all()

    def pull_now(self, n: int):
        """Look aside at n's magnets now (the user pulled one in while kuka was idle)."""
        with self.lock:
            self.jobs.append(("pull", n))
            self.cv.notify_all()

    def new_context(self, text: str, tail: Optional[int]):
        with self.lock:
            if self.busy:
                self.cancel.set()
            self.jobs = collections.deque(j for j in self.jobs if j[0] != "ask")
            self.jobs.append(("new", text, tail))
            self.cv.notify_all()

    def run_direct(self, n: Optional[int], kind: str, q: str, conn: str = "", extra: Optional[dict] = None):
        with self.dcv:
            self.direct.append((n, kind, q, conn, extra or {}))
            self.dcv.notify_all()

    def stop(self):
        with self.lock:
            self.jobs = collections.deque(j for j in self.jobs if j[0] != "ask")
            if self.busy:
                self.cancel.set()
            p = self.pending
            if p and not p["event"].is_set():
                p["answer"] = None
                p["event"].set()

    def shutdown(self, wait: float = 10.0):
        self.awaiting = False
        self.ops.stop()
        self.stop_exports("kuka stopped")
        self.stop()
        with self.lock:
            self.quit = True
            self.cv.notify_all()
        with self.dcv:
            self.dcv.notify_all()
        self.worker.join(wait)
        for x in list(self.exports.values()):
            x["thread"].join(3)
        for a in list(self.adapters.values()):
            try:
                a.close()
            except Exception:
                pass

    def answer(self, text: Optional[str]) -> bool:
        p = self.pending
        if p and not p["event"].is_set():
            p["answer"] = text
            p["event"].set()
            return True
        return False

    def wait_user(self, kind: str, text: str, c: Optional[int] = None, cancel: bool = True) -> Optional[str]:
        with self.plock:
            ev = threading.Event()
            self.pending = {"kind": kind, "text": text, "event": ev, "answer": None, "c": c}
            self.out("", "bell", c)
            try:
                while not ev.wait(0.2):
                    if (cancel and self.cancel.is_set()) or self.quit:
                        raise Cancelled()
                return self.pending["answer"] if self.pending else None
            finally:
                self.pending = None

    def approval(self) -> str:
        return getattr(self.tl, "approval", "") or ""

    def allowed(self, conn: str, level: str, why: str, q: str, c: Optional[int], what: str = "run",
                cancel: bool = True, fp: Optional[str] = None) -> bool:
        """May it run? read: yes · write: ===y, a trusted statement, one approved this session, else the user (y/n/a)
        · danger: --yes-danger, else the user (y/n). How it was decided goes to the audit (self.approval())."""
        self.tl.approval = ""
        if level == "read":
            self.tl.approval = "read"
            return True
        if fp is None:
            fp = self.adapter(conn).fingerprint(q)
        trusted = set((self.mem.state.get("trusted") or {}).get(conn) or [])
        if level == "write":
            for ok, how in ((self.auto_yes, "auto (===y)"), (fp in trusted, "trusted (always)"),
                            ((conn, fp) in self.session_ok, "approved earlier this session")):
                if ok:
                    self.tl.approval = how
                    return True
        if level == "danger" and getattr(self.args, "yes_danger", False):
            self.tl.approval = "--yes-danger"
            return True
        tag = "⛔ DESTRUCTIVE" if level == "danger" else "⚠ write"
        self.say(f"{tag} on {conn} ({why}): {clip(line1(q, 400), 400)}", "ask", c)
        self.say("   [y]es / [n]o" + (" / [a]lways (this command shape on this cluster)" if level == "write" else ""),
                 "ask", c)
        ans = (self.wait_user("approve", f"{what} on {conn}: {clip(line1(q), 200)}", c, cancel) or "").strip().lower()
        if ans in ("a", "always") and level == "write":
            self.mem.state.setdefault("trusted", {}).setdefault(conn, []).append(fp)
            self.mem.save_state()
            self.tl.approval = "user: always"
            return True
        if ans in ("y", "yes", "ok", "sure"):
            self.session_ok.add((conn, fp))
            self.tl.approval = "user: yes"
            return True
        self.tl.approval = "user: no"
        return False

    def audit_db(self, n: Optional[int], by: str, op: str, conn: str, q, level: str, ok: bool, ms=None,
                 error: str = "", rows=None):
        appr = self.approval() or ("typed by the user" if by == "you" else "read" if level == "read" else "")
        self.mem.audit(who=by, c=n, op=op, target=conn, conn=conn, text=q if isinstance(q, str) else json.dumps(q),
                       level=level, approval=appr, ok=ok, ms=ms, error=error, rows=rows)

    # ----- the workers
    def work(self):
        while True:
            with self.lock:
                while not self.jobs and not self.quit:
                    self.cv.wait(0.5)
                if self.quit and not self.jobs:
                    return
                job = self.jobs.popleft()
                self.busy = True
                self.cancel.clear()
            try:
                if job[0] == "new":
                    tail = job[2]
                    c = self.open_context(job[1], tail)
                    if c:
                        self.run_request(c, job[1], "user")
                elif job[0] == "ask":
                    self.run_request(job[1], job[2], job[3])
                elif job[0] == "line":
                    n = self.attend(job[1], job[2])
                    if n:
                        self.run_request(n, job[2], job[3])
                elif job[0] == "pull" and self.mem.exists(job[1]):
                    c = self.mem.card(job[1])
                    last = (c.get("requests") or [{}])[-1]
                    self.cyc = {"n": job[1], "k": self.req_k(job[1]), "turn": 0, "turns": 0, "act": "🧲",
                                "title": c.get("title")}
                    try:
                        self.pull_magnets(job[1], str(last.get("text") or c.get("goal") or ""))
                    except Cancelled:
                        self.say("   (look aside stopped)", "dim", job[1])
            except Exception as e:
                self.say(f"✘ internal error: {type(e).__name__}: {e}", "err")
                if self.args.debug:
                    self.say(traceback.format_exc(), "dim")
            finally:
                with self.lock:
                    self.busy = False
                    self.cyc = {}
                    if self.quit:
                        self.jobs.clear()
                    self.cv.notify_all()

    def dwork(self):
        while not self.quit:
            with self.dcv:
                while not self.direct and not self.quit:
                    self.dcv.wait(0.5)
                if self.quit:
                    return
                n, kind, q, conn, extra = self.direct.popleft()
            self.dbusy = True
            try:
                self.do_direct(n, kind, q, conn, extra)
            except Cancelled:
                self.say("   (not run)", "dim", n)
            except Exception as e:
                self.say(f"✘ {type(e).__name__}: {line1(e, 300)}", "err", n)
            finally:
                self.dbusy = False

    # ----- contexts
    def guess_conn(self, text: str) -> str:
        """The cluster a text is about: named (or its context), or the one whose resources it names most."""
        named = [c for c in self.conns if re.search(r"(?<![\w-])" + re.escape(c) + r"(?![\w-])", text) or
                 re.search(r"(?<![\w-])" + re.escape(str((self.conns[c] or {}).get("context") or c)) + r"(?![\w-])",
                           text)]
        if named:
            return max(named, key=len)
        hits = collections.Counter()
        for c in self.conns:
            hits[c] = len(self.mentioned(c, text, 5))
        best = hits.most_common(2)
        if best and best[0][1] > 0 and (len(best) == 1 or best[0][1] > best[1][1]):
            return best[0][0]
        return ""

    def open_context(self, text: str, tail: Optional[int]) -> Optional[int]:
        mem = self.mem
        prev = tail if tail and mem.exists(tail) else None
        pc = mem.card(prev) if prev else {}
        conn = self.guess_conn(text)
        if not conn and pc.get("conn"):
            conn = pc["conn"]
        elif not conn and len(self.conns) == 1:
            conn = next(iter(self.conns))
        c = mem.new_context(text, prev, conn)
        n = c["n"]
        hits = mem.recall(text + " " + (pc.get("title") or ""), n, k=self.args.links)
        links = []
        for h in hits:
            if prev and h["gid"] == mem.cg(prev):
                continue
            if h["kind"] in ("context", "fact", "tool"):
                mem.graph.bump(mem.cg(n), "RELATED", h["gid"], 1.0, "recall", last=utc_now())
                links.append({"gid": h["gid"], "line": h["line"], "why": h["why"], "kind": h["kind"]})
        mem.update(n, lambda cc: cc.__setitem__("links", links[:10]), graph=False)
        self.say("", "plain", n)
        self.say(f" ◆ context c{n}: {clip(c['title'], 80)} · {when(c.get('created'))} ", "obj", n)
        self.say(f"» {clip(text, 2000)}", "user", n)
        if prev:
            self.say(f"   tail → c{prev} \"{clip(pc.get('title'), 60)}\"", "move", n)
        if conn:
            self.say(f"   cluster {self.conn_line(conn)}", "move", n)
        for ln in links[:5]:
            self.say(f"   ⤳ {clip(ln['line'], 150)}  ({ln['why']})", "dim", n)
        return n

    def goto(self, n: int) -> bool:
        mem = self.mem
        if not mem.exists(n):
            self.say(f"no context c{n}", "err")
            return False
        cur = mem.current
        if cur == n:
            return True
        if self.busy:
            self.stop()
            t0 = time.time()
            while self.busy and time.time() - t0 < 120:
                time.sleep(0.1)
        if cur and mem.exists(cur):
            mem.graph.bump(mem.cg(n), "RELATED", mem.cg(cur), 0.3, "revisit", last=utc_now())
        mem.set_current(n)
        c = mem.card(n)
        self.say(f"→ back at c{n} \"{clip(c.get('title'), 70)}\" · {len(c.get('requests') or [])} requests · "
                 f"{len(c.get('results') or [])} results · {when(utc_now())}", "move", n)
        if c.get("next"):
            self.say(f"   ➜ next: {clip(c['next'], 300)}", "move", n)
        return True


    # ----- magnets: kuka never leaves the current context by itself. Each step of the context's development (a line
    # the user types, a turn of the loop, a request's end) is scored against the other contexts in Memgraph (ROUTE_Q);
    # their pull grows with what matches and fades with each step that does not. A neighbour whose pull gets strong
    # enough becomes a MAGNET pinned to the context (a MAGNET edge): the loop holds, the LLM looks aside in it and
    # brings back what helps (the card keeps it, the prompt's [MAGNETS] shows it), and the loop resumes with it. A
    # magnet whose pull fades as the context moves on is let go; one the LLM finds useless cools off.
    FOLLOW = re.compile(r"^\s*(and|also|then|why|how come|what about|how about|same|again|more|another|it|that|this|"
                        r"those|these|them|they|its|do it|go on|continue|retry|try again|instead|yes|no|ok|okay|"
                        r"sure|thanks|y|n)\b", re.I)
    ANAPHORA = re.compile(r"\b(it|that|this|those|these|them|the same|the result|the query|above|previous|the last one|"
                          r"there|again)\b", re.I)
    MAG_FLOOR = 0.9     # a score under this pulls nothing (being near, or recent, alone stays under it)
    MAG_NEAR = 0.6      # a neighbour's pull kept per step (a line, a request's end)
    MAG_HOLD = 0.8      # a magnet's pull kept per step
    MAG_CAP = 2.0       # a pull never grows over this × --magnet-at (a magnet that stops mattering fades in a few requests)
    MAG_DROP = 1.0      # a magnet under this is let go
    MAG_TURN = 0.3      # a turn's weight (it adds pull; it does not fade anything)

    def follow_up(self, text: str, words: List[str]) -> bool:
        """Does the line lean on what was just said (a pronoun, 'and', 'why', 'again')?"""
        if len(words) <= 1:
            return True
        if self.FOLLOW.match(text) and len(words) <= 6:
            return True
        return bool(self.ANAPHORA.search(text)) and len(words) <= 4

    def mag_promote(self) -> float:
        return float(getattr(self.args, "magnet_at", 2.4) or 2.4)

    def mag_keep(self) -> int:
        return max(1, int(getattr(self.args, "magnets", 3) or 3))

    def req_k(self, n: int) -> int:
        c = self.mem.card(n)
        return int(c.get("archived") or 0) + len(c.get("requests") or [])

    def work_sig(self, m: int) -> str:
        """What context m has done (requests, facts, results, files, benches): a magnet is read again when it moves."""
        c = self.mem.card(m)
        return ":".join(str(x) for x in (int(c.get("archived") or 0) + len(c.get("requests") or []),
                                         len(c.get("facts") or []), len(c.get("results") or []),
                                         len(c.get("exports") or []), len(c.get("measures") or [])))

    def score_side(self, here: int, text: str, extra_objs=()) -> dict:
        """The contexts scored against a text: Memgraph's ROUTE_Q (the words against each context's title, goal,
        summary, digest and topics, weighted by idf; the objects named — or touched in this step — that it pinned,
        touched, backed up, exported or handles; facts it found with those words; its nearness to here by TAIL /
        MAGNET), then the cluster it names, its age, a c<N> named."""
        mem = self.mem
        words = list(dict.fromkeys(dg.terms(text)))[:24]
        objs: List[str] = [mem.obj_gid(sid) for sid in dict.fromkeys(extra_objs)]
        named_conns = [c for c in self.conns if re.search(r"\b" + re.escape(c) + r"\b", text)]
        for conn in self.conns:
            for sid in self.mentioned(conn, text, 4):
                objs.append(mem.obj_gid(sid))
        for i in re.findall(r"\bi(\d+)\b", text):
            objs.append(mem.ig(int(i)))
        for bk in re.findall(r"\bb(\d+)\b", text):
            objs.append(f"{mem.space}:b{bk}")
        objs = list(dict.fromkeys(objs))
        refs = [int(x) for x in re.findall(r"\bc(\d+)\b", text) if mem.exists(int(x))]
        rows, src = mem.graph.route(f"{mem.space}:", words, mem.cg(here), objs, 12)
        now = time.time()
        scored = []
        for r in rows:
            n = r.get("n") or mem.n_of(r.get("gid"))
            try:
                n = int(n)
            except (TypeError, ValueError):
                continue
            if not mem.exists(n):
                continue
            textn = (r["text"] / r["textmax"]) if r.get("textmax") else 0.0
            sh = len(r.get("shared") or [])
            sc = 3.0 * textn + 1.2 * min(sh, 3) + 0.4 * min(int(r.get("facts") or 0), 3)
            if r.get("conn") and r.get("conn") in named_conns:
                sc += 0.6
            if n != here:
                sc += {1: 0.4, 2: 0.2}.get(r.get("hops") or 0, 0.0)
                age = now - iso_ts(r.get("updated")) if r.get("updated") else 1e9
                sc += 0.3 if age < 3600 else 0.15 if age < 86400 else 0.0
            if n in refs:
                sc += 4.0
            why = []
            if r.get("words"):
                why.append("words " + " ".join(r["words"][:5]))
            if sh:
                why.append("shares " + ", ".join(str(g).split(":", 2)[-1].replace("obj:", "") for g in
                                                 (r.get("shared") or [])[:3]))
            if r.get("facts"):
                why.append(f"{r['facts']} facts")
            if n in refs:
                why.append(f"c{n} named")
            scored.append({"n": n, "s": round(sc, 3), "title": r.get("title"), "why": "; ".join(why),
                           "text": round(textn, 3), "shared": sh, "facts": r.get("facts"), "hops": r.get("hops")})
        mine = next((x for x in scored if x["n"] == here), None)
        others = sorted((x for x in scored if x["n"] != here), key=lambda x: -x["s"])
        return {"src": src, "words": words, "mine": mine, "others": others, "refs": refs,
                "follow": self.follow_up(text, words)}

    def magnet_event(self, here: int, text: str, kind: str, w: float = 1.0, objs=(), fade: bool = True) -> dict:
        """One step of context here's development: the neighbours' pull grows with what matches (w × the score over
        MAG_FLOOR), everything fades (fade: a line, a request's end; a turn only adds). Strong enough → a magnet; a
        magnet that faded under MAG_DROP → let go; more than --magnets → the weakest goes."""
        mem = self.mem
        if not (self.magnets_on and here and mem.exists(here)):
            return {}
        t0 = time.time()
        d = self.score_side(here, text, objs)
        gains = {x["n"]: (max(0.0, x["s"] - self.MAG_FLOOR), x) for x in d["others"] if x["n"] != here}
        now = utc_now()
        k = self.req_k(here)
        top, keep = self.mag_promote(), self.mag_keep()
        res: Dict = {"up": [], "down": [], "mags": {}}

        def upd(c):
            mags = {int(m): dict(e) for m, e in (c.get("magnets") or {}).items() if mem.exists(int(m))}
            if fade:
                for e in mags.values():
                    e["s"] = round(float(e.get("s") or 0) * ((self.MAG_HOLD if e.get("state") == "magnet"
                                                               else self.MAG_NEAR) ** w), 3)
            for m, (g, x) in gains.items():
                if g <= 0:
                    continue
                e = mags.setdefault(m, {"n": m, "s": 0.0, "state": "near", "first": now, "hits": 0})
                e["s"] = round(min(float(e.get("s") or 0) + w * g, self.MAG_CAP * top), 3)
                e["hits"] = int(e.get("hits") or 0) + 1
                e["last"] = now
                e["why"] = clip(x.get("why"), 200) or e.get("why") or ""
                e["peak"] = round(max(float(e.get("peak") or 0), e["s"]), 3)
            for m, e in mags.items():
                cool = e.get("cool") or {}
                cold = cool and int(cool.get("k") or 0) > k and cool.get("sig") == self.work_sig(m)
                if e.get("state") != "magnet" and e["s"] >= top and not cold:
                    e.update(state="magnet", since=now)
                    e.pop("cool", None)
                    res["up"].append(m)
                elif e.get("state") == "magnet" and e["s"] < self.MAG_DROP:
                    e.update(state="near", let_go=now)
                    res["down"].append((m, "its pull faded"))
            live = sorted((m for m, e in mags.items() if e.get("state") == "magnet"), key=lambda m: -mags[m]["s"])
            for m in live[keep:]:
                mags[m].update(state="near", let_go=now)
                if m in res["up"]:
                    res["up"].remove(m)
                else:
                    res["down"].append((m, f"{keep} stronger ones"))
            for m in [m for m, e in mags.items() if e.get("state") != "magnet" and e["s"] < 0.15]:
                del mags[m]
            for m in sorted((m for m, e in mags.items() if e.get("state") != "magnet"),
                            key=lambda m: -mags[m]["s"])[12:]:
                del mags[m]
            c["magnets"] = mags
            res["mags"] = mags
        mem.update(here, upd, graph=False)
        mags = res["mags"]
        for m in res["up"]:
            e = mags[m]
            mem.graph.edge(mem.cg(here), "MAGNET", mem.cg(m), strength=e["s"], since=now, state="magnet",
                           why=clip(e.get("why"), 300))
            mem.trace(here, {"k": "magnet", "n": m, "how": "up", "s": e["s"], "why": e.get("why"), "by": kind})
            self.say(f"   🧲 c{m} \"{clip(mem.card(m).get('title'), 60)}\" pulls hard enough ({e['s']:.1f}"
                     + (f": {clip(e.get('why'), 100)}" if e.get("why") else "") + f"): a magnet of c{here}", "move",
                     here)
        for m, why in res["down"]:
            e = mags.get(m) or {}
            mem.graph.unedge(mem.cg(here), "MAGNET", mem.cg(m))
            mem.graph.bump(mem.cg(here), "RELATED", mem.cg(m), 0.5, "magnet", last=now)
            mem.trace(here, {"k": "magnet", "n": m, "how": "down", "s": e.get("s"), "why": why, "by": kind})
            self.say(f"   ◌ c{m} \"{clip(mem.card(m).get('title'), 60)}\" let go ({why}: {float(e.get('s') or 0):.1f})",
                     "dim", here)
        dg.append_jsonl(os.path.join(mem.home, "magnets.jsonl"),
                        {"ts": now, "here": here, "kind": kind, "w": w, "text": clip(text, 300), "src": d.get("src"),
                         "ms": round((time.time() - t0) * 1000, 1), "scores": d["others"][:5],
                         "up": res["up"], "down": [m for m, _ in res["down"]],
                         "pull": {m: e["s"] for m, e in mags.items()}})
        d.update(up=res["up"], down=[m for m, _ in res["down"]], mags=mags)
        return d

    def mag_safe(self, *a, **kw) -> dict:
        """magnet_event, never in the way of the work."""
        try:
            return self.magnet_event(*a, **kw)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            self.say(f"   (magnets: {type(e).__name__}: {line1(e, 160)})", "dim", a[0] if a else None)
            if self.args.debug:
                self.say(traceback.format_exc(), "dim")
            return {}

    def attend(self, here: Optional[int], text: str) -> Optional[int]:
        """A typed line stays in the context it was typed at (kuka never leaves it by itself): it moves the neighbours'
        pull; a line about nothing here or nearby gets a hint (==== opens a context for a new subject)."""
        mem = self.mem
        if not here or not mem.exists(here):
            return self.open_context(text, None)
        self.say(f"» {text}", "user", here)
        d = self.mag_safe(here, text, "line", 1.0)
        if d:
            mine, others = d.get("mine"), d.get("others") or []
            here_raw = mine["s"] if mine else 0.0
            best = others[0]["s"] if others else 0.0
            if (len(d.get("words") or []) >= 3 and not d.get("follow") and here_raw < 0.6 and best < 1.2
                    and self.req_k(here) >= 1):
                self.say(f"   ↪ nothing in c{here} or near it is about this: kuka stays in c{here} "
                         "(==== <text> opens a context for a new subject)", "dim", here)
        return here

    def set_magnet(self, here: int, m: int, on: bool) -> str:
        """The user pulls a context in (it becomes a magnet now; it fades like any other) or lets one go (it cools
        off: no pull until it moves or three requests pass)."""
        mem = self.mem
        if not (mem.exists(here) and mem.exists(m)) or m == here:
            return f"no context c{m} to pull into c{here}"
        now = utc_now()
        k = self.req_k(here)
        sig = self.work_sig(m)
        was = {}

        def upd(c):
            mags = {int(x): dict(e) for x, e in (c.get("magnets") or {}).items()}
            e = mags.setdefault(m, {"n": m, "s": 0.0, "state": "near", "first": now, "hits": 0})
            was.update(e)
            if on:
                e.update(s=round(max(float(e.get("s") or 0), self.mag_promote() * 1.5), 3), state="magnet", since=now,
                         why="pulled in by the user")
                e.pop("cool", None)
                e.pop("pulled", None)
            else:
                e.update(s=round(min(float(e.get("s") or 0), 0.5), 3), state="near", let_go=now,
                         cool={"k": k + 3, "sig": sig})
            c["magnets"] = mags
        mem.update(here, upd, graph=False)
        title = clip(mem.card(m).get("title"), 60)
        if on:
            mem.graph.edge(mem.cg(here), "MAGNET", mem.cg(m), strength=self.mag_promote() * 1.5, since=now,
                           state="magnet", why="pulled in by the user")
            mem.trace(here, {"k": "magnet", "n": m, "how": "up", "by": "user"})
            return f"🧲 c{m} \"{title}\" is a magnet of c{here}: kuka looks aside in it at the next turn or request"
        if was.get("state") == "magnet":
            mem.graph.unedge(mem.cg(here), "MAGNET", mem.cg(m))
        mem.trace(here, {"k": "magnet", "n": m, "how": "down", "by": "user"})
        return f"◌ c{m} \"{title}\" let go: it cools off (no pull until it moves, or three requests pass)"

    def side_text(self, m: int, limit: int = 4500) -> str:
        """What context m holds, for a look aside: goal, digest, the last requests and answers, facts, an incident's
        cause / fix / lesson, benches, tools, results and files."""
        mem = self.mem
        s = mem.card(m)
        out = [f"[SIDE c{m}] \"{s.get('title')}\" · {s.get('status')} · cluster {s.get('conn') or '?'} · "
               f"updated {when(s.get('updated'))}", f"goal: {clip(s.get('goal'), 500)}"]
        if s.get("digest"):
            out.append(f"digest of older requests: {clip(s['digest'], 800)}")
        for r in (s.get("requests") or [])[-4:]:
            out.append(f" » {clip(r.get('text'), 240)} → {clip(r.get('answer') or '(no answer)', 500)}")
        if s.get("next"):
            out.append(f"next: {clip(s['next'], 240)}")
        fs = [mem.graph.get(g) for g in (s.get("facts") or [])[-8:]]
        fs = [f for f in fs if f and not f.get("resolved")]
        if fs:
            out.append("facts:\n" + "\n".join(f" - ({f.get('kind')}) {clip(f.get('text'), 240)}" for f in fs))
        inc = mem.incident(s["incident"]) if s.get("incident") else None
        if inc:
            out.append(f"incident i{inc['id']} {inc.get('status')}: {clip(inc.get('title'), 120)}"
                       + "".join(f"; {k} {clip(inc.get(k), 200)}" for k in ("cause", "fix", "lesson") if inc.get(k)))
        ms = (s.get("measures") or [])[-4:]
        if ms:
            out.append("benches: " + "; ".join(f"{x.get('label') or 'bench'} p50 {rd.fmt_ms(x.get('p50'))} "
                                              f"({clip(line1(x.get('fp')), 80)})" for x in ms))
        tools = [t.get("name") for t in s.get("tools") or [] if t.get("made")]
        if tools:
            out.append("tools made: " + ", ".join(tools))
        res = mem.results(m)[-6:]
        if res:
            out.append("results:\n" + "\n".join(f" - r{r.get('id')} {r.get('what')} on {r.get('conn')}"
                                                 + (f": {clip(line1(r.get('query')), 160)}" if r.get("query") else "")
                                                 for r in res))
        for x in (s.get("exports") or [])[-3:]:
            out.append(f"file r{x.get('r')}: {x.get('rows')} rows → {rd.home_path(x.get('path'))}")
        return clip("\n".join(out), limit)

    def look_aside(self, n: int, m: int, request: str, messages: Optional[List[dict]] = None) -> dict:
        """The LLM reads magnet m for context n's request: {"relevant", "notes" (≤ 5), "why", "by": llm | rules}."""
        mem = self.mem
        c = mem.card(n)
        side = self.side_text(m)
        recent = ""
        if messages and len(messages) > 2:
            recent = "\n".join(f"{x['role']}: {clip(x['content'], 300)}" for x in messages[2:][-6:])
        if self.llm.ready():
            user = (f"[CURRENT c{n}] \"{c.get('title')}\" · cluster {c.get('conn') or '?'}\n"
                    f"goal: {clip(c.get('goal'), 400)}\n"
                    + (f"digest: {clip(c.get('digest'), 400)}\n" if c.get("digest") else "")
                    + f"now: {clip(request, 600)}\n"
                    + (f"[SO FAR in this request]\n{clip(recent, 1500)}\n" if recent else "")
                    + f"\n{side}\n\n"
                    "What in SIDE helps CURRENT now? Facts, numbers, names, queries, decisions, warnings, files: only "
                    "what bears on CURRENT's goal and request, nothing about SIDE's other work. Reply ONLY JSON "
                    '{"relevant":true|false,"notes":["one short note each, with its numbers"],"why":"few words"} '
                    "with at most 5 notes.")
            try:
                raw = self.llm.chat([{"role": "system", "content": "You look aside at another thread of work and bring "
                                                                   "back only what helps the current one."},
                                     {"role": "user", "content": user}],
                                    stop=self.cancel.is_set, think=False, max_tokens=500)
                j = parse_json(raw)
                if isinstance(j, dict) and ("notes" in j or "relevant" in j):
                    notes = [clip(str(x).strip(), 300) for x in (j.get("notes") or []) if str(x).strip()][:5]
                    rel = j.get("relevant")
                    rel = bool(notes) if rel is None else (rel is True or str(rel).strip().lower() in ("true", "yes"))
                    return {"relevant": bool(rel and notes), "notes": notes, "why": clip(str(j.get("why") or ""), 120),
                            "by": "llm"}
            except Cancelled:
                raise
            except Exception:  # noqa: BLE001
                pass
        # no LLM (or no JSON): the rules take its facts that share words with the request, its last answer, its next
        s = mem.card(m)
        words = set(dg.terms(request + " " + str(c.get("goal") or "")))
        notes = []
        for g in (s.get("facts") or [])[::-1]:
            f = mem.graph.get(g)
            if f and not f.get("resolved") and words & set(dg.terms(f.get("text"))):
                notes.append(f"({f.get('kind')}) {clip(f.get('text'), 240)}")
        last = next((r for r in reversed(s.get("requests") or []) if r.get("answer")), None)
        if last and words & set(dg.terms(str(last.get("text")) + " " + str(last.get("answer")))):
            notes.append(f"c{m} found: {clip(line1(last.get('answer')), 240)}")
        return {"relevant": bool(notes), "notes": notes[:4], "why": "by rules (no LLM reply)", "by": "rules"}

    def pull_magnets(self, n: int, request: str, messages: Optional[List[dict]] = None) -> int:
        """Hold the loop and look aside: each magnet of n not read yet (or that moved since, or read three requests
        ago) is read by the LLM for this request; what helps goes into the card ([MAGNETS] in the prompt) and, in the
        middle of a request, into the loop's messages. A magnet with nothing useful cools off and is let go."""
        mem = self.mem
        if not (self.magnets_on and mem.exists(n)):
            return 0
        mags = {int(m): e for m, e in (mem.card(n).get("magnets") or {}).items()}
        k = self.req_k(n)
        todo = [m for m, e in mags.items() if e.get("state") == "magnet" and mem.exists(m) and
                (not e.get("pulled") or e.get("sig") != self.work_sig(m) or   # new, or it moved since
                 (int(e.get("pulled_k") or 0) + 3 <= k and float(e.get("s") or 0) >= self.mag_promote()))]
        # (read three requests ago and still pulling hard: read again for what the context does now)
        if not todo:
            return 0
        todo.sort(key=lambda m: -float(mags[m].get("s") or 0))
        held = self.cyc.get("act", "")
        mid = messages is not None
        names = ", ".join(f"🧲 c{m}" for m in todo)
        self.say(f"   ⏸ c{n} holds its loop: looking aside at {names}" if mid else
                 f"   🧲 c{n} looks aside first: {names}", "move", n)
        pulled = 0
        try:
            for m in todo:
                if self.cancel.is_set():
                    raise Cancelled()
                self.cyc["act"] = f"🧲 c{m}"
                title = clip(mem.card(m).get("title"), 60)
                sig = self.work_sig(m)
                got = self.look_aside(n, m, request, messages)
                now = utc_now()
                if got["relevant"]:
                    def upd(cc, m=m, got=got, now=now, sig=sig):
                        x = (cc.get("magnets") or {}).get(m)
                        if x is not None:
                            x.update(pulled=now, pulled_k=k, sig=sig, extract=got["notes"], by=got["by"],
                                     pwhy=got["why"])
                    mem.update(n, upd, graph=False)
                    mem.graph.edge(mem.cg(n), "MAGNET", mem.cg(m), pulled=now,
                                   extract=clip(" | ".join(got["notes"]), 600))
                    mem.trace(n, {"k": "pull", "n": m, "notes": got["notes"], "by": got["by"], "why": got["why"]})
                    self.say(f"   🧲 c{m} \"{title}\" → c{n}" + (f" ({got['why']})" if got["why"] else ""), "move", n)
                    for x in got["notes"]:
                        self.say(f"      · {clip(x, 300)}", "say", n)
                    if mid:
                        add_user(messages, f"[MAGNET c{m} \"{title}\"] kuka looked aside at this related context; what "
                                           "it brings for this request:\n" + "\n".join(f" - {x}" for x in got["notes"]))
                    pulled += 1
                else:
                    def upd(cc, m=m, now=now, sig=sig):
                        x = (cc.get("magnets") or {}).get(m)
                        if x is not None:
                            x.update(state="near", s=round(min(float(x.get("s") or 0), self.mag_promote()) * 0.4, 3),
                                     let_go=now, pulled=now,
                                     pulled_k=k, sig=sig, extract=[], cool={"k": k + 3, "sig": sig})
                    mem.update(n, upd, graph=False)
                    mem.graph.unedge(mem.cg(n), "MAGNET", mem.cg(m))
                    mem.graph.bump(mem.cg(n), "RELATED", mem.cg(m), 0.2, "magnet-checked", last=now)
                    mem.trace(n, {"k": "pull", "n": m, "notes": [], "by": got["by"], "why": got["why"]})
                    self.say(f"   ◌ c{m} \"{title}\": nothing in it helps c{n}"
                             + (f" ({got['why']})" if got["why"] else "") + " — let go", "dim", n)
        finally:
            self.cyc["act"] = held
        if mid:
            self.say(f"   ▶ c{n} resumes" + (" with what it brought" if pulled else ""), "move", n)
        return pulled

    # ----- one request
    def conn_for(self, n: int, act: Optional[dict] = None) -> str:
        want = str((act or {}).get("conn") or "").strip()
        if want and want in self.conns:
            return want
        c = self.mem.card(n)
        if c.get("conn") in self.conns:
            return c["conn"]
        if len(self.conns) == 1:
            return next(iter(self.conns))
        if want:
            raise k8s.KubeError(f"no cluster {want!r}; clusters: {', '.join(self.conns)}")
        raise k8s.KubeError(f"which cluster? give \"conn\": one of {', '.join(self.conns) or '(none: ===a)'}")

    def run_request(self, n: int, text: str, origin: str):
        mem, args = self.mem, self.args
        if not self.llm.ready():
            mem.update(n, lambda c: c.__setitem__("status", "paused"))
            self.say(f"⚡ no LLM answers at {self.llm.host}:{self.llm.port}: c{n} waits (===c when it is up). "
                     "!<query> and === commands work without it.", "warn", n)
            return
        c = mem.card(n)
        k = int(c.get("archived") or 0) + len(c.get("requests") or []) + 1

        def upd(cc):
            cc.setdefault("requests", []).append({"k": k, "ts": utc_now(), "text": text, "origin": origin,
                                                  "answer": "", "results": []})
            cc["status"] = "working"
        mem.update(n, upd)
        if origin == "user" and k > 1:
            mem.steer(n, text, "request")
        turns = args.turns
        self.cyc = {"n": n, "k": k, "turn": 0, "turns": turns, "act": "", "title": c.get("title")}
        self.turn_objs, self.req_objs = [], []
        st = {"results": [], "last": "", "step": "", "touched": [], "conn_now": ""}
        try:
            self.pull_magnets(n, text)     # magnets the line made (or that moved since): read before the prompt
        except Cancelled:
            return self.finish(n, k, "cancel", {}, st)
        try:
            st["focus_k"] = self.refocus(n, text)     # a request about another cluster moves the context there
        except Exception as e:  # noqa: BLE001 — the request goes on with the cluster it has
            self.say(f"   (focus: {type(e).__name__}: {line1(e, 200)})", "dim", n)
        c = mem.card(n)
        conn = c.get("conn") or ""
        if conn:
            try:
                self.ensure_fresh(conn)      # the request starts from a recent resource tree
            except Exception as e:  # noqa: BLE001
                self.say(f"   ({conn}: {line1(e, 200)})", "dim", n)
        topics = "|".join(k8s.Cluster.TOPICS)
        system = SYSTEM.replace("@TURNS", str(turns)).replace("@TOPICS", topics)
        budget = self.llm.prompt_chars(args.max_prompt)
        ctx = self.context(n, text, max(2500, budget - len(system) - 3500))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": ctx}]
        mem.trace(n, {"k": "request", "rk": k, "text": text, "origin": origin})
        self.say("", "plain", n)
        self.say(f" c{n} · request {k} · {turns} turns · prompt {len(system) + len(ctx)} chars (fits {budget}) · "
                 f"{when(utc_now())} ", "title", n)
        if args.debug:
            self.say(ctx, "dim", n)
        seen: Dict[str, int] = {}
        end, out = "turns", {}
        try:
            for turn in range(1, turns + 1):
                if self.cancel.is_set():
                    raise Cancelled()
                self.cyc.update(turn=turn)
                left = turns - turn
                while self.steer:
                    s = self.steer.popleft()
                    mem.steer(n, s, "steer")
                    mem.trace(n, {"k": "steer", "rk": k, "turn": turn, "text": s})
                    add_user(messages, f"[USER] {s}")
                    self.mag_safe(n, s, "steer", 1.0)
                if turn > 1 and (st["step"] or self.turn_objs):   # the last turn's step adds pull (it fades nothing)
                    self.mag_safe(n, st["step"], "turn", self.MAG_TURN, list(self.turn_objs), fade=False)
                self.turn_objs, st["step"] = [], ""
                self.pull_magnets(n, text, messages)   # a new magnet: the loop holds, looks aside, resumes
                hdr = f"[turn {turn}/{turns} · {left} left]"
                if left == 0:
                    hdr += " LAST TURN: reply with answer now (text, next)."
                elif left == 1:
                    hdr += " Next turn is the last: finish what you check."
                add_user(messages, hdr)
                self.trim(messages, budget)
                self.say(f"── turn {turn}/{turns} ──", "turn", n)
                raw = self.think(messages)
                if self.cancel.is_set():
                    raise Cancelled()
                act = parse_action(raw)
                messages.append({"role": "assistant", "content": (raw or "").strip()[-4000:] or "{}"})
                mem.trace(n, {"k": "turn", "rk": k, "turn": turn, "raw": clip(raw, 3000)})
                if not act or not act.get("action"):
                    add_user(messages, 'System: reply with ONE JSON object with "action" (see ACTIONS).')
                    self.say("   (unparsable reply; asked again)", "dim", n)
                    continue
                kind = act["action"]
                if kind not in ACTIONS:
                    add_user(messages, f"System: unknown action {kind!r}. Use one of: {', '.join(ACTIONS)}.")
                    self.say(f"   (unknown action {kind}; told the list)", "dim", n)
                    continue
                sig = json.dumps({x: v for x, v in act.items() if x not in ("why", "reason")}, sort_keys=True,
                                 ensure_ascii=False)
                if kind not in NO_REPEAT_CHECK and sig in seen:
                    seen[sig] += 1
                    self.say(f"   ↻ {kind} again: told to use the result it has", "dim", n)
                    add_user(messages, "System: you already did exactly this; its result is above. Use it: another "
                                       "action, or answer.")
                    if seen[sig] >= 3:
                        end, out = "loop", {}
                        break
                    continue
                seen[sig] = 1
                self.cyc["act"] = kind
                self.show_action(n, kind, act)
                if kind == "answer":
                    end, out = "done", act
                    break
                if kind == "ask":
                    q = str(act.get("question") or act.get("text") or "?").strip()
                    mem.update(n, lambda cc: cc.__setitem__("status", "waiting"))
                    self.say(f" ❓ c{n} asks: {q} ", "ask", n)
                    ans = self.wait_user("ask", q, n)
                    mem.update(n, lambda cc: cc.__setitem__("status", "working"))
                    if ans:
                        mem.steer(n, f"Q: {q}\nA: {ans}", "answer")
                        result = f"[USER ANSWER] {ans}"
                    else:
                        result = "[USER ANSWER] (none — take the most reasonable choice and say which in answer)"
                    mem.trace(n, {"k": "ask", "rk": k, "q": q, "a": ans})
                else:
                    st["conn_now"] = ""
                    try:
                        result = self.act(n, kind, act, st)
                    except Cancelled:
                        raise
                    except k8s.KubeError as e:
                        result = f"Error: {e}"
                    except Exception as e:
                        result = f"Error: {type(e).__name__}: {line1(e, 400)}"
                        if args.debug:
                            self.say(traceback.format_exc(), "dim", n)
                    mem.trace(n, {"k": "act", "rk": k, "turn": turn, "a": act, "r": clip(result, 2500)})
                    first = result.split("\n", 1)[0]
                    bad = result.startswith(("Error", "System: denied"))
                    if not bad and st.get("conn_now"):
                        st["touched"].append(st["conn_now"])
                    self.say(f"     → {clip(first, 200)}" + (f"  (+{result.count(chr(10))} lines)" if "\n" in result
                                                             else ""), "err" if bad else "ok", n)
                st["last"] = kind
                st["step"] = " ".join(str(act.get(x) or "") for x in ("why", "q", "object", "topic", "target", "cmd",
                                                                      "text", "about", "name")).strip()
                add_user(messages, f"[RESULT of {kind}]\n{clip(result, args.max_output)}")
        except Cancelled:
            end = "cancel"
        except LLMDown as e:
            end, out = "llm", {"text": str(e)}
        if end in ("turns", "loop"):
            out = self.wrap_up(n, messages) or out
        self.finish(n, k, end, out, st)

    def wrap_up(self, n: int, messages: List[dict]) -> dict:
        if self.cancel.is_set():
            return {}
        msgs = [dict(m) for m in messages]
        add_user(msgs, 'System: no turns left. Reply ONLY with {"action":"answer","text":"..","next":".."}: what you '
                       "found (with numbers), and the next thing to do.")
        self.trim(msgs, self.llm.prompt_chars(self.args.max_prompt))
        self.say("   ✎ wrapping up (no turns left)", "dim", n)
        try:
            raw = self.llm.chat(msgs, stop=self.cancel.is_set, think=False, max_tokens=600)
        except Exception:
            return {}
        act = parse_action(raw) or {}
        return act if act.get("action") == "answer" else {}

    def finish(self, n: int, k: int, end: str, out: dict, st: dict):
        mem = self.mem
        text = str(out.get("text") or out.get("answer") or "").strip()
        nxt = str(out.get("next") or "").strip()
        if nxt.lower() in ("n/a", "-", "null", "") or re.match(r"^(none|nothing|no (further|more|other)\b)", nxt, re.I):
            nxt = ""
        if not text:
            text = {"turns": "ran out of turns before an answer", "loop": "kept repeating one action",
                    "cancel": "stopped by the user", "llm": f"the LLM stopped answering ({clip(out.get('text'), 100)})"
                    }.get(end, "no answer")
            if st["results"]:
                text += f" — results so far: {', '.join('r' + str(r) for r in st['results'][-6:])}"

        def upd(cc):
            req = (cc.get("requests") or [{}])[-1]
            req.update(answer=clip(text, 3000), end=end, results=st["results"], ended=utc_now())
            cc["next"] = nxt
            cc["status"] = "paused" if end in ("cancel", "llm") else "idle"
        mem.update(n, upd)
        mem.trace(n, {"k": "end", "rk": k, "end": end, "answer": text, "next": nxt})
        touched = [x for x in st.get("touched") or [] if x in self.conns]
        cc = mem.card(n)
        if touched and cc.get("conn") not in touched and cc.get("conn_set") != "you" and st.get("focus_k", 0) < 2:
            self.set_conn(n, touched[-1], "the last request worked on it")
        if end == "done":
            self.say(f" ◆ c{n}: ", "done", n)
            for ln in text.split("\n"):
                self.say(f"   {ln}", "say", n)
        else:
            self.say(f"   ◇ c{n} ({end}): {clip(text, 600)}", "warn", n)
        if nxt:
            self.say(f"   ➜ next: {clip(nxt, 300)}", "move", n)
        if end == "cancel":
            self.say(f"⏸ c{n} paused — type to continue it", "warn", n)
        elif end != "llm":   # what the request found moves the magnets (and fades what it did not touch)
            self.mag_safe(n, f"{text} {nxt}", "end", 1.0, list(dict.fromkeys(self.req_objs)))
        keep = max(2, int(getattr(self.args, "keep_requests", 6) or 6))
        if len(mem.card(n).get("requests") or []) > keep + 2:
            self.compact(n, keep)

    def compact(self, n: int, keep: int):
        """The chat grew long: the older requests go to history.jsonl, a digest of them stays in the card (and the
        prompt); history / ===hi search them when needed."""
        mem = self.mem
        old = mem.archive(n, keep)
        if not old:
            return
        prev = mem.card(n).get("digest") or ""
        digest = ""
        items = "\n".join(f"» {clip(r.get('text'), 300)}\n→ {clip(r.get('answer'), 500)}" for r in old)
        if self.llm.ready() and not self.cancel.is_set():
            try:
                raw = self.llm.chat([{"role": "system", "content": "You keep a work log short and exact."},
                                     {"role": "user", "content": (f"[DIGEST SO FAR]\n{prev or '(none)'}\n\n"
                                                                  f"[MORE REQUESTS AND ANSWERS]\n{clip(items, 5000)}\n\n"
                                                                  "Write the new digest: at most 8 short lines of what "
                                                                  "was asked, found (with the numbers), changed, and "
                                                                  "left open. Plain text, no preamble.")}],
                                    think=False, max_tokens=400)
                digest = (raw or "").strip()
            except Exception:  # noqa: BLE001
                digest = ""
        if not digest or len(digest) < 20:
            lines = [ln for ln in prev.split("\n") if ln.strip()] + \
                    [f"- {clip(line1(r.get('text')), 120)} → {clip(line1(r.get('answer') or '(no answer)'), 180)}"
                     for r in old]
            while len("\n".join(lines)) > 1500 and len(lines) > 3:
                lines.pop(0)
            digest = "\n".join(lines)
        mem.update(n, lambda c: c.update(digest=clip(digest, 1600)))
        self.say(f"   ⇣ {len(old)} older requests archived to history.jsonl ({int(mem.card(n).get('archived') or 0)} "
                 "in all); a digest stays in the card — history (===hi) searches them", "dim", n)

    # ----- turn helpers
    def think(self, messages: List[dict]) -> str:
        def delta(kind, text):
            self.cyc["chars"] = self.cyc.get("chars", 0) + len(text)
            self.cyc["streaming"] = kind

        self.cyc["chars"] = 0
        for attempt in range(3):
            try:
                return self.llm.chat(messages, stop=self.cancel.is_set, on_delta=delta)
            except (LLMDown, Cancelled):
                raise
            except Exception as e:
                if self.cancel.is_set():
                    raise Cancelled()
                self.llm.up = False
                self.say(f"   (LLM error: {line1(e, 160)}; trying again)", "warn")
                time.sleep(2 + 3 * attempt)
            finally:
                self.cyc["streaming"] = ""
        raise LLMDown(f"the LLM at :{self.llm.port} keeps failing")

    @staticmethod
    def trim(messages: List[dict], budget: int):
        total = sum(len(m["content"]) for m in messages)
        i = 2
        while total > budget and i < len(messages) - 2:
            m = messages[i]
            if len(m["content"]) > 300:
                total -= len(m["content"]) - 300
                m["content"] = m["content"][:300] + " …(older, cut)"
            i += 1

    @staticmethod
    def label(kind: str, a: dict) -> str:
        bits = []
        for key in ("conn", "object", "topic", "name", "label", "n"):
            if a.get(key) not in (None, ""):
                bits.append(f"{key}={clip(a[key], 50)}")
        if a.get("analyze"):
            bits.append("analyze")
        if a.get("q"):
            bits.append(clip(line1(a["q"]), 140))
        return f"{kind} {' '.join(bits)}".strip()

    def show_action(self, n: int, kind: str, a: dict):
        self.say(f"   ⚙ {self.label(kind, a)}", "act", n)
        why = a.get("why") or a.get("reason")
        if why:
            self.say(f"     {clip(why, 200)}", "reason", n)

    # ----- results
    def fit(self, res: dict) -> dict:
        """A result kept within --keep-bytes: its first rows (the whole goes to a file); one huge row is cut."""
        limit = int(getattr(self.args, "keep_bytes", 0) or 0)
        rows = res.get("rows") or []
        if limit <= 0 or res.get("kind") not in ("rows", "docs") or not rows:
            return res
        total, k = 0, 0
        for r in rows:
            b = len(json.dumps(r, ensure_ascii=False, default=str))
            if total + b > limit and k:
                break
            total += b
            k += 1
        if k == len(rows) and total <= limit:
            return res
        kept = rows[:k]
        if total > limit:  # one row bigger than all we keep: its long values cut
            cap = max(200, limit // max(1, len(kept[0]) if isinstance(kept[0], (list, dict)) else 1))

            def cut(v):
                return v[:cap] + f"…(cut {len(v) - cap} chars)" if isinstance(v, str) and len(v) > cap else v
            kept = [{kk: cut(vv) for kk, vv in kept[0].items()} if isinstance(kept[0], dict) else
                    [cut(vv) for vv in kept[0]]]
        note = f"kept the first {k} of {len(rows)} rows ({rd.human_bytes(min(total, limit))}, --keep-bytes)"
        return dict(res, rows=kept, truncated=True, note=(str(res.get("note")) + " · " if res.get("note") else "") +
                    note)

    def keep(self, n: Optional[int], res: dict, conn: str, query: str, what: str, by: str = "kuka") -> dict:
        """Store a result in context n (DATA shows it), record the query's shape and the objects it touched."""
        res = self.fit(res)
        a = self.adapters.get(conn)
        res = dict(res, conn=conn, query=query if isinstance(query, str) else json.dumps(query), what=what, by=by,
                   engine=a.engine if a else "")
        if n and self.mem.exists(n):
            res = self.mem.save_result(n, res)
            self.on_result(n, res)
        return res

    def touch(self, n: Optional[int], conn: str, q: str, ms: float):
        a = self.adapters.get(conn)
        if not a or not n:
            return
        try:
            fp = a.fingerprint(q)
            sids = []
            for ref in a.objects(q):
                node = self.mem.find_object(conn, ref)
                if node:
                    sids.append(node["id"])
            self.mem.ran(n, conn, a.engine, fp, ms, sids)
            if self.cyc.get("n") == n:
                self.turn_objs.extend(sids)
                self.req_objs.extend(sids)
        except Exception:
            pass

    def run_query(self, n: Optional[int], conn: str, q: str, by: str, approve: bool = True, what: str = "query",
                  cancel: bool = True, export: str = "", wait: bool = False) -> dict:
        """export: "" a big read goes to a file by itself (unless --no-export) · "auto" / "csv" / "jsonl" always ·
        wait: until the file is written (the LLM's export action)."""
        a = self.adapter(conn)
        self.connect(conn)
        try:
            level, why = a.classify(q)
        except k8s.KubeError as e:         # refused (guard: readonly, a flag kuka sets, an interactive command)
            self.tl.approval = "refused"
            self.audit_db(n, by, "refused", conn, q, "refused", False, error=str(e))
            raise
        op = "change" if level != "read" else ("export" if what == "export" else "query")
        if approve and not self.allowed(conn, level, why, q, n, what, cancel):
            self.audit_db(n, by, op, conn, q, level, False, error="denied")
            raise PermissionError("denied")
        try:
            res = a.run(q, write=level != "read")
        except k8s.KubeError as e:
            self.audit_db(n, by, op, conn, q, level, False, error=str(e))
            res = {"kind": "error", "error": str(e), "ms": None}
            self.keep(n, res, conn, q, what, by)
            raise
        self.audit_db(n, by, op, conn, q, level, True, ms=res.get("ms"),
                      rows=len(res.get("rows") or []) if res.get("kind") in ("rows", "docs") else None)
        res = self.keep(n, res, conn, q, what if level == "read" else "change", by)
        self.touch(n, conn, q, float(res.get("ms") or 0))
        if (level == "read" and n and res.get("id") and res.get("kind") in ("rows", "docs", "logs", "text") and
                (export or (res.get("truncated") and not getattr(self.args, "no_export", False)))):
            x = self.start_export(n, res, conn, q, "" if export in ("", "auto") else export, wait=wait)
            if x:
                res = dict(res, export=x)
        if level != "read":      # a write changes the cluster: its resource tree is read again
            threading.Thread(target=self.refresh_schema, args=(conn, True), daemon=True).start()
        return res

    def ensure_fresh(self, conn: str, max_age: float = 900.0):
        """The cluster's resources read within max_age seconds (a request starts from a recent tree)."""
        snap = self.mem.load_schema(conn)
        ts = snap.get("ts")
        age_s = time.time() - iso_ts(ts) if ts else 1e9
        if not snap.get("nodes") or age_s > max_age:
            msg = self.refresh_schema(conn, True)
            if "failed" in msg or "DOWN" in msg:
                self.say(f"   {msg}", "warn", self.cyc.get("n") if self.cyc else None)

    def act(self, n: int, kind: str, a: dict, st: dict) -> str:
        """An action; a command must be kubectl's or helm's (route)."""
        note = ""
        if kind in WORK_KINDS:
            explicit = str(a.get("conn") or "").strip() in self.conns
            conn = self.conn_for(n, a)
            q = str(a.get("q") or "").strip()
            if kind in GATED_KINDS and q:
                conn, note = self.route(conn, q, explicit)
                if note:
                    self.say(f"   ↪ {note}", "move", n)
                a = dict(a, conn=conn)
            st["conn_now"] = conn
        out = self._act(n, kind, a, st)
        return f"{note}\n{out}" if note else out

    def _act(self, n: int, kind: str, a: dict, st: dict) -> str:
        mem, args = self.mem, self.args
        if kind == "recall":
            q = str(a.get("query") or a.get("text") or "").strip()
            hits = mem.recall(q, n, k=8)
            for h in hits[:3]:
                mem.graph.bump(mem.cg(n), "RELATED", h["gid"], 0.5, "asked", last=utc_now())
            return "\n".join(f"- {clip(h['line'], 260)} ({h['why']})" for h in hits) or f"nothing recalled for {q!r}"
        if kind == "learn":
            text = str(a.get("text") or "").strip()
            if not text:
                return "Error: learn needs \"text\""
            g = mem.fact(text, "lesson", n=n, conn=mem.card(n).get("conn") or "")
            return f"lesson kept ({g.rsplit(':', 1)[-1]})"
        if kind == "make_tool":
            return self.make_tool(n, a)
        if kind in ("status", "logs", "backup", "restore", "provision", "incident", "history", "audit"):
            return self.act_ops(n, kind, a, st)
        conn = self.conn_for(n, a)
        if not conn:
            return f"Error: which cluster? give \"conn\" ({', '.join(self.conns) or 'none known'})"
        adp = self.adapter(conn)
        ok, err = self.connect(conn)
        if not ok:
            return f"Error: {conn} does not answer: {line1(err, 300)}"
        if kind == "note":
            text = str(a.get("text") or "").strip()
            if not text:
                return "Error: note needs \"text\""
            about = []
            for ref in ([a.get("about")] if isinstance(a.get("about"), str) else list(a.get("about") or [])):
                node = mem.find_object(conn, ref)
                if node:
                    about.append(node["id"])
            g = mem.fact(text, "fact", n=n, conn=conn, about=about)
            return f"fact kept ({g.rsplit(':', 1)[-1]})" + (f" about {', '.join(about)}" if about else "")
        if kind == "schema":
            ref = str(a.get("object") or a.get("resource") or a.get("name") or a.get("target") or "")
            if a.get("ns") and ref and ref.count("/") < 2:
                ref = f"{ref} -n {a.get('ns')}"
            if ref in self.conns and ref != conn:      # a cluster's name: its namespaces
                return self.schema_text(ref, "")
            self.ensure_fresh(conn)
            if ref and not mem.find_object(conn, ref) and str(a.get("conn") or "") not in self.conns:
                there = [x for x in self.conns if x != conn and mem.find_object(x, ref)]
                if len(there) == 1:     # the resource is on one other cluster: show it from there
                    return (f"({ref} is on {there[0]}, not on {conn}: give \"conn\":\"{there[0]}\" to work on it)\n" +
                            self.schema_text(there[0], ref))
            return self.schema_text(conn, ref)
        if kind == "profile":
            ref = str(a.get("object") or a.get("resource") or a.get("name") or a.get("target") or "")
            if a.get("ns") and ref and ref.count("/") < 2:
                ref = f"{ref} -n {a.get('ns')}"
            self.ensure_fresh(conn)
            res = self.profile(n, conn, ref, "kuka")
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, args.max_output - 200) + "".join(
                f"\n- fact: {x['text']}" for x in res.get("insights") or [])
        q = str(a.get("q") or "").strip()
        if kind == "query":
            if not q:
                return "Error: query needs \"q\" (a kubectl command: get pods -n shop)"
            try:
                res = self.run_query(n, conn, q, "kuka")
            except PermissionError:
                return "System: denied — the user did not approve this write. Do without it, or ask."
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, args.max_output - 200)
        if kind == "export":
            if not q:
                return "Error: export needs \"q\" (a read: get / logs / describe …)"
            if adp.classify(q)[0] != "read":
                return "Error: export writes a read's output only"
            fmt = str(a.get("format") or "").strip().lower()
            if fmt and fmt not in k8s.EXPORT_FORMATS + ("raw",):
                return "Error: format: raw | csv | jsonl"
            res = self.run_query(n, conn, q, "kuka", what="export", export=fmt or "auto", wait=True)
            st["results"].append(res["id"]) if res.get("id") else None
            return rd.llm_text(res, 900, rows_max=5)
        if kind == "change":
            if not q:
                return "Error: change needs \"q\" (scale deploy/web --replicas 3 -n shop) or \"manifest\""
            try:
                level, why = adp.classify(q)
            except k8s.KubeError as e:     # refused (guard: readonly …): in the audit too
                self.tl.approval = "refused"
                self.audit_db(n, "kuka", "refused", conn, q, "refused", False, error=str(e))
                raise
            if level == "read":
                return self.act(n, "query", a, st)
            try:
                res = self.run_query(n, conn, q, "kuka", what="change")
            except PermissionError:
                return "System: denied — the user did not approve this change. Do without it, or ask."
            st["results"].append(res["id"]) if res.get("id") else None
            about = [x["id"] for x in [mem.find_object(conn, r) for r in adp.objects(q)] if x]
            mem.fact(f"change on {conn} (approved): {clip(line1(q), 300)}" + (f" — {a.get('why')}" if a.get("why")
                                                                                else ""),
                     "change", n=n, conn=conn, about=about)
            return rd.llm_text(res, 800) + "\n(check it took: rollout status, get, events)"
        if kind == "explain":
            if not q:
                return "Error: explain needs \"q\" (the write to try, or a field: explain deployment.spec.strategy)"
            try:
                res = adp.explain(q, bool(a.get("analyze", True)))
            except k8s.KubeError as e:
                self.audit_db(n, "kuka", "explain", conn, q, "read", False, error=str(e))
                self.keep(n, {"kind": "error", "error": str(e)}, conn, q, "explain")
                raise
            self.audit_db(n, "kuka", "explain", conn, q, "read", True, ms=res.get("ms"))
            res = self.keep(n, res, conn, q, "explain (dry run)")
            st["results"].append(res["id"]) if res.get("id") else None
            self.touch(n, conn, q, float(res.get("ms") or 0))
            return rd.llm_text(res, args.max_output - 200)
        if kind == "stats":
            topic = str(a.get("topic") or "").strip().lower() or "problems"
            obj = str(a.get("object") or a.get("ns") or a.get("namespace") or "")
            res = adp.stats(topic, obj)
            ins = stat_insights(k8s.ENGINE, topic, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, "", f"stats {topic}" + (f" {obj}" if obj else ""))
            st["results"].append(res["id"]) if res.get("id") else None
            keep = set()
            for x in ins:
                keep.add(x["key"])
                mem.fact(x["text"], "stat", n=n, conn=conn, about=x.get("about"), key=x["key"])
            if not obj:
                mem.resolve(f"stat:{conn}:{topic}:", keep)
            return rd.llm_text(res, args.max_output - 200)
        if kind == "bench":
            if not q:
                return "Error: bench needs \"q\""
            level, why = adp.classify(q)
            if level != "read":
                return "Error: bench times reads only"
            nruns = max(1, min(int(a.get("n") or 10), 50))
            times = adp.bench(q, nruns)
            self.audit_db(n, "kuka", "bench", conn, q, "read", True, ms=round(sum(times), 3), rows=len(times))
            res = k8s.bench_result(times, str(a.get("label") or ""))
            fp = adp.fingerprint(q)
            prev = self.prev_bench(n, conn, fp, res["label"])
            if prev:
                res["compare"] = prev
            res = self.keep(n, res, conn, q, f"bench ×{len(times)}" + (f" {res['label']}" if res["label"] else ""))
            st["results"].append(res["id"]) if res.get("id") else None
            self.touch(n, conn, q, res["p50"])
            mem.measure(n, conn, fp, res)
            return rd.llm_text(res, 600)
        if kind == "tool":
            return self.use_tool(n, conn, a, st)
        return f"Error: unknown action {kind}"

    # ----- operating the clusters: status, logs, backups, incidents
    def act_ops(self, n: int, kind: str, a: dict, st: dict) -> str:
        mem, args, o = self.mem, self.args, self.ops
        c = mem.card(n)
        conn = str(a.get("conn") or "") if str(a.get("conn") or "") in self.conns else (c.get("conn") or "")
        try:
            if kind == "status":
                res = o.status(n, "kuka")
                st["results"].append(res["id"]) if res.get("id") else None
                return rd.llm_text(res, args.max_output - 200) + ("\n" + o.host_text(conn) if conn else "")
            if kind == "logs":
                ref = str(a.get("target") or a.get("pod") or a.get("object") or a.get("resource") or a.get("q") or "")
                if not ref:
                    return "Error: logs needs \"target\": a pod, deploy/<name>, sts/<name> …"
                ns = str(a.get("ns") or a.get("namespace") or "")
                if ns and ref.count("/") < 2 and not ref.startswith(ns + "/"):
                    ref = f"{ns}/{ref}" if "/" in ref else f"{ns}/pod/{ref}"
                res = o.logs(n, ref, int(a.get("tail") or 200), str(a.get("since") or ""), str(a.get("grep") or ""),
                             "kuka", conn=conn)
                st["results"].append(res["id"]) if res.get("id") else None
                return rd.llm_text(res, args.max_output - 200)
            if kind == "backup":
                if not conn:
                    return f"Error: backup needs \"conn\" ({', '.join(self.conns)})"
                nss = a.get("namespaces") or ([a.get("namespace")] if a.get("namespace") else
                                              [a.get("ns")] if a.get("ns") else None)
                if isinstance(nss, str):
                    nss = [x for x in re.split(r"[,\s]+", nss) if x]
                b = o.backup(n, conn, "kuka", cancel=self.cancel, namespaces=nss)
                v = b.get("verify") or {}
                return (f"backup b{b['id']} of {conn} ({', '.join(b.get('namespaces') or [])}): {b.get('objects')} "
                        f"objects, {rd.human_bytes(b.get('bytes'))} in {rd.fmt_ms(b.get('ms'))} · check: "
                        f"{'ok' if v.get('ok') else 'FAILED' if v.get('ok') is False else 'none'} ({v.get('detail')})"
                        f" → {rd.home_path(b.get('path'))}")
            if kind == "restore":
                ref = str(a.get("backup") or a.get("id") or "")
                if not ref:
                    return "Error: restore needs \"backup\" (bN; ===bk lists them)"
                return o.restore(n, ref, str(a.get("target") or "new"), "kuka")
            if kind == "provision":
                spec = dict(a)
                spec.setdefault("conn", conn)
                spec.setdefault("namespace", a.get("ns") or (self.conns.get(conn) or {}).get("namespace") or "default")
                return o.provision(n, spec, "kuka")
            if kind == "incident":
                return o.incident_act(n, a)
            if kind == "history":
                q = str(a.get("query") or a.get("text") or "")
                hits = mem.history_search(n, q, 8)
                return "\n".join(f"- {h}" for h in hits) or "nothing in this context's history matches"
            if kind == "audit":
                q = str(a.get("query") or a.get("text") or "")
                recs = mem.audit_tail(q, 25)
                return "\n".join(ops_line(r) for r in recs) or "no audit records match"
        except PermissionError:
            return "System: denied — the user did not approve it. Do without it, or ask."
        except (ops.OpsError, k8s.KubeError) as e:
            return f"Error: {e}"
        return f"Error: unknown action {kind}"

    def profile(self, n: Optional[int], conn: str, ref: str, by: str = "kuka") -> dict:
        """What a workload's (namespace's, node's, service's) pods look like; what stands out becomes facts."""
        adp = self.adapter(conn)
        self.connect(conn)
        node = self.mem.find_object(conn, ref) if ref else None
        if node is None:
            raise k8s.KubeError(f"no resource {ref!r} on {conn} (a deployment, statefulset, daemonset, job, cronjob, "
                                "namespace, node or service)")
        t0 = time.time()
        try:
            res = adp.profile(node, int(getattr(self.args, "profile_rows", 5000) or 5000))
        except k8s.KubeError as e:
            self.audit_db(n, by, "profile", conn, node["path"], "read", False, error=str(e))
            raise
        self.audit_db(n, by, "profile", conn, node["path"], "read", True, ms=round((time.time() - t0) * 1000, 1),
                      rows=(res.get("profile") or {}).get("sample"))
        ins = profile_insights(conn, node, res.get("profile") or {}, self.mem)
        res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
        res = self.keep(n, res, conn, f"profile {node['kind']} {node['path']}", f"profile {node['path']}", by)
        keep = set()
        for x in ins:
            keep.add(x["key"])
            self.mem.fact(x["text"], "data", n=n, conn=conn, about=x.get("about"), key=x["key"])
        self.mem.resolve(f"data:{conn}:{node['path']}:", keep)
        return res

    # ----- exports
    def export_path(self, n: int, rid: int, conn: str, q: str, fmt: str, ext: str = "") -> str:
        base = getattr(self.args, "export_dir", "") or ""
        d = os.path.join(os.path.expanduser(base), f"c{n}") if base else os.path.join(self.mem.cdir(n), "exports")
        first = str(q).split("\n", 1)[0]
        words = []
        skip = False
        for w in re.findall(r"[^\s=]+", first.lower()):
            if skip:
                skip = False
                continue
            if w.startswith("-"):
                skip = w in ("-o", "--output", "--tail", "--since", "--sort-by", "-c", "--container", "-l",
                             "--selector", "--field-selector", "-n", "--namespace") and "=" not in w
                if w in ("-n", "--namespace"):
                    skip = False
                continue
            if w in ("kubectl", "k", "helm", "get", "-f", "apply"):
                continue
            words.append(re.sub(r"[^\w.-]+", "_", w))
        slug = re.sub(r"_+", "_", "-".join(dict.fromkeys(words))[:40]).strip("-_") or "result"
        safe = re.sub(r"[^\w.-]+", "_", conn)
        return os.path.join(d, f"r{rid}-{safe}-{slug}.{ext or fmt}")

    def start_export(self, n: int, res: dict, conn: str, q: str, fmt: str = "", wait: bool = False,
                     src: Optional[dict] = None) -> Optional[dict]:
        """Write result res's whole output to a file in a thread of its own; the result shows its progress. The
        command runs again (logs without the shown --tail) — or, src={"result": r}, the kept result is written."""
        rid = int(res.get("id") or 0)
        if not rid or not (q or src):
            return None
        if rid in self.exports:
            return (self.mem.result(n, rid) or {}).get("export")
        if src:
            r = src.get("result") or {}
            fmt = fmt or ("raw" if r.get("kind") in ("logs", "text") else "csv")
            ext = {"logs": "log", "text": "txt"}.get(r.get("kind"), "json") if fmt == "raw" else fmt
            path = self.export_path(n, rid, conn or "kept", r.get("what") or q or "result", fmt, ext)
        else:
            try:
                cmd = k8s.parse(q)
            except k8s.KubeError:
                return None
            fmt = fmt or k8s.export_format(cmd)
            path = self.export_path(n, rid, conn, q, fmt, k8s.export_ext(cmd, fmt))
        x = {"state": "running", "path": path, "format": fmt, "started": utc_now()}
        self.mem.update_result(n, rid, lambda r: r.__setitem__("export", x))
        self.mem.exporting(rid, n, path)
        ev = threading.Event()
        job = {"n": n, "cancel": ev, "path": path, "why": "", "conn": conn}
        job["thread"] = threading.Thread(target=self._export, args=(n, rid, conn, q, fmt, path, ev, src), daemon=True,
                                         name=f"kuka-export-r{rid}")
        self.exports[rid] = job
        self.on_update(n, rid)
        self.say(f"   ⇩ r{rid}: the whole output → {rd.home_path(path)}", "dim", n)
        job["thread"].start()
        if not wait:
            return x
        while job["thread"].is_alive():
            job["thread"].join(0.3)
            if self.cancel.is_set() and not ev.is_set():
                job["why"] = "stopped with the request"
                ev.set()
        return (self.mem.result(n, rid) or {}).get("export") or x

    @staticmethod
    def export_kept(r: dict, path: str, fmt: str, max_rows: int = 0, max_bytes: int = 0, cancel=None, **_) -> dict:
        """A kept result written as it is (stats, status, a profile, logs the monitor gathered)."""
        def write(sk):
            kind = r.get("kind")
            if kind == "logs":
                for ln in r.get("lines") or []:
                    sk.line(ln) if fmt == "raw" else sk.doc({"line": ln})
                return
            if kind == "text":
                for ln in str(r.get("text") or "").split("\n"):
                    sk.line(ln) if fmt == "raw" else sk.doc({"line": ln})
                return
            names = [c["name"] for c in r.get("columns") or []]
            rows = r.get("rows") or []
            if fmt == "raw":
                sk.raw((json.dumps(rows, indent=2, ensure_ascii=False, default=str) + "\n").encode())
                return
            if rows and isinstance(rows[0], dict):
                if fmt == "jsonl":
                    for d in rows:
                        sk.doc(d)
                    return
                names = names or list(rows[0])
                rows = [[d.get(k) for k in names] for d in rows]
            sk.columns(names)
            for row in rows:
                sk.row(names, row)
        return k8s.export_run(k8s.Sink(path, fmt, max_rows, max_bytes, cancel), write)

    def _export(self, n: int, rid: int, conn: str, q: str, fmt: str, path: str, ev: threading.Event,
                src: Optional[dict] = None):
        args = self.args
        try:
            lim = dict(max_rows=int(getattr(args, "export_max_rows", 0) or 0),
                       max_bytes=int(getattr(args, "export_max_bytes", 0) or 0),
                       timeout=float(getattr(args, "export_timeout", 600) or 600), cancel=ev)
            a = None
            if src:
                info = self.export_kept(src.get("result") or {}, path, fmt, **lim)
            else:
                a = self.adapter(conn)
                info = a.export(q, path, fmt, **lim)
            why = (self.exports.get(rid) or {}).get("why")
            if why and info.get("note") == "stopped by the user":
                info["note"] = why
            x = {"state": "done", **info, "done": utc_now()}
            self.mem.update_result(n, rid, lambda r: r.__setitem__("export", dict(r.get("export") or {}, **x)))
            try:
                fp = a.fingerprint(q) if a is not None else str((src or {}).get("result", {}).get("what") or q)
            except Exception:
                fp = str(q)
            self.mem.exported(n, rid, conn or "kept", fp, q or fp, info)
            self.say(f"   ⇩ r{rid} · {info['rows']} {rd.export_unit(fmt)} · {fmt} · {rd.human_bytes(info['bytes'])} · "
                     f"{rd.fmt_ms(info['ms'])}{'' if info['complete'] else ' · ' + (info['note'] or 'partial')} → "
                     f"{rd.home_path(path)}", "ok" if info["complete"] else "warn", n)
        except Exception as e:  # noqa: BLE001 — a failed export is shown on its result
            err = line1(e, 400)
            self.mem.update_result(n, rid, lambda r: r.__setitem__(
                "export", dict(r.get("export") or {}, state="failed", error=err, done=utc_now())))
            self.say(f"   ✘ r{rid} export: {err}", "err", n)
        finally:
            self.mem.exporting(rid)
            self.exports.pop(rid, None)
            self.on_update(n, rid)

    def export_result(self, n: int, rid: int, fmt: str = "") -> str:
        """The whole output of a kept result's command to a file (DATA's X): a read runs again whole; a result
        without a command (stats, status, a profile) is written as it was kept. '' when it started, else why not."""
        r = self.mem.result(n, rid)
        if not r:
            return f"no result r{rid} in c{n}"
        if rid in self.exports:
            return f"r{rid} is being exported"
        if r.get("kind") in ("error", "bench"):
            return f"r{rid} is {'an error' if r.get('kind') == 'error' else 'a bench'}: nothing to export"
        fmt = fmt if fmt in k8s.EXPORT_FORMATS + ("raw",) else ""
        q, conn = r.get("query") or "", r.get("conn") or ""
        rerun = False
        if q and conn in self.conns and "***" not in q:
            try:
                rerun = self.adapter(conn).classify(q)[0] == "read"
            except k8s.KubeError:
                rerun = False
        if rerun:
            ok, err = self.connect(conn)
            if not ok:
                return err
            self.start_export(n, r, conn, q, fmt)
        else:
            self.start_export(n, r, conn, q or str(r.get("what") or ""), fmt, src={"result": r})
        return ""

    def stop_exports(self, why: str = "stopped by the user", n: Optional[int] = None) -> int:
        k = 0
        for rid, job in list(self.exports.items()):
            if n is None or job["n"] == n:
                job["why"] = why
                job["cancel"].set()
                k += 1
        return k

    def prev_bench(self, n: int, conn: str, fp: str, label: str) -> Optional[dict]:
        c = self.mem.card(n)
        cands = [m for m in c.get("measures") or [] if m.get("conn") == conn and m.get("fp") == clip(fp, 300)]
        if not cands:
            return None
        before = [m for m in cands if m.get("label") == "before"]
        m = (before or cands)[-1] if label != "before" else cands[-1]
        return {"r": m.get("r"), "p50": m.get("p50"), "p95": m.get("p95"), "label": m.get("label") or "earlier"}

    # ----- schema text for the LLM
    def schema_text(self, conn: str, ref: str) -> str:
        mem = self.mem
        s = mem.load_schema(conn)
        if not s.get("nodes"):
            self.refresh_schema(conn, True)
            s = mem.load_schema(conn)
        if not ref:
            nodes = s.get("nodes") or []
            top = [x for x in nodes if x["kind"] == "conn"]
            lines = [f"{conn}: {top[0]['detail'] if top else ''} (schema object=<ns>/<kind>/<name> for one)"]
            for x in nodes:
                if x["kind"] in ("namespace", "node"):
                    lines.append(f" - {x['kind']} {x['path']}: {x.get('detail') or ''}")
            return "\n".join(lines[:70])
        node = mem.find_object(conn, ref)
        if not node:
            return f"Error: no resource {ref!r} on {conn}; schema without object lists the namespaces"
        return self.describe_object(conn, node, full=True)

    def describe_object(self, conn: str, node: dict, full: bool = False) -> str:
        """A resource in short, from the tree: what it is, its state, its spec (containers: image, requests / limits,
        probes), what it holds (a namespace's workloads), its open facts."""
        mem = self.mem
        k, m = node["kind"], node.get("meta") or {}
        head = f"{k} {node['path']} on {conn}: {node.get('detail') or ''}"
        bits = [head]
        for c in m.get("containers") or []:
            req = ", ".join(f"{a}={b}" for a, b in (c.get("req") or {}).items()) or "none"
            lim = ", ".join(f"{a}={b}" for a, b in (c.get("lim") or {}).items()) or "none"
            probes = "+".join(x for x in ("readiness", "liveness") if c.get(x)) or "no probes"
            bits.append(f"  container {c.get('name')}: {c.get('image')} · requests {req} · limits {lim} · {probes}"
                        + (" · PRIVILEGED" if c.get("privileged") else ""))
        if m.get("selector"):
            bits.append("  selector: " + ",".join(f"{a}={b}" for a, b in m["selector"].items()))
        for key in ("status", "reason", "last_reason", "exit_code", "restarts", "node", "owner", "qos", "type",
                    "cluster_ip", "ports", "external", "ep_ready", "phase", "capacity", "cls", "volume", "hosts",
                    "backends", "schedule", "suspend", "last", "min", "max", "current", "target", "provisioner",
                    "keys", "pressure", "taints", "zone", "roles", "version"):
            v = m.get(key)
            if v not in (None, "", [], {}):
                bits.append(f"  {key}: {clip(json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v, 200)}")
        if m.get("conditions"):
            for t, c in m["conditions"].items():
                bits.append(f"  condition {t}={c.get('status')} {c.get('reason') or ''}: {clip(c.get('message'), 140)}")
        if k == "namespace":
            kids = [x for g in mem.children(conn, node["id"]) for x in mem.children(conn, g["id"])]
            for x in kids[: 40 if full else 12]:
                if x["kind"] not in ("configmap", "secret"):
                    bits.append(f"  {x['kind']} {x['name']}: {clip(x.get('detail'), 120)}")
        if k in ("deployment", "statefulset", "daemonset", "job", "cronjob"):
            ns = m.get("ns") or ""
            pods = [x for x in (mem.load_schema(conn).get("nodes") or []) if x["kind"] == "pod" and
                    (x.get("meta") or {}).get("ns") == ns and (x.get("meta") or {}).get("owner") == f"{k}/{node['name']}"]
            for x in pods[:8]:
                bits.append(f"  pod {x['name']}: {x.get('detail')}")
        facts = mem.facts_about([mem.obj_gid(node["id"])], 6)
        for f in facts:
            bits.append(f"  fact: {clip(f.get('text'), 220)}")
        return "\n".join(bits) if full else "; ".join(b.strip() for b in bits[:6])

    # ----- tools
    def make_tool(self, n: int, a: dict) -> str:
        name = re.sub(r"[^\w]+", "_", str(a.get("name") or "").strip().lower()).strip("_")
        steps = a.get("steps") or ([a.get("q")] if a.get("q") else [])
        if isinstance(steps, str):
            steps = [steps]
        steps = [s if isinstance(s, str) else json.dumps(s) for s in steps if s]
        if not name or not steps:
            return "Error: make_tool needs \"name\" and \"steps\" (kubectl / helm commands with {param} placeholders)"
        params = a.get("params") or sorted(set(re.findall(r"\{(\w+)\}", " ".join(steps))))
        if isinstance(params, str):
            params = [p.strip() for p in params.split(",") if p.strip()]
        engine = k8s.ENGINE
        wrong = [i for i, x in enumerate(steps, 1) if "other" in k8s.lang_of(x)]
        if wrong:
            return (f"Error: step {wrong[0]} is not a kubectl / helm command: write its steps as "
                    f"{ENGINE_GUIDE['kubernetes']}")
        for i, x in enumerate(steps, 1):
            try:
                k8s.classify_cmd(k8s.parse(re.sub(r"\{(\w+)\}", r"x\1", x)))
            except k8s.KubeError as e:
                return f"Error: step {i}: {e}"
        cur = self.mem.tool(name)
        if cur and cur.get("steps") == steps and cur.get("params") == params:
            return f"tool {name} v{cur.get('version')} exists with these steps: use it (tool)"
        self.say(f"⚒ new tool{' version' if cur else ''}: {name}({', '.join(params)}) — "
                 f"{clip(a.get('description'), 200)}", "ask", n)
        for i, s in enumerate(steps, 1):
            self.say(f"     {i}. {clip(line1(s), 300)}", "dim", n)
        if not (self.auto_yes and getattr(self.args, "tools_auto", False)):
            self.say("   keep it? [y]es / [n]o", "ask", n)
            ans = (self.wait_user("approve", f"keep tool {name}", n) or "").strip().lower()
            if ans not in ("y", "yes", "a", "ok"):
                return "System: the user did not keep this tool. Do the job with query actions."
        t = self.mem.save_tool(n, {"name": name, "engine": engine, "description": str(a.get("description") or ""),
                                   "params": params, "steps": steps})
        return f"tool {name} v{t['version']} kept: {{\"action\":\"tool\",\"name\":\"{name}\",\"args\":{{" + \
            ", ".join(f'"{p}":".."' for p in params) + "}}"

    @staticmethod
    def fill(step: str, args: dict) -> str:
        """{p} → a plain name or number (checked); '{p}' → a quoted literal."""
        def sub(m):
            k = m.group(2)
            if k not in args:
                raise k8s.KubeError(f"tool argument {k!r} missing")
            v = str(args[k])
            if m.group(1) == "'" and m.group(3) == "'":
                return "'" + v.replace("'", "''") + "'"
            if not re.fullmatch(r"[\w.\-:*/#=,@]+", v):
                raise k8s.KubeError(f"tool argument {k}={v!r} is not a plain name or number (quote it in the step: "
                                 f"'{{{k}}}')")
            return m.group(1) + v + m.group(3)
        return re.sub(r"('?)\{(\w+)\}('?)", sub, step)

    def use_tool(self, n: int, conn: str, a: dict, st: dict) -> str:
        name = str(a.get("name") or "").strip()
        t = self.mem.tool(name)
        if not t:
            names = [x["name"] for x in self.mem.tools()]
            return f"Error: no tool {name!r} (tools: {', '.join(names) or 'none yet — make_tool'})"
        args = a.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {t["params"][0]: args} if t.get("params") else {}
        outs = []
        for i, step in enumerate(t.get("steps") or [], 1):
            q = self.fill(step, args)
            try:
                res = self.run_query(n, conn, q, f"tool {name}", what=f"tool {name}" +
                                     (f" {i}/{len(t['steps'])}" if len(t["steps"]) > 1 else ""))
            except PermissionError:
                outs.append(f"step {i}: denied by the user")
                break
            st["results"].append(res["id"]) if res.get("id") else None
            outs.append(rd.llm_text(res, max(600, (self.args.max_output - 200) // max(1, len(t["steps"])))))
        self.mem.used_tool(n, name)
        return "\n".join(outs)

    # ----- the user's own queries (no LLM)
    def do_direct(self, n: Optional[int], kind: str, q: str, conn: str, extra: dict):
        self.tl.approval = ""
        if kind in ("logs", "status", "backup", "restore", "provision"):
            return self.direct_ops(n, kind, q, conn, extra)
        explicit = bool(conn)
        if not conn:
            conn = self.conn_for(n) if n else (next(iter(self.conns)) if len(self.conns) == 1 else "")
        if not conn:
            raise k8s.KubeError(f"which cluster? !@<cluster> <command> (clusters: {', '.join(self.conns)})")
        if kind in ("query", "explain", "bench", "export") and q:
            try:
                conn2, note = self.route(conn, q, explicit)
            except WrongLang:
                self.say(f"   ✘ not a kubectl / helm command (nor a manifest): not run · {ENGINE_GUIDE['kubernetes']}",
                         "warn", n)
                return
            if note:
                self.say(f"   ↪ {note}", "move", n)
                conn = conn2
        adp = self.adapter(conn)
        ok, err = self.connect(conn)
        if not ok:
            raise k8s.KubeError(err)
        if n and self.mem.exists(n) and not self.mem.card(n).get("conn"):
            self.mem.update(n, lambda c: c.__setitem__("conn", conn))
        if kind == "query":
            try:
                level, why = adp.classify(q)
            except k8s.KubeError as e:
                self.tl.approval = "refused"
                self.audit_db(n, "you", "refused", conn, q, "refused", False, error=str(e))
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            if level == "danger" and not self.allowed(conn, "danger", why, q, n, "run", cancel=False):
                self.audit_db(n, "you", "change", conn, q, level, False, error="denied")
                self.say("   (not run)", "dim", n)
                return
            try:
                res = self.run_query(n, conn, q, "you", approve=False, cancel=False)
            except k8s.KubeError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
        elif kind == "explain":
            try:
                res = adp.explain(q, True)
            except k8s.KubeError as e:
                self.audit_db(n, "you", "explain", conn, q, "read", False, error=str(e))
                self.keep(n, {"kind": "error", "error": str(e)}, conn, q, "explain", "you")
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            self.audit_db(n, "you", "explain", conn, q, "read", True, ms=res.get("ms"))
            res = self.keep(n, res, conn, q, "explain (dry run)", "you")
        elif kind == "bench":
            try:
                if adp.classify(q)[0] != "read":
                    self.say("   bench times reads only", "warn", n)
                    return
                times = adp.bench(q, int(extra.get("n") or 10))
            except k8s.KubeError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            self.audit_db(n, "you", "bench", conn, q, "read", True, ms=round(sum(times), 3), rows=len(times))
            res = k8s.bench_result(times, str(extra.get("label") or ""))
            fp = adp.fingerprint(q)
            prev = self.prev_bench(n, conn, fp, res["label"]) if n else None
            if prev:
                res["compare"] = prev
            res = self.keep(n, res, conn, q, f"bench ×{len(times)}", "you")
            if n:
                self.mem.measure(n, conn, fp, res)
        elif kind == "stats":
            obj = str(extra.get("object") or "")
            try:
                res = adp.stats(q, obj)
            except k8s.KubeError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            ins = stat_insights(k8s.ENGINE, q, res, conn)
            res["insights"] = [{"text": x["text"], "key": x["key"]} for x in ins]
            res = self.keep(n, res, conn, "", f"stats {q}" + (f" {obj}" if obj else ""), "you")
            keep = set()
            for x in ins:
                keep.add(x["key"])
                self.mem.fact(x["text"], "stat", n=n, conn=conn, about=x.get("about"), key=x["key"])
            if not obj:
                self.mem.resolve(f"stat:{conn}:{q}:", keep)
        elif kind == "profile":
            try:
                self.ensure_fresh(conn)
                res = self.profile(n, conn, q, "you")
            except k8s.KubeError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
            for x in res.get("insights") or []:
                self.say(f"   ◇ {clip(x['text'], 220)}", "move", n)
        elif kind == "export":
            try:
                if adp.classify(q)[0] != "read":
                    self.say("   ===f exports a read's output only", "warn", n)
                    return
                res = self.run_query(n, conn, q, "you", approve=False, cancel=False, what="export",
                                     export=str(extra.get("format") or "auto"))
            except k8s.KubeError as e:
                self.say(f"   ✘ {conn}: {line1(e, 300)}", "err", n)
                return
        else:
            raise k8s.KubeError(f"unknown direct kind {kind}")
        kind_s = res.get("what") or kind
        meta = []
        if res.get("kind") in ("rows", "docs"):
            meta.append(f"{len(res.get('rows') or [])}{'+' if res.get('truncated') else ''} rows")
        if res.get("kind") == "logs":
            meta.append(f"{len(res.get('lines') or [])} lines")
        if res.get("kind") == "bench":
            meta.append(f"p50 {rd.fmt_ms(res.get('p50'))} · p95 {rd.fmt_ms(res.get('p95'))}")
        elif res.get("ms") is not None:
            meta.append(rd.fmt_ms(res.get("ms")))
        self.say(f"   ⎈ {conn} · {kind_s} → r{res.get('id')} · {' · '.join(meta)}",
                 "err" if res.get("kind") == "error" else "ok", n)

    def direct_ops(self, n: Optional[int], kind: str, q: str, conn: str, extra: dict):
        """The user's own logs / status / backup / restore / provision (no LLM)."""
        o = self.ops
        if not conn:
            conn = (self.mem.card(n).get("conn") if n and self.mem.exists(n) else "") or \
                (next(iter(self.conns)) if len(self.conns) == 1 else "")
        try:
            if kind == "logs":
                res = o.logs(n, q, int(extra.get("tail") or 200), str(extra.get("since") or ""),
                             str(extra.get("grep") or ""), "you", conn=conn)
                errs = sum(1 for ln in res.get("lines") or [] if rd.log_level(ln) == "err")
                self.say(f"   ▤ logs {res.get('target')} → r{res.get('id')} · {len(res.get('lines') or [])} lines"
                         + (f" · {errs} errors" if errs else ""), "ok", n)
            elif kind == "status":
                o.tick()
                res = o.status(n, "you")
                self.say(f"   ◉ status → r{res.get('id')} · {res.get('note') or ''}", "ok", n)
            elif kind == "backup":
                nss = extra.get("namespaces") or None
                b = o.backup(n, q or conn, "you", namespaces=nss)
                v = b.get("verify") or {}
                self.say(f"   ⛃ b{b['id']} · {b.get('conn')} {', '.join(b.get('namespaces') or [])} · "
                         f"{b.get('objects')} objects · {rd.human_bytes(b.get('bytes'))} · check "
                         f"{'ok' if v.get('ok') else 'FAILED: ' + str(v.get('detail'))}",
                         "ok" if v.get("ok", True) else "warn", n)
            elif kind == "restore":
                self.say("   ⛃ " + o.restore(n, q, str(extra.get("target") or "new"), "you", cancel=False), "ok", n)
            elif kind == "provision":
                spec = dict(extra)
                spec.setdefault("conn", conn)
                self.say("   ⎈ " + o.provision(n, spec, "you", cancel=False), "ok", n)
        except PermissionError:
            self.say("   (not run)", "dim", n)
        except (ops.OpsError, k8s.KubeError) as e:
            self.say(f"   ✘ {kind}: {line1(e, 400)}", "err", n)

    # ----- the context of a request
    def focus_text(self, n: int) -> str:
        """[FOCUS]: the cluster this request works on, its namespace and guard, how to write commands."""
        c = self.mem.card(n)
        conn = c.get("conn") if c.get("conn") in self.conns else ""
        if not conn:
            return ("[FOCUS] no cluster yet: give \"conn\", one of " + (" · ".join(self.conns) or "(none: ===a)"))
        cfg = self.conns.get(conn) or {}
        ver = (self.cstate.get(conn) or {}).get("version") or ""
        guard = str(cfg.get("guard") or "normal")
        lines = [f"[FOCUS] this request works on cluster {conn} (context {cfg.get('context') or conn}, kubernetes "
                 f"{ver or '?'}), namespace {cfg.get('namespace') or 'default'}"
                 + (f" ({c['conn_why']})" if c.get("conn_why") else "") + '; "conn" defaults to it.'
                 + (" PROD: every change is asked; be careful." if guard == "prod" else
                    " READ-ONLY: no changes." if guard == "readonly" else ""),
                 f" commands: {ENGINE_GUIDE['kubernetes']}"]
        return "\n".join(lines)

    def context(self, n: int, request: str, limit: int) -> str:
        mem = self.mem
        c = mem.card(n)
        parts: List[list] = []
        parts.append(["conns", "[CLUSTERS] " + (" · ".join(self.conn_line(x) for x in self.conns) or
                                                "none (the user adds one with ===a)")])
        head = (f"[CONTEXT c{n}] \"{c.get('title')}\" · cluster "
                + (f"{c['conn']}" if c.get("conn") else "(none yet: give conn)")
                + f" · created {when(c.get('created'))} · now {utc_now()} (UTC)\ngoal: {clip(c.get('goal'), 600)}")
        parts.append(["head", head])
        parts.append(["focus", self.focus_text(n)])
        pins = []
        for p in c.get("pinned") or []:
            node = (mem.load_schema(p.get("conn")).get("by_id") or {}).get(p.get("id"))
            pins.append(" - " + (self.describe_object(p["conn"], node) if node else f"{p.get('kind')} {p.get('path')} "
                                 f"({p.get('conn')}, gone from the cluster)"))
        if pins:
            parts.append(["pins", "[PINNED] the user picked these\n" + "\n".join(clip(x, 900) for x in pins[:8])])
        pinned_ids = {p.get("id") for p in c.get("pinned") or []}
        named = [sid for sid in self.mentioned(c.get("conn") or "", request + " " + str(c.get("goal") or ""))
                 if sid not in pinned_ids]
        if named:
            by = mem.load_schema(c.get("conn")).get("by_id") or {}
            parts.append(["named", "[RESOURCES] named in the request\n" + "\n".join(
                " - " + clip(self.describe_object(c["conn"], by[sid]), 700) for sid in named if sid in by)])
        objs = list(mem.objects_of(n).keys()) + [mem.obj_gid(sid) for sid in named]
        facts = mem.facts_about(objs, 8)
        facts += [dict(mem.graph.get(ln["gid"]), gid=ln["gid"]) for ln in c.get("links") or []
                  if ln.get("kind") == "fact" and mem.graph.get(ln["gid"])]
        own = [dict(mem.graph.get(g), gid=g) for g in (c.get("facts") or [])[-6:] if mem.graph.get(g)]
        allf, seen = [], set()
        for f in facts + own:
            if f["gid"] not in seen and not f.get("resolved"):
                seen.add(f["gid"])
                allf.append(f)
        if allf:
            parts.append(["facts", "[FACTS] known about these resources, latest first\n" +
                          "\n".join(f" - ({f.get('kind')}) {clip(f.get('text'), 260)}" for f in allf[:10])])
        mags = {int(m): e for m, e in (c.get("magnets") or {}).items() if e.get("state") == "magnet" and mem.exists(int(m))}
        if mags:
            rows = []
            for m, e in sorted(mags.items(), key=lambda kv: -float(kv[1].get("s") or 0)):
                notes = e.get("extract") or []
                rows.append(f" - c{m} \"{clip(mem.card(m).get('title'), 60)}\" (pull {float(e.get('s') or 0):.1f}"
                            + (f"; {clip(e.get('why'), 80)}" if e.get("why") else "") + ")"
                            + (":\n" + "\n".join(f"    · {clip(x, 260)}" for x in notes) if notes else ": not read yet"))
            parts.append(["mag", "[MAGNETS] related contexts pinned to this one, and what they bring\n" + "\n".join(rows)])
        nb = [x for x in mem.neighbours(n, 4 + len(mags)) if x["n"] not in mags][:4]
        if nb:
            rows = []
            for x in nb:
                s = f" - c{x['n']} \"{clip(x['title'], 60)}\" ({', '.join(x['why'])})"
                if x.get("answer"):
                    s += f": {clip(line1(x['answer']), 220)}"
                if x.get("facts"):
                    s += " | " + "; ".join(clip(f, 140) for f in x["facts"])
                if x.get("tools"):
                    s += f" | tools {', '.join(x['tools'])}"
                if x.get("exports"):
                    s += " | files " + ", ".join(f"r{e['r']} {e.get('rows')} rows → {rd.home_path(e.get('path'))}"
                                                for e in x["exports"])
                rows.append(s)
            parts.append(["nb", "[NEIGHBOURS] nearby contexts and what they found\n" + "\n".join(rows)])
        lessons = mem.recall(request, n, k=4, kinds=("fact",))
        ls = [h for h in lessons if (mem.graph.get(h["gid"]).get("kind") == "lesson")]
        if ls:
            parts.append(["lessons", "[LESSONS]\n" + "\n".join(f" - {clip(h['line'], 220)}" for h in ls)])
        tools = mem.tools()
        if tools:
            parts.append(["tools", "[TOOLS] tool name(params): what it does\n" +
                          "\n".join(f" - {t['name']}({', '.join(t.get('params') or [])}): "
                                    f"{clip(t.get('description'), 120)}" for t in tools[:10])])
        inc = mem.incident(c["incident"]) if c.get("incident") else None
        if inc:
            tl = inc.get("timeline") or []
            parts.insert(2, ["incident", f"[INCIDENT i{inc['id']}] sev{inc.get('sev')} · {inc.get('status')} · "
                             f"{inc.get('title')} · target {inc.get('target')}"
                             + (f" (cluster {inc['conn']})" if inc.get("conn") else "")
                             + f" · opened {when(inc.get('opened'))} · signals {inc.get('count') or 1}\n"
                             + (f"detail: {clip(inc.get('detail'), 500)}\n" if inc.get("detail") else "")
                             + "\n".join(f" {str(e.get('ts'))[11:19]} {e.get('kind')}: {clip(e.get('text'), 200)}"
                                         for e in tl[-8:])])
            seen = [x for x in mem.similar_incidents(inc["id"], 4) if x.get("cause") or x.get("lesson")]
            if seen:
                parts.append(["seen", "[SEEN BEFORE] earlier incidents like this one\n" + "\n".join(
                    f" - i{x['id']} {str(x.get('opened'))[:10]} {clip(x.get('title'), 90)}: cause {clip(x.get('cause'), 160)}"
                    + (f"; fix {clip(x.get('fix'), 120)}" if x.get("fix") else "")
                    + (f"; lesson {clip(x.get('lesson'), 160)}" if x.get("lesson") else "") for x in seen)])
        host = self.ops.host_text(c.get("conn") or "", inc)
        if host:
            parts.append(["host", host])
        reqs = (c.get("requests") or [])[:-1][-3:]
        if reqs or c.get("digest"):
            parts.append(["hist", "[HISTORY] earlier in this context\n"
                          + (f"({int(c.get('archived') or 0)} older requests archived; history searches them) digest:\n"
                             f"{clip(c.get('digest'), 1200)}\n" if c.get("digest") else "") + "\n".join(
                f" » {clip(r.get('text'), 200)} → {clip(line1(r.get('answer') or '(no answer)'), 300)}" for r in reqs)])
        res = mem.results(n)[-5:]
        if res:
            parts.append(["results", "[RESULTS] latest here (the user sees them in DATA)\n" + "\n".join(
                f" - r{r.get('id')} {r.get('what')} on {r.get('conn')}"
                + (f" {len(r.get('rows') or [])} rows" if r.get("kind") in ("rows", "docs") else "")
                + (f" {len(r.get('lines') or [])} log lines" if r.get("kind") == "logs" else "")
                + (f" p50 {rd.fmt_ms(r.get('p50'))}" if r.get("kind") == "bench" else "")
                + (f": {clip(line1(r.get('query')), 140)}" if r.get("query") else "") for r in res)])
        exps = (c.get("exports") or [])[-4:]
        if exps:
            parts.append(["exports", "[EXPORTS] whole results written to files here\n" + "\n".join(
                f" - r{x.get('r')} {x.get('rows')} {rd.export_unit(x.get('format'))} {x.get('format')} {rd.human_bytes(x.get('bytes'))}"
                + ("" if x.get("complete") else f" (partial: {x.get('note') or '?'})")
                + f" → {rd.home_path(x.get('path'))}: {clip(line1(x.get('q')), 120)}" for x in exps)])
        if c.get("next") and reqs:
            parts.append(["next", f"[NEXT] prepared last time: {c['next']}"])
        parts.append(["req", "[REQUEST] the user's words\n" + clip(request, 2500)])
        text = "\n\n".join(p[1] for p in parts)
        # least needed first: the resources the request names go late (what it is about), the facts last
        for drop in ("lessons", "exports", "tools", "results", "seen", "nb", "host", "mag", "named", "hist", "facts"):
            if len(text) <= limit:
                break
            parts = [p for p in parts if p[0] != drop]
            text = "\n\n".join(p[1] for p in parts)
        if len(text) > limit:
            text = text[: max(500, limit - 2600)] + " …(cut)\n\n" + parts[-1][1][:2500]
        return text
