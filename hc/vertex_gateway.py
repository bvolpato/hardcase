"""Per-run, loopback-only bridge from agy's Gemini API mode to one Vertex AI project.

agy accepts custom models only in Gemini API mode, and that mode cannot authenticate to Vertex AI.
This bridge runs outside the agy sandbox. It holds the Application Default Credentials in memory,
pins every request to the run's model and effort, and audits numeric usage in the same format as
``GatewayProxy``. No request bodies, response text, headers, or credentials are written to disk.
"""

from __future__ import annotations

import json
import random
import re
import secrets
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

from .gateway import _MAX_BODY_BYTES, GatewayProxy, _CredentialError, _GatewayHandler, _UsageReader

_UPSTREAM = "https://aiplatform.googleapis.com"
_ROUTE = re.compile(
    r"/v1(?:beta|alpha)?/models/[^/:]+:(generateContent|streamGenerateContent|countTokens)"
)
# Preview capacity is shared, so the bridge waits here instead of returning the error to agy. After
# this limit, agy receives the error. How agy handles that error has not been tested.
_RETRY_STATUSES = {429, 500, 503}
_RETRY_SECONDS = 900.0
_RETRY_FIRST_DELAY = 2.0
_RETRY_MAX_DELAY = 60.0
_TOKEN_SECONDS = 1800.0
_THINKING_LEVELS = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "max": "MAX"}


class _AdcTokens:
    """Application Default Credentials access tokens, renewed and held only in memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires = 0.0

    def get(self, rejected: str | None = None) -> str:
        with self._lock:
            if self._token and self._token != rejected and time.monotonic() < self._expires:
                return self._token
            self._token = None
            try:
                result = subprocess.run(
                    ["gcloud", "auth", "application-default", "print-access-token"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except (OSError, subprocess.SubprocessError, UnicodeError):
                raise _CredentialError("ADC credential refresh failed") from None
            token = result.stdout.strip()
            if not token or len(token) > 32 * 1024 or any(char.isspace() for char in token):
                raise _CredentialError("ADC credential refresh returned an invalid token")
            self._token = token
            self._expires = time.monotonic() + _TOKEN_SECONDS
            return token

    def clear(self) -> None:
        with self._lock:
            self._token = None
            self._expires = 0.0


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def openai_usage(metadata: object) -> dict | None:
    """Gemini usage in the counters that gateway accounting reads.

    candidatesTokenCount excludes thoughts, while completion_tokens includes reasoning.
    Implicit caching has no separate write charge, so cache writes are zero.
    """
    if not isinstance(metadata, dict) or "promptTokenCount" not in metadata:
        return None
    thoughts = _count(metadata.get("thoughtsTokenCount"))
    return {
        "prompt_tokens": _count(metadata["promptTokenCount"])
        + _count(metadata.get("toolUsePromptTokenCount")),
        "completion_tokens": _count(metadata.get("candidatesTokenCount")) + thoughts,
        "total_tokens": _count(metadata.get("totalTokenCount")),
        "cache_creation_input_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": _count(metadata.get("cachedContentTokenCount"))},
        "completion_tokens_details": {"reasoning_tokens": thoughts},
    }


class _VertexUsageReader(_UsageReader):
    """Bounded observation of Gemini responses. Only numeric usage leaves this object."""

    def _observe(self, data: bytes) -> None:
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            return
        for item in payload if isinstance(payload, list) else [payload]:
            if not isinstance(item, dict):
                continue
            self.error = self.error or "error" in item
            usage = openai_usage(item.get("usageMetadata"))
            if usage is not None:
                self.usage = usage
            candidates = item.get("candidates")
            if isinstance(candidates, list) and any(
                isinstance(candidate, dict) and candidate.get("finishReason")
                for candidate in candidates
            ):
                self.done = True


def pin_thinking(body: dict, effort: str) -> None:
    """Replace agy's thinking budget with the level the run requested."""
    config = body.get("generationConfig")
    if config is None:
        config = body["generationConfig"] = {}
    if not isinstance(config, dict):
        raise ValueError("generationConfig must be an object")
    thinking = config.get("thinkingConfig")
    if thinking is None:
        thinking = config["thinkingConfig"] = {}
    if not isinstance(thinking, dict):
        raise ValueError("thinkingConfig must be an object")
    thinking.pop("thinkingBudget", None)
    thinking["thinkingLevel"] = _THINKING_LEVELS[effort]


class VertexGateway(GatewayProxy):
    def __init__(self, model: str, run_id: str, *, project: str, effort: str, log_path: Path):
        if not model.startswith("google/") or len(model) == len("google/"):
            raise ValueError("Vertex AI routes must name a google/<model> model")
        if effort not in _THINKING_LEVELS:
            raise ValueError(f"Vertex AI routes support effort {sorted(_THINKING_LEVELS)}")
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
            raise ValueError("options.vertex_project must be a Google Cloud project ID")
        self.model = model
        self.upstream_model = model.removeprefix("google/")
        self.project = project
        self.run_id = run_id
        self.effort = effort
        self.log_path = Path(log_path)
        self.base_url = _UPSTREAM
        self.provider = "vertex-ai"
        self._static_key = None
        self._tokens = _AdcTokens()
        self._local_token = secrets.token_urlsafe(32)
        self._log_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = threading.Event()
        self._sockets = set()
        self._responses = set()
        self._server = None
        self._thread = None
        self._client = None

    @property
    def handler_class(self) -> type[_GatewayHandler]:
        return _VertexHandler

    def provenance(self) -> dict:
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "project": self.project,
            "model": self.model,
            "upstream_model": self.upstream_model,
            "effort": self.effort,
            "thinking_level": _THINKING_LEVELS[self.effort],
            "helper_models": "pinned_to_requested_model",
            "authentication": "runtime-only local key; server-renewed Application Default Credentials",
        }

    def start(self) -> dict[str, str]:
        connection = super().start()
        return {**connection, "base_url": connection["base_url"].removesuffix("/v1")}


