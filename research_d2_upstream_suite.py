"""Run unchanged upstream tests with the existing fail-closed D2 event hook.
D2 projection/storage is fixture-only and tested separately; do not count fallback as optimized.
"""
import json
import sys
import pytest
from research_ideal_bounded_event import enable
from research_ideal_event_plan import STATS

if __name__=="__main__":
    with enable(512):
        result=pytest.main(sys.argv[1:])
        print("D2_UPSTREAM_EVENT_ROUTE_STATS",json.dumps(dict(STATS)),flush=True)
    raise SystemExit(result)
