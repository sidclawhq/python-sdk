from __future__ import annotations

import math
import time
from typing import Any
from urllib.parse import quote

import anyio
import httpx

from ._base_client import BaseClient
from ._constants import DEFAULT_BASE_URL, DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT
from ._errors import ApprovalExpiredError, ApprovalTimeoutError, SidClawError
from ._types import (
    ApprovalStatusResponse,
    EvaluateParams,
    EvaluateResponse,
    RecordOutcomeParams,
    RecordTelemetryParams,
    WaitForApprovalOptions,
)


def _claim_trace(data: dict[str, Any], approval_id: str, options: WaitForApprovalOptions) -> str:
    trace = options.get("trace_id", data.get("trace_id"))
    if not isinstance(trace, str) or not trace or data.get("id") != approval_id or data.get("trace_id") != trace:
        raise SidClawError("Approval does not match the evaluated action")
    return trace


def _claimed_response(
    data: dict[str, Any], claim: httpx.Response, trace: str, approval_id: str
) -> ApprovalStatusResponse:
    receipt = claim.json()
    if (
        claim.status_code != 200
        or receipt.get("claimed") is not True
        or receipt.get("id") != approval_id
        or receipt.get("trace_id") != trace
        or receipt.get("status") != "approved"
    ):
        raise SidClawError("SidClaw did not confirm the execution claim")
    return ApprovalStatusResponse.model_validate({**data, "status": "approved", "claimed": True})


