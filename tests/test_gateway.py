import json
import threading
import time

import httpx
import pytest

from hc import gateway

MODEL = "gpt-5.4"
BASETEN_MODEL = "baseten/zai-org/GLM-5.3"
_HTTP_CLIENT = httpx.Client


@pytest.fixture
def make_proxy(monkeypatch, tmp_path):
    proxies = []
    client_options = []
    monkeypatch.setenv("OPENAI_API_KEY", "remote-secret-1")

    def make(handler):
        def client(**kwargs):
            client_options.append(kwargs)
            return _HTTP_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(gateway.httpx, "Client", client)
        log_path = tmp_path / f"gateway-{len(proxies)}.jsonl"
        proxy = gateway.GatewayProxy(MODEL, "test-run", provider="openai", log_path=log_path)
        config = proxy.start()
        proxies.append(proxy)
        local = _HTTP_CLIENT(
            base_url=config["base_url"],
            headers={"Authorization": f"Bearer {config['api_key']}"},
            timeout=2,
            trust_env=False,
        )
        return proxy, local, log_path

    make.client_options = client_options
    yield make
    for proxy in proxies:
        proxy.close()


def records(path, count=1):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if path.exists():
            lines = path.read_text().splitlines()
            if len(lines) >= count:
                return [json.loads(line) for line in lines]
        threading.Event().wait(0.01)
    pytest.fail("Gateway telemetry did not finish")


def test_local_auth_host_and_routes_never_reach_upstream(make_proxy):
    calls = []
    proxy, local, _ = make_proxy(lambda request: calls.append(request))
    with local:
        assert local.get("/models", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert local.post("/nope", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert local.get("/models", headers={"Host": "attacker.example"}).status_code == 403
        response = local.get("/models")
        assert response.status_code == 200
        assert response.json() == {"object": "list", "data": [{"id": MODEL, "object": "model"}]}
        assert not any(name.startswith("access-control-") for name in response.headers)
        assert local.get("/models?override=all").status_code == 404
        assert local.get("/responses").status_code == 404
        assert local.options("/chat/completions").status_code == 405
        assert local.post("/responses", json={"model": MODEL}).status_code == 404
    assert calls == []
    assert proxy.start()["base_url"].startswith("http://127.0.0.1:")


def test_baseten_provider_sends_the_host_key_and_bare_model(monkeypatch, tmp_path):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [], "usage": {"total_tokens": 2}})

    monkeypatch.setattr(
        gateway.httpx,
        "Client",
        lambda **kwargs: _HTTP_CLIENT(transport=httpx.MockTransport(upstream), **kwargs),
    )
    monkeypatch.delenv("BASETEN_API_KEY", raising=False)
    with pytest.raises(ValueError, match="BASETEN_API_KEY"):
        gateway.GatewayProxy(BASETEN_MODEL, "test-run", provider="baseten")
    monkeypatch.setenv("BASETEN_API_KEY", "baseten-secret")
    proxy = gateway.GatewayProxy(
        BASETEN_MODEL, "test-run", provider="baseten", log_path=tmp_path / "gateway.jsonl"
    )
    config = proxy.start()
    try:
        with _HTTP_CLIENT(
            base_url=config["base_url"],
            headers={"Authorization": f"Bearer {config['api_key']}"},
            timeout=2,
            trust_env=False,
        ) as local:
            response = local.post("/chat/completions", json={"model": BASETEN_MODEL})
    finally:
        proxy.close()
    assert response.status_code == 200
    [request] = calls
    assert str(request.url) == "https://inference.baseten.co/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer baseten-secret"
    assert json.loads(request.content)["model"] == "zai-org/GLM-5.3"


