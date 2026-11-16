# Hierarchical Energy Optimizer: Design, Implementation & Live Verification Results

**Date:** 2026-11-16  
**Topology:** Canonical $k=4$ Fat-Tree (`20` switches: `4` core, `8` aggregation, `8` edge; `16` hosts; `32` inter-switch links; `16` host links)  
**Verified Session ID:** `c8abb3c9f9cb42b8b5e84a0ba6421e66`  
**Verified Traffic Demo Run:** `data/traffic_demo/run_20261116_021612_051ebef3`  

> **Modeling Note:** All power (`W`) and energy (`Wh`) metrics are **literature-parameterized modeled estimates** computed by `ComponentEnergyModel` (`P_core=400 W`, `P_agg=300 W`, `P_edge=250 W`, `P_link=50 W`, `SLEEP_FACTOR=0.10`). Mininet emulates packet forwarding and OpenFlow control in software and does not directly measure physical hardware power draw.

---

## 1. Architectural Overview

### 1.1 Loop-Free Shortest-Path & ECMP Forwarding (`ENABLE_STP = False`)
- **Problem with STP on Fat-Tree:** Standard 802.1D Spanning Tree Protocol (STP) requires a `90 s` convergence delay and blocks **17 of the 32** physical inter-switch links (`s2`, `s3`, `s4` core tiers and redundant pod uplinks) to prevent broadcast loops. Any dynamic link or switch sleep/wake actuation under STP triggers topology change notifications (TCNs) and multi-second forwarding blackholes.
- **Solution ([controller/l2_forwarding.py](../controller/l2_forwarding.py), [algorithm/optimizer.py](../algorithm/optimizer.py)):**
  - Disabled STP by default (`ENABLE_STP = False` in [config.py](../config.py)) while preserving automatic STP fallback when `build_topology(enable_stp=True)` is called by legacy integration tests.
  - Added an **OpenFlow Controller ARP Proxy** (`_handle_arp` in `L2Switch`) that answers ARP requests for all known Fat-Tree hosts (`10.0.0.1`–`10.0.0.16`, `00:00:00:00:00:01`–`10`) directly from the controller, eliminating ARP broadcast storms without STP.
  - Added **Make-Before-Break Shortest-Path / Deterministic ECMP Flow Installation** (`compute_active_forwarding_table` in [algorithm/optimizer.py](../algorithm/optimizer.py) and `apply_forwarding_table` in [controller/l2_forwarding.py](../controller/l2_forwarding.py)), installing priority-10 unicast rules (`eth_dst -> out_port`) across all active switches from core/aggregation down to edge switches before putting any redundant links or switches to sleep.

### 1.2 Explicit Security Policy Validation ([algorithm/security_policy.py](../algorithm/security_policy.py))
- Implemented `evaluate_security_policies()` and `DEFAULT_FAT_TREE_SECURITY_POLICIES` in [algorithm/security_policy.py](../algorithm/security_policy.py):
  - Enforces **fail-closed semantics**: if `policies` is `None` or empty, `evaluate_security_policies()` returns `security_ok=False, evaluated=False` (never vacuously passing when no policies are configured).
  - Validates subnet membership (`10.0.0.0/24`), forbids direct host attachment to core (`s1..s4`) or aggregation (`s5..s12`) switches, enforces intra-pod host migration boundaries (`s14->s13`, `s16->s15`, `s18->s17`, `s20->s19`), checks blocked switches/links, and verifies that every active forwarding path follows a valid Fat-Tree valley-free tier sequence (`edge -> agg -> core -> agg -> edge`).

### 1.3 Four-Tier Hierarchical Consolidation ([algorithm/optimizer.py](../algorithm/optimizer.py) & [controller/monitor.py](../controller/monitor.py))
`HierarchicalEnergyOptimizer` dynamically scales the active $k=4$ Fat-Tree topology every 5-second monitoring cycle based on per-pod traffic demand, link utilization, QoS compliance (`rtt_ms`, `jitter_ms`, `packet_loss_percent`), and failure resilience:

