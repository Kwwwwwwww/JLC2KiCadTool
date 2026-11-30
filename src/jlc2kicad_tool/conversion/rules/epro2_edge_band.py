"""Represent large regional SAFE board-edge minima with passive KiCad rule areas."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from shapely import line_merge, normalize, set_precision, to_wkb
from shapely.geometry import LineString, MultiLineString, Polygon

from ...kicad.kicad_document import nodes, one, remove, set_value, value, write
from ...native.backend import _local_environment
from ...source.epro2 import Epro2Error
from ...source.epro2_design import expr, uid
from .epro2_emit import render_rules
from .epro2_map import quoted, rowscope
from .epro2_outline_clearance import KICAD_EDGE_DRC_EPSILON_NM, OUTLINE_GROUP


GRID = 0.000001  # KiCad PCB_INTERNAL_UNIT, mm.
ARC_ERROR = 0.0001  # Max chord sagitta, mm. Curves near an active scope stay native.
DISALLOW = {0: "track", 1: "pad", 2: "pad", 3: "pad", 4: "pad", 5: "via", 9: "graphic"}


def project_clearance_nm(board, settings, baseline, cli, work):
    """Use the selected installation's own project, netclass and rule resolver."""
    python = Path(cli).with_name("python.exe")
    Path(work).mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=work) as temporary:
        stage = Path(temporary).resolve()
        write(stage / "project.kicad_pcb", board)
        (stage / "project.kicad_pro").write_text(json.dumps(settings), encoding="utf-8")
        (stage / "project.kicad_dru").write_text(render_rules(baseline), encoding="utf-8")
        env = _local_environment(stage / "profile", python)
        for key in ("PYTHONHOME", "PYTHONPATH"):
            env.pop(key, None)
        script = (
            "import os, sys, wx\n"
            "app = wx.App(False)\n"
            "app.SetAssertMode(wx.APP_ASSERT_SUPPRESS)\n"
            "wx.Log.SetActiveTarget(wx.LogStderr())\n"
            "import pcbnew\n"
            "if pcbnew.Version() != '10.0.6': raise ValueError(pcbnew.Version())\n"
            "board = pcbnew.LoadBoard(sys.argv[1])\n"
            "print(board.GetMaxClearanceValue(), flush=True)\n"
            "os._exit(0)\n"
        )
        try:
            result = subprocess.run([str(python), "-X", "utf8", "-c", script, str(stage / "project.kicad_pcb")],
                                    cwd=stage, env=env, capture_output=True, timeout=90, check=True)
            return int(result.stdout.strip())
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            details = getattr(error, "stderr", None) or b""
            raise Epro2Error(f"cannot resolve project clearance: {error} {details[-1200:]!r}") from error


def _arc(start, mid, end):
    # Translate before computing the circumcentre to retain precision far from the origin.
    bx, by = (v - s for v, s in zip(mid, start))
    cx, cy = (v - s for v, s in zip(end, start))
    det = 2 * (bx * cy - by * cx)
    if not det:
        raise Epro2Error("collinear outline arc")
    b2, c2 = bx * bx + by * by, cx * cx + cy * cy
    x, y = (b2 * cy - c2 * by) / det, (bx * c2 - cx * b2) / det
    radius = math.hypot(x, y)
    first = math.atan2(-y, -x)
    last = math.atan2(cy - y, cx - x)
    sweep = (last - first) % math.tau if det > 0 else -((first - last) % math.tau)
    step = 4 * math.asin(math.sqrt(min(1, ARC_ERROR / (2 * radius))))
    count = max(2, math.ceil(abs(sweep) / step))
    return [start, *((start[0] + x + radius * math.cos(first + sweep * i / count),
                      start[1] + y + radius * math.sin(first + sweep * i / count)) for i in range(1, count)), end]


