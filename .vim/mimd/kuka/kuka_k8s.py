#!/usr/bin/env python
"""
kuka's hands on the clusters: one adapter per cluster (a kubeconfig context), all with the same face —

  connect() -> version · run(q) -> result · explain(q, analyze) -> what a write would do (server dry-run, diff) or
  what a field means (kubectl explain) · schema() -> the resource tree · stats(topic, obj) -> result (built-in
  diagnostics) · bench(q, n) -> times · classify(q) -> read | write | danger · objects(q) -> resources a command
  touches · fingerprint(q) -> the command's shape (names and values as ?) · export(q, path, fmt, …) -> the whole
  output of a read streamed to a file (csv / jsonl / raw) · profile(node) -> what a workload's pods look like

A command ("q") is what follows `kubectl` (get pods -n web · describe deploy/api · logs deploy/api --tail 200 ·
scale deploy/api --replicas 3), or a helm command (helm list -A · helm history web -n web), or a manifest (YAML
starting with apiVersion / kind / ---: applied with apply -f -). `apply -f -` / `create -f -` / `diff -f -` take
the lines after the first as their manifest. kubectl and helm run with the cluster's own --kubeconfig / --context
(a command may not pick another: --context, --kubeconfig, --server, --token, --as … are refused) and a request
timeout; interactive ones (edit, attach, port-forward, proxy, exec -it, logs -f, get -w) are refused.

A result is a plain dict, kept as JSON (contexts/c<n>/results/r<k>.json) and rendered by kuka_render:
  {"kind": "rows"|"docs"|"text"|"logs"|"bench"|"error", "columns": [{"name", "type"}], "rows": [[..]] | [{doc}],
   "total": n|None, "truncated": bool, "ms": float, "note": "..", "fmt": "yaml"|"diff"|"describe"|"", ..}
Types are coarse: int num text bool time json list any.

Safety: reads run at once; classify() tells the agent what needs the user's approval (write: y / n / a, danger:
y / n every time; a cluster with guard: prod makes every write a danger, guard: readonly refuses them). Secret
values never leave kubectl's output unmasked: data / stringData of a Secret, env values and command lines that
look like passwords, the last-applied annotation.
"""
import csv
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

ENGINE = "kubernetes"
ENGINES = (ENGINE,)
LANG = {ENGINE: "kubectl"}
LANG_LABEL = {"kubectl": "a kubectl command", "helm": "a helm command", "manifest": "a manifest"}


class KubeError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def expand(s: str) -> str:
    """${VAR} and ~ in a connection setting."""
    s = re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), str(s or ""))
    return os.path.expanduser(s) if s.startswith("~") else s



def utc_iso(v) -> str:
    """A datetime as ISO 8601 in UTC with Z (naive ones are taken as UTC)."""
    if v.tzinfo is not None:
        v = v.astimezone(timezone.utc).replace(tzinfo=None)
    s = v.isoformat()
    return s + "Z"