def test_rate_limits_are_waited_out_inside_the_gateway_until_the_budget_ends(
    monkeypatch, tmp_path
):
    statuses = [429, 429, 200, 429]
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(statuses[len(calls) - 1], json={"error": "Rate limit exceeded"})

    monkeypatch.setattr(gateway, "_RATE_LIMIT_FIRST_DELAY", 0.01)
    monkeypatch.setattr(
        gateway.httpx,
        "Client",
        lambda **kwargs: _HTTP_CLIENT(transport=httpx.MockTransport(upstream), **kwargs),
    )
    monkeypatch.setenv("BASETEN_API_KEY", "baseten-secret")
    log_path = tmp_path / "gateway.jsonl"
    proxy = gateway.GatewayProxy(BASETEN_MODEL, "test-run", provider="baseten", log_path=log_path)
    config = proxy.start()
    try:
        with _HTTP_CLIENT(
            base_url=config["base_url"],
            headers={"Authorization": f"Bearer {config['api_key']}"},
            timeout=5,
            trust_env=False,
        ) as local:
            recovered = local.post("/chat/completions", json={"model": BASETEN_MODEL})
            monkeypatch.setattr(gateway, "_RATE_LIMIT_RETRY_SECONDS", 0)
            exhausted = local.post("/chat/completions", json={"model": BASETEN_MODEL})
    finally:
        proxy.close()
    assert (recovered.status_code, exhausted.status_code) == (200, 429)
    assert len(calls) == 4
    first, second = records(log_path, count=2)
    assert (first["status"], first["attempts"], first["rate_limited"]) == (200, 3, 2)
    assert (second["status"], second["attempts"]) == (429, 1)


@pytest.mark.parametrize(
    "payload,code",
    [
        ({"model": "other-model"}, "model_not_allowed"),
        ({}, "model_not_allowed"),
        ({"model": MODEL, "reasoning_effort": "high"}, "reasoning_effort_not_allowed"),
        ({"model": MODEL, "reasoning_effort": None}, "reasoning_effort_not_allowed"),
        ({"model": MODEL, "reasoning": {"effort": "low"}}, "reasoning_effort_not_allowed"),
        ({"model": MODEL, "stream": "true"}, "invalid_stream_flag"),
    ],
)
def test_model_and_effort_rejection_never_reaches_upstream(make_proxy, payload, code):
    calls = []
    _, local, log_path = make_proxy(lambda request: calls.append(request))
    with local:
        response = local.post("/chat/completions", json={**payload, "max_tokens": 2048})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    assert calls == []
    assert records(log_path)[0]["error_code"] == code
    assert records(log_path)[0]["request_limits"] == {"max_tokens": 2048}


def test_client_auth_never_goes_upstream_and_usage_is_audited(make_proxy):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "private generated completion"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "private": "must not log",
                    "prompt_tokens_details": {"cached_tokens": 75, "private": "must not log"},
                },
            },
        )

    proxy, local, log_path = make_proxy(upstream)
    with local:
        response = local.post(
            "/chat/completions",
            json={
                "model": MODEL,
                "messages": [{"role": "user", "content": "private prompt"}],
                "max_tokens": 32768,
                "max_completion_tokens": 131072,
                "private_numeric_field": 987654321,
            },
            headers={"Cookie": "client-cookie-secret"},
        )
    assert response.status_code == 200
    [request] = calls
    assert request.headers["authorization"] == "Bearer remote-secret-1"
    assert "cookie" not in request.headers
    assert proxy.start()["api_key"] not in str(request.headers)
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert json.loads(request.content)["reasoning_effort"] == "max"
    event = records(log_path)[0]
    assert event["attempts"] == 1
    assert event["complete"] is True
    assert event["request_limits"] == {"max_tokens": 32768, "max_completion_tokens": 131072}
    assert event["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
        "prompt_tokens_details": {"cached_tokens": 75},
    }
    audit = log_path.read_text()
    for secret in (
        "private",
        "987654321",
        "remote-secret",
        "client-cookie-secret",
        proxy.start()["api_key"],
    ):
        assert secret not in audit
    options = make_proxy.client_options[0]
    assert options["verify"] is True
    assert options["follow_redirects"] is False
    assert options["trust_env"] is False


