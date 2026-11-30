# 将 EPRO2 的板级数据转换为 KiCad PCB、封装库和对象映射证据。
"""Write KiCad 10.0.6 PCB, footprints, and source-to-target geometry evidence."""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal

from .epro2_artwork import artwork_rings, pcb_text
from .epro2_geometry import LAYERS, LAYER_IDS, arc_mid, layer_name, measure, mil, pad_layers, paths, pcb_xy
from .epro2_geometry import primitives, pts, rotate, single_polygon, stroke, xy
from .epro2_mechanics import edge_reference, plane_parts
from ...kicad.kicad_document import S, nodes, one, value
from ..repair.epro_outline import plan_outline
from ..schematic.board_associations import symbol_link
from ..rules.epro2_map import FILL_GROUP, LINE_GROUP
from ..rules.epro2_mask_artwork import SCOPE as MASK_ARTWORK_SCOPE, artwork_members, restore_circle_aperture
from ..rules.epro2_footprint_regions import prepare_regions, render_region
from ...source.epro2 import Epro2Error
from ...source.epro2_design import LIBRARY, by_parent, component, expr, origin, text_value, title, uid, unique

VERSION = 20260206
GENERATOR = S("jlc2kicad_tool")
RECORD_ERRORS = (ValueError, KeyError, TypeError, IndexError)
FPMETA = {"META", "LAYER", "CANVAS", "ELE_PLACEHOLDER", "RULE", "RULE_SELECTOR", "NET", "ACTIVE_LAYER",
          "PANELIZE", "PRIMITIVE", "PREFERENCE", "SILK_OPTS", "ATTR"}
FOOTPRINT_CONFIGURATION = {"RULE_TEMPLATE", "LAYER_PHYS"}
BOARDMETA = FPMETA | FOOTPRINT_CONFIGURATION | {"PAD_NET", "COMPONENT"}


# 按已支持的源记录格式定位元件实例的焊盘网络记录。
def _pad_net_object(footprint, number, source_id, editor_version):
    matches = [r for r in footprint.records if r.identifier == source_id]
    if len(matches) != 1:
        raise Epro2Error("PAD_NET source object is missing or ambiguous")
    target = matches[0]
    if target.kind == "PAD":
        if target.data["num"] != number:
            raise Epro2Error("PAD_NET does not identify exactly one PAD by source ID and number")
    elif target.kind == "VIA":
        if (editor_version != "3.2.149.88089769" or type(source_id) is not str or not source_id
                or type(number) is not str or number != source_id):
            raise Epro2Error("PAD_NET footprint VIA identity is outside the verified source format")
    else:
        raise Epro2Error("PAD_NET references an unsupported footprint object type")
    return target


# 整理板上元件、焊盘网络和已确认的引脚信号，供板和原理图共用。
def pcb_components(design, evidence):
    doc = design.pcb
    attrs = by_parent(doc)
    instances = {}
    pad_nets = defaultdict(dict)
    ref_signals = defaultdict(set)
    for row in (r for r in doc.records if r.kind == "COMPONENT"):
        try:
            inst = component(design, row, attrs[row.identifier])
            if not inst.ref:
                raise Epro2Error("board component has no Designator")
            fp = design.lookup(inst.footprint, "FOOTPRINT")
            instances[row.identifier] = (inst, fp)
        except RECORD_ERRORS as error:
            evidence.issue(doc, row, str(error))
    seen_bindings = set()
    binding_objects = {}
    for row in (r for r in doc.records if r.kind == "PAD_NET"):
        try:
            _, instance_id, number, pad_id = row.identifier
            inst, fp = instances[instance_id]
            key = instance_id, pad_id
            if key in seen_bindings:
                pad_nets[instance_id].pop(pad_id, None)
                binding_objects.pop(key, None)
                raise Epro2Error("PAD_NET repeats or conflicts with an earlier source object binding")
            seen_bindings.add(key)
            target = _pad_net_object(fp, number, pad_id, design.snapshot.project.get("editorVersion"))
            if not isinstance(row.data, dict) or not isinstance(row.data.get("padNet"), str):
                raise Epro2Error("PAD_NET is missing the source network")
            pad_nets[instance_id][pad_id] = row
            binding_objects[key] = target
        except RECORD_ERRORS as error:
            evidence.issue(doc, row, str(error))
    for (instance_id, pad_id), target in binding_objects.items():
        inst, fp = instances[instance_id]
        row = pad_nets[instance_id][pad_id]
        if target.kind == "PAD" and row.data["padNet"]:
            ref_signals[inst.ref, row.identifier[2]].add(row.data["padNet"])
        elif target.kind == "VIA":
            evidence.record(doc, row, "source footprint VIA network identity",
                            reference=inst.ref, footprint=origin(fp), via=origin(fp, target),
                            source_net=row.data["padNet"], status="SOURCE_IDENTITY_ONLY", native_object_written=False)
    ref_signals = {k: next(iter(nets)) for k, nets in ref_signals.items() if len(nets) == 1}
    return instances, pad_nets, ref_signals


