"""Research-only exact output spill at native portfolio boundaries."""
import argparse, contextlib, inspect, io, json, os, pickle, resource, sqlite3, statistics, subprocess, sys, tempfile, textwrap
from collections.abc import MutableMapping
from physrisk.kernel.assets import Asset
from physrisk.kernel.risk import PortfolioRiskModel
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
from research_ideal_impact_lifecycle import enable_store, exact_rows
from research_ideal_impact_store import ImpactStore
from research_ideal_bounded_event import enable as tiled
from research_ideal_bounded_event_bench import digest
import research_ideal_convergence as conv

def rss():
    with open("/proc/self/status") as f:
        return {line.split(":")[0]:int(line.split()[1]) for line in f if line.startswith(("VmRSS:","VmHWM:"))}

class Codec:
    # Private, trusted, ephemeral records only. Identity of assets and shared measure definitions is preserved.
    def __init__(self):
        self.refs=[]; self.ids={}
    def ref(self,obj):
        k=id(obj)
        if k not in self.ids:
            self.ids[k]=len(self.refs); self.refs.append(obj)
        return self.ids[k]
    def encode(self,obj):
        buf=io.BytesIO()
        p=pickle.Pickler(buf,protocol=5)
        def pid(o):
            if isinstance(o,Asset) or type(o).__name__=="ScoreBasedRiskMeasureDefinition":
                return self.ref(o)
            return None
        p.persistent_id=pid
        p.dump(obj)
        return buf.getvalue()
    def decode(self,data):
        p=pickle.Unpickler(io.BytesIO(data))
        p.persistent_load=lambda i:self.refs[i]
        return p.load()

