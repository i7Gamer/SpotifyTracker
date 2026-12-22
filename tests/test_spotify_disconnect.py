"""Synthetic disconnect route and collector epoch regression."""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from Database.workers.metadata_backfiller import _CatalogBatch, _CycleAccessToken

from _app_factory import AppTestCase
from conftest import rawSpotifyTrackForTest
from Database.Formatters.spotifyClient import Client


class TestSpotifyDisconnect(AppTestCase):
    def setUp(self):
        self.dash = self._makeApp()
        self.repo = self.dash.repo
        self.repo.upsertUser("alice", "alice@example.com")
        self.repo.upsertUser("bob", "bob@example.com")
        self.repo.setUserCookies("alice", {"synthetic": "fixture"})
        self.repo.setUserCookies("bob", {"synthetic": "other"})
        self.db = self.dash._getReadOnlyUserDb("alice")
        self.client = self.dash.app.test_client()
        self.other_device = self.dash.app.test_client()
        for client in (self.client, self.other_device):
            with client.session_transaction() as sess:
                sess["email"] = "alice@example.com"
                sess["username"] = "alice"

    def _disconnect(self):
        return self.client.post("/profile/spotify/disconnect", data={"confirmed": "1"})

    def test_cookie_only_disconnect_preserves_imports_and_other_account(self):
        track = rawSpotifyTrackForTest("synthetic-disconnect")
        track_id = track["id"]
        conn = self.repo.connection()
        with conn:
            self.repo.upsertTrack(Client.formatTrack(track, embedPlaybackInfo=False))
            for who, when, reason in (
                ("alice", 10, "listener_play (user: alice)"),
                ("alice", 20, "web_api_backfill_play (user: alice)"),
                ("alice", 30, "Imported test history"),
                ("alice", 40, None),
                ("alice", 50, "listenerXplay (user: alice)"),
                ("bob", 60, "listener_play (user: bob)"),
            ):
                self.repo.insertPlay(who, track_id, when, 1234, None, created_reason=reason)
        a = self.repo.createShareLink("alice", "wrapped", 2026, None)
        b = self.repo.createShareLink("bob", "wrapped", 2026, None)
        self.repo.createShareRequest("alice", "bob")
        listener = Mock()
        self.db.listener = listener
        self.assertEqual(self.client.get("/profile/spotify/disconnect").status_code, 405)
        denied = self.client.post("/profile/spotify/disconnect")
        self.assertIn("Confirm", denied.location)
        self.assertEqual(self.repo.getSpotifyCollectionState("alice")[0], 0)
        with patch.dict("os.environ", {}, clear=True):
            response = self._disconnect()
        self.assertEqual(response.status_code, 302)
        self.assertIn("Spotify+disconnected", response.location)
        self.assertEqual(self.repo.getSpotifyCollectionState("alice")[:2], (1, True))
        self.assertIsNone(self.repo.getUserCookies("alice"))
        self.assertIsNotNone(self.repo.getUserCookies("bob"))
        self.assertIsNone(self.repo.getShareLink(a))
        self.assertIsNotNone(self.repo.getShareLink(b))
        self.assertEqual(self.repo.getPendingOutgoingShares("alice"), [])
        self.assertEqual(
            [tuple(row) for row in conn.execute("SELECT username, played_at FROM plays ORDER BY played_at")],
            [("alice", 30), ("alice", 40), ("alice", 50), ("bob", 60)],
        )
        listener.stop.assert_called_once()
        with self.other_device.session_transaction() as sess:
            self.assertEqual(sess["username"], "alice")
        self.other_device.get("/")
        with self.other_device.session_transaction() as sess:
            self.assertNotIn("username", sess)

    def test_disconnect_lets_the_original_export_be_imported_again(self):
        """An import merged into a tracked row goes with that row, and the page
        tells the owner to keep the export for exactly that case - so the
        content-hash gate must not answer "already imported" to it."""
        self.repo.markFileImported("alice", "alice-hash")
        self.repo.markFileImported("bob", "bob-hash")
        self.repo.commit()
        self.assertEqual(self._disconnect().status_code, 302)
        self.assertFalse(self.repo.isFileImported("alice", "alice-hash"))
        self.assertTrue(self.repo.isFileImported("bob", "bob-hash"))

    def test_reimport_after_disconnect_restores_merged_plays_without_duplicates(self):
        """The preserved import-only play must dedupe on the second pass, and
        the one that went with its tracked row must come back."""
        track = rawSpotifyTrackForTest("reimport")
        startMerged, startImportOnly, msPlayed = 1_700_000_000, 1_700_010_000, 180_000
        export = json.dumps([
            {"ts": datetime.fromtimestamp(start + msPlayed // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "ms_played": msPlayed, "spotify_track_uri": f"spotify:track:{track['id']}",
             "master_metadata_track_name": track["name"],
             "master_metadata_album_artist_name": track["artists"][0]["name"],
             "master_metadata_album_album_name": "Album"}
            for start in (startMerged, startImportOnly)])
        conn = self.repo.connection()
        with conn:
            self.repo.upsertTrack(Client.formatTrack(track, embedPlaybackInfo=False))
            self.repo.insertPlay("alice", track["id"], startMerged, msPlayed, None,
                                 created_reason="listener_play (user: alice)")

        def playTimes():
            return [row[0] for row in conn.execute(
                "SELECT played_at FROM plays WHERE username='alice' ORDER BY played_at")]

        self.assertEqual(self.db.importHistoryBatch([export]), ["imported"])
        self.assertEqual(playTimes(), [startMerged, startImportOnly])
        self.assertEqual(self._disconnect().status_code, 302)
        self.assertEqual(playTimes(), [startImportOnly])
        self.assertEqual(self.db.importHistoryBatch([export]), ["imported"])
        self.assertEqual(playTimes(), [startMerged, startImportOnly])

    def test_refused_cookie_login_keeps_the_current_app_session(self):
        """Forgetting the reconnect checkbox must not sign the owner out: a
        cookie-only account has no other way back into its session."""
        self.assertEqual(self._disconnect().status_code, 302)
        with patch.object(self.dash, "_verifyCookiesMatchEmail", return_value=True):
            response = self.client.post("/login", data={"email": "alice@example.com",
                                                        "cookies": "sp_dc=fixture"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"explicitly choose to reconnect", response.data)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("username"), "alice")

    def test_backfiller_reads_nothing_before_its_startup_delay(self):
        """The read would open the thread's SQLite connection for the whole
        delay, which on Windows keeps the database file locked."""
        #< still running when the loop starts, stopped by the delay itself
        event = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=True))
        with patch.object(self.db.repo, "getSpotifyCollectionState", return_value=(0, False, 0.0)) as read:
            self.db._metadataBackfillLoop(event, epoch=0)
        event.wait.assert_called_once()
        read.assert_not_called()

    def test_instance_wide_track_merge_does_not_hold_the_collection_lock(self):
        """getNowPlaying and the listener's callbacks take that lock; the
        matcher walks the whole shared catalog and holds no account data."""
        owned = []
        event = threading.Event()

        def merge():
            owned.append(self.db._spotify_collection_lock._is_owned())
            event.set()

        with patch.object(self.db.repo, "isSpotifyApiBackfillEnabled", return_value=True), \
             patch.object(self.db, "BACKFILLER_MIN_START_DELAY", 0), \
             patch.object(self.db, "BACKFILLER_MAX_START_DELAY", 0), \
             patch.object(self.db, "_backfillTrackIsrcs"), \
             patch.object(self.db, "_runTrackMergeIfDue", side_effect=merge):
            self.db._metadataBackfillLoop(event, epoch=0)
        self.assertEqual(owned, [False])

    def test_persisted_epoch_stops_old_callbacks_and_restart(self):
        capture = Mock()
        stale = self.db._whileSpotifyConnected(0, capture)
        stale("before")
        self.repo.updateUserSpotifyCredentials("alice", "synthetic-id", "synthetic-secret", "synthetic-token")
        self.assertEqual(self._disconnect().status_code, 302)
        self.assertFalse(self.db.startListener())
        credentials = self.repo.getUserSpotifyCredentials("alice")
        self.assertIsNone(credentials["refresh_token"])
        self.assertFalse(self.repo.updateUserSpotifyCredentials(
            "alice", "synthetic-id", "synthetic-secret", "synthetic-token", collectionEpoch=0))
        stale("after disconnect")
        self.assertFalse(self.repo.setUserCookies("alice", {"synthetic": "ordinary-login"}))
        self.assertFalse(self.repo.setUserCookies("alice", {"synthetic": "old"}, expectedEpoch=0, reconnect=True))
        self.assertTrue(self.repo.setUserCookies("alice", {"synthetic": "new"}, expectedEpoch=1, reconnect=True))
        self.assertEqual(self.repo.getSpotifyCollectionState("alice")[:2], (2, False))
        stale("after reconnect")
        current = self.db._whileSpotifyConnected(2, capture, timestamped=True)
        current([{"played_at": "2000-01-01T00:00:00Z"}, {"played_at": "2099-01-01T00:00:00Z"}])
        self.assertEqual(capture.call_count, 2)
        capture.assert_called_with([{"played_at": "2099-01-01T00:00:00Z"}])

    def test_unauthenticated_request_cannot_change_other_account(self):
        plain = self.dash.app.test_client()
        response = plain.post("/profile/spotify/disconnect", data={"confirmed": "1", "username": "bob"})
        self.assertIn("/login", response.location)
        self.assertIsNotNone(self.repo.getUserCookies("bob"))

    def test_worker_response_entered_before_disconnect_cannot_publish_after_reconnect(self):
        # Keep this synthetic invocation's private event deliberately unset:
        # the epoch, not this worker's cooperation with stop(), must reject it.
        active_request = threading.Event()
        token = _CycleAccessToken(lambda: "fixture-token")
        album = {"id": "album-id", "name": "Synthetic", "release_date": "2020-01-01",
                 "tracks": {"items": []}}
        def reply(kind, ids, headers, stop_event, on_ok):
            self.assertEqual(headers, {"Authorization": "Bearer fixture-token"})
            active_request.set()
            self.assertEqual(self._disconnect().status_code, 302)
            self.assertFalse(self.db.startListener())
            self.assertTrue(self.repo.setUserCookies("alice", {"other": "fixture"},
                                                     expectedEpoch=1, reconnect=True))
            on_ok(ids[0], Mock(status_code=200, json=Mock(return_value=album)))
            return _CatalogBatch(ids, 0, None)

        with patch.object(self.db.repo, "getAlbumsMissingMetadata", return_value=["album-id"]), \
             patch.object(self.db.repo, "getAlbumsWithArtistlessTracks", return_value=[]), \
             patch.object(self.db, "_walkRemainingAlbumTracks", return_value=True), \
             patch.object(self.db, "_spendCatalogBatch", side_effect=reply), \
             patch.object(self.db.repo, "updateAlbumMetadata") as publish, \
             patch.object(self.db.repo, "markAlbumsBackfillAttempted") as stamp:
            event = threading.Event()
            self.assertFalse(self.db._runAlbumMetadataBatch(token, True, event, epoch=0))
            self.assertTrue(active_request.is_set())
            publish.assert_not_called()
            stamp.assert_not_called()
        with patch.object(self.db.repo, "getAlbumsMissingMetadata", return_value=["album-id"]), \
             patch.object(self.db.repo, "getAlbumsWithArtistlessTracks", return_value=[]), \
             patch.object(self.db.repo, "updateAlbumMetadata") as publish, \
             patch.object(self.db.repo, "markAlbumsBackfillAttempted") as stamp, \
             patch.object(self.db, "_walkRemainingAlbumTracks", return_value=True), \
             patch.object(self.db, "_spendCatalogBatch", side_effect=lambda _kind, ids, _headers, _event, on_ok:
                          (on_ok(ids[0], Mock(status_code=200, json=Mock(return_value=album))),
                           _CatalogBatch(ids, 0, None))[1]):
            self.assertTrue(self.db._runAlbumMetadataBatch(token, True, threading.Event(), epoch=2))
            publish.assert_called_once()
            stamp.assert_called_once_with(["album-id"])

    def test_verified_cookie_from_pre_disconnect_cannot_restore_collection(self):
        guest = self.dash.app.test_client()
        self.dash.skipEmailVerification = False
        def verify(_cookies, _email):
            self.assertEqual(self._disconnect().status_code, 302)
            return True
        with patch.object(self.repo, "isEmailVerificationEnabled", return_value=True), \
             patch.object(self.dash, "_verifyCookiesMatchEmail", side_effect=verify):
            response = guest.post("/login", data={"email": "alice@example.com", "cookies": "sp_dc=fixture",
                                                 "spotify_reconnect": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"changed while checking the cookies", response.data)
        self.assertIsNone(self.repo.getUserCookies("alice"))
        self.assertEqual(self.repo.getSpotifyCollectionState("alice")[:2], (1, True))

    def test_disconnected_account_cannot_open_new_sharing(self):
        self.assertEqual(self._disconnect().status_code, 302)
        self.assertEqual(self.repo.createShareRequest("alice", "bob"), "disconnected")
        self.assertEqual(self.repo.createShareRequest("bob", "alice"), "disconnected")
        self.assertEqual(self.repo.getPendingIncomingShares("alice"), [])
        with self.assertRaises(PermissionError):
            self.repo.createShareLink("alice", "wrapped", None, None)
        self.assertIsNotNone(self.repo.createShareLink("bob", "wrapped", None, None))

    def test_purge_sql_error_rolls_back_gate_credentials_and_shares(self):
        link = self.repo.createShareLink("alice", "wrapped", None, None)
        self.repo.updateUserSpotifyCredentials("alice", "fixture-id", "fixture-secret", "fixture-token")
        conn = self.repo.connection()
        conn.execute("""CREATE TRIGGER test_refuse_share_delete BEFORE DELETE ON share_links
                     WHEN OLD.username = 'alice'
                     BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END;""")
        conn.commit()
        self.addCleanup(conn.execute, "DROP TRIGGER IF EXISTS test_refuse_share_delete")
        # Negative control on the actual collector repository connection:
        # this trigger must see Alice's row but not unrelated accounts.
        writer_conn = self.db.repo.connection()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture rollback"), writer_conn:
            writer_conn.execute("DELETE FROM share_links WHERE token=?", (link,))
        self.assertIsNotNone(self.repo.getShareLink(link))
        listener = Mock()
        self.db.listener = listener
        try:
            response = self._disconnect()
            self.assertIn("could+not+be+disconnected", response.location)
            self.assertEqual(self.repo.getSpotifyCollectionState("alice")[:2], (0, False))
            self.assertIsNotNone(self.repo.getUserCookies("alice"))
            self.assertEqual(self.repo.getUserSpotifyCredentials("alice")["refresh_token"], "fixture-token")
            self.assertIsNotNone(self.repo.getShareLink(link))
            listener.stop.assert_not_called()
        finally:
            conn.execute("DROP TRIGGER IF EXISTS test_refuse_share_delete")
            conn.commit()

    def test_milestone_retry_drops_old_epoch_after_disconnect_and_reconnect(self):
        from services.email_service import EMAIL_FAILED, EMAIL_SENT
        from services.email_worker import EmailWorker
        from Database.queries.email_queries import EVENT_MILESTONE_REACHED, EVENT_INVALID_COOKIES

        self.repo.setMilestonesEnabled(True)
        self.repo.setMilestoneRecalcEnabled(False)
        worker = EmailWorker(self.repo)
        rows = [{"kind": "streak", "threshold": 7, "seen": False, "achieved_at": 1.0, "detail": None}]
        with patch("app.detectMilestonesDetailed", return_value=rows), \
             patch("app.queue_email_notification", side_effect=worker.enqueue) as enqueue:
            self.dash._detectMilestonesSafely(self.db, "alice")
            enqueue.assert_called_once()
            self.assertEqual(enqueue.call_args.kwargs["collectionEpoch"], 0)

        with patch("services.email_worker.deliver_email_notification",
                   side_effect=[EMAIL_FAILED, EMAIL_SENT]) as send:
            self.assertTrue(worker.process_one())
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1:3], ("alice", EVENT_MILESTONE_REACHED))
            self.assertEqual(self._disconnect().status_code, 302)
            self.assertTrue(self.repo.setUserCookies("alice", {"fixture": "fresh"}, expectedEpoch=1, reconnect=True))
            # It has not reached retry time: the stale job must be discarded
            # immediately, without either delivery or requeueing.
            self.assertTrue(worker.process_one())
            send.assert_called_once()
            self.assertTrue(worker._queue.empty())
            worker.enqueue("bob", EVENT_INVALID_COOKIES)
            self.assertTrue(worker.process_one())
            self.assertEqual(send.call_args.args[1:3], ("bob", EVENT_INVALID_COOKIES))

    def test_live_cover_response_cannot_publish_after_disconnect_and_reconnect(self):
        from io import BytesIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import MagicMock
        from PIL import Image

        body = BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(body, "PNG")
        response = MagicMock()
        response.__enter__.return_value = response
        synthetic_url = "https://example.invalid/test-cover"
        with TemporaryDirectory() as tmp, patch.object(self.db, "imgDir_tracks", Path(tmp)), \
             patch.object(self.db, "_imageDownloadExecutor") as executor:
            callback = self.db._whileSpotifyConnected(
                0, lambda _items: self.db.saveTrackImg(synthetic_url, "stale-cover"),
                timestamped=True)
            callback([])
            fn, *args = executor.submit.call_args.args
            kwargs = executor.submit.call_args.kwargs
            self.assertEqual(kwargs, {"epoch": 0})
            self.assertEqual(self.repo.connection().execute(
                "SELECT status FROM images WHERE id='stale-cover' AND kind='track'").fetchone()[0], "pending")

            def late_body(_response):
                self.assertEqual(self._disconnect().status_code, 302)
                self.assertTrue(self.repo.setUserCookies(
                    "alice", {"fixture": "fresh"}, expectedEpoch=1, reconnect=True))
                return body.getvalue()

            with patch.object(self.db, "_mediaGet", return_value=response) as fetch, \
                 patch.object(self.db, "_readCappedBody", side_effect=late_body):
                fn(*args, **kwargs)
                fetch.assert_called_once()
            self.assertFalse((Path(tmp) / "stale-cover.jpeg").exists())
            self.assertIsNone(self.repo.connection().execute(
                "SELECT status FROM images WHERE id='stale-cover' AND kind='track'").fetchone())

            # An explicit/non-collection call is not made account-scoped.
            self.db.saveTrackImg(synthetic_url, "manual-cover")
            self.assertEqual(executor.submit.call_args.kwargs, {})

    def test_now_playing_cover_pending_at_disconnect_does_not_make_request(self):
        import time
        from pathlib import Path
        from tempfile import TemporaryDirectory

        state = {
            "is_playing": True, "timestamp": str(int(time.time() * 1000)), "duration": "200000",
            "track": {"uri": "spotify:track:fixture-brand-new", "metadata": {
                "title": "Synthetic", "artist_name": "Fixture",
                "album_uri": "spotify:album:fixture-now-cover",
                "image_xlarge_url": "spotify:image:fixture-image",
            }},
        }
        self.db.listener = Mock(getConnectPlayerState=Mock(return_value=state), run=True)
        self.db.listener_health = "HEALTHY"
        with TemporaryDirectory() as tmp, patch.object(self.db, "imgDir_tracks", Path(tmp)), \
             patch.object(self.db, "_imageDownloadExecutor") as executor:
            self.assertEqual(self.db.getNowPlaying(False)["name"], "Synthetic")
            fn, *args = executor.submit.call_args.args
            kwargs = executor.submit.call_args.kwargs
            self.assertEqual(kwargs, {"epoch": 0})
            self.assertEqual(self._disconnect().status_code, 302)
            self.assertIsNone(self.db.getNowPlaying(False))
            with patch.object(self.db, "_mediaGet") as fetch:
                fn(*args, **kwargs)
                fetch.assert_not_called()
            self.assertIsNone(self.repo.connection().execute(
                "SELECT status FROM images WHERE id='fixture-now-cover' AND kind='track'").fetchone())

    def test_purge_service_requires_current_session_and_collection_epoch(self):
        first = self.repo.disconnectSpotify("alice", expectedSessionVersion=0, expectedEpoch=0)
        self.assertEqual(first, 1)
        self.assertTrue(self.repo.setUserCookies("alice", {"synthetic": "new"},
                                                 expectedEpoch=1, reconnect=True))
        self.assertIsNone(self.repo.disconnectSpotify("alice", expectedSessionVersion=1, expectedEpoch=1))
        self.assertIsNone(self.repo.disconnectSpotify("alice", expectedSessionVersion=0, expectedEpoch=2))
        self.assertEqual(self.repo.getUserCookies("alice"), {"synthetic": "new"})
        self.assertEqual(self.repo.getUserSessionVersion("alice"), 1)

    def test_disconnect_response_carries_only_its_own_committed_session_version(self):
        from config import SESSION_VERSION_KEY

        apply = self.dash.disconnectSpotify

        def apply_then_roll_session(*args, **kwargs):
            version = apply(*args, **kwargs)
            self.repo.bumpUserSessionVersion("alice")
            return version

        with patch.object(self.dash, "disconnectSpotify", side_effect=apply_then_roll_session):
            self.assertIn("success=", self._disconnect().location)
        self.assertEqual(self.repo.getUserSessionVersion("alice"), 2)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess[SESSION_VERSION_KEY], 1)

    def test_listener_refuses_new_web_api_steps_after_lifetime_revocation(self):
        import Database.Listeners.spotifyListener as adapter

        creds = {"client_id": "fixture", "client_secret": "fixture", "refresh_token": "fixture"}
        who = {"id": "alice-id", "email": "alice@example.com"}
        page = [{"track": {"id": "synthetic"}, "played_at": 5}]

        for revoke_at, expected in [
            ("credential read", (0, 0, 0)),
            ("refresh", (1, 0, 0)),
            ("identity", (1, 1, 0)),
            ("history", (1, 1, 1)),
            ("ordinary stop", (1, 1, 1)),
            ("never", (1, 1, 1)),
        ]:
            with self.subTest(revoke_at=revoke_at):
                epoch, disconnected, _ = self.repo.getSpotifyCollectionState("alice")
                self.assertFalse(disconnected)
                generation = self.db._listenerGeneration
                listener = adapter.Listener.__new__(adapter.Listener)
                listener.user = "alice"
                listener.email = "alice@example.com"
                listener._authenticated_user_id = "alice-id"
                listener._stop_event = threading.Event()
                listener._consecutiveScopeErrors = 0
                listener.process_backfill_page = Mock()
                listener._collectionRequestAllowed = self.db._whileSpotifyConnected(
                    epoch, lambda: True, generation=generation)
                listener.get_backfill_enabled = lambda: True
                listener.on_scope_status_change = Mock()
                callback = Mock()
                snapshot = Mock()

                def reply(stage, value):
                    if revoke_at == "ordinary stop" and stage == "history":
                        listener._stop_event.set()
                    if revoke_at == stage:
                        self.assertEqual(self._disconnect().status_code, 302)
                        self.assertTrue(self.repo.setUserCookies(
                            "alice", {"fixture": "new"}, expectedEpoch=epoch + 1, reconnect=True))
                        self.assertFalse(listener._stop_event.is_set(),
                            "this fixture exercises epoch/generation, not just the stop flag")
                    return value

                listener.get_credentials = lambda: reply("credential read", creds)
                with patch.object(adapter, "_refresh_spotify_access_token",
                                  side_effect=lambda *_a, **_k: reply("refresh", "fixture-access")) as refresh, \
                     patch.object(adapter, "_get_current_user_from_web_api",
                                  side_effect=lambda *_a, **_k: reply("identity", who)) as identity, \
                     patch.object(adapter, "_fetch_recently_played_from_web_api",
                                  side_effect=lambda *_a, **_k: reply("history", page)) as history:
                    listener._checkWebApiBackfill(callback, onWebApiSnapshot=snapshot)
                self.assertEqual((refresh.call_count, identity.call_count, history.call_count), expected)
                if revoke_at not in ("never", "ordinary stop"):
                    listener.process_backfill_page.assert_not_called()
                    listener.on_scope_status_change.assert_not_called()
                    callback.assert_not_called()
                    snapshot.assert_not_called()
                else:
                    listener.process_backfill_page.assert_called_once_with(page)
                    listener.on_scope_status_change.assert_called_once_with(False)

    def test_disconnect_signals_cookie_worker_before_joining_metadata(self):
        listener = Mock()
        self.db.listener = listener

        def at_metadata_join():
            self.assertTrue(self.repo.getSpotifyCollectionState("alice")[1])
            listener.signalStop.assert_called_once_with()
            listener.stop.assert_not_called()

        with patch.object(self.db, "stopMetadataBackfiller", side_effect=at_metadata_join) as join:
            self.assertEqual(self._disconnect().status_code, 302)
        join.assert_called_once_with()
        listener.stop.assert_called_once_with()

    def test_interrupted_album_page_pacing_never_starts_next_request(self):
        next_url = "https://example.invalid/fixture-next"
        album = {"tracks": {"items": [{"id": "already-read"}], "next": next_url}}
        event = Mock()
        event.is_set.return_value = False
        event.wait.return_value = True
        with patch("requests.get") as get:
            result = self.db._walkRemainingAlbumTracks(
                album, {"Authorization": "Bearer fixture"}, event, epoch=0)
        self.assertFalse(result)
        event.wait.assert_called_once()
        get.assert_not_called()
        self.assertEqual(album["tracks"]["items"], [{"id": "already-read"}])

    def test_cookie_stop_during_limiter_wait_never_starts_connect_state_request(self):
        from types import SimpleNamespace
        from unittest.mock import PropertyMock
        import Database.Spotify.recentlyPlayed as manager_module

        manager = Mock()
        state = PropertyMock(return_value={})
        type(manager).state = state
        manager._deliberate_close = False
        owner = SimpleNamespace(run=True, manager=manager)

        def acquire(**_kwargs):
            owner.run = False
            return True

        callback = Mock()
        with patch.object(manager_module.SPOTIFY_LIMITER, "acquire", side_effect=acquire):
            manager_module._pollLoopBody(owner, callback)
        state.assert_not_called()
        callback.assert_not_called()

    def test_disconnect_removes_only_the_selected_accounts_legacy_catalog_tags(self):
        conn = self.repo.connection()
        with conn:
            for track_id, tag in (
                ("legacy-catalog-a", "listener_play (user: alice)"),
                ("legacy-catalog-b", "web_api_backfill_play (user: bob)"),
            ):
                track = Client.formatTrack(rawSpotifyTrackForTest(track_id), embedPlaybackInfo=False)
                self.repo.upsertTrack(track, created_reason=tag)
        self.assertIn("success=", self._disconnect().location)
        self.assertEqual(dict(conn.execute(
            "SELECT id, created_reason FROM tracks WHERE id IN (?, ?)",
            ("legacy-catalog-a", "legacy-catalog-b")).fetchall()), {
                "legacy-catalog-a": "listener_play",
                "legacy-catalog-b": "web_api_backfill_play (user: bob)",
            })
