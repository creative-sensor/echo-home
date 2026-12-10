#!/usr/bin/env python
"""
xpfi's hands on this machine: the database servers in containers, through the container CLI. "container" is the
generic name (the action, ===ct, the results, the audit); docker and podman are only the engines behind it.

  ContainerCLI  docker, or podman when the machine has no docker (--engine auto: docker when its daemon answers,
                else podman; or --engine podman / docker / a path). One face for both: containers (ps +
                inspect), stats, logs (times in UTC), events (in docker's shape), any subcommand. Local only: no -H /
                --context / --url / --connection (podman on macOS / Windows: its own machine, the default connection).
                podman: rootless or rootful, its facts (cgroups, linger, podman-restart.service) are notes for the
                prompt; images are given with their registry (short names fail without a TTY); health checks that
                podman's systemd timer does not run are run by the monitor (podman healthcheck run)
  classify      a container command's level: read (ps, logs, inspect, stats …) · write (start, stop, restart, exec, run,
                cp …: the user approves) · danger (rm, kill, prune, volume rm, exec rm -rf / dropdb / FLUSHALL …:
                y / n every time); exec is judged by the command it runs (psql -c by its SQL, redis-cli by its command)
  link          which container serves which connection (connections.yaml "container:", else the published port)
  backup        per engine, through the container when there is one: pg_dump -Fc · mongodump --archive --gzip ·
                redis-cli --rdb · sqlite's backup API · duckdb EXPORT DATABASE · memgraph DUMP DATABASE ·
                clickhouse SHOW CREATE + Native per table; then verified (pg_restore -l, mongorestore --dryRun,
                redis-check-rdb, integrity_check …), sha256 and size kept in backups/index.jsonl
  restore       postgres into a new database (or over the old one), mongodb into <db>_restore (or with --drop),
                redis by replacing dump.rdb (stop, copy, start), sqlite beside the file (or over it)
  provision     a new database container: 127.0.0.1 port, a named volume, a generated password, a health check;
                the connection is added (connections.yaml, mode 600)
  Ops           the monitor (every --monitor seconds): containers and their health, cpu / mem, connection pings,
                the new log lines (rules: OOM, disk full, corruption, crash, connection limit, recovery, failed
                logins, deadlocks, error bursts) and the engine's events → audit; signals open INCIDENTS (one per target
                while open, its own context), evidence is gathered at once (state, logs, stats, earlier incidents on
                the same target), and an incident is marked mitigated when its signal clears
"""
import collections
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

import xpfi_db as db
import xpfi_render as rd
from xpfi_graph import clip, line1, replace as safe_replace, utc_now, when
from xpfi_render import log_level


class ContainerError(Exception):
    pass


ACTION = "container"     # the action group (LLM action, results, audit op, approvals); docker / podman: the engines
SCHEMA = "containers"    # the pseudo-schema of the containers: objects containers/container/<name>
OLD = "docker"           # the name both had before the engine could be podman (migrated when found)
ICON = {"docker": "🐳", "podman": "🦭"}


def obj_id(name: str) -> str:
    """A container as an object id (pins, facts, incidents ON it)."""
    return f"{SCHEMA}/container/{name}"


# ---------------------------------------------------------------- images and engines
DB_IMAGES = (("postgis", "postgres"), ("timescale", "postgres"), ("pgvector", "postgres"), ("postgres", "postgres"),
             ("mongo", "mongodb"), ("valkey", "redis"), ("keydb", "redis"), ("redis", "redis"),
             ("memgraph", "memgraph"), ("neo4j", "neo4j"), ("clickhouse", "clickhouse"), ("mysql", "mysql"),
             ("mariadb", "mysql"), ("elasticsearch", "elasticsearch"), ("opensearch", "elasticsearch"),
             ("cassandra", "cassandra"), ("scylla", "cassandra"), ("influxdb", "influxdb"), ("questdb", "questdb"),
             ("cockroach", "cockroach"), ("couchdb", "couchdb"), ("qdrant", "qdrant"))
QUERYABLE = ("postgres", "mongodb", "redis", "memgraph", "neo4j", "clickhouse")
CPORT = {"postgres": 5432, "mongodb": 27017, "redis": 6379, "memgraph": 7687, "neo4j": 7687, "clickhouse": 8123,
         "mysql": 3306, "elasticsearch": 9200, "cassandra": 9042, "influxdb": 8086, "questdb": 8812,
         "cockroach": 26257, "couchdb": 5984, "qdrant": 6333}


