"""Claude Agent SDK tool governance wrappers.

Wraps Claude Agent SDK tool execution with SidClaw policy evaluation, approval
handling, and audit trail recording.

Usage:
    from claude_agent_sdk import create_sdk_mcp_server, tool
    from sidclaw import AsyncSidClaw
    from sidclaw.middleware.claude_agent_sdk import govern_claude_agent_tool_async

    @tool("search", "Search the docs", {"query": str})
    async def search(args):
        return {"content": [{"type": "text", "text": do_search(args["query"])}]}

    client = AsyncSidClaw(api_key="...", agent_id="my-agent")
    governed = govern_claude_agent_tool_async(client, search)
    server = create_sdk_mcp_server("docs", tools=[governed])

``govern_claude_agent_tool`` does the same with the sync ``SidClaw`` client.
Custom objects with an ``execute`` method instead of ``handler`` work too.
"""
from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from .._client import AsyncSidClaw, SidClaw
from .._errors import ActionDeniedError
from .._types import DataClassification, EvaluateParams, EvaluateResponse
from ._base import govern_async, json_safe, record_outcome_async, record_outcome_sync

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class ClaudeAgentGovernanceConfig:
    """Configuration for Claude Agent SDK governance middleware."""

    data_classification: DataClassification = "internal"
    """Data classification for governed tools."""

    resource_scope: str = "claude_agent"
    """Resource scope sent to the policy engine."""

    target_integration: str | None = None
    """Target integration name override. Defaults to the tool name."""

    wait_for_approval: bool = True
    """Whether to wait for human approval when decision is ``approval_required``."""

    approval_timeout_seconds: float = 300.0
    """Timeout in seconds when waiting for approval."""

    approval_poll_interval_seconds: float = 2.0
    """Polling interval in seconds when waiting for approval."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _evaluate_sync(
    client: SidClaw,
    tool_name: str,
    args: Any,
    config: ClaudeAgentGovernanceConfig | None,
) -> EvaluateResponse:
    """Evaluate governance synchronously. Handles allow/deny/approval_required."""
    cfg = config or ClaudeAgentGovernanceConfig()

    decision = client.evaluate(
        EvaluateParams(
            operation=tool_name,
            target_integration=cfg.target_integration or tool_name,
            resource_scope=cfg.resource_scope,
            data_classification=cfg.data_classification,
            context={
                "framework": "claude_agent_sdk",
                "tool_name": tool_name,
                "args": json_safe(args) if isinstance(args, dict) else {"raw": str(args)},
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
    if not cfg.wait_for_approval or not decision.approval_request_id:
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    status = client.wait_for_approval(
        decision.approval_request_id,
        {
            "trace_id": decision.trace_id,
            "timeout": cfg.approval_timeout_seconds,
            "poll_interval": cfg.approval_poll_interval_seconds,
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
    args: Any,
    config: ClaudeAgentGovernanceConfig | None,
) -> EvaluateResponse:
    """Evaluate governance asynchronously. Handles allow/deny/approval_required."""
    cfg = config or ClaudeAgentGovernanceConfig()

    decision = await client.evaluate(
        EvaluateParams(
            operation=tool_name,
            target_integration=cfg.target_integration or tool_name,
            resource_scope=cfg.resource_scope,
            data_classification=cfg.data_classification,
            context={
                "framework": "claude_agent_sdk",
                "tool_name": tool_name,
                "args": json_safe(args) if isinstance(args, dict) else {"raw": str(args)},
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
    if not cfg.wait_for_approval or not decision.approval_request_id:
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    status = await client.wait_for_approval(
        decision.approval_request_id,
        {
            "trace_id": decision.trace_id,
            "timeout": cfg.approval_timeout_seconds,
            "poll_interval": cfg.approval_poll_interval_seconds,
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
# Governed tool wrapper (duck-typed)
# ---------------------------------------------------------------------------


class GovernedClaudeAgentTool:
    """A governed wrapper around a Claude Agent SDK tool.

    Preserves ``name``, ``description``, and ``parameters`` from the
    original tool, but wraps ``execute`` with governance.
    """

    def __init__(
        self,
        client: SidClaw,
        tool: Any,
        config: ClaudeAgentGovernanceConfig | None = None,
    ) -> None:
        self._client = client
        self._tool = tool
        self._config = config
        # Preserve duck-typed attributes
        self.name: str = getattr(tool, "name", "unknown")
        self.description: str | None = getattr(tool, "description", None)
        self.parameters: Any = getattr(tool, "parameters", None)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        """Execute the tool with governance enforcement."""
        # Merge positional and keyword args for context
        call_args: Any = kwargs if not args else (args[0] if len(args) == 1 else {"args": args, **kwargs})

        decision = _evaluate_sync(self._client, self.name, call_args, self._config)

        try:
            result = self._tool.execute(*args, **kwargs)
            record_outcome_sync(self._client, decision.trace_id)
            return result
        except Exception as e:
            record_outcome_sync(self._client, decision.trace_id, e)
            raise


class GovernedClaudeAgentToolAsync:
    """An async governed wrapper around a Claude Agent SDK tool.

    Preserves ``name``, ``description``, and ``parameters`` from the
    original tool, but wraps ``execute`` with governance.
    """

    def __init__(
        self,
        client: AsyncSidClaw,
        tool: Any,
        config: ClaudeAgentGovernanceConfig | None = None,
    ) -> None:
        self._client = client
        self._tool = tool
        self._config = config
        # Preserve duck-typed attributes
        self.name: str = getattr(tool, "name", "unknown")
        self.description: str | None = getattr(tool, "description", None)
        self.parameters: Any = getattr(tool, "parameters", None)

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        """Execute the tool with governance enforcement (async)."""
        call_args: Any = kwargs if not args else (args[0] if len(args) == 1 else {"args": args, **kwargs})

        decision = await _evaluate_async(self._client, self.name, call_args, self._config)

        try:
            result_or_coro = self._tool.execute(*args, **kwargs)
            if hasattr(result_or_coro, "__await__"):
                result = await result_or_coro
            else:
                result = result_or_coro
            await record_outcome_async(self._client, decision.trace_id)
            return result
        except Exception as e:
            await record_outcome_async(self._client, decision.trace_id, e)
            raise


def _govern(
    client: SidClaw | AsyncSidClaw,
    tool: Any,
    config: ClaudeAgentGovernanceConfig | None,
) -> Any:
    name: str = getattr(tool, "name", "unknown")

    # Tools made with claude_agent_sdk's @tool: a copy with a governed handler,
    # so create_sdk_mcp_server still finds input_schema and annotations.
    handler = getattr(tool, "handler", None)
    if callable(handler):
        governed = copy.copy(tool)
        if isinstance(client, AsyncSidClaw):
            async_client = client
            governed.handler = govern_async(
                handler, client, lambda args: _evaluate_async(async_client, name, args, config)
            )
        else:
            sync_client = client
            governed.handler = govern_async(
                handler, client, lambda args: _evaluate_sync(sync_client, name, args, config)
            )
        return governed

    if not callable(getattr(tool, "execute", None)):
        raise TypeError(f"Cannot govern tool {name!r}: it has no handler or execute function")
    if isinstance(client, AsyncSidClaw):
        return GovernedClaudeAgentToolAsync(client, tool, config)
    return GovernedClaudeAgentTool(client, tool, config)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def govern_claude_agent_tool(
    client: SidClaw,
    tool: Any,
    config: ClaudeAgentGovernanceConfig | None = None,
) -> Any:
    """Wrap a Claude Agent SDK tool with SidClaw governance, using a sync client.

    On allow, the tool runs and the outcome is recorded. On deny, raises
    ``ActionDeniedError``, which the SDK reports to Claude as a tool error. On
    ``approval_required``, waits for the approval (configurable).

    Args:
        client: A sync SidClaw client. It never blocks the event loop.
        tool: A tool made with ``claude_agent_sdk.tool``, or an object with
            ``name`` and ``execute``.
        config: Optional governance configuration.

    Returns:
        For Claude Agent SDK tools, a copy of the tool for
        ``create_sdk_mcp_server``. For other objects, a wrapper with ``execute``.
    """
    return _govern(client, tool, config)


def govern_claude_agent_tool_async(
    client: AsyncSidClaw,
    tool: Any,
    config: ClaudeAgentGovernanceConfig | None = None,
) -> Any:
    """Like :func:`govern_claude_agent_tool`, with an ``AsyncSidClaw`` client."""
    return _govern(client, tool, config)


def _config_for(tool: Any, config: ClaudeAgentGovernanceConfig | None) -> ClaudeAgentGovernanceConfig:
    return replace(config or ClaudeAgentGovernanceConfig(), target_integration=getattr(tool, "name", "unknown"))


def govern_claude_agent_tools(
    client: SidClaw,
    tools: Sequence[Any],
    config: ClaudeAgentGovernanceConfig | None = None,
) -> list[Any]:
    """Wrap all tools in a sequence, using each tool's name as the target integration."""
    return [_govern(client, tool, _config_for(tool, config)) for tool in tools]


def govern_claude_agent_tools_async(
    client: AsyncSidClaw,
    tools: Sequence[Any],
    config: ClaudeAgentGovernanceConfig | None = None,
) -> list[Any]:
    """Like :func:`govern_claude_agent_tools`, with an ``AsyncSidClaw`` client."""
    return [_govern(client, tool, _config_for(tool, config)) for tool in tools]
