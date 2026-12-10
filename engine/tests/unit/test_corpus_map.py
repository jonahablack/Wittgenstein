"""The corpus map (live/corpus_map.py): regions, roles, and what a question needed but didn't get."""

from __future__ import annotations

import re
import zlib

import numpy as np

from wittgenstein.live.corpus_map import CorpusMap, _heading_role


class HashEmbedder:
    """Bag of words hashed into 256 dimensions: deterministic, no model download."""

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), 256), dtype=np.float32)
        for i, t in enumerate(texts):
            for w in re.findall(r"[a-z]+", t.lower()):
                out[i, zlib.crc32(w.encode()) % 256] += 1.0
            out[i] /= max(1e-9, float(np.linalg.norm(out[i])))
        return out


LABEL = """# Zolamide tablets

## 1 Indications and Usage

Zolamide is a diuretic indicated for the treatment of edema in adults with heart failure.
Zolamide is also indicated for hypertension, alone or with other antihypertensive drugs.

## 2 Dosage and Administration

### 2.1 Recommended Dosage

The recommended starting dose of zolamide is 20 mg once daily. The maximum dose is 80 mg daily.

### 2.2 Dosage in Renal Impairment

Do not exceed 40 mg daily in patients with an eGFR below 30 mL/min.

## 4 Contraindications

Zolamide is contraindicated in patients with anuria.

## 7 Drug Interactions

Lithium: zolamide reduces lithium clearance and increases the risk of lithium toxicity.

## 8 Use in Specific Populations

### 8.4 Pediatric Use

Safety in pediatric patients has not been established.
"""

DOCS = [{"name": "zolamide.md", "text": LABEL}]
DOSE = "The recommended starting dose of zolamide is 20 mg once daily. The maximum dose is 80 mg daily."


def _map() -> CorpusMap:
    return CorpusMap(DOCS, embedder=HashEmbedder())


def test_regions_follow_headings_and_get_roles() -> None:
    m = _map()
    by_heading = {r.heading: r.role for r in m.regions}
    assert by_heading["1 Indications and Usage"] == "overview"
    assert by_heading["2.2 Dosage in Renal Impairment"] in {"amounts", "exceptions", "groups"}
    assert by_heading["4 Contraindications"] == "exceptions"
    assert by_heading["7 Drug Interactions"] == "interactions"
    sm = m.summary()
    assert sm["documents"] == 1 and sm["regions"] == len(m.regions) >= 6


def test_role_is_the_earliest_role_word_in_the_heading() -> None:
    # "Summary" is an overview word, but "Lactation" (a group) comes first.
    assert _heading_role("8.2 Lactation Risk Summary") == "groups"


def test_what_is_question_flags_the_overview_it_didnt_get() -> None:
    cov = _map().coverage("what is zolamide", [DOSE], retrieved=[DOSE])
    assert cov["available"]
    assert "overview" in cov["roles_needed"]
    top = cov["gaps"][0]
    assert top["heading"] == "1 Indications and Usage"
    assert top["effect"] == "may answer this" and top["status"] == "never retrieved"
    assert "diuretic" in top["passage"]


def test_retrieved_but_cut_is_told_apart_from_never_retrieved() -> None:
    overview = "Zolamide is a diuretic indicated for the treatment of edema in adults with heart failure."
    cov = _map().coverage("what is zolamide", [DOSE], retrieved=[DOSE, overview])
    top = cov["gaps"][0]
    assert top["heading"] == "1 Indications and Usage"
    assert top["status"] == "retrieved at #2, left out of the prompt"


def test_no_overview_gap_once_the_overview_was_delivered() -> None:
    overview = (
        "Zolamide is a diuretic indicated for the treatment of edema in adults with heart failure. "
        "Zolamide is also indicated for hypertension, alone or with other antihypertensive drugs."
    )
    cov = _map().coverage("what is zolamide", [overview], retrieved=[overview])
    assert all(g["heading"] != "1 Indications and Usage" for g in cov["gaps"])


def test_gaps_are_capped_and_empty_corpus_is_unavailable() -> None:
    cov = _map().coverage("What is the maximum daily dose of zolamide?", [DOSE], retrieved=[DOSE])
    assert len(cov["gaps"]) <= 3
    assert sum(g["effect"] == "may qualify the answer" for g in cov["gaps"]) <= 1
    empty = CorpusMap([], embedder=HashEmbedder()).coverage("what is zolamide", [])
    assert not empty["available"] and empty["gaps"] == []
