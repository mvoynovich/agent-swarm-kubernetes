"""Gateway Prometheus metrics (docs/design.md, "Metrics")."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from .budget import BudgetState


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None):
        self.registry = registry or CollectorRegistry()
        r = self.registry
        labels = ["team", "swarm", "provider"]
        self.requests = Counter(
            "as_requests", "Chat requests by HTTP status", [*labels, "code"], registry=r
        )
        self.tokens = Counter(
            "as_tokens_used",
            "Tokens the provider or mock actually returned",
            [*labels, "kind"],
            registry=r,
        )
        self.remaining = Gauge("as_budget_remaining", "limit - reserved - used", labels, registry=r)
        self.overshoot = Gauge(
            "as_budget_overshoot_tokens", "max(0, consumed - limit)", labels, registry=r
        )
        self.latency = Histogram(
            "as_llm_latency_seconds",
            "Upstream call latency",
            labels,
            registry=r,
            buckets=(0.1, 0.25, 0.5, 1, 1.5, 2, 3, 4, 6, 8, 12, 20, 30, 60),
        )
        self.info = Gauge("as_gateway_info", "Gateway configuration", ["budget_mode"], registry=r)

    def budget(self, team: str, swarm: str, provider: str, st: BudgetState) -> None:
        self.remaining.labels(team, swarm, provider).set(st.remaining)
        self.overshoot.labels(team, swarm, provider).set(st.overshoot)

    def forget(self, team: str, swarm: str, providers: tuple[str, ...]) -> None:
        """Drop a deleted swarm's gauge series so they don't linger."""
        for provider in providers:
            for g in (self.remaining, self.overshoot):
                try:
                    g.remove(team, swarm, provider)
                except KeyError:
                    pass
