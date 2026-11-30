"""Read EasyEDA Pro V3 snapshots and, optionally, resolve effective log records."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .epro import EproError, inspect_epro
from .epro_net_audit import pcb_document_records


class Epro2Error(EproError):
    """An unavailable, ambiguous, or unsupported rules snapshot."""


@dataclass(frozen=True)
class Record:
    kind: str
    identifier: str | tuple
    ticket: int
    line: int
    data: object


@dataclass
class Document:
    kind: str
    uuid: str
    first_line: int
    records: list[Record] = field(default_factory=list)
    client: str | None = None


@dataclass
class Snapshot:
    path: Path
    sha256: str
    member: str
    project: dict
    documents: list[Document]
    diagnostics: list[dict]

    def pcb(self, pcb_id: str) -> Document:
        matches = [doc for doc in self.documents if doc.kind == "PCB" and doc.uuid == pcb_id]
        if len(matches) != 1:
            raise Epro2Error(f"PCB UUID {pcb_id}: expected one document, found {len(matches)}")
        return matches[0]


def _identity(text: str) -> str | tuple:
    def freeze(data):
        if isinstance(data, list):
            return tuple(freeze(item) for item in data)
        if type(data) in (str, int) or type(data) is float and math.isfinite(data):
            return data
        raise Epro2Error("invalid structured record ID")

    if not isinstance(text, str) or not text:
        raise Epro2Error("missing record ID")
    if not text.startswith("["):
        return text
    parsed = freeze(json.loads(text))
    if not parsed:
        raise Epro2Error("empty structured record ID")
    return parsed


def read_epro2(path: Path, *, effective: bool = False) -> Snapshot:
    path = Path(path).resolve()
    if path.suffix.lower() != ".epro2":
        raise Epro2Error("source must be an .epro2 archive")
    try:
        with ZipFile(path) as archive:
            members = archive.namelist()
            logs = [name for name in members if Path(name).suffix.lower() == ".epru"]
            if len(set(members)) != len(members) or "project2.json" not in members or len(logs) != 1:
                raise Epro2Error("expected unique archive entries, project2.json and one .epru")
            metadata = json.loads(archive.read("project2.json").decode("utf-8-sig"))
            if not isinstance(metadata, dict):
                raise Epro2Error("project2.json must be an object")
            log, = logs
            log_text = archive.read(log).decode("utf-8-sig")
            physical_eof = not log_text.endswith(("\r", "\n"))
            lines = log_text.rstrip("\r\n").split("\n")
    except (BadZipFile, OSError, ValueError) as error:
        raise Epro2Error(f"{path.name}: {error}") from error

    snapshot = Snapshot(path, sha256(path.read_bytes()).hexdigest(), log, metadata, [], [])
    decoder = json.JSONDecoder()
    current = None
    seen = {}
    for line_no, text in enumerate(lines, 1):
        text = text.strip()
        if not text:
            continue
        provenance = {"line": line_no, "document_uuid": current.uuid if current else None,
                      "document_type": current.kind if current else None}
        try:
            header, offset = decoder.raw_decode(text)
            if not isinstance(header, dict) or not isinstance(header.get("type"), str):
                raise Epro2Error("record header must contain type")
            kind = header["type"]
            rest = text[offset:].lstrip()
            if not rest.startswith("||"):
                raise Epro2Error("record separator is missing")
            legacy_blob = (line_no == len(lines) and current is not None and current.kind == kind == "BLOB"
                           and not rest.endswith("|"))
            font_at_eof = (effective and physical_eof and line_no == len(lines) and current is not None
                           and current.kind == kind == "FONT" and not rest.endswith("|"))
            if not rest.endswith("|") and not (legacy_blob or font_at_eof):
                raise Epro2Error("record terminator is missing")
            body = rest[2:] if legacy_blob or font_at_eof else rest[2:-1]
            data = json.loads(body) if body.strip() else None
            if font_at_eof and (not isinstance(data, dict) or set(data) != {"width", "height", "path"}
                                or any(type(data[k]) not in (int, float) or not math.isfinite(data[k])
                                       for k in ("width", "height"))
                                or not isinstance(data["path"], list) or not data["path"]):
                raise Epro2Error("unterminated FONT does not contain a complete glyph body")
            if legacy_blob:
                snapshot.diagnostics.append({**provenance, "code": "final_blob_terminator_absent",
                                             "severity": "info"})
            if kind == "DOCHEAD":
                if not isinstance(data, dict) or any(not isinstance(data.get(k), str) or not data[k]
                                                     for k in ("docType", "uuid")):
                    raise Epro2Error("DOCHEAD requires docType and uuid")
                current = Document(data["docType"], data["uuid"], line_no, client=data.get("client"))
                snapshot.documents.append(current)
                seen = {}
                continue
            if current is None:
                raise Epro2Error("record is outside a document")
            if type(header.get("ticket")) is not int:
                raise Epro2Error("missing integer ticket")
            identifier = _identity(header.get("id", kind) if effective else header.get("id"))
            if font_at_eof:
                if not isinstance(identifier, tuple):
                    raise Epro2Error("unterminated FONT must have a structured glyph ID")
                snapshot.diagnostics.append({**provenance, "code": "final_font_terminator_absent",
                                             "severity": "info", "record_type": kind, "record_id": identifier})
            record = Record(kind, identifier, header["ticket"], line_no, data)
            key = kind, identifier
            if key in seen and not effective:
                snapshot.diagnostics.append({**provenance, "code": "duplicate_record", "first_line": seen[key],
                                             "record_type": kind, "record_id": identifier, "severity": "error"})
            else:
                seen[key] = line_no
            current.records.append(record)
        except ValueError as error:
            snapshot.diagnostics.append({**provenance, "code": "unparsed_line", "reason": str(error),
                                         "severity": "error"})
    if effective:
        _resolve_log(snapshot)
    return snapshot


def _resolve_log(snapshot: Snapshot) -> None:
    """Materialize latest complete bodies. Equal-ticket client ambiguity is explicit."""
    groups = defaultdict(list)
    for block in snapshot.documents:
        groups[block.uuid].append(block)
    resolved = []
    for uuid, blocks in groups.items():
        first = blocks[0]
        doc = Document(first.kind, uuid, first.first_line)
        if any(block.kind != doc.kind for block in blocks):
            snapshot.diagnostics.append({"document_uuid": uuid, "severity": "error",
                                         "code": "conflicting_document_types",
                                         "lines": [block.first_line for block in blocks]})
            continue
        histories = defaultdict(list)
        for block in blocks:
            for row in block.records:
                histories[row.kind, row.identifier].append((block.client, row))
        for (kind, identity), history in histories.items():
            ticket = max(row.ticket for _, row in history)
            finalists = [(client, row) for client, row in history if row.ticket == ticket]
            if len(finalists) > 1 and all(isinstance(client, str) and client for client, _ in finalists):
                client = min(client for client, _ in finalists)
                finalists = [(sender, row) for sender, row in finalists if sender == client]
            selected = finalists[0][1]
            detail = {"document_uuid": uuid, "document_type": doc.kind, "record_type": kind,
                      "record_id": identity, "line": selected.line, "ticket": ticket}
            if any(row.data != selected.data for _, row in finalists):
                snapshot.diagnostics.append({**detail, "severity": "error",
                                             "code": "ambiguous_latest_record",
                                             "lines": [row.line for _, row in finalists]})
                continue
            if len(history) > 1:
                snapshot.diagnostics.append({**detail, "severity": "info", "code": "log_history_resolved",
                                             "history_lines": [row.line for _, row in history]})
            if selected.data is None or selected.data == "":
                snapshot.diagnostics.append({**detail, "severity": "info", "code": "record_deleted"})
            else:
                doc.records.append(selected)
        markers = [row for row in doc.records if row.kind == "DELETE_DOC"]
        if markers:
            if len(markers) != 1 or not isinstance(markers[0].data, dict) or type(markers[0].data.get("isDelete")) is not bool:
                snapshot.diagnostics.append({"document_uuid": uuid, "severity": "error",
                                             "code": "ambiguous_document_deletion",
                                             "lines": [row.line for row in markers]})
                continue
            marker, = markers
            if marker.data["isDelete"]:
                snapshot.diagnostics.append({"document_uuid": uuid, "severity": "info",
                                             "code": "document_deleted", "line": marker.line})
                continue
            doc.records.remove(marker)
        doc.records.sort(key=lambda row: row.line)
        resolved.append(doc)
    snapshot.documents = resolved


def discover_epro2(v2: Path, pcb_id: str) -> tuple[Snapshot | None, list[dict]]:
    """Find a unique neighbouring PCB UUID. Report invalid neighbours explicitly."""
    matches, diagnostics = [], []
    for path in sorted(Path(v2).parent.iterdir()):
        if not path.is_file() or path.suffix.lower() != ".epro2":
            continue
        try:
            snapshot = read_epro2(path)
        except Epro2Error as error:
            diagnostics.append({"file": str(path), "reason": str(error)})
            continue
        if any(doc.kind == "PCB" and doc.uuid == pcb_id for doc in snapshot.documents):
            snapshot.pcb(pcb_id)
            matches.append(snapshot)
    if len(matches) > 1:
        raise Epro2Error("multiple .epro2 files share the PCB UUID: " +
                         ", ".join(str(snapshot.path) for snapshot in matches))
    return (matches[0] if matches else None), diagnostics


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Epro2Error("expected finite geometry coordinate")
    return round(value, 4) or 0


def _point(x, y):
    return _number(x), _number(y)


def _edge(start, end, sweep=0):
    return (start, end, sweep) if start <= end else (end, start, -sweep)


def _rings(path):
    if not isinstance(path, list) or not path:
        raise Epro2Error("empty or invalid path")
    return path if isinstance(path[0], list) else [path]


def _path_key(path, *, filled):
    if not isinstance(path, list) or not path:
        raise Epro2Error("empty path")
    if isinstance(path[0], str):
        prefix = path[0]
        if (prefix, len(path)) not in (("R", 7), ("CIRCLE", 4)):
            raise Epro2Error(f"unverified path command: {prefix}")
        return prefix, tuple(map(_number, path[1:]))
    first = previous = _point(*path[:2])
    edges = []
    index = 2
    while index < len(path):
        token = path[index]
        angle = 0
        if token == "L":
            index += 1
        elif token in ("ARC", "CARC"):
            angle = _number(path[index + 1])
            if not 0 < abs(angle) < 360:
                raise Epro2Error("unsupported path sweep")
            index += 2
        end = _point(*path[index:index + 2])
        if previous != end or angle:
            edges.append(_edge(previous, end, angle))
        previous = end
        index += 2
    if filled and previous != first:
        edges.append(_edge(previous, first))
    if not edges:
        raise Epro2Error("path has no geometry")
    return "edges", tuple(sorted(edges))


def _path_keys(path, *, filled=True):
    return tuple(sorted(_path_key(ring, filled=filled) for ring in _rings(path)))


def _attributes(data):
    return tuple(data.get(k, "") for k in ("Unique ID",))


def _pad_shape(kind, width, height, corner=0):
    if kind not in ("RECT", "ELLIPSE", "OVAL"):
        raise Epro2Error(f"unverified PAD geometry: {kind}")
    return kind, _number(width), _number(height), _number(corner)


def _hole(kind, width, height):
    if kind not in ("ROUND", "SLOT"):
        raise Epro2Error(f"unverified drill type: {kind}")
    return kind, _number(width), _number(height)


def _v2_key(row):
    kind = row[0]
    if kind in ("LINE", "ARC"):
        start, end = _point(*row[5:7]), _point(*row[7:9])
        sweep = _number(row[9]) if kind == "ARC" else 0
        return row[4], row[3], _edge(start, end, sweep), _number(row[10] if kind == "ARC" else row[9])
    if kind == "VIA":
        if row[9] not in (0, "NORMAL"):
            raise Epro2Error("unverified V2 via span")
        return row[3], _point(*row[5:7]), _number(row[7]), _number(row[8])
    if kind == "PAD":
        if row[11]:
            raise Epro2Error("per-layer PAD stack not verified")
        return (row[4], row[3], str(row[5]), _point(*row[6:8]), _number(row[8] % 360),
                _hole(*(row[9] or ("ROUND", 0, 0))), _pad_shape(*row[10]),
                _point(*row[12:14]), _number(row[14] % 360), bool(row[15]))
    if kind == "COMPONENT":
        return row[3], _point(*row[4:6]), _number(row[6] % 360), _attributes(row[7])
    if kind == "REGION":
        return row[3], _number(row[4]), tuple(sorted(row[5])), _path_keys(row[6])
    if kind == "POUR":
        style, fine = row[9]
        return (row[4], row[3], row[6], row[7], _number(row[5]), style, _number(fine),
                bool(row[10]), _path_keys(row[8]))
    if kind == "FILL":
        if row[6] != 0:
            raise Epro2Error("unverified V2 FILL style")
        return row[4], row[3], _number(row[5]), _path_keys(row[7])
    if kind == "POLY":
        return row[4], row[3], _number(row[5]), _path_keys(row[6], filled=False)
    raise Epro2Error(f"unverified V2 object: {kind}")


def _v3_key(record):
    kind, data = record.kind, record.data
    if not isinstance(data, dict):
        raise Epro2Error("object data is missing")
    if kind in ("LINE", "ARC"):
        start = _point(data["startX"], data["startY"])
        end = _point(data["endX"], data["endY"])
        if kind == "ARC" and data.get("arcType") != "DOT":
            raise Epro2Error("unverified V3 arc type")
        sweep = _number(data["angle"]) if kind == "ARC" else 0
        return data["layerId"], data["netName"], _edge(start, end, sweep), _number(data["width"])
    if kind == "VIA":
        if data["viaType"] != "NORMAL":
            raise Epro2Error("unverified V3 via span")
        return (data["netName"], _point(data["centerX"], data["centerY"]),
                _number(data["holeDiameter"]), _number(data["viaDiameter"]))
    if kind == "PAD":
        if data["specialPad"]:
            raise Epro2Error("per-layer PAD stack not verified")
        hole = data["hole"]
        drill = _hole(hole["holeType"], hole["width"], hole["height"]) if hole else _hole("ROUND", 0, 0)
        shape = data["defaultPad"]
        if shape.keys() - {"padType", "width", "height"}:
            raise Epro2Error("additional PAD shape fields are unverified")
        return (data["layerId"], data["netName"], str(data["num"]), _point(data["centerX"], data["centerY"]),
                _number(data["padAngle"] % 360), drill, _pad_shape(shape["padType"], shape["width"], shape["height"]),
                _point(data["padOffsetX"], data["padOffsetY"]), _number(data["relativeAngle"] % 360), data["plated"])
    if kind == "COMPONENT":
        return data["layerId"], _point(data["x"], data["y"]), _number(data["angle"] % 360), _attributes(data["attrs"])
    if kind == "REGION":
        flags = {"COPPER": 7}
        if data["regionType"] != "PROHIBIT":
            raise Epro2Error("unverified V3 region type")
        return (data["layerId"], _number(data["width"]), tuple(sorted(flags[x] for x in data["prohibitType"])),
                _path_keys(data["path"]))
    if kind == "POUR":
        pour = data["pourType"]
        return (data["layerId"], data["netName"], data["name"], data["order"], _number(data["width"]),
                pour["pourType"], _number(pour["fineness"]), data["keepIsland"], _path_keys(data["path"]))
    if kind == "FILL":
        if data["fillStyle"] != "SOLID" or data.get("isBridgingCopper"):
            raise Epro2Error("unverified V3 FILL style or bridging geometry")
        return data["layerId"], data["netName"], _number(data["width"]), _path_keys(data["path"])
    if kind == "POLY":
        return data["layerId"], data["netName"], _number(data["width"]), _path_keys(data["path"], filled=False)
    raise Epro2Error(f"unverified V3 object: {kind}")


FINGERPRINT_TYPES = ("LINE", "ARC", "VIA", "PAD", "FILL", "POUR", "REGION", "POLY", "COMPONENT")
POURED_XOR_LIMIT_MM2 = .25


def _poured_polygon(path, *, evidence, reconstructions):
    from shapely import GeometryCollection, Polygon
    from ..conversion.repair.epro_fills import linear_contour, source_pieces

    rings = []
    for ring_index, ring in enumerate(_rings(path)):
        if ring[0] == "CIRCLE" and len(ring) == 4:
            from shapely import Point

            x, y, radius = ring[1:]
            polygon = Point(x * .254, -y * .254).buffer(radius * .254, quad_segs=512)
        else:
            pieces = source_pieces(ring, (0, 0), angle_divisor=1)
            for piece in pieces:
                for key in ("start", "end"):
                    piece[key] = tuple(v * 10 for v in piece[key])
            pts, _ = linear_contour(pieces)
            polygon = Polygon([p[1:] for p in pts[1:]])
        if not polygon.is_valid:
            from ..kicad.gerber_geometry import reconstruct_contour
            from shapely.validation import explain_validity

            validity = explain_validity(polygon)
            try:
                polygon, proof = reconstruct_contour(polygon)
            except ValueError as error:
                raise Epro2Error(f"{evidence}, ring {ring_index}: {validity}; {error}") from error
            reconstructions.append({**evidence, "ring": ring_index, "original_reason": validity,
                                    "reconstruction": proof})
        if polygon.is_empty or polygon.area <= 0:
            raise Epro2Error(f"{evidence}, ring {ring_index}: empty saved POURED ring")
        rings.append(polygon)
    # Disjoint rings are islands. Nested rings toggle fill. Crossing rings
    # have no established interpretation in this verifier.
    geometry = GeometryCollection()
    for index, ring in enumerate(rings):
        for other in rings[:index]:
            if ring.overlaps(other) or ring.equals(other):
                raise Epro2Error("ambiguous crossing or duplicate POURED rings")
        geometry = geometry.symmetric_difference(ring)
    return geometry


def _poured_shapes(rows, document, v2_keys, v3_keys, reconstructions):
    from shapely import union_all

    old, new = defaultdict(list), defaultdict(list)
    for row in rows:
        if row[0] != "POURED":
            continue
        if row[3] != 0 or row[4] is not True:
            raise Epro2Error(f"unsupported POURED stroke/fill in V2 record {row[1]}")
        old[v2_keys[row[2]]].append(_poured_polygon(row[5], evidence={"v2_record": row[1]},
                                                  reconstructions=reconstructions))
    for record in document.records:
        if record.kind != "POURED":
            continue
        identity = record.identifier
        if not isinstance(identity, tuple) or len(identity) != 2 or identity[0] != "POURED":
            raise Epro2Error(f"unverified POURED owner at line {record.line}")
        for piece_index, piece in enumerate(record.data["pourFill"]):
            if piece["strokeWidth"] != 0 or piece["fill"] is not True:
                raise Epro2Error(f"unsupported POURED stroke/fill at line {record.line}")
            new[v3_keys[identity[1]]].append(_poured_polygon(piece["path"],
                                                           evidence={"epro2_line": record.line, "part": piece_index},
                                                           reconstructions=reconstructions))
    return [{key: union_all(list_of_shapes) for key, list_of_shapes in side.items()} for side in (old, new)]


def compare_geometry(rows, document: Document) -> dict:
    rows = pcb_document_records(rows)
    source = {kind: Counter() for kind in FINGERPRINT_TYPES}
    supplement = {kind: Counter() for kind in FINGERPRINT_TYPES}
    diagnostics = []
    old_owners, new_owners = {}, {}
    for row in rows:
        if row[0] not in source:
            continue
        try:
            key = _v2_key(row)
            source[row[0]][key] += 1
            if row[0] == "POUR":
                old_owners[row[1]] = key
        except (TypeError, ValueError, IndexError, KeyError) as error:
            diagnostics.append({"file": "v2", "type": row[0], "id": row[1], "reason": str(error)})
    for record in document.records:
        if record.kind not in supplement:
            continue
        try:
            key = _v3_key(record)
            supplement[record.kind][key] += 1
            if record.kind == "POUR":
                new_owners[record.identifier] = key
        except (TypeError, ValueError, IndexError, KeyError) as error:
            diagnostics.append({"file": "epro2", "type": record.kind, "line": record.line, "reason": str(error)})
    result = {"coordinate_decimals": 4, "objects": {}, "diagnostics": diagnostics}
    matched = True
    for kind in FINGERPRINT_TYPES:
        left, right = source[kind], supplement[kind]
        removed, added = left - right, right - left
        matched &= not (removed or added)
        result["objects"][kind] = {"v2": left.total(), "epro2": right.total(),
                                   "v2_only": removed.total(), "epro2_only": added.total(),
                                   "v2_examples": list(removed.items())[:3], "epro2_examples": list(added.items())[:3]}
    poured = {"limit_mm2": POURED_XOR_LIMIT_MM2, "v2_records": sum(r[0] == "POURED" for r in rows),
              "epro2_records": sum(r.kind == "POURED" for r in document.records), "owners": [],
              "layers": {}, "contour_reconstructions": []}
    result["poured"] = poured
    try:
        from shapely import GeometryCollection, union_all
        from shapely.errors import GEOSException

        if (len(old_owners) != len(set(old_owners.values())) or len(new_owners) != len(set(new_owners.values()))
                or set(old_owners.values()) != set(new_owners.values())):
            raise Epro2Error("POURED requires a unique matched source POUR outline")
        old, new = _poured_shapes(rows, document, old_owners, new_owners, poured["contour_reconstructions"])
        for key in sorted(old.keys() | new.keys(), key=str):
            a, b = (side.get(key, GeometryCollection()) for side in (old, new))
            poured["owners"].append({"layer": key[0], "net": key[1], "name": key[2], "order": key[3],
                                     "v2_area_mm2": a.area, "epro2_area_mm2": b.area,
                                     "xor_mm2": a.symmetric_difference(b).area})
        for layer in sorted({key[0] for key in old.keys() | new.keys()}):
            a, b = (union_all([shape for owner, shape in side.items() if owner[0] == layer])
                    for side in (old, new))
            poured["layers"][layer] = {"v2_area_mm2": a.area, "epro2_area_mm2": b.area,
                                       "xor_mm2": a.symmetric_difference(b).area}
        poured["matches"] = all(pair["xor_mm2"] <= POURED_XOR_LIMIT_MM2 for pair in poured["owners"])
    except (TypeError, ValueError, IndexError, KeyError, GEOSException) as error:
        poured.update(matches=False, reason=str(error))
    result["matches"] = matched and not diagnostics and poured["matches"]
    return result


def v2_rows(path: Path, pcb_id: str):
    """Read precisely the PCB document named by the V2 project."""
    with ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n == f"PCB/{pcb_id}.epcb"]
        if len(names) != 1:
            raise Epro2Error("V2 PCB member is missing or ambiguous")
        return pcb_document_records([json.loads(line) for line in archive.read(names[0]).decode(
            "utf-8-sig").split("\n") if line.strip()])


def check_pair(v2: Path, pcb_id: str, snapshot: Snapshot) -> dict:
    v2 = Path(v2).resolve()
    inspection = inspect_epro(v2)
    if pcb_id not in {design["pcb_id"] for design in inspection["designs"]}:
        raise Epro2Error("V2 project.json does not reference this PCB UUID")
    pcb = snapshot.pcb(pcb_id)
    result = {"schema": "jlc2kicad-epro2-pair/v1", "pcb_uuid": pcb_id, "v2": str(v2),
              "v2_sha256": inspection["sha256"], "epro2": str(snapshot.path),
              "epro2_sha256": snapshot.sha256, "epro2_pcb_line": pcb.first_line,
              "epro2_diagnostics": snapshot.diagnostics}
    geometry = compare_geometry(v2_rows(v2, pcb_id), pcb)
    result.update(geometry=geometry, matches=geometry["matches"] and
                  not any(d["severity"] == "error" for d in snapshot.diagnostics))
    return result
