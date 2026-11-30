"""Capture EPRO2 rule lineage alongside, and independently of, DRU rendering."""

from collections import Counter, defaultdict
from functools import wraps
from hashlib import sha256
from itertools import accumulate
from itertools import chain
import json
from pathlib import Path
import re
from sys import getsizeof
from tempfile import NamedTemporaryFile
from time import perf_counter
from typing import NamedTuple

from sexpdata import loads

from ..conversion.rules.condition_ast import ConditionPool, UnsupportedCondition, atoms, parse
from ..conversion.rules.native_layout.rule_blocks import parse as parse_blocks


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _identity(kind, *parts):
    return f"{kind}:{sha256(_json(parts).encode()).hexdigest()[:32]}"


def _unique(values):
    return list({_json(value): value for value in values}.values())


def _measure(method):
    @wraps(method)
    def timed(self, *args, **kwargs):
        start = perf_counter()
        try:
            return method(self, *args, **kwargs)
        finally:
            self.metrics["build_seconds"] += perf_counter() - start
    return timed


def _retained_bytes(root):
    seen = set()
    pending = [root]
    size = 0
    while pending:
        value = pending.pop()
        identity = id(value)
        if identity in seen:
            continue
        seen.add(identity)
        size += getsizeof(value)
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return size


_MATRIX = re.compile(r"safeSpacing\[layerId=(\d+)\]\.content(.*)")
_CELL = re.compile(r"\[(\d+)\]\[(\d+)\]")
_ACCESS = re.compile(r"(A|B)\.(NetName|Name)\s*([!=]=)\s*'((?:\\.|[^'\\])*)'")
_FUNCTION = re.compile(r"(A|B)\.(intersectsArea|enclosedByArea|memberOfGroup)\('((?:\\.|[^'\\])*)'\)")
_NUMERIC = re.compile(r"(.*?)\s*(>=|<=|==|!=|>|<)\s*-?[\d.]+(mm|mil|in)?")
_GROUP_FIELDS = {"NET_CLASS": "netType", "DIFF_PAIR": "differentialName", "EQ_LEN_GRP": "equalLengthGroupName"}


class _MatrixBinding(NamedTuple):
    row_starts: tuple[int, ...]  # Last offset is the end of the ragged table.
    cell_ids: tuple[str, ...]

    def cell_at(self, i, j):
        if 0 <= i < len(self.row_starts) - 1:
            start = self.row_starts[i]
            if 0 <= j < self.row_starts[i + 1] - start:
                return self.cell_ids[start + j]
        return None


class _SourceLines:
    """Resolve original EPRU lines; only visited documents need a record index."""

    def __init__(self, documents):
        self.owners = {row.line: doc for doc in documents for row in doc.records}
        self.records = {}

    def __contains__(self, line):
        return line in self.owners

    def __getitem__(self, line):
        doc = self.owners[line]
        doc_id = id(doc)
        if doc_id not in self.records:
            self.records[doc_id] = {row.line: row for row in doc.records}
        return doc, self.records[doc_id][line]


def _shape(node, shapes, sort_key):
    shape = shapes.get(node)
    if shape is not None:
        return shape
    kind = node[0]
    shape = node
    if kind == "atom":
        atom = node[1]
        if m := _ACCESS.fullmatch(atom):
            shape = kind, m.groups()[:3], "<identifier>"
        elif m := _FUNCTION.fullmatch(atom):
            shape = kind, m.groups()[:2], "<identifier>"
        elif m := _NUMERIC.fullmatch(atom):
            shape = kind, m.groups()[:3], "<number>"
    elif kind == "not":
        shape = kind, _shape(node[1], shapes, sort_key)
    elif kind not in ("const", "opaque"):
        children = []
        for child in node[1]:
            part = _shape(child, shapes, sort_key)
            children.extend(part[1] if part[0] == kind else (part,))
        shape = kind, tuple(sorted(children, key=sort_key))
    shapes[node] = shape
    return shape


