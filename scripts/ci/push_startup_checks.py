"""Closed startup negatives for the discussion push sink configuration.

Runs four disposable containers, sequentially, from the candidate backend image
that the release runner has just built or selected. Each container starts the
real Uvicorn application entrypoint (``uvicorn main:app``) under the campaign
coverage wrapper, with ``--network none`` and a synthetic env file.

A closed baseline provides only what the real import chain needs before the push
guard (disposable JWT key, empty credentials, valid app options); each case then
overlays exactly one invalid push setting. Every case must exit non-zero with
the expected ``SinkConfigurationError`` category before a successful startup. A
timeout, an OOM kill, another import error or an exit code of zero fails the
preflight. Only closed receipts are written: no raw logs, no environment dump
and no secret value is stored or printed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

PROJECT_RE = re.compile(r"beercall-release-e2e-[0-9a-f]{10}")
LABEL_TEST = "beercall.test"
LABEL_VALUE = "release-e2e"
POLL_SECONDS = 0.2
TOTAL_BUDGET_SECONDS = 60
CASE_TIMEOUT_SECONDS = 11
CLEANUP_RESERVE_SECONDS = 2.0
IMAGE_INSPECT_TIMEOUT_SECONDS = 5.0
MAX_LOG_LINES = 200
SECRET_PLACEHOLDER = "__synthetic_sink_secret__"
JWT_PLACEHOLDER = "__synthetic_jwt_key__"
SINK_URL = "http://notification-sink:8766/deliver"

# Minimal synthetic baseline: enough to pass the real import chain up to the
# push guard (core.config requires BEERCALL_SECRET_KEY, APP_ENV and a compatible
# PHOTO_DETECTOR_MODE). Credentials stay empty; no host or production env is
# inherited and the env file is the only source.
BASELINE_ENV = {
    "BEERCALL_SECRET_KEY": JWT_PLACEHOLDER,
    "APP_ENV": "test",
    "PHOTO_DETECTOR_MODE": "yolo",
    "E2E_PUSH_SINK_URL": "",
    "PUSH_SINK_SECRET": "",
    "FIREBASE_CREDENTIALS_PATH": "",
}

STATE_FORMAT = "{{.State.Status}}|{{.State.ExitCode}}|{{.State.OOMKilled}}"
LABEL_FORMAT = (
    '{{index .Config.Labels "beercall.test"}}|'
    '{{index .Config.Labels "com.docker.compose.project"}}'
)
TRACE_RE = re.compile(
    r"services\.e2e_push_transport\.SinkConfigurationError: (E2E push capture [^\r\n]{1,200})"
)
STARTUP_MARKERS = ("Application startup complete", "Uvicorn running on")
COVERAGE_MISSING = "No module named 'coverage'"

CASES = (
    {
        "name": "app_env_not_test",
        "expected": "E2E push capture requires APP_ENV=test",
        "env": {
            "APP_ENV": "production",
            "E2E_PUSH_SINK_URL": SINK_URL,
            "PUSH_SINK_SECRET": SECRET_PLACEHOLDER,
        },
    },
    {
        "name": "sink_url_not_literal",
        "expected": "E2E push capture URL must be the literal sink URL",
        "env": {
            "APP_ENV": "test",
            "E2E_PUSH_SINK_URL": "http://127.0.0.1:9/deliver",
            "PUSH_SINK_SECRET": SECRET_PLACEHOLDER,
        },
    },
    {
        "name": "secret_empty",
        "expected": "E2E push capture URL requires a sink secret",
        "env": {
            "APP_ENV": "test",
            "E2E_PUSH_SINK_URL": SINK_URL,
            "PUSH_SINK_SECRET": "",
        },
    },
    {
        "name": "firebase_credentials_path_set",
        "expected": "E2E push capture requires an absent or empty FIREBASE_CREDENTIALS_PATH",
        "env": {
            "APP_ENV": "test",
            "E2E_PUSH_SINK_URL": SINK_URL,
            "PUSH_SINK_SECRET": SECRET_PLACEHOLDER,
            "FIREBASE_CREDENTIALS_PATH": "/tmp/beercall-e2e-synthetic-missing.json",
        },
    },
)


class _ContainerMissing(Exception):
    """The inspected container no longer exists."""


def _run_docker(args, deadline):
    """Run one Docker command with the remaining deadline, never re-armed."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(args, 0)
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=remaining,
    )


def _inspect(name, fmt, deadline):
    result = _run_docker(["inspect", "--format", fmt, name], deadline)
    if result.returncode != 0:
        text = (result.stderr or "") + (result.stdout or "")
        if "No such" in text:
            raise _ContainerMissing(name)
        raise RuntimeError("container inspection failed")
    return result.stdout.strip()


