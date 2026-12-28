"""A run's limits and what it has used of them (D11)."""

import time
from dataclasses import asdict, dataclass, replace

from agentloop.config import LimitsConfig
from agentloop.llm.client import Usage as LLMUsage
from agentloop.models import LimitsIn


@dataclass
class Limits:
    steps: int
    tokens: int
    time_seconds: int

    @classmethod
    def of(cls, defaults: LimitsConfig, given: LimitsIn | dict | None = None) -> "Limits":
        """The configured limits, with what the request gives in their place."""
        if isinstance(given, LimitsIn):
            given = given.model_dump(exclude_none=True)
        return cls(**{**defaults.model_dump(), **(given or {})})

    def replaced(self, given: LimitsIn) -> "Limits":
        """These limits, with the ones given in their place."""
        return replace(self, **given.model_dump(exclude_none=True))

    def to_dict(self) -> dict:
        return asdict(self)


class Usage:
    """Steps completed, tokens of every response, and seconds spent running."""

    def __init__(self, steps: int = 0, tokens: int = 0, time_seconds: float = 0.0):
        self.steps = steps
        self.tokens = tokens
        self._seconds = time_seconds
        self._since: float | None = None  # when the run last started running

    @classmethod
    def from_dict(cls, data: dict | None) -> "Usage":
        return cls(**(data or {}))

    def add(self, usage: LLMUsage) -> None:
        """Input read from the cache is not counted: every step sends the conversation again,
        and nearly all of it is that. Input written to the cache is counted."""
        self.tokens += (usage["input_tokens"] + usage.get("cache_creation_input_tokens", 0)
                        + usage["output_tokens"])

    def start(self) -> None:
        if self._since is None:
            self._since = time.monotonic()

    def stop(self) -> None:
        if self._since is not None:
            self._seconds += time.monotonic() - self._since
            self._since = None

    @property
    def time_seconds(self) -> float:
        running = 0.0 if self._since is None else time.monotonic() - self._since
        return self._seconds + running

    def to_dict(self) -> dict:
        return {"steps": self.steps, "tokens": self.tokens,
                "time_seconds": round(self.time_seconds, 3)}


def check(usage: Usage, limits: Limits) -> str | None:
    """The pause_reason of the first limit reached, or None."""
    if usage.steps >= limits.steps:
        return "limit_steps"
    return check_shared(usage, limits)


def check_shared(usage: Usage, limits: Limits) -> str | None:
    """check for the limits a run shares with its children: all but the steps."""
    if usage.tokens >= limits.tokens:
        return "limit_tokens"
    if usage.time_seconds >= limits.time_seconds:
        return "limit_time"
    return None
