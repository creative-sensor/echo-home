#!/usr/bin/env python
"""
pedr_fake: a test bed for pedr — fake source data in a volume cache, fake extents in an extent base, and a sample
pfi.yson.yaml saying what "earlier legacy writes" left on those extents, legacy problems included.

  python pedr_fake.py [--volume ~/tmp/pedrive-test] [--xbase ~/tmp/pedrive-xbase]
                      [--home ~/echo-home/agilite/pedrive] [--pfi <home>/pfi.yson.yaml] [--reset] [--force-pfi]
                      [--memory ~/echo-home/memory/pedr] [--no-locations]
  python pedr_fake.py rot <file>      flip one byte of a file, keep its size and mtime (silent corruption: verify
                                      it once first, rot it, verify again -> BAD)

Then point pedr at it (vimpage_pedr, or the shell) and sync the volume to the extents:
  let $PEDR_XBASE = expand('~/tmp/pedrive-xbase') · let $PEDRIVE_VOLUME = expand('~/tmp/pedrive-test') · pedr1 · ===p

THE VOLUME (what to store)                       THE EXTENTS (what earlier writes left)
  Pictures/2025-sea/   manifest  a b c (+ d new)   DATUM_TST1 fake-disk-A  2025-sea a b c · old-album v3 · letter
  Pictures/2026-trip/  manifest  photos, a 40M     DATUM_TST2 fake-disk-B  2025-sea a b c(≠) · old-album v2 · letter
                                 .mov, raw/        DATUM_TST3 fake-disk-C  scans
  Music/new-album/     bundle                      DATUM_TST4 fake-disk-C  scans (2nd partition of the same disk)
  Documents/notes/     manifest  copies: 3         DATUM_TSTX              no .pedrive: not an extent yet
  Documents/taxes-2025/ bundle
  scratch/             no pedrive.yaml: never synced
LOCATIONS: TST1, TST2 @HOME · TST3, TST4 @OFFICE — the fake drives are not in extents.yaml, so their "location" goes
where pedr keeps what extents.yaml does not list: <memory>/<wid>/extents.local.json (only DATUM_TST*, only when none is
set; --no-locations skips it). So 2025-sea and the letter (TST1 + TST2: two devices, one location) are 1LOC, the scans
(TST3 + TST4: one disk) 1DISK.
THE SAMPLE INDEX: old-album written 3 times in place (v1, v2 on TST1+TST2; v3 on TST1 only: TST2 was unplugged), so
v1 and v2 still claim paths that hold other bytes; 2025-sea from a manifest write (no dates); c.jpg differs on TST2;
Videos/clip.mp4 claimed on TST1 (gone) and on DATUM_TST5 (a drive that is never plugged in); scans on one disk twice.
Only folders holding the .pedr-fake stamp are ever deleted (--reset); an existing pfi.yson.yaml is replaced only when
it is a sample of this script (or with --force-pfi: the old one is kept beside it).
"""
import argparse
import hashlib
import io
import json
import os
import random
import shutil
import sys
import tarfile
import time
import uuid

STAMP = ".pedr-fake"
SAMPLE_HEAD = "# sample pfi.yson.yaml written by pedr_fake.py"
T2025 = 1748736000  # 2025-06-01 00:00Z: when the "earlier writes" happened


def utc(e=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(e if e is not None else time.time()))


def blob(seed: str, n: int) -> bytes:
    return random.Random(seed).randbytes(n)


