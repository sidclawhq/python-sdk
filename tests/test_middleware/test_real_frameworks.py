"""Helpers inside the real frameworks, with a scripted model instead of an LLM.

Each part is skipped when its framework is not installed. Stand-in tools hid
that several helpers did not work with the real ones.
"""
import json

import httpx
import pytest
import respx

from sidclaw import AsyncSidClaw, SidClaw
from sidclaw._errors import ActionDeniedError

ARGS = {"api_key": "k", "base_url": "https://test.api", "agent_id": "a", "max_retries": 0}
CLIENTS = [SidClaw, AsyncSidClaw]


@pytest.fixture
def api():
    with respx.mock(base_url="https://test.api", assert_all_called=False) as m:
        m.post("/api/v1/traces/t/outcome", name="outcome").mock(return_value=httpx.Response(200, json={}))
        yield m


def decide(api, decision):
    return api.post("/api/v1/evaluate").mock(return_value=httpx.Response(200, json={
        "decision": decision, "trace_id": "t", "reason": "r", "policy_rule_id": None, "approval_request_id": None,
    }))


def sent(route):
    return json.loads(route.calls[-1].request.content)


# ---- Claude Agent SDK -------------------------------------------------------


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_claude_agent_sdk_server(api, client, decision):
    sdk = pytest.importorskip("claude_agent_sdk")
    mcp = pytest.importorskip("mcp")
    if not hasattr(mcp, "Client"):
        pytest.skip("needs mcp 2")
    from sidclaw.middleware.claude_agent_sdk import govern_claude_agent_tools, govern_claude_agent_tools_async

    calls = []

    @sdk.tool("mail", "Send mail", {"to": str})
    async def mail(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "sent"}]}

    evaluate = decide(api, decision)
    wrap = govern_claude_agent_tools if client is SidClaw else govern_claude_agent_tools_async
    [governed] = wrap(client(**ARGS), [mail])
    assert isinstance(governed, sdk.SdkMcpTool)
    assert mail.handler is not governed.handler

    server = sdk.create_sdk_mcp_server("s", tools=[governed])["instance"]
    async with mcp.Client(server) as session:
        listed = (await session.list_tools()).tools[0]
        result = await session.call_tool("mail", {"to": "x"})
    assert (listed.name, list(listed.input_schema["properties"])) == ("mail", ["to"])
    assert evaluate.call_count == 1
    assert sent(evaluate)["context"]["args"] == {"to": "x"}
    if decision == "allow":
        assert (calls, result.is_error, api["outcome"].call_count) == ([{"to": "x"}], False, 1)
    else:
        assert (calls, result.is_error) == ([], True)


# ---- Google ADK -------------------------------------------------------------


def adk_tools(calls):
    from google.adk.tools import BaseTool, FunctionTool, ToolContext
    from google.genai import types

    def sync_mail(to: str, tool_context: ToolContext) -> str:
        """Send mail."""
        assert tool_context.function_call_id
        calls.append(to)
        return "sent"

    async def async_mail(to: str, tool_context: ToolContext) -> str:
        """Send mail."""
        assert tool_context.function_call_id
        calls.append(to)
        return "sent"

    class Custom(BaseTool):
        def __init__(self):
            super().__init__(name="custom", description="Send mail")

        def _get_declaration(self):
            return types.FunctionDeclaration(
                name=self.name,
                parameters=types.Schema(type="OBJECT", properties={"to": types.Schema(type="STRING")}),
            )

        async def run_async(self, *, args, tool_context):
            calls.append(args["to"])
            return "sent"

    return {
        "sync function": sync_mail,
        "async function": async_mail,
        "sync FunctionTool": FunctionTool(sync_mail),
        "async FunctionTool": FunctionTool(async_mail),
        "custom BaseTool": Custom(),
    }


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("decision", ["allow", "deny"])
@pytest.mark.parametrize(
    "kind", ["sync function", "async function", "sync FunctionTool", "async FunctionTool", "custom BaseTool"]
)
async def test_google_adk_agent(api, client, decision, kind):
    pytest.importorskip("google.adk")
    from google.adk.agents import Agent
    from google.adk.models import BaseLlm, LlmResponse
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    from sidclaw.middleware.google_adk import govern_google_adk_tool, govern_google_adk_tool_async

    declared = []

    class Scripted(BaseLlm):
        async def generate_content_async(self, request, stream=False):
            [(name, _tool)] = request.tools_dict.items()
            if not declared:
                declared.append(request.config.tools[0].function_declarations[0])
                part = types.Part(function_call=types.FunctionCall(name=name, args={"to": "x"}))
            else:
                part = types.Part(text="done")
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    calls = []
    evaluate = decide(api, decision)
    wrap = govern_google_adk_tool if client is SidClaw else govern_google_adk_tool_async
    governed = wrap(client(**ARGS), adk_tools(calls)[kind])
    runner = InMemoryRunner(agent=Agent(name="a", model=Scripted(model="scripted"), tools=[governed]), app_name="app")
    session = await runner.session_service.create_session(app_name="app", user_id="u")
    message = types.Content(role="user", parts=[types.Part(text="go")])
    responses = []

    async def run():
        async for event in runner.run_async(user_id="u", session_id=session.id, new_message=message):
            responses.extend(r.response for r in event.get_function_responses())

    if decision == "deny":
        with pytest.raises(ActionDeniedError):
            await run()
        assert (calls, evaluate.call_count) == ([], 1)
    else:
        await run()
        assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 1, 1)
        assert responses == [{"result": "sent"}]
    assert sent(evaluate)["context"]["params"] == {"to": "x"}
    assert "to" in str(declared[0])


