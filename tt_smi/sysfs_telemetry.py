# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Lightweight telemetry snapshot read from the tt-kmd sysfs/hwmon interface.

``tt-smi -s`` opens every device through UMD (or luwen). Opening a device
eagerly allocates a host DMA buffer (TENSTORRENT_IOCTL_ALLOCATE_DMA_BUF),
which the driver services with ``dma_alloc_coherent``. On a long-running host
with fragmented memory the first (order-8, ~516 KiB) attempt fails and the
kernel logs a "page allocation failure" warning with a stack trace before UMD
retries with a smaller size. A monitoring loop that calls ``tt-smi -s`` every
few seconds therefore floods the kernel log, even though it only wants to read
a handful of telemetry values.

tt-kmd already publishes the most commonly monitored values (ASIC temperature,
power, current, vcore, fan, clocks, firmware versions, heartbeat) through
``/sys/class/tenstorrent/*`` and a ``hwmon`` device. This module reads only
those files. It never opens ``/dev/tenstorrent/*``, never maps a BAR, never
sends an ARC message, never changes the power state and never allocates DMA
memory, so it is safe to poll at any rate next to a running workload.

The module only uses the Python standard library, so it can also be imported
by monitoring scripts that do not have UMD or luwen installed.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from typing import Any, Dict, List, Optional

SYSFS_CLASS_DIR = "/sys/class/tenstorrent"
PROC_DRIVER_DIR = "/proc/driver/tenstorrent"
SYS_MODULE_DIR = "/sys/module/tenstorrent"

# hwmon sysfs units (Documentation/hwmon/sysfs-interface.rst):
#   temp*  millidegree Celsius, in*  millivolt, curr*  milliampere,
#   power* microwatt,          fan*  RPM
_HWMON_SCALE = {
    "temp": 1000.0,
    "in": 1000.0,
    "curr": 1000.0,
    "power": 1000000.0,
    "fan": 1.0,
}

# tt-kmd hwmon labels -> snapshot telemetry keys (names match ``tt-smi -s``).
_HWMON_LABEL_TO_KEY = {
    "asic_temp": "asic_temperature",
    "vcore": "voltage",
    "current": "current",
    "power": "power",
    "fan_rpm": "fan_speed",
}

# hwmon "<label>_max" values -> snapshot limit keys (names match ``tt-smi -s``).
_HWMON_MAX_TO_LIMIT = {
    "asic_temp": "thm_limit_throttle",
    "vcore": "vdd_max",
    "current": "tdc_limit",
    "power": "tdp_limit",
}

# tt-kmd per-device sysfs attributes.
_DEC_ATTRS = {
    "tt_aiclk": "aiclk",
    "tt_axiclk": "axiclk",
    "tt_arcclk": "arcclk",
    "tt_heartbeat": "heartbeat",
    "tt_therm_trip_count": "therm_trip_count",
}
_STR_ATTRS = {
    "tt_card_type": "board_type",
    "tt_serial": "board_id",
    "tt_asic_id": "asic_id",
    "tt_fw_bundle_ver": "fw_bundle_version",
    "tt_m3app_fw_ver": "m3_app_fw_version",
}

_HWMON_INPUT_RE = re.compile(r"^(temp|in|curr|power|fan)(\d+)_(input|label|max)$")


def _read(path: str) -> Optional[str]:
    """Return the stripped contents of a sysfs file, or None if unreadable."""
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _read_int(path: str) -> Optional[int]:
    value = _read(path)
    if value is None:
        return None
    try:
        return int(value, 0)
    except ValueError:
        return None


def _device_sort_key(name: str):
    # Class entries look like "tenstorrent!0"; sort numerically by the suffix.
    suffix = name.rsplit("!", 1)[-1]
    return (0, int(suffix), name) if suffix.isdigit() else (1, 0, name)


def read_hwmon(hwmon_dir: str) -> Dict[str, Any]:
    """
    Read every labelled channel of one hwmon device.

    Returns ``{"name": str, "channels": {label: {"input": float, "max": float}}}``
    with values converted to SI units (C, V, A, W, RPM).
    """
    channels: Dict[str, Dict[str, Any]] = {}
    raw: Dict[tuple, Dict[str, str]] = {}
    try:
        entries = os.listdir(hwmon_dir)
    except OSError:
        entries = []
    for entry in entries:
        m = _HWMON_INPUT_RE.match(entry)
        if not m:
            continue
        kind, idx, field = m.groups()
        value = _read(os.path.join(hwmon_dir, entry))
        if value is None:
            continue
        raw.setdefault((kind, idx), {})[field] = value

    for (kind, idx), fields in sorted(raw.items()):
        label = fields.get("label") or f"{kind}{idx}"
        chan: Dict[str, Any] = {"type": kind}
        for field in ("input", "max"):
            if field in fields:
                try:
                    chan[field] = int(fields[field]) / _HWMON_SCALE[kind]
                except ValueError:
                    pass
        channels[label] = chan

    return {"name": _read(os.path.join(hwmon_dir, "name")), "channels": channels}


def _find_hwmon_dir(device_dir: str) -> Optional[str]:
    hwmon_root = os.path.join(device_dir, "device", "hwmon")
    try:
        names = sorted(os.listdir(hwmon_root))
    except OSError:
        return None
    for name in names:
        if name.startswith("hwmon"):
            return os.path.join(hwmon_root, name)
    return None


def _device_pids(proc_dir: str, dev_id: Optional[int]) -> Optional[List[int]]:
    if dev_id is None:
        return None
    content = _read(os.path.join(proc_dir, str(dev_id), "pids"))
    if content is None:
        return None
    pids = set()
    for line in content.splitlines():
        parts = line.split()
        if parts and parts[0].isdigit():
            pids.add(int(parts[0]))
    return sorted(pids)


def read_device(device_dir: str, proc_dir: str = PROC_DRIVER_DIR) -> Dict[str, Any]:
    """Read one ``/sys/class/tenstorrent/<name>`` entry into a snapshot dict."""
    name = os.path.basename(device_dir.rstrip("/"))
    suffix = name.rsplit("!", 1)[-1]
    dev_id = int(suffix) if suffix.isdigit() else None

    bus_id = None
    pci_dir = os.path.join(device_dir, "device")
    if os.path.exists(pci_dir):
        bus_id = os.path.basename(os.path.realpath(pci_dir))

    board_info: Dict[str, Any] = {"bus_id": bus_id, "dev_id": dev_id}
    for attr, key in _STR_ATTRS.items():
        board_info[key] = _read(os.path.join(device_dir, attr))
    link_speed = _read(os.path.join(pci_dir, "current_link_speed"))
    link_width = _read(os.path.join(pci_dir, "current_link_width"))
    board_info["pcie_link"] = (
        f"{link_speed} x{link_width}" if link_speed and link_width else None
    )

    telemetry: Dict[str, Any] = {}
    for attr, key in _DEC_ATTRS.items():
        telemetry[key] = _read_int(os.path.join(device_dir, attr))

    limits: Dict[str, Any] = {}
    hwmon_dir = _find_hwmon_dir(device_dir)
    hwmon = read_hwmon(hwmon_dir) if hwmon_dir else {"name": None, "channels": {}}
    for label, chan in hwmon["channels"].items():
        key = _HWMON_LABEL_TO_KEY.get(label)
        if key is not None and "input" in chan:
            telemetry[key] = chan["input"]
        limit_key = _HWMON_MAX_TO_LIMIT.get(label)
        if limit_key is not None and "max" in chan:
            limits[limit_key] = chan["max"]

    return {
        "board_info": board_info,
        "telemetry": telemetry,
        "limits": limits,
        "hwmon": {"path": hwmon_dir, **hwmon},
        "processes": _device_pids(proc_dir, dev_id),
    }


def read_driver_info(module_dir: str = SYS_MODULE_DIR) -> Dict[str, Any]:
    """Driver version and the power-related module parameters (read-only)."""
    params_dir = os.path.join(module_dir, "parameters")
    params: Dict[str, Any] = {}
    for key in ("power_policy", "idle_power_down_grace_ms"):
        value = _read(os.path.join(params_dir, key))
        if value is not None:
            params[key] = value
    return {"version": _read(os.path.join(module_dir, "version")), "parameters": params}


def snapshot(
    class_dir: str = SYSFS_CLASS_DIR,
    proc_dir: str = PROC_DRIVER_DIR,
    module_dir: str = SYS_MODULE_DIR,
) -> Dict[str, Any]:
    """Return a JSON-serialisable telemetry snapshot of every Tenstorrent device."""
    try:
        names = sorted(os.listdir(class_dir), key=_device_sort_key)
    except OSError:
        names = []
    devices = [read_device(os.path.join(class_dir, n), proc_dir) for n in names]
    return {
        "time": datetime.datetime.now().isoformat(),
        "source": "sysfs",
        "driver": read_driver_info(module_dir),
        "device_info": devices,
    }


def main_sysfs(pretty: bool = True) -> int:
    """Print the sysfs snapshot to stdout. Returns a process exit code."""
    data = snapshot()
    print(json.dumps(data, indent=4 if pretty else None))
    if not data["device_info"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main_sysfs())
