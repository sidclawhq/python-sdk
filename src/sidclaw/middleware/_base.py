from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable
from typing import Any

import anyio.to_thread

from .._client import AsyncSidClaw, SidClaw
from .._errors import ActionDeniedError
from .._types import DataClassification, EvaluateParams, EvaluateResponse


def evaluate_governance_sync(
    client: SidClaw,
    operation: str,
    *,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
    context: dict[str, Any] | None = None,
) -> EvaluateResponse:
    """Evaluate an action, allowing it only on an explicit ``allow`` decision.

    Raises ``ActionDeniedError`` on ``deny``, on ``approval_required``, and on
    any other value — the guarded action proceeds only when the policy engine
    explicitly permits it.
    """
    decision = client.evaluate(
        EvaluateParams(
            operation=operation,
            target_integration=target_integration or operation,
            resource_scope=resource_scope,
            data_classification=data_classification,
            context=context or {},
        )
    )

    if decision.decision == "deny":
        raise ActionDeniedError(
            decision.reason,
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    if decision.decision == "approval_required":
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    # Fail closed on anything that is not an explicit allow.
    #
    # Enumerating only the bad decisions is a denylist: an unknown, misspelled,
    # absent, null, or newly-added decision value fell through to ALLOW and the
    # tool executed ungoverned. @sidclaw/sdk fixed this in 13c6ab3; this is the
    # Python port of that fix. The authoritative set is PolicyEffectValues =
    # ('allow', 'approval_required', 'deny').
    if decision.decision != "allow":
        raise ActionDeniedError(
            f"Unexpected policy decision: {decision.decision!r}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    return decision


async def evaluate_governance_async(
    client: AsyncSidClaw,
    operation: str,
    *,
    target_integration: str | None = None,
    resource_scope: str = "*",
    data_classification: DataClassification = "internal",
    context: dict[str, Any] | None = None,
) -> EvaluateResponse:
    """Async version: allow only on an explicit ``allow`` decision.

    Raises ``ActionDeniedError`` on ``deny``, on ``approval_required``, and on
    any other value — the guarded action proceeds only when the policy engine
    explicitly permits it.
    """
    decision = await client.evaluate(
        EvaluateParams(
            operation=operation,
            target_integration=target_integration or operation,
            resource_scope=resource_scope,
            data_classification=data_classification,
            context=context or {},
        )
    )

    if decision.decision == "deny":
        raise ActionDeniedError(
            decision.reason,
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    if decision.decision == "approval_required":
        raise ActionDeniedError(
            f"Approval required: {decision.reason}. Approval ID: {decision.approval_request_id}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    # Fail closed on anything that is not an explicit allow.
    #
    # Enumerating only the bad decisions is a denylist: an unknown, misspelled,
    # absent, null, or newly-added decision value fell through to ALLOW and the
    # tool executed ungoverned. @sidclaw/sdk fixed this in 13c6ab3; this is the
    # Python port of that fix. The authoritative set is PolicyEffectValues =
    # ('allow', 'approval_required', 'deny').
    if decision.decision != "allow":
        raise ActionDeniedError(
            f"Unexpected policy decision: {decision.decision!r}",
            trace_id=decision.trace_id,
            policy_rule_id=decision.policy_rule_id,
        )

    return decision


def record_outcome_sync(client: SidClaw, trace_id: str, error: Exception | None = None) -> None:
    """Record success or error outcome."""
    if error:
        client.record_outcome(trace_id, {"status": "error", "metadata": {"error": str(error)}})
    else:
        client.record_outcome(trace_id, {"status": "success"})


async def record_outcome_async(client: AsyncSidClaw, trace_id: str, error: Exception | None = None) -> None:
    """Async: record success or error outcome."""
    if error:
        await client.record_outcome(trace_id, {"status": "error", "metadata": {"error": str(error)}})
    else:
        await client.record_outcome(trace_id, {"status": "success"})


def json_safe(value: Any) -> Any:
    """Make tool arguments safe to send as evaluation context."""
    return json.loads(json.dumps(value, default=str))


async def off_loop(
    client: SidClaw | AsyncSidClaw, evaluate: Callable[..., Any], *args: Any, **kwargs: Any
) -> EvaluateResponse:
    """Call ``evaluate`` from async code. With a sync client it runs in a worker
    thread, because it blocks: on HTTP, and for minutes while it waits for an approval.
    """
    if isinstance(client, AsyncSidClaw):
        decision: EvaluateResponse = await evaluate(*args, **kwargs)
        return decision
    return await anyio.to_thread.run_sync(functools.partial(evaluate, *args, **kwargs))


async def record_outcome_off_loop(
    client: SidClaw | AsyncSidClaw, trace_id: str, error: Exception | None = None
) -> None:
    """Record an outcome from async code with either client."""
    if isinstance(client, AsyncSidClaw):
        await record_outcome_async(client, trace_id, error)
    else:
        await anyio.to_thread.run_sync(record_outcome_sync, client, trace_id, error)


def govern_async(
    original: Callable[..., Awaitable[Any]],
    client: SidClaw | AsyncSidClaw,
    evaluate: Callable[..., Any],
) -> Callable[..., Awaitable[Any]]:
    """Wrap an async function. ``evaluate`` gets the call's arguments and returns
    the decision, or an awaitable of it for ``AsyncSidClaw``.
    """

    @functools.wraps(original)
    async def governed(*args: Any, **kwargs: Any) -> Any:
        decision = await off_loop(client, evaluate, *args, **kwargs)
        try:
            result = await original(*args, **kwargs)
        except Exception as e:
            await record_outcome_off_loop(client, decision.trace_id, e)
            raise
        await record_outcome_off_loop(client, decision.trace_id)
        return result

    return governed
