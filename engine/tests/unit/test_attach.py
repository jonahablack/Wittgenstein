"""Attaching to a running app by its address (live/attach.py, POST /v1/attach)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from wittgenstein.api.app import app
from wittgenstein.live import attach
from wittgenstein.live.app_registry import app_registry

TRACE: list[dict[str, Any]] = []
DOCUMENTS: list[dict[str, Any]] = []
RUN = {
    "question": "What is the maximum daily dose?",
    "retrieved": [{"id": "a", "text": "The maximum is 2,000 mg once daily with the evening meal."}],
    "context_ids": ["a"],
    "answer": "The maximum is 2,000 mg once daily. [1]",
    "pipeline": {"retriever": "lexical", "top_k": 1},
}


class FakeApp(BaseHTTPRequestHandler):
    def log_message(self, *a: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/api/pipeline":
            body: Any = {"name": "Fake RAG", "pipeline": {"retriever": "lexical", "top_k": 1}, "passages": 1}
        elif self.path == "/api/documents" and DOCUMENTS:
            body = {"documents": DOCUMENTS}
        elif self.path.startswith("/api/trace"):
            since = int(self.path.rsplit("=", 1)[-1])
            body = {"instance": "i1", "latest": len(TRACE), "events": [e for e in TRACE if e["seq"] > since]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def fake_app() -> Any:
    TRACE.clear()
    DOCUMENTS.clear()
    TRACE.append({"seq": 1, "kind": "question", "text": "before attaching"})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeApp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_normalize_refuses_remote_hosts() -> None:
    assert attach.normalize("127.0.0.1:5050") == "http://127.0.0.1:5050"
    with pytest.raises(attach.AttachError):
        attach.normalize("https://example.com")
    assert attach.normalize("https://example.com", allow_remote=True) == "https://example.com"


def test_attach_errors_are_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WITTGENSTEIN_API_KEYS", raising=False)
    client = TestClient(app)
    r = client.post("/v1/attach", json={"url": "http://127.0.0.1:1"})
    assert r.status_code == 422 and "Is the app running?" in r.json()["detail"]


def test_attach_reads_pipeline_and_follows_from_now(fake_app: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WITTGENSTEIN_API_KEYS", raising=False)
    app_registry().clear()
    checked: list[dict[str, Any]] = []
    monkeypatch.setattr(attach, "_post", lambda url, body, timeout=180.0: checked.append(body) or {})
    found = attach.attach(fake_app, "http://127.0.0.1:8100")
    try:
        assert found["name"] == "Fake RAG"
        apps = app_registry().list()["apps"]
        assert apps[0]["source"] == "Fake RAG" and apps[0]["url"] == fake_app
        TRACE.append({"seq": 2, "kind": "retrieved", "text": "1 passage"})
        TRACE.append({"seq": 3, "kind": "run", "run": RUN})
        for _ in range(40):
            if checked:
                break
            time.sleep(0.1)
        texts = [e["text"] for e in app_registry().list()["events"]]
        assert "before attaching" not in texts  # starts from the moment it attaches
        assert "1 passage" in texts
        assert checked and checked[0]["query"] == RUN["question"] and checked[0]["source"] == "Fake RAG"
        assert checked[0]["context_ids"] == ["a"]
    finally:
        attach.detach(found["url"])


def test_attach_maps_the_corpus_and_reports_what_wasnt_retrieved(
    fake_app: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_corpus_map import DOCS, DOSE, HashEmbedder

    from wittgenstein.live import corpus_map

    monkeypatch.delenv("WITTGENSTEIN_API_KEYS", raising=False)
    app_registry().clear()
    DOCUMENTS.extend(DOCS)
    real = corpus_map.CorpusMap
    monkeypatch.setattr(corpus_map, "CorpusMap", lambda docs: real(docs, embedder=HashEmbedder()))
    monkeypatch.setattr(attach, "_post", lambda url, body, timeout=180.0: {"audit_id": "au1"})
    found = attach.attach(fake_app, "http://127.0.0.1:8100")
    try:
        for _ in range(40):
            if app_registry().list()["apps"][0].get("map"):
                break
            time.sleep(0.1)
        assert app_registry().list()["apps"][0]["map"]["regions"] >= 6
        run = {
            "question": "what is zolamide",
            "retrieved": [{"id": "a", "text": DOSE}],
            "context_ids": ["a"],
            "answer": "The starting dose is 20 mg once daily. [1]",
        }
        TRACE.append({"seq": 2, "kind": "run", "run": run})
        cov: list[dict[str, Any]] = []
        for _ in range(40):
            cov = [e for e in app_registry().list()["events"] if e["kind"] == "coverage"]
            if cov:
                break
            time.sleep(0.1)
        assert cov, "no coverage event"
        e = cov[0]
        assert e["text"].startswith("Missed: zolamide · 1 Indications and Usage")
        assert e["data"]["audit_id"] == "au1" and e["data"]["material"]
    finally:
        attach.detach(found["url"])
