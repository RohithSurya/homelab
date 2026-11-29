"""Offline tests for bridge.py (the engine) against a scripted fake backend.

No network, no BitTorrent client: run inside the image with
  docker run --rm -v "$PWD/media-bridge:/app" -w /app --entrypoint python media-server-media-bridge -m unittest discover -s tests -v
"""

import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ["BRIDGE_ROUTE"] = "*:fake"
os.environ["SEED_RULES"] = "hd-space=48h,iptorrents=1.0|336h,private-default=336h"
os.environ.pop("NTFY_TOPIC", None)

import backends  # noqa: E402
from backends.base import DONE, DOWNLOADING, NOT_VISIBLE, UNAVAILABLE, Backend, Exists, Full  # noqa: E402

backends.REGISTRY["fake"] = "unused:unused"


class Fake(Backend):
    name, label, tag = "fake", "Fake", "fake"
    max_seed_hours = None
    full_retries = 5

    def __init__(self):
        self.t = {}  # hash -> dict(progress, done, state, partial, hold)
        self.calls = []
        self.next_add = None
        self.fetch_error = None
        self.rekey = {}

    def add(self, drop, magnet):
        self.calls.append(("add", drop.stem))
        self.added_magnets.append(magnet)
        if self.next_add:
            e, self.next_add = self.next_add, None
            raise e
        h = "h-" + drop.stem
        self.t[h] = dict(progress=0.0, done=False, state=None, partial=0, hold=False)
        return {"title": drop.stem, "torrent_hash": h}

    def locate(self, btih, title):
        return {"torrent_hash": btih}, "in progress"

    def begin_loop(self, records):
        self.calls.append(("loop", len(records)))
        out = []  # like qBittorrent re-keying a hybrid torrent: the backend changes the id in place
        for sp, r in records:
            new = self.rekey.get(r.get("torrent_hash"))
            if new:
                out.append((sp, r, r["torrent_hash"]))
                r["torrent_hash"] = new
        return out

    def status(self, rec):
        t = self.t.get(rec["torrent_hash"])
        if t is None or t["state"] == "gone":
            return UNAVAILABLE, "not listed"
        if t["state"] == "not_visible":
            return NOT_VISIBLE, None
        if not t["done"]:
            return DOWNLOADING, t["progress"]
        return DONE, {"name": "www.site - " + rec["title"], "h": rec["torrent_hash"]}

    def fetch(self, rec, result, dest):
        if self.fetch_error:
            raise RuntimeError(self.fetch_error)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "movie.mkv").write_text("x" * 10)
        self.calls.append(("fetch_to", str(dest)))

    def cancel(self, rec):
        self.calls.append(("cancel", rec["title"]))

    def discard(self, rec, result):
        self.calls.append(("discard", rec["title"]))

    def start_hold(self, rec, result):
        return None

    def hold_over(self, rec):
        t = self.t.get(rec["torrent_hash"])
        if t is None:
            return None
        return t["hold"]

    def end_hold(self, rec):
        self.calls.append(("end_hold", rec["title"]))

    def partial_bytes(self, rec):
        t = self.t.get(rec["torrent_hash"])
        return None if t is None else t["partial"]

    def reap(self, rec):
        self.calls.append(("reap", rec["title"]))

    def extra_trackers(self, rec, trackers_):
        self.extra.append(rec["title"])
        return len(trackers_)

    def swarm(self, rec):
        t = self.t.get(rec["torrent_hash"])
        return None if t is None or "swarm" not in t else t["swarm"]


FAKE = Fake()
backends._instances["fake"] = FAKE
backends._instances["seedr"] = FAKE  # legacy recs without a backend key

import bridge  # noqa: E402

# EngineTest.setUp stubs these on the module; ChaptarrApiTest needs the real ones
REAL_MARK_FAILED, REAL_UNMONITOR = bridge.arr_mark_failed, bridge.unmonitor
import bridgelog  # noqa: E402
import puller  # noqa: E402
import trackers  # noqa: E402

PUBLIC_LIST = ["udp://tracker.one:1337/announce", "udp://tracker.two:6969/announce"]

