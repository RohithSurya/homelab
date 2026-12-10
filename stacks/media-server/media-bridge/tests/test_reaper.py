import datetime
import os
import unittest
from unittest import mock

for k, v in {"JELLYFIN_URL": "http://jf", "JELLYFIN_API_KEY": "k",
             "RADARR_URL": "http://ra", "RADARR_API_KEY": "k", "DRY_RUN": "false"}.items():
    os.environ.setdefault(k, v)

import reaper  # noqa: E402

UTC = datetime.timezone.utc


def ago(days):
    return datetime.datetime.now(UTC) - datetime.timedelta(days=days)


def movie(mid, tmdb, file_added, tags=()):
    return {"id": mid, "tmdbId": tmdb, "title": f"m{mid}", "year": 2026, "hasFile": True,
            "tags": list(tags), "movieFile": {"dateAdded": file_added.isoformat().replace("+00:00", "Z")}}


# Radarr tags as Seerr creates them ("<seerr id>-<name>", lower-cased by Radarr) + an unrelated one
TAGS = {1: "1-rosurya", 2: "2-aravind", 3: "4k", 4: "7-somebody-else"}
ALL_USERS = [("u1", "rosurya"), ("u2", "Aravind")]


class ReapTest(unittest.TestCase):
    def run_reap(self, played, movies, aravind=None, resumable=()):
        """played: rosurya's {tmdb: date}; aravind: Aravind's; resumable: tmdbs Aravind is part-way through."""
        deleted = []
        per_user = {"u1": played, "u2": aravind or {}}
        with mock.patch.object(reaper, "jf_users", return_value=[("u1", "rosurya")]), \
             mock.patch.object(reaper, "jf_all_users", return_value=ALL_USERS), \
             mock.patch.object(reaper, "jf_played_movies", side_effect=lambda uid: per_user[uid]), \
             mock.patch.object(reaper, "jf_resumable_movies",
                               side_effect=lambda uid: set(resumable) if uid == "u2" else set()), \
             mock.patch.object(reaper, "radarr_tags", return_value=TAGS), \
             mock.patch.object(reaper, "radarr_movies_by_tmdb",
                               return_value={m["tmdbId"]: m for m in movies}), \
             mock.patch.object(reaper, "delete_movie", side_effect=deleted.append), \
             mock.patch.object(reaper, "notify"), mock.patch.object(reaper, "log"):
            reaper.reap()
        return deleted

    def test_watched_long_ago_is_deleted(self):
        self.assertEqual(self.run_reap({1: ago(30)}, [movie(10, 1, ago(60))]), [10])

    def test_redownloaded_after_watch_is_kept(self):
        # watched 30 days ago, deleted, grabbed again 2 days ago
        self.assertEqual(self.run_reap({1: ago(30)}, [movie(10, 1, ago(2))]), [])

    def test_rewatched_redownload_follows_grace(self):
        self.assertEqual(self.run_reap({1: ago(20)}, [movie(10, 1, ago(25))]), [10])
        self.assertEqual(self.run_reap({1: ago(5)}, [movie(10, 1, ago(25))]), [])

    def test_missing_file_date_keeps_old_behaviour(self):
        m = movie(10, 1, ago(2))
        m["movieFile"] = {}
        self.assertEqual(self.run_reap({1: ago(30)}, [m]), [10])


class RequestedTest(ReapTest):
    """Movies Aravind requested in Seerr follow him, not rosurya (user, 2026-12-10)."""

    def test_rosurya_watching_does_not_delete_his_request(self):
        self.assertEqual(self.run_reap({1: ago(30)}, [movie(10, 1, ago(40), tags=[2])]), [])

    def test_deleted_15_days_after_requester_watched(self):
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(40), tags=[2])], aravind={1: ago(16)}), [10])

    def test_kept_inside_grace_after_requester_watched(self):
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(40), tags=[2])], aravind={1: ago(5)}), [])

    def test_unwatched_request_goes_after_60_days(self):
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(61), tags=[2])]), [10])
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(59), tags=[2])]), [])

    def test_part_way_through_is_kept_past_60_days(self):
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(90), tags=[2])], resumable=[1]), [])

    def test_watch_of_an_older_copy_does_not_count(self):
        # Aravind watched an earlier copy 30 days ago; this file came 20 days ago -> wait for 60d
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(20), tags=[2])], aravind={1: ago(30)}), [])

    def test_request_by_quorum_user_keeps_normal_rule(self):
        self.assertEqual(self.run_reap({1: ago(30)}, [movie(10, 1, ago(40), tags=[1])]), [10])
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(90), tags=[1])]), [])  # no 60-day rule

    def test_unknown_or_unrelated_tags_keep_normal_rule(self):
        self.assertEqual(self.run_reap({1: ago(30)}, [movie(10, 1, ago(40), tags=[3, 4])]), [10])
        self.assertEqual(self.run_reap({}, [movie(10, 1, ago(90), tags=[3, 4])]), [])

    def test_tag_key_matches_seerr(self):
        self.assertEqual(reaper.tag_key("Aravind"), "aravind")
        self.assertEqual(reaper.tag_key("  José  Kumar!"), "jose-kumar")


if __name__ == "__main__":
    unittest.main()
