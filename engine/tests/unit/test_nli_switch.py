"""WITTGENSTEIN_NLI=off: the meaning-level model is never loaded, and users are told the
checks are turned off (never shown as passed)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from wittgenstein.api.app import app
from wittgenstein.live import nli


@pytest.fixture()
def off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITTGENSTEIN_NLI", "off")


def test_model_is_not_loaded_and_the_reason_is_given(off) -> None:  # noqa: ANN001
    assert nli.disabled() and nli.model() is None
    assert nli.load_error() == nli.DISABLED_NOTE and "X-TypeSafe-Key" in nli.DISABLED_NOTE


def test_config_and_api_tell_the_user(off) -> None:  # noqa: ANN001
    c = TestClient(app)
    meaning = c.get("/live/config").json()["meaning_checks"]
    assert meaning == {"enabled": False, "note": nli.DISABLED_NOTE, "backend": None}
    r = c.post(
        "/v1/check",
        json={
            "query": "What is the starting dose?",
            "candidates": [{"id": "a", "text": "The recommended starting dosage is 500 mg once daily."}],
            "answer": "Start at 500 mg once a day with dinner, as the label suggests. [1]",
        },
    ).json()
    assert nli.DISABLED_NOTE in r["access"]["notes"]
    meaning = [ck for ck in r["checks"] if ck["label"].endswith("(meaning-level)")]
    assert meaning and meaning[0]["outcome"] == "not_applicable" and meaning[0]["detail"] == nli.DISABLED_NOTE


def test_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WITTGENSTEIN_NLI", raising=False)
    assert not nli.disabled()
    assert TestClient(app).get("/live/config").json()["meaning_checks"]["enabled"] is True


def test_callers_own_key_turns_them_on_for_that_request(off, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    """A server with meaning checks off runs them on Jev, billed to the caller, when the
    request carries X-TypeSafe-Key; the next request without a key is back to off."""
    seen: list[str] = []

    def fake_ask(self, chunk):  # noqa: ANN001, ANN202
        seen.append(self._client.headers["Authorization"])
        return [{"neutral": 0.02, "entailment": 0.01, "contradiction": 0.97} for _ in chunk]

    monkeypatch.setattr(nli._JevModel, "_ask", fake_ask)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    body = {
        "query": "What is the starting dose?",
        "candidates": [{"id": "a", "text": "The recommended starting dosage is 500 mg once daily."}],
        "answer": "Patients should never take this medicine with food under any circumstances. [1]",
    }
    c = TestClient(app)
    r = c.post("/v1/check", json=body, headers={"X-TypeSafe-Key": "caller-key-123"}).json()
    assert seen and all(h == "Bearer caller-key-123" for h in seen)
    assert nli.CALLER_JEV_NOTE in r["access"]["notes"] and nli.DISABLED_NOTE not in r["access"]["notes"]
    meaning = [ck for ck in r["checks"] if ck["label"].endswith("(meaning-level)")][0]
    assert meaning["outcome"] != "not_applicable" and "Jev" in meaning["detail"]

    seen.clear()
    r = c.post("/v1/check", json=body).json()
    assert not seen and nli.DISABLED_NOTE in r["access"]["notes"]
    assert c.get("/live/config").json()["meaning_checks"]["enabled"] is False
