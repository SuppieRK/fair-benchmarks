"""Closed-loop scheduling limits frozen in the workload profile."""

from dataclasses import dataclass


@dataclass(frozen=True)
class IdleLimits:
    max_client_idle_percent: int = 20
    max_client_idle_gap_ns: int = 250_000_000

    @classmethod
    def from_profile(cls, profile, *, required=False):
        fields = {}
        for key in vars(cls()):
            if key in profile:
                fields[key] = profile[key]
            elif required:
                raise ValueError(f"Missing client scheduling limit {key}")
        limits = cls(**fields)
        if (
            type(limits.max_client_idle_percent) is not int
            or not 0 <= limits.max_client_idle_percent < 100
            or type(limits.max_client_idle_gap_ns) is not int
            or limits.max_client_idle_gap_ns <= 0
        ):
            raise ValueError("Invalid closed-loop scheduling limits")
        return limits

    def accepts(self, idle, longest, duration):
        return (
            idle * 100 <= duration * self.max_client_idle_percent
            and longest <= self.max_client_idle_gap_ns
        )
