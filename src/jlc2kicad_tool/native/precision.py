"""Version-pinned, project-local numerical profile; never changes design rules."""
from __future__ import annotations

import json
from pathlib import Path
from .execution import configure, threads

VERSION = "10.0.6"
COMMIT = "caf7377e9cb6fa1535ec3596dcb8c99bf44a996e"
MANIFEST = "kicad-precision.json"
FILES = (MANIFEST, "kicad-precision.ps1", "打开PCB_高精度.cmd", "检查DRC_高精度.cmd", "高精度入口说明.txt")
PROFILE = {"schema": 1, "version": VERSION, "commit": COMMIT, "simplification_nm": 10}


def read_profile(project: Path) -> dict | None:
    path = Path(project) / MANIFEST
    if not path.exists():
        return None
    profile = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(profile, dict) or set(profile)-{'maximum_threads'} != {*PROFILE, "runtime_bin_hint"}
            or any(type(profile.get(k)) is not type(v) or profile[k] != v for k, v in PROFILE.items())
            or not isinstance(profile["runtime_bin_hint"], str)):
        raise ValueError(f"Unsupported KiCad precision profile: {path}")
    threads(profile.get('maximum_threads',1))
    if not (Path(project) / "project.kicad_pcb").is_file():
        raise ValueError(f"Precision profile has no project.kicad_pcb: {project}")
    return profile


def prepare_profile(runtime: Path, *, maximum_threads=1) -> Path:
    """Use a separate child directory so a later ordinary project stays ordinary."""
    local = Path(runtime) / "precision-10nm"
    advanced = local / "kicad-config" / "10.0" / "kicad_advanced"
    advanced.parent.mkdir(parents=True, exist_ok=True)
    configure(local,maximum_threads)
    advanced.write_text(f"MaximumThreads={maximum_threads}\nTriangulateSimplificationLevel=10\n", encoding="utf-8")
    return local


def write_launcher(project: Path, cli: Path | None = None, *, maximum_threads=1) -> None:
    project = Path(project)
    profile = {**PROFILE, "runtime_bin_hint": str(Path(cli).resolve().parent) if cli else ""}
    if threads(maximum_threads)!=1:profile['maximum_threads']=maximum_threads
    (project / MANIFEST).write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # A BOM keeps the standalone script readable by Windows PowerShell 5.1.
    template = Path(__file__).with_name("precision_launcher.ps1").read_text(encoding="utf-8-sig")
    (project / "kicad-precision.ps1").write_text(template, encoding="utf-8-sig")
    for filename, mode in ((FILES[2], "Open"), (FILES[3], "Check")):
        (project / filename).write_text(
            '@echo off\nsetlocal\n'
            f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0kicad-precision.ps1" -Mode {mode} %*\n'
            'set "result=%errorlevel%"\nif not "%result%"=="0" pause\nexit /b %result%\n', encoding="ascii")
    (project / FILES[4]).write_text(
        "高精度入口使用原版 KiCad 10.0.6，三角化顶点简化距离为 10 nm。\n"
        "双击“打开PCB_高精度.cmd”打开 PCB；从普通工程入口打开不会启用此配置。\n"
        "配置与缓存仅写入工程的 .kicad-precision-runtime，不修改用户全局配置。\n"
        "双击“检查DRC_高精度.cmd”会重铺、保存 PCB 并运行完整 DRC，报告在 precision-drc.json。\n"
        "DRC 报告同时保留板级违规、未连接项和原理图一致性问题，不屏蔽或降低严重度。\n"
        "重铺结果可能随计算精度变化；入口不修改源几何、规则、网络或 DRC 排除项。\n"
        "搬迁工程后若找不到运行库：在命令行运行入口，并传入 -KiCadBin \"KiCad的bin目录\"。\n"
        "版本或 commit 不匹配时停止，不会自动使用其他版本。\n"
        "此入口不代表全部源对象已支持；转换状态与未支持对象请查看原转换报告。\n",
        encoding="utf-8-sig")
