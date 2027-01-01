"""Local, self-reported hardware. Only retain fields relevant to execution."""

import csv
import os
import platform
import subprocess
from pathlib import Path


def cpu_info():
    models, sockets, cores = set(), set(), set()
    try:
        blocks = Path("/proc/cpuinfo").read_text().strip().split("\n\n")
    except OSError:
        blocks = []
    for block in blocks:
        fields = {}
        for line in block.splitlines():
            key, _, value = line.partition(":")
            if key.strip() in ("model name", "Hardware", "physical id", "core id"):
                fields[key.strip()] = value.strip()
        model = fields.get("model name") or fields.get("Hardware")
        if model:
            models.add(model)
        if "physical id" in fields:
            socket = fields["physical id"]
            sockets.add(socket)
            if "core id" in fields:
                cores.add((socket, fields["core id"]))
    return {
        "cpu": ", ".join(sorted(models)) or platform.processor() or None,
        "sockets": len(sockets) or None,
        "physical_cores": len(cores) or None,
        "logical_cpus": os.cpu_count(),
        "cpus": len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count(),
    }


def nvidia_devices():
    """Return None when inventory is unavailable, distinct from an empty list."""
    try:
        output = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
        return [
            {
                "index": int(index),
                "model": model,
                "vram_mib": int(memory) if memory.isdigit() else None,
                "driver": driver,
            }
            for index, model, memory, driver in csv.reader(
                output.splitlines(), skipinitialspace=True
            )
        ]
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error):
        return None


def hardware():
    gpus = nvidia_devices()
    return {
        "version": 2,
        "platform": platform.system(),
        "architecture": platform.machine(),
        "kernel": platform.release(),
        **cpu_info(),
        "memory_gib": os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**30,
        "nvidia_inventory_available": gpus is not None,
        "gpus": gpus or [],
    }
