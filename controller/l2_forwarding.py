"""
controller/l2_forwarding.py

Loop-free Fat-Tree forwarding and OpenFlow path installer (os-ken 4.2.2).

Replaces blind broadcast flooding with:
  1. Controller-side ARP proxy for known Fat-Tree hosts (10.0.0.1..16),
     eliminating broadcast storms across multi-path Fat-Tree topologies
     without requiring 90-second STP convergence.
  2. Proactive + reactive shortest-path / ECMP L2 flow rule installation
     over the active switch and link subgraph computed by the hierarchical
     energy optimizer.
  3. Safe fallback to MAC learning on STP-enabled topologies when no active
     forwarding table has been pushed yet.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Set

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import (
    CONFIG_DISPATCHER,
    DEAD_DISPATCHER,
    MAIN_DISPATCHER,
    set_ev_cls,
)
from os_ken.lib.packet import arp, ethernet, ether_types, packet
from os_ken.ofproto import ofproto_v1_3

from algorithm.optimizer import build_default_host_attachments
from config import FAT_TREE_K
from topology.fattree_spec import build_fat_tree_spec


# IEEE 802.1 link-local control group (LLDP/STP) and multicast prefixes
BRIDGE_CONTROL_MAC_PREFIX = "01:80:c2:00:00:"
IPV6_MULTICAST_MAC_PREFIX = "33:33:"
IPV4_MULTICAST_MAC_PREFIX = "01:00:5e:"

FLOW_PRIORITY_TABLE_MISS = 0
FLOW_PRIORITY_LEARNED = 1
FLOW_PRIORITY_OPTIMIZER_PATH = 10


class L2Switch(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(L2Switch, self).__init__(*args, **kwargs)
        self.spec = build_fat_tree_spec(FAT_TREE_K)
        self.datapaths: Dict[int, Any] = {}
        self.mac_to_port: Dict[int, Dict[str, int]] = {}

        # Host metadata indexed by host name, MAC, and IPv4
        self.host_attachments: Dict[str, Dict[str, Any]] = (
            build_default_host_attachments(self.spec)
        )
        self.mac_to_host: Dict[str, str] = {
            info["mac"].lower(): host
            for host, info in self.host_attachments.items()
        }
        self.ip_to_host: Dict[str, str] = {
            info["ip"]: host
            for host, info in self.host_attachments.items()
        }

        # Optimizer-computed forwarding state: dpid -> {host_name: out_port}
        self.switch_host_ports: Dict[int, Dict[str, int]] = {}
        self.installed_host_ports: Dict[int, Dict[str, int]] = {}
        self.sleeping_switches: Set[str] = set()
        self.sleeping_ports: Dict[int, Set[int]] = {}
        self.stp_enabled: bool = False

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER],
    )
    def _state_change_handler(self, ev):
        datapath = ev.datapath
        if datapath is None or datapath.id is None:
            return
        dpid = int(datapath.id)
        if ev.state == MAIN_DISPATCHER:
            self.datapaths[dpid] = datapath
            if dpid in self.switch_host_ports and f"s{dpid}" not in self.sleeping_switches:
                self._sync_switch_flows(dpid, datapath)
        elif ev.state == DEAD_DISPATCHER:
            self.datapaths.pop(dpid, None)
            self.installed_host_ports.pop(dpid, None)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        dpid = int(datapath.id)
        self.datapaths[dpid] = datapath
        self.installed_host_ports.pop(dpid, None)

        self._install_table_miss(datapath)
        self.logger.info("Switch connected: dpid=%s", dpid)

        if dpid in self.switch_host_ports and f"s{dpid}" not in self.sleeping_switches:
            self._sync_switch_flows(dpid, datapath)

    def _install_table_miss(self, datapath):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        match = parser.OFPMatch()
        actions = [
            parser.OFPActionOutput(
                ofproto.OFPP_CONTROLLER,
                ofproto.OFPCML_NO_BUFFER,
            )
        ]
        self.add_flow(datapath, FLOW_PRIORITY_TABLE_MISS, match, actions)

    def add_flow(self, datapath, priority, match, actions):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        inst = [
            parser.OFPInstructionActions(
                ofproto.OFPIT_APPLY_ACTIONS,
                actions,
            )
        ]
        mod = parser.OFPFlowMod(
            datapath=datapath,
            priority=priority,
            match=match,
            instructions=inst,
        )
        datapath.send_msg(mod)

    def delete_unicast_flows(self, datapath):
        """Remove all learned/optimizer unicast flows while preserving table-miss."""
        parser = datapath.ofproto_parser
        mod = parser.OFPFlowMod(
            datapath=datapath,
            command=datapath.ofproto.OFPFC_DELETE,
            out_port=datapath.ofproto.OFPP_ANY,
            out_group=datapath.ofproto.OFPG_ANY,
            match=parser.OFPMatch(),
        )
        datapath.send_msg(mod)
        self._install_table_miss(datapath)

    def _sync_switch_flows(self, dpid: int, datapath: Any) -> int:
        """Install or update priority-10 host destination flows on one switch."""
        desired = self.switch_host_ports.get(dpid, {})
        installed = self.installed_host_ports.setdefault(dpid, {})
        parser = datapath.ofproto_parser
        updates = 0

        for host_name, out_port in sorted(desired.items()):
            if installed.get(host_name) == out_port:
                continue
            host_info = self.host_attachments.get(host_name)
            if not host_info:
                continue
            dst_mac = host_info["mac"].lower()
            match = parser.OFPMatch(eth_dst=dst_mac)
            actions = [parser.OFPActionOutput(int(out_port))]
            self.add_flow(datapath, FLOW_PRIORITY_OPTIMIZER_PATH, match, actions)
            installed[host_name] = int(out_port)
            updates += 1

        return updates

    def apply_forwarding_table(
        self,
        switch_host_ports: Mapping[int, Mapping[str, int]],
        *,
        host_attachments: Optional[Mapping[str, Mapping[str, Any]]] = None,
        sleeping_switches: Iterable[str] = (),
        sleeping_ports: Optional[Mapping[int, Iterable[int]]] = None,
        stp_enabled: bool = False,
    ) -> int:
        """Apply optimizer-computed shortest-path / ECMP routes across switches."""
        self.stp_enabled = bool(stp_enabled)
        if host_attachments is not None:
            self.host_attachments = {
                h: dict(info) for h, info in host_attachments.items()
            }
            self.mac_to_host = {
                info["mac"].lower(): host
                for host, info in self.host_attachments.items()
            }
            self.ip_to_host = {
                info["ip"]: host
                for host, info in self.host_attachments.items()
            }

        self.switch_host_ports = {
            int(dpid): {str(h): int(port) for h, port in ports.items()}
            for dpid, ports in switch_host_ports.items()
        }
        self.sleeping_switches = {str(s).lower() for s in sleeping_switches}
        self.sleeping_ports = {
            int(dpid): {int(p) for p in ports}
            for dpid, ports in (sleeping_ports or {}).items()
        }

        total_updates = 0
        # 1. Update active switches first (Make-Before-Break)
        for dpid, datapath in sorted(self.datapaths.items()):
            if f"s{dpid}" in self.sleeping_switches:
                continue
            total_updates += self._sync_switch_flows(dpid, datapath)

        # 2. Clear forwarding flows on sleeping switches
        for sw_name in sorted(self.sleeping_switches):
            if not sw_name.startswith("s") or not sw_name[1:].isdigit():
                continue
            dpid = int(sw_name[1:])
            datapath = self.datapaths.get(dpid)
            if datapath is not None and self.installed_host_ports.get(dpid):
                self.delete_unicast_flows(datapath)
                self.installed_host_ports.pop(dpid, None)

        return total_updates

    def _handle_arp(self, datapath, in_port: int, eth_pkt, arp_pkt, msg) -> bool:
        """Proxy ARP replies for known Fat-Tree hosts to prevent broadcast storms."""
        src_ip = str(arp_pkt.src_ip)
        dst_ip = str(arp_pkt.dst_ip)
        src_mac = eth_pkt.src.lower()

        # Learn dynamic MAC if a host uses a custom MAC
        src_host = self.ip_to_host.get(src_ip)
        if src_host and src_host in self.host_attachments:
            old_mac = self.host_attachments[src_host]["mac"].lower()
            if old_mac != src_mac:
                self.host_attachments[src_host]["mac"] = src_mac
                self.mac_to_host.pop(old_mac, None)
                self.mac_to_host[src_mac] = src_host

        if arp_pkt.opcode != arp.ARP_REQUEST:
            return False

        target_host = self.ip_to_host.get(dst_ip)
        if not target_host or target_host not in self.host_attachments:
            return False

        target_mac = self.host_attachments[target_host]["mac"].lower()
        reply = packet.Packet()
        reply.add_protocol(
            ethernet.ethernet(
                ethertype=ether_types.ETH_TYPE_ARP,
                dst=src_mac,
                src=target_mac,
            )
        )
        reply.add_protocol(
            arp.arp(
                opcode=arp.ARP_REPLY,
                src_mac=target_mac,
                src_ip=dst_ip,
                dst_mac=src_mac,
                dst_ip=src_ip,
            )
        )
        reply.serialize()

        parser = datapath.ofproto_parser
        ofproto = datapath.ofproto
        actions = [parser.OFPActionOutput(in_port)]
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=ofproto.OFP_NO_BUFFER,
            in_port=ofproto.OFPP_CONTROLLER,
            actions=actions,
            data=reply.data,
        )
        datapath.send_msg(out)
        return True

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        dpid = int(datapath.id)
        in_port = int(msg.match["in_port"])

        # Do not forward data-plane frames arriving on sleeping switches or ports
        if (
            f"s{dpid}" in self.sleeping_switches
            or in_port in self.sleeping_ports.get(dpid, set())
        ):
            return

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None:
            return

        dst = eth.dst.lower()
        src = eth.src.lower()

        # Ignore LLDP, STP/bridge control frames, IPv6 multicast, and IPv4 multicast
        if (
            eth.ethertype == ether_types.ETH_TYPE_LLDP
            or eth.ethertype == ether_types.ETH_TYPE_IPV6
            or dst.startswith(BRIDGE_CONTROL_MAC_PREFIX)
            or dst.startswith(IPV6_MULTICAST_MAC_PREFIX)
            or dst.startswith(IPV4_MULTICAST_MAC_PREFIX)
        ):
            return

        self.mac_to_port.setdefault(dpid, {})
        self.mac_to_port[dpid][src] = in_port

        # Answer ARP requests for known Fat-Tree hosts directly without flooding
        if eth.ethertype == ether_types.ETH_TYPE_ARP:
            arp_pkt = pkt.get_protocol(arp.arp)
            if arp_pkt is not None and self._handle_arp(datapath, in_port, eth, arp_pkt, msg):
                return

        # Prefer optimizer-computed shortest-path output port when available
        dst_host = self.mac_to_host.get(dst)
        out_port = None
        if dst_host is not None:
            out_port = self.switch_host_ports.get(dpid, {}).get(dst_host)

        if out_port is not None:
            actions = [parser.OFPActionOutput(int(out_port))]
            match = parser.OFPMatch(eth_dst=dst)
            self.add_flow(datapath, FLOW_PRIORITY_OPTIMIZER_PATH, match, actions)
            self.installed_host_ports.setdefault(dpid, {})[dst_host] = int(out_port)
        elif dst in self.mac_to_port[dpid]:
            out_port = self.mac_to_port[dpid][dst]
            actions = [parser.OFPActionOutput(int(out_port))]
            match = parser.OFPMatch(in_port=in_port, eth_dst=dst)
            self.add_flow(datapath, FLOW_PRIORITY_LEARNED, match, actions)
        elif self.stp_enabled:
            out_port = ofproto.OFPP_FLOOD
            actions = [parser.OFPActionOutput(out_port)]
        else:
            # Never flood unknown/broadcast frames across loop-prone inter-switch links
            return

        data = msg.data if msg.buffer_id == ofproto.OFP_NO_BUFFER else None
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
        )
        datapath.send_msg(out)