@pytest.mark.parametrize("status", [401, 403, 500, 307])
def test_no_inference_retry_or_redirect_and_final_status_is_preserved(make_proxy, status):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(
            status, json={"error": "upstream failed"}, headers={"Location": "https://elsewhere/"}
        )

    _, local, log_path = make_proxy(upstream)
    with local:
        response = local.post(
            "/chat/completions", json={"model": MODEL, "max_completion_tokens": 4096}
        )
    assert response.status_code == status
    assert response.json() == {"error": "upstream failed"}
    assert "location" not in response.headers
    assert len(calls) == 1
    assert records(log_path)[0]["status"] == status
    assert records(log_path)[0]["request_limits"] == {"max_completion_tokens": 4096}


@pytest.mark.parametrize(
    "limits,expected",
    [
        ({}, {}),
        ({"max_tokens": 0, "max_completion_tokens": -1}, {}),
        ({"max_tokens": True, "max_completion_tokens": False}, {}),
        ({"max_tokens": "8192", "max_completion_tokens": 2.0}, {}),
        ({"max_tokens": None, "max_completion_tokens": []}, {}),
        ({"max_tokens": 1, "max_completion_tokens": None}, {"max_tokens": 1}),
        ({"max_tokens": {}, "max_completion_tokens": 65536}, {"max_completion_tokens": 65536}),
    ],
)
def test_request_limits_record_only_submitted_positive_integers_without_changing_payload(
    make_proxy, limits, expected
):
    def upstream(request):
        payload = json.loads(request.content)
        assert all(payload[key] == value for key, value in limits.items())
        return httpx.Response(200, json={"usage": {"completion_tokens": 7}})

    _, local, log_path = make_proxy(upstream)
    with local:
        response = local.post("/chat/completions", json={"model": MODEL, **limits})
    assert response.status_code == 200
    event = records(log_path)[0]
    assert event["request_limits"] == expected
    assert event["usage"] == {"completion_tokens": 7}
    assert event["complete"] is True


def test_sse_forwards_before_finish_and_captures_only_final_numeric_usage(make_proxy):
    release = threading.Event()
    initial = b'data: {"choices":[{"delta":{"content":"private response text"}}]}\n\n'

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield initial
            assert release.wait(2), "Downstream did not receive initial SSE chunk promptly"
            yield b'data: {"usage":{"prompt_tokens":99,"completion_tokens":8,\r'
            yield b'\ndata: "completion_tokens_details":{"reasoning_tokens":7,"secret":"hidden"}},\n'
            yield b'data: "private":"hidden"}\n\ndata: [DO'
            yield b"NE]\n\n"

    def upstream(request):
        payload = json.loads(request.content)
        assert payload["stream_options"] == {"include_usage": True}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

    _, local, log_path = make_proxy(upstream)
    try:
        with (
            local,
            local.stream(
                "POST",
                "/chat/completions",
                json={"model": MODEL, "stream": True, "max_completion_tokens": 131072},
            ) as response,
        ):
            iterator = response.iter_raw()
            assert next(iterator) == initial
            assert not release.is_set()
            assert not log_path.exists()
            release.set()
            remainder = b"".join(iterator)
            assert b"[DONE]" in remainder
            assert "content-length" not in response.headers
            assert "content-encoding" not in response.headers
    finally:
        release.set()
    event = records(log_path)[0]
    assert event["complete"] is True
    assert event["request_limits"] == {"max_completion_tokens": 131072}
    assert event["usage"] == {
        "prompt_tokens": 99,
        "completion_tokens": 8,
        "completion_tokens_details": {"reasoning_tokens": 7},
    }
    assert "private" not in log_path.read_text()
    assert "hidden" not in log_path.read_text()


