"""Tests for graceful shutdown of the Listener's background threads.

Left running, spotapi's own LastPlayed background thread can hit a rate-limited
or malformed response while the interpreter is shutting down, producing spurious
errors (KeyError: 'devices') and daemon-thread-join noise on close. stop() must
also stop that thread, bounded by a timeout so shutdown can't hang forever.
"""
import threading
import unittest
from unittest.mock import MagicMock, patch

import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

if isinstance(sys.modules.get("Database.database"), MagicMock):
    del sys.modules["Database.database"]

import app as appModule
from Database.database import Database
from Database.Listeners.spotifyListener import Listener, LISTENER_THREAD_NAME_PREFIX
from config import SHUTDOWN_THREAD_NAME_PREFIX

# Bound for waits that return immediately in a correct run - they turn a hang
# into a failure rather than giving a slow machine "enough" time.
SHUTDOWN_CONCURRENCY_TIMEOUT_SECONDS = 10


def _bareListener():
    listener = Listener.__new__(Listener)
    listener.run = True
    listener.sp = MagicMock()
    return listener


class TestListenerStop(unittest.TestCase):
    def test_stop_sets_run_false(self):
        listener = _bareListener()
        listener.sp.lastPlayedManager = None
        listener.stop()
        self.assertFalse(listener.run)

    def test_stop_is_safe_when_last_played_manager_missing(self):
        """No underlying listener was ever started (e.g. sp is a bare mock)."""
        listener = _bareListener()
        del listener.sp.lastPlayedManager  # getattr(..., None) must handle this
        listener.stop()  # should not raise

    def test_stop_stops_and_joins_last_played_manager_thread(self):
        listener = _bareListener()
        lastPlayedManager = MagicMock()
        lastPlayedManager.run = True
        mockThread = MagicMock(spec=threading.Thread)
        mockThread.is_alive.return_value = True
        lastPlayedManager.thread = mockThread
        listener.sp.lastPlayedManager = lastPlayedManager

        listener.stop()

        self.assertFalse(lastPlayedManager.run)
        mockThread.join.assert_called_once()
        self.assertIn("timeout", mockThread.join.call_args.kwargs)

    def test_stop_does_not_join_dead_thread(self):
        listener = _bareListener()
        lastPlayedManager = MagicMock()
        lastPlayedManager.run = True
        mockThread = MagicMock(spec=threading.Thread)
        mockThread.is_alive.return_value = False
        lastPlayedManager.thread = mockThread
        listener.sp.lastPlayedManager = lastPlayedManager

        listener.stop()

        mockThread.join.assert_not_called()

    def test_stop_closes_the_spotify_session(self):
        """Every login builds a fresh TLSClient (the contamination fix in
        Database/Spotify/client.py), so a listener retired without closing it
        leaked one live curl session per rebuild, atexit-pinned until process
        exit."""
        listener = _bareListener()
        listener.sp.lastPlayedManager = None

        listener.stop()

        listener.sp.close.assert_called_once_with()

    def test_stop_survives_a_failing_session_close(self):
        listener = _bareListener()
        listener.sp.lastPlayedManager = None
        listener.sp.close.side_effect = RuntimeError("already torn down")

        listener.stop()  # must not raise

        self.assertFalse(listener.run)


class TestListenerThreadNaming(unittest.TestCase):
    """The poll thread is the one a failed stop() leaves behind, and it used to
    be an anonymous "Thread-17" - unattributable in a thread dump, and
    invisible to the suite's leaked-thread guard (conftest._noLeakedUserThreads),
    which recognizes per-user threads by name."""

    def _namedThreadFor(self, **identity):
        listener = _bareListener()
        listener._stop_event = threading.Event()
        for attr, value in identity.items():
            setattr(listener, attr, value)
        ran = threading.Event()

        with patch.object(Listener, "startListener", lambda self, *a, **k: ran.set()):
            listener.startListener_thread(MagicMock())
            listener.thread.join(timeout=5)

        self.assertTrue(ran.is_set(), "the poll thread never ran")
        return listener.thread.name

    def test_thread_is_named_after_the_internal_user_key(self):
        self.assertEqual(self._namedThreadFor(user="alice", email="alice@example.com"),
                         f"{LISTENER_THREAD_NAME_PREFIX}alice")

    def test_thread_falls_back_to_the_email_like_every_other_log_line(self):
        """logUser's rule (an unidentifiable line is worse than a private one)
        - callers that pass no user key still get an attributable thread."""
        self.assertEqual(self._namedThreadFor(user=None, email="alice@example.com"),
                         f"{LISTENER_THREAD_NAME_PREFIX}alice@example.com")