class ShadowRuleIR:
    """Lineage is forwarded by each writer operation.

    Names act as handles to the current serialized blocks during a layout edit.
    An edit supplies its own old/new handles. Final IDs never contain these
    handles, and the source is never recovered from a finished rule's name.
    """

    def __init__(self, document, documents, model, plan, renames, *, areas=(), geometry=(), pour_trace=None,
                 via_slot_trace=None):
        self.started = perf_counter()
        self.pcb = document
        self.by_line = _SourceLines(documents)
        self.objects = {(r.kind, r.identifier): r for r in document.records}
        self.anchors = {}
        self.anchor_by_line = {}
        self.definitions = {}
        self.groups = {}
        self.group_by_key = {}
        self.selectors = {}
        self.matrix = {}
        self.matrix_tables = {}
        self.matrix_inputs = {}
        self.selectors_by_key = {}
        self.scope_edges = {}
        self.zones = {p["target_name"]: p for p in plan.pours if p.get("target_name")}
        self.pour_trace = pour_trace or {}
        self.areas = {a["name"]: a for a in areas}
        self.geometry = defaultdict(list)
        vias = {}
        for row in geometry:
            if row.get("line") in self.by_line:
                self.geometry[row.get("target")].append(row)
                if row.get("type") == "VIA" and row.get("document") == document.uuid and row.get("uuid"):
                    vias[row["uuid"]] = row["line"]
        self.net_sources = {renames.get(n.name, n.name): n for n in model.nets}
        self.lineage = {}
        self.via_record_edges = {}
        self.via_layer_inputs = {}
        self.blocks = {}
        self.delegated = []
        self.diagnostics = []
        self.templates = {}
        self.condition_cache = {}
        self.condition_pool = ConditionPool()
        self.metrics = {"ast_seconds": 0.0, "ast_template_seconds": 0.0, "build_seconds": 0.0}
        start = perf_counter()
        members = defaultdict(list)
        for net in model.nets:
            members["NET", net.name].append(net)
            for kind, field in _GROUP_FIELDS.items():
                if key := getattr(net, field):
                    members[kind, key].append(net)
        assignments = {}
        for selector in model.selectors:
            self._selector(selector.line, (selector.target_type, selector.target), members, assignments)
        for kind, name in members:
            self._group(kind, name, members)
        for kind, identifier in self.objects:
            if kind in ("POUR", "REGION"):
                self._group(kind, identifier, members)
        self.via_size_groups = {}
        for (outer, hole), targets in (via_slot_trace or {}).items():
            key = _identity("group", document.uuid, "VIA_SIZE_CLASS", outer, hole)
            self.via_size_groups[outer, hole] = key
            self.groups[key] = {
                "object_domain": "VIA_SIZE_CLASS", "object_id": (outer, hole),
                "member_ids": [self._anchor(vias[target]) for target in targets], "member_names": [],
                "membership_relationship": "admitted through via with concentric copper and plated drill",
                "scope_expression": {"outer_nm": outer, "hole_nm": hole, "source_fields": ["viaDiameter", "holeDiameter"]},
                "scope_version": 1,
            }
        self.metrics["object_group_seconds"] = perf_counter() - start
        self.metrics["selector_assignment_payloads"] = len(assignments)
        start = perf_counter()
        layouts = {}
        for rule in model.rules:
            anchor = self._anchor(rule.line)
            _, record = self.by_line[rule.line]
            context = record.data["ruleContext"]
            self.definitions[anchor] = {
                "source_document_uuid": document.uuid, "source_rule_type": rule.kind,
                "source_rule_id": record.identifier, "source_epru_line": rule.line,
                "source_status": record.data["ruleState"], "source_unit": context.get("unit"),
                "source_context": context,
            }
            for table in context.get("safeSpacing", ()) if rule.kind == "SAFE" else ():
                layer = table["layerId"]
                content = table["content"]
                shape = tuple(map(len, content))
                if shape not in layouts:
                    layouts[shape] = tuple(accumulate(shape, initial=0))
                applicability = {"open": table["isOpen"], "scope": context["isForAll"]}
                identities = []
                for i, row in enumerate(content):
                    for j, value in enumerate(row):
                        ident = _identity("cell", anchor, layer, i, j)
                        identities.append(ident)
                        self.matrix[ident] = {
                            "source_rule_id": anchor, "matrix_layer": layer, "row_index": i, "column_index": j,
                            "source_value": value, "source_unit": context.get("unit"),
                            "applicability": applicability, "target_references": [],
                        }
                self.matrix_tables[rule.line, layer] = _MatrixBinding(layouts[shape], tuple(identities))
        self.metrics["matrix_layouts"] = len(layouts)
        self.metrics["matrix_table_bindings"] = len(self.matrix_tables)
        self.metrics["matrix_index_seconds"] = perf_counter() - start
        self.metrics["build_seconds"] = perf_counter() - self.started

    def _anchor(self, line):
        if line in self.anchor_by_line:
            return self.anchor_by_line[line]
        doc, row = self.by_line[line]
        ident = _identity("source", doc.uuid, row.kind, row.identifier)
        ref = {"document_uuid": doc.uuid, "document_type": doc.kind, "record_id": row.identifier,
               "record_type": row.kind, "line": line, "ticket": row.ticket}
        if self.anchors.setdefault(ident, ref) != ref:
            raise ValueError("duplicate effective source rule identity")
        self.anchor_by_line[line] = ident
        return ident

    def _group(self, kind, key, members):
        typed_key = kind, key
        if typed_key in self.group_by_key:
            return self.group_by_key[typed_key]
        ident = _identity("group", self.pcb.uuid, kind, key)
        nets = members.get(typed_key, ())
        objects = tuple(self._anchor(n.line) for n in nets)
        names = tuple(n.name for n in nets)
        relationship = {"NET": "NET identity", "NET_CLASS": "NET.netType", "DIFF_PAIR": "NET.differentialName",
                        "EQ_LEN_GRP": "NET.equalLengthGroupName"}.get(kind)
        expression = None
        if kind in ("POUR", "REGION"):
            record = self.objects.get((kind, key))
            relationship = "source object identity" if kind == "POUR" else "source spatial selector"
            if record is not None:
                objects = (self._anchor(record.line),)
                names = (record.data.get("name") or key,)
                expression = {f: record.data[f] for f in ("layerId", "netName", "regionType", "path") if f in record.data}
        group = {"object_domain": kind, "object_id": key, "member_ids": objects, "member_names": names,
                 "membership_relationship": relationship, "scope_expression": expression, "scope_version": 1}
        if kind == "DIFF_PAIR":
            group["polarities"] = {anchor: n.isPositiveNet for anchor, n in zip(objects, nets)}
        self.groups[ident] = group
        self.group_by_key[typed_key] = ident
        return ident

    def _selector(self, line, key, members, assignments):
        ident = self._anchor(line)
        _, record = self.by_line[line]
        if record.kind != "RULE_SELECTOR" or self.by_line[line][0].uuid != self.pcb.uuid:
            raise ValueError("rule selector outside the selected PCB")
        kind, name = key
        fields = ("ruleKeyValue", "copperValue", "innerPlaneValue")
        # The rule model has validated these as string -> string maps.
        signature = tuple(tuple(sorted(record.data[field].items())) for field in fields)
        if signature not in assignments:
            assignments[signature] = {field: record.data[field] for field in fields}
        self.selectors[ident] = {
            "selector_document_uuid": self.pcb.uuid, "selector_id": record.identifier, "selector_line": line,
            "selector_type": kind, "selector_object_id": name, "rule_order": record.data["ruleOrder"],
            "assignment_values": assignments[signature],
            "object_group": self._group(kind, name, members),
        }
        self.selectors_by_key[key] = ident

    def _cell(self, line, layer, i, j, role):
        table = self.matrix_tables.get((line, layer))
        key = table.cell_at(i, j) if table else None
        if key is None:
            # ALL tables may have a different reference layer from the selected table.
            context = self.by_line[line][1].data["ruleContext"]
            if context["isForAll"] == "ALL":
                table = self.matrix_tables.get((line, context["safeSpacing"][0]["layerId"]))
                key = table.cell_at(i, j) if table else None
        if key is None:
            raise ValueError(f"unknown SAFE matrix cell {(line, layer, i, j)}")
        if (key, role) not in self.matrix_inputs:
            self.matrix_inputs[key, role] = {"input_kind": "matrix_cell", "id": key, "role": role,
                                             "value": self.matrix[key]["source_value"]}
        return self.matrix_inputs[key, role]

    def _slice(self, row):
        line, field = row["source_line"], row["field"]
        match = _MATRIX.fullmatch(field)
        inputs = []
        steps = []
        method = "source_field"
        if match and (coords := _CELL.findall(match[2])):
            layer = int(match[1])
            for i, j in coords:
                inputs.append(self._cell(line, layer, int(i), int(j), "selected_matrix"))
            method = "matrix_cell" if len(inputs) == 1 else "coupled_copper_and_drill"
            i, j = map(int, coords[0])
            regional = row.get("source_pour_pad_region", {}).get("refill_selection") == "regional_override"
            resolution = row.get("clearance_resolution")
            if regional:
                method = "regional_matrix_override"
                steps.append({"operator": "select", "inputs": [inputs[0]["id"]],
                              "result": inputs[0]["value"], "reason": "obstacle selects the regional SAFE cell"})
            elif resolution:
                obstacle = resolution["obstacle_rule_line"]
                source_layer = resolution.get("obstacle_layer_id", layer)
                inputs.append(self._cell(obstacle, source_layer, i, j, "obstacle_default"))
                method = "max_pour_obstacle"
                maximum = max(edge["value"] for edge in inputs)
                if maximum != row.get("source_value"):
                    raise ValueError("recorded pour/obstacle maximum differs from the emitted source value")
                steps.append({"operator": "max", "inputs": [e["id"] for e in inputs], "result": maximum,
                              "reason": "ordinary pour and ordinary obstacle each contribute a lower bound"})
            if comparator := row.get("source_refill_drc_difference"):
                inputs.append(self._cell(comparator["source_drc_line"], layer, i, j, "source_drc_comparator"))
                method = "refill_with_distinct_source_drc"
                steps.append({"operator": "retain_refill_threshold", "inputs": [e["id"] for e in inputs],
                              "result": row.get("source_value"), "reason": comparator["limitation"]})
            if coupled := row.get("via_slot_coupling"):
                steps.append({"operator": "couple_copper_and_drill", "inputs": [e["id"] for e in inputs],
                              "result_nm": coupled["native_min_nm"], "formula": coupled["formula"],
                              "annulus_nm": coupled["annulus_nm"], "native_copper_radius_nm": coupled["native_copper_radius_nm"],
                              "copper_comparison": coupled["copper_comparison"], "drill_comparison": coupled["drill_comparison"]})
        return method, inputs, steps

    def _via_land_inputs(self, layer_id):
        if layer_id in self.via_layer_inputs:
            return self.via_layer_inputs[layer_id]
        inputs = []
        for (kind, _), record in self.objects.items():
            if (kind != "VIA" or record.data.get("viaType") != "NORMAL"
                    or layer_id not in (record.data.get("unusedInnerLayers") or ())):
                continue
            if record.line not in self.via_record_edges:
                self.via_record_edges[record.line] = {
                    "input_kind": "source_record", "id": self._anchor(record.line),
                    "role": "missing_inner_annulus", "field": "unusedInnerLayers",
                    "value": record.data["unusedInnerLayers"],
                }
            inputs.append(self.via_record_edges[record.line])
        via_count = len(inputs)
        layer = self.objects.get(("LAYER", ("LAYER", layer_id)))
        if not inputs or layer is None:
            raise ValueError("empty VIA_LAND source scope")
        inputs.append({"input_kind": "source_record", "id": self._anchor(layer.line),
                       "role": "applied_layer", "field": "layerId", "value": layer_id})
        for ident, rule in self.definitions.items():
            if rule["source_rule_type"] == "SAFE":
                inputs.append({"input_kind": "source_rule", "id": ident, "role": "dominance_evidence",
                               "field": "safeSpacing"})
            if rule["source_rule_type"] == "OTHER" and rule["source_status"] == "DEFAULT":
                inputs.append({"input_kind": "source_rule", "id": ident, "role": "retained_hole_to_hole",
                               "field": "holeClearance"})
        self.via_layer_inputs[layer_id] = inputs
        self.metrics["via_land_layers_built"] = len(self.via_layer_inputs)
        self.metrics["via_land_record_edges_built"] = len(self.via_record_edges)
        self.metrics["via_land_other_edges_built"] = self.metrics.get("via_land_other_edges_built", 0) + len(inputs) - via_count
        return inputs

    def _sources(self, row):
        line = row["source_line"]
        if row["type"] == "VIA_LAND" and row.get("via_land_pair"):
            layer_id = int(re.fullmatch(r"In(\d+)\.Cu", row["layer"])[1]) + 14
            return "target_missing_annulus_adapter", self._via_land_inputs(layer_id), [{
                "operator": "suppress_carrier_clearance", "result": "0mm",
                "reason": "both source VIA objects have no annulus on this layer; actual drilled hole still checks",
            }]
        if line not in self.by_line:
            self.diagnostics.append({"code": "missing_source_record", "line": line, "field": row["field"]})
            return "unverified", [], []
        src = self._anchor(line)
        method, inputs, steps = self._slice(row)
        inputs.append({"input_kind": "source_rule" if src in self.definitions else "source_record",
                       "id": src, "role": "definition", "field": row["field"], "value": row.get("source_value")})
        if coupled := row.get("via_slot_coupling"):
            group = self.via_size_groups.get((coupled["outer_nm"], coupled["hole_nm"]))
            if group:
                inputs.append({"input_kind": "object_group", "id": group, "role": "coupled_via_dimensions",
                               "field": "viaDiameter / holeDiameter"})
                steps[-1]["inputs"].append(group)
        if thermal := row.get("source_thermal_spoke_floor"):
            for companion in thermal.get("companion_fields", ()):
                inputs.append({"input_kind": "source_rule", "id": self._anchor(companion["source_line"]),
                               "role": "thermal_geometry_guard", "field": companion["field"],
                               "value": companion["source_value"]})
        for tag, adapter in (
            ("boundary_geometry_guard", "target_boundary_guard"), ("rect_slot_geometry_guard", "target_slot_guard"),
            ("source_thermal_spoke_floor", "target_spoke_compatibility"), ("literal_mask_artwork", "literal_mask_adapter"),
            ("source_distance_comparison", "source_comparison_window"),
        ):
            if row.get(tag) and method not in ("max_pour_obstacle", "refill_with_distinct_source_drc"):
                method = adapter
        return method, inputs, steps

    def _scope(self, row, ast):
        # All scope edges have these three fields and an optional (nullable)
        # source field. Preserve the first occurrence and share the v1 record.
        edges = {}

        def link(kind, ident, role, *field):
            key = (kind, ident, role, *field)
            if key not in self.scope_edges:
                edge = {"input_kind": kind, "id": ident, "role": role}
                if field:
                    edge["field"] = field[0]
                self.scope_edges[key] = edge
            edges[key] = self.scope_edges[key]

        def add(kind, key, role):
            typed_key = kind, key
            assignment = self.selectors_by_key.get(typed_key)
            group = self.group_by_key.get(typed_key)
            if group is not None:
                link("object_group", group, role)
            if assignment and role != "condition_net":
                link("selector", assignment, role)

        def by_line(line, role, field=None):
            if line is not None:
                ident = self._anchor(line)
                if ident not in self.selectors:
                    raise ValueError("captured assignment does not resolve to a PCB selector")
                link("selector", ident, role, field)
                link("object_group", self.selectors[ident]["object_group"], role)

        def area(name, role):
            if name in self.areas:
                add("REGION", self.areas[name]["source_id"], role)
            elif ("REGION", name) in self.selectors_by_key:
                add("REGION", name, role)

        scope = row.get("source_scope")
        area(scope, "selected_region")
        by_line(row.get("diff_pair_selector_line"), "selected_pair")
        by_line(row.get("main_outline", {}).get("source_region_selector_line"), "selected_region")
        if row.get("source_region_membership", {}).get("source_id"):
            add("REGION", row["source_region_membership"]["source_id"], "selected_region")
        pad_scope = row.get("source_pour_pad_region", {})
        for key in ("source_id", "source_pour_region"):
            if pad_scope.get(key):
                add("REGION", pad_scope[key], key)
        # Some legacy scoped outputs store their resolved typed selector key.
        if isinstance(scope, str):
            domain, _, key = scope.partition(" ")
            if (domain, key) in self.selectors_by_key:
                add(domain, key, "selected_scope")
        if scope in self.zones:
            zone = self.zones[scope]
            add("POUR", zone["source_id"], "selected_pour")
            key = "matrix" if row["type"] == "SAFE" else "connection"
            binding = self.pour_trace.get(zone["source_id"], {}).get(key)
            if binding and row.get("source_pour_pad_region", {}).get("refill_selection") != "regional_override":
                by_line(binding[0], "pour_assignment", binding[1])

        if row.get("rect_slot_mapping"):
            add("REGION", row["rect_slot_mapping"]["source_id"], "slot_geometry")
        for atom in sorted(atoms(ast)):
            if m := _ACCESS.fullmatch(atom):
                if m[2] == "Name" and m[4] in self.zones:
                    add("POUR", self.zones[m[4]]["source_id"], "condition_pour")
                if m[2] == "NetName" and m[4] in self.net_sources:
                    net = self.net_sources[m[4]]
                    add("NET", net.name, "condition_net")
                    if row["type"] == "DIFFER_ENTAIL" and net.differentialName:
                        add("DIFF_PAIR", net.differentialName, "pair_membership")
                    if row["type"] == "TRACK":
                        for kind, key in (("NET", net.name), ("NET_CLASS", net.netType)):
                            ident = self.selectors_by_key.get((kind, key))
                            if ident and "TRACK" in self.selectors[ident]["assignment_values"]["ruleKeyValue"]:
                                add(kind, key, "track_assignment")
                                break
            elif m := _FUNCTION.fullmatch(atom):
                if m[2] in ("intersectsArea", "enclosedByArea"):
                    area(m[3], "condition_region")
                elif row.get("slot_region") or row.get("via_slot_coupling") or row.get("pad_edge_mapping"):
                    if m[3] == "EPRO2 source circular slot contours":
                        for g in self.geometry["source circular slot contour"]:
                            link("source_record", self._anchor(g["line"]), "circular_slot_geometry", "path")
        if row.get("literal_mask_artwork"):
            for g in self.geometry["source literal mask circle aperture"]:
                link("source_record", self._anchor(g["line"]), "literal_mask_geometry", "path")
        return list(edges.values())

    def _parse(self, condition):
        if condition in self.condition_cache:
            return self.condition_cache[condition]
        start = perf_counter()
        try:
            node = parse(condition, pool=self.condition_pool) if condition else ("const", True)
        except UnsupportedCondition as error:
            node = ("opaque", condition, str(error))
        finally:
            self.metrics["ast_seconds"] += perf_counter() - start
        self.condition_cache[condition] = node
        return node

    def _row(self, row):
        handle = id(row)
        if handle not in self.lineage:
            method, inputs, steps = self._sources(row)
            ast = self._parse(row.get("condition"))
            edges = self._scope(row, ast) if ast[0] != "opaque" else []
            evidence_levels = [row.get(tag, {}).get("evidence_level") for tag in (
                "source_region_membership", "source_pour_pad_region", "source_distance_comparison",
                "source_length_model", "source_thermal_spoke_floor")]
            self.lineage[handle] = (row, [{
                "field": row["field"], "source_value": row.get("source_value"),
                "derivation_method": method, "derivation_steps": steps, "source_inputs": inputs, "scope_edges": edges,
                "source_condition": row.get("condition"), "source_layer": row.get("layer"),
                "evidence": row.get("evidence"),
                "validation_status": {
                    "SOURCE_SEMANTICS_VERIFIED": "SOURCE_SEMANTICS_VERIFIED" in evidence_levels,
                    "IMPLEMENTATION_VERIFIED": False, "CROSS_PROJECT_VERIFIED": False,
                    "status": ("UNVERIFIED" if not inputs else "PARTIAL" if row.get("source_refill_drc_difference")
                               else "BLOCKED" if row["status"] == "BLOCKED" else row["status"]),
                },
            }])
        return self.lineage[handle][1]

    @_measure
    def merge_rows(self, destination, rows):
        self.lineage[id(destination)] = (destination, [origin for row in rows for origin in self._row(row)])

    @_measure
    def record_block(self, handle, rows):
        if handle in self.blocks:
            raise ValueError("duplicate DRU emission handle")
        clauses = defaultdict(list)
        for row in rows:
            clauses[row["constraint"]].extend(self._row(row))
        self.blocks[handle] = dict(clauses)

    @_measure
    def layout_edits(self, changes, stage):
        blocks = {}
        transfers = 0
        for handle, clauses in self.blocks.items():
            after = changes.get(handle, handle)
            if after is None:
                self.delegated.append({"stage": stage, "source_clauses": clauses})
                continue
            if not clauses:
                continue
            if after not in blocks:
                blocks[after] = clauses
                transfers += 1
                continue
            # Before finish_layout each handle owns its clause lists. Transfer
            # them at a rename, and concatenate only at an actual many-to-one edit.
            target = blocks[after]
            for kind, rows in clauses.items():
                if kind in target:
                    target[kind].extend(rows)
                else:
                    target[kind] = rows
        self.blocks = blocks
        self.metrics["layout_clause_maps_transferred"] = self.metrics.get("layout_clause_maps_transferred", 0) + transfers

    @_measure
    def finish_layout(self, edits):
        updated = {}
        for previous, handle, role in edits:
            if handle in updated:
                raise ValueError("duplicate layout emission handle")
            clauses = self.blocks[previous]
            updated[handle] = (clauses, role)
        self.blocks = updated

    @_measure
    def report(self, text, source_sha256, member):
        _, blocks = parse_blocks(text)
        result = {}
        target_constraints = {}
        overlap_buckets = defaultdict(list)
        selector_targets = defaultdict(set)
        shapes = {}
        templates_by_shape = {}
        sort_keys = {}

        def sort_key(shape):
            key = sort_keys.get(shape)
            if key is None:
                key = sort_keys[shape] = _json(shape)
            return key

        edge_count = 0
        singleton_origins = 0
        for order, block in enumerate((b for b in blocks if b.kinds), 1):
            registered = self.blocks.pop(block.name)
            clauses, role = registered if isinstance(registered, tuple) else (registered, None)
            form = loads(block.text[:block.text.find("\n)") + 2], line_comment="#")
            props = {str(item[0]): item[1] for item in form[2:] if str(item[0]) in ("condition", "layer", "severity")}
            condition = props.get("condition")
            ast = self._parse(condition)
            layer, severity = props.get("layer"), props.get("severity")
            clause_ids = []
            priorities = set()
            for item in form[2:]:
                if str(item[0]) != "constraint":
                    continue
                kind = str(item[1])
                origins = clauses[kind]
                if len(origins) > 1:
                    origins = _unique(origins)
                elif origins:
                    singleton_origins += 1
                if (len(origins) == 1 and origins[0]["derivation_method"] == "target_missing_annulus_adapter"
                        and not origins[0]["scope_edges"]):
                    # _via_land_inputs visits each effective VIA, layer and
                    # source definition once. Their roles are disjoint.
                    edges = list(origins[0]["source_inputs"])
                else:
                    edges = _unique(edge for origin in origins for edge in
                                    chain(origin["source_inputs"], origin["scope_edges"]))
                normalized = {str(arg[0]): str(arg[1]) if len(arg) == 2 else [str(v) for v in arg[1:]]
                              for arg in item[2:] if isinstance(arg, list)}
                normalized.update({"arguments": [str(v) for v in item[2:] if not isinstance(v, list)]})
                ident = _identity("constraint", kind, layer, severity, ast, normalized, role,
                                  sorted((edge["input_kind"], edge["id"], edge["role"], edge.get("field") or "") for edge in edges))
                if ident in target_constraints:
                    raise ValueError("duplicate stable constraint identity")
                start = perf_counter()
                shape = _shape(ast, shapes, sort_key)
                template_key = (kind, layer, severity, shape)
                template = templates_by_shape.get(template_key)
                if template is None:
                    template = _identity("template", *template_key)
                    templates_by_shape[template_key] = template
                    self.templates[template] = {"constraint_type": kind, "layer": layer, "severity": severity, "shape": shape}
                self.metrics["ast_template_seconds"] += perf_counter() - start
                target_constraints[ident] = {
                    "constraint_type": kind, "minimum": normalized.get("min"), "optimum": normalized.get("opt"),
                    "maximum": normalized.get("max"), "normalized_value": normalized,
                    "derivation_method": sorted({r["derivation_method"] for r in origins}),
                    "source_value": [r["source_value"] for r in origins],
                    "source_inputs": edges, "origins": origins, "template_id": template, "split_role": role,
                }
                clause_ids.append(ident)
                for edge in edges:
                    if edge["input_kind"] == "matrix_cell":
                        self.matrix[edge["id"]]["target_references"].append(ident)
                    if edge["input_kind"] == "selector":
                        selector_targets[edge["id"]].add(ident)
                        priorities.add(self.selectors[edge["id"]]["rule_order"])
                edge_count += len(edges)
            rule_id = _identity("target", sorted(clause_ids))
            if rule_id in result:
                raise ValueError("duplicate stable rule identity")
            result[rule_id] = {
                "target_rule_id": rule_id, "target_rule_name": block.name,
                "target_constraint_type": list(block.kinds), "constraints": clause_ids,
                "target_condition": condition, "target_condition_ast": ast, "target_layer": str(layer) if layer else None,
                "condition_status": "UNVERIFIED" if ast[0] == "opaque" else "PARSED",
                "target_severity": str(severity) if severity else None, "target_file_order": order,
                "priority": {"source_priority": sorted(priorities), "target_priority": order,
                             "priority_relationship": "same constraint type, later applicable DRU block has precedence",
                             "overlapping_rules": [], "override_relationship": [], "overlap_status": "UNVERIFIED"},
                "source_edges": clause_ids,
            }
            for idx in clause_ids:
                clause = target_constraints[idx]
                overlap_buckets[clause["constraint_type"], layer, ast].append(
                    (rule_id, set(clause["normalized_value"]) - {"arguments"}))
        if self.blocks:
            raise ValueError("captured DRU handles are missing from the final writer output")
        for matches in overlap_buckets.values():
            for index, (ident, bounds) in enumerate(matches):
                priority = result[ident]["priority"]
                priority["overlapping_rules"].extend(other for other, _ in matches if other != ident)
                priority["override_relationship"].extend(
                    {"target_rule_id": other, "common_bounds": sorted(bounds & peer_bounds),
                     "relation": "later matching rule with shared bounds"}
                    for other, peer_bounds in matches[index+1:] if bounds & peer_bounds)
        self.metrics["singleton_origin_json_keys_avoided"] = singleton_origins
        self.metrics["elapsed_including_writer_seconds"] = perf_counter() - self.started
        self.metrics.update(ast_fragment_keys=len(self.condition_pool.nodes), ast_fragment_hits=self.condition_pool.hits,
                            ast_shape_nodes=len(shapes), ast_template_id_builds=len(templates_by_shape))
        # All final ASTs now live in the report. Drop temporary lookup strings
        # before validation and serialization of the (much larger) edge graph.
        self.condition_pool.nodes.clear()
        self.condition_cache.clear()
        return {
            "schema": "epro2-shadow-rule-ir/v1", "source_sha256": source_sha256, "epru_member": member,
            "pcb_document_uuid": self.pcb.uuid, "anchors": self.anchors, "source_rules": self.definitions,
            "selectors": self.selectors, "object_groups": self.groups, "matrix_cells": self.matrix,
            "target_rules": result, "constraints": target_constraints, "templates": self.templates,
            "selector_targets": {key: sorted(targets) for key, targets in selector_targets.items()},
            "native_delegations": self.delegated, "diagnostics": self.diagnostics, "metrics": self.metrics,
            "counts": {"target_rules": len(result), "constraints": len(target_constraints), "source_edges": edge_count},
        }


