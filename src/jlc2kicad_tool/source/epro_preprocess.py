"""Lossless V2 compatibility preparation before the native KiCad importer.

Compatibility cases reviewed against enkhbold470/epro2kicad, fix_epcb().
Unlike choosing the first sub-rule, only an unambiguous single sub-rule is
flattened. Unsupported rules remain in the archive and receive diagnostics.
"""
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

from .epro import EproError

NET_FIELDS = {name: 3 for name in ("VIA", "LINE", "ARC", "POLY", "FILL", "POUR", "PAD", "PAD_NET")}
NET_FIELDS["TEARDROP"] = 2
HEADER_TYPES = {"DOCTYPE", "HEAD", "CANVAS", "LAYER", "ACTIVE_LAYER", "RULE"}
JSON_LINES = {".esch", ".epcb", ".esym", ".efoo", ".eins", ".ecop", ".epan", ".efon"}


def _exact_json(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise EproError("Non-finite source number")
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(_exact_json(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + _exact_json(v) for k, v in value.items()) + "}"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _number(value):
    return isinstance(value, (int, Decimal)) and not isinstance(value, bool)


def fix_epcb(text):
    lines, records = [], []
    for index, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_float=Decimal)
        except ValueError as exc:
            raise EproError(f"Invalid V2 PCB JSON at line {index}: {exc}") from exc
        if not isinstance(row, list) or not row or not isinstance(row[0], str):
            raise EproError(f"Invalid V2 PCB record at line {index}")
        lines.append(line)
        records.append(row)
    existing = {row[1] for row in records if row[0] == "NET" and len(row) > 1 and isinstance(row[1], str)}
    inserted, changes, diagnostics = [], [], []
    for index, row in enumerate(records):
        kind = row[0]
        if kind == "RULE" and len(row) > 4 and isinstance(row[4], list) and len(row[4]) > 1 and isinstance(row[4][1], dict):
            values = list(row[4][1].values())
            sub = values[0] if len(values) == 1 else None
            supported = len(row[4]) == 2 and row[4][0] in ("mil", "mm")
            if row[1] == "3":
                supported = supported and isinstance(sub, list) and len(sub) == 3 and all(_number(x) for x in sub)
                replacement = [row[4][0], *sub] if supported else None
            elif row[1] == "1":
                supported = supported and isinstance(sub, list) and bool(sub) and all(
                    isinstance(x, list) and bool(x) and all(_number(v) for v in x) for x in sub)
                replacement = [row[4][0], sub] if supported else None
            else:
                replacement = None
            if replacement is None:
                diagnostics.append({"record": index + 1, "rule_type": row[1], "reason": "UNSUPPORTED_OR_AMBIGUOUS_RULE_PRESERVED", "subrule_count": len(values)})
            else:
                changes.append({"record": index + 1, "rule_type": row[1], "before": row[4], "after": replacement})
                row[4] = replacement
                lines[index] = _exact_json(row)
        net_index = NET_FIELDS.get(kind)
        if net_index is not None:
            if len(row) <= net_index or not isinstance(row[net_index], str):
                raise EproError(f"Invalid net field in {kind} record {index + 1}")
            net = row[net_index]
            if net and net not in existing:
                existing.add(net)
                inserted.append(net)
    split = 0
    while split < len(records) and records[split][0] in HEADER_TYPES:
        split += 1
    if not inserted and not changes:
        output = text
    else:
        lines[split:split] = [json.dumps(["NET", name], ensure_ascii=False, separators=(",", ":")) for name in inserted]
        output = "\n".join(lines) + "\n"
    return output, {"inserted_nets": inserted, "flattened_rules": changes, "diagnostics": diagnostics}


def discover_outline_reference(source, destination):
    """Use the explicit source/manufacturing manifest, never filename heuristics."""
    manifest=source.parent/'制造文件对应.json'
    if not manifest.is_file():return None,None
    mapping=json.loads(manifest.read_text(encoding='utf-8-sig'))
    entry=mapping.get(source.name)
    if entry is None:return None,None
    if not isinstance(entry,str):raise EproError('Unsupported manufacturing manifest entry')
    archive=(manifest.parent/entry).resolve()
    with ZipFile(archive) as z:
        members=[n for n in z.namelist() if Path(n).suffix.lower()=='.gko']
        if len(members)!=1:raise EproError('Manufacturing archive must identify exactly one GKO')
        raw=z.read(members[0])
    reference=destination.with_suffix('.outline-reference.GKO')
    reference.parent.mkdir(parents=True,exist_ok=True)
    with reference.open('xb') as f:f.write(raw)
    return reference,dict(manifest=str(manifest),archive=str(archive),member=members[0],
                          archive_sha256=sha256(archive.read_bytes()).hexdigest(),reference_sha256=sha256(raw).hexdigest())


def prepare_epro(source: Path, destination: Path, *, repair_outline=True, outline_reference=None):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise EproError("Preprocessing must not overwrite the source archive")
    if destination.exists():
        raise EproError("Preprocessing destination already exists")
    if source.suffix.lower() == ".epro2":
        raise EproError("V3 .epro2 is unsupported")
    if outline_reference is not None and not repair_outline:
        raise EproError("An outline reference requires explicit outline repair")
    report = {"source": str(source), "source_sha256": sha256(source.read_bytes()).hexdigest(), "members": []}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(source) as src:
        names = src.namelist()
        if "project2.json" in names or any(n.lower().endswith(".epru") for n in names):
            raise EproError("V3 incremental archives are unsupported")
        if "project.json" not in names or len(names) != len(set(names)):
            raise EproError("Missing project.json or duplicate ZIP members")
        project = json.loads(src.read("project.json").decode("utf-8-sig"))
        outline_cache = {}
        if repair_outline:
            # Default, atomic repair. All boards must pass before a ZIP
            # copy is created; diagnostics survive rejection, partial repairs do not.
            from ..conversion.repair.epro_outline import plan_outline
            pcb_count = sum(Path(name).suffix.lower() == ".epcb" for name in names)
            for item in src.infolist():
                if Path(item.filename).suffix.lower() != ".epcb":
                    continue
                raw = src.read(item)
                normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                text, detail = fix_epcb(normalized.decode("utf-8-sig"))
                rows = [json.loads(line, parse_float=Decimal) for line in text.splitlines() if line.strip()]
                planned, audit = plan_outline(rows)
                detail["outline"] = audit
                if audit["status"] == "success":
                    text = "\n".join(_exact_json(row) for row in planned) + "\n"
                    audit["application_status"] = "blocked_gko_not_verified"
                    if outline_reference is None and pcb_count==1:
                        outline_reference,reference_source=discover_outline_reference(source,destination)
                        if reference_source:report['outline_reference_source']=reference_source
                    if outline_reference is None:
                        audit["reference_check"] = {"status": "blocked", "reason": "missing_independent_gko_reference"}
                    elif pcb_count != 1:
                        audit["reference_check"] = {"status": "blocked", "reason": "multiple_pcbs_single_gko_ambiguous", "pcb_count": pcb_count}
                    else:
                        # A file is evidence to verify, never a boolean override.
                        # Optional Gerber dependencies load only on this path.
                        from ..conversion.repair.epro_outline_evidence import verify_outline_reference
                        audit["reference_check"] = verify_outline_reference(rows, planned, Path(outline_reference))
                        if audit["reference_check"]["status"] == "success":
                            audit["application_status"] = "applied_source_and_gko_verified"
                outline_cache[item.filename] = (text, detail)
            if any(detail["outline"]["status"] == "blocked" or
                   detail["outline"].get("application_status") == "blocked_gko_not_verified"
                   for _, detail in outline_cache.values()):
                report.update(status="blocked", output_written=False,
                              reason="Outline repair not accepted; no partial source copy was written")
                report["members"] = [dict(member=name, **detail) for name, (_, detail) in outline_cache.items()]
                destination.with_suffix(destination.suffix + ".preprocess.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
                raise EproError(report["reason"])
        with ZipFile(destination, "x") as dst:
            dst.comment = src.comment
            for item in src.infolist():
                raw = src.read(item)
                suffix = Path(item.filename).suffix.lower()
                if suffix in JSON_LINES or suffix == ".json":
                    normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                    entry = {"member": item.filename, "normalized_cr": raw.count(b"\r")}
                    if suffix == ".epcb":
                        text, detail = (outline_cache[item.filename] if item.filename in outline_cache
                                        else fix_epcb(normalized.decode("utf-8-sig")))
                        normalized = text.encode("utf-8")
                        entry.update(detail)
                    report["members"].append(entry)
                    raw = normalized
                dst.writestr(item, raw)
    report["output_sha256"] = sha256(destination.read_bytes()).hexdigest()
    serialized_report=json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
    destination.with_suffix(destination.suffix + ".preprocess.json").write_text(serialized_report,encoding="utf-8")
    # Return exactly the persisted JSON representation: convert_design embeds
    # this report in its ordinary JSON payload. Exact Decimal coordinates stay
    # strings in evidence; source geometry itself is serialized separately.
    return project, json.loads(serialized_report)