def engine_of_image(image: str) -> str:
    """The database engine an image runs ('' when it is not a database)."""
    repo = str(image or "").lower().split("@", 1)[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    last = repo.rsplit("/", 1)[-1]
    for key, eng in DB_IMAGES:
        if last == key or last.startswith(key + "-") or last.startswith(key) and len(last) <= len(key) + 3:
            return eng
    return ""


def parse_size(s) -> float:
    """'48.1MiB' · '1.2GB' · '512kB' · '0B' → bytes."""
    m = re.match(r"^\s*([\d.]+)\s*([kKmMgGtT]?)(i?)[bB]?\s*$", str(s or ""))
    if not m:
        return 0.0
    k = 1024 if m.group(3) else 1000
    return float(m.group(1)) * k ** " kmgt".index(m.group(2).lower() or " ")


def pct(s) -> Optional[float]:
    try:
        return float(str(s).strip().rstrip("%"))
    except ValueError:
        return None


def iso_epoch(s) -> float:
    """An ISO / RFC 3339 time → epoch seconds: Z, +07:00, +0700, a fraction, Go's '2026-11-07 16:58:37.4 +0700 +07'
    (podman gives local times with their offset); 0.0 for none, Go's zero time or garbage."""
    m = re.match(r"^\s*(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?", str(s or ""))
    if not m or m.group(1).startswith("0001"):
        return 0.0
    import calendar
    try:
        t = float(calendar.timegm(time.strptime(f"{m.group(1)}T{m.group(2)}", "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0
    z = m.group(4) or "Z"
    if z != "Z":
        t -= (-1 if z[0] == "-" else 1) * (int(z[1:3]) * 3600 + int(z[-2:]) * 60)
    return t + (float("0" + m.group(3)) if m.group(3) else 0.0)


def utc_iso(s) -> str:
    """Any ISO time as UTC 'YYYY-mm-ddTHH:MM:SSZ' ('' for none / Go's zero time)."""
    e = iso_epoch(s)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(e)) if e else ""


LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?([+-]\d\d:\d\d) ")


def log_utc(ln: str) -> str:
    """A log line's leading time with an offset (podman logs -t) in UTC with Z, as docker gives it."""
    m = LOG_TS.match(ln)
    if not m:
        return ln
    e = iso_epoch(m.group(1) + m.group(3))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(e)) + (m.group(2) or "") + "Z " + ln[m.end():]


def mask_cmd(s: str) -> str:
    """A command line with its secrets hidden (URL passwords, *PASSWORD*=…, -a / --password values)."""
    s = db.mask(str(s or ""))
    s = re.sub(r"(\b\w*(?:PASSWORD|PASSWD|PASS|SECRET|TOKEN|_KEY|AUTH)\w*=)(\S+)", r"\1***", s, flags=re.I)
    s = re.sub(r"((?:^|\s)(?:--pass|--password|--requirepass)[\s=]+)(\S+)", r"\1***", s)
    if re.search(r"\b(redis|valkey|keydb)-cli\b", s):
        s = re.sub(r"((?:^|\s)-a\s+)(\S+)", r"\1***", s)
    s = re.sub(r"((?:^|\s)-p)(?!\d)(\S{4,})", r"\1***", s) if re.search(r"\bmysql\b", s) else s
    return s


def vol_name(m: dict) -> str:
    """A mount as a short name (an anonymous volume's long id cut)."""
    n = m.get("name") or m.get("source") or ""
    return n[:12] + "…" if re.fullmatch(r"[0-9a-f]{64}", n) else n


# ---------------------------------------------------------------- one container, from inspect (docker's shape)
SAFE_ENV = ("POSTGRES_USER", "POSTGRES_DB", "PGDATA", "MONGO_INITDB_ROOT_USERNAME", "MONGO_INITDB_DATABASE",
            "CLICKHOUSE_USER", "CLICKHOUSE_DB", "MEMGRAPH_USER", "TZ")


def container_of(x: dict) -> dict:
    st = x.get("State") or {}
    cfg = x.get("Config") or {}
    hc = x.get("HostConfig") or {}
    image = cfg.get("Image") or x.get("Image") or ""
    ports = []
    live = (x.get("NetworkSettings") or {}).get("Ports") or {}
    conf = hc.get("PortBindings") or {}
    for cport, binds in (live if any(live.values()) else conf).items():
        port, _, proto = cport.partition("/")
        if not port.isdigit():
            continue
        for b in binds or [{}]:
            hp = str(b.get("HostPort") or "")
            ports.append({"port": int(port), "proto": proto or "tcp", "host_ip": b.get("HostIp") or "",
                          "host_port": int(hp) if hp.isdigit() else 0})
    env = {}
    for kv in cfg.get("Env") or []:
        k, _, v = str(kv).partition("=")
        env[k] = v
    labels = cfg.get("Labels") or {}
    health = st.get("Health") or st.get("Healthcheck") or {}
    hc_cfg = cfg.get("Healthcheck") or {}
    hc_on = bool(hc_cfg.get("Test")) and (hc_cfg.get("Test") or [""])[0] != "NONE"
    hlog = health.get("Log") or []
    state = str(st.get("Status") or "")
    state = {"stopped": "exited", "configured": "created", "initialized": "created"}.get(state, state)  # podman's
    return {"name": (x.get("Name") or "").lstrip("/"), "id": (x.get("Id") or "")[:12], "image": image,
            "engine": engine_of_image(image), "state": state, "running": bool(st.get("Running")),
            "health": health.get("Status") or "", "exit_code": st.get("ExitCode"),
            "health_every": (int(hc_cfg.get("Interval") or 30e9) / 1e9) if hc_on else 0,
            "health_last": utc_iso(hlog[-1].get("End")) if hlog and isinstance(hlog[-1], dict) else "",
            "oom": bool(st.get("OOMKilled")), "error": st.get("Error") or "", "started": utc_iso(st.get("StartedAt")),
            "finished": utc_iso(st.get("FinishedAt")), "restarts": int(x.get("RestartCount") or 0),
            "restart_policy": (hc.get("RestartPolicy") or {}).get("Name") or "no", "mem_limit": int(hc.get("Memory") or 0),
            "ports": ports, "env": env, "cmd": cfg.get("Cmd") or [], "created": utc_iso(x.get("Created")),
            "mounts": [{"type": m.get("Type") or "", "name": m.get("Name") or "", "source": m.get("Source") or "",
                        "dest": m.get("Destination") or ""} for m in x.get("Mounts") or []],
            "compose": labels.get("com.docker.compose.project") or labels.get("io.podman.compose.project") or "",
            "unit": labels.get("PODMAN_SYSTEMD_UNIT") or "", "infra": bool(x.get("IsInfra")),
            "managed": labels.get("xpfi.managed") == "1"}


def public(c: dict) -> dict:
    """A container without secrets (for prompts, results and the graph)."""
    out = {k: v for k, v in c.items() if k not in ("env", "cmd")}
    out["env"] = {k: v for k, v in (c.get("env") or {}).items() if k in SAFE_ENV}
    return out


def host_port(c: dict, port: int) -> int:
    for p in c.get("ports") or []:
        if p["port"] == port and p["host_port"]:
            return p["host_port"]
    return 0


def ports_text(c: dict) -> str:
    return " ".join(sorted({f"{p['host_ip'] + ':' if p['host_ip'] not in ('', '0.0.0.0', '::') else ''}"
                            f"{p['host_port']}→{p['port']}" for p in c.get("ports") or [] if p["host_port"]}))


def age(iso: str) -> str:
    """'3m', '2h', '5d' since an ISO time ('' when none)."""
    t = iso_epoch(iso)
    if not t:
        return ""
    s = max(0, time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit}"
    return f"{int(s)}s"


def state_text(c: dict) -> str:
    if c.get("running"):
        bits = ["running"]
        if c.get("health"):
            bits.append(c["health"])
        a = age(c.get("started"))
        if a:
            bits.append(f"up {a}")
    else:
        bits = [f"{c.get('state') or '?'}" + (f" ({c.get('exit_code')})" if c.get("state") == "exited" else "")]
        if c.get("oom"):
            bits.append("OOM killed")
        a = age(c.get("finished"))
        if a:
            bits.append(f"{a} ago")
    if c.get("restarts"):
        bits.append(f"{c['restarts']} restarts")
    return " · ".join(bits)


# ---------------------------------------------------------------- the container CLI: docker or podman
PODMAN_EVENT = {"died": "die"}
QUIET_EVENTS = ("exec", "top", "attach", "resize", "copy", "archive-path", "extract-to-dir", "init", "cleanup",
                "mount", "unmount", "sync", "checkpoint")


def flavor_of(exe: str) -> str:
    """'podman' or 'docker' by what the CLI says it is (podman-docker's 'docker' shim is podman)."""
    if not exe:
        return "docker"
    if os.path.basename(exe).lower().startswith("podman"):
        return "podman"
    try:
        p = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        out = (p.stdout + p.stderr).decode("utf-8", "replace").lower()
    except (OSError, subprocess.TimeoutExpired):
        return "docker"
    return "podman" if "podman" in out else "docker"


def podman_facts(info: dict) -> dict:
    """What matters of 'podman info' for running databases: rootless, cgroups, events, the network, remote."""
    host = info.get("host") or {}
    sec = host.get("security") or {}
    return {"version": str((info.get("version") or {}).get("Version") or ""), "rootless": bool(sec.get("rootless")),
            "remote": bool(host.get("serviceIsRemote")), "cgroups": str(host.get("cgroupVersion") or ""),
            "events": str(host.get("eventLogger") or ""), "network": str(host.get("networkBackend") or ""),
            "rootless_net": str(host.get("rootlessNetworkCmd") or ""), "os": str(host.get("os") or ""),
            "hostname": str(host.get("hostname") or "")}


def podman_notes(f: dict) -> List[str]:
    """Facts of this podman that change how a database lives on it (for the prompt and the banner)."""
    notes = []
    if f.get("rootless"):
        if f.get("linger") == "no":
            notes.append(f"rootless podman with linger off: the containers stop when {f.get('user') or 'the user'} "
                         f"logs out (loginctl enable-linger {f.get('user') or '$USER'} keeps them)")
        if f.get("cgroups") == "v1":
            notes.append("rootless on cgroups v1: no stats, no --memory / --cpus limits")
        notes.append("rootless: host ports below 1024 need net.ipv4.ip_unprivileged_port_start; volumes live in the "
                     "user's storage (podman unshare to read them)")
    if f.get("restart_service") and f["restart_service"] != "enabled":
        notes.append("podman-restart.service is " + f["restart_service"] + ": a --restart policy covers exits, not a "
                     "reboot (systemctl " + ("--user " if f.get("rootless") else "") + "enable podman-restart.service, "
                     "or a quadlet unit)")
    if f.get("remote"):
        notes.append("the containers run in a podman machine (a VM): its ports reach this host through it; "
                     "podman machine start when it is down")
    return notes


class ContainerCLI:
    """The container CLI on this machine: docker, or podman. One face for both: containers as inspect shows them,
    stats, logs (times in UTC), events (docker's shape). .name is the engine: 'docker' or 'podman'."""

    def __init__(self, exe: str = "auto", timeout: float = 60.0):
        self.want = str(exe or "auto").strip()
        self.timeout = timeout
        self.version = ""
        self.ok = False
        self.ever_ok = False
        self.checked = 0.0
        self.facts: dict = {}
        self.notes: List[str] = []
        self.candidates: List[str] = []
        self.pick()

    def pick(self):
        """--engine auto: docker, then podman (check() takes the first whose engine answers); else the one named."""
        auto = self.want.lower() in ("auto", "")
        if auto:
            found = [p for p in (shutil.which("docker"), shutil.which("podman")) if p]
        else:
            w = os.path.expanduser(self.want)
            p = shutil.which(w) or (w if os.path.isfile(w) and os.access(w, os.X_OK) else "")
            found = [p] if p else []
        self.candidates = found
        self.exe = found[0] if found else ""
        self.name = flavor_of(self.exe) if self.exe else ("podman" if "podman" in self.want.lower() else "docker")
        self.error = "" if self.exe else ("no docker or podman CLI on PATH" if auto else f"no {self.want} CLI on PATH")

    def desc(self) -> str:
        """'docker 28.3.3' · 'podman 5.6.2 (rootless, cgroups v2)'."""
        bits = []
        if self.name == "podman" and self.facts:
            bits.append("rootless" if self.facts.get("rootless") else "rootful")
            if self.facts.get("remote"):
                bits.append("podman machine")
            if self.facts.get("cgroups"):
                bits.append("cgroups " + self.facts["cgroups"])
        return f"{self.name} {self.version or '?'}" + (f" ({', '.join(bits)})" if bits else "")

    def _exec(self, exe: str, args: List[str], timeout: Optional[float] = None, merge: bool = False,
              data: Optional[bytes] = None) -> Tuple[int, str, str]:
        name = flavor_of(exe) if exe != self.exe else self.name
        try:
            p = subprocess.run([exe] + [str(a) for a in args], input=data,
                               stdin=None if data is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT if merge else subprocess.PIPE, timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            raise ContainerError(f"{name} {args[0] if args else ''}: no answer in {timeout or self.timeout:.0f} s")
        except OSError as e:
            raise ContainerError(str(e))
        return (p.returncode, p.stdout.decode("utf-8", "replace"),
                (p.stderr or b"").decode("utf-8", "replace") if not merge else "")

    def _run(self, args: List[str], timeout: Optional[float] = None, merge: bool = False,
             data: Optional[bytes] = None) -> Tuple[int, str, str]:
        if not self.exe:
            raise ContainerError(self.error)
        return self._exec(self.exe, args, timeout, merge, data)

    def probe(self, exe: str) -> Tuple[bool, str, str, dict]:
        """(answers, version, error, facts) of one CLI's engine."""
        name = flavor_of(exe)
        try:
            if name == "podman":
                rc, out, err = self._exec(exe, ["info", "--format", "json"], timeout=30)
                if rc == 0:
                    try:
                        f = podman_facts(json.loads(out))
                    except ValueError:
                        return False, "", "podman info: " + line1(out, 160), {}
                    return True, f["version"], "", self.host_facts(f)
            else:
                rc, out, err = self._exec(exe, ["version", "--format", "{{.Server.Version}}"], timeout=10)
                if rc == 0 and out.strip():
                    return True, out.strip(), "", {}
            return False, "", line1(err or out, 240) or f"the {name} engine does not answer", {}
        except ContainerError as e:
            return False, "", str(e), {}

    @staticmethod
    def host_facts(f: dict) -> dict:
        """podman on this Linux host: the user's linger, podman-restart.service (systemd)."""
        import sys
        if f.get("remote") or not sys.platform.startswith("linux") or not shutil.which("systemctl"):
            return f
        import getpass
        try:
            f["user"] = getpass.getuser()
        except Exception:  # noqa: BLE001
            f["user"] = ""
        try:
            if f.get("rootless") and shutil.which("loginctl"):
                p = subprocess.run(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"],
                                   capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
                v = p.stdout.decode().strip()
                f["linger"] = v if v in ("yes", "no") else ""
            p = subprocess.run(["systemctl"] + (["--user"] if f.get("rootless") else []) +
                               ["is-enabled", "podman-restart.service"], capture_output=True, timeout=5,
                               stdin=subprocess.DEVNULL)
            f["restart_service"] = p.stdout.decode().strip().splitlines()[0] if p.stdout.strip() else ""
        except (OSError, subprocess.TimeoutExpired, IndexError):
            pass
        return f

    def check(self, force: bool = False) -> bool:
        """The engine answers (looked at most once a minute). With --engine auto and no answer yet, the other CLI
        is tried too: a machine with podman only, or docker's daemon down and podman up."""
        if not self.exe:
            return False
        if not force and time.time() - self.checked < 60:
            return self.ok
        self.checked = time.time()
        order = [self.exe]
        if self.want.lower() in ("auto", "") and not self.ever_ok:
            order += [x for x in self.candidates if x != self.exe]
        first_err = ""
        for exe in order:
            ok, ver, err, facts = self.probe(exe)
            if ok:
                if exe != self.exe:
                    self.exe, self.name = exe, flavor_of(exe)
                self.ok, self.version, self.error, self.ever_ok = True, ver, "", True
                self.facts = facts
                self.notes = podman_notes(facts) if self.name == "podman" else []
                return True
            first_err = first_err or (f"{flavor_of(exe)}: {err}" if len(order) > 1 else err)
        self.ok, self.version, self.error = False, "", first_err
        return False

    def ps(self) -> List[dict]:
        rc, out, err = self._run(["ps", "-a", "-q", "--no-trunc"], timeout=20)
        if rc:
            raise ContainerError(line1(err, 200))
        ids = out.split()
        if not ids:
            return []
        rc, out, err = self._run((["container", "inspect"] if self.name == "podman" else ["inspect"]) + ids,
                                 timeout=30)
        try:
            raw = json.loads(out or "[]")
        except ValueError:
            raise ContainerError(f"{self.name} inspect: " + line1(err or out, 200))
        return [c for c in (container_of(x) for x in raw if isinstance(x, dict)) if not c.get("infra")]

    def stats(self) -> Dict[str, dict]:
        if self.name == "podman":   # its {{json .}} is raw numbers; these fields are docker's strings
            fmt = "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}"
            keys = ("Name", "CPUPerc", "MemUsage", "MemPerc", "NetIO", "BlockIO", "PIDs")
        else:
            fmt, keys = "{{json .}}", ()
        rc, out, err = self._run(["stats", "--no-stream", "--format", fmt], timeout=40)
        if rc:
            raise ContainerError(line1(err, 200))
        res = {}
        for ln in out.splitlines():
            if keys:
                parts = ln.split("\t")
                if len(parts) != len(keys):
                    continue
                x = dict(zip(keys, parts))
            else:
                try:
                    x = json.loads(ln)
                except ValueError:
                    continue
            used, _, lim = str(x.get("MemUsage") or "").partition("/")
            nin, _, nout = str(x.get("NetIO") or "").partition("/")
            bin_, _, bout = str(x.get("BlockIO") or "").partition("/")
            res[str(x.get("Name") or "")] = {
                "cpu": pct(x.get("CPUPerc")), "mem": parse_size(used), "mem_limit": parse_size(lim),
                "mem_pct": pct(x.get("MemPerc")), "net_in": parse_size(nin), "net_out": parse_size(nout),
                "blk_in": parse_size(bin_), "blk_out": parse_size(bout), "pids": int(x.get("PIDs") or 0)
                if str(x.get("PIDs") or "").isdigit() else 0}
        return res

    def logs(self, name: str, tail: int = 200, since: str = "", until: str = "") -> List[str]:
        args = ["logs", "-t"]
        if tail:
            args += ["--tail", str(int(tail))]
        if since:
            args += ["--since", str(since)]
        if until:
            args += ["--until", str(until)]
        rc, out, _ = self._run(args + [name], timeout=30, merge=True)
        if rc:
            raise ContainerError(line1(out, 300) or f"{self.name} logs {name} failed")
        lines = out.splitlines()
        return [log_utc(ln) for ln in lines] if self.name == "podman" else lines

    def events(self, since: int, until: int) -> List[dict]:
        rc, out, err = self._run(["events", "--since", str(int(since)), "--until", str(int(until)),
                                  "--filter", "type=container", "--format", "{{json .}}"], timeout=20)
        if rc:
            raise ContainerError(line1(err, 200))
        res = []
        for ln in out.splitlines():
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict):
                res.append(ev if "Actor" in ev else podman_event(ev))
        return res

    def stream_to_file(self, args: List[str], path: str, timeout: float, cancel=None) -> str:
        """<cli> <args> with its stdout written to path (.part, then renamed); its stderr comes back."""
        if not self.exe:
            raise ContainerError(self.error)
        return stream_cmd([self.exe] + [str(a) for a in args], path, timeout, cancel)

    def feed(self, args: List[str], path: str, timeout: float) -> Tuple[int, str]:
        """<cli> <args> reading the file at path on its stdin (a restore, a verify); (rc, output)."""
        if not self.exe:
            raise ContainerError(self.error)
        with open(path, "rb") as f:
            try:
                p = subprocess.run([self.exe] + [str(a) for a in args], stdin=f, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                return 124, f"no end in {timeout:.0f} s"
        return p.returncode, p.stdout.decode("utf-8", "replace")


def podman_event(ev: dict) -> dict:
    """A podman event ({"ID","Name","Status","time","health_status","ContainerExitCode"…}) in docker's shape."""
    st = str(ev.get("Status") or "")
    act = PODMAN_EVENT.get(st, st)
    hs = ev.get("health_status") or ev.get("HealthStatus") or ""
    if act == "health_status" and hs:
        act = f"health_status: {hs}"
    attrs = {str(k): str(v) for k, v in (ev.get("Attributes") or {}).items()}
    attrs["name"] = str(ev.get("Name") or attrs.get("name") or "")
    if ev.get("ContainerExitCode") is not None:
        attrs["exitCode"] = str(ev.get("ContainerExitCode"))
    t = ev.get("time")
    if not isinstance(t, (int, float)):
        t = iso_epoch(ev.get("Time") or t) or 0
    return {"Type": str(ev.get("Type") or "container"), "Action": act, "status": act, "id": ev.get("ID") or "",
            "from": ev.get("Image") or "", "Actor": {"ID": ev.get("ID") or "", "Attributes": attrs}, "time": t}


def stream_cmd(cmd: List[str], path: str, timeout: float, cancel=None) -> str:
    part = path + ".part"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    err: List[bytes] = []
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    reader = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    reader.start()
    t_end = time.time() + timeout
    why: List[str] = []

    def watch():
        while p.poll() is None:
            if cancel is not None and cancel.is_set():
                why.append("stopped by the user")
            elif time.time() > t_end:
                why.append(f"no end in {timeout:.0f} s")
            if why:
                p.kill()
                return
            time.sleep(0.2)
    threading.Thread(target=watch, daemon=True).start()
    try:
        with open(part, "wb") as f:
            while True:
                chunk = p.stdout.read1(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        rc = p.wait(30)
    except BaseException:
        p.kill()
        raise
    reader.join(5)
    text = (err[0] if err else b"").decode("utf-8", "replace").strip()
    if why or rc != 0:
        try:
            os.remove(part)
        except OSError:
            pass
        raise ContainerError(why[0] if why else (line1(text, 400) or f"exit {rc}"))
    safe_replace(part, path)
    return text


# ---------------------------------------------------------------- container commands: parse, classify, shape
GLOBAL_REFUSED = ("-H", "--host", "-c", "--context", "--config", "--tls", "--tlsverify", "--tlscacert", "--tlscert",
                  "--tlskey", "-r", "--remote", "--url", "--connection", "--identity", "--root", "--runroot",
                  "--storage-driver", "--storage-opt", "--runtime", "--cgroup-manager", "--ssh", "--module")
READ_SUB = {"ps", "inspect", "logs", "stats", "top", "port", "images", "events", "version", "info", "diff", "history",
            "search"}
WRITE_SUB = {"start", "stop", "restart", "pause", "unpause", "exec", "cp", "run", "create", "pull", "update",
             "rename", "commit", "tag", "wait", "build", "save", "load", "export", "import"}
DANGER_SUB = {"rm", "rmi", "kill", "prune"}
GROUPS = {"container": ({"ls", "list", "ps", "inspect", "logs", "stats", "top", "port", "diff"},
                        {"rm", "prune", "kill"}),
          "image": ({"ls", "list", "inspect", "history"}, {"rm", "prune"}),
          "volume": ({"ls", "list", "inspect"}, {"rm", "prune"}),
          "network": ({"ls", "list", "inspect"}, {"rm", "prune"}),
          "system": ({"df", "info", "events"}, {"prune"}),
          "compose": ({"ps", "logs", "ls", "config", "images", "top", "version"}, {"down", "rm", "kill"}),
          "builder": ({"ls", "du"}, {"prune"}),
          # podman's own
          "pod": ({"ps", "ls", "list", "inspect", "logs", "stats", "top", "exists"}, {"rm", "prune", "kill"}),
          "healthcheck": ({"run"}, set()),
          "generate": ({"systemd", "kube", "spec"}, set()),
          "kube": ({"generate"}, {"down"}),
          "play": (set(), set()),
          "machine": ({"list", "ls", "info", "inspect"}, {"rm", "reset", "ssh"}),
          "secret": ({"ls", "list", "exists", "inspect"}, {"rm"}),
          "quadlet": ({"list", "print"}, {"rm"}),
          "manifest": ({"inspect", "exists"}, {"rm"}),
          "artifact": ({"ls", "inspect"}, {"rm"})}
for _g, _r in (("container", {"exists"}), ("image", {"exists", "tree", "diff"}), ("volume", {"exists"}),
               ("network", {"exists"}), ("system", {"check"})):
    GROUPS[_g][0].update(_r)
GROUPS["system"][1].add("reset")
GROUPS["container"][1].add("cleanup")
EXEC_VAL = {"-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file"}
RUN_VAL = {"-e", "--env", "-p", "--publish", "-v", "--volume", "--name", "-u", "--user", "-w", "--workdir",
           "--network", "--net", "-m", "--memory", "--cpus", "--restart", "--label", "-l", "--env-file", "--entrypoint",
           "--health-cmd", "--health-interval", "--health-timeout", "--health-retries", "--mount", "-h", "--hostname",
           "--shm-size", "--platform", "--ulimit", "--log-opt", "--log-driver", "--add-host", "--cap-add", "--cap-drop",
           "--memory-swap", "--pid", "--ipc", "--tmpfs", "--device", "--user", "--stop-timeout", "--stop-signal",
           "--annotation", "--arch", "--authfile", "--blkio-weight", "--cgroup-parent", "--cgroupns", "--cgroups",
           "--cidfile", "--cpu-period", "--cpu-quota", "--cpu-shares", "-c", "--cpuset-cpus", "--cpuset-mems", "--dns",
           "--dns-option", "--dns-search", "--expose", "--gidmap", "--gpus", "--group-add", "--health-on-failure",
           "--health-start-period", "--health-startup-cmd", "--health-startup-interval", "--ip", "--ip6",
           "--label-file", "--log-opt", "--mac-address", "--memory-reservation", "--memory-swappiness",
           "--network-alias", "--oom-score-adj", "--os", "--pidfile", "--pids-limit", "--pod", "--pull", "--requires",
           "--retry", "--retry-delay", "--runtime", "--sdnotify", "--secret", "--security-opt", "--sysctl",
           "--systemd", "--timeout", "--tz", "--uidmap", "--umask", "--unsetenv", "--userns", "--uts", "--variant",
           "--volumes-from", "--storage-opt", "--domainname", "--init-path", "--cpu-rt-period", "--cpu-rt-runtime",
           "--device-read-bps", "--device-write-bps", "--device-read-iops", "--device-write-iops", "--preserve-fds",
           "-a", "--attach", "--detach-keys", "--env-merge", "--hostuser", "--passwd-entry", "--group-entry",
           "--personality", "--rdt-class", "--seccomp-policy", "--subgidname", "--subuidname", "--image-volume",
           "--link-local-ip", "--decryption-key", "--chrootdirs", "--conmon-pidfile", "--pod-id-file", "--platform"}
SHORT_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)*(:[\w][\w.-]{0,127})?(@sha256:[0-9a-f]{64})?$")
READ_TOOLS = {"pg_isready", "pg_dump", "pg_dumpall", "pg_controldata", "mongodump", "cat", "ls", "df", "du", "tail",
              "head", "grep", "egrep", "ps", "free", "uptime", "whoami", "id", "date", "hostname", "stat", "find", "wc",
              "redis-check-rdb", "redis-check-aof", "env", "printenv", "uname", "nproc", "mount", "lsof", "netstat",
              "ss", "sort", "uniq", "less", "more", "zcat", "file", "md5sum", "sha256sum", "echo", "true", "top"}
DANGER_WORDS = re.compile(r"\b(rm\s+-[a-z]*[rf]|dropdb|dropuser|pg_resetwal|pg_resetxlog|mkfs|dd\s+if=|shutdown|"
                          r"FLUSHALL|FLUSHDB|truncate\s|kill\s+-9|reboot|DROP\s+(DATABASE|TABLE|SCHEMA)|"
                          r"\.dropDatabase|\.drop\(\)|deleteMany\(\s*\{\s*\}\s*\))", re.I)


def cli_args(cmd) -> List[str]:
    """A docker / podman command (text or list) as its arguments, without 'docker' / 'podman'; refuses remote
    engines (-H, --context, --url, --connection …): the default engine of this machine only."""
    args = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd]
    if args and os.path.basename(args[0]).lower() in ("docker", "docker.exe", "podman", "podman.exe", "podman-remote"):
        args = args[1:]
    if not args:
        raise ContainerError("<command> …: ps, logs <name>, stats, inspect <name>, restart <name> …")
    while args and args[0].startswith("-"):
        f = args[0].split("=", 1)[0]
        if f in GLOBAL_REFUSED:
            raise ContainerError("xpfi runs containers on this machine only (no -H / --context / --url / --connection / "
                              "--root …)")
        raise ContainerError(f"the global flag {args[0]} is not taken: put the subcommand first")
    return args


def _split_opts(rest: List[str], valued: set) -> Tuple[List[str], List[str]]:
    """(options, the rest from the first argument on)."""
    i = 0
    while i < len(rest) and rest[i].startswith("-") and rest[i] != "-":
        if rest[i] in valued:
            i += 1
        i += 1
    return rest[:i], rest[i:]


def classify_inner(inner: List[str]) -> Tuple[str, str]:
    """The level of a command run inside a container."""
    if not inner:
        return "write", "exec"
    text = " ".join(inner)
    if DANGER_WORDS.search(text):
        return "danger", "a destructive command in the container"
    base = os.path.basename(inner[0])
    if base in ("sh", "bash", "ash", "dash", "zsh") and "-c" in inner:
        script = inner[inner.index("-c") + 1] if inner.index("-c") + 1 < len(inner) else ""
        tools = {os.path.basename(w) for w in re.findall(r"(?:^|[;&|]\s*|\$\(\s*)([\w./-]+)", script)}
        if tools and tools <= READ_TOOLS:
            return "read", ""
        return "write", "a shell script in the container"
    if base == "psql":
        if "-c" in inner or "--command" in inner:
            k = inner.index("-c") if "-c" in inner else inner.index("--command")
            sql = inner[k + 1] if k + 1 < len(inner) else ""
            return db.classify_sql(sql)
        return "write", "psql without -c"
    if base in ("redis-cli", "valkey-cli", "keydb-cli"):
        if "--rdb" in inner or "--bigkeys" in inner or "--memkeys" in inner or "--stat" in inner:
            return "read", ""
        _, cmd = _split_opts(inner[1:], {"-h", "-p", "-a", "-n", "-u", "--user", "--pass", "-s", "--tls"})
        return db.Redis.classify(db.Redis, shlex.join(cmd)) if cmd else ("write", "redis-cli without a command")
    if base in ("mongosh", "mongo"):
        script = inner[inner.index("--eval") + 1] if "--eval" in inner and inner.index("--eval") + 1 < len(inner) else ""
        if re.search(r"\b(insert|update|delete|remove|drop|create|rename|replace|bulkWrite|shutdown|"
                     r"setParameter|createIndex|dropIndex|grantRoles|createUser)\w*", script):
            return "write", "mongosh changes data"
        return ("read", "") if script else ("write", "mongosh without --eval")
    if base in READ_TOOLS:
        return "read", ""
    return "write", base


def classify(args: List[str]) -> Tuple[str, str]:
    sub, rest = args[0], args[1:]
    if sub == "system" and rest[:1] == ["connection"]:
        return ("read", "") if rest[1:2] in (["list"], ["ls"]) else ("write", "podman system connection")
    if sub == "system" and rest[:1] == ["check"] and any(x in ("--repair", "-r", "--force", "-f") for x in rest):
        return "write", "podman system check --repair"
    if sub in ("play", "kube") and rest[:1] == ["kube" if sub == "play" else "play"]:
        return ("danger", f"{sub} {rest[0]} --down") if "--down" in rest else ("write", f"podman {sub} {rest[0]}")
    if sub == "auto-update":
        return ("read", "") if "--dry-run" in rest else ("write", "podman auto-update")
    if sub in ("init", "mount", "unmount", "umount", "untag", "rename", "restore", "checkpoint"):
        return "write", f"{sub}"
    if sub in GROUPS:
        reads, dangers = GROUPS[sub]
        sub2 = rest[0] if rest else ""
        if sub2 in reads:
            return "read", ""
        if sub2 in dangers:
            return "danger", f"{sub} {sub2}"
        if sub == "container" and sub2:
            return classify([sub2] + rest[1:])
        return "write", f"{sub} {sub2}".strip()
    if sub in READ_SUB:
        return "read", ""
    if sub in DANGER_SUB:
        return "danger", f"{sub}"
    if sub == "exec":
        _, after = _split_opts(rest, EXEC_VAL)
        lvl, why = classify_inner(after[1:])
        return lvl, why or "exec"
    if sub == "run":
        text = " ".join(rest)
        if "--privileged" in rest or re.search(r"(?:-v|--volume)[ =](/|/var/run/docker\.sock|\S*/podman\.sock)(:|\s|$)",
                                               text) or \
                "--pid=host" in text or re.search(r"--pid\s+host", text):
            return "danger", "host access (--privileged, / or docker.sock / podman.sock mounted, host pid)"
        return "write", "run"
    if sub in WRITE_SUB:
        return "write", f"{sub}"
    return "write", f"{sub}"


def qualify(image: str) -> str:
    """An image with its registry: podman refuses a short name it cannot resolve without a TTY (short-name-mode
    enforcing): 'postgres:16' → 'docker.io/library/postgres:16', 'memgraph/memgraph' → 'docker.io/memgraph/memgraph'."""
    if not SHORT_IMAGE.match(image or "") or re.fullmatch(r"[\d.]+[kmgtb]?", image or ""):
        return image
    first = image.split("/", 1)[0]
    if "/" in image and ("." in first or ":" in first or first == "localhost"):
        return image
    return ("docker.io/" if "/" in image else "docker.io/library/") + image


def prepare(args: List[str], podman: bool = False, export: bool = False) -> List[str]:
    """A command made safe to run without a terminal: structured output, no following, no TTY, run detached
    (export: the whole log, no --tail 300).
    podman: images with their registry, logs -n N → --tail N (podman's -n is --names); service / unshare / an
    interactive machine ssh / secrets shown are refused."""
    sub = args[0]
    a = list(args)
    if podman:
        if sub == "unshare" or (sub == "system" and a[1:2] == ["service"]):
            raise ContainerError(f"podman {sub}{' service' if sub == 'system' else ''} needs a terminal or runs forever")
        if sub == "machine" and a[1:2] == ["ssh"] and len([x for x in a[2:] if not x.startswith("-")]) < 2:
            raise ContainerError("podman machine ssh <machine> <command>: an interactive ssh needs a terminal")
        if any(x.startswith("--showsecret") for x in a):
            raise ContainerError("xpfi does not show secrets (--showsecret)")
        if sub in ("run", "create") or (sub == "container" and a[1:2] in (["run"], ["create"])):
            k = 1 if sub != "container" else 2
            opts, rest = _split_opts(a[k:], RUN_VAL)
            if rest:
                a = a[:k] + opts + [qualify(rest[0])] + rest[1:]
        if sub == "pull" or (sub == "image" and a[1:2] == ["pull"]):
            a = [qualify(x) if not x.startswith("-") and i >= (1 if sub == "pull" else 2) else x
                 for i, x in enumerate(a)]
        if sub == "logs" or (sub == "container" and a[1:2] == ["logs"]):
            for i, x in enumerate(a[:-1]):
                if x == "-n" and a[i + 1].isdigit():
                    a[i] = "--tail"
    tabular = {"ps", "images", "stats"} | ({"ls", "list", "ps"} if sub in GROUPS else set())
    is_tab = sub in ("ps", "images", "stats") or (sub in GROUPS and len(a) > 1 and a[1] in tabular)
    if is_tab and not any(x == "--format" or x.startswith("--format=") for x in a):
        a += ["--format", "{{json .}}"]
    if sub == "stats" or (sub in ("container", "pod") and len(a) > 1 and a[1] == "stats"):
        if "--no-stream" not in a:
            a.insert(1 if sub == "stats" else 2, "--no-stream")
    if sub == "logs" or (sub in ("container", "compose", "pod") and len(a) > 1 and a[1] == "logs"):
        if any(x in ("-f", "--follow") for x in a):
            raise ContainerError("logs -f follows forever: use --tail / --since")
        if not export and not any(x in ("--tail", "--since") or (x == "-n" and not podman) or
                                  x.startswith(("--tail=", "--since=")) for x in a):
            a.insert(len(a) - 1, "--tail")
            a.insert(len(a) - 1, "300")
    if sub == "events" or (sub == "system" and len(a) > 1 and a[1] == "events"):
        if not export:     # a display run never streams: an --until in the future is now (an export streams to it)
            for i, x in enumerate(a):
                v, j = (a[i + 1], i + 1) if x == "--until" and i + 1 < len(a) else \
                    (x.split("=", 1)[1], -1) if x.startswith("--until=") else ("", None)
                if j is None:
                    continue
                t = float(v) if re.fullmatch(r"\d+(\.\d+)?", v) else iso_epoch(v)
                if t and t > time.time():
                    if j < 0:
                        a[i] = f"--until={int(time.time())}"
                    else:
                        a[j] = str(int(time.time()))
        if not any(x.startswith("--until") for x in a):
            a += ["--until", str(int(time.time()))]
        if not any(x.startswith("--since") for x in a):
            a += ["--since", str(int(time.time()) - 3600)]
    if sub in ("exec", "run"):
        fixed = []
        for x in a:
            if x in ("-t", "--tty"):
                continue
            if x in ("-it", "-ti"):
                x = "-i"
            fixed.append(x)
        a = fixed
    if sub == "run" and not any(x in ("-d", "--detach", "--rm") for x in a):
        a.insert(1, "-d")
    if sub == "attach":
        raise ContainerError("attach needs a terminal: use logs, or exec <cmd>")
    return a


def fingerprint(args: List[str]) -> str:
    """What an approval 'always' covers: the subcommand and its targets, not its values."""
    sub = args[0]
    if sub == "exec":
        opts, after = _split_opts(args[1:], EXEC_VAL)
        return "exec " + " ".join(after[:2])
    return " ".join(x for x in args[:3] if not x.startswith("-"))


def cell(key: str, v):
    """A JSON value of a docker / podman listing as a cell: podman gives lists (Names, Ports) and epoch times."""
    if isinstance(v, list):
        if v and all(isinstance(x, dict) for x in v) and key == "Ports":
            return " ".join(f"{(x.get('host_ip') or '') + ':' if x.get('host_ip') else ''}{x.get('host_port')}→"
                            f"{x.get('container_port')}/{x.get('protocol') or 'tcp'}" for x in v)
        return ", ".join(str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v)[:400]
    if key in ("StartedAt", "ExitedAt", "CreatedAt") and isinstance(v, (int, float)) and v > 0:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v))
    return v


def shape(args: List[str], rc: int, out: str, err: str, ms: float) -> dict:
    """A container command's output as a TAPE result: rows (JSON lines), logs, documents (inspect) or text."""
    if rc != 0:
        return {"kind": "error", "error": (err.strip() or out.strip() or f"exit {rc}")[:4000], "ms": round(ms, 1)}
    sub = args[0]
    sub2 = args[1] if len(args) > 1 else ""
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if lines and all(ln.lstrip().startswith("{") for ln in lines[:50]):
        recs = []
        for ln in lines:
            try:
                recs.append(json.loads(ln))
            except ValueError:
                pass
        if recs:
            first = ["Names", "Name", "Image", "Repository", "Tag", "State", "Status", "CPUPerc", "MemUsage",
                     "MemPerc", "Ports", "RunningFor", "Size", "Driver", "Mountpoint"]
            keys = [k for k in first if k in recs[0]] + [k for k in recs[0] if k not in first and k not in (
                "Labels", "Command", "ID", "Mounts", "Networks", "LocalVolumes", "CreatedAt", "Platform",
                # podman's ps / images
                "Id", "ImageID", "Namespaces", "Pid", "AutoRemove", "Exited", "ExitedAt", "IsInfra", "CIDFile",
                "ExposedPorts", "Created", "History", "Digest", "Digests", "Arch", "Os", "Containers")]
            res = db.rows_result(keys, [], [[cell(k, r.get(k)) for k in keys] for r in recs], 5000, ms)
            return res
    if sub == "logs" or (sub in ("container", "compose", "pod") and sub2 == "logs"):
        all_lines = out.splitlines()
        res = {"kind": "logs", "lines": all_lines[-KEEP_LINES:], "target": args[-1], "ms": round(ms, 1)}
        if len(all_lines) > KEEP_LINES:
            res.update(truncated=True, note=f"kept the last {KEEP_LINES} of {len(all_lines)} lines")
        return res
    if sub == "inspect" or sub2 == "inspect":
        try:
            docs = json.loads(out)
            if isinstance(docs, list):
                return {"kind": "docs", "rows": [mask_doc(d) if isinstance(d, dict) else d for d in docs],
                        "ms": round(ms, 1), "view": "doc"}
        except ValueError:
            pass
    text = out.strip() or err.strip() or "done"
    res = db.text_result(text[:KEEP_CHARS], ms)
    if len(text) > KEEP_CHARS:
        res.update(truncated=True, note=f"kept the first {KEEP_CHARS} of {len(text)} characters")
    return res


# ---------------------------------------------------------------- a command's output to a file (raw or records)
KEEP_LINES, KEEP_CHARS = 3000, 20000     # what a result keeps of a command's output (more: exported by itself)
CMD_FORMATS = ("raw", "csv", "jsonl")
CMD_KEYS = ("Cmd", "Entrypoint", "Args", "CreateCommand", "Command")   # command lines: their secrets masked
LOG_TS_Z = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) ?(.*)$", re.S)


