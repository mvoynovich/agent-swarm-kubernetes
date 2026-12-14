import math
import statistics

from gateway.config import Settings
from gateway.providers import MockProvider


def msgs(i):
    return [{"role": "user", "content": f"Summarize support ticket {i}"}]


def test_same_seed_same_sequence():
    a, b = MockProvider(Settings(mock_seed=7)), MockProvider(Settings(mock_seed=7))
    assert [a.sample("s", msgs(i), 256) for i in range(50)] == [
        b.sample("s", msgs(i), 256) for i in range(50)
    ]


def test_different_seed_differs():
    a, b = MockProvider(Settings(mock_seed=1)), MockProvider(Settings(mock_seed=2))
    assert [a.sample("s", msgs(i), 256) for i in range(20)] != [
        b.sample("s", msgs(i), 256) for i in range(20)
    ]


def test_latency_matches_configured_lognormal():
    m = MockProvider(Settings(mock_latency_median_s=2.0, mock_latency_sigma=0.5))
    lat = [m.sample("s", msgs(i), 256)[0] for i in range(5000)]
    logs = [math.log(x) for x in lat]
    assert abs(statistics.median(lat) - 2.0) < 0.1
    assert abs(statistics.stdev(logs) - 0.5) < 0.03


def test_completion_tokens_capped_and_median():
    m = MockProvider(Settings())
    toks = [m.sample("s", msgs(i), 256)[1] for i in range(5000)]
    assert max(toks) <= 256 and min(toks) >= 1
    assert abs(statistics.median(toks) - 150) < 8
    assert all(t <= 64 for t in (m.sample("s", msgs(i), 64)[1] for i in range(200)))


def test_error_injection_rate():
    m = MockProvider(Settings(mock_error_rate=0.2))
    fails = sum(m.sample("s", msgs(i), 256)[2] for i in range(5000))
    assert abs(fails / 5000 - 0.2) < 0.02
