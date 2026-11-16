"""Constraint-aware hierarchical SDN energy optimizer.

Provides:
1. Pure-Python constraint validation and low-utilization candidate selection
   (preserving backward-compatible APIs for unit tests).
2. Separate evaluation of link utilization, measured QoS metrics, connectivity
   / resilience requirements, and configured security policies.
3. Full hierarchical optimization planning for canonical k-ary Fat-Tree
   networks:
   - Inter-switch link sleeping and wake-on-demand
   - Core and aggregation switch sleeping once attached links sleep
   - Edge switch sleeping with safe intra-pod host port migration and
     automatic wake/reconnection on demand or QoS degradation
   - Deterministic loop-free shortest-path / ECMP forwarding table computation
     over the active topology subgraph.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from algorithm.security_policy import DEFAULT_SECURITY_POLICIES, evaluate_security_policies
from topology.fattree_spec import FatTreeSpec, build_fat_tree_spec

ACTIVE = "active"
SLEEP = "sleep"

DEFAULT_LINK_UTILIZATION_THRESHOLD = 5.0
DEFAULT_QOS_LIMITS: Dict[str, float] = {
    "avg_rtt_ms": 30.0,
    "packet_loss_percent": 1.0,
    "throughput_mbps": 10.0,
}

# Hierarchical demand thresholds (in Mbps per pod / per edge switch)
DEFAULT_HIERARCHICAL_THRESHOLDS: Dict[str, float] = {
    "sleep_link_utilization_percent": 15.0,
    "wake_link_utilization_percent": 35.0,
    "edge_sleep_traffic_mbps": 1.0,
    "edge_wake_traffic_mbps": 2.0,
    "pod_edge_sleep_traffic_mbps": 3.0,
    "pod_edge_wake_traffic_mbps": 5.0,
    "second_core_sleep_traffic_mbps": 25.0,
    "second_core_wake_traffic_mbps": 30.0,
    "secondary_agg_sleep_traffic_mbps": 65.0,
    "secondary_agg_wake_traffic_mbps": 75.0,
    "full_core_sleep_traffic_mbps": 80.0,
    "full_core_wake_traffic_mbps": 90.0,
}


def _normalise_node(node: Any) -> str:
    return str(node).strip().lower()


def _switch_dpid(name: str) -> int:
    norm = _normalise_node(name)
    if norm.startswith("s") and norm[1:].isdigit():
        return int(norm[1:])
    raise ValueError(f"Invalid switch name: {name!r}")


def _host_index(name: str) -> int:
    norm = _normalise_node(name)
    if norm.startswith("h") and norm[1:].isdigit():
        return int(norm[1:])
    raise ValueError(f"Invalid host name: {name!r}")


def host_mac_address(host_name: str) -> str:
    """Return Mininet's deterministic autoSetMacs MAC address for h1..hN."""
    idx = _host_index(host_name)
    return f"00:00:00:00:00:{idx:02x}"


def host_ip_address(host_name: str, spec: Optional[FatTreeSpec] = None) -> str:
    """Return the plain IPv4 address (without prefixlen) for h1..hN."""
    if spec is not None and host_name in spec.host_ips:
        return spec.host_ips[host_name].split("/")[0]
    idx = _host_index(host_name)
    return f"10.0.0.{idx}"


def _canonical_link_name(a: Any, b: Any) -> str:
    left = _normalise_node(a)
    right = _normalise_node(b)
    if left == right:
        raise ValueError(f"A link must connect different endpoints: {a!r} and {b!r}")
    if left.startswith("s") and right.startswith("s") and left[1:].isdigit() and right[1:].isdigit():
        if int(left[1:]) <= int(right[1:]):
            return f"{left}-{right}"
        return f"{right}-{left}"
    return f"{min(left, right)}-{max(left, right)}"


def _normalise_link_name(link: Any) -> str:
    if isinstance(link, str):
        parts = [part.strip().lower() for part in link.split("-") if part.strip()]
        if len(parts) < 2:
            raise ValueError(f"Invalid link name {link!r}; expected 's1-s3'")
        return _canonical_link_name(parts[0], parts[1])
    if isinstance(link, (tuple, list)) and len(link) == 2:
        return _canonical_link_name(link[0], link[1])
    raise TypeError(f"Unsupported link representation: {link!r}")


def _unique_links(topology_graph: Mapping[str, Iterable[str]]) -> List[str]:
    edges: Set[str] = set()
    for src, neighbours in topology_graph.items():
        for dst in neighbours or []:
            if src == dst:
                continue
            edges.add(_canonical_link_name(src, dst))
    return sorted(edges)


def _remove_link(topology_graph: Mapping[str, Iterable[str]], candidate_link: Any) -> Dict[str, List[str]]:
    link_name = _normalise_link_name(candidate_link)
    a, b = link_name.split("-")
    remaining = {node: list(neighbours) for node, neighbours in topology_graph.items()}

    for node in remaining:
        remaining[node] = [n for n in remaining[node] if _canonical_link_name(node, n) != link_name]

    if a in remaining and b in remaining:
        remaining[a] = [n for n in remaining[a] if _normalise_node(n) != b]
        remaining[b] = [n for n in remaining[b] if _normalise_node(n) != a]

    for node in remaining:
        remaining[node] = sorted({_normalise_node(n) for n in remaining[node]})
    return remaining


