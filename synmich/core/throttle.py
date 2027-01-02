"""Adaptive concurrency/pacing throttle for overloaded Synology NAS responses."""

from __future__ import annotations

import logging
import random
import threading
import time

log = logging.getLogger("synmich")


class AdaptiveThrottle:
    """Thread-safe adaptive pacing when a server returns HTTP 429/502/503/504.

    Starts at 0s overhead. On overload responses, backs off exponentially up to
    `max_delay_s` and applies a short shared cooldown across workers so parallel
    threads do not keep hammering a struggling NAS in lockstep. Gradually
    recovers toward 0s after sustained consecutive successes.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        initial_delay_s: float = 0.5,
        max_delay_s: float = 15.0,
        recovery_threshold: int = 20,
    ):
        self.enabled = enabled
        self.initial_delay_s = initial_delay_s
        self.max_delay_s = max_delay_s
        self.recovery_threshold = max(1, recovery_threshold)
        self._lock = threading.Lock()
        self.current_delay_s: float = 0.0
        self.consecutive_ok: int = 0
        self.overload_events: int = 0
        self._cooldown_until: float = 0.0

    def before_request(self) -> float:
        """Sleep if throttled; returns the seconds waited."""
        if not self.enabled:
            return 0.0
        with self._lock:
            now = time.monotonic()
            cooldown = max(0.0, self._cooldown_until - now)
            delay = self.current_delay_s
        wait = max(cooldown, delay)
        if wait <= 0.0:
            return 0.0
        jittered = wait + random.uniform(0.0, min(0.5, wait * 0.2))
        time.sleep(jittered)
        return jittered

    def on_overload(self, status_code: int = 502) -> float:
        """Record an HTTP 429/502/503/504 overload signal and raise pacing delay."""
        if not self.enabled:
            return 0.0
        with self._lock:
            self.overload_events += 1
            self.consecutive_ok = 0
            if self.current_delay_s <= 0.0:
                self.current_delay_s = self.initial_delay_s
            else:
                self.current_delay_s = min(self.max_delay_s, self.current_delay_s * 2.0)
            cooldown_s = min(10.0, self.current_delay_s)
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + cooldown_s)
            new_delay = self.current_delay_s
            events = self.overload_events
        if events == 1 or events % 10 == 0:
            log.info(
                "Adaptive throttle engaged after HTTP %s (pacing=%.1fs, events=%d)",
                status_code,
                new_delay,
                events,
            )
        return new_delay

    def on_success(self) -> float:
        """Record a healthy response and gradually ramp back up to full speed."""
        if not self.enabled:
            return 0.0
        with self._lock:
            if self.current_delay_s <= 0.0:
                return 0.0
            self.consecutive_ok += 1
            if self.consecutive_ok >= self.recovery_threshold:
                self.consecutive_ok = 0
                next_delay = self.current_delay_s / 2.0
                self.current_delay_s = 0.0 if next_delay < 0.25 else next_delay
            return self.current_delay_s
