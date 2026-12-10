"""Did the evidence the question needs reach the model? (the demo side of
live/evidence_confidence.py, which /v1/check uses for external pipelines).

The research behind it found that most failures happen before the model reads anything:
the evidence isn't retrieved, or is retrieved and then cut for space; and that an answer
written without it often looks fine. So these checks run on the passages the model
actually received, before the answer is judged:

- Nothing reached the model (free, always on).
- The retrieval-risk estimate and its known blind spots, when the fitted model file is
  installed (it is not shipped with the public package).
- Optionally, TypeSafe's Jev reads the delivered passages and judges whether they contain
  all, part or none of what the question needs (server opt-in: WITTGENSTEIN_EVIDENCE_JEV).

Flags only; each says what was measured or judged, never that the answer is wrong.
"""

from __future__ import annotations

from typing import Any

from wittgenstein.core.enums import (
    CheckOutcome,
    FlagDisposition,
    FlagKind,
    FlagOrigin,
    FlagSeverity,
    RetrievalChannel,
)
from wittgenstein.live import evidence_confidence as ec
from wittgenstein.live.flags import FlagCollector

_DOC_SAMPLE_CHARS = 60_000


def _retriever(channels: list[RetrievalChannel]) -> str:
    lex, dense = RetrievalChannel.LEXICAL in channels, RetrievalChannel.DENSE in channels
    return "hybrid" if lex and dense else "dense" if dense else "lexical"


def _chunking(chunker: str) -> str:
    return "fixed window" if chunker.startswith("window") else "structural sections"


