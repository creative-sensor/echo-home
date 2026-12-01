#!/usr/bin/env python
"""
pedr_core: the engine of pedr (vimpage_pedr), the redundancy manager of pedrive, and its shell CLI.

pedrive (~/echo-home/agilite/pedrive) keeps data on EXTENTS: labelled file systems (DATUM_XXXX) on physical drives that
are plugged in now and then, never all at once. pedr knows every piece of content by its sha256 (an ENTRY) and every
place that holds it (a REPLICA, <EXTENT>/<path>), and keeps the copies honest:

  * a replica counts as verified only when pedr itself read it from the medium and hashed it. A copy pedr writes goes
    to <name>.pedr-part, is fsynced, read back past the page cache and hashed before it gets its real name;
  * a path holds ONE content at a time: when a path is rewritten the old content's replica there is gone (the legacy
    pfi.yson.yaml went on claiming it, and legacy writes overwrote the older version in place);
  * redundancy is counted per failure domain, the physical device (the partitions of one disk are one domain), against
    the copies wanted (2 by default; per entry, or a new default, with `want`);
  * corruption = a replica whose hash changed while its size and mtime did not. repair rewrites it from a good copy and
    keeps the bad file in the extent's attic; a different version found where a copy goes moves to the attic too;
  * the catalog is one append-only journal per host (a single writer each), gossiped onto every extent pedr touches
    (.pedrive.idx/), so any surviving drive knows where every other copy is;
  * an extent's identity is the id in its .pedrive marker (adopt writes it), so a reformatted or cloned drive with the
    same label is caught instead of being believed.

Memory: ~/echo-home/memory/pedr/<wid>/ (wid: .properd/meta.yaml of the pedrive home)
  journal.<host>.jsonl   this host's observations; the other hosts' journals, gathered from the extents
  events.jsonl           what the agent did (UI history) · imports.json · bak/ (extents.yaml, pfi.yson.yaml before writes)
On an extent:
  .pedrive               id, label, born, wid (the legacy empty marker still counts: adopt gives it an id)
  .pedrive.idx/          journal.<host>.jsonl copies · pfi.yson.yaml (a snapshot of the whole catalog in the legacy
                         format) · attic/<sha256> (older versions, quarantined bad copies) · README

Extents are probed as mkfs.pedrive does: <base>/DATUM_XXXX with base = $PEDRIVE_BASEDIR, else /run/media/$USER, else
/mnt/chromeos/removable (macOS: /Volumes), each label of extents.yaml at <base>/<label>/.pedrive, and on Windows the
drives by volume label; $PEDR_XBASE/DATUM_XXXX as well (a second place: a test bed); LABEL=PATH given with --mount /
PEDRIVE_MOUNTS and the legacy .properd/ntfs. The label is the mount's name; a DATUM folder without .pedrive is shown,
never written. The volume cache
put/sync copies from is $PEDRIVE_VOLUME (as for the legacy scripts; default <home>/.cache/volume).

Shell: python pedr_core.py status | extents | entries [query] [--status S] [--ext E] | entry <ref> | plan | scan [E] |
       verify <ref|E|pending> | scrub [--gb N] [--minutes M] | replicate <ref> [--to E] | repair <ref> |
       put <subpath> [--copies N] [--to E,..] [--force] | sync | volume | pfi | fetch <ref> [--unpack] |
       adopt <E> [--force] | enroll <E> | device <E> <name> | location <E> <name> | note <ref> <text> |
       want <ref|*> <n> | forget <loc> | import [file] | export [file] | history [ref] | mounts
  <ref>: a sha256 prefix (4+ hex) or part of a path. Options: --home, --memory, --mount L=PATH, --pfi, --copies.
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Callable, Dict, Iterable, List, Optional, Tuple

LABEL_RE = re.compile(r"^DATUM_[A-Z0-9]{4}$")
LOC_RE = re.compile(r"^([A-Za-z0-9_\-]+)/(.+)$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_HOME = "~/echo-home/agilite/pedrive"
DEFAULT_MEMORY = "~/echo-home/memory/pedr"
IDX = ".pedrive.idx"
ATTIC = IDX + "/attic"
PART = ".pedr-part"
MARKER = ".pedrive"
SKIP_DIRS = {IDX, "$RECYCLE.BIN", "System Volume Information", ".Trashes", ".Spotlight-V100", ".fseventsd",
             "lost+found", ".TemporaryItems", ".DocumentRevisions-V100"}
STATUS_ORDER = ["BAD", "LOST", "UNDER", "1LOC", "MVER", "OK", "OLD"]
# BAD a replica is corrupt · LOST no copy left (deleted, gone) · UNDER fewer devices than wanted (flag 1disk: enough
# copies, but on one disk) · 1LOC enough devices, but all of them at one location (extents.yaml "location") · MVER the
# latest of several versions found at one path (only then) · OK · OLD an older version: every path it is at (or was
# at) holds a newer one, or it is kept in an attic. Whether a copy was verified shows per replica, not as a status.
CHUNK = 4 << 20
RESERVE = 1 << 30  # bytes left free on an extent after a copy


class Cancelled(Exception):
    pass


class PedrError(Exception):
    pass


# ---------------------------------------------------------------- small helpers
def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(epoch) -> str:
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_of(stamp) -> float:
    if stamp is None or stamp == "":
        return 0.0
    if isinstance(stamp, (int, float)) or re.match(r"^\d+(\.\d+)?$", str(stamp)):
        return float(stamp)
    try:
        return datetime.datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def when(stamp) -> str:
    """UTC with the year, as every time pedr shows: 2026-11-30 10:12Z."""
    e = epoch_of(stamp)
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(e)) if e else "never"


def day(stamp) -> str:
    e = epoch_of(stamp)
    return time.strftime("%Y-%m-%d", time.gmtime(e)) if e else "never"


def ago(stamp) -> str:
    e = epoch_of(stamp)
    if not e:
        return "never"
    s = max(0, time.time() - e)
    for unit, n in (("y", 31536000), ("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def size_h(n) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return (f"{n:.0f}{unit}" if unit == "B" or n >= 100 else f"{n:.1f}{unit}")
        n /= 1024
    return "?"


def gib_ceil(n: int) -> str:
    return str(int(-(-int(n) // (1 << 30))))


def hostname() -> str:
    return socket.gethostname().split(".")[0] or "host"


def tilde(path: str) -> str:
    home = os.path.expanduser("~")
    p = str(path or "")
    return "~" + p[len(home):] if p.startswith(home) else p


def clip(s, n: int = 300) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def expand(p: str) -> str:
    return os.path.abspath(os.path.expanduser(os.path.expandvars(p)))


def same_mtime(a, b) -> bool:
    """The same moment, allowing FAT's 2 s steps and a whole time-zone shift (FAT/exFAT keep local time)."""
    if a is None or b is None:
        return False
    d = abs(int(a) - int(b))
    return d <= 2 or (d % 900 == 0 and d <= 14 * 3600)


def atomic_write(path: str, text: str, backup_dir: Optional[str] = None):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    if backup_dir and os.path.exists(path):
        os.makedirs(backup_dir, exist_ok=True)
        stamp = utc_now().replace(":", "")
        base = os.path.basename(path)
        shutil.copy2(path, os.path.join(backup_dir, f"{base}.{stamp}"))
        old = sorted(n for n in os.listdir(backup_dir) if n.startswith(base + "."))
        for n in old[:-30]:  # the last 30 copies of each file
            try:
                os.remove(os.path.join(backup_dir, n))
            except OSError:
                pass
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def fsync_dir(d: str):
    if os.name != "posix":
        return
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _nocache(fd: int):
    """Reads from now on come from the medium, not from the page cache (verification must touch the disk)."""
    try:
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
        elif sys.platform == "darwin":
            import fcntl
            fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
    except (OSError, ValueError, ImportError):
        pass


def hash_file(path: str, cancel: Optional[threading.Event] = None, progress: Optional[Callable[[int], None]] = None,
              nocache: bool = True) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        if nocache:
            _nocache(f.fileno())
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            if progress:
                progress(len(b))
    return h.hexdigest()


def parse_flow(s: str) -> dict:
    """One flow mapping of the pedrive files: {"touched": "1", free_GB: "872"} (keys quoted or bare)."""
    try:
        v = json.loads(re.sub(r'([{,]\s*)([A-Za-z_][\w\-]*)\s*:', r'\1"\2":', s))
        return v if isinstance(v, dict) else {}
    except ValueError:
        try:
            import yaml
            v = yaml.safe_load(s)
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}


