"""ERA (Efficient Request Assignment) selection

Steps:
  1. Filter S_hat_C: remaining capacity >= lambda_j = (r_CPU, r_MEM)
  2. Z-score high-load: mark HL if max(z_CPU, z_MEM) > delta (default 0.842)
  3. Grade with TOPSIS-stylee weighted sum; weights from |PCC| vs response time t_i
     (fallback equal weights). HL servers get +xi penalty.
  4. Choose s* = argmin g_i
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Optional

ERA_DELTA = 0.842
HL_PENALTY_XI = 0.5
DEFAULT_WEIGHTS = (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)


def _mean_std(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    if len(values) == 1:
        return values[0], 0.0
    return statistics.fmean(values), statistics.pstdev(values)


def _zscore(value: float, mean: float, std: float) -> float:
    if std <= 1e-12:
        return 0.0
    return (value - mean) / std


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2 or n != len(ys):
        return 0.0
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den_x = math.sqrt(sum((x - mx) ** 2 for x in xs))
    den_y = math.sqrt(sum((y - my) ** 2 for y in ys))
    if den_x <= 1e-12 or den_y <= 1e-12:
        return 0.0
    return num / (den_x * den_y)


def _normalize_min(values: list[float]) -> list[float]:
    """'Lower-is-better' min-max normalize into [0, 1]"""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo <= 1e-12:
        return [0.0] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def pcc_weights(
    delays: list[float],
    cpu_ratios: list[float],
    mem_ratios: list[float],
    resp_times: list[float],
) -> tuple[float, float, float]:
    """|PCC| of (D,P,M) vs t_i, renormalized; equal weights if uninformative"""
    if len(resp_times) < 2:
        return DEFAULT_WEIGHTS
    corr = [
        abs(_pearson(delays, resp_times)),
        abs(_pearson(cpu_ratios, resp_times)),
        abs(_pearson(mem_ratios, resp_times)),
    ]
    total = sum(corr)
    if total <= 1e-12:
        return DEFAULT_WEIGHTS
    return corr[0] / total, corr[1] / total, corr[2] / total


def remaining_ok(row: dict[str, Any], r_cpu: float, r_mem: float) -> bool:
    """Admission: free MEM (MiB) and free CPU-ms/s cover profile cpu_ms / mem_mb"""
    mem_cap = float(row.get("mem_cap") or 0)
    mem_used = float(row.get("mem_used") or 0)
    if mem_cap - mem_used < r_mem:
        return False

    cpu_util = float(row.get("cpu_util") or 0.0)
    cores = float(row.get("cpu_quota_cores") or 1.0) or 1.0
    free = max(0.0, 1.0 - cpu_util)
    available_cpu_ms_s = free * cores * 1000.0
    return available_cpu_ms_s >= r_cpu


def select_best_server(
    servers: dict[str, dict[str, Any]],
    r_cpu: float,
    r_mem: float,
    *,
    delta: float = ERA_DELTA,
    xi: float = HL_PENALTY_XI,
    allow_fallback: bool = True,
) -> tuple[Optional[str], Optional[dict[str, Any]], dict[str, Any]]:
    """Returns (ip, row, debug) for the chosen server"""
    debug: dict[str, Any] = {
        "r_cpu": r_cpu,
        "r_mem": r_mem,
        "candidates": [],
        "rejected": [],
        "weights": list(DEFAULT_WEIGHTS),
        "fallback": False,
    }

    pool: list[tuple[str, dict[str, Any]]] = []
    for ip, row in servers.items():
        if remaining_ok(row, r_cpu, r_mem):
            pool.append((ip, row))
        else:
            debug["rejected"].append({"ip": ip, "reason": "insufficient_capacity"})

    if not pool and allow_fallback:
        debug["fallback"] = True
        pool = list(servers.items())
    if not pool:
        return None, None, debug

    cpu_ratios = []
    mem_ratios = []
    delays = []
    resp_times = []
    for _ip, row in pool:
        mem_cap = float(row.get("mem_cap") or 0) or 1.0
        p = float(row.get("cpu_util") or 0.0)
        m = float(row.get("mem_used") or 0) / mem_cap
        d = float(row.get("delay") or 0.0)
        t = float(row.get("resp_time") or d or 0.0)
        cpu_ratios.append(max(0.0, p))
        mem_ratios.append(max(0.0, m))
        delays.append(max(0.0, d))
        resp_times.append(max(0.0, t))

    mean_p, std_p = _mean_std(cpu_ratios)
    mean_m, std_m = _mean_std(mem_ratios)

    w1, w2, w3 = pcc_weights(delays, cpu_ratios, mem_ratios, resp_times)
    debug["weights"] = [w1, w2, w3]

    d_norm = _normalize_min(delays)
    p_norm = _normalize_min(cpu_ratios)
    m_norm = _normalize_min(mem_ratios)

    ranked: list[tuple[float, str, dict[str, Any]]] = []
    for idx, (ip, row) in enumerate(pool):
        z_cpu = _zscore(cpu_ratios[idx], mean_p, std_p)
        z_mem = _zscore(mem_ratios[idx], mean_m, std_m)
        high_load = max(z_cpu, z_mem) > delta
        grade = w1 * d_norm[idx] + w2 * p_norm[idx] + w3 * m_norm[idx]
        if high_load:
            grade += xi
        ranked.append((grade, ip, row))
        debug["candidates"].append(
            {
                "ip": ip,
                "name": row.get("name"),
                "grade": round(grade, 6),
                "high_load": high_load,
                "z_cpu": round(z_cpu, 4),
                "z_mem": round(z_mem, 4),
                "cpu_ratio": round(cpu_ratios[idx], 4),
                "mem_ratio": round(mem_ratios[idx], 4),
                "delay": delays[idx],
                "resp_time": resp_times[idx],
            }
        )

    ranked.sort(key=lambda item: item[0])
    best_grade, best_ip, best_row = ranked[0]
    debug["chosen"] = {
        "ip": best_ip,
        "name": best_row.get("name"),
        "grade": round(best_grade, 6),
    }
    return best_ip, best_row, debug


def profile_demand(profiles: dict[str, Any], name: str) -> tuple[float, float, dict[str, Any]]:
    """Resolve lambda_j = (cpu_ms, mem_mb) from a named profile"""
    prof = dict(profiles.get(name) or {})
    r_cpu = float(prof.get("cpu_ms", 20))
    r_mem = float(prof.get("mem_mb", 0))
    return r_cpu, r_mem, prof


def profile_for_vip_port(profiles: dict[str, Any], dst_port: int, default: str = "ld") -> str:
    for name, prof in (profiles or {}).items():
        if not isinstance(prof, dict):
            continue
        if int(prof.get("vip_port", -1)) == int(dst_port):
            return name
    return default
