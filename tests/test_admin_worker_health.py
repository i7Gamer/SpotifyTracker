"""Tests for expanded Admin Worker Health insights, including Database worker status
accessors and admin route worker state aggregation."""
import contextlib
import unittest
from unittest.mock import patch, MagicMock
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from Database.database import Database
from app import SpotifyDashboardApp


class TestDatabaseWorkerStatusAccessors(unittest.TestCase):
    def setUp(self):
        self.repo_patcher = patch('Database.database.Repository')
        self.mock_repo_cls = self.repo_patcher.start()
        self.mock_repo = MagicMock()
        self.mock_repo_cls.return_value = self.mock_repo

        self.db = Database.__new__(Database)
        self.db.repo = self.mock_repo
        self.db.user = "alice"
        self.db.autoImporter = MagicMock()
        self.db._initWorkerTelemetry()


    def tearDown(self):
        self.repo_patcher.stop()

    def test_get_spotify_api_worker_status_unconfigured(self):
        self.mock_repo.getUserSpotifyCredentials.return_value = None
        self.db.backfiller_thread = None

        status = self.db.getSpotifyApiWorkerStatus()
        self.assertFalse(status["configured"])
        self.assertFalse(status["running"])
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["failure_rate"], 0.0)
        self.assertIsNone(status["last_error"])

    def test_get_spotify_api_worker_status_running(self):
        self.mock_repo.getUserSpotifyCredentials.return_value = {
            "client_id": "id", "client_secret": "sec", "refresh_token": "token"
        }
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True
        self.db.backfiller_thread = mock_thread

        status = self.db.getSpotifyApiWorkerStatus()
        self.assertTrue(status["configured"])
        self.assertTrue(status["running"])

    def test_get_auto_importer_worker_status(self):
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True
        mock_wd = MagicMock()
        mock_wd.thread = mock_thread
        mock_wd.run = True

        self.db.autoImporter = MagicMock()
        self.db.autoImporter.wd = mock_wd

        status = self.db.getAutoImporterWorkerStatus()
        self.assertTrue(status["configured"])
        self.assertTrue(status["running"])

    def test_get_wrapped_worker_status(self):
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True
        self.db.wrapped_thread = mock_thread

        status = self.db.getWrappedWorkerStatus()
        self.assertTrue(status["configured"])
        self.assertTrue(status["running"])
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["failure_rate"], 0.0)
        self.assertIsNone(status["last_error"])

    def test_get_lastfm_worker_status_includes_telemetry_defaults(self):
        self.mock_repo.getUserLastfmApiKey.return_value = "key"
        self.db.lastfm_thread = None

        status = self.db.getLastfmWorkerStatus()
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["failure_rate"], 0.0)
        self.assertIsNone(status["last_error"])

    def test_get_lastfm_biography_worker_status_includes_telemetry_defaults(self):
        self.mock_repo.getUserLastfmApiKey.return_value = "key"
        self.db.lastfm_biography_thread = None

        status = self.db.getLastfmBiographyWorkerStatus()
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["failure_rate"], 0.0)
        self.assertIsNone(status["last_error"])

    def test_get_lastfm_album_biography_worker_status_includes_telemetry_defaults(self):
        self.mock_repo.getUserLastfmApiKey.return_value = "key"
        self.db.lastfm_album_biography_thread = None

        status = self.db.getLastfmAlbumBiographyWorkerStatus()
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["failure_rate"], 0.0)
        self.assertIsNone(status["last_error"])

    def test_worker_status_reflects_recorded_failures(self):
        self.mock_repo.getUserSpotifyCredentials.return_value = {
            "client_id": "id", "client_secret": "sec", "refresh_token": "token"
        }
        self.db.backfiller_thread = None
        self.db._recordWorkerCycle("spotify_api", success=False, error="Spotify API returned 500")
        self.db._recordWorkerCycle("spotify_api", success=False, error="Spotify API returned 500")

        status = self.db.getSpotifyApiWorkerStatus()
        self.assertEqual(status["consecutive_failures"], 2)
        self.assertEqual(status["failure_rate"], 1.0)
        self.assertEqual(status["last_error"], "Spotify API returned 500")


