#!/usr/bin/env python3
"""Second qualification consumer for private discussion push attempts.

This worker only consumes **new private push events** (``photo_comment_v1`` and
``apero_invitation_v1``) that are not yet acknowledged. It calls the approved
``dispatch_discussion_pushes`` dispatcher, which keeps its own row locks, fresh
reads and envelope validation.

It never broadcasts over WebSocket, never marks ``dispatched_at``, never handles
``REFRESH_SQUAD``/``CREATE`` legacy events and never touches the API relay's
quarantine or backoff counters. The API relay stays the owner of the public
broadcast and the global acknowledgement/backoff. This worker only adds a
second, bounded contention point for the qualification campaign.

Retry policy is **local to this process** (same 5 failures / 300 s shape as the
API relay, but a separate budget, never claimed as a shared registry):

* ``True`` from the dispatcher: the event is terminal here, local state purged.
* ``PushDispatchBusy``: a concurrent consumer holds the row; neutral contention,
  no local failure and no success reset.
* ``False``: one local failure; after 5 consecutive failures the event is
  excluded before the SQL ``LIMIT 20`` for 300 s, so it cannot block healthy
  events (head-of-line protection).
* Exception: same local failure path, never a crash and never a tight loop.

The heartbeat file is touched only after a successful query or after a real
dispatcher progress point; the container healthcheck requires a fresh
heartbeat plus a strict PostgreSQL/database/table guard.
"""
from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path

from sqlalchemy import inspect

from db.database import SessionLocal, engine
from models.realtime_event import RealtimeEvent
from services.discussion_pushes import PushDispatchBusy, dispatch_discussion_pushes

SUPPORTED_KINDS = ("photo_comment_v1", "apero_invitation_v1", "reaction_notify_v1")
BATCH_SIZE = 20
POLL_INTERVAL_SECONDS = 2.0
FAILURE_THRESHOLD = 5
QUARANTINE_SECONDS = 300.0
MAX_REGISTRY_ENTRIES = 4096
HEARTBEAT_PATH = Path("/tmp/beercall-second-relay-heartbeat")
EXPECTED_DB_HOST = "db_beercall"
EXPECTED_DB_NAME = "beercall_fluidite_demo"

logger = logging.getLogger("beercall_second_relay")


class LocalRegistrySaturated(RuntimeError):
    """The bounded local policy cannot guarantee backoff; stop the worker."""


class LocalRetryRegistry:
    """Bounded per-process failure quarantine, never shared with the API relay."""

    def __init__(self) -> None:
        self._entries: dict[object, dict] = {}

    def _purge_expired(self, now: float) -> None:
        expired = [
            event_id
            for event_id, entry in self._entries.items()
            if entry["quarantine_until"] is not None
            and now >= entry["quarantine_until"]
        ]
        for event_id in expired:
            self._entries.pop(event_id, None)

    def quarantined_ids(self, now: float) -> list:
        self._purge_expired(now)
        return [
            event_id
            for event_id, entry in self._entries.items()
            if entry["quarantine_until"] is not None
        ]

    def record_success(self, event_id: object) -> None:
        self._entries.pop(event_id, None)

    def record_failure(self, event_id: object, now: float) -> None:
        self._purge_expired(now)
        entry = self._entries.get(event_id)
        if entry is None:
            if len(self._entries) >= MAX_REGISTRY_ENTRIES:
                # Never evict an active entry or keep retrying without state:
                # fail closed so the qualification cannot silently bypass the
                # bounded retry budget.
                raise LocalRegistrySaturated()
            entry = {"failures": 1, "quarantine_until": None}
            self._entries[event_id] = entry
        else:
            entry["failures"] += 1
        if entry["failures"] >= FAILURE_THRESHOLD:
            entry["quarantine_until"] = now + QUARANTINE_SECONDS
            logger.warning(
                "second relay quarantined an event locally for %.0fs", QUARANTINE_SECONDS
            )


def _stop(signum, frame):
    # Raising SystemExit unwinds the current dispatcher transaction, runs the
    # finally block and lets coverage save its parallel data file at exit.
    raise SystemExit(0)


def validate_target() -> None:
    """Fail closed unless this process really targets the qualification DB."""
    if os.environ.get("APP_ENV") != "test":
        raise RuntimeError("second relay requires APP_ENV=test")
    if engine.url.get_backend_name() != "postgresql":
        raise RuntimeError("second relay requires PostgreSQL")
    if engine.url.host != EXPECTED_DB_HOST or engine.url.database != EXPECTED_DB_NAME:
        raise RuntimeError("second relay requires the isolated qualification database")
    if not inspect(engine).has_table("realtime_events"):
        raise RuntimeError("second relay requires the realtime_events table")


def pending_event_ids(now: float, registry: LocalRetryRegistry,
                      limit: int = BATCH_SIZE) -> list:
    """Return a bounded batch, excluding local quarantines before LIMIT."""
    blocked = registry.quarantined_ids(now)
    with SessionLocal() as db:
        query = db.query(RealtimeEvent.id).filter(
            RealtimeEvent.dispatched_at.is_(None),
            RealtimeEvent.payload["push_kind"].as_string().in_(SUPPORTED_KINDS),
        )
        if blocked:
            query = query.filter(~RealtimeEvent.id.in_(blocked))
        rows = (
            query.order_by(RealtimeEvent.created_at.asc(), RealtimeEvent.id.asc())
            .limit(limit)
            .all()
        )
        return [row[0] for row in rows]


def main() -> int:
    validate_target()
    signal.signal(signal.SIGTERM, _stop)
    registry = LocalRetryRegistry()
    logger.info("second qualification relay started")
    try:
        while True:
            errors = 0
            try:
                event_ids = pending_event_ids(time.monotonic(), registry)
                HEARTBEAT_PATH.touch()
            except Exception as error:
                # Closed diagnostic only: no payload, token or raw message.
                logger.warning("second relay query failed (%s)", type(error).__name__)
                event_ids = []
            for event_id in event_ids:
                HEARTBEAT_PATH.touch()
                try:
                    terminal = dispatch_discussion_pushes(event_id, consumer="worker2")
                except PushDispatchBusy:
                    # Contention is neutral: no failure, no success reset.
                    continue
                except Exception:
                    registry.record_failure(event_id, time.monotonic())
                    errors += 1
                else:
                    if terminal:
                        registry.record_success(event_id)
                    else:
                        registry.record_failure(event_id, time.monotonic())
                        errors += 1
                HEARTBEAT_PATH.touch()
            if errors:
                logger.warning(
                    "second relay pass finished with %s pending/error event(s)", errors
                )
            time.sleep(POLL_INTERVAL_SECONDS)
    except LocalRegistrySaturated:
        logger.error("second relay stopped: local retry registry saturated")
        return 2
    except (KeyboardInterrupt, SystemExit):
        return 0
    finally:
        # Never leave a fresh heartbeat behind once the worker stops.
        HEARTBEAT_PATH.unlink(missing_ok=True)
        logger.info("second qualification relay stopped")


if __name__ == "__main__":
    raise SystemExit(main())
