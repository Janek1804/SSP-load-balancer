from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from ryu.base import app_manager
from ryu.controller import handler, ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER
from ryu.lib import hub
from ryu.lib.packet import arp, ethernet, ipv4, packet, tcp
from ryu.lib.packet import ether_types
from ryu.ofproto import ofproto_v1_3

# Allow `import era` when ryu-manager is started from repo root or controller/
_CONTROLLER_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _CONTROLLER_DIR.parent
if str(_CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTROLLER_DIR))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from era import (
    ERA_DELTA,
    HL_PENALTY_XI,
    profile_demand,
    profile_for_vip_port,
    select_best_server,
)

try:
    from config import (
        load_topology_config,
        server_control_ip,
        server_data_ip,
        server_mac,
        server_settings,
    )
except ImportError:  # pragma: no cover - ryu cwd edge cases
    load_topology_config = None
    server_settings = None
    server_mac = None
    server_data_ip = None
    server_control_ip = None

VIP_MAC_DEFAULT = "02:a0:00:00:00:64"
FLOW_IDLE_TIMEOUT = 30
FLOW_HARD_TIMEOUT = 0
# Keep 5-tuple -> backend sticky a bit longer than idle FlowMod so Packet_In
# retries (e.g. while out_port was FLOOD) cannot re-pick a different server.
AFFINITY_TTL_S = float(FLOW_IDLE_TIMEOUT) + 5.0
METRICS_HTTP_TIMEOUT_S = 2.0

_DEFAULT_TOPOLOGY_CANDIDATES = [
    Path(os.environ["SSP_TOPOLOGY"]) if os.environ.get("SSP_TOPOLOGY") else None,
    Path("/home/ubuntu/SSP-load-balancer/config/topology.yaml"),
    _REPO_ROOT / "config" / "topology.yaml",
]


def _first_existing_file(candidates):
    for path in candidates:
        if path is not None and path.is_file():
            return path
    return None


def _derive_usage(
    raw: dict,
    server: dict,
    prev: dict | None,
    now: float,
) -> dict:
    cgroup = raw.get("cgroup") or {}
    cpu_usage_usec = cgroup.get("cpu_usage_usec")
    mem_bytes = cgroup.get("memory_current_bytes")
    quota_cores = cgroup.get("cpu_quota_cores")
    if quota_cores is None:
        quota_cores = server.get("cpu_quota_cores")
    mem_cap = float(server.get("mem_cap") or 0)

    mem_used = None
    if mem_bytes is not None:
        mem_used = round(mem_bytes / (1024 * 1024), 3)

    cpu_util = None
    if (
        prev
        and cpu_usage_usec is not None
        and prev.get("cpu_usage_usec") is not None
        and prev.get("ts") is not None
    ):
        dt = max(now - float(prev["ts"]), 1e-6)
        d_usec = max(0, int(cpu_usage_usec) - int(prev["cpu_usage_usec"]))
        cores = float(quota_cores) if quota_cores else 1.0
        cpu_util = (d_usec / (dt * 1_000_000.0)) / max(cores, 1e-9)
        cpu_util = max(0.0, round(cpu_util, 4))

    return {
        "cpu_usage_usec": cpu_usage_usec,
        "cpu_util": cpu_util,
        "mem_used": mem_used,
        "mem_cap": mem_cap or None,
        "cpu_quota_cores": quota_cores,
    }


