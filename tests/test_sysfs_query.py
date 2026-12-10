# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free tests for tt-smi --query / --watch."""

import importlib.util
import io
import json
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
sysfs_query = _load("sysfs_query")


def _snap(temps=(69.1, 41.0)):
    return {
        "time": "2026-11-30T10:00:00",
        "device_info": [
            {
                "board_info": {
                    "dev_id": i,
                    "bus_id": f"0000:0{i + 1}:00.0",
                    "board_type": "p150a",
                },
                "telemetry": {"asic_temperature": t, "power": 90.0, "aiclk": 1350},
                "limits": {"thm_limit_throttle": 90.0},
                "processes": [123] if i == 0 else [],
            }
            for i, t in enumerate(temps)
        ],
    }


def test_parse_fields_aliases_and_errors():
    assert sysfs_query.parse_fields("temp, POWER,vcore") == ["temp", "power", "voltage"]
    assert sysfs_query.parse_fields(None) == sysfs_query.DEFAULT_QUERY.split(",")
    with pytest.raises(sysfs_query.QueryError):
        sysfs_query.parse_fields("temp,bogus")
    with pytest.raises(sysfs_query.QueryError):
        sysfs_query.parse_fields(" , ")


def test_csv_single_sample():
    out = io.StringIO()
    rc = sysfs_query.run(
        "index,temp,power,aiclk,processes", snapshot_fn=_snap, stdout=out
    )
    assert rc == 0
    assert out.getvalue() == (
        "index,temp,power,aiclk,processes\n" "0,69.1,90,1350,1\n" "1,41,90,1350,0\n"
    )


def test_csv_noheader_and_missing_values():
    out = io.StringIO()
    sysfs_query.run("index,fan", header=False, snapshot_fn=_snap, stdout=out)
    assert out.getvalue() == "0,\n1,\n"


def test_json_single_sample_is_array():
    out = io.StringIO()
    sysfs_query.run("index,temp", fmt="json", snapshot_fn=_snap, stdout=out)
    assert json.loads(out.getvalue()) == [
        {"index": 0, "temp": 69.1},
        {"index": 1, "temp": 41.0},
    ]


def test_watch_count_csv_header_once():
    out, sleeps = io.StringIO(), []
    temps = iter([(60.0,), (61.0,), (62.0,)])
    rc = sysfs_query.run(
        "temp",
        watch=2,
        count=3,
        snapshot_fn=lambda: _snap(next(temps)),
        sleep_fn=sleeps.append,
        stdout=out,
    )
    assert rc == 0
    assert out.getvalue() == "temp\n60\n61\n62\n"
    assert sleeps == [2, 2]


def test_watch_json_lines_to_file_appends(tmp_path):
    log = tmp_path / "tt.jsonl"
    for _ in range(2):
        sysfs_query.run(
            "index,temp",
            fmt="json",
            watch=1,
            count=1,
            output=str(log),
            snapshot_fn=_snap,
            sleep_fn=lambda s: None,
        )
    lines = log.read_text().splitlines()
    assert len(lines) == 4
    assert json.loads(lines[0]) == {"index": 0, "temp": 69.1}


def test_csv_file_header_only_when_new(tmp_path):
    log = tmp_path / "tt.csv"
    for _ in range(2):
        sysfs_query.run("index", output=str(log), snapshot_fn=_snap)
    assert log.read_text() == "index\n0\n1\n0\n1\n"


def test_bad_arguments():
    assert (
        sysfs_query.run("temp", fmt="xml", snapshot_fn=_snap, stdout=io.StringIO()) == 2
    )
    assert (
        sysfs_query.run("temp", watch=0, snapshot_fn=_snap, stdout=io.StringIO()) == 2
    )
    assert sysfs_query.run("nope", snapshot_fn=_snap, stdout=io.StringIO()) == 2


def test_describe_fields_lists_everything():
    text = sysfs_query.describe_fields()
    for name in sysfs_query.FIELDS:
        assert name in text
