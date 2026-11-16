# SDN Data-Path Throughput Investigation & Remediation Guide

**Date:** 2026-11-15  
**Repository:** `/home/aniket-nandy/sdn-energy-project`  
**Branch / Commit:** `feature/fattree-k4` (`1c68bf1fa5b531d9295eccc82f7bd726ac534d4f`)  
**Evidence Bundle:** `/home/aniket-nandy/sdn-datapath-diag_20261115T183458Z.tar.gz`  

---

## Executive Summary

When generating a single `60 Mbps` UDP flow from `h1` (`10.0.0.1`) to `h5` (`10.0.0.5`) across the $k=4$ Fat-Tree topology, achieved throughput settles at **`38.87 Mbps` sender / `38.44 Mbps` receiver (~64% of target)**, whereas a single TCP stream over the exact same 5-switch path achieves **`85.38 Mbps` sender / `84.94 Mbps` receiver with `0` retransmissions**.

Controlled diagnostics across 10 `iperf3` test runs, Open vSwitch (`ovs-vsctl`) port counters, Linux `tc` (`sch_htb`) qdisc counters, and 1-second kernel/process telemetry (`mpstat`, `pidstat`, `sar`, `vmstat`) prove that **this is not caused by link congestion, STP topology loops, or packet drops**:
1. **Zero Packet Loss in the Datapath:** Across `~431,000` packets (`1.266 GB`), OVS `rx_drop`/`tx_drop` and `tc` `sch_htb` `dropped` counters are **`0`** on every interface along the path.
2. **Primary Bottleneck — Per-Packet `sch_htb` Token-Bucket Serialization + Syscall/Softirq Contention:**
   - TCP uses kernel **TSO/GSO** to pass `64 KB` super-packets through the virtual veth/OVS stack, requiring only **`0.4%` client CPU**, **`1.2` voluntary context switches/s**, and **`~2%` VM softirq CPU** to sustain `85+ Mbps`.
   - UDP sends uncoalesced **`1,448-byte` datagrams** (`~5,180 packets/s` at `60 Mbps`). Every datagram traverses **6 cascaded Linux `sch_htb` qdiscs** (`h1-eth0`, `s13-eth1`, `s5-eth1`, `s1-eth2`, `s7-eth3`, `s15-eth3`) and **5 user/kernel OVS bridges** inside a single 4-vCPU VM.
   - `tc -s qdisc` recorded **`1,292,341` `overlimits` events** across those 6 active path ports (`193k–259k` per hop). Combined with kernel `sendto`/`recvfrom` syscalls, `iperf3` spends **`91–98%` of its CPU time in kernel space (`%system`)**, softirq CPU spikes to **`33–100%` on individual cores**, and `iperf3` suffers **`12–28%` CPU run-queue wait (`%wait`)**, throttling actual UDP injection to `~38.9 Mbps`.
3. **Secondary Bottleneck — Synchronous Matplotlib Rendering on the 5-Second Controller Loop:**
   - Every 5 seconds, [controller/monitor.py](../controller/monitor.py) calls `generate_utilisation_graph()` in [algorithm/traffic_utilisation.py](../algorithm/traffic_utilisation.py), which synchronously re-renders a 32-line Matplotlib PNG (`dpi=150`) on the main controller thread. This creates periodic CPU bursts on the 4-vCPU VM that preempt `iperf3` and `ksoftirqd`, causing the 1-second UDP throughput troughs (`4–15 Mbps`).

---

## 1. Environment & Topology Readiness

