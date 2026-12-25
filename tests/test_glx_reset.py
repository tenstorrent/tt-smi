# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the chip recount in tt-smi -glx_reset (sysfs and ioctls faked, no hardware)."""

import os
import shutil

import pytest

from tt_smi import reset

# BH Galaxy: tray 1 = bus 0x0X, tray 2 = 0x4X, tray 3 = 0xcX, tray 4 = 0x8X.
GALAXY_BDFS = [
    f"0000:{base + i:02x}:00.0"
    for base in (0x00, 0x40, 0x80, 0xC0)
    for i in range(1, 9)
]
# PCI_COMMAND (config bytes 4-5): bit 6 is tt-kmd's reset marker, set by USER_RESET.
CMD_CLEAR = b"\x00\x00"
CMD_MARKER = b"\x40\x00"


def add_chip(sysfs, index, bdf):
    dev = sysfs / "devices" / bdf
    (dev / "tenstorrent" / f"tenstorrent!{index}").mkdir(parents=True)
    (dev / "vendor").write_text("0x1e52\n")
    (dev / "device").write_text("0xb140\n")
    (dev / "config").write_bytes(b"\x52\x1e\x40\xb1" + CMD_CLEAR)
    os.symlink(sysfs / "drivers" / "tenstorrent", dev / "driver")


def set_marker(galaxy, bdfs, on):
    for bdf in bdfs:
        (galaxy / "devices" / bdf / "config").write_bytes(
            b"\x52\x1e\x40\xb1" + (CMD_MARKER if on else CMD_CLEAR)
        )


class FakeDevice:
    """Chip whose Ethernet ports are all up, unless ports[chip] says otherwise."""

    ports = {}  # chip: (port, its status, or an exception for the whole chip)

    @classmethod
    def create(cls, index):
        device = cls()
        device.port, device.status = cls.ports.get(index, (0, 1))
        if isinstance(device.status, Exception):
            raise device.status
        return device

    def noc_read32(self, x, y, addr):
        assert (y, addr) == (25, 0x7CC04) and 20 <= x <= 29
        return self.status if x - 20 == self.port else 1


@pytest.fixture
def fake_galaxy(tmp_path, monkeypatch):
    """Fake sysfs with 32 chips (device nodes 0-31) and every hardware step stubbed out."""
    (tmp_path / "drivers" / "tenstorrent").mkdir(parents=True)
    (tmp_path / "dev").mkdir()
    for index, bdf in enumerate(GALAXY_BDFS):
        add_chip(tmp_path, index, bdf)
        (tmp_path / "dev" / str(index)).touch()
    monkeypatch.setattr(reset, "SYSFS_PCI", str(tmp_path))
    monkeypatch.setattr(reset, "DEV_TENSTORRENT", str(tmp_path / "dev"))
    monkeypatch.setattr(reset, "pci_scan", lambda: list(range(32)))
    monkeypatch.setattr(reset, "run_galaxy_ipmi_reset", lambda *a: None)
    monkeypatch.setattr(reset, "should_use_secondary_bus_reset", lambda g: False)
    monkeypatch.setattr(reset, "GLX_RECOUNT_TIMEOUT_S", 0)
    monkeypatch.setattr(reset, "GLX_LAST_RECOUNT_TIMEOUT_S", 0)
    monkeypatch.setattr(reset, "GLX_RESCAN_TIMEOUT_S", 0)
    monkeypatch.setattr(reset, "GLX_ARC_TIMEOUT_S", 0.05)
    monkeypatch.setattr(reset, "_rescan_pci", lambda: None)
    monkeypatch.setattr(reset, "TTDevice", FakeDevice)
    monkeypatch.setattr(FakeDevice, "ports", {})
    ioctls = []
    monkeypatch.setattr(
        reset,
        "parallel_reset_device_ioctl",
        lambda ids, flag: ioctls.append((flag, list(ids))) or [],
    )
    monkeypatch.setattr(
        reset.time, "sleep", lambda s: pytest.fail("fixed sleep in the reset")
    )
    return tmp_path, ioctls


