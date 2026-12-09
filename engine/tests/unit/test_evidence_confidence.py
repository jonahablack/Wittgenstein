"""Evidence confidence (live/evidence_confidence.py). Uses a small synthetic model file:
the real one is fitted on study data and is not part of the repository."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from wittgenstein.live import evidence_confidence as ec
from wittgenstein.live.external import ExternalCheckRequest, check_external

TEXT_FEATURES = ["past_tense", "present_tense", "nouns", "first_person"]


def _stage(names: list[str], coef: dict[str, float], intercept: float) -> dict:
    return {
        "features": names,
        "coef": [coef.get(n, 0.0) for n in names],
        "intercept": intercept,
        "mean": [0.0] * len(names),
        "sd": [1.0] * len(names),
    }


def _model() -> dict:
    s1 = ["C=fixed", "C=structural", "R=lexical", "R=dense", "rerank", "Q=enumerative", "log_chunk_words"]
    s2 = [*s1, "q_cover_top5", "top1_doc_share5", "cut_margin", "q_cover_top5*rerank"]
    coef = {
        "C=fixed": 0.8,
        "R=lexical": 0.5,
        "rerank": -0.7,
        "Q=enumerative": 1.0,
        "q_cover_top5": -2.0,
        "top1_doc_share5": -0.5,
        "cut_margin": -1.0,
    }
    vocab = {"list": 0, "all": 1, "who": 2, "why": 3, "list all": 4}
    return {
        "version": "test",
        "trained_on": {"documents": 3},
        "model": {"stage1": _stage(s1, coef, -1.5), "stage2": _stage(s2, coef, -1.0)},
        "flag_threshold_risk": 0.5,
        "risk_deciles_heldout": [0.0, 0.05, 0.08, 0.1, 0.12, 0.14, 0.2, 0.3, 0.5, 0.6, 1.0],
        "blind_spot_thresholds": {
            "crowding_top1_doc_share5_max": 0.4,
            "near_cut_margin_max": 0.01,
            "low_overlap_cover_max": 0.5,
            "split_boundary_share_min": 0.8,
        },
        "runtime_conditions": [
            {
                "condition": "crowding",
                "lift": 2.0,
                "share_of_missed_failures": 0.6,
                "share_of_low_risk_successes": 0.3,
                "failure_rate_low_risk_with": 0.2,
                "failure_rate_low_risk_overall": 0.1,
            },
            {
                "condition": "low_overlap",
                "lift": 1.1,
                "share_of_missed_failures": 0.3,
                "share_of_low_risk_successes": 0.2,
                "failure_rate_low_risk_with": 0.11,
                "failure_rate_low_risk_overall": 0.1,
            },
        ],
        "blind_spot_text": {"crowding": "The top results come from many different documents."},
        "hot_cells": [],
        "text_type": {
            "features": TEXT_FEATURES,
            "mean": [0.0] * 4,
            "sd": [1.0] * 4,
            "projection": [[1.0], [0.0], [0.0], [0.0], [0.0]],
            "centroids": {"narrative": [100.0], "informational": [0.0]},
        },
        "question_type": {
            "classes": ec.QTYPES,
            "vocabulary": vocab,
            "idf": [1.0, 1.2, 1.5, 1.5, 2.0],
            "coef": [[0, 0, 0, 0, 0], [0, 0, 0, 2, 0], [0, 0, 2, 0, 0], [2, 1, 0, 0, 2]],
            "intercept": [0.5, 0.0, 0.0, 0.0],
            "ngram_range": [1, 2],
            "sublinear_tf": True,
        },
    }


@pytest.fixture
def model_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "ec.json"
    p.write_text(json.dumps(_model()))
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_MODEL", str(p))
    ec._reset_cache()
    yield p
    ec._reset_cache()


def _ranked(docs: list[str | None], scores: list[float | None]) -> list[tuple[str | None, str, float | None]]:
    texts = [f"The clearance margin for unit {i} is set out in section {i}." for i in range(len(docs))]
    return list(zip(docs, texts, scores, strict=True))


def test_unavailable_without_a_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_MODEL", str(tmp_path / "missing.json"))
    ec._reset_cache()
    r = ec.estimate("What is the margin?", _ranked(["a"] * 6, [1.0] * 6))
    assert r["available"] is False and "not shipped" in r["reason"]
    assert ec.blind_spots()["available"] is False
    ec._reset_cache()


def test_pipeline_descriptors_from_free_text() -> None:
    assert ec.chunker_family("RecursiveCharacterTextSplitter(500)") == "structural"
    assert ec.chunker_family("SemanticSplitterNodeParser") == "semantic"
    assert ec.chunker_family("token window 256") == "fixed"
    assert ec.chunker_family("TokenTextSplitter") == "fixed"
    assert ec.chunker_family("parent-document retriever") == "hierarchical"
    assert ec.chunker_family("something custom") is None
    assert ec.ranker_family("hybrid+rerank") == ("hybrid", True)
    assert ec.ranker_family("BM25") == ("lexical", None)
    assert ec.ranker_family("pgvector") == ("dense", None)
    assert ec.ranker_family(None) == (None, None)


def test_list_signals_are_scale_free_and_say_what_is_missing() -> None:
    q = "What is the clearance margin for unit 0?"
    sim, missing = ec.list_signals(q, _ranked(["a", "a", "b", "c", "d", "e"], [0.9, 0.8, 0.7, 0.6, 0.5, 0.1]))
    assert not missing
    assert sim["doc_spread5"] == 4 and sim["top1_doc_share5"] == pytest.approx(0.4)
    assert sim["cut_margin"] == pytest.approx(0.4 / 0.8)
    # The same list scored as distances (lower is better) gives the same signals.
    dist, _ = ec.list_signals(q, _ranked(["a", "a", "b", "c", "d", "e"], [0.1, 0.2, 0.3, 0.4, 0.5, 0.9]))
    assert dist["cut_margin"] == pytest.approx(sim["cut_margin"])
    # ... and multiplying every score leaves them unchanged.
    big, _ = ec.list_signals(q, _ranked(["a", "a", "b", "c", "d", "e"], [9, 8, 7, 6, 5, 1]))
    assert big["cut_margin"] == pytest.approx(sim["cut_margin"])
    _, missing = ec.list_signals(q, _ranked([None] * 6, [None] * 6))
    assert {"doc_spread5", "cut_margin"} <= set(missing)


def test_question_type_matches_tfidf_logistic_regression(model_file: Path) -> None:
    art = _model()["question_type"]
    p = ec.question_type_probs("List all the units", art)
    # by hand: tokens list, all, the, units; bigrams "list all" ... -> sublinear tf 1, l2-normalised idf
    w = {0: 1.0, 1: 1.2, 4: 2.0}
    n = math.sqrt(sum(v * v for v in w.values()))
    logits = [0.5, 0.0, 0.0, (2 * 1.0 + 1 * 1.2 + 2 * 2.0) / n]
    e = [math.exp(v) for v in logits]
    assert p["enumerative"] == pytest.approx(e[3] / sum(e))
    assert max(p, key=lambda k: p[k]) == "enumerative"


def test_estimate_marginalises_unknowns_and_reports_blind_spots(model_file: Path) -> None:
    q = "What is the clearance margin for unit 0?"
    crowded = _ranked(["a", "b", "c", "d", "e", "f"], [0.9, 0.85, 0.8, 0.75, 0.7, 0.2])
    r = ec.estimate(q, crowded, chunking="recursive 250", retriever="dense", reranker=True)
    assert r["available"] and 0 <= r["confidence"] <= 100
    assert r["basis"]["estimate_from"] == "text, question, pipeline and ranked list"
    assert r["inferred"]["chunker_family"] == "structural" and r["inferred"]["reranked"] is True
    # Short passages: text type is averaged over, and the result says so.
    assert r["inferred"]["text_type"] is None and r["basis"]["extrapolated"]
    if r["band"] != "low":
        kinds = [s["kind"] for s in r["blind_spots"]]
        assert kinds == ["crowding"]  # low_overlap's lift (1.1) is below the surfacing bar
    # Nothing declared about the pipeline: averaged over every family, said so.
    u = ec.estimate(q, crowded)
    assert any("chunker family unknown" in s for s in u["basis"]["reasons"])
    assert any("ranker family unknown" in s for s in u["basis"]["reasons"])
    # No scores or document ids: falls back to text, question and pipeline only.
    bare = ec.estimate(q, _ranked([None] * 6, [None] * 6), chunking="fixed", retriever="bm25")
    assert bare["basis"]["estimate_from"] == "text, question and pipeline"
    assert ec.blind_spots()["blind_spots"][0]["kind"] == "crowding"


def test_check_external_attaches_it_without_changing_review(
    model_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = ExternalCheckRequest.model_validate(
        {
            "query": "What clearance margin must a Class R inspection unit meet?",
            "candidates": [
                {
                    "id": f"c{i}",
                    "text": f"Class R units must keep a margin of {10 + i} centimetres.",
                    "score": 1 - i / 10,
                    "document_id": f"d{i % 3}",
                }
                for i in range(6)
            ],
            "answer": "Twelve centimetres. [1]",
            "pipeline": {"retriever": "dense", "chunking": "sentence", "reranker": False},
        }
    )
    with_model = check_external(req)
    assert with_model["evidence_confidence"]["available"]
    assert (
        with_model["summary"]["evidence_confidence"]["confidence"]
        == with_model["evidence_confidence"]["confidence"]
    )
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_MODEL", "/nonexistent.json")
    ec._reset_cache()
    without = check_external(req)
    assert without["evidence_confidence"]["available"] is False
    assert without["summary"]["evidence_confidence"] is None
    assert without["summary"]["needs_review"] == with_model["summary"]["needs_review"]
    assert without["flags"] == with_model["flags"]


def test_failure_prone_combination_needs_a_known_text_type(
    model_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m = _model()
    m["flag_threshold_risk"] = 1.0  # nothing is "low", so blind spots are always considered
    m["calibration"] = {"text": "ranking transfers, level may not"}
    m["hot_cells_held_out_range"] = {
        "test_low_risk_failure_in_hot_cells": [0.1, 0.15],
        "test_low_risk_failure_elsewhere": [0.05, 0.07],
        "test_missed_failures_in_hot_cells": [0.2, 0.3],
    }
    m["hot_cells"] = [
        {
            "text_type_rt": "narrative",
            "qtype_rt": "atomic",
            "chunker_family": "fixed",
            "ranker_family": "lexical",
            "rows": 300,
            "failure_rate_low_risk": 0.2,
            "lift": 2.5,
        }
    ]
    model_file.write_text(json.dumps(m))
    ec._reset_cache()
    monkeypatch.setattr(ec, "text_type", lambda text, art: ("narrative", 400))
    monkeypatch.setattr(
        ec,
        "question_type_probs",
        lambda q, art: {"atomic": 0.9, "relational": 0.05, "referential": 0.03, "enumerative": 0.02},
    )
    ranked = _ranked(["a"] * 6, [0.9, 0.8, 0.7, 0.6, 0.5, 0.1])
    r = ec.estimate("What is the margin?", ranked, chunking="fixed 200", retriever="bm25", document_text="x")
    assert r["basis"]["calibration"] == "ranking transfers, level may not"
    combo = [s for s in r["blind_spots"] if s["kind"] == "known_failure_prone_combination"]
    assert len(combo) == 1 and "held-out documents: 10%-15%" in combo[0]["evidence"]
    # A different ranker family is not that combination.
    r2 = ec.estimate("What is the margin?", ranked, chunking="fixed 200", retriever="dense", document_text="x")
    assert not [s for s in r2["blind_spots"] if s["kind"] == "known_failure_prone_combination"]
    assert ec.blind_spots()["calibration"]["text"] == "ranking transfers, level may not"


def test_nothing_delivered_alerts() -> None:
    certain = ec.delivery_alerts(context_ids=[], first_candidate_tokens=50, token_budget=None)
    assert [a["kind"] for a in certain] == ["nothing_delivered"] and certain[0]["certain"] is True
    assumed = ec.delivery_alerts(context_ids=None, first_candidate_tokens=1200, token_budget=1000)
    assert assumed[0]["certain"] is False and "1200 tokens" in assumed[0]["what"]
    assert ec.delivery_alerts(context_ids=["a"], first_candidate_tokens=1200, token_budget=1000) == []
    assert ec.delivery_alerts(context_ids=None, first_candidate_tokens=200, token_budget=1000) == []


def test_jev_sufficiency_is_opt_in_and_flag_only(model_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    assert ec.jev_sufficiency("q?", ["p"])["ran"] is False
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_JEV", "on")
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(ec, "_jev_ask", lambda q, p, spec, key: {"all": 0.05, "part": 0.7, "none": 0.25})
    r = ec.jev_sufficiency("What is the margin?", ["Units are inspected yearly."])
    assert r["ran"] and r["doubt"] == pytest.approx(0.95) and r["alert"]["kind"] == "evidence_may_be_missing"
    assert "only part of" in r["alert"]["what"]
    monkeypatch.setattr(ec, "_jev_ask", lambda q, p, spec, key: {"all": 0.6, "part": 0.3, "none": 0.1})
    assert ec.jev_sufficiency("What is the margin?", ["The margin is 8 cm."])["alert"] is None

    def down(q: str, p: list[str], spec: dict, key: str) -> dict:
        raise ConnectionError

    monkeypatch.setattr(ec, "_jev_ask", down)
    r = ec.jev_sufficiency("What is the margin?", ["x"])
    assert r["ran"] is False and "unreachable" in r["reason"]
    assert ec.jev_sufficiency("q?", [])["ran"] is False


def test_jev_never_spends_the_server_key_without_opt_in(model_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A public server holding a TypeSafe key (for its NLI checks) must not spend it on this
    check unless the operator opts in; a caller's own key runs it on their account."""
    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "server-key")
    used: list[str] = []

    def ask(q: str, p: list[str], spec: dict, key: str) -> dict:
        used.append(key)
        return {"all": 0.9, "part": 0.05, "none": 0.05}

    monkeypatch.setattr(ec, "_jev_ask", ask)
    r = ec.jev_sufficiency("q?", ["p"])
    assert r["ran"] is False and "X-TypeSafe-Key" in r["reason"] and used == []
    r = ec.jev_sufficiency("q?", ["p"], api_key="  caller-key ")
    assert r["ran"] and r["billed_to"] == "caller" and used == ["caller-key"]
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_JEV", "on")
    assert ec.jev_sufficiency("q?", ["p"])["billed_to"] == "server" and used[-1] == "server-key"
    assert ec.jev_sufficiency("q?", ["p"], api_key="caller-key")["billed_to"] == "caller"


