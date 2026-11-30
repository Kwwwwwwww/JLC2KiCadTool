"""One DRC protocol: explicit worker limit, all track errors and parity.

The default remains one worker; diagnostic identities do not depend on the
native provider's choice of display witness.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ..native.backend import run_kicad
from ..native.precision import COMMIT, VERSION, read_profile, prepare_profile
from ..native.execution import configure, threads
from ..verify.epro_drc_witness import aperture_exposures, witness_independent_ids
from ..project.project_files import save_json as save
from ..kicad.kicad_document import read


def load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_full_drc(path):
    raw = load(path)
    if not isinstance(raw, dict) or any(not isinstance(raw.get(key), list)
                                        for key in ("violations", "schematic_parity", "unconnected_items")):
        raise ValueError(f"Incomplete native DRC report: {path}")
    return raw


def record_drc_run(protocol, result, report_name):
    if (result.evidence_cache or {}).get("status") == "hit":
        protocol.setdefault("historical_reports", []).append(report_name)
    else:
        protocol["full_drc_runs"] += 1


class KiCadRunner:
    """Runs kicad-cli with an isolated profile and keeps every command record and report."""

    def __init__(self, cli: Path, work: Path, *, maximum_threads=None, evidence_cache=None, identity=None):
        self.cli = Path(cli).resolve()
        self.identity = {} if identity is None else identity
        self.work = Path(work)
        self.runtime = self.work / ".kicad_runtime"
        self.commands = self.work / "commands"
        self.reports = self.work / "drc"
        self.maximum_threads=None if maximum_threads is None else threads(maximum_threads)
        from ..native.evidence_cache import NativeEvidenceCache
        self.evidence_cache=NativeEvidenceCache(evidence_cache) if evidence_cache is not None else None

    def _probe(self, arguments, expected, project, runtime, label):
        # A replacement at the same path must be checked, even within one batch.
        try:
            stat = self.cli.stat()
            key = (self.cli, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, tuple(arguments))
        except FileNotFoundError:
            key = None
        if key is not None and key in self.identity:
            return self.identity[key]
        result = run_kicad(self.cli, arguments, project, runtime, 30)
        self.commands.mkdir(parents=True, exist_ok=True)
        save(self.commands / f"{label}.json", result.to_dict())
        if result.exit_code or result.stdout.strip() != expected:
            raise RuntimeError(f"Readback requires the verified original KiCad {VERSION}: {result.stdout.strip() or result.stderr}")
        if key is not None:
            self.identity[key] = result
        return result

    def verify_runtime(self, project):
        configure(self.runtime, self.maximum_threads or 1)
        self._probe(["version", "--format", "commit"], COMMIT, project, self.runtime, "precision-version")
        self._probe(["version"], VERSION, project, self.runtime, "version")
        return {"version": VERSION, "commit": COMMIT}

    def _project_runtime(self, project):
        profile = read_profile(project)
        maximum_threads = self.maximum_threads or (profile or {}).get("maximum_threads", 1)
        if profile is not None:
            return prepare_profile(self.runtime, maximum_threads=maximum_threads), True
        configure(self.runtime, maximum_threads)
        return self.runtime, False

    def run(self, arguments, project: Path, label: str, timeout: int = 900):
        runtime, precise = self._project_runtime(project)
        if precise:
            commit_args = ["version", "--format", "commit"]
            commit = self._probe(commit_args, COMMIT, project, runtime, "precision-version")
            if arguments == commit_args:
                return commit
        if self.evidence_cache is not None and arguments[:2]==['pcb','drc']:
            result=self.evidence_cache.execute(self.cli,arguments,project,runtime,timeout,run_kicad)
        else:
            result = run_kicad(self.cli, arguments, project, runtime, timeout)
        self.commands.mkdir(parents=True, exist_ok=True)
        save(self.commands / f"{label}.json", result.to_dict())
        if result.exit_code:
            raise RuntimeError(f"{label}: {result.stderr}")
        return result

    def prepare_readback_board(self, project: Path, *, drc_before_save=False):
        """Refill in the same native build before the independent reopened-board DRC."""
        project = Path(project).resolve()
        python = self.cli.with_name("python.exe")
        reason = "requested before-save audit" if drc_before_save else "bundled KiCad Python unavailable"
        if not drc_before_save and python.is_file():
            from ..native import refill_board
            runtime, _ = self._project_runtime(project)
            self._probe(["version", "--format", "commit"], COMMIT, project, runtime, "precision-version")
            board = project / "project.kicad_pcb"
            # SaveBoard can also write .pro and .prl files. Install only the completed PCB.
            with TemporaryDirectory(dir=project) as staging:
                target = Path(staging) / board.name
                args = ["-I", "-B", "-X", "utf8", str(Path(refill_board.__file__).resolve()),
                        str(board), str(target), VERSION, COMMIT]
                result = run_kicad(python, args, project, runtime, 14400)
                self.commands.mkdir(parents=True, exist_ok=True)
                save(self.commands / "pcb-refill-only.json", result.to_dict())
                if result.exit_code == 0:
                    stages = json.loads(result.stdout.strip().splitlines()[-1])
                    if (stages.get("commit") != COMMIT or stages.get("version") != VERSION
                            or not target.is_file() or not target.stat().st_size):
                        raise RuntimeError("Missing verified KiCad refill or saved board")
                    target.replace(board)
                    return {"preparation": "native_refill_save", "full_drc_runs": 0, "stages": stages}
                if result.exit_code != 78:
                    raise RuntimeError(f"Native refill/save failed: {result.stderr}")
                reason = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else reason

        before_save = self.work.resolve() / "drc-refill-save.json"
        result = self.run(["pcb", "drc", "--schematic-parity", "--severity-all", "--all-track-errors",
                           "--refill-zones", "--save-board", "--format", "json", "-o", str(before_save),
                           "project.kicad_pcb"], project, "pcb-refill-save", timeout=14400)
        load_full_drc(before_save)
        protocol = {"preparation": "cli_drc_refill_save", "full_drc_runs": 0, "reason": reason}
        record_drc_run(protocol, result, before_save.name)
        return protocol

    def drc(self, project: Path, name: str, *, refill=False, save_board=False, parity=True,
            all_tracks=True, rpt=False):
        stem = self.reports / name
        stem.parent.mkdir(parents=True, exist_ok=True)
        options = ["pcb", "drc", "--severity-all"]
        if all_tracks:
            options.append("--all-track-errors")
        if parity:
            options.append("--schematic-parity")
        if refill or save_board:
            options.append("--refill-zones")
        json_path = stem.with_suffix(".json")
        self.run([*options, *(["--save-board"] if save_board else []), "--format", "json", "-o",
                  str(json_path), "project.kicad_pcb"], project, name)
        raw = load(json_path)
        raw["mask_aperture_exposures"] = aperture_exposures(read(project / "project.kicad_pcb"), raw)
        if rpt:
            self.run([*options, "--format", "report", "-o", str(stem.with_suffix(".rpt")),
                      "project.kicad_pcb"], project, name + "-rpt")
        return raw

    def analyse_saved(self, project: Path, name: str, *, parity=True, rpt=True):
        """Refill and save, then check the reopened board in a separate process."""
        self.drc(project, name + "-refill-save", refill=True, save_board=True, parity=parity)
        return self.drc(project, name + "-reopened", parity=parity, rpt=rpt)


def findings(raw):
    return [v for k in ("violations", "unconnected_items") for v in raw.get(k, [])]


def finding_key(raw, finding):
    match = re.search(r"rule '([^']+)'", finding.get("description", ""))
    kind = finding["type"]
    ids = witness_independent_ids(finding, raw)
    rule = match.group(1) if match and kind != "solder_mask_bridge" else ""
    return kind, rule, ids


def counts(raw):
    rows = findings(raw)
    return {s: {"raw": sum(v["severity"] == s for v in rows),
                "distinct": len({finding_key(raw, v) for v in rows if v["severity"] == s}),
                "by_type": dict(Counter(v["type"] for v in rows if v["severity"] == s))}
            for s in ("error", "warning")}