class TestAdminWorkerHealthRoute(unittest.TestCase):
    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def test_admin_route_renders_expanded_worker_health(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret):
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()

        users = [
            {
                "username": "alice", "email": "alice@example.com",
                "cookies_json": '{"sp_dc": "123"}',
                "spotify_client_id": "client_id", "spotify_refresh_token": "refresh_token",
                "lastfm_api_key": "enc:v1:something",
                "created_at": 1718000000.0, "is_admin": True,
            }
        ]

        mock_db = MagicMock()
        mock_db.getListenerHealth.return_value = {"status": "HEALTHY"}
        mock_db.getLastfmWorkerStatus.return_value = {"configured": True, "running": True}
        mock_db.getSpotifyApiWorkerStatus.return_value = {"configured": True, "running": True}
        mock_db.getLastfmAlbumBiographyWorkerStatus.return_value = {"configured": True, "running": False}
        mock_db.getLastfmBiographyWorkerStatus.return_value = {"configured": True, "running": False}
        mock_db.getAutoImporterWorkerStatus.return_value = {"configured": True, "running": True}
        mock_db.getWrappedWorkerStatus.return_value = {"configured": True, "running": False}

        mock_backup = MagicMock()
        #< the panel reads the worker's own summary now - see BackupWorker.getSummary
        mock_backup.getSummary.return_value = {
            "status": "RUNNING", "consecutive_failures": 0,
            "failure_rate": 0.0, "last_error": None,
        }
        dash.backupWorker = mock_backup

        # adminPage()'s per-user row reads dashboard.user_databases (an
        # already-active session), not get_user_db() - populate it so
        # mock_db's worker statuses actually get exercised by the row.
        dash.user_databases = {"alice": mock_db}

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 0, "total": 0, "percent": 0.0},
                "album": {"covered": 0, "total": 0, "percent": 0.0},
                "artist": {"covered": 0, "total": 0, "percent": 0.0},
                "overall": {"percent": 0.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 0, "total": 0}, "album": {"covered": 0, "total": 0},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }

        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=users),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getPlaysCount', return_value=10),
            patch.object(dash.repo, 'getSkipCount', return_value=2),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
            patch.object(dash, 'get_user_db', return_value=mock_db),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            body = resp.data.decode()

            self.assertEqual(resp.status_code, 200)
            self.assertIn("Spotify API Backfill Workers", body)
            self.assertIn("Last.fm Album Bio Workers", body)
            self.assertIn("Last.fm Artist Bio Workers", body)
            self.assertIn("Auto-Importer Watchdogs", body)
            self.assertIn("Year in Review Calculation Workers", body)
            self.assertIn("Database Backup Service", body)
            self.assertIn('<span class="badge badge-success">HEALTHY: 1</span>', body)

    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def test_admin_route_shows_failing_badge_past_threshold(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret):
        """A worker whose consecutive_failures has reached
        Database.WORKER_HEALTH_FAILING_THRESHOLD surfaces a FAILING badge on
        its summary block; workers below the threshold don't."""
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()

        users = [
            {
                "username": "alice", "email": "alice@example.com",
                "cookies_json": '{"sp_dc": "123"}',
                "spotify_client_id": "client_id", "spotify_refresh_token": "refresh_token",
                "lastfm_api_key": "enc:v1:something",
                "created_at": 1718000000.0, "is_admin": True,
            }
        ]

        mock_db = MagicMock()
        mock_db.getListenerHealth.return_value = {"status": "HEALTHY"}
        mock_db.getSpotifyApiWorkerStatus.return_value = {
            "configured": True, "running": True,
            "consecutive_failures": Database.WORKER_HEALTH_FAILING_THRESHOLD,
            "failure_rate": 1.0, "last_error": "Spotify API unreachable",
        }
        mock_db.getLastfmWorkerStatus.return_value = {
            "configured": True, "running": True,
            "consecutive_failures": 1, "failure_rate": 0.1, "last_error": None,
        }
        mock_db.getLastfmAlbumBiographyWorkerStatus.return_value = {
            "configured": True, "running": False,
            "consecutive_failures": 0, "failure_rate": 0.0, "last_error": None,
        }
        mock_db.getLastfmBiographyWorkerStatus.return_value = {
            "configured": True, "running": False,
            "consecutive_failures": 0, "failure_rate": 0.0, "last_error": None,
        }
        mock_db.getAutoImporterWorkerStatus.return_value = {"configured": True, "running": True}
        mock_db.getWrappedWorkerStatus.return_value = {
            "configured": True, "running": False,
            "consecutive_failures": 0, "failure_rate": 0.0, "last_error": None,
        }

        mock_backup = MagicMock()
        #< the panel reads the worker's own summary now - see BackupWorker.getSummary
        mock_backup.getSummary.return_value = {
            "status": "RUNNING", "consecutive_failures": 0,
            "failure_rate": 0.0, "last_error": None,
        }
        dash.backupWorker = mock_backup
        dash.user_databases = {"alice": mock_db}

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 0, "total": 0, "percent": 0.0},
                "album": {"covered": 0, "total": 0, "percent": 0.0},
                "artist": {"covered": 0, "total": 0, "percent": 0.0},
                "overall": {"percent": 0.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 0, "total": 0}, "album": {"covered": 0, "total": 0},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }

        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=users),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getPlaysCount', return_value=10),
            patch.object(dash.repo, 'getSkipCount', return_value=2),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
            patch.object(dash, 'get_user_db', return_value=mock_db),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            body = resp.data.decode()

            self.assertEqual(resp.status_code, 200)
            self.assertIn('<span class="badge badge-danger">FAILING: 1</span>', body)
            # Below-threshold and zero-failure workers don't render a FAILING badge.
            # Wrapped is the last entry in the Worker Health card, so the next
            # card's heading is the tight end of its block - "Database Backup
            # Service" used to sit right below it and now lives in that next
            # card, which would silently widen this slice past what it checks.
            wrappedBlockStart = body.index("Year in Review Calculation Workers")
            wrappedBlockEnd = body.index("Instance Services")
            self.assertNotIn("FAILING", body[wrappedBlockStart:wrappedBlockEnd])

    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def test_listener_sync_badge_status_colors(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret):
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()

        users = [
            {
                "username": "alice", "email": "alice@example.com",
                "cookies_json": '{"sp_dc": "123"}',
                "spotify_client_id": None, "spotify_refresh_token": None,
                "lastfm_api_key": None, "created_at": 1718000000.0, "is_admin": True,
            },
            {
                "username": "bob", "email": "bob@example.com",
                "cookies_json": '{"sp_dc": "456"}',
                "spotify_client_id": None, "spotify_refresh_token": None,
                "lastfm_api_key": None, "created_at": 1718000000.0, "is_admin": False,
            }
        ]

        mock_db_alice = MagicMock()
        mock_db_alice.getListenerHealth.return_value = {"status": "HEALTHY"}
        mock_db_alice.getLastfmWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_alice.getSpotifyApiWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_alice.getLastfmAlbumBiographyWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_alice.getLastfmBiographyWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_alice.getAutoImporterWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_alice.getWrappedWorkerStatus.return_value = {"configured": False, "running": False}

        mock_db_bob = MagicMock()
        mock_db_bob.getListenerHealth.return_value = {"status": "DEGRADED"}
        mock_db_bob.getLastfmWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_bob.getSpotifyApiWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_bob.getLastfmAlbumBiographyWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_bob.getLastfmBiographyWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_bob.getAutoImporterWorkerStatus.return_value = {"configured": False, "running": False}
        mock_db_bob.getWrappedWorkerStatus.return_value = {"configured": False, "running": False}

        dash.user_databases = {"alice": mock_db_alice, "bob": mock_db_bob}

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 0, "total": 0, "percent": 0.0},
                "album": {"covered": 0, "total": 0, "percent": 0.0},
                "artist": {"covered": 0, "total": 0, "percent": 0.0},
                "overall": {"percent": 0.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 0, "total": 0}, "album": {"covered": 0, "total": 0},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }

        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=users),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getPlaysCount', return_value=10),
            patch.object(dash.repo, 'getSkipCount', return_value=2),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            body = resp.data.decode()

            self.assertEqual(resp.status_code, 200)
            self.assertIn('<span class="badge badge-success">HEALTHY: 1</span>', body)
            self.assertIn('<span class="badge badge-orange">DEGRADED: 1</span>', body)

    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def test_catalog_backfill_coverage_layout_details_below_bar(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret):
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()

        users = [
            {
                "username": "alice", "email": "alice@example.com",
                "cookies_json": None, "spotify_client_id": None, "spotify_refresh_token": None,
                "lastfm_api_key": None, "created_at": 1718000000.0, "is_admin": True,
            }
        ]

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 10, "own_covered": 5, "total": 20, "percent": 50.0, "own_percent": 25.0, "ownPercent": 25.0},
                "album": {"covered": 15, "own_covered": 9, "total": 30, "percent": 50.0, "own_percent": 30.0, "ownPercent": 30.0},
                "artist": {"covered": 20, "own_covered": 20, "total": 40, "percent": 50.0, "own_percent": 50.0, "ownPercent": 50.0},
                "overall": {"percent": 50.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 5, "total": 10}, "album": {"covered": 8, "total": 16},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }

        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=users),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getPlaysCount', return_value=10),
            patch.object(dash.repo, 'getSkipCount', return_value=2),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
            patch.object(dash, 'get_user_db', return_value=None),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            body = resp.data.decode()

            self.assertEqual(resp.status_code, 200)
            self.assertIn("Covered: 10 / 20", body)
            self.assertIn("Covered: 15 / 30", body)
            self.assertIn("Covered: 20 / 40", body)
            self.assertIn("Covered: 5 / 10", body)
            self.assertIn("Covered: 8 / 16", body)
            self.assertIn("Un-inherited: 25.0%", body)
            self.assertIn("Un-inherited: 30.0%", body)
            self.assertNotIn("Un-inherited: 50.0%", body)


