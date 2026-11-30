"""Write the native project files for a selected schematic."""
from ...project.project_files import save_json
from ...project.writer import write_project_files
from ...source.epro2_design import Coverage, library_names
from .epro2_schematic import render_schematic


def write_schematic(design, folder):
    snapshot = design.snapshot
    coverage = Coverage(snapshot)
    coverage.diagnostics = [r for r in coverage.diagnostics if r.get("document_type") != "PCB"]
    symbols = library_names(d for d in snapshot.documents if d.kind == "SYMBOL")
    footprints = library_names(d for d in snapshot.documents if d.kind == "FOOTPRINT")
    files, library, _, topology = render_schematic(design, symbols, footprints, {}, {}, coverage)
    settings = {"meta": {"filename": "project.kicad_pro", "version": 1},
                "net_settings": {"classes": [{"name": "Default", "wire_width": 6, "bus_width": 12}],
                                 "meta": {"version": 4}}, "sheets": [[design.root, ""]]}
    write_project_files(folder, files, library, settings)
    save_json(folder / "object-coverage.json", coverage.report())
    save_json(folder / "source-topology.json", topology)
    return topology, coverage.incomplete