class SidClaw(BaseClient):
    """Synchronous SidClaw client."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        agent_id: str,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            agent_id=agent_id,
            max_retries=max_retries,
            timeout=timeout,
        )
        self._http = httpx.Client(
            base_url=self.base_url,
            headers=self._build_headers(),
            timeout=self.timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SidClaw:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None) -> httpx.Response:
        last_response: httpx.Response | None = None
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._http.request(method, path, json=json)
                if response.is_success:
                    return response
                last_response = response
                if not self._should_retry(response.status_code, attempt):
                    self._handle_error_response(response)
                last_error = Exception(f"HTTP {response.status_code}")
            except (httpx.ConnectError, httpx.ReadTimeout) as e:
                last_error = e
                if attempt >= self.max_retries:
                    raise
            except Exception:
                raise

            delay = self._get_retry_delay(attempt, last_response)
            time.sleep(delay)

        if last_response is not None:
            self._handle_error_response(last_response)
        raise last_error or Exception("Request failed after retries")

    def evaluate(self, params: EvaluateParams) -> EvaluateResponse:
        """Evaluate an action against the policy engine."""
        body: dict[str, Any] = {**params, "agent_id": self.agent_id}
        response = self._request("POST", "/api/v1/evaluate", json=body)
        return EvaluateResponse.model_validate(response.json())

    def wait_for_approval(
        self,
        approval_request_id: str,
        options: WaitForApprovalOptions | None = None,
    ) -> ApprovalStatusResponse:
        """Poll and claim execution once. Never retry an uncertain claim."""
        opts = options or {}
        timeout = opts.get("timeout", 300)
        poll_interval = opts.get("poll_interval", 2)
        if not approval_request_id or not math.isfinite(timeout) or timeout <= 0:
            raise SidClawError("Invalid approval request or timeout")
        path = f"/api/v1/approvals/{quote(approval_request_id, safe='')}"
        start = time.monotonic()

        while True:
            elapsed = time.monotonic() - start
            if elapsed >= timeout:
                raise ApprovalTimeoutError(approval_request_id, "unknown", timeout)

            response = self._request("GET", f"{path}/status")
            data = response.json()
            if data.get("status") == "ready_to_claim":
                trace = _claim_trace(data, approval_request_id, opts)
                remaining = timeout - (time.monotonic() - start)
                if remaining <= 0:
                    raise ApprovalTimeoutError(approval_request_id, trace, timeout)
                # Send once, outside the retrying request helper.
                claim = self._http.post(
                    f"{path}/claim",
                    json={"agent_id": self.agent_id, "trace_id": trace},
                    timeout=min(remaining, self.timeout),
                )
                if not claim.is_success:
                    self._handle_error_response(claim)
                if time.monotonic() - start >= timeout:
                    raise ApprovalTimeoutError(approval_request_id, trace, timeout)
                return _claimed_response(data, claim, trace, approval_request_id)

            status = ApprovalStatusResponse.model_validate(data)
            if status.status == "approved":
                raise SidClawError("Unexpected legacy approval without an execution claim")
            if status.status == "denied":
                return status
            if status.status == "expired":
                raise ApprovalExpiredError(approval_request_id, "unknown")

            time.sleep(poll_interval)

    def record_outcome(self, trace_id: str, params: RecordOutcomeParams) -> None:
        """Record the outcome of an action after execution."""
        self._request("POST", f"/api/v1/traces/{trace_id}/outcome", json=dict(params))

    def record_telemetry(self, trace_id: str, params: RecordTelemetryParams) -> None:
        """Attach token usage or cost data to a trace AFTER its outcome has been
        recorded. Used for late-arriving LLM telemetry (e.g. from a Stop hook).
        """
        self._request("PATCH", f"/api/v1/traces/{trace_id}/telemetry", json=dict(params))


class AsyncSidClaw(BaseClient):
    """Asynchronous SidClaw client."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        agent_id: str,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            agent_id=agent_id,
            max_retries=max_retries,
            timeout=timeout,
        )
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._build_headers(),
            timeout=self.timeout,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncSidClaw:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None) -> httpx.Response:
        last_response: httpx.Response | None = None
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._http.request(method, path, json=json)
                if response.is_success:
                    return response
                last_response = response
                if not self._should_retry(response.status_code, attempt):
                    self._handle_error_response(response)
                last_error = Exception(f"HTTP {response.status_code}")
            except (httpx.ConnectError, httpx.ReadTimeout) as e:
                last_error = e
                if attempt >= self.max_retries:
                    raise
            except Exception:
                raise

            delay = self._get_retry_delay(attempt, last_response)
            await anyio.sleep(delay)

        if last_response is not None:
            self._handle_error_response(last_response)
        raise last_error or Exception("Request failed after retries")

    async def evaluate(self, params: EvaluateParams) -> EvaluateResponse:
        """Evaluate an action against the policy engine."""
        body: dict[str, Any] = {**params, "agent_id": self.agent_id}
        response = await self._request("POST", "/api/v1/evaluate", json=body)
        return EvaluateResponse.model_validate(response.json())

    async def wait_for_approval(
        self,
        approval_request_id: str,
        options: WaitForApprovalOptions | None = None,
    ) -> ApprovalStatusResponse:
        """Poll and claim execution once. Never retry an uncertain claim."""
        opts = options or {}
        timeout = opts.get("timeout", 300)
        poll_interval = opts.get("poll_interval", 2)
        if not approval_request_id or not math.isfinite(timeout) or timeout <= 0:
            raise SidClawError("Invalid approval request or timeout")
        path = f"/api/v1/approvals/{quote(approval_request_id, safe='')}"
        start = time.monotonic()

        while True:
            elapsed = time.monotonic() - start
            if elapsed >= timeout:
                raise ApprovalTimeoutError(approval_request_id, "unknown", timeout)

            response = await self._request("GET", f"{path}/status")
            data = response.json()
            if data.get("status") == "ready_to_claim":
                trace = _claim_trace(data, approval_request_id, opts)
                remaining = timeout - (time.monotonic() - start)
                if remaining <= 0:
                    raise ApprovalTimeoutError(approval_request_id, trace, timeout)
                # Send once, outside the retrying request helper.
                claim = await self._http.post(
                    f"{path}/claim",
                    json={"agent_id": self.agent_id, "trace_id": trace},
                    timeout=min(remaining, self.timeout),
                )
                if not claim.is_success:
                    self._handle_error_response(claim)
                if time.monotonic() - start >= timeout:
                    raise ApprovalTimeoutError(approval_request_id, trace, timeout)
                return _claimed_response(data, claim, trace, approval_request_id)

            status = ApprovalStatusResponse.model_validate(data)
            if status.status == "approved":
                raise SidClawError("Unexpected legacy approval without an execution claim")
            if status.status == "denied":
                return status
            if status.status == "expired":
                raise ApprovalExpiredError(approval_request_id, "unknown")

            await anyio.sleep(poll_interval)

    async def record_outcome(self, trace_id: str, params: RecordOutcomeParams) -> None:
        """Record the outcome of an action after execution."""
        await self._request("POST", f"/api/v1/traces/{trace_id}/outcome", json=dict(params))

    async def record_telemetry(self, trace_id: str, params: RecordTelemetryParams) -> None:
        """Attach token usage or cost data to a trace AFTER its outcome has been
        recorded. Used for late-arriving LLM telemetry (e.g. from a Stop hook).
        """
        await self._request("PATCH", f"/api/v1/traces/{trace_id}/telemetry", json=dict(params))
