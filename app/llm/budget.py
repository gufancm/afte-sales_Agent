"""A shared allowance for all adapter calls in one graph execution, including retries."""
from contextvars import ContextVar
from dataclasses import dataclass

from app.observability import metrics as M


class ModelLimitExceeded(RuntimeError):
    pass


@dataclass
class Allowance:
    tokens: int
    calls: int

    def reserve(self, amount):
        # No await between checking and reserving, including concurrent graph branches.
        kind = "calls" if self.calls < 1 else "tokens" if amount > self.tokens else None
        if kind:
            M.MODEL_LIMIT.labels(kind=kind).inc()
            raise ModelLimitExceeded(kind)
        self.calls -= 1
        self.tokens -= amount

    def settle(self, reserved, usage):
        # Timeouts and providers without usage keep their full reservation.
        used = usage.get("total_tokens")
        if isinstance(used, int) and used > 0:
            self.tokens += reserved - used


current_allowance: ContextVar[Allowance | None] = ContextVar("model_allowance", default=None)


def usage_dict(response):
    raw = getattr(response, "usage", None)
    if raw is None:
        return {}
    values = raw if isinstance(raw, dict) else raw.model_dump()
    result = {}
    for dest, alt in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        value = values.get(dest, values.get(alt))
        if isinstance(value, int) and value >= 0:
            result[dest] = value
    total = values.get("total_tokens")
    if isinstance(total, int) and total > 0:
        result["total_tokens"] = max(total, sum(result.values()))
    elif len(result) == 2:
        result["total_tokens"] = sum(result.values())
    return result
