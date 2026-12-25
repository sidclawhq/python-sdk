# Changelog

## 0.3.2 (2026-12-25)

Fixed:
- Claude Agent SDK: `govern_claude_agent_tool` and its variants work with tools made by `claude_agent_sdk.tool`. They return a governed copy for `create_sdk_mcp_server`. Before, the wrapper had no `handler`.
- Google ADK: tool objects such as `FunctionTool` and `BaseTool` subclasses work, as do async and streaming functions. ADK's `ToolContext` is no longer sent as part of the policy context.
- Both raise `TypeError` for objects they cannot govern.
- Composio: documented how to use the governance modifiers, and that Composio cannot call the async ones.

Added:
- `govern_agents_tool` for `FunctionTool` from the OpenAI Agents SDK.

## 0.3.1 (2026-12-25)

Fixed:
- `govern_tool` and `govern_tools` for LangChain raised `ValueError: "StructuredTool" object has no field "invoke"` on every real LangChain tool. They now work with langchain-core 0.2, 0.3 and 1.x.
- `run` and `arun` on a governed LangChain tool are evaluated too, not only `invoke` and `ainvoke`. Each call is evaluated once.
- Sync-only LangChain tools can be called with `ainvoke` and `AsyncSidClaw`.
- **Security:** CrewAI tools made with the `@tool` decorator skipped governance when called with `run` or `arun`, and class-based tools skipped it when they had an async `_arun`. Every path is now evaluated once.
- Using the wrong client type raises `TypeError` instead of an `assert`, which `python -O` removes.

## 0.2.0 (2026-04-17)

Telemetry + cost attribution parity with `@sidclaw/sdk@0.1.11`.

Added:
- `record_telemetry(trace_id, params)` method on `SidClaw` and `AsyncSidClaw` — PATCH `/api/v1/traces/:id/telemetry`. Token usage and cost are accumulated server-side; outcome_summary and model are set-once (first write wins).
- `RecordTelemetryParams` TypedDict with `tokens_in`, `tokens_out`, `tokens_cache_read`, `model`, `cost_estimate`, `outcome_summary` (all optional).
- Extended `RecordOutcomeParams` with eight optional fields: `outcome_summary`, `error_classification`, `exit_code`, `tokens_in`, `tokens_out`, `tokens_cache_read`, `model`, `cost_estimate`.
- `ErrorClassification` literal type: `'timeout' | 'permission' | 'not_found' | 'runtime'`.
- New module `sidclaw.cost` — `MODEL_PRICING` table for 13 models (Claude 4.x, GPT-4o, Gemini), `estimate_cost(model, tokens_in, tokens_out, tokens_cache_read)`, `register_model_pricing(model, pricing)` for user overrides.

No breaking changes — all new fields are optional.

## 0.1.0 (2026-03-23)

- Initial release
- Sync and async clients (`SidClaw`, `AsyncSidClaw`)
- Policy evaluation, approval polling, outcome recording
- Framework integrations: LangChain, CrewAI, OpenAI Agents, Pydantic AI
- MCP governance proxy with CLI (`sidclaw-mcp-proxy`)
- Webhook signature verification
- Typed errors: `ActionDeniedError`, `ApprovalTimeoutError`, `ApprovalExpiredError`, `RateLimitError`
