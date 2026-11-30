"""Typed rules and the V3-to-V2 export cross-check, without changing a board."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, fields
import math
from typing import Generic, TypeVar

from ...source.epro2 import Document, Epro2Error, Record


Number = int | float
Entry = TypeVar("Entry")


@dataclass(frozen=True)
class SafeLayer:
    layerId: int
    isOpen: bool
    content: tuple[tuple[Number, ...], ...]
    columnNames: tuple[str, ...]


@dataclass(frozen=True)
class Safe:
    unit: str
    isForAll: str
    safeSpacing: tuple[SafeLayer, ...]


@dataclass(frozen=True)
class Other:
    unit: str
    deviceClearance: Number
    thru2SmdClearance: Number
    holeClearance: Number


@dataclass(frozen=True)
class TrackWidths:
    layerId: int
    stroMin: Number
    stroDef: Number
    stroMax: Number


@dataclass(frozen=True)
class DifferentialSpacing:
    layerId: int
    spacMin: Number
    spacDef: Number


@dataclass(frozen=True)
class PadConnection:
    layerId: int
    connType: str
    spoWidth: Number
    spoSpac: Number
    spoAng: Number


@dataclass(frozen=True)
class TrackConnection:
    layerId: int
    connType: str


@dataclass(frozen=True)
class PerLayer(Generic[Entry]):
    isOpen: bool | None
    content: tuple[Entry, ...]


@dataclass(frozen=True)
class Track:
    unit: str
    track: PerLayer[TrackWidths]


@dataclass(frozen=True)
class Differential:
    unit: str
    stroWidth: PerLayer[TrackWidths]
    spacing: PerLayer[DifferentialSpacing]
    differPairLenTolerMax: Number


@dataclass(frozen=True)
class NetLength:
    unit: str
    netLenMin: Number | None
    netLenMax: Number | None


@dataclass(frozen=True)
class NetLengthTolerance:
    unit: str
    netLengthTolerance: Number


@dataclass(frozen=True)
class Blind:
    blinds: tuple


@dataclass(frozen=True)
class Radius:
    unit: str
    minRadius: Number
    defRadius: Number
    maxRadius: Number
    minInner: Number
    defInner: Number
    maxInner: Number


@dataclass(frozen=True)
class Plane:
    unit: str
    mulPad: PerLayer[PadConnection]


@dataclass(frozen=True)
class Copper:
    unit: str
    sglPad: PerLayer[PadConnection]
    mulPad: PerLayer[PadConnection]
    track: PerLayer[TrackConnection]


@dataclass(frozen=True)
class Paste:
    unit: str
    padTopExpan: Number
    padBotExpan: Number
    testPointTopExpan: Number
    testPointBotExpan: Number


@dataclass(frozen=True)
class Solder(Paste):
    viaTopExpan: Number
    viaBotExpan: Number


@dataclass(frozen=True)
class AutoRouter:
    routingCorner: str
    isKeep: bool
    viaQuantity: str
    routingEffectPriority: str
    layers: tuple[int, ...]
    ignoreNets: tuple[str, ...]


Context = (Safe | Other | Track | Differential | NetLength | NetLengthTolerance |
           Blind | Radius | Plane | Copper | Paste | Solder | AutoRouter)


@dataclass(frozen=True)
class Rule:
    kind: str
    name: str
    default: bool
    line: int
    context: Context


@dataclass(frozen=True)
class Selector:
    target_type: str
    target: str
    line: int
    ruleOrder: int
    ruleKeyValue: dict[str, str]
    copperValue: dict[str, str]
    innerPlaneValue: dict[str, str]


@dataclass(frozen=True)
class Net:
    name: str
    line: int
    netType: str | int | None
    specialColor: str | None
    retLine: bool
    differentialName: str | None
    isPositiveNet: bool
    equalLengthGroupName: str | None


@dataclass
class RuleSet:
    rules: list[Rule]
    selectors: list[Selector]
    nets: list[Net]
    diagnostics: list[dict]

    @property
    def blocked(self):
        return bool(self.diagnostics)


def closed_testpoint_paste(model):
    """Only a unique, unambiguous two-sided closed aperture can follow a library pad."""
    if any(d["type"] in ("RULE_SELECTOR", "PASTE") or
           (d["type"] == "RULE" and (not isinstance(d.get("id"), tuple)
                                     or len(d["id"]) != 3 or d["id"][1] == "PASTE"))
           for d in model.diagnostics):
        return False
    rules = [r for r in model.rules if r.kind == "PASTE"]
    if len(rules) != 1 or not rules[0].default:
        return False
    rule = rules[0]
    if any(s.ruleKeyValue.get("PASTE", rule.name) != rule.name for s in model.selectors):
        return False
    return rule.context.unit == "mil" and rule.context.testPointTopExpan == rule.context.testPointBotExpan == -1000


def _schema(data, required, optional=()):
    if not isinstance(data, dict):
        raise Epro2Error("expected object")
    missing = set(required) - data.keys()
    unknown = data.keys() - set(required) - set(optional)
    if missing or unknown:
        raise Epro2Error(f"missing fields {sorted(missing)}, unknown fields {sorted(unknown)}")


def _typed(value, cls, name):
    if type(value) is not cls:
        raise Epro2Error(f"{name} must be {cls.__name__}")
    return value


def _numeric(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Epro2Error(f"{name} must be finite numeric data")
    return value


def _unit(data):
    if data.get("unit") != "mil":
        raise Epro2Error(f"unsupported unit: {data.get('unit')!r}")
    return data["unit"]


def _safe(data):
    _schema(data, ("unit", "isForAll", "safeSpacing"))
    mode = _typed(data["isForAll"], str, "isForAll")
    layers = []
    for layer in _typed(data["safeSpacing"], list, "safeSpacing"):
        _schema(layer, ("layerId", "isOpen", "content", "columnNames"))
        matrix = _typed(layer["content"], list, "SAFE content")
        if len(matrix) != 13:
            raise Epro2Error("SAFE requires thirteen rows")
        for i, row in enumerate(matrix):
            # Real snapshots omit the diagonal cells for board edges and holes.
            permissible = (i, i + 1) if i in (11, 12) else (i + 1,)
            if not isinstance(row, list) or len(row) not in permissible:
                raise Epro2Error(f"invalid SAFE row length at index {i}")
        layers.append(SafeLayer(_typed(layer["layerId"], int, "layerId"),
                                _typed(layer["isOpen"], bool, "isOpen"),
                                tuple(tuple(_numeric(n, "SAFE cell") for n in row) for row in matrix),
                                tuple(_typed(name, str, "column name") for name in
                                      _typed(layer["columnNames"], list, "columnNames"))))
    if not layers or not mode or (mode == "ALL" and len(layers) != 1):
        raise Epro2Error("invalid SAFE layer scope")
    if len({r.layerId for r in layers}) != len(layers):
        raise Epro2Error("duplicate SAFE layerId")
    return Safe(_unit(data), mode, tuple(layers))


def _per_layer(data, entry):
    _schema(data, ("content",), ("isOpen",))
    names = [f.name for f in fields(entry)]
    rows = []
    for raw in _typed(data["content"], list, "content"):
        _schema(raw, names)
        layer = _typed(raw["layerId"], int, "layerId")
        values = {}
        for name in names[1:]:
            if name == "connType":
                if raw[name] not in ("DIRECT", "DIVERGENCE"):
                    raise Epro2Error("unknown connection style")
                values[name] = raw[name]
            else:
                values[name] = _numeric(raw[name], name)
        rows.append(entry(layer, **values))
    if not rows or len({row.layerId for row in rows}) != len(rows):
        raise Epro2Error("missing or duplicate per-layer settings")
    return PerLayer(_typed(data["isOpen"], bool, "isOpen") if "isOpen" in data else None, tuple(rows))


_SCALARS = {"OTHER": Other, "RADIUS": Radius, "NET_LENGTH": NetLength,
            "NET_LENGTH_TOLERANCE": NetLengthTolerance, "PASTE": Paste, "SOLDER": Solder}
_CONNECTIONS = {"PLANE": (Plane, {"mulPad": PadConnection}),
                "COPPER": (Copper, {"sglPad": PadConnection, "mulPad": PadConnection, "track": TrackConnection})}
RULE_TYPES = {*_SCALARS, *_CONNECTIONS, "SAFE", "TRACK", "DIFFER_ENTAIL", "BLIND", "AUTO_ROUTER"}


def _context(kind, data):
    if kind == "SAFE":
        return _safe(data)
    if kind in _SCALARS:
        structure = _SCALARS[kind]
        names = [f.name for f in fields(structure)]
        _schema(data, names)
        return structure(_unit(data), **{k: None if kind == "NET_LENGTH" and data[k] is None else _numeric(data[k], k)
                                        for k in names[1:]})
    if kind == "TRACK":
        _schema(data, ("unit", "track"))
        return Track(_unit(data), _per_layer(data["track"], TrackWidths))
    if kind == "DIFFER_ENTAIL":
        _schema(data, ("unit", "stroWidth", "spacing", "differPairLenTolerMax"))
        return Differential(_unit(data), _per_layer(data["stroWidth"], TrackWidths),
                            _per_layer(data["spacing"], DifferentialSpacing),
                            _numeric(data["differPairLenTolerMax"], "differPairLenTolerMax"))
    if kind in _CONNECTIONS:
        structure, types = _CONNECTIONS[kind]
        _schema(data, ("unit", *types))
        return structure(_unit(data), **{name: _per_layer(data[name], entry) for name, entry in types.items()})
    if kind == "BLIND":
        _schema(data, ("blinds",))
        _schema(data["blinds"], ("content",))
        if _typed(data["blinds"]["content"], list, "blind content"):
            raise Epro2Error("nonempty blind spans are unverified")
        return Blind(())
    if kind == "AUTO_ROUTER":
        tags = ("routingCorner", "viaQuantity", "routingEffectPriority")
        _schema(data, (*tags, "isKeep", "layers", "ignoreNets"))
        return AutoRouter(_typed(data["routingCorner"], str, "routingCorner"),
                          _typed(data["isKeep"], bool, "isKeep"),
                          _typed(data["viaQuantity"], str, "viaQuantity"),
                          _typed(data["routingEffectPriority"], str, "routingEffectPriority"),
                          tuple(_typed(n, int, "layer") for n in _typed(data["layers"], list, "layers")),
                          tuple(_typed(n, str, "net") for n in _typed(data["ignoreNets"], list, "ignoreNets")))
    raise Epro2Error(f"unknown RULE type: {kind}")


def _record_rule(record: Record):
    identity = record.identifier
    if not isinstance(identity, tuple) or len(identity) != 3 or identity[0] != "RULE":
        raise Epro2Error("RULE ID must contain type and name")
    _, kind, name = identity
    _typed(kind, str, "RULE type")
    _typed(name, str, "RULE name")
    data = record.data
    _schema(data, ("ruleState", "ruleContext"))
    state = data["ruleState"]
    if state not in ("DEFAULT", "NORMAL", 0) or isinstance(state, bool):
        raise Epro2Error("unknown ruleState")
    return Rule(kind, name, state == "DEFAULT", record.line, _context(kind, data["ruleContext"]))


def _record_selector(record):
    identity = record.identifier
    if (not isinstance(identity, tuple) or len(identity) != 2 or identity[0] != "RULE_SELECTOR"
            or not isinstance(identity[1], tuple) or len(identity[1]) != 2):
        raise Epro2Error("unknown RULE_SELECTOR target form")
    kind, target = identity[1]
    if kind not in ("NET", "NET_CLASS", "DIFF_PAIR", "EQ_LEN_GRP", "POUR", "REGION"):
        raise Epro2Error(f"unknown RULE_SELECTOR scope: {kind}")
    _typed(target, str, "selector target")
    data = record.data
    maps = {"ruleKeyValue": RULE_TYPES, "copperValue": {"COPPER"}, "innerPlaneValue": {"PLANE"}}
    _schema(data, ("ruleOrder", *maps))
    for name, types in maps.items():
        mapping = _typed(data[name], dict, name)
        if mapping.keys() - types or any(not isinstance(v, str) for v in mapping.values()):
            raise Epro2Error(f"unsupported selector mapping in {name}")
    return Selector(kind, target, record.line, _typed(data["ruleOrder"], int, "ruleOrder"),
                    *(data[name] for name in maps))


def _record_net(record):
    identity = record.identifier
    if (not isinstance(identity, tuple) or len(identity) != 2 or identity[0] != "NET"
            or not isinstance(identity[1], str)):
        raise Epro2Error("invalid NET ID")
    data = record.data
    _schema(data, [f.name for f in fields(Net)][2:])
    if data["netType"] is not None and type(data["netType"]) not in (str, int):
        raise Epro2Error("unsupported netType")
    for name in ("specialColor", "differentialName", "equalLengthGroupName"):
        if data[name] is not None:
            _typed(data[name], str, name)
    for name in ("retLine", "isPositiveNet"):
        _typed(data[name], bool, name)
    return Net(identity[1], record.line, **data)


def parse_rule_set(document: Document) -> RuleSet:
    if document.kind != "PCB":
        raise Epro2Error("rules must come from the paired PCB document")
    result = RuleSet([], [], [], [])
    destinations = {"RULE": (_record_rule, result.rules), "RULE_SELECTOR": (_record_selector, result.selectors),
                    "NET": (_record_net, result.nets)}
    seen = set()
    for record in document.records:
        if record.kind not in destinations:
            continue
        converter, output = destinations[record.kind]
        try:
            key = record.kind, record.identifier
            if key in seen:
                raise Epro2Error("duplicate rule, selector or NET record")
            seen.add(key)
            output.append(converter(record))
        except (TypeError, ValueError, KeyError) as error:
            result.diagnostics.append({"status": "BLOCKED", "code": "schema_mismatch", "type": record.kind,
                                       "id": record.identifier, "line": record.line, "reason": str(error),
                                       "source_value": record.data})
    counts = Counter(r.kind for r in result.rules if r.default)
    for kind in sorted({r.kind for r in result.rules}):
        if counts[kind] != 1:
            result.diagnostics.append({"status": "BLOCKED", "code": "default_rule_not_unique",
                                       "type": kind, "count": counts[kind]})
    return result


_V2_RULES = {"1": "SAFE", "2": "OTHER", "3": "TRACK", "5": "RADIUS", "8": "PASTE", "9": "SOLDER",
             "10": "DIFFER_ENTAIL"}
_V2_SAFE_ROWS = (0, 1, 2, 5, 6, 8, 9, 10, 11, 12)


def _legacy_array(data):
    if not isinstance(data, list) or not data or data[0] not in ("mil", "mm"):
        raise Epro2Error("unsupported V2 rule payload or unit")
    if len(data) == 2 and isinstance(data[1], dict):
        if len(data[1]) != 1:
            raise Epro2Error("V2 export contains multiple subrules")
        return next(iter(data[1].values()))
    return data[1:]


def _legacy_safe(data):
    rows = _legacy_array(data)
    if len(rows) == 1 and isinstance(rows[0], list) and len(rows[0]) == 10:
        rows = rows[0]
    if len(rows) != 10 or not all(isinstance(row, list) for row in rows):
        raise Epro2Error("expected V2 SAFE ten-row matrix")
    return rows


def _compare_fields(rule, v2):
    context = rule.context
    if isinstance(context, Safe):
        matrix = _legacy_safe(v2)
        for layer in context.safeSpacing:
            for i, source_row in enumerate(_V2_SAFE_ROWS):
                row = layer.content[source_row]
                indices = [j for j in _V2_SAFE_ROWS if j < len(row)]
                if len(matrix[i]) != len(indices):
                    raise Epro2Error(f"V2 SAFE row {i} has a different number of cells")
                for column, j in enumerate(indices):
                    yield (f"safeSpacing[layerId={layer.layerId}].content[{source_row}][{j}]",
                           matrix[i][column], row[j], [i, column], (source_row, j))
    elif isinstance(context, Track):
        values = _legacy_array(v2)
        if len(values) != 3:
            raise Epro2Error("expected three V2 TRACK widths")
        for layer in context.track.content:
            for index, name in enumerate(("stroMin", "stroDef", "stroMax")):
                yield f"track[layerId={layer.layerId}].{name}", values[index], getattr(layer, name), index + 1, None
    elif isinstance(context, Differential):
        values = _legacy_array(v2)
        if len(values) not in (6, 7) or values[5] is not None:
            raise Epro2Error("unverified V2 differential gap layout")
        for field, section, names, start in (
                ("stroWidth", context.stroWidth, ("stroMin", "stroDef", "stroMax"), 0),
                ("spacing", context.spacing, ("spacMin", "spacDef"), 3)):
            for layer in section.content:
                for i, name in enumerate(names, start):
                    yield f"{field}[layerId={layer.layerId}].{name}", values[i], getattr(layer, name), i + 1, None
        if len(values) == 7:
            yield "differPairLenTolerMax", values[6], context.differPairLenTolerMax, 7, None
    else:
        if not isinstance(v2, dict) or v2.get("unit") not in ("mil", "mm"):
            raise Epro2Error("unsupported V2 named rule payload or unit")
        for field in fields(context):
            if field.name != "unit":
                yield field.name, v2[field.name], getattr(context, field.name), field.name, None


def check_v2_projection(rows, model: RuleSet, *, allowed_safe_cells=None) -> dict:
    """Check all comparable rule cells/fields. V2's stored values are mil."""
    allowed = allowed_safe_cells or {}
    seen = set()
    approved_used = set()
    model_rules = {(r.kind, r.name): r for r in model.rules}
    differences, cells = [], []
    for row in rows:
        if row[0] != "RULE" or str(row[1]) not in _V2_RULES:
            continue
        kind, name = _V2_RULES[str(row[1])], row[2]
        key = kind, name
        try:
            if key in seen:
                raise Epro2Error("duplicate V2 rule")
            seen.add(key)
            rule = model_rules[key]
            if (row[3] == 1) != rule.default:
                raise Epro2Error("default state differs")
            for path, old, new, legacy, coord in _compare_fields(rule, row[4]):
                key = (name, *coord) if coord is not None and rule.default else None
                unchanged = _numeric(old, path) == new
                approved = key in allowed and allowed[key] == new
                if key in allowed:
                    approved_used.add(key)
                compatible = approved if key in allowed else unchanged
                cells.append({"type": kind, "name": name, "line": rule.line, "field": path,
                              "v2_field": legacy, "epro2_cell": coord, "v2_mil": old, "epro2_mil": new,
                              "authorized_value_mil": allowed.get(key), "matches": compatible,
                              "status": ("SOURCE_RULES_MODIFIED" if approved and not unchanged else
                                         "MATCHED" if compatible else "UNEXPECTED_DIFFERENCE")})
            if isinstance(rule.context, Safe) and rule.default:
                for name_key, i, j in allowed:
                    approved_key = (name_key, i, j)
                    if name_key != name or i in _V2_SAFE_ROWS and j in _V2_SAFE_ROWS:
                        continue
                    for layer in rule.context.safeSpacing:
                        if not 0 <= i < 13 or not 0 <= j < len(layer.content[i]):
                            raise Epro2Error(f"approved SAFE cell [{i},{j}] does not exist")
                        value = layer.content[i][j]
                        approved = value == allowed[approved_key]
                        approved_used.add(approved_key)
                        cells.append({"type": kind, "name": name, "line": rule.line,
                                      "field": f"safeSpacing[layerId={layer.layerId}].content[{i}][{j}]",
                                      "epro2_cell": [i, j], "v2_field": None, "v2_mil": None, "epro2_mil": value,
                                      "authorized_value_mil": allowed[approved_key], "matches": approved,
                                      "status": ("VERIFIED_DECLARED_VALUE" if approved else "UNEXPECTED_DIFFERENCE"),
                                      "legacy_evidence": "cell not representable in V2"})
        except (TypeError, ValueError, KeyError, IndexError) as error:
            differences.append({"type": kind, "name": name, "reason": str(error)})
    for key, rule in model_rules.items():
        if rule.kind in _V2_RULES.values() and key not in seen:
            differences.append({"type": rule.kind, "name": rule.name, "line": rule.line,
                                "reason": "corresponding V2 rule is absent"})
    for key in sorted(allowed.keys() - approved_used):
        differences.append({"type": "SAFE", "authorized_cell": key,
                            "reason": "authorized cell did not match a unique default matrix"})
    differing_cells = [v for v in cells if not v["matches"]]
    return {"matches": not (model.blocked or differences or differing_cells) and any(v["type"] == "SAFE" for v in cells),
            "checked_fields": len(cells),
            "checked_safe_cells": sum(v["type"] == "SAFE" and v["v2_field"] is not None for v in cells),
            "declared_only_cells": sum(v.get("v2_field") is None for v in cells),
            "approved_changes": [v for v in cells if v["status"] == "SOURCE_RULES_MODIFIED"],
            "fields": cells, "differing_cells": differing_cells, "rule_differences": differences,
            "schema_diagnostics": model.diagnostics}


