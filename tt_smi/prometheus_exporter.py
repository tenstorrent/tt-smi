# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Minimal Prometheus exporter for Tenstorrent devices.

    tt-smi --exporter                       # http://127.0.0.1:9844/metrics
    tt-smi --exporter --exporter-listen 0.0.0.0:9844

Each scrape reads ``tt_smi.sysfs_telemetry`` (sysfs/hwmon only), so the
device is never opened and scraping does not disturb a running workload.
Standard library only (http.server); no prometheus_client dependency.
"""

from __future__ import annotations

import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from tt_smi import sysfs_telemetry
except ImportError:  # loaded by path (tests, standalone scripts)
    import sysfs_telemetry  # type: ignore

DEFAULT_LISTEN = "127.0.0.1:9844"

# (metric name, help, type, section, key)
_GAUGES: List[Tuple[str, str, str, str, str]] = [
    (
        "tt_asic_temperature_celsius",
        "ASIC temperature.",
        "gauge",
        "telemetry",
        "asic_temperature",
    ),
    ("tt_power_watts", "ASIC power.", "gauge", "telemetry", "power"),
    ("tt_current_amperes", "ASIC current.", "gauge", "telemetry", "current"),
    ("tt_vcore_volts", "Core voltage.", "gauge", "telemetry", "voltage"),
    ("tt_fan_rpm", "Fan speed.", "gauge", "telemetry", "fan_speed"),
    ("tt_aiclk_megahertz", "AI clock.", "gauge", "telemetry", "aiclk"),
    ("tt_axiclk_megahertz", "AXI clock.", "gauge", "telemetry", "axiclk"),
    ("tt_arcclk_megahertz", "ARC clock.", "gauge", "telemetry", "arcclk"),
    (
        "tt_firmware_heartbeat",
        "Firmware heartbeat counter.",
        "counter",
        "telemetry",
        "heartbeat",
    ),
    (
        "tt_thermal_trips",
        "Thermal trip count.",
        "counter",
        "telemetry",
        "therm_trip_count",
    ),
    (
        "tt_thermal_throttle_limit_celsius",
        "Thermal throttle limit.",
        "gauge",
        "limits",
        "thm_limit_throttle",
    ),
    ("tt_current_limit_amperes", "TDC limit.", "gauge", "limits", "tdc_limit"),
    ("tt_power_limit_watts", "TDP limit.", "gauge", "limits", "tdp_limit"),
    ("tt_vcore_max_volts", "Maximum core voltage.", "gauge", "limits", "vdd_max"),
]


def _escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(d: Dict[str, Any]) -> str:
    return ",".join(f'{k}="{_escape(v)}"' for k, v in d.items() if v is not None)


def _num(v: Any) -> Optional[str]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return repr(float(v)) if isinstance(v, float) else str(v)
    return None


def render(snapshot: Dict[str, Any]) -> str:
    """Render a sysfs snapshot in the Prometheus text exposition format (0.0.4)."""
    devices = snapshot.get("device_info") or []
    lines: List[str] = []

    def base_labels(dev: Dict[str, Any]) -> Dict[str, Any]:
        info = dev.get("board_info") or {}
        return {"device": info.get("dev_id"), "bus_id": info.get("bus_id")}

    lines.append("# HELP tt_device_info Static device information (value is always 1).")
    lines.append("# TYPE tt_device_info gauge")
    for dev in devices:
        info = dev.get("board_info") or {}
        labels = {
            **base_labels(dev),
            "board_type": info.get("board_type"),
            "serial": info.get("board_id"),
            "fw_bundle_version": info.get("fw_bundle_version"),
            "pcie_link": info.get("pcie_link"),
        }
        lines.append(f"tt_device_info{{{_labels(labels)}}} 1")

    for name, help_text, mtype, section, key in _GAUGES:
        samples = []
        for dev in devices:
            value = _num((dev.get(section) or {}).get(key))
            if value is not None:
                samples.append(f"{name}{{{_labels(base_labels(dev))}}} {value}")
        if samples:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {mtype}")
            lines.extend(samples)

    samples = []
    for dev in devices:
        procs = dev.get("processes")
        if procs is not None:
            samples.append(
                f"tt_device_processes{{{_labels(base_labels(dev))}}} {len(procs)}"
            )
    if samples:
        lines.append("# HELP tt_device_processes Processes holding the device open.")
        lines.append("# TYPE tt_device_processes gauge")
        lines.extend(samples)

    lines.append("# HELP tt_devices Number of Tenstorrent devices visible in sysfs.")
    lines.append("# TYPE tt_devices gauge")
    lines.append(f"tt_devices {len(devices)}")
    return "\n".join(lines) + "\n"


def make_handler(snapshot_fn: Callable[[], Dict[str, Any]] = sysfs_telemetry.snapshot):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server API)
            if self.path.split("?", 1)[0] not in ("/metrics", "/"):
                self.send_error(404)
                return
            try:
                body = render(snapshot_fn()).encode()
                status = 200
            except Exception as e:  # never crash the exporter on a bad read
                body = f"# tt-smi exporter error: {_escape(e)}\n".encode()
                status = 500
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):  # keep stdout quiet
            pass

    return Handler


def parse_listen(listen: str) -> Tuple[str, int]:
    host, _, port = listen.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"--exporter-listen must be HOST:PORT, got '{listen}'")
    return host.strip("[]"), int(port)


def serve(listen: str = DEFAULT_LISTEN) -> int:
    try:
        host, port = parse_listen(listen)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((host, port), make_handler())

    def _stop(signum, frame):  # clean exit under systemd/docker (SIGTERM)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    print(f"tt-smi exporter listening on http://{host}:{port}/metrics", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
