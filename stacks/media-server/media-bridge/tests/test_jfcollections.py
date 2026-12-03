import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jfcollections as jc  # noqa: E402

RULES = {r["name"]: r for r in jc.RULES}
TELUGU = RULES["Telugu"]


def movie(mid, orig, audio, date="2026-11-01T00:00:00Z", where=("India",), path=None, versions=None):
    srcs = versions if versions is not None else [audio]
    return {"Id": mid, "Name": mid, "OriginalLanguage": orig, "ProductionLocations": list(where),
            "DateCreated": date, "Path": path or f"/data/media/movies-new/{mid}/{mid}.mkv",
            "MediaSources": [{"MediaStreams": [{"Type": "Audio", "Language": a} for a in s]
                              + [{"Type": "Subtitle", "Language": "tel"}]} for s in srcs]}


class TeluguRule(unittest.TestCase):
    def member(self, it):
        return jc.is_telugu(it) and not jc.excluded_path(it)

    def test_telugu_original_with_telugu_track(self):
        self.assertTrue(self.member(movie("a", "te", ["tel"])))

    def test_telugu_original_untagged_or_mistagged_is_in(self):
        self.assertTrue(self.member(movie("khaleja", "te", ["und"])))
        self.assertTrue(self.member(movie("meb", "te", ["eng"])))  # English-tagged YouTube rip
        self.assertTrue(self.member(movie("bare", "te", [])))

    def test_telugu_original_dub_only_file_is_out(self):
        self.assertFalse(self.member(movie("cocoons", "te", ["tam", "hin"])))
        self.assertFalse(self.member(movie("kiku", "te", ["hin", "mal", "tam"])))

    def test_indian_dub_needs_telugu_audio(self):
        self.assertTrue(self.member(movie("drones", "ta", ["tam", "tel"])))
        self.assertTrue(self.member(movie("ramayana", "hi", ["tel"])))  # Hindi counts as regional
        self.assertFalse(self.member(movie("iniyum", "ml", ["mal"])))
        self.assertFalse(self.member(movie("scene", "ta", ["und"])))

    def test_telugu_subtitles_alone_dont_count(self):
        self.assertFalse(self.member(movie("sub", "hi", ["hin"])))  # movie() always adds a tel subtitle

    def test_hollywood_with_telugu_audio_is_out(self):
        self.assertFalse(self.member(movie("endgame", "en", ["eng", "hin", "tam", "tel"], where=("United States of America",))))
        # no original language: falls back to the production country
        self.assertFalse(self.member(movie("hp", None, ["hin", "tam", "tel"], where=("United Kingdom",))))
        self.assertTrue(self.member(movie("tula", None, ["tel"], where=("India",))))

    def test_non_english_foreign_film_with_telugu_track_is_in(self):
        self.assertTrue(self.member(movie("anime", "ja", ["jpn", "tel"], where=("Japan",))))
        self.assertFalse(self.member(movie("anime2", "ja", ["jpn", "eng"], where=("Japan",))))
        self.assertTrue(self.member(movie("nolang", None, ["tel"], where=("Korea",))))

    def test_any_version_counts(self):
        self.assertTrue(self.member(movie("two", "ta", None, versions=[["tam"], ["tel"]])))

    def test_private_library_is_out(self):
        self.assertFalse(self.member(movie("p", "te", ["tel"], path="/data/media/movies-private/p/p.mkv")))
        self.assertFalse(self.member(movie("q", "te", ["tel"], path="/data/media/movies-private-new/q/q.mkv")))
        self.assertTrue(self.member(movie("r", "te", ["tel"], path="/data/media/movies/r/r.mkv")))


