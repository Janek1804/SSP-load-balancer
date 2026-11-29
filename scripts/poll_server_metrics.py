#!/usr/bin/env python3
"""Poll Containernet sdn-server /stats via docker exec; write runtime/metrics/*.json.

WHY: Host HTTP to 10.0.1.x is unreachable from the Multipass guest where Ryu runs, I assume the same
might happen on Linux, so this process bridges cgroup telemetry onto the filesystem for the controller.

MAYBE we just need to tweak some config but I'm not sure if the controller is even supposed to be able to reach some /metrics endpoint on the server?
MAYBE in a real scenario the controller would for example fetch the data from Prometheus or something similar?

topology.py starts this automatically. Manual run:

  sudo -E env PATH=$PATH python3 scripts/poll_server_metrics.py

Writes one file per server (e.g. runtime/metrics/h_server1.json) plus
runtime/metrics/latest.json with the full snapshot
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import (  # noqa: E402
    load_topology_config,
    metrics_dir_from_config,
    server_settings,
)


def _docker_exec_stats(container: str, port: int, timeout: float) -> dict[str, Any]:
    cmd = [
        "docker",
        "exec",
        container,
        "curl",
        "-sS",
        "-m",
        str(max(1, int(timeout))),
        f"http://127.0.0.1:{port}/stats",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(err or f"docker exec rc={proc.returncode}")
    return json.loads(proc.stdout)


def _container_name(server: dict[str, Any]) -> str:
    name = server.get("name") or "unknown"
    # Containernet prefixes Docker names with mn
    if name.startswith("mn."):
        return name
    return f"mn.{name}"


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _derive_usage(
    raw: dict[str, Any],
    server: dict[str, Any],
    prev: dict[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    cgroup = raw.get("cgroup") or {}
    cpu_usage_usec = cgroup.get("cpu_usage_usec")
    mem_bytes = cgroup.get("memory_current_bytes")
    # Prefer live cgroup quota; fall back to topology.yaml CFS cores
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
        # Fraction of the container's CFS quota used over the interval
        cpu_util = (d_usec / (dt * 1_000_000.0)) / max(cores, 1e-9)
        cpu_util = max(0.0, round(cpu_util, 4))

    return {
        "cpu_usage_usec": cpu_usage_usec,
        "cpu_util": cpu_util,
        "mem_used": mem_used,
        "mem_cap": mem_cap or None,
        "cpu_quota_cores": quota_cores,
        "cpu_nr_throttled": cgroup.get("cpu_nr_throttled"),
        "cpu_throttled_usec": cgroup.get("cpu_throttled_usec"),
    }


def _load_servers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the server list from topology.yaml"""
    addr = cfg.get("addressing") or {}
    net = cfg.get("network") or {}
    prefix = addr.get("server_subnet_prefix", "10.0.1.")
    start = int(addr.get("server_ip_start", 1))
    count = int(net.get("server_count", 4))
    servers = []
    for i in range(count):
        settings = server_settings(cfg, i)
        servers.append(
            {
                "name": f"h_server{i + 1}",
                "ip": f"{prefix}{start + i}",
                "mem_cap": settings["mem_cap"],
                "cpu_quota_cores": settings["cpu_quota_cores"],
                "cpu_period": settings["cpu_period"],
                "cpu_quota": settings["cpu_quota"],
                "mem_limit": settings["mem_limit"],
            }
        )
    return servers


def poll_once(
    servers: list[dict[str, Any]],
    metrics_dir: Path,
    port: int,
    timeout: float,
    prev_by_name: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    now = time.time()
    snapshot: dict[str, Any] = {
        "ts": now,
        "servers": {},
    }
    next_prev: dict[str, dict[str, Any]] = {}

    for server in servers:
        name = server.get("name") or "unknown"
        container = _container_name(server)
        entry: dict[str, Any] = {
            "ts": now,
            "name": name,
            "ip": server.get("ip"),
            "container": container,
            "ok": False,
            "error": None,
            "raw": None,
            "mem_used": None,
            "cpu_util": None,
            "mem_cap": server.get("mem_cap"),
            "cpu_quota_cores": server.get("cpu_quota_cores"),
        }
        try:
            raw = _docker_exec_stats(container, port, timeout)
            derived = _derive_usage(raw, server, prev_by_name.get(name), now)
            entry["ok"] = True
            entry["raw"] = raw
            entry.update(
                {
                    "mem_used": derived["mem_used"],
                    "cpu_util": derived["cpu_util"],
                    "mem_cap": derived["mem_cap"],
                    "cpu_quota_cores": derived["cpu_quota_cores"],
                    "cpu_nr_throttled": derived["cpu_nr_throttled"],
                    "cpu_throttled_usec": derived["cpu_throttled_usec"],
                    "delay": raw.get("delay_ms"),
                    "resp_time": raw.get("resp_time_ms"),
                    "work_samples": raw.get("work_samples"),
                }
            )
            next_prev[name] = {
                "ts": now,
                "cpu_usage_usec": derived["cpu_usage_usec"],
            }
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            if name in prev_by_name:
                next_prev[name] = prev_by_name[name]

        _atomic_write(metrics_dir / f"{name}.json", entry)
        snapshot["servers"][name] = entry

    _atomic_write(metrics_dir / "latest.json", snapshot)
    return next_prev


def run_poll_loop(
    cfg: dict[str, Any],
    *,
    root: Path = ROOT,
    interval: float = 2.0,
    port: int | None = None,
    timeout: float = 2.0,
    once: bool = False,
    stop_event: Any = None,
) -> None:
    """Poll until once=True or stop_event is set (threading.Event)"""
    metrics_dir = metrics_dir_from_config(cfg, root)
    listen_port = int(port if port is not None else cfg.get("server_port", 8080))

    print(
        f"Polling /stats -> {metrics_dir} "
        f"(config-driven, port={listen_port}, interval={interval}s)",
        flush=True,
    )

    prev: dict[str, dict[str, Any]] = {}
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        servers = _load_servers(cfg)
        if not servers:
            print("No servers in topology.yaml; waiting...", flush=True)
        else:
            prev = poll_once(servers, metrics_dir, listen_port, timeout, prev)
            try:
                snap = json.loads((metrics_dir / "latest.json").read_text(encoding="utf-8"))
                ok = sum(1 for e in snap.get("servers", {}).values() if e.get("ok"))
                total = len(snap.get("servers", {}))
                print(
                    f"[{time.strftime('%H:%M:%S')}] {ok}/{total} ok -> {metrics_dir}",
                    flush=True,
                )
            except OSError:
                print(f"[{time.strftime('%H:%M:%S')}] poll complete", flush=True)

        if once:
            return
        if stop_event is not None:
            if stop_event.wait(timeout=max(0.2, interval)):
                break
        else:
            time.sleep(max(0.2, interval))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--topology-config",
        default=str(ROOT / "config" / "topology.yaml"),
    )
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument(
        "--once",
        action="store_true",
        help="Single poll then exit (two samples needed for cpu_util; use loop)",
    )
    args = parser.parse_args()

    cfg = load_topology_config(args.topology_config)
    run_poll_loop(
        cfg,
        interval=args.interval,
        port=args.port,
        timeout=args.timeout,
        once=args.once,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        sys.exit(0)
