# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Overwrite scope through real export parsing, staging, and temporary SQLite."""
from contextlib import contextmanager
import datetime
import io
import json
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from Database.Formatters.spotifyClient import Client
from Database.db import SYNTHETIC_FALLBACK_REASON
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
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipFile:
            for n, rows in enumerate(files):
                zipFile.writestr(f"history/Streaming_History_Audio_2020_{n}.json", json.dumps(rows))
        archive.seek(0)
        self._submitUpload(db, archive, "history.zip")

    def _submitJson(self, db, rows, filename="Streaming_History_Audio_2020_0.json"):
        self._submitUpload(db, io.BytesIO(json.dumps(rows).encode()), filename)

    def _submitUpload(self, db, file, filename):
        app = self._makeApp()
        launched = []

        def worker(**kwargs):
            thread = threading.Thread(**kwargs)
            launched.append(thread)
            return thread

        with (
            patch("routes.system.threading", SimpleNamespace(Thread=worker)),
            patch.object(app, "is_user_logged_in", return_value=True),
            patch.object(app, "get_username_for_email", return_value=db.user),
            patch.object(app, "get_user_db", return_value=db),
            patch.object(db, "saveImagesFromTrack"),
        ):
            client = app.app.test_client()
            with client.session_transaction() as session:
                session["email"] = "listener@example.com"
                session["username"] = db.user
            response = client.post("/import-history", data={
                "history_file": (file, filename), "overwrite_range": "on",
            }, content_type="multipart/form-data")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(len(launched), 1)
            launched[0].join(timeout=10)
            self.assertFalse(launched[0].is_alive(), "import worker did not reach its terminal status")

    @contextmanager
    def _assertImportWorkerClosesConnections(self, db):
        manager = db.repo.connectionManager
        requestThread = threading.current_thread()
        openConnection = manager._newConnection
        workerConnections = []

        def recordConnection():
            conn = openConnection()
            if threading.current_thread() is not requestThread:
                # Keep each real handle alive until the assertion so garbage
                # collection or platform unlink behaviour can't hide the leak.
                workerConnections.append(conn)
                self.addCleanup(conn.close)
            return conn

        with patch.object(manager, "_newConnection", side_effect=recordConnection):
            yield

        self.assertTrue(workerConnections, "the route worker did not open a SQLite connection")
        for conn in workerConnections:
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                conn.execute("SELECT 1")

    def test_import_worker_closes_its_sqlite_connection_after_success(self):
        db = self._makeDb({}, [])
        requestConn = db.repo.connection()

        with self._assertImportWorkerClosesConnections(db):
            self._submitJson(db, [_entry("imported-track", _ts(2))])
            self.assertEqual(db.readProgress()["status"], "complete")
            self.assertIn("imported-track", self._trackedRows(db))
            self.assertIs(db.repo.connection(), requestConn)

    def test_import_worker_closes_its_sqlite_connection_after_releasing_a_crashed_slot(self):
        db = self._makeDb({}, [])
        with self._assertImportWorkerClosesConnections(db):
            with patch.object(db, "importHistoryBatch", side_effect=RuntimeError("synthetic import failure")):
                self._submitJson(db, [_entry("imported-track", _ts(2))])
            progress = db.readProgress()
            self.assertEqual(progress["status"], "failed")
            self.assertTrue(progress["error"])
            self.assertIn("Import stopped unexpectedly.", progress["message"])
            self.assertFalse(self._rows(db))

    def test_import_worker_closes_its_sqlite_connection_even_when_the_progress_guard_fails(self):
        db = self._makeDb({}, [])
        with self._assertImportWorkerClosesConnections(db):
            with (
                patch.object(db, "readProgress", side_effect=RuntimeError("synthetic progress read failure")) as read,
                self.assertLogs("routes.system", level="ERROR") as logs,
            ):
                self._submitJson(db, [_entry("imported-track", _ts(2))])
            read.assert_called_once_with()
            self.assertIn("Could not release the import slot", "\n".join(logs.output))
            self.assertEqual(db.readProgress()["status"], "complete")
            self.assertIn("imported-track", self._trackedRows(db))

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

    def test_missing_or_null_extended_duration_aborts_the_whole_overwrite(self):
        start = _ts(2)
        missing = _entry("repeat", start)
        del missing["ms_played"]
        for bad in (missing, _entry("repeat", start, ms_played=None)):
            with self.subTest(missing="ms_played" not in bad):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                self._seedLive(db, start, 60_000)
                db.repo.markFileImported(db.user, "prior")
                db.repo.commit()
                before = [tuple(row) for row in self._rows(db)]
                # The good rows alone span the live play. Silently omitting
                # the bad row would still delete it, even without a fake skip.
                mixed = [_entry("first", start - 120), bad, _entry("last", start + 120)]
                with patch.object(db.repo, "deletePlaysInRange", wraps=db.repo.deletePlaysInRange) as delete:
                    outcomes = self._run(db, [_entry("other-file", _ts(1))], mixed)

                self.assertEqual(outcomes, ["failed", "failed"])
                self.assertIn("could not be read", db.readProgress()["message"])
                delete.assert_not_called()
                self.assertEqual([tuple(row) for row in self._rows(db)], before)
                hashes = db.repo._conn().execute("SELECT username, file_hash FROM imported_files")
                self.assertEqual([tuple(row) for row in hashes], [(db.user, "prior")])

    def test_extended_append_reports_bad_durations_and_keeps_explicit_zero(self):
        db = self._makeDb({}, [])
        missing = _entry("missing", _ts(2))
        del missing["ms_played"]
        rows = [missing, _entry("null", _ts(3), ms_played=None),
                _entry("zero", _ts(4), 0), _entry("full", _ts(5))]

        self.assertEqual(self._run(db, rows, overwrite=False), ["imported"])
        self.assertIn("2 unreadable", db.readProgress()["message"])
        self.assertEqual([(r["track_id"], r["time_played"], r["is_skip"]) for r in self._rows(db)],
                         [("zero", 0, 1), ("full", 60_000, 0)])
        self.assertEqual(self._run(db, rows, overwrite=False), ["skipped"])

    def test_extended_overwrite_accepts_an_explicit_zero_as_a_skip(self):
        db = self._makeDb({}, [])
        self.assertEqual(self._run(db, [_entry("zero", _ts(2), 0)]), ["imported"])
        row, = self._rows(db)
        self.assertEqual((row["played_at"], row["time_played"], row["is_skip"]), (_ts(2), 0, 1))

    def test_matching_play_outside_the_range_aborts_and_rolls_back_replacements(self):
        feb, oct_ = _ts(2), _ts(10)
        db = self._makeDb({}, [
            {"id": "stale-first-file", "playedAt": oct_ + 20, "timePlayed": 42_001},
            {"id": "repeat", "playedAt": feb + 150, "timePlayed": 38_700},
        ])
        # Plausible by the old 200s catalog end, not by the actual 60s
        # elapsed range. Do not move this much later row to make it fit.
        db.repo.upsertTrack(self._repeatTrack())
        db.repo.commit()
        before = [tuple(row) for row in self._rows(db)]
        outcomes = self._run(db, [_entry("oct-fresh", oct_)], [_entry("repeat", feb, platform="console")])
        self.assertEqual(outcomes, ["failed", "failed"])
        self.assertEqual([tuple(row) for row in self._rows(db)], before)
        message = db.readProgress()["message"]
        self.assertIn("could not be matched safely", message)
        self.assertIn("Check that the files cover both dates", message)
        self.assertNotIn("without replacing", message)
        self.assertNotIn("repeat", message)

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
                outcomes = self._run(db, [
                    _entry("start-edge", feb - 1),
                    _entry("repeat", feb, duration, played_from="source:new"),
                ])
                self.assertEqual(outcomes, ["failed"])
                self.assertEqual(self._trackedRows(db), before)
                self.assertIn("could not be matched safely", db.readProgress()["message"])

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

    def _repeatTrack(self):
        return Client.formatTrack(rawSpotifyTrackForTest("repeat", artistName="Test Artist"),
                                  embedPlaybackInfo=False)

    def _seedLive(self, db, playedAt, timePlayed=59_500, *, isSkip=0, owner=None):
        owner = owner or db.user
        db.repo.insertPlay(owner, "repeat", playedAt, timePlayed, "source:live",
                           created_reason=f"listener_play (user: {owner})", is_skip=isSkip)
        db.repo.commit()
        return db.repo._conn().execute(
            "SELECT * FROM plays WHERE username=? AND track_id='repeat' AND played_at=?",
            (owner, playedAt),
        ).fetchone()

    def test_zip_matches_live_play_five_or_ten_seconds_before_first_start(self):
        start = _ts(2)
        for seconds in (5, 10):
            with self.subTest(seconds=seconds):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                live = self._seedLive(db, start - seconds)
                distinct = self._seedLive(db, start - db.IMPORT_MATCH_START_WINDOW_SECONDS - 1)
                db.repo.upsertUser("neighbor", "neighbor@example.com")
                foreign = self._seedLive(db, start - seconds, owner="neighbor")
                self._submitZip(db, [[_entry("repeat", start, 60_000, platform="import")]])

                self.assertEqual(db.readProgress()["status"], "complete")
                byId = {row["id"]: row for row in self._rows(db)}
                self.assertEqual(len(byId), 3, "the live row must be corrected, not duplicated")
                corrected = byId[live["id"]]
                self.assertEqual((corrected["played_at"], corrected["time_played"], corrected["platform"]),
                                 (start, 60_000, "import"))
                self.assertEqual(tuple(byId[distinct["id"]]), tuple(distinct))
                self.assertEqual(tuple(byId[foreign["id"]]), tuple(foreign))

    def test_matches_live_row_seconds_after_last_item_end(self):
        start, duration = _ts(2), 200_000
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        live = self._seedLive(db, start + duration // 1_000 + 7, duration)
        distinct = self._seedLive(db, start + duration // 1_000 + db.IMPORT_MATCH_END_WINDOW_SECONDS + 1, duration)
        self._submitJson(db, [_entry("first", start - 400), _entry("repeat", start, duration)])

        self.assertEqual(db.readProgress()["status"], "complete")
        byId = {row["id"]: row for row in self._rows(db)}
        self.assertEqual(len(byId), 3, "one imported first row and two distinct listens of repeat")
        self.assertEqual(byId[live["id"]]["played_at"], start)
        self.assertEqual(tuple(byId[distinct["id"]]), tuple(distinct))

    def test_edge_match_includes_its_window_limit_but_not_the_next_second(self):
        start, elapsed = _ts(2), 20_000
        for rightEdge in (False, True):
            with self.subTest(rightEdge=rightEdge):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                if rightEdge:
                    # The known track is 200s, so this is the actual elapsed
                    # end window, not the catalog-duration window.
                    limit = start + elapsed // 1_000 + db.IMPORT_MATCH_END_WINDOW_SECONDS
                    nearby, distinct = limit, limit + 1
                else:
                    limit = start - db.IMPORT_MATCH_START_WINDOW_SECONDS
                    nearby, distinct = limit, limit - 1
                match = self._seedLive(db, nearby, elapsed)
                protected = self._seedLive(db, distinct, elapsed)

                self._submitJson(db, [_entry("repeat", start, elapsed)])

                self.assertEqual(db.readProgress()["status"], "complete")
                byId = {row["id"]: row for row in self._rows(db)}
                self.assertEqual(set(byId), {match["id"], protected["id"]})
                self.assertEqual(byId[match["id"]]["played_at"], start)
                self.assertEqual(tuple(byId[protected["id"]]), tuple(protected))

    def test_actual_end_window_detects_but_never_moves_a_row_across_a_clipped_year(self):
        midnight = _ts(1, day=1, hour=0, year=2021)
        start, elapsed = midnight - 20, 40_000
        db = self._makeDb({"repeat": self._repeatTrack()}, [
            {"id": "stale-covered", "playedAt": start + 1, "timePlayed": 30_000},
        ])
        # The elapsed end is after midnight, but only a 2020 start was
        # uploaded. Candidate discovery still sees this 2021 row via that
        # elapsed end; admitting the match or silently inserting duplicates
        # are both wrong. The failed match must also undo the covered delete.
        self._seedLive(db, midnight + 30, elapsed)
        before = [tuple(row) for row in self._rows(db)]

        self._submitJson(db, [_entry("repeat", start, elapsed)])

        self.assertEqual(db.readProgress()["status"], "failed")
        self.assertIn("could not be matched safely", db.readProgress()["message"])
        self.assertEqual([tuple(row) for row in self._rows(db)], before)

    def test_minute_precision_account_file_matches_actual_end_without_duplication(self):
        end, actualMs = _ts(2), 20_000
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        # The 200s catalog length cannot stand in for the 20s the user
        # listened. An account export writes its end with minute precision.
        live = self._seedLive(db, end + 42, actualMs)
        row = {
            "endTime": datetime.datetime.fromtimestamp(end, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
            "msPlayed": actualMs,
            "artistName": "Test Artist",
            "trackName": "Song repeat",
        }
        self._submitJson(db, [row], filename="StreamingHistory_music_0.json")

        self.assertEqual(db.readProgress()["status"], "complete")
        corrected, = self._rows(db)
        self.assertEqual((corrected["id"], corrected["played_at"], corrected["time_played"]),
                         (live["id"], end - actualMs // 1_000, actualMs))

    def test_single_boundary_skip_keeps_existing_timestamp_and_enriches_without_duplicate(self):
        start = _ts(2)
        for duration, threshold in ((1_500, 5), (8_000, 12)):
            with self.subTest(duration=duration):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                db.repo.setSkipThreshold("seconds", threshold)
                live = self._seedLive(db, start - 4, 1_234, isSkip=1)
                self._submitJson(db, [_entry("repeat", start, duration, played_from="source:import")])

                self.assertEqual(db.readProgress()["status"], "complete")
                row, = self._rows(db)
                self.assertEqual((row["id"], row["played_at"], row["is_skip"], row["played_from"]),
                                 (live["id"], start - 4, 1, "source:import"))

    def test_multiple_edge_matches_fail_atomically_with_only_public_error(self):
        start, duration = _ts(2), 200_000
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        self._seedLive(db, start - 5, duration)
        self._seedLive(db, start + duration // 1_000 + 5, duration)
        before = [tuple(row) for row in self._rows(db)]
        self._submitJson(db, [_entry("repeat", start, duration)])

        self.assertEqual(db.readProgress()["status"], "failed")
        self.assertEqual([tuple(row) for row in self._rows(db)], before)
        self.assertEqual(db.readProgress()["message"],
                         "Overwrite import stopped: an uploaded entry could not be matched safely to existing history. "
                         "No changes were made. Check that the files cover both dates before retrying.")

    def test_second_file_accepts_its_single_start_edge_without_touching_gap_plays(self):
        first, second = _ts(2), _ts(10)
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        live = self._seedLive(db, second - 8)
        distinct = self._seedLive(db, second - db.IMPORT_MATCH_START_WINDOW_SECONDS - 1)
        self._submitZip(db, [[_entry("first-file", first)], [_entry("repeat", second)]])

        self.assertEqual(db.readProgress()["status"], "complete")
        byId = {row["id"]: row for row in self._rows(db)}
        self.assertEqual(len(byId), 3)
        self.assertEqual(byId[live["id"]]["played_at"], second)
        self.assertEqual(tuple(byId[distinct["id"]]), tuple(distinct))

    def test_competing_file_edges_cannot_claim_the_same_gap_row_in_either_order(self):
        first = _ts(2)
        second = first + 93
        files = [[_entry("repeat", first)], [_entry("repeat", second)]]
        for reversedFiles in (False, True):
            with self.subTest(reversedFiles=reversedFiles):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                self._seedLive(db, first + 83)
                before = [tuple(row) for row in self._rows(db)]
                self._submitZip(db, files[::-1] if reversedFiles else files)

                self.assertEqual(db.readProgress()["status"], "failed")
                self.assertEqual([tuple(row) for row in self._rows(db)], before)

    def test_exact_skip_repeated_in_two_files_keeps_one_aliased_live_row(self):
        start = _ts(2)
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        live = self._seedLive(db, start - 4, 1_234, isSkip=1)
        self._submitZip(db, [
            [_entry("repeat", start, 1_500, played_from="source:first")],
            [_entry("repeat", start, 1_500, played_from="source:second")],
        ])

        self.assertEqual(db.readProgress()["status"], "complete")
        row, = self._rows(db)
        self.assertEqual((row["id"], row["played_at"], row["is_skip"], row["played_from"]),
                         (live["id"], start - 4, 1, "source:second"))

    def test_matching_seconds_into_an_uncovered_calendar_year_cannot_cross_the_fence(self):
        newYear = int(datetime.datetime(2021, 1, 1, tzinfo=getTimezone()).timestamp())
        start = newYear - 61
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        self._seedLive(db, newYear + 4)
        before = [tuple(row) for row in self._rows(db)]
        self._submitJson(db, [_entry("repeat", start, 60_000)])

        self.assertEqual(db.readProgress()["status"], "failed")
        self.assertEqual([tuple(row) for row in self._rows(db)], before)
        self.assertIn("could not be matched safely", db.readProgress()["message"])

    def test_overwrite_write_failure_is_rolled_back_and_logged_not_put_in_progress(self):
        start = _ts(2)
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        self._seedLive(db, start - 4)
        before = [tuple(row) for row in self._rows(db)]

        with (
            patch.object(db.repo, "correctPlay", side_effect=RuntimeError("synthetic-private-write-detail")) as fault,
            patch.object(db, "writeProgress", wraps=db.writeProgress) as progress,
            self.assertLogs("Database.database", level="ERROR") as logs,
        ):
            self._submitJson(db, [_entry("repeat", start, 60_000)])

        fault.assert_called_once()
        self.assertEqual([tuple(row) for row in self._rows(db)], before)
        self.assertEqual(db.readProgress()["status"], "failed")
        self.assertIn("synthetic-private-write-detail", "\n".join(logs.output))
        terminal = [call.args[3] for call in progress.call_args_list if call.args[0] == "failed"]
        self.assertEqual(terminal, [
            "Overwrite import aborted: no changes were applied, original data is intact. See the server log for details.",
        ])

    def test_existing_exact_edge_key_keeps_neighboring_row_unchanged(self):
        start = _ts(2)
        for duration, isSkip in ((60_000, 0), (1_500, 1)):
            with self.subTest(duration=duration, skip=isSkip):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                outside = self._seedLive(db, start - 5, duration, isSkip=isSkip)
                self._seedLive(db, start, duration, isSkip=isSkip)
                self._submitJson(db, [_entry("repeat", start, duration, played_from="source:import")])

                self.assertEqual(db.readProgress()["status"], "complete")
                kept, replaced = self._rows(db)
                self.assertEqual(tuple(kept), tuple(outside))
                self.assertEqual((replaced["played_at"], replaced["is_skip"], replaced["played_from"]),
                                 (start, isSkip, "source:import"))

    def test_conflicting_durations_for_one_normalized_key_refuse_in_either_file_order(self):
        start = _ts(2)
        for short, existingAt in ((20_000, start + 70), (1_500, start - 4)):
            for reverse in (False, True):
                with self.subTest(short=short, reverse=reverse):
                    db = self._makeDb({"repeat": self._repeatTrack()}, [])
                    self._seedLive(db, existingAt, 60_000)
                    before = [tuple(row) for row in self._rows(db)]
                    files = [[_entry("repeat", start, short)], [_entry("repeat", start, 60_000)]]

                    with patch.object(db.repo, "deletePlaysInRange", wraps=db.repo.deletePlaysInRange) as delete:
                        self._submitZip(db, files[::-1] if reverse else files)

                    delete.assert_not_called()
                    self.assertEqual(db.readProgress()["status"], "failed")
                    self.assertEqual([tuple(row) for row in self._rows(db)], before)
                    self.assertEqual(db.readProgress()["message"],
                                     "Overwrite import stopped: uploaded entries report different listening times for "
                                     "the same track and timestamp. No changes were made. Check the files before retrying.")

    def test_equal_durations_for_one_normalized_key_still_reconcile_once(self):
        start = _ts(2)
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        live = self._seedLive(db, start + 70, 60_000)

        self._submitZip(db, [[_entry("repeat", start)], [_entry("repeat", start)]])

        self.assertEqual(db.readProgress()["status"], "complete")
        row, = self._rows(db)
        self.assertEqual((row["id"], row["played_at"], row["time_played"]), (live["id"], start, 60_000))

    def test_interior_exact_key_precedes_a_distinct_row_just_outside_range(self):
        start = _ts(2)
        db = self._makeDb({"repeat": self._repeatTrack()}, [])
        distinct = self._seedLive(db, start - 5, 9_000)
        self._seedLive(db, start, 41_000)

        self._submitJson(db, [_entry("earlier", start - 3, 50_000), _entry("repeat", start, 40_000)])

        self.assertEqual(db.readProgress()["status"], "complete")
        neighbor, first, replaced = self._rows(db)
        self.assertEqual(tuple(neighbor), tuple(distinct))
        self.assertEqual(first["played_at"], start - 3)
        self.assertEqual((replaced["track_id"], replaced["played_at"], replaced["time_played"]),
                         ("repeat", start, 40_000))

    def test_subfloor_skip_cannot_compete_for_the_existing_full_play_in_either_order(self):
        start = _ts(2)
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                live = self._seedLive(db, start - 5, 60_000)
                entries = [_entry("repeat", start), _entry("repeat", start + 3, 1_000)]

                self._submitJson(db, entries[::-1] if reverse else entries)

                self.assertEqual(db.readProgress()["status"], "complete")
                full, skip = self._rows(db)
                self.assertEqual((full["id"], full["played_at"], full["is_skip"]), (live["id"], start, 0))
                self.assertEqual((skip["played_at"], skip["is_skip"]), (start + 3, 1))

    def test_full_entry_cannot_compete_for_existing_skip_in_either_order(self):
        start = _ts(2)
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                live = self._seedLive(db, start - 5, 1_000, isSkip=1)
                entries = [_entry("repeat", start, 1_000), _entry("repeat", start + 3)]

                self._submitJson(db, entries[::-1] if reverse else entries)

                self.assertEqual(db.readProgress()["status"], "complete")
                skip, full = self._rows(db)
                self.assertEqual(tuple(skip), tuple(live))
                self.assertEqual((full["played_at"], full["is_skip"]), (start + 3, 0))

    def test_above_floor_skip_still_can_compete_for_existing_full_play(self):
        start = _ts(2)
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                db = self._makeDb({"repeat": self._repeatTrack()}, [])
                db.repo.setSkipThreshold("seconds", 15)
                self._seedLive(db, start - 5, 60_000)
                before = [tuple(row) for row in self._rows(db)]
                entries = [_entry("repeat", start), _entry("repeat", start + 3, 8_000)]

                self._submitJson(db, entries[::-1] if reverse else entries)

                self.assertEqual(db.readProgress()["status"], "failed")
                self.assertEqual([tuple(row) for row in self._rows(db)], before)
                self.assertIn("could not be matched safely", db.readProgress()["message"])

    def test_same_track_fallback_growth_does_not_move_the_live_row_in_either_order(self):
        start = _ts(2)
        files = [[_entry("repeat", start, 4_000, platform="a")],
                 [_entry("repeat", start, 4_000, platform="b")],
                 [_entry("repeat", start + 500, 200_000)]]
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                track = {**self._repeatTrack(), "duration": 4_000, "created_reason": SYNTHETIC_FALLBACK_REASON}
                db = self._makeDb({"repeat": track}, [])
                live = self._seedLive(db, start - 4, 4_000)

                self._submitZip(db, files[::-1] if reverse else files)

                self.assertEqual(db.readProgress()["status"], "complete")
                unchanged, skip, full = self._rows(db)
                self.assertEqual(tuple(unchanged), tuple(live))
                self.assertEqual((skip["played_at"], skip["time_played"], skip["is_skip"]), (start, 4_000, 1))
                self.assertEqual((full["played_at"], full["time_played"], full["is_skip"]), (start + 500, 200_000, 0))
                self.assertEqual(db.repo.getAllTracks()[0]["duration"], 200_000)

    def test_real_short_catalog_duration_is_not_inflated_by_longer_export_elapsed(self):
        start = _ts(2)
        files = [[_entry("repeat", start, 4_000, platform="a")],
                 [_entry("repeat", start, 4_000, platform="b")],
                 [_entry("repeat", start + 500, 200_000)]]
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                track = {**self._repeatTrack(), "duration": 4_000}
                db = self._makeDb({"repeat": track}, [])
                live = self._seedLive(db, start - 4, 4_000)

                self._submitZip(db, files[::-1] if reverse else files)

                self.assertEqual(db.readProgress()["status"], "complete")
                short, full = self._rows(db)
                self.assertEqual((short["id"], short["played_at"], short["time_played"], short["is_skip"]),
                                 (live["id"], start, 4_000, 0))
                self.assertEqual((full["played_at"], full["time_played"], full["is_skip"]), (start + 500, 200_000, 0))
                self.assertEqual(db.repo.getAllTracks()[0]["duration"], 4_000)

    def test_catalog_end_window_before_the_start_still_respects_interior_exact_key(self):
        start = _ts(2)
        track = {**self._repeatTrack(), "duration": 20_000}
        db = self._makeDb({"repeat": track}, [])
        distinct = self._seedLive(db, start - 30, 20_000)
        self._seedLive(db, start, 19_000)

        self._submitJson(db, [_entry("earlier", start - 20, 120_000), _entry("repeat", start, 20_000)])

        self.assertEqual(db.readProgress()["status"], "complete")
        neighbor, first, replaced = self._rows(db)
        self.assertEqual(tuple(neighbor), tuple(distinct))
        self.assertEqual(first["played_at"], start - 20)
        self.assertEqual((replaced["track_id"], replaced["played_at"], replaced["time_played"]),
                         ("repeat", start, 20_000))