class TestListenerSignalStop(unittest.TestCase):
    """signalStop() is the signal-only half of stop(): every stop flag flips,
    but nothing joins and no socket closes - shutdown's phase 1 calls it for
    every user before any join blocks."""

    def test_signal_stop_sets_flags_without_joining_or_closing(self):
        listener = _bareListener()
        listener._stop_event = threading.Event()
        lastPlayedManager = MagicMock()
        lastPlayedManager.run = True
        mockThread = MagicMock(spec=threading.Thread)
        mockThread.is_alive.return_value = True
        lastPlayedManager.thread = mockThread
        listener.sp.lastPlayedManager = lastPlayedManager

        listener.signalStop()

        self.assertFalse(listener.run)
        self.assertTrue(listener._stop_event.is_set())
        self.assertFalse(lastPlayedManager.run)
        self.assertTrue(lastPlayedManager.manager._deliberate_close)
        mockThread.join.assert_not_called()
        lastPlayedManager.manager.ws.close.assert_not_called()
        #< the TLS session close belongs to stop()'s teardown half, after the
        #  joins - phase 1 must not yank connections from running loops
        listener.sp.close.assert_not_called()

    def test_signal_stop_safe_without_last_played_manager(self):
        listener = _bareListener()
        listener.sp.lastPlayedManager = None

        listener.signalStop()  # should not raise

        self.assertFalse(listener.run)

    def test_stop_still_closes_websocket_and_marks_deliberate(self):
        """stop() = signalStop() + the close/join half; the refactor must keep
        closing the websocket and flagging the close as deliberate."""
        listener = _bareListener()
        lastPlayedManager = MagicMock()
        lastPlayedManager.run = True
        mockThread = MagicMock(spec=threading.Thread)
        mockThread.is_alive.return_value = True
        lastPlayedManager.thread = mockThread
        listener.sp.lastPlayedManager = lastPlayedManager

        listener.stop()

        self.assertTrue(lastPlayedManager.manager._deliberate_close)
        lastPlayedManager.manager.ws.close.assert_called_once()
        mockThread.join.assert_called_once()


def _bareDatabase():
    db = Database.__new__(Database)
    db.user = "testuser"
    db.autoImporter = MagicMock()
    db.listener = None
    db._stopping = False
    #< the waitable twin of _stopping, set by signalStop() alongside it so a
    #  sleeping reconnect backoff wakes on this instance's own stop rather than
    #  only on the app-wide shutdown_event below
    db._stopEvent = threading.Event()
    db.shutdown_event = threading.Event()
    db._listener_lock = threading.Lock()
    db._spotify_collection_lock = threading.RLock()
    db._listenerGeneration = 0
    db.repo = MagicMock()
    db.repo.getSpotifyCollectionState.return_value = (0, False, 0.0)
    return db