def pour_rule_coverage(document: Document, model: RuleSet, *, trace=None) -> list[dict]:
    """Resolve SAFE and connection independently for each declared source POUR."""
    selectors = {(s.target_type, s.target): s for s in model.selectors}
    layer_types = {record.identifier[1]: record.data["layerType"] for record in document.records
                   if record.kind == "LAYER" and isinstance(record.identifier, tuple)
                   and len(record.identifier) == 2 and isinstance(record.data, dict) and "layerType" in record.data}
    coverage = []

    def select(kind, name):
        fallback = name in (None, "", "default")
        matches = [r for r in model.rules
                   if r.kind == kind and (r.default if fallback else r.name == name)]
        if len(matches) != 1:
            raise Epro2Error(f"{kind} rule reference {name!r} resolves to {len(matches)} records")
        return matches[0]

    for record in document.records:
        if record.kind != "POUR":
            continue
        entry = {"source_id": record.identifier, "line": record.line}
        coverage.append(entry)
        try:
            d = record.data
            zone, network, layer = d["name"], d["netName"], d["layerId"]
            entry.update(pour_name=zone, net=network, layer=layer)
            if layer not in layer_types:
                raise Epro2Error("source POUR layer type is unavailable")
            plane = layer_types[layer] == "PLANE"
            connection_type = "PLANE" if plane else "COPPER"
            custom = selectors.get(("POUR", record.identifier))
            assigned_net = selectors.get(("NET", network))
            matrix_name, connection_name = None, None
            matrix_source = connection_source = "default"
            if custom:
                matrix_name = custom.ruleKeyValue.get("SAFE")
                connection_name = custom.ruleKeyValue.get(connection_type)
                matrix_source = f"POUR.ruleKeyValue.SAFE at line {custom.line}"
                connection_source = f"POUR.ruleKeyValue.{connection_type} at line {custom.line}"
            elif assigned_net:
                if plane:
                    matrix_name = assigned_net.innerPlaneValue.get("PLANE")
                    matrix_source = f"NET.innerPlaneValue.PLANE at line {assigned_net.line}"
                else:
                    matrix_name = assigned_net.copperValue.get("COPPER")
                    matrix_source = f"NET.copperValue.COPPER at line {assigned_net.line}"
            matrix = select("SAFE", matrix_name)
            connection = select(connection_type, connection_name)
            selected = matrix.context.safeSpacing
            if matrix.context.isForAll != "ALL":
                selected = tuple(item for item in selected if item.layerId == layer)
            if len(selected) != 1 or not selected[0].isOpen:
                raise Epro2Error("no enabled SAFE matrix for source POUR layer")
            values = selected[0].content
            if trace is not None:
                matrix_selector = custom or assigned_net
                trace[record.identifier] = {
                    "matrix": (matrix_selector.line, "ruleKeyValue.SAFE" if custom else
                               "innerPlaneValue.PLANE" if plane else "copperValue.COPPER") if matrix_selector else None,
                    "connection": (custom.line, f"ruleKeyValue.{connection_type}") if custom else None,
                }
            entry.update(status="RESOLVED", matrix=matrix.name, matrix_line=matrix.line,
                         matrix_source=matrix_source, matrix_reference=matrix_name,
                         connection=connection.name, connection_line=connection.line,
                         connection_source=connection_source, connection_reference=connection_name,
                         clearance_row_mil=list(values[7]),
                         clearance_column_mil={i: values[i][7] for i in range(8, 13)},
                         local_clearance_minimum_mil=min(values[7]))
        except (TypeError, KeyError, ValueError) as error:
            entry.update(status="BLOCKED", reason=str(error))
    return coverage
