"""Per-run, loopback-only OpenAI-compatible gateway bridge with RAM-only credentials.

The child receives only ``start()``'s local bearer token. Run this bridge outside
the child's OS sandbox so the upstream API key stays out of the sandboxed process.
No request bodies, response text, headers, or credentials are written to disk.
Only allowlisted numeric request limits and response usage are audited.
"""

from __future__ import annotations

import json
import os
import random
import secrets
import socket
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

_MAX_BODY_BYTES = 32 * 1024 * 1024
_MAX_EVENT_BYTES = 256 * 1024
_RATE_LIMIT_RETRY_SECONDS = 150.0
_RATE_LIMIT_FIRST_DELAY = 2.0
# Public upstream OpenAI-compatible chat completion endpoints and default API key env vars.
_PROVIDERS = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "baseten": ("https://inference.baseten.co/v1", "BASETEN_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
}
_USAGE_COUNTERS = {
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "accepted_prediction_tokens",
    "rejected_prediction_tokens",
    "audio_tokens",
    "text_tokens",
}
_USAGE_DETAILS = {
    "prompt_tokens_details",
    "completion_tokens_details",
    "input_tokens_details",
    "output_tokens_details",
}


class _CredentialError(Exception):
    """A deliberately content-free credential failure."""


def _safe_usage(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    result = {}
    for key in _USAGE_COUNTERS:
        count = value.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            result[key] = count
    for key in _USAGE_DETAILS:
        if isinstance(value.get(key), dict):
            details = {
                name: count
                for name, count in value[key].items()
                if name in _USAGE_COUNTERS
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count >= 0
            }
            if details:
                result[key] = details
    return result or None


class _UsageReader:
    """Bounded SSE observation; only allowlisted numeric usage leaves this object."""

    def __init__(self, streaming: bool):
        self.streaming = streaming
        self.buffer = bytearray()
        self.discarding = False
        self.usage: dict | None = None
        self.done = False
        self.error = False
        self._data: list[bytes] = []
        self._data_size = 0
        self._event_discarded = False

    def _observe(self, data: bytes) -> None:
        if data.strip() == b"[DONE]":
            self.done = True
            return
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            return
        if isinstance(payload, dict):
            self.error = self.error or "error" in payload
            usage = _safe_usage(payload.get("usage"))
            if usage is not None:
                self.usage = usage

    def feed(self, chunk: bytes) -> None:
        if not self.streaming:
            if not self.discarding and len(self.buffer) + len(chunk) <= _MAX_BODY_BYTES:
                self.buffer.extend(chunk)
            else:
                self.discarding = True
                self.buffer.clear()
            return
        # Parse bounded SSE events, including multi-line data and split CRLF.
        pieces = chunk.split(b"\n")
        for index, piece in enumerate(pieces):
            if not self.discarding:
                self.buffer.extend(piece)
            if len(self.buffer) > _MAX_EVENT_BYTES:
                self.discarding = True
                self.buffer.clear()
            if index < len(pieces) - 1:
                line = bytes(self.buffer).rstrip(b"\r")
                if self.discarding:
                    self._event_discarded = True
                elif not line:
                    if not self._event_discarded and self._data:
                        self._observe(b"\n".join(self._data))
                    self._data.clear()
                    self._data_size = 0
                    self._event_discarded = False
                elif line.startswith(b"data:") and not self._event_discarded:
                    data = line[5:].removeprefix(b" ")
                    self._data_size += len(data)
                    if self._data_size > _MAX_EVENT_BYTES:
                        self._event_discarded = True
                        self._data.clear()
                    else:
                        self._data.append(data)
                self.buffer.clear()
                self.discarding = False

    def finish(self) -> None:
        if not self.streaming and not self.discarding:
            self._observe(bytes(self.buffer))
        self.buffer.clear()
        self._data.clear()


class GatewayProxy:
    def __init__(
        self,
        model: str,
        run_id: str,
        *,
        provider: str = "openai",
        base_url: str | None = None,
        api_key_env: str | None = None,
        effort: str = "max",
        log_path: Path | None = None,
    ):
        if provider != "custom" and provider not in _PROVIDERS:
            raise ValueError(f"Gateway provider must be one of {sorted([*_PROVIDERS, 'custom'])}")
        default_url, default_key_env = _PROVIDERS.get(provider, (None, None))
        base_url = base_url or default_url
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("Gateway base_url must be provided for custom providers")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Gateway base_url must be an HTTPS URL without credentials or query")
        if not model or not effort:
            raise ValueError("Gateway model and effort must be explicit")
        self.model = model
        self.provider = provider
        self.upstream_model = model
        if provider == "baseten" and model.startswith("baseten/"):
            self.upstream_model = model.removeprefix("baseten/")
        key_var = api_key_env or default_key_env
        if not isinstance(key_var, str) or not key_var:
            raise ValueError("Gateway api_key_env must name an environment variable")
        self._static_key = os.environ.get(key_var, "").strip() or None
        if self._static_key is None:
            raise ValueError(f"{key_var} is required for {provider} gateway routes")
        self.run_id = run_id
        self.base_url = base_url.rstrip("/")
        self.effort = effort
        self.log_path = Path(log_path) if log_path is not None else None
        self._local_token = secrets.token_urlsafe(32)
        self._log_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = threading.Event()
        self._sockets: set[socket.socket] = set()
        self._responses: set[httpx.Response] = set()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._client: httpx.Client | None = None

    @property
    def handler_class(self) -> type[_GatewayHandler]:
        return _GatewayHandler

    def provenance(self) -> dict:
        """What a run record states about the upstream route. It holds no credential."""
        return {
            "base_url": self.base_url,
            "model": self.model,
            "effort": self.effort,
            "provider": self.provider,
            "authentication": "runtime-only local token; the host's static provider key upstream",
        }

    def start(self) -> dict[str, str]:
        with self._state_lock:
            if self._closed.is_set():
                raise RuntimeError("A closed gateway proxy cannot be restarted")
            if self._server is None:
                self._client = httpx.Client(
                    timeout=httpx.Timeout(None, connect=30, read=None, write=120, pool=30),
                    follow_redirects=False,
                    trust_env=False,
                    verify=True,
                )
                proxy = self

                class Handler(self.handler_class):
                    gateway = proxy

                try:
                    self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                except OSError:
                    self._client.close()
                    self._client = None
                    raise
                self._server.daemon_threads = True
                self._thread = threading.Thread(
                    target=self._server.serve_forever,
                    kwargs={"poll_interval": 0.1},
                    name=f"hardcase-gateway-{self.run_id}",
                    daemon=True,
                )
                self._thread.start()
            return {
                "base_url": f"http://127.0.0.1:{self._server.server_port}/v1",
                "api_key": self._local_token,
            }

    def close(self) -> None:
        with self._state_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            server, client, thread = self._server, self._client, self._thread
            sockets, responses = list(self._sockets), list(self._responses)
        if server is not None:
            server.shutdown()
            server.server_close()
        for connection in sockets:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        for response in responses:
            response.close()
        if client is not None:
            client.close()
        if thread is not None:
            thread.join(timeout=2)
        self._local_token = ""

    def _record(self, event: dict) -> None:
        if self.log_path is None:
            return
        with self._log_lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(event, separators=(",", ":")) + "\n")