class TestAdminBackupServicePanel(unittest.TestCase):
    """The backup row used to report thread liveness and nothing else, so a
    service that had failed every cycle for a month still read RUNNING. It now
    carries the same FAILING badge as the per-user workers, at the same
    threshold (Database.WORKER_HEALTH_FAILING_THRESHOLD)."""

    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def _renderAdmin(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret,
                     backupSummary=None):
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()
        dash.user_databases = {}
        if backupSummary is None:
            dash.backupWorker = None
        else:
            worker = MagicMock()
            worker.getSummary.return_value = backupSummary
            dash.backupWorker = worker

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 0, "total": 0, "percent": 0.0},
                "album": {"covered": 0, "total": 0, "percent": 0.0},
                "artist": {"covered": 0, "total": 0, "percent": 0.0},
                "overall": {"percent": 0.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 0, "total": 0}, "album": {"covered": 0, "total": 0},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }
        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=[]),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
            patch.object(dash, 'get_user_db', return_value=MagicMock()),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            self.assertEqual(resp.status_code, 200)
            return resp.data.decode()

    def _summary(self, **overrides):
        summary = {"status": "RUNNING", "consecutive_failures": 0,
                   "failure_rate": 0.0, "last_error": None}
        summary.update(overrides)
        return summary

    def test_a_healthy_service_shows_running_and_no_failure_badge(self):
        body = self._renderAdmin(backupSummary=self._summary())

        self.assertIn("Database Backup Service", body)
        self.assertNotIn("BACKUPS FAILING", body)

    def test_a_repeatedly_failing_service_is_flagged_with_its_error(self):
        body = self._renderAdmin(backupSummary=self._summary(
            consecutive_failures=Database.WORKER_HEALTH_FAILING_THRESHOLD,
            failure_rate=1.0, last_error="database is locked"))

        self.assertIn("BACKUPS FAILING", body)
        self.assertIn("database is locked", body)

    def test_failures_below_the_threshold_are_shown_without_the_alarm(self):
        """One failed cycle is a blip - a locked database during a checkpoint,
        say - and the next 15-minute check usually clears it."""
        body = self._renderAdmin(backupSummary=self._summary(
            consecutive_failures=1, failure_rate=0.5, last_error="database is locked"))

        self.assertNotIn("BACKUPS FAILING", body)
        self.assertIn("1 FAILED CYCLE", body)

    def test_an_absent_worker_still_renders(self):
        """dash.backupWorker is None on a partially built app - the panel must
        not 500 the whole admin page over it."""
        body = self._renderAdmin()

        self.assertIn("Database Backup Service", body)
        self.assertIn("INACTIVE", body)


