#!/usr/bin/env python3
"""
Rule-based Jellyfin collections for the home screen (log tag [collections]).

Each rule in RULES names a collection and the items that belong in it; every pass rebuilds the
membership from the whole library and keeps each collection in **date-added order, newest first**
(Collection Sections shows a collection's first 16 items as a home-screen row). TILES is a parent
collection whose members are other collections, in a fixed order: the home page's row of tiles.

How the order is kept (checked live on Jellyfin 12.4, 2026-12-01): a BoxSet sorts its children by
its `DisplayOrder`, always ascending -- date added would show the 16 OLDEST. With
`DisplayOrder=Default` it keeps the order the items were added in (a removed + re-added item goes
to the end). So the collection is set to Default and `apply_order` makes the fewest changes that
give the wanted order: drop what left, keep the longest correct prefix, re-add the rest in order.
fresh.py uses the same helper for Latest Regional / Latest Hollywood.

Movie rules (user, 2026-12-01/02; a film may be in several collections):
  * Telugu: a Telugu original, unless its file is a dub-only copy (every tagged audio track another
    Indian language: Cocoons, Kiku Chiranjeevi); any other Indian film with a Telugu audio track;
    a non-English foreign film with a Telugu audio track. English-language (Hollywood) films never,
    even dubbed in Telugu.
  * Hollywood: originally English (even with only a Telugu track), or a non-Indian foreign film with
    English audio.
  * Tamil / Hindi / Malayalam / Kannada / Marathi: originally in that language only (no dubs).
  * No original language known: a production country of India = Indian (language unknown, so no
    language tile), US/UK/Canada/Australia = English (Harry Potter has none and only Hindi/Tamil/
    Telugu tracks), anything else = foreign non-English.
Shows: every series under /data/media/tv. Private folders (JFCOL_EXCLUDE_PATHS) are never included.

Home rows refresh only on a Jellyfin restart: Collection Sections keeps each collection's object from
Jellyfin's startup and builds its row from it, so adds, removals and re-orders after startup never
reach the row (checked live 2026-12-02; refreshing the item or the Collections library doesn't help).
So any change made through `apply_order` (these collections and fresh's) leaves a marker
(JFCOL_DIRTY), and a pass inside JFCOL_RESTART_HOURS (New York time) with nothing playing restarts the
Jellyfin container through the Docker socket. Rows are at most a day behind.

Safety: library listing read in a user's context (Jellyfin 12: unscoped /Items is empty for an API
key); an empty listing or an empty result never empties a collection; any error skips the pass.

CLI: python -m jfcollections preview   (who would be in each collection; read-only)
     python -m jfcollections sync      (one pass now)
"""
import os
import pathlib
import sys
import time

import requests

from common import clog

JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
INTERVAL = int(os.environ.get("JFCOL_INTERVAL", "1800"))
JF_USER = os.environ.get("JFCOL_USER", "rosurya")  # sees every library; listings need a user context
EXCLUDE_PATHS = [p.strip().rstrip("/") for p in
                 os.environ.get("JFCOL_EXCLUDE_PATHS", "/data/media/movies-private").split(",") if p.strip()]
SHOWS_ROOT = os.environ.get("JFCOL_SHOWS_ROOT", "/data/media/tv").rstrip("/")
BATCH = 40  # ids per add/remove call (they go in the query string)
DIRTY = pathlib.Path(os.environ.get("JFCOL_DIRTY", "/config/jfcollections.dirty"))
RESTART = os.environ.get("JFCOL_RESTART", "true").lower() in ("1", "true", "yes")
RESTART_HOURS = os.environ.get("JFCOL_RESTART_HOURS", "2-8")  # local [start, end) hours
JF_CONTAINER = os.environ.get("JFCOL_JELLYFIN_CONTAINER", "jellyfin")