def test_upstream_stream_failure_is_not_retried_or_reported_complete(make_proxy):
    calls = []

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[]}\n\n'
            raise httpx.ReadError("sensitive upstream debug text")

    def upstream(request):
        calls.append(request)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=BrokenStream()
        )

    _, local, log_path = make_proxy(upstream)
    with local:
        response = local.post(
            "/chat/completions", json={"model": MODEL, "stream": True, "max_tokens": 65536}
        )
    assert response.status_code == 200
    assert "upstream_stream_failed" in response.text
    assert "sensitive" not in response.text
    assert len(calls) == 1
    event = records(log_path)[0]
    assert event["complete"] is False
    assert event["request_limits"] == {"max_tokens": 65536}
    assert event["error_code"] == "upstream_connection_failed"
    assert "sensitive" not in log_path.read_text()


def test_partial_sse_frame_does_not_swallow_proxy_error(make_proxy):
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":['
            raise httpx.ReadError("private upstream exception")

    _, local, log_path = make_proxy(
        lambda request: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=BrokenStream()
        )
    )
    with local:
        response = local.post("/chat/completions", json={"model": MODEL, "stream": True})
    error_events = [
        event for event in response.text.split("\n\n") if event.startswith('data: {"error":')
    ]
    assert len(error_events) == 1
    assert json.loads(error_events[0][6:])["error"]["code"] == "upstream_stream_failed"
    assert records(log_path)[0]["complete"] is False


def test_upstream_error_with_disconnected_client_never_prints_exception(
    make_proxy, monkeypatch, capsys
):
    def upstream(request):
        raise httpx.ReadError("private-remote-credential-in-exception")

    _, local, log_path = make_proxy(upstream)
    original_json = gateway._GatewayHandler._json

    def disconnected_error_response(self, status, payload):
        if status == 502:
            raise BrokenPipeError("downstream already closed")
        return original_json(self, status, payload)

    monkeypatch.setattr(gateway._GatewayHandler, "_json", disconnected_error_response)
    with local, pytest.raises(httpx.RemoteProtocolError):
        local.post("/chat/completions", json={"model": MODEL})
    assert records(log_path)[0]["error_code"] == "upstream_connection_failed"
    assert "private-remote-credential-in-exception" not in capsys.readouterr().err


def test_large_json_completion_retains_usage_without_logging_content(make_proxy):
    completion = "private-generated-code" * 16000

    def upstream(request):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": completion}}], "usage": {"total_tokens": 99}},
        )

    _, local, log_path = make_proxy(upstream)
    with local:
        response = local.post("/chat/completions", json={"model": MODEL})
    assert response.json()["choices"][0]["message"]["content"] == completion
    assert records(log_path)[0]["usage"] == {"total_tokens": 99}
    assert "private-generated-code" not in log_path.read_text()


def test_proxy_close_revokes_listener_and_is_idempotent(make_proxy):
    proxy, local, _ = make_proxy(lambda request: httpx.Response(200, json={}))
    proxy.close()
    proxy.close()
    with local, pytest.raises(httpx.ConnectError):
        local.get("/models")
    assert proxy._local_token == ""
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        proxy.start()


@pytest.mark.parametrize(
    "url", ["http://gateway.example/v1", "https://user:secret@host/v1", "https://host/v1?token=x"]
)
def test_upstream_url_requires_tls_and_no_embedded_credentials(monkeypatch, url):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    with pytest.raises(ValueError, match="HTTPS URL"):
        gateway.GatewayProxy(MODEL, "run", base_url=url)


def test_run_record_names_the_route_that_was_used(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
    openai_prov = gateway.GatewayProxy(MODEL, "test-run", provider="openai").provenance()
    assert openai_prov["base_url"] == "https://api.openai.com/v1"
    assert openai_prov["provider"] == "openai"
    assert "openai-secret" not in json.dumps(openai_prov)
    monkeypatch.setenv("BASETEN_API_KEY", "baseten-secret")
    direct = gateway.GatewayProxy(BASETEN_MODEL, "test-run", provider="baseten").provenance()
    assert direct["base_url"] == "https://inference.baseten.co/v1"
    assert direct["provider"] == "baseten"
    assert "baseten-secret" not in json.dumps(direct)
