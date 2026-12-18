"""Shared helpers for the benchmark scripts: Django setup, environment record, percentiles.

The scripts run inside the bench_api container (see docker-compose.yml), which
mounts backend/ at /app, bench/ at /bench and the repo's .git read-only at /repo/.git.
"""
import json
import os
import platform
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

BENCH = Path(__file__).resolve().parent
DATA = BENCH / "data"
RESULTS = BENCH / "results"
GIT = Path(os.environ.get("BENCH_GIT_DIR", "/repo/.git"))


def setup_django():
    sys.path.insert(0, "/app")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")
    # Scripts never sign or verify tokens; a throwaway key satisfies production settings.
    os.environ.setdefault("DJANGO_SECRET_KEY", secrets.token_urlsafe(50))
    os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)  # scripts are single-process
    import django
    django.setup()


def commit_hash() -> str:
    """Read HEAD from .git directly (the container has no git binary)."""
    head = (GIT / "HEAD").read_text().strip()
    if not head.startswith("ref: "):
        return head[:7]
    ref = head[5:]
    if (GIT / ref).exists():
        return (GIT / ref).read_text().strip()[:7]
    for line in (GIT / "packed-refs").read_text().splitlines():
        if line.endswith(ref):
            return line.split()[0][:7]
    return "unknown"


def machine() -> dict:
    """What the container sees: the Docker Desktop VM's vCPUs and memory, not the host's."""
    info = {"python": platform.python_version(), "platform": platform.platform(), "cpus": os.cpu_count()}
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text()
        info["cpu"] = next(l.split(":", 1)[1].strip() for l in cpuinfo.splitlines() if l.startswith("model name"))
        meminfo = Path("/proc/meminfo").read_text()
        kb = int(next(l.split()[1] for l in meminfo.splitlines() if l.startswith("MemTotal")))
        info["memory_gb"] = round(kb / 1024 / 1024, 1)
    except (OSError, StopIteration):
        pass
    return info


def postgres_info() -> dict:
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute("SELECT version(), postgis_lib_version(), current_setting('shared_buffers'), "
                    "current_setting('work_mem'), current_setting('effective_cache_size')")
        version, postgis, shared_buffers, work_mem, cache_size = cur.fetchone()
    return {"version": version.split(" on ")[0], "postgis": postgis, "shared_buffers": shared_buffers,
            "work_mem": work_mem, "effective_cache_size": cache_size}


def percentile(values: list, p: float) -> float:
    """Linear interpolation between closest ranks (numpy's default method)."""
    ordered = sorted(values)
    rank = (len(ordered) - 1) * p / 100
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def summarize(values_ms: list) -> dict:
    return {
        "n": len(values_ms),
        "mean": round(sum(values_ms) / len(values_ms), 2),
        "p50": round(percentile(values_ms, 50), 2),
        "p95": round(percentile(values_ms, 95), 2),
        "p99": round(percentile(values_ms, 99), 2),
    }


def write_result(name: str, payload: dict) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    payload = {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": commit_hash(),
        "machine": machine(),
        **payload,
    }
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
