# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free tests for the sysfs/hwmon snapshot (tt-smi --sysfs)."""

import builtins
import importlib.util
import json
import os
from pathlib import Path

import pytest

# Load the module by path so these tests need neither UMD nor luwen.
_MODULE_PATH = Path(__file__).resolve().parents[1] / "tt_smi" / "sysfs_telemetry.py"
_spec = importlib.util.spec_from_file_location("sysfs_telemetry", _MODULE_PATH)
sysfs_telemetry = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sysfs_telemetry)


def _write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n")


def _make_blackhole(root: Path, dev_id: int, bdf: str, temp_mc: int = 69119) -> None:
    """Mimic the files tt-kmd 2.x creates for one Blackhole p150a."""
    pci = root / "devices" / "pci0000:00" / bdf
    cls = root / "class" / "tenstorrent" / f"tenstorrent!{dev_id}"
    cls.mkdir(parents=True)
    os.symlink(pci, cls / "device", target_is_directory=True)
    attrs = {
        "tt_aiclk": "1350",
        "tt_axiclk": "960",
        "tt_arcclk": "800",
        "tt_heartbeat": "4766209",
        "tt_therm_trip_count": "0",
        "tt_card_type": "p150a",
        "tt_serial": "00000403319280AC",
        "tt_asic_id": "79103F9C8800883B",
        "tt_fw_bundle_ver": "18.10.0.0",
        "tt_m3app_fw_ver": "0.13.0.0",
    }
    for k, v in attrs.items():
        _write(cls / k, v)
    _write(pci / "current_link_speed", "32.0 GT/s PCIe")
    _write(pci / "current_link_width", "16")
    hw = pci / "hwmon" / f"hwmon{dev_id + 3}"
    hwmon = {
        "name": "blackhole",
        "temp1_input": str(temp_mc),
        "temp1_label": "asic_temp",
        "temp1_max": "90000",
        "in0_input": "856",
        "in0_label": "vcore",
        "in0_max": "900",
        "curr1_input": "123000",
        "curr1_label": "current",
        "curr1_max": "200000",
        "power1_input": "105000000",
        "power1_label": "power",
        "fan1_input": "3178",
        "fan1_label": "fan_rpm",
    }
    for k, v in hwmon.items():
        _write(hw / k, v)


@pytest.fixture
def fake_sys(tmp_path):
    _make_blackhole(tmp_path, 0, "0000:01:00.0")
    _write(tmp_path / "proc" / "0" / "pids", "2657475\n2657475")
    _write(tmp_path / "module" / "version", "2.11.0")
    _write(tmp_path / "module" / "parameters" / "power_policy", "N")
    _write(tmp_path / "module" / "parameters" / "idle_power_down_grace_ms", "5000")
    return tmp_path


def _snap(root: Path) -> dict:
    return sysfs_telemetry.snapshot(
        class_dir=str(root / "class" / "tenstorrent"),
        proc_dir=str(root / "proc"),
        module_dir=str(root / "module"),
    )


def test_snapshot_reads_hwmon_and_sysfs(fake_sys):
    snap = _snap(fake_sys)
    assert snap["source"] == "sysfs"
    assert len(snap["device_info"]) == 1
    dev = snap["device_info"][0]

    tel = dev["telemetry"]
    assert tel["asic_temperature"] == pytest.approx(69.119)
    assert tel["voltage"] == pytest.approx(0.856)
    assert tel["current"] == pytest.approx(123.0)
    assert tel["power"] == pytest.approx(105.0)
    assert tel["fan_speed"] == pytest.approx(3178)
    assert tel["aiclk"] == 1350
    assert tel["axiclk"] == 960
    assert tel["arcclk"] == 800
    assert tel["heartbeat"] == 4766209
    assert tel["therm_trip_count"] == 0

    assert dev["limits"] == {
        "thm_limit_throttle": pytest.approx(90.0),
        "vdd_max": pytest.approx(0.9),
        "tdc_limit": pytest.approx(200.0),
    }

    info = dev["board_info"]
    assert info["bus_id"] == "0000:01:00.0"
    assert info["dev_id"] == 0
    assert info["board_type"] == "p150a"
    assert info["fw_bundle_version"] == "18.10.0.0"
    assert info["pcie_link"] == "32.0 GT/s PCIe x16"

    assert dev["processes"] == [2657475]
    assert snap["driver"] == {
        "version": "2.11.0",
        "parameters": {"power_policy": "N", "idle_power_down_grace_ms": "5000"},
    }
    # Must be JSON serialisable as-is.
    json.dumps(snap)


def test_devices_sorted_numerically(tmp_path):
    for i in (10, 2, 0):
        _make_blackhole(tmp_path, i, f"0000:{i + 1:02x}:00.0", temp_mc=40000 + i * 1000)
    snap = _snap(tmp_path)
    assert [d["board_info"]["dev_id"] for d in snap["device_info"]] == [0, 2, 10]
    assert snap["device_info"][2]["telemetry"]["asic_temperature"] == pytest.approx(
        50.0
    )


def test_missing_hwmon_and_attrs_are_tolerated(tmp_path):
    cls = tmp_path / "class" / "tenstorrent" / "tenstorrent!0"
    cls.mkdir(parents=True)
    _write(cls / "tt_card_type", "p150a")
    _write(cls / "tt_aiclk", "garbage")
    snap = _snap(tmp_path)
    dev = snap["device_info"][0]
    assert dev["board_info"]["board_type"] == "p150a"
    assert dev["telemetry"]["aiclk"] is None
    assert "asic_temperature" not in dev["telemetry"]
    assert dev["hwmon"]["path"] is None
    assert dev["processes"] is None


def test_no_devices(tmp_path):
    snap = _snap(tmp_path)
    assert snap["device_info"] == []


def test_never_opens_device_nodes(fake_sys, monkeypatch):
    """The whole point: reading telemetry must not touch /dev/tenstorrent."""
    real_open = builtins.open
    real_os_open = os.open
    opened = []

    def guarded_open(file, *args, **kwargs):
        opened.append(str(file))
        assert "/dev/tenstorrent" not in str(file)
        return real_open(file, *args, **kwargs)

    def guarded_os_open(path, *args, **kwargs):
        assert "/dev/tenstorrent" not in str(path)
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    _snap(fake_sys)
    assert opened, "expected sysfs reads"
    for path in opened:
        assert path.startswith(str(fake_sys))