def mask_value(key: str, v):
    """Env values and command lines with their secrets hidden (PASSWORD=…, --requirepass …, URL passwords)."""
    if key == "Env" and isinstance(v, list):
        return [mask_cmd(str(e)) for e in v]
    if key in CMD_KEYS:
        if isinstance(v, list) and all(isinstance(x, str) for x in v):
            j = shlex.join(v)
            m = mask_cmd(j)
            if m == j:
                return v
            try:
                return shlex.split(m)
            except ValueError:
                return [m]
        if isinstance(v, str):
            return mask_cmd(v)
    return v


def mask_doc(d):
    """An inspect document (or a listing's record) with the secrets of every Env and command line masked."""
    if isinstance(d, dict):
        return {k: mask_doc(mask_value(k, v)) if isinstance(v, (dict, list)) and k not in ("Env",) + CMD_KEYS
                else mask_value(k, v) for k, v in d.items()}
    if isinstance(d, list):
        return [mask_doc(x) for x in d]
    return d


def out_kind(args: List[str]) -> str:
    """What a prepared command prints: logs · events · docs (inspect's JSON) · rows (JSON lines) · text."""
    sub = args[0]
    sub2 = args[1] if len(args) > 1 else ""
    fmt = next((args[i + 1] for i, x in enumerate(args[:-1]) if x == "--format"), "") or \
        next((x.split("=", 1)[1] for x in args if x.startswith("--format=")), "")
    if sub == "logs" or (sub in ("container", "compose", "pod") and sub2 == "logs"):
        return "logs"
    if sub == "events" or (sub == "system" and sub2 == "events"):
        return "events"
    if sub == "inspect" or sub2 == "inspect":
        return "text" if fmt and "json" not in fmt else "docs"
    return "rows" if "json" in fmt else "text"


def default_format(kind: str) -> str:
    """raw for what is read as text (logs, plain output), records for what has fields."""
    return {"rows": "csv", "events": "csv", "docs": "jsonl"}.get(kind, "raw")


def export_ext(kind: str, fmt: str) -> str:
    return {"logs": "log", "docs": "json"}.get(kind, "txt") if fmt == "raw" else fmt