# 生成 KiCad 焊盘，处理焊盘形状、坐标、钻孔、层及阻焊和钢网属性。
def _pad(row, transform, back, rotation, identity, net, *, close_test_paste=False):
    d = row.data
    if d.get("specialPad") or d.get("padType") not in ("NORMAL", "TEST"):
        raise Epro2Error("special padstack layers or pad function needs a verified mapping")
    if any(d.get(k) is not None for k in ("connectMode", "spokeSpace", "spokeWidth", "spokeAngle")):
        raise Epro2Error("pad connection override requires a separately verified mapping")
    center = xy(d, "centerX", "centerY")
    source_angle = measure(d["padAngle"])
    angle = (rotation + (-source_angle if back else source_angle)) % 360
    pshape = d["defaultPad"]
    hole = d.get("hole")
    plated = d.get("plated") is True
    raw = pshape["padType"]
    sides = pad_layers(d["layerId"], hole)
    if back:
        sides = [("B."+layer[2:] if layer.startswith("F.") else
                  "F."+layer[2:] if layer.startswith("B.") else layer) for layer in sides]
    sides = list(sides)
    custom = []
    radius = None
    if raw in ("POLY", "POLYGON"):
        if hole:
            raise Epro2Error("drilled custom-pad polygon needs an independent geometry check")
        # The source polygon is expressed in footprint coordinates. KiCad's
        # primitive is pad-local, with the instance rotation stored on the PAD.
        def pad_point(point):
            a, b = rotate((point[0]-center[0], point[1]-center[1]), -source_angle)
            return pcb_xy((a, -b if back else b))
        polygon = single_polygon(pshape["path"], pad_point)
        from shapely import Point, Polygon
        shape = Polygon(polygon)
        if not shape.contains(Point(0, 0)):
            raise Epro2Error("custom polygon does not contain its electrical pad anchor")
        diameter = round(min(.05, shape.boundary.distance(Point(0, 0))), 6)
        if diameter <= 0:
            raise Epro2Error("custom polygon anchor has no usable size")
        raw_size = diameter, diameter
        target = "custom"
        custom = [expr("options", expr("clearance", S("outline")), expr("anchor", S("circle"))),
                  expr("primitives", expr("gr_poly", pts(polygon), expr("width", 0), expr("fill", S("yes"))))]
    else:
        raw_size = mil(pshape["width"]), mil(pshape["height"])
        if min(raw_size) <= 0:
            raise Epro2Error("non-positive copper pad dimensions")
        if raw == "RECT":
            percentage = measure(pshape.get("radius") or 0)
            if not 0 <= percentage <= 100:
                raise Epro2Error("RECT fillet outside its percent range")
            target = "roundrect" if percentage else "rect"
            radius = percentage/200 if percentage else None
        elif raw == "OVAL" or raw == "ELLIPSE":
            target = "circle" if raw == "ELLIPSE" and raw_size[0] == raw_size[1] else "oval"
        else:
            raise Epro2Error(f"unknown copper pad geometry {raw!r}")
    mode = "smd" if not hole else "thru_hole" if plated else "np_thru_hole"
    drill_center = center
    drill_node = None
    if d.get("unusedInnerLayers"):
        raise Epro2Error("unverified padstack inner layer removal")
    if hole:
        diameter = mil(hole["width"]), mil(hole["height"])
        if min(diameter) <= 0 or hole["holeType"] not in ("ROUND", "SLOT"):
            raise Epro2Error("unverified PAD drill geometry")
        drilling = measure(d.get("relativeAngle", 0)) % 180
        if drilling not in (0, 90):
            raise Epro2Error("nonorthogonal drill needs a separate padstack representation")
        displacement = (measure(d.get("padOffsetX", 0)), measure(d.get("padOffsetY", 0)))
        if drilling == 90:
            diameter = diameter[::-1]
        if not plated and (net or diameter != raw_size or any(displacement) or target not in ("circle", "oval")):
            raise Epro2Error("non-plated hole with separate copper geometry is ambiguous")
        if hole["holeType"] == "ROUND" and diameter[0] != diameter[1]:
            raise Epro2Error("round drill dimensions disagree")
        drill_node = expr("drill", *([S("oval"), *diameter] if hole["holeType"] == "SLOT" else [diameter[0]]))
        if any(displacement):
            # Source locates copper and gives the drill displacement in pad
            # axes. KiCad locates the drill and offsets the copper in pad axes.
            dx, dy = rotate(displacement, source_angle)
            drill_center = center[0]+dx, center[1]+dy
            drill_node.append(expr("offset", mil(-displacement[0]), mil(-displacement[1] if back else displacement[1])))
    node = expr("pad", str(d["num"]), S(mode), S(target),
                expr("at", *transform(drill_center), angle), expr("size", *raw_size))
    if drill_node:
        node.append(drill_node)
    for kind, suffix, target_field in (("Solder", "Mask", "solder_mask_margin"),
                                       ("Paste", "Paste", "solder_paste_margin")):
        top, bottom = (d.get(k+kind+"Expansion") for k in ("top", "bottom"))
        if hole and suffix == "Paste" and (top in (0, None) and bottom in (0, None)):
            continue
        if hole and top != bottom:
            raise Epro2Error(f"asymmetric through-pad {suffix} expansion")
        margin = top if d["layerId"] != 2 else bottom
        if (margin is None and close_test_paste and kind == "Paste" and not hole
                and d["layerId"] in (1, 2) and d["padType"] == "TEST"):
            margin = -1000
        if margin is None:
            continue
        if margin <= -1000:
            sides = [layer for layer in sides if not layer.endswith("."+suffix)]
        else:
            node.append(expr(target_field, mil(margin)))
    node.append(expr("layers", *sides))
    if radius is not None:
        node.append(expr("roundrect_rratio", radius))
    if d["padType"] == "TEST":
        node.append(expr("property", S("pad_prop_testpoint")))
    if net:
        node.append(expr("net", net))
    return [*node, *custom, expr("uuid", identity)]


# 为独立焊盘生成局部封装载体，保留网络、位置和钻孔属性。
def _standalone_pad(doc, row, offset, net, *, close_test_paste=False):
    d = row.data
    center = xy(d, "centerX", "centerY")
    layer = "B.Cu" if d["layerId"] == 2 else "F.Cu"
    identity = uid(doc.uuid, "standalone pad", row.identifier)
    name = "Board_Pad_" + identity
    board, library = None, None
    for mounted in (False, True):
        key = identity if mounted else uid(identity, "library")
        fp = expr("footprint", f"{LIBRARY}:{name}" if mounted else name)
        if not mounted:
            fp.extend([expr("version", VERSION), expr("generator", GENERATOR)])
        fp.extend([expr("layer", layer), expr("uuid", key)])
        if mounted:
            fp.append(expr("at", *pcb_xy(center, offset)))
            if d.get("locked"):
                fp.append(expr("locked", S("yes")))
        fp.append(expr("attr", S("through_hole" if d.get("hole") else "smd"), S("board_only"), S("exclude_from_bom")))
        for field, display in (("Reference", "PAD-" + identity if mounted else "REF**"),
                               ("Value", name), ("Datasheet", ""), ("Description", "")):
            fp.append(_field(field, display, "B.Fab" if layer == "B.Cu" else "F.Fab", uid(key, field)))
        fp.append(_pad(row, lambda p: pcb_xy((p[0]-center[0], p[1]-center[1])),
                       False, 0, uid(key, "pad"), net if mounted else "", close_test_paste=close_test_paste))
        if mounted:
            board = fp
        else:
            library = fp
    return name, board, library


