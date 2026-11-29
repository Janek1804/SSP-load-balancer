import json
import math
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from mininet.clean import cleanup
from mininet.cli import CLI
from mininet.net import Containernet
from mininet.node import RemoteController
from mininet.link import TCIntf
from mininet.log import setLogLevel, info, warn
from mininet.util import custom

from config import (
    load_topology_config,
    metrics_dir_from_config,
    server_settings,
)

ROOT = Path(__file__).resolve().parent
# Locally administered MAC the controller uses when answering ARP for the VIP
VIP_MAC = "02:a0:00:00:00:64"


def _host_ip(prefix: str, host_id: int, prefix_len: int) -> str:
    return f"{prefix}{host_id}/{prefix_len}"


def setup_network(
    lab: Optional[dict[str, Any]] = None,
    client_count: Optional[int] = None,
    server_count: Optional[int] = None,
    client_image: Optional[str] = None,
    server_image: Optional[str] = None,
    servers_per_access_switch: Optional[int] = None,
    link_bandwidth_mbit: Optional[int] = None,
    link_delay: Optional[str] = None,
    controller_address: Optional[str] = None,
    controller_port: Optional[int] = None,
):
    lab = lab if lab is not None else load_topology_config()
    topo_cfg = lab.get("network") or lab.get("topology") or {}
    addr = lab.get("addressing") or {}
    ctrl = lab.get("controller") or {}

    client_count = client_count if client_count is not None else int(topo_cfg.get("client_count", 2))
    server_count = server_count if server_count is not None else int(topo_cfg.get("server_count", 4))
    client_image = client_image or topo_cfg.get("client_image", "ubuntu:resolute")
    server_image = server_image or topo_cfg.get("server_image", "ubuntu:resolute")
    servers_per_access_switch = (
        servers_per_access_switch
        if servers_per_access_switch is not None
        else int(topo_cfg.get("servers_per_access_switch", 2))
    )
    controller_address = controller_address or ctrl.get("address", "127.0.0.1")
    controller_port = int(controller_port if controller_port is not None else ctrl.get("port", 6653))

    client_prefix = addr.get("client_subnet_prefix", "10.0.0.")
    server_prefix = addr.get("server_subnet_prefix", "10.0.1.")
    client_ip_start = int(addr.get("client_ip_start", 1))
    server_ip_start = int(addr.get("server_ip_start", 1))
    prefix_len = int(addr.get("prefix_len", 24))
    vip = lab["vip"]

    # Keep VIP out of the auto-assigned client range
    vip_host = int(vip.rsplit(".", 1)[-1])
    if client_prefix == ".".join(vip.split(".")[:3]) + ".":
        last_client = client_ip_start + client_count - 1
        if client_ip_start <= vip_host <= last_client:
            raise ValueError(
                f"VIP {vip} overlaps client IPs "
                f"{client_prefix}{client_ip_start}..{client_prefix}{last_client}"
            )

    net = Containernet(
        controller=custom(
            RemoteController,
            ip=controller_address,
            port=controller_port,
        ),
        intf=custom(
            TCIntf,
            bw=link_bandwidth_mbit,
            delay=link_delay,
        ),
    )
    info("*** Adding controller\n")
    net.addController()

    info("*** Adding switches\n")
    s1 = net.addSwitch("s1")  # Core

    distribution_switches = []
    s2 = net.addSwitch("s2")  # Distribution
    distribution_switches.append(s2)
    net.addLink(s1, s2, 1, 1)
    s3 = net.addSwitch("s3")  # Distribution
    distribution_switches.append(s3)
    net.addLink(s1, s3, 2, 1)

    access_switch_count = math.ceil(server_count / servers_per_access_switch)
    access_switches = []
    first_access_switch_id = 1 + len(distribution_switches) + 1
    for access_switch_number, access_switch_id in enumerate(
        range(first_access_switch_id, first_access_switch_id + access_switch_count)
    ):
        access_switch = net.addSwitch(f"s{access_switch_id}")
        access_switches.append(access_switch)
        net.addLink(
            distribution_switches[access_switch_id % len(distribution_switches)],
            access_switch,
            (access_switch_number // len(distribution_switches)) + 2,
            1,
        )

    info(f"*** Adding clients (VIP for LB targets: {vip})\n")
    clients = []
    for offset, host_id in enumerate(range(1, client_count + 1)):
        ip = _host_ip(client_prefix, client_ip_start + offset, prefix_len)
        host = net.addDocker(
            f"h_client{host_id}",
            ip=ip,
            dimage=client_image,
        )
        clients.append(host)
        net.addLink(
            s1,
            host,
            len(distribution_switches) + host_id,
            1,
        )

    info("*** Adding servers (CPU/mem limits from lab config)\n")
    servers = []
    for offset, server_id in enumerate(range(1, server_count + 1)):
        settings = server_settings(lab, offset)
        cpu_period = int(settings["cpu_period"])
        cpu_quota = int(settings["cpu_quota"])
        mem_limit = str(settings["mem_limit"])
        ip = _host_ip(server_prefix, server_ip_start + offset, prefix_len)

        server = net.addDocker(
            f"h_server{server_id}",
            ip=ip,
            dimage=server_image,
            cpu_period=cpu_period,
            cpu_quota=cpu_quota,
            mem_limit=mem_limit,
            environment={
                "SERVER_ID": f"h_server{server_id}",
                "SERVER_PORT": str(lab.get("server_port", 8080)),
            },
        )
        servers.append(server)
        net.addLink(
            access_switches[(server_id - 1) % len(access_switches)],
            server,
            (server_id - 1) // len(access_switches) + 2,
            1,
        )

    net.lab = lab
    net.clients = clients
    net.servers = servers
    return net


def start_server_apps(net, port: int = 8080, settle_s: float = 0.5, health_timeout_s: float = 15.0) -> None:
    """Start Flask/gunicorn inside each server container"""
    info("*** Starting sdn-server apps (/app/start.sh)\n")
    for server in getattr(net, "servers", []):
        # DEBUG
        server.cmd(
            f"SERVER_ID={server.name} SERVER_PORT={port} "
            f"/app/start.sh > /tmp/sdn-server.log 2>&1 &"
        )

    deadline = time.time() + health_timeout_s
    pending = {s.name: s for s in net.servers}
    while pending and time.time() < deadline:
        time.sleep(settle_s)
        for name in list(pending):
            node = pending[name]
            out = node.cmd(f"curl -sS -m 1 http://127.0.0.1:{port}/health || true").strip()
            if '"status"' in out and "ok" in out:
                info(f"*** {name} healthy on :{port}\n")
                pending.pop(name)

    for name in pending:
        warn(f"*** {name} did not become healthy on :{port} (see /tmp/sdn-server.log in container)\n")


def configure_cross_subnet_routes(net, lab: dict[str, Any]) -> None:
    """On-link routes so client<->server IPs can ARP across 10.0.0.0/24 and 10.0.1.0/24

    VIP DNAT still rewrites the first hop; return traffic needs a route to the
    client subnet on each server (and vice versa for direct probes)
    """
    addr = lab.get("addressing") or {}
    prefix_len = int(addr.get("prefix_len", 24))
    client_net = _subnet_cidr(addr.get("client_subnet_prefix", "10.0.0."), prefix_len)
    server_net = _subnet_cidr(addr.get("server_subnet_prefix", "10.0.1."), prefix_len)

    info(f"*** Adding on-link routes ({client_net} <-> {server_net})\n")
    for client in getattr(net, "clients", []):
        intf = client.defaultIntf()
        if intf:
            client.cmd(f"ip route replace {server_net} dev {intf.name}")
    for server in getattr(net, "servers", []):
        intf = server.defaultIntf()
        if intf:
            server.cmd(f"ip route replace {client_net} dev {intf.name}")


def export_server_macs(net, path: Optional[Path] = None) -> Path:
    """Write Containernet server IP->MAC so Ryu can DNAT before Packet_In learning"""
    out = path or (ROOT / "runtime" / "server_macs.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"servers": {}}
    for server in getattr(net, "servers", []) or []:
        ip = server.IP()
        try:
            mac = server.MAC()
        except Exception:
            mac = None
        if not ip or not mac:
            warn(f"*** Could not export MAC for {getattr(server, 'name', server)}\n")
            continue
        payload["servers"][ip] = {"name": server.name, "mac": str(mac).lower()}
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    info(f"*** Wrote server MACs ({len(payload['servers'])}) -> {out}\n")
    return out


def warm_l2_learning(net, rounds: int = 2) -> None:
    """Ping every server from each client so switches learn MAC->port before VIP.

    Complements export_server_macs (IP->MAC). Reduces FLOOD on the VIP first hop.
    """
    clients = getattr(net, "clients", []) or []
    servers = getattr(net, "servers", []) or []
    if not clients or not servers:
        return

    info(
        f"*** Warming L2/ARP via {len(clients)} client(s) -> {len(servers)} servers "
        f"({rounds} round(s))\n"
    )
    for _ in range(max(1, rounds)):
        for client in clients:
            for server in servers:
                ip = server.IP()
                if not ip:
                    continue
                client.cmd(f"ping -c 1 -W 1 {ip} >/dev/null 2>&1 || true")
    time.sleep(0.5)


def _subnet_cidr(prefix: str, prefix_len: int) -> str:
    # "10.0.1." -> "10.0.1.0/24"
    parts = prefix.rstrip(".").split(".")
    while len(parts) < 4:
        parts.append("0")
    return f"{'.'.join(parts[:4])}/{prefix_len}"


def start_metrics_poller(
    lab: dict[str, Any],
    topology_config: Path,
    interval_s: float = 2.0,
) -> tuple[subprocess.Popen, Any]:
    """Background poller writing runtime/metrics/*.json for Ryu"""
    metrics_dir = metrics_dir_from_config(lab, ROOT)
    metrics_dir.mkdir(parents=True, exist_ok=True)
    log_path = ROOT / "runtime" / "metrics-poller.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_f = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - closed in stop_
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "poll_server_metrics.py"),
        "--topology-config",
        str(topology_config),
        "--interval",
        str(interval_s),
        "--port",
        str(int(lab.get("server_port", 8080))),
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        cwd=str(ROOT),
    )
    info(f"*** Metrics poller started pid={proc.pid} (log {log_path})\n")
    return proc, log_f


