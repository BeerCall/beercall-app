"""Merge E2E coverage from parallel shards of the SAME workflow run, then gate 75/75.

Frontend raw Istanbul maps are remapped to this checkout, merged by the existing
report script. Backend coverage.py data files are combined for real.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "beercall-frontend"
EXPECTED_SCENARIOS = 67
THRESHOLD = 75.0


def run(args: list[str], env: dict | None = None) -> None:
    print("+", " ".join(str(a) for a in args), flush=True)
    subprocess.run([str(a) for a in args], check=True, env=env, timeout=600)


def remap_frontend_keys(data: dict, raw_key_prefix: str) -> dict:
    out = {}
    for key, value in data.items():
        match = re.match(r"^(.*?/beercall-frontend/)(.*)$", key)
        if not match:
            out[key] = value
            continue
        out[f"{raw_key_prefix}/{match.group(2)}"] = value
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--shards", required=True, type=Path, help="directory containing shard 1 and 2 artifacts")
    args = parser.parse_args()

    reports = []
    merged_front = args.shards / "merged" / "front-raw"
    merged_backend = args.shards / "merged" / "backend-raw"
    out_report = args.shards / "merged" / "front-report"
    merged = args.shards / "merged"
    merged_front.mkdir(parents=True, exist_ok=True)
    merged_backend.mkdir(parents=True, exist_ok=True)

    total_tests = unexpected = skipped = 0
    shard_dirs = sorted(p.name for p in args.shards.iterdir() if p.is_dir() and p.name.isdigit())
    if not shard_dirs:
        raise SystemExit("NO_SHARDS")
    for shard in shard_dirs:
        shard_dir = args.shards / shard
        report = shard_dir / "playwright/report.json"
        front = shard_dir / "front-raw"
        backend = shard_dir / "backend-raw"
        if not report.is_file() or not front.is_dir() or not backend.is_dir():
            raise SystemExit(f"SHARD_INCOMPLETE {shard}")
        data = json.loads(report.read_text(encoding="utf-8"))
        stats = data["stats"]
        total_tests += stats["expected"] + stats["unexpected"] + stats["skipped"]
        unexpected += stats["unexpected"]
        skipped += stats["skipped"]
        reports.append((shard, stats))

        for src in front.glob("*.json"):
            payload = json.loads(src.read_text(encoding="utf-8"))
            payload = remap_frontend_keys(payload, str(FRONTEND))
            (merged_front / f"shard{shard}-{src.name}").write_text(
                json.dumps(payload), encoding="utf-8")
        shard_backend = merged_backend / f"shard{shard}"
        shard_backend.mkdir(parents=True, exist_ok=True)
        for src in backend.iterdir():
            if src.is_file():
                shutil.copy2(src, shard_backend / src.name)

    for shard, stats in reports:
        print(f"SHARD {shard}: expected={stats['expected']} unexpected={stats['unexpected']} skipped={stats['skipped']}", flush=True)
    if total_tests != EXPECTED_SCENARIOS:
        raise SystemExit(f"SCENARIO_TOTAL {total_tests} != {EXPECTED_SCENARIOS}")
    if unexpected or skipped:
        raise SystemExit(f"SHARD_RESULTS unexpected={unexpected} skipped={skipped}")

    run(["node", FRONTEND / "scripts/fluidite/coverage-report.mjs",
         merged_front, FRONTEND / "src", out_report])
    summary = json.loads((out_report / "coverage-summary.json").read_text(encoding="utf-8"))
    front_pct = float(summary["total"]["lines"]["pct"])

    env = dict(os.environ)
    env["COVERAGE_FILE"] = str(merged / ".coverage")
    run([sys.executable, "-m", "coverage", "combine", *[str(merged_backend / f"shard{s}") for s in shard_dirs]], env=env)
    run([sys.executable, "-m", "coverage", "json", "-o", str(merged / "coverage.json")], env=env)
    run(["node", FRONTEND / "scripts/fluidite/backend-coverage-report.mjs",
         merged / "coverage.json", merged / "backend-report.json"])
    backend = json.loads((merged / "backend-report.json").read_text(encoding="utf-8"))
    backend_pct = float(backend["percent"])

    print(f"E2E COVERAGE MERGED frontend={front_pct:.2f}% backend={backend_pct:.2f}%", flush=True)
    failures = []
    if front_pct < THRESHOLD:
        failures.append(f"frontend {front_pct:.2f}% < {THRESHOLD}%")
    if backend_pct < THRESHOLD:
        failures.append(f"backend {backend_pct:.2f}% < {THRESHOLD}%")
    if failures:
        raise SystemExit("COVERAGE GATE FAILED: " + "; ".join(failures))
    print("E2E COVERAGE GATE OK", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        print(f"MERGE FAILED exit={exc.returncode}", file=sys.stderr)
        sys.exit(1)