def _shape(kind, start, end, angle, transform, prefix, layer, width, identity, *, filled=False):
    if kind == "circle":
        geometry = [expr("center", *transform(start)), expr("end", *transform(end))]
    else:
        geometry = [expr("start", *transform(start)), expr("end", *transform(end))]
        if kind == "arc":
            geometry.insert(1, expr("mid", *transform(arc_mid(start, end, angle))))
    filling = [expr("fill", S("yes" if filled else "no"))] if kind == "circle" else []
    return expr(f"{prefix}_{kind}", *geometry, stroke(width), *filling,
                expr("layer", layer), expr("uuid", identity))


# 将源线、弧、填充等图形映射成相应层上的 KiCad 图元。
def _graphic(row, transform, prefix, layer, identity, net="", *, retraces=None):
    d = row.data
    result = []
    if row.kind == "POLY":
        for j, path in enumerate(paths(d["path"])):
            # A round-capped silk stroke with coincident endpoints is a dot.
            if (layer in ("F.SilkS", "B.SilkS") and not net and len(path) == 5
                    and path[2] == "L" and path[:2] == path[-2:] and measure(d["width"]) > 0):
                dot = xy({"x": path[0], "y": path[1]})
                edge = (dot[0]+d["width"]/2, dot[1])
                result.append(_shape("circle", dot, edge, 0, transform, prefix, layer, 0,
                                     uid(identity, j, 0), filled=True))
                continue
            for i, (kind, a, b, angle) in enumerate(primitives(path)):
                result.append(_shape(kind, a, b, angle, transform, prefix, layer, mil(d["width"]),
                                     uid(identity, j, i)))
    elif row.kind in ("FILL", "TEARDROP"):
        if row.kind == "FILL" and (d.get("fillStyle") != "SOLID" or d.get("isBridgingCopper")):
            raise Epro2Error("unverified FILL style or bridging semantics")
        if len(paths(d["path"])) == 1 and paths(d["path"])[0][0] == "CIRCLE":
            kind, a, b, angle = next(primitives(paths(d["path"])[0]))
            result.append(_shape(kind, a, b, angle, transform, prefix, layer, 0 if layer != "Edge.Cuts" else .05,
                                 identity, filled=layer != "Edge.Cuts"))
        else:
            ring = single_polygon(d["path"], transform, retraces=retraces)
            result.append(expr(f"{prefix}_poly", pts(ring), stroke(), expr("fill", S("yes")),
                               expr("layer", layer), expr("uuid", identity)))
    else:
        raise Epro2Error(f"unsupported PCB graphic {row.kind}")
    if net:
        if not layer.endswith(".Cu") or prefix != "gr":
            raise Epro2Error("net on an unsupported PCB graphic scope")
        for item in result:
            item.append(expr("net", net))
    return result


def _field(key, text, layer, identity, *, position=(0, 0), angle=0, size=(1, 1), width=.15, hidden=True):
    text_width, text_height = size
    effect = expr("effects", expr("font", expr("size", text_height, text_width), expr("thickness", width)))
    if hidden:
        effect.append(expr("hide", S("yes")))
    return expr("property", key, str(text), expr("at", *position, angle), expr("layer", layer),
                expr("uuid", identity), effect)


# 从明确的源层定义分配位号层，并检查目标用户层占用情况。
def _designator_layers(doc, instances, layer_node):
    """Resolve placed ATTR layer IDs in board space, independently of footprint side."""
    requested = {field.data.get("layerId") for inst, _ in instances.values()
                 if (field := inst.fields.get("Designator")) is not None}
    for footprint in {fp.uuid: fp for _, fp in instances.values() if fp is not None}.values():
        requested.update(r.data.get("layerId") for r in footprint.records if r.kind == "ATTR"
                         and r.data.get("key") == "Designator" and r.data.get("valueVisible") is True)
    declared = [r.data for r in doc.records if r.kind == "LAYER" and r.data.get("layerId") in requested]
    result = {3: "F.SilkS", 4: "B.SilkS", 9: "F.Fab", 10: "B.Fab"}
    # User.1 through User.7 are already reserved by the fixed layer map.
    entries = {entry[1]: entry for entry in layer_node[1:]}
    used_names = {name.casefold() for name in entries}
    used_names.update(f"user.{i}" for i in range(1, 46))
    custom = sorted((d for d in declared if d.get("layerType") == "CUSTOM"),
                    key=lambda d: d["layerId"])
    slot = 8
    for d in custom:
        source_id, alias = d["layerId"], d.get("layerName")
        existing = LAYERS.get(source_id)
        name = existing or f"User.{slot}"
        if (type(source_id) is not int or source_id in result or d.get("use") is not True
                or not isinstance(alias, str) or not alias.strip()
                or (alias.casefold() in used_names and alias != name)
                or (existing and not existing.startswith("User.")) or (not existing and slot > 45)):
            raise Epro2Error(f"Ambiguous or unsupported custom Designator layer declaration: {d}")
        result[source_id] = name
        used_names.add(alias.casefold())
        if existing:
            entries[name].append(alias)
        else:
            layer_node.append([37 + 2*slot, name, S("user"), alias])
            slot += 1
    return result


