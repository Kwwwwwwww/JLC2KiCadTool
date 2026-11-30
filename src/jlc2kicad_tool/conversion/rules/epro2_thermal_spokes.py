"""Scoped native compatibility for verified source thermal connections.

The pinned source solid-pour producer filters each of four spokes separately
and collects every survivor. Actual source/manufacturing data has a valid
single-spoke connection. A target-only default of two must not add a new
requirement to these mapped connections. This does not assert filler equality.
"""
from copy import deepcopy
from decimal import Decimal, InvalidOperation

EDITOR = "3.2.149.88089769"
BASIS = ("3.2.149 J3/DR/x4 per-spoke validation and survivor collection; actual "
         "single-spoke source cache/manufacturing; stock 10.0.6 scoped and disconnected controls")


def valid_spoke_floor(row):
    info = row.get("source_thermal_spoke_floor")
    return (row.get("constraint") == "min_resolved_spokes"
            and row.get("type") == "COPPER" and row.get("status") == "MAPPED"
            and isinstance(info, dict) and info.get("editor_version") == EDITOR
            and info.get("semantics") == "independent_valid_spokes"
            and isinstance(row.get("condition"), str) and bool(row["condition"].strip())
            and row.get("bounds") == {"count": 1}
            and type(row["bounds"]["count"]) is int)


def apply_thermal_spoke_floor(plan, editor_version):
    """Append only after all scope/connection refinements; leave old rules exact."""
    thermal = [r for r in plan.rules if r.get("constraint") == "zone_connection"
               and r.get("bounds", {}).get("style") == "thermal_reliefs"]
    report = {"schema": 1, "written": [], "blocked": [], "not_applicable": [],
              "board_default_unchanged": True, "geometry_unchanged": True}
    if not thermal:
        return report
    if any(r.get("constraint") == "min_resolved_spokes" for r in plan.rules):
        report["blocked"].append({"reason": "preexisting spoke-count constraint; priority not verified"})
        return report
    additions = []
    for row in thermal:
        if row.get("type") != "COPPER":
            report["not_applicable"].append({"rule": row["name"], "reason": "only solid COPPER connection verified"})
            continue
        reason = None
        if editor_version != EDITOR:
            reason = "source editor version has no verified spoke survivor semantics"
        elif (row.get("status") != "MAPPED" or row.get("source_value") != "DIVERGENCE"
              or not row.get("field", "").endswith(".connType")
              or row["field"].partition(".")[0] not in ("sglPad", "mulPad")
              or not isinstance(row.get("condition"), str) or not row["condition"].strip()):
            reason = "thermal connection lacks a verified source mode or explicit scope"
        else:
            # Match the resolved connection itself, not a default rule sharing
            # its source name. Regional refinements must have all three parts.
            prefix = row["field"].rsplit(".", 1)[0]
            companions = []
            for kind, suffix in (("thermal_spoke_width", "spoWidth"), ("thermal_relief_gap", "spoSpac")):
                peers = [r for r in plan.rules if all(r.get(k) == row.get(k) for k in
                         ("type", "source_rule", "source_line", "condition", "layer"))
                         and r.get("constraint") == kind and r.get("field") == prefix + "." + suffix]
                try:
                    valid = (len(peers) == 1 and peers[0].get("status") == "MAPPED"
                             and set(peers[0].get("bounds", {})) == {"min"}
                             and Decimal(str(peers[0]["bounds"]["min"])).is_finite()
                             and Decimal(str(peers[0]["bounds"]["min"])) > 0)
                except (InvalidOperation, ValueError, TypeError):
                    valid = False
                if not valid:
                    reason = "thermal width/gap companion is absent, ambiguous or unverified"
                    break
                peer, = peers
                companions.append({"source_line": peer["source_line"], "field": peer["field"],
                                   "source_value": peer["source_value"]})
        if reason:
            report["blocked"].append({"rule": row["name"], "reason": reason})
            continue
        mapped = deepcopy(row)
        mapped.update(name=row["name"] + " connected-spoke compatibility",
                      field=row["field"] + ".target_spoke_compatibility",
                      constraint="min_resolved_spokes", bounds={"count": 1}, evidence=BASIS,
                      source_thermal_spoke_floor={"editor_version": EDITOR,
                          "semantics": "independent_valid_spokes", "connection_rule": row["name"],
                          "source_has_numeric_count_field": False,
                          "companion_fields": companions,
                          "target_count_meaning": "accept a valid single-spoke connection; connectivity remains checked",
                          "evidence_level": "SOURCE_SEMANTICS_VERIFIED",
                          "manufacturing_equivalence_claimed": False})
        additions.append(mapped)
        report["written"].append({"rule": mapped["name"], "connection_rule": row["name"],
                                  "condition": row["condition"], "layer": row["layer"], "count": 1})
    plan.rules.extend(additions)
    plan.coverage.extend(additions)
    return report
