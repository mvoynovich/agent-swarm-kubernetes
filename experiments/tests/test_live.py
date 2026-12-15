from experiments.live import _summary, prompts


def test_prompts_are_deterministic_and_distinct():
    a, b = prompts(40), prompts(40)
    assert a == b
    assert len(a) == 40 and len(set(a)) == 40
    assert a[0].startswith("Support ticket #1:")


def _row(i, lat, ct, status=200, finish="stop"):
    return {
        "i": i,
        "status": status,
        "latency_s": lat,
        "prompt_tokens": 200,
        "completion_tokens": ct,
        "finish_reason": finish,
    }


def test_summary_quantiles_and_errors():
    rows = [_row(i, float(i), 100 + i) for i in range(1, 21)]  # latencies 1..20
    rows[-1]["finish_reason"] = "length"
    rows.append({"i": 21, "status": 503, "latency_s": 0.1, "error": "cap"})
    s = _summary(rows)
    assert (s["calls"], s["ok"], s["errors"]) == (21, 20, 1)
    assert s["latency_p50_s"] == 11.0  # index int(0.5 * 20) = 10 -> 11
    assert s["latency_p95_s"] == 20.0  # index 19
    assert s["completion_tokens_median"] == 110.5
    assert s["truncated_at_max_tokens"] == 1


def test_summary_all_failed():
    s = _summary([{"i": 1, "status": 502, "latency_s": 1.0, "error": "x"}])
    assert s["ok"] == 0 and s["latency_p50_s"] is None
