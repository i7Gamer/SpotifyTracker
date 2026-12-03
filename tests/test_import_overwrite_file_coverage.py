# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Overwrite scope through real export parsing, staging, and temporary SQLite."""
import datetime
import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from Database.Formatters.spotifyClient import Client
from Database.Importers.StreamingHistoryImporter import Importer
from Database.Spotify import Spotify
from Database.utils import getTimezone
from _app_factory import AppTestCase
from conftest import DatabaseTestCase, rawSpotifyTrackForTest


def _ts(month, day=12, hour=12, *, year=2020):
    return int(datetime.datetime(year, month, day, hour, tzinfo=getTimezone()).timestamp())


def _entry(track, start, duration=60_000, **extras):
    end = datetime.datetime.fromtimestamp(start + duration // 1000, datetime.timezone.utc)
    return {
        "ts": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ms_played": duration,
        "master_metadata_track_name": None if track is None else f"Song {track}",
        "master_metadata_album_artist_name": None if track is None else "Test Artist",
        "spotify_track_uri": None if track is None else f"spotify:track:{track}",
        **extras,
    }


class TestOverwriteFileCoverage(DatabaseTestCase, AppTestCase):
    def setUp(self):
        super().setUp()
        login = patch.object(Spotify, "login", return_value=False)
        self.addCleanup(login.stop)
        login.start()
        fetch = patch.object(Importer, "_fetchTrackMeta", autospec=True,
                             side_effect=lambda _, name, artist, trackUri:
                             rawSpotifyTrackForTest(trackUri, name=name, artistName=artist))
        self.addCleanup(fetch.stop)
        fetch.start()

    def _rows(self, db):
        # Include row IDs and all ancillary fields, not just counts: matching
        # outside the range can change existing rows without deleting any.
        return db.repo._conn().execute("SELECT * FROM plays ORDER BY username, played_at, id").fetchall()

    def _trackedRows(self, db):
        return {row["track_id"]: tuple(row) for row in self._rows(db) if row["username"] == db.user}

    def _run(self, db, *files, overwrite=True):
        with patch.object(db, "saveImagesFromTrack"):
            return db.importHistoryBatch([json.dumps(file) for file in files], overwriteRange=overwrite)

    def _submitZip(self, db, files):
        self.dash = self._makeApp()
        self.dbs = {db.user: db}
        client = self._loginAs(db.user)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipFile:
            for n, rows in enumerate(files):
                zipFile.writestr(f"history/Streaming_History_Audio_2020_{n}.json", json.dumps(rows))
        archive.seek(0)
        launched = []

        def worker(**kwargs):
            thread = threading.Thread(**kwargs)
            launched.append(thread)
            return thread

        with patch("routes.system.threading", SimpleNamespace(Thread=worker)),              patch.object(db, "saveImagesFromTrack"):
            response = client.post("/import-history", data={
                "history_file": (archive, "history.zip"), "overwrite_range": "on",
            }, content_type="multipart/form-data")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(len(launched), 1)
            launched[0].join(timeout=10)
            self.assertFalse(launched[0].is_alive(), "import worker did not reach its terminal status")

    def test_zip_overwrite_preserves_same_year_hole_and_replaces_only_uploaded_ranges(self):
        feb, june, oct_ = _ts(2), _ts(6), _ts(10)
        db = self._makeDb({}, (
            {"id": "feb-stale", "playedAt": feb + 90, "timePlayed": 42_001},
            {"id": "june-kept", "playedAt": june, "timePlayed": 42_002},
            {"id": "oct-stale", "playedAt": oct_ + 90, "timePlayed": 42_003},
        ))
        db.repo.insertPlay(db.user, "june-kept", june + 70, 501, is_skip=1)
        db.repo.upsertUser("other", "other@example.com")
        db.repo.insertPlay("other", "feb-stale", feb + 90, 63_001)
        db.repo.commit()
        protected = [tuple(row) for row in self._rows(db)
                     if row["track_id"] == "june-kept" or row["username"] == "other"]
        self._submitZip(db, [
            [_entry("oct-start", oct_), _entry("oct-end", oct_ + 120)],
            [_entry("feb-start", feb), _entry("feb-end", feb + 120)],
        ])

        self.assertEqual(db.readProgress()["status"], "complete")
        after = self._rows(db)
        self.assertEqual([tuple(row) for row in after
                          if row["track_id"] == "june-kept" or row["username"] == "other"], protected)
        self.assertEqual({row["track_id"] for row in after if row["username"] == db.user}, {
            "feb-start", "feb-end", "june-kept", "oct-start", "oct-end",
        })

    def test_podcasts_and_empty_files_do_not_establish_a_range(self):
        feb, june, oct_ = _ts(2), _ts(6), _ts(10)
        db = self._makeDb({}, [
            {"id": "lone-listen", "playedAt": june, "timePlayed": 42_123},
        ])
        original = self._trackedRows(db)["lone-listen"]
        outcomes = self._run(db, [_entry(None, feb), _entry(None, oct_)], [])
        self.assertEqual(outcomes, ["imported", "imported"])
        self.assertEqual(self._trackedRows(db), {"lone-listen": original})

    def test_a_podcast_before_the_first_song_does_not_widen_the_range(self):
        feb, june, oct_ = _ts(2), _ts(6), _ts(10)
        db = self._makeDb({}, [
            {"id": "lone-listen", "playedAt": june, "timePlayed": 42_123},
        ])
        original = self._trackedRows(db)["lone-listen"]
        outcomes = self._run(db, [_entry(None, feb), _entry("oct-music", oct_)])
        self.assertEqual(outcomes, ["imported"])
        self.assertEqual(set(self._trackedRows(db)), {"lone-listen", "oct-music"})
        self.assertEqual(self._trackedRows(db)["lone-listen"], original)

    def test_matching_play_outside_the_range_aborts_and_rolls_back_replacements(self):
        feb, oct_ = _ts(2), _ts(10)
        db = self._makeDb({}, [
            {"id": "stale-first-file", "playedAt": oct_ + 20, "timePlayed": 42_001},
            {"id": "boundary", "playedAt": feb - 5, "timePlayed": 38_700},
        ])
        before = [tuple(row) for row in self._rows(db)]
        outcomes = self._run(db, [_entry("oct-fresh", oct_)], [_entry("boundary", feb, platform="console")])
        self.assertEqual(outcomes, ["failed", "failed"])
        self.assertEqual([tuple(row) for row in self._rows(db)], before)
        message = db.readProgress()["message"]
        self.assertIn("outside the uploaded time ranges", message)
        self.assertIn("Check that the files cover both dates", message)
        self.assertNotIn("without replacing", message)
        self.assertNotIn("boundary", message)

    def test_both_skip_match_paths_refuse_an_out_of_range_candidate(self):
        feb = _ts(2)
        for duration, threshold in ((1_500, 5), (8_000, 12)):
            with self.subTest(duration=duration):
                track = Client.formatTrack(rawSpotifyTrackForTest("repeat"), embedPlaybackInfo=False)
                db = self._makeDb({"repeat": track}, [])
                db.repo.setSkipThreshold("seconds", threshold)
                db.repo.insertPlay(db.user, "repeat", feb - 2, 1_234, "source:old", is_skip=1)
                db.repo.commit()
                before = self._trackedRows(db)
                outcomes = self._run(db, [_entry("repeat", feb, duration, played_from="source:new")])
                self.assertEqual(outcomes, ["failed"])
                self.assertEqual(self._trackedRows(db), before)
                self.assertIn("outside", db.readProgress()["message"])

    def test_append_still_matches_and_updates_a_single_nearby_play(self):
        feb = _ts(2)
        db = self._makeDb({}, [
            {"id": "boundary", "playedAt": feb - 5, "timePlayed": 38_700},
        ])
        beforeId = self._rows(db)[0]["id"]
        outcomes = self._run(db, [_entry("boundary", feb, platform="console")], overwrite=False)
        self.assertEqual(outcomes, ["imported"])
        after, = self._rows(db)
        self.assertEqual((after["id"], after["played_at"], after["time_played"], after["platform"]),
                         (beforeId, feb, 60_000, "console"))

    def test_overlapping_files_keep_one_union_and_delete_the_in_file_gap(self):
        feb = _ts(2)
        db = self._makeDb({}, [
            {"id": "stale-overlap", "playedAt": feb + 90, "timePlayed": 42_001},
            {"id": "outside", "playedAt": feb - 1, "timePlayed": 42_002},
        ])
        before = self._trackedRows(db)["outside"]
        outcomes = self._run(db, [_entry("a", feb), _entry("b", feb + 120)],
                             [_entry("c", feb + 75), _entry("d", feb + 200)])
        self.assertEqual(outcomes, ["imported", "imported"])
        after = self._trackedRows(db)
        self.assertEqual(after["outside"], before)
        self.assertEqual(set(after), {"a", "b", "c", "d", "outside"})
