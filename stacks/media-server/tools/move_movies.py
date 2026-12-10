#!/usr/bin/env python3
"""Move Radarr's movies from the old folders to the 10 TB disk (media/movies-2), one movie at a time.

Not run in bulk yet (user, 2026-12-09): the old movies expire or get reaped over the coming months;
run it later for what is left. Tested on Jigarthanda (1.5 GB) the same day: Radarr kept the file
record (same id + dateAdded, so the reaper rule is unchanged). A 6 GB test copy between the two USB
disks ran at only 19 MB/s that evening (cause not checked) -- measure again before a big run.

Runs on the HP host (stdlib only), resumable: what is left to do is read from Radarr on every
pass -- any movie whose path is still under a SOURCE root. Per movie:

  1. skip it for now if it is playing in Jellyfin, or its folder is busy (a `.part`/dot file or a
     file changed in the last BUSY_MIN minutes: fresh placing, an upgrade, a Bazarr subtitle);
  2. rsync the folder to <DEST>/.moving/<folder> (hidden: Jellyfin and Radarr ignore it), check
     every file arrived with the same size, rename it into <DEST>/<folder> (same disk: instant);
  3. point Radarr at the new folder (PUT movie, moveFiles=false) + RescanMovie;
  4. rsync again with --remove-source-files (catches anything written meanwhile and deletes the
     originals only once they are on the new disk), then remove the empty source folders;
  5. rewrite fresh / fresh-en's stored file paths (versions.path);
  6. tell Jellyfin (Library/Media/Updated) and, once it lists the movie at the new path, give the
     new item the old item's DateCreated, so "recently added" rows keep their order.

Usage (on the HP):
  python3 tools/move_movies.py --dry-run           # list what would move, in order
  python3 tools/move_movies.py --only <radarr id>  # move one movie
  python3 tools/move_movies.py                     # move everything; re-passes over skipped ones
"""
import argparse
import fcntl
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request

STACK = pathlib.Path("/srv/homelab/media-server")
HOST_DATA = "/mnt/media2/data"                # host path of the containers' /data (the 10 TB disk)
SOURCES = ["/data/media/movies-new", "/data/media/movies"]   # container paths, in this order
DEST = "/data/media/movies-2"
RADARR = "http://127.0.0.1:7878/api/v3/"
JELLYFIN = "http://127.0.0.1:8096/"
JF_USER = "rosurya"
FRESH_DBS = [STACK / "media-bridge/config/fresh.db", STACK / "media-bridge/config/fresh_en.db"]
BUSY_MIN = 30           # a file changed this recently = someone is writing the folder
SPARE_GB = 50           # never fill the new disk past this
REPASS_S = 1800         # wait between passes while some movies were skipped
LOCK = pathlib.Path.home() / ".local/state/move_movies.lock"


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def env():
    out = {}
    for line in (STACK / ".env").read_text().splitlines():
        m = re.match(r"^([A-Z_]+)=(.*)$", line.strip())
        if m:
            out[m[1]] = m[2].strip("\"'")
    return out


ENV = env()


def http(method, url, headers, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, "Content-Type": "application/json"})
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    return json.loads(raw) if raw else None


def radarr(method, path, body=None):
    return http(method, RADARR + path, {"X-Api-Key": ENV["RADARR_API_KEY"]}, body)


def jellyfin(method, path, body=None):
    return http(method, JELLYFIN + path,
                {"Authorization": f'MediaBrowser Token="{ENV["JELLYFIN_API_KEY"]}"'}, body)


def host(p):
    """Container path /data/... -> host path."""
    assert p.startswith("/data/"), p
    return pathlib.Path(HOST_DATA + p[len("/data"):])


def jf_uid():
    return next(u["Id"] for u in jellyfin("GET", "Users") if u["Name"] == JF_USER)


def jf_movies(uid):
    """{folder (container path): item} for every movie Jellyfin lists."""
    q = urllib.parse.urlencode({"IncludeItemTypes": "Movie", "Recursive": "true",
                                "Fields": "Path,DateCreated"})
    out = {}
    for it in jellyfin("GET", f"Users/{uid}/Items?{q}")["Items"]:
        if it.get("Path"):
            out.setdefault(os.path.dirname(it["Path"]), it)
    return out


def playing_folders():
    out = set()
    for s in jellyfin("GET", "Sessions"):
        p = (s.get("NowPlayingItem") or {}).get("Path")
        if p:
            out.add(os.path.dirname(p))
    return out


def busy(folder):
    now = time.time()
    for f in folder.rglob("*"):
        if f.is_file() and (f.name.endswith(".part") or f.name.startswith(".")):
            return f"in-progress file {f.name}"
        if f.is_file() and now - f.stat().st_mtime < BUSY_MIN * 60:
            return f"{f.name} changed {int((now - f.stat().st_mtime) / 60)} min ago"
    return None


def sizes(folder):
    return {str(f.relative_to(folder)): f.stat().st_size for f in folder.rglob("*") if f.is_file()}


def rsync(src, dst, *extra):
    cmd = ["ionice", "-c3", "nice", "-n19", "rsync", "-a", "--no-inc-recursive", *extra,
           f"{src}/", f"{dst}/"]
    subprocess.run(cmd, check=True)


def fix_fresh_paths(old, new):
    for db in FRESH_DBS:
        c = sqlite3.connect(db, timeout=60)
        with c:
            n = c.execute("UPDATE versions SET path=?||substr(path,?) WHERE path LIKE ?",
                          (new, len(old) + 1, old.replace("%", r"\%") + "/%")).rowcount
        c.close()
        if n:
            log(f"    {db.name}: {n} file path(s) updated")


