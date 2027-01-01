"""D2 native-order bounded event buffers and explicit scope output sink.

Research overlay, no synthetic model/provider dependency. Native calculations,
callback order, batch boundaries and public default dict results are unchanged.
"""
from collections import Counter, OrderedDict
from collections.abc import Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import io
import os
import pickle
import sqlite3
import tempfile
import numpy as np

STATS=Counter()
_ACTIVE=ContextVar("d2_execution",default=None)
_SINK=ContextVar("d2_output_sink",default=None)

def enabled():
    return os.environ.get("PHYSRISK_D2_NATIVE","1")!="0"

def active_execution():
    return _ACTIVE.get()

class BoundedRows(MutableMapping):
    """Exact float64 native working rows, limited resident LRU, disk spill on eviction."""
    def __init__(self,width):
        self.width=width
        self.file=tempfile.TemporaryFile(mode="w+b")
        self.cache=OrderedDict()
        self.keys_index={}
        self.on_disk={}
    def __len__(self): return len(self.keys_index)
    def __iter__(self): return iter(self.keys_index)
    def __contains__(self,k): return k in self.keys_index
    def _evict(self):
        while len(self.cache)>self.width:
            key,(val,dirty)=self.cache.popitem(last=False)
            if dirty:
                data=val.tobytes(order="C")
                meta=self.on_disk.get(key)
                if meta is None or meta[1]!=len(data):
                    self.file.seek(0,2);offset=self.file.tell()
                else:offset=meta[0]
                self.file.seek(offset);assert self.file.write(data)==len(data)
                self.on_disk[key]=(offset,len(data),val.shape,val.dtype.str)
                STATS["spill_rows"]+=1;STATS["spill_write_bytes"]+=len(data)
    def _cache(self,key,value,dirty):
        self.cache[key]=(value,dirty);self.cache.move_to_end(key)
        self._evict()
        STATS["max_cached_rows_per_variant"]=max(STATS["max_cached_rows_per_variant"],len(self.cache))
    def __getitem__(self,key):
        if key in self.cache:
            self.cache.move_to_end(key);return self.cache[key][0]
        if key not in self.keys_index:raise KeyError(key)
        off,n,shape,dtype=self.on_disk[key]
        self.file.seek(off);data=self.file.read(n);assert len(data)==n
        value=np.frombuffer(data,dtype=np.dtype(dtype)).copy().reshape(shape)
        STATS["spill_read_bytes"]+=n
        self._cache(key,value,False)
        return value
    def __setitem__(self,key,value):
        # Native Aggregator creates a float64 ndarray; subsequent += updates it.
        assert isinstance(value,np.ndarray) and value.dtype.kind!="O"
        self.keys_index[key]=None
        self._cache(key,value,True)
    def __delitem__(self,key):
        del self.keys_index[key];self.cache.pop(key,None);self.on_disk.pop(key,None)
    def clear(self):
        self.cache.clear();self.keys_index.clear();self.on_disk.clear()
        self.file.seek(0);self.file.truncate(0)
    def close(self):
        self.file.close()

class RandomRows:
    """Keep native insurance draws in row order, read the exact row per callback."""
    def __init__(self,generator,rows,n,width):
        self.n=n
        self.file=tempfile.TemporaryFile(mode="w+b")
        try:
            for lo in range(0,rows,width):
                a=generator.random((min(width,rows-lo),n),dtype=np.float32)
                data=a.tobytes();assert self.file.write(data)==len(data)
                STATS["insurance_spill_bytes"]+=len(data)
                STATS["max_random_tile_rows"]=max(STATS["max_random_tile_rows"],len(a))
        except BaseException:
            self.close();raise
    def __getitem__(self,key):
        i,cols=key
        assert cols==slice(None)
        self.file.seek(int(i)*self.n*4);data=self.file.read(self.n*4)
        assert len(data)==self.n*4
        STATS["insurance_read_bytes"]+=len(data)
        return np.frombuffer(data,dtype=np.float32)
    def close(self): self.file.close()

class Execution:
    def __init__(self):
        self.width=int(os.environ.get("PHYSRISK_D2_BLOCK_ROWS","512"))
        if self.width<1:raise ValueError("D2 block rows must be positive")
        self.batches=[];self.insurance=None
    def attach(self,aggregator):
        assert aggregator.store_factory is None and not aggregator.batch
        batch=BoundedRows(self.width);self.batches.append(batch)
        aggregator.batch=batch
        # The native no-store flush discards the batch and never publishes rows.
        def flush(events):batch.clear()
        aggregator.flush=flush
    def tiles(self,provider,n,generator,expected):
        # Preserve native hazard order, severity row order and exact sequential RNG.
        if type(provider) is not expected:
            STATS["custom_severity_native"]+=1
            for hazard,arr in provider.next_inv_severities_in_batch(n,generator):
                yield hazard,0,arr
            return
        for hazard,count in provider.n_severity_zones_by_hazard.items():
            # Native yields a zero-row hazard too. Preserve that iteration.
            if count==0:
                yield hazard,0,generator.random((0,n),dtype=np.float32)
            for lo in range(0,count,self.width):
                arr=generator.random((min(self.width,count-lo),n),dtype=np.float32)
                STATS["severity_tiles"]+=1;STATS["severity_rows"]+=len(arr)
                STATS["max_random_tile_rows"]=max(STATS["max_random_tile_rows"],len(arr))
                yield hazard,lo,arr
    def insurance_rows(self,generator,rows,n):
        if self.insurance is not None:self.insurance.close();self.insurance=None
        self.insurance=RandomRows(generator,rows,n,self.width)
        return self.insurance
    def close(self):
        for b in self.batches:b.close()
        if self.insurance is not None:self.insurance.close()

