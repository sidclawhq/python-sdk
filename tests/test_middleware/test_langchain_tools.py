"""Governance on real LangChain tools, not stand-ins."""
import json

import httpx
import pytest
import respx
from langchain_core.tools import BaseTool, StructuredTool, tool

from sidclaw import AsyncSidClaw, SidClaw
from sidclaw._errors import ActionDeniedError
from sidclaw.middleware.langchain import govern_tool, govern_tools

ARGS = {"api_key": "k", "base_url": "https://test.api", "agent_id": "a", "max_retries": 0}


@pytest.fixture
def api():
    with respx.mock(base_url="https://test.api", assert_all_called=False) as m:
        m.post("/api/v1/traces/t/outcome", name="outcome").mock(return_value=httpx.Response(200, json={}))
        yield m


def decide(api, decision):
    return api.post("/api/v1/evaluate", name="evaluate").mock(
        return_value=httpx.Response(200, json={
            "decision": decision, "trace_id": "t", "reason": "r", "policy_rule_id": None,
            "approval_request_id": "ap" if decision == "approval_required" else None,
        })
    )


def make(calls, *, coroutine=False):
    def echo(q: str) -> str:
        """Echo."""
        calls.append(q)
        return f"sync {q}"

    async def aecho(q: str) -> str:
        calls.append(q)
        return f"async {q}"

    return StructuredTool.from_function(func=echo, coroutine=aecho if coroutine else None, name="echo")


@pytest.mark.parametrize("method", ["invoke", "run"])
def test_sync_allow_is_evaluated_once(api, method):
    evaluate, calls = decide(api, "allow"), []
    t = govern_tool(make(calls), client=SidClaw(**ARGS))
    assert isinstance(t, BaseTool)
    assert getattr(t, method)({"q": "x"}) == "sync x"
    assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 1, 1)
    assert json.loads(evaluate.calls[0].request.content)["operation"] == "echo"


@pytest.mark.parametrize("method", ["ainvoke", "arun"])
@pytest.mark.parametrize("coroutine", [True, False])
async def test_async_allow_is_evaluated_once(api, method, coroutine):
    evaluate, calls = decide(api, "allow"), []
    t = govern_tool(make(calls, coroutine=coroutine), client=AsyncSidClaw(**ARGS))
    assert await getattr(t, method)({"q": "x"}) == ("async x" if coroutine else "sync x")
    assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 1, 1)


@pytest.mark.parametrize("decision", ["deny", "approval_required"])
@pytest.mark.parametrize("method", ["invoke", "run"])
def test_sync_blocks(api, decision, method):
    calls = []
    decide(api, decision)
    t = govern_tool(make(calls), client=SidClaw(**ARGS))
    with pytest.raises(ActionDeniedError):
        getattr(t, method)({"q": "x"})
    assert calls == []


@pytest.mark.parametrize("decision", ["deny", "approval_required"])
@pytest.mark.parametrize("method", ["ainvoke", "arun"])
@pytest.mark.parametrize("coroutine", [True, False])
async def test_async_blocks(api, decision, method, coroutine):
    calls = []
    decide(api, decision)
    t = govern_tool(make(calls, coroutine=coroutine), client=AsyncSidClaw(**ARGS))
    with pytest.raises(ActionDeniedError):
        await getattr(t, method)({"q": "x"})
    assert calls == []


async def test_wrong_client_runs_nothing(api):
    calls = []
    decide(api, "allow")
    with pytest.raises(TypeError):
        govern_tool(make(calls), client=AsyncSidClaw(**ARGS)).invoke({"q": "x"})
    with pytest.raises(TypeError):
        await govern_tool(make(calls), client=SidClaw(**ARGS)).ainvoke({"q": "x"})
    assert calls == []


def test_every_call_is_evaluated_again_even_from_inside_the_tool(api):
    evaluate = decide(api, "allow")

    @tool
    def countdown(n: int) -> int:
        """Call itself until zero."""
        return n if n == 0 else governed.invoke({"n": n - 1})

    governed = govern_tool(countdown, client=SidClaw(**ARGS))
    assert governed.invoke({"n": 2}) == 0
    assert evaluate.call_count == 3
    governed.invoke({"n": 0})
    assert evaluate.call_count == 4


def test_error_is_recorded_and_raised(api):
    decide(api, "allow")

    @tool
    def broken(q: str) -> str:
        """Fail."""
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        govern_tool(broken, client=SidClaw(**ARGS)).invoke({"q": "x"})
    assert api["outcome"].call_count == 1
    assert json.loads(api["outcome"].calls[0].request.content)["status"] == "error"


def test_copies_and_tool_calls_stay_governed(api):
    evaluate, calls = decide(api, "deny"), []
    [t] = govern_tools([make(calls)], client=SidClaw(**ARGS))
    copy = t.model_copy() if hasattr(t, "model_copy") else t.copy()
    for candidate in (t, copy):
        with pytest.raises(ActionDeniedError):
            candidate.invoke({"name": "echo", "args": {"q": "x"}, "id": "1", "type": "tool_call"})
    assert (calls, evaluate.call_count) == ([], 2)
