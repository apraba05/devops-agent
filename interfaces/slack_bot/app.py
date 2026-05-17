"""Primary Slack Bolt application for DevOps Agent (Socket Mode)."""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import structlog
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agents.iac.drift import CostAnalyzer, CostReport, DriftDetector, DriftReport
from db.models import AgentType, TaskStatus
from db.repository import TaskRepository
from db.session import get_session_factory
from interfaces.slack_bot.formatters import (
    code_block,
    format_agent_response,
    format_error,
    status_emoji,
)
from orchestrator.approval import ApprovalGate
from orchestrator.memory import Message, SessionMemory
from orchestrator.router import IntentRouter

logger = structlog.get_logger(__name__)

THINKING_REACTION = "hourglass_flowing_sand"


def build_session_id(channel_id: str, thread_ts: str | None) -> str:
    """Stable session key for Redis-backed conversation memory."""
    return f"{channel_id}:{thread_ts or 'main'}"


def _messages_to_context(messages: list[Message]) -> dict[str, Any]:
    return {
        "history": [{"role": m.role, "content": m.content} for m in messages],
        "message_count": len(messages),
    }


def _strip_bot_mention(text: str, bot_user_id: str | None = None) -> str:
    cleaned = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()
    if bot_user_id:
        cleaned = cleaned.replace(f"<@{bot_user_id}>", "").strip()
    return cleaned


def parse_ops_command(text: str) -> tuple[str, list[str]]:
    """Parse `/ops <subcommand> [args...]`."""
    parts = (text or "").strip().split()
    if not parts:
        return "help", []
    return parts[0].lower(), parts[1:]


def create_slack_app() -> AsyncApp:
    """Create and wire the Slack Bolt async application."""
    app = AsyncApp(
        token=os.environ.get("SLACK_BOT_TOKEN", ""),
        signing_secret=os.environ.get("SLACK_SIGNING_SECRET", ""),
    )
    _register_handlers(app)
    return app


def _register_handlers(app: AsyncApp) -> None:
    @app.event("app_mention")
    async def handle_app_mention(event: dict, client, context) -> None:  # type: ignore[no-untyped-def]
        await _handle_conversation(
            event=event,
            client=client,
            bot_user_id=context.get("bot_user_id"),
        )

    @app.message("")
    async def handle_message(message: dict, client, context) -> None:  # type: ignore[no-untyped-def]
        if message.get("subtype") or message.get("bot_id"):
            return
        channel_type = (message.get("channel_type") or "").lower()
        if channel_type not in {"im", "mpim"}:
            return
        await _handle_conversation(
            event=message,
            client=client,
            bot_user_id=context.get("bot_user_id"),
        )

    @app.action("approve_task")
    @app.action("reject_task")
    async def handle_approval_action(ack, body: dict) -> None:  # type: ignore[no-untyped-def]
        await ack()
        gate = ApprovalGate()
        try:
            await gate.handle_slack_action(body)
        except Exception as exc:
            logger.exception("approval_action_failed")
            channel = (body.get("channel") or {}).get("id", "")
            if channel:
                await client_safe_post(
                    body,
                    channel,
                    format_error(exc),
                    thread_ts=(body.get("message") or {}).get("ts"),
                )
        finally:
            await gate.close()

    @app.command("/ops")
    async def handle_ops_command(ack, command: dict, client, respond) -> None:  # type: ignore[no-untyped-def]
        await ack()
        sub, args = parse_ops_command(command.get("text", ""))
        user_id = command.get("user_id", "unknown")
        channel_id = command.get("channel_id", "")
        try:
            text = await _run_ops_subcommand(sub, args, user_id=user_id, channel_id=channel_id)
            await respond(text=text, response_type="in_channel")
        except Exception as exc:
            logger.exception("ops_command_failed", subcommand=sub)
            await respond(text=format_error(exc), response_type="ephemeral")

    @app.action("home_quick_status")
    @app.action("home_quick_drift")
    @app.action("home_quick_cost")
    async def handle_home_quick_action(ack, body: dict, client) -> None:  # type: ignore[no-untyped-def]
        await ack()
        action = (body.get("actions") or [{}])[0]
        sub = action.get("value", "help")
        user_id = (body.get("user") or {}).get("id", "unknown")
        channel_id = (body.get("channel") or {}).get("id") or user_id
        try:
            text = await _run_ops_subcommand(sub, [], user_id=user_id, channel_id=channel_id)
            await client.chat_postMessage(channel=channel_id, text=text)
        except Exception as exc:
            logger.exception("home_quick_action_failed", action=sub)
            await client.chat_postMessage(channel=channel_id, text=format_error(exc))

    @app.event("app_home_opened")
    async def handle_app_home_opened(event: dict, client) -> None:  # type: ignore[no-untyped-def]
        user_id = event.get("user", "")
        try:
            view = await _build_home_view()
            await client.views_publish(user_id=user_id, view=view)
        except Exception as exc:
            logger.exception("app_home_publish_failed", user_id=user_id)
            await client.views_publish(
                user_id=user_id,
                view={
                    "type": "home",
                    "blocks": [
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": format_error(exc),
                            },
                        }
                    ],
                },
            )


