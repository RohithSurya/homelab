#!/usr/bin/env python3
"""
Rule-based Jellyfin collections for the home screen (log tag [collections]).

Each rule in RULES names a collection and the movies that belong in it; every pass rebuilds the
membership from the whole movie library and keeps the collection in **date-added order, newest
first** (Collection Sections shows a collection's first 16 items as a home-screen row).

How the order is kept (checked live on Jellyfin 12.4, 2026-12-01): a BoxSet sorts its children by
its `DisplayOrder`, always ascending -- date added would show the 16 OLDEST. With
`DisplayOrder=Default` it keeps the order the items were added in (a removed + re-added item goes
to the end). So the collection is set to Default, and when its order differs from the wanted one
it is emptied and refilled in that order (an emptied collection stays, with its id).

Language collection rule (user, 2026-12-01), e.g. "Telugu":
  * a Telugu original is in -- unless its file is a dub-only copy: every tagged audio track is
    another Indian language (Cocoons, [Tamil + Hindi]). Untagged ('und') or mis-tagged tracks
    (an English-tagged YouTube rip) don't exclude it;
  * any other Indian film (Hindi included) is in only when a Telugu audio track is present;
  * a non-Indian film never is, even with Telugu audio/subs (Avengers: Endgame, Iron Man...).
Private libraries (JFCOL_EXCLUDE_PATHS) are left out: these rows are for everyone.

Safety: library listing read in a user's context (Jellyfin 12: unscoped /Items is empty for an API
key); an empty listing or an empty result never empties a collection; any error skips the pass.

CLI: python -m jfcollections preview   (who would be in each collection; read-only)
     python -m jfcollections sync      (one pass now)
"""
import os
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
BATCH = 40  # ids per add/remove call (they go in the query string)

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
UNKNOWN = {"", "und", "unknown", "mul", "zxx", "mis"}

RULES = [
    {"name": "Telugu", "lang": "te"},
]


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


def is_indian(item):
    orig = (item.get("OriginalLanguage") or "").lower()
    if orig:
        return orig in INDIAN
    return "India" in (item.get("ProductionLocations") or [])


def excluded_path(item):
    p = item.get("Path") or ""
    return any(p == x or p.startswith(x + "/") or p.startswith(x + "-") for x in EXCLUDE_PATHS)


def language_member(item, lang):
    """The language-collection rule (see the module doc)."""
    if excluded_path(item) or not is_indian(item):
        return False
    audio = audio_langs(item)
    mine = INDIAN[lang]
    if audio & mine:
        return True
    if (item.get("OriginalLanguage") or "").lower() != lang:
        return False  # an Indian film from another language needs the dub track
    known = audio - UNKNOWN
    other_indian = set().union(*(v for k, v in INDIAN.items() if k != lang))
    return not (known and known <= other_indian)  # dub-only file -> out


def wanted(items, rule):
    """Member ids for a rule, newest DateCreated first (ties: name)."""
    hits = [it for it in items if language_member(it, rule["lang"])]
    hits.sort(key=lambda it: it.get("Name") or "")
    hits.sort(key=lambda it: it.get("DateCreated") or "", reverse=True)
    return [it["Id"] for it in hits]


# ----------------------------------------------------------------------------- Jellyfin
def user_id():
    for u in jellyfin("GET", "Users"):
        if u.get("Name") == JF_USER and not (u.get("Policy") or {}).get("IsDisabled"):
            return u["Id"]
    raise RuntimeError(f"Jellyfin user '{JF_USER}' not found or disabled")


def library(uid):
    return jellyfin("GET", f"Users/{uid}/Items", params={
        "Recursive": "true", "IncludeItemTypes": "Movie",
        "Fields": "Path,ProductionLocations,DateCreated,MediaSources,OriginalTitle"}).get("Items", [])


def find_collection(name):
    items = jellyfin("GET", "Items", params={"Recursive": "true", "IncludeItemTypes": "BoxSet"}).get("Items", [])
    return next((it["Id"] for it in items if it.get("Name") == name), None)


def members(uid, cid):
    """Current members in the collection's own order (needs DisplayOrder=Default)."""
    return [it["Id"] for it in jellyfin("GET", f"Users/{uid}/Items", params={"ParentId": cid}).get("Items", [])]


def ensure_default_order(uid, cid):
    item = jellyfin("GET", f"Users/{uid}/Items/{cid}")
    was = item.get("DisplayOrder")
    if was != "Default":
        item["DisplayOrder"] = "Default"
        jellyfin("POST", f"Items/{cid}", json=item)
        log(f"collection {item.get('Name')!r}: display order {was!r} -> 'Default'")


def _batched(method, cid, ids):
    for i in range(0, len(ids), BATCH):
        jellyfin(method, f"Collections/{cid}/Items", params={"Ids": ",".join(ids[i:i + BATCH])})


def sync_rule(uid, items, rule):
    name = rule["name"]
    want = wanted(items, rule)
    if not want:
        log(f"'{name}': no movie matches -- left as it is (never emptied by a sync)")
        return
    cid = find_collection(name)
    if not cid:
        cid = jellyfin("POST", "Collections", params={"Name": name, "Ids": ",".join(want[:BATCH])})["Id"]
        _batched("POST", cid, want[BATCH:])
        ensure_default_order(uid, cid)
        log(f"created collection '{name}' with {len(want)} movies")
        return
    ensure_default_order(uid, cid)
    have = members(uid, cid)
    if have == want:
        return
    added = len(set(want) - set(have))
    dropped = len(set(have) - set(want))
    # Refill in order: appends keep order, so empty and add everything newest-first.
    _batched("DELETE", cid, have)
    _batched("POST", cid, want)
    log(f"'{name}': {len(want)} movies (+{added} -{dropped}{', reordered' if not (added or dropped) else ''})")


def sync_once():
    uid = user_id()
    items = library(uid)
    if not items:
        log("library listing is empty -- skipping (never empty a collection on an empty listing)")
        return
    for rule in RULES:
        sync_rule(uid, items, rule)


def run_forever():
    log(f"started: {', '.join(r['name'] for r in RULES)}; every {INTERVAL}s")
    while True:
        try:
            sync_once()
        except Exception as e:
            log(f"pass failed: {e!r}")
        time.sleep(INTERVAL)


def preview():
    uid = user_id()
    items = library(uid)
    byid = {it["Id"]: it for it in items}
    for rule in RULES:
        ids = wanted(items, rule)
        print(f"== {rule['name']}: {len(ids)} movies")
        for i in ids:
            it = byid[i]
            print(f"  {(it.get('DateCreated') or '')[:10]}  {it.get('Name')} ({it.get('ProductionYear')})"
                  f"  [{it.get('OriginalLanguage')}] audio={','.join(sorted(audio_langs(it))) or '-'}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "preview"
    if cmd == "preview":
        preview()
    elif cmd == "sync":
        sync_once()
    else:
        sys.exit("usage: python -m jfcollections [preview|sync]")