MAGNET = "magnet:?xt=urn:btih:{h}&dn=x"


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        bridge.DATA = self.tmp
        bridge.STATE_DIR = self.tmp / "blackhole" / ".bridge-state"
        bridge.INCOMING = self.tmp / "downloads" / ".incoming"
        bridge.ARR = {}
        bridgelog._conn = None
        bridgelog.DB_PATH = str(self.tmp / "bridge.db")
        puller.DATA_ROOT = str(self.tmp)
        puller.PULL_MIN_FREE = 0
        puller._jobs.clear()
        for d in (bridge.FAIL_COUNTS, bridge.WARNED, bridge.INDEXERS, bridge.INDEXER_TRIES,
                  bridge.FAILURES, bridge.BREAKER_UNTIL):
            d.clear()
        self.marked = []
        self.actions = []
        bridge.arr_mark_failed = lambda cat, rel, hids=None: (self.marked.append(rel), self.actions.append(("fail", rel)))[0] or True
        bridge.unmonitor = lambda cat, keys: self.actions.append(("unmonitor", tuple(keys))) or True
        bridge.SLOW_DRY_RUN, bridge.GIVE_UP_DRY_RUN, bridge.GIVE_UP_AFTER = True, True, 10
        bridge.FAILFAST_DRY_RUN = True
        trackers.get = lambda: list(PUBLIC_LIST)  # never fetch from GitHub in tests
        FAKE.added_magnets, FAKE.extra = [], []
        bridge.notify = lambda *a, **k: None
        FAKE.t.clear()
        FAKE.calls.clear()
        FAKE.next_add = None
        FAKE.fetch_error = None
        FAKE.rekey = {}
        FAKE.reports_partials = False
        self.bh = self.tmp / "blackhole" / "radarr"
        self.bh.mkdir(parents=True)
        (self.tmp / "blackhole" / "sonarr").mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def drop(self, name, h="a" * 40):
        (self.bh / f"{name}.magnet").write_text(MAGNET.format(h=h))

    def recs(self):
        return {r["title"]: (sp, r) for sp, r in bridge.load_records()} if bridge.STATE_DIR.exists() else {}

    def rec(self, title):
        return self.recs()[title][1]

    def save(self, title, **kw):
        sp, r = self.recs()[title]
        r.update(kw)
        sp.write_text(json.dumps(r))

    def loop(self):
        bridge.process_new_magnets()
        bridge.check_completions()
        puller.run_pending()  # the pull worker, synchronously

    # --- staged delivery -------------------------------------------------------------------------

    def test_public_delivered_via_staging_with_one_rename(self):
        self.drop("Real Steel 2011 1080p BluRay x264")
        self.loop()
        FAKE.t["h-Real Steel 2011 1080p BluRay x264"]["done"] = True
        self.loop()  # pull queued + run by the worker
        self.assertTrue(self.rec("Real Steel 2011 1080p BluRay x264").get("pulling"))
        self.assertFalse((self.tmp / "downloads/radarr/Real Steel 2011 1080p BluRay x264").exists(),
                         "nothing in the watch folder until the pull is done and delivered")
        self.loop()  # bridge sees the finished job -> deliver + discard
        dest = self.tmp / "downloads/radarr/Real Steel 2011 1080p BluRay x264"
        self.assertTrue((dest / "movie.mkv").exists())
        fetched_to = [c[1] for c in FAKE.calls if c[0] == "fetch_to"][0]
        self.assertIn("/.incoming/radarr/", fetched_to, "fetch must land in staging, not the watch folder")
        self.assertFalse((self.tmp / "downloads/.incoming/radarr/Real Steel 2011 1080p BluRay x264").exists())
        self.assertNotIn("Real Steel 2011 1080p BluRay x264", self.recs())
        self.assertIn(("discard", "Real Steel 2011 1080p BluRay x264"), FAKE.calls)

    def test_import_watch_file_is_not_a_transfer(self):
        # pathlib's glob("*.json") matches dotfiles: .import-watch.json was loaded as a state,
        # got a tid written into it, and crashed every loop on rec["title"] (2026-09-27)
        bridge.STATE_DIR.mkdir(parents=True, exist_ok=True)
        watch = {"t1": {"category": "radarr", "release": "X", "dest": "/x", "keys": [], "tid": "t1",
                        "at": 0, "tries": 0}}
        bridge._watch_file().write_text(json.dumps(watch))
        self.drop("Real Steel 2011 1080p BluRay x264")
        self.loop()
        FAKE.t["h-Real Steel 2011 1080p BluRay x264"]["done"] = True
        self.loop()
        self.loop()
        self.assertTrue((self.tmp / "downloads/radarr/Real Steel 2011 1080p BluRay x264/movie.mkv").exists())
        self.assertEqual(json.loads(bridge._watch_file().read_text()), watch, "watch file left untouched")

    def test_failed_fetch_never_touches_watch_folder(self):
        self.drop("Broken 2019 1080p WEB")
        self.loop()
        FAKE.t["h-Broken 2019 1080p WEB"]["done"] = True
        FAKE.fetch_error = "boom"
        self.loop()  # worker fails
        self.loop()  # bridge sees the failure
        self.assertFalse((self.tmp / "downloads/radarr/Broken 2019 1080p WEB").exists())
        self.assertTrue(self.rec("Broken 2019 1080p WEB").get("fetch_failing_since"))

    def test_deliver_identical_existing_keeps_it_and_different_is_swapped(self):
        stage = self.tmp / "downloads/.incoming/radarr/R"
        dest = self.tmp / "downloads/radarr/R"
        for d in (stage, dest):
            d.mkdir(parents=True)
            (d / "a.mkv").write_text("same")
        self.assertEqual(bridge.deliver(stage, dest), "already delivered")
        self.assertFalse(stage.exists())
        stage.mkdir(parents=True)
        (stage / "a.mkv").write_text("newer!")
        self.assertEqual(bridge.deliver(stage, dest), "replaced an older copy")
        self.assertEqual((dest / "a.mkv").read_text(), "newer!")

    # --- unavailable / holds -----------------------------------------------------------------------

    def test_unavailable_never_fails_or_tombstones(self):
        self.drop("Ghost 2020 1080p WEB")
        self.loop()
        FAKE.t["h-Ghost 2020 1080p WEB"]["state"] = "gone"
        bridge.STALL_TIMEOUT = 0
        try:
            for _ in range(3):
                self.loop()
        finally:
            bridge.STALL_TIMEOUT = 2700
        r = self.rec("Ghost 2020 1080p WEB")
        self.assertFalse(r.get("superseded") or r.get("stalled"))
        self.assertTrue(r.get("unavailable_since"))
        self.assertEqual(self.marked, [])

    def test_private_hold_unknown_is_kept_and_true_releases(self):
        self.drop("Priv 2021 1080p WEB")
        self.loop()
        self.save("Priv 2021 1080p WEB", private=True, seed_rule={"hours": 48, "ratio": None, "key": "hd-space"})
        FAKE.t["h-Priv 2021 1080p WEB"]["done"] = True
        self.loop()
        self.loop()
        self.assertTrue(self.rec("Priv 2021 1080p WEB").get("held"))
        del FAKE.t["h-Priv 2021 1080p WEB"]  # vanished from the backend listing
        self.loop()
        self.assertIn("Priv 2021 1080p WEB", self.recs(), "a hold must never end because the torrent is missing")
        self.assertNotIn(("end_hold", "Priv 2021 1080p WEB"), FAKE.calls)
        FAKE.t["h-Priv 2021 1080p WEB"] = dict(progress=100, done=True, state=None, partial=0, hold=True)
        self.loop()
        self.assertNotIn("Priv 2021 1080p WEB", self.recs())
        self.assertIn(("end_hold", "Priv 2021 1080p WEB"), FAKE.calls)

    # --- clocks + breaker -------------------------------------------------------------------------

    def test_clock_freeze_shifts_only_clocks_older_than_the_gap(self):
        self.drop("Old 2018 1080p WEB")
        self.loop()
        # last progress 65 min ago, but 60 of those nobody was looking: only ~5 min count, so
        # it must NOT stall (STALL_TIMEOUT 45 min) -- without the freeze it would
        t0 = time.time() - 3900
        self.save("Old 2018 1080p WEB", last_progress_at=t0, last_progress=5.0)
        FAKE.t["h-Old 2018 1080p WEB"]["progress"] = 5.0
        marker = bridge.STATE_DIR / ".seen-fake"
        marker.write_text(str(time.time() - 3600))  # nobody looked for an hour
        self.drop("New 2022 1080p WEB", h="b" * 40)
        bridge.process_new_magnets()
        new_added = self.rec("New 2022 1080p WEB")["added"]
        bridge.check_completions()
        old = self.rec("Old 2018 1080p WEB")
        self.assertAlmostEqual(old["last_progress_at"], t0 + 3600 - bridge.POLL, delta=5, msg="pushed back by the gap")
        self.assertFalse(old.get("stalled"))
        self.assertAlmostEqual(self.rec("New 2022 1080p WEB")["added"], new_added, delta=1)

    def test_circuit_breaker_stops_the_fourth_failure(self):
        bridge.STALL_TIMEOUT = 0
        try:
            names = [f"Movie{i} 20{10 + i} 1080p WEB" for i in range(4)]
            for i, n in enumerate(names):
                self.drop(n, h=str(i) * 40)
            self.loop()
            self.loop()  # progress recorded, then no advance -> stall
            self.loop()
        finally:
            bridge.STALL_TIMEOUT = 2700
        stalled = [n for n in names if self.rec(n).get("stalled")]
        self.assertEqual(len(stalled), 3, "3 failures go through, the 4th is held back")
        self.assertGreater(bridge.BREAKER_UNTIL.get("fake", 0), time.time())

    # --- private partials ------------------------------------------------------------------------

    def test_private_partial_stall_is_kept_not_cancelled(self):
        self.drop("Slow 2017 1080p WEB")
        self.loop()
        self.save("Slow 2017 1080p WEB", private=True, seed_rule={"hours": 72, "ratio": None, "key": "x"})
        FAKE.t["h-Slow 2017 1080p WEB"]["partial"] = 500 * 2**20
        bridge.STALL_TIMEOUT = 0
        try:
            self.loop()
            self.loop()
        finally:
            bridge.STALL_TIMEOUT = 2700
        r = self.rec("Slow 2017 1080p WEB")
        self.assertTrue(r.get("held") and r.get("no_deliver") and r.get("hold_max_until"))
        self.assertNotIn(("cancel", "Slow 2017 1080p WEB"), FAKE.calls)
        self.assertEqual(self.marked, ["Slow 2017 1080p WEB"])

    def test_private_partial_supersede_is_kept(self):
        self.drop("Dune 2021 720p WEB", h="c" * 40)
        self.loop()
        self.save("Dune 2021 720p WEB", private=True)
        FAKE.t["h-Dune 2021 720p WEB"]["partial"] = 100 * 2**20
        self.drop("Dune 2021 2160p REMUX", h="d" * 40)
        bridge.process_new_magnets()
        r = self.rec("Dune 2021 720p WEB")
        self.assertTrue(r.get("held") and r.get("no_deliver"))
        self.assertFalse(r.get("superseded"))
        self.assertNotIn(("cancel", "Dune 2021 720p WEB"), FAKE.calls)

    def test_private_supersede_of_an_invisible_torrent_is_kept(self):
        # a backend that reports partials but can't see the torrent right now (a stale id, a
        # restarting client): "unknown" must never be judged "nothing downloaded"
        FAKE.reports_partials = True
        self.drop("Dune 2021 720p WEB", h="c" * 40)
        self.loop()
        self.save("Dune 2021 720p WEB", private=True)
        del FAKE.t["h-Dune 2021 720p WEB"]
        self.drop("Dune 2021 2160p REMUX", h="d" * 40)
        bridge.process_new_magnets()
        r = self.rec("Dune 2021 720p WEB")
        self.assertTrue(r.get("held") and r.get("no_deliver"))
        self.assertNotIn(("cancel", "Dune 2021 720p WEB"), FAKE.calls)

    def test_private_supersede_unknown_partial_without_reporting_still_cancels(self):
        # Seedr never reports partials (always None): unchanged, it is cancelled as before
        self.drop("Dune 2021 720p WEB", h="c" * 40)
        self.loop()
        self.save("Dune 2021 720p WEB", private=True)
        del FAKE.t["h-Dune 2021 720p WEB"]
        self.drop("Dune 2021 2160p REMUX", h="d" * 40)
        bridge.process_new_magnets()
        self.assertTrue(self.rec("Dune 2021 720p WEB").get("superseded"))
        self.assertIn(("cancel", "Dune 2021 720p WEB"), FAKE.calls)

    # --- re-keyed transfers ------------------------------------------------------------------------

    def test_rekeyed_transfer_is_saved_and_followed(self):
        self.drop("Jailer 2 2026 1080p WEB")
        self.loop()
        old, new = "h-Jailer 2 2026 1080p WEB", "v2-id"
        FAKE.t[new] = FAKE.t.pop(old)
        FAKE.t[new]["progress"] = 30.0
        FAKE.rekey = {old: new}
        self.loop()
        FAKE.rekey = {}
        sp, r = self.recs()["Jailer 2 2026 1080p WEB"]
        self.assertEqual(json.loads(sp.read_text())["torrent_hash"], new, "the new id is on disk")
        self.assertFalse(r.get("unavailable_since"), "never judged missing")
        self.assertIn("rekeyed", [e[0] for e in bridgelog._db().execute("SELECT type FROM events")])
        FAKE.t[new]["done"] = True
        self.loop()
        self.loop()
        self.assertTrue((self.tmp / "downloads/radarr/Jailer 2 2026 1080p WEB/movie.mkv").exists())

    def test_public_supersede_still_cancels(self):
        self.drop("Dune 2021 720p WEB", h="c" * 40)
        self.loop()
        self.drop("Dune 2021 2160p REMUX", h="d" * 40)
        bridge.process_new_magnets()
        self.assertTrue(self.rec("Dune 2021 720p WEB").get("superseded"))
        self.assertIn(("cancel", "Dune 2021 720p WEB"), FAKE.calls)

    # --- routing / indexer ------------------------------------------------------------------------

    def test_private_magnet_detected_by_indexer(self):
        orig = bridge.grab_info
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        bridge.grab_info = lambda cat, rel: {"indexer": "HD-Space (Prowlarr)", "history_ids": [7], "keys": ["radarr:movie:5"]}
        try:
            self.drop("Freeleech 2015 1080p BluRay")
            bridge.process_new_magnets()
        finally:
            bridge.grab_info = orig
        r = self.rec("Freeleech 2015 1080p BluRay")
        self.assertTrue(r.get("private"))
        self.assertEqual(r["seed_rule"]["key"], "hd-space")

    def test_legacy_state_without_backend_key(self):
        legacy = {"category": "sonarr", "title": "Legacy S01E01", "release_name": "Legacy S01E01",
                  "torrent_hash": "legacy", "added": time.time()}
        FAKE.t["legacy"] = dict(progress=50.0, done=False, state=None, partial=0, hold=False)
        bridge.state_file("sonarr", legacy["title"]).write_text(json.dumps(legacy))
        bridge.check_completions()
        self.assertEqual(self.rec("Legacy S01E01").get("last_progress"), 50.0)

    # --- chaptarr (audiobooks + ebooks) ---------------------------------------------------------

    def test_chaptarr_drop_delivered_under_release_name(self):
        self.bh = self.tmp / "blackhole" / "chaptarr"
        self.bh.mkdir(parents=True)
        name = "Project Hail Mary - Andy Weir [M4B 128 Kbps]"
        self.drop(name)
        self.loop()
        FAKE.t[f"h-{name}"]["done"] = True
        self.loop()
        self.loop()
        self.assertTrue((self.tmp / "downloads" / "chaptarr" / name).is_dir())
        self.assertNotIn(name, self.recs())

    def test_sizeless_magnet_gets_the_arr_recorded_size(self):
        # Prowlarr builds AudioBook Bay magnets from the bare hash: without xl= the seedbox assumes 40 GB
        orig = bridge.grab_info
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        bridge.grab_info = lambda cat, rel: {"indexer": "AudioBook Bay (custom)", "history_ids": [1],
                                             "keys": ["radarr:movie:1"], "size": 142606336}
        try:
            self.drop("Sized 2020 1080p WEB")
            bridge.process_new_magnets()
        finally:
            bridge.grab_info = orig
        self.assertIn("&xl=142606336", FAKE.added_magnets[0])

    def test_magnet_with_its_own_size_is_left_alone(self):
        orig = bridge.grab_info
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        bridge.grab_info = lambda cat, rel: {"indexer": "x", "history_ids": [1], "keys": [], "size": 5}
        try:
            (self.bh / "Own 2020 1080p WEB.magnet").write_text("magnet:?xt=urn:btih:" + "b" * 40 + "&xl=999&dn=x")
            bridge.process_new_magnets()
        finally:
            bridge.grab_info = orig
        self.assertIn("&xl=999", FAKE.added_magnets[0])
        self.assertNotIn("xl=5", FAKE.added_magnets[0])

    def test_chaptarr_delivery_is_watched_by_the_import_fix(self):
        bridge.STATE_DIR.mkdir(parents=True, exist_ok=True)
        bridge.watch_import({"category": "chaptarr", "tid": "t1", "title": "x", "arr_keys": ["chaptarr:book:3"]},
                            self.tmp / "downloads/chaptarr/x")
        self.assertIn("t1", json.loads(bridge._watch_file().read_text()))


