"""Google ADK (Agent Development Kit) tool governance wrappers.

Wraps Google ADK tool execution with SidClaw policy evaluation, approval
handling, and audit trail recording.

Usage (sync):
    from sidclaw import SidClaw
    from sidclaw.middleware.google_adk import govern_google_adk_tool

    client = SidClaw(api_key="...", agent_id="my-agent")
    governed = govern_google_adk_tool(client, tool)
    result = governed(query="hello")

Usage (async):
    from sidclaw import AsyncSidClaw
    from sidclaw.middleware.google_adk import govern_google_adk_tool_async

    client = AsyncSidClaw(api_key="...", agent_id="my-agent")
    governed = govern_google_adk_tool_async(client, tool)
    result = await governed(query="hello")
"""
from __future__ import annotations

import copy
import functools
import inspect
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from .._client import AsyncSidClaw, SidClaw
from .._errors import ActionDeniedError
from .._types import DataClassification, EvaluateParams, EvaluateResponse
from ._base import govern_async, json_safe, off_loop, record_outcome_off_loop, record_outcome_sync

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class GoogleADKGovernanceConfig:
    """Configuration for Google ADK governance middleware."""

    data_classification: dict[str, str] = field(default_factory=dict)
    """Override data classification per tool name (e.g. {"send_email": "confidential"})."""

    default_classification: DataClassification = "internal"
    """Default data classification when no per-tool override is set."""

    resource_scope: str = "google_adk"
    """Resource scope sent to the policy engine."""

    wait_for_approval: bool = True
    """Whether to wait for human approval when decision is ``approval_required``."""

    approval_timeout_seconds: float = 300.0
    """Timeout in seconds when waiting for approval."""

    approval_poll_interval_seconds: float = 2.0
    """Polling interval in seconds when waiting for approval."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _policy_params(params: dict[str, Any]) -> Any:
    """The arguments the model chose, without the ToolContext and streams ADK adds."""
    return json_safe({k: v for k, v in params.items() if not type(v).__module__.startswith("google.adk")})


def _resolve_classification(
    tool_name: str,
    config: GoogleADKGovernanceConfig | None,
) -> DataClassification:
    if config and tool_name in config.data_classification:
        return config.data_classification[tool_name]  # type: ignore[return-value]
    if config:
        return config.default_classification
    return "internal"


def _evaluate_sync(
    client: SidClaw,
    tool_name: str,
    params: Any,
    config: GoogleADKGovernanceConfig | None,
) -> EvaluateResponse:
    """Evaluate governance synchronously. Handles allow/deny/approval_required."""
    classification = _resolve_classification(tool_name, config)

    decision = client.evaluate(
        EvaluateParams(
            operation=tool_name,
            target_integration="google_adk",
            resource_scope=(config.resource_scope if config else "google_adk"),
            data_classification=classification,
            context={
                "google_adk_tool": tool_name,
                "params": _policy_params(params) if isinstance(params, dict) else {"raw": str(params)},
            },
        )
    )

    if decision.decision == "allow":
        return decision

    if decision.decision == "deny":
        raise ActionDeniedError(
            decision.reason,
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    # approval_required
    should_wait = config.wait_for_approval if config else True
    if not should_wait or not decision.approval_request_id:
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    timeout = config.approval_timeout_seconds if config else 300.0
    poll_interval = config.approval_poll_interval_seconds if config else 2.0

    status = client.wait_for_approval(
        decision.approval_request_id,
        {
            "trace_id": decision.trace_id,
            "timeout": timeout,
            "poll_interval": poll_interval,
        },
    )

    if status.status == "approved":
        return decision

    note_suffix = f": {status.decision_note}" if status.decision_note else ""
    raise ActionDeniedError(
        f"Approval denied{note_suffix}",
        trace_id=decision.trace_id,
        policy_rule_id=decision.policy_rule_id,
    )


async def _evaluate_async(
    client: AsyncSidClaw,
    tool_name: str,
    params: Any,
    config: GoogleADKGovernanceConfig | None,
) -> EvaluateResponse:
    """Evaluate governance asynchronously. Handles allow/deny/approval_required."""
    classification = _resolve_classification(tool_name, config)

    decision = await client.evaluate(
        EvaluateParams(
            operation=tool_name,
            target_integration="google_adk",
            resource_scope=(config.resource_scope if config else "google_adk"),
            data_classification=classification,
            context={
                "google_adk_tool": tool_name,
                "params": _policy_params(params) if isinstance(params, dict) else {"raw": str(params)},
            },
        )
    )

    if decision.decision == "allow":
        return decision

    if decision.decision == "deny":
        raise ActionDeniedError(
            decision.reason,
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    # approval_required
    should_wait = config.wait_for_approval if config else True
    if not should_wait or not decision.approval_request_id:
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    timeout = config.approval_timeout_seconds if config else 300.0
    poll_interval = config.approval_poll_interval_seconds if config else 2.0

    status = await client.wait_for_approval(
        decision.approval_request_id,
        {
            "trace_id": decision.trace_id,
            "timeout": timeout,
            "poll_interval": poll_interval,
        },
    )

    if status.status == "approved":
        return decision

    note_suffix = f": {status.decision_note}" if status.decision_note else ""
    raise ActionDeniedError(
        f"Approval denied{note_suffix}",
        trace_id=decision.trace_id,
        policy_rule_id=decision.policy_rule_id,
    )


# ---------------------------------------------------------------------------
# Wrapping
# ---------------------------------------------------------------------------


def _govern_fn(
    client: SidClaw | AsyncSidClaw,
    name: str,
    fn: Callable[..., Any],
    config: GoogleADKGovernanceConfig | None,
) -> Callable[..., Any]:
    """Govern a function, keeping its kind: ADK treats sync, async and streaming functions differently."""

    def evaluate(*args: Any, **kwargs: Any) -> Any:
        params = kwargs if kwargs else (args[0] if args else {})
        if isinstance(client, AsyncSidClaw):
            return _evaluate_async(client, name, params, config)
        return _evaluate_sync(client, name, params, config)

    if inspect.isasyncgenfunction(fn):

        @functools.wraps(fn)
        async def governed_stream(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            decision = await off_loop(client, evaluate, *args, **kwargs)
            try:
                async for item in fn(*args, **kwargs):
                    yield item
            except Exception as e:
                await record_outcome_off_loop(client, decision.trace_id, e)
                raise
            await record_outcome_off_loop(client, decision.trace_id)

        return governed_stream

    if inspect.iscoroutinefunction(fn):
        return govern_async(fn, client, evaluate)

    if isinstance(client, AsyncSidClaw):

        @functools.wraps(fn)
        async def call(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result

        return govern_async(call, client, evaluate)

    sync_client = client

    @functools.wraps(fn)
    def governed_fn(*args: Any, **kwargs: Any) -> Any:
        decision = evaluate(*args, **kwargs)
        try:
            result = fn(*args, **kwargs)
        except Exception as e:
            record_outcome_sync(sync_client, decision.trace_id, e)
            raise
        record_outcome_sync(sync_client, decision.trace_id)
        return result

    return governed_fn


def _govern(
    client: SidClaw | AsyncSidClaw,
    tool: Any,
    config: GoogleADKGovernanceConfig | None,
) -> Any:
    name: str = getattr(tool, "name", getattr(tool, "__name__", "unknown_tool"))

    # ADK tool objects: a governed copy, so agents still find the declaration.
    if callable(getattr(tool, "run_async", None)):
        governed_tool = copy.copy(tool)
        if callable(getattr(tool, "func", None)):
            # FunctionTool calls func from run_async and from its live-streaming path.
            governed_tool.func = _govern_fn(client, name, tool.func, config)
        else:

            def evaluate(*, args: dict[str, Any], tool_context: Any) -> Any:
                if isinstance(client, AsyncSidClaw):
                    return _evaluate_async(client, name, args, config)
                return _evaluate_sync(client, name, args, config)

            governed_tool.run_async = govern_async(tool.run_async, client, evaluate)
        governed_tool.__sidclaw_governed = True
        return governed_tool

    fn = tool.execute if hasattr(tool, "execute") else tool
    if not callable(fn):
        raise TypeError(f"Cannot govern {name!r}: expected an ADK tool or a function")

    governed: Any = _govern_fn(client, name, fn, config)
    governed.name = name
    governed.description = getattr(tool, "description", getattr(tool, "__doc__", "") or "")
    governed.__sidclaw_governed = True
    return governed


# ---------------------------------------------------------------------------
# Public API: govern_google_adk_tool / govern_google_adk_tool_async
# ---------------------------------------------------------------------------


def govern_google_adk_tool(
    client: SidClaw,
    tool: Any,
    config: GoogleADKGovernanceConfig | None = None,
) -> Any:
    """Wrap a Google ADK tool with SidClaw governance, using a sync client.

    Takes a plain function or an ADK tool object (``FunctionTool``,
    ``AgentTool``, ...) and returns the same kind of thing for your agent's
    ``tools``. On allow, it runs and the outcome is recorded. On deny, raises
    ``ActionDeniedError``. On ``approval_required``, waits (configurable).

    Toolsets, such as ``McpToolset``, can't be wrapped; wrap their tools.

    Example::

        def search_docs(query: str) -> str:
            # Search documentation
            return do_search(query)

        client = SidClaw(api_key="...", agent_id="my-agent")
        agent = Agent(name="docs", model="...", tools=[govern_google_adk_tool(client, search_docs)])
    """
    return _govern(client, tool, config)


def govern_google_adk_tool_async(
    client: AsyncSidClaw,
    tool: Any,
    config: GoogleADKGovernanceConfig | None = None,
) -> Any:
    """Like :func:`govern_google_adk_tool`, with an ``AsyncSidClaw`` client.

    A sync function becomes async.
    """
    return _govern(client, tool, config)


# ---------------------------------------------------------------------------
# Public API: govern_google_adk_tools / govern_google_adk_tools_async
# ---------------------------------------------------------------------------


def govern_google_adk_tools(
    client: SidClaw,
    tools: list[Any],
    config: GoogleADKGovernanceConfig | None = None,
) -> list[Any]:
    """Wrap multiple Google ADK tools with SidClaw governance.

    Convenience function that calls :func:`govern_google_adk_tool` for each tool.
    """
    return [govern_google_adk_tool(client, tool, config) for tool in tools]


def govern_google_adk_tools_async(
    client: AsyncSidClaw,
    tools: list[Any],
    config: GoogleADKGovernanceConfig | None = None,
) -> list[Any]:
    """Wrap multiple Google ADK tools with async SidClaw governance.

    Convenience function that calls :func:`govern_google_adk_tool_async` for each tool.
    """
    return [govern_google_adk_tool_async(client, tool, config) for tool in tools]
