"""Load static topology intent from config/topology.yaml (or .json)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOPOLOGY_CONFIG = Path(__file__).resolve().parent / "topology.yaml"


def load_topology_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else DEFAULT_TOPOLOGY_CONFIG
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Topology config not found: {cfg_path}")

    text = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise ImportError(
                "PyYAML is required to read topology.yaml. "
                "Install with: pip install pyyaml"
            ) from exc
        data = yaml.safe_load(text)
    elif cfg_path.suffix.lower() == ".json":
        data = json.loads(text) # TODO: maybe remove this now, originally wanted JSON but then moved to YAML
    else:
        raise ValueError(f"Unsupported topology config format: {cfg_path.suffix}")

    return data


def metrics_dir_from_config(
    config: dict[str, Any],
    root: Path | None = None,
) -> Path:
    base = root if root is not None else ROOT
    rel = config.get("metrics_dir", "runtime/metrics")
    path = Path(rel)
    if not path.is_absolute():
        path = base / path
    return path


def mem_limit_to_mb(mem_limit: str | int | float) -> int:
    """Parse Docker-style mem_limit into integer megabytes"""
    if isinstance(mem_limit, (int, float)):
        return int(mem_limit)
    s = str(mem_limit).strip().lower()
    if s.endswith("g"):
        return int(float(s[:-1]) * 1024)
    if s.endswith("m"):
        return int(float(s[:-1]))
    if s.endswith("k"):
        return max(1, int(float(s[:-1]) / 1024))
    if s.endswith("b"):
        return max(1, int(float(s[:-1]) / (1024 * 1024)))
    return int(float(s))


def cpu_quota_cores(cpu_period: int, cpu_quota: int) -> float:
    """CFS quota as a fraction of one core (quota/period)"""
    if cpu_period <= 0:
        raise ValueError(f"cpu_period must be positive, got {cpu_period}")
    return max(cpu_quota / cpu_period, 1e-9)


def server_settings(config: dict[str, Any], server_index: int) -> dict[str, Any]:
    """Merge defaults with optional per-server override (0-based index).

    Adds:
      cpu_quota_cores - CFS cores available to the container
      mem_cap - mem_limit in MiB
    """
    defaults = dict(config.get("defaults") or {})
    overrides = config.get("servers") or []
    if server_index < len(overrides) and overrides[server_index]:
        merged = {**defaults, **dict(overrides[server_index])}
    else:
        merged = defaults

    cpu_period = int(merged["cpu_period"])
    cpu_quota = int(merged["cpu_quota"])
    mem_limit = merged["mem_limit"]
    merged["cpu_period"] = cpu_period
    merged["cpu_quota"] = cpu_quota
    merged["cpu_quota_cores"] = cpu_quota_cores(cpu_period, cpu_quota)
    merged["mem_cap"] = max(1, mem_limit_to_mb(mem_limit))
    return merged