class FakeResp:
    def __init__(self, data=None):
        self.data, self.content = data, b"{}"

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class ChaptarrApiTest(unittest.TestCase):
    """Chaptarr is a Readarr fork: /api/v1, history rows carry bookId, books unmonitor in bulk."""

    REL = "Project Hail Mary - Andy Weir [M4B 128 Kbps]"

    def setUp(self):
        self.calls = []
        self.orig = (bridge.ARR, bridge.requests.get, bridge.requests.post, bridge.requests.put)
        bridge.ARR = {"chaptarr": ("http://gluetun:8789", "k")}
        rows = [  # one grabbed row per book of the release, same minute; and an older unrelated grab
            {"id": 41, "bookId": 7, "authorId": 2, "sourceTitle": self.REL, "date": "2026-11-29T20:01:05Z",
             "eventType": "grabbed", "data": {"indexer": "AudioBook Bay (custom) (Prowlarr)", "size": "142606336"}},
            {"id": 40, "bookId": 9, "authorId": 2, "sourceTitle": "Artemis - Andy Weir [MP3]",
             "date": "2026-11-28T10:00:00Z", "eventType": "grabbed", "data": {"indexer": "x"}},
        ]

        def get(url, params=None, headers=None, timeout=None):
            self.calls.append(("GET", url, params, None))
            return FakeResp({"records": rows})

        def post(url, headers=None, timeout=None, json=None):
            self.calls.append(("POST", url, None, json))
            return FakeResp({})

        def put(url, json=None, headers=None, timeout=None):
            self.calls.append(("PUT", url, None, json))
            return FakeResp([])

        bridge.requests.get, bridge.requests.post, bridge.requests.put = get, post, put

    def tearDown(self):
        bridge.ARR, bridge.requests.get, bridge.requests.post, bridge.requests.put = self.orig

    def test_grab_info_reads_v1_history_and_book_keys(self):
        info = bridge.grab_info("chaptarr", self.REL)
        self.assertEqual(self.calls[0][1], "http://gluetun:8789/api/v1/history")
        self.assertEqual(self.calls[0][2]["eventType"], 1)
        self.assertEqual(info, {"indexer": "AudioBook Bay (custom) (Prowlarr)", "history_ids": [41],
                                "keys": ["chaptarr:book:7"], "size": 142606336})

    def test_mark_failed_by_history_id_uses_v1(self):
        self.assertTrue(REAL_MARK_FAILED("chaptarr", self.REL, [41]))
        self.assertEqual(self.calls, [("POST", "http://gluetun:8789/api/v1/history/failed/41", None, None)])

    def test_mark_failed_by_name_uses_v1(self):
        self.assertTrue(REAL_MARK_FAILED("chaptarr", self.REL))
        self.assertEqual([c[:2] for c in self.calls], [("GET", "http://gluetun:8789/api/v1/history"),
                                                       ("POST", "http://gluetun:8789/api/v1/history/failed/41")])

    def test_unmonitor_books(self):
        self.assertTrue(REAL_UNMONITOR("chaptarr", ["chaptarr:book:7", "chaptarr:book:9"]))
        self.assertEqual(self.calls, [("PUT", "http://gluetun:8789/api/v1/book/monitor", None,
                                       {"bookIds": [7, 9], "monitored": False})])

    def test_radarr_still_v3(self):
        bridge.ARR = {"radarr": ("http://gluetun:7878", "k")}
        REAL_MARK_FAILED("radarr", "x", [5])
        self.assertEqual(self.calls[0][1], "http://gluetun:7878/api/v3/history/failed/5")


