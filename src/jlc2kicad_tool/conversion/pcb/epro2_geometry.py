# 提供源长度、坐标、层和路径到 KiCad 几何的基础转换。
"""V3 path coordinates and bounded conversion to KiCad native primitives."""
from __future__ import annotations

from math import acos, ceil, cos, dist, isfinite, pi, radians, sin

from shapely import Polygon

from ...kicad.kicad_document import S
from ..repair.epro_outline import arc_geometry, at
from ...source.epro2 import Epro2Error
from ...source.epro2_design import expr

MIL = .0254
SCH_UNIT = .254
CHORD_MM = .00005

LAYERS = {1: "F.Cu", 2: "B.Cu", 3: "F.SilkS", 4: "B.SilkS", 5: "F.Mask", 6: "B.Mask",
          7: "F.Paste", 8: "B.Paste", 9: "F.Fab", 10: "B.Fab", 11: "Edge.Cuts",
          13: "Dwgs.User", 14: "Eco2.User", 48: "F.Fab", 49: "F.Fab",
          50: "User.1", 51: "User.2", 53: "User.4", 54: "User.5", 55: "User.6", 56: "User.7"}
LAYERS.update({i: f"In{i-14}.Cu" for i in range(15, 45)})
LAYER_IDS = {"F.Cu": 0, "B.Cu": 2, "F.Mask": 1, "B.Mask": 3, "F.SilkS": 5, "B.SilkS": 7,
             "F.Paste": 13, "B.Paste": 15, "Dwgs.User": 17, "Eco2.User": 23, "Edge.Cuts": 25,
             "B.Fab": 33, "F.Fab": 35}
LAYER_IDS.update({f"In{i}.Cu": 2*i+2 for i in range(1, 31)})
LAYER_IDS.update({f"User.{i}": 37+2*i for i in range(1, 8)})


