"""Production credential wizard — only required keys, optional integrations."""

from __future__ import annotations

import getpass
import os
import secrets
import sys
from pathlib import Path

from cli.envfile import merge_env, read_env

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
EXAMPLE_PATH = ROOT / ".env.example"


def _prompt(
    label: str,
    *,
    default: str = "",
    secret: bool = False,
    required: bool = False,
) -> str:
    hint = f" [{default}]" if default else ""
    while True:
        if secret:
            value = getpass.getpass(f"{label}{hint}: ")
        else:
            value = input(f"{label}{hint}: ").strip()
        if not value and default:
            value = default
        if value or not required:
            return value
        print("  This field is required.")


def _prompt_yes_no(label: str, *, default: bool = False) -> bool:
    default_s = "Y/n" if default else "y/N"
    answer = input(f"{label} ({default_s}): ").strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes", "1", "true")


def configure_production(
    *,
    non_interactive: bool = False,
    xai_api_key: str | None = None,
    skip_docker: bool = False,
) -> int:
    """
    Create or update .env for production use.

    Required: XAI_API_KEY (Grok)
    Optional: AWS, Slack, GitHub, PagerDuty
    Auto: DATABASE_URL, REDIS_URL, API_KEY, generated secrets
    """
    print("\n═══ DevOps Agent production setup ═══\n")
    print("Only one credential is required to start: your xAI (Grok) API key.")
    print("Everything else is optional and can be added later.\n")

    if not ENV_PATH.exists() and EXAMPLE_PATH.exists():
        ENV_PATH.write_text(EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Created {ENV_PATH.name} from template.\n")

    existing = read_env(ENV_PATH)

    # --- Required: Grok ---
    key = xai_api_key or os.environ.get("XAI_API_KEY") or os.environ.get("GROK_API_KEY") or ""
    if not key and not non_interactive:
        key = _prompt("xAI API key (from console.x.ai)", secret=True, required=True)
    elif not key and non_interactive:
        print("Error: set XAI_API_KEY in the environment or pass --xai-api-key")
        return 1

    if not key:
        print("Error: XAI_API_KEY is required for production.")
        return 1

    updates: dict[str, str] = {
        "LLM_PROVIDER": "grok",
        "XAI_API_KEY": key,
        "GROK_MODEL": existing.get("GROK_MODEL", "grok-4.20-0309-non-reasoning"),
        "ENVIRONMENT": "production",
        "DATABASE_URL": existing.get(
            "DATABASE_URL", "postgresql://devops_agent:devops_agent@localhost:5432/devops_agent"
        ),
        "REDIS_URL": existing.get("REDIS_URL", "redis://localhost:6379/0"),
        "API_KEY": existing.get("API_KEY") or secrets.token_urlsafe(32),
        "PROMETHEUS_PORT": existing.get("PROMETHEUS_PORT", "9090"),
    }

    if non_interactive:
        use_aws = bool(
            os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY")
        )
        updates["MOCK_AWS"] = "false" if use_aws else existing.get("MOCK_AWS", "true")
        if use_aws:
            updates["AWS_ACCESS_KEY_ID"] = os.environ["AWS_ACCESS_KEY_ID"]
            updates["AWS_SECRET_ACCESS_KEY"] = os.environ["AWS_SECRET_ACCESS_KEY"]
            updates["AWS_DEFAULT_REGION"] = os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    else:
        print("\n--- AWS (optional) ---")
        print("Skip if you only want chat + planning without live AWS changes.\n")
        configure_aws = _prompt_yes_no("Connect real AWS credentials now?", default=False)
        if configure_aws:
            updates["MOCK_AWS"] = "false"
            updates["AWS_ACCESS_KEY_ID"] = _prompt("AWS_ACCESS_KEY_ID", required=True)
            updates["AWS_SECRET_ACCESS_KEY"] = _prompt(
                "AWS_SECRET_ACCESS_KEY", secret=True, required=True
            )
            updates["AWS_DEFAULT_REGION"] = _prompt(
                "AWS_DEFAULT_REGION", default=existing.get("AWS_DEFAULT_REGION", "us-east-1")
            )
        else:
            updates["MOCK_AWS"] = "true"
            print("  → Using MOCK_AWS=true (safe demo mode for AWS tools)\n")

        print("--- Slack (optional) ---")
        if _prompt_yes_no("Configure Slack bot?", default=False):
            updates["SLACK_BOT_TOKEN"] = _prompt("SLACK_BOT_TOKEN", secret=True, required=True)
            updates["SLACK_APP_TOKEN"] = _prompt("SLACK_APP_TOKEN", secret=True, required=True)
            updates["SLACK_SIGNING_SECRET"] = _prompt(
                "SLACK_SIGNING_SECRET", secret=True, required=True
            )

        print("\n--- GitHub (optional) ---")
        if _prompt_yes_no("Configure GitHub token for CI/CD?", default=False):
            updates["GITHUB_TOKEN"] = _prompt("GITHUB_TOKEN", secret=True, required=True)

        print("\n--- PagerDuty (optional) ---")
        if _prompt_yes_no("Configure PagerDuty?", default=False):
            updates["PAGERDUTY_API_KEY"] = _prompt("PAGERDUTY_API_KEY", secret=True, required=True)
            routing = _prompt("PAGERDUTY_ROUTING_KEY (for Events API)", default="")
            if routing:
                updates["PAGERDUTY_ROUTING_KEY"] = routing

    merge_env(ENV_PATH, updates)

    print(f"\n✅ Saved configuration to {ENV_PATH}")
    print("   Required: XAI_API_KEY ✓")
    print(f"   REST API key (X-Api-Key): {updates['API_KEY'][:8]}… (full value in .env)")
    print(f"   AWS mode: {'live' if updates.get('MOCK_AWS') == 'false' else 'mock (MOCK_AWS=true)'}")

    if not skip_docker:
        print("\nNext: run  devops-agent up   to start all services, then  devops-agent chat\n")
    return 0


def cmd_configure(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Configure DevOps Agent credentials")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Use XAI_API_KEY from environment only",
    )
    parser.add_argument("--xai-api-key", dest="xai_api_key", default=None)
    parser.add_argument("--skip-docker-hint", action="store_true")
    args = parser.parse_args(argv)
    return configure_production(
        non_interactive=args.non_interactive,
        xai_api_key=args.xai_api_key,
        skip_docker=args.skip_docker_hint,
    )


if __name__ == "__main__":
    raise SystemExit(cmd_configure())
