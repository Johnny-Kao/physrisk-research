"""Research-only bounded distribution handoff. No public API substitution.

A temporary file retains exact numeric payloads; only row/key metadata is resident.
Materialize native result objects on demand, retaining original asset identity,
insertion order, multiplicity and native numerical operations.
"""
from array import array
from collections import defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
import tempfile
import numpy as np

from physrisk.kernel.impact import AssetImpactResult
from physrisk.kernel.impact_distrib import (
    EmptyImpactDistrib, EmptyReason, ImpactDistrib, PlaceholderImpactDistrib,
)
from physrisk.kernel import impact_aggregator as agg


class Slots:
    def __init__(self, owner):
        self.owner = owner
        self.rows = array("q")

    def __len__(self):
        return len(self.rows)

    def append(self, value):
        assert value is None and not self.owner.sealed
        self.rows.append(-1)

    def __setitem__(self, index, value):
        assert not self.owner.sealed and self.rows[index] == -1
        self.rows[index] = self.owner.write(value)


class ImpactStore(Mapping):
    """Private projection-only store; not a drop-in mutable public dict.

    Payload is bounded to individual records during writing/reading, not total
    process memory. Key, index and metadata storage grow with logical results.
    Caller owns the context; no lazy response survives context closure.
    """
    def __init__(self):
        self.groups = {}
        self.metadata = []
        self.meta_index = {}
        self.offsets = array("Q")
        self.meta_ids = array("Q")
        self.file = tempfile.TemporaryFile(mode="w+b")
        self.sealed = False
        self.closed = False
        self.bytes_written = 0
        self.bytes_read = 0
        self.reads = 0
        self.max_record_bytes = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.file.close()
        self.closed = True

    def setdefault(self, key, default=None):
        assert not self.sealed and default == []
        slot = self.groups.get(key)
        if slot is None:
            slot = self.groups[key] = Slots(self)
        return slot

    def write(self, impact):
        assert not self.sealed and not self.closed
        if type(impact) is EmptyImpactDistrib:
            meta = ("empty", impact.empty_reason)
            payloads = ()
        elif type(impact) is PlaceholderImpactDistrib:
            meta = ("placeholder",)
            payloads = ()
        elif type(impact) is ImpactDistrib:
            b, p = impact.impact_bin_edges, impact.probabilities
            # These are native one-dimensional numeric distribution arrays.
            # Do not cast, round, normalize or deduplicate by approximate equality.
            assert b.ndim == p.ndim == 1 and b.dtype.kind in "fiu" and p.dtype.kind in "fiu"
            meta = ("distribution", impact.hazard_type, impact.hazard_indicator_id,
                    impact.impact_type, tuple(impact.path),
                    b.dtype.str, len(b), p.dtype.str, len(p))
            payloads = (b, p)
        else:
            raise TypeError("unsupported projection distribution: " + type(impact).__name__)
        mid = self.meta_index.get(meta)
        if mid is None:
            mid = len(self.metadata)
            self.meta_index[meta] = mid
            self.metadata.append(meta)
        row = len(self.offsets)
        self.offsets.append(self.bytes_written)
        self.meta_ids.append(mid)
        size = 0
        for a in payloads:
            data = a.tobytes(order="C")
            assert self.file.write(data) == len(data)
            size += len(data)
        self.bytes_written += size
        self.max_record_bytes = max(self.max_record_bytes, size)
        return row

    def seal(self):
        assert not self.sealed and not self.closed
        assert sum(len(s) for s in self.groups.values()) == len(self.offsets)
        assert all(r >= 0 for s in self.groups.values() for r in s.rows)
        self.file.flush()
        self.meta_index.clear()
        self.sealed = True

    def read(self, row):
        assert self.sealed and not self.closed
        self.reads += 1
        meta = self.metadata[self.meta_ids[row]]
        if meta[0] == "empty":
            return AssetImpactResult(EmptyImpactDistrib(meta[1]))
        if meta[0] == "placeholder":
            return AssetImpactResult(PlaceholderImpactDistrib())
        _, hazard, indicator, kind, path, bd, bn, pd, pn = meta
        self.file.seek(self.offsets[row])
        def read_array(dtype, size):
            dtype = np.dtype(dtype)
            count = size * dtype.itemsize
            raw = self.file.read(count)
            if len(raw) != count:
                raise IOError("truncated impact record")
            self.bytes_read += count
            return np.frombuffer(raw, dtype=dtype, count=size)
        b, p = read_array(bd, bn), read_array(pd, pn)
        return AssetImpactResult(ImpactDistrib(hazard, b, p, indicator, kind, list(path)))

    def __getitem__(self, key):
        if self.closed:
            raise RuntimeError("closed impact store")
        slot = self.groups[key]
        return [self.read(row) for row in slot.rows]

    def __iter__(self):
        return iter(self.groups)

    def __len__(self):
        return len(self.groups)

    def scoped_items(self, scenario, year):
        # Filter keys before materializing. Native classification would discard
        # other scenarios AFTER items() has reconstructed them.
        for key in self.groups:
            if key.scenario == scenario and key.key_year == year:
                yield key, self[key]

    def stats(self):
        return dict(records=len(self.offsets), keys=len(self.groups),
                    payload_bytes=self.bytes_written, read_bytes=self.bytes_read,
                    read_records=self.reads, max_record_bytes=self.max_record_bytes,
                    index_bytes=self.offsets.buffer_info()[1]*self.offsets.itemsize
                    + self.meta_ids.buffer_info()[1]*self.meta_ids.itemsize
                    + sum(len(s.rows)*s.rows.itemsize for s in self.groups.values()),
                    metadata_entries=len(self.metadata))


class ScopeItems:
    def __init__(self, store, scenario, year):
        self.store, self.scenario, self.year = store, scenario, year

    def items(self):
        return self.store.scoped_items(self.scenario, self.year)


@contextmanager
def scoped_classification():
    """Only the known native private classifier has this read contract."""
    native = agg._classify_impacts
    def classify(impacts, scenario, key_year):
        if type(impacts) is ImpactStore:
            impacts = ScopeItems(impacts, scenario, key_year)
        return native(impacts, scenario, key_year)
    agg._classify_impacts = classify
    try:
        yield
    finally:
        agg._classify_impacts = native