class TestDatabaseStop(unittest.TestCase):
    def test_stop_stops_listener_and_auto_importer(self):
        db = _bareDatabase()
        db.listener = MagicMock()

        db.stop()

        db.listener.stop.assert_called_once()
        db.autoImporter.wd.stop.assert_called_once()

    def test_stop_is_safe_when_listener_never_started(self):
        db = _bareDatabase()
        db.listener = None

        db.stop()  # should not raise

        db.autoImporter.wd.stop.assert_called_once()

    def test_stop_survives_a_missing_auto_importer_and_still_stops_the_workers(self):
        """stop()'s auto-importer line was the one unguarded access (signalStop
        and getAutoImporterWorkerStatus both guard the same attributes) - and a
        raise there skips the five worker stops behind it, leaving their
        threads signaled but never joined."""
        db = _bareDatabase()
        del db.autoImporter   #< a partially built instance never assigned it
        db.stopMetadataBackfiller = MagicMock()

        db.stop()  # must not raise

        db.stopMetadataBackfiller.assert_called_once()

    def test_stop_survives_an_auto_importer_without_a_watchdog(self):
        db = _bareDatabase()
        db.autoImporter = MagicMock(spec=[])   #< importer built, no .wd on it
        db.stopMetadataBackfiller = MagicMock()

        db.stop()  # must not raise

        db.stopMetadataBackfiller.assert_called_once()

    def test_startListener_stops_existing_listener(self):
        db = _bareDatabase()
        db.cookiesFile = "test_cookies.json"
        db.email = "test@example.com"
        db.user = "testuser"
        db.getUserSpotifyCredentials = MagicMock(return_value=None)

        # Mock _withCookiesFile to just return a dummy mock listener instead of instantiating real Listener
        mock_new_listener = MagicMock()
        db._withCookiesFile = MagicMock(return_value=mock_new_listener)

        # Set an existing mocked listener
        mock_old_listener = MagicMock()
        db.listener = mock_old_listener

        # Mock startListener_thread so we don't try to spawn a real thread
        mock_new_listener.startListener_thread = MagicMock()

        # Mock _health_lock and internal attributes startListener modifies
        db._health_lock = MagicMock()
        db._addToDatabaseFromListener = MagicMock()
        db._makeOnStaleCallback = MagicMock()
        db._reconcileWithWebApiHistory = MagicMock()
        db.listener_session_builds = 0  #< the session ledger __init__ normally seeds
        db._listenerGeneration = 0      #< likewise the reconnect generation counter

        # Invoke startListener
        result = db.startListener()

        # Verify old listener was stopped
        mock_old_listener.stop.assert_called_once()
        self.assertIs(db.listener, mock_new_listener)
        self.assertIs(result, True)


class TestDatabaseSignalStop(unittest.TestCase):
    """Database.signalStop() flips every stop flag/event for this user without
    joining anything - shutdown's phase 1."""

    def test_signal_stop_signals_everything_without_joining(self):
        db = _bareDatabase()
        db.listener = MagicMock()
        db.backfiller_stop_event = threading.Event()
        db.wrapped_stop_event = threading.Event()
        db.lastfm_stop_event = threading.Event()

        db.signalStop()

        self.assertTrue(db._stopping)
        db.listener.signalStop.assert_called_once()
        db.listener.stop.assert_not_called()
        db.autoImporter.wd.signalStop.assert_called_once()
        db.autoImporter.wd.stop.assert_not_called()
        self.assertTrue(db.backfiller_stop_event.is_set())
        self.assertTrue(db.wrapped_stop_event.is_set())
        self.assertTrue(db.lastfm_stop_event.is_set())

    def test_signal_stop_safe_without_listener_or_worker_events(self):
        db = _bareDatabase()  #< bare: no worker stop events, no listener

        db.signalStop()  # should not raise

        self.assertTrue(db._stopping)

    def test_every_worker_stop_event_is_signalled(self):
        """The album-biography worker was once missing from the hand-written
        tuple here, so it kept running full Last.fm batches (up to 20
        rate-limited lookups plus DB writes) while other users' threads were
        being joined. This walks the declared list so a new worker that
        forgets to register still fails loudly - and pins that every declared
        name is a real attribute on a constructed Database."""
        from Database.database import Database

        db = _bareDatabase()
        events = {}
        for name in Database.WORKER_STOP_EVENT_NAMES:
            events[name] = threading.Event()
            setattr(db, name, events[name])

        db.signalStop()

        for name, event in events.items():
            with self.subTest(event=name):
                self.assertTrue(event.is_set())



