"""Factor verified zone-name predicates while preserving per-constraint priority."""
from collections import defaultdict
from itertools import groupby

from .epro2_map import DEFAULT_POUR_NAME, both, rowscope


def zone_condition(row, names, all_zones):
    cell = row.get("cell", ())
    if row["type"] == "SAFE" and len(cell) == 2 and 7 in cell:
        i, j = cell
        other = all_zones if i == j == 7 else names
        return both(lambda side: rowscope(i, side, names), lambda side: rowscope(j, side, other))
    if row["constraint"] == "zone_connection" and row["type"] in ("COPPER", "PLANE"):
        section = row["field"].partition(".")[0]
        pad_type = {"sglPad": "SMD", "mulPad": "Through-hole"}.get(section)
        if pad_type:
            return f"(A.Type == 'Pad' && A.Pad_Type == '{pad_type}') && {rowscope(7, 'B', names)}"
    return None


def combine_zone_definitions(items, report, *, shadow=None):
    zones = {p["target_name"] for p in report["pours"] if p.get("target_name")}
    all_zones = tuple(sorted(zones | {DEFAULT_POUR_NAME}))
    by_kind = defaultdict(list)
    for index, row in enumerate(items):
        by_kind[row["constraint"]].append((index, row))
    merged, removed = {}, set()

    def compatible(entry):
        index, row = entry
        zone = row.get("source_scope")
        if zone not in zones or zone_condition(row, (zone,), all_zones) != row["condition"] or not row["condition"]:
            return index  # an unproven condition is a priority barrier
        return row["type"], row["source_rule"], row["source_line"], tuple(row["bounds"].items()), row["status"]

    for entries in by_kind.values():
        # A rule without a layer can win on any layer. Never move across it.
        for concrete, interval in groupby(entries, lambda entry: bool(entry[1]["layer"])):
            if not concrete:
                continue
            by_layer = defaultdict(list)
            for entry in interval:
                by_layer[entry[1]["layer"]].append(entry)
            for sequence in by_layer.values():
                # Crossing peers with identical bounds cannot change the
                # resolved value. Different bounds must retain their priority.
                for key, run in groupby(sequence, compatible):
                    if isinstance(key, int):
                        continue
                    by_field = defaultdict(list)
                    for index, row in run:
                        by_field[row["field"]].append((index, row))
                    for peers in by_field.values():
                        if len(peers) < 2:
                            continue
                        first_index, first = peers[0]
                        names = tuple(dict.fromkeys(row["source_scope"] for _, row in peers))
                        merged[first_index] = {**first, "condition": zone_condition(first, names, all_zones),
                                               "gui_zones": names, "gui_members": [r["name"] for _, r in peers]}
                        if shadow is not None:
                            shadow.merge_rows(merged[first_index], [row for _, row in peers])
                        removed.update(index for index, _ in peers[1:])
    return [merged.get(i, row) for i, row in enumerate(items) if i not in removed]