def _is_connected(graph: Mapping[str, Iterable[str]]) -> bool:
    if not graph:
        return True
    start = next(iter(graph))
    seen = {start}
    queue = deque([start])

    while queue:
        node = queue.popleft()
        for neighbour in graph.get(node, []):
            candidate = _normalise_node(neighbour)
            if candidate not in seen and candidate in graph:
                seen.add(candidate)
                queue.append(candidate)

    return len(seen) == len(graph)


def snapshot_to_topology_graph(snapshot: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Build a simple adjacency graph from a controller snapshot."""
    graph: Dict[str, Set[str]] = {}

    for switch in snapshot.get("switches", []):
        name = _normalise_node(switch)
        graph.setdefault(name, set())

    for link in snapshot.get("links", []):
        left, right = _normalise_link_name(link).split("-")
        graph.setdefault(left, set()).add(right)
        graph.setdefault(right, set()).add(left)

    return {node: sorted(neighbours) for node, neighbours in sorted(graph.items())}


def snapshot_to_utilization_by_link(snapshot: Mapping[str, Any]) -> Dict[str, float]:
    """Map canonical link names to utilisation percentages from the controller snapshot."""
    utilisation: Dict[str, float] = {}
    for metric in snapshot.get("link_metrics", []):
        link_name = metric.get("link")
        if not link_name:
            continue
        try:
            normalised = _normalise_link_name(link_name)
            utilisation[normalised] = float(metric.get("utilization_percent", 0.0))
        except (TypeError, ValueError):
            continue
    return utilisation


def evaluate_qos_compliance(
    qos_metrics: Optional[Mapping[str, Any]],
    qos_limits: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Evaluate actual QoS measurements separately from link utilization."""
    limits = dict(DEFAULT_QOS_LIMITS)
    if qos_limits:
        limits.update({k: float(v) for k, v in qos_limits.items() if v is not None})

    for key in ("avg_rtt_ms", "packet_loss_percent"):
        if key in limits and float(limits[key]) < 0:
            return {
                "qos_ok": False,
                "evaluated": True,
                "reason": f"QoS threshold {key} is invalid ({limits[key]})",
                "violations": [f"Invalid threshold {key}={limits[key]}"],
            }

    if not qos_metrics:
        return {
            "qos_ok": True,
            "evaluated": False,
            "reason": "No live QoS batch violations reported",
            "violations": [],
        }

    violations: List[str] = []
    rtt = qos_metrics.get("avg_rtt_ms")
    if rtt is None:
        rtt = qos_metrics.get("average_rtt_ms")
    if rtt is None:
        rtt = qos_metrics.get("mean_latency_ms")
    if rtt not in (None, "") and "avg_rtt_ms" in limits:
        try:
            rtt_val = float(rtt)
            if rtt_val > float(limits["avg_rtt_ms"]):
                violations.append(
                    f"Measured RTT {rtt_val:.2f} ms exceeds ceiling {float(limits['avg_rtt_ms']):.2f} ms"
                )
        except (TypeError, ValueError):
            pass

    loss = qos_metrics.get("packet_loss_percent")
    if loss is None:
        loss = qos_metrics.get("average_packet_loss_percent")
    if loss is None:
        loss = qos_metrics.get("mean_packet_loss_percent")
    if loss not in (None, "") and "packet_loss_percent" in limits:
        try:
            loss_val = float(loss)
            if loss_val > float(limits["packet_loss_percent"]):
                violations.append(
                    f"Measured packet loss {loss_val:.2f}% exceeds ceiling {float(limits['packet_loss_percent']):.2f}%"
                )
        except (TypeError, ValueError):
            pass

    unreachable = qos_metrics.get("pairs_unreachable")
    if unreachable is None and "pairs_scheduled" in qos_metrics and "pairs_reachable" in qos_metrics:
        try:
            unreachable = max(0, int(qos_metrics["pairs_scheduled"]) - int(qos_metrics["pairs_reachable"]))
        except (TypeError, ValueError):
            unreachable = None
    if unreachable not in (None, ""):
        try:
            if int(unreachable) > 0:
                violations.append(f"{int(unreachable)} host pairs reported unreachable in QoS sweep")
        except (TypeError, ValueError):
            pass

    tput = qos_metrics.get("throughput_mbps")
    if tput not in (None, "") and "throughput_mbps" in limits:
        try:
            tput_val = float(tput)
            if tput_val > 0 and tput_val < float(limits["throughput_mbps"]):
                violations.append(
                    f"Measured throughput {tput_val:.2f} Mbps is below floor {float(limits['throughput_mbps']):.2f} Mbps"
                )
        except (TypeError, ValueError):
            pass

    qos_ok = len(violations) == 0
    return {
        "qos_ok": qos_ok,
        "evaluated": True,
        "reason": "Measured QoS within limits" if qos_ok else "; ".join(violations),
        "violations": violations,
    }


def check_constraints(
    topology_graph,
    candidate_link,
    utilization_by_link: Optional[Mapping[str, float]] = None,
    qos_limits: Optional[Mapping[str, float]] = None,
    threshold: Optional[float] = None,
    allow_single_link_disconnect: bool = False,
    *,
    qos_metrics: Optional[Mapping[str, Any]] = None,
    security_policies: Optional[Mapping[str, Any]] = DEFAULT_SECURITY_POLICIES,
):
    """Return a structured safety decision for a candidate sleep action.

    Evaluates:
      1. Link utilization against ``threshold``
      2. Graph connectivity and resilience after removing ``candidate_link``
      3. Actual QoS metrics (``qos_metrics``) against ``qos_limits`` separately
         from link utilization
      4. Configured ``security_policies`` (never reporting ``security_ok=True``
         if ``security_policies`` is ``None`` or empty).
    """
    if topology_graph is None:
        return {
            "safe": False,
            "candidate": None,
            "reason": "Topology graph is missing",
            "utilization_percent": 0.0,
        }

    normalised_candidate = _normalise_link_name(candidate_link)
    if utilization_by_link is None:
        utilization_by_link = {}
    util_value = float(utilization_by_link.get(normalised_candidate, 0.0))

    security_eval = evaluate_security_policies(security_policies)
    security_ok = bool(security_eval["security_ok"])

    if threshold is not None and util_value > float(threshold):
        return {
            "safe": False,
            "candidate": normalised_candidate,
            "utilization_percent": util_value,
            "reason": f"Utilisation {util_value:.2f}% exceeds sleep threshold {float(threshold):.2f}%",
            "connectivity_ok": False,
            "qos_ok": False,
            "resilience_ok": False,
            "security_ok": security_ok,
            "security_evaluated": security_eval["evaluated"],
        }

    if normalised_candidate not in _unique_links(topology_graph):
        return {
            "safe": False,
            "candidate": normalised_candidate,
            "utilization_percent": util_value,
            "reason": f"Candidate link {normalised_candidate} is not present in the topology",
            "connectivity_ok": False,
            "qos_ok": False,
            "resilience_ok": False,
            "security_ok": security_ok,
            "security_evaluated": security_eval["evaluated"],
        }

    reduced_graph = _remove_link(topology_graph, normalised_candidate)
    connectivity_ok = _is_connected(reduced_graph)

    qos_eval = evaluate_qos_compliance(qos_metrics, qos_limits)
    qos_ok = bool(qos_eval["qos_ok"])
    qos_reason = qos_eval["reason"] if not qos_ok else None

    resilience_ok = allow_single_link_disconnect or connectivity_ok
    if not connectivity_ok and not allow_single_link_disconnect:
        qos_reason = "Removing the link disconnects the graph and violates resilience"

    if not security_ok and not qos_reason:
        qos_reason = security_eval["reason"]

    safe = connectivity_ok and qos_ok and resilience_ok and security_ok

    return {
        "safe": safe,
        "candidate": normalised_candidate,
        "utilization_percent": util_value,
        "reason": (
            qos_reason
            if not safe and qos_reason
            else (
                "Graph remains connected and within safety limits"
                if safe
                else "Link sleep violates resilience, QoS, or security constraints"
            )
        ),
        "connectivity_ok": connectivity_ok,
        "qos_ok": qos_ok,
        "resilience_ok": resilience_ok,
        "security_ok": security_ok,
        "security_evaluated": security_eval["evaluated"],
    }


def find_low_utilization_link(
    topology_graph,
    utilization_by_link,
    threshold,
    *,
    qos_metrics: Optional[Mapping[str, Any]] = None,
    security_policies: Optional[Mapping[str, Any]] = DEFAULT_SECURITY_POLICIES,
):
    """Return the best low-utilisation candidate link below the given threshold."""
    if utilization_by_link is None:
        utilization_by_link = {}
    if threshold is None:
        threshold = DEFAULT_LINK_UTILIZATION_THRESHOLD

    candidates = []
    for link_name in _unique_links(topology_graph):
        utilisation = float(utilization_by_link.get(link_name, 0.0))
        if utilisation > float(threshold):
            continue
        decision = check_constraints(
            topology_graph,
            link_name,
            utilization_by_link=utilization_by_link,
            qos_limits=DEFAULT_QOS_LIMITS,
            threshold=float(threshold),
            qos_metrics=qos_metrics,
            security_policies=security_policies,
        )
        if decision["safe"]:
            candidates.append((utilisation, link_name))

    if not candidates:
        return None

    candidates.sort(key=lambda pair: (pair[0], pair[1]))
    return candidates[0][1]


def choose_sleep_action(
    snapshot,
    *,
    threshold=DEFAULT_LINK_UTILIZATION_THRESHOLD,
    qos_limits=None,
    qos_metrics: Optional[Mapping[str, Any]] = None,
    security_policies: Optional[Mapping[str, Any]] = DEFAULT_SECURITY_POLICIES,
):
    """Turn a controller snapshot into a single safe sleep decision."""
    graph = snapshot_to_topology_graph(snapshot)
    util_by_link = snapshot_to_utilization_by_link(snapshot)
    candidate = find_low_utilization_link(
        graph,
        util_by_link,
        threshold,
        qos_metrics=qos_metrics,
        security_policies=security_policies,
    )

    if candidate is None:
        return {
            "action": "none",
            "candidate": None,
            "reason": "No safe low-utilization candidate found",
            "utilization_percent": None,
        }

    decision = check_constraints(
        graph,
        candidate,
        utilization_by_link=util_by_link,
        qos_limits=qos_limits or DEFAULT_QOS_LIMITS,
        threshold=threshold,
        qos_metrics=qos_metrics,
        security_policies=security_policies,
    )
    return {
        "action": "sleep_link" if decision["safe"] else "none",
        "candidate": decision["candidate"],
        "reason": decision["reason"],
        "utilization_percent": decision["utilization_percent"],
        "decision": decision,
    }


def build_default_host_attachments(spec: Optional[FatTreeSpec] = None) -> Dict[str, Dict[str, Any]]:
    """Build the default home edge-switch and port attachment map for all hosts.

    In the canonical k=4 Fat-Tree built by topology/mininet_topo.py, each edge
    switch has k/2 = 2 uplinks on ports 1..2 and k/2 = 2 host links on ports 3..4.
    When a pod's secondary edge switch (s14, s16, s18, s20) sleeps, its hosts
    can be safely migrated onto the pod's primary edge switch (s13, s15, s17, s19)
    at migrated port numbers 13..14.
    """
    if spec is None:
        spec = build_fat_tree_spec(4)

    half = spec.k // 2
    switch_to_pod: Dict[str, int] = {}
    for pod, edges in spec.pod_edge.items():
        for edge in edges:
            switch_to_pod[edge] = pod

    attachments: Dict[str, Dict[str, Any]] = {}
    edge_host_offsets: Dict[str, int] = {edge: 0 for edge in spec.edge_switches}

    for edge, host in spec.host_links:
        offset = edge_host_offsets[edge]
        edge_host_offsets[edge] += 1
        home_port = half + 1 + offset  # port 3 or 4 for k=4
        migrated_port = 13 + offset    # port 13 or 14 on primary pod edge switch
        pod = switch_to_pod[edge]
        primary_edge = spec.pod_edge[pod][0]
        attachments[host] = {
            "host": host,
            "pod": pod,
            "home_switch": edge,
            "home_dpid": _switch_dpid(edge),
            "home_port": home_port,
            "ovs_intf": f"{edge}-eth{home_port}",
            "primary_pod_edge": primary_edge,
            "primary_pod_dpid": _switch_dpid(primary_edge),
            "migrated_port": migrated_port,
            "current_switch": edge,
            "current_dpid": _switch_dpid(edge),
            "current_port": home_port,
            "migrated": False,
            "mac": host_mac_address(host),
            "ip": host_ip_address(host, spec),
        }
    return attachments


def compute_active_forwarding_table(
    spec: FatTreeSpec,
    port_to_link: Mapping[Tuple[int, int], Tuple[str, str]],
    active_switches: Iterable[str],
    active_links: Iterable[str],
    host_attachments: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    """Compute loop-free shortest paths and per-switch OpenFlow output ports.

    Returns:
        {
            "all_hosts_reachable": bool,
            "unreachable_pairs": List[Tuple[str, str]],
            "switch_host_ports": Dict[int, Dict[str, int]],  # dpid -> {host_name: out_port}
            "host_paths": Dict[Tuple[str, str], List[str]],  # (src_host, dst_host) -> [s_edge, ..., s_dst_edge]
        }
    """
    active_sw_set: Set[str] = {_normalise_node(s) for s in active_switches}
    active_link_set: Set[str] = {_normalise_link_name(link) for link in active_links}

    # Build adjacency: switch_name -> {peer_switch_name: local_port_no}
    adjacency: Dict[str, Dict[str, int]] = {sw: {} for sw in active_sw_set}
    for (dpid, port_no), (sw_a, sw_b) in port_to_link.items():
        local_sw = f"s{dpid}"
        peer_sw = sw_b if local_sw == sw_a else sw_a
        link_name = _canonical_link_name(sw_a, sw_b)
        if (
            local_sw in active_sw_set
            and peer_sw in active_sw_set
            and link_name in active_link_set
        ):
            adjacency[local_sw][peer_sw] = int(port_no)

    switch_host_ports: Dict[int, Dict[str, int]] = {
        _switch_dpid(sw): {} for sw in active_sw_set
    }

    # For each destination host, run reverse BFS from its current attachment switch
    dist_to_host: Dict[str, Dict[str, int]] = {}
    next_Switch_to_host: Dict[str, Dict[str, str]] = {}

    for host_name, info in sorted(host_attachments.items()):
        dst_sw = _normalise_node(info["current_switch"])
        dst_port = int(info["current_port"])
        dst_pod = int(info.get("pod", 0))
        dst_idx = _host_index(host_name)

        if dst_sw not in active_sw_set:
            dist_to_host[host_name] = {}
            next_Switch_to_host[host_name] = {}
            continue

        dst_dpid = _switch_dpid(dst_sw)
        switch_host_ports[dst_dpid][host_name] = dst_port

        dist: Dict[str, int] = {dst_sw: 0}
        queue = deque([dst_sw])
        while queue:
            curr = queue.popleft()
            curr_d = dist[curr]
            for nbr in sorted(adjacency.get(curr, {})):
                if nbr not in dist:
                    dist[nbr] = curr_d + 1
                    queue.append(nbr)

        next_hop_sw: Dict[str, str] = {}
        for sw in sorted(active_sw_set):
            if sw == dst_sw or sw not in dist:
                continue
            sw_d = dist[sw]
            # Equal-cost shortest-path neighbors one step closer to dst_sw
            candidates = sorted(
                [nbr for nbr in adjacency[sw] if dist.get(nbr) == sw_d - 1],
                key=_switch_dpid,
            )
            if not candidates:
                continue
            # Deterministic ECMP selection across equal-cost next hops
            chosen = candidates[(dst_pod + dst_idx + _switch_dpid(sw)) % len(candidates)]
            next_hop_sw[sw] = chosen
            switch_host_ports[_switch_dpid(sw)][host_name] = adjacency[sw][chosen]

        dist_to_host[host_name] = dist
        next_Switch_to_host[host_name] = next_hop_sw

    host_paths: Dict[Tuple[str, str], List[str]] = {}
    unreachable_pairs: List[Tuple[str, str]] = []
    hosts_sorted = sorted(host_attachments.keys(), key=_host_index)

    for src_host in hosts_sorted:
        src_sw = _normalise_node(host_attachments[src_host]["current_switch"])
        for dst_host in hosts_sorted:
            if src_host == dst_host:
                continue
            dst_sw = _normalise_node(host_attachments[dst_host]["current_switch"])
            if (
                src_sw not in active_sw_set
                or dst_sw not in active_sw_set
                or src_sw not in dist_to_host.get(dst_host, {})
            ):
                unreachable_pairs.append((src_host, dst_host))
                continue

            path = [src_sw]
            curr = src_sw
            steps = 0
            while curr != dst_sw and steps <= len(spec.switches):
                curr = next_Switch_to_host[dst_host][curr]
                path.append(curr)
                steps += 1
            if curr != dst_sw:
                unreachable_pairs.append((src_host, dst_host))
            else:
                host_paths[(src_host, dst_host)] = path

    return {
        "all_hosts_reachable": len(unreachable_pairs) == 0,
        "unreachable_pairs": unreachable_pairs,
        "switch_host_ports": switch_host_ports,
        "host_paths": host_paths,
    }


class HierarchicalEnergyOptimizer:
    """Stateful hierarchical energy optimizer for the k=4 Fat-Tree."""

    def __init__(
        self,
        spec: Optional[FatTreeSpec] = None,
        *,
        thresholds: Optional[Mapping[str, float]] = None,
        qos_limits: Optional[Mapping[str, float]] = None,
        security_policies: Optional[Mapping[str, Any]] = DEFAULT_SECURITY_POLICIES,
        enable_edge_switch_sleep: bool = True,
        min_warmup_cycles: int = 2,
    ) -> None:
        self.spec = spec or build_fat_tree_spec(4)
        self.thresholds = dict(DEFAULT_HIERARCHICAL_THRESHOLDS)
        if thresholds:
            self.thresholds.update({k: float(v) for k, v in thresholds.items()})
        self.qos_limits = dict(DEFAULT_QOS_LIMITS)
        if qos_limits:
            self.qos_limits.update({k: float(v) for k, v in qos_limits.items()})
        self.security_policies = (
            dict(security_policies) if isinstance(security_policies, Mapping) else None
        )
        self.enable_edge_switch_sleep = bool(enable_edge_switch_sleep)
        self.min_warmup_cycles = int(min_warmup_cycles)
        self.host_attachments = build_default_host_attachments(self.spec)
        self.last_decision: Dict[str, Any] = {}

    def compute_plan(
        self,
        *,
        cycle: int,
        port_to_link: Mapping[Tuple[int, int], Tuple[str, str]],
        link_traffic_mbps: Mapping[str, float],
        link_utilization_percent: Mapping[str, float],
        switch_port_rates_mbps: Mapping[int, Mapping[int, float]],
        current_switch_states: Mapping[str, str],
        current_link_states: Mapping[str, str],
        qos_metrics: Optional[Mapping[str, Any]] = None,
        failed_switches: Iterable[str] = (),
        failed_links: Iterable[str] = (),
    ) -> Dict[str, Any]:
        """Compute the next hierarchical switch, link, migration, and routing state."""
        all_switches = set(self.spec.switches)
        all_links = {
            _canonical_link_name(a, b) for a, b in self.spec.inter_switch_links
        }
        failed_sw_set = {_normalise_node(s) for s in failed_switches}
        failed_link_set = {_normalise_link_name(l) for l in failed_links}

        # 1. Security policy evaluation first
        security_eval = evaluate_security_policies(
            self.security_policies,
            spec=self.spec,
            active_switches=all_switches - failed_sw_set,
            active_links=all_links - failed_link_set,
        )
        if not security_eval["security_ok"]:
            return self._full_active_fallback(
                cycle=cycle,
                port_to_link=port_to_link,
                reason=f"Security policy check failed: {security_eval['reason']}",
                security_eval=security_eval,
                qos_eval=evaluate_qos_compliance(qos_metrics, self.qos_limits),
            )

        # 2. Separate QoS compliance evaluation
        qos_eval = evaluate_qos_compliance(qos_metrics, self.qos_limits)

        # Warm-up cycles keep all components active so initial port baselines
        # and discovery complete cleanly.
        if cycle < self.min_warmup_cycles or not port_to_link:
            return self._full_active_fallback(
                cycle=cycle,
                port_to_link=port_to_link,
                reason=f"Warm-up cycle {cycle} (< {self.min_warmup_cycles})",
                security_eval=security_eval,
                qos_eval=qos_eval,
            )

        # If QoS is violated, wake everything immediately to restore SLOs
        if not qos_eval["qos_ok"]:
            return self._full_active_fallback(
                cycle=cycle,
                port_to_link=port_to_link,
                reason=f"QoS degradation detected ({qos_eval['reason']}); waking all components",
                security_eval=security_eval,
                qos_eval=qos_eval,
            )

        # 3. Calculate per-pod and per-edge-switch traffic demand (in Mbps)
        pod_demand_mbps: Dict[int, float] = {}
        secondary_edge_demand_mbps: Dict[int, float] = {}

        for pod in range(self.spec.k):
            edge0, edge1 = self.spec.pod_edge[pod]
            agg0, agg1 = self.spec.pod_aggregation[pod]
            dpid_e0 = _switch_dpid(edge0)
            dpid_e1 = _switch_dpid(edge1)

            e0_ports = switch_port_rates_mbps.get(dpid_e0, {})
            e1_ports = switch_port_rates_mbps.get(dpid_e1, {})

            # Host ports on edge0: home ports (3, 4) + migrated ports (13, 14)
            e0_home_mbps = float(e0_ports.get(3, 0.0)) + float(e0_ports.get(4, 0.0))
            e1_migrated_mbps = float(e0_ports.get(13, 0.0)) + float(e0_ports.get(14, 0.0))
            e1_home_mbps = float(e1_ports.get(3, 0.0)) + float(e1_ports.get(4, 0.0))

            # Also check uplink traffic on pod links
            pod_uplink_rates = [
                float(link_traffic_mbps.get(_canonical_link_name(edge0, agg0), 0.0)),
                float(link_traffic_mbps.get(_canonical_link_name(edge0, agg1), 0.0)),
                float(link_traffic_mbps.get(_canonical_link_name(edge1, agg0), 0.0)),
                float(link_traffic_mbps.get(_canonical_link_name(edge1, agg1), 0.0)),
            ]

            sec_demand = max(e1_home_mbps, e1_migrated_mbps)
            tot_pod_demand = max(
                e0_home_mbps + sec_demand,
                sum(pod_uplink_rates),
            )
            secondary_edge_demand_mbps[pod] = sec_demand
            pod_demand_mbps[pod] = tot_pod_demand

        max_pod_demand = max(pod_demand_mbps.values()) if pod_demand_mbps else 0.0
        max_link_util = (
            max(float(v) for v in link_utilization_percent.values())
            if link_utilization_percent
            else 0.0
        )

        # 4. Determine target active switches and host attachments per pod
        target_active_switches: Set[str] = set()
        next_attachments = build_default_host_attachments(self.spec)

        # Edge switch tier (Tier 3)
        for pod in range(self.spec.k):
            edge0, edge1 = self.spec.pod_edge[pod]
            target_active_switches.add(edge0)

            edge1_currently_sleeping = (
                current_switch_states.get(edge1, ACTIVE) == SLEEP
            )
            sec_mbps = secondary_edge_demand_mbps[pod]
            pod_mbps = pod_demand_mbps[pod]

            if not self.enable_edge_switch_sleep or edge0 in failed_sw_set:
                edge1_should_sleep = False
            elif edge1_currently_sleeping:
                # Stay asleep unless demand exceeds wake threshold
                edge1_should_sleep = (
                    sec_mbps <= self.thresholds["edge_wake_traffic_mbps"]
                    and pod_mbps <= self.thresholds["pod_edge_wake_traffic_mbps"]
                )
            else:
                # Enter sleep when demand is below sleep threshold
                edge1_should_sleep = (
                    sec_mbps <= self.thresholds["edge_sleep_traffic_mbps"]
                    and pod_mbps <= self.thresholds["pod_edge_sleep_traffic_mbps"]
                )

            if edge1_should_sleep and edge1 not in failed_sw_set:
                # Migrate edge1's hosts onto edge0
                for host, info in next_attachments.items():
                    if info["home_switch"] == edge1:
                        info["current_switch"] = edge0
                        info["current_dpid"] = _switch_dpid(edge0)
                        info["current_port"] = info["migrated_port"]
                        info["migrated"] = True
            else:
                target_active_switches.add(edge1)

        # Aggregation switch tier (Tier 2)
        any_secondary_agg_active = False
        for pod in range(self.spec.k):
            agg0, agg1 = self.spec.pod_aggregation[pod]
            target_active_switches.add(agg0)

            agg1_currently_sleeping = (
                current_switch_states.get(agg1, ACTIVE) == SLEEP
            )
            pod_mbps = pod_demand_mbps[pod]
            if agg0 in failed_sw_set:
                agg1_should_wake = True
            elif agg1_currently_sleeping:
                agg1_should_wake = (
                    pod_mbps >= self.thresholds["secondary_agg_wake_traffic_mbps"]
                    or max_link_util >= self.thresholds["wake_link_utilization_percent"]
                )
            else:
                agg1_should_wake = (
                    pod_mbps > self.thresholds["secondary_agg_sleep_traffic_mbps"]
                    or max_link_util > self.thresholds["sleep_link_utilization_percent"]
                )

            if agg1_should_wake:
                target_active_switches.add(agg1)
                any_secondary_agg_active = True

        # Core switch tier (Tier 1)
        # s1 (Group 0 primary) is always active (unless failed, in which case s3)
        c1, c2, c3, c4 = self.spec.core_switches[:4]
        if c1 not in failed_sw_set:
            target_active_switches.add(c1)
        else:
            target_active_switches.add(c3)

        # Second Group 0 core switch (s3): wakes for medium+ load
        c3_currently_sleeping = current_switch_states.get(c3, ACTIVE) == SLEEP
        if c3_currently_sleeping:
            c3_wake = (
                max_pod_demand >= self.thresholds["second_core_wake_traffic_mbps"]
                or max_link_util >= self.thresholds["wake_link_utilization_percent"]
            )
        else:
            c3_wake = (
                max_pod_demand > self.thresholds["second_core_sleep_traffic_mbps"]
                or max_link_util > self.thresholds["sleep_link_utilization_percent"]
            )
        if c3_wake and c3 not in failed_sw_set:
            target_active_switches.add(c3)

        # Group 1 core switches (s2, s4): only needed when secondary agg switches are active
        if any_secondary_agg_active:
            if c2 not in failed_sw_set:
                target_active_switches.add(c2)
            c4_currently_sleeping = current_switch_states.get(c4, ACTIVE) == SLEEP
            c4_wake = (
                max_pod_demand >= self.thresholds["full_core_wake_traffic_mbps"]
                if c4_currently_sleeping
                else max_pod_demand > self.thresholds["full_core_sleep_traffic_mbps"]
            )
            if c4_wake and c4 not in failed_sw_set:
                target_active_switches.add(c4)

        target_active_switches -= failed_sw_set

        # 5. Determine target active inter-switch links
        # A link is active iff both of its endpoint switches are active and the link has not failed.
        target_active_links: Set[str] = set()
        for sw_a, sw_b in self.spec.inter_switch_links:
            link_name = _canonical_link_name(sw_a, sw_b)
            if (
                sw_a in target_active_switches
                and sw_b in target_active_switches
                and link_name not in failed_link_set
            ):
                target_active_links.add(link_name)

        # 6. Compute forwarding table & verify 100% host-pair reachability
        routing = compute_active_forwarding_table(
            self.spec,
            port_to_link,
            target_active_switches,
            target_active_links,
            next_attachments,
        )
        if not routing["all_hosts_reachable"]:
            return self._full_active_fallback(
                cycle=cycle,
                port_to_link=port_to_link,
                reason=(
                    "Candidate consolidation would leave "
                    f"{len(routing['unreachable_pairs'])} host pairs unreachable; "
                    "retaining full active topology"
                ),
                security_eval=security_eval,
                qos_eval=qos_eval,
            )

        # 7. Re-verify security policies on the exact candidate active topology,
        # host migrations, and forwarding paths.
        host_attachment_switches = {
            h: info["current_switch"] for h, info in next_attachments.items()
        }
        security_post = evaluate_security_policies(
            self.security_policies,
            spec=self.spec,
            active_switches=target_active_switches,
            active_links=target_active_links,
            host_attachments=host_attachment_switches,
            forwarding_paths=routing["host_paths"],
        )
        if not security_post["security_ok"]:
            return self._full_active_fallback(
                cycle=cycle,
                port_to_link=port_to_link,
                reason=f"Candidate topology violated security policy: {security_post['reason']}",
                security_eval=security_post,
                qos_eval=qos_eval,
            )

        # Build state maps and deltas
        switch_states = {
            sw: (ACTIVE if sw in target_active_switches else SLEEP)
            for sw in self.spec.switches
        }
        link_states = {
            _canonical_link_name(a, b): (
                ACTIVE if _canonical_link_name(a, b) in target_active_links else SLEEP
            )
            for a, b in self.spec.inter_switch_links
        }

        woken_switches = sorted(
            sw for sw, st in switch_states.items()
            if st == ACTIVE and current_switch_states.get(sw, ACTIVE) == SLEEP
        )
        slept_switches = sorted(
            sw for sw, st in switch_states.items()
            if st == SLEEP and current_switch_states.get(sw, ACTIVE) == ACTIVE
        )
        woken_links = sorted(
            lk for lk, st in link_states.items()
            if st == ACTIVE and current_link_states.get(lk, ACTIVE) == SLEEP
        )
        slept_links = sorted(
            lk for lk, st in link_states.items()
            if st == SLEEP and current_link_states.get(lk, ACTIVE) == ACTIVE
        )

        self.host_attachments = next_attachments
        physical_attachments = build_default_host_attachments(self.spec)
        physical_active_switches = set(target_active_switches) | set(self.spec.edge_switches)
        physical_active_links = set(target_active_links)
        for pod in range(self.spec.k):
            primary_agg = self.spec.pod_aggregation[pod][0]
            for edge_sw in self.spec.pod_edge[pod]:
                physical_active_links.add(_canonical_link_name(edge_sw, primary_agg))
        physical_routing = compute_active_forwarding_table(
            self.spec,
            port_to_link,
            physical_active_switches,
            physical_active_links,
            physical_attachments,
        )
        plan = {
            "cycle": cycle,
            "status": "optimized",
            "reason": (
                f"Active: {len(target_active_switches)}/{len(self.spec.switches)} switches, "
                f"{len(target_active_links)}/{len(all_links)} links "
                f"(max_pod_demand={max_pod_demand:.2f} Mbps, max_link_util={max_link_util:.2f}%)"
            ),
            "switch_states": switch_states,
            "link_states": link_states,
            "active_switches": sorted(target_active_switches, key=_switch_dpid),
            "sleeping_switches": sorted(all_switches - target_active_switches, key=_switch_dpid),
            "active_links": sorted(target_active_links),
            "sleeping_links": sorted(all_links - target_active_links),
            "physical_active_links": sorted(physical_active_links),
            "physical_sleeping_links": sorted(all_links - physical_active_links),
            "physical_sleeping_switches": sorted(all_switches - physical_active_switches, key=_switch_dpid),
            "woken_switches": woken_switches,
            "slept_switches": slept_switches,
            "woken_links": woken_links,
            "slept_links": slept_links,
            "host_attachments": next_attachments,
            "migrated_hosts": sorted(
                h for h, info in next_attachments.items() if info["migrated"]
            ),
            "routing": routing,
            "physical_routing": physical_routing,
            "pod_demand_mbps": pod_demand_mbps,
            "secondary_edge_demand_mbps": secondary_edge_demand_mbps,
            "max_pod_demand_mbps": round(max_pod_demand, 3),
            "max_link_utilization_percent": round(max_link_util, 3),
            "connectivity_ok": routing["all_hosts_reachable"],
            "resilience_ok": routing["all_hosts_reachable"],
            "qos_ok": qos_eval["qos_ok"],
            "qos_evaluation": qos_eval,
            "security_ok": security_post["security_ok"],
            "security_evaluation": security_post,
        }
        self.last_decision = plan
        return plan

    def _full_active_fallback(
        self,
        *,
        cycle: int,
        port_to_link: Mapping[Tuple[int, int], Tuple[str, str]],
        reason: str,
        security_eval: Mapping[str, Any],
        qos_eval: Mapping[str, Any],
    ) -> Dict[str, Any]:
        all_switches = set(self.spec.switches)
        all_links = {
            _canonical_link_name(a, b) for a, b in self.spec.inter_switch_links
        }
        default_attachments = build_default_host_attachments(self.spec)
        routing = compute_active_forwarding_table(
            self.spec,
            port_to_link,
            all_switches,
            all_links,
            default_attachments,
        )
        self.host_attachments = default_attachments
        plan = {
            "cycle": cycle,
            "status": "full_active",
            "reason": reason,
            "switch_states": {sw: ACTIVE for sw in self.spec.switches},
            "link_states": {lk: ACTIVE for lk in sorted(all_links)},
            "active_switches": sorted(all_switches, key=_switch_dpid),
            "sleeping_switches": [],
            "active_links": sorted(all_links),
            "sleeping_links": [],
            "physical_active_links": sorted(all_links),
            "physical_sleeping_links": [],
            "physical_sleeping_switches": [],
            "woken_switches": [],
            "slept_switches": [],
            "woken_links": [],
            "slept_links": [],
            "host_attachments": default_attachments,
            "migrated_hosts": [],
            "routing": routing,
            "physical_routing": routing,
            "pod_demand_mbps": {p: 0.0 for p in range(self.spec.k)},
            "secondary_edge_demand_mbps": {p: 0.0 for p in range(self.spec.k)},
            "max_pod_demand_mbps": 0.0,
            "max_link_utilization_percent": 0.0,
            "connectivity_ok": routing["all_hosts_reachable"],
            "resilience_ok": routing["all_hosts_reachable"],
            "qos_ok": bool(qos_eval.get("qos_ok", True)),
            "qos_evaluation": dict(qos_eval),
            "security_ok": bool(security_eval.get("security_ok", False)),
            "security_evaluation": dict(security_eval),
        }
        self.last_decision = plan
        return plan
