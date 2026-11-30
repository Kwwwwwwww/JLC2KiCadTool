"""Independent postprocessor: preserve imported graphics, suppress KiCad's worksheet.

The CLI always creates a separate project copy. It does not invoke or modify the
production converter. Python 3.10+ standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import uuid

WORKSHEET_NAME = "nl2pcb_no_native_frame.kicad_wks"
WORKSHEET_REF = "${KIPRJMOD}/" + WORKSHEET_NAME
WORKSHEET = b'''(kicad_wks
  (version 20231118)
  (generator nl2pcb_schematic_frame)
  (setup
    (textsize 1.5 1.5)
    (linewidth 0.15)
    (textlinewidth 0.15)
    (left_margin 10)
    (right_margin 10)
    (top_margin 10)
    (bottom_margin 10)
  )
)
'''
REPORT_NAME = "native-frame-report.json"


class FrameError(ValueError):
    """An unsupported or conflicting input; no guessed mapping is allowed."""


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise FrameError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def inspect_project(project: Path):
    project = Path(project).resolve()
    if project.suffix.lower() != ".kicad_pro" or not project.is_file():
        raise FrameError("Input must be an existing .kicad_pro file.")
    schematic = project.with_suffix(".kicad_sch")
    if not schematic.is_file():
        raise FrameError(f"Missing matching root schematic: {schematic.name}")
    with schematic.open("r", encoding="utf-8-sig") as stream:
        if not stream.read(256).lstrip().startswith("(kicad_sch"):
            raise FrameError("The matching schematic is not a modern KiCad schematic.")
    try:
        data = json.loads(project.read_text(encoding="utf-8-sig"),
                          object_pairs_hook=unique_object,
                          parse_constant=lambda x: fail(f"Invalid JSON number: {x}"))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise FrameError(f"Invalid project JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FrameError("The project JSON must be an object.")
    settings = data.get("schematic", {})
    if not isinstance(settings, dict):
        raise FrameError("schematic settings must be an object.")
    previous = settings.get("page_layout_descr_file", "")
    if not isinstance(previous, str):
        raise FrameError("schematic.page_layout_descr_file must be a string.")
    if previous not in ("", WORKSHEET_REF):
        raise FrameError(f"Existing custom schematic worksheet is not replaced: {previous}")
    worksheet = project.parent / WORKSHEET_NAME
    if worksheet.exists() and (not worksheet.is_file() or worksheet.read_bytes() != WORKSHEET):
        raise FrameError(f"Worksheet filename conflict: {worksheet}")
    report = project.parent / REPORT_NAME
    if report.exists():
        try:
            old_report = json.loads(report.read_text(encoding="utf-8"))
            owned = isinstance(old_report, dict) and old_report.get("tool") == "nl2pcb_schematic_frame" and old_report.get("schema_version") == 1
        except (OSError, ValueError):
            owned = False
        if not owned:
            raise FrameError(f"Report filename conflict: {report}")
    return project, data, previous


def fail(message):
    raise FrameError(message)


def configure_project(project: Path):
    """Configure a private, inactive output copy; repeat calls are byte-idempotent."""
    project, data, previous = inspect_project(project)
    for lock in (project.parent / ("~" + project.name + ".lck"),
                 project.parent / ("~" + project.with_suffix(".kicad_sch").name + ".lck")):
        if lock.exists():
            raise FrameError(f"Output is open in KiCad: {lock.name}")
    worksheet = project.parent / WORKSHEET_NAME
    created_worksheet = not worksheet.exists()
    if created_worksheet:
        with worksheet.open("xb") as stream:
            stream.write(WORKSHEET)
    if previous == WORKSHEET_REF:
        return created_worksheet
    data.setdefault("schematic", {})["page_layout_descr_file"] = WORKSHEET_REF
    replacement = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary = project.with_name(project.name + ".frame-" + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(replacement)
        os.replace(temporary, project)
    finally:
        if temporary.exists():
            temporary.unlink()
    return True


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def transient(name):
    return name.lower().endswith((".lck", ".kicad_prl"))


def project_files(root):
    """Reject links/junctions rather than copy resources from outside the project."""
    result = []
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(current) / name
            reparse = getattr(path.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if path.is_symlink() or reparse:
                raise FrameError(f"Linked project resources are unsupported: {path}")
        dirs[:] = [name for name in dirs if name not in (".git", ".history", "__pycache__")]
        for name in files:
            if not transient(name):
                result.append((Path(current) / name).relative_to(root))
    return sorted(result)


