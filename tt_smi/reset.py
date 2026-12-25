# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""
Reset-related functions for tt-smi: PCI board reset, galaxy 6U tray reset, and helpers.

Device-selection parsing for ``-r`` / ``--reset`` lives in
:mod:`tt_smi.device_input`; this module focuses on the reset mechanism itself.
"""

import glob
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List

from tt_tools_common.ui_common.themes import CMD_LINE_COLOR
from tt_tools_common.reset_common.wh_reset import WHChipReset
from tt_tools_common.reset_common.bh_reset import BHChipReset
from tt_smi.utils import (
    discover,
    get_dev_id_from_bdf,
    get_driver_version,
    is_driver_version_at_least,
    IoctlResetFlags,
    reset_device_ioctl,
)
from tt_smi import constants
from tt_smi.constants import get_default_discovery_options
from tt_smi.device_input import SmiDeviceInput, SmiDeviceTargetKind
from pyluwen import (
    PciChip,
    pci_scan,
)
from tt_umd import (
    WarmReset,
    PCIDevice,
    TTDevice,
)
from tt_tools_common.utils_common.tools_utils import (
    detect_chips_with_callback,
)

MINIMUM_DRIVER_VERSION_GALAXY_SECONDARY_BUS_RESET = "2.7.0"
# BMC v0.05.22 adds op_mode 0x3: UBB reset without RST_RETIMER_PERST_N.
# op_mode 0x0 is the legacy command that also asserts RST_RETIMER_PERST_N.
MINIMUM_BMC_VERSION_NO_RETIMER_RESET = "0.05.22"
GLX_IPMI_OP_MODE_WITH_RETIMER = "0x0"
GLX_IPMI_OP_MODE_NO_RETIMER = "0x3"
GLX_EXPECTED_CHIPS = 32
GLX_EXIT_CHIPS_MISSING = 4
GLX_RESET_TRIES = 3
# Chips are back within seconds of the reset. A chip still missing after 15 s gets
# another reset; the last try waits longer before the reset is called failed.
GLX_RECOUNT_TIMEOUT_S = 15
GLX_LAST_RECOUNT_TIMEOUT_S = 120
GLX_WORMHOLE_WAIT_S = 30  # Wormhole firmware boots slower: up to 90 s on a Galaxy
GLX_RESCAN_TIMEOUT_S = 5
GLX_ARC_TIMEOUT_S = 3  # a running ARC moves its heartbeat about 10 times a second
# Links are up about 5 s after the chips; a port without a partner trains for 40-60 s.
GLX_LINKS_TIMEOUT_S = 60
# The Ethernet cores a Blackhole Galaxy uses (translated NOC coordinates; 2 more per chip
# are not connected) and tt-umd's eth_status_t.port_status
ETH_CORES = [(x, 25) for x in range(20, 30)]
ETH_PORT_STATUS_ADDR = 0x7CC04
ETH_TRAINING, ETH_UP = 0, 1  # 2 = training failed, 3 = not connected
# Ports of a Blackhole Galaxy tray that go to a cable connector, by ASIC (1-8, the last
# digit of the PCI bus). The other ports are wired to a chip in the same box.
# From UBB_BLACKHOLE in tt-metal's tools/scaleout/board/board.cpp.
GLX_CABLE_PORTS = {
    1: (0, 1, 2, 3, 8, 9),
    2: (0, 1, 8, 9),
    3: (0, 1, 8, 9),
    4: (0, 1, 8, 9),
    5: (2, 3, 8, 9),
    6: (8, 9),
    7: (8, 9),
    8: (8, 9),
}
GLX_ANY_CABLE_PORT = (0, 1, 2, 3, 8, 9)  # chip at an unexpected bus address
SYSFS_PCI = "/sys/bus/pci"
DEV_TENSTORRENT = "/dev/tenstorrent"


def _ipmi_output_is_param_out_of_range(output: str) -> bool:
    text = output.lower()
    return "rsp=0xc9" in text or "parameter out of range" in text


def _galaxy_ipmi_cmd(
    ubb_num: str, dev_num: str, op_mode: str, reset_time: str
) -> List[str]:
    return [
        "sudo",
        "ipmitool",
        "raw",
        "0x30",
        "0x8B",
        ubb_num,
        dev_num,
        op_mode,
        reset_time,
    ]


def _run_ipmitool(cmd: List[str]) -> subprocess.CompletedProcess:
    print(f"Executing command: {' '.join(cmd)}")
    try:
        return subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise RuntimeError(
            "Failed to execute ipmitool. Ensure ipmitool is installed and sudo is available."
        ) from e


def _ipmi_failure_detail(result: subprocess.CompletedProcess) -> str:
    if result.returncode == 0:
        return ""
    return f"{result.stdout}{result.stderr}".strip() or f"exit code {result.returncode}"


def run_galaxy_ipmi_reset(
    ubb_num: str = "0xF",
    dev_num: str = "0xFF",
    op_mode: str = GLX_IPMI_OP_MODE_NO_RETIMER,
    reset_time: str = "0xF",
) -> None:
    """
    Issue the Galaxy UBB IPMI reset, preferring no-retimer op_mode 0x3.

    BMC firmware v0.05.22 or later accepts 0x3. Older BMCs reject it with
    IPMI completion code 0xc9 (Parameter out of range) and do not reset.
    On any 0x3 failure, print a warning and fall back to legacy op_mode 0x0
    so the tray reset still goes through.
    """
    result = _run_ipmitool(
        _galaxy_ipmi_cmd(ubb_num, dev_num, op_mode, reset_time)
    )
    failure = _ipmi_failure_detail(result)
    if not failure:
        return

    # Already on the legacy command (or a caller overrode op_mode): do not recurse.
    if op_mode == GLX_IPMI_OP_MODE_WITH_RETIMER:
        raise RuntimeError(f"IPMI command failed: {failure}")

    if _ipmi_output_is_param_out_of_range(failure):
        print(
            f"{CMD_LINE_COLOR.YELLOW}WARNING! "
            f"This Galaxy is on BMC < v{MINIMUM_BMC_VERSION_NO_RETIMER_RESET}, "
            "so reset without PCIe retimer (op_mode 0x3) is not supported. "
            f"Upgrade BMC firmware to v{MINIMUM_BMC_VERSION_NO_RETIMER_RESET} or later to enable it.{CMD_LINE_COLOR.ENDC}\n"
            f"{CMD_LINE_COLOR.BLUE}Falling back to legacy retimer reset (op_mode {GLX_IPMI_OP_MODE_WITH_RETIMER})...{CMD_LINE_COLOR.ENDC}"
        )
    else:
        print(
            f"{CMD_LINE_COLOR.YELLOW}WARNING!{CMD_LINE_COLOR.ENDC} "
            f"Galaxy no-retimer IPMI reset (op_mode {GLX_IPMI_OP_MODE_NO_RETIMER}) failed:\n"
            f"{failure}\n"
            f"{CMD_LINE_COLOR.BLUE}Falling back to legacy retimer reset (op_mode {GLX_IPMI_OP_MODE_WITH_RETIMER})...{CMD_LINE_COLOR.ENDC}"
        )

    fallback = _run_ipmitool(
        _galaxy_ipmi_cmd(
            ubb_num, dev_num, GLX_IPMI_OP_MODE_WITH_RETIMER, reset_time
        )
    )
    fallback_failure = _ipmi_failure_detail(fallback)
    if fallback_failure:
        raise RuntimeError(f"IPMI command failed: {fallback_failure}")


def should_use_secondary_bus_reset(is_galaxy: bool) -> bool:
    """
    Whether to issue secondary bus reset (RESET_PCIE_LINK IOCTL) before ASIC reset.

    Non-Galaxy systems always use secondary bus reset. Galaxy systems use it only
    when KMD is >= 2.7.0.
    """
    if not is_galaxy:
        return True
    driver_version = get_driver_version()
    if driver_version is None:
        return False
    return is_driver_version_at_least(
        driver_version, MINIMUM_DRIVER_VERSION_GALAXY_SECONDARY_BUS_RESET
    )


def parallel_reset_device_ioctl(device_ids: List[int], flag: int) -> List[int]:
    """
    Issue reset ioctl on each device in parallel.

    Returns interface IDs where the ioctl did not complete successfully.
    """
    if not device_ids:
        return []

    def ioctl_one(interface_id: int) -> tuple[int, bool]:
        try:
            return interface_id, reset_device_ioctl(interface_id, flag)
        except OSError:  # the chip dropped off the bus
            return interface_id, False

    failed: List[int] = []
    with ThreadPoolExecutor(max_workers=len(device_ids)) as pool:
        for interface_id, ok in pool.map(ioctl_one, device_ids):
            if not ok:
                failed.append(interface_id)
    return failed


# Keep this function for now, but it's not used anywhere in the codebase.
# It is the check that is used in Funtest for Galaxy systems and we might need to reference it later.
def check_wh_galaxy_eth_link_status(devices):
    """
    Check the WH Galaxy Ethernet link status.
    Returns True if the link is up, False otherwise.
    """
    noc_id = 0
    DEBUG_BUF_ADDR = 0x12c0  # For eth fw 5.0.0 and above
    eth_locations_noc_0 = [
        (9, 0), (1, 0), (8, 0), (2, 0), (7, 0), (3, 0), (6, 0), (4, 0),
        (9, 6), (1, 6), (8, 6), (2, 6), (7, 6), (3, 6), (6, 6), (4, 6),
    ]
    LINK_INACTIVE_FAIL_DUMMY_PACKET = 10
    if len(devices) != 32:
        print(
            CMD_LINE_COLOR.RED,
            f"Error: Expected 32 devices for WH Galaxy Ethernet link status check, seeing {len(devices)}, please try reset again or cold boot the system.",
            CMD_LINE_COLOR.ENDC,
        )
        sys.exit(1)

    link_errors = {}
    for i, device in enumerate(devices):
        for eth in range(16):
            eth_x, eth_y = eth_locations_noc_0[eth]
            link_error = device.noc_read32(noc_id, eth_x, eth_y, DEBUG_BUF_ADDR + 0x4 * 96)
            if link_error == LINK_INACTIVE_FAIL_DUMMY_PACKET:
                link_errors[i] = eth

    if link_errors:
        for board_idx, eth in link_errors.items():
            print(
                CMD_LINE_COLOR.RED,
                f"Board {board_idx} has link error on eth port {eth}",
                CMD_LINE_COLOR.ENDC,
            )
        raise Exception("WH Galaxy Ethernet link errors detected!")

def umd_pci_warm_reset(
    reset_input: SmiDeviceInput,
):
    """
    Reset the PCI devices using UMD warm reset.
    """
    chips = PCIDevice.enumerate_devices_info()
    # check if any of the chips are galaxy
    is_galaxy = False
    for info in chips.values():
        if info.subsystem_id in {0x35, 0x47, 0x202}:
            is_galaxy = True
            break
    if is_galaxy:
        print(
            CMD_LINE_COLOR.YELLOW,
            "CPLD FW v1.16 or higher is required to use tt-smi -r on Galaxy systems.",
            "If tt-smi -r fails, please continue to use tt-smi -glx_reset instead and contact your system administrator to request a CPLD update.",
            CMD_LINE_COLOR.ENDC,
        )
    secondary_bus_reset = should_use_secondary_bus_reset(is_galaxy)

    reset_indices = reset_input.value
    if reset_input.type == SmiDeviceTargetKind.ALL:
        reset_indices = list(chips.keys())
        print(f"Resetting all PCI devices: {reset_indices}")
        WarmReset.warm_reset(reset_indices, secondary_bus_reset=secondary_bus_reset)
        return
    if reset_input.type == SmiDeviceTargetKind.UMD_LOGICAL_ID:
        print(f"Resetting UMD logical IDs: {reset_input.value}")
        WarmReset.warm_reset_chip_id(reset_indices, secondary_bus_reset=secondary_bus_reset)
        return
    if reset_input.type == SmiDeviceTargetKind.PCI_BDF:
        print(f"Resetting PCI BDFs: {reset_input.value}")
        WarmReset.warm_reset_pci_bdfs(reset_indices, secondary_bus_reset=secondary_bus_reset)
        return
    if reset_input.type == SmiDeviceTargetKind.DEV_TENSTORRENT_ID:
        print(f"Resetting /dev/tenstorrent IDs: {reset_input.value}")
        WarmReset.warm_reset(reset_indices, secondary_bus_reset=secondary_bus_reset)
        return
    raise ValueError(f"Invalid reset type: {reset_input.type}")

def luwen_pci_reset(
    reset_input: SmiDeviceInput,
):
    """
    Reset the PCI devices using luwen (pyluwen): discover board type per device
    and call WHChipReset or BHChipReset as appropriate.
    """
    if reset_input.type == SmiDeviceTargetKind.ALL:
        reset_indices = pci_scan()
    elif reset_input.type == SmiDeviceTargetKind.UMD_LOGICAL_ID:
        print(
            CMD_LINE_COLOR.RED,
            "UMD ID reset not supported for luwen. Please use tt-smi -r /dev/tenstorrent/<id> or tt-smi -r <PCI BDF> instead.",
            CMD_LINE_COLOR.ENDC,
        )
        sys.exit(1)
    elif reset_input.type == SmiDeviceTargetKind.PCI_BDF:
        print(f"Resetting PCI BDFs: {reset_input.value}")
        reset_indices = [get_dev_id_from_bdf(bdf) for bdf in reset_input.value]
    elif reset_input.type == SmiDeviceTargetKind.DEV_TENSTORRENT_ID:
        print(f"Resetting /dev/tenstorrent IDs: {reset_input.value}")
        reset_indices = list(reset_input.value)
    else:
        raise ValueError(f"Invalid reset type: {reset_input.type}")

    reset_wh_pci_idx: List[int] = []
    reset_bh_pci_idx: List[int] = []
    board_types = set()
    for pci_idx in reset_indices:
        try:
            chip = PciChip(pci_interface=pci_idx)
        except Exception as e:
            print(e, file=sys.stderr)
            print(
                CMD_LINE_COLOR.RED,
                f"Error accessing board at PCI index {pci_idx}! Use -ls to see all devices available to reset",
                CMD_LINE_COLOR.ENDC,
            )
            continue
        try:
            if chip.as_wh():
                reset_wh_pci_idx.append(pci_idx)
                board_types.add(chip.as_wh().pci_board_type())
            elif chip.as_bh():
                reset_bh_pci_idx.append(pci_idx)
                board_types.add(chip.as_bh().pci_board_type())
            else:
                print(
                    CMD_LINE_COLOR.RED,
                    "Unknown chip type detected. Exiting...",
                    CMD_LINE_COLOR.ENDC,
                )
                sys.exit(1)
        finally:
            del chip

    is_galaxy = board_types <= {0x35, 0x47, 0x202}
    if is_galaxy:
        print(
            CMD_LINE_COLOR.YELLOW,
            "CPLD FW v1.16 or higher is required to use tt-smi -r on Galaxy systems.",
            "If tt-smi -r fails, please continue to use tt-smi -glx_reset instead and contact your system administrator to request a CPLD update.",
            CMD_LINE_COLOR.ENDC,
        )

    secondary_bus_reset = should_use_secondary_bus_reset(is_galaxy)
    if reset_wh_pci_idx:
        WHChipReset().full_lds_reset(
            pci_interfaces=reset_wh_pci_idx, secondary_bus_reset=secondary_bus_reset
        )
    if reset_bh_pci_idx:
        BHChipReset().full_lds_reset(
            pci_interfaces=reset_bh_pci_idx, secondary_bus_reset=secondary_bus_reset
        )


def pci_board_reset(
    reset_input: SmiDeviceInput,
    reinit: bool = False,
    print_status: bool = True,
    use_umd: bool = False,
    eth_train_skip: bool = False,
):
    """Given a ``SmiDeviceInput`` ``reset_input``, reset the PCI devices using UMD warm reset or luwen (pyluwen)."""

    if use_umd:
        umd_pci_warm_reset(reset_input)
    else:
        luwen_pci_reset(reset_input)

    if reinit:
        print(
            CMD_LINE_COLOR.PURPLE,
            "Re-initializing boards after reset....",
            CMD_LINE_COLOR.ENDC,
        )
        try:
            if use_umd:
                options = get_default_discovery_options()
                if eth_train_skip:
                    options.discover_remote_devices = False
                    options.wait_on_ethernet_link_training = False
                discover(options)
            else:
                os.environ["RUST_BACKTRACE"] = "full"
                detect_chips_with_callback(print_status=print_status, ignore_ethernet=eth_train_skip)
        except Exception as e:
            print(
                CMD_LINE_COLOR.RED,
                f"Error when re-initializing chips!\n {e}",
                CMD_LINE_COLOR.ENDC,
            )
            sys.exit(1)


def _glx_chips() -> tuple:
    """Tenstorrent chips in sysfs: ({BDF: PCI device id} of every chip listed,
    {BDF: /dev/tenstorrent index} of the chips that are back). A chip is back when its
    config space answers (not all ones), the driver is bound, it has a device node and
    PCI_COMMAND bit 6 is clear: tt-kmd's USER_RESET sets that bit as the reset marker
    and POST_RESET fails while it is still set."""
    known, present = {}, {}
    for path in glob.glob(os.path.join(SYSFS_PCI, "devices", "*")):
        bdf = os.path.basename(path)
        try:
            with open(os.path.join(path, "vendor")) as f:
                if f.read().strip() != "0x1e52":
                    continue
            with open(os.path.join(path, "device")) as f:
                known[bdf] = f.read().strip()
            with open(os.path.join(path, "config"), "rb") as f:
                config = f.read(6)
            if (
                config[:2] != b"\x52\x1e"
                or int.from_bytes(config[4:6], "little") & 0x40
            ):
                continue
            driver = os.readlink(os.path.join(path, "driver"))
            nodes = glob.glob(os.path.join(path, "tenstorrent", "tenstorrent!*"))
            if os.path.basename(driver) == "tenstorrent" and nodes:
                index = int(os.path.basename(nodes[0]).split("!")[1])
                # udev creates the device file a moment after the sysfs entry
                if os.path.exists(os.path.join(DEV_TENSTORRENT, str(index))):
                    present[bdf] = index
        except (OSError, ValueError):
            continue
    return known, present


def _wait_for_glx_chips(timeout_s: int) -> tuple:
    """Recount every second until GLX_EXPECTED_CHIPS are back, or timeout_s passes.
    Returns what _glx_chips returns."""
    deadline = time.monotonic() + timeout_s
    shown = None
    while True:
        known, present = _glx_chips()
        if len(present) != shown:
            shown = len(present)
            print(f"Recount after reset: {shown}/{GLX_EXPECTED_CHIPS} chips present")
        if shown >= GLX_EXPECTED_CHIPS or time.monotonic() >= deadline:
            return known, present
        time.sleep(1)


def _glx_silent_arcs(present: dict) -> List[str]:
    """BDFs of the chips whose ARC does not answer: tt-kmd's tt_heartbeat cannot be read
    or stands still. Not checked when no chip has that file (older tt-kmd)."""

    def heartbeat(bdf):
        path = f"{SYSFS_PCI}/devices/{bdf}/tenstorrent/tenstorrent!{present[bdf]}/tt_heartbeat"
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return "unreadable" if os.path.exists(path) else None

    first = {bdf: heartbeat(bdf) for bdf in present}
    silent = list(present) if any(first.values()) else []
    deadline = time.monotonic() + GLX_ARC_TIMEOUT_S
    while silent and time.monotonic() < deadline:
        time.sleep(0.1)
        silent = [b for b in silent if heartbeat(b) in (first[b], "unreadable", None)]
    return sorted(silent)


def _glx_eth_ports(present: dict) -> dict:
    """{(BDF, port): port status} of every Ethernet port that can be read (Blackhole)."""
    ports = {}
    for bdf, index in present.items():
        try:
            device = TTDevice.create(index)
            for port, (x, y) in enumerate(ETH_CORES):
                status = device.noc_read32(x, y, ETH_PORT_STATUS_ADDR)
                if status <= 3:
                    ports[bdf, port] = status
        except Exception:  # not readable: left out
            continue
    return ports


def _wait_for_glx_links(present: dict, before: dict) -> tuple:
    """Wait until every port to a chip in this box is up, and every cable port that was up
    before the reset. Returns the ports still down: ({BDF: [in-box ports]}, {BDF: [cable
    ports]}). A cable port that was training or not readable before is waited for too, but
    is no failure: it may have no partner.
    """
    print("Waiting for the Ethernet links...")
    deadline = time.monotonic() + GLX_LINKS_TIMEOUT_S
    while True:
        now = _glx_eth_ports(present)
        in_box, cables, unsure = {}, {}, {}
        for bdf in sorted(present):
            cable_ports = GLX_CABLE_PORTS.get(
                int(bdf.split(":")[1], 16) & 0xF, GLX_ANY_CABLE_PORT
            )
            for port in range(len(ETH_CORES)):
                old = before.get((bdf, port), ETH_TRAINING)
                new = now.get((bdf, port), ETH_TRAINING)
                if new == ETH_UP:
                    continue
                if port not in cable_ports:
                    in_box.setdefault(bdf, []).append(port)
                elif old == ETH_UP:
                    cables.setdefault(bdf, []).append(port)
                elif old == new == ETH_TRAINING:
                    unsure.setdefault(bdf, []).append(port)
        if not (in_box or cables or unsure) or time.monotonic() >= deadline:
            up_now = list(now.values()).count(ETH_UP)
            up_before = list(before.values()).count(ETH_UP)
            print(f"Ethernet ports up: {up_now} (before the reset: {up_before})")
            if unsure:
                print(
                    f"Cable ports still training, not known to be up before: {unsure}"
                )
            unread = sorted(set(present) - {bdf for bdf, _ in before})
            if unread:
                print(
                    f"Cable links not checked, not readable before the reset: {unread}"
                )
            return in_box, cables
        time.sleep(0.5)


def _rescan_pci() -> None:
    """Let the kernel look for chips that are off the bus: a reset alone does not add them back."""
    subprocess.run(
        ["sudo", "tee", f"{SYSFS_PCI}/rescan"],
        input="1",
        capture_output=True,
        text=True,
    )


def _glx_reset_once(
    use_umd: bool, known_before: dict, ports_before: dict, timeout_s: int
) -> int:
    """One Galaxy reset, steps 1-6 of glx_6u_trays_reset. Returns the exit code: 0 when all
    chips are back, took POST_RESET, their ARCs answer and their links are up. Names the
    chips at fault."""
    if len(_glx_chips()[0]) < GLX_EXPECTED_CHIPS:
        print("Chips are off the PCIe bus, rescanning it before the reset...")
        _rescan_pci()
        _wait_for_glx_chips(GLX_RESCAN_TIMEOUT_S)

    if use_umd:
        device_ids = list(PCIDevice.enumerate_devices())
    else:
        device_ids = pci_scan()

    if should_use_secondary_bus_reset(True):
        print(
            CMD_LINE_COLOR.BLUE,
            f"Issuing RESET_PCIE_LINK on {len(device_ids)} devices before IPMI reset...",
            CMD_LINE_COLOR.ENDC,
        )
        for interface_id in parallel_reset_device_ioctl(
            device_ids, IoctlResetFlags.RESET_PCIE_LINK
        ):
            print(
                CMD_LINE_COLOR.YELLOW,
                f"Warning: Secondary bus reset not completed for device /dev/tenstorrent/{interface_id}. Continuing...",
                CMD_LINE_COLOR.ENDC,
            )

    print(
        CMD_LINE_COLOR.BLUE,
        f"Issuing USER_RESET on {len(device_ids)} devices before IPMI reset...",
        CMD_LINE_COLOR.ENDC,
    )
    for interface_id in parallel_reset_device_ioctl(
        device_ids, IoctlResetFlags.USER_RESET
    ):
        print(
            CMD_LINE_COLOR.YELLOW,
            f"Warning: USER_RESET did not complete for device /dev/tenstorrent/{interface_id}. Continuing...",
            CMD_LINE_COLOR.ENDC,
        )

    # IPMI reset without PCIe retimer (BMC v0.05.22+). Do not fall back to
    # op_mode 0x0 — that asserts RST_RETIMER_PERST_N and can drop NVMe.
    run_galaxy_ipmi_reset()
    wormhole = "0x401e" in {**known_before, **_glx_chips()[0]}.values()
    if wormhole:
        time.sleep(GLX_WORMHOLE_WAIT_S)
        timeout_s = GLX_LAST_RECOUNT_TIMEOUT_S
    known, present = _wait_for_glx_chips(timeout_s)
    wormhole = wormhole or "0x401e" in known.values()

    # Issue POST_RESET ioctl on the devices that came back
    print(
        CMD_LINE_COLOR.BLUE,
        f"Issuing POST_RESET on {len(present)} devices after IPMI reset...",
        CMD_LINE_COLOR.ENDC,
    )
    post_reset_failed = parallel_reset_device_ioctl(
        sorted(present.values()), IoctlResetFlags.POST_RESET
    )
    for interface_id in post_reset_failed:
        print(
            CMD_LINE_COLOR.RED,
            f"Error: POST_RESET failed for device /dev/tenstorrent/{interface_id}.",
            CMD_LINE_COLOR.ENDC,
        )
    faults, cables = {}, {}
    if not wormhole:
        faults = dict.fromkeys(_glx_silent_arcs(present), "ARC does not answer")

    ubb_bus_ids = constants.WH_UBB_BUS_IDS if wormhole else constants.BH_UBB_BUS_IDS
    if len(present) < GLX_EXPECTED_CHIPS:
        known.update(known_before)
        if not wormhole:
            # A chip already off the bus before the reset is in neither list: derive
            # it from the tray layout, 8 chips per tray at bus base + 1..8. Blackhole
            # only: the Wormhole Galaxy's chip addresses are not assumed.
            domain = next(iter(known), "0000:").split(":")[0]
            for base in ubb_bus_ids.values():
                for i in range(1, 9):
                    known.setdefault(f"{domain}:{base + i:02x}:00.0", "")
        for bdf in sorted(set(known) - set(present)):
            faults[bdf] = "did not come back (or kept its reset marker)"
    elif not (wormhole or faults or post_reset_failed):
        in_box, cables = _wait_for_glx_links(present, ports_before)
        for bdf, ports in in_box.items():
            faults[bdf] = f"has Ethernet port(s) {ports} down"
    lines = list(faults.items())
    for bdf, ports in cables.items():
        lines.append(
            (bdf, f"has cable port(s) {ports} down (check the cable and its other end)")
        )
    for bdf, fault in lines:
        tray_bus = int(bdf.split(":")[1], 16) & 0xF0
        tray = next((t for t, base in ubb_bus_ids.items() if base == tray_bus), "?")
        print(
            CMD_LINE_COLOR.RED,
            f"Error: chip {bdf} (tray {tray}) {fault} after reset.",
            CMD_LINE_COLOR.ENDC,
        )
    if len(present) < GLX_EXPECTED_CHIPS:
        print(
            CMD_LINE_COLOR.RED,
            f"Only {len(present)}/{GLX_EXPECTED_CHIPS} chips back.",
            CMD_LINE_COLOR.ENDC,
        )
        return GLX_EXIT_CHIPS_MISSING
    return int(bool(post_reset_failed or lines))


def glx_6u_trays_reset(
    reinit: bool = True,
    ubb_num: str = "0xF",
    dev_num: str = "0xFF",
    op_mode: str = GLX_IPMI_OP_MODE_NO_RETIMER,
    reset_time: str = "0xF",
    print_status: bool = True,
    use_umd: bool = False,
):
    """
    Reset the ASICs on the galaxy systems with the following steps:
    1. Perform USER_RESET ioctl on all chips, after a PCI rescan if any is off the bus
    2. Reset the trays with IPMI (op_mode 0x3, no PCIe retimer)
    3. Recount every second until all 32 chips are back
       (config answers, driver bound, reset marker cleared)
    4. Perform POST_RESET ioctl on the chips that are back
    5. Check that every chip's ARC heartbeat moves
    6. Wait up to GLX_LINKS_TIMEOUT_S until every Ethernet link inside the box is up,
       and every cable link that was up before the reset
       (Wormhole: wait 30 s before step 3 and skip steps 5 and 6)
    7. If anything failed, start again, up to GLX_RESET_TRIES times
    8. Reinit all chips
    Exits GLX_EXIT_CHIPS_MISSING (4) naming each chip not back, by BDF and tray, when
    the last try still left one missing.

    Args:
        reinit: Whether to reinitialize the chips after reset.
        ubb_num: The UBB number to reset. 0x0~0xF (bit map)
        dev_num: The device number to reset. 0x0~0xFF(bit map)
        op_mode: IPMI operation mode. 0x3 = reset without PCIe retimer (BMC v0.05.22+).
        reset_time: The reset time to use. resolution 10ms (ex. 0xF => 15 => 150ms)
        print_status: Whether to print out animations while detecting chips.
        use_umd: Whether to enumerate/reinit with UMD or pyluwen.
    """
    # First, check if we're trying to do anything other than a full reset
    if (
        ubb_num != "0xF"
        or dev_num != "0xFF"
        or op_mode != GLX_IPMI_OP_MODE_NO_RETIMER
        or reset_time != "0xF"
    ):
        print(
            CMD_LINE_COLOR.RED,
            "Error: Galaxy 6U IPMI reset only supports full Galaxy reset ",
            f"(ubb_num=0xF, dev_num=0xFF, op_mode={GLX_IPMI_OP_MODE_NO_RETIMER}, reset_time=0xF)",
            CMD_LINE_COLOR.ENDC,
        )
        sys.exit(1)
    print(
        CMD_LINE_COLOR.PURPLE,
        "Resetting WH Galaxy trays with reset command...",
        CMD_LINE_COLOR.ENDC,
    )

    known_before, present = _glx_chips()
    wormhole = "0x401e" in known_before.values()
    ports_before = {} if wormhole else _glx_eth_ports(present)
    for attempt in range(1, GLX_RESET_TRIES + 1):
        last = attempt == GLX_RESET_TRIES
        code = _glx_reset_once(
            use_umd,
            known_before,
            ports_before,
            GLX_LAST_RECOUNT_TIMEOUT_S if last else GLX_RECOUNT_TIMEOUT_S,
        )
        if code == 0:
            break
        if last:
            sys.exit(code)
        print(
            CMD_LINE_COLOR.YELLOW,
            f"Resetting again (try {attempt + 1} of {GLX_RESET_TRIES})...",
            CMD_LINE_COLOR.ENDC,
        )

    print(
        CMD_LINE_COLOR.PURPLE,
        "Re-initializing boards after reset....",
        CMD_LINE_COLOR.ENDC,
    )
    if not reinit:
        print(
            CMD_LINE_COLOR.GREEN,
            "Exiting after galaxy reset without re-initializing chips.",
            CMD_LINE_COLOR.ENDC,
        )
        sys.exit(0)
    try:
        if use_umd:
            options = get_default_discovery_options()
            options.discover_remote_devices = False
            options.wait_on_ethernet_link_training = False
            _, devices = discover(options)
            chip_count = len(devices)
        else:
            os.environ["RUST_BACKTRACE"] = "full"
            chips = detect_chips_with_callback(
                local_only=True, ignore_ethernet=True, print_status=print_status
            )
            chip_count = len(chips)
    except Exception as e:
        print(
            CMD_LINE_COLOR.RED,
            f"Error when re-initializing chips!\n {e}",
            CMD_LINE_COLOR.ENDC,
        )
        sys.exit(1)

    print(
        CMD_LINE_COLOR.GREEN,
        f"Re-initialized {chip_count} boards after reset. Exiting...",
        CMD_LINE_COLOR.ENDC,
    )
    sys.exit(0)