JF = {"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'}

# Indian languages: TMDB original-language code -> the codes/names an audio track may carry.
INDIAN = {
    "te": {"te", "tel", "telugu"}, "ta": {"ta", "tam", "tamil"}, "ml": {"ml", "mal", "malayalam"},
    "kn": {"kn", "kan", "kannada"}, "hi": {"hi", "hin", "hindi"}, "mr": {"mr", "mar", "marathi"},
    "bn": {"bn", "ben", "bengali", "bangla"}, "pa": {"pa", "pan", "punjabi"},
    "gu": {"gu", "guj", "gujarati"}, "or": {"or", "ori", "ory", "odia", "oriya"},
    "as": {"as", "asm", "assamese"}, "bho": {"bho", "bhojpuri"}, "sa": {"sa", "san", "sanskrit"},
    "tcy": {"tcy", "tulu"}, "kok": {"kok", "konkani"},
}
ENGLISH = {"en", "eng", "english"}
UNKNOWN = {"", "und", "unknown", "mul", "zxx", "mis"}
ENGLISH_COUNTRIES = {"United States of America", "United States", "USA", "United Kingdom", "UK",
                     "Canada", "Australia"}


def log(msg):
    clog("collections", msg)


def jellyfin(method, path, **kw):
    r = requests.request(method, f"{JELLYFIN_URL}/{path}", headers=JF, timeout=kw.pop("timeout", 60), **kw)
    r.raise_for_status()
    return r.json() if r.text.strip() else None


# ----------------------------------------------------------------------------- rules (pure)
def audio_langs(item):
    """Lower-cased audio languages over every version (MediaSources) of a movie."""
    out = set()
    for src in item.get("MediaSources") or []:
        for s in src.get("MediaStreams") or []:
            if s.get("Type") == "Audio":
                out.add((s.get("Language") or "").strip().lower())
    return out


def origin(item):
    """(original language code or None, is_indian)."""
    orig = (item.get("OriginalLanguage") or "").lower() or None
    if orig:
        return orig, orig in INDIAN
    places = set(item.get("ProductionLocations") or [])
    if "India" in places:
        return None, True
    if places & ENGLISH_COUNTRIES:
        return "en", False
    return None, False


def excluded_path(item):
    p = item.get("Path") or ""
    return any(p == x or p.startswith(x + "/") or p.startswith(x + "-") for x in EXCLUDE_PATHS)


def is_telugu(item):
    orig, indian = origin(item)
    audio = audio_langs(item)
    if orig == "te":
        known = audio - UNKNOWN
        other_indian = set().union(*(v for k, v in INDIAN.items() if k != "te"))
        return bool(audio & INDIAN["te"]) or not (known and known <= other_indian)  # dub-only -> out
    if orig == "en":
        return False  # Hollywood stays out of Telugu, even dubbed
    return bool(audio & INDIAN["te"])  # Indian dub, or a non-English foreign film's Telugu track


def is_hollywood(item):
    orig, indian = origin(item)
    if indian:
        return False
    return orig == "en" or bool(audio_langs(item) & ENGLISH)


def original_in(code):
    def rule(item):
        return origin(item)[0] == code
    return rule


def is_show(item):
    p = item.get("Path") or ""
    return p == SHOWS_ROOT or p.startswith(SHOWS_ROOT + "/")


RULES = [
    {"name": "Telugu", "type": "Movie", "match": is_telugu},
    {"name": "Hollywood", "type": "Movie", "match": is_hollywood},
    {"name": "Tamil", "type": "Movie", "match": original_in("ta")},
    {"name": "Hindi", "type": "Movie", "match": original_in("hi")},
    {"name": "Malayalam", "type": "Movie", "match": original_in("ml")},
    {"name": "Kannada", "type": "Movie", "match": original_in("kn")},
    {"name": "Marathi", "type": "Movie", "match": original_in("mr")},
    {"name": "Shows", "type": "Series", "match": is_show},
]
# The home page's tile row: a collection of these collections, in this order.
TILES = {"name": "Languages", "members": ["Telugu", "Hollywood", "Tamil", "Hindi", "Malayalam", "Kannada", "Marathi"]}


def newest_first(items):
    """Ids newest DateCreated first (ties: name)."""
    items = sorted(items, key=lambda it: it.get("Name") or "")
    items.sort(key=lambda it: it.get("DateCreated") or "", reverse=True)
    return [it["Id"] for it in items]


def wanted(items, rule):
    return newest_first([it for it in items if it.get("Type", rule["type"]) == rule["type"]
                         and not excluded_path(it) and rule["match"](it)])


# ----------------------------------------------------------------------------- Jellyfin
def user_id(jf=None):
    for u in (jf or jellyfin)("GET", "Users"):
        if u.get("Name") == JF_USER and not (u.get("Policy") or {}).get("IsDisabled"):
            return u["Id"]
    raise RuntimeError(f"Jellyfin user '{JF_USER}' not found or disabled")


def library(uid, kind="Movie"):
    return jellyfin("GET", f"Users/{uid}/Items", params={
        "Recursive": "true", "IncludeItemTypes": kind,
        "Fields": "Path,ProductionLocations,DateCreated,MediaSources,OriginalTitle"}).get("Items", [])


def collections(uid, jf=None):
    """{name: id} of every collection."""
    items = (jf or jellyfin)("GET", f"Users/{uid}/Items",
                             params={"Recursive": "true", "IncludeItemTypes": "BoxSet"}).get("Items", [])
    return {it["Name"]: it["Id"] for it in items}


def members(uid, cid, jf=None):
    """Current members in the collection's own order (needs DisplayOrder=Default)."""
    return [it["Id"] for it in (jf or jellyfin)("GET", f"Users/{uid}/Items", params={"ParentId": cid}).get("Items", [])]


def ensure_default_order(uid, cid, jf=None):
    jf = jf or jellyfin
    item = jf("GET", f"Users/{uid}/Items/{cid}")
    was = item.get("DisplayOrder")
    if was != "Default":
        item["DisplayOrder"] = "Default"
        jf("POST", f"Items/{cid}", json=item)
        log(f"collection {item.get('Name')!r}: display order {was!r} -> 'Default'")


def _batched(jf, method, cid, ids):
    for i in range(0, len(ids), BATCH):
        jf(method, f"Collections/{cid}/Items", params={"Ids": ",".join(ids[i:i + BATCH])})


def apply_order(uid, cid, want, jf=None):
    """Make collection `cid` hold exactly `want`, in that order, with the fewest calls: drop what
    left, keep the longest prefix already in place, then re-add the rest in order (an add always
    appends). Returns (added, dropped, moved) counts. Callers guard against an empty `want`."""
    jf = jf or jellyfin
    ensure_default_order(uid, cid, jf)
    have = members(uid, cid, jf)
    wanted_set = set(want)
    drop = [i for i in have if i not in wanted_set]
    if drop:
        _batched(jf, "DELETE", cid, drop)
    kept = [i for i in have if i in wanted_set]
    k = 0
    while k < len(kept) and k < len(want) and kept[k] == want[k]:
        k += 1
    moved = kept[k:]  # in place but out of order: taken out and re-added
    if moved:
        _batched(jf, "DELETE", cid, moved)
    if want[k:]:
        _batched(jf, "POST", cid, want[k:])
    if drop or want[k:]:
        mark_dirty()
    return len(set(want) - set(have)), len(drop), len(moved)


# ----------------------------------------------------------------------------- row refresh (restart)
def mark_dirty():
    """A home collection changed: its row needs a Jellyfin restart to show it."""
    try:
        if not DIRTY.exists():
            DIRTY.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    except OSError as e:
        log(f"can't write {DIRTY}: {e}")


def in_window(now=None):
    start, end = (int(x) for x in RESTART_HOURS.split("-"))
    h = time.localtime(now).tm_hour
    return start <= h < end if start <= end else (h >= start or h < end)


def watching(jf=None):
    """Names of users playing something right now."""
    return [s.get("UserName") or "?" for s in (jf or jellyfin)("GET", "Sessions", params={"activeWithinSeconds": 1800})
            if s.get("NowPlayingItem")]


def _docker_restart(name):
    import docker  # the SDK youtube.py uses; only needed here
    docker.from_env().containers.get(name).restart(timeout=60)


def restart_if_due(now=None, jf=None, restart=None):
    """Restart Jellyfin when a home row is out of date, inside the night window, nobody watching."""
    if not RESTART or not DIRTY.exists() or not in_window(now):
        return False
    who = watching(jf)
    if who:
        log(f"home rows out of date; Jellyfin restart waits ({', '.join(sorted(set(who)))} watching)")
        return False
    since = DIRTY.read_text().strip()
    DIRTY.unlink()
    try:
        (restart or _docker_restart)(JF_CONTAINER)
    except Exception:
        mark_dirty()
        raise
    log(f"restarted {JF_CONTAINER}: home rows now show the collections as they are (changed since {since})")
    return True


def sync_collection(uid, name, want, cols, jf=None):
    """Create or update collection `name` to hold `want` in order. Never empties one."""
    jf = jf or jellyfin
    if not want:
        log(f"'{name}': nothing matches -- left as it is (never emptied by a sync)")
        return cols.get(name)
    cid = cols.get(name)
    if not cid:
        cid = jf("POST", "Collections", params={"Name": name, "Ids": ",".join(want[:BATCH])})["Id"]
        cols[name] = cid
        log(f"created collection '{name}'")
    added, dropped, moved = apply_order(uid, cid, want, jf)
    if added or dropped or moved:
        log(f"'{name}': {len(want)} items (+{added} -{dropped}, {moved} re-ordered)")
    return cid


def sync_once():
    uid = user_id()
    lib = {"Movie": library(uid, "Movie"), "Series": library(uid, "Series")}
    if not lib["Movie"]:
        log("movie listing is empty -- skipping (never empty a collection on an empty listing)")
        return
    cols = collections(uid)
    for rule in RULES:
        items = lib[rule["type"]]
        if items:
            sync_collection(uid, rule["name"], wanted(items, rule), cols)
    tiles = [cols[n] for n in TILES["members"] if n in cols]
    sync_collection(uid, TILES["name"], tiles, cols)


def run_forever():
    log(f"started: {', '.join(r['name'] for r in RULES)} + tiles '{TILES['name']}'; every {INTERVAL}s; "
        f"row refresh: {'restart ' + JF_CONTAINER + ' between ' + RESTART_HOURS + 'h' if RESTART else 'off'}")
    while True:
        try:
            sync_once()
        except Exception as e:
            log(f"pass failed: {e!r}")
        try:
            restart_if_due()
        except Exception as e:
            log(f"Jellyfin restart failed: {e!r}")
        time.sleep(INTERVAL)


def preview():
    uid = user_id()
    lib = {"Movie": library(uid, "Movie"), "Series": library(uid, "Series")}
    for rule in RULES:
        byid = {it["Id"]: it for it in lib[rule["type"]]}
        ids = wanted(lib[rule["type"]], rule)
        print(f"== {rule['name']}: {len(ids)}")
        for i in ids:
            it = byid[i]
            print(f"  {(it.get('DateCreated') or '')[:10]}  {it.get('Name')} ({it.get('ProductionYear')})"
                  f"  [{it.get('OriginalLanguage')}] audio={','.join(sorted(audio_langs(it))) or '-'}")
    print(f"== tiles '{TILES['name']}': {', '.join(TILES['members'])}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "preview"
    if cmd == "preview":
        preview()
    elif cmd == "sync":
        sync_once()
    else:
        sys.exit("usage: python -m jfcollections [preview|sync]")
