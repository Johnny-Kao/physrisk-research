"""Measurement correction: lightweight parent, no prior same-process parity allocations.
Worker reads Linux VmHWM independently of potentially inherited ru_maxrss.
Scientific parity is already covered by convergence CI; no algorithm changes.
"""
import argparse,json,statistics,subprocess,sys

def worker(n,mode):
    from research_ideal_convergence import build_assets,run
    _,m=run(build_assets(n),mode)
    with open("/proc/self/status") as f:
        m["vm_hwm_kib"]=int(next(l for l in f if l.startswith("VmHWM:")).split()[1])
    print(json.dumps(m),flush=True)

def bench(n):
    modes=("native","compact");rows={m:[] for m in modes}
    for i in range(3):
        for m in modes[i%2:]+modes[:i%2]:
            p=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n)],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            rows[m].append(json.loads(p.stdout.strip().splitlines()[-1]))
    for k in ("chunk_gets","unique_chunks","impact_rows","measures","quantities"):
        assert len({r[k] for rr in rows.values() for r in rr})==1
    print("MEMORY_BENCH",json.dumps(dict(n=n,**{m:dict(**{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","impact_cpu","rss_kib","vm_hwm_kib","chunk_gets","impact_rows","measures","quantities")},trials=rr) for m,rr in rows.items()})),flush=True)
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=("native","compact"));p.add_argument("--n",type=int,default=2048)
    a=p.parse_args()
    if a.one:worker(a.n,a.one)
    else:bench(a.n)
