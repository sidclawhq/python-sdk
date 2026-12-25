"""OpenAI tool governance wrappers.

For the OpenAI Agents SDK (``openai-agents``)::

    from agents import Agent, function_tool
    from sidclaw.middleware.openai_agents import govern_agents_tool

    @function_tool
    def send_email(to: str) -> str: ...

    agent = Agent(name="mail", tools=[govern_agents_tool(send_email, client=client)])

For function definitions you pass to the OpenAI API yourself::

    from sidclaw.middleware.openai_agents import govern_function_tool
    tool, handler = govern_function_tool(tool_def, handler, client=client)
"""
from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any, TypedDict

from .._client import AsyncSidClaw, SidClaw
from .._types import DataClassification
from ._base import evaluate_governance_async, evaluate_governance_sync, govern_async, record_outcome_async


class FunctionDef(TypedDict, total=False):
    name: str
    description: str
    parameters: dict[str, Any]
    strict: bool


class OpenAIFunctionTool(TypedDict):
    type: str  # "function"
    function: FunctionDef


ToolHandler = Callable[..., Any]


def govern_function_tool(
    tool: OpenAIFunctionTool,
    handler: ToolHandler,
    *,
    client: AsyncSidClaw,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
) -> tuple[OpenAIFunctionTool, ToolHandler]:
    """Wrap an OpenAI function tool handler with governance.

    Returns the original tool definition and a governed handler.
    """
    tool_name = tool["function"]["name"]
    integration = target_integration or tool_name

    async def governed_handler(args: Any) -> Any:
        decision = await evaluate_governance_async(
            client,
            tool_name,
            target_integration=integration,
            resource_scope=resource_scope,
            data_classification=data_classification,
            context={"input": str(args), "tool_description": tool["function"].get("description", "")},
        )

        try:
            result = await handler(args)
            await record_outcome_async(client, decision.trace_id)
            return result
        except Exception as e:
            await record_outcome_async(client, decision.trace_id, e)
            raise

    return tool, governed_handler


def govern_agents_tool(
    tool: Any,
    *,
    client: SidClaw | AsyncSidClaw,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
) -> Any:
    """Wrap an OpenAI Agents SDK ``FunctionTool`` with SidClaw governance.

    Returns a governed copy for your agent's ``tools``. Raises
    ``ActionDeniedError`` on ``deny`` and on ``approval_required``. Hosted tools,
    such as ``WebSearchTool``, run at OpenAI and can't be wrapped.
    """
    if not callable(getattr(tool, "on_invoke_tool", None)):
        raise TypeError(f"Cannot govern {getattr(tool, 'name', tool)!r}: it is not a FunctionTool")

    def evaluate(_ctx: Any, tool_input: str) -> Any:
        try:
            parsed = json.loads(tool_input) if tool_input else {}
        except ValueError:
            parsed = tool_input
        check = evaluate_governance_async if isinstance(client, AsyncSidClaw) else evaluate_governance_sync
        return check(
            client,  # type: ignore[arg-type]
            tool.name,
            target_integration=target_integration or tool.name,
            resource_scope=resource_scope,
            data_classification=data_classification,
            context={"input": parsed, "tool_description": tool.description or ""},
        )

    governed = copy.copy(tool)
    governed.on_invoke_tool = govern_async(tool.on_invoke_tool, client, evaluate)
    return governed
