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

Cadence: one dispatcher invocation per selected event per pass, at most
``BATCH_SIZE`` events, then a fixed ``POLL_INTERVAL_SECONDS`` pause. There is no
immediate retry loop on errors; a later pass is the only retry. Run it under the
campaign coverage rcfile so the dispatcher code is measured in parallel mode.
"""
from __future__ import annotations

import logging
import signal
import time

from db.database import SessionLocal
from models.realtime_event import RealtimeEvent
from services.discussion_pushes import dispatch_discussion_pushes

SUPPORTED_KINDS = ("photo_comment_v1", "apero_invitation_v1")
BATCH_SIZE = 20
POLL_INTERVAL_SECONDS = 2.0

logger = logging.getLogger("beercall_second_relay")


def _stop(signum, frame):
    # Raising SystemExit unwinds the current dispatcher transaction, runs the
    # finally block and lets coverage save its parallel data file at exit.
    raise SystemExit(0)


def pending_event_ids(limit: int = BATCH_SIZE) -> list:
    """Return a bounded batch of unacknowledged new-kind event ids."""
    with SessionLocal() as db:
        rows = (
            db.query(RealtimeEvent.id)
            .filter(
                RealtimeEvent.dispatched_at.is_(None),
                RealtimeEvent.payload["push_kind"].as_string().in_(SUPPORTED_KINDS),
            )
            .order_by(RealtimeEvent.created_at.asc(), RealtimeEvent.id.asc())
            .limit(limit)
            .all()
        )
        return [row[0] for row in rows]


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    logger.info("second qualification relay started")
    try:
        while True:
            failures = 0
            try:
                event_ids = pending_event_ids()
            except Exception as error:
                # Closed diagnostic only: no payload, token or raw message.
                logger.warning("second relay query failed (%s)", type(error).__name__)
                event_ids = []
            for event_id in event_ids:
                try:
                    dispatch_discussion_pushes(event_id)
                except Exception:
                    failures += 1
            if failures:
                logger.warning("second relay pass finished with %s error(s)", failures)
            time.sleep(POLL_INTERVAL_SECONDS)
    except (KeyboardInterrupt, SystemExit):
        return 0
    finally:
        logger.info("second qualification relay stopped")


if __name__ == "__main__":
    raise SystemExit(main())
