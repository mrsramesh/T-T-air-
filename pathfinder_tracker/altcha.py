"""
Pure-Python ALTCHA SHA-256 Proof-of-Work solver for Pathfinder.
"""

import base64
import hashlib
import json
import time
from typing import Any, Dict


class AltchaSolveError(Exception):
    """Raised when an ALTCHA challenge cannot be solved."""


def solve_altcha(challenge_json: Dict[str, Any]) -> str:
    """
    Solve an ALTCHA SHA-256 challenge and return the compact Base64-encoded token.
    """
    if not isinstance(challenge_json, dict):
        raise AltchaSolveError("Invalid ALTCHA challenge payload: expected JSON object.")

    algorithm = str(challenge_json.get("algorithm") or "SHA-256").upper()
    if algorithm != "SHA-256":
        raise AltchaSolveError(f"Unsupported ALTCHA algorithm: {algorithm}")

    challenge = challenge_json.get("challenge")
    salt = challenge_json.get("salt")
    signature = challenge_json.get("signature")
    if not challenge or salt is None or not signature:
        raise AltchaSolveError("Missing required ALTCHA fields (challenge, salt, signature).")

    maxnumber = int(challenge_json.get("maxnumber") or 100000)
    t0 = time.monotonic()

    salt_str = str(salt)
    target = str(challenge).lower()

    for n in range(maxnumber + 1):
        digest = hashlib.sha256(f"{salt_str}{n}".encode("utf-8")).hexdigest()
        if digest == target:
            took_ms = max(1, int((time.monotonic() - t0) * 1000))
            payload = {
                "algorithm": "SHA-256",
                "challenge": challenge,
                "number": n,
                "salt": salt_str,
                "signature": signature,
                "took": took_ms,
            }
            compact = json.dumps(payload, separators=(",", ":"))
            return base64.b64encode(compact.encode("utf-8")).decode("utf-8")

    raise AltchaSolveError(f"ALTCHA solution not found within maxnumber={maxnumber}.")
