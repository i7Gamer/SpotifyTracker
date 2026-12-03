# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

import datetime
import hashlib
import json
import os
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from conftest import DatabaseTestCase, normalizeTrackForTest, rawSpotifyTrackForTest
from tests._app_factory import makeApp
from Database import utils
from Database.Importers.StreamingHistoryImporter import Importer
from Database.queries.settings import MUSICOLET_ARCHIVE_TIMEZONE_KEY

TRACK_ID = "t1"
PLAY_DURATION_MS = 200_000
ANCHOR = datetime.datetime(2000, 1, 1)
HEADER = "FILE_PATH,TITLE,ARTIST,ALBUM,ALBUM_ARTIST,COMPOSER,GENRE,YEAR,DURATION_MS,PLAY_COUNT"


class TestMusicoletArchiveClock(DatabaseTestCase):
    def _boot(self, db):
        with patch("app.Repository", return_value=db.repo):
            self.addCleanup(makeApp().shutdown)

    def _musicCsv(self, count):
        return f"{HEADER}\n/song.mp3,Song {TRACK_ID},Artist One,Album One,Artist One,,Pop,2020,{PLAY_DURATION_MS},{count}\n"

    def _importFile(self, db, text, *, overwrite=False):
        importer = Importer.__new__(Importer)
        importer.sp = MagicMock()
        track = rawSpotifyTrackForTest(TRACK_ID)
        importer.sp.search.return_value = {"tracks": {"items": [track]}}
        importer.sp.track.return_value = track
        with patch("Database.database.Importer", return_value=importer):
            return db.importHistoryBatch([text], overwriteRange=overwrite)

    def _importPlays(self, db, count, *, overwrite=False):
        return self._importFile(db, self._musicCsv(count), overwrite=overwrite)

    def _stamps(self, db):
        return [row["played_at"] for row in db.repo._conn().execute(
            "SELECT played_at FROM plays WHERE username=? AND track_id=? ORDER BY played_at", (db.user, TRACK_ID))]

    def _legacyDb(self, zone):
        db = self._makeDb({}, [])
        db.repo.upsertTrack(normalizeTrackForTest({
            "id": TRACK_ID, "name": f"Song {TRACK_ID}", "duration": PLAY_DURATION_MS,
            "artists": [{"id": "a1", "name": "Artist One"}],
        }))
        oldStamp = int(ANCHOR.replace(tzinfo=zone).timestamp())
        db.repo.insertPlay(db.user, TRACK_ID, oldStamp, PLAY_DURATION_MS, created_reason=f"history_import (user: {db.user})")
        db.repo.commit()
        return db, oldStamp

    def test_an_updated_export_only_appends_the_tail_after_instance_timezone_changes(self):
        db = self._makeDb({}, [])
        with patch.object(utils, "tz", ZoneInfo("Europe/Zurich")):
            self.assertEqual(self._importPlays(db, 2), ["imported"])
        with patch.object(utils, "tz", ZoneInfo("America/New_York")):
            self.assertEqual(self._importPlays(db, 3), ["imported"])
        utc = int(ANCHOR.replace(tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual(self._stamps(db), [utc + seconds for seconds in (0, 200, 400)])

    def test_upgrade_can_match_previous_legacy_timezone_without_moving_old_plays(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"))
        with patch.object(utils, "tz", ZoneInfo("America/New_York")):
            with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": "Europe/Zurich"}):
                self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(self._stamps(db), [oldStamp, oldStamp + 200])

    def test_legacy_timezone_can_be_supplied_after_wrong_zone_startup(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"))
        with patch.object(utils, "tz", ZoneInfo("America/New_York")):
            with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
                self._boot(db)
                pinAtStartup = db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY)
            with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": "Europe/Zurich"}):
                self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(self._stamps(db), [oldStamp, oldStamp + 200])
        self.assertIsNone(pinAtStartup, "the current server zone is not historical evidence")
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), "Europe/Zurich")

    def test_unknown_legacy_zone_refuses_only_csv_and_keeps_history_and_ledger(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"))
        oldHash = hashlib.sha256(self._musicCsv(1).encode()).hexdigest()
        updatedHash = hashlib.sha256(self._musicCsv(2).encode()).hexdigest()
        db.repo.markFileImported(db.user, oldHash)
        db.repo.commit()
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self._boot(db)
            self.assertEqual(self._importPlays(db, 1), ["skipped"], "the exact-file ledger still works")
            for overwrite in (False, True):
                with self.subTest(overwrite=overwrite):
                    self.assertEqual(self._importPlays(db, 2, overwrite=overwrite), ["failed"])
                    self.assertIn("MUSICOLET_LEGACY_TZ", db.readProgress()["message"])
            self.assertEqual(self._stamps(db), [oldStamp])
            self.assertTrue(db.repo.isFileImported(db.user, oldHash))
            self.assertFalse(db.repo.isFileImported(db.user, updatedHash))
            self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))

            spotify = json.dumps([{
                "ts": "2025-12-03T12:00:00Z",
                "ms_played": PLAY_DURATION_MS,
                "master_metadata_track_name": f"Song {TRACK_ID}",
                "master_metadata_album_artist_name": "Artist One",
                "spotify_track_uri": f"spotify:track:{TRACK_ID}",
            }])
            self.assertEqual(self._importFile(db, spotify), ["imported"])
            self.assertEqual(len(self._stamps(db)), 2)
            self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))

    def test_a_remnant_ledger_prevents_a_startup_guess_even_with_no_plays(self):
        db = self._makeDb({}, [])
        db.repo.markFileImported(db.user, "retained-fixture-hash")
        db.repo.commit()
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": "Europe/Zurich"}):
            self._boot(db)
        self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))

    def test_new_database_starts_in_utc_even_when_a_legacy_zone_is_configured(self):
        db = self._makeDb({}, [])
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": "Europe/Zurich"}):
            self._boot(db)
            self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), "UTC")
        utc = int(ANCHOR.replace(tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual(self._stamps(db), [utc, utc + 200])