def event_record(ev: dict) -> dict:
    attrs = (ev.get("Actor") or {}).get("Attributes") or {}
    t = ev.get("time")
    return {"time": utc_iso(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(t)))) if isinstance(t, (int, float))
            else utc_iso(t), "type": ev.get("Type") or "", "action": ev.get("Action") or ev.get("status") or "",
            "name": attrs.get("name") or "", "id": str(ev.get("id") or (ev.get("Actor") or {}).get("ID") or "")[:12],
            "image": ev.get("from") or attrs.get("image") or "", "exit_code": attrs.get("exitCode") or ""}


def doc_record(d: dict) -> dict:
    """One inspect document as a flat record (csv): a container's fields, else the top-level values."""
    if isinstance(d.get("State"), dict) and isinstance(d.get("Config"), dict):
        c = container_of(d)
        return {"name": c["name"], "id": c["id"], "image": c["image"], "engine": c["engine"], "state": c["state"],
                "health": c["health"], "exit_code": c["exit_code"], "oom": c["oom"], "started": c["started"],
                "finished": c["finished"], "created": c["created"], "restarts": c["restarts"],
                "restart_policy": c["restart_policy"], "mem_limit": c["mem_limit"], "ports": ports_text(c),
                "volumes": ", ".join(vol_name(m) + ":" + m["dest"] for m in c["mounts"]),
                "compose": c["compose"], "unit": c["unit"]}
    d = mask_doc(d)
    return {k: (json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v) for k, v in d.items()}


class CmdRecords:
    """A command's output as csv / jsonl records, line by line: rows (JSON lines; secrets of command lines masked),
    logs (ts in UTC, level, line), events (docker's shape), docs (inspect: the whole JSON, then a record each),
    text (a table when the first line is a header like docker's / ps', else a record per line)."""

    def __init__(self, sink, kind: str, fmt: str, podman: bool = False, grep=None):
        self.sink, self.kind, self.fmt, self.podman, self.grep = sink, kind, fmt, podman, grep
        self.cols: Optional[List[str]] = None
        self.buf: List[str] = []
        self.header: Optional[List[str]] = None
        self.wide = False

    def emit(self, rec: dict):
        if self.fmt == "jsonl":
            self.sink.doc(rec)
            return
        if self.cols is None:
            self.cols = [str(k) for k in rec]
            self.sink.columns(self.cols)
        self.sink.row(self.cols, [cell(k, rec.get(k)) for k in self.cols])

    def line(self, ln: str):
        if self.kind == "docs":
            self.buf.append(ln)
            return
        if self.kind == "logs" and self.podman:
            ln = log_utc(ln)
        if self.grep is not None and not self.grep.search(ln):
            return
        if self.fmt == "raw":
            self.sink.line(ln)
        elif self.kind == "logs":
            m = LOG_TS_Z.match(ln)
            self.emit({"ts": m.group(1) if m else "", "level": log_level(ln) or "", "line": m.group(2) if m else ln})
        elif self.kind in ("rows", "events"):
            try:
                rec = json.loads(ln)
            except ValueError:
                return
            if isinstance(rec, dict):
                self.emit(event_record(rec if "Actor" in rec else podman_event(rec)) if self.kind == "events"
                          else mask_doc(rec))
        elif ln.strip():
            if self.header is None:
                h = ln.strip()
                if len(h.split()) >= 2 and re.fullmatch(r"[A-Z%#][A-Z0-9%#_ ./()-]*", h):
                    self.wide = bool(re.search(r"\S\s{2,}\S", h))
                    self.header = re.split(r"\s{2,}", h) if self.wide else h.split()
                    return
                self.header = []
            if self.header:
                k = len(self.header)
                parts = re.split(r"\s{2,}", ln.strip()) if self.wide else ln.split(None, k - 1)
                parts = (parts[:k - 1] + [" ".join(parts[k - 1:])]) if len(parts) > k else parts + [""] * (k - len(parts))
                self.emit(dict(zip(self.header, parts)))
            else:
                self.emit({"line": ln})

    def end(self):
        if self.kind != "docs":
            return
        text = "\n".join(self.buf)
        try:
            docs = json.loads(text or "[]")
        except ValueError:
            for ln in self.buf:
                self.sink.line(ln) if self.fmt == "raw" else self.emit({"line": ln})
            return
        docs = docs if isinstance(docs, list) else [docs]
        if self.fmt == "raw":
            self.sink.raw((json.dumps([mask_doc(d) for d in docs], indent=4, ensure_ascii=False) + "\n").encode())
            return
        for d in docs:
            if isinstance(d, dict):
                self.emit(doc_record(d) if self.fmt == "csv" else mask_doc(d))


SLUG_SKIP = {"--tail", "-n", "--since", "--until", "--format", "--filter", "-f", "--type", "--time", "-t"}


def slug_of(args: List[str]) -> str:
    """A file name's words: the subcommand and its targets, not its options (nor their values)."""
    words, skip = [], False
    for i, x in enumerate(args):
        if skip:
            skip = False
        elif x.startswith("-"):
            # -t is logs' --timestamps (no value) but stop's --time: a value only when it is a number
            skip = "=" not in x and x in SLUG_SKIP and (x != "-t" or args[i + 1:i + 2] != [] and
                                                        args[i + 1].isdigit())
        else:
            words.append(x)
    words = words[:5]
    return re.sub(r"[^\w.-]+", "-", "-".join(words))[:40].strip("-_") or "output"


def export_args(cli: "ContainerCLI", cmd, fmt: str) -> Tuple[List[str], str]:
    """(the args an export runs, what they print): a read only; the whole log; logs with times and events as JSON
    when the export is records."""
    podman = cli.name == "podman"
    args = prepare(cli_args(cmd), podman=podman, export=True)
    level, why = classify(args)
    if level != "read":
        raise ContainerError(f"only a read command's output is exported ({why or level}): run it, then export")
    kind = out_kind(args)
    if fmt != "raw":
        if kind == "logs" and not any(x in ("-t", "--timestamps") for x in args):
            k = args.index("logs")
            args = args[:k + 1] + ["-t"] + args[k + 1:]
        if kind == "events" and not any(x == "--format" or x.startswith("--format=") for x in args):
            args = args + ["--format", "{{json .}}"]
    return args, kind


def export_cmd(cli: "ContainerCLI", args: List[str], kind: str, path: str, fmt: str, max_rows: int = 0,
               max_bytes: int = 0, timeout: float = 600, cancel=None, grep: str = "") -> dict:
    """A read command's whole output streamed to path: raw (as printed; inspect with its secrets masked) or csv /
    jsonl records. A limit, the timeout or the user stop it: what was written is kept, marked partial."""
    if not cli.exe:
        raise ContainerError(cli.error)
    rx = None
    if grep:
        try:
            rx = re.compile(grep, re.I)
        except re.error:
            rx = re.compile(re.escape(grep), re.I)
    merge = kind == "logs"      # a log's stderr is the log too

    def write(sink):
        p = subprocess.Popen([cli.exe] + [str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT if merge else subprocess.PIPE)
        err: List[bytes] = []
        if not merge:
            threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True).start()
        why: List[str] = []
        t_end = time.time() + timeout

        def watch():
            while p.poll() is None:
                if cancel is not None and cancel.is_set():
                    why.append("stopped by the user")
                elif time.time() > t_end:
                    why.append(f"no end in {timeout:.0f} s")
                if why:
                    p.kill()
                    return
                time.sleep(0.2)
        threading.Thread(target=watch, daemon=True).start()
        recs = CmdRecords(sink, kind, fmt, cli.name == "podman", rx)
        try:
            if fmt == "raw" and kind != "docs" and rx is None and not (kind == "logs" and cli.name == "podman"):
                while True:
                    chunk = p.stdout.read1(1 << 16)
                    if not chunk:
                        break
                    sink.raw(chunk)
            else:
                for b in p.stdout:
                    recs.line(b.decode("utf-8", "replace").rstrip("\r\n"))
                recs.end()
        finally:
            if p.poll() is None:
                p.kill()
        rc = p.wait(30)
        if why:
            sink.stopped = why[0]
            raise db.ExportStop(why[0])
        if rc != 0 and not sink.bytes:
            text = (err[0] if err else b"").decode("utf-8", "replace").strip()
            raise ContainerError(line1(text, 400) or f"exit {rc}")
    return db.export_run(db.Sink(path, fmt, max_rows, max_bytes, cancel), write)


def export_kept(r: dict, path: str, fmt: str, max_rows: int = 0, max_bytes: int = 0, cancel=None) -> dict:
    """A kept result written as it is (a status table, evidence, what a command printed): no command to run again."""
    def write(sink):
        kind = r.get("kind")
        if kind == "rows":
            cols = [c.get("name") for c in r.get("columns") or []]
            recs = CmdRecords(sink, "rows", fmt)
            if fmt == "raw":
                sink.line("\t".join(str(c) for c in cols))
            for row in r.get("rows") or []:
                rec = dict(zip(cols, row))
                sink.line("\t".join("" if v is None else str(v) for v in row)) if fmt == "raw" else recs.emit(rec)
        elif kind == "docs":
            recs = CmdRecords(sink, "docs", fmt)
            recs.buf = [json.dumps(r.get("rows") or [], ensure_ascii=False, default=str)]
            recs.end()
        elif kind == "logs":
            recs = CmdRecords(sink, "logs", fmt)
            for ln in r.get("lines") or []:
                recs.line(ln)
        else:
            recs = CmdRecords(sink, "text", fmt)
            for ln in str(r.get("text") or r.get("error") or "").splitlines():
                recs.line(ln)
    return db.export_run(db.Sink(path, fmt, max_rows, max_bytes, cancel), write)


def export_text(out: str, kind: str, path: str, fmt: str, podman: bool = False, max_rows: int = 0,
                max_bytes: int = 0, cancel=None) -> dict:
    """What a command printed (already in memory: a result bigger than TAPE keeps) to path."""
    def write(sink):
        if fmt == "raw" and kind != "docs" and not (kind == "logs" and podman):
            sink.raw(out.encode("utf-8"))
            return
        recs = CmdRecords(sink, kind, fmt, podman)
        for ln in out.splitlines():
            recs.line(ln)
        recs.end()
    return db.export_run(db.Sink(path, fmt, max_rows, max_bytes, cancel), write)


# ---------------------------------------------------------------- logs: levels and rules
LOG_RULES = (  # key, pattern, severity (1 worst), title, lines needed
    ("oom", r"out of memory|OOM command not allowed|Cannot allocate memory|Killed process|oom-kill", 1,
     "out of memory", 1),
    ("disk", r"No space left on device|could not extend file|disk is full|MISCONF|Can't save in background", 1,
     "the disk is full (cannot write)", 1),
    ("corrupt", r"corrupt|invalid page in block|checksum (failure|mismatch)|Bad file format|Short read or OOM loading DB|"
                r"WiredTiger error", 1, "data corruption", 1),
    ("crash", r"\bPANIC\b|Segmentation fault|core dumped|was terminated by signal|server process .* terminated|"
              r"\bfatal error:", 1, "a crash", 1),
    ("conns", r"too many (clients|connections)|remaining connection slots|max number of clients reached|"
              r"connection limit exceeded", 2, "the connection limit", 1),
    ("recovery", r"database system was (interrupted|not properly shut down)|automatic recovery in progress|"
                 r"Detected unclean shutdown", 2, "crash recovery", 1),
    ("auth", r"password authentication failed|authentication failed|NOAUTH|WRONGPASS|Authentication failed", 3,
     "failed logins", 5),
    ("deadlock", r"deadlock detected", 3, "deadlocks", 1),
    ("checkpoint", r"checkpoints are occurring too frequently", 3, "checkpoints too frequent", 1),
    ("errors", r"\b(ERROR|FATAL|CRITICAL)\b|\"s\":\"[EF]\"|\s#\s.*(error|Error)", 3, "a burst of errors", 20),
)
OUTAGE = ("down", "oom", "crash", "restarting", "unhealthy", "conn", "disk", "corrupt", "recovery", "oomlog")
STARTUP_GRACE = 30.0     # seconds after a container starts when its server may not answer yet


def scan_logs(lines: List[str]) -> Dict[str, dict]:
    """key -> {"n": matching lines, "lines": the last few} for each rule that matched."""
    out: Dict[str, dict] = {}
    for ln in lines:
        for key, pat, _, _, _ in LOG_RULES:
            if re.search(pat, ln, re.I if key not in ("errors",) else 0):
                x = out.setdefault(key, {"n": 0, "lines": []})
                x["n"] += 1
                x["lines"] = (x["lines"] + [ln[:400]])[-8:]
    return out


# ---------------------------------------------------------------- containers ↔ connections
def url_target(cfg: dict) -> Tuple[str, int, str]:
    """(host, port, engine) of a connection."""
    try:
        eng = db.engine_of(cfg)
    except db.DbError:
        return "", 0, ""
    u = urlparse(db.expand(str(cfg.get("url") or "")))
    try:
        port = u.port or CPORT.get(eng, 0)
    except ValueError:
        port = 0
    return (u.hostname or ""), port, eng


def link(conns: Dict[str, dict], containers: List[dict]) -> Dict[str, str]:
    """connection -> container: connections.yaml "container:", else the container publishing the URL's port."""
    out = {}
    names = {c["name"] for c in containers}
    for name, cfg in conns.items():
        if cfg.get("container"):
            if cfg["container"] in names:
                out[name] = cfg["container"]
            continue
        host, port, eng = url_target(cfg)
        if eng in ("sqlite", "duckdb") or not port or host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", ""):
            continue
        for c in containers:
            if any(p["host_port"] == port for p in c["ports"]):
                out[name] = c["name"]
                break
    return out


def suggest_conn(c: dict) -> Optional[dict]:
    """A connection for a database container (its credentials from its environment)."""
    eng = c.get("engine")
    if eng not in QUERYABLE:
        return None
    port = host_port(c, CPORT[eng])
    if not port:
        return None
    env = c.get("env") or {}
    q = lambda s: quote(str(s), safe="")  # noqa: E731
    if eng == "postgres":
        user = env.get("POSTGRES_USER") or "postgres"
        pw = env.get("POSTGRES_PASSWORD") or ""
        url = f"postgresql://{q(user)}{':' + q(pw) if pw else ''}@127.0.0.1:{port}/{env.get('POSTGRES_DB') or user}"
    elif eng == "mongodb":
        u, pw = env.get("MONGO_INITDB_ROOT_USERNAME"), env.get("MONGO_INITDB_ROOT_PASSWORD")
        auth = f"{q(u)}:{q(pw)}@" if u and pw else ""
        url = f"mongodb://{auth}127.0.0.1:{port}/{env.get('MONGO_INITDB_DATABASE') or 'test'}" + \
              ("?authSource=admin" if auth else "")
    elif eng == "redis":
        pw = env.get("REDIS_PASSWORD") or ""
        cmd = c.get("cmd") or []
        if "--requirepass" in cmd and cmd.index("--requirepass") + 1 < len(cmd):
            pw = cmd[cmd.index("--requirepass") + 1]
        url = f"redis://{':' + q(pw) + '@' if pw else ''}127.0.0.1:{port}/0"
    elif eng in ("memgraph", "neo4j"):
        auth = env.get("NEO4J_AUTH") or ""
        u, _, pw = auth.partition("/")
        if eng == "memgraph" and env.get("MEMGRAPH_USER"):
            u, pw = env["MEMGRAPH_USER"], env.get("MEMGRAPH_PASSWORD") or ""
        url = f"bolt://{q(u) + ':' + q(pw) + '@' if u and pw and auth != 'none' else ''}127.0.0.1:{port}"
    else:
        u, pw = env.get("CLICKHOUSE_USER") or "", env.get("CLICKHOUSE_PASSWORD") or ""
        url = f"clickhouse://{q(u) + ':' + q(pw) + '@' if u else ''}127.0.0.1:{port}/{env.get('CLICKHOUSE_DB') or 'default'}"
    return {"engine": eng, "url": url, "container": c["name"]}


# ---------------------------------------------------------------- backups
def stamp() -> str:
    return utc_now().replace("-", "").replace(":", "")


def sha256(path: str) -> str:
    h = hashlib.sha256()
    if os.path.isdir(path):
        for root, _, files in sorted(os.walk(path)):
            for f in sorted(files):
                with open(os.path.join(root, f), "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
        return h.hexdigest()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def size_of(path: str) -> int:
    if os.path.isdir(path):
        return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)
    return os.path.getsize(path) if os.path.exists(path) else 0


