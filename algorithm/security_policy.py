"""Security policy definition and evaluation for SDN energy optimization.

Responsibilities are intentionally separated from link-utilization monitoring,
QoS evaluation, and energy modeling. In accordance with project requirements,
security is never reported as passed when no policies are configured or
evaluated.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from topology.fattree_spec import FatTreeSpec, build_fat_tree_spec


DEFAULT_SECURITY_POLICIES: Dict[str, Any] = {
    "enabled": True,
    "policy_id": "fattree_k4_default_security_v1",
    "allowed_host_subnet": "10.0.0.0/8",
    "enforce_tier_hierarchy": True,
    "enforce_pod_migration_boundary": True,
    "forbid_core_host_attachment": True,
    "forbid_aggregation_host_attachment": True,
    "blocked_switches": (),
    "blocked_links": (),
    "isolated_hosts": (),
}


def _normalise_node(node: Any) -> str:
    return str(node).strip().lower()


def _canonical_link_name(a: Any, b: Any) -> str:
    left = _normalise_node(a)
    right = _normalise_node(b)
    if left == right:
        raise ValueError(f"Link endpoints must be distinct: {a!r}")
    return f"{min(left, right)}-{max(left, right)}"


def _normalise_link(link: Any) -> str:
    if isinstance(link, str):
        parts = [p.strip().lower() for p in link.split("-") if p.strip()]
        if len(parts) != 2:
            raise ValueError(f"Invalid link representation: {link!r}")
        return _canonical_link_name(parts[0], parts[1])
    if isinstance(link, (tuple, list)) and len(link) == 2:
        return _canonical_link_name(link[0], link[1])
    raise TypeError(f"Unsupported link representation: {link!r}")


def evaluate_security_policies(
    policies: Optional[Mapping[str, Any]],
    *,
    spec: Optional[FatTreeSpec] = None,
    active_switches: Optional[Iterable[str]] = None,
    active_links: Optional[Iterable[Any]] = None,
    host_attachments: Optional[Mapping[str, str]] = None,
    forwarding_paths: Optional[Mapping[Tuple[str, str], Sequence[str]]] = None,
) -> Dict[str, Any]:
    """Evaluate configured security policies against a candidate network state.

    If ``policies`` is ``None``, empty, or disabled, returns ``security_ok=False``
    and ``evaluated=False`` so callers never report security as passed when no
    policies were configured or evaluated.
    """
    if not policies or not isinstance(policies, Mapping):
        return {
            "evaluated": False,
            "security_ok": False,
            "status": "not_configured",
            "policy_id": None,
            "violations": ["No security policies configured or evaluated"],
            "reason": "No security policies configured or evaluated",
        }

    if policies.get("enabled") is False:
        return {
            "evaluated": False,
            "security_ok": False,
            "status": "disabled",
            "policy_id": policies.get("policy_id"),
            "violations": ["Security policy evaluation is disabled"],
            "reason": "Security policy evaluation is disabled",
        }

    rule_keys = {
        "allowed_host_subnet",
        "enforce_tier_hierarchy",
        "enforce_pod_migration_boundary",
        "forbid_core_host_attachment",
        "forbid_aggregation_host_attachment",
        "blocked_switches",
        "blocked_links",
        "isolated_hosts",
    }
    if not any(k in policies for k in rule_keys):
        return {
            "evaluated": False,
            "security_ok": False,
            "status": "no_rules",
            "policy_id": policies.get("policy_id"),
            "violations": ["Security policy mapping contains no evaluable rules"],
            "reason": "Security policy mapping contains no evaluable rules",
        }

    if spec is None:
        spec = build_fat_tree_spec(4)

    violations: List[str] = []

    # 1. Host subnet validation
    subnet_str = policies.get("allowed_host_subnet")
    if subnet_str:
        try:
            allowed_net = ipaddress.ip_network(str(subnet_str), strict=False)
            for host, ip_cidr in spec.host_ips.items():
                ip_addr = ipaddress.ip_interface(ip_cidr).ip
                if ip_addr not in allowed_net:
                    violations.append(
                        f"Host {host} IP {ip_addr} is outside allowed subnet {allowed_net}"
                    )
        except ValueError as exc:
            violations.append(f"Invalid allowed_host_subnet {subnet_str!r}: {exc}")

    # 2. Blocked switches and links check
    blocked_switches: Set[str] = {
        _normalise_node(s) for s in (policies.get("blocked_switches") or ())
    }
    blocked_links: Set[str] = {
        _normalise_link(link) for link in (policies.get("blocked_links") or ())
    }
    isolated_hosts: Set[str] = {
        _normalise_node(h) for h in (policies.get("isolated_hosts") or ())
    }

    if active_switches is not None:
        active_sw_set = {_normalise_node(s) for s in active_switches}
        forbidden_active_sw = sorted(active_sw_set & blocked_switches)
        if forbidden_active_sw:
            violations.append(
                f"Blocked switches remain active: {forbidden_active_sw}"
            )

    if active_links is not None:
        active_link_set = {_normalise_link(link) for link in active_links}
        forbidden_active_links = sorted(active_link_set & blocked_links)
        if forbidden_active_links:
            violations.append(
                f"Blocked inter-switch links remain active: {forbidden_active_links}"
            )

        # Tier hierarchy check on active links
        if policies.get("enforce_tier_hierarchy", True):
            allowed_role_pairs = {
                ("aggregation", "core"),
                ("core", "aggregation"),
                ("aggregation", "edge"),
                ("edge", "aggregation"),
            }
            for link_name in sorted(active_link_set):
                a, b = link_name.split("-")
                role_a = spec.switch_roles.get(a)
                role_b = spec.switch_roles.get(b)
                if role_a is not None and role_b is not None:
                    if (role_a, role_b) not in allowed_role_pairs:
                        violations.append(
                            f"Link {link_name} violates Fat-Tree tier hierarchy ({role_a}<->{role_b})"
                        )

    # 3. Host attachment and pod migration boundary checks
    if host_attachments is not None:
        switch_to_pod: Dict[str, int] = {}
        for pod, edges in spec.pod_edge.items():
            for edge in edges:
                switch_to_pod[edge] = pod
        for pod, aggs in spec.pod_aggregation.items():
            for agg in aggs:
                switch_to_pod[agg] = pod

        for host_raw, target_sw_raw in sorted(host_attachments.items()):
            host = _normalise_node(host_raw)
            target_sw = _normalise_node(target_sw_raw)
            role = spec.switch_roles.get(target_sw)

            if policies.get("forbid_core_host_attachment", True) and role == "core":
                violations.append(
                    f"Host {host} cannot attach directly to core switch {target_sw}"
                )
            if (
                policies.get("forbid_aggregation_host_attachment", True)
                and role == "aggregation"
            ):
                violations.append(
                    f"Host {host} cannot attach directly to aggregation switch {target_sw}"
                )
            if target_sw in blocked_switches:
                violations.append(
                    f"Host {host} is attached to blocked switch {target_sw}"
                )

            if policies.get("enforce_pod_migration_boundary", True):
                home_edge = spec.host_to_edge.get(host)
                if home_edge is not None:
                    home_pod = switch_to_pod.get(home_edge)
                    target_pod = switch_to_pod.get(target_sw)
                    if home_pod is not None and target_pod != home_pod:
                        violations.append(
                            f"Host {host} migration {home_edge}->{target_sw} crosses pod boundary "
                            f"(pod {home_pod} -> pod {target_pod})"
                        )

    # 4. Forwarding path policy check
    if forwarding_paths is not None:
        for (src_host_raw, dst_host_raw), path in forwarding_paths.items():
            src_host = _normalise_node(src_host_raw)
            dst_host = _normalise_node(dst_host_raw)
            if src_host in isolated_hosts or dst_host in isolated_hosts:
                if path:
                    violations.append(
                        f"Isolated host {src_host if src_host in isolated_hosts else dst_host} "
                        f"has an active forwarding path"
                    )
                continue

            norm_path = [_normalise_node(node) for node in path]
            for sw in norm_path:
                if sw in blocked_switches:
                    violations.append(
                        f"Path {src_host}->{dst_host} traverses blocked switch {sw}"
                    )
            for idx in range(len(norm_path) - 1):
                hop_link = _canonical_link_name(norm_path[idx], norm_path[idx + 1])
                if hop_link in blocked_links:
                    violations.append(
                        f"Path {src_host}->{dst_host} traverses blocked link {hop_link}"
                    )
                if policies.get("enforce_tier_hierarchy", True):
                    r1 = spec.switch_roles.get(norm_path[idx])
                    r2 = spec.switch_roles.get(norm_path[idx + 1])
                    if r1 and r2 and (r1, r2) not in {
                        ("edge", "aggregation"),
                        ("aggregation", "edge"),
                        ("aggregation", "core"),
                        ("core", "aggregation"),
                    }:
                        violations.append(
                            f"Path {src_host}->{dst_host} has invalid tier transition "
                            f"{norm_path[idx]}({r1})->{norm_path[idx + 1]}({r2})"
                        )

    security_ok = len(violations) == 0
    return {
        "evaluated": True,
        "security_ok": security_ok,
        "status": "passed" if security_ok else "violated",
        "policy_id": policies.get("policy_id", "custom"),
        "violations": violations,
        "reason": (
            "All configured security policies satisfied"
            if security_ok
            else "; ".join(violations)
        ),
    }
