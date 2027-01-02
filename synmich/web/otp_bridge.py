"""Thread-safe 2FA OTP bridge between Synology login workers and the Web UI."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class OTPChallenge:
    challenge_id: str
    username: str
    created_at: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    code: str = ""
    cancelled: bool = False


class OTPBridge:
    """Blocks a background Synology login worker until the browser submits the OTP."""

    def __init__(self, timeout_seconds: float = 180.0):
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._challenges: Dict[str, OTPChallenge] = {}

    def request_otp(self, username: str) -> str:
        """Passed as `otp_provider` to `SynologyClient.login()`."""
        cid = uuid.uuid4().hex[:12]
        challenge = OTPChallenge(challenge_id=cid, username=username)
        with self._lock:
            self._challenges[cid] = challenge
        try:
            finished = challenge.event.wait(timeout=self.timeout_seconds)
            if not finished or challenge.cancelled:
                return ""
            return challenge.code.strip()
        finally:
            with self._lock:
                self._challenges.pop(cid, None)

    def submit_otp(self, challenge_id: str, code: str) -> bool:
        with self._lock:
            ch = self._challenges.get(challenge_id)
            if ch is None:
                return False
            ch.code = (code or "").strip()
            ch.cancelled = False
            ch.event.set()
            return True

    def cancel_otp(self, challenge_id: str) -> bool:
        with self._lock:
            ch = self._challenges.get(challenge_id)
            if ch is None:
                return False
            ch.cancelled = True
            ch.code = ""
            ch.event.set()
            return True

    def cancel_all(self) -> int:
        """Cancel and unblock every pending 2FA OTP wait (on job stop or shutdown)."""
        with self._lock:
            challenges = list(self._challenges.values())
            for ch in challenges:
                ch.cancelled = True
                ch.code = ""
                ch.event.set()
            return len(challenges)

    def pending(self) -> List[Dict[str, object]]:
        with self._lock:
            return [
                {
                    "challenge_id": ch.challenge_id,
                    "username": ch.username,
                    "created_at": ch.created_at,
                }
                for ch in self._challenges.values()
            ]
