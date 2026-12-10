#!/usr/bin/env python3
"""
Jellyfin -> Radarr "watched movie" reaper.

Reclaims disk by deleting a movie once EVERY Jellyfin user has finished it and a
grace window has elapsed. Deletion goes through Radarr's API (deleteFiles=true) so
the file, its folder (incl. Bazarr .srt sidecars) and the Radarr DB entry are all
removed together -- the clean, hardlink-aware path. We never `rm` /data/media.

Policy (env-tunable):
  * eligible        = movie has Played=true for ALL quorum users
  * grace           = delete only GRACE_DAYS after the MOST RECENT watch across users
                      (a re-watch updates LastPlayedDate, so it resets the clock)
  * current file    = the watch must be AFTER Radarr imported the current file. Jellyfin
                      keeps Played/LastPlayedDate by provider id, so a movie deleted and
                      grabbed again inherits the old watch; without this it was deleted
                      at the next run (Spider-Man: Brand New Day, twice, 2026-11-03/08)
  * match           = Jellyfin item ProviderIds.Tmdb  <->  Radarr movie tmdbId
  * scope           = all movies in the library (no opt-in tag); TV untouched
  * requests        = a movie someone else asked for in Seerr (Radarr tag "<seerr id>-<name>",
                      Seerr's "Tag Requests") follows THE REQUESTER, not the quorum (user, 2026-12-10):
                      deleted GRACE_DAYS after the requester watched it, or REQUEST_KEEP_DAYS (60)
                      after its file arrived if they never do -- not while they are part-way
                      through it. The quorum's watches don't count for it. A request by a quorum
                      user (rosurya) keeps the normal rule.

Safety guards:
  * DRY_RUN (default true)        -> only logs/notifies "WOULD delete", changes nothing
  * abort-on-uncertainty         -> if Jellyfin/users unreachable or zero users, skip
                                    the whole run (never assume "watched")
  * MAX_DELETES_PER_RUN          -> caps blast radius if something mis-flags many movies
  * hasFile gate                 -> ignore file-less / unmonitored Radarr entries

Jellyfin auth: header  Authorization: MediaBrowser Token="<JELLYFIN_API_KEY>"
               (Jellyfin 12 disabled legacy auth -- X-Emby-Token and ?api_key= now 401)
Radarr auth:   header  X-Api-Key: <RADARR_API_KEY>
"""
import os
import re
import time
import datetime
import unicodedata
import requests

from common import clog, ntfy

# ---- config (mirrors seedr-bridge env-loading style) ----
JELLYFIN_URL = os.environ["JELLYFIN_URL"].rstrip("/")
JELLYFIN_API_KEY = os.environ["JELLYFIN_API_KEY"]
RADARR_URL = os.environ["RADARR_URL"].rstrip("/")
RADARR_API_KEY = os.environ["RADARR_API_KEY"]

GRACE_DAYS = int(os.environ.get("GRACE_DAYS", "15"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "21600"))   # 6 h
MAX_DELETES_PER_RUN = int(os.environ.get("MAX_DELETES_PER_RUN", "5"))
REQUEST_KEEP_DAYS = int(os.environ.get("REQUEST_KEEP_DAYS", "60"))  # a requested movie nobody watches
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() not in ("false", "0", "no")
# optional comma-sep list of user NAMES to form the "all users" quorum; default = all enabled users
USER_FILTER = [u.strip() for u in os.environ.get("JELLYFIN_USERS", "").split(",") if u.strip()]