def write(path: str, data: bytes, mtime: float = None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(path, (mtime, mtime))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tar_xz(name: str, files: dict, changelog: str, mtime: float) -> bytes:
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w:xz") as tf:
        for rel, data in sorted(dict(files, **{".properd/changelog": changelog.encode(),
                                                ".properd/pedrive.yaml": b"bundle: true\ncategory: music\n"}).items()):
            ti = tarfile.TarInfo(f"{name}/{rel}")
            ti.size, ti.mtime, ti.mode = len(data), int(mtime), 0o644
            tf.addfile(ti, io.BytesIO(data))
    return bio.getvalue()


def fresh(root: str, reset: bool):
    if os.path.isdir(root) and not os.listdir(root):  # an empty folder made for it: used as it is
        os.rmdir(root)
    if os.path.exists(root):
        if not os.path.exists(os.path.join(root, STAMP)):
            sys.exit(f"✘ {root} exists and is not a pedr_fake folder (no {STAMP}): left alone")
        if not reset:
            sys.exit(f"✘ {root} exists: --reset builds it again")
        shutil.rmtree(root)
    os.makedirs(root)
    with open(os.path.join(root, STAMP), "w") as f:
        f.write(f"made by pedr_fake.py {utc()}\n")


def build_volume(vol: str):
    def put(rel, data):
        write(os.path.join(vol, rel), data)
    put("Pictures/2025-sea/.properd/pedrive.yaml", b"manifest: true\ncategory: pictures\n")
    for n in "abc":
        put(f"Pictures/2025-sea/{n}.jpg", blob(f"sea-{n}", 180_000))
    put("Pictures/2025-sea/d.jpg", blob("sea-d", 150_000))  # new since the earlier write
    put("Pictures/2026-trip/.properd/pedrive.yaml", b"manifest: true\ncategory: pictures\n")
    put("Pictures/2026-trip/beach (1).jpg", blob("trip-beach", 220_000))
    put("Pictures/2026-trip/it's me.jpg", blob("trip-me", 160_000))
    put("Pictures/2026-trip/sunset.jpg", blob("trip-sunset", 240_000))
    put("Pictures/2026-trip/trip.mov", blob("trip-mov", 40_000_000))
    put("Pictures/2026-trip/raw/IMG_0001.CR3", blob("raw-1", 900_000))
    put("Pictures/2026-trip/raw/IMG_0002.CR3", blob("raw-2", 900_000))
    put("Music/new-album/.properd/pedrive.yaml", b"bundle: true\ncategory: music\n")
    put("Music/new-album/01 intro.flac", blob("flac-1", 1_200_000))
    put("Music/new-album/02 song.flac", blob("flac-2", 1_500_000))
    put("Music/new-album/cover.png", blob("cover", 300_000))
    put("Documents/notes/.properd/pedrive.yaml", b"manifest: true\ncategory: notes\ncopies: 3\n")
    put("Documents/notes/todo.md", b"# todo\n- plug DATUM_TST5 in\n- verify the scans\n")
    put("Documents/notes/ideas.txt", b"a drive that knows where its siblings are\n")
    put("Documents/notes/meeting 2026-11-30.md", b"# 2026-11-30\npedr test bed\n")
    put("Documents/taxes-2025/.properd/pedrive.yaml",
        b"bundle: true\ncategory: papers\n# encrypt: <gpg key id>   (pedr encrypts the bundle with gpg, as the legacy write)\n")
    put("Documents/taxes-2025/receipts.csv", b"date,amount\n2025-03-01,12.50\n2025-07-14,99.00\n")
    put("Documents/taxes-2025/return.pdf", blob("return", 250_000))
    put("scratch/notes.txt", b"no .properd/pedrive.yaml here: sync leaves this folder alone\n")


def build_extents(xb: str, wid: str) -> list:
    """The extents as the legacy scripts would have left them -> the sample index lines."""
    def marker(label, device):
        write(os.path.join(xb, label, ".pedrive"),
              f"id: {uuid.uuid5(uuid.NAMESPACE_URL, f'pedr-fake:{wid}:{label}')}\nlabel: {label}\nborn: {utc(T2025)}\n"
              f"wid: {wid}\ndevice: {device}\n".encode())  # the same id at every --reset: pedr knows the drive again
    for label, dev in (("DATUM_TST1", "fake-disk-A"), ("DATUM_TST2", "fake-disk-B"),
                       ("DATUM_TST3", "fake-disk-C"), ("DATUM_TST4", "fake-disk-C")):
        marker(label, dev)
    write(os.path.join(xb, "DATUM_TSTX", "stray.bin"), blob("stray", 10_000))  # no .pedrive
    index = []  # (sha, [locs], date | None)
    # 2025-sea: a manifest write to TST1 and TST2 (no dates in the index: merge.py drops them)
    sea = {n: blob(f"sea-{n}", 180_000) for n in "abc"}
    for label in ("DATUM_TST1", "DATUM_TST2"):
        base = os.path.join(xb, label, "Pictures/2025-sea")
        man = []
        for n, data in sea.items():
            write(os.path.join(base, f"{n}.jpg"), data, T2025)
            man.append(f"{sha(data)}: " + json.dumps({"pfi": [f"{label}/Pictures/2025-sea/{n}.jpg"]}, separators=(",", ":")))
        write(os.path.join(base, ".properd/pedrive.yaml"), b"manifest: true\ncategory: pictures\n", T2025)
        write(os.path.join(base, ".properd/changelog"), f"{utc(T2025)}  creativ-box\n".encode(), T2025)
        write(os.path.join(base, ".properd/manifest.yaml"), ("\n".join(man) + "\n").encode(), T2025)
    for n, data in sea.items():
        index.append((sha(data), [f"DATUM_TST1/Pictures/2025-sea/{n}.jpg", f"DATUM_TST2/Pictures/2025-sea/{n}.jpg"], None))
    # c.jpg on TST2 differs from what the index claims (a bit flipped since, mtime kept)
    c2 = bytearray(sea["c"])
    c2[90_000] ^= 0x10
    write(os.path.join(xb, "DATUM_TST2", "Pictures/2025-sea/c.jpg"), bytes(c2), T2025)
    # old-album: three bundle writes in place; the third one found TST2 unplugged
    files = {"01.flac": blob("old-1", 400_000), "02.flac": blob("old-2", 400_000)}
    log = ""
    versions = []
    for i, when in enumerate((T2025 - 90 * 86400, T2025 - 30 * 86400, T2025), 1):
        log += f"{utc(when)}  creativ-box\n"
        versions.append((tar_xz("old-album", files, log, when), when))
    (v1, t1), (v2, t2), (v3, t3) = versions
    write(os.path.join(xb, "DATUM_TST1", "Music/old-album.tar.xz"), v3, t3)
    write(os.path.join(xb, "DATUM_TST2", "Music/old-album.tar.xz"), v2, t2)
    index.append((sha(v1), ["DATUM_TST1/Music/old-album.tar.xz", "DATUM_TST2/Music/old-album.tar.xz"], t1))
    index.append((sha(v2), ["DATUM_TST1/Music/old-album.tar.xz", "DATUM_TST2/Music/old-album.tar.xz"], t2))
    index.append((sha(v3), ["DATUM_TST1/Music/old-album.tar.xz"], t3))
    # a letter on both
    letter = b"Dear archive,\nplease keep two copies of me.\n"
    for label in ("DATUM_TST1", "DATUM_TST2"):
        write(os.path.join(xb, label, "Documents/letter's draft.txt"), letter, T2025)
    index.append((sha(letter), ["DATUM_TST1/Documents/letter's draft.txt", "DATUM_TST2/Documents/letter's draft.txt"], T2025))
    # scans on two partitions of one disk
    for n in (1, 2):
        data = blob(f"scan-{n}", 500_000)
        for label in ("DATUM_TST3", "DATUM_TST4"):
            write(os.path.join(xb, label, f"Documents/scans/scan-00{n}.pdf"), data, T2025)
        index.append((sha(data), [f"DATUM_TST3/Documents/scans/scan-00{n}.pdf",
                                  f"DATUM_TST4/Documents/scans/scan-00{n}.pdf"], T2025))
    # a clip the index puts on TST1 (it is not there any more) and on TST5 (never plugged in here)
    index.append((sha(blob("clip", 3_000_000)), ["DATUM_TST1/Videos/clip.mp4", "DATUM_TST5/Videos/clip.mp4"], T2025))
    return index


def write_pfi(path: str, index: list, force: bool, xb: str, vol: str):
    if os.path.exists(path):
        head = open(path, encoding="utf-8", errors="replace").readline()
        if not head.startswith(SAMPLE_HEAD):
            if not force:
                print(f"  ✋ {path} exists and is not a sample: left alone (--force-pfi replaces it, keeping a copy)")
                return
            keep = f"{path}.before-pedr-fake-{utc().replace(':', '')}"
            shutil.copy2(path, keep)
            print(f"  the old index is kept as {keep}")
    lines = [f"{SAMPLE_HEAD} {utc()} for the test bed {xb} + {vol} (delete it when done)"]
    for h, locs, date in index:
        v = {"pfi": locs}
        if date:
            v["date"] = str(int(date))
        lines.append(f"{h}: " + json.dumps(v, ensure_ascii=False, separators=(",", ":")))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"  index    {path}: {len(index)} entries")


