import os

import pytest
from redis import Redis

from producer.seed import Burst, main, parse_bursts, rate_bursts, seed, seed_shaped

URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6390/12")
STREAM, META = "as:team-a:s1:tasks", "as:team-a:s1:meta"


@pytest.fixture
def r():
    c = Redis.from_url(URL, decode_responses=True)
    try:
        c.ping()
    except Exception:  # pragma: no cover
        pytest.skip(f"no Redis at {URL}")
    c.flushdb()
    yield c
    c.flushdb()
    c.close()


def test_seed_writes_meta_group_and_tasks(r):
    assert seed(r, "team-a", "s1", "Summarize ticket {i}", 1200, max_tokens=64)
    assert r.hget(META, "total_tasks") == "1200" and r.hget(META, "seeded_at")
    assert r.xlen(STREAM) == 1200
    (g,) = r.xinfo_groups(STREAM)
    assert g["name"] == "workers" and g["lag"] == 1200
    first, last = r.xrange(STREAM, count=1)[0][1], r.xrevrange(STREAM, count=1)[0][1]
    assert first == {"task_id": "t-000001", "prompt": "Summarize ticket 1", "max_tokens": "64"}
    assert last["task_id"] == "t-001200"


def test_seed_is_idempotent(r):
    assert seed(r, "team-a", "s1", "g {i}", 10)
    assert not seed(r, "team-a", "s1", "g {i}", 10)
    assert r.xlen(STREAM) == 10


def test_total_written_before_first_xadd(r, monkeypatch):
    seen = []
    orig = Redis.pipeline

    def spy(self, *a, **k):
        seen.append(self.hget(META, "total_tasks"))
        return orig(self, *a, **k)

    monkeypatch.setattr(Redis, "pipeline", spy)
    seed(r, "team-a", "s1", "g {i}", 3)
    assert seen and seen[0] == "3"


def test_shaped_bursts_timing_and_ids(r):
    t = [0.0]
    sleeps = []

    def sleep(d):
        sleeps.append(round(d, 6))
        t[0] += d

    bursts = parse_bursts("100:2,0:3")
    assert bursts == [Burst(0, 3), Burst(100, 2)]
    assert seed_shaped(r, "team-a", "s1", "g {i}", bursts, sleep=sleep, clock=lambda: t[0])
    assert sleeps == [100.0]
    assert r.hget(META, "total_tasks") == "5"
    assert [f["task_id"] for _, f in r.xrange(STREAM)] == [f"t-00000{i}" for i in range(1, 6)]


def test_rate_bursts():
    assert rate_bursts(3, 2.0) == [Burst(0, 1), Burst(0.5, 1), Burst(1.0, 1)]


@pytest.mark.parametrize("spec", ["", "0:0", "-1:5", "x"])
def test_bad_bursts(spec):
    with pytest.raises(ValueError):
        parse_bursts(spec)


def test_cli(r, capsys):
    assert main(["--redis-url", URL, "--swarm", "team-a/s1", "--count", "4"]) == 0
    assert "seeded 4" in capsys.readouterr().out
    assert main(["--redis-url", URL, "--swarm", "team-a/s1", "--count", "4"]) == 3
    assert r.xlen(STREAM) == 4


def test_seed_resumes_partial_seeding(r):
    # An earlier seeding claimed total_tasks=10 and died after 4 XADDs.
    from producer.seed import add_tasks, claim_seeding, ensure_group

    ensure_group(r, STREAM)
    claim_seeding(r, META, 10)
    add_tasks(r, STREAM, "g {i}", 1, 4, 64)
    assert seed(r, "team-a", "s1", "g {i}", 10, max_tokens=64)
    ids = [f["task_id"] for _, f in r.xrange(STREAM)]
    assert ids == [f"t-{i:06d}" for i in range(1, 11)]
    assert not seed(r, "team-a", "s1", "g {i}", 10)


@pytest.mark.parametrize(
    "args",
    [
        ["--swarm", "team-a/s1", "--count", "0"],
        ["--swarm", "team-a/s1", "--count", "-3"],
        ["--swarm", "team-a/s1", "--count", "5", "--rate", "0"],
        ["--swarm", "team-a/s1", "--bursts", "0:5", "--rate", "2"],
        ["--swarm", "team-a/s1", "--count", "5", "--max-tokens", "0"],
        ["--swarm", "team-a", "--count", "5"],
        ["--swarm", "Team/s1", "--count", "5"],
        ["--swarm", "a/b:c", "--count", "5"],
    ],
)
def test_cli_rejects_bad_args(args):
    with pytest.raises(SystemExit) as e:
        main(["--redis-url", URL, *args])
    assert e.value.code == 2
