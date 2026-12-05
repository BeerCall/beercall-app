"""Validate real additive migrations from E8 and E144 to head on disposable PostgreSQL.

Not a unit test: starts a real PostgreSQL container, builds the backend image once,
runs `alembic upgrade` + `alembic check` on two fresh databases, then tears down.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "beercall-backend"
POSTGRES_IMAGE = os.environ.get("BEERCALL_E2E_POSTGRES_IMAGE", "postgres:15-alpine")
BACKEND_IMAGE = "beercall-migration-check-backend:local"
HEAD = "1d5a71383a2a"
PATHS = (
    ("e8b1f2a3c4d5", "beercall_mig_e8"),
    ("e14476b3707e", "beercall_mig_e144"),
)


def run(args: list[str], timeout: int = 600) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run(args, check=True, timeout=timeout)


def docker_psql(container: str, database: str, sql: str) -> str:
    print("+", f"psql {database}: {sql}", flush=True)
    return subprocess.run(
        ["docker", "exec", container, "psql", "-U", "beercall", "-d", database, "-tAc", sql],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.strip()


def main() -> int:
    suffix = secrets.token_hex(4)
    network = f"beercall-mig-{suffix}"
    pg = f"beercall-mig-pg-{suffix}"
    try:
        run(["docker", "build", "-q", "-t", BACKEND_IMAGE, str(BACKEND)], timeout=600)
        run(["docker", "network", "create", network])
        run([
            "docker", "run", "-d", "--rm", "--name", pg, "--network", network,
            "-e", "POSTGRES_USER=beercall", "-e", "POSTGRES_PASSWORD=beercall",
            "-e", "POSTGRES_DB=postgres", POSTGRES_IMAGE,
        ])
        deadline = time.monotonic() + 120
        while True:
            probe = subprocess.run(
                ["docker", "exec", pg, "pg_isready", "-U", "beercall", "-d", "postgres"],
                capture_output=True, text=True, timeout=15,
            )
            if probe.returncode == 0:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("PostgreSQL disposable non pret")
            time.sleep(1)

        for base, database in PATHS:
            docker_psql(pg, "postgres", f"CREATE DATABASE {database}")
            url = f"postgresql+psycopg://beercall:beercall@{pg}:5432/{database}"
            common = ["docker", "run", "--rm", "--network", network, "-e", f"DATABASE_URL={url}", BACKEND_IMAGE]
            run([*common, "python", "-m", "alembic", "upgrade", base])
            run([*common, "python", "-m", "alembic", "upgrade", "head"])
            run([*common, "python", "-m", "alembic", "check"])
            version = docker_psql(pg, database, "select version_num from alembic_version")
            if version != HEAD:
                raise RuntimeError(f"{base}->head: tete inattendue {version!r}")
            rows = docker_psql(pg, database, "select count(*) from alembic_version")
            if rows != "1":
                raise RuntimeError(f"{base}->head: {rows} lignes alembic_version")
            tables = docker_psql(
                pg, database,
                "select count(*) from information_schema.tables where table_schema='public' "
                "and table_name in ('reaction_notification_ledger','reaction_operations')",
            )
            if tables != "2":
                raise RuntimeError(f"{base}->head: tables ledger absentes ({tables})")
            print(f"MIGRATION PATH OK {base} -> {HEAD} ({database})", flush=True)
        return 0
    finally:
        subprocess.run(["docker", "rm", "-f", pg], capture_output=True, timeout=30)
        subprocess.run(["docker", "network", "rm", network], capture_output=True, timeout=30)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        print(f"MIGRATION PATH FAILED exit={exc.returncode}", file=sys.stderr)
        sys.exit(1)