class DiskMap(MutableMapping):
    def __init__(self,db,name,codec):
        assert name.isalnum()
        self.db=db; self.name=name; self.codec=codec; self.writes=0
        db.execute(f"CREATE TABLE {name}(seq INTEGER PRIMARY KEY, k BLOB UNIQUE, v BLOB)")
    def __len__(self):
        return self.db.execute(f"SELECT count(*) FROM {self.name}").fetchone()[0]
    def __iter__(self):
        for row in self.db.execute(f"SELECT k FROM {self.name} ORDER BY seq"):
            yield self.codec.decode(row[0])
    def __getitem__(self,key):
        row=self.db.execute(f"SELECT v FROM {self.name} WHERE k=?",(self.codec.encode(key),)).fetchone()
        if row is None:raise KeyError(key)
        return self.codec.decode(row[0])
    def __setitem__(self,key,value):
        self.db.execute(f"INSERT INTO {self.name}(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(self.codec.encode(key),self.codec.encode(value)))
        self.writes+=1
        if self.writes%4096==0:self.db.commit()
    def __delitem__(self,key):
        r=self.db.execute(f"DELETE FROM {self.name} WHERE k=?",(self.codec.encode(key),))
        if not r.rowcount:raise KeyError(key)
    def items(self):
        for k,v in self.db.execute(f"SELECT k,v FROM {self.name} ORDER BY seq"):
            yield self.codec.decode(k),self.codec.decode(v)
    def update(self,other=(),**kwargs):
        if other is not self:super().update(other,**kwargs)

@contextlib.contextmanager
def outputs(db,stages):
    codec=Codec()
    original=PortfolioRiskModel.calculate_risk_measures
    company=CompanyRiskMeasureCalculator.calculate_risk_measures
    # Narrow, fail-closed research adapter of pinned native code. Fixture has exactly one score
    # calculator and native identity aggregation. No interception of public/custom callers.
    def make_measures():return DiskMap(db,"measures",codec)
    src=textwrap.dedent(inspect.getsource(original))
    a="measures: Dict[MeasureKey, Measure] = {}"
    b="aggregated_measures: Dict[MeasureKey, Measure] = {}"
    if "\n    "+a not in src:
        a=a.replace("Dict[","dict[");b=b.replace("Dict[","dict[")
    assert src.count("\n    "+a)==1 and src.count("\n    "+b)==1
    src=src.replace("\n    "+a,"\n    measures = make_measures()").replace("\n    "+b,"\n    aggregated_measures = measures")
    env=dict(original.__globals__,make_measures=make_measures)
    exec(compile(src,"<pinned-native-research-adapter>","exec"),env)
    def risk(self,*args,**kwargs):
        assert len(self._asset_level_measure_calculators)==1
        assert type(next(iter(self._asset_level_measure_calculators.values()))) is conv.ScopedScore
        return env["calculate_risk_measures"](self,*args,**kwargs)
    def portfolio(self,financial_data_provider,asset_level_measures,impacts,include_mitigated=False):
        assert type(self) is CompanyRiskMeasureCalculator
        stages.append(("scores_complete",rss()))
        # Native company calculator enumerates scopes in the order of first measure key.
        # Its values and per-scope key lists are never read. One representative preserves exact scope order.
        scopes={}
        for key in asset_level_measures:scopes.setdefault((key.scenario,key.year),key)
        measures={}; quantities={}
        for i,(scope,key) in enumerate(scopes.items()):
            scores,qty=company(self,financial_data_provider,{key:None},impacts,include_mitigated=include_mitigated)
            assert list(qty)==[scope]
            stages.append(("scope_calculated_"+str(i),rss()))
            sink=DiskMap(db,"qty"+str(i),codec); sink.update(qty[scope]); db.commit()
            quantities[scope]=sink; measures.update(scores)
            del qty,scores
            stages.append(("scope_released_"+str(i),rss()))
        return measures,quantities
    PortfolioRiskModel.calculate_risk_measures=risk
    CompanyRiskMeasureCalculator.calculate_risk_measures=portfolio
    try:yield
    finally:
        PortfolioRiskModel.calculate_risk_measures=original
        CompanyRiskMeasureCalculator.calculate_risk_measures=company

def worker(n,events,mode):
    if mode.startswith("point-"):
        aa=conv.assets_for(n,False)
        for asset in aa:
            asset.sample_buffer=None
            asset.aggregation_id="region-"+str(int(asset.id)%3)
    else:aa=conv.build_assets(n)
    stages=[("input",rss())]
    with tempfile.TemporaryDirectory() as root, ImpactStore() as s:
        path=os.path.join(root,"outputs.sqlite")
        db=sqlite3.connect(path)
        try:
            db.execute("PRAGMA cache_size=-2048")
            db.execute("PRAGMA temp_store=FILE")
            with contextlib.ExitStack() as stack:
                if mode in ("spill","output","point-output"):
                    stack.enter_context(enable_store(s))
                    stack.enter_context(tiled(512))
                if mode in ("output","point-output"):stack.enter_context(outputs(db,stages))
                if mode=="point-native":
                    original_hazard=conv.make_hazard
                    conv.make_hazard=lambda entries,resources,mode:original_hazard(entries,resources,"native")
                    stack.callback(setattr,conv,"make_hazard",original_hazard)
                out,m=conv.run(aa,"full" if mode in ("union-full","point-native") else "compact",events=events)
                stages.append(("returned",rss()))
            m.update(mode=mode,stages=stages,vm_hwm_kib=rss()["VmHWM"],db_bytes=os.path.getsize(path),digest=digest(out))
            if mode in ("output","point-output"):
                assert out[0] is s and isinstance(out[1],DiskMap)
                assert all(isinstance(x,DiskMap) for x in out[2].values())
            print("WORKER",json.dumps(m),flush=True)
        finally:db.close()

def smoke():
    # independent key identity/roundtrip tests, including same display ID, overwrite order and NumPy values.
    import numpy as np
    from physrisk.kernel.risk import MeasureKey
    a=Asset(id="same",latitude=1.,longitude=1.); b=Asset(id="same",latitude=1.,longitude=1.)
    with tempfile.TemporaryDirectory() as d:
        db=sqlite3.connect(os.path.join(d,"test.sqlite"))
        m=DiskMap(db,"test",Codec())
        k1=MeasureKey(a,"historical",None,None); k2=MeasureKey(b,"historical",None,None)
        v=np.array([-0.,1.],dtype=">f4");m[k1]=v;m[k2]=v;m[k1]=v
        assert list(m)==[k1,k2] and list(m)[0].asset is a and list(m)[1].asset is b
        assert m[k1].dtype==v.dtype and m[k1].tobytes()==v.tobytes()
        assert len(m)==2
        db.close()
    aa=conv.build_assets(64)
    with tempfile.TemporaryDirectory() as root, ImpactStore() as s:
        db=sqlite3.connect(os.path.join(root,"parity.sqlite"))
        try:
            with tiled(512): baseline,_=conv.run(aa,"compact",events=1001)
            with enable_store(s),tiled(512),outputs(db,[]): candidate,_=conv.run(aa,"compact",events=1001)
            exact_rows(baseline[0],candidate[0])
            assert list(baseline[1])==list(candidate[1]) and list(baseline[2])==list(candidate[2])
            def arr(a,b):
                if a is None or b is None:assert a is b;return
                assert a.shape==b.shape and a.dtype==b.dtype and a.tobytes()==b.tobytes()
            for k,v in baseline[1].items():
                w=candidate[1][k]
                assert v.score==w.score and v.definition==w.definition
                assert type(v.measure_0)==type(w.measure_0)
            for scope,q in baseline[2].items():
                z=candidate[2][scope];assert list(q)==list(z)
                for k,v in q.items():
                    w=z[k];arr(v.values,w.values)
                    arr(v.exceedance_curve.probs,w.exceedance_curve.probs)
                    arr(v.exceedance_curve.values,w.exceedance_curve.values)
            assert digest(baseline)==digest(candidate)
            full,_=conv.run(aa,"full",events=1001)
            assert digest(full)==digest(candidate)
            print("ORDER_AND_TYPED_PAYLOAD_PARITY",flush=True)
        finally:db.close()
    bench(64,1001,1,("point-native","point-output"))

def bench(n,events,repeats,modes):
    rows={m:[] for m in modes}
    for i in range(repeats):
        for mode in modes[i%len(modes):]+modes[:i%len(modes)]:
            p=subprocess.run([sys.executable,__file__,"--worker",mode,"--n",str(n),"--events",str(events)],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            line=next(l for l in p.stdout.splitlines() if l.startswith("WORKER "))
            print(line,flush=True);rows[mode].append(json.loads(line[7:]))
    # Full native details are not the requested projection; compare projected distribution separately.
    for k in ("digest","impact_rows","measures","quantities"):
        assert len({r[k] for mode,rr in rows.items() for r in rr})==1,k
    print("BENCH",json.dumps({m:{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","vm_hwm_kib","db_bytes")} for m,rr in rows.items()}),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--smoke",action="store_true")
    p.add_argument("--worker");p.add_argument("--n",type=int,default=2048);p.add_argument("--events",type=int,default=1000)
    p.add_argument("--repeats",type=int,default=1);p.add_argument("--modes",default="native-event,spill,output,union-full")
    a=p.parse_args()
    if a.smoke:smoke()
    elif a.worker:worker(a.n,a.events,a.worker)
    else:bench(a.n,a.events,a.repeats,tuple(a.modes.split(",")))
