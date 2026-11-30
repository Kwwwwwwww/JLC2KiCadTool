"""The files that make up a delivered KiCad project, and how to copy them."""
from __future__ import annotations

import shutil
import json
from tempfile import NamedTemporaryFile
from hashlib import sha256
from pathlib import Path

from ..kicad.kicad_document import nodes, prop, read
from ..native.precision import FILES as PRECISION_FILES


def save_json(path: Path, payload) -> None:
    temporary = NamedTemporaryFile(mode="w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8")
    candidate = Path(temporary.name)
    try:
        with temporary as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            stream.write("\n")
        candidate.replace(path)
    finally:
        candidate.unlink(missing_ok=True)


def reserve_summary(folder, filename, *, empty):
    folder.mkdir(parents=True, exist_ok=True)
    if empty and any(folder.iterdir()):
        raise FileExistsError(f"输出目录必须是新的或空的: {folder}")
    path = folder / filename
    with path.open("x", encoding="utf-8") as stream:
        stream.write('{"status":"RUNNING"}\n')
    return path


def asset_hashes(project: Path) -> dict[str, str]:
    return {name: sha256(path.read_bytes()).hexdigest() for name, path in design_assets(project).items()}

PROJECT_FILES = (
    "project.kicad_pcb", "project.kicad_pro", "project.kicad_dru", "project-easyedapro.kicad_sym",
    "fp-lib-table", "sym-lib-table", "net-rename-map.json", "native-identities-report.json",
    "reference-normalization-report.json", "source-net-audit.json", "source-fill-audit.json",
    "rule-conversion-report.json", "drc-conversion-report.json", "source-npth-audit.json", "preprocess-report.json",
    "source-region-audit.json", "source-fill-angle-plan.json", "source-rules-audit.json",
    "data-modifications.json", *PRECISION_FILES,
    "nl2pcb_no_native_frame.kicad_wks", "open-schematic-no-page-boundary.cmd",
    "schematic-repair-report.json", "binding-report.json", "library-binding-report.json",
)


def schematic_files(folder: Path) -> list[str]:
    schematic = ["project.kicad_sch"]
    for name in schematic:
        doc = folder / name
        if doc.exists():
            for sheet in nodes(read(doc), "sheet"):
                child = prop(sheet, "Sheetfile")
                if child not in schematic:
                    schematic.append(child)
    return schematic


def copy_project(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=False)
    for name in sorted({*PROJECT_FILES, *schematic_files(source)}):
        if (source / name).is_file():
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, target / name)
    for lib in source.glob("*.pretty"):
        shutil.copytree(lib, target / lib.name)
    for name in ('models','.nl2pcb-view'):
        if (source/name).is_dir():shutil.copytree(source/name,target/name)


def design_assets(project: Path) -> dict[str, Path]:
    """KiCad design files compared byte-for-byte for golden and determinism checks."""
    files = [*project.glob("*.kicad_sch"), *project.glob("*.pretty/*.kicad_mod"),
             project / "project-easyedapro.kicad_sym", project / "fp-lib-table", project / "sym-lib-table",
             project / "net-rename-map.json", project / "project.kicad_pcb", project / "project.kicad_pro",
             project / "project.kicad_dru",*project.glob('*.kicad_wks'),*project.glob('models/*')]
    return {f.relative_to(project).as_posix(): f for f in sorted(files) if f.is_file()}