if __name__ == "__main__":
    unittest.main()


class EventLogTest(unittest.TestCase):
    # same fixture and helpers as EngineTest, without re-running its tests
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def test_timeline_of_a_public_transfer(self):
        self.drop("Karuppu 2026 1080p WEB")
        self.loop()
        FAKE.t["h-Karuppu 2026 1080p WEB"]["progress"] = 42.0
        self.loop()
        FAKE.t["h-Karuppu 2026 1080p WEB"]["done"] = True
        self.loop()
        self.loop()
        rows = bridgelog._db().execute(
            "SELECT type, phase FROM events WHERE release=? ORDER BY id", ("Karuppu 2026 1080p WEB",)).fetchall()
        self.assertEqual([r[0] for r in rows], ["added", "phase", "phase", "delivered", "done"])
        self.assertEqual([r[1] for r in rows], ["queued", "downloading", "pulling", "delivered", "done"])

    def test_waiting_reason_logged_once(self):
        FAKE.full_retries = None
        try:
            for _ in range(4):
                FAKE.next_add = Full(1e9)
                if not (self.bh / "Big 2018 2160p.magnet").exists():
                    self.drop("Big 2018 2160p", h="9" * 40)
                bridge.process_new_magnets()
        finally:
            FAKE.full_retries = 5
        n = bridgelog._db().execute("SELECT COUNT(*) FROM events WHERE type='waiting'").fetchone()[0]
        self.assertEqual(n, 1, "a waiting drop is logged when its reason changes, not every poll")

    def test_event_log_failure_never_breaks_a_transfer(self):
        bridgelog._conn = None
        bridgelog.DB_PATH = "/nonexistent/dir/bridge.db"
        self.drop("Resilient 2020 1080p WEB")
        self.loop()
        self.assertIn("Resilient 2020 1080p WEB", self.recs())


