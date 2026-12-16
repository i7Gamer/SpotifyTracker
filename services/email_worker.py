# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from Database.repository import Repository

from services.email_service import EMAIL_FAILED, deliver_email_notification, get_smtp_config

logger = logging.getLogger(__name__)

EMAIL_WORKER_POLL_INTERVAL_SECONDS = 2.0
# A database preparation failure or failed SMTP send is tried this many
# times in all, this far apart, before the job is dropped with an
# error line naming it. Bounded, because the queue has no consumer but this
# thread and a relay that is down for good must not pin every later mail
# behind one that will never go. Only a FAILED attempt comes back; a SKIPPED one
# (see email_service) was a decision.
EMAIL_MAX_SEND_ATTEMPTS = 3
EMAIL_RETRY_DELAY_SECONDS = 60.0
# How long stop() waits for the worker thread, which can be inside an SMTP
# send. Part of the shutdown budget the compose file's stop_grace_period has to
# cover (tests/test_compose_shutdown_budget.py).
EMAIL_WORKER_STOP_JOIN_TIMEOUT_SECONDS = 3.0


class _EmailJob(NamedTuple):
    """One queued notification. `attempt` is the preparation/send attempt this job
    is waiting to make (1 for a fresh enqueue); `notBefore` is the monotonic
    time a retry becomes due, 0 for a job that can go right away."""
    username: str
    eventType: str
    context: dict[str, Any]
    attempt: int = 1
    notBefore: float = 0.0
    collectionEpoch: int | None = None


