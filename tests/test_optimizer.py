import math
import unittest

from algorithm.component_energy_model import estimate_power_from_states
from algorithm.optimizer import (
    ACTIVE,
    SLEEP,
    HierarchicalEnergyOptimizer,
    check_constraints,
    find_low_utilization_link,
)
from algorithm.security_policy import DEFAULT_SECURITY_POLICIES, evaluate_security_policies
from topology.fattree_spec import build_fat_tree_spec


def build_graph():
    return {
        "s1": {"s2": 1.0, "s3": 1.0, "s4": 1.0},
        "s2": {"s1": 1.0, "s3": 1.0, "s4": 1.0},
        "s3": {"s1": 1.0, "s2": 1.0, "s5": 1.0},
        "s4": {"s1": 1.0, "s2": 1.0, "s6": 1.0},
        "s5": {"s3": 1.0},
        "s6": {"s4": 1.0},
    }


def build_k4_port_to_link():
    spec = build_fat_tree_spec(4)
    port_counters = {sw: 0 for sw in spec.switches}
    port_to_link = {}
    for sw_a, sw_b in spec.inter_switch_links:
        port_counters[sw_a] += 1
        port_counters[sw_b] += 1
        dpid_a = int(sw_a[1:])
        dpid_b = int(sw_b[1:])
        canonical = (f"s{min(dpid_a, dpid_b)}", f"s{max(dpid_a, dpid_b)}")
        port_to_link[(dpid_a, port_counters[sw_a])] = canonical
        port_to_link[(dpid_b, port_counters[sw_b])] = canonical
    return spec, port_to_link


def test_find_low_utilization_link_returns_safe_candidate():
    topology_graph = build_graph()
    utilization_by_link = {
        "s1-s2": 0.2,
        "s1-s3": 3.0,
        "s1-s4": 8.0,
        "s2-s3": 7.5,
        "s2-s4": 9.0,
        "s3-s5": 1.0,
        "s4-s6": 4.0,
    }

    candidate = find_low_utilization_link(topology_graph, utilization_by_link, threshold=5.0)

    assert candidate == "s1-s2"


def test_check_constraints_rejects_link_that_disconnects_graph():
    topology_graph = build_graph()
    candidate = "s3-s5"

    result = check_constraints(
        topology_graph,
        candidate,
        utilization_by_link={candidate: 1.0},
        qos_limits={"avg_rtt_ms": 20.0},
    )

    assert result["safe"] is False
    assert result["reason"]


def test_check_constraints_accepts_redundant_low_utilization_link():
    topology_graph = build_graph()
    candidate = "s1-s2"

    result = check_constraints(
        topology_graph,
        candidate,
        utilization_by_link={candidate: 0.1},
        qos_limits={"avg_rtt_ms": 30.0},
    )

    assert result["safe"] is True
    assert result["candidate"] == "s1-s2"
    assert math.isclose(result["utilization_percent"], 0.1, rel_tol=0.0, abs_tol=1e-9)


