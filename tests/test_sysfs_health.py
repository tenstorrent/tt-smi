# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free tests for tt-smi --processes / --health / --topology."""

import importlib.util
import os
import sys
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
sysfs_health = _load("sysfs_health")

CID = "19343338afc9e78ef3ac602475c67446afdbc1f44f36c8e591f1ce0676a2eaed"


def _write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n")


def _card(root: Path, dev_id: int, bdf: str, root_port: str = "0000:00:01.1", **kw):
    pci = root / "devices" / "pci0000:00" / root_port / bdf
    cls = root / "class" / f"tenstorrent!{dev_id}"
    cls.mkdir(parents=True)
    os.symlink(pci, cls / "device", target_is_directory=True)
    _write(cls / "tt_card_type", "p150a")
    _write(cls / "tt_serial", f"SERIAL{dev_id}")
    _write(cls / "tt_heartbeat", str(kw.get("heartbeat", 100)))
    _write(cls / "tt_therm_trip_count", str(kw.get("trips", 0)))
    _write(pci / "current_link_speed", kw.get("cur_speed", "32.0 GT/s PCIe"))
    _write(pci / "max_link_speed", "32.0 GT/s PCIe")
    _write(pci / "current_link_width", str(kw.get("cur_width", 16)))
    _write(pci / "max_link_width", "16")
    _write(pci / "numa_node", "-1")
    _write(pci / "local_cpulist", "0-15")
    _write(pci / "power_state", "D0")
    _write(
        pci / "aer_dev_correctable",
        f"RxErr {kw.get('rxerr', 0)}\nTOTAL_ERR_COR {kw.get('rxerr', 0)}",
    )
    _write(pci / "aer_dev_nonfatal", "TLP 0\nTOTAL_ERR_NONFATAL 0")
    _write(pci / "aer_dev_fatal", "DLP 0\nTOTAL_ERR_FATAL 0")
    return cls


def test_container_id_formats(tmp_path):
    for pid, cg in [
        (1, f"0::/system.slice/docker-{CID}.scope"),
        (2, f"12:pids:/docker/{CID}"),
        (3, f"0::/kubepods/burstable/pod1/cri-containerd-{CID}.scope"),
        (4, "0::/user.slice/user-1000.slice/session-2.scope"),
    ]:
        _write(tmp_path / str(pid) / "cgroup", cg)
    assert sysfs_health.container_id(1, str(tmp_path)) == CID[:12]
    assert sysfs_health.container_id(2, str(tmp_path)) == CID[:12]
    assert sysfs_health.container_id(3, str(tmp_path)) == CID[:12]
    assert sysfs_health.container_id(4, str(tmp_path)) is None
    assert sysfs_health.container_id(5, str(tmp_path)) is None


def test_processes_from_fds_and_driver_list(tmp_path):
    proc = tmp_path / "proc"
    # pid 100: two fds on device 0 (readable fd table), in a container
    fd = proc / "100" / "fd"
    fd.mkdir(parents=True)
    os.symlink("/dev/tenstorrent/0", fd / "5")
    os.symlink("/dev/tenstorrent/0", fd / "6")
    os.symlink("/dev/null", fd / "0")
    (proc / "100" / "cmdline").write_bytes(b"python\0-m\0vllm\0")
    _write(proc / "100" / "cgroup", f"0::/system.slice/docker-{CID}.scope")
    # pid 200: only known from the driver's list (fd table unreadable)
    (proc / "200").mkdir()
    _write(proc / "200" / "comm", "tt-smi")
    drv = tmp_path / "drv"
    _write(drv / "0" / "pids", "100\n100\n200")
    _write(drv / "1" / "pids", "")
    out = sysfs_health.processes(proc_root=str(proc), driver_proc_dir=str(drv))
    assert [(p["pid"], p["device"], p["open_fds"]) for p in out] == [
        (100, 0, 2),
        (200, 0, None),
    ]
    assert out[0]["container"] == CID[:12]
    assert out[0]["cmdline"] == "python -m vllm"
    assert out[1]["cmdline"] == "tt-smi"
    assert out[1]["container"] is None


def test_health_ok(tmp_path):
    _card(tmp_path, 0, "0000:01:00.0")
    h = sysfs_health.health(class_dir=str(tmp_path / "class"), heartbeat_interval=0)
    assert len(h) == 1
    dev = h[0]
    assert dev["healthy"] is True and dev["issues"] == []
    assert dev["pcie"]["downtrained"] is False
    assert dev["aer_totals"] == {"correctable": 0, "nonfatal": 0, "fatal": 0}
    assert dev["bus_id"] == "0000:01:00.0"


def test_health_flags_problems(tmp_path):
    cls = _card(
        tmp_path,
        0,
        "0000:01:00.0",
        cur_speed="16.0 GT/s PCIe",
        cur_width=8,
        rxerr=3,
        trips=1,
    )
    # heartbeat frozen across the wait
    h = sysfs_health.health(
        class_dir=str(tmp_path / "class"), heartbeat_interval=1, sleep_fn=lambda s: None
    )
    dev = h[0]
    assert dev["healthy"] is False
    assert dev["pcie"]["downtrained"] is True
    assert dev["heartbeat_advancing"] is False
    text = " | ".join(dev["issues"])
    assert "PCIe link below max" in text
    assert "3 correctable AER errors" in text
    assert "1 thermal trips" in text
    assert "heartbeat not advancing" in text


def test_health_heartbeat_advancing(tmp_path):
    cls = _card(tmp_path, 0, "0000:01:00.0")

    def bump(_):
        _write(cls / "tt_heartbeat", "999")

    h = sysfs_health.health(
        class_dir=str(tmp_path / "class"), heartbeat_interval=1, sleep_fn=bump
    )
    assert h[0]["heartbeat_advancing"] is True
    assert h[0]["healthy"] is True


def test_topology_groups_by_root_port(tmp_path):
    _card(tmp_path, 0, "0000:01:00.0", root_port="0000:00:01.1")
    _card(tmp_path, 1, "0000:02:00.0", root_port="0000:00:01.2")
    _card(tmp_path, 2, "0000:03:00.0", root_port="0000:00:01.2")
    t = sysfs_health.topology(class_dir=str(tmp_path / "class"))
    assert t["card_count"] == 3
    assert t["by_root_port"] == {"0000:00:01.1": [0], "0000:00:01.2": [1, 2]}
    c0 = t["cards"][0]
    assert c0["bus_id"] == "0000:01:00.0"
    assert c0["upstream_path"] == ["0000:00:01.1"]
    assert c0["numa_node"] == -1
    assert c0["pcie_link"] == "32.0 GT/s PCIe x16"
