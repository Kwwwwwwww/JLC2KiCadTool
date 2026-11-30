"""Build editable KiCad sheets and a project symbol library from V3 records."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from html import unescape
from .board_associations import anonymous_names, placed_library
from math import dist, floor

from ..pcb.epro2_geometry import SCH_UNIT, measure, rotate, stroke, xy
from ...kicad.kicad_document import S
from ...source.epro2 import Epro2Error
from ...source.epro2_design import LIBRARY, attr_rows, by_parent, component, expr, meta, origin, text_value, title, uid

VERSION = 20260306
LIB_VERSION = 20251024
GENERATOR = S("jlc2kicad_tool")
NORMAL, NET_FLAG, NET_PORT, SHEET_FRAME, NONE_ELECTRIC, SHORT = 2, 18, 19, 20, 21, 22
PIN_TYPES = {"IN": "input", "OUT": "output", "BI": "bidirectional", "Power": "power_in",
             "Undefined": "unspecified", "PASSIVE": "passive", None: "unspecified"}
PIN_SHAPES = {"NONE": "line", "INVERTED": "inverted", "CLOCK": "clock",
              "INVERTED_CLOCK": "inverted_clock"}
PASS_THROUGH = {"META", "CANVAS", "ELE_PLACEHOLDER", "GROUP", "ATTR", "PART", "WIRE", "COMPONENT"}
SOURCE_FIELDS = ("Manufacturer", "Manufacturer Part", "Supplier", "Supplier Part", "JLCPCB Part Class")


def position(raw, shift=(0, 0)):
    return tuple(round(p*SCH_UNIT + d, 6) for p, d in zip(raw, shift))


def symbol_point(raw):
    return position((raw[0], -raw[1]))


def symbol_origin(doc):
    rows = [r for r in doc.records if r.kind == "CANVAS"]
    if not rows:
        return (0, 0)  # The source editor's default symbol canvas origin.
    if len(rows) != 1:
        raise Epro2Error(f"ambiguous SYMBOL CANVAS origin in {doc.uuid}")
    row, = rows
    try:
        return xy(row.data, "originX", "originY")
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise Epro2Error(f"invalid SYMBOL CANVAS origin at line {row.line}") from error


def symbol_local(point, anchor):
    return point[0] - anchor[0], point[1] - anchor[1]


def effects(size=1.27, *, hide=False, justify=()):
    result = expr("effects", expr("font", expr("size", size, size)))
    if justify:
        result.append(expr("justify", *(S(x) for x in justify)))
    if hide:
        result.append(expr("hide", S("yes")))
    return result


def property_(name, text, at=(0, 0), *, hidden=True, size=1.27):
    return expr("property", name, unescape(str(text)), expr("at", *at, 0), effects(size, hide=hidden))


def sheet_document(id_, *children, page="A4"):
    paper = expr("paper", *page) if isinstance(page, tuple) else expr("paper", page)
    return expr("kicad_sch", expr("version", VERSION), expr("generator", GENERATOR),
                expr("uuid", id_), paper, *children)


def angle90(value):
    value = measure(value) % 360
    if value % 90:
        raise Epro2Error(f"nonorthogonal schematic rotation {value}")
    return int(value)


def place_pin(local, instance):
    data = instance.row.data
    # Schematic source coordinates have Y increasing down. Rotate the graphics
    # CCW on the page, then mirror horizontally around the instance origin.
    dx, dy = rotate(local, -angle90(data["rotation"]))
    if data.get("isMirror"):
        dx = -dx
    a, b = xy(data)
    return round(a+dx, 6), round(b+dy, 6)


@dataclass(frozen=True)
class Pin:
    row: object
    unit: int
    number: str
    name: str
    point: tuple
    length: float
    angle: int
    kind: str
    shape: str
    name_visible: bool
    number_visible: bool
    number_record: object | None

    def sexpr(self, power_net):
        return expr("pin", S("power_in" if power_net else self.kind), S(self.shape),
                    expr("at", *symbol_point(self.point), self.angle),
                    expr("length", round(self.length*SCH_UNIT, 6)),
                    expr("name", power_net or self.name,
                         effects(1.0 if self.name_visible else .0254)),
                    expr("number", self.number, effects(1.0 if self.number_visible else .0254)))


def symbol_parts(doc):
    return {r.identifier: i for i, r in enumerate((r for r in doc.records if r.kind == "PART"), 1)}


def symbol_pins(doc, parts, anchor, overrides=None):
    parents = by_parent(doc)
    result = []
    for row in (r for r in doc.records if r.kind == "PIN"):
        d = row.data
        attrs = {**attr_rows(parents[row.identifier]), **(overrides or {}).get(row.identifier, {})}

        def field(keys):
            item = next((attrs[key] for key in keys if key in attrs), None)
            return (str(item.data.get("value") or ""), bool(item.data.get("valueVisible"))) if item else ("", False)

        name, nv = field(("Pin Name", "NAME"))
        number, pv = field(("Pin Number", "NUMBER"))
        typ, _ = field(("Pin Type", "TYPE"))
        part = d.get("partId") or (next(iter(parts)) if len(parts) == 1 else None)
        if part not in parts or (typ or None) not in PIN_TYPES or d.get("pinShape") not in PIN_SHAPES:
            raise Epro2Error(f"unverified pin part, type, or shape at SYMBOL line {row.line}")
        length = measure(d["length"])
        if length < 0:
            raise Epro2Error(f"negative schematic pin length at line {row.line}")
        result.append(Pin(row, parts[part], number, name, symbol_local(xy(d), anchor), length, angle90(d["rotation"]),
                          PIN_TYPES[typ or None], PIN_SHAPES[d["pinShape"]], nv, pv,
                          attrs.get("Pin Number") or attrs.get("NUMBER")))
    return result


def graphic(row, transform):
    d = row.data
    style = expr("fill", expr("type", S("none")))
    width = round(measure(d.get("strokeWidth") or 0)*SCH_UNIT, 6)
    shape_stroke = stroke(width)
    if row.kind == "RECT":
        if any(d.get(k) for k in ("rotation", "radiusX", "radiusY")):
            raise Epro2Error("rotated or rounded schematic rectangle")
        return expr("rectangle", expr("start", *transform(xy(d, "dotX1", "dotY1"))),
                    expr("end", *transform(xy(d, "dotX2", "dotY2"))), shape_stroke, style)
    if row.kind == "CIRCLE":
        return expr("circle", expr("center", *transform(xy(d, "centerX", "centerY"))),
                    expr("radius", round(measure(d["radius"])*SCH_UNIT, 6)), shape_stroke, style)
    if row.kind == "ARC":
        raw = [xy(d, k+"X", k+"Y") for k in ("start", "refer", "end")]
        return expr("arc", *(expr(k, *transform(p)) for k, p in zip(("start", "mid", "end"), raw)),
                    shape_stroke, style)
    if row.kind in ("POLY", "LINE"):
        points = ([xy(d, "startX", "startY"), xy(d, "endX", "endY")] if row.kind == "LINE" else
                  [xy(p) for p in d["points"]])
        if len(points) < 2:
            raise Epro2Error("graphic polyline has fewer than two points")
        if d.get("closed") and points[-1] != points[0]:
            points.append(points[0])
        return expr("polyline", expr("pts", *(expr("xy", *transform(p)) for p in points)), shape_stroke, style)
    if row.kind == "TEXT":
        size = max(.254, float(d.get("fontSize") or 7)*SCH_UNIT*.6)
        align = (d.get("align") or "").split("_")
        justify = tuple(v.lower() for v in align if v in ("LEFT", "RIGHT", "TOP", "BOTTOM"))
        return expr("text", unescape(str(d["value"])), expr("at", *transform(xy(d)), angle90(d["rotation"])),
                    effects(round(size, 6), justify=justify))
    raise Epro2Error(f"unsupported schematic graphic {row.kind}")


@dataclass
class Placed:
    doc: object
    instance: object
    symbol: object
    name: str
    kind: int
    unit: int
    parts: dict
    pins: list
    origin: tuple
    special: str = ""

    @property
    def uuid(self):
        return uid(self.doc.uuid, "component", self.instance.row.identifier)

    @property
    def active_pins(self):
        return [pin for pin in self.pins if pin.unit == self.unit]


def placed_components(design, page, parents, names, evidence, pinless=()):
    items = []
    for row in (r for r in page.records if r.kind == "COMPONENT"):
        try:
            inst = component(design, row, parents[row.identifier])
            doc = design.lookup(inst.symbol, "SYMBOL")
            parts = symbol_parts(doc)
            part = row.data.get("partId") or (next(iter(parts)) if len(parts) == 1 else None)
            if part not in parts:
                raise Epro2Error(f"unknown or ambiguous symbol unit {part!r} within {doc.uuid}")
            kind = meta(doc)["docType"]
            if kind not in (NORMAL, NET_FLAG, SHEET_FRAME, NONE_ELECTRIC, SHORT):
                scope = "hierarchical port/block requires source sheet-interface evidence"
                raise Epro2Error(f"unverified symbol type {kind}: {scope}")
            angle90(row.data["rotation"])
            xy(row.data)
            pin_overrides = {}
            for r in doc.records:
                if r.kind != "PIN":
                    continue
                candidates = [a for k in (f"{row.identifier}-{r.identifier}", f"{row.identifier}{r.identifier}")
                              for a in parents.get(k, []) if a.data.get("key") != "NO_CONNECT"]
                if candidates:
                    pin_overrides[r.identifier] = attr_rows(candidates)
            anchor = symbol_origin(doc)
            pins = symbol_pins(doc, parts, anchor, pin_overrides)
            if kind == NORMAL and not pins and not (
                    (page.uuid, row.identifier) in pinless and len(parts) == 1
                    and not any(r.kind == "PIN" for r in doc.records) and any(r.kind == "CIRCLE" for r in doc.records)):
                raise Epro2Error(f"electrical symbol {doc.uuid} has no pins")
            active = [p for p in pins if p.unit == parts[part]]
            if kind == NORMAL and any(not p.number for p in active):
                raise Epro2Error(f"unnumbered electrical pin in {doc.uuid}")
            if kind in (NET_FLAG, SHORT) and len(active) != {NET_FLAG: 1, SHORT: 2}[kind]:
                raise Epro2Error("unexpected pin count for net flag or short symbol")
            special = ""
            name = names[doc.uuid]
            if kind == NET_FLAG:
                # Instance global-name/name override precedes the device default.
                own = {k: field.data.get("value") for k, field in inst.fields.items()}
                special = (text_value({**inst.attrs, **own}, "Global Net Name") if own.get("Global Net Name") else
                           text_value({**inst.attrs, **own}, "Name") if own.get("Name") else
                           text_value(inst.attrs, "Global Net Name") or text_value(inst.attrs, "Name") or title(doc))
                if not special:
                    raise Epro2Error("net flag has no source network name")
            if pin_overrides:
                name += "-" + uid(page.uuid, row.identifier, "pin-overrides").split("-")[0]
            if inst.footprint:
                design.lookup(inst.footprint, "FOOTPRINT")
            items.append(Placed(page, inst, doc, name, kind, parts[part], parts, pins, anchor, special))
        except (ValueError, KeyError, TypeError) as error:
            evidence.issue(page, row, str(error))
    return items


@dataclass(frozen=True)
class Edge:
    row: object
    a: tuple
    b: tuple
    owner: str


def on_segment(p, a, b):
    if not (min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and
            min(a[1], b[1]) <= p[1] <= max(a[1], b[1])):
        return False
    return abs((p[0]-a[0])*(b[1]-a[1]) - (p[1]-a[1])*(b[0]-a[0])) <= 1e-7


class Nets:
    def __init__(self):
        self.parent = {}

    def root(self, node):
        if node not in self.parent:
            self.parent[node] = node
        while (parent := self.parent[node]) != node:
            self.parent[node] = self.parent[parent]
            node = parent
        return self.parent[node]

    def join(self, a, b):
        self.parent[self.root(a)] = self.root(b)


def interior_wire_crossing(point, edges, junctions):
    return point not in junctions and len({edge.owner for edge in edges
                                           if on_segment(point, edge.a, edge.b)}) > 1


def wire_label_anchor(point, owned, edges, junctions):
    if not interior_wire_crossing(point, edges, junctions):
        return point
    # A KiCad label attaches at its visible anchor. Keep it close to the
    # source text, along its own WIRE, without splitting a crossing WIRE.
    nearby = ((point[0]-5, point[1]), (point[0]+5, point[1]),
              (point[0], point[1]-5), (point[0], point[1]+5))
    candidates = set()
    for edge in owned:
        if on_segment(point, edge.a, edge.b):
            candidates.update((edge.a, edge.b))
            candidates.update(p for p in nearby if on_segment(p, edge.a, edge.b))
    return min((p for p in candidates if not interior_wire_crossing(p, edges, junctions)),
               key=lambda p: (dist(point, p), p))


def wire_data(doc, parents, items, evidence):
    wires = {r.identifier: r for r in doc.records if r.kind == "WIRE"}
    segments = defaultdict(list)
    collapsed = defaultdict(list)
    shapes = []
    for r in doc.records:
        if r.kind == "LINE" and r.data.get("lineGroup"):
            owner = r.data["lineGroup"]
            if owner not in wires:
                evidence.issue(doc, r, "LINE.lineGroup does not resolve to a WIRE")
                continue
            a, b = (tuple(round(c, 6) for c in xy(r.data, start, end)) for start, end in
                    (("startX", "startY"), ("endX", "endY")))
            if a == b:
                collapsed[owner].append((r, a))
            else:
                segments[owner].append(Edge(r, a, b, owner))
        elif r.kind not in PASS_THROUGH:
            shapes.append(r)
    label_points = {place_pin(pin.point, item.instance) for item in items for pin in item.active_pins}
    all_edges = [edge for group in segments.values() for edge in group]
    junctions = label_points | {p for edge in all_edges for p in (edge.a, edge.b)}
    for row in doc.records:
        if (row.kind == "ATTR" and row.data.get("key") == "NET" and row.data.get("value")
                and row.data.get("parentId") not in wires):
            evidence.issue(doc, row, "NET attribute does not identify a source WIRE",
                           wire=row.data.get("parentId"))
    labels = []
    for key, row in wires.items():
        try:
            attrs = attr_rows(parents[key])
        except Epro2Error as error:
            evidence.issue(doc, row, str(error))
            continue
        net = attrs.get("NET")
        group = segments[key]
        points = {p for _, p in collapsed[key]}
        if not group:
            if not points:
                evidence.issue(doc, row, "WIRE has neither source segments nor a discrete attachment point")
                continue
            if not net or not net.data.get("value"):
                if len(points) == 1 and next(iter(points)) in label_points and not attrs:
                    evidence.record(doc, row, "zero-length marker without NET or wire extent",
                                    at=next(iter(points)), line_records=[origin(doc, r) for r, _ in collapsed[key]])
                    for line, p in collapsed[key]:
                        evidence.record(doc, line, "no geometric extent or NET", source_point=p)
                    continue
                evidence.issue(doc, row, "zero-length WIRE has no unambiguous electrical interpretation")
                continue
            if any(p not in label_points and not any(on_segment(p, e.a, e.b) for e in all_edges) for p in points):
                evidence.issue(doc, row, "point-net WIRE has no pin or wire at its source position")
                continue
            if any(interior_wire_crossing(p, all_edges, junctions) for p in points):
                evidence.issue(doc, row, "point-net WIRE cannot identify one WIRE at its internal crossing",
                               points=sorted(points))
                continue
            for p in sorted(points):
                labels.append((str(net.data["value"]), p, net, bool(net.data.get("valueVisible")), key))
            for line, p in collapsed[key]:
                evidence.record(doc, line, "point net attachment", source_point=p, source_net=net.data["value"])
            evidence.record(doc, row, "point net assignment at existing pin or wire",
                            attribute=origin(doc, net), points=sorted(points),
                            line_records=[origin(doc, r) for r, _ in collapsed[key]])
            continue
        if net is None or not net.data.get("value"):
            evidence.record(doc, row, "unnamed editable wire geometry",
                            line_records=[origin(doc, x.row) for x in group])
            continue
        d = net.data
        pos = (d.get("x"), d.get("y"))
        if all(type(v) in (int, float) for v in pos):
            pos = tuple(round(v, 6) for v in pos)
        if not all(type(v) in (int, float) for v in pos) or not any(
                on_segment(pos, edge.a, edge.b) for edge in group):
            pos = group[0].a
        anchor = wire_label_anchor(pos, group, all_edges, junctions)
        if anchor != pos:
            evidence.record(doc, net, "label anchored on its own WIRE near a nonconnecting crossing",
                            wire=key, source_point=pos, target_source_point=anchor,
                            source_net=d["value"])
            pos = anchor
        labels.append((str(d["value"]), pos, net, bool(d.get("valueVisible")), key))
        evidence.record(doc, row, "editable wire geometry with source NET",
                        attribute=origin(doc, net), line_records=[origin(doc, x.row) for x in group])
    for p in items:
        if p.kind == NET_FLAG:
            a, = p.active_pins
            labels.append((p.special, place_pin(a.point, p.instance), p.instance.row, False, "flag"))
        if p.kind == SHORT:
            a, b = [place_pin(pin.point, p.instance) for pin in p.active_pins]
            if a == b:
                evidence.issue(doc, p.instance.row, "short-symbol pins are coincident")
            else:
                segments[p.instance.row.identifier].append(Edge(p.instance.row, a, b, p.instance.row.identifier))
    # If one WIRE uses multiple line fragments, its NET identity applies to each
    # fragment. A second rendering pass omits redundant hidden labels.
    labels.extend((net, edge.a, row, False, owner) for net, _, row, _, owner in list(labels) if owner != "flag"
                  for edge in segments[owner])
    return [edge for group in segments.values() for edge in group], labels, shapes


def edge_nodes(edge, points):
    return sorted((p for p in points if on_segment(p, edge.a, edge.b)))


def topology(pages, evidence, pcb_pin_nets):
    """Build the source pin partition independently of KiCad's netlist export."""
    raw = Nets()
    merged = Nets()
    page_graphs = {}
    for doc, items, edges, labels, _ in pages:
        pins = [(p, pin, place_pin(pin.point, p.instance)) for p in items if p.kind == NORMAL
                for pin in p.active_pins]
        points = {q for edge in edges for q in (edge.a, edge.b)}
        points.update(q for _, q, _, _, _ in labels)
        points.update(q for _, _, q in pins)
        split = [(edge, edge_nodes(edge, points)) for edge in edges]
        for _, coordinates in split:
            for a, b in zip(coordinates, coordinates[1:]):
                raw.join((doc.uuid, a), (doc.uuid, b))
        for name, at_, _, _, _ in labels:
            merged.join(("NET", name), raw.root((doc.uuid, at_)))
        page_graphs[doc.uuid] = pins, split
    names = defaultdict(set)
    votes = defaultdict(Counter)
    for doc, _, _, labels, _ in pages:
        for name, p, _, _, _ in labels:
            names[merged.root(raw.root((doc.uuid, p)))].add(name)
        for comp, pin, p in page_graphs[doc.uuid][0]:
            net = pcb_pin_nets.get((comp.instance.ref, pin.number))
            if net:
                votes[merged.root(raw.root((doc.uuid, p)))][net] += 1
    preferred = {g: max(candidates, key=lambda n: (votes[g][n], n)) for g, candidates in names.items()}
    # Supplemental evidence for both nets' naming records and every SHORT edge.
    details = defaultdict(list)
    for doc, _, edges, labels, _ in pages:
        seen = set()
        for _, p, row, _, _ in labels:
            if row.line not in seen:
                details[merged.root(raw.root((doc.uuid, p)))].append({**origin(doc, row), "source_point": p,
                                                                     "value": row.data.get("value"),
                                                                     "field": row.data.get("key", "Global Net Name")})
                seen.add(row.line)
        for edge in edges:
            g = merged.root(raw.root((doc.uuid, edge.a)))
            details[g].append({**origin(doc, edge.row), "start": edge.a, "end": edge.b, "owner": edge.owner})
    return raw, merged, page_graphs, names, preferred, details