def _outline(board,boundary_report=None):
    if boundary_report and boundary_report.get('applied'):
        from .epro2_boundary_reference import original_source_view
        board=original_source_view(board,boundary_report)
    groups = [g for g in nodes(board, "group") if str(g[1]).casefold() == OUTLINE_GROUP.casefold()]
    if len(groups) != 1:
        raise Epro2Error("expected one source main outline group")
    members = (one(groups[0], "members") or [])[1:]
    shapes = [shape for kind in ("gr_line", "gr_arc") for shape in nodes(board, kind)
              if value(shape, "uuid") in members and value(shape, "layer") == "Edge.Cuts"]
    if not members or Counter(members) != Counter(value(s, "uuid") for s in shapes) or len(set(members)) != len(members):
        raise Epro2Error("missing or ambiguous source main outline geometry")
    paths, curves, records = [], [], []
    for shape in shapes:
        keys = ("start", "mid", "end") if str(shape[0]) == "gr_arc" else ("start", "end")
        points = [tuple(one(shape, key)[1:3]) for key in keys]
        coords = _arc(*points) if len(points) == 3 else points
        paths.append(coords)
        if len(points) == 3:
            curves.append(LineString(coords))
        records.append([value(shape, "uuid"), str(shape[0]),
                        [[round(v * 1e6) for v in p] for p in points]])
    chain = line_merge(MultiLineString(paths))
    if chain.geom_type != "LineString" or not chain.is_ring:
        raise Epro2Error("source main outline is not one closed simple contour")
    poly = Polygon(chain)
    digest = sha256(json.dumps(sorted(records)).encode()).hexdigest()
    return poly, curves, digest


def _zone_geometry(zone):
    contours = []
    for polygon in nodes(zone, "polygon"):
        points = one(polygon, "pts")
        if not points or any(str(point[0]) != "xy" for point in points[1:]):
            raise Epro2Error("unsupported rule area polygon")
        contours.append([p[1:3] for p in points[1:]])
    if not contours:
        raise Epro2Error("empty rule area")
    poly = Polygon(contours[0], contours[1:])
    if not poly.is_valid or poly.area == 0:
        raise Epro2Error("invalid rule area polygon")
    return poly


def _digest(poly):
    return sha256(to_wkb(normalize(set_precision(poly, GRID)), byte_order=1)).hexdigest()


def _layers(zone, board):
    listed = nodes(zone, "layer") + nodes(zone, "layers")
    if len(listed) != 1:
        raise Epro2Error("ambiguous rule area layers")
    layers = set(listed[0][1:])
    if "*.Cu" in layers:
        layers.remove("*.Cu")
        layers.update(row[1] for row in one(board, "layers")[1:] if str(row[1]).endswith(".Cu"))
    return sorted(layers)


def _passive_zone(board, name):
    found = [z for z in nodes(board, "zone") if str(value(z, "name")).casefold() == name.casefold()]
    if len(found) != 1:
        raise Epro2Error(f"missing or ambiguous rule area {name!r}")
    zone = found[0]
    keepout = one(zone, "keepout")
    categories = {"tracks", "vias", "pads", "footprints", "copperpour"}
    if (not keepout or {str(option[0]) for option in keepout[1:]} != categories
            or any(str(option[1]) != "allowed" for option in keepout[1:])):
        raise Epro2Error(f"rule area {name!r} has unexpected keepout settings")
    return zone


def _convex_inset(polygon, distance):
    """Intersect the inward offset half-planes, retaining the exact support of each straight edge."""
    ring = list(polygon.exterior.coords)[:-1]
    if not polygon.exterior.is_ccw:
        ring.reverse()
    result = ring
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if not result:
            break
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if not length:
            continue
        nx, ny = -dy / length, dx / length

        def offset(point):
            return nx * (point[0] - a[0]) + ny * (point[1] - a[1]) - distance

        kept = []
        previous = result[-1]
        before = offset(previous)
        for point in result:
            after = offset(point)
            if (before < 0) != (after < 0):
                fraction = before / (before - after)
                kept.append(tuple(p + fraction * (q - p) for p, q in zip(previous, point)))
            if after >= 0:
                kept.append(point)
            previous, before = point, after
        result = kept
    return Polygon(result) if len(result) >= 3 else Polygon()


