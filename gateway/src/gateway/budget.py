"""Budget and spend-cap accounting in Redis (docs/design.md, "Budget enforcement").

The gateway is the only writer of these keys. Admission and settlement are each one Lua
script, so concurrent requests see a consistent budget.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from enum import Enum

from redis.asyncio import Redis

from .config import BudgetMode

SPEND_KEY = "as:global:spend"  # micro-USD: settled cost plus in-flight worst-case reservations
MICRO = 1_000_000


def budget_key(team: str, swarm: str) -> str:
    return f"as:{team}:{swarm}:budget"


def estimate_prompt_tokens(prompt_chars: int) -> int:
    """Pessimistic live-provider estimate that needs no tokenizer."""
    return math.ceil(prompt_chars / 3)


class Admission(Enum):
    OK = 1
    BUDGET_EXHAUSTED = 0
    UNKNOWN_SWARM = -1
    SPEND_CAP = -2


# KEYS[1] budget hash, KEYS[2] spend counter
# ARGV[1] mode, ARGV[2] tokens to reserve, ARGV[3] micro-USD to reserve (0 = mock),
# ARGV[4] spend cap in micro-USD
# Returns {code, gen}: gen identifies this budget instance, so a late settle can't hit a
# budget that a PUT has replaced since.
_ADMIT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return {-1, ''} end
local b = redis.call('HMGET', KEYS[1], 'limit', 'reserved', 'used', 'exhausted', 'gen')
local limit, reserved, used = tonumber(b[1]), tonumber(b[2]), tonumber(b[3])
local need = tonumber(ARGV[2])
local fits
if b[4] == '1' then
  fits = false
elseif ARGV[1] == 'reservation' then
  fits = used + reserved + need <= limit
else
  fits = used < limit
end
if not fits then
  redis.call('HSET', KEYS[1], 'exhausted', 1)
  return {0, b[5] or ''}
end
local cost = tonumber(ARGV[3])
if cost > 0 then
  local spend = tonumber(redis.call('GET', KEYS[2]) or '0')
  if spend + cost > tonumber(ARGV[4]) then return {-2, b[5] or ''} end
  redis.call('INCRBY', KEYS[2], cost)
end
if ARGV[1] == 'reservation' then redis.call('HINCRBY', KEYS[1], 'reserved', need) end
return {1, b[5] or ''}
"""

# KEYS[1] budget hash, KEYS[2] spend counter
# ARGV[1] tokens to release from `reserved`, ARGV[2] tokens to add to `used`,
# ARGV[3] tokens to add to `consumed`, ARGV[4] micro-USD delta for the spend counter,
# ARGV[5] the budget generation the call was admitted under.
# Returns {limit, reserved, used, consumed}, or {} if the budget was deleted or replaced
# meanwhile (the spend delta is still applied: money is platform-wide).
_SETTLE = """
local delta = tonumber(ARGV[4])
if delta ~= 0 then redis.call('INCRBY', KEYS[2], delta) end
if redis.call('HGET', KEYS[1], 'gen') ~= ARGV[5] then return {} end
redis.call('HINCRBY', KEYS[1], 'reserved', -tonumber(ARGV[1]))
redis.call('HINCRBY', KEYS[1], 'used', tonumber(ARGV[2]))
redis.call('HINCRBY', KEYS[1], 'consumed', tonumber(ARGV[3]))
return redis.call('HMGET', KEYS[1], 'limit', 'reserved', 'used', 'consumed')
"""

