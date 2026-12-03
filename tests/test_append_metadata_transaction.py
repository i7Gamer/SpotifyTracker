"""appendMetadata owns a transaction, so it has to end one on every path.

upsertTrack and insertPlay both document that they do NOT commit - callers
compose them into a single transaction and "call commit()/rollback()
themselves". appendMetadata called commit() on success and nothing at all on
failure, which on a thread-local, long-lived connection (Database/db.py's
ConnectionManager) left the staged writes pending: they held the WAL write lock
until this thread's next commit, and then that unrelated commit PERSISTED them.

The listener is what makes that reachable rather than theoretical - it catches
per item and moves to the next one (see _addToDatabaseFromListener), so item
N's half-written catalog rows were committed by item N+1.
"""
import sqlite3
import sys
import os
from contextlib import closing
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from conftest import DatabaseTestCase, normalizeTrackForTest, rawSpotifyTrackForTest


def _meta(trackId, playedAt):
    """A full formatTrack-shaped item: entry fields plus enough track metadata
    to satisfy Repository.upsertTrack (mirrors tests/test_import_commit.py)."""
    track = normalizeTrackForTest({"id": trackId, "name": f"Song {trackId}", "artists": []})
    track["playedAt"] = playedAt
    track["timePlayed"] = 60000   #< a full listen (> the 5s skip floor) -> real play
    track["playedFrom"] = None
    return track