| Property | Value |
|---|---|
| Host OS / Kernel | Ubuntu 24.04.4 LTS (`7.0.0-30-generic x86_64`) |
| Virtualization / CPU | KVM / VirtualBox guest, **4 logical vCPUs** (`AMD Ryzen 7 7435HS`), `6.7 GiB` RAM |
| Datapath Software | Open vSwitch `3.3.9`, `iproute2-6.8.0` (`sch_htb`), `iperf 3.16 (cJSON 1.7.15)` |
| Controller Stack | Python `3.12.3`, `os-ken 4.2.2` (`controller/monitor.py` + `controller/l2_forwarding.py`) |
| Topology | Fat-Tree $k=4$: `20` switches (`s1`–`s20`), `16` hosts (`h1`–`h16`), `32` inter-switch links (`1000 Mbps`), `16` host links (`100 Mbps`) |
| STP & Reachability | STP converged (`90s` wait); `pingall` = **`0% dropped (240/240 received)`** |
| Controller Snapshot | `session_id = fedd7f0469a1462693568ec2b79aaeb7`, `cycle = 51`, **`20/20` switches (`100.0%` coverage)**, `32/32` physical links, `19` LLDP active links |

---

## 2. Throughput Benchmark Results (`h1` `10.0.0.1` $\rightarrow$ `h5` `10.0.0.5`)

All 10 runs executed for `20 seconds` in total isolation (zero competing traffic flows) and exited cleanly (`status = OK`, exit code `0`, `error = None`).

### 2.1 Per-Run Summary Table

| Run File | Proto | Target | Pacing (µs) | Sent (Mbps) | Recv (Mbps) | Achieved % (Recv) | Lost / Total Pkts (Loss %) | Jitter (ms) / Retrans | Client CPU % (`usr` / `sys`) | Server CPU % (`usr` / `sys`) | 1s Interval Min / Max / Stdev (Mbps) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `udp10_control.json` | UDP | `10M` | `1000` | `9.33` | `9.32` | `93.24%` | `0 / 16,093` (`0.00%`) | `1.314 ms` | `84.49%` (`6.0 / 78.5`) | `40.43%` (`4.2 / 36.2`) | `2.28` / `36.14` / `9.65` |
| `udp_default_r1.json` | UDP | `60M` | `1000` | `38.72` | `38.70` | `64.51%` | `0 / 66,857` (`0.00%`) | `0.451 ms` | `21.00%` (`0.5 / 20.5`) | `52.93%` (`4.3 / 48.7`) | `4.88` / `61.01` / `18.76` |
| `udp_default_r2.json` | UDP | `60M` | `1000` | `41.51` | `40.31` | `67.18%` | `0 / 71,681` (`0.00%`) | `6.309 ms` | `30.22%` (`0.4 / 29.8`) | `45.51%` (`4.1 / 41.4`) | `15.27` / `55.75` / `11.30` |
| `udp_default_r3.json` | UDP | `60M` | `1000` | `36.37` | `36.31` | `60.51%` | `0 / 62,805` (`0.00%`) | `0.505 ms` | `25.07%` (`0.4 / 24.7`) | `49.81%` (`4.5 / 45.3`) | `4.02` / `53.10` / `15.02` |
| `udp_250us_r1.json` | UDP | `60M` | `250` | `47.15` | `47.09` | `78.48%` | `0 / 81,670` (`0.00%`) | `0.450 ms` | `34.55%` (`0.8 / 33.7`) | `48.73%` (`3.9 / 44.8`) | `15.46` / `64.40` / `15.63` |
| `udp_250us_r2.json` | UDP | `60M` | `250` | `27.43` | `27.43` | `45.71%` | `0 / 47,362` (`0.00%`) | `0.391 ms` | `48.56%` (`1.0 / 47.6`) | `40.03%` (`3.6 / 36.5`) | `6.44` / `38.75` / `8.31` |
| `udp_250us_r3.json` | UDP | `60M` | `250` | `42.60` | `40.66` | `67.77%` | `0 / 73,561` (`0.00%`) | `19.039 ms` | `38.92%` (`0.8 / 38.1`) | `43.86%` (`3.9 / 40.0`) | `3.91` / `54.66` / `14.98` |
| `tcp_single_r1.json` | TCP | `MAX` | N/A | `88.28` | `87.89` | `87.89%*` | N/A | `0` retrans | `0.41%` (`0.05 / 0.36`) | `1.21%` (`0.12 / 1.09`) | `82.83` / `92.04` / `2.77` |
| `tcp_single_r2.json` | TCP | `MAX` | N/A | `81.40` | `80.83` | `80.83%*` | N/A | `0` retrans | `0.39%` (`0.00 / 0.39`) | `1.27%` (`0.15 / 1.13`) | `50.28` / `94.48` / `14.59` |
| `tcp_single_r3.json` | TCP | `MAX` | N/A | `86.44` | `86.10` | `86.10%*` | N/A | `0` retrans | `0.49%` (`0.07 / 0.42`) | `1.29%` (`0.13 / 1.15`) | `80.69` / `89.25` / `2.47` |

