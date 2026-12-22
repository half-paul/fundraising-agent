#!/usr/bin/env python3
"""Unit test for the Llama Guard verdict parser: offline, no stack required."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "guardrails"))
from moderation import parse_verdict  # noqa: E402

assert parse_verdict("\n\nsafe") == []
assert parse_verdict("\n\nunsafe\nS1") == ["S1"]
assert parse_verdict("unsafe\nS10, S1") == ["S1", "S10"]
assert parse_verdict("unsafe") == ["unspecified"]
for bad in (None, "", "I'm here to help!", "safe but unsure", "UNKNOWN"):
    try:
        parse_verdict(bad)
    except ValueError:
        continue
    raise AssertionError(f"accepted unrecognized verdict {bad!r}")
print("MODERATION TESTS: PASS")
