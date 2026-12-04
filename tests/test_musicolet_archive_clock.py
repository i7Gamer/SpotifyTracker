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
from Database.queries.settings import (
    MUSICOLET_ARCHIVE_TIMEZONE_KEY,
    MUSICOLET_LEGACY_TZ_ENV,
    MUSICOLET_OFFSET_PREFIX,
)

TRACK_ID = "t1"
SECOND_TRACK_ID = "t2"
PLAY_DURATION_MS = 200_000
PLAY_SPACING_SECONDS = PLAY_DURATION_MS // 1000
ANCHOR = datetime.datetime(2000, 1, 1)
EPOCH_JUNK_STAMP = 100
MODERN_SPOTIFY_START = 1_700_000_000
EXPECTED_OFFSET_LIMIT = datetime.timedelta(hours=14)
OUTSIDE_WINDOW_MARGIN = datetime.timedelta(seconds=1)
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

    def _seedLegacyTrack(self, db, zone, *, trackId=TRACK_ID, username=None, count=1):
        username = username or db.user
        db.repo.upsertTrack(normalizeTrackForTest({
            "id": trackId, "name": f"Song {trackId}", "duration": PLAY_DURATION_MS,
            "artists": [{"id": "a1", "name": "Artist One"}],
        }))
        oldStamp = int(ANCHOR.replace(tzinfo=zone).timestamp())
        for i in range(count):
            db.repo.insertPlay(username, trackId, oldStamp + i * PLAY_SPACING_SECONDS, PLAY_DURATION_MS,
                               created_reason=f"history_import (user: {username})")
        db.repo.commit()
        return oldStamp

    def _legacyDb(self, zone, *, count=1):
        db = self._makeDb({}, [])
        return db, self._seedLegacyTrack(db, zone, count=count)

    def _archiveSnapshot(self, db):
        conn = db.repo._conn()
        return ([tuple(row) for row in conn.execute("SELECT * FROM plays ORDER BY id")],
                [tuple(row) for row in conn.execute(
                    "SELECT * FROM imported_files ORDER BY username, file_hash")],
                db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))

    def _spotifyFile(self, timestamp):
        return json.dumps([{
            "ts": timestamp,
            "ms_played": PLAY_DURATION_MS,
            "master_metadata_track_name": f"Song {TRACK_ID}",
            "master_metadata_album_artist_name": "Artist One",
            "spotify_track_uri": f"spotify:track:{TRACK_ID}",
        }])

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

    def test_infers_zurich_and_only_appends_the_tail_after_moving_host(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"), count=2)
        before, _, _ = self._archiveSnapshot(db)
        oldHash = hashlib.sha256(self._musicCsv(2).encode()).hexdigest()
        db.repo.markFileImported(db.user, oldHash)
        db.repo.commit()
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self._boot(db)
            self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))
            self.assertEqual(self._importPlays(db, 3), ["imported"])
        saved = db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY)
        self.assertIsNotNone(saved)
        self.assertEqual(db.repo.pinMusicoletArchiveTimezone().utcoffset(None), datetime.timedelta(hours=1))
        self.assertEqual(self._stamps(db), [oldStamp + i * PLAY_SPACING_SECONDS for i in range(3)])
        self.assertTrue(db.repo.isFileImported(db.user, oldHash))

        db.repo.connectionManager.close()
        with patch.object(utils, "tz", ZoneInfo("America/Los_Angeles")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": "America/New_York"}):
            self._boot(db)
            self.assertEqual(self._importPlays(db, 4), ["imported"])
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), saved)
        self.assertEqual(self._stamps(db), [oldStamp + i * PLAY_SPACING_SECONDS for i in range(4)])
        self.assertEqual(self._archiveSnapshot(db)[0][:len(before)], before)

    def test_mixed_offsets_refuse_csv_and_keep_history_and_ledger(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"))
        self._seedLegacyTrack(db, ZoneInfo("America/New_York"), trackId=SECOND_TRACK_ID)
        oldHash = hashlib.sha256(self._musicCsv(1).encode()).hexdigest()
        db.repo.markFileImported(db.user, oldHash)
        db.repo.commit()
        before = self._archiveSnapshot(db)
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self._boot(db)
            self.assertEqual(self._importPlays(db, 1), ["skipped"], "the exact-file ledger still works")
            for overwrite in (False, True):
                with self.subTest(overwrite=overwrite):
                    self.assertEqual(self._importPlays(db, 2, overwrite=overwrite), ["failed"])
                    self.assertIn("MUSICOLET_LEGACY_TZ", db.readProgress()["message"])
                    self.assertEqual(self._archiveSnapshot(db), before)

            self.assertEqual(self._importFile(db, self._spotifyFile("2025-12-03T12:00:00Z")), ["imported"])
            self.assertEqual(len(self._stamps(db)), 2)
            self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))

            # The guard must only refuse conflicting evidence, not a populated DB.
            conn = db.repo._conn()
            with conn:
                conn.execute("DELETE FROM plays WHERE username=? AND track_id=?", (db.user, SECOND_TRACK_ID))
            self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(self._stamps(db)[:2], [oldStamp, oldStamp + PLAY_SPACING_SECONDS])

    def test_import_uses_utc_when_the_only_history_is_spotify(self):
        db = self._makeDb({}, [])
        spotifyBoundary = datetime.datetime(2006, 1, 1, tzinfo=datetime.timezone.utc)
        endTime = spotifyBoundary + datetime.timedelta(seconds=PLAY_SPACING_SECONDS)
        utcAnchor = ANCHOR.replace(tzinfo=datetime.timezone.utc).timestamp()
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self.assertEqual(self._importFile(db, self._spotifyFile(endTime.isoformat())), ["imported"])
            self.assertEqual(self._stamps(db), [spotifyBoundary.timestamp()])
            self._boot(db)
            self.assertIsNone(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY))
            self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), "UTC")
        self.assertEqual(self._stamps(db), [utcAnchor, utcAnchor + PLAY_SPACING_SECONDS, spotifyBoundary.timestamp()])

    def test_epoch_junk_and_modern_spotify_history_allow_first_csv_import_in_utc(self):
        db = self._makeDb({}, [])
        spotifyEnd = datetime.datetime.fromtimestamp(
            MODERN_SPOTIFY_START + PLAY_SPACING_SECONDS, datetime.timezone.utc)
        spotifyFile = self._spotifyFile(spotifyEnd.isoformat())
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ):
            os.environ.pop(MUSICOLET_LEGACY_TZ_ENV, None)
            self.assertEqual(self._importFile(db, spotifyFile), ["imported"])
            db.repo.insertPlay(db.user, TRACK_ID, EPOCH_JUNK_STAMP, PLAY_DURATION_MS)
            db.repo.commit()
            self._boot(db)
            before = self._archiveSnapshot(db)
            self.assertIsNone(before[2])

            self.assertEqual(self._importPlays(db, 2), ["imported"])

        utcAnchor = int(ANCHOR.replace(tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), "UTC")
        self.assertEqual(self._stamps(db), [
            EPOCH_JUNK_STAMP, utcAnchor, utcAnchor + PLAY_SPACING_SECONDS, MODERN_SPOTIFY_START,
        ])
        self.assertEqual(self._archiveSnapshot(db)[0][:len(before[0])], before[0])
        self.assertTrue(db.repo.isFileImported(db.user, hashlib.sha256(spotifyFile.encode()).hexdigest()))
        self.assertTrue(db.repo.isFileImported(db.user, hashlib.sha256(self._musicCsv(2).encode()).hexdigest()))

    def test_same_track_epoch_junk_does_not_hide_a_zurich_anchor(self):
        db, oldStamp = self._legacyDb(ZoneInfo("Europe/Zurich"))
        db.repo.insertPlay(db.user, TRACK_ID, EPOCH_JUNK_STAMP, PLAY_DURATION_MS)
        db.repo.commit()
        before = self._archiveSnapshot(db)
        with patch.object(utils, "tz", ZoneInfo("America/New_York")), patch.dict(os.environ):
            os.environ.pop(MUSICOLET_LEGACY_TZ_ENV, None)
            self.assertEqual(self._importPlays(db, 2), ["imported"])

        expectedOffset = datetime.timedelta(hours=1)
        self.assertEqual(db.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY),
                         f"{MUSICOLET_OFFSET_PREFIX}{int(expectedOffset.total_seconds())}")
        self.assertEqual(self._stamps(db), [
            EPOCH_JUNK_STAMP, oldStamp, oldStamp + PLAY_SPACING_SECONDS,
        ])
        self.assertEqual(self._archiveSnapshot(db)[0][:len(before[0])], before[0])

    def test_offset_limit_is_inclusive_but_just_outside_does_not_count(self):
        for direction in (-1, 1):
            offset = EXPECTED_OFFSET_LIMIT * direction
            outside = offset + OUTSIDE_WINDOW_MARGIN * direction
            with self.subTest(offset=offset):
                db, oldStamp = self._legacyDb(datetime.timezone(offset))
                self._seedLegacyTrack(db, datetime.timezone(outside), trackId=SECOND_TRACK_ID)
                before = self._archiveSnapshot(db)
                with patch.dict(os.environ):
                    os.environ.pop(MUSICOLET_LEGACY_TZ_ENV, None)
                    self.assertEqual(self._importPlays(db, 2), ["imported"])

                self.assertEqual(db.repo.pinMusicoletArchiveTimezone().utcoffset(None), offset)
                self.assertEqual(self._stamps(db), [oldStamp, oldStamp + PLAY_SPACING_SECONDS])
                self.assertEqual(self._archiveSnapshot(db)[0][:len(before[0])], before[0])

    def test_explicit_legacy_zone_wins_over_a_different_inferred_offset(self):
        zurich, newYork = ZoneInfo("Europe/Zurich"), ZoneInfo("America/New_York")
        explicitDb, oldStamp = self._legacyDb(zurich)
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": newYork.key}):
            self.assertEqual(self._importPlays(explicitDb, 2), ["imported"])
        explicitStamp = ANCHOR.replace(tzinfo=newYork).timestamp()
        self.assertEqual(explicitDb.repo.getAppSetting(MUSICOLET_ARCHIVE_TIMEZONE_KEY), newYork.key)
        self.assertEqual(self._stamps(explicitDb), [oldStamp, explicitStamp, explicitStamp + PLAY_SPACING_SECONDS])

        inferredDb, _ = self._legacyDb(zurich)
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self.assertEqual(self._importPlays(inferredDb, 2), ["imported"])
        self.assertEqual(self._stamps(inferredDb), [oldStamp, oldStamp + PLAY_SPACING_SECONDS])
        self.assertEqual(inferredDb.repo.pinMusicoletArchiveTimezone().utcoffset(None), datetime.timedelta(hours=1))

    def test_unaligned_offset_inside_anchor_window_refuses_without_guessing(self):
        offset = datetime.timedelta(hours=1) + OUTSIDE_WINDOW_MARGIN
        db, _ = self._legacyDb(datetime.timezone(offset))
        db.repo.markFileImported(db.user, "retained-fixture-hash")
        db.repo.commit()
        before = self._archiveSnapshot(db)
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self.assertEqual(self._importPlays(db, 2), ["failed"])
        self.assertIn("MUSICOLET_LEGACY_TZ", db.readProgress()["message"])
        self.assertEqual(self._archiveSnapshot(db), before)

        # Contrast with a real fractional-hour zone; the step is not whole hours.
        offset = datetime.timedelta(hours=5, minutes=45)
        db, oldStamp = self._legacyDb(datetime.timezone(offset))
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self.assertEqual(self._importPlays(db, 2), ["imported"])
        self.assertEqual(self._stamps(db), [oldStamp, oldStamp + PLAY_SPACING_SECONDS])
        self.assertEqual(db.repo.pinMusicoletArchiveTimezone().utcoffset(None), offset)

    def test_same_track_under_two_accounts_does_not_hide_mixed_offsets(self):
        db, _ = self._legacyDb(ZoneInfo("Europe/Zurich"))
        other = "fixture-second-user"
        self.assertTrue(db.repo.createUserIfNameAvailable(other, "fixture-account@example.invalid"))
        self._seedLegacyTrack(db, ZoneInfo("America/New_York"), username=other)
        before = self._archiveSnapshot(db)
        with patch.dict(os.environ, {"MUSICOLET_LEGACY_TZ": ""}):
            self.assertEqual(self._importPlays(db, 2), ["failed"])
        self.assertIn("MUSICOLET_LEGACY_TZ", db.readProgress()["message"])
        self.assertEqual(self._archiveSnapshot(db), before)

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