class LoadBalancer(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.metrics_poll_interval = float(os.environ.get("SSP_METRICS_INTERVAL", "0.5"))

        self.vip = None
        self.vip_mac = VIP_MAC_DEFAULT
        self.server_port = 8080
        self.profiles = {}
        self.era_delta = ERA_DELTA
        self.era_xi = HL_PENALTY_XI
        self.default_profile = "ld"
        self.mac_to_port = {}
        self.servers = {}
        self.datapaths = {}
        # (dpid, ipv4_src, ipv4_dst_vip, ip_proto, l4_src, l4_dst) -> server_ip
        self._vip_affinity = {}
        # data_ip -> {ts, cpu_usage_usec} for cpu_util deltas
        self._metrics_prev = {}

        self._load_config()

        self.logger.info(
            "ERA ready vip=%s mac=%s server_port=%d profiles=%s delta=%.3f xi=%.2f "
            "metrics=control-plane-http interval=%.1fs",
            self.vip,
            self.vip_mac,
            self.server_port,
            list(self.profiles),
            self.era_delta,
            self.era_xi,
            self.metrics_poll_interval,
        )
        self.metrics_thread = hub.spawn(self._metrics_loop)

    def _load_config(self):
        path = _first_existing_file(_DEFAULT_TOPOLOGY_CANDIDATES)
        if path is None or load_topology_config is None:
            self.logger.warning("topology.yaml not found")
            return
        try:
            cfg = load_topology_config(path)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Failed to load %s: %s", path, exc)
            return

        self.vip = cfg.get("vip") or self.vip
        self.vip_mac = cfg.get("vip_mac") or self.vip_mac
        self.server_port = int(cfg.get("server_port", self.server_port))
        self.profiles = dict(cfg.get("profiles") or {})
        era_cfg = cfg.get("era") or {}
        self.era_delta = float(era_cfg.get("delta", self.era_delta))
        self.era_xi = float(era_cfg.get("xi", self.era_xi))
        self.default_profile = str(era_cfg.get("default_profile", self.default_profile))

        if server_settings is not None and server_data_ip is not None:
            net = cfg.get("network") or {}
            count = int(net.get("server_count", 4))
            for i in range(count):
                settings = server_settings(cfg, i)
                ip = server_data_ip(cfg, i)
                mac = server_mac(cfg, i) if server_mac is not None else None
                ctrl_ip = (
                    server_control_ip(cfg, i) if server_control_ip is not None else None
                )
                self.servers[ip] = {
                    "name": f"h_server{i + 1}",
                    "mac": mac,
                    "control_ip": ctrl_ip,
                    "mem_cap": float(settings["mem_cap"]),
                    "cpu_quota_cores": float(settings["cpu_quota_cores"]),
                    "mem_used": 0.0,
                    "cpu_util": 0.0,
                    "delay": 0.0,
                    "resp_time": 0.0,
                    "metrics_ts": None,
                    "metrics_ok": False,
                    "reserved_cpu_ms": 0.0,
                    "reserved_mem_mb": 0.0,
                }
                if mac:
                    self.logger.info(
                        "Configured %s -> %s (%s) control=%s",
                        ip,
                        mac,
                        f"h_server{i + 1}",
                        ctrl_ip,
                    )
        self.logger.info(
            "Loaded static config from %s (servers=%d)",
            path,
            len(self.servers),
        )

    def _learn_host_mac(self, ip: str | None, mac: str | None) -> None:
        """Update data-plane MAC if Packet_In disagrees with config"""
        if not ip or not mac or ip not in self.servers:
            return
        row = self.servers[ip]
        if row.get("mac") != mac:
            row["mac"] = mac
            self.logger.info("Learned %s -> %s (%s)", ip, mac, row.get("name"))

    def _metrics_loop(self):
        while True:
            try:
                self._refresh_metrics()
            except Exception:
                self.logger.exception("metrics refresh failed")
            hub.sleep(self.metrics_poll_interval)

    def _http_get_json(self, url: str) -> dict:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=METRICS_HTTP_TIMEOUT_S) as resp:
            body = resp.read().decode("utf-8")
        return json.loads(body)

    def _refresh_metrics(self):
        """Scrape each server /stats over the control-plane IP"""
        now = time.time()
        ok = 0
        for data_ip, row in self.servers.items():
            ctrl_ip = row.get("control_ip")
            if not ctrl_ip:
                row["metrics_ok"] = False
                continue
            url = f"http://{ctrl_ip}:{self.server_port}/stats"
            try:
                raw = self._http_get_json(url)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
                row["metrics_ok"] = False
                self.logger.debug("metrics scrape failed %s: %s", url, exc)
                continue

            prev = self._metrics_prev.get(data_ip)
            derived = _derive_usage(raw, row, prev, now)
            if derived.get("mem_used") is not None:
                row["mem_used"] = float(derived["mem_used"])
            if derived.get("cpu_util") is not None:
                row["cpu_util"] = float(derived["cpu_util"])
            if derived.get("cpu_quota_cores") is not None:
                row["cpu_quota_cores"] = float(derived["cpu_quota_cores"])
            if derived.get("mem_cap") is not None:
                row["mem_cap"] = float(derived["mem_cap"])
            if raw.get("delay_ms") is not None:
                row["delay"] = float(raw["delay_ms"])
            if raw.get("resp_time_ms") is not None:
                row["resp_time"] = float(raw["resp_time_ms"])
            row["metrics_ts"] = now
            row["metrics_ok"] = True
            ok += 1

            if derived.get("cpu_usage_usec") is not None:
                self._metrics_prev[data_ip] = {
                    "ts": now,
                    "cpu_usage_usec": derived["cpu_usage_usec"],
                }

        if ok == 0 and self.servers:
            self.logger.warning(
                "Control-plane metrics: 0/%d servers reachable on /stats",
                len(self.servers),
            )

    def _sct_for_era(self, require_mac: bool = False) -> dict:
        view = {}
        for ip, row in self.servers.items():
            if require_mac and not row.get("mac"):
                continue
            copy = dict(row)
            copy["mem_used"] = float(row.get("mem_used") or 0) + float(
                row.get("reserved_mem_mb") or 0
            )

            cores = float(row.get("cpu_quota_cores") or 1.0) or 1.0
            reserved_frac = float(row.get("reserved_cpu_ms") or 0) / (cores * 1000.0)
            copy["cpu_util"] = min(
                1.5, float(row.get("cpu_util") or 0) + max(0.0, reserved_frac)
            )
            view[ip] = copy
        return view

    def _reserve(self, row: dict, r_cpu: float, r_mem: float) -> None:
        row["reserved_cpu_ms"] = float(row.get("reserved_cpu_ms") or 0) + r_cpu
        row["reserved_mem_mb"] = float(row.get("reserved_mem_mb") or 0) + r_mem
        # Decay reservations asynchronously so short flows free capacity
        hub.spawn(self._release_later, row, r_cpu, r_mem)

    def _release_later(self, row: dict, r_cpu: float, r_mem: float) -> None:
        hub.sleep(max(1.0, r_cpu / 1000.0 * 4.0))
        row["reserved_cpu_ms"] = max(0.0, float(row.get("reserved_cpu_ms") or 0) - r_cpu)
        row["reserved_mem_mb"] = max(0.0, float(row.get("reserved_mem_mb") or 0) - r_mem)

    def resolve_profile(self, dst_port: int | None) -> tuple[str, float, float, dict]:
        name = self.default_profile
        if dst_port is not None:
            name = profile_for_vip_port(self.profiles, dst_port, self.default_profile)
        r_cpu, r_mem, prof = profile_demand(self.profiles, name)
        return name, r_cpu, r_mem, prof

    def _affinity_key(
        self,
        dpid: int,
        ip_pkt: ipv4.ipv4,
        tcp_pkt: tcp.tcp | None,
    ) -> tuple:
        if tcp_pkt is not None:
            return (
                dpid,
                ip_pkt.src,
                ip_pkt.dst,
                6,
                tcp_pkt.src_port,
                tcp_pkt.dst_port,
            )
        return (dpid, ip_pkt.src, ip_pkt.dst, ip_pkt.proto, 0, 0)

    def _lookup_affinity(self, key: tuple) -> str | None:
        return self._vip_affinity.get(key)

    def _remember_affinity(self, key: tuple, server_ip: str) -> None:
        self._vip_affinity[key] = server_ip
        hub.spawn(self._expire_affinity, key, server_ip)

    def _expire_affinity(self, key: tuple, server_ip: str) -> None:
        hub.sleep(AFFINITY_TTL_S)
        if self._vip_affinity.get(key) == server_ip:
            self._vip_affinity.pop(key, None)

    def _out_port_for_mac(self, dpid: int, mac: str | None, ofproto) -> int:
        if not mac:
            return ofproto.OFPP_FLOOD
        return self.mac_to_port.get(dpid, {}).get(mac, ofproto.OFPP_FLOOD)

    # OpenFlow

    @handler.set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        datapath = ev.msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        self.datapaths[datapath.id] = datapath
        self.mac_to_port.setdefault(datapath.id, {})

        match = parser.OFPMatch()
        actions = [
            parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)
        ]
        self._add_flow(datapath, 0, match, actions)
        self.logger.info("Switch dpid=%s connected; table-miss installed", datapath.id)

    def _add_flow(self, datapath, priority, match, actions, idle=0, hard=0):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        inst = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        mod = parser.OFPFlowMod(
            datapath=datapath,
            priority=priority,
            match=match,
            instructions=inst,
            idle_timeout=idle,
            hard_timeout=hard,
        )
        datapath.send_msg(mod)

    @handler.set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        in_port = msg.match["in_port"]
        dpid = datapath.id

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None:
            return
        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        self.mac_to_port.setdefault(dpid, {})
        self.mac_to_port[dpid][eth.src] = in_port

        if eth.ethertype == ether_types.ETH_TYPE_ARP:
            arp_pkt = pkt.get_protocol(arp.arp)
            if arp_pkt is not None:
                self._learn_host_mac(arp_pkt.src_ip, arp_pkt.src_mac)
            if self._handle_vip_arp(datapath, in_port, pkt, eth):
                return
            self._l2_forward(datapath, in_port, eth, msg)
            return

        ip_pkt = pkt.get_protocol(ipv4.ipv4)
        if ip_pkt is not None:
            self._learn_host_mac(ip_pkt.src, eth.src)
        if ip_pkt and self.vip and ip_pkt.dst == self.vip:
            self._handle_vip(datapath, in_port, pkt, eth, ip_pkt, msg)
            return

        self._l2_forward(datapath, in_port, eth, msg)

    def _handle_vip_arp(self, datapath, in_port, pkt, eth) -> bool:
        arp_pkt = pkt.get_protocol(arp.arp)
        if arp_pkt is None or arp_pkt.opcode != arp.ARP_REQUEST:
            return False
        if not self.vip or arp_pkt.dst_ip != self.vip:
            return False

        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        reply = packet.Packet()
        reply.add_protocol(
            ethernet.ethernet(
                ethertype=ether_types.ETH_TYPE_ARP,
                dst=eth.src,
                src=self.vip_mac,
            )
        )
        reply.add_protocol(
            arp.arp(
                opcode=arp.ARP_REPLY,
                src_mac=self.vip_mac,
                src_ip=self.vip,
                dst_mac=arp_pkt.src_mac,
                dst_ip=arp_pkt.src_ip,
            )
        )
        reply.serialize()
        actions = [parser.OFPActionOutput(in_port)]
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=ofproto.OFP_NO_BUFFER,
            in_port=ofproto.OFPP_CONTROLLER,
            actions=actions,
            data=reply.data,
        )
        datapath.send_msg(out)
        self.logger.info(
            "VIP ARP reply %s is-at %s -> %s (dpid=%s)",
            self.vip,
            self.vip_mac,
            arp_pkt.src_ip,
            datapath.id,
        )
        return True

    def _handle_vip(self, datapath, in_port, pkt, eth, ip_pkt, msg):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        tcp_pkt = pkt.get_protocol(tcp.tcp)
        dst_port = tcp_pkt.dst_port if tcp_pkt is not None else None

        profile_name, r_cpu, r_mem, _prof = self.resolve_profile(dst_port)
        aff_key = self._affinity_key(datapath.id, ip_pkt, tcp_pkt)
        sticky_ip = self._lookup_affinity(aff_key)
        debug: dict = {}
        reused = False

        if (
            sticky_ip
            and sticky_ip in self.servers
            and self.servers[sticky_ip].get("mac")
        ):
            server_ip = sticky_ip
            server = self.servers[server_ip]
            reused = True
            debug = {"chosen": {"grade": "sticky"}, "fallback": False}
        else:
            if sticky_ip:
                self._vip_affinity.pop(aff_key, None)
            sct = self._sct_for_era(require_mac=True)
            if not sct:
                self.logger.warning(
                    "VIP drop: no server MACs configured; profile=%s",
                    profile_name,
                )
                return
            server_ip, server, debug = select_best_server(
                sct,
                r_cpu,
                r_mem,
                delta=self.era_delta,
                xi=self.era_xi,
                allow_fallback=True,
            )
            if server_ip is None or server is None:
                self.logger.warning(
                    "VIP drop: no backend for profile=%s lambda=(%.0f,%.0f) debug=%s",
                    profile_name,
                    r_cpu,
                    r_mem,
                    debug.get("rejected"),
                )
                return
            self._remember_affinity(aff_key, server_ip)
            live = self.servers.get(server_ip, server)
            self._reserve(live, r_cpu, r_mem)

        live = self.servers.get(server_ip, server)
        server_mac = live.get("mac") or (server.get("mac") if server else None)
        if not server_mac:
            self.logger.warning(
                "VIP drop: backend %s has no MAC (refusing FLOOD)",
                server_ip,
            )
            self._vip_affinity.pop(aff_key, None)
            return

        out_port = self._out_port_for_mac(datapath.id, server_mac, ofproto)

        backend_port = self.server_port
        actions_fwd = [
            parser.OFPActionSetField(eth_dst=server_mac),
            parser.OFPActionSetField(eth_src=self.vip_mac),
            parser.OFPActionSetField(ipv4_dst=server_ip),
        ]
        if tcp_pkt is not None and dst_port != backend_port:
            actions_fwd.append(parser.OFPActionSetField(tcp_dst=backend_port))
        actions_fwd.append(parser.OFPActionOutput(out_port))

        if tcp_pkt is not None:
            match_fwd = parser.OFPMatch(
                eth_type=ether_types.ETH_TYPE_IP,
                ipv4_src=ip_pkt.src,
                ipv4_dst=self.vip,
                ip_proto=6,
                tcp_src=tcp_pkt.src_port,
                tcp_dst=tcp_pkt.dst_port,
            )
        else:
            match_fwd = parser.OFPMatch(
                eth_type=ether_types.ETH_TYPE_IP,
                ipv4_src=ip_pkt.src,
                ipv4_dst=self.vip,
                ip_proto=ip_pkt.proto,
            )

        self._add_flow(
            datapath,
            10,
            match_fwd,
            actions_fwd,
            idle=FLOW_IDLE_TIMEOUT,
            hard=FLOW_HARD_TIMEOUT,
        )

        client_mac = eth.src
        actions_rev = [
            parser.OFPActionSetField(eth_src=self.vip_mac),
            parser.OFPActionSetField(eth_dst=client_mac),
            parser.OFPActionSetField(ipv4_src=self.vip),
        ]
        if tcp_pkt is not None and dst_port is not None and dst_port != backend_port:
            actions_rev.append(parser.OFPActionSetField(tcp_src=dst_port))
        actions_rev.append(parser.OFPActionOutput(in_port))

        if tcp_pkt is not None:
            match_rev = parser.OFPMatch(
                eth_type=ether_types.ETH_TYPE_IP,
                ipv4_src=server_ip,
                ipv4_dst=ip_pkt.src,
                ip_proto=6,
                tcp_src=backend_port,
                tcp_dst=tcp_pkt.src_port,
            )
        else:
            match_rev = parser.OFPMatch(
                eth_type=ether_types.ETH_TYPE_IP,
                ipv4_src=server_ip,
                ipv4_dst=ip_pkt.src,
                ip_proto=ip_pkt.proto,
            )
        self._add_flow(
            datapath,
            10,
            match_rev,
            actions_rev,
            idle=FLOW_IDLE_TIMEOUT,
            hard=FLOW_HARD_TIMEOUT,
        )

        chosen = debug.get("chosen") or {}
        sticky_tag = " [sticky]" if reused else ""
        flood_tag = " [flood]" if out_port == ofproto.OFPP_FLOOD else ""
        self.logger.info(
            "ERA %s lambda=(cpu_ms=%.0f,mem_mb=%.0f) %s -> %s (%s) grade=%s dpid=%s out=%s%s%s%s",
            profile_name,
            r_cpu,
            r_mem,
            ip_pkt.src,
            server_ip,
            live.get("name"),
            chosen.get("grade"),
            datapath.id,
            out_port,
            " [fallback]" if debug.get("fallback") else "",
            sticky_tag,
            flood_tag,
        )

        data = msg.data if msg.buffer_id == ofproto.OFP_NO_BUFFER else None
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions_fwd,
            data=data,
        )
        datapath.send_msg(out)

    def _l2_forward(self, datapath, in_port, eth, msg):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser
        dpid = datapath.id
        dst = eth.dst
        out_port = self.mac_to_port.get(dpid, {}).get(dst, ofproto.OFPP_FLOOD)

        actions = [parser.OFPActionOutput(out_port)]
        if out_port != ofproto.OFPP_FLOOD:
            match = parser.OFPMatch(eth_dst=dst)
            self._add_flow(
                datapath,
                1,
                match,
                actions,
                idle=FLOW_IDLE_TIMEOUT,
                hard=FLOW_HARD_TIMEOUT,
            )

        data = msg.data if msg.buffer_id == ofproto.OFP_NO_BUFFER else None
        out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
        )
        datapath.send_msg(out)