class _VertexHandler(_GatewayHandler):
    gateway: VertexGateway

    def parse_request(self) -> bool:
        # The parent checks an OpenAI bearer token, which agy's Gemini client does not send.
        if not super(_GatewayHandler, self).parse_request():
            return False
        keys = self.headers.get_all("x-goog-api-key", []) or parse_qs(
            urlsplit(self.path).query
        ).get("key", [])
        expected = self.gateway._local_token.encode()
        if len(keys) != 1 or not secrets.compare_digest(keys[0].encode("utf-8"), expected):
            self._error(401, "invalid_local_credential")
            return False
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self._error(403, "loopback_host_required")
            return False
        return True

    def do_GET(self) -> None:
        self._error(404, "route_not_allowed")

    def do_POST(self) -> None:
        proxy = self.gateway
        request_id = uuid4().hex
        started = time.monotonic()
        parts = urlsplit(self.path)
        route = _ROUTE.fullmatch(parts.path)
        requested = parts.path.rsplit("/", 1)[-1].split(":", 1)[0] if route else None
        event = {
            "type": "gateway.request",
            "timestamp": datetime.now(UTC).isoformat(),
            "run_id": proxy.run_id,
            "request_id": request_id,
            "model": proxy.model,
            "effort": proxy.effort,
            "requested_model": requested,
            "method": route[1] if route else None,
            "status": 500,
            "attempts": 0,
            "stream": bool(route) and route[1] == "streamGenerateContent",
            "complete": False,
            "usage": None,
        }
        response: httpx.Response | None = None
        reader: _VertexUsageReader | None = None

        def reject(status: int, code: str) -> None:
            event.update(status=status, error_code=code)
            self._error(status, code)

        try:
            if route is None:
                reject(404, "route_not_allowed")
                return
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or len(length) > 10:
                reject(400, "content_length_required")
                return
            if not 0 < int(length) <= _MAX_BODY_BYTES:
                reject(413, "request_body_too_large")
                return
            try:
                body = json.loads(self.rfile.read(int(length)))
                if not isinstance(body, dict):
                    raise ValueError("request body must be an object")
                if route[1] != "countTokens":
                    pin_thinking(body, proxy.effort)
            except (ValueError, UnicodeError):
                reject(400, "invalid_json")
                return
            query = "?alt=sse" if parse_qs(parts.query).get("alt") == ["sse"] else ""
            url = (
                f"{proxy.base_url}/v1/projects/{proxy.project}/locations/global/publishers/google/"
                f"models/{proxy.upstream_model}:{route[1]}{query}"
            )
            token = proxy._tokens.get()
            delay = _RETRY_FIRST_DELAY
            while True:
                if proxy._closed.is_set():
                    reject(503, "gateway_closed")
                    return
                event["attempts"] += 1
                request = proxy._client.build_request(
                    "POST",
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                )
                response = proxy._client.send(request, stream=True)
                if response.status_code == 401 and event["attempts"] == 1:
                    response.close()
                    response = None
                    token = proxy._tokens.get(rejected=token)
                    continue
                if (
                    response.status_code not in _RETRY_STATUSES
                    or time.monotonic() - started + delay > _RETRY_SECONDS
                ):
                    break
                event[f"retried_{response.status_code}"] = (
                    event.get(f"retried_{response.status_code}", 0) + 1
                )
                response.close()
                response = None
                if proxy._closed.wait(random.uniform(delay, delay * 1.5)):
                    reject(503, "gateway_closed")
                    return
                delay = min(delay * 2, _RETRY_MAX_DELAY)
            with proxy._state_lock:
                if proxy._closed.is_set():
                    reject(503, "gateway_closed")
                    return
                proxy._responses.add(response)
            event["status"] = response.status_code
            content_type = response.headers.get("content-type", "application/json")
            reader = _VertexUsageReader("text/event-stream" in content_type.lower())
            self.send_response(response.status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in response.iter_bytes():
                reader.feed(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
            reader.finish()
            event["complete"] = (
                200 <= response.status_code < 300
                and not reader.error
                and (route[1] == "countTokens" or reader.done)
            )
            if not event["complete"]:
                event["error_code"] = (
                    "upstream_response_error" if reader.error else "upstream_stream_incomplete"
                )
        except _CredentialError:
            reject(502, "gateway_credential_refresh_failed")
        except httpx.HTTPError:
            event["error_code"] = "upstream_connection_failed"
            if reader is None:
                reject(502, "upstream_connection_failed")
        except OSError:
            event["error_code"] = "client_connection_closed"
        finally:
            if reader is not None:
                reader.finish()
                event["usage"] = reader.usage
            if response is not None:
                response.close()
                with proxy._state_lock:
                    proxy._responses.discard(response)
            event["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
            # countTokens does no inference, and accounting would read it as missing usage.
            if event["method"] != "countTokens" or event.get("error_code"):
                proxy._record(event)