def keep_date_created(uid, old_item, new_folder, wait_s=900):
    """Wait for Jellyfin to list the movie at its new folder, then copy the old DateCreated over."""
    if not old_item:
        return
    deadline = time.time() + wait_s
    while time.time() < deadline:
        it = jf_movies(uid).get(new_folder)
        if it:
            if it.get("DateCreated") == old_item.get("DateCreated"):
                log("    Jellyfin: same item date, nothing to fix")
                return
            dto = jellyfin("GET", f"Users/{uid}/Items/{it['Id']}")
            dto["DateCreated"] = old_item["DateCreated"]
            jellyfin("POST", f"Items/{it['Id']}", dto)
            log(f"    Jellyfin: date added kept at {old_item['DateCreated'][:10]}")
            return
        time.sleep(20)
    log("    Jellyfin: the new folder isn't listed yet; date added not restored (fine, cosmetic)")


def move_one(m, uid, jf_before, playing):
    old = m["path"].rstrip("/")
    name = os.path.basename(old)
    new = f"{DEST}/{name}"
    src, dst, stage = host(old), host(new), host(f"{DEST}/.moving/{name}")
    label = f"{m['title']} ({m.get('year')}) #{m['id']}"
    if not src.is_dir() and not m.get("hasFile"):
        # nothing on disk (a wanted movie with no file yet): only Radarr's folder changes
        full = radarr("GET", f"movie/{m['id']}")
        full["path"], full["rootFolderPath"] = new, DEST
        radarr("PUT", f"movie/{m['id']}?moveFiles=false", full)
        log(f"no file, folder changed in Radarr: {label} -> {new}")
        return None
    if not src.is_dir():
        return f"source folder missing: {src}"
    if old in playing:
        return "playing in Jellyfin"
    why = busy(src)
    if why:
        return f"busy: {why}"
    want = sizes(src)
    need = sum(want.values())
    if dst.exists():
        # an earlier run stopped after the copy: carry on only if every file is already there
        got = sizes(dst)
        if any(got.get(f) != s for f, s in want.items()):
            return f"{dst} already exists and differs from the source -- check by hand"
        log(f"resuming {label}: already copied to {new}")
    else:
        if shutil.disk_usage(host(DEST)).free - need < SPARE_GB * 1e9:
            return "not enough room on the new disk"
        log(f"moving {label}: {need / 1e9:.1f} GB, {old} -> {new}")
        t0 = time.time()
        stage.parent.mkdir(exist_ok=True)
        rsync(src, stage)
        got = sizes(stage)
        bad = [f for f, s in want.items() if got.get(f) != s]
        if bad:
            raise RuntimeError(f"size check failed for {bad[:3]}; left in {stage}")
        os.rename(stage, dst)
        secs = time.time() - t0
        log(f"    copied in {secs / 60:.1f} min ({need / 1e6 / max(secs, 1):.0f} MB/s)")
    full = radarr("GET", f"movie/{m['id']}")
    full["path"] = new
    full["rootFolderPath"] = DEST
    radarr("PUT", f"movie/{m['id']}?moveFiles=false", full)
    radarr("POST", "command", {"name": "RescanMovie", "movieId": m["id"]})
    rsync(src, dst, "--remove-source-files")
    subprocess.run(["find", str(src), "-depth", "-type", "d", "-empty", "-delete"], check=False)
    if src.exists():
        log(f"    WARNING: {src} still holds files after the final sync -- left in place")
    fix_fresh_paths(old, new)
    jellyfin("POST", "Library/Media/Updated", {"Updates": [{"Path": old, "UpdateType": "Deleted"},
                                                           {"Path": new, "UpdateType": "Created"}]})
    keep_date_created(uid, jf_before.get(old), new)
    log(f"    done: {label}")
    return None


def todo(only=None):
    ms = [m for m in radarr("GET", "movie")
          if any(m["path"].startswith(s + "/") for s in SOURCES) and (only is None or m["id"] == only)]
    return sorted(ms, key=lambda m: (next(i for i, s in enumerate(SOURCES) if m["path"].startswith(s + "/")),
                                     m.get("added", "")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", type=int, help="move just this Radarr movie id")
    a = ap.parse_args()
    if not os.path.ismount("/mnt/media2"):
        sys.exit("/mnt/media2 is not a mount point -- is the 10 TB disk mounted?")
    if a.dry_run:
        ms = todo(a.only)
        for m in ms:
            log(f"would move #{m['id']} {m['title']} ({m.get('year')}) "
                f"{m.get('sizeOnDisk', 0) / 1e9:.1f} GB {m['path']}")
        log(f"{len(ms)} movies, {sum(m.get('sizeOnDisk', 0) for m in ms) / 1e9:.0f} GB")
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another move_movies is running")
    uid = jf_uid()
    idle = 0
    while True:
        ms = todo(a.only)
        if not ms:
            log("nothing left to move")
            return
        log(f"pass: {len(ms)} movies, {sum(m.get('sizeOnDisk', 0) for m in ms) / 1e9:.0f} GB to go")
        skipped = 0
        before = len(ms)
        for m in ms:
            try:
                why = move_one(m, uid, jf_movies(uid), playing_folders())
            except Exception as e:      # one bad movie never stops the rest
                why = f"FAILED: {e}"
            if why:
                skipped += 1
                log(f"skip #{m['id']} {m['title']}: {why}")
        if a.only:
            return
        if not skipped:
            continue            # the next todo() is empty -> "nothing left to move"
        idle = idle + 1 if skipped == before else 0
        if idle >= 6:
            log(f"{skipped} movies still skipped after {idle} passes without progress -- stopping")
            return
        log(f"{skipped} skipped; next pass in {REPASS_S // 60} min")
        time.sleep(REPASS_S)


if __name__ == "__main__":
    main()
