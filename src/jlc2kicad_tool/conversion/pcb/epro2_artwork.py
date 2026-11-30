# 转换 PCB 上的独立文字和支持的矢量图形。
"""Detached PCB text and supported vector artwork."""
from shapely import GeometryCollection, LineString, Point, Polygon
from shapely.ops import unary_union

from .epro2_geometry import CHORD_MM, measure, mil, xy
from .epro2_mechanics import _without_holes
from ...kicad.kicad_document import S
from ...source.epro2 import Epro2Error
from ...source.epro2_design import expr

VISUAL_LAYERS = {"F.SilkS", "B.SilkS", "F.Fab", "B.Fab", "Dwgs.User", "Eco2.User"}


# 将源字号、方向和对齐方式转换成 KiCad 板上文字属性。
def pcb_text(data, layer, transform, identity):
    if layer not in VISUAL_LAYERS or not isinstance(data["text"], str) or not data["text"]:
        raise Epro2Error("unverified PCB text layer or empty text")
    if data.get("expansion") or data.get("bold") or data.get("italic"):
        raise Epro2Error("unverified text expansion or font-style override")
    horizontal, vertical = data["origin"].lower().split("_")
    if horizontal not in ("left", "right", "center") or vertical not in ("top", "middle", "center", "bottom"):
        raise Epro2Error("unverified PCB text anchor")
    mirrored = layer.startswith("B.") ^ bool(data.get("mirror"))
    angle = measure(data["angle"]) * (-1 if mirrored else 1) % 360
    height, stroke = measure(data["fontSize"]), mil(data["strokeWidth"])
    if height <= 0 or stroke < 0:
        raise Epro2Error("invalid PCB text size")
    # KiCad's PCB text parser reads (size height width), unlike pad size.
    font = expr("font", expr("size", mil(height*.7), mil(height*.6)), expr("thickness", stroke))
    face = data["fontFamily"]
    if face != "default":
        if not isinstance(face, str) or not face:
            raise Epro2Error("invalid PCB font family")
        font.append(expr("face", face))
    alignment = [S(x) for x in (horizontal, vertical) if x not in ("center", "middle")]
    if mirrored:
        alignment.append(S("mirror"))
    layers = expr("layer", layer, *([S("knockout")] if data.get("reverse") else []))
    effects = expr("effects", font, *([expr("justify", *alignment)] if alignment else []))
    return expr("gr_text", data["text"], expr("at", *transform(xy(data)), angle), layers,
                effects, expr("uuid", identity), *([expr("locked", S("yes"))] if data.get("locked") else []))


# 按误差要求细分三次贝塞尔曲线，生成用于轮廓转换的线段。
def _cubic(points, tolerance, depth=0):
    a, b, c, d = points
    chord = LineString([a, d])
    if max(chord.distance(Point(b)), chord.distance(Point(c))) <= tolerance:
        yield d
        return
    if depth >= 20:
        raise Epro2Error("image curve exceeds bounded tessellation depth")

    def midpoint(o, p):
        return (o[0]+p[0])/2, (o[1]+p[1])/2

    ab, bc, cd = midpoint(a, b), midpoint(b, c), midpoint(c, d)
    abc, bcd = midpoint(ab, bc), midpoint(bc, cd)
    end = midpoint(abc, bcd)
    yield from _cubic((a, ab, abc, end), tolerance, depth+1)
    yield from _cubic((end, bcd, cd, d), tolerance, depth+1)


# 解析源矢量路径，收集构成矢量图形的轮廓点。
def _image_path(path, tolerance):
    if not isinstance(path, list) or len(path) < 5:
        raise Epro2Error("missing PCB image contour")
    points = [tuple(map(measure, path[:2]))]
    index, mode = 2, "L"
    while index < len(path):
        if isinstance(path[index], str):
            mode = path[index]
            index += 1
        size = {"L": 2, "C": 6}.get(mode)
        if not size or index+size > len(path):
            raise Epro2Error("unverified or truncated PCB image path command")
        values = list(map(measure, path[index:index+size]))
        pairs = [tuple(values[i:i+2]) for i in range(0, size, 2)]
        points.extend(pairs if mode == "L" else _cubic((points[-1], *pairs), tolerance))
        index += size
    return points


# 应用图像尺寸、镜像和板上放置变换，合成可写入 KiCad 的轮廓。
def artwork_rings(data, layer, transform):
    if layer not in VISUAL_LAYERS or measure(data["angle"]) % 360:
        raise Epro2Error("unverified vector image layer or rotation")
    width, height = measure(data["width"]), measure(data["height"])
    if min(width, height) <= 0:
        raise Epro2Error("empty vector image extents")
    # Bbox normalization and the back-side XOR follow the V3 importer.
    # Source line-only images can be validated directly against GBO.
    tolerance = .0001
    contours = [_image_path(path, tolerance) for path in data["path"]]
    raw = [Polygon(ring) for ring in contours]
    if not raw or any(not shape.is_valid or shape.area <= 0 for shape in raw):
        raise Epro2Error("vector image contains invalid contours")
    x0, y0, x1, y1 = unary_union(raw).bounds
    sx, sy = width/(x1-x0), height/(y1-y0)
    if max(sx, sy)*.0254*tolerance > CHORD_MM:
        raise Epro2Error("vector image scale exceeds bounded chord tolerance")
    anchor = xy(data, "startX", "startY")
    mirror = layer.startswith("B.") ^ bool(data.get("mirror"))

    def placed(point):
        x, y = point
        return transform((anchor[0]+((x1-x) if mirror else (x-x0))*sx, anchor[1]+(y-y1)*sy))

    polygons = [Polygon([placed(p) for p in ring]) for ring in contours]
    if any(not shape.is_valid or shape.area <= 0 for shape in polygons):
        raise Epro2Error("vector image contours become invalid at target precision")
    image = GeometryCollection()
    for i, region in enumerate(polygons):
        if any(region.intersects(p) and not (region.contains(p) or p.contains(region) or region.touches(p))
               for p in polygons[:i]):
            raise Epro2Error("crossing vector image contours have ambiguous fill")
        image = image.symmetric_difference(region)
    parts = [image] if image.geom_type == "Polygon" else list(image.geoms)
    if not parts or image.is_empty or any(p.geom_type != "Polygon" for p in parts):
        raise Epro2Error("vector image has no usable filled contours")
    rings = []
    for part in sorted(parts, key=lambda shape: shape.bounds):
        contours, _ = _without_holes(part)
        rings.extend(contours)
    return rings