# 用同一写入过程生成项目封装和板上实例，按实例上下文写入位置、网络和关联。
def _footprint(doc, name, evidence, *, inst=None, nets=None, link=None, board_offset=(0, 0), renames=None,
               designator_layers=None, close_test_paste=False,
               reference_edges=None, slot_members=None, region_context=None, via_context=None):
    canvas = unique(doc, "CANVAS").data
    anchor = xy(canvas, "originX", "originY")
    board = inst is not None
    data = inst.row.data if board else {}
    identity = uid(doc.uuid, "library") if not board else uid(inst.row.identifier, "board-footprint", nets[0])
    side = data.get("layerId", 1)
    if side not in (1, 2):
        raise Epro2Error(f"unverified component side {side}")
    back = side == 2
    rotation = measure(data.get("angle", 0)) % 360
    renames = renames or {}
    ref, target_value = (inst.ref, text_value(inst.attrs, "Value") or text_value(inst.attrs, "Name") or title(doc)
                         ) if board else ("REF**", name)
    attrs = inst.attrs if board else {}
    if link:
        target_value = link["value"]
        attrs = link["attrs"]
    layer = layer_name(1, back=back)

    def transform(point):
        x, y = point[0]-anchor[0], point[1]-anchor[1]
        return pcb_xy((x, -y if back else y))

    fp = expr("footprint", f"{LIBRARY}:{name}" if board else name)
    if not board:
        fp.extend([expr("version", VERSION), expr("generator", GENERATOR)])
    fp.extend([expr("layer", layer), expr("uuid", identity)])
    if board:
        fp.append(expr("at", *pcb_xy(xy(data), board_offset), rotation))
    if link:
        fp.extend([expr("path", link["path"]), expr("sheetname", link["page"])])
    fp_type = "through_hole" if any(r.kind == "PAD" and r.data.get("hole") for r in doc.records) else "smd"
    flags = [S(fp_type)]
    if board and inst.attrs.get("Add into BOM") in ("no", False):
        flags.append(S("exclude_from_bom"))
    fp.append(expr("attr", *flags))
    if board:
        reference_row = inst.fields.get("Designator")
    else:
        fields = [r for r in doc.records if r.kind == "ATTR" and r.data.get("key") == "Designator"]
        reference_row = fields[0] if len(fields) == 1 else None
        if len(fields) > 1:
            evidence.issue(doc, fields[0], "ambiguous library Designator", source_lines=[r.line for r in fields])
    view = reference_row.data if reference_row else {}
    side_silk, fab = layer_name(3, back=back), layer_name(9, back=back)
    prop_pos, prop_angle = (0, -2), rotation
    if board and view.get("x") is not None and view.get("y") is not None:
        x, y = xy(data)
        dx, dy = rotate((view["x"]-x, view["y"]-y), -rotation)
        prop_pos = pcb_xy((dx, dy))
        prop_angle = measure(view.get("angle") or 0) % 360
    size = float(view.get("fontSize") or 45)
    ref_layer = side_silk
    ref_visible = view.get("valueVisible")
    ref_id = uid(identity, "ref")
    if not board and ref_visible:
        source_layer = view.get("layerId")
        ref_layer = (designator_layers or {3: "F.SilkS", 4: "B.SilkS", 9: "F.Fab", 10: "B.Fab"}).get(source_layer)
        if ref_layer is None or view.get("x") is None or view.get("y") is None:
            evidence.issue(doc, reference_row, "unresolved visible library Designator layer or position",
                           source_attributes=view)
            ref_layer, ref_visible = fab, False
        else:
            prop_pos = transform(xy(view))
            prop_angle = measure(view.get("angle") or 0) % 360
    if board and designator_layers is not None and view:
        source_layer = view.get("layerId")
        ref_layer = designator_layers.get(source_layer)
        if ref_layer is None:
            # Keep the mandatory reference and the source record for inspection.
            # An unresolved display layer cannot supply manufacturing artwork.
            evidence.issue(nets[2], inst.fields["Designator"], "Unresolved Designator display layer",
                           reference=ref, source_attributes=view)
            ref_layer = fab
        else:
            evidence.record(nets[2], inst.fields["Designator"], "placed reference field",
                            reference=ref, uuid=ref_id, source_layer=source_layer, layer=ref_layer)
    fp.append(_field("Reference", ref, ref_layer, ref_id, position=prop_pos, angle=prop_angle,
                     size=(mil(size*.55), mil(size*.6)), width=mil(float(view.get("strokeWidth") or 6)),
                     hidden=not ref_visible))
    fp.append(_field("Value", target_value, fab, uid(identity, "value"), position=(0, 2), angle=rotation))
    # Empty mandatory fields are materialized on a native save. Supply their
    # identities while writing, so native save does not generate random UUIDs.
    for key, text in (("Datasheet", text_value(attrs, "Datasheet")), ("Description", "")):
        fp.append(_field(key, text, fab, uid(identity, key), angle=rotation))
    fp.extend(_field(key, text_value(attrs, key), fab, uid(identity, key), angle=rotation)
              for key in ("Manufacturer", "Manufacturer Part", "Supplier", "Supplier Part",
                          "JLCPCB Part Class") if text_value(attrs, key))
    fp_slot_ids = []
    fp_mask_ids = []
    for row in doc.records:
        if row.kind in FOOTPRINT_CONFIGURATION:
            if not board:
                evidence.record(doc, row, "footprint document configuration", scope="owning PCB defines board rules and stack")
            continue
        if row.kind in FPMETA:
            continue
        ident = uid(identity, row.identifier)
        if row.kind=='VIA' and via_context and (doc.uuid,row.identifier) in via_context['prepared']:
            continue  # Materialized after the ordinary VIA rule-calculation view.
        try:
            if row.kind == "PAD":
                net_row = nets[1].get(row.identifier) if board else None
                netname = (net_row.data["padNet"] if net_row else row.data.get("netName", "")) if board else ""
                if board and not net_row:
                    raise Epro2Error("board component pad has no exact source PAD_NET identity")
                mapped = renames.get(netname, netname)
                fp.append(_pad(row, transform, back, rotation, ident, mapped, close_test_paste=close_test_paste))
                if board:
                    evidence.record(nets[2], net_row, "footprint pad net", uuid=ident, reference=ref,
                                    footprint=origin(doc), pad=origin(doc, row), number=row.data["num"],
                                    source_net=netname, target_net=mapped, source_component_identity=inst.identity,
                                    local_at=one(fp[-1], "at")[1:],
                                    source_pad_center=xy(row.data, "centerX", "centerY"))
                else:
                    evidence.record(doc, row, "library pad", uuid=ident, number=row.data["num"])
            elif row.kind in ("POLY", "FILL"):
                source_layer = row.data["layerId"]
                multi = source_layer == 12
                target_layer = "Edge.Cuts" if multi else layer_name(source_layer, back=back)
                proof = (reference_edges or {}).get(row.identifier)
                if proof is not None:
                    target_layer = fab
                if multi and (row.kind != "FILL" or row.data.get("netName")
                              or len(paths(row.data["path"])) != 1 or paths(row.data["path"])[0][0] != "CIRCLE"):
                    raise Epro2Error("unverified multilayer footprint geometry")
                retraces = [] if target_layer in ("F.SilkS", "B.SilkS", "F.Fab", "B.Fab") else None
                gp = _graphic(row, transform, "fp", target_layer, ident, retraces=retraces)
                mask_ids = artwork_members(doc, row, gp, evidence)
                restore_circle_aperture(doc, row, gp, mask_ids, evidence)
                fp_mask_ids.extend(mask_ids)
                fp.extend(gp)
                if multi and proof is None:
                    fp_slot_ids.extend(value(n, "uuid") for n in gp if str(n[0]) == "fp_circle")
                if board and multi and proof is None and slot_members is not None:
                    slot_members.extend(value(n, "uuid") for n in gp if str(n[0]) == "fp_circle")
                    evidence.record(doc, row, "source circular slot contour", reference=ref,
                                    layer=target_layer, uuids=[value(n, "uuid") for n in gp],
                                    source_semantics="SOLID FILL on multilayer loads as Slot Region, SAFE row 8")
                if proof is not None and board:
                    evidence.record(doc, row, "redundant footprint outline reference", reference=ref,
                                    layer=target_layer, uuids=[value(n, "uuid") for n in gp], proof=proof)
                if not board:
                    evidence.record(doc, row, "library footprint graphic", layer=target_layer,
                                    uuids=[value(n, "uuid") for n in gp], zero_area_retrace_proof=retraces)
                    if multi:
                        evidence.issue(doc, row, "multilayer circular machining contour preserved as Edge.Cuts",
                                       critical=False, impact="source FILL does not establish drill classification")
            elif row.kind == 'REGION':
                render_region(doc, row, fp, anchor, back, rotation, region_context, evidence)
            else:
                raise Epro2Error(f"unsupported footprint object {row.kind}")
        except RECORD_ERRORS as error:
            if row.kind == 'REGION' and region_context is not None:
                region_context['blocked'].append({**origin(doc, row), 'reference':ref, 'reason':str(error)})
            evidence.issue(doc, row, str(error), reference=ref)
    if fp_slot_ids:
        from ..rules.epro2_slots import SLOT_SCOPE
        fp.append(expr("group", SLOT_SCOPE, expr("uuid", uid(identity, "SLOT_SCOPE")),
                       expr("members", *fp_slot_ids)))
    if fp_mask_ids:
        fp.append(expr("group", MASK_ARTWORK_SCOPE, expr("uuid", uid(identity, MASK_ARTWORK_SCOPE)),
                       expr("members", *fp_mask_ids)))
    return fp