def _band(board, source, distance, outline, *, all_copper=False):
    outer, curves, outline_hash = outline
    area = _zone_geometry(source)
    # A band inside the board cannot stand for an outside edge check. Also
    # exclude sites where chord approximation or a round reflex join can select copper.
    if not outer.covers(area):
        raise Epro2Error("an inward band cannot cover this exterior source scope")
    separation = outer.boundary.distance(area)
    if separation <= KICAD_EDGE_DRC_EPSILON_NM * GRID:
        raise Epro2Error("source area touches the tolerance strip at the outside of the inward band")
    convex = outer.equals(outer.convex_hull)
    if separation <= distance + ARC_ERROR * 2 and (
            not convex or any(arc.distance(area) <= distance + ARC_ERROR * 2 for arc in curves)):
        raise Epro2Error("curved offset near active source area requires native edge clearance")
    # Axis-aligned edges retain their exact nm offset. GEOS also supports a
    # collapsed inset and multiple disjoint interior polygons for narrow necks.
    if convex:
        inset = _convex_inset(outer, distance)
    else:
        resolution = max(1, math.ceil(math.pi / (4 * math.acos(1 - min(1, ARC_ERROR / distance)))))
        inset = outer.buffer(-distance, quad_segs=resolution, join_style="round")
    band = set_precision(outer.difference(inset), GRID)
    if band.geom_type != "Polygon" or not band.is_valid or band.is_empty:
        raise Epro2Error("unrepresentable inward edge band")
    name = f"JLC_EDGEBAND_{value(source, 'name')}_{distance:.6f}" + ('_ALL_CU' if all_copper else '')
    if any(str(value(z, "name")).casefold() == name.casefold() for z in nodes(board, "zone")):
        raise Epro2Error(f"ambiguous edge band name {name!r}")
    zone = deepcopy(source)
    if all_copper:
        copper_layers=sorted(row[1] for row in one(board,'layers')[1:] if str(row[1]).endswith('.Cu'))
        if not copper_layers:
            raise Epro2Error('no enabled copper layers for multilayer PTH band')
        remove(zone,'layer');remove(zone,'layers');set_value(zone,'layers',*copper_layers)
    set_value(zone, "name", name)
    set_value(zone, "uuid", uid(value(source, "uuid"), "edge band", name))
    remove(zone, "polygon")
    for ring in (band.exterior, *band.interiors):
        zone.append(expr("polygon", expr("pts", *(expr("xy", round(x, 6), round(y, 6))
                                                  for x, y in list(ring.coords)[:-1]))))
    row = dict(name=name, source_area=value(source, "name"), layers=_layers(zone, board),
               uuid=value(zone, "uuid"), offset_nm=round(distance * 1e6), direction="inward",
               method="convex support half-planes" if convex else "negative buffer with round joins",
               grid_nm=1, max_chord_error_nm=round(ARC_ERROR * 1e6), outline_group=OUTLINE_GROUP,
               outline_sha256=outline_hash, source_area_sha256=_digest(area), polygon_sha256=_digest(band))
    if all_copper:
        row.update(all_copper=True,source_layers=_layers(source,board))
    return zone, row


def verify_edge_bands(board, report,boundary_report=None):
    if not report or not report["bands"]:
        return
    outline = _outline(board,boundary_report)
    for row in report["bands"]:
        zone = _passive_zone(board, row["name"])
        source = _passive_zone(board, row["source_area"])
        # Independently rebuild from the current source group and stored offset.
        _, current = _band([item for item in board if item is not zone], source, row["offset_nm"] * GRID, outline,
                           all_copper=row.get('all_copper',False))
        if (row != current or row["uuid"] != value(zone, "uuid")
                or row["polygon_sha256"] != _digest(_zone_geometry(zone))
                or row["source_area_sha256"] != _digest(_zone_geometry(source))
                or row["layers"] != _layers(zone, board)
                or (row.get('source_layers') if row.get('all_copper') else row['layers']) != _layers(source, board)):
            raise Epro2Error(f"edge band no longer matches source outline or area: {row['name']}")