| Operating Tier | Traffic Condition | Active Switches (`A/S`) | Active Links (`A/S`) | Migrated Edge Hosts | Modeled Power (`W`) | Power Savings vs Full Active |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Tier 1: Deep Consolidated (Idle / Cooldown)** | Pod demand `< 5 Mbps`, secondary edge demand `< 1 Mbps` | **`9 A / 11 S`** (`s1`, `s5,s7,s9,s11`, `s13,s15,s17,s19`) | **`8 A / 24 S`** | `8` (`h3,h4,h7,h8,h11,h12,h15,h16`) | **`3,344.0 W`** | **`56.00%`** |
| **Tier 2: Low Load (Edge Wake)** | Secondary edge demand $\ge 1$ Mbps, pod demand `< 30 Mbps` | **`13 A / 7 S`** (`s1`, `s5,s7,s9,s11`, `s13..s20`) | **`12 A / 20 S`** | `0` (all hosts on home edge switches) | **`4,660.0 W`** | **`38.68%`** |
| **Tier 3: Medium Load (Dual Core ECMP)** | Max pod demand $\ge 30$ Mbps (`< 75 Mbps`) | **`14 A / 6 S`** (`s1,s2`, `s5,s7,s9,s11`, `s13..s20`) | **`16 A / 16 S`** | `0` | **`5,136.0 W`** | **`32.42%`** |
| **Tier 4: High Load / QoS Guard (Full Fabric)** | Max pod demand $\ge 90$ Mbps, link util $> 70\%$, or QoS violation | **`20 A / 0 S`** (`s1..s20`) | **`32 A / 0 S`** | `0` | **`7,600.0 W`** | **`0.00%`** (Max Capacity) |

---

## 2. Live Mininet Verification Results

### 2.1 Consolidated Idle Connectivity (`pingAll`)
In Cycle 3 (Idle State: **`9` active switches, `11` sleeping switches, `8` active links, `24` sleeping links, `3,344.0 W`**), full pairwise `pingAll` across all 16 hosts (`240` directed host pairs) achieved:
- **Packet Loss:** **`0.0%` (`240 / 240` packets received)**
- **QoS Monitor Batch 1 (`16/16` pairs):** Average RTT **`0.104 ms`**, **`0.0%` loss**

### 2.2 Four-Flow Multi-Phase `traffic_demo.py` Progression (`run_20261116_021612_051ebef3`)
Four concurrent inter-pod UDP flows (`h1 -> h5`, `h7 -> h11`, `h9 -> h13`, `h15 -> h3`) were executed across `baseline` (`6 s`), `low` (`10 Mbps/flow`, `12 s`), `medium` (`25 Mbps/flow`, `12 s`), `high` (`60 Mbps/flow`, `12 s`), and `cooldown` (`12 s`):

| Profile | Flow | Src $\rightarrow$ Dst | Target (`Mbps`) | Sent (`Mbps`) | Received (`Mbps`) | Target Attainment | Jitter (`ms`) | Packet Loss | Status |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`low`** | `pod0_to_pod1` | `h1` $\rightarrow$ `h5` | `10.0` | `9.999` | `9.999` | **`99.99%`** | `0.025` | `0.000%` | `ok` |
| **`low`** | `pod1_to_pod2` | `h7` $\rightarrow$ `h11` | `10.0` | `9.999` | `9.998` | **`99.98%`** | `0.043` | `0.000%` | `ok` |
| **`low`** | `pod2_to_pod3` | `h9` $\rightarrow$ `h13` | `10.0` | `9.999` | `9.999` | **`99.99%`** | `0.045` | `0.000%` | `ok` |
| **`low`** | `pod3_to_pod0` | `h15` $\rightarrow$ `h3` | `10.0` | `10.000` | `9.999` | **`99.99%`** | `0.036` | `0.000%` | `ok` |
| **`medium`** | `pod0_to_pod1` | `h1` $\rightarrow$ `h5` | `25.0` | `24.997` | `24.996` | **`99.98%`** | `0.036` | `0.000%` | `ok` |
| **`medium`** | `pod1_to_pod2` | `h7` $\rightarrow$ `h11` | `25.0` | `24.997` | `24.996` | **`99.99%`** | `0.024` | `0.000%` | `ok` |
| **`medium`** | `pod2_to_pod3` | `h9` $\rightarrow$ `h13` | `25.0` | `24.997` | `24.995` | **`99.98%`** | `0.056` | `0.000%` | `ok` |
| **`medium`** | `pod3_to_pod0` | `h15` $\rightarrow$ `h3` | `25.0` | `24.996` | `24.995` | **`99.98%`** | `0.039` | `0.000%` | `ok` |
| **`high`** | `pod0_to_pod1` | `h1` $\rightarrow$ `h5` | `60.0` | `59.701` | `59.656` | **`99.43%`** | `0.032` | `0.015%` | `ok` |
| **`high`** | `pod1_to_pod2` | `h7` $\rightarrow$ `h11` | `60.0` | `59.607` | `59.587` | **`99.31%`** | `0.029` | `0.000%` | `ok` |
| **`high`** | `pod2_to_pod3` | `h9` $\rightarrow$ `h13` | `60.0` | `59.462` | `59.372` | **`98.95%`** | `0.044` | `0.115%` | `ok` |
| **`high`** | `pod3_to_pod0` | `h15` $\rightarrow$ `h3` | `60.0` | `59.374` | `59.374` | **`98.96%`** | `0.062` | `0.000%` | `ok` |