def pg_parts(cfg: dict) -> Tuple[str, str, str, str]:
    """(user, password, database, url) of a postgres connection."""
    url = db.expand(str(cfg.get("url") or ""))
    u = urlparse(url)
    user = unquote(u.username or "") or os.environ.get("USER") or "postgres"
    return user, unquote(u.password or ""), (u.path or "/").lstrip("/") or user, url


def mongo_auth(cfg: dict) -> List[str]:
    u = urlparse(db.expand(str(cfg.get("url") or "")))
    if u.username:
        src = re.search(r"authSource=(\w+)", u.query or "")
        return ["--username", unquote(u.username), "--password", unquote(u.password or ""),
                "--authenticationDatabase", src.group(1) if src else "admin"]
    return []


def redis_auth(cfg: dict) -> List[str]:
    u = urlparse(db.expand(str(cfg.get("url") or "")))
    pw = unquote(u.password or "")
    out = ["--no-auth-warning", "-a", pw] if pw else []
    if u.username and u.username not in ("", "default"):
        out = ["--user", unquote(u.username)] + out
    return out


def backup(dock: "ContainerCLI", conn: str, cfg: dict, engine: str, container: str, adapter, dest: str,
           timeout: float = 3600, cancel=None) -> dict:
    """A backup of connection conn into folder dest; {"path","method","note"} (sha256, bytes, verify: added later)."""
    os.makedirs(dest, exist_ok=True)
    st = stamp()
    if engine == "postgres":
        user, pw, dbn, url = pg_parts(cfg)
        path = os.path.join(dest, f"{st}-{dbn}.dump")
        if container and dock.exe:
            env = ["-e", f"PGPASSWORD={pw}"] if pw else []
            note = dock.stream_to_file(["exec"] + env + [container, "pg_dump", "-U", user, "-d", dbn, "-Fc"], path,
                                       timeout, cancel)
            return {"path": path, "method": f"pg_dump -Fc in {container}", "note": note}
        if shutil.which("pg_dump"):
            note = stream_cmd(["pg_dump", "-Fc", "-d", url], path, timeout, cancel)
            return {"path": path, "method": "pg_dump -Fc (this machine)", "note": note}
        raise ContainerError("no container and no pg_dump on this machine")
    if engine == "mongodb":
        path = os.path.join(dest, f"{st}-{conn}.archive.gz")
        if container and dock.exe:
            note = dock.stream_to_file(["exec", container, "mongodump", "--archive", "--gzip", "--quiet"] +
                                       mongo_auth(cfg), path, timeout, cancel)
            return {"path": path, "method": f"mongodump --archive --gzip in {container}", "note": note}
        if shutil.which("mongodump"):
            note = stream_cmd(["mongodump", "--uri", db.expand(cfg["url"]), "--archive", "--gzip", "--quiet"], path,
                              timeout, cancel)
            return {"path": path, "method": "mongodump (this machine)", "note": note}
        raise ContainerError("no container and no mongodump on this machine")
    if engine == "redis":
        path = os.path.join(dest, f"{st}-{conn}.rdb")
        if container and dock.exe:
            note = dock.stream_to_file(["exec", container, "redis-cli"] + redis_auth(cfg) + ["--rdb", "-"], path,
                                       timeout, cancel)
            return {"path": path, "method": f"redis-cli --rdb in {container}", "note": note}
        if shutil.which("redis-cli"):
            u = urlparse(db.expand(cfg["url"]))
            stream_cmd(["redis-cli", "-h", u.hostname or "127.0.0.1", "-p", str(u.port or 6379)] + redis_auth(cfg) +
                       ["--rdb", path + ".x"], path + ".ignored", timeout, cancel)
            safe_replace(path + ".x", path)
            try:
                os.remove(path + ".ignored")
            except OSError:
                pass
            return {"path": path, "method": "redis-cli --rdb (this machine)", "note": ""}
        raise ContainerError("no container and no redis-cli on this machine")
    if engine == "sqlite":
        import sqlite3
        path = os.path.join(dest, f"{st}-{os.path.basename(adapter.path)}")
        src = sqlite3.connect(adapter._ro_uri(), uri=True)
        dst = sqlite3.connect(path + ".part")
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        safe_replace(path + ".part", path)
        return {"path": path, "method": "sqlite online backup", "note": ""}
    if engine == "duckdb":
        import duckdb
        path = os.path.join(dest, f"{st}-{os.path.splitext(os.path.basename(adapter.path))[0]}")
        con = duckdb.connect(adapter.path, read_only=True)
        try:
            con.execute(f"EXPORT DATABASE '{path}' (FORMAT PARQUET)")
        finally:
            con.close()
        return {"path": path, "method": "duckdb EXPORT DATABASE (parquet)", "note": ""}
    if engine == "memgraph":
        path = os.path.join(dest, f"{st}-{conn}.cypherl")
        adapter.connect()
        n = 0
        with open(path + ".part", "w", encoding="utf-8") as f, adapter.driver.session() as s:
            for rec in s.run("DUMP DATABASE;"):
                f.write(str(rec[0]).rstrip() + "\n")
                n += 1
                if cancel is not None and cancel.is_set():
                    raise ContainerError("stopped by the user")
        safe_replace(path + ".part", path)
        return {"path": path, "method": "memgraph DUMP DATABASE (the whole instance)", "note": f"{n} statements"}
    if engine == "clickhouse":
        import requests
        path = os.path.join(dest, f"{st}-{adapter.db}")
        os.makedirs(path, exist_ok=True)
        tables = adapter.run(f"SELECT name FROM system.tables WHERE database = '{adapter.db}' AND engine NOT LIKE "
                             "'%View' AND NOT is_temporary ORDER BY name")
        n = 0
        for (t,) in tables.get("rows") or []:
            ddl = adapter.run(f"SHOW CREATE TABLE `{adapter.db}`.`{t}`")
            with open(os.path.join(path, f"{t}.sql"), "w", encoding="utf-8") as f:
                f.write(str((ddl.get("rows") or [[""]])[0][0]) + ";\n")
            r = requests.post(adapter.base, params={"database": adapter.db, "readonly": 2},
                              data=f"SELECT * FROM `{t}` FORMAT Native".encode(), auth=adapter.auth, stream=True,
                              timeout=(5, timeout))
            if r.status_code != 200:
                raise ContainerError(line1(r.text, 300))
            with open(os.path.join(path, f"{t}.native"), "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
            n += 1
        return {"path": path, "method": "clickhouse SHOW CREATE + Native per table", "note": f"{n} tables"}
    raise ContainerError(f"no backup for {engine} yet (neo4j: neo4j-admin database dump, with the database stopped)")


def verify(dock: "ContainerCLI", rec: dict, cfg: dict, engine: str, container: str) -> dict:
    """{"ok", "detail"}: the backup read back (a listing, a dry run, a check), not restored."""
    path = rec["path"]
    try:
        if engine == "postgres":
            if container and dock.exe:
                rc, out = dock.feed(["exec", "-i", container, "pg_restore", "-l"], path, 600)
            elif shutil.which("pg_restore"):
                p = subprocess.run(["pg_restore", "-l", path], capture_output=True, timeout=600)
                rc, out = p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
            else:
                return {"ok": None, "detail": "no pg_restore to read it back"}
            if rc:
                return {"ok": False, "detail": line1(out, 300)}
            toc = [ln for ln in out.splitlines() if ln and not ln.startswith(";")]
            data = sum(1 for ln in toc if " TABLE DATA " in ln)
            return {"ok": True, "detail": f"pg_restore -l: {len(toc)} entries, {data} tables with data"}
        if engine == "mongodb":
            if not (container and dock.exe):
                return {"ok": None, "detail": "no container to read it back"}
            rc, out = dock.feed(["exec", "-i", container, "mongorestore", "--archive", "--gzip", "--dryRun"] +
                                mongo_auth(cfg), path, 600)
            n = re.findall(r"(\d+) document\(s\) restored successfully", out)
            return {"ok": rc == 0, "detail": ("mongorestore --dryRun: ok" + (f", {n[-1]} documents" if n else ""))
                    if rc == 0 else line1(out, 300)}
        if engine == "redis":
            with open(path, "rb") as f:
                head = f.read(9)
            if not head.startswith(b"REDIS"):
                return {"ok": False, "detail": "not an RDB file (no REDIS header)"}
            if container and dock.exe:
                rc, out = dock.feed(["exec", "-i", container, "sh", "-c", "cat > /tmp/xpfi-check.rdb && "
                                     "redis-check-rdb /tmp/xpfi-check.rdb; r=$?; rm -f /tmp/xpfi-check.rdb; exit $r"],
                                    path, 600)
                keys = re.search(r"(\d+) keys read", out)
                return {"ok": rc == 0 and "RDB looks OK" in out,
                        "detail": f"redis-check-rdb: {'RDB looks OK' if 'RDB looks OK' in out else line1(out, 200)}"
                                  + (f", {keys.group(1)} keys" if keys else "")}
            return {"ok": True, "detail": f"RDB header {head.decode('ascii', 'replace')}"}
        if engine == "sqlite":
            import sqlite3
            con = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)
            try:
                r = con.execute("PRAGMA integrity_check").fetchone()[0]
                n = con.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
            finally:
                con.close()
            return {"ok": r == "ok", "detail": f"integrity_check: {r}, {n} tables"}
        if engine == "duckdb":
            ok = os.path.exists(os.path.join(path, "schema.sql")) and os.path.exists(os.path.join(path, "load.sql"))
            return {"ok": ok, "detail": f"{len(os.listdir(path))} files" + ("" if ok else ", no schema.sql/load.sql")}
        if engine == "memgraph":
            with open(path, encoding="utf-8") as f:
                n = sum(1 for _ in f)
            return {"ok": n > 0, "detail": f"{n} statements"}
        if engine == "clickhouse":
            files = os.listdir(path)
            return {"ok": bool(files), "detail": f"{sum(f.endswith('.sql') for f in files)} tables"}
    except (OSError, ContainerError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "detail": line1(e, 300)}
    return {"ok": None, "detail": "no check for this engine"}


def restore_plan(rec: dict, cfg: dict, engine: str, container: str, target: str) -> dict:
    """What a restore does: {"level", "text", "steps": [container CLI args lists], "feed": index of the step reading the file}.
    target "new" (the default) restores beside the original; "same" over it."""
    same = target == "same"
    path = rec["path"]
    if engine == "postgres":
        if not container:
            raise ContainerError("a postgres restore runs through its container (none is linked)")
        user, pw, dbn, _ = pg_parts(cfg)
        env = ["-e", f"PGPASSWORD={pw}"] if pw else []
        if same:
            return {"level": "danger", "text": f"pg_restore --clean over database {dbn} in {container}",
                    "steps": [["exec", "-i"] + env + [container, "pg_restore", "-U", user, "-d", dbn, "--clean",
                                                      "--if-exists", "--no-owner"]], "feed": 0, "db": dbn}
        new = f"{dbn}_restore_{stamp()[4:13].replace('T', '_').lower()}"
        return {"level": "write", "text": f"a new database {new} in {container}, filled from {os.path.basename(path)}",
                "steps": [["exec"] + env + [container, "createdb", "-U", user, new],
                          ["exec", "-i"] + env + [container, "pg_restore", "-U", user, "-d", new, "--no-owner"]],
                "feed": 1, "db": new}
    if engine == "mongodb":
        if not container:
            raise ContainerError("a mongodb restore runs through its container (none is linked)")
        base = ["exec", "-i", container, "mongorestore", "--archive", "--gzip"] + mongo_auth(cfg)
        if same:
            return {"level": "danger", "text": f"mongorestore --drop in {container} (collections replaced)",
                    "steps": [base + ["--drop"]], "feed": 0}
        return {"level": "write", "text": f"mongorestore into <db>_restore databases in {container}",
                "steps": [base + ["--nsExclude", "admin.*", "--nsExclude", "config.*", "--nsFrom", "$db$.$col$",
                                  "--nsTo", "$db$_restore.$col$"]], "feed": 0}
    if engine == "redis":
        if not container:
            raise ContainerError("a redis restore replaces dump.rdb in its container (none is linked)")
        return {"level": "danger", "text": f"stop {container}, replace /data/dump.rdb, start it (every key replaced)",
                "steps": [["stop", container], ["cp", path, f"{container}:/data/dump.rdb"], ["start", container]],
                "feed": -1}
    if engine == "sqlite":
        return {"level": "danger" if same else "write",
                "text": ("replace the database file (the old one kept as .before-restore)" if same else
                         "a copy beside the database file"), "steps": [], "feed": -1, "sqlite": True}
    raise ContainerError(f"no restore for {engine} yet")


# ---------------------------------------------------------------- new database containers
PROVISION = {
    "postgres": {"image": "docker.io/library/postgres:{v}-alpine", "v": "18", "port": 5432,
                 "data": lambda v: "/var/lib/postgresql" if str(v).split(".")[0].isdigit() and
                 int(str(v).split(".")[0]) >= 18 else "/var/lib/postgresql/data",
                 "env": lambda pw: {"POSTGRES_USER": "xpfi", "POSTGRES_PASSWORD": pw, "POSTGRES_DB": "app"},
                 "health": "pg_isready -U xpfi -d app"},
    "redis": {"image": "docker.io/library/redis:{v}-alpine", "v": "7", "port": 6379, "data": lambda v: "/data", "env": lambda pw: {},
              "cmd": lambda pw: ["redis-server", "--appendonly", "yes", "--requirepass", pw],
              "health": "redis-cli --no-auth-warning -a \"$REDIS_PASSWORD\" ping", "env_extra": "REDIS_PASSWORD"},
    "mongodb": {"image": "docker.io/library/mongo:{v}", "v": "7", "port": 27017, "data": lambda v: "/data/db",
                "env": lambda pw: {"MONGO_INITDB_ROOT_USERNAME": "xpfi", "MONGO_INITDB_ROOT_PASSWORD": pw}},
    "memgraph": {"image": "docker.io/memgraph/memgraph:{v}", "v": "latest", "port": 7687, "data": lambda v: "/var/lib/memgraph",
                 "env": lambda pw: {}},
    "neo4j": {"image": "docker.io/library/neo4j:{v}", "v": "5", "port": 7687, "data": lambda v: "/data",
              "env": lambda pw: {"NEO4J_AUTH": f"neo4j/{pw}"}},
    "clickhouse": {"image": "docker.io/clickhouse/clickhouse-server:{v}", "v": "latest", "port": 8123,
                   "data": lambda v: "/var/lib/clickhouse",
                   "env": lambda pw: {"CLICKHOUSE_USER": "xpfi", "CLICKHOUSE_PASSWORD": pw, "CLICKHOUSE_DB": "app",
                                      "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT": "1"}},
}


def provision_plan(engine: str, name: str, port: int, version: str = "", memory: str = "") -> dict:
    """{"args": the run args, "cfg": the connection, "pw"}: a database container on 127.0.0.1:port."""
    engine = {"pg": "postgres", "postgresql": "postgres", "mongo": "mongodb"}.get(engine, engine)
    spec = PROVISION.get(engine)
    if not spec:
        raise ContainerError(f"provision engines: {', '.join(PROVISION)}")
    if not re.match(r"^[a-zA-Z0-9][\w.-]{0,62}$", name or ""):
        raise ContainerError("a container name: letters, digits, _ . -")
    v = str(version or spec["v"])
    pw = secrets.token_urlsafe(18).replace("-", "x").replace("_", "y")
    image = spec["image"].format(v=v)
    env = dict(spec["env"](pw))
    if spec.get("env_extra"):
        env[spec["env_extra"]] = pw
    args = ["run", "-d", "--name", name, "--restart", "unless-stopped", "--label", "xpfi.managed=1",
            "-p", f"127.0.0.1:{int(port)}:{spec['port']}", "-v", f"xpfi-{name}-data:{spec['data'](v)}"]
    if memory:
        args += ["--memory", memory]
    for k, val in env.items():
        args += ["-e", f"{k}={val}"]
    if spec.get("health"):
        args += ["--health-cmd", spec["health"], "--health-interval", "5s", "--health-timeout", "3s",
                 "--health-retries", "10"]
    args.append(image)
    if spec.get("cmd"):
        args += spec["cmd"](pw)
    fake = {"engine": engine, "ports": [{"port": spec["port"], "host_port": int(port), "host_ip": "127.0.0.1",
                                         "proto": "tcp"}], "env": env, "cmd": spec["cmd"](pw) if spec.get("cmd") else [],
            "name": name}
    cfg = suggest_conn(fake) or {}
    return {"args": args, "cfg": cfg, "image": image, "engine": engine}


