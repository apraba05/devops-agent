"""DevOps Agent CLI — production-ready entry point."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_path)
    except ImportError:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _require_configured() -> bool:
    """Ensure .env exists with XAI key before chat/start."""
    from cli.envfile import read_env

    env_path = ROOT / ".env"
    if not env_path.exists():
        print(
            "\nDevOps Agent is not configured yet.\n\n"
            "  Run:  devops-agent configure\n\n"
            "You only need an xAI API key to get started.\n"
        )
        return False

    _load_env()
    provider = os.environ.get("LLM_PROVIDER", "grok").lower()
    if provider == "mock":
        return True

    data = read_env(env_path)
    key = data.get("XAI_API_KEY") or data.get("GROK_API_KEY") or ""
    if not key or key.startswith("xai-...") or key == "xai-your-key-here":
        print(
            "\nMissing a real xAI API key in .env\n\n"
            "  Run:  devops-agent configure\n"
            "  Or:   export XAI_API_KEY=xai-... && devops-agent configure --non-interactive\n"
        )
        return False
    return True


def _print_banner() -> None:
    print(
        """
╔══════════════════════════════════════╗
║           DevOps Agent                   ║
║  Ask anything about your stack       ║
╚══════════════════════════════════════╝
"""
    )


def _print_help_hints() -> None:
    print(
        "Try asking:\n"
        "  • Show errors in api logs from the last hour\n"
        "  • What is the health of my API service?\n"
        "  • List active CloudWatch alarms\n"
        "  • What failed in the last deployment?\n"
        "\n"
        "Commands: /help  /quit  /clear\n"
    )


async def _ensure_database() -> None:
    from db.session import create_all_tables, get_engine, init_db

    if not os.environ.get("DATABASE_URL"):
        os.environ["DATABASE_URL"] = (
            "postgresql://devops_agent:devops_agent@localhost:5432/devops_agent"
        )

    init_db()
    await create_all_tables(get_engine())


async def _run_chat(session_id: str, user_id: str) -> int:
    from db.session import get_session_factory
    from orchestrator.chat import process_user_message
    from orchestrator.llm.config import validate_llm_config

    if not _require_configured():
        return 1

    validate_llm_config()
    await _ensure_database()

    _print_banner()
    provider = os.environ.get("LLM_PROVIDER", "grok")
    mock_aws = os.environ.get("MOCK_AWS", "false").lower() in ("1", "true", "yes")
    print(f"AI: {provider}  |  AWS: {'mock' if mock_aws else 'live'}\n")
    _print_help_hints()

    factory = get_session_factory()

    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            break

        if not user_input:
            continue
        if user_input.lower() in ("/quit", "/exit", "quit", "exit"):
            print("Bye.")
            break
        if user_input.lower() in ("/help", "help"):
            _print_help_hints()
            continue
        if user_input.lower() == "/clear":
            session_id = str(uuid.uuid4())
            print(f"New session: {session_id[:8]}…\n")
            continue

        print("DevOps Agent: thinking…", flush=True)
        try:
            async with factory() as session:
                result = await process_user_message(
                    message=user_input,
                    session_id=session_id,
                    user_id=user_id,
                    db_session=session,
                )
                await session.commit()
        except Exception as exc:
            print(f"DevOps Agent: ❌ {exc}\n")
            if os.environ.get("DEVOPS_AGENT_DEBUG"):
                raise
            continue

        prefix = ""
        if result.intent_type:
            prefix = f"[{result.agent} · {result.intent_type}]\n"
        print(f"DevOps Agent: {prefix}{result.response}\n")

    return 0


async def _run_ask(message: str, session_id: str, user_id: str) -> int:
    from db.session import get_session_factory
    from orchestrator.chat import process_user_message
    from orchestrator.llm.config import validate_llm_config

    if not _require_configured():
        return 1

    validate_llm_config()
    await _ensure_database()

    factory = get_session_factory()
    async with factory() as session:
        result = await process_user_message(
            message=message,
            session_id=session_id,
            user_id=user_id,
            db_session=session,
        )
        await session.commit()

    if result.intent_type:
        print(f"[{result.agent} · {result.intent_type}]")
    print(result.response)
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    if not _require_configured():
        return 1

    _load_env()
    port = args.port
    print(f"Starting DevOps Agent API on http://localhost:{port}\n")

    import uvicorn

    uvicorn.run(
        "interfaces.api.main:app",
        host="0.0.0.0",
        port=port,
        reload=False,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devops-agent",
        description="DevOps Agent — production DevOps AI (configure, up, chat)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Quick start:
  devops-agent configure     # only xAI API key required
  devops-agent up            # start Docker stack
  devops-agent chat          # talk to DevOps Agent
""",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("configure", help="Set credentials (xAI required; rest optional)")
    sub.add_parser("up", help="Start production Docker stack (API + DB + Redis)")
    sub.add_parser("doctor", help="Verify configuration and connectivity")

    chat_p = sub.add_parser("chat", help="Interactive chat")
    chat_p.add_argument("--session", default=None)

    ask_p = sub.add_parser("ask", help="Ask one question")
    ask_p.add_argument("message")
    ask_p.add_argument("--session", default="cli")

    start_p = sub.add_parser("start", help="Run API server (without Docker)")
    start_p.add_argument("--port", type=int, default=8000)

    # Legacy alias
    sub.add_parser("setup", help="Alias for configure + docker + migrate")

    args = parser.parse_args(argv)
    _load_env()

    if args.command is None:
        if not _require_configured():
            return 1
        session_id = str(uuid.uuid4())
        return asyncio.run(_run_chat(session_id, os.environ.get("USER", "cli@local")))

    if args.command == "configure":
        from cli.configure import cmd_configure

        return cmd_configure()

    if args.command == "up":
        from cli.up import cmd_up

        return cmd_up()

    if args.command == "doctor":
        from cli.doctor import cmd_doctor

        return cmd_doctor()

    if args.command == "setup":
        from cli.configure import configure_production
        from cli.up import start_stack

        code = configure_production(non_interactive=bool(os.environ.get("XAI_API_KEY")))
        if code != 0:
            return code
        return asyncio.run(start_stack())

    if args.command == "chat":
        session_id = args.session or str(uuid.uuid4())
        return asyncio.run(_run_chat(session_id, os.environ.get("USER", "cli@local")))

    if args.command == "ask":
        return asyncio.run(
            _run_ask(args.message, args.session, os.environ.get("USER", "cli@local"))
        )

    if args.command == "start":
        return _cmd_start(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