class _GatewayHandler(BaseHTTPRequestHandler):
    gateway: GatewayProxy
    protocol_version = "HTTP/1.0"
    server_version = "HardcaseGateway"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)
        with self.gateway._state_lock:
            if self.gateway._closed.is_set():
                self.connection.close()
            else:
                self.gateway._sockets.add(self.connection)

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            with self.gateway._state_lock:
                self.gateway._sockets.discard(self.connection)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str) -> None:
        try:
            self._json(status, {"error": {"message": code, "type": "gateway_error", "code": code}})
        except OSError:
            # A disconnected child must not make the HTTP server print a
            # chained upstream exception, which can contain sensitive details.
            pass

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        authorization = self.headers.get_all("Authorization", [])
        expected = f"Bearer {self.gateway._local_token}".encode()
        if len(authorization) != 1 or not secrets.compare_digest(
            authorization[0].encode("utf-8"), expected
        ):
            self._error(401, "invalid_local_credential")
            return False
        hosts = self.headers.get_all("Host", [])
        port = self.server.server_port
        if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self._error(403, "loopback_host_required")
            return False
        return True

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self._error(404, "route_not_allowed")
            return
        self._json(200, {"object": "list", "data": [{"id": self.gateway.model, "object": "model"}]})

    def do_POST(self) -> None:
        proxy = self.gateway
        request_id = uuid4().hex
        started = time.monotonic()
        event = {
            "type": "gateway.request",
            "timestamp": datetime.now(UTC).isoformat(),
            "run_id": proxy.run_id,
            "request_id": request_id,
            "model": proxy.model,
            "effort": proxy.effort,
            "status": 500,
            "attempts": 0,
            "stream": False,
            "complete": False,
            "usage": None,
            "request_limits": {},
        }
        response: httpx.Response | None = None
        headers_sent = False
        reader: _UsageReader | None = None

        def reject(status: int, code: str) -> None:
            event.update(status=status, error_code=code)
            self._error(status, code)

        try:
            if self.path != "/v1/chat/completions":
                reject(404, "route_not_allowed")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (
                self.headers.get_all("Transfer-Encoding")
                or len(lengths) != 1
                or len(lengths[0]) > 10
                or not lengths[0].isascii()
                or not lengths[0].isdigit()
            ):
                reject(400, "content_length_required")
                return
            length = int(lengths[0])
            if length <= 0 or length > _MAX_BODY_BYTES:
                reject(413, "request_body_too_large")
                return
            body = self.rfile.read(length)
            if len(body) != length:
                reject(400, "incomplete_request_body")
                return
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeError):
                reject(400, "invalid_json")
                return
            if isinstance(payload, dict):
                event["request_limits"] = {
                    key: payload[key]
                    for key in ("max_tokens", "max_completion_tokens")
                    if type(payload.get(key)) is int and payload[key] > 0
                }
            if not isinstance(payload, dict) or payload.get("model") != proxy.model:
                reject(400, "model_not_allowed")
                return
            if payload.get("reasoning_effort", proxy.effort) != proxy.effort or (
                "reasoning" in payload
                and (
                    not isinstance(payload["reasoning"], dict)
                    or payload["reasoning"].get("effort", proxy.effort) != proxy.effort
                )
            ):
                reject(400, "reasoning_effort_not_allowed")
                return
            payload["reasoning_effort"] = proxy.effort
            if not isinstance(payload.get("stream", False), bool):
                reject(400, "invalid_stream_flag")
                return
            event["stream"] = payload.get("stream", False)
            if event["stream"]:
                options = payload.get("stream_options")
                if options is not None and not isinstance(options, dict):
                    reject(400, "invalid_stream_options")
                    return
                payload["stream_options"] = {**(options or {}), "include_usage": True}
            payload["model"] = proxy.upstream_model
            token = proxy._static_key
            delay = _RATE_LIMIT_FIRST_DELAY
            while True:
                event["attempts"] += 1
                if proxy._closed.is_set():
                    reject(503, "gateway_closed")
                    return
                headers = {
                    "Authorization": f"Bearer {token}",
                    "x-request-id": request_id,
                    "Accept-Encoding": "identity",
                }
                request = proxy._client.build_request(
                    "POST", proxy.base_url + "/chat/completions", json=payload, headers=headers
                )
                response = proxy._client.send(request, stream=True)
                if (
                    response.status_code != 429
                    or time.monotonic() - started + delay > _RATE_LIMIT_RETRY_SECONDS
                ):
                    break
                response.close()
                response = None
                event["rate_limited"] = event.get("rate_limited", 0) + 1
                if proxy._closed.wait(random.uniform(delay, delay * 1.5)):
                    reject(503, "gateway_closed")
                    return
                delay = min(delay * 2, 30.0)
            with proxy._state_lock:
                if proxy._closed.is_set():
                    reject(503, "gateway_closed")
                    return
                proxy._responses.add(response)
            event["status"] = response.status_code
            content_type = response.headers.get("content-type", "application/json")
            reader = _UsageReader("text/event-stream" in content_type.lower())
            self.send_response(response.status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            headers_sent = True
            # iter_bytes decodes upstream compression. Deliberately do not copy
            # Content-Encoding/Length or hop-by-hop headers downstream.
            for chunk in response.iter_bytes():
                reader.feed(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
            reader.finish()
            event["complete"] = not reader.error and (not reader.streaming or reader.done)
            if not event["complete"]:
                event["error_code"] = (
                    "upstream_response_error" if reader.error else "upstream_stream_incomplete"
                )
        except _CredentialError:
            reject(502, "gateway_credential_refresh_failed")
        except httpx.HTTPError:
            event["error_code"] = "upstream_connection_failed"
            if not headers_sent:
                reject(502, "upstream_connection_failed")
            elif reader is not None and reader.streaming:
                try:
                    self.wfile.write(
                        b'\n\ndata: {"error":{"message":"upstream_stream_failed",'
                        b'"type":"gateway_error","code":"upstream_stream_failed"}}\n\n'
                    )
                    self.wfile.flush()
                except OSError:
                    pass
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
            proxy._record(event)

    def _unsupported(self) -> None:
        self._error(405, "method_not_allowed")

    do_HEAD = do_OPTIONS = do_PUT = do_PATCH = do_DELETE = do_TRACE = do_CONNECT = _unsupported
