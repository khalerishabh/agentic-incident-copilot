import asyncio
import random
import time
from dataclasses import dataclass, field

SUPPORTED_FAULTS = {
    "latency": {"delay_ms": 800, "probability": 1.0},
    "error_rate": {"probability": 0.3, "status": 500},
    "memory_leak": {"kb_per_request": 512},
    "cpu_burn": {"ms_per_request": 200},
}


class InjectedFailure(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message


@dataclass
class ChaosState:
    active: dict[str, dict] = field(default_factory=dict)
    _leak: list[bytes] = field(default_factory=list)

    def enable(self, fault: str, params: dict | None = None) -> dict:
        if fault not in SUPPORTED_FAULTS:
            raise KeyError(fault)
        defaults = SUPPORTED_FAULTS[fault]
        merged = dict(defaults)
        for key, value in (params or {}).items():
            if key not in defaults:
                raise ValueError(f"{fault} has no parameter {key!r}; known: {sorted(defaults)}")
            try:
                merged[key] = type(defaults[key])(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a number") from exc
        self.active[fault] = merged
        return merged

    def disable(self, fault: str) -> None:
        self.active.pop(fault, None)
        if fault == "memory_leak":
            self._leak.clear()

    async def before_request(self) -> None:
        lat = self.active.get("latency")
        if lat and random.random() < lat["probability"]:
            await asyncio.sleep(lat["delay_ms"] / 1000)

        cpu = self.active.get("cpu_burn")
        if cpu:
            end = time.perf_counter() + cpu["ms_per_request"] / 1000
            while time.perf_counter() < end:
                pass

        leak = self.active.get("memory_leak")
        if leak:
            # Written, not zero-filled: zeroed allocations are mapped lazily by the OS and
            # never show up in resident memory, so the leak would be invisible.
            self._leak.append(b"\x01" * (leak["kb_per_request"] * 1024))

        err = self.active.get("error_rate")
        if err and random.random() < err["probability"]:
            raise InjectedFailure(err["status"], "internal processing error")


chaos = ChaosState()
