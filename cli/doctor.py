"""Verify DevOps Agent production configuration."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ok(msg: str) -> None:
    print(f"  ✅ {msg}")


def _warn(msg: str) -> None:
    print(f"  ⚠️  {msg}")


def _fail(msg: str) -> None:
    print(f"  ❌ {msg}")


async def _check_database() -> bool:
    try:
        from db.session import create_all_tables, get_engine, init_db

        init_db()
        await create_all_tables(get_engine())
        _ok("Database connection")
        return True
    except Exception as exc:
        _fail(f"Database: {exc}")
        return False


async def _check_redis() -> bool:
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        _warn("REDIS_URL not set")
        return False
    try:
        from redis.asyncio import Redis

        client = Redis.from_url(url, decode_responses=True)
        await client.ping()
        await client.aclose()
        _ok("Redis connection")
        return True
    except Exception as exc:
        _fail(f"Redis: {exc}")
        return False


def _check_llm() -> bool:
    provider = os.environ.get("LLM_PROVIDER", "grok").lower()
    if provider == "mock":
        _warn("LLM_PROVIDER=mock (not production AI)")
        return True
    try:
        from orchestrator.llm.config import load_llm_config, validate_llm_config

        cfg = load_llm_config()
        if not cfg.api_key:
            _fail(f"Missing API key for provider={provider}")
            return False
        validate_llm_config(cfg)
        _ok(f"LLM configured ({provider}, model={cfg.model})")
        return True
    except Exception as exc:
        _fail(f"LLM: {exc}")
        return False


async def _check_llm_live() -> bool:
    """Optional live Grok ping."""
    if os.environ.get("LLM_PROVIDER", "").lower() == "mock":
        return True
    try:
        from orchestrator.llm import get_sync_llm_client

        client = get_sync_llm_client()
        response = client.complete(
            max_tokens=16,
            system="Reply with exactly: ok",
            messages=[{"role": "user", "content": "ping"}],
            agent="doctor",
        )
        if response.text:
            _ok("Grok API reachable")
            return True
        _warn("Grok returned empty response")
        return False
    except Exception as exc:
        _fail(f"Grok API call failed: {exc}")
        return False


def _check_integrations() -> None:
    if os.environ.get("MOCK_AWS", "").lower() in ("1", "true", "yes"):
        _warn("AWS: MOCK_AWS=true (no real AWS)")
    elif os.environ.get("AWS_ACCESS_KEY_ID"):
        _ok("AWS credentials present")
    else:
        _warn("AWS: not configured (MOCK_AWS recommended until ready)")

    if os.environ.get("SLACK_BOT_TOKEN"):
        _ok("Slack bot token present")
    else:
        _warn("Slack: not configured (optional)")

    if os.environ.get("GITHUB_TOKEN"):
        _ok("GitHub token present")
    else:
        _warn("GitHub: not configured (optional)")

    if os.environ.get("API_KEY"):
        _ok("REST API_KEY set")
    else:
        _warn("API_KEY not set — /api/* routes are unauthenticated")


async def run_doctor(*, live_llm: bool = False) -> int:
    from cli.main import _load_env

    _load_env()
    print("\n═══ DevOps Agent doctor ═══\n")

    results: list[bool] = []
    results.append(_check_llm())
    results.append(await _check_database())
    results.append(await _check_redis())
    _check_integrations()

    if live_llm and os.environ.get("LLM_PROVIDER", "").lower() != "mock":
        print()
        results.append(await _check_llm_live())

    print()
    if all(results):
        print("All critical checks passed. Run: devops-agent chat\n")
        return 0
    print("Fix the issues above, then run: devops-agent doctor --live\n")
    return 1


def cmd_doctor(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Verify DevOps Agent configuration")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Call Grok API to verify the key works",
    )
    args = parser.parse_args(argv)
    return asyncio.run(run_doctor(live_llm=args.live))


if __name__ == "__main__":
    raise SystemExit(cmd_doctor())