def coverage_from_ir(report):
    """Validate the edge graph and summarize coverage without DRU aliases."""
    nodes = {kind: report[key] for kind, key in (
        ("source_rule", "source_rules"), ("source_record", "anchors"), ("selector", "selectors"),
        ("matrix_cell", "matrix_cells"), ("object_group", "object_groups"))}
    constraints = report["constraints"]
    targets = report["target_rules"]
    pcb = report["pcb_document_uuid"]
    diagnostics = list(report["diagnostics"])
    by_source = defaultdict(set)
    by_group = defaultdict(set)
    by_selector = defaultdict(set)
    cells = defaultdict(set)
    seen = set()
    for ident, target in targets.items():
        if target["target_rule_id"] != ident or not target["constraints"]:
            diagnostics.append({"code": "invalid_target_identity", "target": ident})
        for ref in target["constraints"]:
            if ref not in constraints or ref in seen:
                diagnostics.append({"code": "invalid_target_constraint_reference", "target": ident, "id": ref})
            seen.add(ref)
    if seen != constraints.keys():
        diagnostics.append({"code": "orphan_constraint"})

    for ident, clause in constraints.items():
        if not all(origin["source_inputs"] for origin in clause["origins"]):
            diagnostics.append({"code": "missing_value_source", "constraint": ident})
        for edge in clause["source_inputs"]:
            key, kind = edge["id"], edge["input_kind"]
            if kind not in nodes or key not in nodes[kind]:
                diagnostics.append({"code": "dangling_reference", "constraint": ident, "edge": edge})
                continue
            if kind == "source_rule":
                by_source[key].add(ident)
            if kind == "source_record":
                anchor = report["anchors"][key]
                if anchor["document_uuid"] != pcb and (anchor["document_type"], anchor["record_type"]) not in {
                    ("FOOTPRINT", "REGION"), ("FOOTPRINT", "FILL"), ("FOOTPRINT", "VIA"),
                    ("FOOTPRINT", "PAD"), ("FOOTPRINT", "POLY"),
                }:
                    diagnostics.append({"code": "invalid_cross_document_record", "constraint": ident, "edge": edge})
            if kind == "object_group":
                by_group[key].add(ident)
            if kind == "selector":
                by_selector[key].add(ident)
            if kind == "matrix_cell":
                cells[key].add(ident)
                by_source[report["matrix_cells"][key]["source_rule_id"]].add(ident)
    for key, group in report["object_groups"].items():
        if any(member not in report["anchors"] for member in group["member_ids"]):
            diagnostics.append({"code": "dangling_group_member", "id": key})
    for key, item in report["selectors"].items():
        if item["selector_document_uuid"] != pcb or item["object_group"] not in report["object_groups"]:
            diagnostics.append({"code": "invalid_selector_scope", "id": key})
    for key, item in report["source_rules"].items():
        if item["source_document_uuid"] != pcb or key not in report["anchors"]:
            diagnostics.append({"code": "invalid_rule_scope", "id": key})
    for key, item in report["matrix_cells"].items():
        if (item["source_rule_id"] not in report["source_rules"] or
                set(item["target_references"]) != cells[key]):
            diagnostics.append({"code": "invalid_cell_index", "id": key})
    if {key: set(ids) for key, ids in report["selector_targets"].items()} != by_selector:
        diagnostics.append({"code": "inconsistent_selector_index"})

    def paths(keys, index):
        return {key: sorted(index.get(key, ())) for key in keys}

    return {
        "schema": "epro2-shadow-rule-coverage/v1",
        "status": "BLOCKED" if diagnostics else "IMPLEMENTATION_VERIFIED",
        "counts": {**report["counts"], "constraint_types": dict(Counter(
            item["constraint_type"] for item in constraints.values()))},
        "source_rule_targets": paths(report["source_rules"], by_source),
        "selector_targets": paths(report["selectors"], by_selector),
        "object_group_targets": paths(report["object_groups"], by_group),
        "matrix_cell_targets": paths(report["matrix_cells"], cells),
        "diagnostics": diagnostics,
    }


def _write_json_tables(path, report):
    """Encode the v1 string-keyed tables one record at a time, in canonical order."""
    # Nested records still use the canonical encoder, including escaping and number formatting.
    # Stage the stream next to the destination so an encoding error leaves any prior report intact.
    stream = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write("{")
            for index, key in enumerate(sorted(report)):
                stream.write(("," if index else "") + _json(key) + ":")
                table = report[key]
                if not isinstance(table, dict) or not all(isinstance(k, str) for k in table):
                    stream.write(_json(table))
                    continue
                stream.write("{")
                for row, identifier in enumerate(sorted(table)):
                    stream.write(("," if row else "") + _json(identifier) + ":")
                    stream.write(_json(table[identifier]))
                stream.write("}")
            stream.write("}\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_report(folder: Path, report):
    started = perf_counter()
    coverage = coverage_from_ir(report)
    report["metrics"]["validation_seconds"] = perf_counter() - started
    report["metrics"]["retained_report_bytes"] = _retained_bytes(report)
    for name, data in (("shadow-rule-ir.json", report), ("shadow-rule-coverage.json", coverage)):
        _write_json_tables(folder / name, data)
