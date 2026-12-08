"""
Shared test configuration.

Existing functional tests make many requests as the same seeded user. Keep the
default bucket large for those tests so they exercise their own features instead
of the limiter. Phase 5 tests inject explicit low-capacity limiters.
"""

import os

os.environ.setdefault("RATE_LIMIT_BURST", "100000")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "6000000")
os.environ.setdefault("RATE_LIMIT_KEY_TTL_SECONDS", "600")
os.environ.setdefault("RATE_LIMIT_FAIL_OPEN_READS", "true")