class OtherRules(unittest.TestCase):
    def ids(self, name, items):
        return jc.wanted(items, RULES[name])

    def test_hollywood(self):
        items = [movie("endgame", "en", ["eng", "tel"], where=("United States of America",)),
                 movie("telonly", "en", ["tel"], where=("United States of America",)),
                 movie("hp", None, ["hin", "tam", "tel"], where=("United Kingdom",)),
                 movie("fin", "fi", ["eng", "fin"], where=("Finland",)),
                 movie("anime", "ja", ["jpn", "tel"], where=("Japan",)),
                 movie("rrr", "te", ["tel", "eng"]),
                 movie("indian-nolang", None, ["eng"], where=("India",))]
        self.assertEqual(sorted(self.ids("Hollywood", items)), ["endgame", "fin", "hp", "telonly"])

    def test_language_tiles_are_originals_only(self):
        items = [movie("ta1", "ta", ["tam"]), movie("ta-dub", "te", ["tel", "tam"]),
                 movie("hi1", "hi", ["hin"]), movie("ml1", "ml", ["mal"]), movie("kn1", "kn", ["kan"]),
                 movie("mr1", "mr", ["mar"]), movie("ta-priv", "ta", ["tam"], path="/data/media/movies-private/x/x.mkv")]
        self.assertEqual(self.ids("Tamil", items), ["ta1"])
        self.assertEqual(self.ids("Hindi", items), ["hi1"])
        self.assertEqual(self.ids("Malayalam", items), ["ml1"])
        self.assertEqual(self.ids("Kannada", items), ["kn1"])
        self.assertEqual(self.ids("Marathi", items), ["mr1"])

    def test_shows_are_series_under_tv(self):
        items = [{"Id": "hb", "Name": "Heart Beat", "Type": "Series", "Path": "/data/media/tv/Heart Beat",
                  "DateCreated": "2026-09-22"},
                 {"Id": "loki", "Name": "Loki", "Type": "Series", "Path": "/data/media/tv/Loki",
                  "DateCreated": "2026-11-19"},
                 {"Id": "cs", "Name": "CS329A", "Type": "Series", "Path": "/data/media/courses/CS329A",
                  "DateCreated": "2026-12-01"}]
        self.assertEqual(self.ids("Shows", items), ["loki", "hb"])

    def test_tiles_are_the_seven_languages_in_order(self):
        self.assertEqual(jc.TILES["members"],
                         ["Telugu", "Hollywood", "Tamil", "Hindi", "Malayalam", "Kannada", "Marathi"])
        names = {r["name"] for r in jc.RULES}
        self.assertTrue(set(jc.TILES["members"]) <= names)


class Ordering(unittest.TestCase):
    def test_newest_first_then_name(self):
        items = [movie("old", "te", ["tel"], date="2026-09-01T00:00:00Z"),
                 movie("new", "ta", ["tel"], date="2026-11-30T00:00:00Z"),
                 movie("b-same", "te", ["tel"], date="2026-10-01T00:00:00Z"),
                 movie("a-same", "te", ["tel"], date="2026-10-01T00:00:00Z"),
                 movie("hollywood", "en", ["tel"], date="2026-12-01T00:00:00Z", where=("United States",))]
        self.assertEqual(jc.wanted(items, TELUGU), ["new", "a-same", "b-same", "old"])


class FakeJellyfin:
    """Collections keep insertion order (DisplayOrder=Default), like Jellyfin 12.4 does."""

    def __init__(self, cols=None, order="PremiereDate"):
        self.cols = cols or {}
        self.order = {cid: order for cid in self.cols}
        self.calls = []

    def __call__(self, method, path, params=None, json=None, **kw):
        self.calls.append((method, path))
        ids = [i for i in (params or {}).get("Ids", "").split(",") if i]
        if path == "Items" and method == "GET":
            return {"Items": [{"Id": cid, "Name": cid} for cid in self.cols]}
        if path == "Collections" and method == "POST":
            self.cols[params["Name"]] = list(ids)
            self.order[params["Name"]] = "PremiereDate"
            return {"Id": params["Name"]}
        if path.startswith("Collections/"):
            cid = path.split("/")[1]
            if method == "POST":
                self.cols[cid] += [i for i in ids if i not in self.cols[cid]]
            else:
                self.cols[cid] = [i for i in self.cols[cid] if i not in ids]
            return None
        if path.startswith("Users/u/Items/"):
            cid = path.rsplit("/", 1)[1]
            return {"Id": cid, "Name": cid, "DisplayOrder": self.order[cid]}
        if path == "Users/u/Items" and "ParentId" in (params or {}):
            return {"Items": [{"Id": i} for i in self.cols[params["ParentId"]]]}
        if path == "Users/u/Items":  # BoxSet listing
            return {"Items": [{"Id": cid, "Name": cid} for cid in self.cols]}
        if path.startswith("Items/") and method == "POST":
            self.order[path.split("/")[1]] = json["DisplayOrder"]
            return None
        raise AssertionError(f"unexpected call {method} {path}")


