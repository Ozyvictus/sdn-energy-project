# SDN Data-Path Throughput Fixes & Verification Results

**Date:** 2026-11-16  
**Branch:** `feature/fattree-k4`  
**Full Diagnostic Report:** [docs/datapath-throughput-investigation.md](datapath-throughput-investigation.md)  
**Verified 4-Flow Run Directory:** `data/traffic_demo/run_20261116_013030_049f1f3c`

---

## 1. Root Causes Identified

1. **Redundant `sch_htb` Token-Bucket Shaping on 1000 Mbps Inter-Switch Links (`topology/mininet_topo.py`)**
   - Every inter-pod UDP datagram traversed **6 cascaded `sch_htb` qdiscs** (`h1-eth0`, `s13-eth1`, `s5-eth1`, `s1-eth2`, `s7-eth3`, `s15-eth3`), triggering **`1,292,341` `overlimits` reschedules** (`~779k` on the `1000 Mbps` fabric links alone) despite **`0` packet drops** across the entire OVS and Linux `tc` datapath.
   - Because each Fat-Tree pod has 4 hosts shaped at `100 Mbps` (`400 Mbps` maximum aggregate per pod), the `1000 Mbps` fabric links can never be saturated by host traffic, and controller utilization is calculated from OpenFlow byte counters rather than `tc` qdiscs.

2. **Synchronous Matplotlib PNG Rendering Every 5 Seconds (`controller/monitor.py`)**
   - `_finalize_cycle()` synchronously rendered a 32-link `150 DPI` Matplotlib PNG every `5` seconds on the OS-Ken hub thread, causing periodic vCPU contention spikes that aligned with 1-second UDP throughput dips (`4–15 Mbps`).

3. **Three Multi-Threading CPU Spin Bugs in Ubuntu 24.04 `iperf 3.16` (`algorithm/traffic_demo.py`)**
   - Disassembly (`objdump -d`) and `strace -f` of `/usr/lib/x86_64-linux-gnu/libiperf.so.0` (`3.16-1build2`) uncovered three severe spin-loops when running 4 concurrent UDP flows (`8` `iperf3` processes on `4` vCPUs):
     - **Client worker thread busy-spin (`iperf_client_worker_run` $\rightarrow$ `iperf_send_mt`):** When `sp->green_light == 0` between pacing ticks, `iperf_send_mt` returns `0` immediately and `iperf_client_worker_run` loops without sleeping (`100%` vCPU busy-spin per client).
     - **Client main thread `pselect6({0, 0})` spin (`iperf_run_client`):** An unused `1000 µs` stream `send_timer` expires after `1 ms` and is never serviced in multi-threaded mode, causing `tmr_timeout` to return `{0, 0}` and spinning on `pselect6` `>2,000` times/second.
     - **Server main thread `pselect6` spin (`iperf_run_server`):** `iperf_udp_accept` leaves the accepted UDP socket (`sp->socket`) in the server main thread's `read_set` after spawning `iperf_server_worker_run`, causing the server main thread to spin at **`13,609` `pselect6` calls/second (`56%` CPU per server)** whenever packets are queued for `iperf_recv_mt`.

---

## 2. Code Changes Applied

| File | Change Summary |
|---|---|
| [topology/mininet_topo.py](../topology/mininet_topo.py) | Kept `bw=HOST_LINK_BW_MBPS` (`100 Mbps` HTB shaping) on the 16 host access links and removed redundant `bw=1000` `sch_htb` qdiscs on the 32 inter-switch links (`gro=True`). |
| [controller/monitor.py](../controller/monitor.py) | Kept `record_link_utilisation()` every 5s cycle and throttled synchronous `generate_utilisation_graph()` PNG rendering to every 6 cycles (`30s`). |
| [algorithm/traffic_demo.py](../algorithm/traffic_demo.py) | Added auto-compiled `LD_PRELOAD` shim (`_iperf_env()` $\rightarrow$ `/tmp/sdn_iperf3_mt_fix.so`) that yields `50 µs` when `sp->green_light == 0`, clamps `{0, 0}` `select()` polls to `1000 µs`, and masks the active UDP worker socket from the server main thread's `select()` `readfds` during `TEST_RUNNING` (with `pthread_cleanup_push` cleanup on thread cancellation). Also updated `_load_iperf_json()` to parse from the first `{` in case `iperf3` emits a preamble warning. |