# 长度和角度等几何数值须为有限的整数或浮点数。
def measure(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise Epro2Error(f"expected finite source length, got {value!r}")
    return value


# 把 mil 转为毫米，按当前 KiCad 写入精度取六位小数。
def mil(value):
    return round(measure(value) * MIL, 6)


def xy(data, x="x", y="y"):
    return measure(data[x]), measure(data[y])


# 转换单位、翻转 Y 轴，再应用本次转换共用的板级平移。
def pcb_xy(point, offset=(0, 0)):
    return round(mil(point[0]) + offset[0], 6), round(-mil(point[1]) + offset[1], 6)


# 在源笛卡尔坐标中逆时针旋转，直角旋转使用精确的坐标交换。
def rotate(point, angle):
    """CCW in Cartesian coordinates. Use exact quarter turns at schematic pins."""
    x, y = point
    theta = angle % 360
    if theta % 90 == 0:
        return ((x, y), (-y, x), (-x, -y), (y, -x))[int(theta // 90)]
    t = radians(theta)
    return x*cos(t) - y*sin(t), x*sin(t) + y*cos(t)


# 查表解析源层号，背面封装按需互换成对的前后层。
def layer_name(number, *, back=False):
    try:
        name = LAYERS[number]
    except KeyError as error:
        raise Epro2Error(f"no single-layer mapping for source layer {number}") from error
    if back and name.startswith(("F.", "B.")):
        return ("B" if name[0] == "F" else "F") + name[1:]
    return name


# 从圆弧端点和扫角计算中点，供 KiCad 的三点圆弧使用。
def arc_mid(start, end, sweep):
    if not 0 < abs(measure(sweep)) < 360 or start == end:
        raise Epro2Error(f"unsupported zero/full-turn or coincident arc: {start}, {end}, {sweep}")
    return at({"kind": "arc", "start": start, "end": end, "angle": sweep}, .5)


def paths(data):
    if not isinstance(data, list) or not data:
        raise Epro2Error("source path is empty or malformed")
    return data if isinstance(data[0], list) else [data]


# 在源坐标中展开支持的路径命令，输出线、弧和圆等图元。
def primitives(path, *, close=False):
    """Yield (kind, start, end, angle or radius) in source Cartesian coordinates."""
    if not isinstance(path, list) or not path:
        raise Epro2Error("missing path")
    if path[0] == "CIRCLE" and len(path) == 4:
        _, x, y, radius = path
        if measure(radius) <= 0:
            raise Epro2Error("circle radius is not positive")
        center = measure(x), measure(y)
        yield "circle", center, (x+radius, y), radius
        return
    if path[0] == "R" and len(path) in (6, 7):
        # EasyEDA's rectangle anchor is top left in its positive-up PCB axes.
        left, top, width, height, rotation = map(measure, path[1:6])
        radius = measure(path[6]) if len(path) == 7 else 0
        if min(width, height) <= 0 or radius < 0 or 2*radius >= min(width, height):
            raise Epro2Error("invalid rectangle extents or corner radius")
        right, bottom = left+width, top-height
        raw = ([(left+radius, top), (right-radius, top), (right, top-radius), (right, bottom+radius),
                (right-radius, bottom), (left+radius, bottom), (left, bottom+radius), (left, top-radius)]
               if radius else [(left, top), (right, top), (right, bottom), (left, bottom)])
        points = []
        for x, y in raw:
            dx, dy = rotate((x-left, y-top), rotation)
            points.append((left+dx, top+dy))
        for i, (a, b) in enumerate(zip(points, points[1:] + points[:1])):
            yield ("arc", a, b, -90) if radius and i % 2 else ("line", a, b, 0)
        return
    start = previous = tuple(map(measure, path[:2]))
    if len(start) != 2:
        raise Epro2Error("invalid path start")
    pos = 2
    seen = False
    while pos < len(path):
        cmd = path[pos]
        if cmd == "L":
            pos += 1
            if pos == len(path) or isinstance(path[pos], str):
                raise Epro2Error("L is missing an endpoint")
            continue
        if cmd in ("ARC", "CARC"):
            if pos+4 > len(path):
                raise Epro2Error("truncated ARC endpoint")
            angle, x, y = map(measure, path[pos+1:pos+4])
            end = x, y
            arc_mid(previous, end, angle)
            yield "arc", previous, end, angle
            pos += 4
            seen = True
        elif type(cmd) in (int, float) and pos+1 < len(path):
            end = measure(cmd), measure(path[pos+1])
            if end != previous:
                yield "line", previous, end, 0
                seen = True
            pos += 2
        else:
            raise Epro2Error(f"unverified path command {cmd!r}")
        previous = end
    if not seen:
        raise Epro2Error("path contains no geometry")
    if close and previous != start:
        yield "line", previous, start, 0


# 保留直线顶点，并按弦高容差采样圆和圆弧，生成多边形轮廓点。
def linear_ring(path, transform=pcb_xy):
    points = []
    for kind, start, end, angle in primitives(path, close=True):
        if kind == "line":
            points.append(transform(start))
            continue
        if kind == "circle":
            radius, sweep = angle, 2*pi
            sample = lambda t: (start[0]+radius*cos(sweep*t), start[1]+radius*sin(sweep*t))
        else:
            piece = {"kind": "arc", "start": start, "end": end, "angle": angle}
            _, radius, _, sweep = arc_geometry(piece)
            sample = lambda t: at(piece, t)
        step = 2*acos(max(-1, 1-CHORD_MM/(MIL*radius)))
        count = max(1, ceil(abs(sweep)/step))
        points.extend(transform(sample(i/count)) for i in range(count))
    ring = []
    for item in points:
        if not ring or item != ring[-1]:
            ring.append(item)
    if ring[0] == ring[-1]:
        ring.pop()
    return ring


# 只生成可由单个外轮廓表达的有效多边形，遇到不确定的重走边时依照已有证据处理。
def single_polygon(path, transform=pcb_xy, *, retraces=None):
    rings = paths(path)
    if len(rings) != 1:
        raise Epro2Error("multiple filled contours require explicit island/hole mapping")
    points = linear_ring(rings[0], transform)
    geometry = Polygon(points)
    if geometry.is_valid and geometry.area > 0:
        return points
    if retraces is not None:
        # The existing manufacturing verifier checks signed area, winding
        # and a raster independently. Accept just a single artwork exterior.
        from ...kicad.gerber_geometry import reconstruct_contour
        repaired, proof = reconstruct_contour(geometry)
        if isinstance(repaired, Polygon) and not repaired.interiors and proof["zero_net_retrace_segments"]:
            retraces.append(proof)
            return list(repaired.exterior.coords)[:-1]
    raise Epro2Error("filled contour does not form a simple nonzero polygon")


def pts(points):
    return expr("pts", *(expr("xy", *p) for p in points))


def stroke(width=0, *, line="default"):
    return expr("stroke", expr("width", width), expr("type", S(line)))


# 根据焊盘所在面和钻孔情况生成 KiCad 层列表。
def pad_layers(layer, hole):
    if hole:
        if layer != 12:
            raise Epro2Error("drilled pad without the source through-layer scope")
        return ["*.Cu", "*.Mask"]
    if layer not in (1, 2):
        raise Epro2Error("surface pad with unknown copper side")
    side = "F." if layer == 1 else "B."
    return [side + suffix for suffix in ("Cu", "Paste", "Mask")]