def _state(name, deadline):
    parts = _inspect(name, STATE_FORMAT, deadline).split("|")
    if len(parts) != 3:
        raise RuntimeError("container state shape invalid")
    status = parts[0].strip()
    if status not in {"created", "running", "exited", "dead"}:
        raise RuntimeError("container state value invalid")
    try:
        exit_code = int(parts[1].strip())
    except ValueError:
        raise RuntimeError("container exit code invalid") from None
    oom = parts[2].strip().lower()
    if oom not in {"true", "false"}:
        raise RuntimeError("container oom flag invalid")
    return status, exit_code, oom == "true"


def _wait_exited(name, deadline):
    while time.monotonic() < deadline:
        status, exit_code, oom = _state(name, deadline)
        if status in {"exited", "dead"}:
            return exit_code, oom
        time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    raise subprocess.TimeoutExpired("docker", 0)


def _kill(name, deadline):
    try:
        _run_docker(["kill", name], deadline)
    except Exception:
        pass


def _logs(name, deadline):
    try:
        result = _run_docker(["logs", "--tail", str(MAX_LOG_LINES), name], deadline)
    except Exception:
        return ""
    return (result.stdout or "") + (result.stderr or "")


def _write_env_file(path, case, sink_secret, jwt_key):
    values = dict(BASELINE_ENV)
    values.update(case["env"])
    lines = []
    for key, value in values.items():
        if value == SECRET_PLACEHOLDER:
            value = sink_secret
        elif value == JWT_PLACEHOLDER:
            value = jwt_key
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _image_id(image, deadline):
    result = _run_docker(["image", "inspect", "--format", "{{.Id}}", image], deadline)
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("candidate backend image is unavailable")
    return result.stdout.strip()


def _classify(case, logs, startup_seen, oom, exit_code, match):
    if startup_seen:
        return "startup_completed"
    if oom:
        return "oom"
    if exit_code is None:
        return "exit_code_unavailable"
    if exit_code == 0:
        return "exit_zero"
    if match is None:
        if COVERAGE_MISSING in logs:
            return "coverage_unavailable"
        if "ModuleNotFoundError" in logs or "ImportError" in logs:
            return "unexpected_import_error"
        return "unexpected_error"
    if match.group(1).strip() != case["expected"]:
        return "wrong_category"
    return None


def _remove_owned(name, project, deadline):
    try:
        labels = _inspect(name, LABEL_FORMAT, deadline)
    except _ContainerMissing:
        return True, None
    except Exception:
        return False, "ownership_unverified"
    if labels != f"{LABEL_VALUE}|{project}":
        return False, "ownership_mismatch"
    try:
        result = _run_docker(["rm", "-f", name], deadline)
    except Exception:
        return False, "remove_failed"
    if result.returncode != 0:
        return False, "remove_failed"
    return True, None


