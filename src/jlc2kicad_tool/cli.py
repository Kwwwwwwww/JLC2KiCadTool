"""Python direct EPRO2 conversion, inspection, and stock KiCad diagnostics."""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from . import __version__
from .settings import configure_environment, default_kicad_cli


def conversion_options(parser):
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--no-verify", action="store_true", help="跳过原生回读和 DRC")
    verification.add_argument("--drc-before-save", action="store_true", help="额外保留重铺后、保存前的完整 DRC 审计")
    parser.add_argument("--discard-work", action="store_true", help="清理临时文件，保留最终验收报告和失败现场")
    parser.add_argument("--native-threads", type=int, choices=(1, 2, 4), default=1, help="原生验收线程数，默认 1")
    parser.add_argument("--native-cache", help="可选的原生 DRC 证据缓存目录")
    parser.add_argument("--no-3d", action="store_true", help="跳过装配 STEP 和模型绑定")
    parser.add_argument("--schematic-only", action="store_true", help="只转换原理图")
    parser.add_argument("--shadow-rule-ir", action="store_true", help="同时写出 PCB 规则的 Shadow IR 溯源数据")


def build_parser():
    parser = argparse.ArgumentParser(prog="JLC2KiCad", description="嘉立创专业版 .epro2 → KiCad 10（Python 直写）")
    parser.add_argument("--version", action="version", version=f"JLC2KiCadTool {__version__}")
    parser.add_argument("--kicad-cli", help="原版 KiCad 10.0.6 的 kicad-cli.exe 路径")
    sub = parser.add_subparsers(dest="command", required=True)
    convert = sub.add_parser("convert", help="转换单个 .epro2 中的全部或指定设计")
    convert.add_argument("source", help="单文件 .epro2")
    convert.add_argument("-o", "--output", required=True, help="新的或空的输出目录")
    convert.add_argument("--design", help="BOARD 序号、名称或 UUID；仅原理图模式下选择 SCH")
    convert.add_argument("--step", help="所选 BOARD 对应的装配 STEP 文件")
    conversion_options(convert)
    batch = sub.add_parser("batch", help="逐个转换直接子目录中的工程")
    batch.add_argument("folder", help="每个直接子目录含一个 .epro2，可选装配 STEP 放在同目录或 3D/ 内")
    batch.add_argument("-o", "--output", help="批量输出目录")
    conversion_options(batch)
    inspect = sub.add_parser("inspect", help="列出全部 BOARD、SCH、页及关联诊断")
    inspect.add_argument("source")
    sub.add_parser("doctor", help="检查基础转换、原版 KiCad 及可选 STEP 后端")
    return parser


def _doctor(cli):
    from .native.precision import COMMIT, VERSION
    core = {"available": True, "modules": {}}
    for name in ("sexpdata", "shapely", "numpy", "gerbonara"):
        try:
            package = importlib.import_module(name)
            core["modules"][name] = getattr(package, "__version__", "installed")
        except Exception as error:
            core["available"] = False
            core["modules"][name] = {"error": str(error)}
    kicad = {"available": False, "path": str(cli), "required_version": VERSION, "required_commit": COMMIT}
    try:
        from .native.backend import run_analysis_kicad
        if not cli.is_file():
            raise FileNotFoundError(str(cli))
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            version = run_analysis_kicad(cli, ["version"], work, work / "runtime", 120)
            commit = run_analysis_kicad(cli, ["version", "--format", "commit"], work, work / "runtime", 120)
        kicad.update(version=version.stdout.strip(), commit=commit.stdout.strip(),
                     available=not (version.exit_code or commit.exit_code)
                     and version.stdout.strip() == VERSION and commit.stdout.strip() == COMMIT)
    except Exception as error:
        kicad["error"] = str(error)
    try:
        importlib.import_module(".conversion.models3d.cad_adapter", __package__)
        step = {"available": True, "backend": "Open CASCADE"}
    except Exception as error:
        step = {"available": False, "error": str(error)}
    report = {"tool_version": __version__, "python": sys.version.split()[0], "core": core, "kicad": kicad, "step": step}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if core["available"] and kicad["available"] else 2