class RetryRulesTest(unittest.TestCase):
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def age(self, title, hours, progress):
        """Make a transfer look `hours` old, progressing at progress%/h over the last hour."""
        now = time.time()
        self.save(title, added=now - hours * 3600, last_progress=progress, last_progress_at=now,
                  rate=[[now - 3600, max(progress - 0.5, 0)], [now - 60, progress]])
        FAKE.t["h-" + title]["progress"] = progress

    def test_slow_under_5_percent_dry_run_only_flags(self):
        self.drop("Crawl 2019 1080p WEB")
        self.loop()
        self.age("Crawl 2019 1080p WEB", 2.5, 3.0)
        self.loop()
        r = self.rec("Crawl 2019 1080p WEB")
        self.assertIn("under 5%", r.get("slow_flagged", ""))
        self.assertFalse(r.get("superseded"))
        self.assertEqual(self.marked, [])

    def test_slow_live_fails_public_and_regrabs(self):
        bridge.SLOW_DRY_RUN = False
        self.drop("Crawl 2019 1080p WEB")
        self.loop()
        self.age("Crawl 2019 1080p WEB", 2.5, 3.0)
        self.loop()
        r = self.rec("Crawl 2019 1080p WEB")
        self.assertTrue(r.get("slow") and r.get("superseded"))
        self.assertIn(("cancel", "Crawl 2019 1080p WEB"), FAKE.calls)
        self.assertEqual(self.marked, ["Crawl 2019 1080p WEB"])

    def test_slow_eta_needs_an_hour_of_confirmation(self):
        bridge.SLOW_DRY_RUN = False
        self.drop("Drip 2020 1080p WEB")
        self.loop()
        self.age("Drip 2020 1080p WEB", 3, 40.0)  # 0.5%/h -> 120h left
        self.loop()
        r = self.rec("Drip 2020 1080p WEB")
        self.assertTrue(r.get("slow_since") and not r.get("superseded"), "first sighting only starts the clock")
        self.save("Drip 2020 1080p WEB", slow_since=time.time() - 3700)
        self.loop()
        self.assertTrue(self.rec("Drip 2020 1080p WEB").get("slow"))

    def test_slow_rule_skips_private_by_default(self):
        bridge.SLOW_DRY_RUN = False
        self.drop("Rare 2010 1080p BluRay")
        self.loop()
        self.save("Rare 2010 1080p BluRay", private=True)
        self.age("Rare 2010 1080p BluRay", 5, 1.0)
        self.loop()
        self.assertFalse(self.rec("Rare 2010 1080p BluRay").get("slow_flagged") or
                         self.rec("Rare 2010 1080p BluRay").get("slow"))

    def test_give_up_unmonitors_before_failing_then_drops_later_grabs(self):
        bridge.GIVE_UP_DRY_RUN, bridge.GIVE_UP_AFTER = False, 2
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        orig = bridge.grab_info
        bridge.grab_info = lambda cat, rel: {"indexer": "1337x", "history_ids": [1], "keys": ["radarr:movie:42"]}
        bridge.STALL_TIMEOUT = 0
        try:
            for i, title in enumerate(["Cursed 2001 720p WEB", "Cursed 2001 1080p WEB"]):
                self.drop(title, h=str(i) * 40)
                self.loop()
                self.loop()  # no progress -> stalled -> attempt counted
            self.assertEqual(self.actions[-2:], [("unmonitor", ("radarr:movie:42",)), ("fail", "Cursed 2001 1080p WEB")],
                             "unmonitor must come BEFORE marking failed (which triggers a re-search)")
            self.drop("Cursed 2001 2160p WEB", h="7" * 40)
            bridge.process_new_magnets()
            self.assertFalse((self.bh / "Cursed 2001 2160p WEB.magnet").exists())
            self.assertNotIn("Cursed 2001 2160p WEB", self.recs())
        finally:
            bridge.grab_info, bridge.STALL_TIMEOUT = orig, 2700

    def test_replacement_grab_is_recorded_with_attempt_number(self):
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        orig = bridge.grab_info
        bridge.grab_info = lambda cat, rel: {"indexer": "1337x", "history_ids": [1], "keys": ["radarr:movie:9"]}
        bridge.STALL_TIMEOUT = 0
        try:
            self.drop("Again 2005 720p WEB", h="1" * 40)
            self.loop()
            self.loop()
            self.drop("Again 2005 1080p WEB", h="2" * 40)
            bridge.process_new_magnets()
        finally:
            bridge.grab_info, bridge.STALL_TIMEOUT = orig, 2700
        row = bridgelog._db().execute("SELECT detail FROM events WHERE type='replacement_grabbed'").fetchone()
        self.assertEqual(json.loads(row[0])["attempt"], 2)