def test_caller_key_header_reaches_jev_and_is_not_stored(
    model_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from wittgenstein.api.app import app
    from wittgenstein.live import audit_log as audit_mod

    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    monkeypatch.delenv("WITTGENSTEIN_API_KEYS", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "server-key")
    monkeypatch.setattr(audit_mod, "_LOG", audit_mod.AuditLog())
    used: list[str] = []

    def ask(q: str, p: list[str], spec: dict, key: str) -> dict:
        used.append(key)
        return {"all": 0.02, "part": 0.08, "none": 0.9}

    monkeypatch.setattr(ec, "_jev_ask", ask)
    body = {
        "query": "What clearance margin must a Class R inspection unit meet?",
        "candidates": [{"id": "c1", "text": "Class R units are inspected yearly.", "score": 0.9}],
        "answer": "Twelve centimetres.",
    }
    client = TestClient(app)
    plain = client.post("/v1/check", json=body).json()
    assert plain["evidence_confidence"]["jev_sufficiency"]["ran"] is False and used == []
    keyed = client.post("/v1/check", json=body, headers={"X-TypeSafe-Key": "caller-secret"}).json()
    jev = keyed["evidence_confidence"]["jev_sufficiency"]
    assert jev["billed_to"] == "caller" and used == ["caller-secret"]
    batch = client.post("/v1/check/batch", json={"items": [body]}, headers={"X-TypeSafe-Key": "caller-secret"})
    assert batch.status_code == 200
    audit = client.post("/v1/audits", json=body, headers={"X-TypeSafe-Key": "caller-secret"})
    assert audit.status_code == 200
    stored = client.get(f"/v1/audits/{audit.json()['audit_id']}").text
    assert "caller-secret" not in stored and "caller-secret" not in keyed.__repr__()


def test_card_only_conditions_are_not_attached(model_file: Path) -> None:
    m = _model()
    m["card_only_conditions"] = ["crowding"]
    model_file.write_text(json.dumps(m))
    ec._reset_cache()
    crowded = _ranked(["a", "b", "c", "d", "e", "f"], [0.9, 0.85, 0.8, 0.75, 0.7, 0.2])
    r = ec.estimate(
        "What is the clearance margin for unit 0?", crowded, chunking="recursive 250", retriever="dense"
    )
    assert "crowding" not in [s["kind"] for s in r["blind_spots"]]
    assert ec.blind_spots()["shown_in_card_only"] == ["crowding"]


def test_check_external_reports_delivery_without_changing_review(
    model_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    base = {
        "query": "What clearance margin must a Class R inspection unit meet?",
        "candidates": [
            {
                "id": f"c{i}",
                "text": f"Class R units must keep a margin of {10 + i} centimetres.",
                "score": 1 - i / 10,
            }
            for i in range(6)
        ],
        "answer": "Twelve centimetres.",
    }
    empty = check_external(ExternalCheckRequest.model_validate({**base, "context_ids": []}))
    kinds = [a["kind"] for a in empty["evidence_confidence"]["alerts"]]
    assert kinds == ["nothing_delivered"] and empty["evidence_confidence"]["delivered"]["passages"] == 0
    full = check_external(ExternalCheckRequest.model_validate(base))
    assert full["evidence_confidence"]["alerts"] == []
    assert full["evidence_confidence"]["delivered"]["from"].startswith("all candidates")
    assert full["evidence_confidence"]["jev_sufficiency"]["ran"] is False
    packed = check_external(ExternalCheckRequest.model_validate({**base, "pipeline": {"token_budget": 30}}))
    assert packed["evidence_confidence"]["delivered"]["passages"] < 6
