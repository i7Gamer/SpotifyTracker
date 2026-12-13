# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One signed-in user's on-demand mix, from plays to each playlist format."""
import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from _app_factory import AppTestCase
from conftest import RecordingConnection, makeDatabaseWithData, normalizeTrackForTest
from Database.db import SYNTHETIC_FALLBACK_REASON
from Database.Importers.StreamingHistoryImporter import Importer
from Database.Spotify import Spotify
from services.export import generateJsonExport

DAY = 86400
# 00:30 the following day for this listener.
LAST = datetime.fromisoformat("2024-01-01T23:30:00+00:00").timestamp()
NOW = LAST + 180 * DAY
MIX = "/forgotten-favorites"


class TestForgottenFavorites(AppTestCase):
    def setUp(self):
        self.db = makeDatabaseWithData(Path(":memory:"), {}, [], username="alice")
        self.addCleanup(self.db.repo.connectionManager.close)
        self.db.tz = ZoneInfo("Europe/Zurich")
        self.repo = self.db.repo
        self.repo.upsertUser("alice", "alice@example.com")
        self.repo.upsertUser("bob", "bob@example.com")

    def seed(self, key, count=2, last=LAST, username="alice", **kwargs):
        self.repo.upsertTrack(normalizeTrackForTest({
            "id": key, "name": key, "artists": [{"id": "art", "name": "Artist"}],
            "duration": 200000, **kwargs,
        }))
        for i in range(count):
            self.repo.insertPlay(username, key, last - i * DAY, 200000)
        self.repo.commit()

    def client(self):
        self.dash = self._makeApp()
        self.dbs = {"alice": self.db}
        return self._loginAs()

    def test_exact_cutoff_floor_admin_completion_and_local_date(self):
        self.seed("eligible", count=1)
        self.seed("below", count=1)
        self.seed("recent", last=LAST + 1)
        self.seed("skipped", count=1)
        for key, ms in (("eligible", 160000), ("below", 159999)):
            self.repo.insertPlay("alice", key, LAST - DAY, ms)
        self.repo.insertPlay("alice", "skipped", LAST - DAY, 200000, is_skip=1)
        self.repo.insertPlay("alice", "eligible", NOW - 1, 200000, is_skip=1)
        self.repo.insertPlay("alice", "eligible", NOW - 2, 159999)
        with patch.object(self.repo, "getCompletionCompletePercent", return_value=80):
            songs = self.db.getForgottenFavorites(NOW)
        self.assertEqual([(t["id"], t["fullPlays"], t["lastFullPlay"]) for t in songs],
                         [("eligible", 2, "2024-01-02")])

    def test_merged_releases_share_both_the_count_and_the_exclusion(self):
        self.seed("single", count=1)
        self.seed("album", count=1, last=LAST - DAY)
        with self.repo._conn() as conn:
            conn.execute("UPDATE tracks SET canonical_id='album' WHERE id='single'")
        songs = self.db.getForgottenFavorites(NOW)
        self.assertEqual([(t["id"], t["fullPlays"], t["lastFullPlay"]) for t in songs],
                         [("album", 2, "2024-01-02")])
        self.repo.insertPlay("alice", "single", NOW - DAY, 200000)
        self.assertEqual(self.db.getForgottenFavorites(NOW), [])

    def test_stable_top_twenty_in_one_scan_and_one_metadata_batch(self):
        for i in reversed(range(23)):
            self.seed(f"song-{i:02}")
        self.seed("winner", count=3, last=LAST - DAY)
        self.seed("older", last=LAST - DAY)
        log = []
        recorder = RecordingConnection(self.repo._conn(), log)
        with patch.object(self.repo, "_conn", return_value=recorder):
            songs = self.db.getForgottenFavorites(NOW)
        self.assertEqual([s["id"] for s in songs], ["winner"] + [f"song-{i:02}" for i in range(19)])
        self.assertEqual(sum("FROM plays" in sql for sql, _ in log), 1)
        self.assertLessEqual(len(log), 5)  # setting, ranked ids, tracks, albums, artists
        raw = self.repo.getForgottenFavoritesRaw("alice", NOW)
        self.assertEqual(len(raw), 20)
        self.assertEqual(raw[0], self.repo.getDashboardTrendsRaw("alice", NOW)["forgotten"])

    def test_dashboard_link_does_not_fetch_the_mix(self):
        self.seed("oldie")
        client = self.client()
        with patch.object(self.repo, "getForgottenFavoritesRaw",
                          wraps=self.repo.getForgottenFavoritesRaw) as ranking:
            html = client.get("/api/dashboard-trends").get_data(as_text=True)
        self.assertIn('href="/forgotten-favorites"', html)
        self.assertEqual(ranking.call_count, 1)
        self.assertTrue(ranking.call_args.kwargs["cardOnly"])

    def test_no_anonymous_preview_or_download(self):
        client = self._makeApp().app.test_client()
        for path in (MIX, MIX + "?format=csv&version=bogus"):
            response = client.get(path)
            self.assertIn(response.status_code, (302, 401))
            self.assertNotIn("Content-Disposition", response.headers)

    def test_empty_and_single_song_never_pad_or_offer_an_empty_file(self):
        client = self.client()
        html = client.get(MIX).get_data(as_text=True)
        self.assertIn("No forgotten favorites", html)
        self.assertNotIn("js-playlist-download", html)
        self.assertNotIn("Content-Disposition", client.get(MIX + "?format=csv").headers)
        self.seed("oldie")
        html = client.get(MIX).get_data(as_text=True)
        self.assertIn("Your mix · 1 song</h2>", html)
        self.assertEqual(html.count('class="track-card"'), 1)
        self.assertIn("2 full plays", html)
        self.assertIn('<time datetime="2024-01-02">2024-01-02</time>', html)

    def test_only_session_history_and_exact_preview_order_in_all_three_formats(self):
        self.seed("z", count=4, name="Z & Co.")
        self.seed("a", name="Alpha")
        self.seed("other", count=20, username="bob")
        self.repo.insertPlay("bob", "z", NOW, 200000)
        self.seed("local", created_reason=SYNTHETIC_FALLBACK_REASON, url="")
        client = self.client()
        page = client.get(MIX + "?username=bob&limit=999")
        html = page.get_data(as_text=True)
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertNotIn("other</h3>", html)
        self.assertIn("4 full plays", html)
        self.assertLess(html.index("Z &amp; Co.</h3>"), html.index("Alpha</h3>"))
        self.assertIn("In your history only", html)
        self.assertIn("Your mix · 2 songs", html)
        url = re.search(r'data-export-url="([^"]+)"', html).group(1)
        self.assertRegex(url, r"^/forgotten-favorites\?version=[0-9a-f]{64}$")
        files = {}
        for fmt in ("csv", "m3u", "xspf"):
            download = client.get(url + "&username=bob&format=" + fmt)
            self.assertEqual(download.status_code, 200)
            self.assertIn("no-store", download.headers["Cache-Control"])
            self.assertIn(f'filename="forgotten-favorites.{fmt}"', download.headers["Content-Disposition"])
            files[fmt] = download.get_data(as_text=True)
        expected = [("spotify:track:z", "Z & Co."), ("spotify:track:a", "Alpha")]
        self.assertEqual([(row["Spotify URI"], row["Track Name"])
                          for row in csv.DictReader(io.StringIO(files["csv"]))], expected)
        self.assertEqual(files["m3u"].splitlines(), [
            "#EXTM3U", "#EXTINF:-1,Artist - Z & Co.", "spotify:track:z",
            "#EXTINF:-1,Artist - Alpha", "spotify:track:a",
        ])
        root = ElementTree.fromstring(files["xspf"])
        self.assertEqual([(row.findtext("{*}location"), row.findtext("{*}title"))
                          for row in root.findall(".//{*}track")], expected)

    def test_offline_song_stays_history_only_after_json_restore(self):
        source = makeDatabaseWithData(Path(":memory:"), {}, [], username="archive")
        self.addCleanup(source.repo.connectionManager.close)
        rows = [{
            "ts": f"2023-01-0{day}T00:00:00Z", "ms_played": 200000,
            "master_metadata_track_name": "Offline song", "master_metadata_album_artist_name": "Artist",
            "master_metadata_album_album_name": "Offline album", "spotify_track_uri": None,
        } for day in (1, 2)]
        with (patch.object(Spotify, "login", return_value=False),
              patch.object(Importer, "_fetchTrackMeta", side_effect=ValueError("no search results")),
              patch.object(source, "saveImagesFromTrack"), patch.object(self.db, "saveImagesFromTrack")):
            source.importHistoryBatch([json.dumps(rows)], overwriteRange=False)
            self.db.importHistoryBatch(["".join(generateJsonExport(source))], overwriteRange=False)

        html = self.client().get(MIX).get_data(as_text=True)
        self.assertIn("Offline song", html)
        self.assertIn("In your history only", html)
        self.assertNotIn("Open in Spotify", html)
        self.assertNotIn("js-playlist-download", html)

    def test_only_fallback_with_a_spotify_id_gets_a_link_and_export(self):
        localId = "abcdef01" * 4
        realId = "track00000000000000001"
        base = "https://open.spotify.com/track/"
        self.seed(localId, name="Offline", created_reason=SYNTHETIC_FALLBACK_REASON, url=base + localId)
        self.seed(realId, name="Unlisted", created_reason=SYNTHETIC_FALLBACK_REASON, url=base + realId)
        client = self.client()
        songs = self.db.getForgottenFavorites()
        with patch.object(self.db, "getForgottenFavorites", return_value=songs):
            html = client.get(MIX).get_data(as_text=True)
        self.assertEqual({s["id"]: s["url"] for s in songs}, {localId: base + localId, realId: base + realId})
        self.assertIn("Your mix · 1 song</h2>", html)
        self.assertIn("Offline</h3>", html)
        self.assertNotIn(base + localId, html)
        self.assertIn(f'href="{base + realId}"', html)
        url = re.search(r'data-export-url="([^"]+)"', html).group(1)
        for fmt in ("csv", "m3u", "xspf"):
            download = client.get(url + "&format=" + fmt)
            self.assertEqual(download.status_code, 200)
            data = download.get_data(as_text=True)
            self.assertIn("spotify:track:" + realId, data)
            self.assertNotIn(localId, data)
            self.assertNotIn("Offline", data)

    def test_changed_mix_requires_a_fresh_preview_before_downloading(self):
        self.seed("one")
        self.seed("two")
        client = self.client()
        html = client.get(MIX).get_data(as_text=True)
        url = re.search(r'data-export-url="([^"]+)"', html).group(1)
        self.seed("one", name="Retitled")
        response = client.get(url + "&format=csv")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("Content-Disposition", response.headers)
        self.assertIn(b"Nothing was downloaded", response.data)
        self.assertIn(b"Retitled", response.data)
        newUrl = re.search(r'data-export-url="([^"]+)"', response.get_data(as_text=True)).group(1)
        self.assertIn(b"Retitled", client.get(newUrl + "&format=csv").data)