def stop_metrics_poller(proc: Optional[subprocess.Popen], log_f: Any) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        info(f"*** Metrics poller stopped (pid={proc.pid})\n")
    if log_f is not None:
        try:
            log_f.close()
        except OSError:
            pass


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument(
        "--topology-config",
        type=str,
        default=str(ROOT / "config" / "topology.yaml"),
        help="Path to static topology intent YAML/JSON",
    )

    client_group = parser.add_argument_group("Client config options")
    client_group.add_argument("--client-count", type=int, default=None)
    client_group.add_argument("--client-image", type=str, default=None)

    server_group = parser.add_argument_group("Server config options")
    server_group.add_argument("--server-count", type=int, default=None)
    server_group.add_argument("--server-image", type=str, default=None)
    server_group.add_argument("--servers-per-access-switch", type=int, default=None)
    server_group.add_argument(
        "--server-cpu-period",
        type=int,
        default=None,
        help="Override defaults.cpu_period for all servers",
    )
    server_group.add_argument(
        "--server-cpu-quota",
        type=int,
        default=None,
        help="Override defaults.cpu_quota for all servers",
    )
    server_group.add_argument(
        "--server-mem-limit",
        type=str,
        default=None,
        help="Override defaults.mem_limit for all servers (e.g. 256m)",
    )

    link_group = parser.add_argument_group("Link config options")
    link_group.add_argument("--link-bw_mbit", type=int, help="Link bandwidth in Mbit")
    link_group.add_argument(
        "--link-delay",
        type=str,
        help="Link delay, [us, ns, ms] supported as units",
    )

    controller_group = parser.add_argument_group("Controller config options")
    controller_group.add_argument("--controller-addr", type=str, default=None)
    controller_group.add_argument("--controller-port", type=int, default=None)

    args = parser.parse_args()
    setLogLevel("info")

    lab = load_topology_config(args.topology_config)
    defaults = lab.setdefault("defaults", {})
    if args.server_cpu_period is not None:
        defaults["cpu_period"] = args.server_cpu_period
    if args.server_cpu_quota is not None:
        defaults["cpu_quota"] = args.server_cpu_quota
    if args.server_mem_limit is not None:
        defaults["mem_limit"] = args.server_mem_limit

    net = setup_network(
        lab=lab,
        client_count=args.client_count,
        server_count=args.server_count,
        client_image=args.client_image,
        server_image=args.server_image,
        servers_per_access_switch=args.servers_per_access_switch,
        link_bandwidth_mbit=args.link_bw_mbit,
        link_delay=args.link_delay,
        controller_address=args.controller_addr,
        controller_port=args.controller_port,
    )

    lab.setdefault("vip_mac", VIP_MAC)
    topology_config = Path(args.topology_config)

    info("*** Starting network\n")
    net.start()

    server_port = int(lab.get("server_port", 8080))
    start_server_apps(net, port=server_port)
    configure_cross_subnet_routes(net, lab)
    export_server_macs(net)
    warm_l2_learning(net)
    # Re-export after links are live (MAC is stable; keeps file fresh for late Ryu start)
    export_server_macs(net)

    poller_proc, poller_log = start_metrics_poller(lab, topology_config)

    try:
        info("*** Running CLI\n")
        CLI(net)
    finally:
        stop_metrics_poller(poller_proc, poller_log)
        info("*** Stopping network\n")
        net.stop()
        info("*** Cleaning up\n")
        cleanup()