# 将源铺铜或禁布区的轮廓和适用属性写成 KiCad zone。
def _zone(row, transform, layer, net, identity, *, keepout=None):
    d = row.data
    if keepout is None:
        if d.get("pourType", {}).get("pourType") != "SOLID" or type(d.get("keepIsland")) is not bool:
            raise Epro2Error("unverified pour style or island policy")
        if type(d.get("order")) is not int or not 0 <= d["order"] <= 500:
            raise Epro2Error("POUR order outside supported priority range")
    ring = single_polygon(d["path"], transform)
    zone = expr("zone", expr("uuid", identity))
    zone.append(expr("layers", *layer) if isinstance(layer, (list, tuple)) else expr("layer", layer))
    if net:
        zone.append(expr("net", net))
    if d.get("name"):
        zone.append(expr("name", str(d["name"])))
    if keepout is None:
        fineness = measure(d["pourType"]["fineness"])
        if fineness < 0:
            raise Epro2Error("POUR fineness is negative")
        # Source 3.2.149 getComponent sets optimization=(fineness != 0).
        # Zero disables narrow-web optimization; it is a valid solid pour.
        # KiCad retains a zero min_thickness and skips width-based erosion.
        minimum = mil(fineness)
        if fineness > 0 and minimum == 0:
            raise Epro2Error("POUR fineness is below the target coordinate resolution")
        zone.append(expr("priority", 500-d["order"]))
    else:
        minimum = .1
        keys = {"tracks": "TRACK", "vias": "VIA", "pads": None, "footprints": "COMPONENT"}
        allowed = [expr(k, S("not_allowed" if flag in keepout else "allowed")) for k, flag in keys.items()]
        allowed.append(expr("copperpour", S("not_allowed" if keepout & {"COPPER", "FILL", "PLANE"} else "allowed")))
        zone.append(expr("keepout", *allowed))
    zone.extend([expr("hatch", S("edge"), .5), expr("connect_pads", expr("clearance", 0)),
                 expr("min_thickness", minimum),
                 expr("fill", expr("thermal_gap", .3), expr("thermal_bridge_width", .3),
                      expr("island_removal_mode", 1 if d.get("keepIsland") else 0)),
                 expr("polygon", pts(ring))])
    if d.get("locked"):
        zone.append(expr("locked", S("yes")))
    return zone


# 从源板启用的层生成 KiCad 层表，并保留有证据的层映射。
def _board_layers(doc):
    layers = {r.identifier[1]: r for r in doc.records if r.kind == "LAYER" and r.data.get("use")}
    inner = sorted(i for i in layers if layers[i].data.get("layerType") in ("SIGNAL", "PLANE"))
    if (not {1, 2}.issubset(layers) or inner != list(range(15, 15+len(inner)))
            or len(inner) % 2):
        raise Epro2Error("board copper layers do not form a supported contiguous even stack")
    order = [1, *inner, 2]
    entries = [[LAYER_IDS[layer_name(i)], layer_name(i), S("power" if layers[i].data.get("layerType") == "PLANE"
                                                          else "signal")] for i in order]
    entries += [[num, name, S("user")] for name, num in LAYER_IDS.items() if not name.endswith(".Cu")]
    return expr("layers", *entries), [layer_name(i) for i in order], inner


# 将支持的源板框写成 Edge.Cuts 图元并记录对应关系。
def _outline(doc, offset, evidence, centerlines):
    rows = [r for r in doc.records if r.kind == "POLY" and r.data.get("layerId") == 11]
    v = []
    for r in rows:
        if r.data.get("polyType") != "BOARD_OUTLINE" or len(paths(r.data["path"])) != 1:
            raise Epro2Error(f"ambiguous board-outline scope at line {r.line}")
        v.append(["POLY", r.identifier, 0, r.data.get("netName"), 11, r.data["width"], paths(r.data["path"])[0], 0])
    if not v:
        raise Epro2Error("source PCB has no explicit board outline")
    planned, report = plan_outline(v)
    if report["status"] == "blocked":
        evidence.issue(doc, None, report["reason"], outline=report)
        planned = v
    for row in rows:
        evidence.record(doc, row, "Edge.Cuts", layer="Edge.Cuts")
    for row in planned:
        path = [float(x) if isinstance(x, Decimal) else x for x in row[6]]
        for i, (kind, a, b, angle) in enumerate(primitives(path)):
            centerlines.append((kind, a, b, angle))
            yield _shape(kind, a, b, angle, lambda p: pcb_xy(p, offset), "gr", "Edge.Cuts",
                         .05, uid(doc.uuid, "outline", row[1], i))
    evidence.outline = report


