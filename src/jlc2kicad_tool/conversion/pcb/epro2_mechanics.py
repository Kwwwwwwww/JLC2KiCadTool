# 处理板框与封装轮廓的对应关系，并转换受支持的内电层平面铜。
"""Bounded geometric mappings for V3 board outlines and cached plane copper."""
from collections import defaultdict

from shapely import LineString, Polygon
from shapely.ops import polygonize_full, split, unary_union

from .epro2_geometry import CHORD_MM, linear_ring, paths, pcb_xy, primitives, rotate, xy
from ...source.epro2 import Epro2Error
from ...source.epro2_design import unique

# The board and footprint copies may have been stored at different source
# precisions. This test never changes the PCB's machining boundary.
OUTLINE_REFERENCE_MM = .001


# 按几何证据判断封装内加工轮廓是否已有对应的板框边界。
def edge_reference(instances, outline, offset):
    """Return footprint outlines already represented by the board's explicit contour."""
    candidates = defaultdict(list)
    for inst, doc in instances.values():
        for row in doc.records:
            if (row.kind == "POLY" and row.data.get("layerId") == 11
                    and row.data.get("polyType") == "BOARD_OUTLINE" and not row.data.get("netName")):
                candidates[doc.uuid, row.identifier].append((doc, inst, row))
    if not candidates:
        return {}
    transform = lambda p: pcb_xy(p, offset)
    edges = []
    for kind, start, end, sweep in outline:
        if kind == "line":
            points = [transform(start), transform(end)]
        elif kind == "arc":
            points = linear_ring([*start, "ARC", sweep, *end], transform)
        else:
            points = linear_ring(["CIRCLE", *start, sweep], transform)
            points.append(points[0])
        edges.append(LineString(points))
    faces, cut, open_, invalid = polygonize_full(edges)
    if len(faces.geoms) != 1 or not (cut.is_empty and open_.is_empty and invalid.is_empty):
        return {}
    outline_area, = faces.geoms
    if outline_area.interiors or not outline_area.is_valid:
        return {}
    refs = defaultdict(dict)
    for (doc_id, row_id), uses in candidates.items():
        proofs = [_outline_reference_proof(doc, inst, row, outline_area, offset) for doc, inst, row in uses]
        if all(proofs):
            refs[doc_id][row_id] = proofs
    return dict(refs)


# 将封装内轮廓放到整板坐标系，再核对它与板框的对应关系。
def _outline_reference_proof(doc, inst, row, outline, offset):
    data = inst.row.data
    tolerance = OUTLINE_REFERENCE_MM
    anchor = xy(unique(doc, "CANVAS").data, "originX", "originY")

    def transform(point):
        dx, dy = point[0]-anchor[0], point[1]-anchor[1]
        dx, dy = rotate((dx, -dy if data["layerId"] == 2 else dy), data["angle"])
        return pcb_xy((data["x"]+dx, data["y"]+dy), offset)

    source_paths = paths(row.data["path"])
    if len(source_paths) != 1:
        return None
    pieces = list(primitives(source_paths[0]))
    if any(kind != "line" for kind, *_ in pieces):
        return None
    points = [transform(start) for _, start, _, _ in pieces] + [transform(pieces[-1][2])]
    if points[0] == points[-1]:
        return None
    line = LineString(points)
    same_boundary = line.intersection(outline.boundary.buffer(tolerance)).length
    if same_boundary <= 10*tolerance or line.intersection(outline.buffer(-tolerance)).length > 0:
        return None
    return {"component": inst.row.identifier, "reference": inst.ref, "boundary_overlap_mm": same_boundary,
            "line_length_mm": line.length, "max_reference_distance_mm": tolerance,
            "transformed_points_mm": points, "material_intrusion_mm": 0}


