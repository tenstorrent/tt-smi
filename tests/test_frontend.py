# SPDX-FileCopyrightText: © 2026 Tenstorrent Inc.
# SPDX-License-Identifier: Apache-2.0

import os
from types import SimpleNamespace

from tt_smi.frontend import TTSMI


def test_process_table_hides_only_its_own_pid():
    current_pid = os.getpid()
    own_process = {
        "pid": current_pid,
        "user": "tester",
        "cmdline": "tt-smi",
        "device": 0,
    }
    other_process = {**own_process, "pid": current_pid + 1}
    app = SimpleNamespace(
        backend=SimpleNamespace(device_processes=[own_process, other_process]),
        text_theme={key: "" for key in ("yellow_bold", "text_green", "gray")},
    )

    rows = TTSMI.format_process_rows(app)

    assert [row[0].plain for row in rows] == [str(other_process["pid"])]
    assert app.backend.device_processes == [own_process, other_process]

    app.backend.device_processes = [own_process]
    assert TTSMI.format_process_rows(app)[0][0].plain == "No processes found"
