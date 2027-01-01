"""Unchanged upstream tests with fail-closed D2 event hook.
Load PhysRisk only after pytest-cov starts; identical coverage threshold applies.
"""
import json
import sys
import pytest

class D2Plugin:
    def __init__(self):
        self.context=None
        self.stats=None

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self,session):
        # pytest-cov starts coverage in pytest_load_initial_conftests. Import
        # after that lifecycle step and before collection/execution.
        from research_ideal_bounded_event import enable
        from research_ideal_event_plan import STATS
        self.stats=STATS
        self.context=enable(512)
        self.context.__enter__()

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self,session,exitstatus):
        if self.context is not None:
            print("D2_UPSTREAM_EVENT_ROUTE_STATS",json.dumps(dict(self.stats)),flush=True)
            self.context.__exit__(None,None,None)

if __name__=="__main__":
    raise SystemExit(pytest.main(sys.argv[1:],plugins=[D2Plugin()]))
