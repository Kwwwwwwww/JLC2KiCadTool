"""Stock KiCad process isolation and diagnostics; no native source importer."""
from __future__ import annotations
from dataclasses import asdict, dataclass
import os
from pathlib import Path
from typing import Any
from .process_runner import run_process
from .drc_timing import profile_environment, parse_timing
from .execution import read as read_execution
from ..settings import runtime_root

RUNTIME_ROOT = runtime_root()
PORTABLE_RUNTIME_CLI = RUNTIME_ROOT / "bin" / "kicad-cli.exe"

class BackendError(RuntimeError):
    """Raised when the real KiCad backend cannot complete an operation."""


@dataclass
class CommandResult:
    args: list[str]
    exit_code: int
    stdout: str
    stderr: str
    metrics: dict[str, Any] | None = None
    evidence_cache: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        result=asdict(self)
        if self.metrics is None:result.pop('metrics')
        if self.evidence_cache is None:result.pop('evidence_cache')
        return result


def resolve_kicad_cli(explicit: str | None = None) -> Path:
    candidate = Path(explicit).expanduser() if explicit else PORTABLE_RUNTIME_CLI
    if candidate.is_file():
        return candidate.resolve()
    raise BackendError(f"找不到指定的 KiCad 10.0.6 kicad-cli: {candidate}")


def resolve_erc_cli(import_executable: Path) -> Path:
    if import_executable.is_file():
        return import_executable.resolve()
    raise BackendError(f"导入使用的 kicad-cli 不存在，无法运行 ERC: {import_executable}")


def _local_environment(runtime_root: Path, executable: Path) -> dict[str, str]:
    runtime_root.mkdir(parents=True, exist_ok=True)
    roaming = runtime_root / "AppData" / "Roaming"
    local = runtime_root / "AppData" / "Local"
    config = runtime_root / "kicad-config"
    cache = runtime_root / "kicad-cache"
    home = runtime_root / "home"
    documents = runtime_root / "Documents"
    templates = runtime_root / "user-templates"
    xdg_data = runtime_root / "xdg-data"
    xdg_cache = runtime_root / "xdg-cache"
    for directory in (roaming, local, config, cache, home, documents, templates, xdg_data, xdg_cache):
        directory.mkdir(parents=True, exist_ok=True)
    # 10.0.6 ADVANCED_CFG reads this versioned file before KICAD_SINGLETON
    # starts the worker pool. Keep the setting in this conversion's profile.
    advanced = config / "10.0" / "kicad_advanced"
    advanced.parent.mkdir(exist_ok=True)
    previous = advanced.read_text(encoding="utf-8-sig") if advanced.is_file() else ""
    settings = [line for line in previous.splitlines()
                if line.partition("=")[0].strip() != "MaximumThreads"]
    maximum_threads=read_execution(runtime_root)['maximum_threads']
    content = "\n".join([*settings, f"MaximumThreads={maximum_threads}", ""])
    if content != previous:
        advanced.write_text(content, encoding="utf-8")

    env = os.environ.copy()
    # An installed-layout runtime must find its own modules and DLLs, never
    # a different KiCad build or its dependencies from the inherited PATH.
    env.pop("KICAD_RUN_FROM_BUILD_DIR", None)
    env.pop("KICAD_ERC_CLI", None)
    system_root = env.get("SystemRoot") or env.get("WINDIR")
    system_paths = [str(Path(system_root) / "System32"), system_root] if system_root else []
    path_value = os.pathsep.join([str(executable.parent), *system_paths])
    env.update(
        {
            "APPDATA": str(roaming),
            "LOCALAPPDATA": str(local),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "KICAD_CONFIG_HOME": str(config),
            "KICAD_CACHE_HOME": str(cache),
            "KICAD_DOCUMENTS_HOME": str(documents),
            "KICAD_USER_TEMPLATE_DIR": str(templates),
            "XDG_DATA_HOME": str(xdg_data),
            "XDG_CACHE_HOME": str(xdg_cache),
            "PATH": path_value,
        }
    )
    font_config = executable.parent.parent / "etc" / "fonts" / "fonts.conf"
    if font_config.is_file():
        env["FONTCONFIG_FILE"] = str(font_config)
        env["FONTCONFIG_PATH"] = str(font_config.parent)
    return env


def run_kicad(
    executable: Path,
    arguments: list[str],
    cwd: Path,
    runtime_root: Path,
    timeout: int = 300,
) -> CommandResult:
    environment=_local_environment(runtime_root, executable)
    is_drc=arguments[:2]==['pcb','drc']
    if is_drc:environment=profile_environment(environment)
    completed = run_process(
        [str(executable), *arguments],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        measure=True,
    )
    metrics=getattr(completed,'metrics',None)
    if is_drc and metrics is not None:metrics['drc_timing']=parse_timing(completed.stderr)
    return CommandResult(
        args=[str(executable), *arguments],
        exit_code=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        metrics=metrics,
    )


def run_analysis_kicad(
    executable: Path,
    arguments: list[str],
    cwd: Path,
    runtime_root: Path,
    timeout: int = 300,
) -> CommandResult:
    # The standard PCB acceptance path must enumerate all track violations;
    # early-exit witnesses otherwise depend on native pointer traversal order.
    if arguments[:2] == ['pcb', 'drc'] and '--all-track-errors' not in arguments:
        arguments = [*arguments[:2], '--all-track-errors', *arguments[2:]]
    return run_kicad(executable, arguments, cwd, runtime_root, timeout)
