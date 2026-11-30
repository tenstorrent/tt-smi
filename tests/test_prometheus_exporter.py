# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free tests for tt-smi --exporter."""

import importlib.util
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parents[1] / "tt_smi"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _PKG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sysfs_telemetry = _load("sysfs_telemetry")
exporter = _load("prometheus_exporter")

SNAP = {
    "device_info": [
        {
            "board_info": {
                "dev_id": 0,
                "bus_id": "0000:01:00.0",
                "board_type": "p150a",
                "board_id": "00000403319280AC",
                "fw_bundle_version": "18.10.0.0",
                "pcie_link": "32.0 GT/s PCIe x16",
            },
            "telemetry": {
                "asic_temperature": 69.99,
                "power": 90.0,
                "aiclk": 1350,
                "heartbeat": 5,
                "fan_speed": None,
            },
            "limits": {"thm_limit_throttle": 90.0},
            "processes": [1, 2],
        }
    ]
}


def test_render_text_format():
    text = exporter.render(SNAP)
    lab = 'device="0",bus_id="0000:01:00.0"'
    assert f"tt_asic_temperature_celsius{{{lab}}} 69.99" in text
    assert f"tt_power_watts{{{lab}}} 90.0" in text
    assert f"tt_aiclk_megahertz{{{lab}}} 1350" in text
    assert f"tt_thermal_throttle_limit_celsius{{{lab}}} 90.0" in text
    assert f"tt_device_processes{{{lab}}} 2" in text
    assert "# TYPE tt_firmware_heartbeat counter" in text
    assert 'board_type="p150a"' in text and 'fw_bundle_version="18.10.0.0"' in text
    assert "tt_devices 1" in text
    # Missing values produce no sample (and no orphan HELP/TYPE)
    assert "tt_fan_rpm" not in text
    assert text.endswith("\n")
    for line in text.splitlines():
        assert line.startswith("#") or " " in line


def test_render_no_devices():
    assert exporter.render({"device_info": []}).strip().endswith("tt_devices 0")


def test_label_escaping():
    snap = {"device_info": [{"board_info": {"dev_id": 0, "board_type": 'a"b\\c'}}]}
    assert 'board_type="a\\"b\\\\c"' in exporter.render(snap)


def test_parse_listen():
    assert exporter.parse_listen("127.0.0.1:9844") == ("127.0.0.1", 9844)
    assert exporter.parse_listen("[::1]:9000") == ("::1", 9000)
    with pytest.raises(ValueError):
        exporter.parse_listen("9844")


def test_http_endpoint():
    server = ThreadingHTTPServer(("127.0.0.1", 0), exporter.make_handler(lambda: SNAP))
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as r:
            assert r.status == 200
            assert r.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            assert "tt_power_watts" in r.read().decode()
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
    finally:
        server.shutdown()
        server.server_close()