async def _handle_conversation(
    *,
    event: dict,
    client,
    bot_user_id: str | None,
) -> None:
    channel_id = event.get("channel", "")
    user_id = event.get("user", "unknown")
    message_ts = event.get("ts", "")
    thread_ts = event.get("thread_ts") or message_ts
    text = _strip_bot_mention(event.get("text", ""), bot_user_id)

    if not text:
        await client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text="Hi — ask me about deploys, logs, incidents, drift, or cost. Try `/ops help`.",
        )
        return

    session_id = build_session_id(channel_id, thread_ts)
    memory = SessionMemory()

    try:
        await _add_reaction(client, channel_id, message_ts, THINKING_REACTION)

        placeholder = await client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text="_Thinking…_",
        )
        reply_ts = placeholder["ts"]

        context_messages = await memory.get_context(session_id)
        router_context = _messages_to_context(context_messages)

        response_text = await _run_intent_pipeline(
            user_message=text,
            user_id=user_id,
            channel_id=channel_id,
            context=router_context,
        )

        await client.chat_update(
            channel=channel_id,
            ts=reply_ts,
            text=response_text,
        )

        await memory.add_message(session_id, "user", text)
        await memory.add_message(session_id, "assistant", response_text)
    except Exception as exc:
        logger.exception("conversation_failed", channel=channel_id, user=user_id)
        await client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text=format_error(exc),
        )
    finally:
        await _remove_reaction(client, channel_id, message_ts, THINKING_REACTION)
        await memory.close()


async def _run_intent_pipeline(
    *,
    user_message: str,
    user_id: str,
    channel_id: str,
    context: dict[str, Any],
) -> str:
    factory = get_session_factory()
    async with factory() as session:
        router = IntentRouter(session)
        intent = await asyncio.to_thread(router.parse_intent, user_message, context)

        task_repo = TaskRepository(session)
        task = await task_repo.create(
            agent_type=intent.agent,
            intent=intent.type,
            payload={
                "extracted_params": intent.extracted_params,
                "user_message": user_message,
            },
            user_id=user_id,
            channel_id=channel_id,
        )

        if intent.requires_approval:
            gate = ApprovalGate(session)
            try:
                summary = f"{intent.type} — approval required"
                details = {
                    "environment": intent.extracted_params.get("environment", "unknown"),
                    "requester": user_id,
                    "action_summary": user_message[:500],
                    "extracted_params": intent.extracted_params,
                }
                await gate.request_approval(task, summary, details, channel_id)
                await task_repo.update_status(task, TaskStatus.AWAITING_APPROVAL)
                await session.commit()
                return (
                    f"{status_emoji('awaiting_approval')} "
                    f"*Approval required* for `{intent.type}`.\n"
                    "Use the buttons in the approval message to proceed."
                )
            finally:
                await gate.close()

        await task_repo.update_status(task, TaskStatus.RUNNING)
        result = await router.route(intent, task)
        await task_repo.update_result(
            task,
            result=result.output,
            status=TaskStatus.COMPLETED,
        )
        await session.commit()
        return format_agent_response(result.output)


