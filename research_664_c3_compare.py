"""Run A, pre-cleanup C3 and final C3 in paired fresh processes against identical workload fixtures."""
import json
import pathlib
import shutil
import statistics
import subprocess
import sys

def overlay(name):
    shutil.copytree(pathlib.Path("/tmp") / name.lower() / "src", "src", dirs_exist_ok=True)
    # Avoid timestamp/size cache aliasing when switching overlays.
    for path in pathlib.Path("src/physrisk").rglob("__pycache__"):
        shutil.rmtree(path)

def main():
    try:
        for workload in ("4096_mixed","large_shape"):
            rows=[]
            for trial in range(3):
                order=("A","C3-before","C3-final") if trial%2==0 else ("C3-final","C3-before","A")
                for mode in order:
                    overlay("C3before" if mode=="C3-before" else "C3")
                    script="research_664_integrated_c3before.py" if mode=="C3-before" else "research_664_integrated.py"
                    cp=subprocess.run([sys.executable,script,"--worker",workload,"A" if mode=="A" else "candidate"],capture_output=True,text=True)
                    if cp.returncode:
                        print(cp.stdout,cp.stderr,flush=True)
                        cp.check_returncode()
                    row=json.loads(next(l for l in cp.stdout.splitlines() if l.startswith("BENCH_WORKER ")).split(" ",1)[1])
                    row["mode"]=mode
                    rows.append(row)
                    print("C3_BENCH_RAW",json.dumps(row),flush=True)
            assert len({r["digest"] for r in rows})==1, rows
            for mode in ("A","C3-before","C3-final"):
                mm=[r for r in rows if r["mode"]==mode]
                med={k:statistics.median(r[k] for r in mm) for k in ("cpu_s","wall_s","peak_rss_kib","chunk_gets","unique_chunks")}
                assert all(r["chunk_gets"]==r["unique_chunks"] for r in mm)
                print("C3_BENCH_MEDIAN",json.dumps(dict(workload=workload,mode=mode,n=mm[0]["n"],**med)),flush=True)
        print("C3_BENCH_PASS",flush=True)
    finally:
        overlay("C3")
if __name__=="__main__":
    main()