class Sync(unittest.TestCase):
    ITEMS = [movie("m1", "te", ["tel"], date="2026-11-01T00:00:00Z"),
             movie("m2", "ta", ["tel"], date="2026-11-20T00:00:00Z"),
             movie("m3", "te", ["tel"], date="2026-11-10T00:00:00Z")]

    def run_sync(self, fake, items):
        jc.sync_collection("u", "Telugu", jc.wanted(items, TELUGU), jc.collections("u", fake), fake)

    def test_creates_newest_first_with_default_order(self):
        fake = FakeJellyfin()
        self.run_sync(fake, self.ITEMS)
        self.assertEqual(fake.cols["Telugu"], ["m2", "m3", "m1"])
        self.assertEqual(fake.order["Telugu"], "Default")

    def test_new_movie_goes_to_the_front(self):
        fake = FakeJellyfin({"Telugu": ["m2", "m3", "m1"]}, order="Default")
        new = movie("m4", "kn", ["kan", "tel"], date="2026-11-30T00:00:00Z")
        self.run_sync(fake, self.ITEMS + [new])
        self.assertEqual(fake.cols["Telugu"], ["m4", "m2", "m3", "m1"])

    def test_gone_movie_is_dropped_and_order_fixed(self):
        fake = FakeJellyfin({"Telugu": ["m1", "gone", "m2", "m3"]})
        self.run_sync(fake, self.ITEMS)
        self.assertEqual(fake.cols["Telugu"], ["m2", "m3", "m1"])
        self.assertEqual(fake.order["Telugu"], "Default")

    def test_unchanged_makes_no_writes(self):
        fake = FakeJellyfin({"Telugu": ["m2", "m3", "m1"]}, order="Default")
        self.run_sync(fake, self.ITEMS)
        self.assertFalse([c for c in fake.calls if c[0] in ("POST", "DELETE")])

    def test_never_emptied_when_nothing_matches(self):
        fake = FakeJellyfin({"Telugu": ["m2", "m3", "m1"]}, order="Default")
        self.run_sync(fake, [movie("x", "en", ["eng"], where=("United States",))])
        self.assertEqual(fake.cols["Telugu"], ["m2", "m3", "m1"])

    def test_empty_listing_skips_everything(self):
        with mock.patch.object(jc, "user_id", return_value="u"), \
                mock.patch.object(jc, "library", return_value=[]), \
                mock.patch.object(jc, "sync_collection") as sc:
            jc.sync_once()
        sc.assert_not_called()

    def test_only_the_moved_tail_is_rewritten(self):
        fake = FakeJellyfin({"Telugu": ["m2", "m3", "m1"]}, order="Default")
        jc.apply_order("u", "Telugu", ["m2", "m3", "m5", "m1"], fake)
        self.assertEqual(fake.cols["Telugu"], ["m2", "m3", "m5", "m1"])
        removed = [c for c in fake.calls if c[0] == "DELETE"]
        self.assertEqual(len(removed), 1)  # only m1 taken out, m2/m3 untouched

    def test_full_pass_builds_the_tile_collection_in_order(self):
        fake = FakeJellyfin()
        series = [{"Id": "s1", "Name": "s1", "Type": "Series", "Path": "/data/media/tv/s1", "DateCreated": "2026-11-01"}]
        movies = [dict(m, Type="Movie") for m in self.ITEMS] + [
            dict(movie("e1", "en", ["eng"], where=("United States",)), Type="Movie")]
        with mock.patch.object(jc, "jellyfin", side_effect=fake), \
                mock.patch.object(jc, "user_id", return_value="u"), \
                mock.patch.object(jc, "library", side_effect=lambda uid, kind="Movie": movies if kind == "Movie" else series):
            jc.sync_once()
        self.assertEqual(fake.cols["Languages"], ["Telugu", "Hollywood", "Tamil"])  # only the non-empty ones
        self.assertEqual(fake.cols["Shows"], ["s1"])

    def test_big_lists_are_batched_in_order(self):
        items = [movie(f"m{i:03d}", "te", ["tel"], date=f"2026-01-01T00:00:{i % 60:02d}Z") for i in range(100)]
        fake = FakeJellyfin()
        self.run_sync(fake, items)
        self.assertEqual(fake.cols["Telugu"], jc.wanted(items, TELUGU))
        self.assertEqual(len(fake.cols["Telugu"]), 100)


class RowRefresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(jc, "DIRTY", pathlib.Path(self.tmp.name) / "dirty")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    @staticmethod
    def at(hour):
        return time.mktime((2026, 12, 3, hour, 30, 0, 0, 0, -1))

    def test_a_change_marks_dirty_and_no_change_does_not(self):
        fake = FakeJellyfin({"Telugu": ["m2", "m3", "m1"]}, order="Default")
        jc.apply_order("u", "Telugu", ["m2", "m3", "m1"], fake)
        self.assertFalse(jc.DIRTY.exists())
        jc.apply_order("u", "Telugu", ["m4", "m2", "m3", "m1"], fake)
        self.assertTrue(jc.DIRTY.exists())

    def test_window(self):
        with mock.patch.object(jc, "RESTART_HOURS", "2-8"):
            self.assertTrue(jc.in_window(self.at(2)))
            self.assertTrue(jc.in_window(self.at(7)))
            self.assertFalse(jc.in_window(self.at(8)))
            self.assertFalse(jc.in_window(self.at(19)))
        with mock.patch.object(jc, "RESTART_HOURS", "23-5"):
            self.assertTrue(jc.in_window(self.at(23)))
            self.assertTrue(jc.in_window(self.at(1)))
            self.assertFalse(jc.in_window(self.at(12)))

    def run_due(self, hour, sessions):
        restart = mock.Mock()
        jf = mock.Mock(return_value=sessions)
        with mock.patch.object(jc, "RESTART_HOURS", "2-8"), mock.patch.object(jc, "RESTART", True):
            done = jc.restart_if_due(now=self.at(hour), jf=jf, restart=restart)
        return done, restart

    def test_restarts_at_night_when_dirty_and_idle(self):
        jc.mark_dirty()
        done, restart = self.run_due(3, [{"UserName": "rosurya"}])
        self.assertTrue(done)
        restart.assert_called_once_with(jc.JF_CONTAINER)
        self.assertFalse(jc.DIRTY.exists())

    def test_waits_while_someone_watches(self):
        jc.mark_dirty()
        done, restart = self.run_due(3, [{"UserName": "Akhil", "NowPlayingItem": {"Name": "x"}}])
        self.assertFalse(done)
        restart.assert_not_called()
        self.assertTrue(jc.DIRTY.exists())

    def test_never_by_day_or_when_clean(self):
        jc.mark_dirty()
        self.assertFalse(self.run_due(19, [])[0])
        jc.DIRTY.unlink()
        self.assertFalse(self.run_due(3, [])[0])

    def test_failed_restart_keeps_the_marker(self):
        jc.mark_dirty()
        restart = mock.Mock(side_effect=RuntimeError("docker down"))
        with mock.patch.object(jc, "RESTART_HOURS", "2-8"), mock.patch.object(jc, "RESTART", True), \
                self.assertRaises(RuntimeError):
            jc.restart_if_due(now=self.at(3), jf=mock.Mock(return_value=[]), restart=restart)
        self.assertTrue(jc.DIRTY.exists())


if __name__ == "__main__":
    unittest.main()
