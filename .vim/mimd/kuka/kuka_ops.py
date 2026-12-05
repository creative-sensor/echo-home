#!/usr/bin/env python
"""
kuka's operator side: it watches the clusters and keeps them well (the agent's status / logs / backup / restore /
provision / incident actions and the user's === commands come here).

  monitor   every --monitor seconds, each WATCHED cluster (clusters.yaml watch: true; ===mon + / - <cluster>):
            /readyz, the nodes (Ready, pressure, cordoned), the pods (what is not well), the workloads (ready <
            desired), services without endpoints, PVCs Pending, Jobs failed, the latest Warning events, usage
            (metrics-server: nodes cpu / mem, pods' memory against their limits) → snap / series; what breaks
            becomes a SIGNAL
  incidents a signal opens an INCIDENT (one per key while open: the outages of one workload, node or API share one
            incident, their kinds accumulate), with its own context and the evidence already in DATA (describe, the
            logs — the previous container's too —, the events), SEEN BEFORE (earlier incidents on it or of its
            kind). Signals are edge-triggered: a problem raises when it appears, not at every look (what was present
            at the last look is kept in ops/active.json across restarts); an incident is mitigated when its signal
            is gone for 2 looks
  logs      a pod's, or a workload's pods' (by its selector), logs: all containers, --prefix, timestamps, grep
  backup    namespaces' manifests as one multi-doc YAML (status, uid, resourceVersion, managedFields, last-applied,
            clusterIP, volumeName … stripped so it applies again; Secrets only when asked; mode 600), sha256, read
            back and counted
  restore   into new namespaces <ns>-r<b> (a write: asked) or over the same ones (danger: asked every time)
  provision an image → a Deployment (requests / limits, a tcp readiness probe on its port) + a Service, applied;
            or a chart repo/chart → helm install --create-namespace

Incident targets are resource-tree ids (<cluster>/<kind>/<ns>/<name>, <cluster>/node/<name>) or conn:<cluster>.
Signal kinds: api notready crashloop oom imagepull config evicted pending unavailable (outages: one incident per
target) · pressure restarts memlimit endpoints pvc jobfailed (one incident per target and kind).
"""
import collections
import hashlib
import json
import os
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import kuka_k8s as k8s
import kuka_render as rd
from kuka_graph import clip, line1, utc_now, when

log_level = rd.log_level     # callers colour log lines with ops.log_level


class OpsError(Exception):
    pass


CMD_FORMATS = ("raw", "csv", "jsonl")      # a command's output to a file (k8s.export)
OUTAGE = ("api", "notready", "crashloop", "oom", "imagepull", "config", "evicted", "pending", "unavailable")
SIGNAL_KINDS = OUTAGE + ("pressure", "restarts", "memlimit", "endpoints", "pvc", "jobfailed")
WAITING_IMAGE = ("ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull")
WAITING_CONFIG = ("CreateContainerConfigError", "CreateContainerError", "RunContainerError")
SERIES_LEN = 60
DNS = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def oid(conn: str, kind: str, ns: str, name: str) -> str:
    """A resource-tree id (the same as kuka_core.oid): <cluster>/<kind>/<ns>/<name> or <cluster>/<kind>/<name>."""
    return f"{conn}/{kind}/{ns}/{name}" if ns else f"{conn}/{kind}/{name}"


