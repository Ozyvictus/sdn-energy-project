# Presentation Results Deck: Hierarchical SDN Energy Optimization on $k=4$ Fat-Tree

> **Modeling Note:** All power (`W`) and energy (`Wh`) metrics are **literature-parameterized modeled estimates** computed by `ComponentEnergyModel` (`P_core = 400 W`, `P_agg = 300 W`, `P_edge = 250 W`, `P_link = 50 W`, `SLEEP_FACTOR = 0.10`). Packet forwarding, OpenFlow flow-table programming, QoS latency/loss probes, and link utilization are measured live in Mininet/Open vSwitch (`session c8abb3c9f9cb42b8b5e84a0ba6421e66`).

---

## Slide 1: Topology Is Up and Running ($k=4$ Fat-Tree)

![1. Canonical k=4 Fat-Tree SDN Topology & Live Health Scorecard](../graphs/presentation/01_topology_up_and_running.png)

### Key Presentation Talking Points
- **Canonical $k=4$ Fat-Tree Architecture:**
  - **20 OpenFlow 1.3 Switches:** `4` Core (`s1`–`s4`), `8` Aggregation (`s5`–`s12`), `8` Edge (`s13`–`s20`) across `4` Pods (`Pod 0`–`Pod 3`).
  - **48 Physical Links:** `32` inter-switch fabric links (`1,000 Mbps` each, `64` OpenFlow switch ports mapped via `/tmp/sdn_energy_port_map.json`) and `16` host access links (`100 Mbps` each, `h1`–`h16` at `10.0.0.1`–`10.0.0.16`).
- **Live Verification Metrics:**
  - **100% Switch & Link Discovery:** All `20 / 20` switches connected to the OS-Ken controller (`127.0.0.1:6653`), `64 / 64` fabric ports verified.
  - **Zero-Wait Loop-Free Forwarding:** Replaced 802.1D STP (`90 s` wait, 17 blocked links) with a **Controller ARP Proxy + Reverse-BFS Shortest-Path / ECMP Routing Engine**, achieving **`0.0%` packet loss (`240 / 240` host pairs)** in `pingAll` with **`0.067 ms`** average idle RTT.

---

## Slide 2: Baseline Energy, QoS, and Traffic Utilization Under the Three Profiles

![2. Baseline vs. Optimizer Energy, Throughput, QoS, and Link Utilization](../graphs/presentation/02_baseline_vs_profiles_qos_utilization.png)

### Summary Table Across the Three Workload Profiles (`Low`, `Medium`, `High`)