---

## 3. Cycle-by-Cycle Component Energy Trajectory (`data/component_energy.csv`)

Below is the live 15-cycle trajectory recorded in `data/component_energy.csv` for session `c8abb3c9f9cb42b8b5e84a0ba6421e66`:

| Cycle | Phase | Workload Window | Switches (`Active / Sleep`) | Links (`Active / Sleep`) | Modeled Power (`W`) | Power Savings vs `7,600 W` | Cumulative Modeled Energy (`Wh`) |
| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| `1` | `energy` | Initial Discovery | `20 A / 0 S` | `32 A / 0 S` | `7,600.0 W` | `0.00%` | `10.5556 Wh` |
| `2` | `qos` | Idle Consolidation | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | `15.2006 Wh` |
| `3` | `energy` | Idle (`pingAll`) | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | `19.8461 Wh` |
| `4` | `qos` | `baseline` (`0 Mbps`) | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | `24.4912 Wh` |
| `5` | `energy` | `baseline` (`0 Mbps`) | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | `29.1367 Wh` |
| `6` | `qos` | `low` (`4 x 10 Mbps`) | `13 A / 7 S` | `12 A / 20 S` | `4,660.0 W` | **`38.68%`** | `35.6101 Wh` |
| `7` | `energy` | `low` (`4 x 10 Mbps`) | `13 A / 7 S` | `12 A / 20 S` | `4,660.0 W` | **`38.68%`** | `42.0830 Wh` |
| `8` | `qos` | `medium` (`4 x 25 Mbps`) | `14 A / 6 S` | `16 A / 16 S` | `5,136.0 W` | **`32.42%`** | `49.2176 Wh` |
| `9` | `energy` | `medium` (`4 x 25 Mbps`) | `14 A / 6 S` | `16 A / 16 S` | `5,136.0 W` | **`32.42%`** | `56.3521 Wh` |
| `10` | `qos` | `high` (`4 x 60 Mbps` ramp) | `19 A / 1 S` | `28 A / 4 S` | `7,124.0 W` | `6.26%` | `66.2525 Wh` |
| `11` | `energy` | `high` (`4 x 60 Mbps` peak) | `20 A / 0 S` | `32 A / 0 S` | `7,600.0 W` | `0.00%` | `76.8103 Wh` |
| `12` | `qos` | `high` (`4 x 60 Mbps` peak) | `20 A / 0 S` | `32 A / 0 S` | `7,600.0 W` | `0.00%` | `87.3684 Wh` |
| `13` | `energy` | `cooldown` step-down | `13 A / 7 S` | `12 A / 20 S` | `4,660.0 W` | **`38.68%`** | `93.8424 Wh` |
| `14` | `qos` | `cooldown` (`0 Mbps`) | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | `98.4883 Wh` |
| `15` | `energy` | `cooldown` (`0 Mbps`) | `9 A / 11 S` | `8 A / 24 S` | `3,344.0 W` | **`56.00%`** | **`103.1350 Wh`** |

- **Unoptimized Full-Active Baseline Energy (`15` cycles $\approx 75\text{ s}$ at `7,600 W`):** `158.3333 Wh`
- **Hierarchical Optimizer Modeled Energy (`15` cycles):** **`103.1350 Wh`** (**`34.86%` cumulative energy reduction** across the full benchmark, and **`56.00%` steady-state power reduction** during idle/cooldown periods).
