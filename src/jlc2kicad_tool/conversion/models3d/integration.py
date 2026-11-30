"""Stage STEP extraction separately; publish only validated model additions."""
from contextlib import ExitStack
from pathlib import Path
import json
import shutil

from .core import Unsupported
from ...project.project_files import save_json


def select_step(source, explicit=None):
    if explicit is not None:
        path = Path(explicit).resolve()
        if not path.is_file() or path.suffix.lower() not in (".step", ".stp"):
            raise Unsupported("STEP input must be an existing .step/.stp file")
        return path
    source = Path(source)
    directory = source.parent
    candidates = [p for folder in (directory, directory / "3D") if folder.is_dir()
                  for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".step", ".stp")]
    # A shared flat archive has no per-project ownership boundary.
    if any(p != source and p.is_file() and p.suffix.lower() == ".epro2" for p in directory.iterdir()):
        candidates = [p for p in candidates if p.stem.casefold() == source.stem.casefold()]
    if len(candidates) > 1:
        raise Unsupported("Multiple STEP candidates; select the assembly with --step: "
                          + ", ".join(str(p) for p in sorted(candidates)))
    return candidates[0].resolve() if candidates else None


def missing_assembly(design, path):
    from ...source.epro2_design import by_parent, component
    attrs = by_parent(design.pcb)
    unbound = []
    for row in design.pcb.records:
        if row.kind == "COMPONENT":
            inst = component(design, row, attrs[row.identifier])
            reason = "NO_VERIFIED_STEP_MODEL" if inst.attrs.get("3D Model") else "NO_MODEL_IN_SOURCE"
            unbound.append({"source_id": str(row.identifier), "reference": inst.ref, "reason": reason})
    missing = sum(item["reason"] == "NO_VERIFIED_STEP_MODEL" for item in unbound)
    report = {"status": "PARTIAL" if missing else "NO_STEP_INPUT", "reason": "No assembly STEP supplied",
              "unbound": unbound, "summary": {"bound": 0, "unique_models": 0, "step_instances": 0,
              "unbound": len(unbound), "source_components": len(unbound), "missing_declared_models": missing,
              "no_model_in_source": len(unbound) - missing, "rejected_components": 0,
              "rejected_step_instances": 0, "rejected_library_groups": 0}}
    save_json(path, report)
    return report


def publish_models(stage, project, library_report):
    """Publish the verified assets together; restore the base project on any failure."""
    models = project / "models"
    if models.exists():
        raise Unsupported("Refusing to overwrite existing model assets")
    changed = [Path(entry["path"]) for entry in library_report["entries"] if entry["updated"]]
    backup = stage / "original-project-files"
    with ExitStack() as rollback:
        (stage / "models").rename(models)
        rollback.callback(models.rename, stage / "models")
        for name in [*changed, Path("project.kicad_pcb")]:
            original = backup / name
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / name, original)
            (stage / name).replace(project / name)
            rollback.callback(original.replace, project / name)
        (stage / "library-binding-report.json").replace(project / "library-binding-report.json")
        rollback.pop_all()


def apply(design, project, step, work):
    from .bind_step import bind
    from .verify import signature

    board = project / "project.kicad_pcb"
    stage = work / "step3d-staging"
    report = {"integrated": True, "evidence_scope": "Top-side rigid mm assembly with unique verified matches"}
    try:
        stage.mkdir(parents=True, exist_ok=False)
        bind(design, board, step, stage, report)
        library = json.loads((stage / "library-binding-report.json").read_text(encoding="utf-8"))
        # Compare the nine decimals serialized by insert_models before KiCad reopens the board.
        actual = signature(stage, decimals=9)
        for entry in report["bindings"]:
            model = entry["model"]
            transform = tuple(tuple(round(v, 9) for v in model[field]) for field in ("offset", "scale", "rotate"))
            if actual["board"].get(entry["target_uuid"]) != [(model["path"], entry["model_sha256"], transform)]:
                raise Unsupported(f"Staged PCB model differs from binding for {entry['reference']}")
        for entry in library["entries"]:
            if actual["library"].get(Path(entry["path"]).name) != actual["board"][entry["representative_uuid"]]:
                raise Unsupported(f"Staged footprint model differs from its representative for {entry['library_id']}")
        assets = {p.relative_to(stage).as_posix() for p in (stage / "models").iterdir()}
        if assets != {m["path"] for m in report["models"]}:
            raise Unsupported("Staged model files differ from verified STEP exports")
        report["verified_assets"] = {"board_instances": len(report["bindings"]),
                                     "library_footprints": len(library["entries"]), "step_files": len(assets)}
        publish_models(stage, project, library)
        report["output_board"] = str(board)
    except Exception as error:
        report.update(status="FAILED", failure=str(error))
        raise
    finally:
        save_json(project / "binding-report.json", report)
    return report