| Metric | Idle / Baseline (`0 Mbps`) | **Low Profile** (`4 x 10M = 40 Mbps`) | **Medium Profile** (`4 x 25M = 100 Mbps`) | **High Profile** (`4 x 60M = 240 Mbps`) | Cooldown (`0 Mbps`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Always-On Baseline Power** | `7,600 W` | `7,600 W` | `7,600 W` | `7,600 W` | `7,600 W` |
| **Optimizer Modeled Power** | **`3,344 W`** (`-56.0%`) | **`4,660 W`** (`-38.7%`) | **`5,136 W`** (`-32.4%`) | **`7,600 W`** (`0.0%`) | **`3,344 W`** (`-56.0%`) |
| **Active Switches / Links** | `9 Sw / 8 Links` | `13 Sw / 12 Links` | `14 Sw / 16 Links` | `20 Sw / 32 Links` | `9 Sw / 8 Links` |
| **UDP Target Attainment (4 Flows)** | — | **`99.98%–99.99%`** | **`99.98%–99.99%`** | **`98.95%–99.43%`** | — |
| **UDP Flow Jitter (`ms`)** | — | `0.025–0.045 ms` | `0.024–0.056 ms` | `0.029–0.062 ms` | — |
| **UDP Packet Loss (`%`)** | `0.000%` | **`0.000%`** | **`0.000%`** | **`0.000%–0.115%`** | `0.000%` |
| **QoS Probe Avg RTT (`ms`)** | `0.075–0.104 ms` | **`0.053 ms`** | **`0.140 ms`** | **`3.839 ms`** (`< 50 ms` SLA) | **`0.058 ms`** |
| **Active Core Routing Mode** | Single Core (`s1`) | Single Core (`s1`) | Dual-Core ECMP (`s1 + s3`) | Quad-Core ECMP (`s1..s4`) | Single Core (`s1`) |

---

## Slide 3: Energy Saved Under Different Hierarchical Tiers

![3. Modeled Power Breakdown, Switch State Map & Cumulative Energy Savings](../graphs/presentation/03_energy_saved_by_tier.png)

### Component-Level Power Breakdown by Tier

| Operating Tier | Active Core (`400 W`) | Active Agg (`300 W`) | Active Edge (`250 W`) | Active Links (`50 W`) | Sleep Standby (`10%`) | **Total Power (`W`)** | **Power Saved (`W` / `%`)** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Always-On Baseline** | `4` (`1,600 W`) | `8` (`2,400 W`) | `8` (`2,000 W`) | `32` (`1,600 W`) | `0 W` | **`7,600 W`** | `0 W` (`0.0%`) |
| **Tier 1: Idle / Cooldown** | `1` (`400 W`) | `4` (`1,200 W`) | `4` (`1,000 W`) | `8` (`400 W`) | `344 W` (`11 Sw, 24 L`) | **`3,344 W`** | **`4,256 W` (`56.00%`)** |
| **Tier 2: Low Load (`4x10M`)** | `1` (`400 W`) | `4` (`1,200 W`) | `8` (`2,000 W`) | `12` (`600 W`) | `460 W` (`7 Sw, 20 L`) | **`4,660 W`** | **`2,940 W` (`38.68%`)** |
| **Tier 3: Medium Load (`4x25M`)** | `2` (`800 W`) | `4` (`1,200 W`) | `8` (`2,000 W`) | `16` (`800 W`) | `336 W` (`6 Sw, 16 L`) | **`5,136 W`** | **`2,464 W` (`32.42%`)** |
| **Tier 4: High Load (`4x60M`)** | `4` (`1,600 W`) | `8` (`2,400 W`) | `8` (`2,000 W`) | `32` (`1,600 W`) | `0 W` | **`7,600 W`** | `0 W` (Full Capacity) |

- **Cumulative Multi-Phase Energy (`15` Cycles = `75 s`):** Reduced from **`158.37 Wh`** (Always-On Baseline) to **`103.13 Wh`** (**`55.24 Wh` / `34.9%` total energy saved**).

---

## Slide 4: Security Policy Enforcement & Fail-Closed Verification

![4. Security Policy Verification Matrix & Guarantees](../graphs/presentation/04_security_policy_verification.png)

### Key Presentation Talking Points
- **Strict Fail-Closed Design ([algorithm/security_policy.py](../algorithm/security_policy.py)):**
  - Unlike permissive controllers that default to `True` when no security policy is loaded, `evaluate_security_policies()` explicitly returns **`evaluated=False, security_ok=False`** when `policies=[]` or `None`, immediately blocking topology consolidation and forcing a safe full-active fallback.
- **Six Enforced Structural & Access Policies:**
  1. **Host Subnet Validation:** Every host IP must belong to `10.0.0.0/24`.
  2. **Core Tier Isolation:** Hosts are strictly forbidden from attaching to Core switches (`s1`–`s4`).
  3. **Aggregation Tier Isolation:** Hosts are strictly forbidden from attaching to Aggregation switches (`s5`–`s12`).
  4. **Intra-Pod Migration Boundary:** Edge host consolidation during Tier 1 sleep is restricted strictly to the same pod (`s14 -> s13`, `s16 -> s15`, `s18 -> s17`, `s20 -> s19`); cross-pod migration (`h3` Pod 0 $\rightarrow$ `s15` Pod 1) is rejected.
  5. **Valley-Free Forwarding Hierarchy:** Every active route in `routing["host_paths"]` is verified to follow valid Fat-Tree tier transitions (`edge -> agg -> core -> agg -> edge`).
  6. **Quarantine Enforcement:** Any switch or link listed in `blocked_switches` or `blocked_links` is immediately excluded from active routing.

---

## Slide 5: Resilience & Automatic Fault / QoS Recovery

![5. Multi-Cycle Resilience: Link Fault, Core Switch Fault, and QoS Breach Recovery](../graphs/presentation/05_resilience_and_fault_recovery.png)

### Three Verified Resilience Mechanisms
1. **Inter-Switch Link Failure (`s1-s5` Cut — Cycles 6–8):**
   - In Tier 2 (`13` switches), cutting `s1-s5` disconnects Pod 0's primary aggregation switch (`s5`) from the single active core switch (`s1`).
   - `compute_active_forwarding_table()` detects that 84 host pairs would become unreachable on the consolidated subgraph and triggers `_full_active_fallback()`, waking the redundant aggregation/core plane (`20` switches, `31` healthy links) to route Pod 0 via `s5-s3` and `s6-s2/s4` with **`100.0%` reachability (`240 / 240` host pairs, `0` blackholes)**.
2. **Core Switch Failure (`s1` Down — Cycles 11–13):**
   - When primary core switch `s1` fails (`failed_switches={"s1"}`), the optimizer performs a **1-for-1 standby core failover (`s1 -> s3`)** within Core Group 0 (`s3` is already wired to `s5, s7, s9, s11`).
   - This maintains **`100.0%` reachability (`240 / 240` pairs)** while **preserving Tier 2 energy savings (`13` active switches, `12` links, `4,660 W`, `-38.7%` power)**!
3. **QoS Degradation Guard (`RTT = 68 ms > 50 ms` SLA — Cycles 14–16):**
   - Even when link utilization is low, if `QoSMonitor` reports latency (`> 50 ms`), jitter (`> 15 ms`), or loss (`> 1%`) exceeding SLA thresholds, `evaluate_qos_compliance()` triggers `qos_guard_full_active`, waking all `20` switches and `32` links (`7,600 W`) until QoS recovers, then smoothly re-consolidating back to `9` switches (`3,344 W`) in Cooldown.
