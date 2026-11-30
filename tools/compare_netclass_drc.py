"""Alternate two generated project settings on one natively refilled PCB; use a fresh output directory."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import shutil
import statistics

from jlc2kicad_tool.verify.kicad_drc import KiCadRunner, load_full_drc
from jlc2kicad_tool.project.project_files import save_json


def compare(a, b, output, cli):
    def digest(path):
        return sha256(path.read_bytes()).hexdigest()

    original = digest(a / "project.kicad_pcb")
    if original != digest(b / "project.kicad_pcb"):
        raise ValueError("A/B projects must have the same starting PCB")
    output.mkdir(parents=True, exist_ok=False)
    target = output / "project"
    shutil.copytree(a, target)
    runner = KiCadRunner(cli, output / "refill", maximum_threads=4)
    identity = runner.verify_runtime(target)
    refill = runner.prepare_readback_board(target)
    board = target / "project.kicad_pcb"
    report = dict(identity=identity, refill=refill, input_board_sha256=original, board_sha256=digest(board),
                  threads=4, evidence_cache=False, runs=[])
    expected = None
    for index, variant in enumerate("ABBAAB", 1):
        settings = a if variant == "A" else b
        hashes = {}
        for suffix in ("kicad_pro", "kicad_dru"):
            filename = "project." + suffix
            shutil.copyfile(settings / filename, target / filename)
            hashes[filename] = digest(target / filename)
        work = output / f"{index}-{variant}"
        runner = KiCadRunner(cli, work, maximum_threads=4)
        runner.verify_runtime(target)
        drc = work / "full.json"
        result = runner.run(["pcb", "drc", "--schematic-parity", "--severity-all", "--all-track-errors",
                             "--format", "json", "-o", str(drc), board.name], target, "drc", timeout=14400)
        raw = load_full_drc(drc)
        violations = Counter((section, v["type"], v["severity"], tuple(sorted(i["uuid"] for i in v["items"])))
                             for section in ("violations","unconnected_items","schematic_parity") for v in raw[section])
        if expected is None:
            expected = violations
        timing = result.to_dict()["metrics"]
        report["runs"].append(dict(variant=variant, inputs=hashes, wall_seconds=timing["wall_seconds"],
                                   providers=timing["drc_timing"]["providers"],
                                   added=sum((violations-expected).values()), removed=sum((expected-violations).values())))
        save_json(output/"comparison.json",report)
        if digest(board) != report["board_sha256"]:
            raise ValueError("Refilled board changed during benchmark")
    groups = {k:[r["wall_seconds"] for r in report["runs"] if r["variant"]==k] for k in "AB"}
    report["statistics"] = {k:dict(median=statistics.median(v),range=[min(v),max(v)]) for k,v in groups.items()}
    providers = {}
    for run in report["runs"]:
        for row in run["providers"]:
            providers.setdefault(row["provider"], {"A": [], "B": []})[run["variant"]].append(row["wall_seconds"])
    report["provider_statistics"] = {
        provider: {key: {"median": statistics.median(values), "range": [min(values), max(values)]}
                   for key, values in groups_by_variant.items() if values}
        for provider, groups_by_variant in providers.items()
    }
    report["identical_reports"] = all(r["added"] == r["removed"] == 0 for r in report["runs"])
    report["speedup_verified"] = report["identical_reports"] and max(groups["B"]) < min(groups["A"])
    save_json(output/"comparison.json",report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("baseline","candidate","output","cli"):
        parser.add_argument(key,type=lambda p:Path(p).resolve())
    args = parser.parse_args()
    compare(args.baseline,args.candidate,args.output,args.cli)