# 读取源过孔的阻焊盖油设置，供过孔写入使用。
def via_tenting(source):
    sides = []
    for side, key in (("front", "topSolderExpansion"), ("back", "bottomSolderExpansion")):
        margin = source.get(key)
        if margin is None:
            continue
        if margin != -1000:
            raise Epro2Error("unverified via-local mask opening size")
        sides.append(expr(side, S("yes")))
    return [expr("tenting", *sides)] if sides else []


# 根据经过验证的内层铜环设置选择 KiCad 的过孔层和 padstack 表达。
def _via_land_options(source, inner_layers, *, partial_policy=None):
    hidden = source.get("unusedInnerLayers", [])
    if not isinstance(hidden, list) or any(type(layer) is not int for layer in hidden):
        raise Epro2Error("VIA unusedInnerLayers requires a list of source layer IDs")
    hidden_ids = set(hidden)
    enabled_ids = set(inner_layers)
    if len(hidden_ids) != len(hidden) or not hidden_ids <= enabled_ids:
        raise Epro2Error("VIA unusedInnerLayers contains duplicate or inactive inner layer IDs")
    if not hidden_ids:
        return []
    # KiCad keeps the plated barrel and end lands, with no flash on any
    # intermediate layer even when that layer has same-net copper near it.
    if hidden_ids == enabled_ids:
        return [expr("start_end_only", S("yes"))]
    from .epro2_via_lands import fixed_partial_padstack
    return fixed_partial_padstack(source, inner_layers, partial_policy)