def parse_kv(text: str) -> dict:
    """key: value lines (.pedrive, pedrive.yaml); true/false/numbers as such."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z_][\w\-]*)\s*:\s*(.*?)\s*$", line)
        if not m or line.lstrip().startswith("#"):
            continue
        v = m.group(2).strip().strip('"').strip("'")
        out[m.group(1)] = {"true": True, "yes": True, "false": False, "no": False}.get(v.lower(), v)
    return out


def run(cmd: List[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


class FileLock:
    """An exclusive lock on <path> between processes (the agent and a shell CLI appending to one journal)."""

    def __init__(self, path: str):
        self.path, self.fd = path, None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        msvcrt.locking(self.fd, msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        return self

    def __exit__(self, *a):
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, 0)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        except (ImportError, OSError):
            pass
        os.close(self.fd)


# ---------------------------------------------------------------- extents.yaml (the user's inventory of extents)
class ExtentsConf:
    """.properd/extents.yaml, one line per extent: DATUM_GRXX: {"touched": "1760242939", free_GB: "872", used_GB: "1"}.
    pedr adds "id" and "device" when it learns them ("location" is yours: where the drive is kept) and keeps every line's style (update-pfisys and gauge go on
    reading it); lines it does not change stay byte-identical. A drive that is NOT in extents.yaml (a new one, a test
    one) never gets a line by itself: what pedr learns about it lives in the memory (extents.local.json) until you
    enroll it (+ in EXTENTS)."""

    def __init__(self, path: str, backup_dir: Optional[str] = None, local_path: Optional[str] = None):
        self.path, self.backup_dir, self.local_path = path, backup_dir, local_path
        self.lines: List[str] = []
        self.yaml: Dict[str, dict] = {}
        self.local: Dict[str, dict] = {}
        self.data: Dict[str, dict] = {}
        self.order: List[str] = []
        self.mtime = self.lmtime = None
        self.load()

    @staticmethod
    def _mtime(p):
        try:
            return os.stat(p).st_mtime if p else None
        except OSError:
            return None

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.lines = f.read().splitlines()
        except OSError:
            self.lines = []
        self.mtime = self._mtime(self.path)
        self.yaml, self.order = {}, []
        for line in self.lines:
            m = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:\s*(\{.*\})\s*$", line)
            if m:
                self.yaml[m.group(1)] = parse_flow(m.group(2))
                self.order.append(m.group(1))
        self.local = {}
        if self.local_path:
            try:
                with open(self.local_path, encoding="utf-8") as f:
                    self.local = json.load(f) or {}
            except (OSError, ValueError):
                self.local = {}
        self.lmtime = self._mtime(self.local_path)
        self.data = dict(self.yaml)
        for label, d in self.local.items():
            if label not in self.yaml:
                self.data[label] = d
                self.order.append(label)

    def known(self, label: str) -> bool:
        return label in self.yaml

    def reload_if_changed(self) -> bool:
        if self._mtime(self.path) != self.mtime or self._mtime(self.local_path) != self.lmtime:
            self.load()
            return True
        return False

    def get(self, label: str) -> dict:
        return self.data.get(label) or {}

    @staticmethod
    def format_line(label: str, d: dict) -> str:
        parts = []
        for k, v in d.items():
            key = k if k in ("free_GB", "used_GB") else json.dumps(k)
            parts.append(f"{key}: {json.dumps(str(v), ensure_ascii=False)}")
        return f"{label}: {{{', '.join(parts)}}}"

    def update(self, label: str, **fields) -> bool:
        self.reload_if_changed()
        if label not in self.yaml:  # not in your inventory: pedr's memory keeps it
            d = dict(self.local.get(label) or {})
            before = dict(d)
            for k, v in fields.items():
                if v is None:
                    d.pop(k, None)
                else:
                    d[k] = str(v)
            if d == before or not self.local_path:
                return False
            self.local[label] = d
            atomic_write(self.local_path, json.dumps(self.local, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
            self.load()
            return True
        d = dict(self.yaml.get(label) or {"touched": "", "free_GB": "", "used_GB": ""})
        changed = False
        for k, v in fields.items():
            if v is None:
                if k in d:
                    d.pop(k)
                    changed = True
            elif str(d.get(k, "")) != str(v):
                d[k] = str(v)
                changed = True
        if not changed:
            return False
        line = self.format_line(label, d)
        for i, l in enumerate(self.lines):
            m = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:", l)
            if m and m.group(1) == label:
                self.lines[i] = line
                break
        else:
            self.lines.append(line)
        atomic_write(self.path, "\n".join(self.lines) + "\n", self.backup_dir)
        self.load()
        return True

    def enroll(self, label: str) -> bool:
        """Give a drive pedr learnt about its line in extents.yaml (from the memory overlay)."""
        self.reload_if_changed()
        if label in self.yaml:
            return False
        d = {"touched": "", "free_GB": "", "used_GB": ""}
        d.update(self.local.pop(label, {}))
        self.lines.append(self.format_line(label, d))
        atomic_write(self.path, "\n".join(self.lines) + "\n", self.backup_dir)
        if self.local_path:
            atomic_write(self.local_path, json.dumps(self.local, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        self.load()
        return True


# ---------------------------------------------------------------- where the extents are mounted
_WINVOL = {"at": 0.0, "val": {}}


def windows_volumes() -> Dict[str, str]:
    """{volume label: mount} of the drive letters, as mkfs.pedrive's Windows branch (Get-Volume): native Python asks
    the kernel (instant); an MSYS/Cygwin Python asks PowerShell (cached 30 s) and gets /e/-style paths."""
    out: Dict[str, str] = {}
    if os.name == "nt":
        try:
            import ctypes
            import string
            k32 = ctypes.windll.kernel32
            k32.SetErrorMode(1)  # no "insert a disk" dialog for empty card readers
            mask = k32.GetLogicalDrives()
            for i, letter in enumerate(string.ascii_uppercase):
                if mask & (1 << i):
                    name, fs = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
                    if k32.GetVolumeInformationW(ctypes.c_wchar_p(f"{letter}:\\"), name, 261, None, None, None, fs, 261):
                        if name.value:
                            out[name.value] = f"{letter}:/"
        except Exception:
            pass
    elif os.environ.get("OS") == "Windows_NT" or sys.platform.startswith(("msys", "cygwin")):
        if time.time() - _WINVOL["at"] < 30:
            return dict(_WINVOL["val"])
        ps = ("Get-Volume | Where-Object FileSystemLabel -like 'DATUM_*' | "
              "ForEach-Object { $_.FileSystemLabel + '=' + $_.DriveLetter }")
        for line in run(["powershell", "-NoProfile", "-Command", ps], 20).splitlines():
            label, _, letter = line.strip().partition("=")
            if label and letter:
                out[label] = f"/{letter.lower()}/"
        _WINVOL.update(at=time.time(), val=dict(out))
    return out


def read_marker(mount: str) -> Optional[dict]:
    p = os.path.join(mount, MARKER)
    if os.path.isdir(p):
        return {}
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return parse_kv(f.read())
    except OSError:
        return {}


def device_info(mount: str) -> dict:
    """The physical device under a mount, as far as this OS tells: {"disk": session id, "serial", "model"}."""
    info = {"disk": None, "serial": None, "model": None}
    try:
        info["fsdev"] = os.stat(mount).st_dev
    except OSError:
        info["fsdev"] = None
    if sys.platform.startswith("linux"):
        src = run(["findmnt", "-n", "-o", "SOURCE", "--target", mount]).strip()
        if src.startswith("/dev/"):
            parent = run(["lsblk", "-n", "-d", "-o", "PKNAME", src]).strip() or os.path.basename(src)
            info["disk"] = parent
            try:
                j = json.loads(run(["lsblk", "-J", "-d", "-o", "NAME,SERIAL,WWN,MODEL", "/dev/" + parent]) or "{}")
                d = (j.get("blockdevices") or [{}])[0]
                info["serial"] = (d.get("serial") or d.get("wwn") or "").strip() or None
                info["model"] = (d.get("model") or "").strip() or None
            except ValueError:
                pass
    elif sys.platform == "darwin":
        import plistlib

        def dinfo(target):
            out = subprocess.run(["diskutil", "info", "-plist", target], capture_output=True, timeout=10).stdout
            try:
                return plistlib.loads(out) if out else {}
            except Exception:
                return {}
        try:
            v = dinfo(mount)
            stores = v.get("APFSPhysicalStores") or []
            if stores:
                v = dinfo(stores[0].get("APFSPhysicalStore", "")) or v
            whole = v.get("ParentWholeDisk")
            if whole:
                info["disk"] = whole
                w = dinfo(whole)
                info["model"] = (w.get("MediaName") or w.get("IORegistryEntryName") or "").strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
    elif os.name == "nt" and re.match(r"^[A-Za-z]:", mount):
        ps = (f"Get-Partition -DriveLetter {mount[0]} | Get-Disk | Select-Object Number,SerialNumber,FriendlyName "
              "| ConvertTo-Json")
        try:
            j = json.loads(run(["powershell", "-NoProfile", "-Command", ps], 20) or "{}")
            info["disk"] = str(j.get("Number")) if j.get("Number") is not None else None
            info["serial"] = (j.get("SerialNumber") or "").strip() or None
            info["model"] = (j.get("FriendlyName") or "").strip() or None
        except ValueError:
            pass
    return info


# ---------------------------------------------------------------- the catalog: journals of observations
def loc_split(loc: str) -> Tuple[str, str]:
    m = LOC_RE.match(loc)
    return (m.group(1), m.group(2)) if m else ("", loc)


class Catalog:
    """The fold of every journal.*.jsonl of a pedrive world. An event:
      {"at": UTC, "by": host, "ev": kind, "loc": "DATUM_X/path", "sha", "size", "mtime", ...}
    kinds: seen (listed: size+mtime) · hash (pedr hashed it now) · copy (pedr wrote it, read back, verified) ·
           claim (an index says so: legacy pfi.yson.yaml, a manifest.yaml; "undated" when it had no date) ·
           gone (missing at a scan) · move (to: new loc) · forget · note (sha, text) · want (sha|"*", n) ·
           extent (label, id, …) · import (src, n)
    State per loc: the content it holds now (sha or None), how that is known, when it was last verified."""

    MAX_HIST = 40

    def __init__(self, root: str, host: str):
        self.dir, self.host = root, host
        os.makedirs(root, exist_ok=True)
        self.own = os.path.join(root, f"journal.{host}.jsonl")
        self.lockfile = os.path.join(root, f".journal.{host}.lock")
        self.sizes: Dict[str, int] = {}
        self.reset()

    def reset(self):
        self.locs: Dict[str, dict] = {}
        self.by_sha: Dict[str, set] = {}
        self.lost: Dict[str, dict] = {}       # sha -> {loc: {"at", "why", "now"}}
        self.disputed: Dict[str, set] = {}    # sha -> locs claimed by two indexes, never hashed
        self.notes: Dict[str, list] = {}
        self.wants: Dict[str, int] = {}
        self.wants_you: set = set()  # wants you set for one entry (not put's copies: N of a folder)
        self.first: Dict[str, str] = {}
        self.size: Dict[str, int] = {}
        self.hist: Dict[str, list] = {}
        self.claimed: set = set()
        self.extents: Dict[str, dict] = {}
        self.n_events = 0
        self.last_at = ""

    def journals(self) -> List[str]:
        try:
            names = sorted(n for n in os.listdir(self.dir) if re.match(r"^journal\..+\.jsonl$", n))
        except OSError:
            names = []
        return [os.path.join(self.dir, n) for n in names]

    def changed(self) -> bool:
        files = self.journals()
        if set(files) != set(self.sizes):
            return True
        return any(os.path.getsize(f) != self.sizes.get(f) for f in files)

    def load(self):
        self.reset()
        events = []
        sizes = {}
        for f in self.journals():
            try:
                with open(f, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            sizes[f] = len(data)
            host = os.path.basename(f)[8:-6]
            for i, line in enumerate(data.decode("utf-8", "replace").splitlines()):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue  # a torn last line (crash during an append) is skipped
                if isinstance(e, dict) and e.get("ev"):
                    events.append((str(e.get("at") or ""), host, i, e))
        events.sort(key=lambda t: t[:3])
        for _, _, _, e in events:
            self.apply(e)
        self.sizes = sizes

    def event(self, kind: str, **fields) -> dict:
        e = {"at": utc_now(), "by": self.host, "ev": kind}
        e.update({k: v for k, v in fields.items() if v is not None})
        return e

    def append(self, events: List[dict]):
        if not events:
            return
        text = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in events)
        with FileLock(self.lockfile):
            with open(self.own, "a", encoding="utf-8", newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            self.sizes[self.own] = os.path.getsize(self.own)
        for e in events:
            self.apply(e)

    # ----- the fold
    def _hist(self, sha: str, at: str, text: str):
        h = self.hist.setdefault(sha, [])
        h.append((at, text))
        if len(h) > self.MAX_HIST:
            del h[: len(h) - self.MAX_HIST]

    def _set_sha(self, loc: str, s: dict, sha: Optional[str], at: str, why: str):
        prev = s.get("sha")
        if prev == sha:
            return
        was_bad = s.pop("bad_of", None)
        if prev:
            self.by_sha.get(prev, set()).discard(loc)
            if not was_bad:  # corrupt bytes leaving a path are no loss
                self.lost.setdefault(prev, {})[loc] = {"at": at, "why": why, "now": sha}
                self._hist(prev, at, f"{why} · {loc}" + (f" now holds {sha[:12]}" if sha else ""))
        if sha:
            self.by_sha.setdefault(sha, set()).add(loc)
            back = self.lost.get(sha, {}).pop(loc, None)
            if back:
                self._hist(sha, at, f"back at {loc} (was {back['why']})")
            if sha not in self.first or at < self.first[sha]:
                self.first[sha] = at
        s["sha"] = sha

    def _loc(self, loc: str) -> dict:
        s = self.locs.get(loc)
        if s is None:
            ext, path = loc_split(loc)
            s = self.locs[loc] = {"loc": loc, "ext": ext, "path": path, "sha": None, "size": None, "mtime": None,
                                  "how": None, "at": "", "verified": None}
        return s

    def _drop_alts(self, loc: str, s: dict, at: str):
        for alt in s.pop("alts", []) or []:
            self.disputed.get(alt, set()).discard(loc)
            if alt != s.get("sha"):
                self.lost.setdefault(alt, {})[loc] = {"at": at, "why": "differs", "now": s.get("sha")}

    def apply(self, e: dict):
        self.n_events += 1
        kind, at, loc = e.get("ev"), str(e.get("at") or ""), e.get("loc")
        if at > self.last_at:
            self.last_at = at
        sha = e.get("sha")
        if kind in ("hash", "copy") and loc and sha:
            s = self._loc(loc)
            prev = s.get("sha")
            size, mt = e.get("size"), e.get("mtime")
            if prev and prev != sha:
                if s.get("how") in ("hash", "copy") and s.get("size") == size and same_mtime(s.get("mtime"), mt):
                    why = "corrupt"
                elif s.get("how") == "claim" and s.get("size") is None:
                    why = "differs"
                else:
                    why = "replaced"
                self._set_sha(loc, s, sha, at, why)
                if why == "corrupt":
                    s["bad_of"] = prev  # what this path should hold: these bytes are no entry of their own
            else:
                self._set_sha(loc, s, sha, at, "replaced")
            s.update(size=size, mtime=mt, how=kind, at=at, verified=at)
            if kind == "copy":
                s["from"] = e.get("from")
                self._hist(sha, at, f"copied to {loc}" + (f" from {e.get('from')}" if e.get("from") else "") + " · verified")
            elif prev != sha:
                self._hist(sha, at, f"hashed at {loc}")
            self._drop_alts(loc, s, at)
            if size is not None:
                self.size[sha] = size
        elif kind == "claim" and loc and sha:
            if (loc, sha) in self.claimed:
                return
            self.claimed.add((loc, sha))
            s = self._loc(loc)
            cur = s.get("sha")
            src = e.get("src") or "an index"
            if e.get("undated"):
                if cur is None and s.get("how") != "gone":
                    self._set_sha(loc, s, sha, at, "replaced")
                    s.update(how="claim", at=at, src=src)
                    self._hist(sha, at, f"claimed at {loc} by {src}")
                elif cur and cur != sha:
                    if s.get("how") == "claim":
                        s.setdefault("alts", []).append(sha)
                        self.disputed.setdefault(sha, set()).add(loc)
                        self._hist(sha, at, f"claimed at {loc} by {src}, which another claim gives to {cur[:12]}")
                    else:
                        self.lost.setdefault(sha, {})[loc] = {"at": at, "why": "differs", "now": cur}
                        self._hist(sha, at, f"claimed at {loc} by {src}, but pedr hashed {cur[:12]} there")
            else:
                if cur != sha:
                    listed = s.get("how") == "new"  # the file is listed, never hashed: its size and mtime stay
                    self._set_sha(loc, s, sha, at, "replaced")
                    s.update(how="claim", at=at, verified=None, src=src)
                    if not listed:
                        s.update(size=None, mtime=None)
                    self._hist(sha, at, f"claimed at {loc} by {src}")
            if e.get("size") is not None:
                self.size.setdefault(sha, e["size"])
        elif kind == "seen" and loc:
            s = self._loc(loc)
            size, mt = e.get("size"), e.get("mtime")
            if s.get("how") == "claim" and s.get("size") is None and s.get("sha"):
                s.update(size=size, mtime=mt)
            elif s.get("how") != "gone" and s.get("size") == size and same_mtime(s.get("mtime"), mt):
                pass
            else:
                was = s.get("how")
                if s.get("sha"):
                    self._set_sha(loc, s, None, at, "changed")
                self._drop_alts(loc, s, at)
                s.update(size=size, mtime=mt, how="changed" if was in ("hash", "copy", "claim") else "new",
                         at=at, verified=None)
        elif kind == "gone" and loc:
            s = self._loc(loc)
            self._set_sha(loc, s, None, at, "gone")
            self._drop_alts(loc, s, at)
            s.update(how="gone", at=at, verified=None)
        elif kind == "move" and loc and e.get("to"):
            s = self._loc(loc)
            t = self._loc(e["to"])
            msha = sha or s.get("sha")
            bad_of = s.get("bad_of")
            self._set_sha(loc, s, None, at, "moved")
            s.update(how="gone", at=at, verified=None)
            if msha:
                self._set_sha(e["to"], t, msha, at, "replaced")
                t.update(size=e.get("size", s.get("size")), mtime=e.get("mtime", s.get("mtime")), how="copy", at=at,
                         verified=at if e.get("verified") else None)
                if bad_of:
                    t["bad_of"] = bad_of
                t["orig"] = s.get("orig") or s["path"]
                self._hist(msha, at, f"moved {loc} → {e['to']}" + (f" ({e['why']})" if e.get("why") else ""))
        elif kind == "forget" and loc:
            s = self.locs.pop(loc, None)
            if s and s.get("sha"):
                self.by_sha.get(s["sha"], set()).discard(loc)
                self._hist(s["sha"], at, f"forgotten: {loc}")
            for d in self.lost.values():
                d.pop(loc, None)
            for d in self.disputed.values():
                d.discard(loc)
        elif kind == "note" and sha:
            self.notes.setdefault(sha, []).append((at, str(e.get("text") or ""), e.get("by")))
        elif kind == "want" and sha:
            try:
                n = int(e.get("n"))
            except (TypeError, ValueError):
                return
            if n <= 0:
                self.wants.pop(sha, None)
            else:
                self.wants[sha] = n
            if e.get("you") and n > 0:
                self.wants_you.add(sha)  # you asked copies of this content (#, ===W): it never turns OLD
            else:
                self.wants_you.discard(sha)  # put's copies: N (a folder's policy): an older version still turns OLD
            if sha != "*":
                self._hist(sha, at, f"want {n} copies" if n > 0 else "want: the default")
        elif kind == "extent" and e.get("label"):
            self.extents.setdefault(e["label"], {}).update({k: v for k, v in e.items() if k not in ("ev",)})

    # ----- views
    def locs_of(self, ext: str) -> Dict[str, dict]:
        pre = ext + "/"
        return {loc: s for loc, s in self.locs.items() if loc.startswith(pre)}


# ---------------------------------------------------------------- journals on the extents (gossip)
def merge_journal(local: str, remote: str) -> Tuple[bool, bool]:
    """Bring two copies of one host's journal to the same content: the longer one when the other is its prefix (the
    normal case: one writer, append-only), else the union of their lines. -> (local changed, remote changed)"""
    def read(p):
        try:
            with open(p, "rb") as f:
                return f.read()
        except OSError:
            return b""
    a, b = read(local), read(remote)
    if a == b:
        return False, False
    if b.startswith(a):
        new, lc, rc = b, True, False
    elif a.startswith(b):
        new, lc, rc = a, False, True
    else:
        la = a.splitlines(keepends=True)
        seen = set(la)
        new = b"".join(la + [x for x in b.splitlines(keepends=True) if x not in seen])
        if not new.endswith(b"\n"):
            new += b"\n"
        lc, rc = True, True
    for path, flag in ((local, lc), (remote, rc)):
        if flag:
            d = os.path.dirname(path)
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".j.", dir=d)
            with os.fdopen(fd, "wb") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
    return lc, rc


IDX_README = """This folder belongs to pedrive (pedr): the redundancy catalog of the drives labelled DATUM_XXXX.
journal.<host>.jsonl   every observation each host made: which content (sha256) sits at which <label>/<path>,
                       when it was verified, copied, found changed or gone. Append-only; one writer per file.
