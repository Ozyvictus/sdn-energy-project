"""Mininet launcher for the canonical k-ary Fat-Tree topology.

Run from the project root after starting launch.py:
    sudo -E python3 -m topology.mininet_topo

The topology inventory itself lives in topology/fattree_spec.py so that its
structure can be unit-tested without installing Mininet.
"""

from __future__ import annotations

import os
import subprocess
import time

from topology.port_map import (
    MININET_PORT_MAP_PATH,
    build_switch_port_map,
    mininet_interface_port,
    write_switch_port_map,
)

from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.net import Mininet
from mininet.node import OVSKernelSwitch, RemoteController

from config import (
    ENABLE_STP,
    FAT_TREE_K,
    HOST_LINK_BW_MBPS,
    OPENFLOW_PORT,
    STP_CONVERGENCE_SECONDS,
    SWITCH_LINK_BW_MBPS,
)
from topology.fattree_spec import build_fat_tree_spec


def build_topology(k: int = FAT_TREE_K, *, enable_stp: bool = ENABLE_STP):
    """Build and start a Mininet Fat-Tree controlled by the local OS-Ken app.

    Switch IDs are deterministic: core first, then aggregation, then edge.
    Hosts receive deterministic 10.0.0.x/8 addresses. STP remains enabled by
    default to preserve the current project's loop-protection behavior while
    the forwarding strategy is still the existing L2 learning switch.
    """
    spec = build_fat_tree_spec(
        k,
        host_link_bw=HOST_LINK_BW_MBPS,
        switch_link_bw=SWITCH_LINK_BW_MBPS,
    )

    net = Mininet(
        controller=RemoteController,
        switch=OVSKernelSwitch,
        link=TCLink,
        autoSetMacs=True,
    )
    controller = net.addController(
        "c0",
        controller=RemoteController,
        ip="127.0.0.1",
        port=OPENFLOW_PORT,
    )

    switch_objects = {
        name: net.addSwitch(name, protocols="OpenFlow13")
        for name in spec.switches
    }
    host_objects = {
        name: net.addHost(name, ip=spec.host_ips[name])
        for name in spec.hosts
    }

    # Inter-switch fabric links are 1000 Mbps in the logical capacity model
    # (SWITCH_LINK_BW_MBPS), while each pod's 4 hosts are already shaped at
    # 100 Mbps (max 400 Mbps aggregate per pod). Omitting redundant kernel
    # sch_htb qdiscs on the 32 inter-switch links avoids 4 cascaded HTB
    # token-bucket evaluations and r2q quantum warnings per packet hop.
    for switch_a, switch_b in spec.inter_switch_links:
        net.addLink(
            switch_objects[switch_a],
            switch_objects[switch_b],
            gro=True,
        )

    for edge_switch, host in spec.host_links:
        net.addLink(
            host_objects[host],
            switch_objects[edge_switch],
            bw=HOST_LINK_BW_MBPS,
            gro=True,
        )

    net.build()

    # Publish the physical switch-to-switch inventory from Mininet's actual
    # interface port numbers. This includes STP-blocked links that LLDP cannot
    # necessarily discover while STP is active.
    link_endpoints = [
        (
            link.intf1.node.name,
            mininet_interface_port(link.intf1),
            link.intf2.node.name,
            mininet_interface_port(link.intf2),
        )
        for link in net.links
    ]
    physical_port_map = build_switch_port_map(
        link_endpoints,
        spec.switches,
        expected_links=spec.inter_switch_links,
    )
    write_switch_port_map(
        MININET_PORT_MAP_PATH,
        k=k,
        port_map=physical_port_map,
        stp_enabled=enable_stp,
    )
    print(
        f"Published physical switch-port inventory: "
        f"{len({row['link'] for row in physical_port_map})} links, "
        f"{len(physical_port_map)} switch ports -> {MININET_PORT_MAP_PATH}"
    )

    controller.start()

    for switch in net.switches:
        switch.start([controller])

    # Allow the local OS-Ken controller process to issue ovs-vsctl port
    # migrations and write /tmp cycle snapshots even when launch.py runs unprivileged.
    for stale_tmp in ("/tmp/sdn_energy_cycle.json", "/tmp/sdn_energy_qos_request.json"):
        try:
            os.unlink(stale_tmp)
        except OSError:
            pass
    try:
        os.chmod("/var/run/openvswitch", 0o755)
        os.chmod("/var/run/openvswitch/db.sock", 0o666)
    except OSError:
        pass

    if enable_stp:
        for switch in net.switches:
            subprocess.run(
                [
                    "ovs-vsctl",
                    "set",
                    "bridge",
                    switch.name,
                    "stp_enable=true",
                ],
                check=True,
            )
        print(f"STP enabled on all {len(net.switches)} switches.")
    else:
        print(
            "STP disabled: controller-managed loop-free shortest-path/ECMP routing "
            "active across all 32 inter-switch links."
        )

    counts = spec.counts
    print(
        "Fat-Tree k={k}: {switches} switches "
        "(core={core_switches}, aggregation={aggregation_switches}, "
        "edge={edge_switches}), {hosts} hosts, "
        "{inter_switch_links} inter-switch links, "
        "{host_links} host links.".format(k=k, **counts)
    )
    print(
        f"Link capacities: host-facing={HOST_LINK_BW_MBPS} Mbps, "
        f"inter-switch={SWITCH_LINK_BW_MBPS} Mbps."
    )
    return net


if __name__ == "__main__":
    setLogLevel("info")
    network = None
    try:
        network = build_topology()
        if ENABLE_STP:
            print(
                f"Waiting {STP_CONVERGENCE_SECONDS}s for STP convergence "
                "before opening the Mininet CLI..."
            )
            time.sleep(STP_CONVERGENCE_SECONDS)
        print("Topology started. Try: pingall\n")
        CLI(network)
    finally:
        if network is not None:
            network.stop()
