def test_superscript_units_match_flattened_ones() -> None:
    # Labels flatten m² to "m 2"; model answers often write "m²". Same unit, and "1.73" is part of it.
    from wittgenstein.live.quantities import quantities

    src = [(x.value, x.unit) for x in quantities("eGFR between 30 to 45 mL/minute/1.73 m 2 (2.4)")]
    ans = [(x.value, x.unit) for x in quantities("an eGFR between 30 to 45 mL/min/1.73 m².")]
    assert ("30", "ml/min/1.73m2") in ans and ("45", "ml/min/1.73m2") in ans
    assert all(v != "1.73" for v, _ in ans)
    assert set(ans) <= set(src)
    assert [(x.value, x.unit) for x in quantities("500 mg/m²")] == [("500", "mg/m2")]


def test_inline_bullets_split_into_sentences() -> None:
    # Flattened drug-label highlights keep " o " / "•" between items; each item is its own sentence.
    from wittgenstein.ingestion.parser import split_sentences

    t = (
        "Assess renal function (2.4) o Initiation is not recommended between 30 to 45 (2.4) "
        "o Assess risk/benefit of continuing if eGFR falls below 45 (2.4) • Discontinue below 30. "
        "Take one or two o clock."
    )
    got = [s for s, a, b in split_sentences(t)]
    assert got == [
        "Assess renal function (2.4)",
        "Initiation is not recommended between 30 to 45 (2.4)",
        "Assess risk/benefit of continuing if eGFR falls below 45 (2.4)",
        "Discontinue below 30.",
        "Take one or two o clock.",
    ]
    assert all(t[a:b] == s for s, a, b in split_sentences(t))


def test_clause_does_not_end_inside_a_number() -> None:
    from wittgenstein.live.text_artifacts import _clause_after

    assert (
        _clause_after("if egfr falls below 45 ml/minute/1.73 m 2. next", 2)
        == "egfr falls below 45 ml/minute/1.73 m 2"
    )
    assert _clause_after("if the dose exceeds 2,000 mg, stop", 2) == "the dose exceeds 2,000 mg"
