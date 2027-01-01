import json,sys
import pytest
class Report:
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self,session,exitstatus):
        from physrisk.kernel.d2_execution import STATS
        print("D2_NATIVE_ROUTE",json.dumps(dict(STATS)),flush=True)
        if not exitstatus and (STATS["bounded_event_completed"]<=0 or STATS["native_portfolio_completed"]<=0 or STATS["severity_tiles"]<=0 or STATS["spill_rows"]<=0):
            session.exitstatus=1
if __name__=="__main__":
    raise SystemExit(pytest.main(sys.argv[1:],plugins=[Report()]))