pfi.yson.yaml          a snapshot of the whole catalog in pedrive's index format: <sha256>: {"pfi": [locations]}
attic/<sha256>         older versions moved aside before a copy overwrote their path, and quarantined bad copies.
Without pedr: grep a name or a hash in pfi.yson.yaml to learn which other drives hold it.
"""


# ---------------------------------------------------------------- the engine
class Pedr:
    def __init__(self, home: Optional[str] = None, memory: Optional[str] = None, xbase: Optional[str] = None,
                 mounts: Optional[Dict[str, str]] = None, copies: Optional[int] = None, stale_days: float = 365,
                 log: Optional[Callable[[str], None]] = None, volume: Optional[str] = None, pfi: Optional[str] = None):
        self.home = expand(home or os.environ.get("PEDRIVE_HOME") or DEFAULT_HOME)
        self.mem_root = expand(memory or os.environ.get("PEDR_HOME") or DEFAULT_MEMORY)
        meta = {}
        try:
            with open(os.path.join(self.home, ".properd", "meta.yaml"), encoding="utf-8") as f:
                meta = parse_kv(f.read())
        except OSError:
            pass
        self.wid = str(meta.get("wid") or "default")
        self.dir = os.path.join(self.mem_root, self.wid)
        os.makedirs(self.dir, exist_ok=True)
        self.bak = os.path.join(self.dir, "bak")
        self.conf = ExtentsConf(os.path.join(self.home, ".properd", "extents.yaml"), self.bak,
                                os.path.join(self.dir, "extents.local.json"))
        self.host = hostname()
        self.cat = Catalog(self.dir, self.host)
        self.cat.load()
        # the extent bases (probe_bases): mkfs.pedrive's — $PEDRIVE_BASEDIR, else /run/media/$USER, else
        # /mnt/chromeos/removable (macOS: /Volumes) — always; $PEDR_XBASE as well (a second place, e.g. a test bed)
        xb = xbase if xbase is not None else os.environ.get("PEDR_XBASE", "")
        self.xbase = expand(xb) if xb else None
        self.extra = dict(mounts or {})
        env = os.environ.get("PEDRIVE_MOUNTS", "")
        for part in re.split(r"[;,\n]", env):
            if "=" in part:
                k, v = part.split("=", 1)
                self.extra.setdefault(k.strip(), v.strip())
        self.copies_arg = copies
        self.stale_days = stale_days
        self.lock = threading.RLock()
        self.log = log or (lambda s: None)
        self.mounts: Dict[str, dict] = {}
        self.devcache: Dict[str, dict] = {}
        # the volume cache put/sync copies from: PEDRIVE_VOLUME (as for the legacy scripts; relative = to the home)
        vol = volume or os.environ.get("PEDRIVE_VOLUME") or os.path.join(".cache", "volume")
        self.volume = expand(vol if os.path.isabs(os.path.expanduser(vol)) else os.path.join(self.home, vol))
        self.legacy = expand(pfi) if pfi else os.path.join(self.home, "pfi.yson.yaml")
        self.refresh_mounts()

    # ----- extents
    def default_want(self) -> int:
        return int(self.cat.wants.get("*") or self.copies_arg or 2)

    def probe_bases(self) -> List[Tuple[str, str]]:
        """[(folder, why)] where drives mount as <folder>/DATUM_XXXX. First mkfs.pedrive's: $PEDRIVE_BASEDIR, else
        /run/media/$USER; when that is no folder, /mnt/chromeos/removable (mkfs.pedrive's two lines); on macOS, where
        mkfs.pedrive does not run, /Volumes. Then $PEDR_XBASE, a second place (a test bed), when it is set."""
        out: List[Tuple[str, str]] = []
        env = os.environ.get("PEDRIVE_BASEDIR", "")
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        base, why = (expand(env), "$PEDRIVE_BASEDIR") if env else (f"/run/media/{user}", "mkfs.pedrive's default")
        if not os.path.isdir(base):
            base, why = "/mnt/chromeos/removable", "mkfs.pedrive's default"
            if not os.path.isdir(base) and sys.platform == "darwin":
                base, why = "/Volumes", "macOS"
        out.append((base, why))
        if self.xbase and os.path.normcase(self.xbase) != os.path.normcase(base):
            out.append((self.xbase, "$PEDR_XBASE"))
        return out

    def _discover(self) -> Dict[str, List[Tuple[str, dict]]]:
        found: Dict[str, List[Tuple[str, dict]]] = {}

        def add(label, path, bare_ok=False):
            path = os.path.abspath(path)
            marker = read_marker(path)
            if marker is None and not bare_ok:
                return
            lst = found.setdefault(label, [])  # the label is the mount's name, as for mkfs.pedrive
            if all(os.path.normcase(p) != os.path.normcase(path) for p, _ in lst):
                lst.append((path, marker))
        for label, path in self.extra.items():
            add(label, expand(path))
        ntfs = os.path.join(self.home, ".properd", "ntfs")
        try:
            with open(ntfs, encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"^\s*(DATUM_[A-Z0-9]{4})=(\S.*?)\s*$", line)
                    if m and os.path.isdir(m.group(2)):
                        add(m.group(1), m.group(2))
        except OSError:
            pass
        for base, _why in self.probe_bases():
            # every DATUM_XXXX folder there (a folder without .pedrive is shown, never written) …
            try:
                names = sorted(os.listdir(base))
            except OSError:
                names = []
            for n in names:
                p = os.path.join(base, n)
                if LABEL_RE.match(n) and os.path.isdir(p):
                    add(n, p, bare_ok=True)
            # … and mkfs.pedrive's own loop: each extent of extents.yaml whose <base>/<label>/.pedrive is readable
            # (it works where the folder itself may not be listed)
            for label in self.conf.order:
                p = os.path.join(base, label)
                if label not in names and os.access(os.path.join(p, MARKER), os.R_OK):
                    add(label, p)
        for label, path in windows_volumes().items():  # mkfs.pedrive's Windows branch: drives by volume label
            if LABEL_RE.match(label):
                add(label, path, bare_ok=True)
        return found

    def refresh_mounts(self) -> Tuple[List[str], List[str]]:
        """Look for the mounted extents again -> (plugged, unplugged) labels since the last look."""
        with self.lock:
            self.conf.reload_if_changed()
            found = self._discover()
            old = set(self.mounts)
            mounts = {}
            for label, lst in found.items():
                path, marker = lst[0]
                bare = marker is None
                marker = marker or {}
                m = {"label": label, "mount": path, "marker": marker, "idok": True, "why": "", "bare": bare,
                     "legacy": not marker.get("id"), "others": [p for p, _ in lst[1:]]}
                cid = self.conf.get(label).get("id")
                if len(lst) > 1:
                    m.update(idok=False, why="two mounts carry this label: " + ", ".join(p for p, _ in lst))
                elif bare:
                    m.update(idok=False, why="no .pedrive marker: not an extent yet (a makes it one)")
                elif marker.get("label") and marker["label"] != label:
                    m.update(idok=False, why=f"its .pedrive says {marker['label']}: a marker of another drive, or "
                                             "the drive was relabelled (a writes this label into it)")
                elif marker.get("wid") and marker["wid"] != self.wid:
                    m.update(idok=False, why=f"it belongs to another pedrive (wid {marker['wid']})")
                elif marker.get("id") and cid and marker["id"] != cid:
                    m.update(idok=False, why=f"its id {str(marker['id'])[:8]} ≠ {cid[:8]} in extents.yaml: another "
                                             "drive with this label (a clone or a reformat)")
                elif marker.get("id") and not cid:
                    self.conf.update(label, id=marker["id"])
                if m["idok"] and marker.get("device") and not self.conf.get(label).get("device"):
                    self.conf.update(label, device=str(marker["device"]))  # the drive tells its device itself
                key = os.path.normcase(path)
                if key not in self.devcache:
                    self.devcache[key] = device_info(path)
                m["dev"] = self.devcache[key]
                mounts[label] = m
            self.mounts = mounts
            self._assign_domains()
            new = set(mounts)
            return sorted(new - old), sorted(old - new)

    def _assign_domains(self):
        """The failure domain of each mounted extent: extents.yaml "device" (yours, or learnt before), the disk's
        serial, or — when several mounted extents sit on one disk without a serial — an id they share from now on."""
        groups: Dict[str, List[str]] = {}
        for label, m in self.mounts.items():
            if not m["idok"]:
                continue
            dev = m["dev"]
            have = self.conf.get(label).get("device")
            if not have and dev.get("serial"):
                self.conf.update(label, device="sn:" + dev["serial"])
            key = dev.get("disk") or (f"fs{dev['fsdev']}" if dev.get("fsdev") is not None else None)
            if key:
                groups.setdefault(key, []).append(label)
        for key, labels in groups.items():
            if len(labels) < 2:
                continue
            devs = [self.conf.get(l).get("device") for l in labels]
            if all(devs):
                continue
            shared = next((d for d in devs if d), None) or ("disk-" + uuid.uuid4().hex[:8])
            for l in labels:
                if not self.conf.get(l).get("device"):
                    self.conf.update(l, device=shared)

    def domain(self, label: str) -> str:
        return str(self.conf.get(label).get("device") or label)

    def location(self, label: str) -> Optional[str]:
        """Where the drive is kept: extents.yaml {"location": "XYZ"} (optional; "site" read as well), else unknown."""
        c = self.conf.get(label)
        v = str(c.get("location") or c.get("site") or "").strip()
        return v or None

    def labels(self) -> List[str]:
        out = list(self.conf.order)
        for l in sorted(self.mounts):
            if l not in out:
                out.append(l)
        for s in self.cat.locs.values():
            if s["ext"] and s["ext"] not in out:
                out.append(s["ext"])
        return out

    def usable(self, label: str) -> Optional[dict]:
        m = self.mounts.get(label)
        return m if m and m["idok"] else None

    def still_there(self, label: str) -> bool:
        """The drive is still mounted (its marker readable): a missing file then means gone, not unplugged."""
        m = self.mounts.get(label)
        return bool(m) and os.path.exists(os.path.join(m["mount"], MARKER))

    def need(self, label: str) -> str:
        """The mount of a drive about to be written, checked right now: a drive pulled out leaves an empty mount
        point (or none), and writing there would put files on the system disk and record them as replicas."""
        if not self.usable(label) or not self.still_there(label):
            raise PedrError(f"{label} is not mounted any more: nothing written to it")
        return self.mounts[label]["mount"]

    def usage(self, label: str) -> Tuple[Optional[int], Optional[int]]:
        """(free, used) bytes: live when mounted, else the last known (extents.yaml)."""
        m = self.mounts.get(label)
        if m:
            try:
                u = shutil.disk_usage(m["mount"])
                return u.free, u.used
            except OSError:
                pass
        c = self.conf.get(label)
        try:
            return int(c.get("free_GB")) << 30, int(c.get("used_GB")) << 30
        except (TypeError, ValueError):
            return None, None

    def note_usage(self, label: str):
        m = self.mounts.get(label)
        if not m or not self.still_there(label):  # an empty mount point would report the system disk's space
            return
        try:
            u = shutil.disk_usage(m["mount"])
        except OSError:
            return
        self.conf.update(label, touched=str(int(time.time())), free_GB=gib_ceil(u.free), used_GB=gib_ceil(u.used))

    def ext_info(self, label: str) -> dict:
        m = self.mounts.get(label)
        locs = self.cat.locs_of(label)
        files = sum(1 for s in locs.values() if s.get("how") != "gone")
        pending = sum(1 for s in locs.values() if s.get("sha") is None and s.get("how") in ("new", "changed"))
        verified = [s["verified"] for s in locs.values() if s.get("verified")]
        free, used = self.usage(label)
        c = self.conf.get(label)
        return {"label": label, "mounted": bool(m), "mount": m["mount"] if m else None, "idok": m["idok"] if m else None,
                "why": m["why"] if m else "", "legacy": m["legacy"] if m else None, "free": free, "used": used,
                "files": files, "pending": pending, "touched": c.get("touched"), "device": c.get("device"),
                "location": self.location(label), "id": c.get("id"), "known": self.conf.known(label),
                "bare": bool(m and m.get("bare")),
                "oldest": min(verified) if verified else None, "newest": max(verified) if verified else None,
                "model": (m or {}).get("dev", {}).get("model"), "disk": (m or {}).get("dev", {}).get("disk")}

    # ----- versions: the contents a path has held
    def versions_index(self) -> Tuple[Dict[str, Dict[str, float]], Dict[str, set]]:
        """(live, past): live[path] = {sha: its time there} for the contents held at <extent>/<path> now (any extent;
        the time is the file's mtime, else the claim's date), past[path] = contents that were there before (replaced,
        rewritten, claimed against another, moved to an attic). Cached until the catalog changes."""
        key = (self.cat.n_events, self.cat.last_at)
        if getattr(self, "_vidx_key", None) == key:
            return self._vidx
        live: Dict[str, Dict[str, float]] = {}
        past: Dict[str, set] = {}
        for s in self.cat.locs.values():
            sha, path = s.get("sha"), s["path"]
            for alt in s.get("alts") or []:
                past.setdefault(path, set()).add(alt)
            if not sha or s.get("bad_of"):
                continue
            if path.startswith(ATTIC + "/"):
                if s.get("orig"):
                    past.setdefault(s["orig"], set()).add(sha)
                continue
            t = float(s.get("mtime") or epoch_of(s.get("at")) or 0)
            d = live.setdefault(path, {})
            old = d.get(sha) or (0.0, 0)
            d[sha] = (max(old[0], t), old[1] + 1)  # (its newest time there, how many extents hold it there)
        for sha, d in self.cat.lost.items():
            for loc, info in d.items():
                if info["why"] in ("replaced", "changed", "differs", "moved"):
                    past.setdefault(loc_split(loc)[1], set()).add(sha)
        self._vidx_key, self._vidx = key, (live, past)
        return self._vidx

    def path_versions(self, path: str) -> List[dict]:
        """The versions of one path, the latest first: {sha, time, live, latest}."""
        live, past = self.versions_index()
        lv = live.get(path, {})
        latest = max(lv, key=lambda x: (lv[x], x)) if lv else None
        out = [{"sha": x, "time": t[0], "copies": t[1], "live": True, "latest": x == latest} for x, t in lv.items()]
        out += [{"sha": x, "time": None, "copies": 0, "live": False, "latest": False} for x in past.get(path, set())
                if x not in lv]
        out.sort(key=lambda v: (v["latest"], v["live"], v["time"] or 0, v["sha"]), reverse=True)
        return out

    # ----- entries
    def fresh(self, verified: Optional[str]) -> bool:
        return bool(verified) and time.time() - epoch_of(verified) < self.stale_days * 86400

    def entry(self, sha: str) -> dict:
        cat = self.cat
        reps = []
        for loc in sorted(cat.by_sha.get(sha, ())):
            s = cat.locs[loc]
            how = s.get("how")
            state = ("ok" if self.fresh(s.get("verified")) else "stale") if how in ("hash", "copy") else "claim"
            if s.get("bad_of"):
                continue  # corrupt bytes of another entry, quarantined or not
            reps.append({"loc": loc, "ext": s["ext"], "path": s["path"], "state": state, "how": how,
                         "attic": s["path"].startswith(ATTIC + "/"), "orig": s.get("orig"),
                         "verified": s.get("verified"), "at": s.get("at"), "src": s.get("src"),
                         "mounted": bool(self.usable(s["ext"])), "domain": self.domain(s["ext"]),
                         "location": self.location(s["ext"]), "disputed": bool(s.get("alts"))})
        lost = cat.lost.get(sha, {})
        corrupt = {l: i for l, i in lost.items() if i["why"] == "corrupt"}
        disputed = sorted(cat.disputed.get(sha, set()))
        domains = {r["domain"] for r in reps}
        exts = {r["ext"] for r in reps}
        locations = {r["location"] for r in reps if r["location"]}
        loc_known = bool(reps) and all(r["location"] for r in reps)
        want = int(cat.wants.get(sha) or self.default_want())
        flags = []
        # versions: the paths it is at (else: was at), and what else those paths held
        here = sorted({r["path"] for r in reps if not r["attic"]})
        vpaths = here or sorted({r["orig"] for r in reps if r["attic"] and r["orig"]} |
                                {loc_split(l)[1] for l, i in lost.items() if i["why"] in ("replaced", "changed", "differs",
                                                                                          "moved")} |
                                {loc_split(l)[1] for l in disputed})
        allv = {p: self.path_versions(p) for p in vpaths}

        def newest(p):
            return any(v["sha"] == sha and v["latest"] for v in allv.get(p, []))
        superseded = bool(here) and not any(newest(p) for p in here)  # every path it is at holds a newer version
        kept = sha in cat.wants_you  # you asked copies of this very content: never OLD
        # MVER: where several versions were found; a changelog, rewritten at every put, has no versions worth a flag
        versions = {p: v for p, v in allv.items() if len(v) > 1 and not p.endswith(self.BOOKKEEPING)}
        newest_somewhere = any(newest(p) for p in versions if p in here)
        if corrupt:
            st = "BAD"
        elif reps and all(r["attic"] for r in reps) and not kept:
            st = "OLD"  # an older version kept in an attic: no redundancy asked for it (want sets one)
        elif not reps:
            newer = disputed or (lost and all(i["why"] in ("replaced", "differs", "changed") for i in lost.values()))
            st = "OLD" if newer else "LOST"
        elif superseded and not kept:
            st = "OLD"  # a drive still holds it where a newer version is: no redundancy asked for it
        elif len(domains) < want:
            st = "UNDER"
            if len(exts) >= want:
                flags.append("1disk")
        elif want >= 2 and loc_known and len(locations) < 2:
            st = "1LOC"  # enough devices, all kept at one place: a fire, a flood, a theft takes every copy
        elif versions and newest_somewhere:
            st = "MVER"  # the latest of the versions found at its path
        else:
            st = "OK"
        names = []
        for r in sorted(reps, key=lambda r: r["attic"]):
            p = r["orig"] if r["attic"] and r["orig"] else r["path"]
            if p not in names:
                names.append(p)
        for l in list(lost) + disputed:
            p = loc_split(l)[1]
            if p not in names:
                names.append(p)
        notes = cat.notes.get(sha) or []
        return {"sha": sha, "status": st, "flags": flags, "reps": reps, "lost": lost, "corrupt": corrupt,
                "disputed": disputed, "domains": len(domains), "domain_set": domains, "exts": exts, "want": want,
                "locations": sorted(locations), "location_set": locations, "loc_known": loc_known,
                "versions": versions, "unverified": [r["loc"] for r in reps if r["state"] != "ok" or r["disputed"]],
                "size": cat.size.get(sha), "names": names, "name": names[0] if names else "?",
                "first": cat.first.get(sha), "note": notes[-1][1] if notes else "", "notes": notes,
                "hist": list(cat.hist.get(sha) or [])}

    def junk(self, sha: str) -> bool:
        """Only corrupt bytes: every path holding it should hold another content (shown in that entry as BAD)."""
        locs = self.cat.by_sha.get(sha) or ()
        return bool(locs) and all(self.cat.locs[l].get("bad_of") for l in locs) and not self.cat.lost.get(sha) \
            and not self.cat.disputed.get(sha)

    def all_shas(self) -> List[str]:
        shas = {s for s, l in self.cat.by_sha.items() if l and not self.junk(s)}
        shas |= {s for s, d in self.cat.lost.items() if d}
        shas |= {s for s, d in self.cat.disputed.items() if d}
        return sorted(shas)

    def entries(self, query: str = "", status: str = "", ext: str = "", limit: int = 0) -> List[dict]:
        q = (query or "").lower().strip()
        sts = {s.upper() for s in re.split(r"[\s,|]+", status or "") if s}
        out = []
        for sha in self.all_shas():
            e = self.entry(sha)
            if sts and e["status"] not in sts and not ("1DISK" in sts and "1disk" in e["flags"]):  # 1LOC: a status
                continue
            if ext and ext not in e["exts"] and not any(loc_split(l)[0] == ext for l in e["lost"]):
                continue
            if q and not (sha.startswith(q) or any(q in n.lower() for n in e["names"]) or q in e["note"].lower()):
                continue
            out.append(e)
        out.sort(key=lambda e: (STATUS_ORDER.index(e["status"]), e["name"].lower()))
        return out[:limit] if limit else out

    def resolve(self, ref: str) -> List[str]:
        ref = (ref or "").strip().lower()
        if not ref:
            return []
        if re.match(r"^[0-9a-f]{4,64}$", ref):
            hits = [s for s in self.all_shas() if s.startswith(ref)]
            if hits:
                return hits
        hits = []
        for sha in self.all_shas():
            locs = list(self.cat.by_sha.get(sha, ())) + list(self.cat.lost.get(sha, {}))
            if any(ref in l.lower() for l in locs):
                hits.append(sha)
        return hits

    def one(self, ref: str) -> str:
        hits = self.resolve(ref)
        if not hits:
            raise PedrError(f"no entry matches {ref!r}")
        if len(hits) > 1:
            exact = [s for s in hits if any(loc_split(l)[1].lower() == ref.lower() for l in self.cat.by_sha.get(s, ()))]
            if len(exact) == 1:
                return exact[0]
            raise PedrError(f"{len(hits)} entries match {ref!r}: " + ", ".join(
                f"{s[:12]} {self.entry(s)['name']}" for s in hits[:6]) + (" …" if len(hits) > 6 else ""))
        return hits[0]

    # ----- journals on the extents
    def sync_extent(self, label: str) -> str:
        """Gossip: the extent gets every journal this host knows, this host gets the extent's; a pfi.yson.yaml
        snapshot of the whole catalog goes onto it."""
        m = self.usable(label)
        if not m or not self.still_there(label):
            return ""
        idx = os.path.join(m["mount"], IDX)
        try:
            os.makedirs(idx, exist_ok=True)
        except OSError as e:
            return f"cannot write {IDX} on {label}: {e}"
        pulled = pushed = 0
        names = set(os.path.basename(p) for p in self.cat.journals())
        try:
            names |= {n for n in os.listdir(idx) if re.match(r"^journal\..+\.jsonl$", n)}
        except OSError:
            pass
        for n in sorted(names):
            lc, rc = merge_journal(os.path.join(self.dir, n), os.path.join(idx, n))
            pulled += lc
            pushed += rc
        if pulled:
            self.cat.load()
        readme = os.path.join(idx, "README")
        if not os.path.exists(readme):
            try:
                atomic_write(readme, IDX_README)
            except OSError:
                pass
        stamp = os.path.join(idx, "pfi.stamp")
        mark = f"{self.cat.n_events} {self.cat.last_at}"
        try:
            old = open(stamp, encoding="utf-8").read().strip() if os.path.exists(stamp) else ""
            if old != mark:
                atomic_write(os.path.join(idx, "pfi.yson.yaml"), self.pfi_text())
                atomic_write(stamp, mark + "\n")
        except OSError:
            pass
        return f"journals: {pulled} pulled from {label}, {pushed} written to it" if (pulled or pushed) else ""

    # ----- scan: list an extent's files
    def scan(self, label: str, cancel: Optional[threading.Event] = None,
             progress: Optional[Callable[[dict], None]] = None) -> dict:
        m = self.usable(label)
        if not m:
            raise PedrError(f"{label} is not mounted" if label not in self.mounts else f"{label}: {self.mounts[label]['why']}")
        root = m["mount"]
        known = self.cat.locs_of(label)
        seen, evs, parts, manifests, listing = set(), [], [], [], []
        failed: List[str] = []  # folders that could not be listed: what they held is not "gone"
        n = new = changed = 0
        t0 = time.time()
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            try:
                it = list(os.scandir(os.path.join(root, rel_dir)))
            except OSError:
                failed.append(rel_dir)
                continue
            for d in it:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                rel = f"{rel_dir}/{d.name}" if rel_dir else d.name
                try:
                    if d.is_dir(follow_symlinks=False):
                        if rel_dir == "" and d.name == IDX:
                            if os.path.isdir(os.path.join(root, ATTIC)):
                                stack.append(ATTIC)
                        elif d.name not in SKIP_DIRS and not d.name.startswith(".Trash-"):
                            stack.append(rel)
                        continue
                    if not d.is_file(follow_symlinks=False):
                        continue
                    if rel_dir == "" and d.name == MARKER:
                        continue
                    if d.name.endswith(PART):
                        parts.append(rel)
                        continue
                    st = d.stat(follow_symlinks=False)
                except OSError:
                    continue
                if rel.endswith(".properd/manifest.yaml"):
                    manifests.append((rel, st.st_size, int(st.st_mtime)))
                    continue  # a manifest is pedrive's metadata (it names the extent inside), not content
                n += 1
                listing.append("./" + rel)
                loc = f"{label}/{rel}"
                seen.add(loc)
                size, mt = st.st_size, int(st.st_mtime)
                s = known.get(loc)
                if s is None or s.get("how") == "gone":
                    new += 1
                    evs.append(self.cat.event("seen", loc=loc, size=size, mtime=mt))
                elif s.get("size") is None or s.get("size") != size or not same_mtime(s.get("mtime"), mt):
                    if s.get("size") is not None:
                        changed += 1
                    evs.append(self.cat.event("seen", loc=loc, size=size, mtime=mt))
                if progress and n % 2000 == 0:
                    progress({"what": f"scan {label}", "files": n, "secs": time.time() - t0})
        if "" in failed or not self.still_there(label):
            raise PedrError(f"{label} went away during the scan (or its root cannot be read): nothing recorded")
        pre = [f"{label}/{d}/" for d in failed]
        gone = [loc for loc, s in known.items() if loc not in seen and s.get("how") != "gone"
                and not any(loc.startswith(x) for x in pre)]
        for loc in gone:
            evs.append(self.cat.event("gone", loc=loc))
        with self.lock:
            for i in range(0, len(evs), 5000):
                self.cat.append(evs[i:i + 5000])
        claims = self._import_manifests(label, manifests)
        meta = os.path.join(self.home, ".cache", "meta")
        try:
            atomic_write(os.path.join(meta, label), "\n".join(sorted(listing)) + ("\n" if listing else ""))
        except OSError:
            pass
        self.note_usage(label)
        sync = self.sync_extent(label)
        pending = sum(1 for s in self.cat.locs_of(label).values()
                      if s.get("sha") is None and s.get("how") in ("new", "changed"))
        return {"label": label, "files": n, "new": new, "changed": changed, "gone": len(gone), "parts": parts,
                "claims": claims, "pending": pending, "secs": round(time.time() - t0, 1), "sync": sync,
                "unreadable": failed}

    def _imports(self) -> dict:
        try:
            with open(os.path.join(self.dir, "imports.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_imports(self, d: dict):
        atomic_write(os.path.join(self.dir, "imports.json"), json.dumps(d, indent=1, sort_keys=True) + "\n")

    def _import_manifests(self, label: str, manifests: List[Tuple[str, int, int]]) -> int:
        imp = self._imports()
        root = self.mounts[label]["mount"]
        evs = []
        for rel, size, mt in manifests:
            key = f"{self.host}:{label}/{rel}"
            if imp.get(key) == [size, mt]:
                continue
            try:
                with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            for sha, locs, _date in parse_pfi(text):
                for loc in locs:
                    ext, _ = loc_split(loc)
                    if LABEL_RE.match(ext) and (loc, sha) not in self.cat.claimed \
                            and (self.cat.locs.get(loc) or {}).get("sha") != sha:  # pedr knows it better already
                        evs.append(dict(self.cat.event("claim", loc=loc, sha=sha, src=f"{label}/{rel}"), at=iso(mt)))
            imp[key] = [size, mt]
        if evs:
            with self.lock:
                self.cat.append(evs)
        self._save_imports(imp)
        return len(evs)

    # ----- verify: hash replicas
    def targets(self, ref: str) -> List[str]:
        """The locs to hash for a ref: 'pending' (listed, never hashed), an extent label (all its files), 'mounted'
        (every file on the mounted extents), else the replicas of the matching entries."""
        ref = (ref or "").strip()
        cat = self.cat
        if ref in ("pending", "new"):
            return sorted(l for l, s in cat.locs.items() if self.usable(s["ext"]) and s.get("sha") is None
                          and s.get("how") in ("new", "changed"))
        if ref in self.mounts or ref in self.conf.data or LABEL_RE.match(ref):
            return sorted(l for l, s in cat.locs_of(ref).items() if s.get("how") != "gone")
        if ref == "mounted":
            return sorted(l for l, s in cat.locs.items() if self.usable(s["ext"]) and s.get("how") != "gone")
        out = []
        for sha in self.resolve(ref):
            out += list(cat.by_sha.get(sha, ())) + list(cat.lost.get(sha, {}).keys()) + list(cat.disputed.get(sha, ()))
        return sorted(set(l for l in out if l in cat.locs and cat.locs[l].get("how") not in ("gone",)))

    def verify(self, locs: Iterable[str], cancel: Optional[threading.Event] = None,
               progress: Optional[Callable[[dict], None]] = None, max_bytes: float = 0, max_secs: float = 0) -> dict:
        res = {"ok": 0, "hashed": 0, "corrupt": [], "changed": [], "gone": [], "offline": 0, "bytes": 0,
               "errors": [], "left": 0}
        locs = list(locs)
        todo = [l for l in locs if self.usable(self.cat.locs[l]["ext"])]
        res["offline"] = len(locs) - len(todo)
        total = sum(int(self.cat.locs[l].get("size") or 0) for l in todo)
        t0, done, last, batch = time.time(), 0, 0.0, []

        def flush():
            if batch:
                with self.lock:
                    self.cat.append(batch[:])
                batch.clear()
        try:
            for i, loc in enumerate(todo):
                if (max_bytes and res["bytes"] >= max_bytes) or (max_secs and time.time() - t0 >= max_secs):
                    res["left"] = len(todo) - i
                    break
                s = self.cat.locs[loc]
                path = os.path.join(self.mounts[s["ext"]]["mount"], s["path"])
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    if not self.still_there(s["ext"]):
                        res["errors"].append(f"{s['ext']} went away: its files are not checked")
                        res["left"] = len(todo) - i
                        break
                    batch.append(self.cat.event("gone", loc=loc))
                    res["gone"].append(loc)
                    continue
                except OSError as e:
                    res["errors"].append(f"{loc}: {e}")
                    continue

                def tick(nb):
                    nonlocal done, last
                    done += nb
                    if progress and time.time() - last > 0.4:
                        last = time.time()
                        progress({"what": "verify", "done": done, "total": total, "file": loc, "i": i + 1,
                                  "n": len(todo), "secs": time.time() - t0})
                try:
                    sha = hash_file(path, cancel, tick)
                except Cancelled:
                    raise
                except OSError as e:
                    res["errors"].append(f"{loc}: {e}")
                    continue
                res["bytes"] += st.st_size
                expect, how = s.get("sha"), s.get("how")
                if expect is None:
                    res["hashed"] += 1
                elif expect == sha:
                    res["ok"] += 1
                elif how in ("hash", "copy") and s.get("size") == st.st_size and same_mtime(s.get("mtime"), st.st_mtime):
                    res["corrupt"].append(loc)
                else:
                    res["changed"].append(loc)
                batch.append(self.cat.event("hash", loc=loc, sha=sha, size=st.st_size, mtime=int(st.st_mtime)))
                if len(batch) >= 50:
                    flush()
        finally:
            flush()
        res["secs"] = round(time.time() - t0, 1)
        for ext in sorted({self.cat.locs[l]["ext"] for l in todo if l in self.cat.locs}):
            self.sync_extent(ext)  # the drives carry the catalog as it is now
        return res

    def scrub_targets(self, ext: str = "") -> List[str]:
        """The replicas on the mounted extents, the least recently verified first (never verified before all)."""
        locs = [s for s in self.cat.locs.values() if self.usable(s["ext"]) and s.get("how") != "gone"
                and (not ext or s["ext"] == ext)]
        locs.sort(key=lambda s: (s.get("verified") or "", s.get("at") or ""))
        return [s["loc"] for s in locs]

    # ----- copies
    def copy_verified(self, src: str, dst: str, expect: Optional[str], cancel: Optional[threading.Event] = None,
                      tick: Optional[Callable[[int], None]] = None) -> Tuple[str, int, int]:
        """src -> dst through dst.pedr-part: hashed while read, fsynced, read back from the medium and hashed again,
        then renamed. Raises PedrError when the source is not `expect` or the read-back differs (nothing is left)."""
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        part = dst + PART
        h = hashlib.sha256()
        try:
            with open(src, "rb", buffering=0) as fi, open(part, "wb") as fo:
                _nocache(fi.fileno())
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    b = fi.read(CHUNK)
                    if not b:
                        break
                    h.update(b)
                    fo.write(b)
                    if tick:
                        tick(len(b))
                fo.flush()
                os.fsync(fo.fileno())
            got = h.hexdigest()
            if expect and got != expect:
                raise PedrError(f"source {src} is not {expect[:12]} (read {got[:12]})")
            back = hash_file(part, cancel)
            if back != got:
                raise PedrError(f"read-back of {dst} differs ({back[:12]} ≠ {got[:12]}): the target medium is failing")
            try:
                shutil.copystat(src, part)
            except OSError:  # file systems that refuse chmod (exFAT, some FUSE mounts): the times at least
                sst = os.stat(src)
                os.utime(part, (sst.st_atime, sst.st_mtime))
            st = os.stat(part)
            os.replace(part, dst)
            fsync_dir(os.path.dirname(dst))
            return got, st.st_size, int(st.st_mtime)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise

    def _to_attic(self, label: str, rel: str, why: str, cancel=None) -> Optional[dict]:
        """Move what sits at label/rel aside to the attic (content-addressed), recording the move."""
        root = self.need(label)
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            return None
        loc = f"{label}/{rel}"
        st = os.stat(path)
        sha = hash_file(path, cancel)  # what it really holds now, whatever the catalog said
        dest_rel = f"{ATTIC}/{sha}"
        dest = os.path.join(root, dest_rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) and hash_file(dest, cancel) == sha:
            os.remove(path)  # the attic holds these very bytes already
        else:
            os.replace(path, dest)
        e = self.cat.event("move", loc=loc, to=f"{label}/{dest_rel}", sha=sha, size=st.st_size, mtime=int(st.st_mtime),
                           why=why, verified=True)
        with self.lock:
            self.cat.append([e])
        return e

    def sources(self, e: dict) -> List[dict]:
        rank = {"ok": 0, "stale": 1, "claim": 2}
        return sorted((r for r in e["reps"] if r["mounted"]), key=lambda r: (rank.get(r["state"], 3), r["ext"]))

    def pick_targets(self, e: dict, n: int, size: int, exclude_domains: Optional[set] = None,
                     prefer: Optional[Dict[str, int]] = None, other_location: bool = False) -> List[str]:
        """Mounted extents of other devices with room: one at a location the copies are not at yet first, then those
        already holding most of it (prefer), then the emptiest. other_location: only extents whose location is set
        and is none of the entry's (what a 1LOC entry needs)."""
        doms = set(e["domain_set"]) | set(exclude_domains or ())
        have = set(e.get("location_set") or ())
        cands = []
        for label, m in self.mounts.items():
            if not m["idok"] or label in e["exts"] or self.domain(label) in doms:
                continue
            loc = self.location(label)
            if other_location and (not loc or loc in have):
                continue
            free, _ = self.usage(label)
            if free is None or free < size + RESERVE:
                continue
            cands.append([label, loc, (prefer or {}).get(label, 0), free])
        out, used_d, used_l = [], set(), set(have)
        while cands and len(out) < n:
            cands.sort(key=lambda c: (bool(c[1]) and c[1] not in used_l, c[2], c[3], c[0]), reverse=True)
            label, loc, _, _ = cands.pop(0)
            if self.domain(label) in used_d:
                continue
            out.append(label)
            used_d.add(self.domain(label))
            if loc:
                used_l.add(loc)
        return out

    def offline_targets(self, e: dict, size: int, other_location: bool = False) -> List[str]:
        """Extents not mounted now that could take a copy (another domain, enough room when last seen), those at a
        new location first."""
        have = set(e.get("location_set") or ())
        out = []
        for label in self.labels():
            if label in self.mounts or label in e["exts"] or self.domain(label) in e["domain_set"]:
                continue
            loc = self.location(label)
            if other_location and (not loc or loc in have):
                continue
            free, _ = self.usage(label)
            if free is not None and free >= size + RESERVE:
                out.append((bool(loc) and loc not in have, free, label))
        return [l for _, _, l in sorted(out, reverse=True)]

    def replicate(self, sha: str, to: Optional[List[str]] = None, cancel=None,
                  progress: Optional[Callable[[dict], None]] = None) -> dict:
        e = self.entry(sha)
        size = int(e["size"] or 0)
        srcs = self.sources(e)
        res = {"sha": sha, "copied": [], "already": [], "errors": [], "moved": [], "need": []}
        if not srcs:
            res["need"] = sorted(e["exts"])
            res["errors"].append("no mounted extent holds it" + (": plug in " + ", ".join(sorted(e["exts"]))
                                                                  if e["exts"] else " (no copy is known)"))
            return res
        if to:
            targets = []
            for t in to:
                if not self.usable(t):
                    res["errors"].append(f"{t} is not mounted" if t not in self.mounts else f"{t}: {self.mounts[t]['why']}")
                elif t in e["exts"]:
                    res["already"].append(t)
                else:
                    free, _ = self.usage(t)
                    if free is not None and free < size + RESERVE:
                        res["errors"].append(f"{t} has {size_h(free)} free, {size_h(size)} + 1G reserve needed")
                    else:
                        targets.append(t)
        else:
            want = max(1, e["want"] - e["domains"])
            one_loc = e["status"] == "1LOC"  # enough devices: the copy it lacks is one at another location
            targets = self.pick_targets(e, want, size, other_location=one_loc)
            if not targets:
                res["need"] = self.offline_targets(e, size, other_location=one_loc)[:3]
                where = f"at another location than {', '.join(e['locations'])}" if one_loc else "on another device"
                res["errors"].append(f"no mounted extent {where} has room for it" +
                                     (": plug in " + " or ".join(res["need"]) if res["need"] else ""))
        t0, done, last = time.time(), 0, 0.0
        total = size * len(targets)

        def tick(nb):
            nonlocal done, last
            done += nb
            if progress and time.time() - last > 0.4:
                last = time.time()
                progress({"what": "copy", "done": done, "total": total, "file": e["name"], "secs": time.time() - t0})
        for t in targets:
            ok = False
            for src in srcs:
                rel = src["path"] if not src["path"].startswith(ATTIC + "/") else (e["names"][0] if e["names"] else src["path"])
                dst = os.path.join(self.need(t), rel)
                try:
                    if os.path.exists(dst):
                        if hash_file(dst, cancel) == sha:
                            st = os.stat(dst)
                            with self.lock:
                                self.cat.append([self.cat.event("hash", loc=f"{t}/{rel}", sha=sha, size=st.st_size,
                                                                mtime=int(st.st_mtime))])
                            res["already"].append(t)
                            ok = True
                            break
                        mv = self._to_attic(t, rel, "another version was in the way of a copy", cancel)
                        if mv:
                            res["moved"].append(f"{t}/{rel} → {mv['to']}")
                    spath = os.path.join(self.mounts[src["ext"]]["mount"], src["path"])
                    got, sz, mt = self.copy_verified(spath, dst, sha, cancel, tick)
                    with self.lock:
                        self.cat.append([self.cat.event("copy", loc=f"{t}/{rel}", sha=got, size=sz, mtime=mt,
                                                        **{"from": src["loc"]})])
                    res["copied"].append(f"{t}/{rel}")
                    ok = True
                    break
                except Cancelled:
                    raise
                except PedrError as ex:
                    res["errors"].append(str(ex))
                    if "source" in str(ex):  # the source itself is bad: record what it holds now, try the next one
                        self.verify([src["loc"]], cancel)
                        continue
                    break
                except OSError as ex:
                    res["errors"].append(f"{t}/{rel}: {ex}")
                    break
            if ok:
                self.note_usage(t)
                self.sync_extent(t)
        return res

    def repair(self, sha: str, cancel=None, progress=None) -> dict:
        e = self.entry(sha)
        res = {"sha": sha, "repaired": [], "errors": [], "need": []}
        if not e["corrupt"]:
            res["errors"].append("no corrupt replica is known (verify first)")
            return res
        srcs = [r for r in self.sources(e) if r["state"] in ("ok", "stale")] or self.sources(e)
        if not srcs:
            res["need"] = sorted(e["exts"])
            res["errors"].append("no good copy is mounted" + (": plug in " + ", ".join(res["need"]) if res["need"] else ""))
            return res
        for loc in sorted(e["corrupt"]):
            ext, rel = loc_split(loc)
            if not self.usable(ext):
                res["need"].append(ext)
                res["errors"].append(f"{loc}: {ext} is not mounted")
                continue
            try:
                self._to_attic(ext, rel, "quarantined: corrupt", cancel)
                for src in srcs:
                    try:
                        got, sz, mt = self.copy_verified(os.path.join(self.mounts[src["ext"]]["mount"], src["path"]),
                                                         os.path.join(self.need(ext), rel), sha, cancel)
                        with self.lock:
                            self.cat.append([self.cat.event("copy", loc=loc, sha=got, size=sz, mtime=mt,
                                                            **{"from": src["loc"]})])
                        res["repaired"].append(loc)
                        break
                    except PedrError as ex:
                        res["errors"].append(str(ex))
                        if "source" in str(ex):
                            self.verify([src["loc"]], cancel)
                            continue
                        break
            except Cancelled:
                raise
            except OSError as ex:
                res["errors"].append(f"{loc}: {ex}")
            self.sync_extent(ext)
        return res

    def fetch(self, sha: str, dest: Optional[str] = None, unpack: bool = False, cancel=None, progress=None) -> dict:
        """A verified copy into the volume cache (.cache/volume/<path>), then optionally decrypted/extracted like the
        legacy `read`. A different file already there is renamed aside, never overwritten."""
        e = self.entry(sha)
        srcs = self.sources(e)
        if not srcs:
            raise PedrError("no mounted extent holds it" + (": plug in " + ", ".join(sorted(e["exts"])) if e["exts"] else ""))
        rel = next((n for n in e["names"] if not n.startswith(ATTIC)), e["names"][0])
        dest = dest or os.path.join(self.volume, rel)
        res = {"dest": dest, "from": None, "aside": None, "unpacked": None, "errors": []}
        if os.path.exists(dest):
            if hash_file(dest, cancel, nocache=False) == sha:
                res["from"] = "already there"
                return self._unpack(res, dest) if unpack else res
            aside = f"{dest}.pedr-{utc_now().replace(':', '')}"
            os.replace(dest, aside)
            res["aside"] = aside
        for src in srcs:
            try:
                self.copy_verified(os.path.join(self.mounts[src["ext"]]["mount"], src["path"]), dest, sha, cancel)
                res["from"] = src["loc"]
                break
            except PedrError as ex:
                res["errors"].append(str(ex))
                self.verify([src["loc"]], cancel)
        if not res["from"]:
            raise PedrError("; ".join(res["errors"]) or "no copy could be read")
        return self._unpack(res, dest) if unpack else res

    def _unpack(self, res: dict, dest: str) -> dict:
        import tarfile
        path = dest
        if path.endswith(".gpg"):
            out = path[:-4]
            gpg = shutil.which("gpg2") or shutil.which("gpg")
            if not gpg:
                res["errors"].append("gpg not found: left encrypted")
                return res
            r = subprocess.run([gpg, "--batch", "--yes", "--decrypt", "-o", out, path], capture_output=True, text=True)
            if r.returncode != 0:
                res["errors"].append("gpg: " + clip(r.stderr, 300))
                return res
            path = out
        try:
            if tarfile.is_tarfile(path):
                with tarfile.open(path) as tf:
                    names = tf.getnames()
                    if any(n.endswith(".properd/pedrive.yaml") for n in names):
                        base = os.path.dirname(path)
                        for mem in tf.getmembers():
                            target = os.path.abspath(os.path.join(base, mem.name))
                            if not target.startswith(os.path.abspath(base) + os.sep):
                                raise PedrError(f"unsafe path in the bundle: {mem.name}")
                        if sys.version_info >= (3, 12):
                            tf.extractall(base, filter="data")
                        else:
                            tf.extractall(base)
                        res["unpacked"] = base
        except (OSError, tarfile.TarError) as ex:
            res["errors"].append(f"extract: {ex}")
        return res

    # ----- put: the improved write
    # ----- the volume cache: folders with a .properd/pedrive.yaml (bundle: true / manifest: true)
    BOOKKEEPING = (".properd/changelog", ".properd/manifest.yaml")

    def _source_files(self, src: str) -> List[Tuple[str, str]]:
        """(rel, path) of a folder's files, without pedrive's own bookkeeping (changelog, manifest)."""
        out = []
        for dp, dns, fns in os.walk(src):
            dns.sort()
            for fn in sorted(fns):
                path = os.path.join(dp, fn)
                rel = os.path.relpath(path, src).replace(os.sep, "/")
                if rel in self.BOOKKEEPING or fn.endswith(PART):
                    continue
                out.append((rel, path))
        return out

    @staticmethod
    def _stamp(files: List[Tuple[str, str]]) -> list:
        n = size = newest = 0
        for _, path in files:
            try:
                st = os.stat(path)
            except OSError:
                continue
            n, size, newest = n + 1, size + st.st_size, max(newest, int(st.st_mtime))
        return [n, size, newest]

    def _puts(self) -> dict:
        try:
            with open(os.path.join(self.dir, "puts.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_puts(self, d: dict):
        atomic_write(os.path.join(self.dir, "puts.json"), json.dumps(d, indent=1, sort_keys=True, ensure_ascii=False) + "\n")

    def volume_items(self) -> List[dict]:
        """The folders of the volume a sync stores: those with .properd/pedrive.yaml saying bundle: true or
        manifest: true (as the legacy write wants), with their state since the last put: new · changed · synced."""
        out = []
        puts = self._puts()
        if not os.path.isdir(self.volume):
            return out
        for dp, dns, _fns in os.walk(self.volume):
            rel = os.path.relpath(dp, self.volume).replace(os.sep, "/")
            dns[:] = sorted(d for d in dns if not d.startswith("."))
            pcfg = os.path.join(dp, ".properd", "pedrive.yaml")
            if rel != "." and os.path.isfile(pcfg):
                try:
                    cfg = parse_kv(open(pcfg, encoding="utf-8").read())
                except OSError:
                    cfg = {}
                mode = "bundle" if cfg.get("bundle") is True else "tree" if cfg.get("manifest") is True else None
                if mode:
                    prev = puts.get(rel)
                    stamp = self._stamp(self._source_files(dp))
                    state = "new" if not prev else "synced" if prev.get("stamp") == stamp else "changed"
                    out.append({"path": rel, "mode": mode, "files": stamp[0], "bytes": stamp[1], "state": state,
                                "at": (prev or {}).get("at"), "outputs": (prev or {}).get("outputs") or {},
                                "copies": cfg.get("copies")})
                    dns[:] = []  # an item: what is below belongs to it
                    continue
            if rel.count("/") >= 4:
                dns[:] = []
        return out

    def sync_volume(self, cancel=None, progress=None) -> List[Tuple[str, dict]]:
        out = []
        for it in self.volume_items():
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            try:
                out.append((it["path"], self.put(it["path"], cancel=cancel, progress=progress)))
            except PedrError as e:
                out.append((it["path"], {"error": str(e)}))
        return out

    def _top_up(self, sub: str, prev: dict, n: int, to: Optional[List[str]], cancel, progress) -> Optional[dict]:
        """An unchanged folder: no rebuild, no changelog line — only the copies its outputs still lack.
        None when an output has no copy left anywhere (then it is built again)."""
        outs = prev.get("outputs") or {}
        ents = {rel: self.entry(sha) for rel, sha in outs.items()}
        if not outs or any(not e["reps"] for e in ents.values()):
            return None
        res = {"mode": prev.get("mode"), "unchanged": True, "files": len(outs), "bytes": 0, "targets": [],
               "copied": 0, "same": 0, "moved": [], "errors": [], "want": n, "extra": [], "need": []}
        one_loc = 0
        for rel, e in ents.items():
            res["bytes"] += int(e["size"] or 0)
            if not to and e["status"] == "1LOC" and e["domains"] >= max(n, e["want"]):
                if not self.pick_targets(e, 1, int(e["size"] or 0), other_location=True):
                    one_loc += 1  # nothing mounted at another location: nothing to do now
                    res["same"] += 1
                    continue
            elif (to and all(t in e["exts"] for t in to)) or (not to and e["domains"] >= max(n, e["want"])):
                res["same"] += 1
                continue
            r = self.replicate(e["sha"], [t for t in to if t not in e["exts"]] if to else None, cancel, progress)
            res["copied"] += len(r["copied"])
            res["targets"] = sorted(set(res["targets"]) | {loc_split(c)[0] for c in r["copied"]})
            res["moved"] += r["moved"]
            res["errors"] += r["errors"]
            res["need"] = sorted(set(res["need"]) | set(r["need"]))
            if not r["copied"]:
                res["same"] += 1
        if one_loc:
            res["extra"].append(f"{one_loc} file{'s' if one_loc > 1 else ''} kept at one location only (1LOC): no "
                                "extent of another location is mounted")
        res["shas"] = dict(outs)
        return res

    def put(self, subpath: str, copies: Optional[int] = None, to: Optional[List[str]] = None, cancel=None,
            progress: Optional[Callable[[dict], None]] = None, force: bool = False) -> dict:
        """Store a folder of the volume cache (or a file) on extents of distinct devices, verified. The folder's
        .properd/pedrive.yaml decides the mode as for the legacy write: bundle: true (one .tar.xz, .gpg with
        encrypt: <key>) or a tree of files; copies: N sets the copies wanted. A folder unchanged since its last
        put is not built again: its outputs only get the copies they lack (force: build anyway)."""
        sub = subpath.strip().strip("/")
        src = sub if os.path.isabs(subpath) else os.path.join(self.volume, sub)
        if os.path.isabs(subpath):
            sub = os.path.basename(src.rstrip("/"))
        if not os.path.exists(src):
            raise PedrError(f"{tilde(src)} does not exist")
        cfg = {}
        pcfg = os.path.join(src, ".properd", "pedrive.yaml")
        if os.path.isfile(pcfg):
            cfg = parse_kv(open(pcfg, encoding="utf-8").read())
        n = int(copies or cfg.get("copies") or self.default_want())
        tmpdir = None
        files: List[Tuple[str, str]] = []  # (rel on the extent, local path)
        mode = ("bundle" if cfg.get("bundle") is True else "tree") if os.path.isdir(src) else "file"
        # what the folder holds now (its fingerprint), against the last put of it
        src_files = self._source_files(src) if os.path.isdir(src) else [(os.path.basename(src), src)]
        stamp = self._stamp(src_files)
        t0, last = time.time(), 0.0
        targets: List[str] = []
        phase = {"what": "hash", "done": 0, "total": stamp[1]}

        def tick(nb, what="hash"):
            nonlocal last
            if phase["what"] != what:
                phase.update(what=what, done=0, total=max(1, phase.get("copy_total") or 1))
            phase["done"] += nb
            if progress and time.time() - last > 0.4:
                last = time.time()
                progress(dict(phase, secs=time.time() - t0))
        src_sha = {path: hash_file(path, cancel, tick, nocache=False) for _, path in src_files}
        digest = hashlib.sha256("".join(f"{r}\0{src_sha[path]}\n" for r, path in src_files).encode()).hexdigest()
        puts = self._puts()
        prev = puts.get(sub)
        if prev and prev.get("digest") == digest and prev.get("mode") == mode and not force:
            res = self._top_up(sub, prev, n, to, cancel, progress)
            if res is not None:
                prev.update(stamp=stamp, checked=utc_now())
                puts[sub] = prev
                self._save_puts(puts)
                return res
        try:
            if os.path.isdir(src):
                with open(os.path.join(src, ".properd", "changelog") if os.path.isdir(os.path.join(src, ".properd"))
                          else os.devnull, "a", encoding="utf-8", newline="\n") as f:
                    f.write(f"{utc_now()}  {self.host}\n")
                if cfg.get("bundle") is True:
                    mode = "bundle"
                    import tarfile
                    tmpdir = tempfile.mkdtemp(prefix=".pedr-put-", dir=os.path.dirname(src))
                    name = os.path.basename(src.rstrip("/")) + ".tar.xz"
                    tpath = os.path.join(tmpdir, name)
                    with tarfile.open(tpath, "w:xz") as tf:
                        tf.add(src, arcname=os.path.basename(src.rstrip("/")))
                    key = str(cfg.get("encrypt") or "")
                    if re.match(r"^[A-Za-z0-9]+$", key):
                        gpg = shutil.which("gpg2") or shutil.which("gpg")
                        if not gpg:
                            raise PedrError("encrypt: is set but gpg is not installed")
                        r = subprocess.run([gpg, "--batch", "--yes", "--trust-model", "always", "--encrypt",
                                            "--recipient", key, tpath], capture_output=True, text=True)
                        if r.returncode != 0:
                            raise PedrError("gpg: " + clip(r.stderr, 300))
                        os.remove(tpath)
                        tpath += ".gpg"
                        name += ".gpg"
                    parent = os.path.dirname(sub)
                    files.append(((parent + "/" if parent else "") + name, tpath))
                else:
                    mode = "tree"
                    for dp, dns, fns in os.walk(src):
                        dns.sort()
                        for fn in sorted(fns):
                            p = os.path.join(dp, fn)
                            r = os.path.relpath(p, src).replace(os.sep, "/")
                            if r == ".properd/manifest.yaml" or fn.endswith(PART):
                                continue
                            files.append((f"{sub}/{r}", p))
            else:
                files.append((sub, src))
            total = sum(os.path.getsize(p) for _, p in files)
            # what every copy must read back as (the sources hashed above, the changelog and a bundle now)
            shas = {rel: src_sha.get(p) or hash_file(p, cancel, tick, nocache=False) for rel, p in files}
            fake = {"exts": set(), "domain_set": set()}
            if to:
                targets = []
                for t in to:
                    if not self.usable(t):
                        raise PedrError(f"{t} is not mounted" if t not in self.mounts else f"{t}: {self.mounts[t]['why']}")
                    targets.append(t)
            else:  # the drives that hold this folder already come first: a sync does not scatter it
                held: Dict[str, int] = {}
                outs = {rel for rel, _ in files}
                for loc, st in self.cat.locs.items():
                    ext, rel = loc_split(loc)
                    if st.get("sha") and (rel in outs or rel.startswith(sub + "/")):
                        held[ext] = held.get(ext, 0) + 1
                targets = self.pick_targets(fake, n, total, prefer=held)
            res = {"mode": mode, "files": len(files), "bytes": total, "targets": targets, "copied": 0, "same": 0,
                   "moved": [], "errors": [], "want": n, "extra": [], "need": []}
            if len(targets) < n and not to:
                fake2 = {"exts": set(targets), "domain_set": {self.domain(t) for t in targets}}
                res["need"] = self.offline_targets(fake2, total)[: n - len(targets)]
            if not targets:
                raise PedrError("no mounted extent has room for it" + (": plug in " + ", ".join(res["need"]) if res["need"] else ""))
            phase["copy_total"] = total * len(targets)
            for t in targets:
                root = self.mounts[t]["mount"]
                evs = []
                for rel, p in files:
                    try:
                        dst = os.path.join(self.need(t), rel)
                        if os.path.exists(dst):
                            st = os.stat(dst)
                            s = self.cat.locs.get(f"{t}/{rel}") or {}
                            known = s.get("sha") if (s.get("how") in ("hash", "copy") and s.get("size") == st.st_size
                                                     and same_mtime(s.get("mtime"), st.st_mtime)) else None
                            if (known or hash_file(dst, cancel)) == shas[rel]:
                                evs.append(self.cat.event("hash", loc=f"{t}/{rel}", sha=shas[rel], size=st.st_size,
                                                          mtime=int(st.st_mtime)))
                                res["same"] += 1
                                continue
                            if rel.endswith(".properd/changelog"):  # append-only: the old one is a prefix
                                os.remove(dst)
                                mv = None
                            else:
                                mv = self._to_attic(t, rel, "an older version, put aside by put", cancel)
                            if mv:
                                res["moved"].append(f"{t}/{rel}")
                        got, sz, mt = self.copy_verified(p, dst, shas[rel], cancel, lambda nb: tick(nb, "copy"))
                        evs.append(self.cat.event("copy", loc=f"{t}/{rel}", sha=got, size=sz, mtime=mt))
                        res["copied"] += 1
                    except Cancelled:
                        raise
                    except (PedrError, OSError) as ex:
                        res["errors"].append(f"{t}/{rel}: {ex}")
                    if len(evs) >= 50:
                        with self.lock:
                            self.cat.append(evs)
                        evs = []
                with self.lock:
                    self.cat.append(evs)
                if mode == "tree" and self.still_there(t):
                    man = "".join(f"{shas[rel]}: " + json.dumps({"pfi": [f"{t}/{rel}"]}, ensure_ascii=False,
                                                               separators=(",", ":")) + "\n" for rel, _ in files)
                    try:
                        atomic_write(os.path.join(root, sub, ".properd", "manifest.yaml"), man)
                    except OSError as ex:
                        res["errors"].append(f"{t}: manifest: {ex}")
                    there = set()
                    for dp, _dns, fns in os.walk(os.path.join(root, sub)):
                        for fn in fns:
                            there.add(os.path.relpath(os.path.join(dp, fn), root).replace(os.sep, "/"))
                    gone = sorted(x for x in there - {r for r, _ in files}
                                  if not x.endswith(".properd/manifest.yaml") and not x.endswith(PART))
                    if gone:
                        res["extra"].append(f"{t}: {len(gone)} file(s) no longer in the source, kept: " +
                                            ", ".join(gone[:3]) + (" …" if len(gone) > 3 else ""))
                self.note_usage(t)
                self.sync_extent(t)
            if n != self.default_want():
                with self.lock:
                    self.cat.append([self.cat.event("want", sha=s, n=n, policy=True) for s in sorted(set(shas.values()))])
            res["shas"] = shas
            puts[sub] = {"digest": digest, "mode": mode, "stamp": stamp, "outputs": shas, "at": utc_now(),
                         "targets": targets}
            self._save_puts(puts)
            return res
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    # ----- identity, notes, wants, forget
    def adopt(self, label: str, force: bool = False) -> str:
        m = self.mounts.get(label)
        if not m or not os.path.isdir(m["mount"]):
            raise PedrError(f"{label} is not mounted")
        if len(m.get("others") or []) and not force:
            raise PedrError(m["why"])
        mk = dict(m["marker"] or {})
        cid = self.conf.get(label).get("id")
        if mk.get("id") and cid and mk["id"] != cid and not force:
            raise PedrError(m["why"] + ". If it IS the same drive: adopt --force (extents.yaml takes the drive's id)")
        if mk.get("id") and mk.get("label") and mk["label"] != label:
            mk["label"] = label
            atomic_write(os.path.join(m["mount"], MARKER), "".join(f"{k}: {v}\n" for k, v in mk.items()))
            self.conf.update(label, id=mk["id"])
            text = f"{label}: its .pedrive now says {label} (id {mk['id']} kept)"
        elif mk.get("id"):
            self.conf.update(label, id=mk["id"])
            text = f"{label}: id {mk['id']} kept"
        else:
            mk.update(id=str(uuid.uuid4()), label=label, born=utc_now(), wid=self.wid)
            body = "".join(f"{k}: {mk[k]}\n" for k in ("id", "label", "born", "wid"))
            atomic_write(os.path.join(m["mount"], MARKER), body)
            self.conf.update(label, id=mk["id"])
            text = f"{label}: id {mk['id']} written into {MARKER} and extents.yaml"
        with self.lock:
            self.cat.append([self.cat.event("extent", label=label, id=mk["id"], device=self.conf.get(label).get("device"))])
        self.refresh_mounts()
        return text

    def enroll(self, label: str) -> str:
        if not self.conf.enroll(label):
            return f"{label} is in extents.yaml already"
        return f"{label}: its line is in extents.yaml now"

    def set_conf(self, label: str, key: str, value: str) -> str:
        self.conf.update(label, **{key: (value or None)})
        with self.lock:
            self.cat.append([self.cat.event("extent", label=label, **{key: value or ""})])
        return f"{label}: {key} = {value or '(cleared)'}"

    def note(self, sha: str, text: str):
        with self.lock:
            self.cat.append([self.cat.event("note", sha=sha, text=text)])

    def want(self, sha: str, n: int):
        with self.lock:
            self.cat.append([self.cat.event("want", sha=sha, n=int(n), you=True)])

    def forget(self, loc: str):
        with self.lock:
            self.cat.append([self.cat.event("forget", loc=loc)])

    # ----- the legacy index
    def pfi_text(self) -> str:
        lines = []
        for sha in sorted(self.cat.by_sha):
            locs = sorted(self.cat.by_sha[sha])
            if not locs:
                continue
            date = str(int(epoch_of(self.cat.first.get(sha)) or time.time()))
            lines.append(f"{sha}: " + json.dumps({"pfi": locs, "date": date}, ensure_ascii=False, separators=(",", ":")))
        return "\n".join(lines) + ("\n" if lines else "")

    def live_locs(self, sha: str) -> List[str]:
        return sorted(l for l in self.cat.by_sha.get(sha, ()) if not self.cat.locs[l].get("bad_of"))

    def pfi_sync(self, path: Optional[str] = None) -> Tuple[bool, int, int]:
        """Keep pfi.yson.yaml telling where the copies are, as the legacy write did: a line whose locations differ
        from what pedr knows gets the locations of its live replicas (its other keys stay; lines pedr has nothing
        live for, and every other line, stay byte-identical); entries the file lacks are appended. Backup first.
        -> (written, lines updated, lines added)"""
        path = path or self.legacy
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        seen, out, updated = set(), [], 0
        for line in lines:
            m = re.match(r"^\s*([0-9a-fA-F]{64})\s*:\s*(\{.*\})\s*$", line)
            sha = m.group(1).lower() if m else None
            if not m or sha in seen:
                out.append(line)
                continue
            seen.add(sha)
            live = self.live_locs(sha)
            v = parse_flow(m.group(2))
            old = [x for x in (v.get("pfi") or []) if isinstance(x, str)]
            if not live or set(old) == set(live):
                out.append(line)
                continue
            v["pfi"] = live
            v.setdefault("date", str(int(epoch_of(self.cat.first.get(sha)) or time.time())))
            out.append(f"{m.group(1)}: " + json.dumps(v, ensure_ascii=False, separators=(",", ":")))
            updated += 1
        added = 0
        for sha in sorted(set(self.all_shas()) - seen, key=lambda x: (self.cat.first.get(x) or "", x)):
            live = self.live_locs(sha)
            if live:
                date = str(int(epoch_of(self.cat.first.get(sha)) or time.time()))
                out.append(f"{sha}: " + json.dumps({"pfi": live, "date": date}, ensure_ascii=False, separators=(",", ":")))
                added += 1
        if not updated and not added:
            return False, 0, 0
        atomic_write(path, "\n".join(out) + "\n", self.bak)
        st = os.stat(path)  # pedr's own write is no news for the import
        imp = self._imports()
        imp[f"{self.host}:{os.path.abspath(path)}"] = [st.st_size, int(st.st_mtime)]
        self._save_imports(imp)
        return True, updated, added

    def export_pfi(self, path: Optional[str] = None) -> str:
        path = path or self.legacy
        atomic_write(path, self.pfi_text(), self.bak)
        return path

    def import_pfi(self, path: Optional[str] = None, force: bool = False) -> int:
        path = path or self.legacy
        try:
            st = os.stat(path)
        except OSError:
            return 0
        imp = self._imports()
        key = f"{self.host}:{os.path.abspath(path)}"
        if not force and imp.get(key) == [st.st_size, int(st.st_mtime)]:
            return 0
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        evs = []
        for sha, locs, date in parse_pfi(text):
            for loc in locs:
                if (loc, sha) in self.cat.claimed or not LOC_RE.match(loc) or \
                        (self.cat.locs.get(loc) or {}).get("sha") == sha:
                    continue
                e = self.cat.event("claim", loc=loc, sha=sha, src=os.path.basename(path))
                if date:
                    e["at"] = iso(date)
                else:
                    e["undated"] = True
                evs.append(e)
        if evs:
            with self.lock:
                self.cat.append(evs)
                self.cat.load()  # dated claims go in their time order among the other events
        imp[key] = [st.st_size, int(st.st_mtime)]
        self._save_imports(imp)
        return len(evs)

    # ----- reports
    def counts(self, ents: Optional[List[dict]] = None) -> dict:
        c = {k: 0 for k in STATUS_ORDER}
        for e in (ents if ents is not None else self.entries()):
            c[e["status"]] += 1
        return c

    def plan(self) -> dict:
        """What can be done now with the mounted extents, and which extents to plug in for the rest."""
        now = {"verify": [], "replicate": [], "repair": []}
        plug: Dict[str, List[str]] = {}
        lost = []
        for e in self.entries():
            st = e["status"]
            mounted_src = [r for r in e["reps"] if r["mounted"]]
            if st != "OLD" and any(r["mounted"] for r in e["reps"] if r["loc"] in e["unverified"]):
                now["verify"].append(e["sha"])  # a mounted copy pedr never hashed (or not for --stale-days)
            if st in ("OK", "MVER"):
                continue
            if st == "BAD":
                bad_ext = {loc_split(l)[0] for l in e["corrupt"]}
                if mounted_src and all(self.usable(x) for x in bad_ext):
                    now["repair"].append(e["sha"])
                else:
                    for x in bad_ext | ({r["ext"] for r in e["reps"]} if not mounted_src else set()):
                        if not self.usable(x):
                            plug.setdefault(x, []).append(e["sha"])
            elif st == "LOST":
                lost.append(e["sha"])
            if st in ("UNDER", "1LOC"):
                size = int(e["size"] or 0)
                one_loc = st == "1LOC"
                if mounted_src and self.pick_targets(e, 1, size, other_location=one_loc):
                    now["replicate"].append(e["sha"])
                else:
                    if not mounted_src:
                        for x in sorted(e["exts"])[:1]:
                            plug.setdefault(x, []).append(e["sha"])
                    if not self.pick_targets(e, 1, size, other_location=one_loc):
                        for x in self.offline_targets(e, size, other_location=one_loc)[:1]:
                            plug.setdefault(x, []).append(e["sha"])
        pending = len(self.targets("pending"))
        return {"now": now, "plug": dict(sorted(plug.items(), key=lambda kv: -len(kv[1]))), "lost": lost,
                "pending": pending}


# ---------------------------------------------------------------- parsing the legacy index format
def parse_pfi(text: str):
    """<sha256>: {"pfi": ["EXT/path", ..], "date": "<epoch>"} lines (JSON, or the YAML flow style of distum)."""
    for line in text.splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s*:\s*(\{.*\})\s*$", line)
        if not m:
            continue
        v = parse_flow(m.group(2))
        locs = [str(x) for x in (v.get("pfi") or []) if isinstance(x, str)]
        date = v.get("date")
        try:
            date = float(date) if date not in (None, "") else None
        except (TypeError, ValueError):
            date = None
        yield m.group(1).lower(), locs, date


# ---------------------------------------------------------------- shell
def _print_entry(p: Pedr, sha: str):
    e = p.entry(sha)
    print(f"{e['status']}  {sha}  {size_h(e['size'])}  copies {e['domains']}/{e['want']} devices "
          f"{'(' + ', '.join(e['flags']) + ')' if e['flags'] else ''}")
    for n in e["names"][:5]:
        print(f"  name     {n}")
    if e["note"]:
        print(f"  note     {e['note']}")
    for r in e["reps"]:
        v = f"verified {when(r['verified'])}" if r["verified"] else f"claimed by {r.get('src') or '?'}"
        print(f"  {r['state']:<6s} {r['loc']}  [{r['domain']}{' @' + r['location'] if r['location'] else ''}] "
              f"{'mounted' if r['mounted'] else 'offline'} · {v}")
    for l, i in sorted(e["lost"].items()):
        print(f"  {i['why']:<6s} {l} {when(i['at'])}" + (f" → {i['now'][:12]}" if i.get("now") else ""))
    for at, t in e["hist"][-12:]:
        print(f"  {when(at)}  {t}")


def _progress(d: dict):
    if d.get("total"):
        sys.stderr.write(f"\r{d['what']} {100 * d['done'] / max(1, d['total']):5.1f}% {size_h(d['done'])}/"
                         f"{size_h(d['total'])}   ")
    else:
        sys.stderr.write(f"\r{d['what']} {d.get('files', '')} files   ")
    sys.stderr.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description="pedr: pedrive's redundancy manager (engine of vimpage_pedr)")
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--home")
    ap.add_argument("--memory")
    ap.add_argument("--mount", action="append", default=[], help="LABEL=PATH (repeat); extents are otherwise "
                    "found only in $PEDR_XBASE/DATUM_XXXX")
    ap.add_argument("--pfi", help="the index pedr reads and keeps (default: <home>/pfi.yson.yaml)")
    ap.add_argument("--copies", type=int)
    ap.add_argument("--status", default="")
    ap.add_argument("--ext", default="")
    ap.add_argument("--to", default="")
    ap.add_argument("--gb", type=float, default=0)
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--unpack", action="store_true")
    a = ap.parse_args(argv)
    mounts = dict(x.split("=", 1) for x in a.mount if "=" in x)
    p = Pedr(a.home, a.memory, mounts=mounts, copies=a.copies, pfi=a.pfi)
    if p.import_pfi():
        p.cat.load()
    cmd, args = a.cmd, a.args
    to = [t for t in a.to.split(",") if t] or None
    try:
        if cmd == "status":
            c = p.counts()
            print(f"pedrive {tilde(p.home)} · wid {p.wid} · catalog {tilde(p.dir)} ({p.cat.n_events} events)")
            print("entries: " + " · ".join(f"{k} {v}" for k, v in c.items()) + f" · want {p.default_want()} copies")
            print(f"mounted: {', '.join(sorted(p.mounts)) or 'none'} · pending hashes: {len(p.targets('pending'))}")
        elif cmd in ("extents", "mounts"):
            for l in p.labels():
                i = p.ext_info(l)
                if cmd == "mounts" and not i["mounted"]:
                    continue
                print(f"{l}  {'ON ' + i['mount'] if i['mounted'] else 'off'}  free {size_h(i['free'])} used "
                      f"{size_h(i['used'])}  files {i['files']} pending {i['pending']}  device {i['device'] or '-'}"
                      f"  location {i['location'] or '-'}  {i['why']}")
        elif cmd == "entries":
            for e in p.entries(" ".join(args), a.status, a.ext, a.limit):
                print(f"{e['status']:<5s} {e['domains']}/{e['want']}  {e['sha'][:12]}  {e['name']}")
        elif cmd == "entry":
            _print_entry(p, p.one(" ".join(args)))
        elif cmd == "history":
            if args:
                _print_entry(p, p.one(" ".join(args)))
            else:
                for f in p.cat.journals():
                    print(f"{tilde(f)}  {os.path.getsize(f)} bytes")
        elif cmd == "plan":
            pl = p.plan()
            for k, v in pl["now"].items():
                if v:
                    print(f"now: {k} {len(v)}: " + ", ".join(s[:12] for s in v[:8]))
            for x, v in pl["plug"].items():
                print(f"plug in {x}: unblocks {len(v)}")
            if pl["lost"]:
                print(f"lost: {len(pl['lost'])}")
            print(f"pending hashes: {pl['pending']}")
        elif cmd == "scan":
            for l in (args or sorted(p.mounts)):
                print(json.dumps(p.scan(l, progress=_progress), ensure_ascii=False))
        elif cmd == "verify":
            r = p.verify(p.targets(" ".join(args) or "pending"), progress=_progress)
            print("\n" + json.dumps(r, ensure_ascii=False))
        elif cmd == "scrub":
            r = p.verify(p.scrub_targets(args[0] if args else ""), progress=_progress, max_bytes=a.gb * (1 << 30),
                         max_secs=a.minutes * 60)
            print("\n" + json.dumps(r, ensure_ascii=False))
        elif cmd == "replicate":
            print(json.dumps(p.replicate(p.one(" ".join(args)), to, progress=_progress), ensure_ascii=False))
        elif cmd == "repair":
            print(json.dumps(p.repair(p.one(" ".join(args))), ensure_ascii=False))
        elif cmd == "put":
            r = p.put(args[0], a.copies, to, progress=_progress, force=a.force)
            r.pop("shas", None)
            print("\n" + json.dumps(r, ensure_ascii=False))
        elif cmd == "sync":
            for path, r in p.sync_volume(progress=_progress):
                r.pop("shas", None)
                print("\n" + path + " " + json.dumps(r, ensure_ascii=False))
        elif cmd == "volume":
            print(f"volume {tilde(p.volume)}")
            for it in p.volume_items():
                print(f"  {it['state']:<8s} {it['mode']:<6s} {it['path']}  {it['files']} files {size_h(it['bytes'])}"
                      + (f"  last put {when(it['at'])}" if it["at"] else ""))
        elif cmd == "pfi":
            w, u, n = p.pfi_sync()
            print(f"{tilde(p.legacy)}: " + (f"{u} lines updated, {n} added" if w else "already up to date"))
        elif cmd == "enroll":
            print(p.enroll(args[0]))
        elif cmd == "fetch":
            print(json.dumps(p.fetch(p.one(" ".join(args)), unpack=a.unpack), ensure_ascii=False))
        elif cmd == "adopt":
            print(p.adopt(args[0], a.force))
        elif cmd in ("device", "location", "site"):
            print(p.set_conf(args[0], "device" if cmd == "device" else "location", " ".join(args[1:])))
        elif cmd == "note":
            sha = p.one(args[0])
            p.note(sha, " ".join(args[1:]))
            print(f"noted on {sha[:12]}")
        elif cmd == "want":
            sha = "*" if args[0] == "*" else p.one(args[0])
            p.want(sha, int(args[1]))
            print(f"want {args[1]} for {sha[:12]}")
        elif cmd == "forget":
            p.forget(args[0])
            print(f"forgot {args[0]}")
        elif cmd == "import":
            print(f"{p.import_pfi(args[0] if args else None, force=True)} claims imported")
        elif cmd == "export":
            print(f"written {p.export_pfi(args[0] if args else None)}")
        else:
            ap.error(f"unknown command {cmd}")
    except PedrError as e:
        print(f"✘ {e}", file=sys.stderr)
        return 1
    except Cancelled:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
