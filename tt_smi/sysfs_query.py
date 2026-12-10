# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Scriptable queries and watch/log mode on top of the sysfs snapshot.

Examples::

    tt-smi --query temp,power,aiclk --format csv
    tt-smi --query index,temp,power --format json --watch 5 --count 12
    tt-smi --watch 30 --output /var/log/tt-telemetry.csv

Every sample comes from ``tt_smi.sysfs_telemetry`` (sysfs/hwmon only), so the
device is never opened and polling does not disturb a running workload.
Standard library only.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import time
from typing import Any, Callable, Dict, List, Optional, TextIO

try:  # package import (tt-smi CLI)
    from tt_smi import sysfs_telemetry
except ImportError:  # loaded by path (tests, standalone scripts)
    import sysfs_telemetry  # type: ignore

Getter = Callable[[Dict[str, Any], Dict[str, Any]], Any]


def _tel(key: str) -> Getter:
    return lambda snap, dev: (dev.get("telemetry") or {}).get(key)


def _info(key: str) -> Getter:
    return lambda snap, dev: (dev.get("board_info") or {}).get(key)


def _lim(key: str) -> Getter:
    return lambda snap, dev: (dev.get("limits") or {}).get(key)


# name -> (description, getter)
FIELDS: Dict[str, tuple] = {
    "timestamp": ("Sample time (ISO 8601, local)", lambda s, d: s.get("time")),
    "index": ("Device index (/dev/tenstorrent/<n>)", _info("dev_id")),
    "bus_id": ("PCI BDF", _info("bus_id")),
    "board_type": ("Board type, e.g. p150a", _info("board_type")),
    "serial": ("Board serial", _info("board_id")),
    "fw_bundle": ("Firmware bundle version", _info("fw_bundle_version")),
    "pcie_link": ("Current PCIe link", _info("pcie_link")),
    "temp": ("ASIC temperature, C", _tel("asic_temperature")),
    "temp_limit": ("Thermal throttle limit, C", _lim("thm_limit_throttle")),
    "power": ("ASIC power, W", _tel("power")),
    "current": ("ASIC current, A", _tel("current")),
    "voltage": ("Core voltage, V", _tel("voltage")),
    "aiclk": ("AI clock, MHz", _tel("aiclk")),
    "axiclk": ("AXI clock, MHz", _tel("axiclk")),
    "arcclk": ("ARC clock, MHz", _tel("arcclk")),
    "fan": ("Fan speed, RPM", _tel("fan_speed")),
    "heartbeat": ("Firmware heartbeat counter", _tel("heartbeat")),
    "therm_trip_count": ("Thermal trip count", _tel("therm_trip_count")),
    "processes": (
        "Number of processes holding the device open",
        lambda s, d: None if d.get("processes") is None else len(d["processes"]),
    ),
}

ALIASES = {
    "temperature": "temp",
    "asic_temperature": "temp",
    "fan_speed": "fan",
    "vcore": "voltage",
    "id": "index",
    "bdf": "bus_id",
    "time": "timestamp",
}

DEFAULT_QUERY = "timestamp,index,temp,power,current,voltage,aiclk,fan"


class QueryError(ValueError):
    pass


def parse_fields(spec: Optional[str]) -> List[str]:
    """Turn ``"temp,power"`` into canonical field names. Raises QueryError."""
    spec = spec or DEFAULT_QUERY
    fields = []
    for raw in spec.split(","):
        name = raw.strip().lower()
        if not name:
            continue
        name = ALIASES.get(name, name)
        if name not in FIELDS:
            raise QueryError(
                f"Unknown query field '{raw.strip()}'. Valid fields: {', '.join(FIELDS)}"
            )
        fields.append(name)
    if not fields:
        raise QueryError("Empty --query field list")
    return fields


def rows(snapshot: Dict[str, Any], fields: List[str]) -> List[Dict[str, Any]]:
    """One row (field -> value) per device."""
    out = []
    for dev in snapshot.get("device_info") or []:
        out.append({f: FIELDS[f][1](snapshot, dev) for f in fields})
    return out


def _csv_value(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def format_csv(row_list: List[Dict[str, Any]], fields: List[str], header: bool) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    if header:
        writer.writerow(fields)
    for r in row_list:
        writer.writerow([_csv_value(r[f]) for f in fields])
    return buf.getvalue()


def format_json_lines(row_list: List[Dict[str, Any]]) -> str:
    """JSON Lines: one object per device per sample (easy to append to a log)."""
    return "".join(json.dumps(r) + "\n" for r in row_list)


def describe_fields() -> str:
    width = max(len(n) for n in FIELDS)
    return "\n".join(f"{n:<{width}}  {desc}" for n, (desc, _) in FIELDS.items())


def run(
    query: Optional[str],
    fmt: str = "csv",
    watch: Optional[float] = None,
    count: Optional[int] = None,
    output: Optional[str] = None,
    header: bool = True,
    snapshot_fn: Callable[[], Dict[str, Any]] = sysfs_telemetry.snapshot,
    sleep_fn: Callable[[float], None] = time.sleep,
    stdout: TextIO = sys.stdout,
) -> int:
    """Print one sample, or sample every ``watch`` seconds (``count`` times or forever)."""
    try:
        fields = parse_fields(query)
    except QueryError as e:
        print(str(e), file=sys.stderr)
        return 2
    if fmt not in ("csv", "json"):
        print(f"Unknown --format '{fmt}' (use csv or json)", file=sys.stderr)
        return 2
    if watch is not None and watch <= 0:
        print("--watch interval must be > 0 seconds", file=sys.stderr)
        return 2

    sink: TextIO = stdout
    if output:
        # Append; only write a CSV header when starting a new/empty file.
        sink = open(output, "a", buffering=1)
        if sink.tell() > 0:
            header = False

    n = 0
    try:
        while True:
            row_list = rows(snapshot_fn(), fields)
            if fmt == "csv":
                sink.write(format_csv(row_list, fields, header and n == 0))
            elif watch is None and not output:
                sink.write(json.dumps(row_list, indent=4) + "\n")
            else:
                sink.write(format_json_lines(row_list))
            sink.flush()
            n += 1
            if watch is None or (count is not None and n >= count):
                break
            sleep_fn(watch)
    except KeyboardInterrupt:
        pass
    finally:
        if sink is not stdout:
            sink.close()
    return 0
