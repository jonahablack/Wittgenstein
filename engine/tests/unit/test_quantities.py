def test_superscript_units_match_flattened_ones() -> None:
    # Labels flatten m² to "m 2"; model answers often write "m²". Same unit, and "1.73" is part of it.
    from wittgenstein.live.quantities import quantities

    src = [(x.value, x.unit) for x in quantities("eGFR between 30 to 45 mL/minute/1.73 m 2 (2.4)")]
    ans = [(x.value, x.unit) for x in quantities("an eGFR between 30 to 45 mL/min/1.73 m².")]
    assert ("30", "ml/min/1.73m2") in ans and ("45", "ml/min/1.73m2") in ans
    assert all(v != "1.73" for v, _ in ans)
    assert set(ans) <= set(src)
    assert [(x.value, x.unit) for x in quantities("500 mg/m²")] == [("500", "mg/m2")]
