# Diagnose memory peaks during worker switches

On AMD integrated GPUs, a worker can stop reporting GPU memory before the driver finishes freeing it. A chat peak recorded during this gap can cause IGM to reject a combination that previously fit. Check both the host and the gateway before changing memory limits.

## Identify the source of the peak

Keep chat context, slots and workload fixed. Compare the following counters before a decision worker loads, while it serves, during unload and after memory settles. Capture timestamps. A five-second poll can miss the entire transition.

| Observation | Interpretation |
|---|---|
| Chat process memory grows with the prompt and remains elevated after the worker exits | Preserve the peak. It may represent real chat demand. |
| Worker counters vanish while device memory is still high, then device and host usage fall with chat unchanged | Suspect delayed release during teardown. Check whether the chat peak came from the system delta. |
| Device usage stays elevated across repeated unloads | Check surviving processes, other GPU clients and kernel errors before attributing the increase to chat. |
| Memory pressure, cgroup limit events or OOM kills increase | Investigate capacity and concurrency before recalibrating. |

For example, in one Strix Halo trace, the worker became a zombie and its per-process GPU reading fell to zero. The device still showed about 21.4 GiB above baseline for nearly half a second. The excess was gone about 0.8 seconds after shutdown began. Chat GPU usage stayed flat. Release times vary, so a fixed delay can still miss the transition.

IGM takes the larger of the chat process total and the change in host usage after subtracting live auxiliary memory. During shutdown, the [worker identity check](../gateway/auxiliary.py) can stop recognizing a worker while the [chat sampler](../gateway/footprint_recorder.py) still sees its allocations. A single overlapping sample can raise the saved peak. The same counters can also change at different times during startup. Extending the polling interval cannot guarantee correct attribution.

## Read-only Linux checks

Run with access to the relevant processes. Identify the AMD card and actual worker PIDs first. A launcher may run its GPU worker in a different cgroup. Inspect the worker's cgroup and its ancestors as well as the gateway service.

```sh
uname -r
getconf PAGESIZE
cat /sys/module/ttm/parameters/pages_limit
for gpu in /sys/class/drm/card*/device; do
    [ -r "$gpu/mem_info_gtt_total" ] || continue
    echo "$gpu"
    grep -H . "$gpu"/mem_info_gtt_total "$gpu"/mem_info_gtt_used "$gpu"/mem_info_vram_total
done
grep -E '^(MemTotal|MemAvailable|SwapFree):' /proc/meminfo
cat /proc/pressure/memory
swapon --show
journalctl -k -b --no-pager | grep -Ei 'gttsize.*deprecated|GTT memory ready|oom-kill|GPU reset|ring .*timeout'
```

Set `pid` to the live worker PID and `gateway_pid` to the IGM service PID. For a user service, get the latter with `systemctl --user show -p MainPID --value inference-gateway-manager.service`. Omit `--user` for a system service. Repeat for the chat and decision workers. Run from the host with cgroup v2 mounted at `/sys/fs/cgroup`.

```sh
grep -E '^(State|VmRSS):' "/proc/$pid/status"
grep '^Pss:' "/proc/$pid/smaps_rollup"
grep -HE '^drm-(client-id|resident-gtt|memory-gtt):' /proc/"$pid"/fdinfo/*
for target in "$pid" "$gateway_pid"; do
    cg=$(grep '^0::' "/proc/$target/cgroup") || { echo "Cannot read cgroup v2 for PID $target" >&2; continue; }
    cg=${cg#0::}
    case "$cg" in
        /*) printf 'PID %s cgroup %s\n' "$target" "$cg" ;;
        *) echo "No cgroup v2 path for PID $target" >&2; continue ;;
    esac
    while :; do
        for counter in current high max events; do
            file="/sys/fs/cgroup${cg%/}/memory.$counter"
            if [ "$cg" = / ] && [ ! -e "$file" ]; then continue; fi
            grep -H . "$file"
        done
        [ "$cg" = / ] && break
        cg=${cg%/*}
        cg=${cg:-/}
    done
done
```

A worker can show `memory.max=max` while a parent limits the whole group. Compare each finite limit with usage at that same level, including sibling workloads. Check changes in `memory.events` during the switch. The hierarchy root may omit memory counters. Treat unreadable levels as unknown.

The [device GTT counter](https://docs.kernel.org/gpu/amdgpu/driver-misc.html#mem-info-gtt-used) covers all clients and uses bytes. Compare its change against baseline. For [DRM process statistics](https://docs.kernel.org/gpu/drm-usage-stats.html), count each client once per device. The AMD fields `drm-memory-gtt` and `drm-resident-gtt` are aliases. Missing entries during exit mean attribution is unavailable. Neither the device total nor [cgroup memory.current](https://docs.kernel.org/admin-guide/cgroup-v2.html) alone measures one model.

## Decide what to change

- **Capacity.** Multiply `ttm.pages_limit` by the system page size and compare with the effective GTT total. This ceiling draws on the same physical RAM used by the CPU. [AMD's RDNA 3.5 guidance](https://rocm.docs.amd.com/en/latest/reference/system-optimization/rdna3-5.html) recommends a small firmware VRAM reservation and using TTM for shared capacity. Leave headroom for the OS, chat and request workspaces.
- **Boot overrides.** You can keep a working `amdgpu.gttsize` override when it matches the TTM limit. Linux 6.15 [deprecated this override](https://github.com/torvalds/linux/commit/50e30e3a0ef3a748f86fcdd95072e207879a34d0). When omitted, AMDGPU uses the TTM limit. Removing a matching override is optional maintenance and will not correct a sampling race. If you test that change during a planned reboot, keep a known-good boot entry and verify the effective GTT total afterward.
- **Attribution.** Increasing swap, changing IOMMU policy or raising GPU limits does not synchronize process exit with driver cleanup. Keep admission checks enabled. For a suspected driver regression, compare supported kernel, firmware and userspace versions one change at a time.

If an isolated measurement confirms an inflated record, back up the ledger and follow the [context-specific remeasurement procedure](../README.md#correcting-a-contaminated-chat-memory-measurement). Recheck the combination under representative load. Recalibration alone cannot prevent another overlapping sample.