def beat_function(galaxy, bdfs):
    """Give these chips a tt_heartbeat file; each call of the result moves them all."""
    paths = [
        galaxy / f"devices/{bdf}/tenstorrent/tenstorrent!{GALAXY_BDFS.index(bdf)}"
        for bdf in bdfs
    ]
    count = iter(range(10**6))

    def beat(*_):
        n = str(next(count))
        for path in paths:
            (path / "tt_heartbeat").write_text(n)

    beat()
    return beat


def run_reset():
    with pytest.raises(SystemExit) as exc:
        reset.glx_6u_trays_reset(reinit=False, print_status=False)
    return exc.value.code


@pytest.fixture
def galaxy(fake_galaxy):
    return fake_galaxy[0]


@pytest.fixture
def post_reset_ids(fake_galaxy):
    """POST_RESET calls so far, one list of device nodes per call."""
    ioctls = fake_galaxy[1]
    return lambda: [
        ids for flag, ids in ioctls if flag == reset.IoctlResetFlags.POST_RESET
    ]


def test_all_chips_back_posts_reset_once_each(post_reset_ids):
    assert run_reset() == 0
    assert post_reset_ids() == [list(range(32))]


def test_post_reset_waits_until_every_chip_cleared_its_reset_marker(
    galaxy, post_reset_ids, monkeypatch
):
    set_marker(galaxy, GALAXY_BDFS, True)
    monkeypatch.setattr(reset, "GLX_RECOUNT_TIMEOUT_S", 120)
    seen = []

    def clear_some_more(seconds):
        seen.append(seconds)
        set_marker(galaxy, GALAXY_BDFS[: 8 * len(seen)], False)

    monkeypatch.setattr(reset.time, "sleep", clear_some_more)
    assert run_reset() == 0
    assert seen == [1, 1, 1, 1]
    assert post_reset_ids() == [list(range(32))]


def test_chip_lost_by_the_first_reset_is_brought_back_by_the_second(
    galaxy, post_reset_ids, monkeypatch, capsys
):
    config = galaxy / "devices" / "0000:42:00.0" / "config"
    alive = config.read_bytes()
    resets = []

    def ipmi_reset(*args):
        resets.append(args)
        config.write_bytes(b"\xff" * 6 if len(resets) == 1 else alive)

    monkeypatch.setattr(reset, "run_galaxy_ipmi_reset", ipmi_reset)
    assert run_reset() == 0
    assert len(resets) == 2
    assert post_reset_ids() == [[i for i in range(32) if i != 9], list(range(32))]
    out = capsys.readouterr().out
    assert "0000:42:00.0 (tray 2)" in out
    assert "Resetting again (try 2 of 3)" in out


def test_failed_post_reset_is_reset_again_and_fails_after_the_last_try(
    fake_galaxy, monkeypatch
):
    calls = []

    def ioctl(ids, flag):
        calls.append(flag)
        return [9] if flag == reset.IoctlResetFlags.POST_RESET else []

    monkeypatch.setattr(reset, "parallel_reset_device_ioctl", ioctl)
    assert run_reset() == 1
    assert calls.count(reset.IoctlResetFlags.POST_RESET) == reset.GLX_RESET_TRIES


@pytest.mark.parametrize("answers_after_reset, code", [(2, 0), (99, 1)])
def test_silent_arc_is_reset_again(
    galaxy, monkeypatch, capsys, answers_after_reset, code
):
    silent = beat_function(galaxy, ["0000:c3:00.0"])
    others = beat_function(galaxy, [b for b in GALAXY_BDFS if b != "0000:c3:00.0"])
    resets = []
    monkeypatch.setattr(reset, "run_galaxy_ipmi_reset", lambda: resets.append(1))
    monkeypatch.setattr(
        reset.time,
        "sleep",
        lambda s: others() or len(resets) >= answers_after_reset and silent(),
    )
    assert run_reset() == code
    assert len(resets) == min(answers_after_reset, reset.GLX_RESET_TRIES)
    out = capsys.readouterr().out
    assert "chip 0000:c3:00.0 (tray 3) ARC does not answer" in out


