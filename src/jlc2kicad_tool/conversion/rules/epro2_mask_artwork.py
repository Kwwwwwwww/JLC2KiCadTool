"""Map literal mask expansion and the separately proved circle outline.

Rule application changes only the expansion domain. Circle restoration is an
explicit, independently audited geometry mapping; pour offsets remain separate.
"""
from collections import Counter

from ...kicad.kicad_document import nodes, one, value
from ..pcb.epro2_geometry import paths, mil
from ...source.epro2 import Epro2Error

EDITOR = "3.2.149.88089769"
SCOPE = "EPRO2 source explicit mask artwork"
LAYERS = {"F.Mask", "B.Mask"}
KINDS = {"gr_circle", "gr_poly", "fp_circle", "fp_poly"}
WORKER_SHA256 = "52b8cc6434ade9f913e32e01feb254c7605b9cf251181027bc5de364fe82ca6e"
CIRCLE_STROKE_MM = 0.00508
FILL_WORKER_SHA256 = "8fb01a34b948165c4973d47adf505e8a34eae567e0d28c00dc6b46b93d0f4875"


def artwork_members(doc, row, shapes, evidence):
    """Admit successfully parsed source FILLs; diagnose unproved mask semantics."""
    if row.data.get("layerId") not in (5, 6):
        return []
    data = row.data
    editor = evidence.snapshot.project.get("editorVersion")
    verified = (editor == EDITOR and row.kind == "FILL"
                and data.get("fillStyle") == "SOLID" and data.get("netName") == ""
                and "isBridgingCopper" in data and data["isBridgingCopper"] is False
                and data.get("refs") == [] and data.get("networkList") == []
                and data.get("path") and shapes
                and all(str(s[0]) in KINDS and value(s, "layer") in LAYERS
                        and value(s, "uuid") for s in shapes))
    if not verified:
        evidence.issue(doc, row, "literal mask artwork expansion scope is unverified",
                       editor_version=editor, source_fields=data)
        return []
    return [value(shape, "uuid") for shape in shapes]


def restore_circle_aperture(doc, row, shapes, members, evidence):
    """Map disk plus its proved outline to the identical, full opening disk.

Avoid a separate native full-circle ARC in the DRC shape compound. Stock
10.0.6 emits identical Gerber primitives for these two solid representations.
"""
    if not members or not any(str(s[0]) in ("gr_circle", "fp_circle") for s in shapes):
        return
    source_paths = paths(row.data.get("path", []))
    valid = (len(source_paths) == 1 and len(source_paths[0]) == 4
             and source_paths[0][0] == "CIRCLE" and row.data.get("width") == 0.2
             and len(shapes) == len(members) == 1
             and value(shapes[0], "uuid") == members[0]
             and value(shapes[0], "layer") in LAYERS
             and str(value(shapes[0], "fill")) in ("yes", "solid")
             and value(one(shapes[0], "stroke"), "width") in (0, CIRCLE_STROKE_MM))
    if valid:
        center = one(shapes[0], "center")
        end = one(shapes[0], "end")
        source_radius = mil(source_paths[0][3])
        valid = (center is not None and end is not None and len(center) == len(end) == 3
                 and source_radius > 0 and end[1] > center[1] and end[2] == center[2]
                 and abs(end[1] - center[1] - source_radius) <= 0.0000011)
    if not valid:
        evidence.issue(doc, row, "literal mask circle aperture has unverified source or target geometry",
                       source_fields=row.data, target_members=members)
        return
    width = one(one(shapes[0], "stroke"), "width")
    previous = width[1]
    previous_end = list(end[1:])
    end[1] = round(end[1] + CIRCLE_STROKE_MM / 2, 6)
    width[1] = 0
    evidence.record(doc, row, "source literal mask circle aperture", uuid=members[0],
                    source_width_mil=row.data["width"], source_effective_stroke_mm=CIRCLE_STROKE_MM,
                    target_stroke_mm=0, previous_target_end=previous_end,
                    target_effective_diameter_mm=round(2 * (end[1] - center[1]), 6),
                    previous_target_stroke_mm=previous, source_worker_sha256=FILL_WORKER_SHA256,
                    source_semantics="SOURCE_SEMANTICS_VERIFIED",
                    representation="filled disk including source circular outline; identical manufacturing opening",
                    scope="single mask FILL circle; source width 0.2 mil; no pad references")