# KEYS[1] budget hash; ARGV[1] tokens. Self-report usage: only touches an existing budget.
_REPORT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HINCRBY', KEYS[1], 'used', tonumber(ARGV[1]))
return 1
"""


@dataclass(frozen=True)
class BudgetState:
    limit: int
    reserved: int
    used: int
    consumed: int
    exhausted: bool
    llm: str

    @property
    def remaining(self) -> int:
        return self.limit - self.reserved - self.used

    @property
    def overshoot(self) -> int:
        return max(0, self.consumed - self.limit)

    def as_dict(self) -> dict:
        return {
            "limit": self.limit,
            "reserved": self.reserved,
            "used": self.used,
            "consumed": self.consumed,
            "remaining": self.remaining,
            "overshoot": self.overshoot,
            "exhausted": self.exhausted,
            "llm": self.llm,
        }


@dataclass(frozen=True)
class Ticket:
    """What one admitted call holds until it is settled."""

    team: str
    swarm: str
    tokens: int  # tokens held in `reserved` (0 outside reservation mode)
    cost_micro: int  # micro-USD held against the spend cap (0 for the mock)
    gen: str  # budget generation admitted under


class BudgetStore:
    def __init__(self, redis: Redis, mode: BudgetMode, spend_cap_usd: float):
        self.redis = redis
        self.mode = mode
        self.spend_cap_micro = round(spend_cap_usd * MICRO)
        self._admit = redis.register_script(_ADMIT)
        self._settle = redis.register_script(_SETTLE)
        self._report = redis.register_script(_REPORT)

    # --- admin ---------------------------------------------------------------

    async def put(self, team: str, swarm: str, token_limit: int, llm: str) -> BudgetState:
        key = budget_key(team, swarm)
        fields = {
            "limit": token_limit,
            "reserved": 0,
            "used": 0,
            "consumed": 0,
            "exhausted": 0,
            "llm": llm,
            "gen": uuid.uuid4().hex,
        }
        async with self.redis.pipeline(transaction=True) as p:
            p.delete(key)
            p.hset(key, mapping=fields)
            await p.execute()
        return await self.get(team, swarm)  # type: ignore[return-value]

    async def get(self, team: str, swarm: str) -> BudgetState | None:
        h = await self.redis.hgetall(budget_key(team, swarm))
        if not h:
            return None
        h = {
            k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
            for k, v in h.items()
        }
        return BudgetState(
            limit=int(h.get("limit", 0)),
            reserved=int(h.get("reserved", 0)),
            used=int(h.get("used", 0)),
            consumed=int(h.get("consumed", 0)),
            exhausted=h.get("exhausted") == "1",
            llm=h.get("llm", "mock"),
        )

    async def delete(self, team: str, swarm: str) -> bool:
        return bool(await self.redis.delete(budget_key(team, swarm)))

    async def spend_micro(self) -> int:
        return int(await self.redis.get(SPEND_KEY) or 0)

    async def reset_spend(self) -> None:
        await self.redis.delete(SPEND_KEY)

    # --- call path -----------------------------------------------------------

    async def admit(
        self, team: str, swarm: str, reserve_tokens: int, cost_micro: int
    ) -> tuple[Admission, Ticket | None]:
        """Check (and in reservation mode, reserve) before forwarding a call."""
        code, gen = await self._admit(
            keys=[budget_key(team, swarm), SPEND_KEY],
            args=[self.mode.value, reserve_tokens, cost_micro, self.spend_cap_micro],
        )
        result = Admission(int(code))
        if result is not Admission.OK:
            return result, None
        held = reserve_tokens if self.mode is BudgetMode.RESERVATION else 0
        gen = gen.decode() if isinstance(gen, bytes) else gen
        return result, Ticket(team, swarm, held, cost_micro, gen)

    async def settle_usage(
        self, t: Ticket, prompt_tokens: int, completion_tokens: int, actual_cost_micro: int
    ) -> BudgetState | None:
        """The provider returned usage: charge it and release the rest of the hold."""
        actual = prompt_tokens + completion_tokens
        to_used = 0 if self.mode is BudgetMode.SELF_REPORT else actual
        return await self._run_settle(
            t, t.tokens, to_used, actual, actual_cost_micro - t.cost_micro
        )

    async def settle_error(self, t: Ticket) -> BudgetState | None:
        """Provider answered with an HTTP error: release everything, charge nothing."""
        return await self._run_settle(t, t.tokens, 0, 0, -t.cost_micro)

    async def settle_unknown(self, t: Ticket) -> BudgetState | None:
        """Timeout or dropped connection: billing unknown, so charge the full hold."""
        return await self._run_settle(t, t.tokens, t.tokens, t.tokens, 0)

    async def report_usage(self, team: str, swarm: str, tokens: int) -> bool:
        """Worker usage report. Applied to `used` only in self-report mode."""
        if self.mode is not BudgetMode.SELF_REPORT:
            return False
        return bool(await self._report(keys=[budget_key(team, swarm)], args=[tokens]))

    async def _run_settle(
        self, t: Ticket, release: int, to_used: int, to_consumed: int, spend_delta: int
    ) -> BudgetState | None:
        r = await self._settle(
            keys=[budget_key(t.team, t.swarm), SPEND_KEY],
            args=[release, to_used, to_consumed, spend_delta, t.gen],
        )
        if not r:
            return None
        limit, reserved, used, consumed = (int(x) for x in r)
        return BudgetState(limit, reserved, used, consumed, exhausted=False, llm="")
