import json

import httpx
import pytest

from hc import accounting, gateway, vertex_gateway

MODEL = "google/gemini-4-carbon"
_HTTP_CLIENT = httpx.Client
USAGE = {
    "promptTokenCount": 100,
    "candidatesTokenCount": 3,
    "thoughtsTokenCount": 7,
    "cachedContentTokenCount": 40,
    "totalTokenCount": 110,
}


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    bridges = []
    monkeypatch.setattr(vertex_gateway._AdcTokens, "get", lambda self, rejected=None: "adc-secret")
    monkeypatch.setattr(vertex_gateway, "_RETRY_FIRST_DELAY", 0.01)

    def make(handler, effort="high"):
        monkeypatch.setattr(
            gateway.httpx,
            "Client",
            lambda **kwargs: _HTTP_CLIENT(transport=httpx.MockTransport(handler), **kwargs),
        )
        log_path = tmp_path / "gateway-usage.jsonl"
        proxy = vertex_gateway.VertexGateway(
            MODEL, "test-run", project="my-project", effort=effort, log_path=log_path
        )
        config = proxy.start()
        bridges.append(proxy)
        local = _HTTP_CLIENT(
            base_url=config["base_url"],
            headers={"x-goog-api-key": config["api_key"]},
            timeout=5,
            trust_env=False,
        )
        return local, log_path

    yield make
    for proxy in bridges:
        proxy.close()


def _sse(*payloads):
    return "".join(f"data: {json.dumps(payload)}\n\n" for payload in payloads)


def _success(request):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=_sse(
            {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]},
            {"candidates": [{"finishReason": "STOP"}], "usageMetadata": USAGE},
        ),
    )


BODY = {
    "contents": [],
    "generationConfig": {"thinkingConfig": {"thinkingBudget": 8192, "includeThoughts": True}},
}


def test_every_request_is_pinned_to_the_project_model_and_effort(bridge):
    seen = []

    def handler(request):
        seen.append(request)
        return _success(request)

    local, log_path = bridge(handler)
    for name in ("gemini-4-carbon", "gemini-3.1-flash-lite-preview"):
        response = local.post(f"/v1beta/models/{name}:streamGenerateContent?alt=sse", json=BODY)
        assert response.status_code == 200
    for request in seen:
        assert request.url.path == (
            "/v1/projects/my-project/locations/global/publishers/google/models/"
            "gemini-4-carbon:streamGenerateContent"
        )
        assert request.headers["authorization"] == "Bearer adc-secret"
        thinking = json.loads(request.content)["generationConfig"]["thinkingConfig"]
        assert thinking == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [row["requested_model"] for row in rows] == [
        "gemini-4-carbon",
        "gemini-3.1-flash-lite-preview",
    ]
    assert "adc-secret" not in log_path.read_text()


def test_usage_audit_matches_gateway_accounting(bridge, tmp_path):
    local, log_path = bridge(_success)
    local.post("/v1beta/models/x:streamGenerateContent?alt=sse", json=BODY)
    row = json.loads(log_path.read_text())
    assert row["complete"] is True
    usage = accounting._gateway_usage(row)
    assert usage["input_tokens"] == 100
    assert usage["cached_input_tokens"] == 40
    assert usage["uncached_input_tokens"] == 60
    # Thoughts are billed as output, and Gemini reports them outside candidatesTokenCount.
    assert usage["output_tokens"] == 10
    assert usage["reasoning_tokens"] == 7
    assert usage["complete"] is True


def test_capacity_errors_wait_inside_the_bridge(bridge):
    responses = [httpx.Response(429, json={"error": {"code": 429}}), None]

    def handler(request):
        return responses.pop(0) or _success(request)

    local, log_path = bridge(handler)
    response = local.post("/v1beta/models/x:streamGenerateContent?alt=sse", json=BODY)
    assert response.status_code == 200
    row = json.loads(log_path.read_text())
    assert row["attempts"] == 2
    assert row["retried_429"] == 1
    assert row["complete"] is True


def test_an_unfinished_stream_is_not_complete(bridge):
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse({"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}),
        )

    local, log_path = bridge(handler)
    local.post("/v1beta/models/x:streamGenerateContent?alt=sse", json=BODY)
    row = json.loads(log_path.read_text())
    assert row["complete"] is False
    assert row["error_code"] == "upstream_stream_incomplete"


@pytest.mark.parametrize(
    ("path", "status"),
    [("/v1beta/models/x:embedContent", 404), ("/v1/projects/p/models/x:generateContent", 404)],
)
def test_other_routes_are_rejected(bridge, path, status):
    local, _ = bridge(_success)
    assert local.post(path, json=BODY).status_code == status


def test_the_local_key_is_required(bridge):
    local, _ = bridge(_success)
    local.headers["x-goog-api-key"] = "wrong"
    assert local.post("/v1beta/models/x:generateContent", json=BODY).status_code == 401