class EmailWorker:
    """Background worker thread that processes queued email notification dispatches."""

    def __init__(self, repo: Repository | None = None):
        self._repo = repo
        self._queue: queue.Queue[_EmailJob] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def bind_repo(self, repo: Repository) -> None:
        """Attach the shared Repository this worker's jobs should use, instead
        of each job opening its own throwaway connection (see process_one)."""
        self._repo = repo

    def get_summary(self, repo: Repository | None = None) -> dict[str, Any]:
        """Return status summary of the email worker for admin status views."""
        target_repo = repo if repo is not None else self._repo
        if target_repo is None:
            from Database.repository import Repository
            target_repo = Repository()

        try:
            config = get_smtp_config(target_repo)
            enabled = config.get("enabled", False)
            smtp_configured = bool(str(config.get("host") or "").strip())
        except Exception as e:
            logger.warning("Failed to retrieve SMTP config in EmailWorker.get_summary: %s", e)
            enabled = False
            smtp_configured = False

        t = self._thread
        is_running = t is not None and t.is_alive()
        if not enabled:
            status = "DISABLED"
        elif is_running:
            status = "RUNNING"
        else:
            status = "INACTIVE"


        return {
            "status": status,
            "queue_size": self._queue.qsize(),
            "enabled": enabled,
            "smtp_configured": smtp_configured,
        }

    def enqueue(self, username: str, event_type: str, context: dict[str, Any] | None = None,
                *, collectionEpoch: int | None = None) -> None:
        """Enqueue an email notification job."""
        self._queue.put(_EmailJob(username, event_type, context or {}, collectionEpoch=collectionEpoch))

    def process_one(self) -> bool:
        """Process a single job from the queue if present. Returns True if a
        job was processed - a retry that is not yet due is put back at the tail
        and counts as nothing processed, so an idle loop waits its interval
        instead of spinning on it. The tail, not the head: a job queued behind
        the waiting retry goes out on the next call rather than after it."""
        try:
            job = self._queue.get_nowait()
        except queue.Empty:
            return False

        try:
            from Database.repository import Repository
            repo = self._repo
            if job.collectionEpoch is not None:
                repo = repo if repo is not None else Repository()
                epoch, disconnected, _ = repo.getSpotifyCollectionState(job.username)
                if disconnected or epoch != job.collectionEpoch:
                    return True
            if job.notBefore > time.monotonic():
                self._queue.put(job)
                return False
            # This check admits the attempt; no account lock spans SMTP.
            # The next retry must pass the epoch check again.
            repo = repo if repo is not None else Repository()
            outcome = deliver_email_notification(repo, job.username, job.eventType, job.context)
            if outcome == EMAIL_FAILED:
                self._retryOrDrop(job)
        except Exception as e:
            logger.error("Error processing email notification for %s (%s): %s", job.username, job.eventType, e)
        finally:
            self._queue.task_done()
        return True

    def _retryOrDrop(self, job: _EmailJob) -> None:
        """Preparation or sending failed: queue the next attempt, or say the job is gone.
        The service has already logged the underlying error; these lines
        carry the attempt count, which is the part it cannot know."""
        if job.attempt >= EMAIL_MAX_SEND_ATTEMPTS:
            logger.error("Giving up on notification email (%s) for %s after %d attempts",
                         job.eventType, job.username, job.attempt)
            return
        logger.warning("Notification email (%s) for %s failed on attempt %d/%d - retrying in %.0fs",
                       job.eventType, job.username, job.attempt, EMAIL_MAX_SEND_ATTEMPTS,
                       EMAIL_RETRY_DELAY_SECONDS)
        self._queue.put(job._replace(attempt=job.attempt + 1,
                                     notBefore=time.monotonic() + EMAIL_RETRY_DELAY_SECONDS))

    def start(self) -> None:
        """Start the background worker thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        # A fresh event per run, passed INTO the loop rather than read back off
        # self - the invariant PeriodicWorkerMixin documents. stop() joins with
        # a timeout, so a worker inside a slow SMTP send can outlive it;
        # reusing and clearing one event would hand that thread a cleared flag
        # and revive it. This is now the ONLY thing keeping an outliving thread
        # on its way out: stop() releases its reference, so the is_alive check
        # above no longer stands between the two (and used to be what made
        # stop()+start() leave nothing running at all - see stop()).
        stopEvent = threading.Event()
        self._stop_event = stopEvent
        self._thread = threading.Thread(target=self._run, args=(stopEvent,),
                                        daemon=True, name="EmailWorker")
        self._thread.start()

    def _run(self, stopEvent: threading.Event) -> None:
        while not stopEvent.is_set():
            processed = self.process_one()
            if not processed:
                # wait(), not sleep(): an idle worker has to notice the stop
                # flag inside the join window, or stop() returns while the
                # thread is still parked. Shutdown used to work only because
                # the interval was shorter than the join timeout.
                stopEvent.wait(EMAIL_WORKER_POLL_INTERVAL_SECONDS)

    def _pendingByEvent(self) -> dict[str, int]:
        """What is still queued, counted by event type - read WITHOUT removing
        it. Draining here would make a later start() silently lose jobs it
        would otherwise still send, and stop() has no business deciding that.

        Taken under the queue's own mutex because that is the only way to read
        the backlog rather than consume it; qsize() answers "how many", and
        "how many" is not the question the caller has (see stop())."""
        with self._queue.mutex:
            pending = list(self._queue.queue)
        counts: dict[str, int] = {}
        for job in pending:
            counts[job.eventType] = counts.get(job.eventType, 0) + 1
        return counts

    def stop(self) -> None:
        """Stop the background worker thread.

        Deliberately does NOT drain what is left: draining would put an
        unbounded number of SMTP sends inside the join budget the compose
        file's stop_grace_period has to cover. The cost of dropping one is not
        the same for every event, which is why the line below names them:

        - invalid_cookies re-fires on its own, constantly - the listener that
          raises it is rebuilt on every stale-feed reconnect.
        - api_key_failed re-fires too, on the next detection pass, for as long
          as the key is still failing.
        - share_request does NOT. createShareRequest answers
          "already_requested" the second time and enqueues nothing, so that
          mail is gone for good and only the in-app request survives.

        (The cooldown never stands in the way of a retry either: it is stamped
        on a SUCCESSFUL send only, see email_service.)"""
        self._stop_event.set()
        # Released here, and joined through the local. start() declines while a
        # thread is alive, and the join below is BOUNDED - so a worker part-way
        # through an SMTP send outlives stop() while already exiting on the
        # event just set. Holding the reference let that thread block its own
        # replacement: stop() then start() returned with nothing running and
        # start() believing otherwise, and every later enqueue() queued behind
        # no consumer. A thread this worker no longer owns cannot answer for
        # whether a new one is needed.
        #
        # The join itself stays, on the local, because it is what covers that
        # in-flight send - the budget tests/test_compose_shutdown_budget.py
        # sizes the compose stop_grace_period against. Clearing the reference
        # WITHOUT it would make shutdown return instantly and that budget a
        # statement about nothing.
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=EMAIL_WORKER_STOP_JOIN_TIMEOUT_SECONDS)
        counts = self._pendingByEvent()
        if counts:
            breakdown = ", ".join(f"{eventType}={count}" for eventType, count in sorted(counts.items()))
            logger.warning("EmailWorker stopped with %d undelivered notification(s): %s",
                           sum(counts.values()), breakdown)


# Module-level singleton worker instance
EMAIL_WORKER = EmailWorker()


def queue_email_notification(username: str, event_type: str, context: dict[str, Any] | None = None,
                             *, collectionEpoch: int | None = None) -> None:
    """Helper function to enqueue an email notification into the background worker."""
    if collectionEpoch is None:
        EMAIL_WORKER.enqueue(username, event_type, context)
    else:
        EMAIL_WORKER.enqueue(username, event_type, context, collectionEpoch=collectionEpoch)