class TestStartListenerShutdownGate(unittest.TestCase):
    """startListener must refuse to (re)connect once stop was requested, and
    must tear down a freshly-built listener when stop arrived while the slow
    Spotify login was in flight - otherwise a stale-feed reconnect can
    resurrect a listener mid-shutdown that nothing can reach afterwards."""

    def test_stop_sets_stopping_and_refuses_future_startListener(self):
        db = _bareDatabase()

        db.stop()

        self.assertTrue(db._stopping)
        db._withCookiesFile = MagicMock()
        self.assertIs(db.startListener(), False)
        db._withCookiesFile.assert_not_called()

    def test_startListener_refuses_when_shutdown_event_set(self):
        db = _bareDatabase()
        db.shutdown_event.set()
        db._withCookiesFile = MagicMock()

        self.assertIs(db.startListener(), False)

        db._withCookiesFile.assert_not_called()

    def test_startListener_discards_fresh_listener_when_stop_arrives_mid_login(self):
        db = _bareDatabase()
        db.cookiesFile = "test_cookies.json"
        db.email = "test@example.com"
        db.getUserSpotifyCredentials = MagicMock(return_value=None)
        mock_new_listener = MagicMock()

        def buildListenerAndReceiveStop(_factory):
            db._stopping = True  #< stop() gave up on the lock while we were logging in
            return mock_new_listener

        db._withCookiesFile = MagicMock(side_effect=buildListenerAndReceiveStop)

        self.assertIs(db.startListener(), False)

        mock_new_listener.stop.assert_called_once()
        mock_new_listener.startListener_thread.assert_not_called()
        self.assertIsNone(db.listener)

    def test_stop_proceeds_when_listener_lock_is_held_elsewhere(self):
        """An in-flight startListener holds the listener lock through a live
        Spotify login (~15s) - stop() must give up on the lock after a bounded
        wait and still stop the current listener rather than deadlock."""
        db = _bareDatabase()
        db.listener = MagicMock()
        db.LISTENER_STOP_LOCK_TIMEOUT_SECONDS = 0.05  #< instance override keeps the test fast
        db._listener_lock.acquire()  #< simulate the in-flight startListener
        try:
            db.stop()  # must return, not deadlock
        finally:
            db._listener_lock.release()

        db.listener.stop.assert_called_once()


