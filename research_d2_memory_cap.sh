#!/usr/bin/env bash
# Hard process-tree memory cgroup, including file cache; no swap. Only on isolated CI runner.
set -euo pipefail
limit_mib="$1"
out="$2"
mkdir -p "$out"
test -f /sys/fs/cgroup/cgroup.controllers
grep -qw memory /sys/fs/cgroup/cgroup.controllers
printf 'runner: '; uname -a
lscpu | grep -E 'Model name|^CPU\(s\):'
free -m
df -h .
for mode in point-native point-output union-full output; do
  group="/sys/fs/cgroup/physrisk-d2-${GITHUB_RUN_ID:-ci}-${mode}"
  sudo mkdir "$group"
  echo "$((limit_mib * 1024 * 1024))" | sudo tee "$group/memory.max"
  echo 0 | sudo tee "$group/memory.swap.max"
  echo 1 | sudo tee "$group/memory.oom.group"
  test "$(cat "$group/memory.max")" = "$((limit_mib * 1024 * 1024))"
  test "$(cat "$group/memory.swap.max")" = 0
  set +e
  bash -c 'echo "$$" | sudo tee "$1/cgroup.procs" >/dev/null; shift; exec "$@"' _ "$group" /usr/bin/time -v -o "$out/$mode.time" .venv/bin/python -u research_ideal_memory_budget_point.py --worker "$mode" --n 8192 --events 1000 >"$out/$mode.log" 2>&1
  rc=$?
  set -e
  echo "$rc" > "$out/$mode.rc"
  for metric in memory.max memory.swap.max memory.peak memory.current memory.events memory.stat cpu.stat io.stat; do
    cat "$group/$metric" > "$out/$mode.$metric"
  done
  sudo rmdir "$group"
  grep '^WORKER ' "$out/$mode.log" || tail -30 "$out/$mode.log"
  echo "CAP_RESULT mode=$mode limit_mib=$limit_mib exit=$rc"
  cat "$out/$mode.memory.peak" "$out/$mode.memory.events" "$out/$mode.cpu.stat" "$out/$mode.io.stat"
  if test -f "$out/$mode.time"; then cat "$out/$mode.time"; fi
done
.venv/bin/python - "$out" "$limit_mib" <<'PY'
import json,pathlib,sys
p=pathlib.Path(sys.argv[1]);limit=int(sys.argv[2])
expected={"point-native":"f17639b5631b99c8303bcb14e7e5eb70da83160c83363f1cbb163fb2c35fe70c","point-output":"f17639b5631b99c8303bcb14e7e5eb70da83160c83363f1cbb163fb2c35fe70c","union-full":"3721cdda15e77cc1081c157c5a84334b939d42d0f9a1251426c35719685a2ab5","output":"3721cdda15e77cc1081c157c5a84334b939d42d0f9a1251426c35719685a2ab5"}
for mode,digest in expected.items():
    rc=int((p/(mode+".rc")).read_text());peak=int((p/(mode+".memory.peak")).read_text())
    events=dict(line.split() for line in (p/(mode+".memory.events")).read_text().splitlines())
    oom=int(events["oom_kill"])
    assert peak<=limit*1024*1024,(mode,peak,limit)
    if rc:
        assert limit==768 and mode in ("point-native","union-full") and oom>0,(mode,rc,events)
        print("EXPECTED_NATIVE_LIMIT_FAILURE",mode,rc,oom);continue
    assert oom==0,(mode,events)
    row=json.loads(next(x[7:] for x in (p/(mode+".log")).read_text().splitlines() if x.startswith("WORKER ")))
    assert row["digest"]==digest,(mode,row["digest"],digest)
    assert row["impact_rows"]==163840 and row["measures"]==122910
    assert row["quantities"]==(252538 if mode.startswith("point") else 252568)
    assert row["chunk_gets"]==(744 if mode.startswith("point") else 828)
    print("CAP_PASS",json.dumps({"mode":mode,"limit_mib":limit,"cgroup_peak_mib":peak/2**20,"core_rss_mib":row["vm_hwm_kib"]/1024,"cpu":row["cpu"],"wall":row["wall"],"db_bytes":row["db_bytes"],"digest":row["digest"],"memory_events":events}))
PY
