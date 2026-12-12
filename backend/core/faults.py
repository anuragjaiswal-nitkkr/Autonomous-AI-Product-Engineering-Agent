"""Fault injection: deliberately make things fail, to prove the system recovers.

A fault is "armed" either forever or for N occurrences:

    FAULTS="llm_timeout"          -> every LLM attempt times out
    FAULTS="llm_rate_limit:3"     -> the next 3 LLM attempts get HTTP 429, then normal again
    FAULTS="db_error:1,tool_error" -> several faults at once

The code that owns each risky operation asks `faults.should_fire("<kind>")` right before
doing it, and if True behaves exactly as if the real failure had happened.
"""

KNOWN_FAULTS: frozenset[str] = frozenset(
    {"llm_timeout", "llm_invalid_json", "llm_rate_limit", "tool_error", "db_error"}
)


class FaultInjector:
    def __init__(self, spec: str = "") -> None:
        # kind -> remaining occurrences (None = forever)
        self._armed: dict[str, int | None] = {}
        for part in (piece.strip() for piece in spec.split(",")):
            if not part:
                continue
            kind, _, count_text = part.partition(":")
            self.arm(kind.strip(), int(count_text) if count_text else None)

    def arm(self, kind: str, times: int | None = None) -> None:
        """Arm a fault for `times` occurrences, or forever if times is None."""
        if kind not in KNOWN_FAULTS:
            raise ValueError(f"unknown fault '{kind}', expected one of {sorted(KNOWN_FAULTS)}")
        if times is not None and times < 1:
            raise ValueError("times must be at least 1")
        self._armed[kind] = times

    def disarm(self, kind: str) -> None:
        self._armed.pop(kind, None)

    def clear(self) -> None:
        self._armed.clear()

    def active(self) -> dict[str, int | None]:
        return dict(self._armed)

    def should_fire(self, kind: str) -> bool:
        """True if `kind` is armed; uses up one occurrence when a count was given."""
        if kind not in self._armed:
            return False
        remaining = self._armed[kind]
        if remaining is not None:
            if remaining <= 1:
                del self._armed[kind]
            else:
                self._armed[kind] = remaining - 1
        return True


class InjectedFault(Exception):
    """Raised by code paths that simulate a failure because a fault was armed."""
