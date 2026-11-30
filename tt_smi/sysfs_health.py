# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Process view, PCIe health and host topology, read-only from /proc and sysfs.

* ``tt-smi --processes``: every process holding ``/dev/tenstorrent/<n>`` open,
  found by scanning ``/proc/<pid>/fd`` (plus the driver's
  ``/proc/driver/tenstorrent/<n>/pids`` list for processes we may not inspect),
  with user, command line, open fd count and container ID.
* ``tt-smi --health``: PCIe link (current vs. max), AER error counters,
  thermal trip count and firmware heartbeat liveness for each device.
* ``tt-smi --topology``: host-side layout of all cards: PCI BDF, NUMA node,
  local CPUs, upstream bridge path and link, grouped by root port.

Nothing here opens a device node, maps a BAR or talks to firmware.
Standard library only.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import time
from typing import Any, Callable, Dict, List, Optional

try:
    from tt_smi import sysfs_telemetry
except ImportError:  # loaded by path (tests, standalone scripts)
    import sysfs_telemetry  # type: ignore

_read = sysfs_telemetry._read
_read_int = sysfs_telemetry._read_int

_DEV_RE = re.compile(r"^/dev/tenstorrent/(\d+)$")
# docker-<64 hex>.scope, /docker/<64 hex>, cri-containerd-<id>.scope, libpod-<id>.scope
_CONTAINER_RE = re.compile(
    r"(?:docker|cri-containerd|crio|libpod)[-/]([0-9a-f]{12,64})(?:\.scope)?"
)


# --------------------------------------------------------------------------
# processes
# --------------------------------------------------------------------------


def container_id(pid: int, proc_root: str = "/proc") -> Optional[str]:
    """Short (12 char) container ID from /proc/<pid>/cgroup, or None."""
    content = _read(os.path.join(proc_root, str(pid), "cgroup"))
    if not content:
        return None
    m = _CONTAINER_RE.search(content)
    return m.group(1)[:12] if m else None


def _cmdline(pid: int, proc_root: str) -> Optional[str]:
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as f:
            raw = f.read()
    except OSError:
        raw = b""
    text = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return text or _read(os.path.join(proc_root, str(pid), "comm"))