class TestAppShutdownTwoPhase(unittest.TestCase):
    """shutdown() must SIGNAL every user's stop flags before JOINING any user's
    threads - while user A's threads were being joined, user B's still-running
    listener used to hit its stale-feed check and resurrect itself
    mid-shutdown (the 2026-07-17 hang)."""

    def _bareApp(self):
        from app import SpotifyDashboardApp
        dash = SpotifyDashboardApp.__new__(SpotifyDashboardApp)
        dash._stop_event = threading.Event()
        dash.backupWorker = MagicMock()
        dash._db_lock = threading.RLock()
        dash._userLocks = {}
        dash._userLocksGuard = threading.Lock()
        dash.user_databases = {}
        dash._activatedUsers = set()
        return dash

    def test_signals_all_users_before_joining_any(self):
        """Every signal precedes every stop. The order WITHIN each phase is
        deliberately not asserted - phase 2 runs the users concurrently."""
        dash = self._bareApp()
        order = []
        orderLock = threading.Lock()

        def record(kind, name):
            with orderLock:
                order.append((kind, name))

        for name in ("alice", "bob"):
            db = MagicMock()
            db.user = name
            db.signalStop.side_effect = lambda n=name: record("signal", n)
            db.stop.side_effect = lambda n=name: record("stop", n)
            dash.user_databases[name] = db

        dash.shutdown()

        self.assertTrue(dash._stop_event.is_set())
        dash.backupWorker.stop.assert_called_once()
        self.assertEqual([kind for kind, _ in order], ["signal", "signal", "stop", "stop"])
        self.assertEqual({name for kind, name in order if kind == "signal"}, {"alice", "bob"})
        self.assertEqual({name for kind, name in order if kind == "stop"}, {"alice", "bob"})

    def test_users_are_stopped_concurrently(self):
        """Phase 2's joins are bounded but not short - two listener joins, the
        watchdog and five workers, ~27s per user in the worst case. Run one
        user after another that is 27s TIMES the user count, past any
        container's stop grace period; run together it stays 27s however many
        users there are. Deterministic: each stop blocks until every other has
        started, so the test can only pass if they really do overlap."""
        dash = self._bareApp()
        userCount = 3
        allStarted = threading.Barrier(userCount, timeout=SHUTDOWN_CONCURRENCY_TIMEOUT_SECONDS)

        def blockUntilEveryoneStarted():
            allStarted.wait()   #< raises BrokenBarrierError on timeout, failing the stop

        for index in range(userCount):
            db = MagicMock()
            db.user = f"user{index}"
            db.stop.side_effect = blockUntilEveryoneStarted
            dash.user_databases[db.user] = db

        dash.shutdown()   #< hangs here if the stops are sequential

        for db in dash.user_databases.values():
            db.stop.assert_called_once()
        self.assertFalse(allStarted.broken, "the stops did not overlap")

    def test_a_user_that_will_not_stop_does_not_hold_up_shutdown(self):
        """A Database.stop() is internally bounded, but if one ever wedges
        anyway, shutdown must still return - the process is on a clock (the
        compose file's stop_grace_period) and the other users still need their
        threads stopped."""
        dash = self._bareApp()
        release = threading.Event()
        self.addCleanup(release.set)
        wedged = MagicMock()
        wedged.user = "wedged"
        wedged.stop.side_effect = lambda: release.wait(timeout=SHUTDOWN_CONCURRENCY_TIMEOUT_SECONDS)
        quick = MagicMock()
        quick.user = "quick"
        dash.user_databases = {"wedged": wedged, "quick": quick}

        with patch.object(appModule, "USER_STOP_JOIN_TIMEOUT_SECONDS", 0.05), \
             self.assertLogs("app", level="WARNING") as logs:
            dash.shutdown()   #< must return without waiting out the wedged user

        quick.stop.assert_called_once()
        self.assertTrue(any("wedged" in line for line in logs.output))

    def test_the_phase_two_deadline_is_shared_across_users(self):
        """USER_STOP_JOIN_TIMEOUT_SECONDS bounds the whole of phase 2, not each
        user's share of it.

        Joining wedged users one after another at the full timeout each costs
        the budget TIMES the user count - the very growth stopping them
        concurrently was meant to remove, and past what
        tests/test_compose_shutdown_budget.py reserves of the compose file's
        stop_grace_period, so the container is SIGKILLed partway through.
        `join(timeout=)` returns after the whole timeout when the thread is
        still running, so overlapping the stops does not by itself bound the
        joins that follow them.

        Asserted on the timeouts the joins actually receive rather than on
        elapsed wall-clock, so it states the invariant instead of racing it."""
        dash = self._bareApp()
        release = threading.Event()
        self.addCleanup(release.set)
        for index in range(3):
            db = MagicMock()
            db.user = f"wedged{index}"
            db.stop.side_effect = lambda: release.wait(timeout=SHUTDOWN_CONCURRENCY_TIMEOUT_SECONDS)
            dash.user_databases[db.user] = db

        joinTimeouts = []
        realJoin = threading.Thread.join

        def recordingJoin(thread, timeout=None):
            if thread.name.startswith(SHUTDOWN_THREAD_NAME_PREFIX):
                joinTimeouts.append(timeout)
            return realJoin(thread, timeout)

        budgetSeconds = 0.3
        with patch.object(appModule, "USER_STOP_JOIN_TIMEOUT_SECONDS", budgetSeconds), \
             patch.object(threading.Thread, "join", recordingJoin), \
             self.assertLogs("app", level="WARNING"):
            dash.shutdown()

        self.assertEqual(len(joinTimeouts), len(dash.user_databases),
                         "every user's stopper thread should be joined")
        self.assertLessEqual(
            sum(joinTimeouts), budgetSeconds,
            "the joins may spend one budget between them, not one budget each")

    def test_one_failing_user_does_not_block_the_rest(self):
        dash = self._bareApp()
        bad = MagicMock()
        bad.user = "bad"
        bad.signalStop.side_effect = RuntimeError("boom-signal")
        bad.stop.side_effect = RuntimeError("boom-stop")
        good = MagicMock()
        good.user = "good"
        dash.user_databases = {"bad": bad, "good": good}

        dash.shutdown()  # must not raise

        good.signalStop.assert_called_once()
        good.stop.assert_called_once()

    def test_a_failing_process_worker_does_not_skip_the_user_databases(self):
        """The two process-wide workers are stopped before the per-user loop,
        which is the part with the try/except. An exception up there (a stubbed
        or missing backupWorker, an EmailWorker join blowing up) used to abort
        shutdown before a single user's threads were signaled, let alone
        joined - the exact "threads outlive shutdown" failure the whole
        two-phase dance exists to prevent."""
        dash = self._bareApp()
        dash.backupWorker = None   #< as good as any failure: shutdown() called .stop() on it
        db = MagicMock()
        db.user = "alice"
        dash.user_databases = {"alice": db}

        dash.shutdown()   # must not raise

        db.signalStop.assert_called_once()
        db.stop.assert_called_once()

    def test_get_user_db_shares_shutdown_event_with_app(self):
        """Databases must observe the app-wide stop event, or the reconnect
        gates never fire."""
        dash = self._bareApp()
        with patch("dashboard.user_registry.Database") as MockDatabase:
            MockDatabase.return_value = MagicMock()
            dash.get_user_db("alice", "alice@example.com")

        self.assertIs(MockDatabase.call_args.kwargs.get("shutdown_event"),
                      dash._stop_event)


if __name__ == "__main__":
    unittest.main()
