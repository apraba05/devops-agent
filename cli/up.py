"""Start full DevOps Agent production stack."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_migrate() -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
        check=False,
    )


def _run_seed() -> None:
    seed = ROOT / "scripts" / "seed_runbooks.py"
    if seed.exists():
        subprocess.run(
            [sys.executable, str(seed)],
            cwd=ROOT,
            env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
            check=False,
        )


async def _wait_api(url: str, seconds: int = 90) -> bool:
    import urllib.error
    import urllib.request

    for _ in range(seconds):
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, TimeoutError):
            pass
        await asyncio.sleep(1)
    return False


async def start_stack(*, build: bool = True) -> int:
    from cli.main import _load_env

    if not (ROOT / ".env").exists():
        print("No .env found. Run: devops-agent configure\n")
        return 1

    _load_env()

    if not shutil.which("docker"):
        print("Docker is required for 'devops-agent up'. Install Docker Desktop.\n")
        return 1

    print("\nStarting DevOps Agent (Postgres, Redis, API)…\n")
    cmd = ["docker", "compose", "up", "-d"]
    if build:
        cmd.append("--build")
    subprocess.run(cmd, cwd=ROOT, check=False)

    print("Waiting for API health…")
    ok = await _wait_api("http://localhost:8000/health")
    if not ok:
        print("API not healthy yet. Check: docker compose logs app\n")
        return 1

    _run_migrate()
    _run_seed()

    print(
        "\n✅ DevOps Agent is running\n"
        "   Chat:    devops-agent chat\n"
        "   API:     http://localhost:8000/health\n"
        "   Metrics: http://localhost:9090/metrics (if PROMETHEUS_PORT=9090)\n"
        "   Stop:    docker compose down\n"
    )
    return 0


def cmd_up(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Start DevOps Agent Docker stack")
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args(argv)
    return asyncio.run(start_stack(build=not args.no_build))
