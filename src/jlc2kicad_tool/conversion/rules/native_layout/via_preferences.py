"""Keep explicit routing targets below the user-editable 10.0.6 Via style bounds."""
from decimal import Decimal, InvalidOperation
import re

from .rule_blocks import Block


OTHER = "(A.Type == 'Via') && A.Via_Type != 'Through'"
THROUGH = "(A.Type == 'Via') && A.Via_Type == 'Through'"
FIELDS = {"via_diameter": "minRadius / defRadius / maxRadius",
          "hole_size": "minInner / defInner / maxInner"}
NUMBER = r"(\d+(?:\.\d+)?)mm"
CLAUSE = re.compile(r"  \(constraint (via_diameter|hole_size) \(min " + NUMBER
                    + r"\) \(opt " + NUMBER + r"\) \(max " + NUMBER + r"\)\)")


def separate_preferences(block, rows):
    """Return no rewrite for unknown types, scopes, extra clauses or ambiguous bounds."""
    scope = block.string("condition")
    if scope not in (OTHER, THROUGH) or len(rows) != 2 or set(block.kinds) != set(FIELDS):
        return None
    by_kind = {r.get("constraint"): r for r in rows}
    if (set(by_kind) != set(FIELDS) or not rows[0].get("source_line")
            or not rows[0].get("source_rule")
            or len({(r.get("source_line"),r.get("source_rule")) for r in rows}) != 1):
        return None
    preferences, limits = [], []
    statements = [l for l in block.text.splitlines()[1:] if l.strip()
                  and not l.lstrip().startswith("#") and l.strip() != ")"]
    if len(statements) != 3 or statements.count(f'  (condition "{scope}")') != 1:
        return None
    for line in statements:
        if line == f'  (condition "{scope}")':
            continue
        match = CLAUSE.fullmatch(line)
        if not match:
            return None
        kind, lo, opt, hi = match.groups()
        row = by_kind[kind]
        bounds = row.get("bounds", {})
        values = [Decimal(n) for n in (lo, opt, hi)]
        if not isinstance(bounds,dict) or set(bounds) != {"min","opt","max"}:
            return None
        try:
            recorded = [Decimal(str(bounds[k])) for k in ("min","opt","max")]
        except InvalidOperation:
            return None
        if (row.get("status") != "MAPPED" or row.get("type") != "RADIUS"
                or row.get("field") != FIELDS[kind] or row.get("condition") != scope
                or row.get("layer") or not all(n.is_finite() for n in recorded) or values != recorded
                or not 0 < values[0] <= values[1] <= values[2]):
            return None
        limits.append(f"  (constraint {kind} (min {lo}mm) (max {hi}mm))")
        preferences.append(f"  (constraint {kind} (opt {opt}mm))")
    # KiCad compares string values case-insensitively. Its 10.0.6 form loader,
    # however, identifies the Via type dropdown by a case-sensitive literal
    # search that also mistakes != 'Through' for a positive Through selection.
    guard = scope.replace("'Through'", "'through'") if scope == OTHER else scope
    prefix = "其他过孔" if scope == OTHER else "贯通过孔"
    def make(name, clauses):
        return Block(name, "\n".join([f'(rule "{name}"', f'  (condition "{guard}")',
                                       *clauses, ")", "", ""]))
    return make(prefix + "布线推荐值", preferences), make(block.name, limits)