class ImportFixTest(unittest.TestCase):
    """check_imports: manual-import only the bridge's own title-mismatch blocks, only to recorded ids."""
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown

    def fake_arr(self, queue, items, episodes=()):
        self.posted = []

        def api(cat, method, path, params=None, body=None, timeout=60):
            if path == "/queue":
                return {"records": queue}
            if path == "/manualimport":
                return items
            if path == "/episode":
                return [e for e in episodes if e["id"] in params["episodeIds"]]
            if method == "POST":
                self.posted.append(body)
                return {}
            raise AssertionError(path)
        bridge.arr_api = api
        bridge._import_checked_at = 0

    def watch(self, cat, release, keys, at=None):
        bridge.STATE_DIR.mkdir(parents=True, exist_ok=True)
        rec = {"tid": "t1", "category": cat, "release_name": release, "title": release, "arr_keys": keys}
        bridge.watch_import(rec, f"/data/downloads/{cat}/{release}")
        if at:
            w = json.loads(bridge._watch_file().read_text())
            w["t1"]["at"] = at
            bridge._watch_file().write_text(json.dumps(w))

    def blocked(self, title, msg):
        return {"title": title, "trackedDownloadState": "importBlocked", "downloadId": "D1",
                "statusMessages": [{"title": title, "messages": [msg]}]}

    def item(self, path, size=1):
        return {"path": path, "size": size, "quality": {"q": 1}, "languages": [], "releaseGroup": "G"}

    def setup_orig(self):
        self.orig = bridge.arr_api
        self.addCleanup(setattr, bridge, "arr_api", self.orig)

    def fake_chaptarr(self, queue, items):
        self.posted = []

        def api(cat, method, path, params=None, body=None, timeout=60):
            if path == "/queue":
                self.assertEqual(params.get("includeUnknownAuthorItems"), "true")
                return {"records": queue}
            if path == "/manualimport":
                return items
            if path == "/edition":
                return [{"id": 90, "monitored": False}, {"id": 91, "monitored": True}]
            if path == "/book/7":
                return {"id": 7, "authorId": 3}
            if method == "POST":
                self.posted.append(body)
                return {}
            raise AssertionError(path)
        bridge.arr_api = api
        bridge._import_checked_at = 0

    def test_chaptarr_no_match_imports_to_the_recorded_book(self):
        # AudioBook Bay M4B without an artist tag: Chaptarr's watch-folder import says NO_MATCH,
        # its manual import maps it right (How to Love Better, 2026-11-29)
        self.setup_orig()
        rel = "How to Love Better - Yung Pueblo [M4B 64 Kbps]"
        self.watch("chaptarr", rel, ["chaptarr:book:7"])
        m4b = {"path": f"/data/downloads/chaptarr/{rel}/a.m4b", "quality": {"q": 12}, "book": {"id": 7},
               "author": {"id": 3}, "editionId": 91}
        cover = {"path": f"/data/downloads/chaptarr/{rel}/cover.jpg", "additionalFile": True, "quality": {}}
        self.fake_chaptarr([self.blocked(rel, "Rejected: NO_MATCH")], [m4b, cover])
        bridge.check_imports()
        (cmd,) = self.posted
        self.assertEqual(cmd["name"], "ManualImport")
        self.assertEqual([(f["bookId"], f["authorId"], f["editionId"], f["downloadId"]) for f in cmd["files"]],
                         [(7, 3, 91, "D1")])

    def test_chaptarr_file_it_put_elsewhere_goes_to_the_one_recorded_book(self):
        self.setup_orig()
        rel = "Some Book - Someone [MP3]"
        self.watch("chaptarr", rel, ["chaptarr:book:7"])
        other = {"path": f"/data/downloads/chaptarr/{rel}/a.mp3", "quality": {"q": 2}, "book": {"id": 99},
                 "author": {"id": 50}, "editionId": 5}
        self.fake_chaptarr([self.blocked(rel, "Unknown Author")], [other])
        bridge.check_imports()
        self.assertEqual([(f["bookId"], f["authorId"], f["editionId"]) for f in self.posted[0]["files"]],
                         [(7, 3, 91)])

    def test_series_title_mismatch_imports_recorded_episodes_only(self):
        self.setup_orig()
        rel = "Rewired.with.Joe.Dispenza.S01.1080p-SKYFiRE"
        eps = [{"id": 101, "seasonNumber": 1, "episodeNumber": 1, "seriesId": 14},
               {"id": 102, "seasonNumber": 1, "episodeNumber": 2, "seriesId": 14}]
        d = f"/data/downloads/sonarr/{rel}/"
        self.fake_arr([self.blocked(rel, "Series title mismatch; automatic import is not possible.")],
                      [self.item(d + "rewired.s01e01.mkv"), self.item(d + "rewired.s01e02.mkv"),
                       self.item(d + "rewired.s01e03.mkv"), self.item(d + "sample/rewired.s01e01.sample.mkv"),
                       self.item(d + "rewired.s01e01.nfo")], eps)
        self.watch("sonarr", rel, ["sonarr:episode:101", "sonarr:episode:102"])
        bridge.check_imports()
        self.assertEqual(len(self.posted), 1)
        files = self.posted[0]["files"]
        self.assertEqual([(f["path"].rsplit("/", 1)[1], f["episodeIds"], f["seriesId"]) for f in files],
                         [("rewired.s01e01.mkv", [101], 14), ("rewired.s01e02.mkv", [102], 14)])
        self.assertEqual(files[0]["downloadId"], "D1")
        self.assertEqual(self.posted[0]["importMode"], "auto")
        bridge.check_imports()  # throttled + spaced retries: no second import right away
        self.assertEqual(len(self.posted), 1)

    def test_movie_picks_largest_video_for_recorded_movie(self):
        self.setup_orig()
        rel = "Veerabhadrudu 2026 1080p WEB"
        d = f"/data/downloads/radarr/{rel}/"
        self.fake_arr([self.blocked(rel, "Unknown Movie")],
                      [self.item(d + "a.mkv", 5), self.item(d + "b.mkv", 9)])
        self.watch("radarr", rel, ["radarr:movie:77"])
        bridge.check_imports()
        self.assertEqual([(f["path"], f["movieId"]) for f in self.posted[0]["files"]], [(d + "b.mkv", 77)])

    def test_other_block_reasons_are_left_alone(self):
        self.setup_orig()
        rel = "Heart Beat S03E33 1080p"
        self.fake_arr([self.blocked(rel, "Episode has a TBA title and recently aired")], [])
        self.watch("sonarr", rel, ["sonarr:episode:1"])
        bridge.check_imports()
        self.assertEqual(self.posted, [])
        self.assertIn("t1", json.loads(bridge._watch_file().read_text()))

    def test_tba_block_refreshes_the_series_hourly_never_forces(self):
        self.setup_orig()
        rel = "Heart Beat (2024) S03E37-E40 1080p"
        q = dict(self.blocked(rel, "Episode has a TBA title and recently aired"), seriesId=17)
        self.fake_arr([q], [])
        self.watch("sonarr", rel, ["sonarr:episode:1"], at=time.time() - bridge.TBA_REFRESH_INTERVAL - 1)
        bridge.check_imports()
        self.assertEqual(self.posted, [{"name": "RefreshSeries", "seriesId": 17}])
        bridge._import_checked_at = 0
        bridge.check_imports()  # within the interval: no second refresh
        self.assertEqual(len(self.posted), 1)

    def test_entry_dropped_once_gone_from_queue(self):
        self.setup_orig()
        self.fake_arr([], [])
        self.watch("radarr", "X 2026 1080p", ["radarr:movie:1"], at=time.time() - 3600)
        bridge.check_imports()
        self.assertEqual(json.loads(bridge._watch_file().read_text()), {})

    def test_no_keys_no_watch(self):
        bridge.STATE_DIR.mkdir(parents=True, exist_ok=True)
        bridge.watch_import({"tid": "t", "category": "radarr", "title": "x"}, "/d")
        self.assertFalse(bridge._watch_file().exists())