def run_evidence_checks(
    query: str,
    ranked: list[tuple[str | None, str, float | None]],
    delivered: list[str],
    *,
    chunker: str,
    channels: list[RetrievalChannel],
    document_text: str | None,
    out: FlagCollector,
) -> dict[str, Any]:
    """Record the checks (and any flags) on `out`; return a summary for the run record."""
    summary: dict[str, Any] = {"delivered_passages": len(delivered)}

    # 1. Nothing reached the model.
    nothing = not delivered
    flags = []
    if nothing:
        flags.append(
            out.flag(
                FlagKind.EVIDENCE_MAY_BE_MISSING,
                origin=FlagOrigin.PIPELINE,
                stage="packing",
                severity=FlagSeverity.WARNING,
                disposition=FlagDisposition.NEEDS_REVIEW,
                title="No passage reached the model",
                observation="The model received none of the retrieved passages, so anything it says comes from "
                "somewhere other than this document.",
                why_it_matters="An answer without evidence can't be checked against the document.",
                what_to_check="Whether the document answers the question at all.",
                measurement="measured",
            )
        )
    out.check(
        FlagKind.EVIDENCE_MAY_BE_MISSING,
        "Evidence reached the model",
        CheckOutcome.FLAGGED if flags else CheckOutcome.PASSED,
        f"{len(delivered)} passage(s) were given to the model.",
        flags,
    )

    # 2. Retrieval-risk estimate and known blind spots (only with the fitted model file).
    est = ec.estimate(
        query, ranked, chunking=_chunking(chunker), retriever=_retriever(channels), document_text=document_text
    )
    summary["estimate"] = est
    if not est.get("available"):
        out.check(
            FlagKind.RETRIEVAL_RISK,
            "Retrieval-risk estimate",
            CheckOutcome.NOT_APPLICABLE,
            "No estimate model is installed on this server.",
        )
    else:
        flags = []
        if est["band"] == "low":
            flags.append(
                out.flag(
                    FlagKind.RETRIEVAL_RISK,
                    origin=FlagOrigin.TEXT_AND_PIPELINE,
                    stage="retrieval",
                    severity=FlagSeverity.CAUTION,
                    disposition=FlagDisposition.NEEDS_REVIEW,
                    title="This search looks like ones that miss evidence",
                    observation=f"The estimated chance that all the evidence was retrieved is {est['confidence']} in 100, "
                    "which puts this search among the riskiest fifth in evaluation. The estimate is based on the "
                    "kind of text, the kind of question, the pipeline and how the results look.",
                    why_it_matters="Searches like this one often leave out part of what the question needs.",
                    what_to_check="Whether the answer's key facts appear in the passages it cites.",
                    metrics={"confidence": est["confidence"], "basis": est["basis"]},
                    measurement="inferred_from_rankings",
                )
            )
        for spot in est.get("blind_spots", []):
            flags.append(
                out.flag(
                    FlagKind.RETRIEVAL_RISK,
                    origin=FlagOrigin.TEXT_AND_PIPELINE,
                    stage="retrieval",
                    severity=FlagSeverity.CAUTION,
                    disposition=FlagDisposition.NEEDS_REVIEW,
                    title="A known blind spot of the risk estimate",
                    observation=spot["what"],
                    why_it_matters=spot["evidence"],
                    what_to_check="Whether the answer's key facts appear in the passages it cites.",
                    metrics={"kind": spot["kind"], "lift": spot["lift"]},
                    measurement="inferred_from_rankings",
                )
            )
        out.check(
            FlagKind.RETRIEVAL_RISK,
            "Retrieval risk is ordinary",
            CheckOutcome.FLAGGED if flags else CheckOutcome.PASSED,
            f"Estimated chance all the evidence was retrieved: {est['confidence']}/100 ({est['band']}).",
            flags,
        )

    # 3. Does what the model received contain what the question needs? (Jev, server opt-in)
    label = "Passages contain what the question needs"
    if nothing or est.get("band") == "low":
        out.check(
            FlagKind.EVIDENCE_MAY_BE_MISSING,
            label,
            CheckOutcome.NOT_APPLICABLE,
            "Already flagged above." if est.get("band") == "low" and not nothing else "No passages to read.",
        )
        summary["jev_sufficiency"] = {"ran": False, "reason": "already flagged"}
        return summary
    if not ec.jev_enabled():
        out.check(
            FlagKind.EVIDENCE_MAY_BE_MISSING,
            label,
            CheckOutcome.NOT_APPLICABLE,
            "This check is turned off on this server.",
        )
        summary["jev_sufficiency"] = {"ran": False, "reason": "not enabled"}
        return summary
    jev = ec.jev_sufficiency(query, delivered)
    summary["jev_sufficiency"] = jev
    if not jev.get("ran"):
        out.check(
            FlagKind.EVIDENCE_MAY_BE_MISSING,
            label,
            CheckOutcome.NOT_APPLICABLE,
            f"Could not run: {jev.get('reason')}. Not a pass.",
        )
        return summary
    flags = []
    if jev.get("alert"):
        a = jev["alert"]
        flags.append(
            out.flag(
                FlagKind.EVIDENCE_MAY_BE_MISSING,
                origin=FlagOrigin.PIPELINE,
                stage="packing",
                severity=FlagSeverity.CAUTION,
                disposition=FlagDisposition.NEEDS_REVIEW,
                title="The passages may not contain the answer",
                observation=a["what"],
                why_it_matters="If the evidence didn't reach the model, the answer rests on something the "
                "document doesn't show, even if it reads well. " + a["evidence"],
                what_to_check="Search the document for what the question asks, beyond the passages used.",
                metrics={
                    "doubt": jev["doubt"],
                    "threshold": jev["threshold"],
                    "probabilities": jev["probabilities"],
                },
                measurement="model_judgment",
            )
        )
    out.check(
        FlagKind.EVIDENCE_MAY_BE_MISSING,
        label,
        CheckOutcome.FLAGGED if flags else CheckOutcome.PASSED,
        f"TypeSafe's Jev read the {len(delivered)} passage(s) given to the model (doubt {jev['doubt']:.2f}; "
        f"alerts at {jev['threshold']:.2f}). The question and passages were sent to TypeSafe.",
        flags,
    )
    return summary