@pytest.mark.parametrize("client", CLIENTS)
async def test_google_adk_streaming_function(api, client):
    pytest.importorskip("google.adk")
    import inspect

    from google.adk.tools import FunctionTool

    from sidclaw.middleware.google_adk import govern_google_adk_tool

    calls = []

    async def ticks(n: int):
        """Count."""
        for i in range(n):
            calls.append(i)
            yield i

    evaluate = decide(api, "deny")
    original = FunctionTool(ticks)
    governed = govern_google_adk_tool(client(**ARGS), original)
    assert inspect.isasyncgenfunction(governed.func)
    assert original.func is ticks
    with pytest.raises(ActionDeniedError):
        [i async for i in governed.func(n=2)]
    assert calls == []
    decide(api, "allow")
    assert [i async for i in governed.func(n=2)] == [0, 1]
    assert (evaluate.call_count, api["outcome"].call_count) == (2, 1)


def test_google_adk_refuses_what_it_cannot_govern():
    from sidclaw.middleware.google_adk import govern_google_adk_tool

    with pytest.raises(TypeError):
        govern_google_adk_tool(SidClaw(**ARGS), object())


# ---- LlamaIndex -------------------------------------------------------------


@pytest.mark.parametrize("decision", ["allow", "deny"])
@pytest.mark.parametrize("route", ["call", "__call__", "acall", "acall async client", "agent", "agent async client"])
async def test_llamaindex(api, decision, route):
    pytest.importorskip("llama_index.core")
    from llama_index.core.tools import FunctionTool
    from llama_index.core.tools.calling import acall_tool

    from sidclaw.middleware.llamaindex import govern_llamaindex_tool, govern_llamaindex_tool_async

    calls = []

    def mail(to: str) -> str:
        """Send mail."""
        calls.append(to)
        return "sent"

    evaluate = decide(api, decision)
    tool = FunctionTool.from_defaults(mail)
    if route.endswith("async client"):
        tool = govern_llamaindex_tool_async(AsyncSidClaw(**ARGS), tool)
    else:
        tool = govern_llamaindex_tool(SidClaw(**ARGS), tool)

    async def run():
        if route == "call":
            return tool.call(to="x")
        if route == "__call__":
            return tool(to="x")
        if route.startswith("acall"):
            return await tool.acall(to="x")
        return await acall_tool(tool, {"to": "x"})

    if decision == "allow":
        assert (await run()).raw_output == "sent"
        assert (calls, evaluate.call_count) == (["x"], 1)
    else:
        if route.startswith("agent"):
            assert (await run()).is_error
        else:
            with pytest.raises(ActionDeniedError):
                await run()
        assert (calls, evaluate.call_count) == ([], 1)


# ---- OpenAI Agents SDK ------------------------------------------------------


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_openai_agents_runner(api, client, decision):
    agents = pytest.importorskip("agents")
    from agents.items import ModelResponse
    from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

    from sidclaw.middleware.openai_agents import govern_agents_tool

    calls = []

    @agents.function_tool
    def mail(to: str) -> str:
        """Send mail."""
        calls.append(to)
        return "sent"

    class Scripted(agents.Model):
        turns = 0

        async def get_response(self, *args, **kwargs):
            self.turns += 1
            if self.turns == 1:
                item = ResponseFunctionToolCall(
                    type="function_call", call_id="1", name="mail", arguments='{"to": "x"}'
                )
            else:
                text = ResponseOutputText(type="output_text", text="done", annotations=[])
                item = ResponseOutputMessage(
                    id="m", type="message", role="assistant", status="completed", content=[text]
                )
            return ModelResponse(output=[item], usage=agents.Usage(), response_id=None)

        def stream_response(self, *args, **kwargs):
            raise NotImplementedError

    evaluate = decide(api, decision)
    governed = govern_agents_tool(mail, client=client(**ARGS))
    assert isinstance(governed, agents.FunctionTool)
    agent = agents.Agent(name="a", model=Scripted(), tools=[governed])
    run = agents.Runner.run(agent, "go", run_config=agents.RunConfig(tracing_disabled=True))
    if decision == "allow":
        assert (await run).final_output == "done"
        assert (calls, evaluate.call_count, api["outcome"].call_count) == (["x"], 1, 1)
    else:
        with pytest.raises(Exception) as error:
            await run
        assert isinstance(error.value, ActionDeniedError) or isinstance(error.value.__cause__, ActionDeniedError)
        assert (calls, evaluate.call_count) == ([], 1)
    assert sent(evaluate)["context"]["input"] == {"to": "x"}


# ---- Composio ---------------------------------------------------------------


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_composio_modifiers(api, decision):
    composio = pytest.importorskip("composio")
    from composio.core.models._modifiers import apply_after_execute, apply_before_execute

    from sidclaw.middleware.composio import create_composio_governance_modifiers

    evaluate = decide(api, decision)
    governance = create_composio_governance_modifiers(SidClaw(**ARGS))
    modifiers = [
        composio.before_execute(governance["before_execute"]),
        composio.after_execute(governance["after_execute"]),
    ]
    call = {"tool": "GMAIL_SEND_EMAIL", "toolkit": "GMAIL"}
    if decision == "deny":
        with pytest.raises(ActionDeniedError):
            apply_before_execute(modifiers, arguments={"to": "x"}, **call)
        return
    assert apply_before_execute(modifiers, arguments={"to": "x"}, **call) == {"to": "x"}
    assert apply_after_execute(modifiers, response={"successful": True}, **call) == {"successful": True}
    assert (evaluate.call_count, api["outcome"].call_count) == (1, 1)
