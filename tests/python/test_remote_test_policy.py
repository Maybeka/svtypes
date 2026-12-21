"""Remote conformance failures must report connection problems accurately."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests import conftest


class RemoteItem:
    def get_closest_marker(self, name):
        return name == "remote_sv"


def _write_config(tmp_path: Path, *, tool: str = "nonexistent_sim_tool") -> Path:
    cfg = tmp_path / "remote-sim.json"
    cfg.write_text(
        json.dumps(
            {
                "host": "test-host",
                "shared_root": "/test",
                "compile_cmd": [tool, "-sverilog"],
                "incdir_flag": "+incdir+{dir}",
                "output_args": ["-o", "{exe}"],
                "exe_name": "sim_exec",
                "run_cmd": ["{exe}"],
                "compile_error_regex": "Error",
            }
        ),
        encoding="utf-8",
    )
    return cfg


def test_remote_connection_failure_is_reported_and_not_cached(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path)
    monkeypatch.setenv("REMOTE_SIM_CONFIG", str(cfg))
    monkeypatch.delenv("REMOTE_SIM_CONFIG_B64", raising=False)
    results = iter(
        (
            SimpleNamespace(returncode=255, stderr="Network is down\n"),
            SimpleNamespace(returncode=0, stderr=""),
        )
    )
    monkeypatch.setattr(conftest.subprocess, "run", lambda *args, **kwargs: next(results))
    with pytest.raises(pytest.fail.Exception, match="connection failed: Network is down"):
        conftest.pytest_runtest_setup(RemoteItem())
    conftest.pytest_runtest_setup(RemoteItem())


def test_remote_simulator_probe_reports_missing_simulator(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path)
    monkeypatch.setenv("REMOTE_SIM_CONFIG", str(cfg))
    monkeypatch.delenv("REMOTE_SIM_CONFIG_B64", raising=False)
    monkeypatch.setattr(
        conftest.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr=""),
    )
    with pytest.raises(pytest.fail.Exception, match="is not available"):
        conftest.pytest_runtest_setup(RemoteItem())


def test_remote_simulator_probe_checks_configured_executable(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path, tool="my_sim_bin")
    monkeypatch.setenv("REMOTE_SIM_CONFIG", str(cfg))
    monkeypatch.delenv("REMOTE_SIM_CONFIG_B64", raising=False)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(conftest.subprocess, "run", run)
    conftest.pytest_runtest_setup(RemoteItem())
    assert len(commands) == 1 and "my_sim_bin" in commands[0][-1]
