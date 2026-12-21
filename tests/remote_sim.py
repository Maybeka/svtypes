"""Shared remote SystemVerilog simulation helper backed by REMOTE_SIM_CONFIG."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import Sequence


REQUIRED_CONFIG_KEYS = (
    "compile_cmd",
    "incdir_flag",
    "output_args",
    "exe_name",
    "run_cmd",
    "compile_error_regex",
)


def load_config() -> dict:
    b64 = os.environ.get("REMOTE_SIM_CONFIG_B64", "")
    if b64:
        raw = base64.b64decode(b64.encode("ascii")).decode("utf-8")
    else:
        config_path = os.environ.get("REMOTE_SIM_CONFIG", "")
        if not config_path:
            raise RuntimeError("REMOTE_SIM_CONFIG (or REMOTE_SIM_CONFIG_B64) is not configured")
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise RuntimeError(f"simulator config file not found: {path}")
        raw = path.read_text(encoding="utf-8")
    config = json.loads(raw)
    missing = [key for key in REQUIRED_CONFIG_KEYS if key not in config]
    if missing:
        raise RuntimeError(f"simulator config missing required keys: {', '.join(missing)}")
    if not config["compile_cmd"] or not config["run_cmd"]:
        raise RuntimeError("simulator config compile_cmd and run_cmd must be non-empty")
    return config


def remote_project_root(config: dict, project: str = "svtypes") -> str:
    shared = str(config.get("shared_root", "")).rstrip("/")
    if not shared:
        raise RuntimeError("simulator config 'shared_root' is not configured")
    return f"{shared}/{project}"


def compile_shell_command(config: dict, sources: Sequence[str], *, project: str = "svtypes") -> str:
    root = remote_project_root(config, project)
    sv_runtime = f"{root}/svtypes_runtime/sv"
    incdir = str(config["incdir_flag"]).format(dir=sv_runtime)
    exe_name = str(config["exe_name"])
    output_args = [str(arg).format(exe=exe_name) for arg in config["output_args"]]
    parts = [
        *[str(arg) for arg in config["compile_cmd"]],
        incdir,
        f"{sv_runtime}/svtypes_pkg.sv",
        *[str(src) for src in sources],
        *output_args,
    ]
    return shlex.join(parts)


def run_shell_command(config: dict, plusargs: Sequence[str] = ()) -> str:
    exe_name = str(config["exe_name"])
    parts = [str(arg).format(exe=f"./{exe_name}") for arg in config["run_cmd"]]
    parts.extend(str(arg) for arg in plusargs)
    return shlex.join(parts)


def exec_in_dir(
    config: dict,
    remote_dir: str,
    shell_command: str,
    *,
    local_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    tool_bin = str(config["compile_cmd"][0])
    if local_dir is not None and shutil.which(tool_bin) is not None:
        return subprocess.run(
            ["bash", "-lc", shell_command],
            cwd=local_dir,
            capture_output=True,
            text=True,
        )
    host = str(config.get("host", ""))
    if not host:
        raise RuntimeError("simulator config 'host' is not configured for remote execution")
    full_cmd = f"cd {shlex.quote(remote_dir)} && {shell_command}"
    return subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
            host,
            "bash -ilc " + shlex.quote(full_cmd),
        ],
        capture_output=True,
        text=True,
    )


def compile_sv(
    config: dict,
    remote_dir: str,
    sources: Sequence[str],
    *,
    local_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return exec_in_dir(config, remote_dir, compile_shell_command(config, sources), local_dir=local_dir)


def run_sv(
    config: dict,
    remote_dir: str,
    plusargs: Sequence[str] = (),
    *,
    local_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return exec_in_dir(config, remote_dir, run_shell_command(config, plusargs), local_dir=local_dir)


def compile_and_run_sv(
    config: dict,
    remote_dir: str,
    sources: Sequence[str],
    plusargs: Sequence[str] = (),
    *,
    local_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = f"{compile_shell_command(config, sources)} && {run_shell_command(config, plusargs)}"
    return exec_in_dir(config, remote_dir, cmd, local_dir=local_dir)


def run_coverage_adapter(
    config: dict,
    remote_dir: str,
    action: str,
    args: Sequence[str] = (),
    *,
    local_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    script_path_str = str(config.get("coverage_adapter_script", ""))
    if not script_path_str:
        raise RuntimeError("simulator config 'coverage_adapter_script' is not configured")
    script_path = Path(script_path_str).expanduser()
    if not script_path.is_file():
        raise RuntimeError(f"coverage adapter script not found: {script_path}")
    script = script_path.read_text(encoding="utf-8")
    py_cmd = shlex.join(["python3", "-", action, *(str(a) for a in args)])
    tool_bin = str(config["compile_cmd"][0])
    if local_dir is not None and shutil.which(tool_bin) is not None:
        return subprocess.run(
            ["bash", "-lc", py_cmd],
            input=script,
            cwd=local_dir,
            capture_output=True,
            text=True,
        )
    host = str(config.get("host", ""))
    if not host:
        raise RuntimeError("simulator config 'host' is not configured for remote execution")
    full_cmd = f"cd {shlex.quote(remote_dir)} && {py_cmd}"
    return subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
            host,
            "bash -ilc " + shlex.quote(full_cmd),
        ],
        input=script,
        capture_output=True,
        text=True,
    )