async def _run_ops_subcommand(
    sub: str,
    args: list[str],
    *,
    user_id: str,
    channel_id: str,
) -> str:
    if sub in {"help", ""}:
        return (
            "*DevOps Agent commands*\n"
            "• `/ops status [service]` — metrics health summary\n"
            "• `/ops deploy [repo] [env]` — trigger deployment (with approval)\n"
            "• `/ops logs [service] [time]` — log analysis\n"
            "• `/ops incident [description]` — open incident war room\n"
            "• `/ops drift` — run drift detection across Terraform dirs\n"
            "• `/ops cost` — 30-day account cost summary"
        )

    if sub == "status":
        service = args[0] if args else "all"
        return await _slash_status(service, user_id=user_id, channel_id=channel_id)

    if sub == "deploy":
        repo = args[0] if len(args) > 0 else "default"
        env = args[1] if len(args) > 1 else "staging"
        return await _slash_deploy(repo, env, user_id=user_id, channel_id=channel_id)

    if sub == "logs":
        service = args[0] if len(args) > 0 else "app"
        time_range = " ".join(args[1:]) if len(args) > 1 else "1h"
        return await _slash_logs(service, time_range, user_id=user_id, channel_id=channel_id)

    if sub == "incident":
        description = " ".join(args) if args else "Incident reported via Slack"
        return await _slash_incident(description, user_id=user_id, channel_id=channel_id)

    if sub == "drift":
        return await _slash_drift(channel_id=channel_id)

    if sub == "cost":
        return await _slash_cost()

    raise ValueError(f"Unknown subcommand `{sub}`. Try `/ops help`.")


async def _slash_via_router(
    *,
    user_message: str,
    user_id: str,
    channel_id: str,
) -> str:
    return await _run_intent_pipeline(
        user_message=user_message,
        user_id=user_id,
        channel_id=channel_id,
        context={},
    )


async def _slash_status(service: str, *, user_id: str, channel_id: str) -> str:
    msg = f"Show health and metrics summary for service {service}"
    return await _slash_via_router(user_message=msg, user_id=user_id, channel_id=channel_id)


async def _slash_deploy(repo: str, env: str, *, user_id: str, channel_id: str) -> str:
    msg = f"Deploy repository {repo} to {env} environment"
    return await _slash_via_router(user_message=msg, user_id=user_id, channel_id=channel_id)


async def _slash_logs(service: str, time_range: str, *, user_id: str, channel_id: str) -> str:
    msg = f"Analyze logs for {service} over the last {time_range}"
    return await _slash_via_router(user_message=msg, user_id=user_id, channel_id=channel_id)


async def _slash_incident(description: str, *, user_id: str, channel_id: str) -> str:
    msg = f"Open incident war room: {description}"
    return await _slash_via_router(user_message=msg, user_id=user_id, channel_id=channel_id)


async def _slash_drift(*, channel_id: str) -> str:
    detector = DriftDetector()
    reports = await detector.run_scheduled_checks()
    if not reports:
        return (
            f"{status_emoji('ok')} No Terraform working directories configured, "
            "or all stacks are in sync."
        )
    lines = [f"*Drift scan* — {len(reports)} stack(s) checked"]
    for report in reports:
        lines.append(_format_drift_line(report))
    return "\n".join(lines)


async def _slash_cost() -> str:
    analyzer = CostAnalyzer()
    report = await analyzer.analyze_account_cost(30)
    return _format_cost_report(report)


def _format_drift_line(report: DriftReport) -> str:
    status = "critical" if report.severity_counts.get("critical", 0) else (
        "warning" if report.has_drift else "ok"
    )
    return (
        f"{status_emoji(status)} `{report.working_dir}` — "
        f"drift={'yes' if report.has_drift else 'no'}, "
        f"resources={len(report.drifted_resources)}"
    )