def _batch(args, cli, options):
    from .pipeline.epro2_direct import convert_direct
    from .project.project_files import reserve_summary, save_json
    folder = Path(args.folder).resolve()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    root = Path(args.output).resolve() if args.output else folder.parent / "转换结果" / ("batch_" + stamp)
    if folder == root or (root.is_relative_to(folder) and root.parent != folder):
        print("输出请放在输入根目录之外，或使用单独的直接子目录", file=sys.stderr)
        return 2
    try:
        if root.parent == folder and root.is_dir() and any(p.suffix.lower() == ".epro2" for p in root.iterdir()):
            print("批量输出目录与输入工程重合", file=sys.stderr)
            return 2
        jobs = sorted((p for p in folder.iterdir() if p.is_dir() and p.resolve() != root),
                      key=lambda p: p.name.casefold())
        if not jobs:
            print(f"未发现工程子目录: {folder}", file=sys.stderr)
            return 2
        try:
            path = reserve_summary(root, "batch-summary.json", empty=False)
        except FileExistsError:
            path = reserve_summary(root, f"batch-summary-{stamp}.json", empty=False)
    except OSError as error:
        print(str(error), file=sys.stderr)
        return 1
    report = {"schema": "jlc2kicad-tool-batch/v2", "status": "RUNNING", "input": str(folder), "jobs": []}
    identity = {}
    for number, job in enumerate(jobs, 1):
        output = root / job.name
        entry = {"directory": str(job), "output": str(output), "status": "FAILED"}
        report["jobs"].append(entry)
        print(f"({number}/{len(jobs)}) {job.name}", flush=True)
        try:
            sources = sorted(p for p in job.iterdir() if p.is_file() and p.suffix.lower() == ".epro2")
            if len(sources) != 1:
                entry["candidates"] = [p.name for p in sources]
                raise ValueError(f"工程子目录应含一个 .epro2，找到 {len(sources)} 个")
            entry["source"] = str(sources[0])
            receipt = {}
            code = convert_direct(sources[0], output, cli, identity=identity, receipt=receipt, **options)
            entry["status"] = "WRITTEN" if code == 0 else "FAILED"
            entry.update(receipt)
        except Exception as error:
            entry["error"] = str(error)
        save_json(path, report)
    count = sum(job["status"] == "WRITTEN" for job in report["jobs"])
    report.update(status="WRITTEN" if count == len(jobs) else "FAILED", written_projects=count, requested_projects=len(jobs))
    save_json(path, report)
    print(str(path))
    return int(count != len(jobs))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("convert", "inspect") and Path(args.source).suffix.lower() != ".epro2":
        parser.error("仅支持 .epro2；请从源软件导出 .epro2")
    cli = Path(args.kicad_cli).resolve() if args.kicad_cli else default_kicad_cli()
    configure_environment(cli)
    if args.command == "inspect":
        from .source.epro2 import read_epro2
        from .source.epro2_design import DesignCatalog
        try:
            snapshot = read_epro2(Path(args.source), effective=True)
            catalog = DesignCatalog(snapshot)
            report = {"source": str(snapshot.path), "source_sha256": snapshot.sha256, "source_format": "epro2",
                      "boards": catalog.boards, "schematics": catalog.schematics,
                      "diagnostics": [*snapshot.diagnostics, *catalog.diagnostics]}
        except (OSError, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "doctor":
        return _doctor(cli)
    if args.schematic_only and args.drc_before_save:
        parser.error("--drc-before-save 需要启用 PCB 转换")
    if args.schematic_only and args.shadow_rule_ir:
        parser.error("--shadow-rule-ir 需要启用 PCB 转换")
    options = dict(verify=not args.no_verify, keep_work=not args.discard_work, native_threads=args.native_threads,
                   native_cache=args.native_cache, import_3d=not args.no_3d, schematic_only=args.schematic_only,
                   drc_before_save=args.drc_before_save)
    if args.shadow_rule_ir:
        options["shadow_rule_ir"] = True
    if args.command == "batch":
        return _batch(args, cli, options)
    if args.step and (args.no_3d or args.schematic_only):
        parser.error("--step 需要启用 PCB 和 3D 转换")
    from .pipeline.epro2_direct import convert_direct
    return convert_direct(args.source, args.output, cli, selection=args.design, step=args.step, **options)


if __name__ == "__main__":
    raise SystemExit(main())
