"""
controller/monitor.py

Milestone 2:
    Topology discovery
    + OpenFlow port-statistics monitoring
    + traffic-rate calculation
    + network-wide active-port detection
    + cycle-based energy-model integration

Architecture:

    Mininet / OVS
          |
      OpenFlow 1.3
          |
      OS-Ken Controller
          |
      monitor.py
          |
      Port Statistics
          |
      5-second target cadence
          |
      Network-wide active ports
          |
      energy_model.py
          |
      Modeled Power / Energy
          |
      graphs/

Energy model:

    Modeled power is calculated from configured switch/link operational states,
    independently of traffic-active-port statistics.

IMPORTANT:

    Results are literature-parameterized estimates, not physical watt-meter readings.

At this milestone:

    active port = a port that transferred traffic during the
                  latest completed monitoring cycle.

Later, when the optimization algorithm is implemented, we will
separate:

    1. traffic activity
    2. operational/optimizer-active state

This is important because an idle redundant link may still need
to remain active for resilience.
"""

import csv
import time
import json
import os
import subprocess
import uuid
from pathlib import Path

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import (
    MAIN_DISPATCHER,
    DEAD_DISPATCHER,
    set_ev_cls
)
from os_ken.lib import hub

from os_ken.topology import event as topo_event
from os_ken.topology.api import get_switch, get_link

from algorithm.component_energy_model import ComponentEnergyModel
from algorithm.active_port_metrics import record_active_port_metrics
from algorithm.measurement_utils import elapsed_sample_interval
from algorithm.optimizer import (
    ACTIVE,
    SLEEP,
    HierarchicalEnergyOptimizer,
    build_default_host_attachments,
    compute_active_forwarding_table,
)

from algorithm.traffic_utilisation import (
    record_link_utilisation,
    advance_time,
    generate_utilisation_graph
)

from config import (
    ENABLE_EDGE_SWITCH_SLEEP,
    ENABLE_OPTIMIZER,
    FAT_TREE_K,
    get_link_capacity,
)
from topology.fattree_spec import build_fat_tree_spec
from topology.port_map import MININET_PORT_MAP_PATH


# ================================================================
# CONFIGURATION
# ================================================================

# How often a complete monitoring cycle starts.
POLL_INTERVAL_SECONDS = 5

# Maximum amount of time to wait for all switch replies.
#
# Normally all OVS switches should respond very quickly.
# This prevents one disconnected/unresponsive switch from
# blocking the energy calculation forever.
CYCLE_TIMEOUT_SECONDS = 2

# Number of bytes that must have been transferred for a port to
# be considered traffic-active.
#
# 0 means any increase in RX/TX bytes makes the port active.
TRAFFIC_THRESHOLD_BYTES = 0

CYCLE_SNAPSHOT_PATH = "/tmp/sdn_energy_cycle.json"
QOS_REQUEST_PATH = "/tmp/sdn_energy_qos_request.json"