def test_chip_that_never_returns_is_named_by_bdf_and_tray(
    galaxy, post_reset_ids, capsys
):
    (galaxy / "devices" / "0000:47:00.0" / "config").write_bytes(b"\xff\xff\xff\xff")
    assert run_reset() == reset.GLX_EXIT_CHIPS_MISSING
    out = capsys.readouterr().out
    assert "0000:47:00.0 (tray 2)" in out
    assert "Only 31/32 chips back." in out
    assert post_reset_ids() == [[i for i in range(32) if i != 14]] * 3


def test_chip_that_never_clears_the_reset_marker_is_named(
    galaxy, post_reset_ids, capsys
):
    set_marker(galaxy, ["0000:47:00.0"], True)
    assert run_reset() == reset.GLX_EXIT_CHIPS_MISSING
    assert "0000:47:00.0 (tray 2)" in capsys.readouterr().out
    assert 14 not in post_reset_ids()[0]


def test_chip_without_its_device_file_yet_is_not_sent_post_reset(
    galaxy, post_reset_ids, capsys
):
    (galaxy / "dev" / "14").unlink()
    assert run_reset() == reset.GLX_EXIT_CHIPS_MISSING
    assert "0000:47:00.0 (tray 2)" in capsys.readouterr().out
    assert 14 not in post_reset_ids()[0]


def test_missing_tray_names_all_its_chips(galaxy, post_reset_ids, capsys):
    tray_3 = [b for b in GALAXY_BDFS if int(b[5:7], 16) & 0xF0 == 0xC0]
    for bdf in tray_3:
        (galaxy / "devices" / bdf / "driver").unlink()
    assert run_reset() == reset.GLX_EXIT_CHIPS_MISSING
    out = capsys.readouterr().out
    assert all(f"{bdf} (tray 3)" in out for bdf in tray_3)
    assert "Only 24/32 chips back." in out
    assert len(post_reset_ids()[0]) == 24


def test_chip_off_the_bus_is_found_by_a_rescan_before_the_reset(
    galaxy, post_reset_ids, monkeypatch
):
    shutil.rmtree(galaxy / "devices" / "0000:86:00.0")
    index = GALAXY_BDFS.index("0000:86:00.0")
    monkeypatch.setattr(
        reset, "_rescan_pci", lambda: add_chip(galaxy, index, "0000:86:00.0")
    )
    assert run_reset() == 0
    assert post_reset_ids() == [list(range(32))]


def test_chip_already_off_the_bus_before_the_reset_is_named(
    galaxy, post_reset_ids, capsys
):
    shutil.rmtree(galaxy / "devices" / "0000:86:00.0")
    assert run_reset() == reset.GLX_EXIT_CHIPS_MISSING
    out = capsys.readouterr().out
    assert "0000:86:00.0 (tray 4)" in out
    assert "Only 31/32 chips back." in out
    assert len(post_reset_ids()[0]) == 31


def test_chip_without_heartbeat_file_is_silent_when_others_have_one(
    galaxy, monkeypatch, capsys
):
    monkeypatch.setattr(reset.time, "sleep", beat_function(galaxy, GALAXY_BDFS[:31]))
    assert run_reset() == 1
    out = capsys.readouterr().out
    assert f"chip {GALAXY_BDFS[31]} (tray 3) ARC does not answer" in out
    assert out.count("ARC does not answer") == reset.GLX_RESET_TRIES