# 将源平面铜的弧扫角从十分之一度换算为度，并核对外环和孔洞的绕向。
def _plane_rings(path, transform):
    """The witnessed plane encoding stores rings in mil and arc sweeps in tenths of a degree."""
    polygons = []
    for source in paths(path):
        if not isinstance(source[0], (int, float)) or source[:2] != source[-2:]:
            raise Epro2Error("plane fill requires explicitly closed paths")
        ring = source.copy()
        for index, token in enumerate(source):
            if token in ("ARC", "CARC"):
                if index+4 > len(source):
                    raise Epro2Error("truncated plane ARC")
                ring[index+1] /= 10
        poly = Polygon(linear_ring(ring, transform))
        if not poly.is_valid or poly.area <= 0:
            raise Epro2Error("invalid closed plane fill ring")
        polygons.append(poly)
    outer, *holes = polygons
    if not outer.exterior.is_ccw or any(h.exterior.is_ccw or not outer.contains(h) for h in holes):
        raise Epro2Error("plane fill rings have unverified outer/void winding")
    polygon = Polygon(outer.exterior.coords, [h.exterior.coords for h in holes])
    if not polygon.is_valid:
        raise Epro2Error("overlapping or touching plane fill voids")
    return polygon


# 将有孔区域分成 KiCad 单轮廓图元可表示的无孔区域，并核对面积差异。
def _without_holes(polygon):
    # KiCad gr_poly stores a single contour. Cut through a void interior at
    # each split, retaining both sides at a common, quantized boundary.
    todo, complete = [polygon], []
    while todo:
        item = todo.pop()
        if not item.interiors:
            complete.append(item)
            continue
        x0, _, x1, _ = item.bounds
        y = Polygon(item.interiors[0]).representative_point().y
        pieces = list(split(item, LineString([(x0-1, y), (x1+1, y)])).geoms)
        if len(pieces) < 2 or sum(len(part.interiors) for part in pieces) >= len(item.interiors):
            raise Epro2Error("plane fill void could not be split losslessly")
        todo.extend(pieces)
    complete.sort(key=lambda part: part.bounds)
    rings = [[(round(x, 6), round(y, 6)) for x, y in item.exterior.coords[:-1]] for item in complete]
    target = [Polygon(ring) for ring in rings]
    if any(not p.is_valid or p.is_empty for p in target):
        raise Epro2Error("plane void split becomes invalid at KiCad nanometre precision")
    joined = unary_union(target)
    xor = joined.symmetric_difference(polygon).area
    if xor > polygon.length*1e-6 or abs(joined.area-sum(p.area for p in target)) > 1e-10:
        raise Epro2Error("plane void split changes source copper")
    return rings, xor


# 核对源平面填充的适用条件，逐个返回网络、轮廓和拆分证据。
def plane_parts(fills, transform):
    if not isinstance(fills, list):
        raise Epro2Error("LAYER_FILL.fill must be a list")
    if not fills:
        return
    if not any(isinstance(path[i+1], (int, float)) and 360 < abs(path[i+1]) < 3600
               for fill in fills for path in paths(fill["path"]) for i, token in enumerate(path[:-1])
               if token in ("ARC", "CARC")):
        raise Epro2Error("plane fill arc encoding is unverified without a deci-degree witness")
    seen = set()
    for fill in fills:
        key, net = fill["id"], fill["netName"]
        if (not isinstance(key, str) or not key or key in seen or not isinstance(net, str) or not net
                or fill["width"] != 0 or fill.get("refs") or fill.get("fillStyle", "PLANE") != "PLANE"):
            raise Epro2Error("unverified plane fill primitive")
        seen.add(key)
        polygon = _plane_rings(fill["path"], transform)
        rings, xor = _without_holes(polygon)
        yield key, net, rings, {"source_area_mm2": polygon.area, "voids": len(polygon.interiors),
                                "split_xor_mm2": xor, "chord_tolerance_mm": CHORD_MM,
                                "source_arc_unit": "0.1 degree"}
