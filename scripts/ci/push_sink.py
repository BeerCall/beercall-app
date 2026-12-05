#!/usr/bin/env python3
"""Standalone HTTP push-capture sink for the isolated E2E qualification.

This process simulates a push transport endpoint. It is **not** a proof of the
Firebase SDK, of an operating system or of real delivery: the later network E2E
runs are the proof, this sink only captures what the application sends.

Closed protocol (all response bodies are JSON unless stated otherwise):

* ``GET /health`` -> ``200 {"status": "ok"}`` (no authentication).
* ``POST /deliver`` with ``{"token", "event_id", "title", "body", "data"}``
  (plus optional ``"tag"`` and ``"renotify"`` captured together)
  -> ``200 {"status": "accepted"}``
  -> ``200 {"status": "rejected", "reason": "unregistered"|"invalid_request"}``
  -> ``200 {"status": "pending", "category": "authorization"|"firebase_error"}``
* ``GET /records`` -> ``200 {"records": [...]}``. Every authenticated
  synthetic delivery attempt with a valid input is captured at reception,
  before its delay or simulated response. A record is an attempt, not an
  acceptance, an SDK call or an OS delivery. Once any attempt could not be
  captured because of a capacity limit, an irreversible latch makes every
  later ``GET /records`` answer HTTP 503 ``{"error": "capture_incomplete"}``
  instead of a silently partial list.
* ``POST /scenario`` with ``{"token", "mode", "delay_ms"?}`` configures the
  simulated outcome for one synthetic token. Default is accepted, delay 0.

``mode`` is a closed set: ``accepted``, ``rejected_unregistered``,
``rejected_invalid_request``, ``pending_authorization``,
``pending_firebase_error``, ``http_error`` (HTTP 503), ``invalid_json``
(HTTP 200 with a non-JSON body), ``unknown_status`` (HTTP 200 with an unknown
status) and ``timeout`` (held beyond the 5 s client timeout, then pending).

The last three routes require ``Authorization: Bearer <PUSH_SINK_SECRET>``
compared in constant time. Only synthetic tokens prefixed
``e2e-notification-`` are accepted; other values are answered as
``invalid_request`` without being logged or recorded. Records stay in memory,
bounded, and contain only the synthetic token, event_id, message and data.
No application module, database, Firebase credential or outbound network call
is used. The sink is expected to run without any host port, inside the
disposable qualification network, under 64 MiB / 0.10 CPU.

Captures are bounded to 500 attempts and 1 MiB of encoded JSON. When the
capture is full, ``/deliver`` answers HTTP 503 ``{"error": "capture_full"}`` so
the qualification fails explicitly instead of losing evidence or reporting a
success. That refusal sets an irreversible ``capture_incomplete`` latch: every
later ``/records`` call answers HTTP 503 ``{"error": "capture_incomplete"}``
and never a partial list. At most one bounded ``/records`` response is built
and sent at a time; other concurrent calls receive HTTP 503
``{"error": "records_busy"}`` without setting the latch.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOST = "0.0.0.0"
PORT = 8766
SECRET_ENV = "PUSH_SINK_SECRET"

MAX_BODY_BYTES = 64 * 1024
MAX_RECORDS = 500
MAX_CAPTURE_BYTES = 1024 * 1024
MAX_RECORDS_RESPONSE_BYTES = MAX_CAPTURE_BYTES + MAX_RECORDS + 64
MAX_SCENARIOS = 200
MAX_CONCURRENCY = 16
MAX_DELAY_MS = 5000
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 1000
MAX_DATA_ENTRIES = 16
MAX_DATA_VALUE_LENGTH = 512
TIMEOUT_HOLD_SECONDS = 6.0
SOCKET_TIMEOUT_SECONDS = 10.0

RECORDS_PREFIX = b'{"records":['
RECORDS_SUFFIX = b"]}"

ROUTE_NAMES = {
    "/health": "health",
    "/deliver": "deliver",
    "/records": "records",
    "/scenario": "scenario",
}
KNOWN_METHODS = frozenset({"GET", "POST"})

TOKEN_RE = re.compile(r"^e2e-notification-[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
EVENT_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
DATA_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

DELIVER_BASE_KEYS = frozenset({"token", "event_id", "title", "body", "data"})
DELIVER_OPTIONAL_KEYS = frozenset({"tag", "renotify"})
DELIVER_KEYS = DELIVER_BASE_KEYS | DELIVER_OPTIONAL_KEYS
TAG_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
SCENARIO_KEYS = frozenset({"token", "mode", "delay_ms"})
MODES = frozenset({
    "accepted",
    "rejected_unregistered",
    "rejected_invalid_request",
    "pending_authorization",
    "pending_firebase_error",
    "http_error",
    "invalid_json",
    "unknown_status",
    "timeout",
})


def _records_body(parts: list[bytes]) -> bytearray | None:
    """Build the bounded JSON response in one buffer, or None if oversized."""
    size = (
        len(RECORDS_PREFIX)
        + sum(len(part) for part in parts)
        + max(0, len(parts) - 1)
        + len(RECORDS_SUFFIX)
    )
    if size > MAX_RECORDS_RESPONSE_BYTES:
        return None
    body = bytearray(size)
    cursor = len(RECORDS_PREFIX)
    body[:cursor] = RECORDS_PREFIX
    for index, part in enumerate(parts):
        if index:
            body[cursor] = 0x2C  # comma separator
            cursor += 1
        body[cursor:cursor + len(part)] = part
        cursor += len(part)
    body[cursor:cursor + len(RECORDS_SUFFIX)] = RECORDS_SUFFIX
    return body


class SinkState:
    """In-memory scenario configuration and delivery-attempt captures."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[bytes] = []
        self._record_bytes = 0
        self._capture_incomplete = False
        self._scenarios: dict[str, tuple[str, int]] = {}

    def scenario(self, token: str) -> tuple[str, int]:
        with self._lock:
            return self._scenarios.get(token, ("accepted", 0))

    def set_scenario(self, token: str, mode: str, delay_ms: int) -> bool:
        with self._lock:
            if token not in self._scenarios and len(self._scenarios) >= MAX_SCENARIOS:
                return False
            self._scenarios[token] = (mode, delay_ms)
            return True

    def capture(self, entry: dict) -> bool:
        """Record one valid attempt at reception, bounded by count and bytes.

        Any capacity refusal sets an irreversible latch under the same lock so
        no later snapshot can look complete after a lost attempt.
        """
        encoded = json.dumps(
            entry, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        with self._lock:
            if self._capture_incomplete:
                return False
            if len(self._records) >= MAX_RECORDS:
                self._capture_incomplete = True
                return False
            if self._record_bytes + len(encoded) > MAX_CAPTURE_BYTES:
                self._capture_incomplete = True
                return False
            self._records.append(encoded)
            self._record_bytes += len(encoded)
            return True

    def record_snapshot(self) -> tuple[list[bytes], bool]:
        """Atomically read the records and the irreversible loss latch."""
        with self._lock:
            return list(self._records), self._capture_incomplete


class SinkServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state: SinkState, secret_digest: bytes):
        super().__init__(address, handler)
        self.state = state
        self.secret_digest = secret_digest
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
        self.records_slot = threading.BoundedSemaphore(1)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class SinkHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BeerCallPushSink/1"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, fmt, *args):
        # Only a closed route name and a known method, never the raw target,
        # query, headers, body, token or secret.
        route = ROUTE_NAMES.get(self._route_path(), "unknown")
        method = self.command if self.command in KNOWN_METHODS else "OTHER"
        sys.stderr.write(f"{method} {route}\n")

    def _route_path(self) -> str:
        try:
            return urlsplit(self.path).path
        except ValueError:
            return ""

    def _send_raw(self, status: int, body: bytes | bytearray, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, body, "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        provided = header[len("Bearer "):].encode("utf-8", "surrogateescape")
        return hmac.compare_digest(
            hashlib.sha256(provided).digest(), self.server.secret_digest
        )

    def _read_payload(self) -> tuple[dict | None, int | None]:
        """Return (payload, error_status); error_status None means valid JSON."""
        if self.headers.get("Transfer-Encoding"):
            return None, 400
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or not raw_length.isdigit():
            return None, 400
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            return None, 413
        if length == 0:
            return None, 400
        raw = self.rfile.read(length)
        if len(raw) != length:
            return None, 400
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, 400
        if not isinstance(payload, dict):
            return None, 400
        return payload, None

    def do_GET(self) -> None:
        path = self._route_path()
        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/records":
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            if not self.server.records_slot.acquire(blocking=False):
                self._send_json(503, {"error": "records_busy"})
                return
            try:
                parts, incomplete = self.server.state.record_snapshot()
                if incomplete:
                    # A lost attempt is irreversible: never return a partial
                    # list that could look like complete evidence.
                    self._send_json(503, {"error": "capture_incomplete"})
                    return
                body = _records_body(parts)
                if body is None:
                    self._send_json(503, {"error": "records_response_too_large"})
                    return
                self._send_raw(200, body, "application/json; charset=utf-8")
            finally:
                self.server.records_slot.release()
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path = self._route_path()
        if path == "/deliver":
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            payload, error_status = self._read_payload()
            if error_status is not None:
                self._send_json(error_status, {"error": "malformed_request"})
                return
            self._deliver(payload)
            return
        if path == "/scenario":
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            payload, error_status = self._read_payload()
            if error_status is not None:
                self._send_json(error_status, {"error": "malformed_request"})
                return
            self._scenario(payload)
            return
        self._send_json(404, {"error": "not_found"})

    def _deliver(self, payload: dict) -> None:
        keys = set(payload)
        if not DELIVER_BASE_KEYS <= keys <= DELIVER_KEYS:
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        presentation = keys & DELIVER_OPTIONAL_KEYS
        if presentation and presentation != DELIVER_OPTIONAL_KEYS:
            # A Web Push tag and its renotify flag are captured together or not
            # at all: no half-recorded presentation.
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return

        token = payload["token"]
        event_id = payload["event_id"]
        title = payload["title"]
        body = payload["body"]
        data = payload["data"]

        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            # A non-synthetic token is refused without being logged or recorded.
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        if not isinstance(title, str) or not 1 <= len(title) <= MAX_TITLE_LENGTH:
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        if not isinstance(body, str) or not 1 <= len(body) <= MAX_BODY_LENGTH:
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        if not isinstance(data, dict) or len(data) > MAX_DATA_ENTRIES:
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
            return
        for key, value in data.items():
            if not isinstance(key, str) or not DATA_KEY_RE.fullmatch(key):
                self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
                return
            if not isinstance(value, str) or len(value) > MAX_DATA_VALUE_LENGTH:
                self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
                return

        tag = payload.get("tag")
        renotify = payload.get("renotify")
        if presentation:
            if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
                self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
                return
            if not isinstance(renotify, bool):
                self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
                return

        entry = {
            "token": token,
            "event_id": event_id,
            "message": {"title": title, "body": body},
            "data": data,
        }
        if presentation:
            entry["tag"] = tag
            entry["renotify"] = renotify
        # Capture the attempt at reception, before any delay or response, for
        # every simulated mode. An attempt is not an acceptance.
        if not self.server.state.capture(entry):
            self._send_json(503, {"error": "capture_full"})
            return

        mode, delay_ms = self.server.state.scenario(token)

        if mode == "timeout":
            # Longer than the 5 s client timeout, still bounded. A slow client
            # would observe a transient pending outcome, never accepted.
            time.sleep(TIMEOUT_HOLD_SECONDS)
            self._send_json(200, {"status": "pending", "category": "firebase_error"})
            return
        if delay_ms:
            time.sleep(delay_ms / 1000.0)

        if mode == "http_error":
            self._send_json(503, {"error": "synthetic_transport_failure"})
        elif mode == "invalid_json":
            self._send_raw(200, b"not-json", "text/plain; charset=utf-8")
        elif mode == "unknown_status":
            self._send_json(200, {"status": "mystery"})
        elif mode == "rejected_unregistered":
            self._send_json(200, {"status": "rejected", "reason": "unregistered"})
        elif mode == "rejected_invalid_request":
            self._send_json(200, {"status": "rejected", "reason": "invalid_request"})
        elif mode == "pending_authorization":
            self._send_json(200, {"status": "pending", "category": "authorization"})
        elif mode == "pending_firebase_error":
            self._send_json(200, {"status": "pending", "category": "firebase_error"})
        else:
            self._send_json(200, {"status": "accepted"})

    def _scenario(self, payload: dict) -> None:
        if not set(payload) <= SCENARIO_KEYS or not {"token", "mode"} <= set(payload):
            self._send_json(400, {"error": "invalid_scenario"})
            return
        token = payload["token"]
        mode = payload["mode"]
        delay_ms = payload.get("delay_ms", 0)
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            self._send_json(400, {"error": "invalid_scenario"})
            return
        if not isinstance(mode, str) or mode not in MODES:
            self._send_json(400, {"error": "invalid_scenario"})
            return
        if type(delay_ms) is not int or not 0 <= delay_ms <= MAX_DELAY_MS:
            self._send_json(400, {"error": "invalid_scenario"})
            return
        if not self.server.state.set_scenario(token, mode, delay_ms):
            self._send_json(400, {"error": "scenario_capacity"})
            return
        self._send_json(200, {"ok": True, "mode": mode, "delay_ms": delay_ms})


def main() -> int:
    secret = os.environ.get(SECRET_ENV, "")
    if not secret:
        print(f"{SECRET_ENV} must be set to a disposable secret", file=sys.stderr)
        return 2
    secret_digest = hashlib.sha256(secret.encode("utf-8")).digest()
    del secret

    state = SinkState()
    server = SinkServer((HOST, PORT), SinkHandler, state, secret_digest)
    print(f"push sink listening on {HOST}:{PORT}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