def lib_symbol(placed, name, power_net, evidence):
    doc = placed.symbol
    lib = expr("symbol", name, expr("in_bom", S("no" if placed.kind != NORMAL else "yes")),
               expr("on_board", S("no" if placed.kind != NORMAL else "yes")))
    if power_net:
        lib.extend([expr("power", S("global")), expr("pin_numbers", expr("hide", S("yes"))),
                    expr("pin_names", expr("hide", S("yes")))])
    ref = "#PWR" if power_net else "#FRAME" if placed.kind != NORMAL else "U"
    lib.extend([property_("Reference", ref), property_("Value", power_net or title(doc)),
                property_("Footprint", ""), property_("Datasheet", "")])
    graphics = defaultdict(list)
    fallback = next(iter(placed.parts)) if len(placed.parts) == 1 else None

    def transform(point):
        return symbol_point(symbol_local(point, placed.origin))

    for row in doc.records:
        if row.kind in PASS_THROUGH or row.kind == "PIN":
            continue
        try:
            part = row.data.get("partId") or fallback
            if part not in placed.parts:
                raise Epro2Error("symbol graphic lacks a unique PART")
            graphics[placed.parts[part]].append(graphic(row, transform))
            evidence.record(doc, row, "editable symbol graphic")
        except (ValueError, KeyError, TypeError) as error:
            evidence.issue(doc, row, str(error), critical=False, impact="symbol artwork")
    for unit in placed.parts.values():
        lib.append(expr("symbol", f"{name}_{unit}_1", *graphics[unit],
                        *(pin.sexpr(power_net) for pin in placed.pins if pin.unit == unit)))
    return lib


