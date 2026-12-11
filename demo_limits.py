# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import os
import threading
from datetime import datetime

_lock = threading.Lock()
_counts: dict[str, int] = {}  # "YYYY-MM-DDTHH:bucket" or "YYYY-MM-DD:bucket" -> count

LIMITS = {
    "analysis": 10,
    "stylize": 5,
}

# Hard daily ceiling, independent of the hourly bucket above — bounds worst-case
# cost from many distinct visitors/emails in a single day, not just bursts.
# Only applies to buckets listed here; env-tunable without a code change.
DAILY_LIMITS = {
    "stylize": int(os.environ.get("DEMO_STYLIZE_DAILY_LIMIT", "40")),
}

# Per-email lifetime cap on stylize (image generation) specifically — see
# demo_image_quota table / routers/cars.py. Not a bucket in _counts since it
# needs to persist across restarts/deploys, unlike the in-memory hourly/daily
# counters above.
STYLIZE_EMAIL_LIMIT = int(os.environ.get("DEMO_STYLIZE_EMAIL_LIMIT", "3"))


def _hour_key(bucket: str) -> str:
    return f"{datetime.utcnow().strftime('%Y-%m-%dT%H')}:{bucket}"


def _day_key(bucket: str) -> str:
    return f"{datetime.utcnow().strftime('%Y-%m-%d')}:daily:{bucket}"


def check_and_increment(bucket: str) -> bool:
    """Returns True if the call is allowed, False if the hourly or (for
    buckets in DAILY_LIMITS) daily limit is reached. Increments both
    counters together so a denied call isn't partially counted."""
    hour_key = _hour_key(bucket)
    day_key = _day_key(bucket) if bucket in DAILY_LIMITS else None
    with _lock:
        if _counts.get(hour_key, 0) >= LIMITS[bucket]:
            return False
        if day_key and _counts.get(day_key, 0) >= DAILY_LIMITS[bucket]:
            return False
        _counts[hour_key] = _counts.get(hour_key, 0) + 1
        if day_key:
            _counts[day_key] = _counts.get(day_key, 0) + 1
        return True


def remaining(bucket: str) -> int:
    key = _hour_key(bucket)
    with _lock:
        return max(0, LIMITS[bucket] - _counts.get(key, 0))
