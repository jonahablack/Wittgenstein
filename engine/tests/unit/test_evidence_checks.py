"""live/evidence_checks.py: the demo's "did the evidence reach the model?" checks. Flags
only; an unavailable estimate or a disabled/unreachable Jev is never reported as a pass."""

from __future__ import annotations

import pytest

from wittgenstein.core.enums import RetrievalChannel
from wittgenstein.live import evidence_confidence as ec
from wittgenstein.live.evidence_checks import run_evidence_checks
from wittgenstein.live.flags import FlagCollector

RANKED = [("d1", "Units are inspected once a year.", 2.0), ("d1", "Inspection forms are kept on file.", 1.5)]


def _run(delivered: list[str]) -> FlagCollector:
    out = FlagCollector("aware")
    run_evidence_checks(
        "What clearance margin must a unit meet?",
        RANKED,
        delivered,
        chunker="structural",
        channels=[RetrievalChannel.LEXICAL, RetrievalChannel.DENSE],
        document_text=None,
        out=out,
    )
    return out


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # noqa: ANN001
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_MODEL", str(tmp_path / "absent.json"))
    monkeypatch.delenv("WITTGENSTEIN_EVIDENCE_JEV", raising=False)
    ec._reset_cache()


def _by_label(out: FlagCollector) -> dict[str, str]:
    return {c.label: c.outcome.value for c in out.checks}


def test_nothing_delivered_is_flagged_and_jev_skipped() -> None:
    out = _run([])
    assert _by_label(out)["Evidence reached the model"] == "flagged"
    assert [f.title for f in out.flags] == ["No passage reached the model"]
    assert _by_label(out)["Passages contain what the question needs"] == "not_applicable"


def test_missing_model_and_disabled_jev_are_not_passes() -> None:
    out = _run(RANKED[0][1:2])
    checks = _by_label(out)
    assert checks["Evidence reached the model"] == "passed"
    assert checks["Retrieval-risk estimate"] == "not_applicable"
    assert checks["Passages contain what the question needs"] == "not_applicable"
    assert out.flags == []


def test_jev_alert_becomes_a_review_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITTGENSTEIN_EVIDENCE_JEV", "on")
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setattr(ec, "_jev_ask", lambda q, p, s, k: {"all": 0.02, "part": 0.1, "none": 0.88})
    out = _run([RANKED[0][1]])
    assert _by_label(out)["Passages contain what the question needs"] == "flagged"
    (f,) = out.flags
    assert f.disposition.value == "needs_review" and f.measurement == "model_judgment"
    monkeypatch.setattr(ec, "_jev_ask", lambda q, p, s, k: {"all": 0.8, "part": 0.1, "none": 0.1})
    assert _by_label(_run([RANKED[0][1]]))["Passages contain what the question needs"] == "passed"

    def down(q, p, s, k):  # noqa: ANN001, ANN202
        raise TimeoutError

    monkeypatch.setattr(ec, "_jev_ask", down)
    assert _by_label(_run([RANKED[0][1]]))["Passages contain what the question needs"] == "not_applicable"
