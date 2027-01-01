"""Small direct liveness contract, no provider mapping mutation."""
from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.kernel.d2_snapshot import snapshot_output,prepare_liveness,release_liveness
from physrisk.kernel import d2_execution as d2
def main():
    a,b=ScenarioYear("ssp245",2040),ScenarioYear("ssp585",2040)
    shared,only_a,only_b=object(),object(),object()
    plan={a:{0:[shared,only_a,only_a]},b:{0:[shared,only_b]}}
    original={shared:object(),only_a:object(),only_b:object()}
    with snapshot_output():
        owned,state=prepare_liveness(plan,original,["ssp245","ssp585","ssp245"],[2040])
        assert owned is not original
        release_liveness(plan,owned,state,a,0)
        assert set(owned)==set(original) and a in plan
        release_liveness(plan,owned,state,b,1)
        assert set(owned)=={shared,only_a} and b not in plan
        release_liveness(plan,owned,state,a,2)
        assert not owned and not plan and len(original)==3
    print("LIVENESS_CONTRACT_PASS")
if __name__=="__main__":main()
