"""A map of the corpus, and a coverage check against it: which parts of the corpus should
this question have drawn on, and did the evidence the app delivered come from them?

Wittgenstein sees only what a RAG app retrieves. Missing evidence can't be found by looking
harder at that, and reading the whole corpus per question doesn't scale. So, once, when
Wittgenstein is pointed at an app, it builds a map of the app's documents at the level of
their own divisions (sections under headings; fixed blocks where there are none):

- each region gets a heading path, its most distinctive terms, one embedding, and a ROLE
  read from its heading and opening (overview/definition, amounts/procedure,
  exceptions/restrictions, specific groups, interactions, reference);
- no sentence-level index and no language model: thousands of pages are a few thousand
  regions, built in seconds to minutes on a CPU.

Then, per answer, in milliseconds:

1. Score the regions against the question (and the answer's own words), within the
   documents the question is about.
2. Each kind of question needs certain roles: "what is X" needs an overview or definition;
   an amount question needs the amounts, and the exceptions and specific groups that
   qualify them; "which ... interact" needs interactions.
3. A GAP is a region that is strongly relevant, or plays a needed role, with nothing
   delivered from it.
4. Only gap regions are opened: their passages are embedded (and cached), and the best one
   is compared with what the model was given. A gap is reported when that passage looks at
   least as relevant as the delivered evidence, or when it is a needed qualifying role.

A gap is a cue for a person ("check 1 Indications and Usage"), never a verdict. The map can
be wrong where headings mislead, and an answer spread thinly over many regions can look
covered when it isn't.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import numpy as np

ROLES = ("overview", "amounts", "exceptions", "groups", "interactions", "reference", "other")

# Heading words for each role. General words first, then common domain words.
_ROLE_WORDS: dict[str, tuple[str, ...]] = {
    "overview": (
        "overview",
        "introduction",
        "description",
        "definition",
        "definitions",
        "glossary",
        "about",
        "summary",
        "purpose",
        "scope",
        "background",
        "indications",
        "indication",
        "what is",
        "clinical pharmacology",
        "mechanism",
    ),
    "amounts": (
        "dosage",
        "dose",
        "dosing",
        "administration",
        "how to",
        "procedure",
        "steps",
        "instructions",
        "requirements",
        "limits",
        "pricing",
        "rates",
        "configuration",
        "strengths",
        "dosage forms",
        "schedule",
        "overdosage",
        "titration",
        "recommended",
    ),
    "exceptions": (
        "contraindication",
        "contraindications",
        "warning",
        "warnings",
        "precaution",
        "precautions",
        "exception",
        "exceptions",
        "limitation",
        "limitations",
        "restriction",
        "restrictions",
        "caution",
        "prohibited",
        "exclusion",
        "exclusions",
        "boxed",
    ),
    "groups": (
        "specific populations",
        "pediatric",
        "geriatric",
        "renal",
        "hepatic",
        "pregnancy",
        "lactation",
        "impairment",
        "elderly",
        "children",
        "special populations",
        "females",
        "males",
        "patients with",
    ),
    "interactions": (
        "interaction",
        "interactions",
        "concomitant",
        "compatibility",
        "dependencies",
        "combination",
        "combined",
        "together with",
    ),
    "reference": ("appendix", "references", "annex", "table", "index", "supplement", "how supplied", "storage"),
}

# What each kind of question needs. "relevant" = whatever scores highest.
_Q_PATTERNS: list[tuple[re.Pattern[str], tuple[str, ...], str]] = [
    (
        re.compile(
            r"\b(interact|interaction|combin|together|with\s+other|increase\s+the\s+effect|"
            r"decrease\s+the\s+effect)",
            re.I,
        ),
        ("interactions",),
        "interactions",
    ),
    (
        re.compile(
            r"\b(not\s+be|shouldn.t|should\s+not|contraindicat|avoid|unsafe|safe\s+to|stop|discontinu|"
            r"when\s+(should|can|must))",
            re.I,
        ),
        ("exceptions", "groups"),
        "when it applies",
    ),
    (
        re.compile(
            r"\b(dose|dosage|how\s+much|how\s+many|maximum|minimum|limit|amount|mg\b|starting|frequency|"
            r"how\s+often|rate)",
            re.I,
        ),
        ("amounts", "exceptions", "groups"),
        "an amount",
    ),
    (re.compile(r"^\s*how\s+(do|to|can)\b", re.I), ("amounts",), "a procedure"),
    (
        re.compile(
            r"^\s*(what\s+(is|are)\s+(an?\s+|the\s+)?\S+(\s+\S+){0,3}\s*\??\s*$|define\b|"
            r"what\s+does\s+.+\s+mean|what\s+kind\s+of|tell\s+me\s+about)",
            re.I,
        ),
        ("overview",),
        "what something is",
    ),
]

_STOP_WORDS = """
    a an the and or of to in on for with by is are was were be been being it its this that these those as at
    from what which who whom whose when where why how do does did can could should would may might must will shall
    not no than then there their they them i you he she we our your his her about into over under after before
    such if any all each other more most some also only very per via"""
_STOP = set(_STOP_WORDS.split())


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z][a-z0-9\-]+", text.lower()) if w not in _STOP and len(w) > 2]


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


@dataclass
class Region:
    rid: str
    document: str
    heading: str
    path: str
    text: str
    role: str
    position: float = 0.0  # where in its document, 0 = start, 1 = end
    terms: list[str] = field(default_factory=list)
    vector: np.ndarray | None = None
    passages: list[str] | None = None  # filled on first drill-down
    passage_vectors: np.ndarray | None = None


def _heading_role(heading: str) -> str:
    """The role whose word comes first in the heading: "Lactation Risk Summary" is about a
    specific group, "Recommended ... for Individual Indications" about amounts."""
    h = " " + re.sub(r"^[\d.\s]+", "", heading.lower()) + " "
    best, pos = "other", len(h)
    for role, words in _ROLE_WORDS.items():
        for w in words:
            i = h.find(f" {w}")
            if 0 <= i < pos or (i == pos and best != "other" and len(w) > 3):
                best, pos = role, i
    return best


def _role(path: str) -> str:
    """The role of the most specific heading on the path that has one: "7.1 Probenecid"
    under "7 Drug Interactions" is about interactions."""
    for heading in reversed(path.split(" › ")):
        role = _heading_role(heading)
        if role != "other":
            return role
    return "other"


def _split_regions(name: str, text: str, block_words: int = 400) -> list[tuple[str, str, str]]:
    """(heading, path, text) for each section; fixed blocks where there are no headings."""
    out: list[tuple[str, str, str]] = []
    stack: list[tuple[int, str]] = []
    heading, buf = "Opening", []

    def flush() -> None:
        body = " ".join(" ".join(buf).split())
        if len(body.split()) >= 4:  # short sections matter: "contraindicated in anuria"
            path = " › ".join(h for _, h in stack) or heading
            out.append((heading, path, body))

    for line in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            flush()
            buf = []
            level, heading = len(m.group(1)), m.group(2).strip()
            stack = [(lv, h) for lv, h in stack if lv < level] + [(level, heading)]
        elif line.strip():
            buf.append(line.strip())
    flush()
    if len(out) <= 1 and len(text.split()) > block_words * 2:  # no structure: fixed blocks
        words = text.split()
        out = []
        for i in range(0, len(words), block_words):
            chunk = " ".join(words[i : i + block_words])
            label = " ".join(w for w, _ in Counter(_words(chunk)).most_common(3))
            out.append((f"Part {i // block_words + 1} ({label})", f"Part {i // block_words + 1}", chunk))
    return out


def _passages(text: str, words_per: int = 120) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+|\s+(?=• )", text)
    out, cur = [], []
    for s in sentences:
        cur.append(s)
        if len(" ".join(cur).split()) >= words_per:
            out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return [p for p in out if len(p) > 30]


class CorpusMap:
    def __init__(self, documents: list[dict[str, Any]], embedder: Any | None = None) -> None:
        t0 = time.time()
        if embedder is None:
            from wittgenstein.live.embedding import get_embedder

            embedder = get_embedder()
        self.embedder = embedder
        self.regions: list[Region] = []
        self.doc_titles: dict[str, str] = {}
        for d in documents:
            first = len(self.regions)
            name = str(d.get("name") or f"doc{len(self.doc_titles) + 1}")
            text = str(d.get("text") or "")
            title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("#")), name)
            stem = re.sub(r"\.\w+$", "", name)
            self.doc_titles[stem] = title
            for i, (heading, path, body) in enumerate(_split_regions(stem, text)):
                rid = f"{stem}#{len(self.regions)}"
                short = " › ".join(path.split(" › ")[1:]) or heading if path.startswith(title) else path
                role = _role(short)
                if i == 0 and role == "other":
                    role = "overview"  # a document's opening describes what it is about
                self.regions.append(Region(rid, stem, heading, short, body, role))
            n_doc = max(1, len(self.regions) - first - 1)
            for j, r in enumerate(self.regions[first:]):
                r.position = j / n_doc
        # Distinctive terms per region (tf-idf over regions).
        tfs = [Counter(_words(r.heading + " " + r.text)) for r in self.regions]
        df = Counter(w for tf in tfs for w in tf)
        n = max(1, len(self.regions))
        for r, tf in zip(self.regions, tfs, strict=True):
            scored = sorted(tf, key=lambda w: -tf[w] * math.log(1 + n / df[w]))
            r.terms = scored[:12]
        if self.regions:
            vecs = self.embedder.embed([f"{r.path}. {r.text[:2000]}" for r in self.regions])
            for r, v in zip(self.regions, vecs, strict=True):
                r.vector = v
        self.build_seconds = round(time.time() - t0, 2)

    def summary(self) -> dict[str, Any]:
        roles = Counter(r.role for r in self.regions)
        return {
            "documents": len(self.doc_titles),
            "regions": len(self.regions),
            "roles": {k: roles[k] for k in ROLES if roles[k]},
            "build_seconds": self.build_seconds,
        }

    # --- per answer -------------------------------------------------------------------------

    def _region_of(self, passage: str) -> Region | None:
        p = _norm(passage)[:160]
        for r in self.regions:
            if p and p in _norm(r.text):
                return r
        return None

    def _drill(self, r: Region) -> tuple[list[str], np.ndarray]:
        if r.passages is None:
            r.passages = _passages(r.text) or [r.text[:1500]]
            r.passage_vectors = self.embedder.embed(r.passages)
        assert r.passage_vectors is not None
        return r.passages, r.passage_vectors

    def coverage(
        self, question: str, delivered: list[str], answer: str | None = None, retrieved: list[str] | None = None
    ) -> dict[str, Any]:
        """Regions this question should have drawn on but the delivered evidence didn't come
        from, with the best passage in each. Fast: one embedding of the question, a few
        thousand dot products, and passage embeddings only inside gap regions."""
        if not self.regions:
            return {"available": False, "gaps": []}
        needs: tuple[str, ...] = ()
        kind = "relevant passages"
        for pat, roles, label in _Q_PATTERNS:
            if pat.search(question):
                needs, kind = roles, label
                break
        q = self.embedder.embed([question])[0]
        delivered_regions = [r for r in (self._region_of(p) for p in delivered) if r is not None]
        covered = {r.rid for r in delivered_regions}

        # Which documents is the question about? Named in the question, else where the evidence came from.
        qw = set(_words(question))
        named = {
            d
            for d, title in self.doc_titles.items()
            if d.lower() in question.lower() or qw & set(_words(title)[:3])
        }
        docs = named or {r.document for r in delivered_regions} or set(self.doc_titles)
        pool = [r for r in self.regions if r.document in docs]

        def rel(r: Region) -> float:
            assert r.vector is not None
            lex = len(qw & set(r.terms)) / (len(qw) or 1)
            return float(r.vector @ q) + 0.3 * lex

        scored = sorted(((rel(r), r) for r in pool), key=lambda x: -x[0])
        delivered_best = max((rel(r) for r in delivered_regions), default=0.0)
        if delivered:
            dv = self.embedder.embed(delivered[:10])
            delivered_passage_best = float((dv @ q).max())
        else:
            delivered_passage_best = 0.0

        candidates: list[tuple[str, Region, float]] = []
        if "overview" not in needs:  # for "what is X", every region mentions X: roles decide
            for s, r in scored[:4]:
                if r.rid not in covered and s >= delivered_best - 0.02:
                    candidates.append(("relevant", r, s))
        for role in needs:
            of_role = [(s, r) for s, r in scored if r.role == role and r.rid not in covered]
            if role == "overview":  # what a document is about is stated near its start
                of_role.sort(key=lambda x: -(x[0] + 0.3 * (1 - x[1].position)))
            # The role counts as covered only if the evidence came from about the best region for it.
            have = max((rel(r) for r in delivered_regions if r.role == role), default=None)
            if have is not None and (not of_role or have >= of_role[0][0]):
                continue
            for s, r in of_role[:2]:
                candidates.append((role, r, s))

        gaps, seen, qualifying = [], set(), 0
        for why, r, _s in candidates:
            if r.rid in seen:
                continue
            seen.add(r.rid)
            passages, pv = self._drill(r)
            sims = pv @ q
            i = int(np.argmax(sims))
            best_sim = float(sims[i])
            qualifies = why in {"exceptions", "groups"} and kind in {"an amount", "when it applies"}
            if best_sim < 0.5 * delivered_passage_best:  # e.g. a document's one-line source note
                continue
            answers = why == "overview" or (why != "relevant" and best_sim >= delivered_passage_best - 0.01)
            answers = answers or (why == "relevant" and best_sim >= delivered_passage_best + 0.03)
            if not (answers or qualifies):
                continue
            if not answers:
                if qualifying:  # one "may qualify" note is enough
                    continue
                qualifying += 1
            rank = next(
                (
                    k
                    for k, t in enumerate(retrieved or [], 1)
                    if _norm(t)[:160] and _norm(t)[:160] in _norm(r.text)
                ),
                None,
            )
            gaps.append(
                {
                    "status": f"retrieved at #{rank}, left out of the prompt" if rank else "never retrieved",
                    "region": r.path,
                    "document": r.document,
                    "heading": r.heading,
                    "role": r.role,
                    "reason": "needed role" if why != "relevant" else "relevant",
                    "effect": "may qualify the answer" if qualifies and not answers else "may answer this",
                    "passage": passages[i][:400],
                    "similarity": round(best_sim, 3),
                    "delivered_similarity": round(delivered_passage_best, 3),
                }
            )
            if len(gaps) >= 3:
                break
        return {
            "available": True,
            "question_needs": kind,
            "roles_needed": list(needs),
            "delivered_regions": sorted({r.path for r in delivered_regions}),
            "gaps": gaps,
        }
