"""Free-use limits on requests that spend the server's own API keys (api/quota.py)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from wittgenstein.api.app import app
from wittgenstein.api.quota import quota

REQ = {
    "query": "What is the maximum daily dose of metformin extended-release?",
    "candidates": [{"id": "a", "text": "The maximum is 2,000 mg once daily with the evening meal."}],
    "answer": "The maximum is 2,000 mg once daily with the evening meal. [1]",
}
REMOTE = {"X-Forwarded-For": "203.0.113.7"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    for k in ("WITTGENSTEIN_API_KEYS", "WITTGENSTEIN_FREE_PER_DAY", "WITTGENSTEIN_SERVER_PER_DAY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    quota.reset()
    return TestClient(app)


def _server_pays(monkeypatch: pytest.MonkeyPatch) -> None:
    # Count as if meaning checks ran on the server's TypeSafe key, without calling it.
    monkeypatch.setattr("wittgenstein.api.quota.server_nli_paid", lambda: True)


def test_no_limit_when_no_server_key_is_spent(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITTGENSTEIN_FREE_PER_DAY", "1")
    for _ in range(3):
        assert client.post("/v1/check", json=REQ, headers=REMOTE).status_code == 200


def test_per_caller_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _server_pays(monkeypatch)
    monkeypatch.setenv("WITTGENSTEIN_FREE_PER_DAY", "2")
    assert client.post("/v1/check", json=REQ, headers=REMOTE).status_code == 200
    assert client.post("/v1/check", json=REQ, headers=REMOTE).status_code == 200
    r = client.post("/v1/check", json=REQ, headers=REMOTE)
    assert r.status_code == 429 and "pip install wittgenstein-rag" in r.json()["detail"]
    # Another caller still has their own allowance; this machine is never limited.
    assert client.post("/v1/check", json=REQ, headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 200
    assert client.post("/v1/check", json=REQ).status_code == 200


def test_batch_counts_each_item(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _server_pays(monkeypatch)
    monkeypatch.setenv("WITTGENSTEIN_FREE_PER_DAY", "2")
    r = client.post("/v1/check/batch", json={"items": [REQ, REQ, REQ]}, headers=REMOTE)
    assert r.status_code == 429


def test_server_wide_cap(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _server_pays(monkeypatch)
    monkeypatch.setenv("WITTGENSTEIN_SERVER_PER_DAY", "2")
    for ip in ("192.0.2.1", "192.0.2.2"):
        assert client.post("/v1/check", json=REQ, headers={"X-Forwarded-For": ip}).status_code == 200
    r = client.post("/v1/check", json=REQ, headers={"X-Forwarded-For": "192.0.2.3"})
    assert r.status_code == 429 and "everyone" in r.json()["detail"]


def test_paid_key_is_unlimited_and_free_tier_coexists(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _server_pays(monkeypatch)
    monkeypatch.setenv("WITTGENSTEIN_API_KEYS", "paid1")
    monkeypatch.setenv("WITTGENSTEIN_FREE_PER_DAY", "1")
    keyed = {**REMOTE, "X-API-Key": "paid1"}
    for _ in range(3):
        assert client.post("/v1/check", json=REQ, headers=keyed).status_code == 200
    assert client.post("/v1/check", json=REQ, headers=REMOTE).status_code == 200  # free, no key
    assert client.post("/v1/check", json=REQ, headers=REMOTE).status_code == 429
    assert client.post("/v1/check", json=REQ, headers={**REMOTE, "X-API-Key": "wrong"}).status_code == 401
    # The audit feed never opens to keyless callers, free tier or not.
    assert client.get("/v1/audits", headers=REMOTE).status_code == 401


def test_last_forwarded_hop_is_used(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller can prepend addresses to X-Forwarded-For but not change the last hop."""
    _server_pays(monkeypatch)
    monkeypatch.setenv("WITTGENSTEIN_FREE_PER_DAY", "1")
    first = client.post("/v1/check", json=REQ, headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.7"})
    assert first.status_code == 200
    r = client.post("/v1/check", json=REQ, headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.7"})
    assert r.status_code == 429


def test_run_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    from wittgenstein.api.quota import run_cost

    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    monkeypatch.setattr("wittgenstein.api.quota.server_nli_paid", lambda: False)
    assert run_cost("extractive", False) == 0  # nothing paid: the installed version
    assert run_cost("openai", False) == 1
    assert run_cost("openai", True) == 3  # "Test the model" asks up to 3 more times
    monkeypatch.setattr("wittgenstein.api.quota.server_nli_paid", lambda: True)
    assert run_cost("extractive", False) == 1
