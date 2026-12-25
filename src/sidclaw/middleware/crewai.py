"""CrewAI tool governance wrapper.

Usage:
    from sidclaw.middleware.crewai import govern_crewai_tool
    governed = govern_crewai_tool(my_tool, client=client)
"""
from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

import anyio.to_thread

from .._client import AsyncSidClaw, SidClaw
from .._types import DataClassification
from ._base import (
    evaluate_governance_async,
    evaluate_governance_sync,
    record_outcome_async,
    record_outcome_sync,
)


@runtime_checkable
class CrewAIToolLike(Protocol):
    name: str
    description: str

    def _run(self, *args: Any, **kwargs: Any) -> Any: ...


def govern_crewai_tool(
    tool: CrewAIToolLike,
    *,
    client: SidClaw | AsyncSidClaw,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
) -> CrewAIToolLike:
    """Wrap a CrewAI tool with SidClaw governance.

    Covers ``run`` and ``arun`` as well as agent calls. The tool is modified in
    place and returned. Sync calls need ``SidClaw``; async calls take either
    client.
    """
    params: dict[str, Any] = {
        "target_integration": target_integration or tool.name,
        "resource_scope": resource_scope,
        "data_classification": data_classification,
    }

    def context(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        return {"args": str(args), "kwargs": str(kwargs), "tool_description": tool.description}

    def govern_sync(original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def governed(*args: Any, **kwargs: Any) -> Any:
            if not isinstance(client, SidClaw):
                raise TypeError("Sync CrewAI tool calls need SidClaw, not AsyncSidClaw")
            decision = evaluate_governance_sync(client, tool.name, context=context(args, kwargs), **params)
            try:
                result = original(*args, **kwargs)
            except Exception as e:
                record_outcome_sync(client, decision.trace_id, e)
                raise
            record_outcome_sync(client, decision.trace_id)
            return result

        return governed

    def govern_async(original: Callable[..., Any]) -> Callable[..., Any]:
        async def record(trace_id: str, error: Exception | None = None) -> None:
            if isinstance(client, AsyncSidClaw):
                await record_outcome_async(client, trace_id, error)
            else:
                await anyio.to_thread.run_sync(record_outcome_sync, client, trace_id, error)

        @functools.wraps(original)
        async def governed(*args: Any, **kwargs: Any) -> Any:
            if isinstance(client, AsyncSidClaw):
                decision = await evaluate_governance_async(
                    client, tool.name, context=context(args, kwargs), **params
                )
            else:
                evaluate = functools.partial(
                    evaluate_governance_sync, client, tool.name, context=context(args, kwargs), **params
                )
                decision = await anyio.to_thread.run_sync(evaluate)
            try:
                result = await original(*args, **kwargs)
            except Exception as e:
                await record(decision.trace_id, e)
                raise
            await record(decision.trace_id)
            return result

        return governed

    def govern(original: Callable[..., Any]) -> Callable[..., Any]:
        return govern_async(original) if inspect.iscoroutinefunction(original) else govern_sync(original)

    # Tools made with CrewAI's @tool keep the function in `func`, and their
    # run() calls it directly without going through _run(). Governing `func`
    # covers every path once. Other tools implement _run and maybe _arun.
    # object.__setattr__ because CrewAI tools are pydantic models.
    func = getattr(tool, "func", None)
    if callable(func):
        object.__setattr__(tool, "func", govern(func))
    else:
        object.__setattr__(tool, "_run", govern(tool._run))
        original_arun = getattr(tool, "_arun", None)
        if callable(original_arun):
            object.__setattr__(tool, "_arun", govern(original_arun))
    return tool
