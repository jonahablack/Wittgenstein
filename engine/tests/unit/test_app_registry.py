"""Connected apps and their live activity (live/app_registry.py, /v1/apps)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from wittgenstein.api.app import app
from wittgenstein.live.app_registry import app_registry


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("WITTGENSTEIN_API_KEYS", raising=False)
    app_registry().clear()
    return TestClient(app)


def test_announce_events_and_list(client: TestClient) -> None:
    r = client.post(
        "/v1/apps",
        json={"source": "demo", "pipeline": {"retriever": "lexical", "top_k": 5}, "documents": [{"name": "a.md"}]},
    )
    app_id = r.json()["app_id"]
    assert client.post(f"/v1/apps/{app_id}/events", json={"kind": "question", "text": "Q?"}).status_code == 200
    assert client.post(f"/v1/apps/{app_id}/events", json={"kind": "heartbeat"}).status_code == 200
    body = client.get("/v1/apps").json()
    assert [a["source"] for a in body["apps"]] == ["demo"] and body["apps"][0]["live"]
    assert body["apps"][0]["pipeline"]["top_k"] == 5
    kinds = [e["kind"] for e in body["events"]]
    assert kinds == ["connected", "question"]  # heartbeats aren't events
    since = body["events"][-1]["seq"]
    assert client.get(f"/v1/apps?since={since}").json()["events"] == []


def test_unknown_app_is_404(client: TestClient) -> None:
    assert client.post("/v1/apps/nope/events", json={"kind": "question"}).status_code == 404


def test_same_process_renaming_replaces_its_entry(client: TestClient) -> None:
    first = client.post("/v1/apps", json={"source": "app.py", "pid": 42}).json()["app_id"]
    client.post("/v1/apps", json={"source": "Drug label assistant", "pid": 42, "replaces": first})
    apps = client.get("/v1/apps").json()["apps"]
    assert [a["source"] for a in apps] == ["Drug label assistant"]
    # Another process can't remove an entry by naming it.
    other = client.post("/v1/apps", json={"source": "x", "pid": 7}).json()["app_id"]
    client.post("/v1/apps", json={"source": "y", "pid": 8, "replaces": other})
    assert {a["source"] for a in client.get("/v1/apps").json()["apps"]} >= {"x", "y"}


def test_reannounce_updates_pipeline_without_reconnecting(client: TestClient) -> None:
    client.post("/v1/apps", json={"source": "demo", "pipeline": {"token_budget": 800}})
    client.post("/v1/apps", json={"source": "demo", "pipeline": {"token_budget": 200}})
    body = client.get("/v1/apps").json()
    assert body["apps"][0]["pipeline"]["token_budget"] == 200
    assert [e["kind"] for e in body["events"]] == ["connected"]


def test_audit_from_a_connected_app_is_reported_live(client: TestClient) -> None:
    client.post("/v1/apps", json={"source": "demo"})
    req = {
        "query": "What is the maximum daily dose?",
        "candidates": [{"id": "a", "text": "The maximum is 2,000 mg once daily with the evening meal."}],
        "answer": "The maximum is 2,000 mg once daily. [1]",
        "source": "demo",
    }
    assert client.post("/v1/audits", json=req).status_code == 200
    kinds = [e["kind"] for e in client.get("/v1/apps").json()["events"]]
    assert kinds[-2:] == ["checking", "checked"]


def test_live_view_is_local_only_without_keys(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITTGENSTEIN_API_KEYS", "k1")
    assert client.get("/v1/apps").status_code == 401
    assert client.get("/v1/apps", headers={"X-API-Key": "k1"}).status_code == 200