# ---------------------------------------------------------------- small helpers
def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def sha(s: str) -> str:
    return hashlib.sha1(str(s).encode()).hexdigest()[:8]


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def size_of(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def iso_ts(s) -> float:
    return k8s.ts_epoch(s)


def parse_every(v) -> float:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", str(v or ""))
    if not m:
        return 0.0
    return float(m.group(1)) * {"": 3600, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def spark(xs) -> str:
    vals = [x for x in xs if isinstance(x, (int, float))]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    out = []
    for x in list(xs)[-16:]:
        if not isinstance(x, (int, float)):
            out.append("·")
            continue
        k = 0 if hi <= lo else int((x - lo) / (hi - lo) * 7)
        out.append("▁▂▃▄▅▆▇█"[max(0, min(7, k))])
    return "".join(out)


def pct(a, b) -> Optional[float]:
    return round(100.0 * float(a) / float(b), 1) if b else None


class _Secs(float):
    """The monitor's period: a number (o.interval > 0) that may also be called (o.interval())."""

    def __call__(self) -> float:
        return float(self)


class _Wake(threading.Event):
    """Wakes the monitor: o.wake() or o.wake.set()."""

    def __call__(self):
        self.set()


# ---------------------------------------------------------------- manifests: backup and restore
BACKUP_KINDS = ("deployment", "statefulset", "daemonset", "cronjob", "job", "service", "ingress", "configmap",
                "secret", "pvc", "serviceaccount", "role", "rolebinding", "hpa", "networkpolicy", "pdb",
                "resourcequota", "limitrange")
DROP_ANN = re.compile(r"^(kubectl\.kubernetes\.io/last-applied-configuration|deployment\.kubernetes\.io/revision|"
                      r"pv\.kubernetes\.io/|volume\.beta\.kubernetes\.io/|volume\.kubernetes\.io/|"
                      r"control-plane\.alpha\.kubernetes\.io/|kubernetes\.io/service-account\.uid|"
                      r"endpoints\.kubernetes\.io/|batch\.kubernetes\.io/job-tracking)")
DROP_LABEL = re.compile(r"^(controller-uid|batch\.kubernetes\.io/controller-uid|job-name|batch\.kubernetes\.io/job-name|"
                        r"pod-template-hash)$")


def strip_obj(o: dict) -> dict:
    """An object as a manifest that applies again: no status, no server-set metadata, no cluster-assigned fields."""
    o = json.loads(json.dumps(o))
    o.pop("status", None)
    md = o.get("metadata") or {}
    for k in ("uid", "resourceVersion", "generation", "creationTimestamp", "managedFields", "selfLink",
              "ownerReferences", "finalizers", "deletionTimestamp", "deletionGracePeriodSeconds"):
        md.pop(k, None)
    ann = {k: v for k, v in (md.get("annotations") or {}).items() if not DROP_ANN.match(k)}
    if ann:
        md["annotations"] = ann
    else:
        md.pop("annotations", None)
    kind = k8s.kind_of(o.get("kind"))
    sp = o.get("spec") or {}
    if kind == "service":
        for k in ("clusterIP", "clusterIPs", "healthCheckNodePort"):
            sp.pop(k, None)
    elif kind == "pvc":
        sp.pop("volumeName", None)
    elif kind == "job":
        sp.pop("selector", None)
        sp.pop("manualSelector", None)
        tl = ((sp.get("template") or {}).get("metadata") or {}).get("labels") or {}
        for k in list(tl):
            if DROP_LABEL.match(k):
                tl.pop(k)
        if isinstance(md.get("labels"), dict):
            md["labels"] = {k: v for k, v in md["labels"].items() if not DROP_LABEL.match(k)}
            if not md["labels"]:
                md.pop("labels")
    elif kind == "serviceaccount":
        o.pop("secrets", None)
    for path in (("spec", "template", "metadata"), ("spec", "jobTemplate", "spec", "template", "metadata")):
        x = o
        for p in path:
            x = x.get(p) if isinstance(x, dict) else None
        if isinstance(x, dict):
            x.pop("creationTimestamp", None)
    return o


def skip_backup(o: dict) -> str:
    """Why an object is not backed up ('' when it is): owned by another, made by the cluster itself."""
    md = o.get("metadata") or {}
    kind = k8s.kind_of(o.get("kind"))
    if md.get("ownerReferences"):
        return "owned"
    if kind == "configmap" and md.get("name") in ("kube-root-ca.crt",):
        return "cluster-made"
    if kind == "serviceaccount" and md.get("name") == "default":
        return "cluster-made"
    if kind == "secret" and str(o.get("type") or "") == "kubernetes.io/service-account-token":
        return "cluster-made"
    if kind == "service" and md.get("name") == "kubernetes" and md.get("namespace") == "default":
        return "cluster-made"
    return ""


def yaml_docs(docs: List[dict]) -> str:
    import yaml
    return "".join("---\n" + yaml.safe_dump(d, sort_keys=False, default_flow_style=False, allow_unicode=True)
                   for d in docs)


def read_docs(path: str) -> List[dict]:
    import yaml
    with open(path, encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if isinstance(d, dict)]


# ---------------------------------------------------------------- the operator
class Ops:
    """The monitor thread, and the status / logs / backup / restore / provision / incident actions."""

    def __init__(self, agent):
        self.agent = agent
        self.mem = agent.mem
        self.args = agent.args
        self.lock = threading.RLock()
        self.tick_lock = threading.Lock()
        self.snap: Dict[str, dict] = {}
        self.series: Dict[str, Dict[str, list]] = {}
        self.mon: Dict[str, k8s.Cluster] = {}
        self.fails: Dict[str, int] = collections.Counter()       # cluster -> readyz failures in a row
        self.down_looks: Dict[str, int] = collections.Counter()  # workload / service id -> looks it was short
        self.restarts: Dict[str, Dict[str, int]] = {}            # cluster -> ns/pod -> restarts at the last look
        self.active: Dict[str, List[str]] = self.load_active()   # cluster -> incident keys present at the last look
        self.quiet: Dict[int, int] = collections.Counter()
        self.version = 0
        self.ticks = 0
        self.stop_ev = threading.Event()
        self.wake = _Wake()
        self.thread: Optional[threading.Thread] = None
        self.busy_backup: set = set()
        self.on_change: Callable = lambda: None
        self.on_alert: Callable = lambda text, c=None: None

    # ----- helpers
    def say(self, text: str, col: str = "plain", c=None):
        """A line in context c's console (None: the KUKA pane only, not kept)."""
        self.agent.say(text, col, c if c else 0)

    @property
    def interval(self) -> _Secs:
        return _Secs(float(getattr(self.args, "monitor", 30) or 0))

    def arg(self, name: str, default):
        v = getattr(self.args, name, None)
        return default if v is None else v

    def watched(self) -> List[str]:
        return [name for name, cfg in self.agent.conns.items() if (cfg or {}).get("watch")]

    def set_watch(self, name: str, on: bool) -> str:
        """===mon + / - <cluster>: the monitor looks at it (clusters.yaml watch, saved through agent.add_conn)."""
        if name not in self.agent.conns:
            raise OpsError(f"no cluster {name!r} (clusters: {', '.join(self.agent.conns) or 'none'})")
        cfg = dict(self.agent.conns[name])
        cfg["watch"] = bool(on)
        self.agent.add_conn(name, cfg)
        self.mon.pop(name, None)
        if not on:
            with self.lock:
                self.snap.pop(name, None)
        self.wake.set()
        self.on_change()
        return f"{name}: {'watched' if on else 'no longer watched'} by the monitor"

    def mon_adapter(self, name: str) -> k8s.Cluster:
        """The monitor's own adapter (short timeouts; the agent's stays free for its work)."""
        cfg = self.agent.conns.get(name) or {}
        if cfg.get("minikube") and not cfg.get("kubeconfig"):
            cfg = dict(cfg, kubeconfig=os.path.join(self.mem.home, "kube", f"{cfg['minikube']}.kubeconfig"))
        a = self.mon.get(name)
        if a is None or a.cfg != cfg:
            a = k8s.Cluster(name, cfg, timeout=float(min(float(self.arg("timeout", 30) or 30), 20.0)), fetch=50)
            a.can_start = False     # the monitor never starts a stopped minikube (the user's use of it does)
            self.mon[name] = a
        return a

    def conn_for(self, n: Optional[int], conn: str = "") -> str:
        conn = str(conn or "").strip()
        if conn and conn in self.agent.conns:
            return conn
        if conn:
            raise OpsError(f"no cluster {conn!r} (clusters: {', '.join(self.agent.conns) or 'none'})")
        c = (self.mem.card(n) if n and self.mem.exists(n) else {}).get("conn") or ""
        if c in self.agent.conns:
            return c
        w = self.watched()
        if len(w) == 1:
            return w[0]
        if len(self.agent.conns) == 1:
            return next(iter(self.agent.conns))
        raise OpsError(f"which cluster? ({', '.join(self.agent.conns) or 'none'})")

    def active_path(self) -> str:
        return os.path.join(self.mem.home, "ops", "active.json")

    def load_active(self) -> Dict[str, List[str]]:
        try:
            with open(self.active_path(), encoding="utf-8") as f:
                d = json.load(f)
            return {str(k): list(v) for k, v in (d or {}).items()}
        except (OSError, ValueError):
            return {}

    def save_active(self):
        try:
            p = self.active_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.active, f)
            os.replace(p + ".tmp", p)
        except OSError:
            pass

    @staticmethod
    def label(target: str) -> str:
        """kukat/deployment/shop/web → deployment shop/web · conn:kukat → cluster kukat."""
        if target.startswith("conn:"):
            return f"cluster {target[5:]}"
        parts = target.split("/")
        return f"{parts[1]} {'/'.join(parts[2:])}" if len(parts) >= 3 else target

    # ----- the [MONITOR] block and lines
    def cluster_line(self, conn: str) -> str:
        """One cluster as the monitor last saw it."""
        s = self.snap.get(conn)
        cfg = self.agent.conns.get(conn) or {}
        if not s:
            st = self.agent.cstate.get(conn) or {}
            return (f"cluster {conn}: " + ("not watched" if not cfg.get("watch") else "not looked at yet") +
                    (f" · {st.get('status')}" if st.get("status") else "") +
                    (f" · {st.get('version')}" if st.get("version") else ""))
        if not s.get("up"):
            return f"cluster {conn}: API DOWN ({clip(s.get('error'), 120)}) · seen {when(s.get('ts'))}"
        nodes = s.get("nodes") or []
        p = s.get("pods") or {}
        bits = [f"cluster {conn}: api ok {rd.fmt_ms(s.get('ms'))} · {s.get('version') or '?'}",
                f"nodes {sum(1 for x in nodes if x.get('ready'))}/{len(nodes)} ready" +
                "".join(f" · node {x['name']} NOT READY" for x in nodes if not x.get("ready"))[:200],
                f"pods {p.get('running', 0)}/{p.get('total', 0)} running"]
        bad = [x for x in nodes if x.get("pressure")]
        if bad:
            bits.append("pressure: " + ", ".join(f"{x['name']} {'/'.join(x['pressure'])}" for x in bad[:3]))
        if s.get("cpu_pct") is not None:
            bits.append(f"cpu {s['cpu_pct']:.0f}% mem {s.get('mem_pct') or 0:.0f}% of allocatable")
        if p.get("not_well"):
            bits.append(f"{p['not_well']} pods not well")
        return " · ".join(bits)

    def host_text(self, conn: str = "", inc: Optional[dict] = None, limit: int = 6) -> str:
        """[MONITOR] for a prompt: what the monitor sees on the context's cluster (then the other watched ones): the
        API, nodes not ready, pods not well, workloads short of replicas, the latest warnings; the open incidents."""
        names = [x for x in [conn, (inc or {}).get("conn") or ""] if x]
        for x in self.watched():
            if x not in names:
                names.append(x)
        lines = []
        for name in names[:3]:
            if name not in self.agent.conns:
                continue
            lines.append(" - " + self.cluster_line(name))
            s = self.snap.get(name) or {}
            if not s.get("up"):
                continue
            for x in (s.get("problems") or [])[:limit]:
                lines.append(f"   not well: {x['ns']}/{x['name']} {x['problem']}" +
                             (f" ↻{x['restarts']}" if x.get("restarts") else "") +
                             (f" ({x['owner']})" if x.get("owner") else "") +
                             (f" on {x['node']}" if x.get("node") else ""))
            if len(s.get("problems") or []) > limit:
                lines.append(f"   … {len(s['problems']) - limit} more (stats problems)")
            for w in (s.get("workloads_down") or [])[:4]:
                lines.append(f"   short: {w['kind']} {w['ns']}/{w['name']} {w['ready']}/{w['desired']} ready")
            for e in (s.get("events") or [])[:4]:
                lines.append(f"   warning {e['ns']} {e['object']} {e['reason']}: {clip(e.get('message'), 120)}" +
                             (f" ×{e['count']}" if (e.get("count") or 1) > 1 else ""))
        incs = self.mem.incidents(("open", "investigating", "mitigated"))
        if incs:
            lines.append(" incidents: " + "; ".join(f"i{x['id']} sev{x['sev']} {x['status']} {clip(x['title'], 70)}"
                                                    for x in incs[-5:]))
        if not lines:
            return ""
        seen = max((str(self.snap[x].get("ts") or "") for x in names if x in self.snap), default="")
        return "[MONITOR] the clusters as the monitor sees them" + (f" (seen {when(seen)})" if seen else "") + \
            "\n" + "\n".join(lines)

    # ----- the monitor
    def start(self):
        """The monitor thread (once; --monitor 0 / ===mon off pauses it)."""
        if self.thread is None and self.interval > 0:
            self.thread = threading.Thread(target=self.loop, daemon=True, name="kuka-monitor")
            self.thread.start()

    def stop(self):
        self.stop_ev.set()
        self.wake.set()

    def refresh(self):
        """Look again now: in the monitor's thread, or (monitor off) in a thread of its own."""
        if self.thread is not None and self.thread.is_alive():
            self.wake.set()
        else:
            threading.Thread(target=self._tick_safe, daemon=True, name="kuka-look").start()

    def _tick_safe(self):
        try:
            self.tick()
        except Exception as e:  # noqa: BLE001
            self.say(f"⚠ monitor: {type(e).__name__}: {line1(e, 200)}", "warn", None)

    def loop(self):
        time.sleep(1.0)
        while not self.stop_ev.is_set():
            t0 = time.time()
            try:
                if self.interval > 0:
                    self.tick()
            except Exception as e:  # noqa: BLE001 — the monitor keeps going
                self.say(f"⚠ monitor: {type(e).__name__}: {line1(e, 200)}", "warn", None)
            wait = max(1.0, self.interval - (time.time() - t0)) if self.interval > 0 else 30.0
            self.wake.wait(wait)
            self.wake.clear()

    def tick(self):
        """One look at every watched cluster: snap, series, signals → incidents, what cleared, due backups."""
        with self.tick_lock:
            names = self.watched()
            with self.lock:
                for x in list(self.snap):
                    if x not in names:
                        self.snap.pop(x, None)
            looks: Dict[str, Tuple[dict, List[dict]]] = {}
            for name in names:
                try:
                    looks[name] = self.look(name)
                except Exception as e:  # noqa: BLE001 — one cluster's trouble does not stop the others
                    looks[name] = ({"cluster": name, "ts": utc_now(), "up": False, "error": f"{type(e).__name__}: "
                                    f"{line1(e, 200)}", "version": "", "ms": None, "nodes": [], "pods": {},
                                    "problems": [], "workloads_down": [], "events": [], "metrics": False,
                                    "cpu_pct": None, "mem_pct": None}, [])
            for name, (s, sigs) in looks.items():
                with self.lock:
                    self.snap[name] = s
                    ser = self.series.setdefault(name, {"cpu": [], "mem": [], "problems": []})
                    for k, v in (("cpu", s.get("cpu_pct")), ("mem", s.get("mem_pct")),
                                 ("problems", len(s.get("problems") or []) if s.get("up") else None)):
                        ser[k] = (ser[k] + [v])[-SERIES_LEN:]
                prev = set(self.active.get(name) or [])
                keys: List[str] = []
                for sig in sigs:
                    key = self.key_of(sig)
                    if key not in keys:
                        keys.append(key)
                    if key not in prev:
                        self.raise_signal(sig)
                if s.get("up"):
                    self.active[name] = keys
                elif keys:      # blind but for the API: keep what was active, add the API's
                    self.active[name] = sorted(prev | set(keys))
            self.save_active()
            self.mem.metrics({"clusters": {n: {"up": s.get("up"), "ms": s.get("ms"),
                                               "nodes_ready": sum(1 for x in s.get("nodes") or [] if x.get("ready")),
                                               "nodes": len(s.get("nodes") or []),
                                               "pods": (s.get("pods") or {}).get("total"),
                                               "not_well": (s.get("pods") or {}).get("not_well"),
                                               "cpu": s.get("cpu_pct"), "mem": s.get("mem_pct")}
                                           for n, (s, _) in looks.items()}})
            self.clear()
            self.due_backups()
            self.ticks += 1
            self.version += 1
        self.on_change()

    def fetch(self, a: k8s.Cluster) -> Tuple[Dict[str, List[dict]], List[str]]:
        """What a look needs, in one kubectl call when the cluster allows it (else kind by kind)."""
        kinds = ("nodes", "pods", "deployments.apps", "statefulsets.apps", "daemonsets.apps", "persistentvolumeclaims",
                 "jobs.batch", "services", "endpointslices.discovery.k8s.io")
        by: Dict[str, List[dict]] = {}
        missed = []
        t = max(float(a.timeout), 30.0)
        try:
            d = a.kjson(["get", ",".join(kinds), "-A"], timeout=t)
            for it in d.get("items") or []:
                by.setdefault(k8s.kind_of(it.get("kind")), []).append(it)
        except k8s.KubeError:
            for r in kinds:
                try:
                    by[k8s.kind_of(r)] = a.kjson(["get", r, "-A"], timeout=t).get("items") or []
                except k8s.KubeError as e:
                    missed.append(f"{r.split('.')[0]} ({clip(str(e), 60)})")
        try:
            by["event"] = a.kjson(["get", "events", "-A", "--field-selector", "type=Warning"], timeout=t).get(
                "items") or []
        except k8s.KubeError:
            by["event"] = []
        return by, missed

    def look(self, name: str) -> Tuple[dict, List[dict]]:
        """(snap, signals) of one cluster now."""
        a = self.mon_adapter(name)
        s = {"cluster": name, "ts": utc_now(), "up": False, "error": "", "version": "", "ms": None, "nodes": [],
             "pods": {"total": 0, "running": 0, "pending": 0, "failed": 0, "not_well": 0}, "problems": [],
             "workloads_down": [], "events": [], "metrics": False, "cpu_pct": None, "mem_pct": None}
        sigs: List[dict] = []
        t0 = time.perf_counter()
        try:
            a.ping()
            s["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            s["up"] = True
            self.fails[name] = 0
            try:
                s["version"] = a.connect()
            except k8s.KubeError:
                s["version"] = a.version
        except k8s.KubeError as e:
            s["error"] = line1(e, 300)
            if a.mk and a.mk_state in ("exited", "created", "stopped", "paused", "dead"):
                s["stopped"] = True      # minikube stopped on purpose: no incident (it starts when it is used)
                self.fails[name] = 0
                return s, sigs
            self.fails[name] += 1
            if self.fails[name] >= 2:
                sigs.append({"kind": "api", "sev": 1, "target": f"conn:{name}", "conn": name,
                             "title": f"the API of {name} does not answer", "detail": s["error"]})
            return s, sigs
        by, missed = self.fetch(a)
        if missed:
            s["error"] = "no access: " + ", ".join(missed)[:200]
        now = time.time()
        tn = a.top("nodes") if a.metrics is not False else None
        tp = a.top("pods") if tn is not None else None
        s["metrics"] = tn is not None
        self.look_nodes(name, by, tn, s, sigs)
        self.look_pods(name, by, tp, now, s, sigs)
        self.look_workloads(name, by, now, s, sigs)
        evs = []
        for e in by.get("event") or []:
            if e.get("type") != "Warning":
                continue
            io_ = e.get("involvedObject") or e.get("regarding") or {}
            last = e.get("lastTimestamp") or e.get("eventTime") or (e.get("metadata") or {}).get("creationTimestamp")
            evs.append({"ts": last or "", "ns": io_.get("namespace") or (e.get("metadata") or {}).get("namespace") or "",
                        "object": f"{k8s.kind_of(io_.get('kind'))}/{io_.get('name')}", "reason": e.get("reason") or "",
                        "message": clip(re.sub(r"\s+", " ", str(e.get("message") or e.get("note") or "")), 300),
                        "count": e.get("count") or 1})
        evs.sort(key=lambda x: str(x["ts"]), reverse=True)
        s["events"] = evs[:20]
        return s, self.order(sigs)

    def look_nodes(self, name: str, by: dict, tn: Optional[dict], s: dict, sigs: List[dict]):
        cpu_used = cpu_all = mem_used = mem_all = 0.0
        for n in (k8s.node_row(x) for x in by.get("node") or []):
            u = (tn or {}).get(n["name"])
            nid = oid(name, "node", "", n["name"])
            s["nodes"].append({"name": n["name"], "ready": n["ready"], "roles": n["roles"], "pressure": n["pressure"],
                               "unschedulable": n["unschedulable"],
                               "cpu_pct": pct(u[0], n["cpu_alloc_m"]) if u else None,
                               "mem_pct": pct(u[1], n["mem_alloc"]) if u else None})
            if u:
                cpu_used, mem_used = cpu_used + u[0], mem_used + u[1]
                cpu_all, mem_all = cpu_all + n["cpu_alloc_m"], mem_all + n["mem_alloc"]
            if not n["ready"]:
                sigs.append({"kind": "notready", "sev": 1, "target": nid, "conn": name,
                             "title": f"node {n['name']} is NOT READY ({n['ready_reason'] or '?'})",
                             "detail": f"since {n['ready_since']}" if n["ready_since"] else ""})
            if n["pressure"]:
                sigs.append({"kind": "pressure", "sev": 2, "target": nid, "conn": name,
                             "title": f"node {n['name']}: {', '.join(n['pressure'])}", "detail": ""})
        if tn is not None and cpu_all:
            s["cpu_pct"], s["mem_pct"] = pct(cpu_used, cpu_all), pct(mem_used, mem_all)

    def look_pods(self, name: str, by: dict, tp: Optional[dict], now: float, s: dict, sigs: List[dict]):
        pend_after = float(self.arg("pending_alert", 300) or 300)
        mem_alert = float(self.arg("mem_alert", 90) or 90)
        rs_alert = int(self.arg("restart_alert", 3) or 3)
        old_rs = self.restarts.get(name)
        new_rs: Dict[str, int] = {}
        pc = s["pods"]
        for p in (k8s.pod_row(x, now) for x in by.get("pod") or []):
            pc["total"] += 1
            pc["running"] += p["phase"] == "Running"
            pc["pending"] += p["phase"] == "Pending"
            pc["failed"] += p["phase"] == "Failed"
            key = f"{p['ns']}/{p['name']}"
            new_rs[key] = p["restarts"]
            why = k8s.pod_problem(p)
            if why == "Terminating" and now - k8s.ts_epoch(p["created"]) < 600:
                why = ""
            target = self.target_of_pod(name, p)
            psigs = self.pod_signals(name, p, why, target, now, pend_after)
            if old_rs is not None and key in old_rs and p["restarts"] - old_rs[key] >= rs_alert and \
                    not any(x["kind"] in ("crashloop", "oom") for x in psigs):
                psigs.append({"kind": "restarts", "sev": 3, "target": target, "conn": name, "pod": key,
                              "title": f"{self.label(target)}: pod {p['name']} restarted "
                                       f"{p['restarts'] - old_rs[key]}× since the last look",
                              "detail": f"last: {p['last_reason'] or '?'} exit {p['exit_code']}"})
            u = (tp or {}).get(key)
            if u and p["mem_lim"] and 100.0 * u[1] / p["mem_lim"] >= mem_alert:
                psigs.append({"kind": "memlimit", "sev": 3, "target": target, "conn": name, "pod": key,
                              "title": f"{self.label(target)}: pod {p['name']} uses "
                                       f"{100.0 * u[1] / p['mem_lim']:.0f}% of its memory limit",
                              "detail": f"{k8s.human_bytes(u[1])} of {k8s.human_bytes(p['mem_lim'])}"})
            sigs += psigs
            if why:
                pc["not_well"] += 1
                s["problems"].append({"ns": p["ns"], "name": p["name"], "problem": why, "restarts": p["restarts"],
                                      "owner": p["owner"], "node": p["node"], "age": p["age"],
                                      "reason": p["reason"], "last_reason": p["last_reason"],
                                      "exit_code": p["exit_code"], "message": clip(p["message"], 200),
                                      "target": target})
        self.restarts[name] = new_rs
        s["problems"].sort(key=lambda x: (0 if re.search(r"CrashLoop|OOM|Err|Fail|BackOff|Evicted", x["problem"])
                                          else 1, x["ns"], x["name"]))

    def look_workloads(self, name: str, by: dict, now: float, s: dict, sigs: List[dict]):
        pend_after = float(self.arg("pending_alert", 300) or 300)
        seen_down = set()
        prev = set(self.active.get(name) or [])     # active at the last look (also before a restart): goes on now
        for kind in ("deployment", "statefulset", "daemonset"):      # short of replicas, 2 looks in a row
            for o in by.get(kind) or []:
                w = k8s.workload_row(kind, o)
                wid = oid(name, kind, w["ns"], w["name"])
                desired = int(w.get("desired") or 0)
                if desired <= 0 or w.get("paused") or int(w.get("ready") or 0) >= desired:
                    continue
                s["workloads_down"].append({"ns": w["ns"], "kind": kind, "name": w["name"], "ready": w["ready"],
                                            "desired": desired})
                seen_down.add(wid)
                self.down_looks[wid] += 1
                if self.down_looks[wid] >= 2 or wid in prev:
                    sigs.append({"kind": "unavailable", "sev": 2, "target": wid, "conn": name,
                                 "title": f"{kind} {w['ns']}/{w['name']}: {w['ready']}/{desired} ready" +
                                 (" — down" if not w["ready"] else ""),
                                 "detail": "; ".join(f"{t}: {x.get('reason')} {x.get('message')}" for t, x in
                                                     w["conditions"].items() if x.get("status") != "True")[:400]})
        eps = k8s.endpoint_counts(by.get("endpointslice") or []) if "endpointslice" in by else None
        for o in by.get("service") or [] if eps is not None else []:     # a selector, no ready endpoint, 2 looks
            sv = k8s.svc_row(o, eps)
            if not sv["selector"] or sv["type"] == "ExternalName" or (sv["ep_ready"] or 0) > 0:
                continue
            sid = oid(name, "service", sv["ns"], sv["name"])
            seen_down.add(sid)
            self.down_looks[sid] += 1
            if self.down_looks[sid] >= 2 or f"{sid}:endpoints" in prev:
                sigs.append({"kind": "endpoints", "sev": 3, "target": sid, "conn": name,
                             "title": f"service {sv['ns']}/{sv['name']} has no ready endpoint (selector "
                                      f"{','.join(f'{k}={v}' for k, v in sv['selector'].items())})",
                             "detail": f"{sv['ep_not_ready'] or 0} not ready"})
        for x in [x for x in self.down_looks if x.startswith(name + "/") and x not in seen_down]:
            self.down_looks.pop(x, None)
        for o in by.get("pvc") or []:
            md, st = o.get("metadata") or {}, o.get("status") or {}
            if st.get("phase") == "Pending" and now - k8s.ts_epoch(md.get("creationTimestamp")) >= pend_after:
                sigs.append({"kind": "pvc", "sev": 3, "target": oid(name, "pvc", md.get("namespace"), md.get("name")),
                             "conn": name, "title": f"pvc {md.get('namespace')}/{md.get('name')} is Pending for "
                                                    f"{k8s.age(md.get('creationTimestamp'))}", "detail": ""})
        for o in by.get("job") or []:
            w = k8s.workload_row("job", o)
            if not w.get("job_failed"):
                continue
            fc = w["conditions"].get("Failed") or {}
            if fc.get("since") and now - k8s.ts_epoch(fc["since"]) > 3600:
                continue       # an old failure: not news
            owner = w.get("owner") or ""
            target = oid(name, "cronjob", w["ns"], owner.split("/", 1)[1]) if owner.startswith("cronjob/") else \
                oid(name, "job", w["ns"], w["name"])
            sigs.append({"kind": "jobfailed", "sev": 3, "target": target, "conn": name,
                         "title": f"job {w['ns']}/{w['name']} failed ({fc.get('reason') or '?'})",
                         "detail": clip(fc.get("message"), 300)})

    @staticmethod
    def order(sigs: List[dict]) -> List[dict]:
        """The most telling signal of a target first (its title becomes the incident's)."""
        rank = {k: i for i, k in enumerate(("api", "notready", "oom", "crashloop", "imagepull", "config", "evicted",
                                            "pending", "unavailable", "pressure", "memlimit", "restarts", "endpoints",
                                            "pvc", "jobfailed"))}
        return sorted(sigs, key=lambda x: rank.get(x["kind"], 99))

    def target_of_pod(self, name: str, p: dict) -> str:
        """The tree id an incident about a pod is ON: its owning workload, else the pod."""
        kind, _, nm = (p.get("owner") or "").partition("/")
        if kind in ("deployment", "statefulset", "daemonset", "cronjob", "job") and nm:
            return oid(name, kind, p["ns"], nm)
        return oid(name, "pod", p["ns"], p["name"])

    def pod_signals(self, name: str, p: dict, why: str, target: str, now: float, pend_after: float) -> List[dict]:
        out = []
        reason, last = (p.get("reason") or "").replace("Init:", ""), p.get("last_reason") or ""
        lab = self.label(target)
        base = {"target": target, "conn": name, "pod": f"{p['ns']}/{p['name']}"}
        detail = (f"pod {p['name']}: {p['status']} · ready {p['ready']} · restarts {p['restarts']}" +
                  (f" · last {last} exit {p['exit_code']} at {p['last_at']}" if last else "") +
                  (f" · {p['message']}" if p.get("message") else ""))
        since_last = now - k8s.ts_epoch(p["last_at"]) if p.get("last_at") else 1e9
        if reason == "OOMKilled" or (last == "OOMKilled" and since_last < 3600):
            out.append(dict(base, kind="oom", sev=2, title=f"{lab}: out of memory (OOMKilled, pod {p['name']})",
                            detail=detail))
        # flapping between two crashes (Running for a moment): restarted often and just now — one restart a while
        # ago that came back well is not a crash loop
        flapping = why.startswith("restarted") and last not in ("OOMKilled", "Completed") and since_last < 600 and \
            p["restarts"] >= int(self.arg("restart_alert", 3) or 3)
        if reason == "CrashLoopBackOff" or (reason == "Error" and p["restarts"]) or flapping:
            out.append(dict(base, kind="crashloop", sev=2,
                            title=f"{lab}: CrashLoopBackOff (pod {p['name']} ↻{p['restarts']}" +
                            (f", exit {p['exit_code']}" if p["exit_code"] not in (None, 0) else "") + ")",
                            detail=detail))
        if reason in WAITING_IMAGE:
            out.append(dict(base, kind="imagepull", sev=2, title=f"{lab}: {reason} ({', '.join(p['images'])})",
                            detail=detail))
        if reason in WAITING_CONFIG:
            out.append(dict(base, kind="config", sev=2, title=f"{lab}: {reason}", detail=detail))
        if p["status"] == "Evicted" or reason == "Evicted":
            out.append(dict(base, kind="evicted", sev=3, title=f"{lab}: pod {p['name']} was evicted", detail=detail))
        if p["phase"] == "Pending" and not out and now - k8s.ts_epoch(p["created"]) >= pend_after:
            out.append(dict(base, kind="pending", sev=3, title=f"{lab}: pod {p['name']} Pending for {p['age']} "
                                                                f"({p.get('reason') or 'not scheduled'})",
                            detail=detail))
        return out

    @staticmethod
    def key_of(sig: dict) -> str:
        """The outages of one target share one incident; the other kinds have one each."""
        return sig["target"] if sig["kind"] in OUTAGE else f"{sig['target']}:{sig['kind']}"

    def raise_signal(self, sig: dict):
        key = self.key_of(sig)
        inc, state = self.mem.open_incident(key, sig["title"], sig["sev"], sig["target"], sig["kind"],
                                            sig.get("conn") or "", sig.get("detail") or "")
        self.quiet.pop(inc["id"], None)
        if state == "same":
            return
        if state == "again":
            self.mem.audit(who="monitor", op="incident", target=sig["target"], conn=sig.get("conn") or "",
                           text=f"i{inc['id']} reopened: {sig['title']}", level="info", ok=True)
            n = inc.get("context")
            self.say(f" ⚠ i{inc['id']} AGAIN · {sig['title']} · {when(utc_now())} ", "err", n)
            self.on_alert(f"⚠ i{inc['id']} again: {sig['title']}", n)
            return
        self.mem.audit(who="monitor", op="incident", target=sig["target"], conn=sig.get("conn") or "",
                       text=f"i{inc['id']} sev{inc['sev']} opened: {sig['title']}", level="info", ok=True)
        threading.Thread(target=self.open_incident_context, args=(inc, sig), daemon=True,
                         name=f"kuka-incident-{inc['id']}").start()

    def evidence(self, sig: dict) -> List[Tuple[str, str]]:
        """(command, what) to gather for a signal: describe, logs (the previous container's too), events."""
        t = sig["target"]
        if t.startswith("conn:"):
            return []
        parts = t.split("/")
        kind = parts[1]
        if kind in ("node", "pv", "storageclass") or len(parts) < 4:
            return [(f"describe {kind} {parts[-1]}", "evidence: describe")]
        ns, nm = parts[2], "/".join(parts[3:])
        out = [(f"describe {kind} {nm} -n {ns}", "evidence: describe")]
        pod = (sig.get("pod") or "").split("/", 1)[-1]
        if pod:
            if kind != "pod":
                out.append((f"describe pod {pod} -n {ns}", "evidence: the pod"))
            out.append((f"logs {pod} -n {ns} --all-containers --prefix --tail 150", "evidence: logs"))
            if sig["kind"] in ("crashloop", "oom", "restarts"):
                out.append((f"logs {pod} -n {ns} --all-containers --prefix --previous --tail 150",
                            "evidence: the previous container's logs"))
        out.append((f"get events -n {ns} --field-selector involvedObject.name={pod or nm}", "evidence: events"))
        return out

    def open_incident_context(self, inc: dict, sig: dict):
        """Its own context: the evidence as results in DATA, what earlier incidents on the target taught."""
        mem, agent = self.mem, self.agent
        i = inc["id"]
        conn = sig.get("conn") or ""
        target = sig["target"]
        tail = mem.last_context_on(conn, target)
        goal = (f"INCIDENT i{i} (sev{inc['sev']}) on {conn}: {sig['title']}\n{sig.get('detail') or ''}\n"
                "Find the cause from the evidence, fix it (with approval), then resolve the incident with the cause, "
                "the fix and the lesson.")
        c = mem.new_context(goal, tail, conn, make_current=False)
        n = c["n"]
        mem.update(n, lambda cc: cc.update(title=clip(f"⚠ i{i} {sig['title']}", 80), incident=i, status="open"))
        mem.link_incident(i, n)
        if not target.startswith("conn:"):
            try:
                if (mem.load_schema(conn).get("by_id") or {}).get(target):
                    mem.pin(n, target)
            except Exception:  # noqa: BLE001
                pass
        self.say(f" ⚠ INCIDENT i{i} · sev{inc['sev']} · {sig['title']} · {when(utc_now())} ", "err", n)
        if sig.get("detail"):
            self.say(f"   {clip(sig['detail'], 600)}", "warn", n)
        if target.startswith("conn:"):
            agent.keep(n, k8s.text_result(sig.get("detail") or "no answer", 0.0), conn, "get --raw /readyz",
                       "evidence: the API", "monitor")
        else:
            try:
                a = agent.adapter(conn)
            except Exception as e:  # noqa: BLE001
                a = None
                self.say(f"   (evidence: {line1(e, 160)})", "dim", n)
            for q, what in self.evidence(sig) if a is not None else []:
                try:
                    res = a.run(q)
                    if res.get("kind") == "logs" and not res.get("lines"):
                        continue
                    agent.keep(n, res, conn, q, what, "monitor")
                    mem.audit(who="monitor", c=n, op="evidence", target=target, conn=conn, text=q, level="read",
                              ok=True, ms=res.get("ms"))
                except Exception as e:  # noqa: BLE001 — no previous container, a pod gone …
                    if "--previous" not in q:
                        self.say(f"   ({what}: {line1(e, 160)})", "dim", n)
        seen = mem.similar_incidents(i)
        if seen:
            self.say("   SEEN BEFORE:", "move", n)
            for s in seen[:4]:
                self.say(f"   ↺ i{s['id']} {when(s.get('opened'))[:10]} {clip(s.get('title'), 90)} → "
                         f"{clip(s.get('cause') or s.get('status'), 120)}"
                         + (f" · lesson: {clip(s.get('lesson'), 160)}" if s.get("lesson") else ""), "move", n)
        mem.incident_event(i, f"evidence gathered in c{n}", "evidence", "monitor")
        self.on_alert(f"⚠ INCIDENT i{i} sev{inc['sev']}: {sig['title']} — ===in {i} goes there", n)
        if self.arg("incident_auto", False):
            agent.ask(n, f"Investigate incident i{i}: {sig['title']}. Gather what you need, find the cause, propose "
                         "or apply the fix (writes ask the user), then resolve the incident.", "monitor")

    def clear(self):
        """Open incidents whose signal is gone for 2 looks: mitigated (only on clusters the monitor sees now)."""
        for inc in self.mem.incidents(("open", "investigating")):
            conn = inc.get("conn") or ""
            s = self.snap.get(conn)
            key = str(inc.get("key") or "")
            if not s or inc.get("kind") == "manual" or key.startswith("manual:"):
                continue
            if not s.get("up") and inc.get("kind") != "api":
                continue
            if key in (self.active.get(conn) or []) or (inc.get("kind") == "api" and not s.get("up")):
                self.quiet.pop(inc["id"], None)
                continue
            self.quiet[inc["id"]] += 1
            if self.quiet[inc["id"]] >= 2:
                self.mem.set_incident(inc["id"], "mitigated", "the signal cleared (checked by the monitor)", "monitor")
                self.quiet.pop(inc["id"], None)
                n = inc.get("context")
                self.say(f"   ✔ i{inc['id']} mitigated: {self.label(inc.get('target') or '')} is well again · "
                         f"{when(utc_now())} — resolve it with the cause and the lesson (===ir)", "ok", n)
                self.on_alert(f"✔ i{inc['id']} mitigated: {clip(inc.get('title'), 80)}", n)
                if self.arg("incident_auto", False) and n:
                    self.agent.ask(n, f"Incident i{inc['id']} is mitigated. Write the post-mortem: resolve it with "
                                      "the cause, the fix and the lesson.", "monitor")

    # ----- the agent's actions
    def resolve_ref(self, conn: str, ref: str) -> Tuple[str, str, str, dict]:
        """(kind, ns, name, tree node) for pod-x · deploy/web · shop/web · shop/deployment/web · a tree id."""
        ref = str(ref or "").strip()
        a = self.agent.adapter(conn)
        by = self.mem.load_schema(conn).get("by_id") or {}
        if ref.startswith(conn + "/"):
            parts = ref.split("/")
            node = by.get(ref) or {}
            if len(parts) >= 4:
                return parts[1], parts[2], "/".join(parts[3:]), node
            if len(parts) == 3:
                return parts[1], "", parts[2], node
        parts = ref.split("/")
        if len(parts) == 3 and k8s.kind_of(parts[1]) in k8s.KINDS:
            kind, ns, nm = k8s.kind_of(parts[1]), parts[0], parts[2]
        elif len(parts) == 3 and k8s.kind_of(parts[0]) in k8s.KINDS:
            kind, ns, nm = k8s.kind_of(parts[0]), parts[1], parts[2]
        elif len(parts) == 2 and k8s.kind_of(parts[0]) in k8s.KINDS:
            kind, ns, nm = k8s.kind_of(parts[0]), a.ns, parts[1]
        elif len(parts) == 2:
            kind, ns, nm = "", parts[0], parts[1]
        else:
            kind, ns, nm = "", "", ref
        if kind and kind in k8s.KINDS and not k8s.namespaced(kind):
            return kind, "", nm, by.get(oid(conn, kind, "", nm)) or {}
        if not kind:
            order = {"deployment": 0, "statefulset": 0, "daemonset": 0, "job": 1, "cronjob": 1, "pod": 2}
            cands = [x for x in by.values() if x.get("name") == nm and x["kind"] in order and
                     (not ns or (x.get("meta") or {}).get("ns") == ns)]
            cands.sort(key=lambda x: (order.get(x["kind"], 9), (x.get("meta") or {}).get("ns") != a.ns))
            if cands:
                x = cands[0]
                return x["kind"], (x.get("meta") or {}).get("ns") or ns, nm, x
            kind, ns = "pod", ns or a.ns
        return kind, ns, nm, by.get(oid(conn, kind, ns, nm)) or {}

    def logs(self, n: Optional[int], ref: str, tail: int = 200, since: str = "", grep: str = "", by: str = "kuka",
             conn: str = "") -> dict:
        """A pod's logs, or a workload's pods' (by its selector): all containers, --prefix, grep keeps what matches."""
        conn = self.conn_for(n, conn)
        if str(ref or "").startswith(tuple(f"{c}/" for c in self.agent.conns)) and not str(ref).startswith(conn + "/"):
            conn = str(ref).split("/", 1)[0]
        a = self.agent.adapter(conn)
        self.agent.connect(conn)
        kind, ns, nm, node = self.resolve_ref(conn, ref)
        if kind not in ("pod", "deployment", "statefulset", "daemonset", "job", "replicaset"):
            raise OpsError(f"logs come from pods, a workload or a job (not a {kind})")
        tail = max(10, min(int(tail or 200), 5000))
        sel = (node.get("meta") or {}).get("selector") or {}
        if kind in ("deployment", "statefulset", "daemonset") and sel:
            src = f"-l {','.join(f'{k}={v}' for k, v in sel.items())} --max-log-requests 10"
        else:
            src = nm if kind == "pod" else f"{kind}/{nm}"
        q = f"logs {src} -n {ns} --all-containers --prefix --tail {tail}" + (f" --since {since}" if since else "")
        t0 = time.time()
        try:
            res = a.run(q)
        except k8s.KubeError as e:
            self.mem.audit(who=by, c=n, op="logs", target=f"{kind}/{nm}", conn=conn, text=q, level="read", ok=False,
                           error=line1(e, 300))
            raise OpsError(str(e))
        lines = res.get("lines") or []
        if grep:
            try:
                rx = re.compile(grep, re.I)
            except re.error:
                rx = re.compile(re.escape(grep), re.I)
            lines = [ln for ln in lines if rx.search(ln)]
        res = dict(res, lines=lines, target=f"{kind}/{nm} -n {ns}", grep=grep, cmd=q,
                   ms=round((time.time() - t0) * 1000, 1))
        shown = q + (f" | grep {grep}" if grep else "")
        self.mem.audit(who=by, c=n, op="logs", target=f"{kind}/{nm}", conn=conn, text=shown, level="read", ok=True,
                       rows=len(lines))
        return self.agent.keep(n, res, conn, shown, f"logs {kind}/{nm}", by)

    def status_rows(self) -> dict:
        rows = []
        incs = self.mem.incidents(("open", "investigating", "mitigated"))
        for name, cfg in self.agent.conns.items():
            s = self.snap.get(name)
            st = self.agent.cstate.get(name) or {}
            nopen = sum(1 for x in incs if x.get("conn") == name and x.get("status") != "mitigated")
            if s:
                nodes = s.get("nodes") or []
                p = s.get("pods") or {}
                up = bool(s.get("up"))
                rows.append([name, True, up, s.get("version") or st.get("version") or None,
                             f"{sum(1 for x in nodes if x.get('ready'))}/{len(nodes)}" if up else None,
                             f"{p.get('running', 0)}/{p.get('total', 0)}" if up else None,
                             p.get("not_well") if up else None, s.get("cpu_pct"), s.get("mem_pct"), nopen,
                             s.get("ms"), when(s.get("ts")) if s.get("ts") else None, clip(s.get("error"), 120) or None])
            else:
                rows.append([name, bool((cfg or {}).get("watch")), {"up": True, "down": False}.get(st.get("status")),
                             st.get("version") or None, None, None, None, None, None, nopen, None, None,
                             clip(st.get("error"), 120) or (f"guard {cfg.get('guard')}" if (cfg or {}).get("guard")
                                                            not in (None, "normal") else None)])
        res = k8s.rows_result(["cluster", "watched", "up", "version", "nodes_ready", "pods_running", "not_well",
                               "cpu_pct", "mem_pct", "incidents", "api_ms", "seen", "note"], [], rows, 1000, 0.0)
        seen = [s.get("ts") for s in self.snap.values() if s.get("ts")]
        note = (f"monitor every {self.interval:.0f} s" if self.interval > 0 else "monitor off") + \
            (f" · seen {when(max(seen))}" if seen else " · not looked yet") + \
            f" · watched: {', '.join(self.watched()) or 'none (===mon + <cluster>)'}"
        if incs:
            note += " · incidents: " + "; ".join(f"i{x['id']} sev{x['sev']} {x['status']} {clip(x['title'], 60)}"
                                                for x in incs[:5])
        res["note"] = note
        return res

    def status(self, n: Optional[int], by: str = "kuka") -> dict:
        if any(x not in self.snap for x in self.watched()):
            self.tick()
        conn = (self.mem.card(n).get("conn") if n and self.mem.exists(n) else "") or ""
        return self.agent.keep(n, self.status_rows(), conn, "status", "status", by)

    # ----- backups
    def backup(self, n: Optional[int], conn: str, by: str = "kuka", verify_it: bool = True, cancel=None,
               namespaces=None) -> dict:
        """Namespaces' manifests (default: backup.namespaces, else the cluster's namespace) as one YAML file."""
        agent, mem = self.agent, self.mem
        conn = self.conn_for(n, conn)
        if conn in self.busy_backup:
            raise OpsError(f"a backup of {conn} is running")
        cfg = agent.conns.get(conn) or {}
        pol = cfg.get("backup") or {}
        nss = [x for x in (namespaces if isinstance(namespaces, (list, tuple)) else
                           str(namespaces or "").replace(",", " ").split()) if x]
        nss = list(dict.fromkeys(nss or list(pol.get("namespaces") or []) or [str(cfg.get("namespace") or "default")]))
        secrets_on = bool(self.arg("backup_secrets", False) or pol.get("secrets"))
        self.busy_backup.add(conn)
        t0 = time.time()
        try:
            a = agent.adapter(conn)
            agent.connect(conn)
            self.say(f"   ⛃ backing up {conn}: {', '.join(nss)} …", "dim", n)
            try:
                docs, counts, skipped = self.collect(a, nss, secrets_on, cancel)
                if len(docs) <= len(nss):
                    raise OpsError(f"nothing to back up in {', '.join(nss)}")
                path = os.path.join(mem.backup_dir(conn), f"{stamp()}-{'+'.join(nss)[:80]}.yaml")
                head = (f"# kuka backup of {conn} (context {a.context}) · namespaces {', '.join(nss)} · {utc_now()}\n"
                        f"# {len(docs)} objects: " + ", ".join(f"{k} {v}" for k, v in counts.items()) +
                        ("" if secrets_on else " · Secrets not included (--backup-secrets / backup: {secrets: true})")
                        + "\n# restore: ===rs b<id> [new|same]  (new: into <ns>-r<id>)\n")
                fd = os.open(path + ".part", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(head + yaml_docs(docs))
                os.replace(path + ".part", path)
                os.chmod(path, 0o600)
            except Exception as e:  # noqa: BLE001
                rec = mem.add_backup({"conn": conn, "engine": k8s.ENGINE, "namespaces": nss, "ok": False,
                                      "error": line1(e, 400), "ms": round((time.time() - t0) * 1000, 1), "by": by,
                                      "c": n})
                mem.audit(who=by, c=n, op="backup", target=",".join(nss), conn=conn,
                          text=f"backup {conn} {' '.join(nss)}", level="read", ok=False, error=line1(e, 300))
                raise OpsError(f"backup b{rec['id']} of {conn} failed: {line1(e, 300)}")
            out = {"conn": conn, "engine": k8s.ENGINE, "namespaces": nss, "path": path, "bytes": size_of(path),
                   "sha256": sha256(path), "ms": round((time.time() - t0) * 1000, 1), "method": "manifests",
                   "objects": len(docs), "kinds": counts, "secrets": secrets_on, "skipped": skipped, "ok": True,
                   "by": by, "c": n, "context": a.context}
            if verify_it:
                out["verify"] = self.verify(out)
            rec = mem.add_backup(out)
            mem.audit(who=by, c=n, op="backup", target=",".join(nss), conn=conn,
                      text=f"backup {conn} {' '.join(nss)}: {len(docs)} objects → {rd.home_path(path)}",
                      level="read", ok=True, ms=out["ms"])
            self.retention(conn)
            v = out.get("verify") or {}
            self.say(f"   ⛃ b{rec['id']} · {conn} {', '.join(nss)} · {len(docs)} objects · "
                     f"{k8s.human_bytes(out['bytes'])} · {rd.fmt_ms(out['ms'])} · "
                     f"{'✔ ' + v.get('detail', '') if v.get('ok') else '✘ ' + str(v.get('detail')) if v else 'not verified'}"
                     f" → {rd.home_path(path)}", "ok" if v.get("ok") is not False else "warn", n)
            return rec
        finally:
            self.busy_backup.discard(conn)

    def collect(self, a: k8s.Cluster, nss: List[str], secrets_on: bool, cancel=None
                ) -> Tuple[List[dict], Dict[str, int], Dict[str, int]]:
        """The namespaces' objects as manifests (each Namespace first), counts per kind, what was skipped and why."""
        kinds = [k for k in BACKUP_KINDS if secrets_on or k != "secret"]
        docs: List[dict] = []
        counts: Dict[str, int] = collections.Counter()
        skipped: Dict[str, int] = collections.Counter()
        for ns in nss:
            if cancel is not None and cancel.is_set():
                raise OpsError("stopped by the user")
            try:
                nso = a.kjson(["get", "namespace", ns])
            except k8s.KubeError as e:
                raise OpsError(f"namespace {ns}: {line1(e, 200)}")
            labels = {k: v for k, v in ((nso.get("metadata") or {}).get("labels") or {}).items()
                      if k != "kubernetes.io/metadata.name"}
            docs.append({"apiVersion": "v1", "kind": "Namespace", "metadata": dict({"name": ns},
                                                                                   **({"labels": labels} if labels
                                                                                      else {}))})
            counts["namespace"] += 1
            res = [k8s.KINDS[k][0] for k in kinds]
            items: List[dict] = []
            try:
                items = a.kjson(["get", ",".join(res), "-n", ns], timeout=max(a.timeout, 120)).get("items") or []
            except k8s.KubeError:
                for r in res:
                    try:
                        items += a.kjson(["get", r, "-n", ns], timeout=max(a.timeout, 60)).get("items") or []
                    except k8s.KubeError as e:
                        skipped[f"{r.split('.')[0]} ({clip(str(e), 50)})"] += 1
            for o in items:
                k = k8s.kind_of(o.get("kind"))
                if k == "secret" and not secrets_on:
                    continue
                why = skip_backup(o)
                if why:
                    skipped[why] += 1
                    continue
                docs.append(strip_obj(o))
                counts[k] += 1
        return docs, dict(counts), dict(skipped)

    def verify(self, rec: dict) -> dict:
        """Read the file back: every document a manifest (apiVersion, kind, name), as many as written, the sha256 the
        same, no Secret unless asked."""
        try:
            docs = read_docs(rec["path"])
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"does not read back: {line1(e, 200)}"}
        bad = [d for d in docs if not d.get("apiVersion") or not d.get("kind") or
               not (d.get("metadata") or {}).get("name")]
        if bad:
            return {"ok": False, "detail": f"{len(bad)} documents are not manifests"}
        if len(docs) != int(rec.get("objects") or 0):
            return {"ok": False, "detail": f"{len(docs)} documents read back, {rec.get('objects')} written"}
        if sha256(rec["path"]) != rec.get("sha256"):
            return {"ok": False, "detail": "the sha256 changed"}
        if not rec.get("secrets") and any(d.get("kind") == "Secret" for d in docs):
            return {"ok": False, "detail": "a Secret is in a backup made without secrets"}
        kinds = collections.Counter(k8s.kind_of(d.get("kind")) for d in docs)
        return {"ok": True, "detail": f"{len(docs)} objects read back (" +
                ", ".join(f"{k} {v}" for k, v in kinds.most_common(6)) + ")"}

    def retention(self, conn: str):
        keep = int(((self.agent.conns.get(conn) or {}).get("backup") or {}).get("keep") or 0)
        if keep <= 0:
            return
        mine = [b for b in self.mem.backups(conn) if b.get("ok") and not b.get("removed")]
        for b in mine[:-keep]:
            p = str(b.get("path") or "")
            if p.startswith(self.mem.backup_dir(conn)):
                try:
                    os.remove(p)
                except OSError:
                    pass
                self.mem.update_backup(b["id"], removed=utc_now())
                self.mem.audit(who="monitor", op="backup", target=conn, conn=conn, text=f"retention: removed "
                               f"b{b['id']} ({rd.home_path(p)}), keep {keep}", level="write", approval="policy",
                               ok=True)

    def due_backups(self):
        for conn, cfg in list(self.agent.conns.items()):
            pol = (cfg or {}).get("backup") or {}
            every = parse_every(pol.get("every"))
            if not every or conn in self.busy_backup:
                continue
            s = self.snap.get(conn)
            if s is not None and not s.get("up"):
                continue  # down: the incident comes first, the backup when it answers again
            mine = self.mem.backups(conn)
            last = [b for b in mine if b.get("ok")]
            if last and time.time() - iso_ts(last[-1].get("ts")) < every:
                continue
            if mine and not mine[-1].get("ok") and time.time() - iso_ts(mine[-1].get("ts")) < min(every, 900.0):
                continue  # the last try failed: try again after a while, not at every look
            self.busy_backup.add(conn)   # until the thread takes it (no second start at the next look)
            threading.Thread(target=self._scheduled, args=(conn,), daemon=True).start()

    def _scheduled(self, conn: str):
        self.busy_backup.discard(conn)
        try:
            self.backup(None, conn, by="schedule")
        except Exception as e:  # noqa: BLE001
            self.say(f"⚠ scheduled backup of {conn}: {line1(e, 200)}", "warn", None)

    def restore(self, n: Optional[int], ref: str, target: str = "new", by: str = "kuka", cancel: bool = True) -> str:
        """A backup applied again: new → into <ns>-r<b> (a write), same → over the namespaces it came from (danger:
        what is there now is overwritten)."""
        agent, mem = self.agent, self.mem
        b = mem.backup(ref)
        if not b or not b.get("ok"):
            raise OpsError(f"no usable backup {ref!r} (===bk lists them)")
        if b.get("removed") or not os.path.exists(b["path"]):
            raise OpsError(f"b{b['id']}: the file is gone ({rd.home_path(b.get('path'))})")
        conn = b["conn"]
        if conn not in agent.conns:
            raise OpsError(f"b{b['id']} is of cluster {conn}, which clusters.yaml no longer has")
        if sha256(b["path"]) != b.get("sha256"):
            raise OpsError(f"b{b['id']}: the file changed since it was written (sha256)")
        same = str(target or "new").lower() == "same"
        rename = {} if same else {ns: f"{ns}-r{b['id']}"[:63].rstrip("-") for ns in b.get("namespaces") or []}
        spaces, objs = [], []
        for d in read_docs(b["path"]):
            md = d.setdefault("metadata", {})
            if k8s.kind_of(d.get("kind")) == "namespace":
                md["name"] = rename.get(md.get("name"), md.get("name"))
                spaces.append(d)
                continue
            if md.get("namespace") in rename:
                md["namespace"] = rename[md["namespace"]]
            if not same and k8s.kind_of(d.get("kind")) == "service":
                for p in (d.get("spec") or {}).get("ports") or []:
                    p.pop("nodePort", None)      # a node port is the cluster's: the copy gets its own
            objs.append(d)
        manifest = yaml_docs(spaces + objs)
        nss = [rename.get(x, x) for x in b.get("namespaces") or []]
        a = agent.adapter(conn)
        if a.guard == "readonly":
            raise OpsError(f"{conn} is read-only (guard: readonly)")
        level = "danger" if same or a.guard == "prod" else "write"
        text = (f"restore b{b['id']} ({rd.home_path(b['path'])}, {len(spaces) + len(objs)} objects) into "
                f"{', '.join(nss)}" + (" — OVER what is there now" if same else " (new namespaces)") +
                ": kubectl apply -f -")
        if not agent.allowed(conn, level, "restore", text, n, "restore", cancel, fp=f"restore {conn} {target}"):
            mem.audit(who=by, c=n, op="restore", target=",".join(nss), conn=conn, text=text, level=level,
                      approval="denied", ok=False)
            raise PermissionError("denied")
        t0 = time.time()
        rc, o1, e1, ms = a.exe("kubectl", ["apply", "-f", "-"], manifest, timeout=max(a.timeout, 180))
        applied = len([ln for ln in o1.splitlines() if ln.strip()])
        if rc != 0:
            mem.audit(who=by, c=n, op="restore", target=",".join(nss), conn=conn, text=text, level=level,
                      approval=agent.approval(), ok=False, error=line1(k8s.clean_err(e1 or o1), 300), ms=round(ms, 1))
            raise OpsError(f"restore b{b['id']}: {applied} applied, then: {k8s.clean_err(e1 or o1)}")
        mem.audit(who=by, c=n, op="restore", target=",".join(nss), conn=conn, text=text, level=level,
                  approval=agent.approval(), ok=True, ms=round(ms, 1), rows=applied)
        detail = f"{applied} objects applied into {', '.join(nss)}" + ("" if same else " (new namespaces)")
        if n:
            mem.fact(f"restored b{b['id']} of {conn} ({when(b.get('ts'))[:16]}): {detail}", "change", n=n, conn=conn)
        self.after_write(conn)
        return f"restored b{b['id']} in {rd.fmt_ms((time.time() - t0) * 1000)}: {detail}"

    def after_write(self, conn: str):
        """A write changed the cluster: the resource tree again (in a thread), the monitor looks now."""
        threading.Thread(target=self.agent.refresh_schema, args=(conn, True), daemon=True).start()
        self.wake.set()

    # ----- provision
    def provision(self, n: Optional[int], spec: dict, by: str = "kuka", cancel: bool = True) -> str:
        """An image → Deployment + Service (applied, then its rollout waited for), or a chart (repo/chart) → helm
        install --create-namespace."""
        agent = self.agent
        conn = self.conn_for(n, str(spec.get("conn") or spec.get("cluster") or ""))
        a = agent.adapter(conn)
        agent.connect(conn)
        if a.guard == "readonly":
            raise OpsError(f"{conn} is read-only (guard: readonly)")
        name = str(spec.get("name") or "").strip()
        if not DNS.match(name) or len(name) > 53:
            raise OpsError("provision needs a \"name\" (lowercase letters, digits and -, at most 53)")
        ns = str(spec.get("namespace") or spec.get("ns") or a.ns or "default").strip()
        if not DNS.match(ns):
            raise OpsError(f"bad namespace {ns!r}")
        image = str(spec.get("image") or "").strip()
        chart = str(spec.get("chart") or "").strip()
        if not image and not chart:      # ===pv <image|repo/chart>: one word for both
            what = str(spec.get("engine") or spec.get("what") or "").strip()
            if re.fullmatch(r"[\w.-]+/[\w.-]+", what) and not re.search(r"\.(io|com|org|dev|net)/|:", what):
                chart = what
            else:
                image = what
        if not image and not chart:
            raise OpsError("provision needs \"image\" (nginx:1.27-alpine) or \"chart\" (bitnami/redis)")
        port = int(spec.get("port") or 0)
        replicas = max(0, int(spec.get("replicas") if spec.get("replicas") is not None else 1))
        level = "danger" if a.guard == "prod" else "write"
        t0 = time.time()
        if chart:
            args = ["install", name, chart, "-n", ns, "--create-namespace"]
            sets = spec.get("set") or []
            for kv in (sets if isinstance(sets, list) else [sets]):
                args += ["--set", str(kv)]
            text = f"helm {' '.join(args)}"
            if not agent.allowed(conn, level, f"provision {chart}", text, n, "provision", cancel,
                                 fp=f"provision {conn} helm {chart}"):
                self.mem.audit(who=by, c=n, op="provision", target=f"{ns}/{name}", conn=conn, text=text,
                               level=level, approval="denied", ok=False)
                raise PermissionError("denied")
            rc, out, err, ms = a.exe("helm", args, timeout=max(a.timeout, 300))
            ok = rc == 0
            self.mem.audit(who=by, c=n, op="provision", target=f"{ns}/{name}", conn=conn, text=text, level=level,
                           approval=agent.approval(), ok=ok, ms=round(ms, 1),
                           error="" if ok else line1(k8s.clean_err(err or out), 300))
            agent.keep(n, k8s.text_result(k8s.mask_text(out or err)[:20000], ms) if ok else
                       {"kind": "error", "error": k8s.clean_err(err or out), "ms": round(ms, 1)}, conn, text,
                       f"provision {chart}", by)
            if not ok:
                raise OpsError(f"helm install {name}: {k8s.clean_err(err or out)}")
            self.after_write(conn)
            if n:
                self.mem.fact(f"provisioned helm release {name} ({chart}) on {conn} in namespace {ns}", "change", n=n,
                              conn=conn)
            return f"helm release {name} ({chart}) installed on {conn} in namespace {ns} ({rd.fmt_ms(ms)})"
        labels = {"app": name, "app.kubernetes.io/name": name, "app.kubernetes.io/managed-by": "kuka"}
        ctr: dict = {"name": name[:63], "image": image,
                     "resources": {"requests": {"cpu": str(spec.get("cpu") or "50m"),
                                                "memory": str(spec.get("memory") or "64Mi")},
                                   "limits": {"memory": str(spec.get("memory_limit") or spec.get("limit") or "256Mi")}}}
        if port:
            ctr["ports"] = [{"containerPort": port}]
            ctr["readinessProbe"] = {"tcpSocket": {"port": port}, "periodSeconds": 5}
        for kv in spec.get("env") or []:
            if isinstance(kv, str) and "=" in kv:
                ctr.setdefault("env", []).append({"name": kv.split("=", 1)[0], "value": kv.split("=", 1)[1]})
        docs = []
        if ns != "default":
            docs.append({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
        docs.append({"apiVersion": "apps/v1", "kind": "Deployment",
                     "metadata": {"name": name, "namespace": ns, "labels": labels},
                     "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                              "template": {"metadata": {"labels": labels}, "spec": {"containers": [ctr]}}}})
        if port:
            docs.append({"apiVersion": "v1", "kind": "Service",
                         "metadata": {"name": name, "namespace": ns, "labels": labels},
                         "spec": {"selector": {"app": name}, "ports": [{"port": port, "targetPort": port}]}})
        manifest = yaml_docs(docs)
        shown = f"provision {name} ({image}) in {ns}: kubectl apply -f - (Deployment" + (", Service" if port else "") \
            + ")"
        if not agent.allowed(conn, level, f"provision {image}", shown + "\n" + manifest, n, "provision", cancel,
                             fp=f"provision {conn} image"):
            self.mem.audit(who=by, c=n, op="provision", target=f"{ns}/{name}", conn=conn, text=shown, level=level,
                           approval="denied", ok=False)
            raise PermissionError("denied")
        rc, out, err, ms = a.exe("kubectl", ["apply", "-f", "-"], manifest, timeout=max(a.timeout, 60))
        ok = rc == 0
        self.mem.audit(who=by, c=n, op="provision", target=f"{ns}/{name}", conn=conn, text=shown, level=level,
                       approval=agent.approval(), ok=ok, ms=round(ms, 1),
                       error="" if ok else line1(k8s.clean_err(err or out), 300))
        agent.keep(n, k8s.text_result(out.strip(), ms) if ok else
                   {"kind": "error", "error": k8s.clean_err(err or out), "ms": round(ms, 1)}, conn, manifest,
                   f"provision {name}", by)
        if not ok:
            raise OpsError(f"apply {name}: {k8s.clean_err(err or out)}")
        ready = ""
        if replicas:
            self.say(f"   ⎈ {name}: waiting for its rollout …", "dim", n)
            wait = int(spec.get("wait") or 120)
            rc2, o2, e2, _ = a.exe("kubectl", ["rollout", "status", f"deployment/{name}", "-n", ns,
                                               f"--timeout={wait}s"], timeout=wait + 10)
            ready = "ready" if rc2 == 0 else f"not ready yet: {line1(k8s.clean_err(e2 or o2), 160)}"
        self.after_write(conn)
        if n:
            self.mem.fact(f"provisioned {image} as deployment {ns}/{name} ({replicas} replicas"
                          + (f", service {name}:{port}" if port else "") + f") on {conn}", "change", n=n, conn=conn)
        return (f"deployment {ns}/{name} ({image}, {replicas} replicas)" + (f" + service {name}:{port}" if port else "")
                + f" on {conn} in {rd.fmt_ms((time.time() - t0) * 1000)}" + (f" — {ready}" if ready else ""))

    # ----- incidents
    def incident_act(self, n: int, a: dict) -> str:
        mem = self.mem
        op = str(a.get("op") or ("resolve" if a.get("cause") or a.get("lesson") else "note")).lower()
        i = mem.incident_id(a.get("id") or a.get("incident")) or mem.card(n).get("incident")
        if op == "list":
            incs = mem.incidents()
            return "\n".join(f"i{x['id']} sev{x['sev']} {x['status']} {when(x.get('opened'))[:16]} "
                             f"{x.get('conn') or ''} {clip(x.get('title'), 100)}" for x in incs[-15:]) or "no incidents"
        if op == "open":
            title = str(a.get("text") or a.get("title") or "").strip()
            if not title:
                return "Error: incident open needs \"text\""
            inc, _ = mem.open_incident(f"manual:{sha(title)}", title, int(a.get("sev") or 2),
                                       str(a.get("target") or ""), "manual", mem.card(n).get("conn") or "", "")
            mem.link_incident(inc["id"], n)
            mem.update(n, lambda cc: cc.update(incident=inc["id"]))
            return f"incident i{inc['id']} opened (this context handles it)"
        if not i:
            return "Error: which incident? give \"id\" (incident list shows them)"
        inc = mem.incident(int(i))
        if not inc:
            return f"Error: no incident i{i}"
        if op in ("note", "update"):
            mem.incident_event(inc["id"], str(a.get("text") or "").strip() or "(empty)", "note", "kuka")
            if inc["status"] == "open":
                mem.set_incident(inc["id"], "investigating", "kuka is on it", "kuka")
            return f"noted on i{inc['id']}"
        if op == "status":
            st = str(a.get("status") or a.get("text") or "").lower()
            if st not in ("open", "investigating", "mitigated"):
                return "Error: status: open | investigating | mitigated (resolve with op resolve)"
            mem.set_incident(inc["id"], st, str(a.get("why") or ""), "kuka")
            return f"i{inc['id']} {st}"
        if op in ("resolve", "close", "postmortem"):
            cause = str(a.get("cause") or "").strip()
            lesson = str(a.get("lesson") or "").strip()
            if not cause or not lesson:
                return "Error: resolve needs \"cause\" and \"lesson\" (and \"fix\")"
            mem.resolve_incident(inc["id"], cause, str(a.get("fix") or "").strip(), lesson, "kuka", n)
            return f"i{inc['id']} resolved; the lesson is kept for the next time ({self.label(inc.get('target') or '')})"
        return "Error: incident op: note | status | resolve | open | list"