LOCATIONS = {"DATUM_TST1": "HOME", "DATUM_TST2": "HOME", "DATUM_TST3": "OFFICE", "DATUM_TST4": "OFFICE"}


def seed_locations(home: str, memory: str, wid: str):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pedr_core
    conf = pedr_core.ExtentsConf(os.path.join(home, ".properd", "extents.yaml"), None,
                                 os.path.join(memory, wid, "extents.local.json"))
    done = []
    for label, loc in LOCATIONS.items():
        if conf.known(label) or (conf.get(label).get("location") or conf.get(label).get("site")):
            continue  # a drive of your extents.yaml, or one you placed already: left alone
        conf.update(label, location=loc)
        done.append(f"{label} @{loc}")
    print(f"  places   {', '.join(done) or 'already set'}  ({os.path.join(memory, wid, 'extents.local.json')})")


def rot(path: str):
    st = os.stat(path)
    with open(path, "r+b") as f:
        f.seek(st.st_size // 2)
        b = f.read(1)
        f.seek(st.st_size // 2)
        f.write(bytes([b[0] ^ 0x01]))
    os.utime(path, (st.st_atime, st.st_mtime))
    print(f"rotted one byte of {path} (size and mtime unchanged)")


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "rot":
        return rot(sys.argv[2])
    ap = argparse.ArgumentParser(description="pedr_fake: a test bed for pedr")
    ap.add_argument("--volume", default="~/tmp/pedrive-test")
    ap.add_argument("--xbase", default="~/tmp/pedrive-xbase")
    ap.add_argument("--home", default="~/echo-home/agilite/pedrive")
    ap.add_argument("--pfi", default=None)
    ap.add_argument("--reset", action="store_true", help="build the volume and the extents again")
    ap.add_argument("--force-pfi", action="store_true", help="replace a pfi.yson.yaml that is not a sample")
    ap.add_argument("--memory", default=os.environ.get("PEDR_HOME") or "~/echo-home/memory/pedr")
    ap.add_argument("--no-locations", action="store_true", help="do not give the fake drives a location")
    a = ap.parse_args()
    vol, xb, home, mem = (os.path.abspath(os.path.expanduser(x)) for x in (a.volume, a.xbase, a.home, a.memory))
    pfi = os.path.abspath(os.path.expanduser(a.pfi)) if a.pfi else os.path.join(home, "pfi.yson.yaml")
    wid = "default"
    try:
        for line in open(os.path.join(home, ".properd", "meta.yaml"), encoding="utf-8"):
            if line.startswith("wid:"):
                wid = line.split(":", 1)[1].strip()
    except OSError:
        pass
    fresh(vol, a.reset)
    build_volume(vol)
    print(f"  volume   {vol}  (PEDRIVE_VOLUME)")
    fresh(xb, a.reset)
    index = build_extents(xb, wid)
    print(f"  extents  {xb}/DATUM_TST1..4 + DATUM_TSTX (no .pedrive)  (PEDR_XBASE)")
    write_pfi(pfi, index, a.force_pfi, xb, vol)
    if not a.no_locations:
        seed_locations(home, mem, wid)


if __name__ == "__main__":
    main()