def group_inventory(tree):
    """Validate native ownership, member types and exclusive group membership."""
    owners = [("$root", tree)]
    if str(tree[0]) == "kicad_pcb":
        owners.extend((value(fp, "uuid"), fp) for fp in nodes(tree, "footprint"))
    all_ids = [value(n, "uuid") for _, owner in owners for n in owner
               if isinstance(n, list) and value(n, "uuid")]
    groups = [g for _, owner in owners for g in nodes(owner, "group")]
    selected = [g for g in groups if str(g[1]).casefold() == SCOPE.casefold()]
    if not selected:
        return {}
    if len(all_ids) != len(set(all_ids)):
        raise Epro2Error("duplicate object identity in literal mask artwork scope")
    claims = Counter(key for g in groups for key in (one(g, "members") or [])[1:])
    inventory = {}
    for owner_id, owner in owners:
        own_groups = [g for g in nodes(owner, "group") if str(g[1]).casefold() == SCOPE.casefold()]
        if not own_groups:
            continue
        if len(own_groups) != 1 or not owner_id:
            raise Epro2Error("ambiguous literal mask artwork owner or group")
        group = own_groups[0]
        key = value(group, "uuid")
        if str(group[1]) != SCOPE or not key:
            raise Epro2Error("conflicting literal mask artwork group identity")
        members = (one(group, "members") or [])[1:]
        objects = {value(n, "uuid"): n for n in owner if isinstance(n, list) and value(n, "uuid")}
        if not members or len(members) != len(set(members)):
            raise Epro2Error("empty or duplicate literal mask artwork members")
        entries = []
        for member in members:
            item = objects.get(member)
            if (item is None or str(item[0]) not in KINDS or value(item, "layer") not in LAYERS
                    or claims[member] != 1):
                raise Epro2Error("literal mask artwork member has wrong type, layer, owner or group")
            entries.append({"uuid": member, "kind": str(item[0]), "layer": value(item, "layer")})
        inventory[key] = {"owner": owner_id, "members": sorted(entries, key=lambda e: e["uuid"])}
    return inventory


def verify_artwork_groups(tree, report):
    if not report or not report.get("applied"):
        return
    if report.get("schema") != 1 or group_inventory(tree) != report.get("groups"):
        raise Epro2Error("literal mask artwork rule scope changed on readback")


def apply_mask_artwork(plan, board, footprints, model):
    report = {"schema": 1, "applied": False, "blocked": [], "groups": {}, "libraries": {}}
    try:
        groups = group_inventory(board)
        libraries = {name: group_inventory(fp) for name, fp in footprints.items()}
        libraries = {name: groups for name, groups in libraries.items() if groups}
        if not groups:
            if libraries:
                raise Epro2Error("literal mask library groups have no placed board scope")
            return report
        defaults = [r for r in model.rules if r.kind == "SOLDER" and r.default]
        if len(defaults) != 1:
            raise Epro2Error("literal mask artwork needs an unambiguous source SOLDER context")
        if any(r["constraint"] == "solder_mask_expansion" for r in plan.rules):
            raise Epro2Error("existing mask expansion rule needs an explicit precedence proof")
    except (Epro2Error, KeyError, TypeError, IndexError) as error:
        report["blocked"].append(str(error))
        return report
    rule = plan.emit(defaults[0], "explicitMaskArtwork", {"source_type": "FILL", "layers": [5, 6]},
                     "独立阻焊图形", "solder_mask_expansion", {"opt": "0"},
                     condition=f"A.Type == 'Graphic' && A.memberOf('{SCOPE}')",
                     evidence="source SOLDER expansion dispatch applies to Pad/Via, not literal mask FILL")
    rule["literal_mask_artwork"] = {"schema": 1, "group": SCOPE, "geometry_unchanged": True}
    report.update(applied=True, groups=groups, libraries=libraries, rule=rule["name"],
                  source_editor=EDITOR, source_worker_sha256=WORKER_SHA256,
                  source_semantics="SOURCE_SEMANTICS_VERIFIED", geometry_unchanged=True,
                  implementation_evidence="stock 10.0.6 save/reopen and ordinary pad mask Gerber controls",
                  cross_project_verified=False)
    return report