class FollowModeTest(unittest.TestCase):
    """Bridge side of follow mode: steps while downloading, the final pull waits for a running step."""
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def arm(self):
        self.calls = []
        saved = (bridge.FOLLOW, bridge.FOLLOW_INTERVAL, bridge.FOLLOW_MIN, Fake.follows)
        bridge.FOLLOW, bridge.FOLLOW_INTERVAL, bridge.FOLLOW_MIN, Fake.follows = "all", 0, 0, True
        bridge.FOLLOW_AT.clear()
        FAKE.prepare_follow = lambda rec, stage: {"kind": "follow", "new_bytes": 1, "pieces": [1]}
        orig = Fake.pull

        def pull(be, rec, plan, dest, cancel=None):
            if isinstance(plan, dict) and plan.get("kind") == "follow":
                self.calls.append("step")
                return {"verified": 3, "bad": 1, "bytes": 100, "left": 5}
            self.calls.append("final")
            return orig(be, rec, plan, dest, cancel)
        Fake.pull = pull

        def undo():
            bridge.FOLLOW, bridge.FOLLOW_INTERVAL, bridge.FOLLOW_MIN, Fake.follows = saved
            Fake.pull = orig
            del FAKE.prepare_follow
            while not puller._q.empty():  # never leak a queued job into the next test
                puller._q.get_nowait()
        self.addCleanup(undo)

    def test_steps_while_downloading_then_final_pull(self):
        self.arm()
        self.drop("Follow Me 2026 1080p WEB")
        self.loop()  # added, and already downloading -> a step is queued and run
        self.loop()  # step result recorded, another step
        self.assertEqual(self.calls, ["step", "step"])
        self.assertEqual(self.rec("Follow Me 2026 1080p WEB")["followed"], 100)
        FAKE.t["h-Follow Me 2026 1080p WEB"]["done"] = True
        self.loop()  # DONE: the finished step is forgotten, the final pull runs
        self.loop()  # delivered
        self.assertEqual(self.calls[-1], "final")
        self.assertTrue((bridge.DATA / "downloads" / "radarr" / "Follow Me 2026 1080p WEB" / "movie.mkv").exists())

    def test_final_pull_waits_for_a_running_step(self):
        self.arm()
        FAKE.prepare_follow = lambda rec, stage: None  # nothing ready yet: no step on the first loop
        self.drop("Wait For It 2026 1080p WEB")
        self.loop()
        rec = self.rec("Wait For It 2026 1080p WEB")
        FAKE.t["h-Wait For It 2026 1080p WEB"]["done"] = True
        job = puller.submit(FAKE, rec, {"kind": "follow"}, bridge.INCOMING / "radarr" / "x", kind="follow")
        bridge.check_completions()  # DONE, but a step is still queued: no final pull yet
        self.assertIs(puller.get(rec["tid"]), job)
        puller.run_pending()
        self.loop()  # step done -> final pull queued and run
        self.loop()
        self.assertEqual(self.calls, ["step", "final"])

    def test_interval_is_honoured_across_loops(self):
        self.arm()
        bridge.FOLLOW_INTERVAL = 3600
        self.drop("Slow Poke 2026 1080p WEB")
        for _ in range(4):
            self.loop()
        self.assertEqual(self.calls, ["step"], "one check per FOLLOW_INTERVAL, though recs are re-read")

    def test_off_by_default_and_private_only_when_private(self):
        self.arm()
        bridge.FOLLOW = "private"
        self.drop("Public One 2026 1080p WEB")
        self.loop()
        self.loop()
        self.assertEqual(self.calls, [], "public transfer, FOLLOW=private: no steps")