def _receipt(out, case, record):
    path = out / f"{case['name']}.json"
    path.write_text(
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def _record(case, image_ref, image_id):
    return {
        "case": case["name"],
        "image": image_ref,
        "image_id": image_id,
        "outcome": "fail",
        "reason": None,
        "exit_code": None,
        "duration_ms": None,
        "oom_killed": None,
        "startup_complete_seen": None,
        "category_match": False,
        "cleanup_ok": False,
    }


def run_case(case, image_ref, image_id, project, out, coverage_dir, coveragerc,
             case_timeout, global_deadline):
    name = f"{project}-push-startup-{case['name']}-{secrets.token_hex(3)}"
    env_file = out / f".env-{case['name']}"
    record = _record(case, image_ref, image_id)
    started = time.monotonic()
    # One work envelope per case, fixed now: launch, wait, inspect and logs.
    # The cleanup reserve stays inside the global budget and is never re-armed.
    work_deadline = min(started + case_timeout, global_deadline - CLEANUP_RESERVE_SECONDS)
    try:
        if work_deadline - started < 1.0:
            record["reason"] = "budget_exhausted"
            return record
        _write_env_file(env_file, case, secrets.token_hex(32), secrets.token_hex(32))
        created = _run_docker(
            [
                "run", "-d", "--name", name, "--pull", "never",
                "--network", "none", "--cpus", "0.25",
                "--memory", "512m", "--memory-swap", "512m",
                "--restart", "no",
                "--label", f"com.docker.compose.project={project}",
                "--label", f"com.docker.compose.service=push-startup-{case['name']}",
                "--label", f"{LABEL_TEST}={LABEL_VALUE}",
                "--label", f"beercall.push-startup={case['name']}",
                "--env-file", str(env_file),
                "-e", "COVERAGE_RCFILE=/e2e.coveragerc",
                "-v", f"{coverage_dir}:/coverage",
                "-v", f"{coveragerc}:/e2e.coveragerc:ro",
                image_id,
                "python", "-m", "coverage", "run", "-m", "uvicorn", "main:app",
                "--host", "0.0.0.0", "--port", "8000",
            ],
            work_deadline,
        )
        if created.returncode != 0:
            raise RuntimeError("container start failed")
        try:
            exit_code, oom = _wait_exited(name, work_deadline)
        except subprocess.TimeoutExpired:
            _kill(name, work_deadline)
            exit_code, oom = None, None
            logs = ""
            if work_deadline - time.monotonic() > 0:
                try:
                    _, exit_code, oom = _state(name, work_deadline)
                except Exception:
                    exit_code, oom = None, None
                logs = _logs(name, work_deadline)
            record["exit_code"] = exit_code
            record["oom_killed"] = oom
            startup_seen = any(marker.lower() in logs.lower() for marker in STARTUP_MARKERS) if logs else False
            record["startup_complete_seen"] = startup_seen
            match = TRACE_RE.search(logs) if logs else None
            record["category_match"] = bool(match and match.group(1).strip() == case["expected"])
            if oom:
                record["reason"] = "oom"
            elif startup_seen:
                record["reason"] = "startup_completed"
            else:
                record["reason"] = "timeout"
            return record
        record["exit_code"] = exit_code
        record["oom_killed"] = oom
        logs = _logs(name, work_deadline) if work_deadline - time.monotonic() > 0 else ""
        if not logs:
            record["reason"] = "logs_unavailable"
            return record
        match = TRACE_RE.search(logs)
        startup_seen = any(marker.lower() in logs.lower() for marker in STARTUP_MARKERS)
        record["startup_complete_seen"] = startup_seen
        record["category_match"] = bool(match and match.group(1).strip() == case["expected"])
        record["reason"] = _classify(case, logs, startup_seen, oom, exit_code, match)
        if record["reason"] is None:
            record["outcome"] = "pass"
    except subprocess.TimeoutExpired:
        record["reason"] = "docker_timeout"
    except Exception:
        record["reason"] = "inspection_failure"
    finally:
        cleanup_deadline = min(
            global_deadline, time.monotonic() + CLEANUP_RESERVE_SECONDS
        )
        cleanup_ok, cleanup_reason = _remove_owned(name, project, cleanup_deadline)
        record["cleanup_ok"] = cleanup_ok
        if not cleanup_ok and record["reason"] is None:
            record["reason"] = cleanup_reason
            record["outcome"] = "fail"
        try:
            env_file.unlink(missing_ok=True)
        except OSError:
            record["cleanup_ok"] = False
            if record["reason"] is None:
                record["reason"] = "env_cleanup_failed"
                record["outcome"] = "fail"
        record["duration_ms"] = int((time.monotonic() - started) * 1000)
        _receipt(out, case, record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--coverage-dir", required=True, type=Path)
    parser.add_argument("--coveragerc", required=True, type=Path)
    parser.add_argument("--budget-seconds", type=int, default=TOTAL_BUDGET_SECONDS)
    parser.add_argument("--timeout-seconds", type=int, default=CASE_TIMEOUT_SECONDS)
    args = parser.parse_args(argv)

    if not PROJECT_RE.fullmatch(args.project):
        raise SystemExit("Not an owned release-test project")
    if not 10 <= args.budget_seconds <= TOTAL_BUDGET_SECONDS:
        raise SystemExit("Push startup budget must be between 10 and 60 seconds")
    if not 3 <= args.timeout_seconds <= CASE_TIMEOUT_SECONDS:
        raise SystemExit("Push startup case timeout is out of bounds")
    if not args.coverage_dir.is_dir():
        raise SystemExit("Campaign coverage directory is missing")
    if not args.coveragerc.is_file():
        raise SystemExit("Coverage configuration is missing")

    deadline = time.monotonic() + args.budget_seconds
    args.out.mkdir(parents=True, exist_ok=True)
    image_deadline = min(
        deadline, time.monotonic() + IMAGE_INSPECT_TIMEOUT_SECONDS
    )
    try:
        image_id = _image_id(args.image, image_deadline)
    except Exception:
        print("push-startup: candidate image unavailable", file=sys.stderr)
        return 2

    results = []
    for case in CASES:
        if deadline - time.monotonic() < 4.0:
            record = _record(case, args.image, image_id)
            record["reason"] = "budget_exhausted"
            record["duration_ms"] = 0
            _receipt(args.out, case, record)
            results.append(record)
            continue
        results.append(run_case(
            case, args.image, image_id, args.project, args.out,
            args.coverage_dir, args.coveragerc, args.timeout_seconds, deadline,
        ))

    for result in results:
        print(f"push-startup {result['case']}: {result['outcome']} ({result.get('reason') or 'ok'})")
    return 0 if all(result["outcome"] == "pass" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