def apply_edge_bands(plan, board, settings, cli, work):
    local = [r for r in plan.rules if r["constraint"] == "edge_clearance" and r.get("main_outline", {}).get("source_area")]
    if not local:
        return None
    ids = {id(r) for r in local}
    baseline = replace(plan, rules=[r for r in plan.rules if id(r) not in ids])
    threshold = project_clearance_nm(board, settings, baseline, cli, work)
    report = dict(threshold_nm=threshold, resolver="BOARD.GetMaxClearanceValue", excluded_local_rules=len(local),
                  bands=[], retained_native=[])
    cache = {}
    outline = None
    for rule in local:
        minimum = Decimal(rule["bounds"]["min"])
        if minimum * 1000000 <= threshold:
            continue
        opposite = rule["cell"][1]
        if opposite not in DISALLOW:
            report["retained_native"].append(dict(rule=rule["name"], reason="no verified disallow object type"))
            continue
        info = rule["main_outline"]
        key = info["source_area"], minimum
        if key not in cache:
            try:
                if outline is None:
                    outline = _outline(board)
                zone, record = _band(board, _passive_zone(board, key[0]), float(minimum), outline)
            except Epro2Error as error:
                report["retained_native"].append(dict(rule=rule["name"], reason=str(error)))
                continue
            board.append(zone)
            report["bands"].append(record)
            cache[key] = record
        record = cache[key]
        condition = f"{rowscope(opposite, 'A')} && {info['area_guard']} && A.intersectsArea({quoted(record['name'])})"
        rule.update(constraint="disallow", bounds={"style": DISALLOW[opposite]}, condition=condition,
                    status="MAPPED_EQUIVALENT_FORM", edge_band=record["name"])
    verify_edge_bands(board, report)
    return report


def apply_pad_edge_bands(plan,board,settings,cli,work):
    """Compile only verified PTH-center regional edge rules into all-Cu bands."""
    local=[r for r in plan.rules if r['constraint']=='edge_clearance'
           and r.get('pad_edge_mapping',{}).get('band_candidate')]
    if not local:return None
    identities={id(r) for r in local}
    baseline=replace(plan,rules=[r for r in plan.rules if id(r) not in identities])
    threshold=project_clearance_nm(board,settings,baseline,cli,work)
    report=dict(threshold_nm=threshold,resolver='BOARD.GetMaxClearanceValue',excluded_local_rules=len(local),
                bands=[],retained_native=[],mapped_rules=[])
    cache={};outline=None
    for rule in local:
        minimum=Decimal(rule['bounds']['min'])
        if minimum*1000000<=threshold:continue
        info=rule['pad_edge_mapping']['band_candidate'];key=info['source_area'],minimum
        if key not in cache:
            try:
                if outline is None:outline=_outline(board)
                zone,record=_band(board,_passive_zone(board,key[0]),float(minimum),outline,all_copper=True)
            except Epro2Error as error:
                report['retained_native'].append(dict(rule=rule['name'],reason=str(error)));continue
            board.append(zone);report['bands'].append(record);cache[key]=record
        record=cache[key]
        rule.update(constraint='disallow',bounds={'style':'pad'},
                    condition=f"({info['pad_condition']}) && A.intersectsArea({quoted(record['name'])})",
                    status='MAPPED_EQUIVALENT_FORM',edge_band=record['name'],target_mm=str(minimum))
        rule['pad_edge_mapping']['all_copper_edge_band']=record['name']
        report['mapped_rules'].append(rule['name'])
    verify_edge_bands(board,report)
    return report
