"""Shared pytest policy for required remote SystemVerilog conformance tests."""

from __future__ import annotations

import shlex
import shutil
import subprocess

import pytest

from tests import remote_sim


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Require the configured conformance target before remote tests run."""
    if item.get_closest_marker("remote_sv") is None:
        return
    try:
        config = remote_sim.load_config()
    except (RuntimeError, ValueError) as error:
        pytest.fail(f"remote SystemVerilog target config invalid: {error}")

    tool_bin = str(config["compile_cmd"][0])
    if shutil.which(tool_bin) is not None:
        return

    host = str(config.get("host", ""))
    shared_root = str(config.get("shared_root", ""))
    if not host or not shared_root:
        pytest.fail("remote SystemVerilog target host/shared_root is not configured")

    probe = f"command -v {shlex.quote(tool_bin)} >/dev/null"
    adapter = subprocess.run(
        [
            "ssh",
            "-o", "ConnectTimeout=5",
            "-o", "BatchMode=yes",
            host,
            "bash -ilc " + shlex.quote(probe),
        ],
        capture_output=True,
        text=True,
    )
    if adapter.returncode == 0:
        return
    if adapter.returncode == 255:
        detail = adapter.stderr.strip().splitlines()
        pytest.fail(
            f"remote SystemVerilog target {host} connection failed: "
            f"{detail[-1] if detail else 'SSH failed'}"
        )
    pytest.fail(f"remote SystemVerilog simulator {tool_bin!r} is not available")