class TopologyMonitor(app_manager.OSKenApp):

    def __init__(self, *args, **kwargs):
        super(TopologyMonitor, self).__init__(*args, **kwargs)

        # ==========================================================
        # CONNECTED SWITCHES
        # ==========================================================

        # dpid -> datapath object
        #
        # These are the switches currently connected to the
        # OS-Ken controller.
        self.datapaths = {}

        # ==========================================================
        # PREVIOUS PORT STATISTICS
        # ==========================================================

        # Key:
        #     (dpid, port_no)
        #
        # Value:
        #     {
        #         "rx_bytes": ...,
        #         "tx_bytes": ...,
        #         "rx_packets": ...,
        #         "tx_packets": ...,
        #         "timestamp": ...
        #     }
        #
        # Used to calculate traffic rate between two polling cycles.
        self.previous_port_stats = {}

        # ==========================================================
        # CURRENT MONITORING CYCLE
        # ==========================================================

        # Each cycle collects one reply from every switch.
        #
        # Example:
        #
        # {
        #     1: {
        #         "active_ports": 2,
        #         "ports_processed": 4
        #     },
        #     2: {
        #         "active_ports": 3,
        #         "ports_processed": 4
        #     }
        # }
        #
        self.current_cycle = None

        # Unique number for each monitoring cycle.
        self.cycle_number = 0
        self.current_link_rates = {}
        self.session_id = uuid.uuid4().hex
        self.spec = build_fat_tree_spec(FAT_TREE_K)
        self.component_energy_model = ComponentEnergyModel()
        self.optimizer = HierarchicalEnergyOptimizer(
            self.spec,
            enable_edge_switch_sleep=ENABLE_EDGE_SWITCH_SLEEP,
        )
        self.port_to_link = {}
        self.port_map_source = "osken_lldp"
        self.physical_inter_switch_links = []
        self.lldp_discovered_link_names = set()
        self.stp_enabled = False
        self.port_hw_addr = {}
        self.failed_switches = set()
        self.failed_links = set()
        self.current_migrated_hosts = set()
        self.last_optimizer_plan = {}
        self.initial_routes_installed = False
        # Energy is integrated over the actual start-to-start interval between
        # state samples. The first sample uses the configured nominal cadence.
        self.previous_cycle_start_monotonic = None

        # ==========================================================
        # START MONITORING THREAD
        # ==========================================================

        self.monitor_thread = hub.spawn(
            self._monitor_loop
        )

        self.logger.info(
            "TopologyMonitor started. "
            "Polling interval=%s seconds",
            POLL_INTERVAL_SECONDS
        )

    # ================================================================
    # SWITCH CONNECTION STATE
    # ================================================================

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER]
    )
    def _state_change_handler(self, ev):

        datapath = ev.datapath

        # ----------------------------------------------------------
        # SWITCH CONNECTED
        # ----------------------------------------------------------

        if ev.state == MAIN_DISPATCHER:

            if datapath.id not in self.datapaths:

                self.logger.info(
                    "Monitor: now tracking dpid=%s "
                    "for statistics polling",
                    datapath.id
                )

            self.datapaths[datapath.id] = datapath
            self.failed_switches.discard(f"s{datapath.id}")
            self._request_port_desc(datapath)

        # ----------------------------------------------------------
        # SWITCH DISCONNECTED
        # ----------------------------------------------------------

        elif ev.state == DEAD_DISPATCHER:

            if datapath.id in self.datapaths:

                self.logger.info(
                    "Monitor: dpid=%s disconnected, "
                    "stopped polling",
                    datapath.id
                )

                del self.datapaths[datapath.id]
                self.failed_switches.add(f"s{datapath.id}")
                if not self.datapaths:
                    self.current_migrated_hosts.clear()
                    self.initial_routes_installed = False
                    self.cycle_number = 0
                    self.previous_port_stats.clear()
                    self.failed_switches.clear()
                    self.failed_links.clear()
                    self.previous_cycle_start_monotonic = None
                    self.session_id = f"session_{int(time.time())}_{os.getpid()}"

    def _request_port_desc(self, datapath):
        parser = datapath.ofproto_parser
        req = parser.OFPPortDescStatsRequest(datapath, 0)
        datapath.send_msg(req)

    @set_ev_cls(
        ofp_event.EventOFPPortDescStatsReply,
        MAIN_DISPATCHER,
    )
    def _port_desc_stats_reply_handler(self, ev):
        dpid = int(ev.msg.datapath.id)
        for port in ev.msg.body:
            if port.port_no <= 0xffffff00:
                self.port_hw_addr[(dpid, int(port.port_no))] = port.hw_addr

    # ================================================================
    # TOPOLOGY DISCOVERY
    # ================================================================

    def _load_mininet_physical_port_map(self):
        """Load the complete Mininet port map, including STP-blocked links."""
        try:
            with open(MININET_PORT_MAP_PATH, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return False

        if payload.get("schema_version") != 1 or payload.get("topology_k") != FAT_TREE_K:
            self.logger.warning("Ignoring incompatible Mininet port map at %s", MININET_PORT_MAP_PATH)
            return False

        spec = build_fat_tree_spec(FAT_TREE_K)
        expected_links = {
            self._link_name(self._canonical_link(int(left[1:]), int(right[1:])))
            for left, right in spec.inter_switch_links
        }
        expected_switches = {int(name[1:]) for name in spec.switches}
        rows = payload.get("port_map")
        if not isinstance(rows, list):
            self.logger.warning("Mininet port map has no valid port_map list")
            return False

        mapping = {}
        physical_links = set()
        for row in rows:
            try:
                dpid = int(row["dpid"])
                port_no = int(row["port_no"])
                peer_dpid = int(row["peer_dpid"])
                peer_port_no = int(row["peer_port_no"])
                link_name = str(row["link"])
            except (KeyError, TypeError, ValueError):
                self.logger.warning("Ignoring malformed row in Mininet port map")
                return False

            canonical_name = self._link_name(self._canonical_link(dpid, peer_dpid))
            if (
                dpid not in expected_switches
                or peer_dpid not in expected_switches
                or port_no <= 0
                or peer_port_no <= 0
                or link_name != canonical_name
                or link_name not in expected_links
            ):
                self.logger.warning("Ignoring invalid Mininet port-map row: %s", row)
                return False

            key = (dpid, port_no)
            value = (f"s{min(dpid, peer_dpid)}", f"s{max(dpid, peer_dpid)}")
            if key in mapping and mapping[key] != value:
                self.logger.warning("Conflicting Mininet port mapping for %s", key)
                return False
            mapping[key] = value
            physical_links.add(link_name)

        # A canonical k=4 Fat-Tree has 32 links and exactly two switch ports
        # per link. Validate the complete reciprocal mapping before using it.
        if physical_links != expected_links or len(mapping) != 2 * len(expected_links):
            self.logger.warning(
                "Incomplete Mininet port map: links=%d/%d ports=%d/%d",
                len(physical_links), len(expected_links), len(mapping), 2 * len(expected_links),
            )
            return False

        self.port_to_link = mapping
        self.physical_inter_switch_links = sorted(physical_links)
        self.port_map_source = "mininet_net_links"
        self.stp_enabled = bool(payload.get("stp_enabled", False))
        if not self.initial_routes_installed and not self.stp_enabled:
            self._install_initial_full_active_routes()
        elif self.stp_enabled:
            l2_app = app_manager.lookup_service_brick("L2Switch")
            if l2_app is not None:
                l2_app.stp_enabled = True
                l2_app.switch_host_ports.clear()
        return True

    def _install_initial_full_active_routes(self):
        """Proactively install full-active shortest-path routes as soon as the port map loads."""
        l2_app = app_manager.lookup_service_brick("L2Switch")
        if l2_app is None or not self.port_to_link:
            return
        attachments = build_default_host_attachments(self.spec)
        all_links = {
            f"{min(a, b, key=lambda x: int(x[1:]))}-{max(a, b, key=lambda x: int(x[1:]))}"
            for a, b in self.spec.inter_switch_links
        }
        routing = compute_active_forwarding_table(
            self.spec,
            self.port_to_link,
            self.spec.switches,
            all_links,
            attachments,
        )
        if routing["all_hosts_reachable"]:
            l2_app.apply_forwarding_table(
                routing["switch_host_ports"],
                host_attachments=attachments,
                sleeping_switches=(),
                sleeping_ports={},
                stp_enabled=self.stp_enabled,
            )
            self.initial_routes_installed = True

    def _refresh_topology_mapping(self):
        """Prefer Mininet's physical inventory; retain LLDP as a separate view."""
        links = get_link(self, None)
        self.lldp_discovered_link_names = {
            self._link_name(self._canonical_link(link.src.dpid, link.dst.dpid))
            for link in links
        }

        if self._load_mininet_physical_port_map():
            self.logger.info(
                "TOPOLOGY PORT MAP: physical=%d links/%d ports source=%s; "
                "LLDP currently sees %d links",
                len(self.physical_inter_switch_links),
                len(self.port_to_link),
                self.port_map_source,
                len(self.lldp_discovered_link_names),
            )
            return

        # Fallback is useful before Mininet has published its port inventory.
        if not links:
            self.logger.warning("TOPOLOGY REFRESH: no LLDP links discovered and no Mininet port map")
            return

        self.port_to_link.clear()
        for link in links:
            src = link.src
            dst = link.dst
            logical_link = self._canonical_link(src.dpid, dst.dpid)
            self.port_to_link[(src.dpid, src.port_no)] = logical_link
            self.port_to_link[(dst.dpid, dst.port_no)] = logical_link

        self.physical_inter_switch_links = sorted({
            self._link_name(value) for value in self.port_to_link.values()
        })
        self.port_map_source = "osken_lldp"
        self.logger.info(
            "TOPOLOGY REFRESH: LLDP=%d directed links/%d switch-port mappings",
            len(links),
            len(self.port_to_link),
        )

    @set_ev_cls(topo_event.EventSwitchEnter)
    def _switch_enter_handler(self, ev):

        self.logger.info(
            "Topology: switch entered dpid=%s",
            ev.switch.dp.id
        )

        self._log_topology_snapshot()

    @set_ev_cls(topo_event.EventLinkAdd)
    def _link_add_handler(self, ev):

        src = ev.link.src
        dst = ev.link.dst

        logical_link = self._canonical_link(
            src.dpid,
            dst.dpid
        )

        if logical_link is None:
            self.logger.warning(
                "Could not create logical link for "
                "dpid=%s <-> dpid=%s",
                src.dpid,
                dst.dpid
            )
            return

        # Store both endpoints of the physical link.
        self.port_to_link[
            (src.dpid, src.port_no)
        ] = logical_link

        self.port_to_link[
            (dst.dpid, dst.port_no)
        ] = logical_link

        self.logger.info(
            "LINK DISCOVERED | %s | "
            "%s:%s <-> %s:%s",
            self._link_name(logical_link),
            src.dpid,
            src.port_no,
            dst.dpid,
            dst.port_no
        )

        self._log_topology_snapshot()

    def _log_topology_snapshot(self):

        switches = get_switch(self, None)
        links = get_link(self, None)

        self.logger.info(
            "Topology snapshot: %d switch(es), %d link(s) known",
            len(switches),
            len(links)
        )

        self.logger.info(
            "Port-to-link mappings: %d",
            len(self.port_to_link)
        )

        for (dpid, port_no), logical_link in sorted(
            self.port_to_link.items()
        ):
            self.logger.info(
                "PORT MAP | dpid=%s port=%s -> %s",
                dpid,
                port_no,
                self._link_name(logical_link)
            )

    def _get_logical_link(self, dpid, port_no):
        """
        Return the logical inter-switch link associated
        with an OpenFlow port.
        """

        return self.port_to_link.get(
            (dpid, port_no)
        )
        


    def _canonical_link(self, dpid_a, dpid_b):
        """
        Represent a physical link in one consistent direction.

        Example:

            s3-s1
            s1-s3

        both become:

            s1-s3
        """

        if dpid_a < dpid_b:
            return (
                f"s{dpid_a}",
                f"s{dpid_b}"
            )

        return (
            f"s{dpid_b}",
            f"s{dpid_a}"
        )


    def _link_name(self, link):
        """
        Convert:

            ("s1", "s3")

        into:

            "s1-s3"
        """

        return f"{link[0]}-{link[1]}"

    # ================================================================
    # MONITORING LOOP
    # ================================================================

    def _monitor_loop(self):

        while True:

            # ------------------------------------------------------
            # Take a snapshot of currently connected switches.
            #
            # This prevents the dictionary changing while we are
            # creating the monitoring cycle.
            # ------------------------------------------------------

            datapaths = list(
                self.datapaths.values()
            )

            # ------------------------------------------------------
            # If no switches are connected, wait and try again.
            # ------------------------------------------------------

            if not datapaths:

                self.logger.info(
                    "Energy monitor: no connected switches"
                )

                hub.sleep(
                    POLL_INTERVAL_SECONDS
                )

                continue

            # If switches are actively connecting on topology startup, wait briefly
            # so Cycle 1 captures all 20 Fat-Tree switches together.
            if self.cycle_number == 0 and len(datapaths) < len(self.spec.switches):
                wait_deadline = time.monotonic() + 4.0
                while (
                    len(self.datapaths) < len(self.spec.switches)
                    and time.monotonic() < wait_deadline
                ):
                    hub.sleep(0.2)
                datapaths = list(self.datapaths.values())

            # ------------------------------------------------------
            # Start a new monitoring cycle.
            # ------------------------------------------------------

            cycle_loop_started = time.monotonic()

            self.cycle_number += 1

            expected_dpids = {
                dp.id for dp in datapaths
            }

            self.current_cycle = {
                "cycle": self.cycle_number,
                "phase": "energy" if self.cycle_number % 2 == 1 else "qos",
                "start_time": time.time(),
                "start_monotonic": cycle_loop_started,
                "expected_dpids": expected_dpids,
                "received_dpids": set(),
                "active_ports": {},
                "traffic_rates": {},
                "timed_out": False
                }

            if self.current_cycle["phase"] == "qos":
                self._publish_qos_request(self.current_cycle)

            # Reset link-rate collection for this cycle.
            self._refresh_topology_mapping()
            self.current_link_rates = {}

            self.logger.info(
                ""
            )

            self.logger.info(
                "=================================================="
            )

            self.logger.info(
                "STARTING MONITORING CYCLE %d",
                self.cycle_number
            )

            self.logger.info(
                "Expected switch replies: %d",
                len(expected_dpids)
            )

            self.logger.info(
                "=================================================="
            )

            # ------------------------------------------------------
            # Request statistics from every connected switch.
            # ------------------------------------------------------

            for dp in datapaths:

                self._request_port_stats(dp)

            # ------------------------------------------------------
            # Wait for replies.
            #
            # Normally replies arrive quickly.
            # We wait until either:
            #
            #   1. every switch has replied
            #a
            # OR
            #
            #   2. CYCLE_TIMEOUT_SECONDS has passed.
            # ------------------------------------------------------

            cycle_start = time.time()

            while True:

                if self.current_cycle is None:
                    break

                received = (
                    self.current_cycle["received_dpids"]
                )

                expected = (
                    self.current_cycle["expected_dpids"]
                )

                # All switches replied.
                if received >= expected:

                    break

                # Timeout.
                if (
                    time.time() - cycle_start
                    >= CYCLE_TIMEOUT_SECONDS
                ):

                    self.current_cycle["timed_out"] = True

                    self.logger.warning(
                        "Monitoring cycle %d timed out. "
                        "Received %d/%d switch replies.",
                        self.cycle_number,
                        len(received),
                        len(expected)
                    )

                    break

                # Give other OS-Ken green threads time to process
                # OpenFlow replies.
                hub.sleep(0.05)

            # ------------------------------------------------------
            # Finalize this cycle.
            # ------------------------------------------------------

            if self.current_cycle is not None:

                self._finalize_cycle()

            # ------------------------------------------------------
            # Keep cycle start-to-start cadence at five seconds.
            remaining = POLL_INTERVAL_SECONDS - (time.monotonic() - cycle_loop_started)
            if remaining > 0:
                hub.sleep(remaining)

    # ================================================================
    # REQUEST PORT STATISTICS
    # ================================================================

    def _request_port_stats(self, datapath):

        parser = datapath.ofproto_parser
        ofproto = datapath.ofproto

        req = parser.OFPPortStatsRequest(
            datapath,
            0,
            ofproto.OFPP_ANY
        )

        datapath.send_msg(req)

    # ================================================================
    # PORT STATISTICS RESPONSE
    # ================================================================

    @set_ev_cls(
        ofp_event.EventOFPPortStatsReply,
        MAIN_DISPATCHER
    )
    def _port_stats_reply_handler(self, ev):

        # ----------------------------------------------------------
        # Ignore unexpected replies when there is no active cycle.
        # ----------------------------------------------------------

        if self.current_cycle is None:

            self.logger.warning(
                "Received port statistics reply from dpid=%s "
                "outside an active monitoring cycle",
                ev.msg.datapath.id
            )

            return

        dpid = ev.msg.datapath.id

        # ----------------------------------------------------------
        # Ignore duplicate replies from the same switch during
        # the current cycle.
        # ----------------------------------------------------------

        if dpid in self.current_cycle["received_dpids"]:

            self.logger.warning(
                "Duplicate port statistics reply from dpid=%s "
                "in cycle %d",
                dpid,
                self.current_cycle["cycle"]
            )

            return

        # Port-counter deltas use a monotonic clock so wall-clock/NTP changes
        # cannot create negative or distorted traffic-rate intervals.
        current_time = time.monotonic()

        active_ports_for_switch = 0

        traffic_rates_for_switch = {}

        self.logger.info(
            ""
        )

        self.logger.info(
            "--------------------------------------------------"
        )

        self.logger.info(
            "PORT STATISTICS: dpid=%s | cycle=%d",
            dpid,
            self.current_cycle["cycle"]
        )

        self.logger.info(
            "--------------------------------------------------"
        )

        # ==========================================================
        # PROCESS EACH PORT
        # ==========================================================

        for stat in ev.msg.body:

            # ------------------------------------------------------
            # Ignore OpenFlow reserved/local ports.
            # ------------------------------------------------------

            if stat.port_no > 0xffffff00:

                continue

            port_no = stat.port_no

            # ------------------------------------------------------
            # Current counters
            # ------------------------------------------------------

            current_rx_bytes = stat.rx_bytes
            current_tx_bytes = stat.tx_bytes

            current_rx_packets = stat.rx_packets
            current_tx_packets = stat.tx_packets

            # ------------------------------------------------------
            # Port identifier
            # ------------------------------------------------------

            key = (
                dpid,
                port_no
            )

            # ------------------------------------------------------
            # FIRST OBSERVATION
            #
            # We cannot calculate traffic rate until we have two
            # measurements.
            # ------------------------------------------------------

            if key not in self.previous_port_stats:

                self.previous_port_stats[key] = {
                    "rx_bytes": current_rx_bytes,
                    "tx_bytes": current_tx_bytes,
                    "rx_packets": current_rx_packets,
                    "tx_packets": current_tx_packets,
                    "timestamp": current_time
                }

                self.logger.info(
                    "Port %s: baseline established "
                    "rx=%s tx=%s",
                    port_no,
                    current_rx_bytes,
                    current_tx_bytes
                )

                continue

            # ------------------------------------------------------
            # Previous counters
            # ------------------------------------------------------

            previous = (
                self.previous_port_stats[key]
            )

            previous_rx_bytes = (
                previous["rx_bytes"]
            )

            previous_tx_bytes = (
                previous["tx_bytes"]
            )

            previous_rx_packets = (
                previous["rx_packets"]
            )

            previous_tx_packets = (
                previous["tx_packets"]
            )

            previous_time = (
                previous["timestamp"]
            )

            # ------------------------------------------------------
            # Time elapsed
            # ------------------------------------------------------

            elapsed = (
                current_time -
                previous_time
            )

            if elapsed <= 0:

                continue

            # ======================================================
            # COUNTER DIFFERENCES
            # ======================================================

            delta_rx_bytes = (
                current_rx_bytes -
                previous_rx_bytes
            )

            delta_tx_bytes = (
                current_tx_bytes -
                previous_tx_bytes
            )

            delta_rx_packets = (
                current_rx_packets -
                previous_rx_packets
            )

            delta_tx_packets = (
                current_tx_packets -
                previous_tx_packets
            )

            # ------------------------------------------------------
            # Protect against counter reset/wraparound.
            # ------------------------------------------------------

            if delta_rx_bytes < 0:
                delta_rx_bytes = 0

            if delta_tx_bytes < 0:
                delta_tx_bytes = 0

            if delta_rx_packets < 0:
                delta_rx_packets = 0

            if delta_tx_packets < 0:
                delta_tx_packets = 0

            # ======================================================
            # TRAFFIC CALCULATION
            # ======================================================

            delta_bytes = (
                delta_rx_bytes +
                delta_tx_bytes
            )

            delta_packets = (
                delta_rx_packets +
                delta_tx_packets
            )

            # ------------------------------------------------------
            # Mbps
            # ------------------------------------------------------

            traffic_rate_mbps = (
                delta_bytes
                * 8
                / elapsed
                / 1_000_000
            )

            # ==============================================================
            # LOGICAL LINK UTILISATION DATA
            # ==============================================================

            logical_link = self._get_logical_link(
                dpid,
                port_no
            )

            if logical_link is not None:

                link_name = self._link_name(
                    logical_link
                )

                if link_name not in self.current_link_rates:

                    self.current_link_rates[link_name] = []

                self.current_link_rates[link_name].append(
                    traffic_rate_mbps
                )

            # ------------------------------------------------------
            # Packet rate
            # ------------------------------------------------------

            packet_rate = (
                delta_packets /
                elapsed
            )

            # ======================================================
            # ACTIVE PORT DETECTION
            # ======================================================

            if (
                delta_bytes >
                TRAFFIC_THRESHOLD_BYTES
            ):

                active_ports_for_switch += 1

                port_state = "ACTIVE"

            else:

                port_state = "IDLE"

            # Store traffic rate for future optimizer use.
            traffic_rates_for_switch[port_no] = (
                traffic_rate_mbps
            )

            # ======================================================
            # LOG
            # ======================================================

            self.logger.info(
                "Port %s | state=%s | "
                "RX=%s bytes | TX=%s bytes | "
                "rate=%.2f Mbps | "
                "packet_rate=%.2f pkt/s",
                port_no,
                port_state,
                current_rx_bytes,
                current_tx_bytes,
                traffic_rate_mbps,
                packet_rate
            )

            # ======================================================
            # SAVE CURRENT COUNTERS
            # ======================================================

            self.previous_port_stats[key] = {
                "rx_bytes": current_rx_bytes,
                "tx_bytes": current_tx_bytes,
                "rx_packets": current_rx_packets,
                "tx_packets": current_tx_packets,
                "timestamp": current_time
            }

        # ==========================================================
        # STORE THIS SWITCH'S RESULT FOR THE CURRENT CYCLE
        # ==========================================================

        self.current_cycle["active_ports"][dpid] = (
            active_ports_for_switch
        )

        self.current_cycle["traffic_rates"][dpid] = (
            traffic_rates_for_switch
        )

        self.current_cycle["received_dpids"].add(
            dpid
        )

        self.logger.info(
            "dpid=%s cycle result: "
            "active_ports=%d",
            dpid,
            active_ports_for_switch
        )

    def _record_cycle_link_utilisation(self):
        """
        Convert collected OpenFlow port traffic rates into
        logical inter-switch link utilisation.

        Each physical link is represented by two OpenFlow
        endpoints. Therefore, multiple measurements may exist
        for the same logical link.

        We use the maximum observed endpoint rate to avoid
        double-counting the same physical link.
        """

        self.logger.info(
            "TRAFFIC UTILISATION: %d logical links collected",
            len(self.current_link_rates)
        )

        for link_name, rates in self.current_link_rates.items():

            self.logger.info(
                "TRAFFIC DATA: %s -> %s",
                link_name,
                rates
            )

            if not rates:
                continue

        for link_name, rates in self.current_link_rates.items():

            if not rates:
                continue

            # Both ends of a link should report approximately
            # the same traffic volume.
            #
            # Taking the maximum avoids counting:
            #
            #   S1 -> S3
            #   S3 -> S1
            #
            # as two separate physical links.
            traffic_mbps = max(rates)

            try:
                src, dst = link_name.split("-")

            except ValueError:

                self.logger.warning(
                    "Invalid logical link name: %s",
                    link_name
                )

                continue

            capacity_mbps = get_link_capacity(
                src,
                dst
            )

            if capacity_mbps is None:

                self.logger.warning(
                    "No capacity configured for %s",
                    link_name
                )

                continue

            utilisation = (
                traffic_mbps
                / capacity_mbps
                * 100.0
            )

            self.logger.info(
                "LINK UTILISATION | %s | "
                "traffic=%.2f Mbps | "
                "capacity=%d Mbps | "
                "utilisation=%.2f%%",
                link_name.upper(),
                traffic_mbps,
                capacity_mbps,
                utilisation
            )

            record_link_utilisation(
                link_name,
                traffic_mbps,
                capacity_mbps
            )

    # ================================================================
    # FINALIZE MONITORING CYCLE
    # ================================================================

    def _atomic_write_json(self, target_path: str, payload: dict) -> None:
        """Write JSON atomically with world-writable permissions in /tmp."""
        temporary_path = f"{target_path}.{os.getpid()}.tmp"
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        try:
            os.chmod(temporary_path, 0o666)
        except OSError:
            pass
        try:
            os.replace(temporary_path, target_path)
        except PermissionError:
            try:
                os.unlink(target_path)
                os.replace(temporary_path, target_path)
            except OSError as exc:
                self.logger.warning("Could not replace %s: %s", target_path, exc)
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass

    def _publish_qos_request(self, cycle):
        """Signal Mininet to begin active probes during this QoS phase."""
        request = {
            "session_id": self.session_id,
            "cycle": int(cycle["cycle"]),
            "phase": cycle["phase"],
            "timestamp_epoch": time.time(),
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "interval_seconds": POLL_INTERVAL_SECONDS,
        }
        self._atomic_write_json(QOS_REQUEST_PATH, request)
        self.logger.info(
            "Published QoS phase request: cycle=%d path=%s",
            cycle["cycle"], QOS_REQUEST_PATH,
        )

    def _publish_cycle_snapshot(self, cycle):
        """Atomically publish the completed 5-second cycle for the Mininet QoS worker."""
        topology_switches = get_switch(self, None)
        topology_links = get_link(self, None)
        link_metrics = []
        for link_name, rates in sorted(self.current_link_rates.items()):
            if not rates:
                continue
            src, dst = link_name.split("-", 1)
            capacity_mbps = get_link_capacity(src, dst)
            if capacity_mbps is None:
                continue
            rate_mbps = max(rates)
            link_metrics.append({
                "link": link_name,
                "traffic_mbps": rate_mbps,
                "capacity_mbps": capacity_mbps,
                "utilization_percent": (rate_mbps / capacity_mbps) * 100.0,
            })

        expected_switches = len(cycle["expected_dpids"])
        received_switches = len(cycle["received_dpids"])
        reply_coverage = (
            received_switches / expected_switches * 100.0
            if expected_switches else 0.0
        )
        unique_topology_links = sorted({
            self._link_name(self._canonical_link(link.src.dpid, link.dst.dpid))
            for link in topology_links
        })
        expected_spec = build_fat_tree_spec(FAT_TREE_K)
        expected_inter_switch_links = sorted({
            self._link_name(self._canonical_link(int(left[1:]), int(right[1:])))
            for left, right in expected_spec.inter_switch_links
        })
        physical_link_names = sorted(set(self.physical_inter_switch_links))
        if not physical_link_names:
            physical_link_names = sorted({
                self._link_name(value) for value in self.port_to_link.values()
            })
        missing_inter_switch_links = sorted(
            set(expected_inter_switch_links) - set(physical_link_names)
        )
        unexpected_inter_switch_links = sorted(
            set(physical_link_names) - set(expected_inter_switch_links)
        )
        missing_lldp_inter_switch_links = sorted(
            set(expected_inter_switch_links) - set(unique_topology_links)
        )
        if missing_inter_switch_links or unexpected_inter_switch_links:
            self.logger.warning(
                "PHYSICAL PORT INVENTORY COVERAGE | source=%s | inventory=%d/%d | missing=%d | unexpected=%d",
                self.port_map_source,
                len(physical_link_names),
                len(expected_inter_switch_links),
                len(missing_inter_switch_links),
                len(unexpected_inter_switch_links),
            )
        if missing_lldp_inter_switch_links:
            self.logger.info(
                "LLDP VIEW | discovered=%d/%d active links; %d links are not visible through LLDP",
                len(unique_topology_links),
                len(expected_inter_switch_links),
                len(missing_lldp_inter_switch_links),
            )
        snapshot = {
            "session_id": self.session_id,
            "cycle": int(cycle["cycle"]),
            "phase": cycle["phase"],
            "timestamp_epoch": time.time(),
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "interval_seconds": POLL_INTERVAL_SECONDS,
            "energy_interval_seconds": cycle.get("energy_interval_seconds", POLL_INTERVAL_SECONDS),
            "cycle_started_epoch": cycle["start_time"],
            "cycle_processing_duration_seconds": round(time.time() - cycle["start_time"], 3),
            "switches_expected_replies": expected_switches,
            "switches_received_replies": received_switches,
            "switch_reply_coverage_percent": round(reply_coverage, 2),
            "stats_complete": received_switches == expected_switches,
            "stats_timed_out": bool(cycle.get("timed_out", False)),
            "topology_switch_count": len(topology_switches),
            "topology_inter_switch_link_count": len(physical_link_names),
            "expected_inter_switch_link_count": len(expected_inter_switch_links),
            "topology_discovery_complete": not missing_inter_switch_links and not unexpected_inter_switch_links,
            "physical_link_inventory_complete": not missing_inter_switch_links and not unexpected_inter_switch_links,
            "physical_port_map_source": self.port_map_source,
            "missing_inter_switch_links": missing_inter_switch_links,
            "unexpected_inter_switch_links": unexpected_inter_switch_links,
            "lldp_discovered_inter_switch_link_count": len(unique_topology_links),
            "lldp_missing_inter_switch_links": missing_lldp_inter_switch_links,
            "link_metric_count": len(link_metrics),
            "switches": sorted({f"s{sw.dp.id}" for sw in topology_switches}),
            "links": physical_link_names,
            "lldp_links": unique_topology_links,
            "network_active_ports": sum(cycle["active_ports"].values()),
            "link_metrics": link_metrics,
            "energy": cycle.get("energy_result", {}),
            "optimizer": cycle.get("optimizer_summary", {}),
        }
        self._atomic_write_json(CYCLE_SNAPSHOT_PATH, snapshot)
        self.logger.info(
            "Published cycle snapshot: cycle=%d phase=%s path=%s",
            cycle["cycle"], cycle["phase"], CYCLE_SNAPSHOT_PATH,
        )

    def _read_latest_qos_metrics(self):
        """Read the latest QoS batch summary row for the active session, if any."""
        data_dir = Path(__file__).resolve().parents[1] / "data"
        candidates = sorted(
            data_dir.glob("qos_cycle_summary*.csv"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        for path in candidates:
            try:
                with path.open("r", newline="", encoding="utf-8") as handle:
                    rows = list(csv.DictReader(handle))
                if not rows:
                    continue
                session_rows = [r for r in rows if r.get("session_id") == self.session_id]
                if session_rows:
                    return session_rows[-1]
            except (OSError, csv.Error):
                continue
        return None

    def _set_link_openflow_port_state(self, link_name: str, sleep: bool) -> None:
        """Send OpenFlow 1.3 OFPPortMod (OFPPC_NO_FWD) to both endpoints of an inter-switch link."""
        for (dpid, port_no), logical_link in self.port_to_link.items():
            if self._link_name(logical_link) != link_name:
                continue
            datapath = self.datapaths.get(dpid)
            hw_addr = self.port_hw_addr.get((dpid, port_no))
            if datapath is None or not hw_addr:
                continue
            ofproto = datapath.ofproto
            parser = datapath.ofproto_parser
            config = ofproto.OFPPC_NO_FWD if sleep else 0
            mask = ofproto.OFPPC_NO_FWD
            mod = parser.OFPPortMod(
                datapath=datapath,
                port_no=int(port_no),
                hw_addr=hw_addr,
                config=config,
                mask=mask,
                advertise=0,
            )
            datapath.send_msg(mod)

    def _migrate_host_port(self, host_info: dict, to_primary_edge: bool) -> bool:
        """Atomically move an edge host's OVS switch-side veth port within its pod."""
        ovs_intf = str(host_info["ovs_intf"])
        home_sw = str(host_info["home_switch"])
        primary_sw = str(host_info["primary_pod_edge"])
        if home_sw == primary_sw:
            return True

        src_sw = home_sw if to_primary_edge else primary_sw
        dst_sw = primary_sw if to_primary_edge else home_sw
        src_dpid = int(src_sw[1:])
        dst_dpid = int(dst_sw[1:])
        src_port = int(host_info["home_port"] if to_primary_edge else host_info["migrated_port"])
        target_port = int(host_info["migrated_port"] if to_primary_edge else host_info["home_port"])

        cmd = [
            "ovs-vsctl",
            "--", "--if-exists", "del-port", src_sw, ovs_intf,
            "--", "--may-exist", "add-port", dst_sw, ovs_intf,
            "--", "set", "Interface", ovs_intf, f"ofport_request={target_port}",
        ]
        try:
            subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=3.0,
            )
            if (src_dpid, src_port) in self.previous_port_stats:
                self.previous_port_stats[(dst_dpid, target_port)] = dict(
                    self.previous_port_stats.pop((src_dpid, src_port))
                )
            self.logger.info(
                "HOST PORT MIGRATION | host=%s intf=%s %s -> %s (ofport=%d)",
                host_info["host"], ovs_intf, src_sw, dst_sw, target_port,
            )
            return True
        except Exception as exc:
            self.logger.warning(
                "Failed to migrate host %s interface %s (%s -> %s): %s",
                host_info["host"], ovs_intf, src_sw, dst_sw, exc,
            )
            return False

    def _run_and_actuate_optimizer(self, cycle: dict) -> dict:
        """Compute and execute the hierarchical sleep/wake and routing plan."""
        if not ENABLE_OPTIMIZER or self.stp_enabled or not self.port_to_link:
            return {
                "enabled": bool(ENABLE_OPTIMIZER and not self.stp_enabled),
                "status": "stp_bypass" if self.stp_enabled else "disabled",
            }

        link_traffic_mbps = {}
        link_utilization_percent = {}
        for link_name, rates in self.current_link_rates.items():
            if not rates:
                continue
            rate_mbps = max(rates)
            src, dst = link_name.split("-", 1)
            cap = get_link_capacity(src, dst) or 1000
            link_traffic_mbps[link_name] = rate_mbps
            link_utilization_percent[link_name] = (rate_mbps / cap) * 100.0

        qos_metrics = self._read_latest_qos_metrics()
        current_states = self.component_energy_model.get_component_states()

        plan = self.optimizer.compute_plan(
            cycle=int(cycle["cycle"]),
            port_to_link=self.port_to_link,
            link_traffic_mbps=link_traffic_mbps,
            link_utilization_percent=link_utilization_percent,
            switch_port_rates_mbps=cycle.get("traffic_rates", {}),
            current_switch_states=current_states["switches"],
            current_link_states=current_states["links"],
            qos_metrics=qos_metrics,
            failed_switches=self.failed_switches,
            failed_links=self.failed_links,
        )

        self.current_migrated_hosts = set(plan["migrated_hosts"])
        physical_sleeping_links = set(plan.get("physical_sleeping_links", plan["sleeping_links"]))
        physical_active_links = set(plan.get("physical_active_links", plan["active_links"]))
        physical_sleeping_switches = plan.get("physical_sleeping_switches", plan["sleeping_switches"])
        physical_routing = plan.get("physical_routing", plan["routing"])
        physical_attachments = build_default_host_attachments(self.spec)

        # 1. Wake up physical active links first (Make-Before-Break)
        for link_name in sorted(physical_active_links):
            if current_states["links"].get(link_name) != "ACTIVE":
                self._set_link_openflow_port_state(link_name, sleep=False)

        # 2. Update OpenFlow shortest-path / ECMP forwarding tables on active switches
        sleeping_ports: dict[int, set[int]] = {}
        for (dpid, port_no), logical_link in self.port_to_link.items():
            if self._link_name(logical_link) in physical_sleeping_links:
                sleeping_ports.setdefault(dpid, set()).add(port_no)

        l2_app = app_manager.lookup_service_brick("L2Switch")
        flow_updates = 0
        if l2_app is not None:
            flow_updates = l2_app.apply_forwarding_table(
                physical_routing["switch_host_ports"],
                host_attachments=physical_attachments,
                sleeping_switches=physical_sleeping_switches,
                sleeping_ports=sleeping_ports,
                stp_enabled=self.stp_enabled,
            )

        # 3. Disable forwarding on sleeping inter-switch links via OFPPortMod
        for link_name in sorted(physical_sleeping_links):
            self._set_link_openflow_port_state(link_name, sleep=True)

        # 4. Sync operational states into ComponentEnergyModel
        for sw_name, state in plan["switch_states"].items():
            self.component_energy_model.set_switch_state(sw_name, state)
        for link_name, state in plan["link_states"].items():
            self.component_energy_model.set_link_state(link_name, state)

        summary = {
            "enabled": True,
            "status": plan["status"],
            "reason": plan["reason"],
            "active_switches": plan["active_switches"],
            "sleeping_switches": plan["sleeping_switches"],
            "active_links_count": len(plan["active_links"]),
            "sleeping_links_count": len(plan["sleeping_links"]),
            "woken_switches": plan["woken_switches"],
            "slept_switches": plan["slept_switches"],
            "woken_links": plan["woken_links"],
            "slept_links": plan["slept_links"],
            "migrated_hosts": plan["migrated_hosts"],
            "flow_updates_installed": flow_updates,
            "max_pod_demand_mbps": plan["max_pod_demand_mbps"],
            "max_link_utilization_percent": plan["max_link_utilization_percent"],
            "connectivity_ok": plan["connectivity_ok"],
            "resilience_ok": plan["resilience_ok"],
            "qos_ok": plan["qos_ok"],
            "security_ok": plan["security_ok"],
            "security_policy_id": plan["security_evaluation"].get("policy_id"),
        }
        self.last_optimizer_plan = summary
        self.logger.info(
            "OPTIMIZER | status=%s | switches=%d active/%d sleep | links=%d active/%d sleep | "
            "migrated_hosts=%d | flow_updates=%d | max_pod_demand=%.2f Mbps | "
            "qos_ok=%s | security_ok=%s",
            summary["status"],
            len(plan["active_switches"]),
            len(plan["sleeping_switches"]),
            len(plan["active_links"]),
            len(plan["sleeping_links"]),
            len(plan["migrated_hosts"]),
            flow_updates,
            plan["max_pod_demand_mbps"],
            plan["qos_ok"],
            plan["security_ok"],
        )
        return summary

    def _finalize_cycle(self):

        cycle = self.current_cycle

        if cycle is None:

            return

        # ----------------------------------------------------------
        # Network-wide active ports
        # ----------------------------------------------------------

        network_active_ports = sum(
            cycle["active_ports"].values()
        )

        # ----------------------------------------------------------
        # Total switches that replied
        # ----------------------------------------------------------

        received_switches = len(
            cycle["received_dpids"]
        )

        expected_switches = len(
            cycle["expected_dpids"]
        )

        # ----------------------------------------------------------
        # Cycle duration
        # ----------------------------------------------------------

        cycle_duration = (
            time.time() -
            cycle["start_time"]
        )

        # ==========================================================
        # LOG CYCLE SUMMARY
        # ==========================================================

        self.logger.info(
            ""
        )

        self.logger.info(
            "=================================================="
        )

        self.logger.info(
            "MONITORING CYCLE %d COMPLETE",
            cycle["cycle"]
        )

        self.logger.info(
            "Switch replies: %d/%d",
            received_switches,
            expected_switches
        )

        self.logger.info(
            "Cycle duration: %.3f seconds",
            cycle_duration
        )

        self.logger.info(
            "Network active ports: %d",
            network_active_ports
        )

        self.logger.info(
            "=================================================="
        )

        # ==========================================================
        # ENERGY MODEL
        # ==========================================================

        #
        # Do not calculate energy once per switch.
        #
        # Calculate it exactly once for the complete network-wide
        # monitoring cycle.
        #

        # Record traffic-active port counts separately. These are traffic
        # observations, not the input to the component power model.
        record_active_port_metrics(
            cycle=cycle["cycle"],
            phase=cycle["phase"],
            active_ports_by_switch=cycle["active_ports"],
            session_id=self.session_id,
        )

        topology_switches = get_switch(self, None)
        topology_links = get_link(self, None)
        switch_names = [f"s{sw.dp.id}" for sw in topology_switches]
        link_names = [
            (f"s{link.src.dpid}", f"s{link.dst.dpid}")
            for link in topology_links
        ]
        self.component_energy_model.sync_topology(switch_names, link_names)
        cycle["optimizer_summary"] = self._run_and_actuate_optimizer(cycle)
        energy_interval_seconds = elapsed_sample_interval(
            self.previous_cycle_start_monotonic,
            cycle["start_monotonic"],
            POLL_INTERVAL_SECONDS,
        )
        self.previous_cycle_start_monotonic = cycle["start_monotonic"]
        cycle["energy_interval_seconds"] = energy_interval_seconds
        energy_result = self.component_energy_model.record_cycle(
            cycle=cycle["cycle"],
            duration_seconds=energy_interval_seconds,
            phase=cycle["phase"],
            session_id=self.session_id,
        )
        cycle["energy_result"] = energy_result

        self.logger.info(
            "COMPONENT-STATE ENERGY | phase=%s | switches=%d active/%d sleeping | "
            "links=%d active/%d sleeping | modeled_power=%.2f W | "
            "interval_energy=%.6f Wh | cumulative_energy=%.6f Wh",
            cycle["phase"],
            energy_result["switches_active"],
            energy_result["switches_sleeping"],
            energy_result["links_active"],
            energy_result["links_sleeping"],
            energy_result["total_power_w"],
            energy_result["interval_energy_wh"],
            energy_result["cumulative_energy_wh"],
        )
        self.logger.info(
            "Traffic-active ports remain a separate metric: %d",
            network_active_ports,
        )

        # ================================================================
        # TRAFFIC UTILISATION GRAPH
        # ================================================================

        self._record_cycle_link_utilisation()

        advance_time(
            energy_interval_seconds
        )

        # Render the 32-link Matplotlib PNG on Cycle 1 and during idle/cooldown
        # cycles so synchronous figure rendering never contends with active
        # high-rate iperf3 datapath flows.
        if cycle["cycle"] == 1 or (network_active_ports == 0 and cycle["cycle"] % 2 == 0):
            generate_utilisation_graph()
            self.logger.info(
                "Traffic utilisation graph updated in "
                "./graphs/monitoring/traffic_utilisation.png"
            )


        # Component energy is recorded in data/component_energy.csv.

        # ==========================================================
        # CLEAR CURRENT CYCLE
        # ==========================================================

        self._publish_cycle_snapshot(cycle)

        self.current_cycle = None