JF = {"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'}
# Seerr's requester tag in Radarr: "<seerr user id>-<display name, sanitized>" (Radarr lower-cases it).
REQUEST_TAG_RE = re.compile(r"^\d+-([a-z0-9-]+)$")
RA = {"X-Api-Key": RADARR_API_KEY}


def log(msg):
    clog("reaper", msg)


def notify(title, body, tags="wastebasket"):
    ntfy(title, body, priority="default", tags=tags)


def parse_jf_date(s):
    """Jellyfin LastPlayedDate -> aware datetime, or None. Handles varying fractional digits/Z."""
    if not s:
        return None
    try:
        s = s.strip().replace("Z", "+00:00")
        # datetime.fromisoformat dislikes >6 fractional digits -> trim
        if "." in s:
            head, frac = s.split(".", 1)
            tz = ""
            for sep in ("+", "-"):
                if sep in frac:
                    frac, tzpart = frac.split(sep, 1)
                    tz = sep + tzpart
                    break
            frac = frac[:6]
            s = f"{head}.{frac}{tz}"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


def tag_key(name):
    """Seerr's sanitizeDisplayName (v3.5.2), lower-cased like Radarr's tag labels: 'Aravind' -> 'aravind'."""
    s = "".join(c for c in unicodedata.normalize("NFD", name or "") if not unicodedata.combining(c))
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"[^a-zA-Z0-9-]", "", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s.lower()


# ---- Jellyfin ----
def jf_all_users():
    """Every enabled user (requesters are matched against these). Raises on error."""
    r = requests.get(f"{JELLYFIN_URL}/Users", headers=JF, timeout=30)
    r.raise_for_status()
    return [(u["Id"], u.get("Name", u["Id"])) for u in r.json() if not u.get("Policy", {}).get("IsDisabled")]


def jf_resumable_movies(user_id):
    """{tmdb_id(int)} of movies this user is part-way through. Raises on error."""
    r = requests.get(
        f"{JELLYFIN_URL}/Users/{user_id}/Items",
        headers=JF,
        params={"IncludeItemTypes": "Movie", "Recursive": "true", "Filters": "IsResumable",
                "Fields": "ProviderIds"},
        timeout=60,
    )
    r.raise_for_status()
    out = set()
    for it in r.json().get("Items", []):
        try:
            out.add(int(it.get("ProviderIds", {}).get("Tmdb")))
        except (TypeError, ValueError):
            continue
    return out


def jf_users():
    """Enabled users forming the watch quorum. Raises on transport/HTTP error."""
    r = requests.get(f"{JELLYFIN_URL}/Users", headers=JF, timeout=30)
    r.raise_for_status()
    users = []
    for u in r.json():
        if u.get("Policy", {}).get("IsDisabled"):
            continue
        if USER_FILTER and u.get("Name") not in USER_FILTER:
            continue
        users.append((u["Id"], u.get("Name", u["Id"])))
    return users


def jf_played_movies(user_id):
    """{tmdb_id(int): last_played(datetime|None)} of movies this user has Played. Raises on error."""
    r = requests.get(
        f"{JELLYFIN_URL}/Users/{user_id}/Items",
        headers=JF,
        params={
            "IncludeItemTypes": "Movie",
            "Recursive": "true",
            "IsPlayed": "true",
            "Fields": "ProviderIds",
        },
        timeout=60,
    )
    r.raise_for_status()
    out = {}
    for it in r.json().get("Items", []):
        tmdb = it.get("ProviderIds", {}).get("Tmdb")
        if not tmdb:
            continue
        try:
            tmdb = int(tmdb)
        except (TypeError, ValueError):
            continue
        out[tmdb] = parse_jf_date(it.get("UserData", {}).get("LastPlayedDate"))
    return out


# ---- Radarr ----
def radarr_movies_by_tmdb():
    """{tmdb_id(int): movie} for Radarr movies that currently have a file."""
    r = requests.get(f"{RADARR_URL}/api/v3/movie", headers=RA, timeout=60)
    r.raise_for_status()
    return {m["tmdbId"]: m for m in r.json() if m.get("hasFile") and m.get("tmdbId")}


def radarr_tags():
    """{tag id: label}. Raises on error."""
    r = requests.get(f"{RADARR_URL}/api/v3/tag", headers=RA, timeout=30)
    r.raise_for_status()
    return {t["id"]: t.get("label", "") for t in r.json()}


def requesters(movie, tags, by_key):
    """Jellyfin (id, name) of everyone whose Seerr request tag is on this movie."""
    out = []
    for tid in movie.get("tags") or []:
        m = REQUEST_TAG_RE.match((tags.get(tid) or "").lower())
        if m and m.group(1) in by_key and by_key[m.group(1)] not in out:
            out.append(by_key[m.group(1)])
    return out


def delete_movie(movie_id):
    r = requests.delete(
        f"{RADARR_URL}/api/v3/movie/{movie_id}",
        headers=RA,
        params={"deleteFiles": "true", "addImportExclusion": "false"},
        timeout=60,
    )
    r.raise_for_status()


# ---- main logic ----
def reap():
    users = jf_users()
    if not users:
        log("no enabled Jellyfin users found -> skipping run (guard)")
        return
    log(f"watch quorum = {len(users)} user(s): {', '.join(n for _, n in users)}")

    # per-user played map; ANY failure aborts the whole run (never assume 'watched')
    per_user = {}
    for uid, name in users:
        per_user[uid] = jf_played_movies(uid)
        log(f"  {name}: {len(per_user[uid])} played movies")

    # movies played by EVERY user
    common = set.intersection(*(set(m.keys()) for m in per_user.values())) if per_user else set()
    radarr = radarr_movies_by_tmdb()

    # Seerr requests by someone outside the quorum follow that person (see the module docstring)
    quorum = {uid for uid, _ in users}
    by_key = {tag_key(name): (uid, name) for uid, name in jf_all_users()}
    tags = radarr_tags()
    requested = {}  # tmdb -> [(uid, name)] requesters outside the quorum
    for tmdb, movie in radarr.items():
        others = [r for r in requesters(movie, tags, by_key) if r[0] not in quorum]
        if others:
            requested[tmdb] = others

    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = datetime.timedelta(days=GRACE_DAYS)
    candidates = []  # (sort date, movie, why)
    for tmdb in common:
        movie = radarr.get(tmdb)
        if not movie:
            continue  # watched but not a current Radarr movie-with-file
        if tmdb in requested:
            continue  # judged by its requester below
        dates = [per_user[uid].get(tmdb) for uid in per_user]
        if any(d is None for d in dates):
            log(f"  skip '{movie.get('title')}' -> missing LastPlayedDate for a user")
            continue
        last_played = max(dates)
        file_added = parse_jf_date((movie.get("movieFile") or {}).get("dateAdded"))
        if file_added and file_added > last_played:
            log(f"  skip '{movie.get('title')}' -> file added {file_added:%Y-%m-%d}, "
                f"after the last watch ({last_played:%Y-%m-%d})")
            continue
        age = now - last_played
        if age >= cutoff:
            candidates.append((last_played, movie, f"watched by all by {last_played:%Y-%m-%d}"))
        else:
            days_left = (cutoff - age).days
            log(f"  '{movie.get('title')}' watched by all, {days_left}d left in grace")

    candidates += requested_candidates(radarr, requested, now)
    candidates.sort(key=lambda c: c[0])  # oldest first
    if not candidates:
        log("nothing eligible for deletion this run")
        return

    action = "WOULD delete" if DRY_RUN else "deleting"
    deleted = []
    for _, movie, why in candidates[:MAX_DELETES_PER_RUN]:
        title = f"{movie.get('title')} ({movie.get('year')})"
        log(f"  {action}: {title}  [{why}]")
        if not DRY_RUN:
            try:
                delete_movie(movie["id"])
            except Exception as e:
                log(f"    (error) Radarr delete failed for {title}: {e}")
                continue
        deleted.append(f"{title} ({why})")

    capped = len(candidates) > MAX_DELETES_PER_RUN
    if deleted:
        verb = "WOULD delete" if DRY_RUN else "Deleted"
        body = "\n".join(f"- {t}" for t in deleted)
        if capped:
            body += f"\n(+{len(candidates) - MAX_DELETES_PER_RUN} more, capped this run)"
        notify(f"{verb} {len(deleted)} movie(s)", body)


def requested_candidates(radarr, requested, now):
    """Requested movies due for deletion: [(sort date, movie, why)]. Any Jellyfin error raises (abort)."""
    if not requested:
        return []
    cutoff = datetime.timedelta(days=GRACE_DAYS)
    keep = datetime.timedelta(days=REQUEST_KEEP_DAYS)
    played, resumable = {}, {}
    for uid, _ in {r for rs in requested.values() for r in rs}:
        played[uid] = jf_played_movies(uid)
        resumable[uid] = jf_resumable_movies(uid)
    out = []
    for tmdb, reqs in requested.items():
        movie = radarr[tmdb]
        title = movie.get("title")
        names = ", ".join(n for _, n in reqs)
        file_added = parse_jf_date((movie.get("movieFile") or {}).get("dateAdded"))
        dates = [played[uid].get(tmdb) for uid, _ in reqs]
        watched = all(d is not None and (not file_added or d >= file_added) for d in dates)
        if watched:
            last = max(dates)
            if now - last >= cutoff:
                out.append((last, movie, f"requested by {names}, watched {last:%Y-%m-%d}"))
            else:
                log(f"  '{title}' requested by {names}, watched; {(cutoff - (now - last)).days}d left in grace")
            continue
        if not file_added:
            log(f"  keep '{title}' requested by {names}: no file date, can't time the {REQUEST_KEEP_DAYS}d limit")
            continue
        if now - file_added < keep:
            log(f"  '{title}' requested by {names}, not watched yet; {(keep - (now - file_added)).days}d left")
            continue
        if any(tmdb in resumable[uid] for uid, _ in reqs):
            log(f"  keep '{title}': past {REQUEST_KEEP_DAYS}d but {names} is part-way through it")
            continue
        out.append((file_added, movie, f"requested by {names}, unwatched since {file_added:%Y-%m-%d}"))
    return out


def run_forever():
    mode = "DRY-RUN (no deletions)" if DRY_RUN else "LIVE"
    log(f"jellyfin-reaper starting [{mode}]; grace={GRACE_DAYS}d, requests keep={REQUEST_KEEP_DAYS}d, "
        f"interval={CHECK_INTERVAL}s, max/run={MAX_DELETES_PER_RUN}")
    while True:
        try:
            reap()
        except requests.RequestException as e:
            log(f"run aborted -- API unreachable, deleting nothing: {e}")
        except Exception as e:
            log(f"run error: {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    run_forever()
