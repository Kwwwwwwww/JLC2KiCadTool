"""Identify the source board outline and map its SAFE distances to KiCad."""
from decimal import Decimal
from math import floor, hypot

from ..pcb.epro2_geometry import CHORD_MM, paths, primitives
from ...kicad.kicad_document import nodes, one, value
from ...source.epro2_design import expr, uid
from .epro2_map import FILL_GROUP, both, group_for, mm, rowscope


OUTLINE_GROUP = "EPRO2 source board outline"
KICAD_EDGE_DRC_EPSILON_NM = 500
OUTLINE_CELLS = {(11, j) for j in range(8)}
DRILLED_OUTLINE_OPPOSITES = {2, 4, 5}


def possibly_contained(bounds, area):
    # Rule areas may be chorded from curves. Keep ambiguous boundary cases.
    margin = CHORD_MM + .000001
    return all(area[i] - margin <= bounds[i] and bounds[i + 2] <= area[i + 2] + margin
               for i in (0, 1))


def linear_source_outline(source):
    return source is not None and all(kind == "line" for path in paths(source.data["path"])
                                      for kind, *_ in primitives(path))


def unresolved_zone_region(source, bounds, regions):
    if not regions:
        return False
    if not linear_source_outline(source):
        return True
    return any(possibly_contained(bounds, area["bounds_mm"]) for area in regions)


def outline_group(board, document, members, regions):
    if not members:
        return None, "no single unchanged source BOARD_OUTLINE of verified lines and arcs"
    wanted = set(members)
    for group in nodes(board, "group"):
        if group[1].casefold() == OUTLINE_GROUP.casefold() or wanted.intersection((one(group, "members") or [])[1:]):
            return None, "source board outline membership conflicts with an existing KiCad group"
    shapes = [shape for kind in ("gr_line", "gr_arc") for shape in nodes(board, kind)
              if value(shape, "uuid") in wanted and value(shape, "layer") == "Edge.Cuts"]
    if len(shapes) != len(wanted):
        return None, "source BOARD_OUTLINE members do not identify unique KiCad shapes"
    points = [one(shape, key)[1:] for shape in shapes for key in ("start", "end")]
    bounds = [min(pt[i] for pt in points) for i in (0, 1)] + [max(pt[i] for pt in points) for i in (0, 1)]
    if any(possibly_contained(bounds, area["bounds_mm"]) for area in regions):
        return None, "a source rule region may contain the whole BOARD_OUTLINE"
    return expr("group", OUTLINE_GROUP, expr("uuid", uid(document.uuid, OUTLINE_GROUP)),
                expr("members", *members)), None


def outline_drc_minimum(source_mil):
    """Estimate the source comparison for the report only."""
    raw = float(source_mil) / 10
    if not 0 < raw <= ((1 << 31) - 1) / 254_000:
        return None
    # Compare in the worker's binary64 units. Its table loader divides the
    # mil value by 10, while nt() reports rounded distance as bucket / 100.
    # These can differ at a decimal tie (such as 11.8 mil).
    bucket = floor(raw * 100)
    if bucket / 100 < raw:
        bucket += 1
    cutoff = bucket * 2540 - 1270
    native_min = cutoff + KICAD_EDGE_DRC_EPSILON_NM
    if native_min > (1 << 31) - 1:
        return None
    return cutoff, Decimal(native_min).scaleb(-6)


def outline_nominal_minimum(source_mil):
    minimum = mm(source_mil)
    if 0 < minimum <= Decimal("2147.483647"):
        return minimum
    return None


def outline_drill_is_subsumed(record, opposite):
    drill = record.content[12][11]
    return opposite not in DRILLED_OUTLINE_OPPOSITES or 0 <= drill <= record.content[11][opposite]


def _pad_encloses_drill(pad):
    shape = str(pad[3])
    drill = one(pad, "drill")
    if (shape not in ("circle", "oval", "rect") or not drill or one(pad, "padstack")
            or one(drill, "top_post_machining") or one(drill, "bottom_post_machining")):
        return False
    size_x, size_y = one(pad, "size")[1:3]
    width, length = drill[2:4] if str(drill[1]) == "oval" else (drill[1], drill[1])
    off_x, off_y = (one(drill, "offset") or [None, 0, 0])[1:3]
    radius = min(width, length) / 2
    if radius <= 0:
        return False
    dx, dy = width / 2 - radius, length / 2 - radius
    # A capsule is the convex hull of discs at the two ends of its centerline.
    # Check both discs against the convex land in the same pad coordinate system.
    points = [(abs(sign * dx - off_x), abs(sign * dy - off_y)) for sign in (-1, 1)]
    if shape == "rect":
        return all(x + radius <= size_x / 2 and y + radius <= size_y / 2 for x, y in points)
    land_radius = min(size_x, size_y) / 2
    land_dx, land_dy = size_x / 2 - land_radius, size_y / 2 - land_radius
    return all(hypot(max(0, x - land_dx), max(0, y - land_dy)) + radius <= land_radius
               for x, y in points)


def unverified_drilled_pad_classes(board):
    unverified = set()
    for footprint in nodes(board, "footprint"):
        for pad in nodes(footprint, "pad"):
            if str(pad[2]) == "thru_hole" and not _pad_encloses_drill(pad):
                unverified.add(4 if str(value(pad, "property")) == "pad_prop_testpoint" else 2)
    return unverified


def map_outline_pair(item, opposite, zone, copper_guard):
    minimum = outline_nominal_minimum(item["source_mil"])
    simulated = outline_drc_minimum(item["source_mil"])

    def copper(side):
        # The converter's fixed source copper group excludes ordinary graphics,
        # and the Graphic discriminator excludes KiCad-generated teardrop zones.
        condition = (f"({side}.Type == 'Graphic' && {group_for(side, FILL_GROUP)})" if opposite == 6
                     else rowscope(opposite, side, (zone,) if zone else ()))
        guard = copper_guard(side)
        return f"({condition} && {guard})" if guard else condition

    item["condition"] = both(lambda side: group_for(side, OUTLINE_GROUP), copper)
    item["bounds"] = {"min": str(minimum)}
    item["main_outline"] = {"group": OUTLINE_GROUP, "source_nominal_mm": str(minimum),
                            "kicad_default_drc_epsilon_nm": KICAD_EDGE_DRC_EPSILON_NM,
                            "evaluation": "nominal source clearance"}
    if simulated is not None:
        cutoff, _ = simulated
        item["main_outline"]["source_rounding_reference_nm"] = int(cutoff)