def _format_cost_report(report: CostReport) -> str:
    lines = [
        f"{status_emoji('ok')} *Account cost* ({report.period_days} days)",
        f"*Total:* {report.currency} {report.total:,.2f}",
    ]
    if report.week_over_week_increase_pct is not None:
        wow = report.week_over_week_increase_pct
        alert = status_emoji("warning" if report.week_over_week_alert else "ok")
        lines.append(f"{alert} *Week over week:* {wow:+.1f}%")
    if report.top_cost_drivers:
        lines.append("*Top drivers:*")
        for driver in report.top_cost_drivers[:5]:
            lines.append(f"• {driver.name}: {driver.unit} {driver.amount:,.2f}")
    return "\n".join(lines)


async def _build_home_view() -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as session:
        task_repo = TaskRepository(session)
        running = await task_repo.list_by_status(TaskStatus.RUNNING, limit=5)
        awaiting = await task_repo.list_by_status(TaskStatus.AWAITING_APPROVAL, limit=5)
        completed = await task_repo.list_by_status(TaskStatus.COMPLETED, limit=5)

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "DevOps Agent", "emoji": True},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "Multi-agent DevOps assistant — deploy, observe, respond, and govern.",
            },
        },
        {"type": "divider"},
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Active work", "emoji": True},
        },
    ]

    if running or awaiting:
        for task in running + awaiting:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"{status_emoji(task.status.value)} `{task.intent}` "
                            f"({task.agent_type.value}) — `{task.status.value}`"
                        ),
                    },
                }
            )
    else:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "_No active tasks._"},
            }
        )

    blocks.extend(
        [
            {"type": "divider"},
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Recent deployments", "emoji": True},
            },
        ]
    )

    deploy_tasks = [t for t in completed if t.agent_type == AgentType.CICD][:5]
    if deploy_tasks:
        for task in deploy_tasks:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"{status_emoji('completed')} `{task.intent}`",
                    },
                }
            )
    else:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "_No recent CI/CD tasks._"},
            }
        )

    blocks.extend(
        [
            {"type": "divider"},
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Alarms", "emoji": True},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"{status_emoji('ok')} Observability integrations pending — "
                        "use `/ops status` for metrics."
                    ),
                },
            },
            {"type": "divider"},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Status", "emoji": True},
                        "action_id": "home_quick_status",
                        "value": "status",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Drift", "emoji": True},
                        "action_id": "home_quick_drift",
                        "value": "drift",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Cost", "emoji": True},
                        "action_id": "home_quick_cost",
                        "value": "cost",
                    },
                ],
            },
        ]
    )

    return {"type": "home", "blocks": blocks}


async def _add_reaction(client, channel: str, ts: str, name: str) -> None:
    try:
        await client.reactions_add(channel=channel, timestamp=ts, name=name)
    except Exception:
        logger.debug("reaction_add_skipped", channel=channel, reaction=name)


async def _remove_reaction(client, channel: str, ts: str, name: str) -> None:
    try:
        await client.reactions_remove(channel=channel, timestamp=ts, name=name)
    except Exception:
        logger.debug("reaction_remove_skipped", channel=channel, reaction=name)


async def client_safe_post(
    body: dict,
    channel: str,
    text: str,
    *,
    thread_ts: str | None = None,
) -> None:
    """Post a message when only the action payload is available (no Bolt client)."""
    import tools.slack as slack_tools

    payload: dict[str, Any] = {"channel": channel, "text": text}
    if thread_ts:
        await slack_tools._api_post(  # noqa: SLF001
            "chat.postMessage",
            {**payload, "thread_ts": thread_ts},
        )
    else:
        await slack_tools.send_message(channel, text)


async def start_socket_mode() -> None:
    """Start DevOps Agent Slack bot in Socket Mode."""
    from observability.otel import init_observability

    init_observability()
    app_token = os.environ.get("SLACK_APP_TOKEN", "").strip()
    if not app_token:
        raise RuntimeError("SLACK_APP_TOKEN environment variable is required")

    app = create_slack_app()
    handler = AsyncSocketModeHandler(app, app_token)
    logger.info("slack_socket_mode_starting")
    await handler.start_async()


def main() -> None:
    """CLI entry point for the Slack bot."""
    asyncio.run(start_socket_mode())


__all__ = [
    "build_session_id",
    "create_slack_app",
    "format_agent_response",
    "main",
    "parse_ops_command",
    "start_socket_mode",
]