def instance_node(design, component_, name, ref, value_, footprint, shift):
    placed = component_
    inst = placed.instance
    d = inst.row.data
    at_ = position(xy(d), shift)
    on_board = "yes" if placed.kind == NORMAL and inst.attrs.get("Convert to PCB") not in ("no", False) else "no"
    in_bom = "yes" if placed.kind == NORMAL and inst.attrs.get("Add into BOM") not in ("no", False) else "no"
    sym = expr("symbol", expr("lib_id", f"{LIBRARY}:{name}"),
               expr("at", *at_, angle90(d["rotation"])), expr("unit", placed.unit),
               expr("in_bom", S(in_bom)), expr("on_board", S(on_board)), expr("dnp", S("no")),
               expr("uuid", placed.uuid))
    if d.get("isMirror"):
        sym.append(expr("mirror", S("y")))
    for key, text, source_key in (("Reference", ref, "Designator"), ("Value", value_, "Value"),
                                  ("Footprint", footprint, "Footprint"),
                                  ("Datasheet", text_value(inst.attrs, "Datasheet"), "Datasheet")):
        field = inst.fields.get(source_key) or (inst.fields.get("Name") if key == "Value" else None)
        data = field.data if field else {}
        at_field = ((data.get("x"), data.get("y")) if data.get("x") is not None else None)
        show = bool(data.get("valueVisible")) and not ref.startswith("#")
        if not field and key in ("Reference", "Value") and placed.kind == NORMAL:
            show = True
        loc = (position(at_field, shift) if at_field and at_field[1] is not None else
               (at_[0], round(at_[1]+(-2 if key == "Reference" else 2), 6)))
        sym.append(property_(key, text, loc, hidden=not show))
    sym.extend(property_(key, text_value(inst.attrs, key), at_) for key in SOURCE_FIELDS
               if text_value(inst.attrs, key))
    sym.extend(expr("pin", pin.number, expr("uuid", uid(placed.uuid, pin.row.identifier))) for pin in placed.active_pins)
    sym.append(expr("instances", expr("project", "project", expr("path", design.sheet_path(placed.doc),
                   expr("reference", ref), expr("unit", placed.unit)))))
    return sym