def jsafe(v):
    """A driver value as JSON (graph values keep their shape: {"_t": "node"|"rel"|"path", ..})."""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else str(v)
    if isinstance(v, Decimal):
        if not v.is_finite():
            return str(v)
        f = float(v)
        return f if abs(f) < 1e15 else str(v)
    if isinstance(v, datetime):
        return utc_iso(v)
    if isinstance(v, (date, dtime)):
        return v.isoformat()
    if isinstance(v, timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return "\\x" + b[:48].hex() + ("…" if len(b) > 48 else "")
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, dict):
        return {str(k): jsafe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [jsafe(x) for x in v]
    if hasattr(v, "labels") and hasattr(v, "element_id"):  # neo4j Node
        return {"_t": "node", "id": str(getattr(v, "id", v.element_id)), "labels": sorted(v.labels),
                "props": {k: jsafe(x) for k, x in dict(v).items()}}
    if hasattr(v, "start_node") and hasattr(v, "type"):  # neo4j Relationship
        return {"_t": "rel", "type": v.type, "props": {k: jsafe(x) for k, x in dict(v).items()},
                "start": str(getattr(v.start_node, "id", "")), "end": str(getattr(v.end_node, "id", ""))}
    if hasattr(v, "relationships") and hasattr(v, "nodes"):  # neo4j Path
        return {"_t": "path", "nodes": [jsafe(n) for n in v.nodes], "rels": [jsafe(r) for r in v.relationships]}
    if hasattr(v, "iso_format"):  # neo4j temporal types
        try:
            return v.iso_format()
        except Exception:
            pass
    if hasattr(v, "to_native"):
        try:
            return jsafe(v.to_native())
        except Exception:
            pass
    return str(v)


def infer_type(values) -> str:
    seen = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            seen.add("bool")
        elif isinstance(v, int):
            seen.add("int")
        elif isinstance(v, float):
            seen.add("num")
        elif isinstance(v, dict):
            seen.add(v.get("_t") if v.get("_t") in ("node", "rel", "path") else
                     "time" if "$date" in v else "json")
        elif isinstance(v, list):
            seen.add("list")
        elif isinstance(v, str):
            seen.add("time" if re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", v) else "text")
        if len(seen) > 2:
            break
    if not seen:
        return "any"
    if seen <= {"int", "num"}:
        return "num" if "num" in seen else "int"
    return seen.pop() if len(seen) == 1 else "any"


TYPE_CATS = [(r"\b(bool|boolean)\b", "bool"), (r"(int|serial|oid|uint)", "int"),
             (r"(numeric|decimal|real|double|float|money)", "num"), (r"(timestamp|date|time|interval)", "time"),
             (r"(json|map|tuple|object|document)", "json"), (r"uuid", "uuid"), (r"(bytea|blob|binary)", "bytes"),
             (r"(\[\]|array|list)", "list")]


def type_cat(name: str) -> str:
    n = str(name or "").lower()
    if n.startswith("array(") or n.endswith("[]") or n.startswith("_"):
        return "list"
    for pat, cat in TYPE_CATS:
        if re.search(pat, n):
            return cat
    return "text"


def rows_result(names: List[str], types: List[str], rows: List[list], fetch: int, ms: float, note: str = "",
                total=None) -> dict:
    trunc = len(rows) > fetch
    rows = [[jsafe(v) for v in r] for r in rows[:fetch]]
    cols = []
    for i, n in enumerate(names):
        t = types[i] if i < len(types) and types[i] else ""
        cat = type_cat(t) if t else infer_type(r[i] for r in rows if i < len(r))
        if cat == "text" and not t:
            cat = infer_type(r[i] for r in rows if i < len(r))
        cols.append({"name": str(n), "type": cat, "db_type": t or ""})
    return {"kind": "rows", "columns": cols, "rows": rows, "total": total if total is not None else
            (None if trunc else len(rows)), "truncated": trunc, "ms": round(ms, 3), "note": note}


def text_result(text: str, ms: float = 0.0, note: str = "") -> dict:
    return {"kind": "text", "text": str(text), "ms": round(ms, 3), "note": note}


def percentile(xs: List[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    return s[int(k)] if f == c else s[f] + (s[c] - s[f]) * (k - f)


def bench_result(times: List[float], label: str = "", note: str = "") -> dict:
    t = [round(x, 3) for x in times]
    return {"kind": "bench", "runs": t, "n": len(t), "p50": round(percentile(t, 0.5), 3),
            "p95": round(percentile(t, 0.95), 3), "min": min(t) if t else 0, "max": max(t) if t else 0,
            "mean": round(sum(t) / len(t), 3) if t else 0, "label": label, "note": note,
            "ms": round(sum(t), 3)}


# ---------------------------------------------------------------- export: a whole result to a file
EXPORT_FORMATS = ("csv", "jsonl")


class ExportStop(Exception):
    """An export stops early: a limit, or the user."""


def csv_cell(v) -> str:
    v = jsafe(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v)


class Sink:
    """The file an export writes: <path>.part until it ends, then renamed. Counts records (CSV: newlines outside
    quotes, so a value holding a newline stays one row; JSONL: lines) and stops at max_rows / max_bytes or when
    cancel is set (what was written is kept, marked incomplete)."""

    def __init__(self, path: str, fmt: str, max_rows: int = 0, max_bytes: int = 0, cancel=None, header: bool = True):
        if fmt not in EXPORT_FORMATS + ("raw",):   # raw: a command's output as printed (records = lines)
            raise KubeError(f"export formats: {', '.join(EXPORT_FORMATS)}")
        self.path, self.fmt = path, fmt
        self.part = path + ".part"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.f = open(self.part, "wb")
        self.max_rows, self.max_bytes = int(max_rows or 0), int(max_bytes or 0)
        self.cancel = cancel
        self.header = header and fmt == "csv"
        self.records = 0
        self.bytes = 0
        self.inq = False
        self.stopped = ""
        self.t0 = time.perf_counter()

    @property
    def rows(self) -> int:
        return max(0, self.records - (1 if self.header else 0))

    def check(self, more: bool = False):
        """more: a record is about to be written (stop once max_rows are in); else after a raw chunk."""
        if self.cancel is not None and self.cancel.is_set():
            self.stopped = "stopped by the user"
        elif self.max_rows and more and self.rows >= self.max_rows:
            self.stopped = f"row limit {self.max_rows}"
        elif self.max_bytes and self.bytes >= self.max_bytes:
            self.stopped = f"size limit {human_bytes(self.max_bytes)}"
        if self.stopped:
            raise ExportStop(self.stopped)

    def _put(self, b: bytes, records: int, raw: bool = False):
        if not raw:
            self.check(more=True)
        self.f.write(b)
        self.bytes += len(b)
        self.records += records
        if raw:
            self.check()

    def _ends(self, chunk: bytes) -> List[int]:
        """Offsets just past each record's end in chunk (CSV: a newline outside quotes); updates the quote state."""
        if self.fmt != "csv":
            out, i = [], chunk.find(b"\n")
            while i >= 0:
                out.append(i + 1)
                i = chunk.find(b"\n", i + 1)
            return out
        out, pos, inq = [], 0, self.inq
        while True:
            nl = chunk.find(b"\n", pos)
            if nl < 0:
                inq ^= chunk.count(b'"', pos) % 2 == 1
                break
            inq ^= chunk.count(b'"', pos, nl) % 2 == 1
            if not inq:
                out.append(nl + 1)
            pos = nl + 1
        self.inq = inq
        return out

    def raw(self, chunk: bytes):
        """Bytes as the server sends them (COPY, ClickHouse): cut at the exact record when max_rows is reached."""
        if not chunk:
            return
        if self.cancel is not None and self.cancel.is_set():
            self.check()
        if self.max_rows:
            room = self.max_rows + (1 if self.header else 0) - self.records  # records still allowed
            if room <= 0:  # more bytes after the last allowed record: another record
                self.stopped = f"row limit {self.max_rows}"
                raise ExportStop(self.stopped)
            ends = self._ends(chunk)
            if len(ends) >= room:  # the last allowed record ends in this chunk: nothing after it is written
                cut = ends[room - 1]
                self._put(chunk[:cut], room, raw=True)
                if cut < len(chunk):
                    self.stopped = f"row limit {self.max_rows}"
                    raise ExportStop(self.stopped)
                return
            self._put(chunk, len(ends), raw=True)
            return
        self._put(chunk, len(self._ends(chunk)), raw=True)

    def line(self, text: str):
        self._put((text + "\n").encode("utf-8"), 1)

    def _csv(self, values: List[str]):
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(values)
        self._put(buf.getvalue().encode("utf-8"), 1)

    def columns(self, names: List[str]):
        if self.fmt == "csv":
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerow([str(x) for x in names])
            b = buf.getvalue().encode("utf-8")
            self.f.write(b)
            self.bytes += len(b)
            self.records += 1

    def row(self, names: List[str], values: list):
        if self.fmt == "csv":
            self._csv([csv_cell(v) for v in values])
        else:
            self.line(json.dumps({str(k): jsafe(v) for k, v in zip(names, values)}, ensure_ascii=False, default=str))

    def doc(self, d: dict):
        self.line(json.dumps(jsafe(d), ensure_ascii=False, default=str))

    def close(self, ok: bool) -> dict:
        try:
            self.f.close()
        except OSError:
            pass
        if ok or self.stopped:
            os.replace(self.part, self.path)
        else:
            try:
                os.remove(self.part)
            except OSError:
                pass
        return {"path": self.path, "format": self.fmt, "rows": self.rows, "bytes": self.bytes,
                "ms": round((time.perf_counter() - self.t0) * 1000, 1), "complete": bool(ok and not self.stopped),
                "note": self.stopped}


def export_run(sink: Sink, write) -> dict:
    """write(sink) writes the whole result; the export's outcome (a limit or the user: kept, incomplete)."""
    try:
        write(sink)
    except ExportStop:
        return sink.close(False)
    except KubeError:
        sink.close(False)
        raise
    except Exception as e:
        sink.close(False)
        raise KubeError(str(e).strip().split("\n")[0][:400])
    return sink.close(True)




def json_fingerprint(v):
    if isinstance(v, dict):
        return {k: json_fingerprint(x) for k, x in v.items()}
    if isinstance(v, list):
        return [json_fingerprint(x) for x in v[:3]]
    return "?"


# ---------------------------------------------------------------- the base adapter


MISSING = object()   # a document without the field (not the same as null)
CATS = ("int", "num", "bool", "time", "json", "uuid", "bytes", "list", "node", "rel", "path")


def flatten_doc(d: dict, prefix: str = "", depth: int = 0) -> dict:
    """{"a": {"b": 1}} → {"a.b": 1} (two levels; lists stay values)."""
    out = {}
    for k, v in (d or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 1 and not any(str(x).startswith("$") for x in v) and \
                v.get("_t") not in ("node", "rel", "path"):
            out.update(flatten_doc(v, key + ".", depth + 1))
        else:
            out[key] = v
    return out


def _pkey(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, default=str)[:200]
    return v if isinstance(v, (int, float, bool)) or v is None else str(v)[:200]


def profile_columns(names: List[str], rows: List[list], types: Optional[List[str]] = None) -> List[dict]:
    """Per column, over the sample: n, nulls, missing (documents without it), distinct, top value + share, min,
    max, mean (numbers), the text length, empty strings."""
    out = []
    for i, name in enumerate(names):
        raw = [r[i] if i < len(r) else MISSING for r in rows]
        missing = sum(1 for v in raw if v is MISSING)
        vals = [v for v in raw if v is not MISSING]
        nonnull = [v for v in vals if v is not None]
        t = types[i] if types and i < len(types) else ""
        cat = (t if t in CATS else type_cat(t)) if t and t not in ("any", "text") else infer_type(nonnull[:500])
        counts: Dict = {}
        for v in nonnull:
            k = _pkey(v)
            counts[k] = counts.get(k, 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:5]
        st = {"name": str(name), "type": cat, "n": len(raw), "nulls": len(vals) - len(nonnull), "missing": missing,
              "distinct": len(counts), "top": [[jsafe(k), c] for k, c in top]}
        nums = [v for v in nonnull if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if nums and len(nums) >= len(nonnull) * 0.9:
            st.update(min=min(nums), max=max(nums), mean=round(sum(nums) / len(nums), 4),
                      neg=sum(1 for v in nums if v < 0), zero=sum(1 for v in nums if v == 0))
        strs = [v for v in nonnull if isinstance(v, str)]
        if strs:
            lens = [len(v) for v in strs]
            st.update(len_avg=round(sum(lens) / len(lens), 1), len_max=max(lens),
                      empty=sum(1 for v in strs if not v.strip()))
            if cat == "time" or (len(strs) >= len(nonnull) * 0.9 and
                                 all(re.match(r"^\d{4}-\d\d-\d\d", v) for v in strs[:50])):
                st.update(type="time", min=min(strs), max=max(strs))
        out.append(st)
    return out


def profile_result(node: dict, cols: List[dict], n: int, total, ms: float, engine: str, note: str = "") -> dict:
    def share(c, k):
        return round(100.0 * k / c["n"], 1) if c["n"] else None

    rows = []
    for c in cols:
        top = c["top"][0] if c["top"] else None
        rows.append([c["name"], c["type"], share(c, c["nulls"] + c["missing"]), c["distinct"],
                     clip_text(top[0], 40) if top else None, share(c, top[1]) if top else None,
                     clip_text(c.get("min"), 30), clip_text(c.get("max"), 30), c.get("len_avg")])
    res = rows_result(["column", "type", "null %", "distinct", "top value", "top %", "min", "max", "avg len"],
                      ["text", "text", "num", "int", "text", "num", "text", "text", "num"], rows, 100000, ms)
    of = f" of ~{human_n(total)}" if total not in (None, "") else ""
    res["note"] = (f"profile of {node.get('path')}: a sample of {n} {'pods' if engine == 'kubernetes' else 'rows'}"
                   f"{of}" + (f" · {note}" if note else ""))
    res["profile"] = {"object": node.get("path"), "id": node.get("id"), "kind": node.get("kind"), "sample": n,
                      "total": total, "cols": cols}
    return res


def clip_text(v, n: int):
    if v is None:
        return None
    s = v if isinstance(v, str) else json.dumps(jsafe(v), default=str) if isinstance(v, (dict, list)) else v
    return s[:n] + "…" if isinstance(s, str) and len(s) > n else s



def human_bytes(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_n(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return str(n)
    if abs(n) >= 1e9:
        return f"{n / 1e9:.1f}G"
    if abs(n) >= 1e6:
        return f"{n / 1e6:.1f}M"
    if abs(n) >= 1e4:
        return f"{n / 1e3:.0f}k"
    if abs(n) >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{n:.0f}"




# ---------------------------------------------------------------- kubernetes: kinds, quantities, times
KUBECTL = os.environ.get("KUKA_KUBECTL") or shutil.which("kubectl") or "kubectl"
HELM = os.environ.get("KUKA_HELM") or shutil.which("helm") or "helm"

# kind (singular, as kuka names it) → (the resource kubectl lists, namespaced, other words for it)
KINDS = {
    "node": ("nodes", False, ("no", "nodes")),
    "namespace": ("namespaces", False, ("ns", "namespaces")),
    "deployment": ("deployments.apps", True, ("deploy", "deployments")),
    "statefulset": ("statefulsets.apps", True, ("sts", "statefulsets")),
    "daemonset": ("daemonsets.apps", True, ("ds", "daemonsets")),
    "replicaset": ("replicasets.apps", True, ("rs", "replicasets")),
    "cronjob": ("cronjobs.batch", True, ("cj", "cronjobs")),
    "job": ("jobs.batch", True, ("jobs",)),
    "pod": ("pods", True, ("po", "pods")),
    "service": ("services", True, ("svc", "services")),
    "ingress": ("ingresses.networking.k8s.io", True, ("ing", "ingresses")),
    "configmap": ("configmaps", True, ("cm", "configmaps")),
    "secret": ("secrets", True, ("secrets",)),
    "pvc": ("persistentvolumeclaims", True, ("persistentvolumeclaim", "persistentvolumeclaims", "pvcs")),
    "pv": ("persistentvolumes", False, ("persistentvolume", "persistentvolumes", "pvs")),
    "storageclass": ("storageclasses.storage.k8s.io", False, ("sc", "storageclasses")),
    "hpa": ("horizontalpodautoscalers.autoscaling", True, ("horizontalpodautoscaler", "horizontalpodautoscalers",
                                                           "hpas")),
    "serviceaccount": ("serviceaccounts", True, ("sa", "serviceaccounts")),
    "event": ("events", True, ("ev", "events")),
    "crd": ("customresourcedefinitions.apiextensions.k8s.io", False, ("customresourcedefinition",
                                                                       "customresourcedefinitions", "crds")),
    "networkpolicy": ("networkpolicies.networking.k8s.io", True, ("netpol", "networkpolicies")),
    "pdb": ("poddisruptionbudgets.policy", True, ("poddisruptionbudget", "poddisruptionbudgets", "pdbs")),
    "role": ("roles.rbac.authorization.k8s.io", True, ("roles",)),
    "rolebinding": ("rolebindings.rbac.authorization.k8s.io", True, ("rolebindings",)),
    "clusterrole": ("clusterroles.rbac.authorization.k8s.io", False, ("clusterroles",)),
    "clusterrolebinding": ("clusterrolebindings.rbac.authorization.k8s.io", False, ("clusterrolebindings",)),
    "resourcequota": ("resourcequotas", True, ("quota", "resourcequotas")),
    "limitrange": ("limitranges", True, ("limits", "limitranges")),
    "endpointslice": ("endpointslices.discovery.k8s.io", True, ("endpointslices",)),
    "endpoints": ("endpoints", True, ("ep",)),
    "ingressclass": ("ingressclasses.networking.k8s.io", False, ("ingressclasses",)),
    "priorityclass": ("priorityclasses.scheduling.k8s.io", False, ("pc", "priorityclasses")),
}
ALIAS = {}
for _k, (_res, _nsd, _words) in KINDS.items():
    ALIAS[_k] = _k
    ALIAS[_res.split(".")[0]] = _k
    for _w in _words:
        ALIAS[_w] = _k
API_KIND = {"Deployment": "deployment", "StatefulSet": "statefulset", "DaemonSet": "daemonset", "ReplicaSet":
            "replicaset", "CronJob": "cronjob", "Job": "job", "Pod": "pod", "Service": "service", "Ingress": "ingress",
            "ConfigMap": "configmap", "Secret": "secret", "PersistentVolumeClaim": "pvc", "PersistentVolume": "pv",
            "StorageClass": "storageclass", "HorizontalPodAutoscaler": "hpa", "ServiceAccount": "serviceaccount",
            "Node": "node", "Namespace": "namespace", "Event": "event", "CustomResourceDefinition": "crd",
            "NetworkPolicy": "networkpolicy", "PodDisruptionBudget": "pdb", "Role": "role", "RoleBinding": "rolebinding",
            "ClusterRole": "clusterrole", "ClusterRoleBinding": "clusterrolebinding", "ResourceQuota": "resourcequota",
            "LimitRange": "limitrange", "EndpointSlice": "endpointslice", "Endpoints": "endpoints",
            "IngressClass": "ingressclass", "PriorityClass": "priorityclass"}
WORKLOADS = ("deployment", "statefulset", "daemonset", "cronjob", "job")
TREE_KINDS = ("deployment", "statefulset", "daemonset", "cronjob", "job", "pod", "service", "ingress", "configmap",
              "secret", "pvc", "hpa")            # under a namespace, in this order
CLUSTER_TREE = ("pv", "storageclass", "crd")      # under "cluster-wide"
PROFILABLE = ("deployment", "statefulset", "daemonset", "job", "cronjob", "namespace", "node", "service")


def kind_of(word: str) -> str:
    """deploy / deployments / deployments.apps / Deployment → deployment (an unknown kind stays as it is)."""
    w = str(word or "").strip()
    if w in API_KIND:
        return API_KIND[w]
    w = w.lower()
    return ALIAS.get(w) or ALIAS.get(w.split(".")[0]) or w


def namespaced(kind: str) -> bool:
    return KINDS.get(kind, ("", True, ()))[1]


def cpu_m(v) -> float:
    """A CPU quantity in millicores: 100m → 100, 2 → 2000, 250000n → 0.25, 1500u → 1.5."""
    s = str(v or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("m"):
            return float(s[:-1])
        if s.endswith("n"):
            return float(s[:-1]) / 1e6
        if s.endswith("u"):
            return float(s[:-1]) / 1e3
        return float(s) * 1000
    except ValueError:
        return 0.0


_MEM = {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "Pi": 1024 ** 5, "Ei": 1024 ** 6,
        "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18, "m": 1e-3}


def mem_b(v) -> float:
    """A memory quantity in bytes: 128Mi, 1G, 1e9, 129M."""
    s = str(v or "").strip()
    if not s:
        return 0.0
    m = re.match(r"^([0-9.eE+-]+)\s*([A-Za-z]*)$", s)
    if not m:
        return 0.0
    try:
        return float(m.group(1)) * _MEM.get(m.group(2), 1)
    except ValueError:
        return 0.0


def mi(b: float) -> float:
    return round(float(b or 0) / 1024 ** 2, 1)


def ts_epoch(s) -> float:
    """A Kubernetes time (2026-12-05T04:46:00Z, with or without fractions) → epoch seconds (0 when absent)."""
    if not s:
        return 0.0
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def age(s, now: Optional[float] = None) -> str:
    """kubectl's way: 45s · 12m · 3h · 5d · 2y (from a Kubernetes time)."""
    t = ts_epoch(s)
    if not t:
        return ""
    d = max(0, (now or time.time()) - t)
    for unit, sec in (("y", 365 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if d >= sec * (2 if unit != "m" else 1):
            return f"{int(d // sec)}{unit}"
    return f"{int(d)}s"


def age_h(s) -> float:
    t = ts_epoch(s)
    return round((time.time() - t) / 3600, 2) if t else 0.0


# ---------------------------------------------------------------- secrets stay masked
SECRET_KEY = re.compile(r"(pass(word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|auth|access[_-]?key|"
                        r"dsn|conn(ection)?[_-]?str)", re.I)
URL_PW = re.compile(r"(\w+://[^:/@\s]*:)([^@\s]+)(@)")
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def mask_cmd(s: str) -> str:
    """A command line or text with its secrets hidden: --password x, PASSWORD=x, url passwords, -p x for clients."""
    s = URL_PW.sub(r"\1***\3", str(s or ""))
    s = re.sub(r"(?i)(?<!\S)(--?[\w-]*(?:pass(?:word)?|secret|token|api-?key|requirepass)[\w-]*[= ])(\S+)", r"\1***", s)
    s = re.sub(r"(?i)\b(\w*(?:PASS(?:WORD)?|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|CREDENTIALS?)\w*=)(\S+)", r"\1***", s)
    return s


def mask_text(text: str) -> str:
    """describe / yaml / helm values text: `password: x`, `TOKEN: x`, KEY=v and URL passwords masked."""
    out = []
    for ln in str(text or "").split("\n"):
        m = re.match(r"^(\s*-?\s*[\"']?)([\w.\-]+)([\"']?\s*[:=]\s*)(.+)$", ln)
        if m and SECRET_KEY.search(m.group(2)) and m.group(4).strip() not in ("", "|", ">", "{}", "[]", "<none>",
                                                                              "<set to the key", "null") and \
                not m.group(4).strip().startswith(("<set to the key", "secretKeyRef", "{", "[")):
            ln = m.group(1) + m.group(2) + m.group(3) + "***"
        out.append(mask_cmd(ln))
    return "\n".join(out)


def mask_obj(d, kind: str = ""):
    """A Kubernetes object (or list) with its secrets masked: a Secret's data / stringData values, env values whose
    names look secret, command lines, the last-applied annotation (a copy of the object, secrets and all), and
    managedFields (noise)."""
    if isinstance(d, list):
        return [mask_obj(x, kind) for x in d]
    if not isinstance(d, dict):
        return d
    k = d.get("kind") or kind
    out = {}
    for key, v in d.items():
        if key == "managedFields":
            continue
        if key in ("data", "stringData") and k == "Secret" and isinstance(v, dict):
            out[key] = {x: "***" for x in v}
        elif key == "annotations" and isinstance(v, dict):
            out[key] = {a: ("(…)" if a == LAST_APPLIED else mask_cmd(b) if isinstance(b, str) else b)
                        for a, b in v.items()}
        elif key == "env" and isinstance(v, list):
            out[key] = [dict(e, value="***") if isinstance(e, dict) and "value" in e and
                        SECRET_KEY.search(str(e.get("name") or "")) else mask_obj(e) for e in v]
        elif key in ("command", "args") and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[key] = [mask_cmd(x) for x in v]
        elif isinstance(v, (dict, list)):
            out[key] = mask_obj(v, "" if key in ("metadata", "spec", "status") else k if key == "items" else "")
        else:
            out[key] = v
    return out


# ---------------------------------------------------------------- a command
GLOBAL_REFUSED = ("--context", "--kubeconfig", "--cluster", "--user", "--token", "-s", "--server", "--as",
                  "--as-group", "--as-uid", "--certificate-authority", "--client-certificate", "--client-key",
                  "--username", "--password", "--insecure-skip-tls-verify", "--tls-server-name", "--kube-context",
                  "--kube-token", "--kube-apiserver", "--kube-as-user", "--kube-as-group", "--kube-ca-file",
                  "--kube-insecure-skip-tls-verify", "--kube-tls-server-name")
VALUED = {"-n", "--namespace", "-l", "--selector", "-o", "--output", "-f", "--filename", "-c", "--container",
          "--field-selector", "--sort-by", "--tail", "--since", "--since-time", "--replicas", "--current-replicas",
          "--image", "--type", "-p", "--patch", "--timeout", "--template", "-k", "--kustomize", "--for",
          "--to-revision", "--revision", "-L", "--label-columns", "--chunk-size", "--request-timeout",
          "--grace-period", "--port", "--target-port", "--name", "--cascade", "--overrides", "--env", "-e",
          "--limits", "--requests", "--min", "--max", "--cpu-percent", "--protocol", "--schedule", "--restart",
          "--image-pull-policy", "--field-manager", "--subresource", "--raw", "--from", "--from-literal",
          "--from-file", "--from-env-file", "--docker-server", "--docker-username", "--docker-email", "--cert",
          "--key", "--clusterrole", "--role", "--serviceaccount", "--group", "--verb", "--resource",
          "--resource-name", "--hard", "--max-log-requests", "--limit-bytes", "--target", "--profile", "--copy-to",
          "--api-group", "--set", "--set-string", "--set-file", "--set-json", "--values", "--version", "--repo",
          "--description", "--history-max", "--max", "--post-renderer", "--ca-file", "--cert-file", "--key-file",
          "--pod-running-timeout", "--selector", "--prune-allowlist", "--dry-run", "--deadline"}
HELM_VALUED = {"-n", "--namespace", "-f", "--values", "--set", "--set-string", "--set-file", "--set-json",
               "--version", "--repo", "--timeout", "-o", "--output", "--max", "--revision", "--description",
               "--post-renderer", "--username", "--ca-file", "--cert-file", "--key-file", "-l", "--selector",
               "--history-max", "--filter", "--time-format", "--kube-version", "--api-versions", "--devel"}
READ_VERBS = {"get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version",
              "cluster-info", "events", "diff", "wait", "kustomize"}
WRITE_VERBS = {"apply", "create", "replace", "patch", "scale", "autoscale", "label", "annotate", "set", "expose",
               "run", "cordon", "uncordon", "taint", "exec", "cp", "certificate", "debug", "rollout", "auth"}
DANGER_VERBS = {"delete", "drain"}
REFUSED_VERBS = {"edit": "it opens an editor (use patch, or apply a manifest)",
                 "attach": "it is interactive", "port-forward": "it keeps running (run it yourself)",
                 "proxy": "it keeps running (run it yourself)", "completion": "a shell's business",
                 "plugin": "plugins are yours to run", "alpha": "alpha commands are yours to run",
                 "options": "", "help": ""}
HELM_READ = {"list", "ls", "status", "history", "hist", "get", "show", "inspect", "search", "template", "lint",
             "version", "env", "verify"}
HELM_WRITE = {"install", "upgrade", "rollback", "test", "pull", "fetch", "dependency", "dep", "repo", "package"}
HELM_DANGER = {"uninstall", "un", "delete", "del"}
DANGER_EXEC = re.compile(r"\b(rm\s+-[a-z]*[rf]|dropdb|mkfs|dd\s+if=|shutdown|reboot|kill\s+-9\s+1\b|truncate|"
                         r"FLUSHALL|FLUSHDB|DROP\s+(TABLE|DATABASE|SCHEMA)|pg_resetwal)", re.I)
MANIFEST_START = re.compile(r"^\s*(---|apiVersion\s*:|kind\s*:)", re.M)


class Cmd:
    """A parsed command: tool (kubectl | helm), args (the words, a manifest's apply -f - when q was YAML), stdin (a
    manifest), verb / sub (rollout restart, set image, config view …), the positionals after them, flags."""

    def __init__(self, tool: str, args: List[str], stdin: str = ""):
        self.tool, self.args, self.stdin = tool, args, stdin
        valued = HELM_VALUED if tool == "helm" else VALUED
        self.flags: Dict[str, str] = {}
        self.pos: List[str] = []
        self.after: List[str] = []    # after -- (exec's command)
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                self.after = args[i + 1:]
                break
            if a.startswith("-") and len(a) > 1 and not re.match(r"^-\d", a):
                if "=" in a and a.startswith("--"):
                    k, v = a.split("=", 1)
                    self.flags[k] = v
                elif a in valued and i + 1 < len(args):
                    self.flags[a] = args[i + 1]
                    i += 1
                elif re.match(r"^-[a-zA-Z]\S+", a) and a[:2] in valued:     # -nweb, -owide
                    self.flags[a[:2]] = a[2:]
                else:
                    self.flags[a] = "true"
            else:
                self.pos.append(a)
            i += 1
        self.verb = self.pos[0] if self.pos else ""
        subs = ("repo", "dependency", "dep", "get", "show", "inspect", "plugin", "search") if tool == "helm" else \
            ("rollout", "set", "auth", "config", "certificate", "create", "top")
        self.sub = self.pos[1] if len(self.pos) > 1 and self.verb in subs else ""
        self.rest = self.pos[2:] if self.sub else self.pos[1:]

    def flag(self, *names) -> str:
        for n in names:
            if n in self.flags:
                return self.flags[n]
        return ""

    def has(self, *names) -> bool:
        return any(n in self.flags for n in names)

    @property
    def ns(self) -> str:
        return self.flag("-n", "--namespace")

    @property
    def all_ns(self) -> bool:
        return self.has("-A", "--all-namespaces")

    @property
    def output(self) -> str:
        return self.flag("-o", "--output")

    def targets(self) -> List[Tuple[str, str]]:
        """(kind, name) of what the command names: deploy/web · pods a b · logs web-1 (a pod) · scale deploy/x."""
        out: List[Tuple[str, str]] = []
        if self.tool == "helm":
            if self.verb in ("status", "history", "hist", "upgrade", "rollback", "uninstall", "un", "delete", "del",
                             "test", "install") and self.rest:
                out.append(("release", self.rest[0]))
            elif self.verb == "get" and len(self.pos) > 2:
                out.append(("release", self.pos[2]))
            return out
        rest = self.rest if self.verb not in ("create",) or self.sub in ("namespace", "ns", "deployment", "deploy",
                                                                           "job", "cronjob", "service", "svc",
                                                                           "configmap", "cm", "secret") else []
        if self.verb == "create" and self.sub:
            k = kind_of(self.sub)
            if self.sub == "secret" and len(self.pos) > 3:
                return [("secret", self.pos[3])]
            return [(k, self.pos[2])] if len(self.pos) > 2 else []
        if self.verb in ("logs", "exec", "attach", "port-forward", "cp", "debug"):
            for p in rest[:1]:
                if "/" in p and not p.startswith("/") and self.verb != "cp":
                    k, _, nm = p.partition("/")
                    out.append((kind_of(k), nm))
                elif self.verb == "cp":
                    src = p if ":" in p else (rest[1] if len(rest) > 1 else "")
                    if ":" in src:
                        out.append(("pod", src.split(":", 1)[0].split("/")[-1]))
                else:
                    out.append(("pod", p))
            return out
        if self.verb in ("cordon", "uncordon", "drain", "taint"):
            return [("node", p) for p in rest[:1] if p not in ("nodes", "node", "no")] + \
                ([("node", rest[1])] if rest[:1] and rest[0] in ("nodes", "node", "no") and len(rest) > 1 else [])
        if self.verb in ("top",):
            return [(kind_of(self.sub), p) for p in self.rest[:3]] if self.sub else []
        words = rest
        if self.verb == "rollout" or self.verb == "set":
            words = self.rest
        kind = ""
        for w in words:
            if "/" in w and not w.startswith("/"):
                k, _, nm = w.partition("/")
                out.append((kind_of(k), nm))
            elif not kind:
                if "," in w:
                    kind = "*"
                else:
                    kind = kind_of(w)
                    if self.verb in ("scale", "set", "label", "annotate", "patch", "expose", "autoscale"):
                        pass
            elif kind != "*" and not re.match(r"^[\w.-]+=", w):
                out.append((kind, w))
        return out

    def kinds(self) -> List[str]:
        """The kinds the command lists or acts on (get pods,svc → pod, service)."""
        if self.tool == "helm":
            return ["release"]
        out = []
        words = self.rest if self.verb not in ("create",) else [self.sub]
        if self.verb in ("logs", "exec", "attach", "cp"):
            return ["pod"]
        if self.verb in ("cordon", "uncordon", "drain", "taint", "top") and not self.sub:
            return ["node"]
        if self.verb == "top":
            return [kind_of(self.sub)]
        for w in words[:1] if self.verb not in ("rollout", "set") else words[:1]:
            for x in w.split(","):
                out.append(kind_of(x.split("/")[0]))
        for w in words[1:]:
            if "/" in w and not w.startswith("/"):
                out.append(kind_of(w.split("/")[0]))
        return [k for k in dict.fromkeys(out) if k]


def manifest_docs(text: str) -> List[dict]:
    try:
        import yaml
        return [d for d in yaml.safe_load_all(text or "") if isinstance(d, dict)]
    except Exception:
        return []


def parse(q) -> Cmd:
    """q → a Cmd. "kubectl …" / "k …" / "helm …" / a bare kubectl command / a manifest (YAML: apply -f -). A
    command whose args read -f - takes the lines after its first as stdin."""
    text = str(q or "").strip()
    if not text:
        raise KubeError("an empty command")
    if text.startswith("{"):     # {"cmd": "...", "manifest": "..."}
        try:
            d = json.loads(text)
            if isinstance(d, dict) and (d.get("cmd") or d.get("manifest")):
                return parse((str(d.get("cmd") or "apply -f -")) + "\n" + str(d.get("manifest") or ""))
        except ValueError:
            pass
    first, _, more = text.partition("\n")
    if MANIFEST_START.match(first):
        return Cmd("kubectl", ["apply", "-f", "-"], text + "\n")
    try:
        words = shlex.split(first)
    except ValueError as e:
        raise KubeError(f"cannot read the command: {e}")
    tool = "kubectl"
    if words and words[0] in ("kubectl", "k", "kubecolor", "oc"):
        words = words[1:]
    elif words and words[0] == "helm":
        tool, words = "helm", words[1:]
    if not words:
        raise KubeError("which command? (get pods -n web, describe deploy/api, helm list -A …)")
    stdin = ""
    if more.strip():
        reads = any(w in ("-f", "--filename", "--values") and i + 1 < len(words) and words[i + 1] == "-"
                    for i, w in enumerate(words)) or any(w in ("-f=-", "--filename=-") for w in words)
        if not reads:
            if tool == "kubectl" and words[0] in ("apply", "create", "replace", "diff", "delete") and \
                    MANIFEST_START.search(more):
                words += ["-f", "-"]
            else:
                raise KubeError("one command at a time (a second line is only read as the manifest of -f -)")
        stdin = more.strip("\n") + "\n"
    return Cmd(tool, words, stdin)


def classify_cmd(c: Cmd) -> Tuple[str, str]:
    """(read | write | danger, why) — or KubeError for what kuka never runs (interactive, another cluster, secret
    values, kubeconfig changes)."""
    for a in c.args:
        k = a.split("=", 1)[0]
        if k in GLOBAL_REFUSED:
            raise KubeError(f"{k} is kuka's to set: the cluster's own kubeconfig and context are used (give \"conn\" "
                            "for another cluster)")
    if c.tool == "helm":
        v = c.verb
        if v in HELM_DANGER:
            return "danger", f"helm {v} removes a release"
        if v in ("repo",) and c.sub in ("list", "ls"):
            return "read", "helm repo list"
        if v in ("dependency", "dep") and c.sub in ("list", "ls"):
            return "read", "helm dependency list"
        if v == "plugin":
            raise KubeError("helm plugins are yours to manage")
        if v in HELM_READ:
            return "read", f"helm {v}"
        if v in HELM_WRITE:
            return "write", f"helm {v}"
        raise KubeError(f"unknown helm command {v!r}")
    v = c.verb
    if v in REFUSED_VERBS:
        raise KubeError(f"kuka does not run {v}: {REFUSED_VERBS[v] or 'it is not for an agent'}")
    if c.has("-w", "--watch", "--watch-only"):
        raise KubeError("a watch never ends: run it once (or wait --for=…)")
    if v == "logs" and c.has("-f", "--follow"):
        raise KubeError("logs -f never ends: give --tail / --since (the monitor watches for you)")
    if c.has("-i", "--stdin", "-t", "--tty", "-it", "-ti"):
        raise KubeError("no terminal here: run it without -i / -t (exec pod -- cmd)")
    if v == "config":
        if c.sub in ("view", "get-contexts", "current-context", "get-clusters", "get-users"):
            if c.has("--raw"):
                raise KubeError("config view --raw prints credentials")
            return "read", "config view"
        raise KubeError("kuka does not change your kubeconfig (clusters.yaml picks the context)")
    if v in ("get", "describe") and c.output and any(k == "secret" for k in c.kinds()) and \
            re.match(r"^(jsonpath|go-template|template|custom-columns)", c.output):
        raise KubeError("that would print secret values: kuka masks them (get secret -o yaml, describe secret)")
    if v == "rollout":
        if c.sub in ("status", "history"):
            return "read", f"rollout {c.sub}"
        if c.sub == "undo":
            return "write", "rollout undo goes back to an older revision"
        return "write", f"rollout {c.sub}"
    if v == "auth":
        if c.sub in ("can-i", "whoami"):
            return "read", f"auth {c.sub}"
        return "write", f"auth {c.sub}"
    if v == "create" and c.has("--dry-run") and c.flag("--dry-run") in ("client", "server", "true"):
        return "read", "a dry run"
    if v in READ_VERBS:
        if v == "get" and c.has("--raw") and not str(c.flag("--raw")).startswith("/"):
            raise KubeError("get --raw takes an API path (/readyz, /metrics …)")
        return "read", v
    if v in DANGER_VERBS:
        return "danger", f"{v} removes" + (" the pods of a node" if v == "drain" else " resources")
    if v in WRITE_VERBS:
        if c.flag("--dry-run") in ("client", "server", "true"):
            return "read", "a dry run"
        if v == "apply" and c.has("--prune"):
            return "danger", "apply --prune deletes what the manifests do not name"
        if v == "replace" and c.has("--force"):
            return "danger", "replace --force deletes and recreates"
        if v == "scale" and re.fullmatch(r"0+", c.flag("--replicas") or "x"):
            return "danger", "scale to 0 stops every pod"
        if v == "taint" and any("NoExecute" in x for x in c.rest):
            return "danger", "a NoExecute taint evicts the pods"
        if v == "exec":
            if DANGER_EXEC.search(" ".join(c.after)):
                return "danger", "the command in the pod destroys data"
            return "write", "exec runs a command in a pod"
        if v == "delete":
            return "danger", "delete removes resources"
        return "write", v
    raise KubeError(f"unknown command {v!r} (kubectl get / describe / logs / apply / scale … or helm …)")


def fingerprint_cmd(c: Cmd) -> str:
    """The command's shape: its verb, kinds and flag names (values and names as ?; -o and kinds kept)."""
    if c.stdin and c.verb in ("apply", "create", "replace", "diff", "delete"):
        docs = manifest_docs(c.stdin)
        kinds = ",".join(sorted({str(d.get("kind")) for d in docs})) or "?"
        return f"{c.tool} {c.verb} manifest[{kinds}]"
    words = [c.tool, c.verb] + ([c.sub] if c.sub else [])
    for w in c.rest:
        if "/" in w and not w.startswith("/"):
            words.append(kind_of(w.split("/")[0]) + "/?")
        elif not words[2:] or (len(words) == 3 and c.sub):
            words.append(",".join(kind_of(x) for x in w.split(",")) if c.tool == "kubectl" else "?")
        else:
            words.append("?")
    for k in sorted(c.flags):
        if k in ("-o", "--output"):
            words.append(f"-o {c.flags[k].split('=')[0]}")
        elif c.flags[k] == "true":
            words.append(k)
        else:
            words.append(f"{k} ?")
    if c.after:
        words.append("-- " + (c.after[0] if c.after else "") + " …")
    return re.sub(r"\s+", " ", " ".join(words)).strip()


# ---------------------------------------------------------------- a printed table → rows
def table_rows(text: str) -> Tuple[List[str], List[list]]:
    """kubectl's tables (columns aligned under an UPPERCASE header, at least 3 spaces apart): the header and rows,
    each value cut by the header's column starts (a value with spaces, like 1 (30s ago), stays whole)."""
    lines = [ln for ln in str(text or "").split("\n") if ln.strip()]
    if not lines:
        return [], []
    head = lines[0]
    if not re.fullmatch(r"[A-Z%#][A-Z0-9%#_ ./()()-]*(\([A-Za-z%]+\))?[A-Z0-9%#_ ./()()-]*", head.strip()):
        return [], []
    starts = [m.start() for m in re.finditer(r"(?:(?<=\s\s)|^)\S", head)]
    names = [head[s:e].strip() for s, e in zip(starts, starts[1:] + [None])]
    rows = []
    for ln in lines[1:]:
        if len(ln) < starts[-1] and len(ln.split()) < len(names):
            parts = ln.split(None, len(names) - 1)
            rows.append(parts + [""] * (len(names) - len(parts)))
            continue
        vals = []
        for i, s in enumerate(starts):
            e = starts[i + 1] if i + 1 < len(starts) else None
            # a value longer than its column pushes the next ones: cut at the next run of 2+ spaces instead
            vals.append(ln[s:e])
        if any(v and not v.endswith(" ") and i + 1 < len(starts) and ln[starts[i + 1]:starts[i + 1] + 1].strip()
               and ln[starts[i + 1] - 1:starts[i + 1]].strip() for i, v in enumerate(vals[:-1])):
            parts = re.split(r"\s{2,}", ln.strip())
            vals = parts[:len(names) - 1] + [" ".join(parts[len(names) - 1:])] if len(parts) >= len(names) else \
                parts + [""] * (len(names) - len(parts))
        rows.append([v.strip() for v in vals])
    return names, rows


def cell_value(name: str, v: str):
    """A table cell as a value: numbers as numbers (RESTARTS 3, CPU(cores) 12m stays text), <none> as None."""
    if v in ("<none>", "<unknown>", ""):
        return None
    if re.fullmatch(r"-?\d+", v) and len(v) < 16:
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    return v


# ---------------------------------------------------------------- objects as summaries (schema, stats, the monitor)
def owner_of(md: dict) -> str:
    """kind/name of what owns an object; a ReplicaSet of a Deployment → that deployment."""
    refs = md.get("ownerReferences") or []
    if not refs:
        return ""
    r = next((x for x in refs if x.get("controller")), refs[0])
    k, nm = kind_of(r.get("kind")), str(r.get("name") or "")
    if k == "replicaset":
        h = (md.get("labels") or {}).get("pod-template-hash")
        if h and nm.endswith("-" + h):
            return f"deployment/{nm[:-len(h) - 1]}"
    if k == "job" and re.search(r"-\d{8,}$", nm):
        return f"cronjob/{re.sub(r'-\d{8,}$', '', nm)}"
    return f"{k}/{nm}"


def res_sum(containers: List[dict]) -> Dict[str, float]:
    out = {"cpu_req_m": 0.0, "mem_req": 0.0, "cpu_lim_m": 0.0, "mem_lim": 0.0}
    for c in containers or []:
        r = c.get("resources") or {}
        out["cpu_req_m"] += cpu_m((r.get("requests") or {}).get("cpu"))
        out["mem_req"] += mem_b((r.get("requests") or {}).get("memory"))
        out["cpu_lim_m"] += cpu_m((r.get("limits") or {}).get("cpu"))
        out["mem_lim"] += mem_b((r.get("limits") or {}).get("memory"))
    return out


def containers_of(spec: dict) -> List[dict]:
    """A pod spec's containers in short: name, image, requests / limits set, probes, privileged, root."""
    out = []
    psc = spec.get("securityContext") or {}
    for c in spec.get("containers") or []:
        r = c.get("resources") or {}
        sc = c.get("securityContext") or {}
        out.append({"name": c.get("name"), "image": c.get("image"),
                    "req": {k: v for k, v in (r.get("requests") or {}).items() if k in ("cpu", "memory")},
                    "lim": {k: v for k, v in (r.get("limits") or {}).items() if k in ("cpu", "memory")},
                    "readiness": bool(c.get("readinessProbe")), "liveness": bool(c.get("livenessProbe")),
                    "privileged": bool(sc.get("privileged")),
                    "root": sc.get("runAsNonRoot") is False or sc.get("runAsUser") == 0 or
                    (not sc.get("runAsNonRoot") and not psc.get("runAsNonRoot") and
                     sc.get("runAsUser") is None and psc.get("runAsUser") is None and None),
                    "pull": c.get("imagePullPolicy") or ""})
    return out


def pod_row(p: dict, now: Optional[float] = None) -> dict:
    md, sp, st = p.get("metadata") or {}, p.get("spec") or {}, p.get("status") or {}
    cs = st.get("containerStatuses") or []
    total = len(sp.get("containers") or [])
    ready = sum(1 for x in cs if x.get("ready"))
    restarts = sum(int(x.get("restartCount") or 0) for x in cs)
    phase = st.get("phase") or ""
    reason = st.get("reason") or ""
    msg = st.get("message") or ""
    for x in st.get("initContainerStatuses") or []:
        w = (x.get("state") or {}).get("waiting") or {}
        t = (x.get("state") or {}).get("terminated") or {}
        if w.get("reason") and w["reason"] != "PodInitializing":
            reason, msg = "Init:" + w["reason"], w.get("message") or msg
        elif t and t.get("exitCode") not in (0, None):
            reason = "Init:" + (t.get("reason") or "Error")
    last_reason, exit_code, last_at = "", None, ""
    for x in cs:
        w = (x.get("state") or {}).get("waiting") or {}
        t = (x.get("state") or {}).get("terminated") or {}
        if w.get("reason") and not reason.startswith("Init:"):
            reason, msg = w["reason"], w.get("message") or msg
        elif t.get("reason") and not reason and phase not in ("Succeeded",):
            reason = t["reason"]
        lt = (x.get("lastState") or {}).get("terminated") or {}
        if lt and str(lt.get("finishedAt") or "") >= last_at:
            last_reason, exit_code, last_at = lt.get("reason") or "", lt.get("exitCode"), lt.get("finishedAt") or ""
    if not reason:
        for cond in st.get("conditions") or []:
            if cond.get("type") == "PodScheduled" and cond.get("status") == "False":
                reason, msg = cond.get("reason") or "Unschedulable", cond.get("message") or msg
    status = "Terminating" if md.get("deletionTimestamp") else (reason or phase)
    if phase == "Succeeded" and not md.get("deletionTimestamp"):
        status = "Completed"
    r = res_sum(sp.get("containers") or [])
    return {"ns": md.get("namespace") or "", "name": md.get("name") or "", "status": status, "phase": phase,
            "ready": f"{ready}/{total}", "ready_n": ready, "total": total, "restarts": restarts, "reason": reason,
            "message": msg[:300], "last_reason": last_reason, "exit_code": exit_code, "last_at": last_at,
            "node": sp.get("nodeName") or "", "ip": st.get("podIP") or "", "age": age(md.get("creationTimestamp"), now),
            "created": md.get("creationTimestamp") or "", "start": st.get("startTime") or "",
            "owner": owner_of(md), "qos": st.get("qosClass") or "",
            "images": [c.get("image") for c in sp.get("containers") or []], **r}


def pod_problem(r: dict) -> str:
    """Why a pod is not well ('' when it is): its status, not ready, restarting lately."""
    if r["status"] in ("Completed",):
        return ""
    if r["status"] not in ("Running",):
        return r["status"] or "?"
    if r["ready_n"] < r["total"]:
        return f"not ready {r['ready']}"
    if r["restarts"] and r["last_at"] and time.time() - ts_epoch(r["last_at"]) < 3600:
        return f"restarted ({r['last_reason'] or 'exit ' + str(r['exit_code'])}) {age(r['last_at'])} ago"
    return ""


def node_row(n: dict) -> dict:
    md, sp, st = n.get("metadata") or {}, n.get("spec") or {}, n.get("status") or {}
    conds = {c.get("type"): c for c in st.get("conditions") or []}
    rd = conds.get("Ready") or {}
    labels = md.get("labels") or {}
    roles = sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")) or ["worker"]
    cap, alloc = st.get("capacity") or {}, st.get("allocatable") or {}
    info = st.get("nodeInfo") or {}
    return {"name": md.get("name"), "ready": rd.get("status") == "True", "ready_reason": rd.get("reason") or "",
            "ready_since": rd.get("lastTransitionTime") or "",
            "pressure": [t for t in ("MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable")
                         if (conds.get(t) or {}).get("status") == "True"],
            "unschedulable": bool(sp.get("unschedulable")),
            "taints": [f"{t.get('key')}{'=' + t['value'] if t.get('value') else ''}:{t.get('effect')}"
                       for t in sp.get("taints") or []],
            "roles": ",".join(roles), "version": info.get("kubeletVersion") or "",
            "cpu_m": cpu_m(cap.get("cpu")), "cpu_alloc_m": cpu_m(alloc.get("cpu")), "mem": mem_b(cap.get("memory")),
            "mem_alloc": mem_b(alloc.get("memory")), "pods_cap": int(alloc.get("pods") or 0),
            "zone": labels.get("topology.kubernetes.io/zone") or "",
            "type": labels.get("node.kubernetes.io/instance-type") or "",
            "ip": next((a.get("address") for a in st.get("addresses") or [] if a.get("type") == "InternalIP"), ""),
            "os": info.get("osImage") or "", "runtime": info.get("containerRuntimeVersion") or "",
            "age": age(md.get("creationTimestamp"))}


def workload_row(kind: str, o: dict) -> dict:
    md, sp, st = o.get("metadata") or {}, o.get("spec") or {}, o.get("status") or {}
    tpl = ((sp.get("jobTemplate") or {}).get("spec") or {}).get("template") if kind == "cronjob" else \
        sp.get("template")
    pspec = (tpl or {}).get("spec") or {}
    r = {"ns": md.get("namespace") or "", "name": md.get("name"), "kind": kind, "age": age(md.get("creationTimestamp")),
         "containers": containers_of(pspec), "selector": (sp.get("selector") or {}).get("matchLabels") or {},
         "generation": md.get("generation"), "observed": st.get("observedGeneration"), "conditions": {}}
    for c in st.get("conditions") or []:
        r["conditions"][c.get("type")] = {"status": c.get("status"), "reason": c.get("reason") or "",
                                          "message": (c.get("message") or "")[:200],
                                          "since": c.get("lastTransitionTime") or ""}
    if kind in ("deployment", "statefulset"):
        r.update(desired=sp.get("replicas", 1), ready=st.get("readyReplicas") or 0,
                 available=st.get("availableReplicas") or 0, updated=st.get("updatedReplicas") or 0,
                 paused=bool(sp.get("paused")), strategy=(sp.get("strategy") or sp.get("updateStrategy") or {}).get(
                     "type") or "")
    elif kind == "daemonset":
        r.update(desired=st.get("desiredNumberScheduled") or 0, ready=st.get("numberReady") or 0,
                 available=st.get("numberAvailable") or 0, updated=st.get("updatedNumberScheduled") or 0,
                 misscheduled=st.get("numberMisscheduled") or 0)
    elif kind == "job":
        r.update(desired=sp.get("completions") or 1, ready=st.get("succeeded") or 0, available=st.get("active") or 0,
                 failed=st.get("failed") or 0, succeeded=st.get("succeeded") or 0, active=st.get("active") or 0,
                 done=any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                          for c in st.get("conditions") or []),
                 job_failed=any(c.get("type") == "Failed" and c.get("status") == "True"
                                for c in st.get("conditions") or []), owner=owner_of(md))
    elif kind == "cronjob":
        r.update(schedule=sp.get("schedule"), suspend=bool(sp.get("suspend")),
                 last=st.get("lastScheduleTime") or "", last_ok=st.get("lastSuccessfulTime") or "",
                 active=len(st.get("active") or []), desired=1, ready=0, available=0)
    return r


def svc_row(o: dict, ready: Optional[Dict[str, Tuple[int, int]]] = None) -> dict:
    md, sp = o.get("metadata") or {}, o.get("spec") or {}
    key = f"{md.get('namespace')}/{md.get('name')}"
    rn = (ready or {}).get(key, (None, None))
    lb = ((o.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
    return {"ns": md.get("namespace"), "name": md.get("name"), "type": sp.get("type") or "ClusterIP",
            "cluster_ip": sp.get("clusterIP") or "", "selector": sp.get("selector") or {},
            "ports": ",".join(f"{p.get('port')}{'→' + str(p.get('targetPort')) if p.get('targetPort') not in (None, p.get('port')) else ''}"
                              f"{'/' + p['protocol'] if p.get('protocol') not in (None, 'TCP') else ''}"
                              f"{':' + str(p['nodePort']) if p.get('nodePort') else ''}" for p in sp.get("ports") or []),
            "external": ",".join(x.get("hostname") or x.get("ip") or "" for x in lb) or
            ",".join(sp.get("externalIPs") or []) or ("" if sp.get("type") != "ExternalName" else sp.get("externalName")),
            "ep_ready": rn[0], "ep_not_ready": rn[1], "age": age(md.get("creationTimestamp"))}


def endpoint_counts(slices: List[dict]) -> Dict[str, Tuple[int, int]]:
    """ns/service → (ready, not ready) endpoints, from EndpointSlices."""
    out: Dict[str, List[int]] = {}
    for s in slices:
        md = s.get("metadata") or {}
        svc = (md.get("labels") or {}).get("kubernetes.io/service-name")
        if not svc:
            continue
        k = f"{md.get('namespace')}/{svc}"
        c = out.setdefault(k, [0, 0])
        for e in s.get("endpoints") or []:
            if (e.get("conditions") or {}).get("ready", True):
                c[0] += 1
            else:
                c[1] += 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def clean_err(err: str) -> str:
    """kubectl's error text without klog prefixes and repeats (the first lines that say something)."""
    lines, seen = [], set()
    for ln in str(err or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        ln2 = re.sub(r"^[EWI]\d{4} [\d:.]+\s+\d+ [\w.]+:\d+\] ", "", ln)
        key = re.sub(r"\d+", "#", ln2)
        if key in seen:
            continue
        seen.add(key)
        lines.append(ln2)
    plain = [x for x in lines if not x.startswith(("couldn't get current server API group list", "Warning:",
                                                    "couldn't get resource list for"))]
    return "\n".join((plain or lines)[:4])[:1200] or "failed"


def warn_lines(err: str) -> List[str]:
    return [ln.strip() for ln in str(err or "").splitlines() if ln.strip().startswith("Warning:")][:3]


# ---------------------------------------------------------------- the cluster
class Cluster:
    """A cluster = a kubeconfig context. kubectl / helm run with its --context (and --kubeconfig when it is not the
    default one)."""
    engine = ENGINE
    lang = "kubectl"
    TOPICS = ("health", "nodes", "problems", "pods", "workloads", "events", "top", "capacity", "services", "storage",
              "rollouts", "images", "jobs", "quota", "crds")
    EXPORT = "csv"
    KEEP_LINES, KEEP_CHARS = 3000, 20000     # what a result keeps of a log / a text (more: exported by itself)
    LOG_TAIL = 500                           # logs without --tail / --since show the last lines only
    PING = "get --raw /readyz"

    def __init__(self, name: str, cfg: dict, timeout: float = 30.0, fetch: int = 500):
        self.name, self.cfg = name, dict(cfg or {})
        self.context = expand(self.cfg.get("context") or name)
        self.kubeconfig = expand(self.cfg.get("kubeconfig") or "")
        self.ns = str(self.cfg.get("namespace") or "default")
        self.guard = str(self.cfg.get("guard") or "normal").lower()
        self.timeout, self.fetch = float(timeout), int(fetch)
        self.lock = threading.RLock()
        self.version = ""
        self.via = "kubectl"
        self.error = ""
        self.up = False
        self.server = str(self.cfg.get("server") or "")
        self.metrics: Optional[bool] = None      # metrics-server answers (top): unknown until tried
        self.url = self.server
        # minikube in a container (clusters.yaml minikube: <profile>): its API port as docker / podman publishes it
        # now (a new one at each container start) in kuka's own kubeconfig; a stopped container is started on use
        mk = self.cfg.get("minikube")
        self.mk = "" if mk in (None, False, "", "off", "false", "no") else str(mk)
        self.can_start = self.cfg.get("start", True) not in (False, "false", "no", "off")
        self.mk_host = self.mk_state = self.mk_driver = ""
        self.mk_checked = 0.0
        self.on_note = None                      # callable(text): what kuka did for it (docker start …), shown
        if self.mk:
            self.context = self.mk
            self.kubeconfig = self.kubeconfig or os.path.join(
                os.path.expanduser(os.environ.get("KUKA_HOME") or "~/echo-home/memory/kuka"), "kube",
                f"{self.mk}.kubeconfig")
            self.server = self.url = ""

    # ----- running kubectl / helm
    def base(self, tool: str) -> List[str]:
        if tool == "helm":
            return ["--kube-context", self.context] + (["--kubeconfig", self.kubeconfig] if self.kubeconfig else [])
        return ["--context", self.context] + (["--kubeconfig", self.kubeconfig] if self.kubeconfig else [])

    def argv(self, tool: str, args: List[str], timeout: Optional[float] = None) -> List[str]:
        t = int(timeout or self.timeout)
        if tool == "helm":
            return [HELM] + list(args) + self.base("helm")
        extra = [] if any(a.startswith("--request-timeout") for a in args) else [f"--request-timeout={t}s"]
        return [KUBECTL] + self.base("kubectl") + extra + list(args)

    def exe(self, tool: str, args: List[str], stdin: str = "", timeout: Optional[float] = None
            ) -> Tuple[int, str, str, float]:
        if self.mk:                               # where is its API now (started when stopped)
            self.mk_check()
        try:
            rc, out, err, ms = self.exe1(tool, args, stdin, timeout)
        except KubeError:
            # Docker Desktop may still accept on a port it no longer forwards: a hang, not a refusal
            if not self.mk or not self.mk_resolve(start=self.can_start):
                raise
            rc, out, err, ms = self.exe1(tool, args, stdin, timeout)
        if rc != 0 and self.mk and UNREACH.search(err or out or ""):
            try:                                  # the container restarted (a new port) or stopped
                if self.mk_resolve(start=self.can_start):
                    rc, out, err, ms = self.exe1(tool, args, stdin, timeout)
            except KubeError as e:
                err = f"{e}\n{err}"
        return rc, out, err, ms

    def exe1(self, tool: str, args: List[str], stdin: str = "", timeout: Optional[float] = None
             ) -> Tuple[int, str, str, float]:
        t = float(timeout or self.timeout)
        cmd = self.argv(tool, args, t)
        t0 = time.perf_counter()
        try:
            p = subprocess.run(cmd, input=stdin if stdin else None, stdin=None if stdin else subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=t + 20, errors="replace")
        except subprocess.TimeoutExpired:
            raise KubeError(f"{tool} {' '.join(args[:3])} timed out after {t + 20:.0f} s")
        except FileNotFoundError:
            raise KubeError(f"{tool} is not installed (or not on PATH: KUKA_KUBECTL / KUKA_HELM)")
        return p.returncode, p.stdout, p.stderr, (time.perf_counter() - t0) * 1000

    def kjson(self, args: List[str], timeout: Optional[float] = None):
        rc, out, err, _ = self.exe("kubectl", list(args) + ["-o", "json"], timeout=timeout)
        if rc != 0:
            raise KubeError(clean_err(err or out))
        try:
            return json.loads(out or "{}")
        except ValueError as e:
            raise KubeError(f"kubectl printed no JSON: {e}")

    def items(self, kind: str, ns: str = "", selector: str = "", field: str = "",
              timeout: Optional[float] = None) -> List[dict]:
        res = KINDS[kind][0] if kind in KINDS else kind
        args = ["get", res] + (["-n", ns] if ns else ["-A"] if namespaced(kind) else []) + \
            (["-l", selector] if selector else []) + (["--field-selector", field] if field else [])
        return self.kjson(args, timeout or max(self.timeout, 60)).get("items") or []

    def top(self, what: str = "pods", ns: str = "") -> Optional[Dict[str, Tuple[float, float]]]:
        """name (ns/name for pods) → (cpu millicores, memory bytes) from metrics-server; None when it is not there."""
        if self.metrics is False:
            return None
        args = ["top", what, "--no-headers"] + ((["-n", ns] if ns else ["-A"]) if what == "pods" else [])
        rc, out, err, _ = self.exe("kubectl", args, timeout=min(self.timeout, 20))
        if rc != 0:
            if re.search(r"Metrics API not available|metrics.k8s.io|the server could not find", err or "", re.I):
                self.metrics = False
            return None
        self.metrics = True
        out_d = {}
        for ln in out.splitlines():
            p = ln.split()
            if what == "pods" and len(p) >= 4 and not ns:
                out_d[f"{p[0]}/{p[1]}"] = (cpu_m(p[2]), mem_b(p[3]))
            elif what == "pods" and len(p) >= 3:
                out_d[f"{ns}/{p[0]}"] = (cpu_m(p[1]), mem_b(p[2]))
            elif len(p) >= 4:
                out_d[p[0]] = (cpu_m(p[1]), mem_b(p[3]))
        return out_d

    # ----- the face
    def connect(self) -> str:
        with self.lock:
            if self.up and self.version:
                return self.version
            rc, out, err, _ = self.exe("kubectl", ["version", "-o", "json"], timeout=min(self.timeout, 25))
            try:
                v = json.loads(out or "{}")
            except ValueError:
                v = {}
            sv = (v.get("serverVersion") or {}).get("gitVersion")
            if not sv:
                self.up = False
                self.error = clean_err(err or out or f"exit {rc}")
                raise KubeError(self.error)
            self.version, self.up, self.error = sv, True, ""
            if not self.server:
                rc2, out2, _, _ = self.exe("kubectl", ["config", "view", "--minify", "-o",
                                                       "jsonpath={.clusters[0].cluster.server}"], timeout=10)
                self.server = self.url = out2.strip() if rc2 == 0 else ""
            return sv

    def close(self):
        self.up = False

    def ping(self):
        rc, out, err, _ = self.exe("kubectl", ["get", "--raw", "/readyz"], timeout=10)
        if rc != 0 or "ok" not in out:
            self.up = False
            raise KubeError(clean_err(err or out or f"readyz exit {rc}"))

    # ----- minikube in a container (docker / podman driver)
    def mk_check(self):
        """Before a command: the container still publishes the API where kuka's kubeconfig says (docker inspect, at
        most every MK_RECHECK s); otherwise mk_resolve (a new port, a start)."""
        if self.mk_host and time.time() - self.mk_checked < MK_RECHECK:
            return
        if self.mk_host:
            info = minikube_profiles().get(self.mk)
            if info:
                cs = container_state(info["driver"], info["container"], info["port"])
                host = cs["host"] or (f"{cs['ip']}:{info['port']}" if cs.get("ip") else "")
                if cs["state"] == "running" and host == self.mk_host:
                    self.mk_checked = time.time()
                    return
        self.mk_resolve(start=self.can_start)

    def mk_api_ok(self) -> bool:
        try:
            rc, out, _, _ = self.exe1("kubectl", ["get", "--raw", "/readyz"], timeout=5)
        except KubeError:
            return False
        return rc == 0 and "ok" in out

    def note(self, text: str):
        if callable(self.on_note):
            try:
                self.on_note(text)
            except Exception:  # noqa: BLE001
                pass

    def mk_resolve(self, start: bool = False, wait: float = 150.0) -> bool:
        """Where the minikube profile's API is now: docker publishes its port 8443 on a localhost port that changes at
        each container start, so kuka asks docker (inspect) and writes its own kubeconfig for it (minikube's own
        certificate files, by path; ~/.kube/config is never touched). When start: a stopped container is started
        (docker start) and so is the kubelet inside it (a disabled unit: minikube start starts it, a container start
        does not), and its API waited for. True: something changed (a new port, a start)."""
        with MK_LOCKS.setdefault(self.mk, threading.Lock()):
            info = minikube_profiles().get(self.mk)
            if not info:
                self.mk_state = "missing"
                raise KubeError(f"no minikube profile {self.mk!r} in {minikube_home()}/profiles "
                                f"(minikube start -p {self.mk} makes it)")
            drv, ctr = info["driver"], info["container"]
            self.mk_driver = drv
            cs = container_state(drv, ctr, info["port"])
            self.mk_state = cs["state"]
            if cs["state"] in ("no-cli", "no-daemon", "missing"):
                raise KubeError(f"minikube {self.mk}: {cs['error']}")
            started = False
            if cs["state"] != "running":
                if not start:
                    raise KubeError(f"minikube {self.mk} is stopped: its {drv} container {ctr} is {cs['state']} "
                                    f"(kuka starts it when you use {self.name})")
                verb = "unpause" if cs["state"] == "paused" else "start"
                self.note(f"▶ {drv} {verb} {ctr}: minikube {self.mk} was {cs['state']}")
                try:
                    p = subprocess.run([container_cli(drv), verb, ctr], capture_output=True, text=True, timeout=120,
                                       stdin=subprocess.DEVNULL)
                except (OSError, subprocess.TimeoutExpired) as e:
                    raise KubeError(f"{drv} {verb} {ctr}: {e}")
                if p.returncode != 0:
                    raise KubeError(f"{drv} {verb} {ctr} failed: {clean_err(p.stderr or p.stdout)[:300]}")
                started = True
                cs = container_state(drv, ctr, info["port"])
                self.mk_state = cs["state"]
                if cs["state"] != "running":
                    raise KubeError(f"{drv} {verb} {ctr}: the container is {cs['state']} after it")
            host = cs["host"] or (f"{cs['ip']}:{info['port']}" if cs.get("ip") else "")
            if not host:
                raise KubeError(f"minikube {self.mk}: {drv} publishes no port for {info['port']}/tcp of {ctr}")
            changed = write_kubeconfig(self.kubeconfig, self.mk, "https://" + host, info)
            changed = changed or host != self.mk_host
            if self.mk_host and host != self.mk_host:
                self.note(f"⇄ minikube {self.mk}: its API moved {self.mk_host} → {host} (the container restarted)")
            self.mk_host = host
            self.server = self.url = host
            if not self.mk_api_ok():
                # minikube's kubelet is a disabled unit: a container start (docker start, Docker Desktop) leaves the
                # cluster inside it down until something starts kubelet (minikube start does; so does kuka)
                rc, kub = container_exec(drv, ctr, ["systemctl", "is-active", "kubelet"], timeout=20)
                if kub.strip() != "active":
                    if not start:
                        self.mk_state = "stopped"
                        raise KubeError(f"minikube {self.mk} is stopped: its {drv} container {ctr} runs, kubelet does "
                                        f"not (kuka starts it when you use {self.name})")
                    self.note(f"▶ {drv} exec {ctr} systemctl start kubelet: the cluster inside {ctr} was not running")
                    container_exec(drv, ctr, ["sh", "-c", MK_HOSTS, "kuka", cs.get("ip") or info.get("ip") or "",
                                              cs.get("gw") or ""], timeout=20)
                    rc, msg = container_exec(drv, ctr, ["systemctl", "start", "kubelet"], timeout=60)
                    if rc != 0:
                        raise KubeError(f"{drv} exec {ctr} systemctl start kubelet failed: {msg[:300]}")
                    started = True
            if started:
                self.up, self.version = False, ""
                t0 = time.time()
                while time.time() - t0 < wait:
                    if self.mk_api_ok():
                        self.note(f"✔ minikube {self.mk}: the API answers at {host} ({time.time() - t0:.0f} s)")
                        break
                    time.sleep(2)
                else:
                    raise KubeError(f"minikube {self.mk}: started, but its API did not answer within {wait:.0f} s "
                                    f"(minikube start -p {self.mk} does a full start)")
            self.mk_checked = time.time()
            return changed or started

    def classify(self, q) -> Tuple[str, str]:
        level, why = classify_cmd(parse(q))
        if level != "read" and self.guard == "readonly":
            raise KubeError(f"{self.name} is read-only (guard: readonly in clusters.yaml): no {why}")
        if level == "write" and self.guard == "prod":
            return "danger", why + f" — on {self.name}, a prod cluster: asked every time"
        return level, why

    def fingerprint(self, q) -> str:
        try:
            return fingerprint_cmd(parse(q))
        except KubeError:
            return re.sub(r"\s+", " ", str(q))[:120]

    def objects(self, q) -> List[str]:
        """kind/ns/name (namespaced) or kind/name refs of what the command names (manifests: their objects)."""
        try:
            c = parse(q)
        except KubeError:
            return []
        out = []
        if c.stdin:
            for d in manifest_docs(c.stdin):
                k = kind_of(d.get("kind"))
                md = d.get("metadata") or {}
                if md.get("name"):
                    out.append(f"{k}/{md.get('namespace') or c.ns or self.ns}/{md['name']}" if namespaced(k)
                               else f"{k}/{md['name']}")
            return out
        if c.tool != "kubectl":
            return out
        ns = c.ns or self.ns
        for k, nm in c.targets():
            if k in ("*", "release") or not nm:
                continue
            out.append(f"{k}/{ns}/{nm}" if namespaced(k) else f"{k}/{nm}")
        if c.verb in ("get", "describe", "top", "logs") and not out and c.ns and not c.all_ns:
            out.append(f"namespace/{c.ns}")
        return out[:10]

    def where(self) -> str:
        if self.mk:
            return f"minikube {self.mk} · {self.mk_driver or 'docker'}" + (f" · {self.mk_host}" if self.mk_host else "")
        s = re.sub(r"^https?://", "", self.server or "")
        return (s or self.context)[:80]

    def describe(self) -> str:
        return f"kubernetes {self.version}".strip()

    @staticmethod
    def node(nid: str, parent: Optional[str], kind: str, name: str, detail: str = "", path: str = "", **meta) -> dict:
        return {"id": nid, "parent": parent, "kind": kind, "name": name, "detail": detail, "path": path or name,
                "meta": {k: jsafe(v) for k, v in meta.items() if v is not None}}

    # ----- run a command
    def prepare(self, c: Cmd, display: bool = True) -> List[str]:
        """The args as they run: the cluster's namespace when none is given, logs with timestamps (and the last
        lines only when shown), helm listings as JSON."""
        args = list(c.args)
        if c.tool == "helm":
            if c.verb in ("list", "ls", "history", "hist", "status") and not c.output:
                args += ["-o", "json"]
            if not c.ns and c.verb not in ("repo", "search", "version", "env", "show", "inspect", "template", "lint",
                                           "pull", "fetch", "dependency", "dep", "package", "verify") and \
                    not c.has("-A", "--all-namespaces") and self.cfg.get("namespace"):
                args += ["-n", self.ns]
            return args
        if not c.ns and not c.all_ns and self.cfg.get("namespace") and c.verb not in (
                "version", "api-resources", "api-versions", "cluster-info", "explain", "config", "kustomize",
                "cordon", "uncordon", "drain", "taint") and not (c.verb == "get" and c.has("--raw")):
            args += ["-n", self.ns]
        if c.verb == "logs":
            if not c.has("--timestamps"):
                args.append("--timestamps")
            if display and not c.has("--tail", "--since", "--since-time"):
                args.append(f"--tail={self.LOG_TAIL}")
            if (c.has("-l", "--selector") or c.has("--all-containers")) and not c.has("--prefix"):
                args.append("--prefix")
        if c.verb == "wait" and not c.has("--timeout"):
            args.append(f"--timeout={int(self.timeout)}s")
        return args

    def run(self, q, write: bool = False) -> dict:
        c = parse(q)
        classify_cmd(c)
        args = self.prepare(c)
        rc, out, err, ms = self.exe(c.tool, args, c.stdin, timeout=self.timeout if c.verb != "wait" else
                                    self.timeout + 60)
        if c.verb == "diff" and c.tool == "kubectl" and rc == 1:
            rc = 0
        if rc != 0:
            raise KubeError(clean_err(err or out or f"exit {rc}"))
        res = self.shape(c, out, err, ms)
        w = warn_lines(err)
        if w:
            res["note"] = ((res.get("note") + " · ") if res.get("note") else "") + " · ".join(w)
        return res

    def target_text(self, c: Cmd) -> str:
        t = c.targets()
        ns = c.ns or self.ns
        return ", ".join(f"{k}/{n}" if k != "pod" else n for k, n in t) + (f" -n {ns}" if t else "") or \
            " ".join(c.rest[:2])

    def shape(self, c: Cmd, out: str, err: str, ms: float) -> dict:
        """kubectl's output as a DATA result: rows (its tables, helm's JSON lists), docs (-o json), logs, text
        (describe, yaml, diff, the rest) — secrets masked."""
        o = c.output
        if c.tool == "helm":
            if c.verb in ("list", "ls", "history", "hist") and (not o or o == "json"):
                try:
                    recs = json.loads(out or "[]") or []
                except ValueError:
                    recs = []
                if isinstance(recs, list) and (not recs or isinstance(recs[0], dict)):
                    keys = list(dict.fromkeys(k for r in recs[:50] for k in r)) or ["name", "namespace", "status"]
                    return rows_result(keys, [], [[r.get(k) for k in keys] for r in recs], self.fetch, ms,
                                       total=len(recs))
            if c.verb == "status" and (not o or o == "json"):
                try:
                    d = json.loads(out)
                    info = d.get("info") or {}
                    text = (f"release {d.get('name')} · namespace {d.get('namespace')} · revision {d.get('version')}"
                            f" · {info.get('status')} · chart {((d.get('chart') or {}).get('metadata') or {}).get('name')}"
                            f"-{((d.get('chart') or {}).get('metadata') or {}).get('version')}\n"
                            f"deployed {info.get('last_deployed')} · {info.get('description') or ''}\n"
                            + (info.get("notes") or ""))
                    return dict(text_result(mask_text(text)[:self.KEEP_CHARS], ms), fmt="describe")
                except (ValueError, AttributeError):
                    pass
            fmt = "yaml" if c.verb in ("get", "template", "show", "inspect") else ""
            return self.text(mask_text(out) if fmt else mask_cmd(out), ms, fmt)
        v = c.verb
        if v == "logs":
            lines = out.splitlines()
            res = {"kind": "logs", "lines": lines[-self.KEEP_LINES:], "target": self.target_text(c),
                   "ms": round(ms, 1)}
            if len(lines) > self.KEEP_LINES:
                res.update(truncated=True, note=f"kept the last {self.KEEP_LINES} of {len(lines)} lines")
            return res
        if o.startswith("json") and o == "json":
            try:
                d = json.loads(out or "{}")
            except ValueError:
                return self.text(mask_cmd(out), ms)
            items = d.get("items") if isinstance(d.get("items"), list) else [d]
            kinds = c.kinds()
            items = [mask_obj(x, "Secret" if kinds and kinds[0] == "secret" else "") for x in items]
            return {"kind": "docs", "rows": items[:self.fetch], "total": len(items),
                    "truncated": len(items) > self.fetch, "ms": round(ms, 1), "view": "doc"}
        if o.startswith("yaml"):
            return self.text(self.yaml_masked(out, c), ms, "yaml")
        if v in ("describe",):
            return self.text(mask_text(out), ms, "describe")
        if v == "diff":
            return self.text(mask_text(out) or "no differences", ms, "diff")
        if v in ("get", "top", "events", "api-resources", "rollout") and (not o or o == "wide" or
                                                                           o.startswith("custom-columns")):
            names, rows = table_rows(out)
            if names:
                vals = [[cell_value(n, x) for n, x in zip(names, r)] for r in rows]
                if any(k == "secret" for k in c.kinds()):
                    pass     # a table of secrets shows names, types and key counts: no values
                return rows_result(names, [], vals, self.fetch, ms, total=len(vals))
            if not out.strip():
                note = (err or "").strip().split("\n")[0] or "no resources found"
                return rows_result(["NAME"], [], [], self.fetch, ms, note=note, total=0)
        if v == "config":
            return self.text(mask_text(out), ms, "yaml")
        return self.text(mask_cmd(out.strip() or (err or "").strip() or "done"), ms)

    def text(self, text: str, ms: float, fmt: str = "") -> dict:
        res = text_result(text[:self.KEEP_CHARS], ms)
        if fmt:
            res["fmt"] = fmt
        if len(text) > self.KEEP_CHARS:
            res.update(truncated=True, note=f"kept the first {self.KEEP_CHARS} of {len(text)} characters")
        return res

    @staticmethod
    def yaml_masked(out: str, c: Optional[Cmd] = None) -> str:
        try:
            import yaml
            docs = list(yaml.safe_load_all(out))
            sec = "Secret" if c is not None and any(k == "secret" for k in c.kinds()) else ""
            docs = [mask_obj(d, sec) for d in docs]
            return "---\n".join(yaml.safe_dump(d, sort_keys=False, default_flow_style=False, allow_unicode=True)
                                for d in docs if d is not None)
        except Exception:
            return mask_text(out)

    # ----- explain: what a write would do; what a field is
    def explain(self, q, analyze: bool = False) -> dict:
        c = parse(q)
        level, why = classify_cmd(c)
        t0 = time.perf_counter()
        if c.tool == "helm":
            if c.verb in ("install", "upgrade"):
                rc, out, err, ms = self.exe("helm", self.prepare(c) + ["--dry-run"], c.stdin)
                if rc != 0:
                    raise KubeError(clean_err(err or out))
                return dict(self.text(mask_text(out), ms, "yaml"), note=f"helm {c.verb} --dry-run: nothing changed")
            return self.text(f"helm {c.verb}: explain shows a dry run of helm install / upgrade", 0)
        if level == "read":
            if c.verb == "explain":
                return self.run(q)
            ks = [k for k in c.kinds() if k in KINDS]
            if ks:
                rc, out, err, ms = self.exe("kubectl", ["explain", KINDS[ks[0]][0].split(".")[0]])
                if rc == 0:
                    return dict(self.text(out, ms), note=f"what a {ks[0]} is (kubectl explain {ks[0]}); explain a "
                                                          "write to see what it would change")
            return self.text("explain shows what a write would change (a server dry run and a diff), or what a "
                             "field means: explain deployment.spec.strategy", 0)
        if c.verb in ("exec", "cp", "drain", "debug", "certificate"):
            return self.text(f"{c.verb} has no dry run: kuka asks before it runs it", 0)
        if c.verb in ("apply", "create", "replace") and (c.stdin or c.has("-f", "--filename", "-k", "--kustomize")):
            dargs = ["diff"] + [a for a in self.prepare(c)[1:] if a not in ("--prune", "--force")]
            rc, out, err, ms = self.exe("kubectl", dargs, c.stdin)
            if rc > 1:
                raise KubeError(clean_err(err or out))
            dry = self.dry_run(c)
            return dict(self.text(mask_text(out) if out.strip() else "no differences: it is already so", ms, "diff"),
                        note=f"server dry run: {clip_text(dry, 300)}", ms=round((time.perf_counter() - t0) * 1000, 1))
        tg = [(k, n) for k, n in c.targets() if k in KINDS and n]
        before = None
        if len(tg) == 1 and c.verb not in ("delete",):
            k, n = tg[0]
            try:
                before = self.kjson(["get", f"{KINDS[k][0]}/{n}"] + (["-n", c.ns or self.ns] if namespaced(k) else []))
            except KubeError:
                before = None
        args = self.prepare(c) + ["--dry-run=server"]
        if before is not None and c.verb not in ("cordon", "uncordon", "taint"):
            args += ["-o", "json"]
        rc, out, err, ms = self.exe("kubectl", args, c.stdin)
        if rc != 0:
            raise KubeError(clean_err(err or out))
        if before is not None:
            try:
                after = json.loads(out)
            except ValueError:
                after = None
            if isinstance(after, dict) and c.verb == "scale" and re.fullmatch(r"\d+", c.flag("--replicas") or ""):
                after = json.loads(json.dumps(before))      # scale's dry run prints the object as it was
                after.setdefault("spec", {})["replicas"] = int(c.flag("--replicas"))
            if isinstance(after, dict):
                import difflib
                a, b = self.plain_yaml(before), self.plain_yaml(after)
                d = "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"{tg[0][0]}/{tg[0][1]} now",
                                                 "after (server dry run)", n=3))
                return dict(self.text(mask_text(d) if d else "no differences: it is already so", ms, "diff"),
                            note=f"server dry run of {c.verb}: nothing changed")
        return dict(self.text(mask_cmd(out.strip() or "accepted"), ms), note=f"server dry run of {c.verb}: nothing "
                                                                             "changed")

    def dry_run(self, c: Cmd) -> str:
        rc, out, err, _ = self.exe("kubectl", self.prepare(c) + ["--dry-run=server"], c.stdin)
        return (out.strip() if rc == 0 else "refused: " + clean_err(err or out))[:600]

    @staticmethod
    def plain_yaml(o: dict) -> str:
        o = json.loads(json.dumps(o))
        md = o.get("metadata") or {}
        for k in ("resourceVersion", "generation", "managedFields", "uid", "creationTimestamp", "selfLink"):
            md.pop(k, None)
        (md.get("annotations") or {}).pop(LAST_APPLIED, None)
        o.pop("status", None)
        try:
            import yaml
            return yaml.safe_dump(mask_obj(o), sort_keys=True, default_flow_style=False)
        except Exception:
            return json.dumps(mask_obj(o), indent=2, sort_keys=True)

    def bench(self, q, n: int) -> List[float]:
        times = []
        t_end = time.time() + max(5.0, self.timeout)
        for _ in range(max(1, n)):
            t0 = time.perf_counter()
            self.run(q)
            times.append((time.perf_counter() - t0) * 1000)
            if time.time() > t_end:
                break
        return times

    # ----- the resource tree (SCHEMA)
    SCHEMA_GET = ("nodes", "namespaces", "deployments.apps", "statefulsets.apps", "daemonsets.apps", "cronjobs.batch",
                  "jobs.batch", "pods", "services", "endpointslices.discovery.k8s.io",
                  "ingresses.networking.k8s.io", "configmaps", "persistentvolumeclaims", "persistentvolumes",
                  "storageclasses.storage.k8s.io", "horizontalpodautoscalers.autoscaling")

    def fetch_all(self) -> Tuple[Dict[str, List[dict]], List[str]]:
        """Everything the tree shows, in one kubectl call when the cluster allows it (else kind by kind: what is
        forbidden or missing is skipped and said)."""
        by: Dict[str, List[dict]] = {}
        missed = []
        try:
            d = self.kjson(["get", ",".join(self.SCHEMA_GET), "-A"], timeout=max(self.timeout, 90))
            for it in d.get("items") or []:
                by.setdefault(kind_of(it.get("kind")), []).append(it)
        except KubeError:
            for r in self.SCHEMA_GET:
                try:
                    d = self.kjson(["get", r, "-A"], timeout=max(self.timeout, 60))
                    by.setdefault(kind_of(r), []).extend(d.get("items") or [])
                except KubeError as e:
                    missed.append(f"{r.split('.')[0]} ({clip_text(str(e), 60)})")
        rc, out, err, _ = self.exe("kubectl", ["get", "secrets", "-A", "--no-headers", "-o",
                                               "custom-columns=NS:.metadata.namespace,NAME:.metadata.name,TYPE:.type"])
        if rc == 0:
            by["secret"] = [{"metadata": {"namespace": p[0], "name": p[1]}, "type": p[2] if len(p) > 2 else ""}
                            for p in (ln.split() for ln in out.splitlines()) if len(p) >= 2]
        else:
            missed.append("secrets (" + clip_text(clean_err(err), 60) + ")")
        try:
            d = self.kjson(["get", "customresourcedefinitions.apiextensions.k8s.io"], timeout=60)
            by["crd"] = d.get("items") or []
        except KubeError:
            pass
        return by, missed

    def schema(self) -> List[dict]:
        with self.lock:
            self.connect()
        c = self.name
        by, missed = self.fetch_all()
        now = time.time()
        pods = [pod_row(p, now) for p in by.get("pod") or []]
        nodes_ = [node_row(n) for n in by.get("node") or []]
        eps = endpoint_counts(by.get("endpointslice") or [])
        problems = [p for p in pods if pod_problem(p)]
        ready_nodes = sum(1 for n in nodes_ if n["ready"])
        out = [self.node(c, None, "conn", c, f"k8s {self.version} · {ready_nodes}/{len(nodes_)} nodes ready · "
                         f"{len(pods)} pods" + (f" · ⚠ {len(problems)} not well" if problems else "") +
                         (f" · no access: {', '.join(missed)[:120]}" if missed else ""),
                         c, engine=ENGINE, version=self.version, context=self.context, server=self.where(),
                         nodes=len(nodes_), pods=len(pods), problems=len(problems))]
        # nodes
        gid = f"{c}/group/nodes"
        out.append(self.node(gid, c, "group", "nodes", f"{ready_nodes} of {len(nodes_)} ready", "nodes"))
        per_node: Dict[str, List[dict]] = {}
        for p in pods:
            per_node.setdefault(p["node"], []).append(p)
        for n in sorted(nodes_, key=lambda x: x["name"]):
            ps = [p for p in per_node.get(n["name"], []) if p["phase"] in ("Running", "Pending")]
            req = sum(p["cpu_req_m"] for p in ps)
            mreq = sum(p["mem_req"] for p in ps)
            bits = ["Ready" if n["ready"] else f"NOT READY ({n['ready_reason'] or '?'})", n["roles"], n["version"],
                    f"{n['cpu_alloc_m'] / 1000:g} cpu · {human_bytes(n['mem_alloc'])}",
                    f"{len(ps)} pods", f"req cpu {100 * req / max(n['cpu_alloc_m'], 1):.0f}% mem "
                                       f"{100 * mreq / max(n['mem_alloc'], 1):.0f}%"]
            if n["pressure"]:
                bits.append("⚠ " + ",".join(n["pressure"]))
            if n["unschedulable"]:
                bits.append("cordoned")
            out.append(self.node(f"{c}/node/{n['name']}", gid, "node", n["name"], " · ".join(bits), n["name"],
                                 ready=n["ready"], pressure=n["pressure"], unschedulable=n["unschedulable"],
                                 roles=n["roles"], version=n["version"], cpu_alloc_m=n["cpu_alloc_m"],
                                 mem_alloc=n["mem_alloc"], pods=len(ps), cpu_req_m=req, mem_req=mreq,
                                 taints=n["taints"][:6], zone=n["zone"], type=n["type"]))
        # namespaces and what is in them
        by_ns: Dict[str, Dict[str, List[dict]]] = {}
        for k in TREE_KINDS:
            for o in by.get(k) or []:
                ns = (o.get("metadata") or {}).get("namespace") or ""
                by_ns.setdefault(ns, {}).setdefault(k, []).append(o)
        nss = sorted({(o.get("metadata") or {}).get("name") for o in by.get("namespace") or []} | set(by_ns) - {""})
        pods_by = {(p["ns"], p["name"]): p for p in pods}
        for ns in nss:
            nid = f"{c}/namespace/{ns}"
            kinds = by_ns.get(ns, {})
            nprob = sum(1 for p in problems if p["ns"] == ns)
            nsobj = next((o for o in by.get("namespace") or [] if o["metadata"]["name"] == ns), {})
            phase = (nsobj.get("status") or {}).get("phase") or ""
            counts = [f"{len(v)} {k if k != 'pod' else 'pods'}" for k, v in kinds.items() if k in
                      ("deployment", "statefulset", "daemonset", "cronjob", "pod", "service")]
            out.append(self.node(nid, c, "namespace", ns, " · ".join(counts) + (f" · ⚠ {nprob}" if nprob else "") +
                                 (f" · {phase}" if phase and phase != "Active" else ""), ns,
                                 problems=nprob, phase=phase))
            for k in TREE_KINDS:
                objs = kinds.get(k) or []
                if not objs:
                    continue
                gk = f"{c}/group/{ns}/{k}"
                plural = KINDS[k][0].split(".")[0]
                out.append(self.node(gk, nid, "group", plural, str(len(objs)), f"{ns}/{plural}"))
                for o in sorted(objs, key=lambda x: (x.get("metadata") or {}).get("name") or ""):
                    out.append(self.tree_node(c, gk, k, ns, o, pods_by, eps))
        # cluster-wide
        cw = [(k, o) for k in CLUSTER_TREE for o in by.get(k) or []]
        if cw:
            gw = f"{c}/group/cluster"
            out.append(self.node(gw, c, "group", "cluster-wide", " · ".join(
                f"{len(by.get(k) or [])} {k}" for k in CLUSTER_TREE if by.get(k)), "cluster-wide"))
            for k in CLUSTER_TREE:
                objs = by.get(k) or []
                if not objs:
                    continue
                gk = f"{gw}/{k}"
                out.append(self.node(gk, gw, "group", KINDS[k][0].split(".")[0], str(len(objs)), k))
                for o in sorted(objs, key=lambda x: (x.get("metadata") or {}).get("name") or "")[:400]:
                    out.append(self.tree_node(c, gk, k, "", o, pods_by, eps))
        return out

    def tree_node(self, c: str, parent: str, k: str, ns: str, o: dict, pods_by: dict, eps: dict) -> dict:
        md, sp, st = o.get("metadata") or {}, o.get("spec") or {}, o.get("status") or {}
        nm = md.get("name") or "?"
        path = f"{ns}/{nm}" if ns else nm
        nid = f"{c}/{k}/{path}"
        meta: dict = {"ns": ns or None, "age": age(md.get("creationTimestamp")), "created": md.get("creationTimestamp")}
        detail = ""
        if k in WORKLOADS:
            w = workload_row(k, o)
            meta.update({x: w.get(x) for x in ("desired", "ready", "available", "updated", "paused", "strategy",
                                               "failed", "succeeded", "active", "schedule", "suspend", "last",
                                               "job_failed", "done", "owner", "generation", "observed")})
            meta["containers"] = w["containers"]
            meta["selector"] = w["selector"]
            meta["conditions"] = {t: x for t, x in w["conditions"].items() if x["status"] != "True" or
                                  t in ("Failed",)} or None
            imgs = ", ".join(sorted({x["image"].rsplit("/", 1)[-1] for x in w["containers"] if x.get("image")}))
            if k == "cronjob":
                detail = f"{w['schedule']}" + (" · suspended" if w["suspend"] else "") + \
                    (f" · last {age(w['last'])} ago" if w["last"] else " · never ran") + f" · {imgs}"
            elif k == "job":
                detail = (f"{w['succeeded']}/{w['desired']} done" + (f" · {w['failed']} failed" if w["failed"] else "")
                          + (f" · {w['active']} running" if w["active"] else "") + f" · {imgs}")
            else:
                detail = f"{w['ready']}/{w['desired']} ready" + \
                    (f" · {w['available']} available" if w["available"] != w["ready"] else "") + \
                    (" · paused" if w.get("paused") else "") + f" · {imgs}"
        elif k == "pod":
            p = pods_by.get((ns, nm)) or pod_row(o)
            meta.update({x: p.get(x) for x in ("status", "ready", "restarts", "reason", "last_reason", "exit_code",
                                               "last_at", "node", "owner", "qos", "cpu_req_m", "mem_req",
                                               "cpu_lim_m", "mem_lim")})
            meta["problem"] = pod_problem(p) or None
            meta["containers"] = containers_of(sp)
            detail = f"{p['status']} · {p['ready']}" + (f" · ↻{p['restarts']}" if p["restarts"] else "") + \
                (f" (last {p['last_reason']})" if p["last_reason"] else "") + (f" · {p['node']}" if p["node"] else "")
        elif k == "service":
            s = svc_row(o, eps)
            meta.update({x: s.get(x) for x in ("type", "cluster_ip", "ports", "selector", "external", "ep_ready",
                                               "ep_not_ready")})
            detail = f"{s['type']} {s['cluster_ip']} · {s['ports']}" + (f" · {s['external']}" if s["external"] else "")\
                + (f" · {s['ep_ready']} endpoints" if s["ep_ready"] is not None else
                   (" · no endpoints" if s["selector"] else ""))
        elif k == "ingress":
            rules = sp.get("rules") or []
            hosts = [r.get("host") or "*" for r in rules]
            meta.update(hosts=hosts, cls=sp.get("ingressClassName"), tls=bool(sp.get("tls")),
                        backends=sorted({((p.get("backend") or {}).get("service") or {}).get("name") or "?"
                                         for r in rules for p in ((r.get("http") or {}).get("paths") or [])}))
            detail = ", ".join(hosts[:3]) + (" · tls" if sp.get("tls") else "") + \
                (f" · {sp.get('ingressClassName')}" if sp.get("ingressClassName") else "")
        elif k == "configmap":
            keys = sorted(list((o.get("data") or {}).keys()) + list((o.get("binaryData") or {}).keys()))
            meta.update(keys=keys[:30])
            detail = f"{len(keys)} keys" + (f": {', '.join(keys[:4])}" if keys else "")
        elif k == "secret":
            meta.update(type=o.get("type"))
            detail = str(o.get("type") or "")
        elif k == "pvc":
            meta.update(phase=st.get("phase"), capacity=(st.get("capacity") or {}).get("storage"),
                        request=((sp.get("resources") or {}).get("requests") or {}).get("storage"),
                        cls=sp.get("storageClassName"), volume=sp.get("volumeName"), modes=sp.get("accessModes"))
            detail = f"{st.get('phase')} · {meta['capacity'] or meta['request'] or '?'} · {meta['cls'] or ''}"
        elif k == "pv":
            claim = sp.get("claimRef") or {}
            meta.update(phase=st.get("phase"), capacity=(sp.get("capacity") or {}).get("storage"),
                        cls=sp.get("storageClassName"), claim=f"{claim.get('namespace')}/{claim.get('name')}"
                        if claim else None, reclaim=sp.get("persistentVolumeReclaimPolicy"))
            detail = f"{st.get('phase')} · {meta['capacity']} · {meta['claim'] or 'unclaimed'} · {meta['reclaim']}"
        elif k == "storageclass":
            dflt = (md.get("annotations") or {}).get("storageclass.kubernetes.io/is-default-class") == "true"
            meta.update(provisioner=o.get("provisioner"), default=dflt)
            detail = f"{o.get('provisioner')}" + (" · default" if dflt else "")
        elif k == "hpa":
            ref = sp.get("scaleTargetRef") or {}
            meta.update(min=sp.get("minReplicas", 1), max=sp.get("maxReplicas"), current=st.get("currentReplicas"),
                        desired=st.get("desiredReplicas"), target=f"{kind_of(ref.get('kind'))}/{ref.get('name')}")
            detail = f"{meta['target']} · {meta['current']} of {meta['min']}–{meta['max']}"
        elif k == "crd":
            meta.update(group=sp.get("group"), scope=sp.get("scope"))
            detail = f"{sp.get('group')} · {sp.get('scope')}"
        if meta.get("age"):
            detail = (detail + f" · {meta['age']}").strip(" ·")
        return self.node(nid, parent, k, nm, detail, path, **meta)

    # ----- built-in diagnostics
    def stats(self, topic: str, obj: str = "") -> dict:
        topic = (topic or "problems").lower()
        fn = getattr(self, "st_" + topic, None)
        if fn is None or topic not in self.TOPICS:
            return text_result(f"no stats topic {topic!r} (topics: {', '.join(self.TOPICS)})")
        with self.lock:
            self.connect()
        t0 = time.perf_counter()
        ns, flt = self.obj_filter(obj)
        res = fn(ns, flt)
        res["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        res["topic"] = topic
        if obj:
            res["note"] = ((res.get("note") or "") + f" · for {obj}").strip(" ·")
        return res

    def obj_filter(self, obj: str) -> Tuple[str, str]:
        """An object of the stats call → (namespace, a name filter): web · namespace/web · web/deployment/api ·
        deployment/api (the cluster's namespace)."""
        o = str(obj or "").strip()
        if not o:
            return "", ""
        parts = o.split("/")
        if len(parts) == 1:
            return (o, "") if o not in ("", "*") else ("", "")
        if len(parts) == 2:
            if kind_of(parts[0]) == "namespace":
                return parts[1], ""
            if kind_of(parts[0]) in KINDS:
                return (self.ns if namespaced(kind_of(parts[0])) else ""), parts[1]
            return parts[0], parts[1]
        if kind_of(parts[0]) in KINDS:
            return parts[1], parts[2]
        return parts[0], parts[-1]

    def _rows(self, names: List[str], rows: List[list], note: str = "") -> dict:
        return rows_result(names, [], rows, max(self.fetch, 2000), 0.0, note=note, total=len(rows))

    def st_health(self, ns: str, flt: str) -> dict:
        rows = []
        for path in ("/readyz?verbose", "/livez?verbose"):
            rc, out, err, ms = self.exe("kubectl", ["get", "--raw", path], timeout=15)
            for ln in (out or err).splitlines():
                m = re.match(r"^\[([+-])\](\S+)\s*(.*)$", ln.strip())
                if m:
                    rows.append([path.split("?")[0].strip("/"), m.group(2), m.group(1) == "+", m.group(3) or "ok",
                                 round(ms, 1)])
            if rc != 0 and not rows:
                rows.append([path.split("?")[0].strip("/"), "(api)", False, clean_err(err), round(ms, 1)])
        failed = [r for r in rows if not r[2]]
        return self._rows(["probe", "check", "ok", "detail", "ms"], failed + [r for r in rows if r[2]],
                          note=f"{len(rows) - len(failed)} of {len(rows)} checks pass · server {self.version}")

    def st_nodes(self, ns: str, flt: str) -> dict:
        nodes_ = [node_row(n) for n in self.items("node")]
        pods = [pod_row(p) for p in self.items("pod")]
        top = self.top("nodes") or {}
        rows = []
        for n in nodes_:
            if flt and flt != n["name"]:
                continue
            ps = [p for p in pods if p["node"] == n["name"] and p["phase"] in ("Running", "Pending")]
            req = sum(p["cpu_req_m"] for p in ps)
            mreq = sum(p["mem_req"] for p in ps)
            lim = sum(p["mem_lim"] for p in ps)
            u = top.get(n["name"])
            rows.append([n["name"], n["ready"], n["roles"], n["version"], len(ps), n["pods_cap"],
                         round(n["cpu_alloc_m"]), round(100 * req / max(n["cpu_alloc_m"], 1), 1),
                         round(100 * u[0] / max(n["cpu_alloc_m"], 1), 1) if u else None,
                         mi(n["mem_alloc"]), round(100 * mreq / max(n["mem_alloc"], 1), 1),
                         round(100 * lim / max(n["mem_alloc"], 1), 1),
                         round(100 * u[1] / max(n["mem_alloc"], 1), 1) if u else None,
                         ",".join(n["pressure"]) or None, n["unschedulable"], ";".join(n["taints"][:3]) or None,
                         n["zone"] or None, n["type"] or None, n["age"]])
        return self._rows(["node", "ready", "roles", "version", "pods", "pods_cap", "cpu_alloc_m", "cpu_req_pct",
                           "cpu_used_pct", "mem_alloc_mi", "mem_req_pct", "mem_lim_pct", "mem_used_pct", "pressure",
                           "cordoned", "taints", "zone", "type", "age"], rows,
                          note="" if top else "no metrics-server: usage columns empty")

    def _pods(self, ns: str, flt: str) -> List[dict]:
        ps = [pod_row(p) for p in self.items("pod", ns)]
        if flt:
            ps = [p for p in ps if p["name"] == flt or p["name"].startswith(flt + "-") or
                  p["owner"].split("/")[-1] == flt]
        return ps

    def st_problems(self, ns: str, flt: str) -> dict:
        rows = []
        for p in self._pods(ns, flt):
            why = pod_problem(p)
            if why:
                rows.append([p["ns"], p["name"], why, p["ready"], p["restarts"], p["last_reason"] or None,
                             p["exit_code"], p["owner"] or None, p["node"] or None, p["age"], clip_text(p["message"],
                                                                                                         160) or None])
        rows.sort(key=lambda r: (0 if re.search(r"CrashLoop|OOM|Err|Fail|BackOff|Evicted", str(r[2])) else 1, r[0],
                                 r[1]))
        return self._rows(["namespace", "pod", "problem", "ready", "restarts", "last_reason", "exit_code", "owner",
                           "node", "age", "message"], rows,
                          note="every pod is well" if not rows else f"{len(rows)} pods not well")

    def st_pods(self, ns: str, flt: str) -> dict:
        ps = self._pods(ns, flt)
        top = self.top("pods", ns) or {}
        rows = []
        for p in ps:
            u = top.get(f"{p['ns']}/{p['name']}")
            rows.append([p["ns"], p["name"], p["status"], p["ready"], p["restarts"], p["node"] or None, p["ip"] or None,
                         round(u[0]) if u else None, mi(u[1]) if u else None, round(p["cpu_req_m"]) or None,
                         mi(p["mem_req"]) or None, mi(p["mem_lim"]) or None, p["owner"] or None, p["qos"], p["age"]])
        return self._rows(["namespace", "pod", "status", "ready", "restarts", "node", "ip", "cpu_m", "mem_mi",
                           "cpu_req_m", "mem_req_mi", "mem_lim_mi", "owner", "qos", "age"], rows,
                          note="" if top else "no metrics-server: cpu / mem empty")

    def st_workloads(self, ns: str, flt: str) -> dict:
        rows = []
        for k in ("deployment", "statefulset", "daemonset"):
            for o in self.items(k, ns):
                w = workload_row(k, o)
                if flt and w["name"] != flt:
                    continue
                prog = w["conditions"].get("Progressing") or {}
                avail = w["conditions"].get("Available") or {}
                rows.append([w["ns"], k, w["name"], w["desired"], w["ready"], w["available"], w["updated"],
                             ", ".join(x["image"] for x in w["containers"]), w.get("strategy") or None,
                             prog.get("reason") or None, avail.get("status") or None, w["age"]])
        return self._rows(["namespace", "kind", "name", "desired", "ready", "available", "up_to_date", "images",
                           "strategy", "progressing", "available_cond", "age"], rows)

    def st_events(self, ns: str, flt: str) -> dict:
        evs = self.items("event", ns, field="type=Warning")
        rows = []
        for e in evs:
            io_ = e.get("involvedObject") or e.get("regarding") or {}
            if flt and io_.get("name") != flt and not str(io_.get("name") or "").startswith(flt + "-"):
                continue
            last = e.get("lastTimestamp") or e.get("eventTime") or (e.get("metadata") or {}).get("creationTimestamp")
            rows.append([last or "", io_.get("namespace") or e["metadata"].get("namespace"),
                         f"{kind_of(io_.get('kind'))}/{io_.get('name')}", e.get("reason"), e.get("count") or 1,
                         clip_text(re.sub(r"\s+", " ", str(e.get("message") or e.get("note") or "")), 300)])
        rows.sort(key=lambda r: str(r[0]), reverse=True)
        return self._rows(["last_seen", "namespace", "object", "reason", "count", "message"], rows,
                          note=f"{len(rows)} warning events (events live ~1 h)")

    def st_top(self, ns: str, flt: str) -> dict:
        top = self.top("pods", ns)
        if top is None:
            return text_result("metrics-server is not there: no usage (minikube addons enable metrics-server, or "
                               "its helm chart)")
        rows = []
        for p in self._pods(ns, flt):
            u = top.get(f"{p['ns']}/{p['name']}")
            if not u:
                continue
            rows.append([p["ns"], p["name"], round(u[0]), mi(u[1]), round(p["cpu_req_m"]) or None,
                         round(p["cpu_lim_m"]) or None, mi(p["mem_req"]) or None, mi(p["mem_lim"]) or None,
                         round(100 * u[0] / p["cpu_req_m"], 1) if p["cpu_req_m"] else None,
                         round(100 * u[1] / p["mem_lim"], 1) if p["mem_lim"] else None, p["node"] or None])
        rows.sort(key=lambda r: -(r[3] or 0))
        return self._rows(["namespace", "pod", "cpu_m", "mem_mi", "cpu_req_m", "cpu_lim_m", "mem_req_mi",
                           "mem_lim_mi", "cpu_of_req_pct", "mem_of_lim_pct", "node"], rows)

    def st_capacity(self, ns: str, flt: str) -> dict:
        pods = [p for p in self._pods(ns, flt) if p["phase"] in ("Running", "Pending")]
        agg: Dict[str, List[float]] = {}
        for p in pods:
            a = agg.setdefault(p["ns"], [0, 0, 0, 0, 0, 0])
            a[0] += 1
            a[1] += p["cpu_req_m"]
            a[2] += p["cpu_lim_m"]
            a[3] += p["mem_req"]
            a[4] += p["mem_lim"]
            a[5] += 1 if not p["cpu_req_m"] or not p["mem_req"] else 0
        rows = [[k, int(v[0]), round(v[1]), round(v[2]), mi(v[3]), mi(v[4]), int(v[5])] for k, v in agg.items()]
        rows.sort(key=lambda r: -r[2])
        nodes_ = [node_row(n) for n in self.items("node")] if not ns else []
        cpu = sum(n["cpu_alloc_m"] for n in nodes_)
        mem = sum(n["mem_alloc"] for n in nodes_)
        note = (f"cluster: {cpu / 1000:g} cpu, {human_bytes(mem)} allocatable · requested cpu "
                f"{100 * sum(r[2] for r in rows) / max(cpu, 1):.0f}% · mem {100 * sum(v[3] for v in agg.values()) / max(mem, 1):.0f}%"
                if nodes_ else "")
        return self._rows(["namespace", "pods", "cpu_req_m", "cpu_lim_m", "mem_req_mi", "mem_lim_mi",
                           "pods_without_requests"], rows, note=note)

    def st_services(self, ns: str, flt: str) -> dict:
        try:
            eps = endpoint_counts(self.items("endpointslice", ns))
        except KubeError:
            eps = {}
        rows = []
        for o in self.items("service", ns):
            s = svc_row(o, eps)
            if flt and s["name"] != flt:
                continue
            rows.append([s["ns"], s["name"], s["type"], s["cluster_ip"], s["ports"], s["external"] or None,
                         ",".join(f"{k}={v}" for k, v in s["selector"].items()) or None, s["ep_ready"],
                         s["ep_not_ready"], s["age"]])
        return self._rows(["namespace", "service", "type", "cluster_ip", "ports", "external", "selector",
                           "endpoints_ready", "endpoints_not_ready", "age"], rows)

    def st_storage(self, ns: str, flt: str) -> dict:
        pvcs = self.items("pvc", ns)
        used: Dict[str, List[str]] = {}
        for p in self.items("pod", ns):
            for v in (p.get("spec") or {}).get("volumes") or []:
                cn = (v.get("persistentVolumeClaim") or {}).get("claimName")
                if cn:
                    used.setdefault(f"{p['metadata']['namespace']}/{cn}", []).append(p["metadata"]["name"])
        rows = []
        for o in pvcs:
            md, sp, st = o["metadata"], o.get("spec") or {}, o.get("status") or {}
            if flt and md["name"] != flt:
                continue
            rows.append([md.get("namespace"), md["name"], st.get("phase"), (st.get("capacity") or {}).get("storage"),
                         ((sp.get("resources") or {}).get("requests") or {}).get("storage"), sp.get("storageClassName"),
                         sp.get("volumeName") or None, ",".join(sp.get("accessModes") or []),
                         ", ".join(used.get(f"{md.get('namespace')}/{md['name']}", [])) or None,
                         age(md.get("creationTimestamp"))])
        return self._rows(["namespace", "pvc", "status", "capacity", "requested", "class", "volume", "access",
                           "used_by", "age"], rows)

    def st_rollouts(self, ns: str, flt: str) -> dict:
        rows = []
        for k in ("deployment", "statefulset", "daemonset"):
            for o in self.items(k, ns):
                w = workload_row(k, o)
                if flt and w["name"] != flt:
                    continue
                prog = w["conditions"].get("Progressing") or {}
                md = o.get("metadata") or {}
                rev = (md.get("annotations") or {}).get("deployment.kubernetes.io/revision")
                done = w["updated"] == w["desired"] and w["available"] >= w["desired"] and \
                    (w["observed"] is None or w["observed"] >= (w["generation"] or 0))
                rows.append([w["ns"], k, w["name"], rev, "complete" if done else "in progress",
                             f"{w['updated']}/{w['desired']} updated · {w['available']} available",
                             prog.get("reason") or None, clip_text(prog.get("message"), 160) or None,
                             prog.get("since") or None, bool(w.get("paused"))])
        rows.sort(key=lambda r: (r[4] == "complete", r[0], r[2]))
        return self._rows(["namespace", "kind", "name", "revision", "rollout", "replicas", "reason", "message",
                           "since", "paused"], rows)

    def st_images(self, ns: str, flt: str) -> dict:
        agg: Dict[str, dict] = {}
        for p in self.items("pod", ns):
            for c in (p.get("spec") or {}).get("containers") or []:
                img = c.get("image") or "?"
                a = agg.setdefault(img, {"pods": 0, "ns": set(), "pull": set()})
                a["pods"] += 1
                a["ns"].add(p["metadata"].get("namespace"))
                a["pull"].add(c.get("imagePullPolicy") or "")
        rows = []
        for img, a in sorted(agg.items(), key=lambda kv: -kv[1]["pods"]):
            if flt and flt not in img:
                continue
            tag = img.split("@")[0].rsplit(":", 1)[1] if ":" in img.split("/")[-1] else ""
            rows.append([img, tag or "(none)", a["pods"], ", ".join(sorted(x for x in a["ns"] if x)),
                         ", ".join(sorted(x for x in a["pull"] if x)), tag in ("", "latest") and "@" not in img])
        return self._rows(["image", "tag", "pods", "namespaces", "pull_policy", "floating_tag"], rows)

    def st_jobs(self, ns: str, flt: str) -> dict:
        rows = []
        for k in ("cronjob", "job"):
            for o in self.items(k, ns):
                w = workload_row(k, o)
                if flt and w["name"] != flt:
                    continue
                if k == "cronjob":
                    rows.append([w["ns"], k, w["name"], w["schedule"], "suspended" if w["suspend"] else "active",
                                 w["active"], None, None, w["last"] or None, w["last_ok"] or None, w["age"]])
                else:
                    rows.append([w["ns"], k, w["name"], w.get("owner") or None,
                                 "failed" if w["job_failed"] else "complete" if w["done"] else "running",
                                 w["active"], w["succeeded"], w["failed"], None, None, w["age"]])
        return self._rows(["namespace", "kind", "name", "schedule_or_owner", "state", "active", "succeeded",
                           "failed", "last_schedule", "last_success", "age"], rows)

    def st_quota(self, ns: str, flt: str) -> dict:
        rows = []
        for o in self.items("resourcequota", ns):
            st = o.get("status") or {}
            for r, hard in (st.get("hard") or {}).items():
                usedv = (st.get("used") or {}).get(r)
                h, u = (cpu_m(hard), cpu_m(usedv)) if "cpu" in r else (mem_b(hard), mem_b(usedv)) if \
                    re.search(r"memory|storage", r) else (float(re.sub(r"[^\d.]", "", hard) or 0),
                                                         float(re.sub(r"[^\d.]", "", str(usedv or 0)) or 0))
                rows.append([o["metadata"].get("namespace"), o["metadata"]["name"], r, usedv, hard,
                             round(100 * u / h, 1) if h else None])
        for o in self.items("limitrange", ns):
            for lim in (o.get("spec") or {}).get("limits") or []:
                rows.append([o["metadata"].get("namespace"), o["metadata"]["name"], f"limitrange {lim.get('type')}",
                             json.dumps(lim.get("defaultRequest") or {}), json.dumps(lim.get("default") or {}), None])
        return self._rows(["namespace", "name", "resource", "used", "hard", "used_pct"], rows,
                          note="" if rows else "no resource quotas or limit ranges")

    def st_crds(self, ns: str, flt: str) -> dict:
        rows = []
        for o in self.items("crd"):
            sp = o.get("spec") or {}
            rows.append([o["metadata"]["name"], sp.get("group"), (sp.get("names") or {}).get("kind"), sp.get("scope"),
                         ",".join(v.get("name") for v in sp.get("versions") or [] if v.get("served")),
                         age(o["metadata"].get("creationTimestamp"))])
        return self._rows(["crd", "group", "kind", "scope", "versions", "age"], rows)

    # ----- profile: what a workload's (namespace's, node's, service's) pods look like
    def pods_of(self, node: dict) -> List[dict]:
        k, m = node.get("kind"), node.get("meta") or {}
        path = node.get("path") or ""
        ns, _, nm = path.partition("/") if "/" in path else ("", "", path)
        if k == "namespace":
            return self.items("pod", node.get("name") or path)
        if k == "node":
            return self.items("pod", field=f"spec.nodeName={node.get('name') or path}")
        if k == "service":
            sel = m.get("selector") or {}
            if not sel:
                raise KubeError(f"service {path} has no selector: it has no pods")
            return self.items("pod", ns, selector=",".join(f"{a}={b}" for a, b in sel.items()))
        if k == "cronjob":
            return [p for p in self.items("pod", ns) if owner_of(p.get("metadata") or {}) == f"cronjob/{nm}"]
        sel = m.get("selector") or {}
        if sel:
            return self.items("pod", ns, selector=",".join(f"{a}={b}" for a, b in sel.items()))
        return [p for p in self.items("pod", ns) if owner_of(p.get("metadata") or {}) == f"{k}/{nm}"]

    def profile(self, node: dict, n: int = 5000) -> dict:
        if node.get("kind") not in PROFILABLE:
            raise KubeError(f"profile works on a workload (deployment, statefulset, daemonset, job, cronjob), a "
                            f"namespace, a node or a service (not a {node.get('kind')})")
        with self.lock:
            self.connect()
        t0 = time.perf_counter()
        pods = [pod_row(p) for p in self.pods_of(node)[:n]]
        ns = (node.get("path") or "").split("/")[0] if node.get("kind") not in ("node", "namespace") else \
            (node.get("name") if node.get("kind") == "namespace" else "")
        top = self.top("pods", ns) or {}
        nodes_ = {x["name"]: x for x in (node_row(x) for x in self.items("node"))} if pods else {}
        names = ["pod", "status", "ready", "restarts", "node", "zone", "age_h", "cpu_m", "mem_mi", "cpu_req_m",
                 "mem_req_mi", "mem_lim_mi", "image", "last_reason", "qos", "owner"]
        rows, compact = [], []
        for p in pods:
            u = top.get(f"{p['ns']}/{p['name']}")
            row = [p["name"], p["status"], p["ready"], p["restarts"], p["node"] or None,
                   (nodes_.get(p["node"]) or {}).get("zone") or None, age_h(p["created"]),
                   round(u[0]) if u else None, mi(u[1]) if u else None, round(p["cpu_req_m"]) or None,
                   mi(p["mem_req"]) or None, mi(p["mem_lim"]) or None, ", ".join(p["images"]) or None,
                   p["last_reason"] or None, p["qos"] or None, p["owner"] or None]
            rows.append(row)
            compact.append(dict(zip(names, row)))
        cols = profile_columns(names, rows)
        ms = (time.perf_counter() - t0) * 1000
        res = profile_result(node, cols, len(rows), len(rows), ms, ENGINE,
                             note="" if top else "no metrics-server: no usage")
        res["profile"]["pods"] = compact[:300]
        res["profile"]["metrics"] = bool(top)
        res["profile"]["cluster_nodes"] = len(nodes_)
        return res

    # ----- export: a command's whole output to a file
    def export(self, q, path: str, fmt: str = "", max_rows: int = 0, max_bytes: int = 0, timeout: float = 900,
               cancel=None) -> dict:
        """The whole output of a read: get → csv (its table) / jsonl (one object a line, masked) / raw · logs (no
        --tail but the one asked) → raw / records (ts, level, line) · the rest → raw (masked)."""
        c = parse(q)
        if classify_cmd(c)[0] != "read":
            raise KubeError("export writes a read's output only")
        fmt = fmt or export_format(c)
        args = self.prepare(c, display=False)
        if c.verb == "get" and fmt == "jsonl" and c.output not in ("json",):
            args = [a for i, a in enumerate(args) if not (a in ("-o", "--output") or a.startswith(("-o=", "--output="))
                                                          or (i and args[i - 1] in ("-o", "--output")))] + ["-o", "json"]
        if c.tool == "helm" and fmt in ("csv", "jsonl") and "-o" not in args:
            args += ["-o", "json"]
        cmd = self.argv(c.tool, args, timeout)
        sink = Sink(path, fmt, max_rows, max_bytes, cancel)
        level_of = None
        try:
            from kuka_render import log_level as level_of   # noqa: F811 (the same levels DATA colours)
        except Exception:
            pass

        def write(s: Sink):
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if c.stdin else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
            if c.stdin:
                p.stdin.write(c.stdin)
                p.stdin.close()
            killer = threading.Timer(timeout, p.kill)
            killer.start()
            try:
                if c.verb == "logs" and fmt in ("raw", "csv", "jsonl"):
                    for ln in p.stdout:
                        if cancel is not None and cancel.is_set():
                            p.kill()
                            s.check()
                        ln = ln.rstrip("\n")
                        if fmt == "raw":
                            s.line(ln)
                        else:
                            m = re.match(r"^(\[[^\]]+\] )?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) ?(.*)$", ln)
                            rec = {"ts": m.group(2) if m else "", "level": level_of(ln) if level_of else "",
                                   "line": (m.group(3) if m else ln)}
                            if m and m.group(1):
                                rec["source"] = m.group(1).strip()[1:-1]
                            if fmt == "jsonl":
                                s.doc(rec)
                            else:
                                if not s.records:
                                    s.columns(list(rec))
                                s.row(list(rec), list(rec.values()))
                    p.wait()
                    if p.returncode not in (0, None, -9):
                        raise KubeError(clean_err(p.stderr.read()))
                    return
                out = p.stdout.read()
                p.wait()
                if p.returncode != 0 and not (c.verb == "diff" and p.returncode == 1):
                    raise KubeError(clean_err(p.stderr.read() or out))
                if fmt == "raw":
                    text = self.yaml_masked(out, c) if c.output.startswith("yaml") else \
                        json.dumps(mask_obj(json.loads(out)), indent=2, ensure_ascii=False) + "\n" \
                        if c.output == "json" else mask_text(out) if c.verb in ("describe", "config") else out
                    for ln in text.split("\n"):
                        s.line(ln)
                    return
                if "json" in args[-1:] or (c.tool == "helm" and fmt in ("csv", "jsonl")):
                    d = json.loads(out or "{}")
                    items = d if isinstance(d, list) else d.get("items") if isinstance(d.get("items"), list) else [d]
                    sec = "Secret" if any(k == "secret" for k in c.kinds()) else ""
                    if fmt == "jsonl":
                        for it in items:
                            s.doc(mask_obj(it, sec) if c.tool == "kubectl" else it)
                        return
                    keys = None
                    for it in items:
                        rec = flat_record(it) if c.tool == "kubectl" else it
                        if keys is None:
                            keys = list(rec)
                            s.columns(keys)
                        s.row(keys, [rec.get(k) for k in keys])
                    return
                names, rows = table_rows(out)
                if names and fmt == "csv":
                    s.columns(names)
                    for r in rows:
                        s.row(names, r)
                elif names:
                    for r in rows:
                        s.doc(dict(zip(names, r)))
                else:
                    for ln in mask_cmd(out).split("\n"):
                        s.line(ln) if fmt == "raw" else s.doc({"line": ln})
            finally:
                killer.cancel()
                if p.poll() is None:
                    p.kill()

        if fmt == "csv" and c.verb == "logs":
            pass
        return export_run(sink, write)


def export_format(c: Cmd) -> str:
    """raw for what is read as text (logs, describe, yaml), records for what has fields (tables, JSON lists)."""
    if c.verb == "logs" or c.verb in ("describe", "diff", "explain", "config", "version", "cluster-info") or \
            c.output.startswith(("yaml", "jsonpath", "go-template", "name")):
        return "raw"
    if c.output == "json":
        return "jsonl"
    return "csv"


def export_ext(c: Cmd, fmt: str) -> str:
    if fmt != "raw":
        return fmt
    if c.verb == "logs":
        return "log"
    if c.output.startswith("yaml"):
        return "yaml"
    if c.output == "json":
        return "json"
    return "txt"


def flat_record(o: dict) -> dict:
    """A Kubernetes object as one csv record: kind, namespace, name, age, a few status fields."""
    md = o.get("metadata") or {}
    k = kind_of(o.get("kind"))
    rec = {"kind": k, "namespace": md.get("namespace") or "", "name": md.get("name") or "",
           "created": md.get("creationTimestamp") or ""}
    if k == "pod":
        p = pod_row(o)
        rec.update(status=p["status"], ready=p["ready"], restarts=p["restarts"], node=p["node"], ip=p["ip"],
                   owner=p["owner"], last_reason=p["last_reason"])
    elif k in ("deployment", "statefulset", "daemonset", "job", "cronjob"):
        w = workload_row(k, o)
        rec.update(desired=w.get("desired"), ready=w.get("ready"), available=w.get("available"),
                   images=" ".join(x["image"] for x in w["containers"]))
    elif k == "node":
        n = node_row(o)
        rec.update(ready=n["ready"], roles=n["roles"], version=n["version"], pressure=",".join(n["pressure"]))
    elif k == "service":
        s = svc_row(o)
        rec.update(type=s["type"], cluster_ip=s["cluster_ip"], ports=s["ports"])
    elif k == "event":
        io_ = o.get("involvedObject") or {}
        rec.update(type=o.get("type"), reason=o.get("reason"), object=f"{kind_of(io_.get('kind'))}/{io_.get('name')}",
                   count=o.get("count"), last=o.get("lastTimestamp") or o.get("eventTime"),
                   message=o.get("message"))
    else:
        st = o.get("status")
        if isinstance(st, dict) and st.get("phase"):
            rec["phase"] = st["phase"]
    return rec


# ---------------------------------------------------------------- minikube in a container (docker / podman driver)
def _which(name: str, extra: Tuple[str, ...]) -> str:
    p = shutil.which(name)
    if p:
        return p
    for x in extra:
        x = os.path.expanduser(x)
        if os.path.isfile(x) and os.access(x, os.X_OK):
            return x
    return name


DOCKER = os.environ.get("KUKA_DOCKER") or _which("docker", (
    "~/.docker/bin/docker", "/usr/local/bin/docker", "/opt/homebrew/bin/docker",
    "/Applications/Docker.app/Contents/Resources/bin/docker"))
PODMAN = os.environ.get("KUKA_PODMAN") or _which("podman", (
    "/opt/homebrew/bin/podman", "/usr/local/bin/podman", "/opt/podman/bin/podman"))
UNREACH = re.compile(r"connection refused|was refused|unable to connect to the server|dial tcp|no such host|"
                     r"i/o timeout|connection reset|context deadline exceeded|TLS handshake timeout", re.I)
MK_LOCKS: Dict[str, threading.Lock] = {}
MK_RECHECK = 5.0          # s between two docker inspects of a minikube container (its port changes at each start)


def container_cli(driver: str) -> str:
    return PODMAN if driver == "podman" else DOCKER


def minikube_home() -> str:
    """minikube's own rule: $MINIKUBE_HOME (a .minikube folder, or the folder that holds one), else ~/.minikube."""
    h = os.environ.get("MINIKUBE_HOME") or ""
    if not h:
        return os.path.expanduser("~/.minikube")
    h = os.path.expanduser(h).rstrip("/")
    return h if os.path.basename(h) == ".minikube" else os.path.join(h, ".minikube")


def minikube_profiles() -> Dict[str, dict]:
    """The minikube profiles that run in a container (driver docker or podman): profile → {driver, container, port,
    ip, version, ca, cert, key}, from <minikube home>/profiles/<p>/config.json (minikube's files; no API call)."""
    home = minikube_home()
    pd = os.path.join(home, "profiles")
    out: Dict[str, dict] = {}
    try:
        names = sorted(os.listdir(pd))
    except OSError:
        return out
    for p in names:
        try:
            with open(os.path.join(pd, p, "config.json")) as f:
                c = json.load(f)
        except (OSError, ValueError):
            continue
        drv = str(c.get("Driver") or "").lower()
        if drv not in ("docker", "podman") or not isinstance(c, dict):
            continue
        name = str(c.get("Name") or p)
        nodes = [n for n in c.get("Nodes") or [] if isinstance(n, dict)]
        cp = next((n for n in nodes if n.get("ControlPlane")), nodes[0] if nodes else {})
        node = str(cp.get("Name") or "")
        out[name] = {"profile": name, "driver": drv, "container": name if not node else f"{name}-{node}",
                     "port": int(cp.get("Port") or c.get("APIServerPort") or 8443), "ip": str(cp.get("IP") or ""),
                     "version": str((c.get("KubernetesConfig") or {}).get("KubernetesVersion") or ""),
                     "ca": os.path.join(home, "ca.crt"), "cert": os.path.join(pd, p, "client.crt"),
                     "key": os.path.join(pd, p, "client.key")}
    return out


def container_state(driver: str, container: str, port: int) -> dict:
    """{state: running|exited|created|paused|…|missing|no-daemon|no-cli, host: the published 127.0.0.1:<port> of the
    API, ip: the container's own address, error} — by docker / podman inspect."""
    fmt = "{{json .State}}\t{{json .NetworkSettings}}"
    try:
        p = subprocess.run([container_cli(driver), "inspect", "-f", fmt, container], capture_output=True, text=True,
                           timeout=20, stdin=subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError):
        return {"state": "no-cli", "host": "", "ip": "", "error": f"no {driver} CLI (KUKA_DOCKER / KUKA_PODMAN)"}
    except subprocess.TimeoutExpired:
        return {"state": "no-daemon", "host": "", "ip": "", "error": f"{driver} inspect timed out: is {driver} running?"}
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        if re.search(r"no such (object|container)|not found|no container with", err, re.I) and \
                not re.search(r"daemon|socket|connect", err, re.I):
            return {"state": "missing", "host": "", "ip": "",
                    "error": f"no {driver} container {container!r} (minikube delete removed it? minikube start -p … "
                             "makes it again)"}
        first = err.splitlines()[0][:200] if err else f"exit {p.returncode}"
        return {"state": "no-daemon", "host": "", "ip": "", "error": f"{driver} does not answer: {first}"}
    try:
        st_s, net_s = p.stdout.strip().split("\t", 1)
        st, net = json.loads(st_s) or {}, json.loads(net_s) or {}
    except ValueError:
        return {"state": "missing", "host": "", "ip": "", "error": f"{driver} inspect printed no JSON"}
    binds = [b for b in ((net.get("Ports") or {}).get(f"{port}/tcp") or []) if isinstance(b, dict) and b.get("HostPort")]
    binds.sort(key=lambda b: 0 if str(b.get("HostIp") or "") in ("127.0.0.1", "0.0.0.0", "") else 1)
    host = ""
    if binds:
        hi = str(binds[0].get("HostIp") or "")
        hi = "127.0.0.1" if hi in ("", "0.0.0.0") else "[::1]" if hi in ("::", "::1") else hi
        host = f"{hi}:{binds[0]['HostPort']}"
    nets = [v for v in (net.get("Networks") or {}).values() if isinstance(v, dict) and v.get("IPAddress")]
    ip = str(nets[0].get("IPAddress")) if nets else ""
    gw = str(nets[0].get("Gateway") or "") if nets else ""
    return {"state": str(st.get("Status") or "unknown").lower(), "host": host, "ip": ip, "gw": gw, "error": ""}


def container_exec(driver: str, container: str, cmd: List[str], timeout: float = 60) -> Tuple[int, str]:
    try:
        p = subprocess.run([container_cli(driver), "exec", container] + cmd, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return p.returncode, (p.stdout or p.stderr or "").strip()


# minikube start puts these names in the node's /etc/hosts; a plain container start may have lost them
MK_HOSTS = (r't=$(printf "\t"); '
            r'h=$(grep -v -e "${t}control-plane.minikube.internal$" -e "${t}host.minikube.internal$" /etc/hosts); '
            r'{ printf "%s\n" "$h"; printf "%s\tcontrol-plane.minikube.internal\n" "$1"; '
            r'if [ -n "$2" ]; then printf "%s\thost.minikube.internal\n" "$2"; fi; } > /tmp/kuka.hosts && '
            r'cat /tmp/kuka.hosts > /etc/hosts && rm -f /tmp/kuka.hosts')


def write_kubeconfig(path: str, profile: str, server: str, info: dict) -> bool:
    """kuka's own kubeconfig for a minikube profile (mode 600): the server as it is now, minikube's certificate files
    by path (their content stays in minikube's folder). True when it changed."""
    doc = {"apiVersion": "v1", "kind": "Config", "current-context": profile, "preferences": {},
           "clusters": [{"name": profile, "cluster": {"server": server, "certificate-authority": info["ca"]}}],
           "users": [{"name": profile, "user": {"client-certificate": info["cert"], "client-key": info["key"]}}],
           "contexts": [{"name": profile, "context": {"cluster": profile, "user": profile}}]}
    body = (f"# kuka's kubeconfig for minikube profile {profile} ({info['driver']} driver): written again whenever "
            f"{info['driver']} publishes its API on another port\n" + json.dumps(doc, indent=2) + "\n")
    try:
        with open(path) as f:
            if f.read() == body:
                return False
    except OSError:
        pass
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.replace(tmp, path)
    return True


# ---------------------------------------------------------------- clusters from the kubeconfig files
LOCAL_CTX = re.compile(r"^(minikube|kind-|k3d-|docker-desktop|docker-for-desktop|rancher-desktop|orbstack|colima|"
                       r"microk8s|k3s)", re.I)
PROD = re.compile(r"(^|[^a-z])(prod|prd|production|live)([^a-z]|$)", re.I)


def kubeconfig_files() -> List[str]:
    """$KUBECONFIG's files (else ~/.kube/config) and the ~/.kube/config.* files next to it."""
    env = os.environ.get("KUBECONFIG")
    files = [f for f in (env.split(os.pathsep) if env else [os.path.expanduser("~/.kube/config")]) if f]
    d = os.path.expanduser("~/.kube")
    if not env and os.path.isdir(d):
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if f.startswith("config.") and os.path.isfile(p) and not f.endswith((".lock", ".bak", ".swp", "~")) and \
                    os.path.getsize(p) < 2 * 1024 * 1024:
                files.append(p)
    return [f for f in dict.fromkeys(os.path.expanduser(x) for x in files) if os.path.isfile(f)]


def short_name(ctx: str) -> str:
    """arn:aws:eks:ap-southeast-1:…:cluster/diqit-dev → diqit-dev · gke_proj_zone_name → name."""
    s = str(ctx)
    if s.startswith("arn:aws:eks:") and "/" in s:
        s = s.rsplit("/", 1)[1]
    elif s.startswith("gke_") and s.count("_") >= 3:
        s = s.split("_", 3)[3]
    return re.sub(r"[^\w.-]+", "-", s).strip("-") or "cluster"


def is_local(ctx: str, server: str) -> bool:
    host = re.sub(r"^https?://", "", str(server or "")).split(":")[0].strip("[]")
    return bool(LOCAL_CTX.match(str(ctx))) or host in ("127.0.0.1", "localhost", "::1", "host.docker.internal",
                                                        "kubernetes.docker.internal")


def discover(files: Optional[List[str]] = None) -> Dict[str, dict]:
    """Every context of the kubeconfig files → a cluster (kubectl config view: credentials stay REDACTED, kuka only
    keeps names). Local clusters are watched and read at start; a name that says prod gets guard: prod."""
    default = os.path.expanduser("~/.kube/config")
    out: Dict[str, dict] = {}
    seen = set()
    for f in files if files is not None else kubeconfig_files():
        try:
            p = subprocess.run([KUBECTL, "config", "view", "-o", "json", "--kubeconfig", f], capture_output=True,
                               text=True, timeout=20, stdin=subprocess.DEVNULL)
            v = json.loads(p.stdout or "{}") if p.returncode == 0 else {}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        servers = {c.get("name"): (c.get("cluster") or {}).get("server") or "" for c in v.get("clusters") or []}
        for ctx in v.get("contexts") or []:
            cname = ctx.get("name") or ""
            cc = ctx.get("context") or {}
            server = servers.get(cc.get("cluster"), "")
            if not cname or (cname, server) in seen:
                continue
            seen.add((cname, server))
            name = short_name(cname)
            k = 2
            while name in out:
                name = f"{short_name(cname)}-{k}"
                k += 1
            local = is_local(cname, server)
            cfg = {"context": cname, "namespace": cc.get("namespace") or "default",
                   "server": re.sub(r"^https?://", "", server)[:120],
                   "guard": "prod" if PROD.search(cname) or PROD.search(str(cc.get("cluster"))) else "normal",
                   "watch": local, "auto": local}
            if os.path.abspath(f) != os.path.abspath(default) or os.environ.get("KUBECONFIG"):
                cfg["kubeconfig"] = f.replace(os.path.expanduser("~"), "~", 1)
            if v.get("current-context") == cname and os.path.abspath(f) == os.path.abspath(default):
                cfg["note"] = "the current context of ~/.kube/config"
            out[name] = cfg
    return out


def open_adapter(name: str, cfg: dict, timeout: float = 30.0, fetch: int = 500) -> Cluster:
    return Cluster(name, cfg, timeout=timeout, fetch=fetch)


def engine_of(cfg: dict) -> str:
    return ENGINE


def lang_of(q) -> frozenset:
    """What a query is written in: kubectl / helm / manifest; SQL, Cypher, redis or mongodb (not kuka's) → 'other'."""
    s = str(q or "").strip()
    if not s:
        return frozenset()
    if MANIFEST_START.match(s.split("\n", 1)[0]):
        return frozenset({"manifest"})
    w = s.split(None, 1)[0].lower()
    if w == "helm":
        return frozenset({"helm"})
    if w in ("kubectl", "k") or w in READ_VERBS | WRITE_VERBS | DANGER_VERBS | set(REFUSED_VERBS) | {"config"}:
        return frozenset({"kubectl"})
    if w in ("select", "insert", "update", "match", "create", "with", "set", "hgetall", "scan", "db.", "use"):
        return frozenset({"other"})
    return frozenset({"other"})
