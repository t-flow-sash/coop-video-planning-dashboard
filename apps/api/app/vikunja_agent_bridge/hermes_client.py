"""Hermes profile client for the coop-dialog loopback API."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)


class HermesClientError(RuntimeError):
    pass


class HermesProfileClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> dict[str, object]:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            logger.warning("hermes_request_failed method=%s path=%s", method, path)
            raise HermesClientError("hermes_unavailable") from error
        if not isinstance(body, dict):
            raise HermesClientError("hermes_response_invalid")
        return body

    def capabilities(self) -> dict[str, object]:
        body = self._request("GET", "/v1/capabilities")
        features = body.get("features")
        if not isinstance(features, dict) or features.get("run_submission") is not True:
            raise HermesClientError("capabilities_incomplete")
        return body

    def submit(self, *, session_id: str, admission_key: str, text: str) -> str:
        body = self._request(
            "POST",
            "/v1/runs",
            {"session_id": session_id, "idempotency_key": admission_key, "input": text},
        )
        run_id = body.get("run_id") or body.get("id")
        if not isinstance(run_id, str) or not run_id:
            raise HermesClientError("hermes_run_uncertain")
        return run_id

    def status_of(self, run_id: str) -> dict[str, object]:
        return self._request("GET", f"/v1/runs/{run_id}")

    def resolve_unknown(self, run_id: str, *, admission_id: str, generation: int) -> str:
        body = self._request(
            "POST",
            f"/v1/runs/{run_id}/resolve",
            {"admission_id": admission_id, "execution_generation": generation},
        )
        status = body.get("status")
        if not isinstance(status, str):
            raise HermesClientError("hermes_resolve_uncertain")
        return status
