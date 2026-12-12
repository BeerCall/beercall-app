"""Run the current 88 browser scenarios on a disposable, instrumented release.

Never uses production credentials, bind-mounted uploads or the personal demo DB.
Coverage scopes are those of the existing frontend report scripts, unchanged.
"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

DEADLINE = None
CONSUMER_MONITOR = None
REQUIRED_CONSUMER_SERVICES = ("backend", "notification-relay-2", "notification-sink")
MONITOR_INTERVAL_SECONDS = 1.5
MONITOR_INSPECT_TIMEOUT_SECONDS = 5
MONITOR_POLL_SECONDS = 0.2
# Monitor cleanup shares one deadline and stays below the stop join (5 s).
MONITOR_STOP_JOIN_SECONDS = 5
MONITOR_INSPECTION_CLEANUP_SECONDS = 4
COMMAND_CLEANUP_TIMEOUT_SECONDS = 10
MONITOR_OUTPUT_LIMIT_BYTES = 64 * 1024
MONITOR_EVIDENCE_NAME = "consumer-monitor.json"
COMMAND_CAPTURE_LIMIT_BYTES = 4 * 1024 * 1024

def enough_host_memory():
    if os.name != "nt":
        return True
    import ctypes
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                    ("page_total", ctypes.c_ulonglong), ("page_available", ctypes.c_ulonglong),
                    ("virtual_total", ctypes.c_ulonglong), ("virtual_available", ctypes.c_ulonglong),
                    ("extended", ctypes.c_ulonglong)]
    state = MemoryStatus()
    state.length = ctypes.sizeof(state)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
        raise OSError("Cannot read available host memory")
    return state.available >= 768 * 1024 * 1024

ROOT = Path(__file__).resolve().parents[1]
# Current release recipe: the fluidite suite without the world-probe measurements.
# 51 historical scenarios + 7 isolated apéro-grouping scenarios (14c-1)
# + 3 discussion notification scenarios (C1-C3)
# + 6 apero invitation scenarios (I1-I6)
# + 7 chat message notification scenarios (D1-D7)
# + 5 Bardex scenarios (E1-E5, plan-bardex phase 7)
# + 9 Récap annuel scenarios (contrat API + parcours stories, lot E1) = 88.
RELEASE_SCENARIOS = 88
EXCLUDED_SPECS = {"world-probe.spec.ts"}


class _BoundedCapture:
    """Accumulate output under a hard cap; overflow is an explicit failure."""

    def __init__(self, limit):
        self._limit = limit
        self._chunks = []
        self._size = 0
        self._broken = False

    def feed(self, chunk):
        if self._broken:
            return
        self._size += len(chunk)
        if self._size > self._limit:
            self._broken = True
            self._chunks = []
            return
        self._chunks.append(chunk)

    def break_capture(self):
        self._broken = True
        self._chunks = []

    @property
    def broken(self):
        return self._broken

    def text(self):
        return "".join(self._chunks)


def _drain_output(stream, capture):
    """Drain a child pipe while it runs, so it can never block on a full pipe."""
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            capture.feed(chunk)
    except Exception:
        capture.break_capture()
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _kill_owned_group(process, deadline):
    """Kill the tree created by this runner within one shared deadline."""
    if deadline - time.monotonic() <= 0:
        return False
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True,
                           timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return False
    else:
        # start_new_session makes the child its own session/group leader: the
        # pid is the group id even after the leader has already exited.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except (PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass
    try:
        process.wait(timeout=max(0.1, deadline - time.monotonic()))
        return True
    except subprocess.TimeoutExpired:
        return False


def command(args, capture_output=False, **kwargs):
    print("+", " ".join(map(str, args)), flush=True)
    timeout = max(1, DEADLINE - time.monotonic()) if DEADLINE else 120
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    capture = None
    reader = None
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.STDOUT)
        kwargs.setdefault("text", True)
        capture = _BoundedCapture(COMMAND_CAPTURE_LIMIT_BYTES)
    process = subprocess.Popen(list(map(str, args)), **kwargs)
    if capture is not None:
        reader = threading.Thread(
            target=_drain_output, args=(process.stdout, capture),
            name="command-output", daemon=True,
        )
        reader.start()
    try:
        expires = time.monotonic() + timeout
        while True:
            if CONSUMER_MONITOR is not None and CONSUMER_MONITOR.is_blocking():
                raise RuntimeError("Required push consumer monitoring failed")
            if capture is not None and capture.broken:
                raise RuntimeError("command output exceeded the bounded capture limit")
            if DEADLINE and not enough_host_memory():
                raise MemoryError("Available PC memory below 768 MiB: aborting isolated E2E load")
            remaining = expires - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                code = process.wait(timeout=min(1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        deadline = time.monotonic() + COMMAND_CLEANUP_TIMEOUT_SECONDS
        cleaned = _kill_owned_group(process, deadline)
        if reader is not None:
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if not cleaned or (reader is not None and reader.is_alive()):
            raise RuntimeError("command process group cleanup did not complete")
        raise
    if reader is not None:
        deadline = time.monotonic() + COMMAND_CLEANUP_TIMEOUT_SECONDS
        reader.join(timeout=min(2, max(0.0, deadline - time.monotonic())))
        if reader.is_alive():
            cleaned = _kill_owned_group(process, deadline)
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
            if not cleaned or reader.is_alive():
                raise RuntimeError("command output drain did not stop")
    if capture is not None and capture.broken:
        raise RuntimeError("command output exceeded the bounded capture limit")
    if code:
        raise subprocess.CalledProcessError(code, args)
    return subprocess.CompletedProcess(args, code, capture.text() if capture is not None else None)


class _MonitorCancelled(Exception):
    """Intentional monitor shutdown; never recorded as a consumer failure."""


class ConsumerMonitor:
    """Bounded monitor for the three required push consumers in this project."""

    def __init__(self, compose, env, out, project):
        self._compose = list(compose)
        self._env = env
        self._out = out
        self._project = project
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._inspect_lock = threading.Lock()
        self._thread = None
        self._active = True
        self._failure = None
        self._evidence_failure = None
        self._baseline = {}
        self._final = {}
        self._samples = 0
        self._started_at = time.time()
        self._ended_at = None
        self._stop_started = False

    def _inspection_budget(self):
        budget = MONITOR_INSPECT_TIMEOUT_SECONDS
        if DEADLINE is not None:
            budget = min(budget, max(0.5, DEADLINE - time.monotonic()))
        return budget

    def _run(self, args):
        """One bounded inspection; cancellable within MONITOR_POLL_SECONDS."""
        if self._stop.is_set():
            raise _MonitorCancelled("consumer monitor cancelled")
        popen_args = {}
        if os.name != "nt":
            popen_args["start_new_session"] = True
        capture = _BoundedCapture(MONITOR_OUTPUT_LIMIT_BYTES)
        process = subprocess.Popen(
            args, env=self._env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, **popen_args,
        )
        reader = threading.Thread(
            target=_drain_output, args=(process.stdout, capture),
            name="consumer-inspect", daemon=True,
        )
        reader.start()
        try:
            expires = time.monotonic() + self._inspection_budget()
            while True:
                if self._stop.is_set():
                    raise _MonitorCancelled("consumer monitor cancelled")
                if capture.broken:
                    raise RuntimeError("consumer monitor inspection output exceeded its bound")
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("consumer monitor inspection timed out")
                try:
                    process.wait(timeout=min(MONITOR_POLL_SECONDS, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            deadline = time.monotonic() + MONITOR_INSPECTION_CLEANUP_SECONDS
            cleaned = _kill_owned_group(process, deadline)
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
            if not cleaned or reader.is_alive():
                raise RuntimeError("consumer monitor inspection cleanup did not complete")
            raise
        deadline = time.monotonic() + MONITOR_INSPECTION_CLEANUP_SECONDS
        reader.join(timeout=min(2, max(0.0, deadline - time.monotonic())))
        if reader.is_alive():
            cleaned = _kill_owned_group(process, deadline)
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
            if not cleaned or reader.is_alive():
                raise RuntimeError("consumer monitor inspection drain did not stop")
        if capture.broken:
            raise RuntimeError("consumer monitor inspection output exceeded its bound")
        if process.returncode != 0:
            raise RuntimeError("consumer monitor inspection failed")
        return capture.text()

    def _service_id(self, service):
        ids = [line.strip() for line in self._run(
            [*self._compose, "ps", "-q", service]
        ).splitlines() if line.strip()]
        if len(ids) != 1:
            raise RuntimeError(f"consumer monitor {service} is not unique")
        return ids[0]

    def _inspect_service(self, service):
        container_id = self._service_id(service)
        # Closed projection only: no .State, Health.Log or Config.Env.
        fields = (
            '{{json .Id}}|'
            '{{json (index .Config.Labels "com.docker.compose.project")}}|'
            '{{json (index .Config.Labels "com.docker.compose.service")}}|'
            '{{json .State.Running}}|'
            '{{if .State.Health}}{{json .State.Health.Status}}{{else}}"none"{{end}}|'
            '{{json .State.ExitCode}}|'
            '{{json .RestartCount}}|'
            '{{json .State.StartedAt}}'
        )
        output = self._run(["docker", "inspect", "--format", fields, container_id]).strip()
        raw = output.split("|")
        if len(raw) != 8:
            raise RuntimeError("consumer monitor inspection shape invalid")
        try:
            values = [json.loads(item) for item in raw]
        except ValueError:
            raise RuntimeError("consumer monitor inspection shape invalid")
        reported_id, project_label, service_label, running, health, exit_code, restart_count, started_at = values
        if not isinstance(reported_id, str) or reported_id != container_id:
            raise RuntimeError("consumer monitor identity invalid")
        if project_label != self._project or service_label != service:
            raise RuntimeError("consumer monitor ownership invalid")
        if running is not True or health != "healthy":
            raise RuntimeError(f"consumer monitor {service} is not running healthy")
        if exit_code != 0:
            raise RuntimeError(f"consumer monitor {service} exited")
        if isinstance(restart_count, bool) or not isinstance(restart_count, int) or restart_count < 0:
            raise RuntimeError(f"consumer monitor {service} restart counter invalid")
        if not isinstance(started_at, str) or not started_at:
            raise RuntimeError(f"consumer monitor {service} start time invalid")
        # StartedAt distinguishes a replacement even when RestartCount is unchanged.
        return {"id": reported_id, "restart": restart_count, "started": started_at}

    def _inspect_all(self):
        with self._inspect_lock:
            current = {}
            for service in REQUIRED_CONSUMER_SERVICES:
                if self._stop.is_set():
                    raise _MonitorCancelled("consumer monitor cancelled")
                current[service] = self._inspect_service(service)
            return current

    def _fail(self, error):
        with self._lock:
            if self._failure is None:
                self._failure = str(error) or "consumer monitor failure"
        self._stop.set()

    def _compare(self, current):
        for service, baseline in self._baseline.items():
            if current.get(service) != baseline:
                raise RuntimeError(f"consumer monitor {service} changed or restarted")

    def start(self):
        try:
            self._baseline = self._inspect_all()
        except _MonitorCancelled:
            raise
        except Exception as error:
            self._fail(error)
            raise
        self._thread = threading.Thread(target=self._loop, name="consumer-monitor", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.wait(MONITOR_INTERVAL_SECONDS):
            try:
                current = self._inspect_all()
                self._compare(current)
                with self._lock:
                    self._samples += 1
            except _MonitorCancelled:
                return
            except Exception as error:
                self._fail(error)
                return

    def check_final(self):
        """Synchronous last snapshot; called before any intentional stop."""
        with self._lock:
            failure = self._failure
        if failure:
            raise RuntimeError(failure)
        try:
            current = self._inspect_all()
            self._compare(current)
        except _MonitorCancelled:
            with self._lock:
                failure = self._failure
            if failure:
                raise RuntimeError(failure)
            raise RuntimeError("consumer monitor cancelled before final check")
        except Exception as error:
            self._fail(error)
            raise
        with self._lock:
            self._final = current
            self._samples += 1
            failure = self._failure
        if failure:
            raise RuntimeError(failure)
        print("CONSUMER MONITOR FINAL: three push consumers still running healthy", flush=True)

    def is_blocking(self):
        with self._lock:
            return self._active and self._failure is not None

    def stop(self):
        """Consolidate the monitor state once; later calls reuse the verdict."""
        with self._lock:
            first = not self._stop_started
            self._stop_started = True
            self._active = False
        self._stop.set()
        if first:
            if self._thread is not None:
                self._thread.join(timeout=MONITOR_STOP_JOIN_SECONDS)
            # Re-read after the bounded join: a failure found during join counts.
            with self._lock:
                if self._thread is not None and self._thread.is_alive() and self._failure is None:
                    self._failure = "consumer monitor did not stop in time"
                self._ended_at = time.time()
                failure = self._failure
            evidence = {
                "started_at": self._started_at,
                "ended_at": self._ended_at,
                "samples": self._samples,
                "baseline": self._baseline,
                "final": self._final,
                "failure": failure,
            }
            try:
                (self._out / MONITOR_EVIDENCE_NAME).write_text(
                    json.dumps(evidence, separators=(",", ":")), encoding="utf-8"
                )
                evidence_failure = None
            except Exception:
                evidence_failure = "consumer monitor evidence write failed"
            with self._lock:
                self._evidence_failure = evidence_failure
        else:
            with self._lock:
                failure = self._failure
                evidence_failure = self._evidence_failure
        if evidence_failure:
            raise RuntimeError(evidence_failure)
        if failure:
            raise RuntimeError(failure)


def playwright_cli(frontend):
    """Use the pinned local Playwright; never let npx download another version."""
    cli = frontend / "node_modules" / "@playwright" / "test" / "cli.js"
    if not cli.is_file():
        raise ValueError("Dépendances E2E absentes : exécute `npm ci` dans beercall-frontend")
    return ["node", str(cli)]


def playwright_test(frontend, *args):
    return [*playwright_cli(frontend), "test", "--config", "playwright.fluidite.config.ts", *args]


def gate(front, back):
    # Compare raw fractions, not rounded percentages. No changed exclusions.
    for name, covered, total in [("frontend", front["total"]["lines"]["covered"], front["total"]["lines"]["total"]),
                                  ("backend", back["covered"], back["total"])]:
        if total <= 0 or covered * 100 < 75 * total:
            raise ValueError(f"E2E coverage {name} below 75%: {covered}/{total}")
        print(f"E2E COVERAGE {name}: {100 * covered / total:.2f}% ({covered}/{total})", flush=True)


def remap_front(raw, frontend):
    for filename in raw.glob("*.json"):
        data = json.loads(filename.read_text(encoding="utf-8"))
        mapped = {}
        for name, entry in data.items():
            if name.startswith("/app/src/"):
                name = (frontend / "src" / name.removeprefix("/app/src/")).as_posix()
                entry["path"] = name
            mapped[name] = entry
        filename.write_text(json.dumps(mapped), encoding="utf-8")


def release_specs(frontend):
    specs = sorted((frontend / "tests" / "fluidite").glob("*.spec.ts"))
    selected = [spec for spec in specs if spec.name not in EXCLUDED_SPECS]
    if not selected:
        raise ValueError("Aucun scénario de release trouvé dans tests/fluidite")
    return selected


def lock_recipe(frontend, specs, env, shard):
    """Lock the global recipe (88) then return the actual file-grouped shard count."""
    args = [spec.relative_to(frontend).as_posix() for spec in specs]
    global_listed = command(
        playwright_test(frontend, "--list", *args),
        cwd=frontend, env=env, capture_output=True,
    ).stdout
    global_match = re.search(r"Total: (\d+) tests? in (\d+) files?", global_listed)
    if not global_match:
        raise ValueError("Playwright --list n'a pas produit de total exploitable")
    if int(global_match.group(1)) != RELEASE_SCENARIOS:
        raise ValueError(f"Recette de release modifiée : {global_match.group(1)} scénarios, attendu {RELEASE_SCENARIOS}")
    listed = command(
        playwright_test(frontend, "--list", f"--shard={shard}", *args),
        cwd=frontend, env=env, capture_output=True,
    ).stdout
    match = re.search(r"Total: (\d+) tests? in (\d+) files?", listed)
    if not match:
        raise ValueError("Playwright --list shard n'a pas produit de total exploitable")
    tests, files = int(match.group(1)), int(match.group(2))
    if tests <= 0:
        raise ValueError(f"Shard {shard} vide")
    print(f"RELEASE RECIPE LOCKED shard={shard}: {tests} scénarios dans {files} fichiers", flush=True)
    return tests


def verify_results(report, expected):
    """A listed test is not necessarily executed: skips/expected failures are red."""
    data = json.loads(report.read_text(encoding="utf-8"))
    tests = []

    def visit(suite):
        for spec in suite.get("specs", []):
            tests.extend(spec.get("tests", []))
        for child in suite.get("suites", []):
            visit(child)

    visit(data)
    if data.get("errors") or len(tests) != expected:
        raise ValueError(f"Rapport E2E incomplet ou erreurs globales Playwright ({len(tests)}/{expected})")
    for test in tests:
        results = test.get("results", [])
        if (test.get("expectedStatus") != "passed" or test.get("status") != "expected"
                or len(results) != 1 or results[0].get("status") != "passed"):
            raise ValueError(f"Les {expected} scénarios du shard doivent réussir sans skip, échec attendu ni retry")
    print(f"RELEASE RESULTS VERIFIED: {len(tests)} scénarios réussis", flush=True)


def run_recipe_and_reports(frontend, specs, env, compose, out, monitor, expected, shard, coverage_gate):
    """Collect partial coverage even on a red recipe, without masking its error."""
    recipe_error = None
    try:
        command(playwright_test(frontend, f"--shard={shard}", *[spec.relative_to(frontend).as_posix() for spec in specs]),
                cwd=frontend, env=env)
        verify_results(out / "playwright/report.json", expected)
    except Exception as error:
        recipe_error = error
    try:
        try:
            monitor.check_final()
        except Exception as error:
            if recipe_error is None:
                recipe_error = error
        try:
            monitor.stop()
        except Exception as error:
            if recipe_error is None:
                recipe_error = error
        try:
            dispatch_log = out / "dispatch.log"
            with dispatch_log.open("w", encoding="utf-8") as handle:
                command([*compose, "logs", "--no-color", "--tail", "400", "backend",
                         "notification-sink", "notification-relay-2"],
                        env=env, stdout=handle, stderr=subprocess.STDOUT)
        except Exception as dump_error:
            print(f"Dump dispatcher indisponible : {dump_error}", file=sys.stderr)
        command([*compose, "stop", "backend", "beer_worker", "daily_worker", "avatar-sprite-worker",
                 "notification-relay-2"], env=env)
        # A fresh one-shot container combines only the API/worker data files.
        command([*compose, "run", "--rm", "--no-deps", "backend", "python", "-m", "coverage", "combine"], env=env)
        command([*compose, "run", "--rm", "--no-deps", "backend", "python", "-m", "coverage", "json", "-o", "/coverage/coverage.json"], env=env)
        remap_front(out / "front-raw", frontend)
        command(["node", frontend / "scripts/fluidite/coverage-report.mjs", out / "front-raw", frontend / "src", out / "front-report"], env=env)
        command(["node", frontend / "scripts/fluidite/backend-coverage-report.mjs", out / "backend-raw/coverage.json", out / "backend-report.json"], env=env)
        if coverage_gate:
            gate(json.loads((out / "front-report/coverage-summary.json").read_text()), json.loads((out / "backend-report.json").read_text()))
        else:
            print("E2E COVERAGE shard: gate deferre au job de fusion", flush=True)
    except Exception as error:
        if recipe_error is None:
            raise
        print(f"Rapports partiels indisponibles : {error}", file=sys.stderr)
    if recipe_error is not None:
        raise recipe_error


def cleanup(compose, env, out, config, failed):
    """Try every cleanup step; retain the original failure and always remove keys."""
    global DEADLINE
    DEADLINE = None  # Cleanup gets its own bounded commands even after deadline.
    errors = []
    try:
        try:
            with (out / "compose.log").open("w", encoding="utf-8") as log:
                command([*compose, "logs", "--no-color", "--tail", "150"], env=env, stdout=log, stderr=subprocess.STDOUT)
        except Exception as error:
            errors.append(error)
        try:
            command([*compose, "down", "-v", "--remove-orphans"], env=env)
        except Exception as error:
            errors.append(error)
    finally:
        config.unlink(missing_ok=True)
    for error in errors:
        print(f"Nettoyage E2E incomplet : {error}", file=sys.stderr)
    if errors and not failed:
        raise errors[0]


def main():
    global DEADLINE, CONSUMER_MONITOR
    if os.name == "nt":
        # Children (Playwright/Chromium) inherit two logical CPUs and low priority.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel.GetCurrentProcess()
        mask = (1 << min(2, os.cpu_count() or 1)) - 1
        if not kernel.SetProcessAffinityMask(handle, mask) or not kernel.SetPriorityClass(handle, 0x4000):
            raise OSError("Cannot bound E2E host CPU affinity/priority")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--port", type=int, default=5181)
    parser.add_argument("--backend-image", help="Already-qualified local image; caller must prove source identity")
    parser.add_argument("--frontend-image", help="Instrumented local image; caller must prove source identity")
    parser.add_argument("--renderer-image", help="Pinned local renderer image, no rebuild")
    parser.add_argument("--frontend-build", type=Path, help="Fresh instrumented build to serve read-only on the isolated frontend")
    parser.add_argument("--preparation-seconds", type=int, default=300)
    parser.add_argument("--shard-index", type=int, default=1)
    parser.add_argument("--shard-total", type=int, default=1)
    parser.add_argument("--no-gate", action="store_true", help="Coverage gate deferred to the merge job")
    args = parser.parse_args()
    if not 1 <= args.preparation_seconds <= 300:
        raise ValueError("Preparation budget must be between 1 and 300 seconds")
    if args.shard_total < 1 or not 1 <= args.shard_index <= args.shard_total:
        raise ValueError("Invalid shard index/total")
    shard = f"{args.shard_index}/{args.shard_total}"
    expected = None
    if args.frontend_build and not (args.frontend_build / "index.html").is_file():
        raise ValueError("Fresh frontend build missing index.html")
    if not 1024 <= args.port <= 65535:
        raise ValueError("An unprivileged loopback port is required")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", args.port))
    out = args.output.resolve()
    if out.exists():
        raise ValueError("Output must be new: stale coverage must never be reused")
    out.mkdir(parents=True)
    DEADLINE = time.monotonic() + args.preparation_seconds + 900
    for name in ["backend-raw", "front-raw", "sw-build", "playwright"]:
        (out / name).mkdir(mode=0o777)
        (out / name).chmod(0o777)
    frontend = ROOT / "beercall-frontend"
    backend = ROOT / "beercall-backend"
    project = "beercall-release-e2e-" + secrets.token_hex(5)
    config = out / "compose.json"
    env = dict(os.environ)
    env["FLUIDITE_TEST_SECRET"] = secrets.token_hex(32)
    tls_dir = out / "tls"
    tls_dir.mkdir()
    command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(tls_dir / "server.key"), "-out", str(tls_dir / "server.crt"),
             "-days", "1", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"])
    env["BEERCALL_E2E_TLS_DIR"] = str(tls_dir)
    # Resolve the already versioned local-test topology, then confine every
    # source, image, volume and port to this new release-test project.
    base = json.loads(subprocess.check_output(["docker", "compose", "-f", str(ROOT / "docker-compose.fluidite-test.yml"),
                                               "config", "--format", "json"], env=env, text=True))
    base["name"] = project
    for volume in base.get("volumes", {}).values():
        volume.pop("name", None)
    for network in base.get("networks", {}).values():
        network.pop("name", None)
    services = base["services"]
    backend_environment = services["backend"].get("environment") or {}
    database_url = backend_environment.get("DATABASE_URL")
    if not isinstance(database_url, str):
        raise ValueError("Test backend DATABASE_URL missing from resolved topology")
    parsed_db = urlsplit(database_url)
    if (parsed_db.scheme != "postgresql+psycopg"
            or parsed_db.hostname != "db_beercall"
            or parsed_db.port != 5432
            or parsed_db.path != "/beercall_fluidite_demo"):
        raise ValueError("Test backend DATABASE_URL is not the isolated PostgreSQL target")
    sink_script = ROOT / "scripts/ci/push_sink.py"
    second_relay_script = ROOT / "scripts/ci/second_relay.py"
    sink_env_file = out / "push-sink.env"
    sink_url = "http://notification-sink:8766/deliver"
    push_sink_secret = secrets.token_hex(32)
    services["notification-sink"] = {
        "image": project + "-backend",
        "restart": "no",
        "expose": ["8766"],
        "env_file": [str(sink_env_file)],
        "command": ["python", "-u", "/sink/push_sink.py"],
        "volumes": [{"type": "bind", "source": str(sink_script),
                     "target": "/sink/push_sink.py", "read_only": True}],
        "healthcheck": {
            "test": ["CMD", "python", "-c",
                     "import urllib.request; urllib.request.urlopen("
                     "'http://127.0.0.1:8766/health', timeout=3)"],
            "interval": "3s", "timeout": "3s", "retries": 10, "start_period": "5s",
        },
    }
    services["notification-relay-2"] = {
        "image": project + "-backend",
        "restart": "no",
        "env_file": [str(sink_env_file)],
        "environment": {
            "APP_ENV": "test",
            "FIREBASE_CREDENTIALS_PATH": "",
            "E2E_PUSH_SINK_URL": sink_url,
            "DATABASE_URL": database_url,
            "PYTHONUNBUFFERED": "1",
        },
        "volumes": [{"type": "bind", "source": str(second_relay_script),
                     "target": "/app/scripts/ci/second_relay.py", "read_only": True}],
        "depends_on": {
            "db_beercall": {"condition": "service_healthy"},
            "migrate": {"condition": "service_completed_successfully"},
            "notification-sink": {"condition": "service_healthy"},
        },
        "healthcheck": {
            "test": ["CMD", "python", "-c",
                     "import os, sys, time; from sqlalchemy import inspect; "
                     "from db.database import engine; "
                     "h = '/tmp/beercall-second-relay-heartbeat'; "
                     "ok = (engine.url.get_backend_name() == 'postgresql' "
                     "and engine.url.host == 'db_beercall' "
                     "and engine.url.database == 'beercall_fluidite_demo' "
                     "and inspect(engine).has_table('realtime_events') "
                     "and os.path.exists(h) "
                     "and time.time() - os.path.getmtime(h) <= 120); "
                     "sys.exit(0 if ok else 1)"],
            "interval": "5s", "timeout": "5s", "retries": 6, "start_period": "15s",
        },
    }
    services["backend"].setdefault("depends_on", {})["notification-sink"] = {
        "condition": "service_healthy"
    }
    # `dockerfile_inline` is passed through Compose interpolation again: escape
    # every dollar so `${PYTHON_IMAGE}`/`${NODE_IMAGE}` stay Dockerfile ARGs.
    backend_dockerfile = ((backend / "Dockerfile").read_text() + "\nRUN pip install --no-cache-dir coverage==7.17.2\n").replace("$", "$$")
    frontend_dockerfile = (frontend / "Dockerfile").read_text().replace("WORKDIR /app", "WORKDIR /app\nENV VITE_E2E_COVERAGE=1", 1).replace("$", "$$")
    coverage_mount = {"type": "bind", "source": str(out / "backend-raw"), "target": "/coverage"}
    rc_mount = {"type": "bind", "source": str(ROOT / "scripts/ci/e2e.coveragerc"), "target": "/e2e.coveragerc", "read_only": True}
    for name, service in services.items():
        service.pop("container_name", None)
        service["restart"] = "no"
        # Bound all services, not only the GPU renderer.
        service["cpus"] = 0.25
        service["mem_limit"] = "192m"
        if name == "db_beercall":
            service["mem_limit"] = "384m"
        elif name == "backend":
            service["cpus"] = 0.75
            service["mem_limit"] = "512m"
        elif name == "avatar-renderer":
            service["cpus"] = 1
            service["mem_limit"] = "768m"
            service["shm_size"] = "256m"
        elif name in {"frontend", "nginx_beercall"}:
            service["mem_limit"] = "64m"
        elif name == "notification-sink":
            service["cpus"] = 0.10
            service["mem_limit"] = "64m"
        elif name == "notification-relay-2":
            service["cpus"] = 0.25
            service["mem_limit"] = "256m"
        if name == "firebase":
            service["cpus"] = 1.0
            service["mem_limit"] = "768m"
        service["labels"] = {"beercall.test": "release-e2e"}
        if name in {"migrate", "backend", "beer_worker", "daily_worker", "avatar-sprite-worker",
                    "notification-sink", "notification-relay-2"}:
            service["image"] = project + "-backend"
        if "build" in service:
            build = service["build"]
            build.pop("dockerfile", None)
            if name == "migrate":
                build.update(context=str(backend), dockerfile_inline=backend_dockerfile)
            elif name == "frontend":
                build.update(context=str(frontend), dockerfile_inline=frontend_dockerfile)
                # The Dockerfile re-exports these ARGs through ENV: an injected
                # ENV would be overwritten by the empty build ARG defaults.
                build.setdefault("args", {}).update({"VITE_WORLD_PROBE": "1"})
                service["image"] = project + "-frontend"
            elif name == "avatar-renderer":
                build.update(context=str(frontend), dockerfile="tools/avatar-renderer/Dockerfile")
                service["image"] = project + "-renderer"
        if name == "avatar-renderer":
            service["volumes"] = [
                {"type": "bind", "source": str(backend / "static/models"), "target": "/models", "read_only": True},
                {"type": "bind", "source": str(frontend / "public/animations"), "target": "/animations", "read_only": True}]
        if name == "nginx_beercall":
            service["ports"] = [{"target": 80, "published": str(args.port), "host_ip": "127.0.0.1", "protocol": "tcp"}]
        if name in {"backend", "beer_worker", "daily_worker", "avatar-sprite-worker",
                    "notification-relay-2"}:
            service.setdefault("volumes", []).extend([coverage_mount, rc_mount])
            service.setdefault("environment", {})["COVERAGE_RCFILE"] = "/e2e.coveragerc"
            module = {"backend": "uvicorn", "beer_worker": "workers.beer_call_worker",
                      "daily_worker": "workers.daily_checks",
                      "avatar-sprite-worker": "workers.avatar_sprite_worker",
                      "notification-relay-2": "scripts.ci.second_relay"}[name]
            service["command"] = ["python", "-m", "coverage", "run", "-m", module] + (["main:app", "--host", "0.0.0.0", "--port", "8000"] if name == "backend" else [])
            service["stop_grace_period"] = "30s"
        if name == "backend":
            service.setdefault("environment", {})["E2E_PUSH_SINK_URL"] = sink_url
            service.setdefault("env_file", []).append(str(sink_env_file))
    for name, service in services.items():
        image = (args.backend_image if name in {"migrate", "backend", "beer_worker", "daily_worker",
                                                "avatar-sprite-worker", "notification-sink",
                                                "notification-relay-2"}
                 else args.frontend_image if name == "frontend"
                 else args.renderer_image if name == "avatar-renderer" else None)
        if image:
            service["image"] = image
            service.pop("build", None)
    if args.frontend_build:
        services["frontend"].setdefault("volumes", []).append(
            {"type":"bind", "source":str(args.frontend_build.resolve()),
             "target":"/usr/share/nginx/html", "read_only":True})
    config.write_text(json.dumps(base), encoding="utf-8")
    config.chmod(0o600)
    compose = ["docker", "compose", "-p", project, "-f", str(config)]
    started = False
    monitor = None
    guard = project + "-watchdog"
    lease = out / "lease"
    lease.mkdir()
    heartbeat = lease / "heartbeat"
    heartbeat.touch()
    done = threading.Event()
    def renew():
        while not done.wait(3):
            heartbeat.touch()
    threading.Thread(target=renew, daemon=True).start()
    try:
        # The disposable sink secret only reaches the services that use it,
        # through a 0600 env file: never the host env, CLI, logs or Playwright.
        sink_env_file.write_text(
            f"PUSH_SINK_SECRET={push_sink_secret}\n", encoding="utf-8"
        )
        sink_env_file.chmod(0o600)
        del push_sink_secret
        # Independent from the host command tree: cancellation cannot leave
        # CPU/GPU containers running indefinitely. Socket use is confined to
        # the validated random project label by the mounted guard program.
        command(["docker", "run", "-d", "--rm", "--name", guard,
                 "--network", "none", "--cpus", "0.05", "--memory", "64m",
                 "-v", "/var/run/docker.sock:/var/run/docker.sock",
                 "-v", str(lease) + ":/lease:ro",
                 "-v", str(ROOT / "scripts/e2e_watchdog.py") + ":/guard.py:ro",
                 "python:3.13-slim", "python", "-u", "/guard.py", project], env=env)
        started = True
        builds = [name for name in ["migrate", "frontend", "avatar-renderer"] if "build" in services[name]]
        if builds:
            command([*compose, "build", *builds], env=env)
        # Initialise le volume uploads depuis l'image avant le demarrage
        # concurrent des services qui le montent (course Docker mkdir/aperos).
        command([*compose, "run", "--rm", "--no-deps", "-T", "backend",
                 "python", "-c", "print('uploads volume ready')"], env=env)
        command([*compose, "up", "-d", "--wait", "--wait-timeout", "240"], env=env)
        # The three required push consumers must remain the same healthy containers
        # from before seeding through the last check before intentional stop.
        monitor = ConsumerMonitor(compose, env, out, project)
        monitor.start()
        CONSUMER_MONITOR = monitor
        cid = command([*compose, "ps", "-q", "backend"], env=env, capture_output=True).stdout.strip()
        # Also updates a reused image's fixture, never its application modules.
        command(["docker", "cp", backend / "scripts/seed_fluidite_demo.py", cid + ":/app/scripts/seed_fluidite_demo.py"], env=env)
        command([*compose, "exec", "-T", "backend", "python", "scripts/seed_fluidite_demo.py", "--compact"], env=env)
        command([*compose, "exec", "-T", "backend", "python", "-c",
                 "from db.database import SessionLocal; from models.user import User; d=SessionLocal(); d.query(User).filter(User.id==1).update({'capsules':3750}); d.commit(); d.close()"], env=env)
        front_cid = command([*compose, "ps", "-q", "frontend"], env=env, capture_output=True).stdout.strip()
        command(["docker", "cp", front_cid + ":/usr/share/nginx/html/.", out / "sw-build"])
        env.update(FLUIDITE_BASE_URL=f"http://127.0.0.1:{args.port}", FLUIDITE_BACKEND_CONTAINER=cid,
                   FLUIDITE_RUN_DIR=str(out / "playwright"), FLUIDITE_COVERAGE_DIR=str(out / "front-raw"),
                   FLUIDITE_SW_BUILD_DIR=str(out / "sw-build"),
                   FLUIDITE_RTDB_URL="http://127.0.0.1:9100",
                   FLUIDITE_FIREBASE_CONTAINER=f"{project}-firebase-1")
        # Tests write their existing screenshots here; never the shared checkout.
        (frontend.parent / ".openchamber/screenshots").mkdir(parents=True, exist_ok=True)
        specs = release_specs(frontend)
        expected = lock_recipe(frontend, specs, env, shard)
        if DEADLINE - time.monotonic() < 900:
            raise TimeoutError("Preparation exceeded five minutes; no browser campaign started")
        run_recipe_and_reports(frontend, specs, env, compose, out, monitor, expected, shard, not args.no_gate)
    finally:
        done.set()
        heartbeat.unlink(missing_ok=True)
        monitor_failure = None
        if monitor is not None:
            try:
                monitor.stop()
            except Exception as error:
                monitor_failure = error
                print(f"Surveillance des consommateurs incomplète : {error}", file=sys.stderr)
        try:
            if started:
                cleanup(compose, env, out, config, failed=sys.exc_info()[0] is not None)
            else:
                config.unlink(missing_ok=True)
        finally:
            # Keep the env file until compose has logged/stopped the project.
            sink_env_file.unlink(missing_ok=True)
            subprocess.run(["docker", "rm", "-f", guard], capture_output=True, timeout=15)
        # A late monitor or evidence failure must never end as exit 0, even here.
        if monitor_failure is not None:
            raise monitor_failure


if __name__ == "__main__":
    main()
