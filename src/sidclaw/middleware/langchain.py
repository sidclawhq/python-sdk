"""LangChain tool governance wrappers.

Usage:
    from sidclaw.middleware.langchain import govern_tools
    governed = govern_tools(my_tools, client=client)
"""
from __future__ import annotations

import functools
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from .._client import AsyncSidClaw, SidClaw
from .._types import DataClassification
from ._base import evaluate_governance_async, evaluate_governance_sync, record_outcome_async, record_outcome_sync

try:
    from langchain_core.tools import BaseTool
except ImportError as e:
    raise ImportError("Install langchain-core: pip install sidclaw[langchain]") from e


def govern_tool(
    tool: BaseTool,
    *,
    client: SidClaw | AsyncSidClaw,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
) -> BaseTool:
    """Wrap a LangChain tool with SidClaw governance.

    Every public way to call the tool (``invoke``, ``ainvoke``, ``run`` and
    ``arun``) is evaluated exactly once. The tool is modified in place and
    returned. Use ``SidClaw`` for sync calls and ``AsyncSidClaw`` for async
    calls; the other combination raises ``TypeError`` and runs nothing.
    """
    integration = target_integration or tool.name
    original_invoke = tool.invoke
    original_ainvoke = tool.ainvoke
    original_run = tool.run
    original_arun = tool.arun

    # LangChain's entry points call each other: invoke -> run, and ainvoke ->
    # arun, or -> invoke -> run for a sync-only tool. The first one entered
    # evaluates and opens this gate; run/arun, always the last before the tool
    # body, close it again. So one call is evaluated once, and a tool body that
    # calls the tool again is evaluated again. It is a ContextVar because
    # LangChain copies the context when it moves a sync tool to a worker thread.
    evaluated: ContextVar[bool] = ContextVar("sidclaw_langchain_evaluated", default=False)

    def governed_sync(original: Callable[..., Any], *, last: bool) -> Callable[..., Any]:
        @functools.wraps(original)
        def governed(input: Any, *args: Any, **kwargs: Any) -> Any:
            if evaluated.get():
                token = evaluated.set(not last)
                try:
                    return original(input, *args, **kwargs)
                finally:
                    evaluated.reset(token)

            if not isinstance(client, SidClaw):
                raise TypeError("Sync LangChain tool calls need SidClaw; use ainvoke with AsyncSidClaw")
            decision = evaluate_governance_sync(
                client,
                tool.name,
                target_integration=integration,
                resource_scope=resource_scope,
                data_classification=data_classification,
                context={"input": str(input), "tool_description": tool.description or ""},
            )

            token = evaluated.set(not last)
            try:
                result = original(input, *args, **kwargs)
            except Exception as e:
                record_outcome_sync(client, decision.trace_id, e)
                raise
            finally:
                evaluated.reset(token)
            record_outcome_sync(client, decision.trace_id)
            return result

        return governed

    def governed_async(original: Callable[..., Any], *, last: bool) -> Callable[..., Any]:
        @functools.wraps(original)
        async def governed(input: Any, *args: Any, **kwargs: Any) -> Any:
            if evaluated.get():
                token = evaluated.set(not last)
                try:
                    return await original(input, *args, **kwargs)
                finally:
                    evaluated.reset(token)

            if not isinstance(client, AsyncSidClaw):
                raise TypeError("Async LangChain tool calls need AsyncSidClaw; use invoke with SidClaw")
            decision = await evaluate_governance_async(
                client,
                tool.name,
                target_integration=integration,
                resource_scope=resource_scope,
                data_classification=data_classification,
                context={"input": str(input), "tool_description": tool.description or ""},
            )

            token = evaluated.set(not last)
            try:
                result = await original(input, *args, **kwargs)
            except Exception as e:
                await record_outcome_async(client, decision.trace_id, e)
                raise
            finally:
                evaluated.reset(token)
            await record_outcome_async(client, decision.trace_id)
            return result

        return governed

    # LangChain tools are pydantic models, which refuse plain assignment of
    # anything that is not a declared field.
    object.__setattr__(tool, "invoke", governed_sync(original_invoke, last=False))
    object.__setattr__(tool, "ainvoke", governed_async(original_ainvoke, last=False))
    object.__setattr__(tool, "run", governed_sync(original_run, last=True))
    object.__setattr__(tool, "arun", governed_async(original_arun, last=True))
    return tool


def govern_tools(
    tools: list[BaseTool],
    *,
    client: SidClaw | AsyncSidClaw,
    data_classification: DataClassification = "internal",
) -> list[BaseTool]:
    """Wrap all tools in a list with governance."""
    return [govern_tool(t, client=client, data_classification=data_classification) for t in tools]
