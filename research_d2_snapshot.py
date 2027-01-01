"""Opt-in native result snapshots with exact native values; no default API change.
Trusted in-process objects only. No external pickle inputs. Readback yields snapshots,
not shared mutable object identity. Context owns all temporary output stores.
"""
from collections.abc import MutableMapping
from contextvars import ContextVar
from contextlib import contextmanager
import io,json,os,pickle,sqlite3,tempfile,resource,time
from physrisk.kernel import d2_execution as d2

_ACTIVE=ContextVar("d2_snapshot",default=None)
PHASES=[]
def phase(name):
    if os.environ.get("PHYSRISK_D2_PROFILE")!="1":return
    with open("/proc/self/status") as f:
        fields={l.split(":")[0]:int(l.split()[1]) for l in f if l.startswith(("VmRSS:","VmHWM:"))}
    x=dict(name=name,cpu=time.process_time(),rss_kib=fields["VmRSS"],hwm_kib=fields["VmHWM"])
    PHASES.append(x);print("D2_PHASE",json.dumps(x),flush=True)

class Snapshot(MutableMapping):
    def __init__(self,kind):
        self.kind=kind;self.root=tempfile.TemporaryDirectory();self.refs=[];self.ids={}
        try:
            self.db=sqlite3.connect(os.path.join(self.root.name,"snapshot.sqlite"))
            self.db.execute("PRAGMA cache_size=-2048")
            self.db.execute("PRAGMA journal_mode=OFF")
            self.db.execute("PRAGMA synchronous=OFF")
            self.db.execute("CREATE TABLE rows(seq INTEGER PRIMARY KEY, token TEXT UNIQUE, k BLOB,v BLOB,scenario TEXT,year INTEGER)")
            self.db.execute("CREATE INDEX scopes ON rows(scenario,year,seq)")
        except BaseException:self.root.cleanup();raise
        self.closed=False;self.writes=0
    def ref(self,obj):
        i=id(obj)
        if i not in self.ids:self.ids[i]=len(self.refs);self.refs.append(obj)
        return self.ids[i]
    def token(self,k):
        from physrisk.kernel.impact import ImpactKey
        from physrisk.kernel.risk import MeasureKey
        if self.kind=="impact":
            assert type(k) is ImpactKey
            return json.dumps([self.ref(k.asset),self.ref(k.hazard_type),k.scenario,k.key_year])
        assert type(k) is MeasureKey
        return json.dumps([None if k.asset is None else self.ref(k.asset),None if k.hazard_type is None else self.ref(k.hazard_type),k.scenario,k.year,k.hazard_indicator_id,k.aggregation_id,k.mitigated])
    def encode(self,obj):
        from physrisk.kernel.assets import Asset
        from physrisk.api.v1.impact_req_resp import ScoreBasedRiskMeasureDefinition
        b=io.BytesIO();p=pickle.Pickler(b,protocol=5)
        def pid(o):
            if isinstance(o,Asset) or type(o) is ScoreBasedRiskMeasureDefinition:return self.ref(o)
            return None
        p.persistent_id=pid;p.dump(obj);return b.getvalue()
    def decode(self,data):
        p=pickle.Unpickler(io.BytesIO(data));p.persistent_load=lambda i:self.refs[i];return p.load()
    def __len__(self):return self.db.execute("SELECT count(*) FROM rows").fetchone()[0]
    def __iter__(self):
        for (k,) in self.db.execute("SELECT k FROM rows ORDER BY seq"):yield self.decode(k)
    def __getitem__(self,k):
        r=self.db.execute("SELECT v FROM rows WHERE token=?",(self.token(k),)).fetchone()
        if r is None:raise KeyError(k)
        d2.STATS[self.kind+"_snapshot_reads"]+=1
        return self.decode(r[0])
    def __setitem__(self,k,v):
        from physrisk.kernel.risk import Measure
        if self.kind=="impact":
            from physrisk.kernel.impact import AssetImpactResult
            from physrisk.kernel.impact_distrib import ImpactDistrib,EmptyImpactDistrib,PlaceholderImpactDistrib
            from physrisk.kernel.hazard_event_distrib import HazardEventDistrib,EmptyHazardEventDistrib
            from physrisk.kernel.vulnerability_distrib import VulnerabilityDistrib,EmptyVulnerabilityDistrib
            from physrisk.kernel.hazard_model import HazardDataFailedResponse,HazardEventDataResponse,HazardParameterDataResponse
            assert type(v) is list
            for row in v:
                if type(row) is not AssetImpactResult or type(row.impact) not in (ImpactDistrib,EmptyImpactDistrib,PlaceholderImpactDistrib) or type(row.event) not in (type(None),HazardEventDistrib,EmptyHazardEventDistrib) or type(row.vulnerability) not in (type(None),VulnerabilityDistrib,EmptyVulnerabilityDistrib) or any(type(x) not in (HazardDataFailedResponse,HazardEventDataResponse,HazardParameterDataResponse) for x in row.hazard_data or []):
                    raise TypeError("snapshot requires native result records; use ordinary dict mode for custom payloads")
            year=k.key_year
        else:
            assert type(v) is Measure
            year=k.year
        token=self.token(k);kb=self.encode(k);vb=self.encode(v)
        self.db.execute("INSERT INTO rows(token,k,v,scenario,year) VALUES(?,?,?,?,?) ON CONFLICT(token) DO UPDATE SET v=excluded.v",(token,kb,vb,k.scenario,year))
        self.writes+=1;d2.STATS[self.kind+"_snapshot_writes"]+=1;d2.STATS[self.kind+"_snapshot_payload_bytes"]+=len(vb)
        if self.writes%2048==0:self.db.commit()
    def __delitem__(self,k):
        if not self.db.execute("DELETE FROM rows WHERE token=?",(self.token(k),)).rowcount:raise KeyError(k)
    def items(self):
        for k,v in self.db.execute("SELECT k,v FROM rows ORDER BY seq"):
            yield self.decode(k),self.decode(v)
    def scoped_items(self,scenario,year):
        assert self.kind=="impact"
        for k,v in self.db.execute("SELECT k,v FROM rows WHERE scenario=? AND year IS ? ORDER BY seq",(scenario,year)):
            d2.STATS["impact_scoped_reads"]+=1
            yield self.decode(k),self.decode(v)
    def close(self):
        if not self.closed:
            self.closed=True;self.db.close();self.root.cleanup()