class TestAppendMetadataTransaction(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.db = self._makeDb({}, [])

    def test_playlist_write_failure_does_not_mark_a_committed_listen_as_lost(self):
        from Database.Listeners.spotifyListener import Listener

        listener = Listener.__new__(Listener)  # no Spotify session or polling thread
        listener.user = self.db.user
        listener.recentlyPlayed_Z1 = []
        listener.sp = Mock()
        listener.sp.current_user_recently_played.return_value = [{
            "track": rawSpotifyTrackForTest("demo"), "played_at": 100,
            "ms_played": 12034, "context": {"uri": "spotify:playlist:synthetic"},
        }]
        self.db.listener = listener
        conn = self.db.repo.connection()
        conn.execute("CREATE TEMP TRIGGER fail_playlist BEFORE INSERT ON playlists "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic playlist failure'); END")
        with (patch.object(listener, "_validateCurrentUser", return_value=True),
              patch.object(listener, "_observePlaybackForStaleness"),
              patch.object(listener, "playlistName", return_value="Example") as fetchName,
              self.assertLogs("Database.database", level="WARNING") as logs):
            listener._checkOnce(self.db._addToDatabaseFromListener, onStale=None)
            listener._checkOnce(self.db._addToDatabaseFromListener, onStale=None)

        self.assertIsNone(self.db.listener_last_error)
        self.assertEqual(self.db.listener_error_count, 0)
        self.assertTrue(any("playlist metadata" in line.lower() for line in logs.output), logs.output)
        fetchName.assert_called_once_with("synthetic")  # unchanged polls don't re-fetch the name
        self.assertFalse(self.db.repo.playlistKnown("synthetic", "playlist"))
        # Check from a different connection: a pending row is NOT proof of commit.
        path = conn.execute("PRAGMA database_list").fetchone()["file"]
        with closing(sqlite3.connect(path)) as reader:
            self.assertEqual(reader.execute("SELECT track_id, played_at, time_played, played_from FROM plays "
                                            "WHERE username=?", (self.db.user,)).fetchall(),
                             [("demo", 100, 12034, "playlist:synthetic")])

    def test_post_commit_enrichment_preserves_insert_and_duplicate_results(self):
        meta = {**_meta("duplicate", 600), "playedFrom": "playlist:synthetic"}
        with (patch.object(self.db, "updatePlaylists", side_effect=sqlite3.OperationalError("offline")),
              self.assertLogs("Database.database", level="WARNING")):
            self.assertTrue(self.db.appendMetadata(meta))
            self.assertFalse(self.db.appendMetadata(meta))
        self.assertEqual(self.db.getEntriesCount(includeSkips=True), 1)

    def test_primary_writer_lock_is_not_an_enrichment_warning(self):
        conn = self.db.repo.connection()
        path = conn.execute("PRAGMA database_list").fetchone()["file"]
        conn.execute("PRAGMA busy_timeout=0")  # private DB/connection for this test
        with closing(sqlite3.connect(path)) as holder, patch.object(self.db, "updatePlaylists") as enrich:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.db.appendMetadata(_meta("not-recorded", 600))
        enrich.assert_not_called()
        self.assertEqual(self.db.getEntriesCount(includeSkips=True), 0)

    def test_a_failed_play_insert_leaves_nothing_staged(self):
        """The failure appendMetadata is actually exposed to: upsertTrack has
        already written, and insertPlay raises on a locked database."""
        with patch.object(self.db.repo, "insertPlay", side_effect=RuntimeError("database is locked")):
            with self.assertRaises(RuntimeError):
                self.db.appendMetadata(_meta("t-doomed", 500))

        self.assertFalse(self.db.repo.connection().in_transaction,
                         "a failed appendMetadata left its transaction open, holding the write lock")

    def test_a_failed_play_insert_is_not_committed_by_the_next_play(self):
        """The consequence, not just the state: the listener's next item calls
        commit(), and that commit must not carry the failed item's track with
        it. Read back through a query rather than by asserting on the rollback
        call, so it fails for the discarded-track reason and not the how."""
        with patch.object(self.db.repo, "insertPlay", side_effect=RuntimeError("database is locked")):
            with self.assertRaises(RuntimeError):
                self.db.appendMetadata(_meta("t-doomed", 500))

        self.db.appendMetadata(_meta("t-good", 600))

        self.assertIsNone(self.db.repo.getTrack("t-doomed"),
                          "the next play's commit persisted the failed play's track")
        self.assertIsNotNone(self.db.repo.getTrack("t-good"))

    def test_a_failure_inside_the_track_upsert_discards_its_partial_writes(self):
        """The corruption case, and the reason this is not just about a stale
        lock. upsertTrack runs five write statements - albums, artists, tracks,
        then a DELETE of track_artists followed by re-INSERTing them - so a
        failure partway through leaves REAL rows staged, including a track
        whose artist links have been deleted and not yet restored.

        The side effect writes a real row and then raises, which is what a
        mid-statement failure inside upsertTrack does; mocking the method
        alone would stage nothing and pass either way.
        """
        def partialWriteThenFail(track, created_reason=None):
            self.db.repo.connection().execute(
                "INSERT INTO albums (id, name, url, total_tracks, release_date, image_id, image_url)"
                " VALUES ('half-written', 'Half Written', '', 1, 0.0, 'half-written', '')"
            )
            raise RuntimeError("failed after the album insert")

        with patch.object(self.db.repo, "upsertTrack", side_effect=partialWriteThenFail):
            with self.assertRaises(RuntimeError):
                self.db.appendMetadata(_meta("t-doomed", 500))

        self.assertFalse(self.db.repo.connection().in_transaction)

        self.db.appendMetadata(_meta("t-good", 600))

        staged = self.db.repo.connection().execute(
            "SELECT 1 FROM albums WHERE id='half-written'"
        ).fetchone()
        self.assertIsNone(staged,
                          "the next play's commit persisted a partial catalog write")

    def test_a_successful_append_still_commits(self):
        """The guard must not turn the success path into a rollback."""
        self.assertTrue(self.db.appendMetadata(_meta("t-good", 600)))
        self.assertFalse(self.db.repo.connection().in_transaction)
        self.assertIsNotNone(self.db.repo.getTrack("t-good"))

    def test_a_failing_rollback_does_not_replace_the_error_that_caused_it(self):
        """The masking case. parseError reads only the exception handed to it,
        never __context__, so whatever reaches the listener's log line and
        listener_last_error IS the whole report. A rollback that raised put
        itself there instead of the insert failure - and a rollback is most
        likely to fail exactly when the database is in the trouble you need the
        original error to describe."""
        insertFailed = patch.object(self.db.repo, "insertPlay",
                                    side_effect=RuntimeError("database is locked"))
        rollbackFailed = patch.object(self.db.repo, "rollback",
                                      side_effect=sqlite3.ProgrammingError("closed database"))
        with insertFailed, rollbackFailed:
            with self.assertRaises(RuntimeError) as caught:
                self.db.appendMetadata(_meta("t-doomed", 500))

        self.assertIn("database is locked", str(caught.exception))
        self.assertNotIsInstance(caught.exception, sqlite3.ProgrammingError)