def bounded_simulation(fn):
    @wraps(fn)
    def wrapped(*a,**kw):
        if not enabled():return fn(*a,**kw)
        execution=Execution();token=_ACTIVE.set(execution)
        STATS["bounded_event_calls"]+=1
        try:
            out=fn(*a,**kw)
            STATS["bounded_event_completed"]+=1
            return out
        finally:
            execution.close();_ACTIVE.reset(token)
    return wrapped

def severity_tiles(provider,n,generator,expected):
    execution=active_execution()
    if execution is None:
        for hazard,arr in provider.next_inv_severities_in_batch(n,generator):
            yield hazard,0,arr
    else:yield from execution.tiles(provider,n,generator,expected)

def insurance_randoms(generator,rows,n):
    execution=active_execution()
    if execution is None:return generator.random((rows,n),dtype=np.float32)
    return execution.insurance_rows(generator,rows,n)

def native_portfolio_entry(fn):
    @wraps(fn)
    def wrapped(*a,**kw):
        if enabled():STATS["native_portfolio_calls"]+=1
        out=fn(*a,**kw)
        if enabled():STATS["native_portfolio_completed"]+=1
        return out
    return wrapped

class ScopeView(Mapping):
    def __init__(self,owner,scope):self.owner=owner;self.scope=scope
    def __len__(self):
        return self.owner.db.execute("SELECT count(*) FROM rows WHERE scope=?",(self.scope,)).fetchone()[0]
    def __iter__(self):
        for (k,) in self.owner.db.execute("SELECT k FROM rows WHERE scope=? ORDER BY seq",(self.scope,)):
            yield self.owner.decode(k)
    def __getitem__(self,key):
        v=self.owner.db.execute("SELECT v FROM rows WHERE scope=? AND k=?",(self.scope,self.owner.encode(key))).fetchone()
        if v is None:raise KeyError(key)
        return self.owner.decode(v[0])
    def items(self):
        for k,v in self.owner.db.execute("SELECT k,v FROM rows WHERE scope=? ORDER BY seq",(self.scope,)):
            yield self.owner.decode(k),self.owner.decode(v)

class ScopeStore(MutableMapping):
    """Opt-in result lifetime; ordinary public callers continue receiving real dicts.
    Only serializes trusted native Quantity output, not arbitrary callback objects.
    """
    def __init__(self):
        self.root=tempfile.TemporaryDirectory()
        try:
            self.db=sqlite3.connect(os.path.join(self.root.name,"quantities.sqlite"))
            self.db.execute("PRAGMA cache_size=-2048")
            self.db.execute("PRAGMA temp_store=FILE")
            self.db.execute("CREATE TABLE rows(seq INTEGER PRIMARY KEY, scope INTEGER, k BLOB, v BLOB, UNIQUE(scope,k))")
        except BaseException:self.root.cleanup();raise
        self.scopes={};self.refs=[];self.ids={}
    def encode(self,obj):
        from physrisk.kernel.assets import Asset
        buf=io.BytesIO();p=pickle.Pickler(buf,protocol=5)
        def pid(o):
            if not isinstance(o,Asset):return None
            key=id(o)
            if key not in self.ids:
                self.ids[key]=len(self.refs);self.refs.append(o)
            return self.ids[key]
        p.persistent_id=pid;p.dump(obj);return buf.getvalue()
    def decode(self,data):
        p=pickle.Unpickler(io.BytesIO(data))
        p.persistent_load=lambda i:self.refs[i]
        return p.load()
    def __len__(self):return len(self.scopes)
    def __iter__(self):return iter(self.scopes)
    def __getitem__(self,key):return ScopeView(self,self.scopes[key])
    def __setitem__(self,key,values):
        from physrisk.kernel.risk import Quantity,RiskQuantityKey
        if key in self.scopes:self.__delitem__(key)
        scope=len(self.scopes) if not self.scopes else max(self.scopes.values())+1
        self.scopes[key]=scope
        for k,v in values.items():
            assert type(k) is RiskQuantityKey and type(v) is Quantity
            self.db.execute("INSERT INTO rows(scope,k,v) VALUES(?,?,?)",(scope,self.encode(k),self.encode(v)))
            STATS["scope_output_rows"]+=1
        self.db.commit();STATS["scope_output_scopes"]+=1
    def __delitem__(self,key):
        self.db.execute("DELETE FROM rows WHERE scope=?",(self.scopes.pop(key),));self.db.commit()
    def close(self):
        self.db.close();self.root.cleanup()

@contextmanager
def scope_output():
    stores=[];token=_SINK.set(stores)
    try:yield stores
    finally:
        _SINK.reset(token)
        for s in stores:s.close()

def new_quantity_output():
    stores=_SINK.get()
    if stores is None:return {}
    s=ScopeStore();stores.append(s);return s
