#!/usr/bin/env bash
set -euo pipefail
out=cap-results
mkdir -p "$out"
group="/sys/fs/cgroup/physrisk-d2-liveness-${GITHUB_RUN_ID:-ci}"
test -f /sys/fs/cgroup/cgroup.controllers
grep -qw memory /sys/fs/cgroup/cgroup.controllers
sudo mkdir "$group"
trap 'sudo rmdir "$group" || true' EXIT
echo "$((512 * 1024 * 1024))" | sudo tee "$group/memory.max"
echo 0 | sudo tee "$group/memory.swap.max"
echo 1 | sudo tee "$group/memory.oom.group"
set +e
bash -c 'echo "$$" | sudo tee "$1/cgroup.procs" >/dev/null; shift; exec "$@"' _ "$group" /usr/bin/time -v -o "$out/snapshot.time" .venv/bin/python -u research_d2_lifecycle_bench.py --mode snapshot --n 8192 --events 1000 >"$out/snapshot.log" 2>&1
rc=$?
set -e
echo "$rc" > "$out/exit"
for metric in memory.max memory.swap.max memory.peak memory.current memory.events memory.stat cpu.stat io.stat; do
    cat "$group/$metric" > "$out/$metric"
done
cat "$out/snapshot.log" "$out/memory.peak" "$out/memory.events" "$out/io.stat"
test ! -f "$out/snapshot.time" || cat "$out/snapshot.time"
echo "CAP_RESULT limit_mib=512 exit=$rc"
test "$rc" = 0
.venv/bin/python - <<'PY'
import json,pathlib
p=pathlib.Path("cap-results")
events=dict(x.split() for x in (p/"memory.events").read_text().splitlines())
assert int(events["oom_kill"])==0
assert int((p/"memory.peak").read_text())<=512*2**20
row=json.loads(next(x.split("NATIVE_D2_WORKER ",1)[1] for x in (p/"snapshot.log").read_text().splitlines() if x.startswith("NATIVE_D2_WORKER ")))
baseline=json.loads(next(x.split("NATIVE_D2_WORKER ",1)[1] for x in pathlib.Path("native.json").read_text().splitlines() if x.startswith("NATIVE_D2_WORKER ")))
for k in ("digest","details","impacts","measures","quantities","custom_calls","chunk_gets"):
    assert row[k]==baseline[k],(k,row[k],baseline[k])
assert row["chunk_gets"]==744 and row["impacts"]==163840 and row["measures"]==368670 and row["quantities"]==252538
print("CAP_EXACT_PASS",row["digest"],int((p/"memory.peak").read_text())/2**20)
PY
