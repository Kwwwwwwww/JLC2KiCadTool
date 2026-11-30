"""Read rule contexts for a standalone V3 PCB with explicit unit evidence."""
from collections import defaultdict
from dataclasses import replace
from math import isfinite

from ..pcb.epro2_geometry import MIL, mil
from .epro2_map import via_check_bucket
from .epro2_model import parse_rule_set


def _legacy_mil_evidence(document):
    # In these EPRO2 exports the canvas and rule dialogs use mm for display,
    # while the rules and board geometry are written in mil. Require matching
    # routing defaults AND several actual through vias before using that mode.
    def default_context(kind):
        rows = [r for r in document.records if r.kind == "RULE" and isinstance(r.identifier, tuple)
                and r.identifier[:2] == ("RULE", kind) and isinstance(r.data, dict)
                and r.data.get("ruleState") == "DEFAULT"]
        return rows[0].data.get("ruleContext", {}) if len(rows) == 1 else {}

    canvases = [r for r in document.records if r.kind == "CANVAS"]
    preferences = [r for r in document.records if r.kind == "PREFERENCE"]
    radius = default_context("RADIUS")
    if (len(canvases) != 1 or canvases[0].data.get("unit") != "mm" or len(preferences) != 1
            or radius.get("unit") != "mm"):
        return None
    defaults = [radius.get("defRadius"), radius.get("defInner")]
    if any(type(x) not in (int, float) or not isfinite(x) or x <= 0 for x in defaults):
        return None
    diameter, drill = [2*x for x in defaults]
    routing = preferences[0].data
    tolerance = .001  # mil. Four-digit FMT plus definition rounding.

    def matches(outside, inside, scale=1):
        return (type(outside) in (int, float) and type(inside) in (int, float)
                and abs(outside - diameter*scale) <= tolerance and abs(inside - drill*scale) <= tolerance)

    if not matches(routing.get("lastViaDiameter"), routing.get("lastViaInnerDiameter")):
        return None
    vias = [r for r in document.records if r.kind == "VIA" and r.data.get("viaType") == "NORMAL"]
    pcbs = {(r.data.get("centerX"), r.data.get("centerY")): r.line for r in vias
            if matches(r.data.get("viaDiameter"), r.data.get("holeDiameter"))}
    if len(pcbs) < 2 or any(matches(r.data.get("viaDiameter"), r.data.get("holeDiameter"), 1/.0254)
                            for r in vias):
        return None
    return {"source_unit": "mm", "storage_unit": "mil", "diameter_mil": diameter, "drill_mil": drill,
            "preference_line": preferences[0].line, "matching_normal_via_lines": sorted(pcbs.values())}


def direct_rule_set(document):
    unit_proof = _legacy_mil_evidence(document)
    rows, adaptations = [], []
    for row in document.records:
        context = row.data.get("ruleContext") if row.kind == "RULE" and isinstance(row.data, dict) else None
        if not isinstance(context, dict):
            rows.append(row)
            continue
        context = context.copy()
        if context.get("unit") == "mm" and unit_proof:
            context["unit"] = "mil"
            adaptations.append({"line": row.line, "id": row.identifier, "field": "unit",
                                "reason": "display unit corroborated by stored geometry", **unit_proof})
        if (isinstance(row.identifier, tuple) and row.identifier[:2] == ("RULE", "SAFE")
                and isinstance(context.get("safeSpacing"), list)):
            layers = []
            for index, layer in enumerate(context["safeSpacing"]):
                if isinstance(layer, dict) and "columnNames" not in layer:
                    # This label array adds no cells. The strict reader still
                    # checks every row and its length in the documented order.
                    layer = {**layer, "columnNames": []}
                    adaptations.append({"line": row.line, "id": row.identifier,
                                        "field": f"safeSpacing[{index}].columnNames",
                                        "reason": "absent annotation; positional matrix preserved"})
                layers.append(layer)
            context["safeSpacing"] = layers
        rows.append(replace(row, data={**row.data, "ruleContext": context}))
    return parse_rule_set(replace(document, records=rows)), adaptations


def direct_via_comparison(document, editor_version):
    """Use the witnessed comparison for scoped, ordinary through vias in direct EPRO2."""
    basis = {
        "3.2.149.88089769": ("SOURCE_SEMANTICS_VERIFIED", "3.2.149.5378b690 DRC worker checkVia and RADIUS decode"),
        "4.1.100": ("SEMANTICS_INFERRED", "same EPRO2 RADIUS and through-via schema; 3.2.149 worker replay"),
    }
    report = {"editor_version": editor_version, "enabled": False}
    if not isinstance(editor_version, str) or editor_version not in basis:
        return {**report, "reason": "source editor has no verified v3 via comparison profile"}
    vias = [r for r in document.records if r.kind == "VIA"]
    overrides = [r.line for r in vias if not isinstance(r.data, dict)
                 or r.data.get("viaType") != "NORMAL" or r.data.get("ruleName") not in ("", None)]
    if overrides:
        return {**report, "reason": "source via type or explicit via rule override is unverified", "source_lines": overrides}
    ambiguous = defaultdict(list)
    for row in vias:
        for field, constraint in (("viaDiameter", "via_diameter"), ("holeDiameter", "hole_size")):
            source_size = row.data.get(field)
            if type(source_size) not in (int, float) or not 0 <= source_size <= ((1 << 31) - 1) / 25400:
                continue  # The board writer diagnoses invalid via dimensions.
            stored_mm = mil(source_size)
            source_bucket = via_check_bucket(source_size / 2)
            stored_bucket = via_check_bucket(stored_mm / MIL / 2)
            if source_bucket != stored_bucket:
                ambiguous[constraint].append({"id": row.identifier, "line": row.line, "field": field,
                                              "source_mil": source_size, "stored_mm": stored_mm,
                                              "source_bucket": source_bucket, "stored_bucket": stored_bucket})
    level, reason = basis[editor_version]
    return {**report, "enabled": True, "evidence_level": level, "basis": reason,
            **({"unrepresentable_dimensions": dict(ambiguous)} if ambiguous else {})}