class TestAdminSpotifyRateLimitPanel(unittest.TestCase):
    """The Spotify rate-limit block is INSTANCE-wide, unlike every other row in
    the Worker Health card: Spotify limits per IP, so all four listeners and
    every backfiller share one budget (Database/rate_limit.py). It exists
    because a rate-limit event used to be a log line nobody counted - the only
    way to ask "is this getting worse?" was to grep app.log."""

    @patch('app.SpotifyDashboardApp._get_or_create_secret_key', return_value='test-secret-key')
    @patch('app.SpotifyDashboardApp.startVersionCheck_thread')
    @patch('app.SpotifyDashboardApp.checkLogin_thread')
    @patch('app.migrateIfNeeded')
    @patch('app.Path.exists')
    def _renderAdmin(self, mock_exists, mock_migrate, mock_check, mock_version, mock_secret):
        mock_exists.return_value = False
        dash = SpotifyDashboardApp()
        dash.backupWorker = None
        dash.user_databases = {}

        insights = {
            "getCatalogGenreCoverage": {
                "song": {"covered": 0, "total": 0, "percent": 0.0},
                "album": {"covered": 0, "total": 0, "percent": 0.0},
                "artist": {"covered": 0, "total": 0, "percent": 0.0},
                "overall": {"percent": 0.0},
            },
            "getCatalogBiographyCoverage": {
                "artist": {"covered": 0, "total": 0}, "album": {"covered": 0, "total": 0},
            },
            "getRecentRegistrationCounts": {"last_7_days": 0, "last_30_days": 0},
            "getInstanceShareCounts": {"pending": 0, "accepted": 0},
            "getActiveShareLinksCount": 0,
        }
        patches = [
            patch.object(dash.repo, 'getGlobalDatabaseStats', return_value={}),
            patch.object(dash.repo, 'getAllUsersDetails', return_value=[]),
            patch.object(dash.repo, 'isAdmin', return_value=True),
            patch.object(dash.repo, 'getAdminUsernames', return_value=['alice']),
            patch.object(dash, 'is_user_logged_in', return_value=True),
            patch.object(dash, 'get_username_for_email', return_value='alice'),
            patch.object(dash, 'get_user_db', return_value=MagicMock()),
        ]
        for name, value in insights.items():
            patches.append(patch.object(dash.repo, name, return_value=value))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            client = dash.app.test_client()
            with client.session_transaction() as sess:
                sess['email'] = 'alice@example.com'
            resp = client.get("/admin")
            self.assertEqual(resp.status_code, 200)
            return resp.data.decode()

    def test_a_quiet_instance_reports_clear_with_no_events(self):
        body = self._renderAdmin()

        self.assertIn("Spotify Rate Limiting", body)
        self.assertIn("CLEAR", body)
        self.assertIn("EVENTS: 0", body)

    def test_an_open_window_is_reported_with_its_cause_and_time_left(self):
        """The three things an admin needs when tracking pushes back: that it
        IS happening, which Spotify surface complained, and how many times."""
        from Database.rate_limit import SPOTIFY_LIMITER

        SPOTIFY_LIMITER.applyBackoff(30, reason="account-settings/profile")
        SPOTIFY_LIMITER.applyBackoff(30, reason="connect-state")

        body = self._renderAdmin()

        self.assertIn("BACKING OFF", body)
        self.assertIn("EVENTS: 2", body)
        self.assertIn("LAST: connect-state", body)
        self.assertNotIn("CLEAR", body)


if __name__ == "__main__":
    unittest.main()
