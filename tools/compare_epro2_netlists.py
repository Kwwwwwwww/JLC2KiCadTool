"""Export both projects with one KiCad CLI and produce source-traceable pin evidence."""
from argparse import ArgumentParser
from collections import Counter
from pathlib import Path
import json

from jlc2kicad_tool.verify.kicad_drc import KiCadRunner, load
from jlc2kicad_tool.project.project_files import copy_project
from jlc2kicad_tool.project.project_files import save_json as _save
from jlc2kicad_tool.verify.epro2_netlist_compare import compare, digest, reference_topology
from jlc2kicad_tool.verify.epro2_readback import export_netlist

p = ArgumentParser(description=__doc__)
p.add_argument("--candidate", type=Path, required=True)
p.add_argument("--baseline", type=Path, required=True)
p.add_argument("--source", type=Path, required=True)
p.add_argument("--topology", type=Path, required=True)
p.add_argument("--reference-source", type=Path)
p.add_argument("--pcb-id")
p.add_argument("--golden", type=Path)
p.add_argument("--kicad-cli", type=Path, required=True)
p.add_argument("-o", "--output", type=Path, required=True)


def main(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    cand, baseline = output / "candidate", output / "B1"
    copy_project(args.candidate.resolve(), cand)
    copy_project(args.baseline.resolve(), baseline)
    runner = KiCadRunner(args.kicad_cli.resolve(), output)
    version = runner.run(["version"], cand, "version").stdout.strip()
    if version != "10.0.6":
        raise SystemExit(f"KiCad 10.0.6 required, got {version!r}")
    cxml, bxml = output / "candidate.xml", output / "B1.xml"
    export_netlist(runner, cand, cxml, "candidate-netlist")
    export_netlist(runner, baseline, bxml, "B1-netlist")
    older = reference_topology(args.reference_source, args.pcb_id) if args.reference_source else None
    result = compare(cxml, bxml, cand, baseline, load(args.topology), older_source=older)
    result["source"] = {"candidate": {"path": str(args.source.resolve()), "sha256": digest(args.source)},
                        "B1": {"path": str(args.reference_source.resolve()), "sha256": digest(args.reference_source)}
                        if args.reference_source else None}
    result["reader"] = {"path": str(runner.cli), "version": version, "executable_sha256": digest(runner.cli)}
    if args.golden:
        expected = load(args.golden)["design_asset_sha256"]
        actual = result["hashes"]["B1_project"]
        result["B1_golden"] = {"manifest_sha256": digest(args.golden), "identical": expected == actual,
                               "differing_assets": [name for name in sorted(set(expected) | set(actual))
                                                    if expected.get(name) != actual.get(name)]}
    _save(output / "逐引脚差异.json", result)
    classifications = Counter(row["classification"] for row in result["connection_groups"])
    print(json.dumps({"summary": result["summary"], "groups": classifications,
                      "B1_golden": result.get("B1_golden")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    args = p.parse_args()
    if args.reference_source and not args.pcb_id:
        p.error("--reference-source needs --pcb-id")
    main(args)