*\*TCP % is relative to the `100 Mbps` `TCLink` rate limit on the `h1-eth0` / `s13-eth3` and `h5-eth0` / `s15-eth3` access links.*

### 2.2 Group Statistical Comparison ($n=3$ per group)

| Test Group | Sender Mean (Mbps) | Sender Stdev | Sender Min / Max | Receiver Mean (Mbps) | Receiver Stdev | Receiver Min / Max | Mean Loss % / Retrans |
|---|---|---|---|---|---|---|---|
| **`udp_default`** (`60M`, `1000 µs` timer) | **`38.87`** | `2.57` | `36.37` / `41.51` | **`38.44`** | `2.01` | `36.31` / `40.31` | **`0.00%`** (`0` lost pkts) |
| **`udp_250us`** (`60M`, `250 µs` timer) | **`39.06`** | `10.33` | `27.43` / `47.15` | **`38.39`** | `10.03` | `27.43` / `47.09` | **`0.00%`** (`0` lost pkts) |
| **`tcp_single`** (unbounded `-P 1`) | **`85.38`** | `3.56` | `81.40` / `88.28` | **`84.94`** | `3.67` | `80.83` / `87.89` | **`0` retransmissions** |

> [!IMPORTANT]
> Lowering `--pacing-timer` from `1000 µs` to `250 µs` did **not** raise average throughput (`38.87` $\rightarrow$ `39.06 Mbps`) and quadrupled run-to-run standard deviation (`2.57` $\rightarrow$ `10.33 Mbps`). More frequent timer wakeups exacerbated kernel context-switching overhead (`%system` rose from `24.8%` to `39.8%` on the client).

---

## 3. Datapath Path & Counter Delta Analysis

### 3.1 Active Forwarding Path (`h1` $\rightarrow$ `h5`)

OpenFlow table dumps (`flow-dumps-pre.txt` / `flow-dumps-post.txt`) and OVS port counters confirm the active 5-switch STP forwarding path:

```mermaid
flowchart LR
    H1["h1 (10.0.0.1)<br/>h1-eth0 (100M HTB)"] --> S13["s13 (Pod 0 Edge)<br/>s13-eth3 -> s13-eth1 (1000M HTB)"]
    S13 --> S5["s5 (Pod 0 Agg)<br/>s5-eth3 -> s5-eth1 (1000M HTB)"]
    S5 --> S1["s1 (Core)<br/>s1-eth1 -> s1-eth2 (1000M HTB)"]
    S1 --> S7["s7 (Pod 1 Agg)<br/>s7-eth1 -> s7-eth3 (1000M HTB)"]
    S7 --> S15["s15 (Pod 1 Edge)<br/>s15-eth1 -> s15-eth3 (100M HTB)"]
    S15 --> H5["h5 (10.0.0.5)<br/>h5-eth0 (100M HTB)"]
```

### 3.2 OVS Port & Linux `tc` (`sch_htb`) Counter Deltas (Pre vs. Post Suite)

Across all 10 runs (`~1.266 GB` transferred), the exact delta between `pre` and `post` snapshots on every active interface is:

| Hop / Interface | Role & Configured Rate | OVS $\Delta\text{rx\_pkts}$ | OVS $\Delta\text{tx\_pkts}$ | OVS $\Delta\text{Drops}$ (`rx`/`tx`) | `tc` `sch_htb` $\Delta\text{Sent Bytes}$ | `tc` $\Delta\text{Dropped}$ | `tc` $\Delta\text{Overlimits}$ |
|---|---|---|---|---|---|---|---|
| `h1-eth0` | Host `h1` egress (`100M` HTB) | N/A | N/A | N/A | `1,265,786,876` | **`0`** | **`259,359`** |
| `s13-eth3` | Edge `s13` access ingress (`100M` HTB) | `430,858` | `60,829` | **`0` / `0`** | `4,016,748` | **`0`** | `0` |
| `s13-eth1` | Edge `s13` uplink egress (`1000M` HTB) | `60,992` | `431,012` | **`0` / `0`** | `1,265,797,298` | **`0`** | **`196,410`** |
| `s5-eth3` | Agg `s5` downlink ingress (`1000M` HTB) | `431,012` | `60,992` | **`0` / `0`** | `4,028,743` | **`0`** | `0` |
| `s5-eth1` | Agg `s5` uplink egress (`1000M` HTB) | `61,152` | `431,173` | **`0` / `0`** | `1,265,809,181` | **`0`** | **`196,648`** |
| `s1-eth1` | Core `s1` ingress (`1000M` HTB) | `431,173` | `61,152` | **`0` / `0`** | `4,040,558` | **`0`** | `0` |
| `s1-eth2` | Core `s1` egress (`1000M` HTB) | `60,992` | `431,013` | **`0` / `0`** | `1,265,797,368` | **`0`** | **`193,218`** |
| `s7-eth1` | Agg `s7` uplink ingress (`1000M` HTB) | `431,013` | `60,992` | **`0` / `0`** | `4,028,743` | **`0`** | `0` |
| `s7-eth3` | Agg `s7` downlink egress (`1000M` HTB) | `60,831` | `430,853` | **`0` / `0`** | `1,265,785,553` | **`0`** | **`193,082`** |
| `s15-eth1` | Edge `s15` uplink ingress (`1000M` HTB) | `430,853` | `60,831` | **`0` / `0`** | `4,016,858` | **`0`** | `0` |
| `s15-eth3` | Edge `s15` access egress (`100M` HTB) | `60,673` | `430,700` | **`0` / `0`** | `1,265,774,234` | **`0`** | **`253,624`** |

**Key Takeaway from Counters:**
- Every single egress hop along `h1 -> s13 -> s5 -> s1 -> s7 -> s15` has a Linux `htb 5: root` + `netem 10: parent 5:1` qdisc installed by Mininet's `TCLink`.
- Together, those 6 interfaces triggered **`1,292,341` HTB token-bucket `overlimits` delays/reschedules** during the test windows—even on the `1000 Mbps` core/aggregation links (`s13-eth1`, `s5-eth1`, `s1-eth2`, `s7-eth3`), where `~195,000` overlimits occurred per port because bursty virtual veth wakeups momentarily exceed the tiny per-tick HTB burst buffer (`1600b`).

---

## 4. Host CPU, Softirq, and Process Telemetry (`mpstat` & `pidstat`)

Correlating the UTC window of each run (`run-windows.log`) against `mpstat.log` and `pidstat-iperf.log` reveals the stark contrast between UDP and TCP in the kernel:

| Run Name | Host Busy CPU % (4 vCPUs) | Host `%usr` | Host `%sys` | Host `%soft` (Avg) | Single-Core Peak `%soft` | `iperf3` Total CPU % | `iperf3` `%wait` (Run-Queue Delay) | `iperf3` Vol. Context Switches (`cswch/s`) |
|---|---|---|---|---|---|---|---|---|
| `udp10_control` | `41.10%` | `10.17%` | `24.84%` | `5.86%` | `28.28%` | `124.2%` | **`28.05%`** | `1,158 /s` |
| `udp_default_r1` | `43.25%` | `8.59%` | `19.65%` | **`14.69%`** | `65.00%` | `72.7%` | **`13.00%`** | `1,401 /s` |
| `udp_default_r2` | `46.51%` | `9.29%` | `20.75%` | **`16.29%`** | `63.64%` | `75.1%` | **`16.58%`** | `1,235 /s` |
| `udp_default_r3` | `42.19%` | `8.25%` | `19.51%` | **`14.12%`** | **`100.00%`** | `73.7%` | **`12.11%`** | `1,488 /s` |
| `udp_250us_r1` | `49.94%` | `9.65%` | `22.02%` | **`18.15%`** | `42.42%` | `82.3%` | **`15.42%`** | `1,720 /s` |
| `udp_250us_r2` | `42.20%` | `8.16%` | `21.25%` | **`12.40%`** | `33.33%` | `87.3%` | **`19.58%`** | `1,827 /s` |
| `udp_250us_r3` | `46.97%` | `9.05%` | `21.74%` | **`16.01%`** | `51.52%` | `82.3%` | **`19.42%`** | `561 /s` |
| `tcp_single_r1` | **`18.42%`** | `7.34%` | `8.88%` | **`1.86%`** | `11.11%` | **`1.6%`** | `0.11%` | **`1.2 /s`** |
| `tcp_single_r2` | **`25.49%`** | `11.50%` | `10.89%` | **`2.79%`** | `24.00%` | **`1.6%`** | `1.00%` | **`1.2 /s`** |
| `tcp_single_r3` | **`17.16%`** | `6.70%` | `8.32%` | **`1.95%`** | `12.00%` | **`1.7%`** | `0.00%` | **`1.2 /s`** |

### Why TCP hits `85 Mbps` while UDP stalls at `39 Mbps`:
1. **Segmentation Offload (TSO/GSO) vs. Per-Datagram Traversal:**
   - For TCP, the Linux kernel coalesces writes into **`64 KB` GSO super-packets** (`~45` MTU segments per skb). `iperf3` performs `~180` writes/s, uses **`1.6%` CPU**, and triggers only **`1.2` context switches/s**.
   - For UDP, `iperf3` issues an individual `write()`/`sendto()` syscall for every **`1,448-byte` datagram**. At `60 Mbps`, that requires `5,180 syscalls/s` on the sender and `5,180 syscalls/s` on the receiver (`>10,000 syscalls/s` total), plus `6` `sch_htb` qdisc evaluations and `5` OVS datapath lookups per datagram (`~57,000` virtual interface transitions/s).
2. **`sch_htb` Backpressure & Run-Queue Starvation (`%wait`):**
   - When any of the 6 cascaded `sch_htb` qdiscs hits an `overlimits` condition (`1.29M` total), `NET_TX_SOFTIRQ` schedules high-resolution kernel timers (`hrtimer`) to dequeue packets later.
   - Because the sender, receiver, 20 OVS bridges, `ksoftirqd`, and the OS-Ken controller all share **4 vCPUs**, `iperf3` spends **`12–28%` of wall-clock time waiting in the Linux CPU run queue (`%wait`)** and `1,200–1,800` voluntary context switches/s waiting on socket/timer events.