# ---------------------------------------------------------------- the monitor and the operations
class Ops:
    """The maintainer: the monitor thread, and the container / logs / status / backup / restore / provision / incident
    actions of the agent (agent.act and the user's === commands come here)."""

    def __init__(self, agent):
        self.agent = agent
        self.mem = agent.mem
        self.args = agent.args
        self.cli = ContainerCLI(getattr(self.args, "engine", "auto") or "auto")
        self.migrate()
        self.lock = threading.RLock()
        self.snap: dict = {"ts": None, "containers": {}, "stats": {}, "pings": {}, "logs": {}, "links": {}}
        self.series: Dict[Tuple[str, str], collections.deque] = collections.defaultdict(
            lambda: collections.deque(maxlen=40))
        self.expected: Dict[str, float] = {}     # container -> until: xpfi (or the user through xpfi) stopped it
        self.log_since: Dict[str, int] = {}
        self.events_since = int(time.time())
        self.quiet: Dict[int, int] = collections.Counter()
        self.mon: Dict[str, db.Adapter] = {}
        self.restarted: Dict[str, float] = {}
        self.suggested: set = set()
        self.version = 0
        self.ticks = 0
        self.stop_ev = threading.Event()
        self.wake = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.busy_backup: set = set()
        self.health_seen: Dict[str, str] = {}   # container -> the last health event audited (podman sends each check)
        self.health_own: set = set()            # podman containers whose checks xpfi runs (no systemd timer)
        self.on_change: Callable = lambda: None
        self.on_alert: Callable = lambda text, c=None: None

    # ----- helpers
    def migrate(self):
        """Memory written while both were 'docker': the pseudo-schema file, pins, the approvals kept as 'always'."""
        mem = self.mem
        try:
            for ext in (".json", ".log.jsonl"):
                a, b = os.path.join(mem.home, "base", "equipment", "schema", OLD + ext), os.path.join(mem.home, "base", "equipment", "schema", SCHEMA + ext)
                if os.path.exists(a) and not os.path.exists(b):
                    safe_replace(a, b)
            tr = mem.state.get("trusted") or {}
            if OLD in tr:
                tr[ACTION] = list(dict.fromkeys((tr.get(ACTION) or []) + (tr.pop(OLD) or [])))
                mem.save_state()
            old = f"{OLD}/container/"
            for c in mem.cards():
                n = int(c.get("n") or 0)
                if n and any(str(p.get("id") if isinstance(p, dict) else p).startswith(old) for p in c.get("pinned") or []):
                    mem.update(n, lambda cc: cc.update(pinned=[
                        dict(p, id=obj_id(str(p["id"])[len(old):]), conn=SCHEMA) if isinstance(p, dict) and
                        str(p.get("id")).startswith(old) else p for p in cc.get("pinned") or []]))
        except Exception as e:  # noqa: BLE001 — a failed migration only leaves old names
            self.say(f"⚠ migrating docker → container names: {type(e).__name__}: {line1(e, 160)}", "warn", None)

    def say(self, text: str, col: str = "plain", c=None):
        """A line in context c's console (None: the XPFI pane only, not kept)."""
        self.agent.say(text, col, c if c else 0)

    def interval(self) -> float:
        return float(getattr(self.args, "monitor", 30) or 0)

    def container(self, name: str) -> Optional[dict]:
        return (self.snap.get("containers") or {}).get(name)

    def container_of_conn(self, conn: str) -> str:
        return (self.snap.get("links") or {}).get(conn) or str((self.agent.conns.get(conn) or {}).get("container") or "")

    def conn_of_container(self, name: str) -> str:
        for k, v in (self.snap.get("links") or {}).items():
            if v == name:
                return k
        return ""

    def target_of(self, ref: str) -> Tuple[str, str]:
        """(container, connection) for a name that is either."""
        ref = str(ref or "").strip()
        if ref in self.agent.conns:
            return self.container_of_conn(ref), ref
        if ref in (self.snap.get("containers") or {}):
            return ref, self.conn_of_container(ref)
        for name in self.snap.get("containers") or {}:
            if ref and ref in name:
                return name, self.conn_of_container(name)
        return "", ""

    def refresh(self):
        """Containers and links now (outside a tick: a command needs them)."""
        if not self.cli.check():
            return
        try:
            cs = self.cli.ps()
        except ContainerError:
            return
        with self.lock:
            links = link(self.agent.conns, cs)
            self.snap["containers"] = {c["name"]: c for c in cs}
            self.snap["links"] = links
            self.snap["watched"] = sorted({c["name"] for c in cs if c["engine"]} | set(links.values()))

    def container_line(self, name: str) -> str:
        """One container as a line: image, state, cpu / mem, ports, its connection and ping."""
        c = self.container(name)
        if not c:
            return ""
        s = (self.snap.get("stats") or {}).get(name) or {}
        conn = self.conn_of_container(name)
        pg = (self.snap.get("pings") or {}).get(conn) or {}
        bits = [f"container {name} ({c['image']}{', ' + c['engine'] if c['engine'] else ''}): {state_text(c)}"]
        if s.get("cpu") is not None:
            bits.append(f"cpu {s['cpu']:.1f}%")
        if s.get("mem"):
            bits.append(f"mem {rd.human_bytes(s['mem'])}" + (f" ({s['mem_pct']:.0f}% of {rd.human_bytes(s['mem_limit'])})"
                                                             if s.get("mem_pct") is not None else ""))
        if c.get("ports"):
            bits.append(f"ports {ports_text(c)}")
        if conn:
            bits.append(f"connection {conn}: " + (f"ping {rd.fmt_ms(pg.get('ms'))}" if pg.get("ok") else
                                                    f"DOWN ({clip(pg.get('error'), 80)})" if pg else "not checked"))
        if c.get("mounts"):
            bits.append("volumes " + ", ".join(vol_name(m) + ":" + m["dest"] for m in c["mounts"][:3]))
        return " · ".join(bits)

    def host_text(self, conn: str = "", inc: Optional[dict] = None, limit: int = 6) -> str:
        """[HOST] for a prompt: the context's container first, the incident's, then the other database containers;
        the open incidents."""
        if not self.snap.get("ts") and not self.snap.get("containers"):
            if not self.cli.exe or not self.cli.check():
                return ""
            self.refresh()
        names = []
        for x in (self.container_of_conn(conn) if conn else "", (inc or {}).get("target") or ""):
            if x and x in (self.snap.get("containers") or {}) and x not in names:
                names.append(x)
        for x in self.snap.get("watched") or []:
            if x not in names:
                names.append(x)
        lines = [" - " + self.container_line(x) for x in names[:limit]]
        if len(names) > limit:
            lines.append(f" - … {len(names) - limit} more (status lists them)")
        incs = self.mem.incidents(("open", "investigating", "mitigated"))
        if incs:
            lines.append(" incidents: " + "; ".join(f"i{x['id']} sev{x['sev']} {x['status']} {clip(x['title'], 70)}"
                                                    for x in incs[-5:]))
        if not lines:
            return ""
        head = f"[HOST] database containers on this machine ({self.cli.desc()}" \
               + (f", seen {when(self.snap.get('ts'))}" if self.snap.get("ts") else "") + ")"
        if self.cli.name == "podman":
            lines += [f" podman: {x}" for x in self.cli.notes] + [
                " podman: the container action runs podman (docker's subcommands, plus pod, kube, generate, healthcheck, "
                "quadlet, machine); give images with their registry (docker.io/library/postgres:17)"]
        return head + "\n" + "\n".join(lines)

    # ----- the monitor
    def start(self):
        """The monitor thread (once; --monitor 0 / ===mon off pauses it)."""
        if self.thread is None and self.interval() > 0:
            self.thread = threading.Thread(target=self.loop, daemon=True, name="xpfi-monitor")
            self.thread.start()

    def stop(self):
        self.stop_ev.set()
        self.wake.set()

    def loop(self):
        time.sleep(1.0)
        while not self.stop_ev.is_set():
            t0 = time.time()
            try:
                if self.interval() > 0:
                    self.tick()
            except Exception as e:  # noqa: BLE001 — the monitor keeps going
                self.say(f"⚠ monitor: {type(e).__name__}: {line1(e, 200)}", "warn", None)
            wait = max(1.0, self.interval() - (time.time() - t0)) if self.interval() > 0 else 30.0
            self.wake.wait(wait)
            self.wake.clear()

    def tick(self):
        now = int(time.time())
        prev = dict(self.snap.get("containers") or {})
        cli_ok = self.cli.check()
        cs: List[dict] = []
        stats: Dict[str, dict] = {}
        if cli_ok:
            try:
                cs = self.cli.ps()
            except ContainerError as e:
                self.cli.error = str(e)
            try:
                if any(c["running"] for c in cs):
                    stats = self.cli.stats()
            except ContainerError:
                stats = {}
        conns = dict(self.agent.conns)
        links = link(conns, cs) if cs else {}
        watched = {c["name"] for c in cs if c["engine"]} | set(links.values())
        # pings
        pings = {}
        for name, cfg in conns.items():
            pings[name] = self.ping(name, cfg, links.get(name), {c["name"]: c for c in cs})
        # logs since the last tick
        logscan: Dict[str, dict] = {}
        for c in cs:
            if c["name"] not in watched or not c["running"]:
                continue
            since = self.log_since.get(c["name"], now - max(60, int(self.interval() or 30)))
            try:
                lines = self.cli.logs(c["name"], tail=2000, since=str(since))
            except ContainerError:
                lines = []
            self.log_since[c["name"]] = now
            hits = scan_logs(lines)
            errs = [ln for ln in lines if log_level(ln) == "err"]
            logscan[c["name"]] = {"lines": len(lines), "errors": len(errs), "hits": hits, "last_err": errs[-8:]}
        # the engine's events → audit (a health event only when the health changed: podman sends every check)
        if cli_ok:
            try:
                for ev in self.cli.events(self.events_since, now):
                    attrs = (ev.get("Actor") or {}).get("Attributes") or {}
                    name = attrs.get("name") or ""
                    act = str(ev.get("Action") or ev.get("status") or "")
                    if act.startswith("health_status"):
                        if self.health_seen.get(name) == act:
                            continue
                        self.health_seen[name] = act
                    if name in watched and act.split("_")[0].split(":")[0] not in QUIET_EVENTS:
                        self.mem.audit(who=self.cli.name, op="event", target=name, text=f"{act}" + (
                            f" exitCode={attrs['exitCode']}" if attrs.get("exitCode") else ""), level="info", ok=True,
                            ts=utc_now(float(ev.get("time") or now)))
            except ContainerError:
                pass
            self.events_since = now + 1
        with self.lock:
            self.snap = {"ts": utc_now(), "containers": {c["name"]: c for c in cs}, "stats": stats, "pings": pings,
                         "logs": logscan, "links": links, "watched": sorted(watched),
                         "cli": {"ok": cli_ok, "version": self.cli.version, "error": self.cli.error,
                                    "engine": self.cli.name, "desc": self.cli.desc(),
                                    "notes": list(self.cli.notes)}}
        for name in watched:
            s = stats.get(name) or {}
            self.series[(name, "cpu")].append(s.get("cpu") or 0.0)
            self.series[(name, "mem")].append(s.get("mem") or 0.0)
        for name, p in pings.items():
            self.series[(name, "ping")].append(p.get("ms") if p.get("ok") else None)
        self.mem.metrics({"containers": {n: {"state": c["state"], "health": c["health"], "restarts": c["restarts"],
                                             "cpu": (stats.get(n) or {}).get("cpu"), "mem": (stats.get(n) or {}).get("mem")}
                                         for n, c in self.snap["containers"].items() if n in watched},
                          "pings": {k: (v.get("ms") if v.get("ok") else None) for k, v in pings.items()}})
        self.container_schema(cs)
        if cli_ok and self.cli.name == "podman":
            self.podman_health(cs, watched)
        # rules → incidents; clear what recovered
        for sig in self.signals(prev, self.snap):
            self.raise_signal(sig)
        self.clear()
        self.suggest(cs, links)
        if getattr(self.args, "auto_restart", False):
            self.auto_restart()
        self.due_backups()
        self.ticks += 1
        self.version += 1
        self.on_change()

    def ping(self, name: str, cfg: dict, container: Optional[str], cs: Dict[str, dict]) -> dict:
        old = (self.snap.get("pings") or {}).get(name) or {}
        c = cs.get(container or "")
        if c is not None and not c["running"]:
            return {"ok": False, "ms": None, "error": f"container {container} {c['state']}",
                    "fails": int(old.get("fails") or 0) + 1, "stopped": c.get("exit_code") == 0 and not c.get("oom")}
        try:
            a = self.mon.get(name)
            if a is None:
                a = db.open_adapter(name, cfg, timeout=float(getattr(self.args, "ping_timeout", 5) or 5), fetch=5)
                self.mon[name] = a
            t0 = time.perf_counter()
            a.ping()
            return {"ok": True, "ms": round((time.perf_counter() - t0) * 1000, 2), "error": "", "fails": 0}
        except Exception as e:  # noqa: BLE001
            a = self.mon.pop(name, None)
            if a is not None:
                try:
                    a.close()
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": False, "ms": None, "error": line1(e, 200), "fails": int(old.get("fails") or 0) + 1}

    def podman_health(self, cs: List[dict], watched: set):
        """podman runs a container's health check from a systemd timer; with no systemd (WSL, a container, no user
        session) the checks never run and the health stays 'starting' or old: xpfi runs an overdue one itself."""
        now = time.time()
        for c in cs:
            if not c["running"] or not c.get("health_every") or c["name"] not in watched:
                continue
            last = iso_epoch(c.get("health_last")) or iso_epoch(c.get("started"))
            if not last or now - last < max(3 * c["health_every"], 2 * (self.interval() or 30), 20):
                continue
            try:
                rc, out, err = self.cli._run(["healthcheck", "run", c["name"]], timeout=60)
            except ContainerError as e:
                rc, out, err = 1, "", str(e)
            res = (out or err).strip() or ("healthy" if rc == 0 else f"exit {rc}")
            if c["name"] not in self.health_own:
                self.health_own.add(c["name"])
                self.say(f"   ♥ {c['name']}: podman did not run its health check for {age(utc_now(last))} "
                         f"(no systemd timer?): xpfi runs it at each look → {clip(res, 60)}", "dim", None)
                self.mem.audit(who="monitor", op="podman", target=c["name"], text=f"podman healthcheck run "
                               f"{c['name']} (its timer did not run it)", level="read", approval="policy", ok=rc == 0,
                               error="" if rc == 0 else line1(res, 200))
            c["health"] = "healthy" if rc == 0 else ("unhealthy" if rc == 1 and "unhealthy" in res else c["health"])

    def container_schema(self, cs: List[dict]):
        """Containers as a pseudo-schema 'containers' (pins, describe and facts work on them as on tables)."""
        nodes = [{"id": SCHEMA, "parent": None, "kind": "conn", "name": SCHEMA, "path": SCHEMA,
                  "detail": f"{self.cli.desc()} · {len(cs)} containers",
                  "meta": {"engine": SCHEMA, "cli": self.cli.name}}]
        for c in cs:
            if not c["engine"] and c["name"] not in (self.snap.get("links") or {}).values():
                continue
            nodes.append({"id": obj_id(c["name"]), "parent": SCHEMA, "kind": "container",
                          "name": c["name"], "path": c["name"],
                          "detail": f"{c['image']} · {state_text(c)}" + (f" · {ports_text(c)}" if c["ports"] else ""),
                          "meta": {"engine": c["engine"], "image": c["image"], "state": c["state"],
                                   "health": c["health"], "restarts": c["restarts"],
                                   "volumes": [vol_name(m) for m in c["mounts"]]}})
        old = self.mem.load_schema(SCHEMA)
        if [(n["id"], n["detail"]) for n in old.get("nodes") or []] != [(n["id"], n["detail"]) for n in nodes]:
            self.mem.save_schema(SCHEMA, SCHEMA, nodes)

    # ----- rules
    def signals(self, prev: Dict[str, dict], snap: dict) -> List[dict]:
        out = []
        links = snap.get("links") or {}
        by_ct = {v: k for k, v in links.items()}
        now = time.time()
        for name, c in (snap.get("containers") or {}).items():
            if name not in (snap.get("watched") or []):
                continue
            p = prev.get(name)
            conn = by_ct.get(name, "")
            planned = self.expected.get(name, 0) > now
            if not c["running"] and c["state"] in ("exited", "dead") and (p is None or p["running"]) and p is not None:
                if planned:
                    self.mem.audit(who="monitor", op="note", target=name, text=f"{name} {state_text(c)} (planned)",
                                   level="info", ok=True)
                elif c["oom"]:
                    out.append({"kind": "oom", "sev": 1, "target": name, "conn": conn,
                                "title": f"{name} was killed: out of memory", "detail": state_text(c)})
                elif c.get("exit_code") not in (0, None):
                    out.append({"kind": "down", "sev": 1 if conn else 2, "target": name, "conn": conn,
                                "title": f"{name} exited with code {c['exit_code']}", "detail": state_text(c)})
            if c["state"] == "restarting" or (p and c["restarts"] > p["restarts"] and not planned):
                out.append({"kind": "restarting", "sev": 2, "target": name, "conn": conn,
                            "title": f"{name} is restarting ({c['restarts']} restarts)", "detail": state_text(c)})
            if c["running"] and c["health"] == "unhealthy" and (not p or p.get("health") != "unhealthy"):
                out.append({"kind": "unhealthy", "sev": 2, "target": name, "conn": conn,
                            "title": f"{name} is unhealthy", "detail": state_text(c)})
            s = (snap.get("stats") or {}).get(name) or {}
            if (s.get("mem_pct") or 0) >= float(getattr(self.args, "mem_alert", 90) or 90):
                out.append({"kind": "mem", "sev": 2, "target": name, "conn": conn,
                            "title": f"{name} uses {s['mem_pct']:.0f}% of its memory",
                            "detail": f"{rd.human_bytes(s.get('mem'))} of {rd.human_bytes(s.get('mem_limit'))}"})
            for key, x in ((snap.get("logs") or {}).get(name) or {}).get("hits", {}).items():
                rule = next(r for r in LOG_RULES if r[0] == key)
                if x["n"] >= rule[4]:
                    out.append({"kind": "oomlog" if key == "oom" else key, "sev": rule[2], "target": name,
                                "conn": conn, "title": f"{name}: {rule[3]} in its log ({x['n']} lines)",
                                "detail": "\n".join(x["lines"][-4:]), "lines": x["lines"]})
        for conn, pg in (snap.get("pings") or {}).items():
            if not pg.get("ok") and int(pg.get("fails") or 0) >= 2 and not pg.get("stopped"):
                ct = links.get(conn, "")
                if ct and self.expected.get(ct, 0) > now:
                    continue
                cc = (snap.get("containers") or {}).get(ct) or {}
                if cc.get("running") and now - iso_ts(cc.get("started")) < STARTUP_GRACE:
                    continue   # the server in it is still starting
                out.append({"kind": "conn", "sev": 1, "target": ct or f"conn:{conn}", "conn": conn,
                            "title": f"connection {conn} is down", "detail": pg.get("error") or ""})
        return out

    def raise_signal(self, sig: dict):
        """A signal becomes an incident (or a line in the open one of its target). Crash recovery in the log right
        after an outage of the same target is part of that outage: a line in its timeline."""
        if sig["kind"] == "recovery":
            for x in reversed(self.mem.incidents()):
                if x.get("target") != sig["target"] or not set(x.get("kinds") or [x.get("kind")]) & {"down", "oom",
                                                                                                       "crash", "conn"}:
                    continue
                last = max(iso_ts(x.get("last")), iso_ts(x.get("mitigated")), iso_ts(x.get("resolved")))
                if x.get("status") in ("open", "investigating") or time.time() - last < 900:
                    self.mem.incident_event(x["id"], f"after the restart: {sig['title']}", "signal", "monitor")
                    return
                break
        key = sig["target"] if sig["kind"] in OUTAGE else f"{sig['target']}:{sig['kind']}"
        inc, state = self.mem.open_incident(key, sig["title"], sig["sev"], sig["target"], sig["kind"], sig["conn"],
                                            sig.get("detail") or "")
        self.quiet.pop(inc["id"], None)
        if state == "same":
            return
        if state == "again":
            self.mem.audit(who="monitor", op="incident", target=sig["target"], text=f"i{inc['id']} reopened: "
                           f"{sig['title']}", level="info", ok=True)
            n = inc.get("context")
            self.say(f" ⚠ i{inc['id']} AGAIN · {sig['title']} · {when(utc_now())} ", "err", n)
            self.on_alert(f"⚠ i{inc['id']} again: {sig['title']}", n)
            return
        self.mem.audit(who="monitor", op="incident", target=sig["target"], text=f"i{inc['id']} sev{inc['sev']} "
                       f"opened: {sig['title']}", level="info", ok=True)
        threading.Thread(target=self.open_incident_context, args=(inc, sig), daemon=True,
                         name=f"xpfi-incident-{inc['id']}").start()

    def open_incident_context(self, inc: dict, sig: dict):
        """Its own context: the evidence as results in TAPE, what earlier incidents on the target taught."""
        mem, agent = self.mem, self.agent
        i = inc["id"]
        conn = sig.get("conn") or ""
        target = sig["target"]
        ct = target if not target.startswith("conn:") else ""
        tail = mem.last_context_on(conn, ct)
        goal = (f"INCIDENT i{i} (sev{inc['sev']}): {sig['title']}\n{sig.get('detail') or ''}\n"
                "Find the cause from the evidence, fix it (with approval), then resolve the incident with the cause, "
                "the fix and the lesson.")
        c = mem.new_context(goal, tail, conn, make_current=False)
        n = c["n"]
        mem.update(n, lambda cc: cc.update(title=clip(f"⚠ i{i} {sig['title']}", 80), incident=i, status="open"))
        mem.link_incident(i, n)
        if ct:
            mem.pin(n, obj_id(ct))
        self.say(f" ⚠ INCIDENT i{i} · sev{inc['sev']} · {sig['title']} · {when(utc_now())} ", "err", n)
        if sig.get("detail"):
            self.say(f"   {clip(sig['detail'], 600)}", "warn", n)
        # evidence
        if ct and self.cli.ok:
            cobj = self.container(ct)
            if cobj:
                rows = [[k, v] for k, v in (("state", state_text(cobj)), ("image", cobj["image"]),
                                            ("exit code", cobj.get("exit_code")), ("OOM killed", cobj.get("oom")),
                                            ("error", cobj.get("error") or "—"), ("restarts", cobj.get("restarts")),
                                            ("restart policy", cobj.get("restart_policy")),
                                            ("memory limit", rd.human_bytes(cobj.get("mem_limit")) if
                                             cobj.get("mem_limit") else "none"),
                                            ("started", cobj.get("started")), ("finished", cobj.get("finished")),
                                            ("ports", ports_text(cobj)),
                                            ("volumes", ", ".join(vol_name(m) for m in cobj["mounts"])))]
                agent.keep(n, db.rows_result(["item", "value"], ["text", "text"], rows, 100, 0.0), ACTION,
                           f"{self.cli.name} inspect {ct}", "evidence: state", "monitor")
            try:
                t0 = time.time()
                lines = self.cli.logs(ct, tail=150)
                agent.keep(n, {"kind": "logs", "lines": lines, "target": ct, "ms": round((time.time() - t0) * 1000, 1)},
                           ACTION, f"{self.cli.name} logs --tail 150 {ct}", "evidence: logs", "monitor")
            except ContainerError as e:
                self.say(f"   (logs: {e})", "dim", n)
        if sig.get("lines"):
            agent.keep(n, {"kind": "logs", "lines": sig["lines"], "target": ct or conn, "ms": 0},
                       ACTION, f"the log lines that matched ({sig['kind']})", "evidence: matches", "monitor")
        seen = mem.similar_incidents(i)
        if seen:
            self.say("   SEEN BEFORE:", "move", n)
            for s in seen[:4]:
                self.say(f"   ↺ i{s['id']} {when(s.get('opened'))[:10]} {clip(s.get('title'), 90)} → "
                         f"{clip(s.get('cause') or s.get('status'), 120)}"
                         + (f" · lesson: {clip(s.get('lesson'), 160)}" if s.get("lesson") else ""), "move", n)
        mem.incident_event(i, f"evidence gathered in c{n}", "evidence", "monitor")
        self.on_alert(f"⚠ INCIDENT i{i} sev{inc['sev']}: {sig['title']} — ===in {i} goes there", n)
        if getattr(self.args, "incident_auto", False):
            agent.ask(n, f"Investigate incident i{i}: {sig['title']}. Gather what you need, find the cause, propose "
                         "or apply the fix (writes ask the user), then resolve the incident.", "monitor")

    def clear(self):
        """Open incidents whose signal is gone for good: mitigated."""
        snap = self.snap
        for inc in self.mem.incidents(("open", "investigating")):
            t = inc.get("target") or ""
            kinds = set(inc.get("kinds") or [inc.get("kind")])
            ok = True
            if t.startswith("conn:"):
                pg = (snap.get("pings") or {}).get(t[5:]) or {}
                ok = bool(pg.get("ok"))
            else:
                c = (snap.get("containers") or {}).get(t)
                if c is None:
                    continue
                if kinds & set(OUTAGE):
                    ok = c["running"] and c["health"] != "unhealthy"
                    conn = inc.get("conn") or ""
                    if ok and conn:
                        ok = bool(((snap.get("pings") or {}).get(conn) or {}).get("ok"))
                hits = ((snap.get("logs") or {}).get(t) or {}).get("hits") or {}
                if any(k in hits for k in kinds):
                    ok = False
                if "mem" in kinds and ((snap.get("stats") or {}).get(t) or {}).get("mem_pct", 0) >= 90:
                    ok = False
            if not ok:
                self.quiet.pop(inc["id"], None)
                continue
            self.quiet[inc["id"]] += 1
            need = 1 if kinds & {"down", "oom", "conn", "restarting", "unhealthy"} else 3
            if self.quiet[inc["id"]] >= need:
                self.mem.set_incident(inc["id"], "mitigated", "the signal cleared (checked by the monitor)", "monitor")
                self.quiet.pop(inc["id"], None)
                n = inc.get("context")
                self.say(f"   ✔ i{inc['id']} mitigated: {t} is back · {when(utc_now())} — resolve it with the cause "
                         "and the lesson (===ir)", "ok", n)
                self.on_alert(f"✔ i{inc['id']} mitigated: {clip(inc.get('title'), 80)}", n)
                if getattr(self.args, "incident_auto", False) and n:
                    self.agent.ask(n, f"Incident i{inc['id']} is mitigated. Write the post-mortem: resolve it with "
                                      "the cause, the fix and the lesson.", "monitor")

    def suggest(self, cs: List[dict], links: Dict[str, str]):
        linked = set(links.values())
        for c in cs:
            if c["engine"] in QUERYABLE and c["running"] and c["name"] not in linked and c["name"] not in self.suggested:
                self.suggested.add(c["name"])
                if suggest_conn(c):
                    self.say(f"⛁ {c['name']} ({c['image']}) has no connection: ===a {c['name']} adds it", "dim", None)

    def auto_restart(self):
        now = time.time()
        for inc in self.mem.incidents(("open",)):
            ct = inc.get("target") or ""
            c = self.container(ct)
            if not c or c["running"] or inc.get("kind") not in ("down", "oom", "crash"):
                continue
            if now - self.restarted.get(ct, 0) < 600:
                continue
            self.restarted[ct] = now
            try:
                rc, out, err = self.cli._run(["start", ct], timeout=60)
                ok = rc == 0
            except ContainerError as e:
                ok, err = False, str(e)
            self.mem.audit(who="monitor", op=ACTION, target=ct, text=f"{self.cli.name} start {ct} (--auto-restart)",
                           level="write", approval="policy", ok=ok, error="" if ok else line1(err, 200))
            self.mem.incident_event(inc["id"], f"auto-restart: {self.cli.name} start {ct} → {'ok' if ok else err}",
                                    "action", "monitor")
            self.say(f"   ↻ i{inc['id']}: started {ct} again (--auto-restart): {'ok' if ok else line1(err, 120)}",
                     "warn" if ok else "err", inc.get("context"))

    # ----- the agent's actions
    def run_container(self, n: Optional[int], cmd, by: str, approve: bool = True, cancel: bool = True,
                   what: str = "", export: str = "", wait: bool = False) -> dict:
        """A container command; its result in TAPE. export "auto" / "raw" / "csv" / "jsonl": its whole output to a file
        too (run again, streamed); without it, an output bigger than the result keeps goes to a file by itself."""
        typed = cli_args(cmd)
        args = prepare(typed, podman=self.cli.name == "podman")
        level, why = classify(args)
        if export and level != "read":
            raise ContainerError(f"only a read command's output is exported ({why or level}): run it, then export")
        text = mask_cmd(f"{self.cli.name} " + shlex.join(args))
        if approve or level == "danger":
            if not self.agent.allowed(ACTION, level, why, text, n, what or ACTION, cancel, fp=fingerprint(args)):
                self.mem.audit(who=by, c=n, op=ACTION, target=self.target_in(args), text=text, level=level,
                               approval="denied", ok=False)
                raise PermissionError("denied")
        if args[0] in ("stop", "restart", "kill", "rm", "pause") or (args[0] == "container" and len(args) > 1 and
                                                                     args[1] in ("stop", "restart", "kill", "rm")):
            for x in args[1:]:
                if x in (self.snap.get("containers") or {}):
                    self.expected[x] = time.time() + 300
        t0 = time.time()
        is_logs = args[0] == "logs" or args[1:2] == ["logs"]
        try:   # logs: the container's stderr too (postgres, redis … log there)
            rc, out, err = self.cli._run(args, timeout=float(getattr(self.args, "container_timeout", 300) or 300),
                                            merge=is_logs)
        except ContainerError as e:
            rc, out, err = 1, "", str(e)
        ms = (time.time() - t0) * 1000
        if self.cli.name == "podman" and rc == 0 and is_logs:
            out = "\n".join(log_utc(ln) for ln in out.splitlines())   # podman's local times → UTC, as docker's
        res = shape(args, rc, out, err, ms)
        res["cmd"] = mask_cmd(shlex.join(typed))    # what X runs again for the whole output
        self.mem.audit(who=by, c=n, op=ACTION, target=self.target_in(args), text=text, level=level,
                       approval=self.agent.approval(), ok=rc == 0, ms=round(ms, 1),
                       error="" if rc == 0 else line1(err or out, 300))
        sub = args[1] if args[0] == "container" and len(args) > 1 else args[0]
        res = self.agent.keep(n, res, ACTION, text, what or f"{self.cli.name} {sub}", by)
        if level != "read":
            self.wake.set()
        elif rc == 0 and n and (export or (res.get("truncated") and not getattr(self.args, "no_export", False))):
            fmt = "" if export in ("", "auto") else export
            if export:
                src = self.export_src(typed, fmt=fmt)
            else:   # already printed whole: written from memory, not run again
                kind = out_kind(args)
                src = {"text": out, "kind": kind, "podman": self.cli.name == "podman", "slug": slug_of(typed),
                       "fp": fingerprint(args)}
            x = self.agent.start_export(n, res, ACTION, src.get("q") or text, fmt, wait=wait, src=src)
            if x:
                res = dict(res, export=x)
        return res

    def export_src(self, cmd, grep: str = "", fmt: str = "") -> dict:
        """What an export of a command runs: its args (the whole output), what they print, the file's name."""
        typed = cli_args(cmd)
        _, kind = export_args(self.cli, typed, "raw")
        args, kind = export_args(self.cli, typed, fmt or default_format(kind))
        return {"args": args, "kind": kind, "grep": grep, "slug": slug_of(typed), "fp": fingerprint(args),
                "cmd": mask_cmd(shlex.join(typed)), "q": mask_cmd(f"{self.cli.name} " + shlex.join(args))}

    def export_out(self, src: dict, path: str, fmt: str, max_rows: int = 0, max_bytes: int = 0,
                   timeout: float = 600, cancel=None) -> dict:
        """Run an export job of Agent.start_export: a command again (streamed), its output in memory, or a kept result."""
        if src.get("result") is not None:
            return export_kept(src["result"], path, fmt, max_rows, max_bytes, cancel)
        if src.get("text") is not None:
            return export_text(src["text"], src.get("kind") or "text", path, fmt, bool(src.get("podman")), max_rows,
                               max_bytes, cancel)
        info = export_cmd(self.cli, src["args"], src.get("kind") or "text", path, fmt, max_rows, max_bytes, timeout,
                          cancel, src.get("grep") or "")
        self.mem.audit(who="export", op=ACTION, text=f"{self.cli.name} {mask_cmd(shlex.join(src['args']))} → "
                       f"{rd.home_path(path)}", level="read", ok=True, rows=info.get("rows"), ms=info.get("ms"),
                       error="" if info.get("complete", True) else f"partial: {info.get('note') or ''}")
        return info

    def target_in(self, args: List[str]) -> str:
        names = self.snap.get("containers") or {}
        for x in args[1:]:
            if x in names:
                return x
        return ""

    def logs(self, n: Optional[int], ref: str, tail: int = 200, since: str = "", grep: str = "", by: str = "xpfi") -> dict:
        ct, conn = self.target_of(ref)
        if not ct:
            self.refresh()
            ct, conn = self.target_of(ref)
        if not ct:
            raise ContainerError(f"no container for {ref!r} (containers: {', '.join(self.snap.get('containers') or {})})")
        t0 = time.time()
        lines = self.cli.logs(ct, tail=max(10, min(int(tail or 200), 5000)), since=since)
        if grep:
            try:
                rx = re.compile(grep, re.I)
            except re.error:
                rx = re.compile(re.escape(grep), re.I)
            lines = [ln for ln in lines if rx.search(ln)]
        res = {"kind": "logs", "lines": lines, "target": ct, "grep": grep, "ms": round((time.time() - t0) * 1000, 1)}
        self.mem.audit(who=by, c=n, op="logs", target=ct, text=f"{self.cli.name} logs {ct} --tail {tail}" +
                       (f" --since {since}" if since else "") + (f" | grep {grep}" if grep else ""), level="read",
                       ok=True, rows=len(lines))
        res.update(cmd=f"logs -t {ct}", grep=grep)     # X: the whole log (grep kept)
        return self.agent.keep(n, res, ACTION, f"{self.cli.name} logs --tail {tail} {ct}" +
                               (f" | grep {grep}" if grep else ""),
                               f"logs {ct}", by)

    def status_rows(self) -> dict:
        snap = self.snap
        rows = []
        links = snap.get("links") or {}
        by_ct = {v: k for k, v in links.items()}
        for name in snap.get("watched") or []:
            c = (snap.get("containers") or {}).get(name)
            if not c:
                continue
            s = (snap.get("stats") or {}).get(name) or {}
            conn = by_ct.get(name, "")
            pg = (snap.get("pings") or {}).get(conn) or {}
            rows.append([name, c["engine"] or "?", c["state"], c["health"] or "—", s.get("cpu"), s.get("mem"),
                         c["restarts"], ports_text(c), conn or "—",
                         (pg.get("ms") if pg.get("ok") else ("down" if conn else None))])
        for conn, pg in (snap.get("pings") or {}).items():
            if conn not in links:
                rows.append([f"({conn})", (self.agent.cstate.get(conn) or {}).get("engine") or "?", "—", "—", None,
                             None, None, "", conn, pg.get("ms") if pg.get("ok") else "down"])
        res = db.rows_result(["container", "engine", "state", "health", "cpu %", "mem bytes", "restarts", "ports",
                              "connection", "ping ms"], ["text", "text", "text", "text", "num", "int", "int", "text",
                                                         "text", "num"], rows, 1000, 0.0)
        incs = self.mem.incidents(("open", "investigating", "mitigated"))
        note = f"monitor {when(snap.get('ts'))}" if snap.get("ts") else "the monitor has not run yet"
        if not (snap.get("cli") or {}).get("ok", self.cli.ok):
            note += f" · {self.cli.name}: {self.cli.error or 'not available'}"
        if incs:
            note += " · incidents: " + "; ".join(f"i{x['id']} sev{x['sev']} {x['status']} {clip(x['title'], 60)}"
                                                for x in incs[:5])
        res["note"] = note
        return res

    def status(self, n: Optional[int], by: str = "xpfi") -> dict:
        if not self.snap.get("ts"):
            self.tick()
        return self.agent.keep(n, self.status_rows(), ACTION, "status", "status", by)

    def backup(self, n: Optional[int], conn: str, by: str = "xpfi", verify_it: bool = True, cancel=None) -> dict:
        agent, mem = self.agent, self.mem
        if conn not in agent.conns:
            ct, cn = self.target_of(conn)
            conn = cn or conn
        if conn not in agent.conns:
            raise ContainerError(f"no connection {conn!r} (connections: {', '.join(agent.conns)})")
        if conn in self.busy_backup:
            raise ContainerError(f"a backup of {conn} is running")
        self.busy_backup.add(conn)
        try:
            cfg = agent.conns[conn]
            engine = db.engine_of(cfg)
            if not self.snap.get("links"):
                self.refresh()
            ct = self.container_of_conn(conn)
            adp = agent.adapter(conn)
            if engine in ("memgraph", "clickhouse", "sqlite", "duckdb"):
                agent.connect(conn)
            dest = mem.backup_dir(conn)
            t0 = time.time()
            self.say(f"   ⛃ backing up {conn} ({engine}{' in ' + ct if ct else ''}) …", "dim", n)
            try:
                out = backup(self.cli, conn, cfg, engine, ct, adp, dest,
                             timeout=float(getattr(self.args, "backup_timeout", 3600) or 3600), cancel=cancel)
            except Exception as e:  # noqa: BLE001
                rec = mem.add_backup({"conn": conn, "engine": engine, "container": ct, "ok": False,
                                      "error": line1(e, 400), "ms": round((time.time() - t0) * 1000, 1), "by": by,
                                      "c": n})
                mem.audit(who=by, c=n, op="backup", target=conn, text=f"backup {conn}", level="read", ok=False,
                          error=line1(e, 300))
                raise ContainerError(f"backup b{rec['id']} of {conn} failed: {line1(e, 300)}")
            out.update(conn=conn, engine=engine, container=ct, ok=True, bytes=size_of(out["path"]),
                       sha256=sha256(out["path"]), ms=round((time.time() - t0) * 1000, 1), by=by, c=n)
            if verify_it:
                out["verify"] = verify(self.cli, out, cfg, engine, ct)
            rec = mem.add_backup(out)
            mem.audit(who=by, c=n, op="backup", target=conn, text=f"backup {conn}: {out['method']} → "
                      f"{rd.home_path(out['path'])}", level="read", ok=True, ms=out["ms"])
            self.retention(conn)
            v = out.get("verify") or {}
            self.say(f"   ⛃ b{rec['id']} · {conn} · {rd.human_bytes(out['bytes'])} · {rd.fmt_ms(out['ms'])} · "
                     f"{'✔ ' + v.get('detail', '') if v.get('ok') else '✘ ' + str(v.get('detail')) if v else 'not verified'}"
                     f" → {rd.home_path(out['path'])}", "ok" if v.get("ok") is not False else "warn", n)
            return rec
        finally:
            self.busy_backup.discard(conn)

    def retention(self, conn: str):
        keep = int(((self.agent.conns.get(conn) or {}).get("backup") or {}).get("keep") or 0)
        if keep <= 0:
            return
        mine = [b for b in self.mem.backups(conn) if b.get("ok") and not b.get("removed")]
        for b in mine[:-keep]:
            p = str(b.get("path") or "")
            if p.startswith(self.mem.backup_dir(conn)):
                try:
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
                except OSError:
                    pass
                self.mem.update_backup(b["id"], removed=utc_now())
                self.mem.audit(who="monitor", op="backup", target=conn, text=f"retention: removed b{b['id']} "
                               f"({rd.home_path(p)}), keep {keep}", level="write", approval="policy", ok=True)

    def due_backups(self):
        for conn, cfg in list(self.agent.conns.items()):
            pol = cfg.get("backup") or {}
            every = parse_every(pol.get("every"))
            if not every or conn in self.busy_backup:
                continue
            if not ((self.snap.get("pings") or {}).get(conn) or {}).get("ok", True):
                continue  # down: the incident comes first, the backup when it answers again
            mine = self.mem.backups(conn)
            last = [b for b in mine if b.get("ok")]
            if last and time.time() - iso_ts(last[-1].get("ts")) < every:
                continue
            if mine and not mine[-1].get("ok") and time.time() - iso_ts(mine[-1].get("ts")) < min(every, 900.0):
                continue  # the last try failed: try again after a while, not at every tick
            threading.Thread(target=self._scheduled, args=(conn,), daemon=True).start()

    def _scheduled(self, conn: str):
        try:
            self.backup(None, conn, by="schedule")
        except Exception as e:  # noqa: BLE001
            self.say(f"⚠ scheduled backup of {conn}: {line1(e, 200)}", "warn", None)

    def restore(self, n: Optional[int], ref: str, target: str = "new", by: str = "xpfi", cancel: bool = True) -> str:
        agent, mem = self.agent, self.mem
        b = mem.backup(ref)
        if not b or not b.get("ok"):
            raise ContainerError(f"no usable backup {ref!r} (===bk lists them)")
        if b.get("removed") or not os.path.exists(b["path"]):
            raise ContainerError(f"b{b['id']}: the file is gone ({rd.home_path(b['path'])})")
        conn = b["conn"]
        cfg = agent.conns.get(conn) or {}
        engine = b.get("engine") or db.engine_of(cfg)
        self.refresh()
        ct = self.container_of_conn(conn) or b.get("container") or ""
        plan = restore_plan(b, cfg, engine, ct, "same" if target == "same" else "new")
        text = f"restore b{b['id']} ({rd.home_path(b['path'])}): {plan['text']}"
        if not agent.allowed(ACTION, plan["level"], "restore", text, n, "restore", cancel,
                             fp=f"restore {conn} {target}"):
            mem.audit(who=by, c=n, op="restore", target=conn, text=text, level=plan["level"], approval="denied",
                      ok=False)
            raise PermissionError("denied")
        t0 = time.time()
        detail = ""
        try:
            if plan.get("sqlite"):
                src = agent.adapter(conn).path
                if target == "same":
                    shutil.copy2(src, src + f".before-restore-{stamp()}")
                    shutil.copy2(b["path"], src)
                    detail = f"{rd.home_path(src)} replaced (the old file kept beside it)"
                else:
                    dst = os.path.splitext(src)[0] + f".restore-{stamp()}.db"
                    shutil.copy2(b["path"], dst)
                    detail = f"copied to {rd.home_path(dst)}"
            else:
                if ct:
                    self.expected[ct] = time.time() + 300
                for k, step in enumerate(plan["steps"]):
                    if k == plan["feed"]:
                        rc, out = self.cli.feed(step, b["path"], 3600)
                    else:
                        rc, o1, e1 = self.cli._run(step, timeout=600)
                        out = o1 + e1
                    errs = [ln for ln in out.splitlines() if re.search(r"error|fatal", ln, re.I)]
                    if rc not in (0,) and not (engine == "postgres" and k == plan["feed"] and rc == 1 and
                                               len(errs) <= 3):
                        raise ContainerError(f"step {k + 1} ({step[0]} {step[-1] if len(step) > 1 else ''}): "
                                          f"{line1(out, 300) or 'exit ' + str(rc)}")
                    if errs:
                        detail += f" ({len(errs)} warnings: {clip(errs[0], 160)})"
                detail = plan["text"] + detail
        except Exception as e:  # noqa: BLE001
            mem.audit(who=by, c=n, op="restore", target=conn, text=text, level=plan["level"],
                      approval=agent.approval(), ok=False, error=line1(e, 300), ms=round((time.time() - t0) * 1000, 1))
            raise
        mem.audit(who=by, c=n, op="restore", target=conn, text=text, level=plan["level"], approval=agent.approval(),
                  ok=True, ms=round((time.time() - t0) * 1000, 1))
        if n:
            mem.fact(f"restored b{b['id']} of {conn} ({when(b.get('ts'))[:16]}): {detail}", "change", n=n, conn=conn)
        self.wake.set()
        return f"restored b{b['id']} in {rd.fmt_ms((time.time() - t0) * 1000)}: {detail}"

    def provision(self, n: Optional[int], spec: dict, by: str = "xpfi", cancel: bool = True) -> str:
        agent = self.agent
        engine = str(spec.get("engine") or "").lower()
        name = str(spec.get("name") or "").strip()
        port = int(spec.get("port") or 0)
        if not port:
            raise ContainerError("provision needs a host port (\"port\")")
        if name in agent.conns:
            raise ContainerError(f"there is a connection {name} already")
        plan = provision_plan(engine, name, port, str(spec.get("version") or ""), str(spec.get("memory") or ""))
        res = self.run_container(n, plan["args"], by, approve=True, cancel=cancel, what=f"provision {engine}")
        if res.get("kind") == "error":
            raise ContainerError(res.get("error"))
        self.say(f"   ⛁ {name}: waiting for {plan['engine']} to answer …", "dim", n)
        t0 = time.time()
        ok, err = False, ""
        while time.time() - t0 < float(spec.get("wait") or 90):
            try:
                a = db.open_adapter(name, plan["cfg"], timeout=5, fetch=5)
                a.ping()
                a.close()
                ok = True
                break
            except Exception as e:  # noqa: BLE001
                err = line1(e, 160)
                time.sleep(2)
        agent.add_conn(name, plan["cfg"])
        self.wake.set()
        if n:
            self.mem.fact(f"provisioned {plan['image']} as container {name} on 127.0.0.1:{port} (connection {name}, "
                          f"volume xpfi-{name}-data)", "change", n=n, conn=name)
        after = ""
        rs = self.cli.facts.get("restart_service")
        if self.cli.name == "podman" and rs and rs != "enabled":
            after = (f" · podman: --restart covers its exits; after a reboot it comes back only with systemctl "
                     f"{'--user ' if self.cli.facts.get('rootless') else ''}enable podman-restart.service")
            if self.cli.facts.get("linger") == "no":
                after += " and loginctl enable-linger (rootless, linger off: it stops at logout)"
        return (f"container {name} ({plan['image']}) on 127.0.0.1:{port}, connection {name} added"
                + ("" if ok else f" — not answering yet: {err}") + after)

    def incident_act(self, n: int, a: dict) -> str:
        mem = self.mem
        op = str(a.get("op") or ("resolve" if a.get("cause") or a.get("lesson") else "note")).lower()
        i = mem.incident_id(a.get("id") or a.get("incident")) or mem.card(n).get("incident")
        if op == "list":
            incs = mem.incidents()
            return "\n".join(f"i{x['id']} sev{x['sev']} {x['status']} {when(x.get('opened'))[:16]} "
                             f"{clip(x.get('title'), 100)}" for x in incs[-15:]) or "no incidents"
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
            mem.incident_event(inc["id"], str(a.get("text") or "").strip() or "(empty)", "note", "xpfi")
            if inc["status"] == "open":
                mem.set_incident(inc["id"], "investigating", "xpfi is on it", "xpfi")
            return f"noted on i{inc['id']}"
        if op == "status":
            st = str(a.get("status") or a.get("text") or "").lower()
            if st not in ("open", "investigating", "mitigated"):
                return "Error: status: open | investigating | mitigated (resolve with op resolve)"
            mem.set_incident(inc["id"], st, str(a.get("why") or ""), "xpfi")
            return f"i{inc['id']} {st}"
        if op in ("resolve", "close", "postmortem"):
            cause = str(a.get("cause") or "").strip()
            lesson = str(a.get("lesson") or "").strip()
            if not cause or not lesson:
                return "Error: resolve needs \"cause\" and \"lesson\" (and \"fix\")"
            mem.resolve_incident(inc["id"], cause, str(a.get("fix") or "").strip(), lesson, "xpfi", n)
            return f"i{inc['id']} resolved; the lesson is kept for the next time ({inc.get('target')})"
        return "Error: incident op: note | status | resolve | open | list"


def sha(s: str) -> str:
    return hashlib.sha1(str(s).encode()).hexdigest()[:8]


def parse_every(v) -> float:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", str(v or ""))
    if not m:
        return 0.0
    return float(m.group(1)) * {"": 3600, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def iso_ts(s) -> float:
    return iso_epoch(s)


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


_ = math  # noqa: F841 (kept for callers doing arithmetic on series)
