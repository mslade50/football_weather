"""Stable hashes for JSON execution evidence."""

import hashlib
import json
from typing import Any


def canonical_hash(value: Any) -> str:
    """Hash a JSON value using stable sorting, UTF-8, and finite numbers."""
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()