class OptimizerConstraintAndHierarchyTests(unittest.TestCase):
    def test_legacy_constraint_functions(self):
        test_find_low_utilization_link_returns_safe_candidate()
        test_check_constraints_rejects_link_that_disconnects_graph()
        test_check_constraints_accepts_redundant_low_utilization_link()

    def test_security_never_passes_when_no_policies_are_configured(self):
        res_none = evaluate_security_policies(None)
        self.assertFalse(res_none["evaluated"])
        self.assertFalse(res_none["security_ok"])

        res_empty = evaluate_security_policies({})
        self.assertFalse(res_empty["evaluated"])
        self.assertFalse(res_empty["security_ok"])

        graph = build_graph()
        decision = check_constraints(
            graph,
            "s1-s2",
            utilization_by_link={"s1-s2": 0.1},
            security_policies={},
        )
        self.assertFalse(decision["security_ok"])
        self.assertFalse(decision["safe"])

    def test_qos_metrics_are_evaluated_separately_from_utilization(self):
        graph = build_graph()
        # Link utilization is 2.5% (above 1.0% loss limit if conflated, but below 5% util threshold),
        # while actual measured QoS packet loss is 0.0% and RTT is 1.2 ms.
        ok_decision = check_constraints(
            graph,
            "s1-s2",
            utilization_by_link={"s1-s2": 2.5},
            threshold=5.0,
            qos_limits={"avg_rtt_ms": 30.0, "packet_loss_percent": 1.0},
            qos_metrics={"average_rtt_ms": 1.2, "average_packet_loss_percent": 0.0},
        )
        self.assertTrue(ok_decision["qos_ok"])
        self.assertTrue(ok_decision["safe"])

        # Now supply degraded measured QoS while utilization is 0.1%
        bad_qos_decision = check_constraints(
            graph,
            "s1-s2",
            utilization_by_link={"s1-s2": 0.1},
            threshold=5.0,
            qos_limits={"avg_rtt_ms": 30.0, "packet_loss_percent": 1.0},
            qos_metrics={"average_rtt_ms": 45.0, "average_packet_loss_percent": 0.0},
        )
        self.assertFalse(bad_qos_decision["qos_ok"])
        self.assertFalse(bad_qos_decision["safe"])

    def test_hierarchical_optimizer_scales_from_idle_to_high_and_back(self):
        spec, port_to_link = build_k4_port_to_link()
        optimizer = HierarchicalEnergyOptimizer(spec, min_warmup_cycles=2)

        sw_states = {sw: ACTIVE for sw in spec.switches}
        lk_states = {
            f"{min(a, b, key=lambda x: int(x[1:]))}-{max(a, b, key=lambda x: int(x[1:]))}": ACTIVE
            for a, b in spec.inter_switch_links
        }

        # 1. Idle (0 Mbps): 9 active switches, 8 active links, 8 migrated hosts -> 3,344 W
        idle_plan = optimizer.compute_plan(
            cycle=3,
            port_to_link=port_to_link,
            link_traffic_mbps={},
            link_utilization_percent={},
            switch_port_rates_mbps={},
            current_switch_states=sw_states,
            current_link_states=lk_states,
            qos_metrics={"average_rtt_ms": 0.5, "average_packet_loss_percent": 0.0},
        )
        self.assertEqual(len(idle_plan["active_switches"]), 9)
        self.assertEqual(len(idle_plan["sleeping_switches"]), 11)
        self.assertEqual(len(idle_plan["active_links"]), 8)
        self.assertEqual(len(idle_plan["sleeping_links"]), 24)
        self.assertEqual(len(idle_plan["migrated_hosts"]), 8)
        self.assertTrue(idle_plan["connectivity_ok"])
        self.assertTrue(idle_plan["security_ok"])
        idle_power = estimate_power_from_states(idle_plan["switch_states"], idle_plan["link_states"])
        self.assertAlmostEqual(idle_power["total_power_w"], 3344.0)

        # 2. Low load (10 Mbps per flow across all 4 pods): wakes edge switches & restores hosts -> 4,660 W
        low_port_rates = {
            13: {3: 10.0, 13: 10.0},
            15: {3: 10.0, 13: 10.0},
            17: {3: 10.0, 13: 10.0},
            19: {3: 10.0, 13: 10.0},
        }
        low_plan = optimizer.compute_plan(
            cycle=4,
            port_to_link=port_to_link,
            link_traffic_mbps={"s5-s13": 10.0, "s7-s15": 10.0, "s9-s17": 10.0, "s11-s19": 10.0},
            link_utilization_percent={"s5-s13": 1.0, "s7-s15": 1.0, "s9-s17": 1.0, "s11-s19": 1.0},
            switch_port_rates_mbps=low_port_rates,
            current_switch_states=idle_plan["switch_states"],
            current_link_states=idle_plan["link_states"],
            qos_metrics={"average_rtt_ms": 1.0, "average_packet_loss_percent": 0.0},
        )
        self.assertEqual(len(low_plan["active_switches"]), 13)
        self.assertEqual(len(low_plan["active_links"]), 12)
        self.assertEqual(len(low_plan["migrated_hosts"]), 0)
        self.assertTrue(low_plan["connectivity_ok"])
        low_power = estimate_power_from_states(low_plan["switch_states"], low_plan["link_states"])
        self.assertAlmostEqual(low_power["total_power_w"], 4660.0)

        # 3. Medium load (25 Mbps per flow): wakes second Group 0 core switch (s3) -> 5,136 W
        med_port_rates = {
            13: {3: 25.0}, 14: {3: 25.0},
            15: {3: 25.0}, 16: {3: 25.0},
            17: {3: 25.0}, 18: {3: 25.0},
            19: {3: 25.0}, 20: {3: 25.0},
        }
        med_plan = optimizer.compute_plan(
            cycle=5,
            port_to_link=port_to_link,
            link_traffic_mbps={"s5-s13": 25.0, "s7-s16": 25.0, "s9-s17": 25.0, "s11-s20": 25.0},
            link_utilization_percent={"s5-s13": 2.5, "s7-s16": 2.5, "s9-s17": 2.5, "s11-s20": 2.5},
            switch_port_rates_mbps=med_port_rates,
            current_switch_states=low_plan["switch_states"],
            current_link_states=low_plan["link_states"],
            qos_metrics={"average_rtt_ms": 1.2, "average_packet_loss_percent": 0.0},
        )
        self.assertEqual(len(med_plan["active_switches"]), 14)
        self.assertEqual(len(med_plan["active_links"]), 16)
        self.assertTrue(med_plan["connectivity_ok"])
        med_power = estimate_power_from_states(med_plan["switch_states"], med_plan["link_states"])
        self.assertAlmostEqual(med_power["total_power_w"], 5136.0)

        # 4. High load (60 Mbps per flow): wakes all 20 switches and 32 links -> 7,600 W
        high_port_rates = {
            13: {3: 60.0}, 14: {3: 60.0},
            15: {3: 60.0}, 16: {3: 60.0},
            17: {3: 60.0}, 18: {3: 60.0},
            19: {3: 60.0}, 20: {3: 60.0},
        }
        high_plan = optimizer.compute_plan(
            cycle=6,
            port_to_link=port_to_link,
            link_traffic_mbps={"s5-s13": 60.0, "s7-s16": 60.0, "s9-s17": 60.0, "s11-s20": 60.0},
            link_utilization_percent={"s5-s13": 6.0, "s7-s16": 6.0, "s9-s17": 6.0, "s11-s20": 6.0},
            switch_port_rates_mbps=high_port_rates,
            current_switch_states=med_plan["switch_states"],
            current_link_states=med_plan["link_states"],
            qos_metrics={"average_rtt_ms": 1.5, "average_packet_loss_percent": 0.0},
        )
        self.assertEqual(len(high_plan["active_switches"]), 20)
        self.assertEqual(len(high_plan["active_links"]), 32)
        self.assertTrue(high_plan["connectivity_ok"])
        high_power = estimate_power_from_states(high_plan["switch_states"], high_plan["link_states"])
        self.assertAlmostEqual(high_power["total_power_w"], 7600.0)


if __name__ == "__main__":
    unittest.main()