# 组装整板及其项目封装，并返回铺铜对象和供规则映射使用的放置证据。
def render_board(design, instances, pad_nets, links, fp_names, renames, evidence, *, via_land_policy=None, via_context=None,
                 close_test_paste=False):
    doc = design.pcb
    layer_node, copper, inner_layers = _board_layers(doc)
    designator_layers = _designator_layers(doc, instances, layer_node)
    origin_ = unique(doc, "CANVAS").data
    # Positive display coordinates with a margin. This rigid transform is
    # recorded and all quantities are from source data, including the anchor.
    segments = [g for row in doc.records if row.kind == "POLY" and row.data.get("layerId") == 11
                for path in paths(row.data["path"]) for g in primitives(path)]
    raw_points = [pcb_xy(p) for _, a, b, _ in segments for p in (a, b)]
    if not raw_points:
        raise Epro2Error("source PCB has no outline geometry")
    offset = tuple(round(10-min(p[i] for p in raw_points), 6) for i in range(2))
    thickness = round(sum(measure(r.data["thickness"]) for r in doc.records if r.kind == "LAYER_PHYS")*.0254, 6)
    if thickness <= 0:
        raise Epro2Error("source PCB has no verified positive physical thickness")
    board = expr("kicad_pcb", expr("version", VERSION), expr("generator", GENERATOR),
                 expr("general", expr("thickness", thickness)), expr("paper", "A4"), layer_node,
                 expr("setup", expr("pad_to_mask_clearance", 0)))
    centerlines = []
    outline_shapes = list(_outline(doc, offset, evidence, centerlines))
    board.extend(outline_shapes)
    outline_rows = [r for r in doc.records if r.kind == "POLY" and r.data.get("layerId") == 11]
    main_outline = []
    if (len(outline_rows) == 1 and not outline_rows[0].data.get("groupId")
            and evidence.outline["status"] == "no_change" and evidence.outline["all_degrees_two"]
            and all(str(shape[0]) in ("gr_line", "gr_arc") for shape in outline_shapes)):
        main_outline = [value(shape, "uuid") for shape in outline_shapes]
    reference_edges = edge_reference(instances, centerlines, offset)
    planes = {r.identifier[1] for r in doc.records if r.kind == "LAYER" and r.data.get("layerType") == "PLANE"}
    declared_nets = {r.identifier[1] for r in doc.records if r.kind == "NET"}
    footprints, pour_ids, grouped = {}, {}, defaultdict(list)
    region_context = prepare_regions(design, instances, copper)
    slot_members = []
    claims = Counter((inst.identity, inst.ref, fpdoc.uuid) for inst, fpdoc in instances.values()
                     if inst.identity)
    for id_, (inst, fpdoc) in instances.items():
        name = fp_names[fpdoc.uuid]
        if name not in footprints:
            footprints[name] = _footprint(fpdoc, name, evidence, reference_edges=reference_edges.get(fpdoc.uuid),
                                          region_context=region_context, via_context=via_context,
                                          designator_layers=designator_layers, close_test_paste=close_test_paste)
        matches = [item for item in links.get(inst.identity, ()) if inst.identity and item["ref"] == inst.ref
                   and item["footprint"] == inst.footprint]
        link = symbol_link(matches)
        if len(matches) > 1 and link is None:
            evidence.issue(doc, inst.row, "ambiguous explicit PCB-to-schematic link", candidates=matches)
        elif not link:
            evidence.issue(doc, inst.row, "PCB-to-schematic source identity has no matching symbol",
                           critical=False, reference=inst.ref, source_unique_id=inst.identity)
        elif claims[inst.identity, inst.ref, fpdoc.uuid] > 1:
            evidence.issue(doc, inst.row, "multiple source PCB instances claim the same schematic component",
                           critical=False, reference=inst.ref, source_unique_id=inst.identity,
                           source_channel=inst.attrs.get("Channel ID"), source_symbol=link["source"])
        try:
            fp = _footprint(fpdoc, name, evidence, inst=inst, nets=(doc.uuid, pad_nets[id_], doc), link=link,
                            board_offset=offset, renames=renames, reference_edges=reference_edges.get(fpdoc.uuid),
                            slot_members=slot_members, region_context=region_context, via_context=via_context,
                            designator_layers=designator_layers, close_test_paste=close_test_paste)
            board.append(fp)
            evidence.record(doc, inst.row, "footprint instance", uuid=value(fp, "uuid"), reference=inst.ref,
                            source_footprint=origin(fpdoc), target_library_id=fp[1],
                            source_position=xy(inst.row.data), target_position=one(fp, "at")[1:],
                            schematic=link["source"] if link else None)
        except RECORD_ERRORS as error:
            evidence.issue(doc, inst.row, str(error))
    if via_land_policy and via_land_policy.get("enabled"):
        from ..rules.epro2_outline_clearance import _pad_encloses_drill
        if any(str(p[2]) == "thru_hole" and not _pad_encloses_drill(p)
               for fp in nodes(board, "footprint") for p in nodes(fp, "pad")):
            via_land_policy.update(enabled=False, reason="fixed barrel representation needs verified PTH land enclosure of its drill")
    for row in doc.records:
        if row.kind in BOARDMETA:
            if row.kind == "PANELIZE" and row.data.get("on"):
                evidence.issue(doc, row, "enabled manufacturing panel pattern has no direct mapping")
            continue
        d = row.data
        ident = uid(doc.uuid, row.kind, row.identifier)

        def transform(p):
            return pcb_xy(p, offset)

        try:
            source_net = d.get("netName") or ""
            net = renames.get(source_net, source_net)
            layer_id = d.get("layerId")
            layer = None if layer_id is None or layer_id == 12 else layer_name(layer_id)
            if row.kind in ("LINE", "ARC"):
                if layer not in copper or not source_net or measure(d["width"]) <= 0:
                    raise Epro2Error("track requires an enabled copper layer, resolved net and positive width")
                a, b = xy(d, "startX", "startY"), xy(d, "endX", "endY")
                if a == b:
                    raise Epro2Error("zero-length trace")
                if row.kind == "ARC" and d.get("arcType") != "DOT":
                    raise Epro2Error("unverified ARC point encoding")
                obj = expr("segment" if row.kind == "LINE" else "arc",
                           expr("start", *transform(a)), expr("end", *transform(b)),
                           expr("width", mil(d["width"])), expr("layer", layer), expr("net", net), expr("uuid", ident))
                if row.kind == "ARC":
                    obj.insert(2, expr("mid", *transform(arc_mid(a, b, d["angle"]))))
                if d.get("locked"):
                    obj.append(expr("locked", S("yes")))
                board.append(obj)
                evidence.record(doc, row, str(obj[0]), uuid=ident, layer=layer, net=net,
                                source_start=a, source_end=b, target_start=transform(a), target_end=transform(b))
            elif row.kind == "VIA":
                size, drill = mil(d["viaDiameter"]), mil(d["holeDiameter"])
                if d["viaType"] != "NORMAL" or not 0 < drill <= size:
                    raise Epro2Error("unverified nonthrough via or diameter")
                tenting = via_tenting(d)
                lands = _via_land_options(d, inner_layers, partial_policy=via_land_policy)
                obj = expr("via", expr("at", *transform(xy(d, "centerX", "centerY"))), expr("size", size),
                           expr("drill", drill), expr("layers", copper[0], copper[-1]), *lands, *tenting,
                           expr("uuid", ident))
                if net:
                    obj.append(expr("net", net))
                if d.get("locked"):
                    obj.append(expr("locked", S("yes")))
                board.append(obj)
                evidence.record(doc, row, "through via", uuid=ident, net=net, diameter_mm=size, drill_mm=drill,
                                target_position=one(obj, "at")[1:], source_position=xy(d, "centerX", "centerY"),
                                **({"start_end_only": True, "hidden_source_inner_layers": sorted(inner_layers)}
                                   if lands and str(lands[0][0]) == "start_end_only" else {}),
                                **({"fixed_partial_land_mask": True,
                                    "hidden_source_inner_layers": sorted(d["unusedInnerLayers"]),
                                    "barrel_only_diameter_mm": drill,
                                    "representation": "custom via padstack, no annular copper after drilling"}
                                   if lands and str(lands[0][0]) == "padstack" else {}),
                                **({"tenting": [str(side[0]) for side in tenting[0][1:]]} if tenting else {}))
            elif row.kind == "PAD":
                if source_net and source_net not in declared_nets:
                    raise Epro2Error("standalone PAD references an undeclared network")
                name, obj, template = _standalone_pad(doc, row, offset, net, close_test_paste=close_test_paste)
                if name in footprints:
                    raise Epro2Error("ambiguous standalone PAD carrier ID")
                footprints[name] = template
                board.append(obj)
                pad = one(obj, "pad")
                evidence.record(doc, row, "board-only pad", uuid=value(pad, "uuid"), carrier=value(obj, "uuid"),
                                reference=name, layer=d["layerId"], number=d["num"], net=net,
                                source_position=xy(d, "centerX", "centerY"), carrier_at=value(obj, "at"),
                                local_drill_at=one(pad, "at")[1:], footprint_library=name)
            elif row.kind == "LAYER_FILL":
                source_layer = row.identifier[1]
                if source_layer not in planes or layer_name(source_layer) not in copper:
                    raise Epro2Error("LAYER_FILL has no enabled source plane")
                shapes = []
                covered = []
                layer = layer_name(source_layer)
                for fill_id, fill_net, parts, metrics in plane_parts(d["fill"], transform):
                    if fill_net not in declared_nets:
                        raise Epro2Error("LAYER_FILL references an undeclared network")
                    mapped = renames.get(fill_net, fill_net)
                    ids = [uid(ident, fill_id, j) for j in range(len(parts))]
                    shapes.extend(expr("gr_poly", pts(part), stroke(), expr("fill", S("yes")),
                                       expr("layer", layer), expr("net", mapped), expr("uuid", key))
                                  for part, key in zip(parts, ids))
                    covered.append({"source_id": fill_id, "net": mapped, "uuids": ids, **metrics})
                board.extend(shapes)
                # Planes are fixed copper. The SAFE row selector separates
                # them from FILL/TEARDROP, whose source class is row 6.
                evidence.record(doc, row, "fixed inner-plane fill", layer=layer, fills=covered)
            elif row.kind == "FILL" and layer_id == 12:
                if (source_net or d.get("fillStyle") != "SOLID" or d.get("isBridgingCopper")
                        or len(paths(d["path"])) != 1):
                    raise Epro2Error("layer-12 FILL is not a verified single machining contour")
                path, = paths(d["path"])
                single_polygon(d["path"], transform)
                shapes = [_shape(kind, a, b, angle, transform, "gr", "Edge.Cuts", mil(d["width"]),
                                 uid(ident, j))
                          for j, (kind, a, b, angle) in enumerate(primitives(path, close=True))]
                board.extend(shapes)
                slot_members.extend(value(obj, "uuid") for obj in shapes if str(obj[0]) == "gr_circle")
                evidence.record(doc, row, "non-plated routed contour", layer="Edge.Cuts",
                                uuids=[value(obj, "uuid") for obj in shapes])
            elif row.kind == "POLY" and layer_id in planes and not net and d.get("polyType") == "NORMAL":
                reference = _graphic(row, transform, "gr", "Dwgs.User", ident)
                board.extend(reference)
                evidence.record(doc, row, "negative-plane separation line", layer="Dwgs.User",
                                source_layer=layer, uuids=[value(obj, "uuid") for obj in reference],
                                copper_authority="source LAYER_FILL")
            elif row.kind in ("POLY", "FILL", "TEARDROP"):
                if layer_id in planes:
                    raise Epro2Error("negative-plane artwork needs a verified subtractive mapping")
                if row.kind == "POLY" and layer_id == 11:
                    continue
                if layer is None or (row.kind == "TEARDROP" and (layer not in copper or not net)):
                    raise Epro2Error("invalid graphic layer or unnetted teardrop")
                shapes = _graphic(row, transform, "gr", layer, ident, net)
                mask_ids = artwork_members(doc, row, shapes, evidence)
                restore_circle_aperture(doc, row, shapes, mask_ids, evidence)
                if mask_ids:
                    grouped[MASK_ARTWORK_SCOPE].extend(mask_ids)
                if net:
                    group = LINE_GROUP if row.kind == "POLY" else FILL_GROUP
                    grouped[group].extend(value(shape, "uuid") for shape in shapes)
                board.extend(shapes)
                evidence.record(doc, row, "fixed copper graphic" if net else "fixed graphic",
                                net=net, layer=layer, uuids=[value(obj, "uuid") for obj in shapes])
            elif row.kind == "STRING":
                board.append(pcb_text(d, layer, transform, ident))
                evidence.record(doc, row, "editable PCB text", layer=layer, uuid=ident,
                                font=d["fontFamily"], source_anchor=xy(d))
                if d["fontFamily"] != "default":
                    evidence.issue(doc, row, "native text uses named font with local renderer",
                                   critical=False, impact="source font glyph outlines are not embedded")
            elif row.kind == "IMAGE":
                rings = artwork_rings(d, layer, transform)
                uuids = [uid(ident, i) for i in range(len(rings))]
                board.extend(expr("gr_poly", pts(ring), stroke(), expr("fill", S("yes")), expr("layer", layer),
                                  expr("uuid", key)) for ring, key in zip(rings, uuids))
                evidence.record(doc, row, "vector artwork", layer=layer, uuids=uuids)
            elif row.kind == "GROUP":
                continue  # Group members are resolved after all PCB objects have been written.
            elif row.kind == "POUR":
                if layer not in copper:
                    raise Epro2Error("POUR is not on an enabled copper layer")
                board.append(_zone(row, transform, layer, net, ident))
                pour_ids[row.identifier] = ident
                evidence.record(doc, row, "editable zone", uuid=ident, layer=layer, net=net, name=d["name"])
            elif row.kind == "REGION":
                flags = set(d["prohibitType"])
                if d["regionType"] != "PROHIBIT" or not flags or flags - {"TRACK", "VIA", "COPPER", "FILL", "PLANE", "COMPONENT"}:
                    raise Epro2Error("unknown or unsupported REGION keepout scope")
                target_layers = copper if layer_id == 12 else [layer]
                if any(k not in copper for k in target_layers):
                    raise Epro2Error("unverified non-copper keepout scope")
                board.append(_zone(row, transform, target_layers, "", ident, keepout=flags))
                evidence.record(doc, row, "keepout rule area", uuid=ident, layers=target_layers, applies_to=sorted(flags))
            elif row.kind == "POURED":
                evidence.issue(doc, row, "source cached fill not projected into KiCad zone cache", critical=False,
                               impact="editable POUR outline and rules are written, then original KiCad refills",
                               source_owner=row.identifier[1], fill_parts=len(d.get("pourFill") or []))
            elif row.kind == "DIMENSION":
                evidence.issue(doc, row, "source dimension annotation has no verified mapping",
                               critical=False, source_fields=d)
            else:
                raise Epro2Error(f"unknown PCB object {row.kind}")
        except RECORD_ERRORS as error:
            details = {"status": "BLOCKED", "source_via_fields": d,
                       "enabled_source_inner_layers": inner_layers} if row.kind == "VIA" else {}
            evidence.issue(doc, row, str(error), **details)
    reserved = {uuid for ids in grouped.values() for uuid in ids}
    by_source = {t["record"]: t for t in evidence.objects if t["document"] == doc.uuid and t["type"] != "PAD_NET"}
    for group in (row for row in doc.records if row.kind == "GROUP"):
        members = []
        omitted = []
        for row in doc.records:
            if not isinstance(row.data, dict) or row.data.get("groupId") != group.identifier:
                continue
            found = by_source.get(row.identifier, {})
            key = found.get("carrier") or found.get("uuid")
            ids = [key] if key else found.get("uuids", [])
            if not ids or reserved.intersection(ids):
                omitted.append(row.identifier)
            else:
                members.extend(ids)
        if members:
            board.append(expr("group", group.data["groupName"], expr("uuid", uid(doc.uuid, "GROUP", group.identifier)),
                              expr("members", *members)))
        evidence.record(doc, group, "editor group", members=members, unmapped_members=omitted)
        if omitted:
            evidence.issue(doc, group, "group membership conflicts with target rule groups or unsupported primitives",
                           critical=False, source_members=omitted)
    for name, ids in grouped.items():
        board.append(expr("group", name, expr("uuid", uid(doc.uuid, name)), expr("members", *ids)))
    return board, footprints, pour_ids, {"source_canvas_origin": xy(origin_, "originX", "originY"),
                                          "scale_mm_per_mil": .0254, "offset_mm": offset, "y_sign": -1,
                                          "copper_layers": copper, "thickness_mm": thickness,
                                          "main_outline_members": main_outline,
                                          "circular_slot_members": slot_members,
                                          **({'footprint_region_context':region_context} if region_context is not None else {})}