3. **Controller Matplotlib Spikes Every 5 Seconds:**
   - In [controller/monitor.py](../controller/monitor.py#L465-L470), `_finalize_cycle()` calls `generate_utilisation_graph()` every `5` seconds (`POLL_INTERVAL = 5`).
   - Rendering and saving a 32-series PNG at `150 DPI` via Matplotlib takes several hundred milliseconds of 100% CPU on one vCPU, which directly aligns with the periodic 1-second UDP throughput dips (`4–15 Mbps` minima observed in `iperf-summary.csv`).

---

## 5. Applied Fixes & Root-Cause Remediation

Three code changes were applied and verified across the repository to resolve both the single-flow (`60 Mbps`) and 4-flow concurrent (`40 / 100 / 240 Mbps`) UDP throughput bottlenecks.

### Fix 1: Eliminate Redundant `sch_htb` Qdiscs on 1000 Mbps Fabric Links in `topology/mininet_topo.py`

In [topology/mininet_topo.py](../topology/mininet_topo.py#L80-L94), `build_topology()` previously attached `TCLink` rate-limiters (`sch_htb` + `sch_netem`) to **every link in the network**, including all 32 inter-switch `1000 Mbps` links (`SWITCH_LINK_BW_MBPS = 1000`).

- **Why this mattered:**
  1. Each pod only has 4 hosts with `100 Mbps` access links (`HOST_LINK_BW_MBPS = 100`). Even if all 4 hosts in a pod transmit at 100% line rate simultaneously (`400 Mbps` max), they can **never** saturate a `1000 Mbps` aggregation or core link.
  2. Yet those `1000 Mbps` `sch_htb` qdiscs generated **`779,358` `overlimits` events** during the diagnostic suite (`s13-eth1`, `s5-eth1`, `s1-eth2`, `s7-eth3`) and emitted `Warning: sch_htb: quantum of class 50001 is big. Consider r2q change` on all 64 fabric ports at startup.
  3. [controller/monitor.py](../controller/monitor.py) and [algorithm/traffic_utilisation.py](../algorithm/traffic_utilisation.py) calculate link utilisation using configured link capacities and OVS byte counters (`rx_bytes + tx_bytes`), **not** `tc` qdiscs.
- **Applied Change:** Kept `bw=HOST_LINK_BW_MBPS` (`100 Mbps` HTB shaping) on the **16 host-facing edge links** so host access bandwidth remains strictly enforced at `100 Mbps`, and omitted `bw=` (`gro=True` unshaped veth) on the **32 inter-switch fabric links** in [topology/mininet_topo.py](../topology/mininet_topo.py#L80-L85). This removes **4 out of 6 cascaded `sch_htb` qdiscs** from every inter-pod packet's path (`67%` reduction in qdisc traversal overhead) and immediately raised single-flow `1448B` UDP throughput from **`38.44 Mbps` (`64.1%`) to `58.13 Mbps` (`96.9%`)**.

---

### Fix 2: Throttle Synchronous Matplotlib PNG Rendering in `controller/monitor.py`

In [controller/monitor.py](../controller/monitor.py#L465-L473), `_finalize_cycle()` previously called `generate_utilisation_graph()` synchronously inside the OS-Ken hub thread every 5 seconds (`POLL_INTERVAL = 5`).

- **Why this mattered:** In [algorithm/traffic_utilisation.py](../algorithm/traffic_utilisation.py), `generate_utilisation_graph()` re-reads `traffic_utilisation.csv`, constructs a `12x6` Matplotlib figure, and renders a `150 DPI` PNG every 5 seconds. On a 4-vCPU VM running 20 OVS switches and `iperf3`, this created periodic CPU contention spikes every 5 seconds that aligned with the 1-second UDP throughput dips (`4–15 Mbps`).
- **Applied Change:** Kept `record_utilisation_snapshot(...)` (fast CSV append) every 5-second cycle, and throttled `generate_utilisation_graph()` in [controller/monitor.py](../controller/monitor.py#L465-L473) to run every `6` cycles (`30 seconds`).

---

### Fix 3: Remediate Three `iperf 3.16` Multi-Threading Spin Bugs in `algorithm/traffic_demo.py`

While Fixes 1 and 2 brought a single `60M` UDP flow to `~58.1 Mbps`, running **4 concurrent inter-pod flows** (`8` `iperf3` processes across `4` vCPUs in `algorithm/traffic_demo.py`) revealed three severe CPU spin-loop bugs in Ubuntu 24.04's `iperf 3.16` (`libiperf.so.0` from `3.16-1build2`), verified via `objdump -d` disassembly and `strace -f`:

1. **Client Worker Thread 100% CPU Busy-Spin (`iperf_client_worker_run` $\rightarrow$ `iperf_send_mt`):**
   When `-b <rate>` is set, `iperf_check_throttle` sets `sp->green_light = 0` (`offset 0x40` of `struct iperf_stream`) whenever the stream has sent its quota for the current microsecond slice. On the next loop iteration, `iperf_send_mt` sees `sp->green_light == 0`, calls `clock_gettime` + `iperf_check_throttle`, and returns `0` immediately to `iperf_client_worker_run`, which loops without sleeping (`100%` vCPU busy-spin per client).
2. **Client Main Thread 100% CPU `pselect6({0, 0})` Spin (`iperf_run_client`):**
   `iperf_new_stream` registers a `1000 µs` `send_timer` in `test->timers`, which the client main thread never services in multi-threaded mode. Once `1 ms` elapses, `tmr_timeout` returns `{0, 0}` forever, causing the client main thread to spin calling `pselect6(..., {tv_sec=0, tv_nsec=0})` `>2,000` times/second and starving its own sender thread for up to `720 ms` at a time.
3. **Server Main Thread 100% CPU `pselect6` Spin (`iperf_run_server`):**
   When `iperf_udp_accept` accepts a UDP stream on socket `fd 5` (`sp->socket` at `offset 0x1c`) and spawns `iperf_server_worker_run`, it leaves `fd 5` in `test->read_set` on the server main thread. Whenever any UDP packet sits in `fd 5`'s receive queue, the server main thread wakes from `select()`, does nothing with `fd 5`, and spins at **`13,609` `pselect6` calls/second (`56%` CPU per server)**, starving `iperf_recv_mt`.

- **Applied Change:** Added an auto-compiled `LD_PRELOAD` C shim (`_iperf_env()` $\rightarrow$ `/tmp/sdn_iperf3_mt_fix.so`) in [algorithm/traffic_demo.py](../algorithm/traffic_demo.py#L59-L174) that:
  1. Adds a `50 µs` yield (`usleep(50)`) when `sp->green_light == 0` in `patched_client_worker_run`.
  2. Clamps zero-timeout `{0, 0}` `select()` polls to `1000 µs`.
  3. Masks the active UDP worker socket (`sp->socket`) from the server main thread's `select()` `readfds` while `test->state == TEST_RUNNING (2)`, with a `pthread_cleanup_push` handler that resets state when the server cancels the worker thread between profile runs.
  - This reduced `iperf3` server CPU from **`56%` to `0.2–2.3%`** and client CPU from **`99%` to `17–22%`**, completely eliminating vCPU starvation across all 8 concurrent `iperf3` processes.

---

## 6. Verified Post-Fix Throughput Results

All fixes were verified in a live Mininet Fat-Tree ($k=4$) session connected to the OS-Ken controller (`launch.py`), alongside all 32 unit tests (`venv/bin/python -m unittest discover -s tests -p "test_*.py" -v` $\rightarrow$ `Ran 32 tests in 0.029s OK`).

### 6.1 Single-Flow `60 Mbps` UDP (`h1` `10.0.0.1` $\rightarrow$ `h5` `10.0.0.5`)

| Metric | Before Fixes (`udp_default` Mean) | After Datapath Fixes Only (Fixes 1–2) | After All Fixes (Fixes 1–3) | Improvement |
|---|---|---|---|---|
| **Sender Rate (Mbps)** | `38.87 Mbps` | `58.15 Mbps` | **`60.00 Mbps`** | **`+54.4%` (`100.0%` of target)** |
| **Receiver Rate (Mbps)** | `38.44 Mbps` | `58.13 Mbps` | **`60.00 Mbps`** | **`+56.1%` (`100.0%` of target)** |
| **Target Attainment** | `64.07%` | `96.88%` | **`100.00%`** | **`+35.93` percentage points** |
| **UDP Packet Loss** | `0.000%` | `0.037%` | **`0.000%`** | `0` lost packets |
| **UDP Jitter** | `2.422 ms` | `0.409 ms` | **`0.205 ms`** | **`11.8x` lower jitter** |

### 6.2 Concurrent 4-Flow `traffic_demo.py` Verification (`run_20261116_013030_049f1f3c`)

Four simultaneous inter-pod UDP flows (`h1->h5`, `h7->h11`, `h9->h13`, `h15->h3`) spanning all 4 pods and 8 edge switches:

| Profile | Target per Flow (Aggregate) | Flow | Sent (Mbps) | Received (Mbps) | Attainment % | Loss % | Status |
|---|---|---|---|---|---|---|---|
| **`low`** | `10 Mbps` (`40 Mbps` total) | `h1 -> h5` | `10.00` | `10.00` | **`99.98%`** | `0.00%` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps` total) | `h7 -> h11` | `10.00` | `10.00` | **`99.99%`** | `0.00%` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps` total) | `h9 -> h13` | `10.00` | `10.00` | **`99.98%`** | `0.00%` | `ok` |
| **`low`** | `10 Mbps` (`40 Mbps` total) | `h15 -> h3` | `10.00` | `10.00` | **`99.99%`** | `0.00%` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps` total) | `h1 -> h5` | `24.99` | `24.99` | **`99.97%`** | `0.00%` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps` total) | `h7 -> h11` | `25.00` | `25.00` | **`99.98%`** | `0.00%` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps` total) | `h9 -> h13` | `25.00` | `25.00` | **`99.98%`** | `0.00%` | `ok` |
| **`medium`** | `25 Mbps` (`100 Mbps` total) | `h15 -> h3` | `24.99` | `24.99` | **`99.96%`** | `0.00%` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps` total) | `h1 -> h5` | `59.98` | `59.96` | **`99.93%`** | `0.039%` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps` total) | `h7 -> h11` | `59.97` | `59.97` | **`99.94%`** | `0.00%` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps` total) | `h9 -> h13` | `59.98` | `59.98` | **`99.97%`** | `0.00%` | `ok` |
| **`high`** | `60 Mbps` (`240 Mbps` total) | `h15 -> h3` | `59.98` | `59.97` | **`99.95%`** | `0.017%` | `ok` |

---

## 7. Evidence & Artifact Inventory

All raw logs, JSON outputs, counter snapshots, and parsed summaries from this investigation are preserved in `/home/aniket-nandy/sdn-datapath-diag_20261115T183458Z` and archived at `/home/aniket-nandy/sdn-datapath-diag_20261115T183458Z.tar.gz`:

- **Diagnostic Summary CSV:** `/home/aniket-nandy/sdn-datapath-diag_20261115T183458Z/iperf-summary.csv`
- **Raw `iperf3` JSON Runs (10 files):** `udp10_control.json`, `udp_default_r1..3.json`, `udp_250us_r1..3.json`, `tcp_single_r1..3.json`
- **OVS & Qdisc Counter Snapshots:** `ovs-ports-pre.txt`, `ovs-ports-post.txt`, `qdisc-pre.txt`, `qdisc-post.txt`, `flow-dumps-pre.txt`, `flow-dumps-post.txt`
- **Host & Process Telemetry Logs:** `mpstat.log`, `pidstat-iperf.log`, `pidstat-ovs.log`, `sar-net.log`, `vmstat.log`, `run-windows.log`
- **Post-Fix 4-Flow Verification Run:** `/home/aniket-nandy/sdn-energy-project/data/traffic_demo/run_20261116_013030_049f1f3c/traffic_demo_summary.csv`