def _user(pid: int, proc_root: str) -> Optional[str]:
    try:
        uid = os.stat(os.path.join(proc_root, str(pid))).st_uid
    except OSError:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def scan_device_fds(proc_root: str = "/proc") -> Dict[int, Dict[int, int]]:
    """
    Return {pid: {device_index: open_fd_count}} by reading /proc/<pid>/fd links.

    Processes owned by other users are skipped silently unless running as
    root; ``processes()`` fills those in from the driver's pids list.
    """
    result: Dict[int, Dict[int, int]] = {}
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return result
    for p in pids:
        fd_dir = os.path.join(proc_root, p, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            m = _DEV_RE.match(target)
            if m:
                devs = result.setdefault(int(p), {})
                dev = int(m.group(1))
                devs[dev] = devs.get(dev, 0) + 1
    return result


def processes(
    proc_root: str = "/proc", driver_proc_dir: str = sysfs_telemetry.PROC_DRIVER_DIR
) -> List[Dict[str, Any]]:
    """One entry per (pid, device) holding a Tenstorrent device open."""
    fd_map = scan_device_fds(proc_root)
    seen: Dict[tuple, Dict[str, Any]] = {}
    for pid, devs in fd_map.items():
        for dev, count in devs.items():
            seen[(pid, dev)] = {"pid": pid, "device": dev, "open_fds": count}

    # The driver's list covers processes whose fd table we cannot read.
    try:
        dev_dirs = [d for d in os.listdir(driver_proc_dir) if d.isdigit()]
    except OSError:
        dev_dirs = []
    for d in dev_dirs:
        content = _read(os.path.join(driver_proc_dir, d, "pids")) or ""
        for line in content.splitlines():
            parts = line.split()
            if parts and parts[0].isdigit():
                key = (int(parts[0]), int(d))
                seen.setdefault(
                    key, {"pid": key[0], "device": key[1], "open_fds": None}
                )

    out = []
    for (pid, dev), entry in sorted(seen.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        entry.update(
            {
                "user": _user(pid, proc_root),
                "container": container_id(pid, proc_root),
                "cmdline": _cmdline(pid, proc_root),
            }
        )
        out.append(entry)
    return out


# --------------------------------------------------------------------------
# health
# --------------------------------------------------------------------------


def read_aer(pci_dir: str) -> Optional[Dict[str, Dict[str, int]]]:
    """AER counters from aer_dev_{correctable,nonfatal,fatal}, or None if absent."""
    result = {}
    for kind in ("correctable", "nonfatal", "fatal"):
        content = _read(os.path.join(pci_dir, f"aer_dev_{kind}"))
        if content is None:
            continue
        counters = {}
        for line in content.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                counters[parts[0]] = int(parts[1])
        result[kind] = counters
    return result or None


def _aer_total(counters: Dict[str, int]) -> int:
    for k, v in counters.items():
        if k.startswith("TOTAL_"):
            return v
    return sum(counters.values())


def _speed_gts(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    try:
        return float(text.split()[0])
    except (ValueError, IndexError):
        return None


def device_health(
    device_dir: str,
    heartbeat_interval: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    name = os.path.basename(device_dir.rstrip("/"))
    suffix = name.rsplit("!", 1)[-1]
    pci_dir = os.path.join(device_dir, "device")
    bus_id = (
        os.path.basename(os.path.realpath(pci_dir)) if os.path.exists(pci_dir) else None
    )

    cur_speed = _read(os.path.join(pci_dir, "current_link_speed"))
    max_speed = _read(os.path.join(pci_dir, "max_link_speed"))
    cur_width = _read_int(os.path.join(pci_dir, "current_link_width"))
    max_width = _read_int(os.path.join(pci_dir, "max_link_width"))
    cs, ms = _speed_gts(cur_speed), _speed_gts(max_speed)
    downtrained = None
    if None not in (cs, ms, cur_width, max_width):
        downtrained = cs < ms or cur_width < max_width

    aer = read_aer(pci_dir)
    aer_totals = {k: _aer_total(v) for k, v in aer.items()} if aer else None

    hb_path = os.path.join(device_dir, "tt_heartbeat")
    hb1 = _read_int(hb_path)
    heartbeat_advancing = None
    if heartbeat_interval > 0 and hb1 is not None:
        sleep_fn(heartbeat_interval)
        hb2 = _read_int(hb_path)
        heartbeat_advancing = hb2 is not None and hb2 != hb1

    trips = _read_int(os.path.join(device_dir, "tt_therm_trip_count"))

    issues = []
    if downtrained:
        issues.append(
            f"PCIe link below max ({cur_speed} x{cur_width} vs {max_speed} x{max_width})"
        )
    if aer_totals:
        for kind in ("fatal", "nonfatal", "correctable"):
            if aer_totals.get(kind):
                issues.append(f"{aer_totals[kind]} {kind} AER errors")
    if trips:
        issues.append(f"{trips} thermal trips")
    if heartbeat_advancing is False:
        issues.append("firmware heartbeat not advancing")

    return {
        "dev_id": int(suffix) if suffix.isdigit() else None,
        "bus_id": bus_id,
        "pcie": {
            "current_link_speed": cur_speed,
            "max_link_speed": max_speed,
            "current_link_width": cur_width,
            "max_link_width": max_width,
            "downtrained": downtrained,
            "power_state": _read(os.path.join(pci_dir, "power_state")),
        },
        "aer_totals": aer_totals,
        "aer": aer,
        "therm_trip_count": trips,
        "heartbeat": hb1,
        "heartbeat_advancing": heartbeat_advancing,
        "issues": issues,
        "healthy": not issues,
    }


def health(
    class_dir: str = sysfs_telemetry.SYSFS_CLASS_DIR,
    heartbeat_interval: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Dict[str, Any]]:
    try:
        names = sorted(os.listdir(class_dir), key=sysfs_telemetry._device_sort_key)
    except OSError:
        return []
    dirs = [os.path.join(class_dir, n) for n in names]
    # One shared wait for every device's heartbeat check.
    first = {d: _read_int(os.path.join(d, "tt_heartbeat")) for d in dirs}
    if heartbeat_interval > 0 and dirs:
        sleep_fn(heartbeat_interval)
    out = []
    for d in dirs:
        h = device_health(d, heartbeat_interval=0)
        if heartbeat_interval > 0 and first[d] is not None:
            now = _read_int(os.path.join(d, "tt_heartbeat"))
            h["heartbeat_advancing"] = now is not None and now != first[d]
            if h["heartbeat_advancing"] is False:
                h["issues"].append("firmware heartbeat not advancing")
                h["healthy"] = False
        out.append(h)
    return out


# --------------------------------------------------------------------------
# topology
# --------------------------------------------------------------------------


def topology(class_dir: str = sysfs_telemetry.SYSFS_CLASS_DIR) -> Dict[str, Any]:
    """Host-side PCIe/NUMA layout of every card (no device access)."""
    try:
        names = sorted(os.listdir(class_dir), key=sysfs_telemetry._device_sort_key)
    except OSError:
        names = []
    cards = []
    for n in names:
        d = os.path.join(class_dir, n)
        pci_dir = os.path.join(d, "device")
        real = os.path.realpath(pci_dir) if os.path.exists(pci_dir) else None
        path = []
        if real:
            # /sys/devices/pci0000:00/0000:00:01.1/0000:01:00.0 -> bridges + device
            path = [
                p
                for p in real.split(os.sep)
                if re.match(r"^[0-9a-f]{4}:[0-9a-f]{2}:", p)
            ]
        numa = _read_int(os.path.join(pci_dir, "numa_node"))
        suffix = n.rsplit("!", 1)[-1]
        cards.append(
            {
                "dev_id": int(suffix) if suffix.isdigit() else None,
                "bus_id": path[-1] if path else None,
                "board_type": _read(os.path.join(d, "tt_card_type")),
                "serial": _read(os.path.join(d, "tt_serial")),
                "numa_node": numa,
                "local_cpulist": _read(os.path.join(pci_dir, "local_cpulist")),
                "root_port": path[0] if len(path) > 1 else None,
                "upstream_path": path[:-1],
                "pcie_link": "{} x{}".format(
                    _read(os.path.join(pci_dir, "current_link_speed")),
                    _read(os.path.join(pci_dir, "current_link_width")),
                ),
            }
        )
    groups: Dict[str, List[int]] = {}
    for c in cards:
        groups.setdefault(c["root_port"] or "unknown", []).append(c["dev_id"])
    return {
        "card_count": len(cards),
        "cards": cards,
        "by_root_port": groups,
        "note": "Host PCIe view only. Card-to-card Ethernet links need a device "
        "open; see `tt-smi -ls`.",
    }


def main(kind: str) -> int:
    if kind == "processes":
        data: Any = processes()
    elif kind == "health":
        data = health()
    elif kind == "topology":
        data = topology()
    else:
        raise ValueError(kind)
    print(json.dumps(data, indent=4))
    if kind == "health":
        return 0 if all(h["healthy"] for h in data) else 1
    return 0