def test_ioctl_on_a_vanished_chip_counts_as_failed(monkeypatch):
    def ioctl(interface_id, flag):
        if interface_id == 3:
            raise OSError(19, "No such device")
        return True

    monkeypatch.setattr(reset, "reset_device_ioctl", ioctl)
    assert reset.parallel_reset_device_ioctl([1, 2, 3], 0) == [3]


def test_wormhole_keeps_the_30_s_wait_and_skips_the_arc_check(galaxy, monkeypatch):
    for bdf in GALAXY_BDFS:
        (galaxy / "devices" / bdf / "device").write_text("0x401e\n")
    beat_function(galaxy, GALAXY_BDFS)
    slept = []
    monkeypatch.setattr(reset.time, "sleep", slept.append)
    assert run_reset() == 0
    assert slept == [30]


def test_wormhole_with_every_chip_off_the_bus_before_the_reset(galaxy, monkeypatch):
    for bdf in GALAXY_BDFS:
        (galaxy / "devices" / bdf / "device").write_text("0x401e\n")
    (galaxy / "devices").rename(galaxy / "off")
    (galaxy / "devices").mkdir()

    def rescan():
        (galaxy / "devices").rmdir()
        (galaxy / "off").rename(galaxy / "devices")

    monkeypatch.setattr(reset, "_rescan_pci", rescan)
    slept = []
    monkeypatch.setattr(reset.time, "sleep", slept.append)
    assert run_reset() == 0
    assert slept == [30]


def test_chips_back_at_other_addresses_are_not_missing(galaxy, monkeypatch):
    FakeDevice.ports[31] = 8, 2  # a cable port without a partner
    resets = []

    def ipmi_reset():
        resets.append(1)
        old = galaxy / "devices" / GALAXY_BDFS[31]
        if old.exists():
            shutil.rmtree(old)
            add_chip(galaxy, 31, "0000:c9:00.0")

    monkeypatch.setattr(reset, "run_galaxy_ipmi_reset", ipmi_reset)
    assert run_reset() == 0
    assert len(resets) == 1


@pytest.mark.parametrize(
    "port, before, after, code, resets_done",
    [
        # Port 5 goes to a chip in the box: must be up, else reset again
        (5, 1, [0, 0, 1], 0, 1),
        (5, 1, [0, 2], 1, 3),
        (5, 2, [0, 2], 1, 3),  # a link that was already dead is still a fault
        (5, 3, [0, 3], 1, 3),
        (5, RuntimeError("hung"), [0, 1], 0, 1),
        (5, 1, [RuntimeError("hung")], 1, 3),
        # Port 8 goes to a cable: must be up only if it was up before
        (8, 1, [0, 0, 1], 0, 1),
        (8, 1, [0, 2], 1, 3),
        (8, 2, [0, 2], 0, 1),  # no partner before
        # Not known to be up before: waits for it, but it is no fault
        (8, 0xFFFFFFFF, [0, 0, 2], 0, 1),
        (8, 0xFFFFFFFF, [0], 0, 1),
        (8, 0, [0], 0, 1),
    ],
)
def test_waits_for_the_ethernet_links(
    galaxy, monkeypatch, capsys, port, before, after, code, resets_done
):
    FakeDevice.ports[9] = port, before
    resets = []
    clock = [0.0]

    def ipmi_reset():
        resets.append(1)
        states = iter(after)
        FakeDevice.ports[9] = port, next(states)

        def sleep(seconds):
            clock[0] += seconds
            FakeDevice.ports[9] = port, next(states, after[-1])

        monkeypatch.setattr(reset.time, "sleep", sleep)

    monkeypatch.setattr(reset.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reset, "run_galaxy_ipmi_reset", ipmi_reset)
    assert run_reset() == code
    assert len(resets) == resets_done
    kind = "cable" if port == 8 else "Ethernet"
    fault = f"chip 0000:42:00.0 (tray 2) has {kind} port(s) ["
    assert (fault in capsys.readouterr().out) == (code == 1)