---

## 3. Verified Before vs. After Throughput Results

### 3.1 Single-Flow `60 Mbps` UDP (`h1` `10.0.0.1` $\rightarrow$ `h5` `10.0.0.5`, `1448B` payload)

| Metric | Baseline (Before Fixes) | Datapath Fixes Only (`mininet_topo.py` + `monitor.py`) | All Fixes (`+ iperf3` MT Shim) | Net Improvement |
|---|---|---|---|---|
| **Sender Throughput** | `38.87 Mbps` | `58.15 Mbps` | **`60.00 Mbps`** | **`+54.4%`** |
| **Receiver Throughput** | `38.44 Mbps` | `58.13 Mbps` | **`60.00 Mbps`** | **`+56.1%`** |
| **Target Attainment** | `64.07%` | `96.88%` | **`100.00%`** | **`+35.93` percentage points** |
| **UDP Packet Loss** | `0.000%` | `0.037%` | **`0.000%`** | `0` packets lost |
| **UDP Jitter** | `2.422 ms` | `0.409 ms` | **`0.205 ms`** | **`11.8x` reduction** |

### 3.2 Concurrent 4-Flow Inter-Pod `run_demo(net)` (`run_20261116_013030_049f1f3c`)

| Profile | Target per Flow (Aggregate) | Flow | Sent (Mbps) | Received (Mbps) | Receiver Attainment | Packet Loss | Jitter (ms) | Status |
|---|---|---|---|---|---|---|---|---|
| **`low`** | `10 Mbps` (`40 Mbps`) | `h1 -> h5` | `10.00` | `10.00` | **`99.98%`** | `0.000%` | `0.264` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps`) | `h7 -> h11` | `10.00` | `10.00` | **`99.99%`** | `0.000%` | `0.340` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps`) | `h9 -> h13` | `10.00` | `10.00` | **`99.98%`** | `0.000%` | `0.214` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps`) | `h15 -> h3` | `10.00` | `10.00` | **`99.99%`** | `0.000%` | `0.228` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps`) | `h1 -> h5` | `24.99` | `24.99` | **`99.97%`** | `0.000%` | `0.386` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps`) | `h7 -> h11` | `25.00` | `25.00` | **`99.98%`** | `0.000%` | `0.308` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps`) | `h9 -> h13` | `25.00` | `25.00` | **`99.98%`** | `0.000%` | `0.312` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps`) | `h15 -> h3` | `24.99` | `24.99` | **`99.96%`** | `0.000%` | `0.273` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps`) | `h1 -> h5` | `59.98` | `59.96` | **`99.93%`** | `0.039%` | `0.216` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps`) | `h7 -> h11` | `59.97` | `59.97` | **`99.94%`** | `0.000%` | `0.155` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps`) | `h9 -> h13` | `59.98` | `59.98` | **`99.97%`** | `0.000%` | `0.303` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps`) | `h15 -> h3` | `59.98` | `59.97` | **`99.95%`** | `0.017%` | `0.244` | `ok` |

---

## 4. Hierarchical Energy Optimizer Verification

Following the datapath throughput fixes, the full 4-tier `HierarchicalEnergyOptimizer` (loop-free shortest-path/ECMP OpenFlow routing without STP, `OFPPortMod` link sleeping, edge host consolidation, QoS guard, and fail-closed security policy verification) was implemented and verified live in Mininet (`run_20261116_021612_051ebef3`, session `c8abb3c9f9cb42b8b5e84a0ba6421e66`). See [docs/hierarchical-optimizer-results.md](hierarchical-optimizer-results.md) for the complete architecture and cycle-by-cycle energy, QoS, and throughput results.