def render_schematic(design, symbol_names, fp_names, renames, pcb_pin_nets, evidence, *, board_claims=None, unsafe_names=(), pinless=()):
    pages = []
    for doc in design.pages:
        parents = by_parent(doc)
        items = placed_components(design, doc, parents, symbol_names, evidence, pinless)
        edges, labels, graphics = wire_data(doc, parents, items, evidence)
        pages.append((doc, items, edges, labels, graphics))
    raw, merged, graphs, names, preferred, sources = topology(pages, evidence, pcb_pin_nets)
    members = defaultdict(set)
    anchors = {}
    pin_groups = defaultdict(set)
    placements = defaultdict(list)
    for doc, _, _, _, _ in pages:
        ports, splits = graphs[doc.uuid]
        wired = {p for _, points in splits for p in points}
        for item, pin, point in ports:
            group = merged.root(raw.root((doc.uuid, point)))
            if item.instance.attrs.get("Convert to PCB") not in ("no", False):
                key = (item.instance.ref, pin.number)
                members[group].add(key)
                pin_groups[key].add(group)
            if point in wired:
                anchors.setdefault(group, (doc.uuid, point))
    reserved = set(unsafe_names)
    reserved.update(pcb_pin_nets.get(pin) for pin, groups in pin_groups.items() if len(groups) > 1)
    reserved.update(name for aliases in names.values() for name in aliases)
    reserved.update(renames.get(name, name) for name in tuple(reserved))
    inferred = anonymous_names({g: pins for g, pins in members.items() if g in anchors and g not in preferred},
                               pcb_pin_nets, reserved, renames)
    preferred.update(inferred)
    for _, items, _, _, _ in pages:
        for item in items:
            if item.kind == NORMAL:
                placements[item.instance.identity, item.instance.ref].append(item)
    board_claims = {key: claim for key, claim in (board_claims or {}).items()
                    if key in placements and len({p.unit for p in placements[key]}) == len(placements[key])
                    and len({(p.instance.footprint, p.instance.symbol, p.instance.attrs.get("Device"))
                             for p in placements[key]}) == 1}
    root_items = []
    library, files = {}, {}
    links = defaultdict(list)
    terminals, page_report = [], []
    anonymous = 0
    for i, (doc, items, edges, labels, graphics) in enumerate(pages, 1):
        sheetid = uid(doc.uuid, "sheet")
        filename = f"sheet_{i:02d}.kicad_sch"
        page_name = title(doc)
        sheet_path = design.sheet_path(doc)
        sx, sy = 20, 15+15*i
        root_items.append(expr("sheet", expr("at", sx, sy), expr("size", 70, 9), stroke(),
                               expr("fill", expr("color", 0, 0, 0, 0)), expr("uuid", sheetid),
                               property_("Sheetname", page_name, (sx, sy-1), hidden=False),
                               property_("Sheetfile", filename, (sx, sy+10), hidden=False),
                               expr("instances", expr("project", "project",
                                    expr("path", "/" + design.root, expr("page", str(i+1)))))))
        evidence.record(doc, None, filename, sheet_path=sheet_path, title=page_name)
        ports, splits = graphs[doc.uuid]
        coords = [p for e in edges for p in (e.a, e.b)] + [xy(x.instance.row.data) for x in items]
        shift = tuple(round(5.08-floor(min((p[a] for p in coords), default=0)/5)*5*SCH_UNIT, 6)
                      for a in range(2))
        size = tuple(round(max((position(p, shift)[a] for p in coords), default=0)+10.16, 6) for a in range(2))
        cache = {}
        content = []
        adjacent = defaultdict(set)
        groups_covered = set()
        used_segments = set()
        for edge, points in splits:
            ids = []
            for j, (a, b) in enumerate(zip(points, points[1:])):
                if (a, b) in used_segments:
                    continue
                used_segments.add((a, b))
                adjacent[a].add(b)
                adjacent[b].add(a)
                ident = uid(doc.uuid, edge.row.identifier, "wire", j)
                ids.append(ident)
                content.append(expr("wire", expr("pts", expr("xy", *position(a, shift)),
                                                 expr("xy", *position(b, shift))), stroke(), expr("uuid", ident)))
            evidence.record(doc, edge.row, "wire" if edge.row.kind == "LINE" else "short across two source pins",
                            uuids=ids, source_start=edge.a, source_end=edge.b)
        for point, neighbours in adjacent.items():
            if len(neighbours) > 2:
                content.append(expr("junction", expr("at", *position(point, shift)), expr("diameter", 0),
                                    expr("color", 0, 0, 0, 0), expr("uuid", uid(doc.uuid, "junction", point))))
        for item in items:
            inst = item.instance
            if item.kind == SHORT:
                continue
            name, ref, power_net = item.name, inst.ref, ""
            if item.kind == NET_FLAG:
                g = merged.root(raw.root((doc.uuid, place_pin(item.active_pins[0].point, inst))))
                power_net = renames.get(preferred[g], preferred[g])
                groups_covered.add(raw.root((doc.uuid, place_pin(item.active_pins[0].point, inst))))
                name += "-" + uid(item.symbol.uuid, power_net).split("-")[0]
            if not ref:
                anonymous += 1
                ref = ("#PWR" if power_net else "#FRAME" if item.kind != NORMAL else "U?") + str(anonymous)
                if item.kind == NORMAL:
                    evidence.issue(doc, inst.row, "unannotated electrical symbol", critical=False, target_reference=ref)
            placed_fp = placed_library(inst, board_claims or {})
            fp = f"{LIBRARY}:{fp_names[placed_fp]}" if placed_fp else ""
            if placed_fp != inst.footprint:
                evidence.record(doc, inst.row, "placed board footprint", source_library=inst.footprint,
                                placed_library=placed_fp, reference=inst.ref)
            value_ = power_net or text_value(inst.attrs, "Value") or text_value(inst.attrs, "Name") or title(item.symbol)
            if name not in library:
                library[name] = lib_symbol(item, name, power_net, evidence)
            if name not in cache:
                cache[name] = [S("symbol"), f"{LIBRARY}:{name}", *library[name][2:]]
            content.append(instance_node(design, item, name, ref, value_, fp, shift))
            evidence.record(doc, inst.row, "symbol", uuid=item.uuid, reference=inst.ref, target_reference=ref,
                            source_symbol=origin(item.symbol), source_device=origin(inst.device) if inst.device else None,
                            unit=item.unit, pin_count=len(item.active_pins), library_id=f"{LIBRARY}:{name}")
            if item.kind == NORMAL:
                links[inst.identity].append({"path": sheet_path+"/"+item.uuid, "ref": inst.ref,
                                            "footprint": placed_fp, "value": value_, "attrs": inst.attrs,
                                            "unit": item.unit, "symbol": item.symbol.uuid,
                                            "page": page_name, "source": origin(doc, inst.row)})
        label_ids = set()
        for group, net in inferred.items():
            page_id, point = anchors[group]
            if page_id == doc.uuid:
                target = renames.get(net, net)
                content.append(expr("global_label", target, expr("shape", S("passive")),
                                    expr("at", *position(point, shift), 0), effects(.889, justify=("left",)),
                                    expr("uuid", uid(page_id, "board-net-label", point))))
                evidence.record(doc, None, "anonymous wire named from identical board pad membership",
                                source_net=net, target_net=target, source_point=point, pins=sorted(members[group]))
        for name, p, attr, visible, owner in sorted(labels, key=lambda row: (not row[3], row[2].line, row[1])):
            physical = raw.root((doc.uuid, p))
            if owner == "flag" or ((physical in groups_covered) and not visible):
                continue
            g = merged.root(physical)
            canonical = preferred[g]
            key = (canonical, p)
            if key in label_ids:
                continue
            label_ids.add(key)
            groups_covered.add(physical)
            text = renames.get(canonical, canonical)
            content.append(expr("global_label", text, expr("shape", S("passive")), expr("at", *position(p, shift), 0),
                                effects(.889, justify=("left",)), expr("uuid", uid(doc.uuid, attr.identifier, "net", p))))
            evidence.record(doc, attr, "global label", source_net=name, canonical_net=canonical, target_net=text)
        marked = defaultdict(list)
        for row in (r for r in doc.records if r.kind == "ATTR" and r.data.get("key") == "NO_CONNECT"
                    and r.data.get("value") == "yes"):
            matches = [(comp, pin, p) for comp, pin, p in ports if row.data.get("parentId") in
                       (f"{comp.instance.row.identifier}-{pin.row.identifier}",
                        f"{comp.instance.row.identifier}{pin.row.identifier}")]
            if len(matches) != 1 or xy(row.data) != matches[0][2]:
                evidence.issue(doc, row, "no-connect marker does not identify one pin at its source position")
                continue
            comp, pin, p = matches[0]
            marked[comp.instance.row.identifier, pin.row.identifier].append(origin(doc, row))
            content.append(expr("no_connect", expr("at", *position(p, shift)), expr("uuid", uid(doc.uuid, row.identifier))))
            evidence.record(doc, row, "no_connect", point=p)
        for comp, pin, p in ports:
            g = merged.root(raw.root((doc.uuid, p)))
            aliases = sorted(names[g])
            terminals.append({"ref": comp.instance.ref, "pin": pin.number, "name": pin.name, "unit": pin.unit,
                              "page": page_name, "source_component": origin(doc, comp.instance.row),
                              "source_pin": origin(comp.symbol, pin.row),
                              "source_pin_number": {**origin(comp.symbol, pin.number_record),
                                                    "key": pin.number_record.data["key"], "value": pin.number}
                              if pin.number_record else None,
                              "source_component_identity": comp.instance.identity, "source_point": p,
                              "source_pcb_net": pcb_pin_nets.get((comp.instance.ref, pin.number)),
                              "source_group": repr(g), "source_aliases": aliases, "source_net": preferred.get(g),
                              "target_net": renames.get(preferred.get(g), preferred.get(g)),
                              "marked_no_connect": bool(marked.get((comp.instance.row.identifier, pin.row.identifier))),
                              "no_connect_markers": marked.get((comp.instance.row.identifier, pin.row.identifier), [])})
        for row in graphics:
            try:
                g = graphic(row, lambda p: position(p, shift))
                content.append([*g, expr("uuid", uid(doc.uuid, row.identifier, "graphic"))])
                evidence.record(doc, row, "schematic graphic")
            except (ValueError, KeyError, TypeError) as error:
                evidence.issue(doc, row, str(error),
                               critical=row.kind not in ("TEXT", "RECT", "CIRCLE", "ARC", "POLY", "OBJ"))
        files[filename] = sheet_document(uid(doc.uuid, "screen"), expr("title_block", expr("title", page_name)),
                                         expr("lib_symbols", *cache.values()), *content,
                                         page=("User", max(100, size[0]), max(80, size[1])))
        page_report.append({"title": page_name, "source": origin(doc), "file": filename, "path": sheet_path,
                            "components": len(items), "wire_lines": sum(e.row.kind == "LINE" for e in edges),
                            "short_symbols": sum(p.kind == SHORT for p in items), "offset_mm": shift})
        if not ports or not edges:
            evidence.issue(doc, None, "source sheet has no editable electrical endpoints or wires")
    files["project.kicad_sch"] = sheet_document(design.root, expr("title_block", expr("title", title(design.schematic))),
                                               expr("lib_symbols"), *root_items,
                                               expr("sheet_instances", expr("path", "/", expr("page", "1"))))
    lib = expr("kicad_symbol_lib", expr("version", LIB_VERSION), expr("generator", GENERATOR), *library.values())
    net_report = {"pages": page_report, "pins": terminals, "source_groups": {repr(g): group for g, group in sources.items()},
                  "source_evidence": "per-page wire coordinates and WIRE.NET; global flags; two-pin SHORT equivalences",
                  "aliases": [{"source_aliases": sorted(names[g]), "canonical": name, "group": repr(g)}
                              for g, name in preferred.items() if len(names[g]) > 1]}
    return files, lib, links, net_report