class PublicTrackersTest(unittest.TestCase):
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def test_magnet_dedupe(self):
        m = "magnet:?xt=urn:btih:" + "a" * 40 + "&tr=udp%3A%2F%2Ftracker.one%3A1337%2Fannounce"
        out, n = trackers.add_to_magnet(m, PUBLIC_LIST)
        self.assertEqual(n, 1)
        self.assertEqual(out.count("tracker.one"), 1)
        self.assertIn("tracker.two", out)

    def test_public_magnet_gets_trackers(self):
        self.drop("Public 2020 1080p WEB")
        bridge.process_new_magnets()
        self.assertIn("tracker.two", FAKE.added_magnets[0])

    def test_private_indexer_magnet_untouched(self):
        orig = bridge.grab_info
        bridge.ARR = {"radarr": ("http://radarr.invalid", "k")}
        bridge.grab_info = lambda cat, rel: {"indexer": "HD-Space (Prowlarr)", "history_ids": [1], "keys": []}
        try:
            self.drop("PrivMag 2021 1080p WEB")
            bridge.process_new_magnets()
        finally:
            bridge.grab_info = orig
        self.assertNotIn("tracker.one", FAKE.added_magnets[0])
        self.assertTrue(self.rec("PrivMag 2021 1080p WEB").get("private"))

    def _torrent(self, name, private):
        import hashlib
        def be(x):
            if isinstance(x, int): return b"i%de" % x
            if isinstance(x, str): x = x.encode()
            if isinstance(x, bytes): return b"%d:%s" % (len(x), x)
            if isinstance(x, dict): return b"d" + b"".join(be(k) + be(x[k]) for k in sorted(x)) + b"e"
        info = {"name": name, "piece length": 16384, "pieces": hashlib.sha1(b"x").digest(), "length": 1}
        if private:
            info["private"] = 1
        (self.bh / f"{name}.torrent").write_bytes(be({"announce": "http://t.invalid/a", "info": info}))

    def test_private_torrent_never_gets_trackers(self):
        self._torrent("Priv 2019 1080p BluRay", private=True)
        bridge.process_new_magnets()
        self.assertEqual(FAKE.extra, [])
        self.assertTrue(self.rec("Priv 2019 1080p BluRay").get("private"))

    def test_public_torrent_file_gets_trackers(self):
        self._torrent("Pub 2019 1080p BluRay", private=False)
        bridge.process_new_magnets()
        self.assertEqual(FAKE.extra, ["Pub 2019 1080p BluRay"])

    def test_list_fetch_failure_uses_cache(self):
        import importlib
        real = importlib.reload(trackers)
        try:
            real.CACHE = self.tmp / "trackers.txt"
            real.CACHE.write_text("udp://cached:1/announce\n")
            import os as _os
            _os.utime(real.CACHE, (0, 0))  # stale -> a refresh is attempted
            real.URL = "http://127.0.0.1:9/nothing"  # refused
            self.assertEqual(real.get(), ["udp://cached:1/announce"])
        finally:
            real.get = lambda: list(PUBLIC_LIST)


class FailFastTest(unittest.TestCase):
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def dead(self, title, swarm=None):
        self.drop(title)
        self.loop()
        self.save(title, added=time.time() - 900)
        if swarm is not None:
            FAKE.t["h-" + title]["swarm"] = swarm

    def test_dry_run_only_flags(self):
        self.dead("Dead 2011 1080p WEB", {"metadata": False, "seeds": None})
        self.loop()
        r = self.rec("Dead 2011 1080p WEB")
        self.assertIn("no metadata", r.get("failfast_flagged", ""))
        self.assertFalse(r.get("superseded"))

    def test_live_fails_zero_seeds(self):
        bridge.FAILFAST_DRY_RUN = False
        self.dead("Dead 2012 1080p WEB", {"metadata": True, "seeds": 0})
        self.loop()
        r = self.rec("Dead 2012 1080p WEB")
        self.assertTrue(r.get("dead") and r.get("superseded"))
        self.assertEqual(self.marked, ["Dead 2012 1080p WEB"])

    def test_started_download_is_alive(self):
        bridge.FAILFAST_DRY_RUN = False
        self.dead("Alive 2013 1080p WEB", {"metadata": True, "seeds": 0})
        self.save("Alive 2013 1080p WEB", last_progress=0.4)
        FAKE.t["h-Alive 2013 1080p WEB"]["progress"] = 0.4
        self.loop()
        self.assertFalse(self.rec("Alive 2013 1080p WEB").get("dead"))

    def test_private_is_skipped(self):
        bridge.FAILFAST_DRY_RUN = False
        self.dead("PrivDead 2014 1080p WEB", {"metadata": False, "seeds": 0})
        self.save("PrivDead 2014 1080p WEB", private=True)
        self.loop()
        self.assertFalse(self.rec("PrivDead 2014 1080p WEB").get("dead"))


class SeedrSwarmTest(unittest.TestCase):
    def test_seedr_swarm_from_transfer_entry(self):
        os.environ.setdefault("SEEDR_EMAIL", "x")
        os.environ.setdefault("SEEDR_PASSWORD", "y")
        import backends.seedr as sd
        b = sd.SeedrBackend()
        sd.list_folder = lambda folder_id="": {"folders": [], "files": [], "torrents": [
            {"id": 1, "name": "A", "progress": 0, "size": 0, "seeders": 0},
            {"id": 2, "name": "B", "progress": 0, "size": 700 * 2**20, "seeders": 0},
            {"id": 3, "name": "C", "progress": 3, "size": 700 * 2**20, "seeders": "12"}]}
        b.begin_loop([])
        self.assertEqual(b.swarm({"title": "A", "user_torrent_id": 1}), {"metadata": False, "seeds": 0})
        self.assertEqual(b.swarm({"title": "B", "user_torrent_id": 2}), {"metadata": True, "seeds": 0})
        self.assertEqual(b.swarm({"title": "C", "user_torrent_id": 3}), {"metadata": True, "seeds": 12})
        self.assertIsNone(b.swarm({"title": "gone", "user_torrent_id": 9}))


class StatusPageTest(unittest.TestCase):
    setUp, tearDown = EngineTest.setUp, EngineTest.tearDown
    drop, recs, rec, save, loop = EngineTest.drop, EngineTest.recs, EngineTest.rec, EngineTest.save, EngineTest.loop

    def test_status_and_escaping(self):
        import bridgeweb
        evil = "Evil <img src=x onerror=alert(1)> 2020 1080p WEB"
        self.drop(evil)
        self.loop()
        FAKE.t["h-" + evil]["progress"] = 12.5
        self.loop()
        self.drop("Waiting 2021 1080p WEB", h="w" * 40)  # not processed yet -> shows as waiting
        s = bridgeweb.status()
        self.assertEqual(s["active"][0]["phase"], "downloading")
        self.assertEqual(s["active"][0]["progress"], 12.5)
        self.assertEqual(len(s["waiting"]), 1)
        page = bridgeweb.page()
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)
        code, ctype, body = bridgeweb.handle("/bridge/status.json")
        self.assertEqual((code, ctype), (200, "application/json"))
        json.loads(body)
        tid = self.rec(evil)["tid"]
        code, _, body = bridgeweb.handle(f"/bridge/transfer/{tid}")
        self.assertEqual(code, 200)
        self.assertIn("added", body)
        self.assertNotIn("<img", body)