@contextmanager
def snapshot_output():
    if _ACTIVE.get() is not None:raise RuntimeError("nested snapshot context")
    stores={};token=_ACTIVE.set(stores)
    try:
        with d2.scope_output():yield stores
    finally:
        _ACTIVE.reset(token)
        for s in stores.values():s.close()

def _new(kind):
    stores=_ACTIVE.get()
    if stores is None:return {}
    if kind not in stores:stores[kind]=Snapshot(kind)
    return stores[kind]

def new_impacts():return _new("impact")
def new_measures():return _new("measure")
def snapshot_active():return _ACTIVE.get() is not None
def ensure_supported(risk):
    if not snapshot_active():return
    if _ACTIVE.get():raise RuntimeError('snapshot context supports exactly one Portfolio calculation')
    if not d2.enabled():raise RuntimeError('snapshot requires enabled D2')
    from physrisk.risk_models.generic_risk_model import GenericScoreBasedRiskMeasures
    from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
    if type(risk._portfolio_measure_calculator) is not CompanyRiskMeasureCalculator or any(type(c) is not GenericScoreBasedRiskMeasures for c in risk._asset_level_measure_calculators.values()):
        raise TypeError("snapshot requires native read-only GenericScore/Company consumers; ordinary dict remains supported")
def append_impact(results,key,value):
    if isinstance(results,Snapshot):
        rows=results.get(key,[]);rows.append(value);results[key]=rows
    else:results[key].append(value)
def scoped_impacts(impacts,scenario,year):
    return impacts.scoped_items(scenario,year) if isinstance(impacts,Snapshot) else impacts.items()
def merge_measures(dst,src):
    if dst is not src:dst.update(src)

def prepare_liveness(plan,responses,scenarios,years):
    """Explicit snapshot only: privately own response mapping; release at last actual visit.
    Never mutate the provider's mapping. Non-dict provider mappings keep native access.
    """
    if not snapshot_active() or type(responses) is not dict:return responses,None
    from physrisk.data.scenario_year_resolution import ScenarioYear
    from physrisk.utils.helpers import get_iterable
    visits=[ScenarioYear(s,y) for s in scenarios for y in ([-1] if s=="historical" else years)]
    final_scope={scope:i for i,scope in enumerate(visits)}
    last={}
    for i,scope in enumerate(visits):
        for requests in plan[scope].values():
            for req in get_iterable(requests):last[req]=i
    own=dict(responses)
    d2.STATS["response_live_initial"]=len(own)
    return own,(final_scope,last)

def release_liveness(plan,responses,state,scope,visit):
    if state is None:return
    from physrisk.utils.helpers import get_iterable
    final_scope,last=state
    for requests in plan[scope].values():
        for req in get_iterable(requests):
            if last.get(req)==visit:
                del last[req]
                del responses[req]
                d2.STATS["response_released"]+=1
    if final_scope[scope]==visit:
        del plan[scope]
        d2.STATS["request_scopes_released"]+=1
