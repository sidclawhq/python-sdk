"""CrewAI middleware. The real-CrewAI tests are skipped when crewai is not installed."""
import httpx
import pytest
import respx

from sidclaw import AsyncSidClaw, SidClaw
from sidclaw._errors import ActionDeniedError
from sidclaw.middleware.crewai import govern_crewai_tool

ARGS = {"api_key": "k", "base_url": "https://test.api", "agent_id": "a", "max_retries": 0}


class PlainTool:
    name = "mail"
    description = "Send mail"

    def __init__(self, calls):
        self.calls = calls

    def _run(self, m):
        self.calls.append(m)
        return f"sent {m}"

    async def _arun(self, m):
        return self._send(m)

    def _send(self, m):
        self.calls.append(m)
        return f"sent {m}"

    def run(self, **kwargs):
        return self._run(**kwargs)

    async def arun(self, **kwargs):
        return await self._arun(**kwargs)


class FuncTool(PlainTool):
    """Like crewai.tools.Tool: run() calls func directly, not _run()."""

    def __init__(self, calls):
        super().__init__(calls)
        self.func = self._send

    def _run(self, m):
        return self.func(m=m)

    def run(self, **kwargs):
        return self.func(**kwargs)


class AsyncFuncTool(PlainTool):
    def __init__(self, calls):
        super().__init__(calls)

        async def func(m):
            return self._send(m)

        self.func = func

    async def arun(self, **kwargs):
        return await self.func(**kwargs)


def real(kind):
    def build(calls):
        tools = pytest.importorskip("crewai.tools")
        if kind == "decorator":
            @tools.tool("mail")
            def mail(m: str) -> str:
                """Send mail."""
                calls.append(m)
                return f"sent {m}"
            return mail
        if kind == "async decorator":
            @tools.tool("mail")
            async def amail(m: str) -> str:
                """Send mail."""
                calls.append(m)
                return f"sent {m}"
            return amail

        class Mail(tools.BaseTool):
            name: str = "mail"
            description: str = "Send mail"

            def _run(self, m: str) -> str:
                calls.append(m)
                return f"sent {m}"

            async def _arun(self, m: str) -> str:
                calls.append(m)
                return f"sent {m}"

        return Mail()

    return build


SYNC = [PlainTool, FuncTool, real("decorator"), real("class")]
ASYNC = [PlainTool, AsyncFuncTool, real("async decorator"), real("class")]


@pytest.fixture
def api():
    with respx.mock(base_url="https://test.api", assert_all_called=False) as m:
        m.post("/api/v1/traces/t/outcome", name="outcome").mock(return_value=httpx.Response(200, json={}))
        yield m


def decide(api, decision):
    return api.post("/api/v1/evaluate").mock(return_value=httpx.Response(200, json={
        "decision": decision, "trace_id": "t", "reason": "r", "policy_rule_id": None, "approval_request_id": None,
    }))


@pytest.mark.parametrize("build", SYNC)
def test_sync(api, build):
    calls = []
    evaluate = decide(api, "deny")
    t = govern_crewai_tool(build(calls), client=SidClaw(**ARGS))
    for call in (t.run, t._run):
        with pytest.raises(ActionDeniedError):
            call(m="x")
    assert (calls, evaluate.call_count) == ([], 2)
    decide(api, "allow")
    assert t.run(m="x") == "sent x"
    assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 3, 1)


@pytest.mark.parametrize("client", [SidClaw, AsyncSidClaw])
@pytest.mark.parametrize("build", ASYNC)
async def test_async(api, build, client):
    calls = []
    evaluate = decide(api, "deny")
    t = govern_crewai_tool(build(calls), client=client(**ARGS))
    with pytest.raises(ActionDeniedError):
        await t.arun(m="x")
    assert (calls, evaluate.call_count) == ([], 1)
    decide(api, "allow")
    assert await t.arun(m="x") == "sent x"
    assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 2, 1)


@pytest.mark.parametrize("build", SYNC)
def test_sync_call_with_async_client_runs_nothing(api, build):
    calls = []
    decide(api, "allow")
    with pytest.raises(TypeError):
        govern_crewai_tool(build(calls), client=AsyncSidClaw(**ARGS)).run(m="x")
    assert calls == []


@pytest.mark.parametrize("kind", ["decorator", "class"])
def test_agent_path(api, kind):
    calls = []
    evaluate = decide(api, "deny")
    t = govern_crewai_tool(real(kind)(calls), client=SidClaw(**ARGS))
    with pytest.raises(ActionDeniedError):
        t.to_structured_tool().invoke({"m": "x"})
    assert (calls, evaluate.call_count) == ([], 1)
