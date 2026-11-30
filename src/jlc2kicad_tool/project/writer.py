"""Write the native files shared by PCB and schematic-only conversions."""
from ..kicad.kicad_document import write
from ..source.epro2_design import LIBRARY, lib_table
from .project_files import save_json


def write_project_files(folder, sheets, symbols, settings, *, board=None, footprints=None):
    for name, document in sheets.items():
        write(folder / name, document)
    if board is not None:
        write(folder / "project.kicad_pcb", board)
    write(folder / (LIBRARY + ".kicad_sym"), symbols)
    if board is not None:
        pretty = folder / (LIBRARY + ".pretty")
        pretty.mkdir()
        for name, footprint in footprints.items():
            write(pretty / (name + ".kicad_mod"), footprint)
    write(folder / "sym-lib-table", lib_table("sym_lib_table", LIBRARY + ".kicad_sym"))
    if board is not None:
        write(folder / "fp-lib-table", lib_table("fp_lib_table", LIBRARY + ".pretty"))
    save_json(folder / "project.kicad_pro", settings)


def write_custom_rules(folder, text):
    (folder / "project.kicad_dru").write_text(text, encoding="utf-8", newline="\n")
