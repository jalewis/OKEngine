#!/bin/sh
# Record what a CI job actually uses of its runner slot, for sizing the node slots
# (ci/runners/README.md "Slot sizing", okengine#1193). Run it in the background at the start of
# the job's script:
#
#     ci/slot_usage.sh <dir> &
#
# It writes, and keeps rewriting until the job's container exits:
#   memory-peak-bytes.txt  the largest cgroup memory.current sampled (it counts tmpfs pages; the
#                          nodes' 5.15 kernels have no memory.peak)
#   memory-stat-at-peak.txt  cgroup memory.stat when that peak was sampled: `anon` is what the job
#                          needs; `file` is page cache, which the kernel reclaims under a limit
#   memory-events.txt      cgroup memory.events (`max` and `oom_kill` counts)
#   cpu-stat.txt           cgroup cpu.stat (usage_usec, nr_throttled, throttled_usec)
#   start-epoch.txt        when sampling began, so usage_usec / elapsed gives average cores used
#   last-epoch.txt         the last sample's time
#
# It samples every 2 seconds and never fails the job: a missing cgroup file records 0 or nothing.
dir="${1:?usage: ci/slot_usage.sh <dir>}"
cg=/sys/fs/cgroup
mkdir -p "$dir" 2>/dev/null || exit 0
date +%s > "$dir/start-epoch.txt" 2>/dev/null
peak=0
while :; do
    current=$(cat "$cg/memory.current" 2>/dev/null || echo 0)
    if [ "$current" -gt "$peak" ] 2>/dev/null; then
        peak=$current
        echo "$peak" > "$dir/memory-peak-bytes.txt"
        cp "$cg/memory.stat" "$dir/memory-stat-at-peak.txt" 2>/dev/null
    fi
    cp "$cg/memory.events" "$dir/memory-events.txt" 2>/dev/null
    cp "$cg/cpu.stat" "$dir/cpu-stat.txt" 2>/dev/null
    date +%s > "$dir/last-epoch.txt" 2>/dev/null
    sleep 2
done >/dev/null 2>&1
