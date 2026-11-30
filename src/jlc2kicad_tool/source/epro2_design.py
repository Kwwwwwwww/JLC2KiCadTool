"""Effective V3 documents and source-only references for the direct writer."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from .epro import safe_name
from .epro2 import Document, Epro2Error, Record, Snapshot
from ..kicad.kicad_document import S

LIBRARY = "project-easyedapro"


def expr(name, *args):
    return [S(name), *args]


def uid(document, *role):
    return str(uuid5(NAMESPACE_URL, "easyeda-pro-v3/" + repr((document, *role))))


def origin(doc: Document, row: Record | None = None) -> dict:
    return {"document": doc.uuid, "document_type": doc.kind, "record": row.identifier if row else None,
            "type": row.kind if row else "DOCHEAD", "line": row.line if row else doc.first_line}


class Coverage:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.diagnostics = list(snapshot.diagnostics)
        self.objects = []

    def issue(self, doc, row, reason, *, critical=True, **details):
        self.diagnostics.append({**origin(doc, row), "severity": "error" if critical else "warning",
                                 "reason": reason, **details})

    def record(self, doc, row, target, **details):
        self.objects.append({**origin(doc, row), "target": target, **details})

    def report(self):
        source = Counter((doc.kind, row.kind) for doc in self.snapshot.documents for row in doc.records)
        mapped = Counter((row["document_type"], row["type"]) for row in self.objects)
        return {"source_sha256": self.snapshot.sha256, "log_member": self.snapshot.member,
                "editor_version": self.snapshot.project.get("editorVersion"),
                "records": [{"document_type": k[0], "kind": k[1], "effective": n,
                             "mapped_or_accounted": mapped[k]} for k, n in sorted(source.items())],
                "objects": self.objects, "diagnostics": self.diagnostics}

    @property
    def incomplete(self):
        return any(x.get("severity") == "error" for x in self.diagnostics)


def title(doc):
    return str(meta(doc).get("title") or doc.uuid)


def meta(doc):
    row = unique(doc, "META")
    return row.data


def unique(doc, kind):
    rows = [r for r in doc.records if r.kind == kind]
    if len(rows) != 1 or not isinstance(rows[0].data, dict):
        raise Epro2Error(f"{doc.kind} {doc.uuid}: expected a single {kind} object")
    return rows[0]


def library_names(documents):
    names = {d.uuid: safe_name(title(d), d.kind) for d in documents}
    counts = Counter(name.casefold() for name in names.values())
    for key, name in names.items():
        if counts[name.casefold()] > 1:
            names[key] = f"{name}-{uid(key, 'library').split('-')[0]}"
    if len({n.casefold() for n in names.values()}) != len(names):
        raise Epro2Error("library filename collision")
    return names


@dataclass(frozen=True)
class Design:
    snapshot: Snapshot
    board: Document | None
    pcb: Document | None
    schematic: Document
    pages: tuple[Document, ...]
    docs: dict[str, Document]

    @property
    def root(self):
        return uid(self.schematic.uuid, "root")

    def lookup(self, key, kind):
        doc = self.docs.get(key)
        if doc is None or doc.kind != kind:
            raise Epro2Error(f"unresolved {kind} reference {key!r}")
        return doc

    def sheet_path(self, page):
        return "/" + self.root + "/" + uid(page.uuid, "sheet")


class DesignCatalog:
    """Inventory effective documents before deciding which associations are usable."""
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.docs = {doc.uuid: doc for doc in snapshot.documents}
        if len(self.docs) != len(snapshot.documents):
            raise Epro2Error("duplicate effective document UUID")
        self.diagnostics = []
        metadata, issues = {}, defaultdict(list)
        owners = {"SCH": defaultdict(list), "PCB": defaultdict(list), "SCH_PAGE": defaultdict(list)}
        for doc in snapshot.documents:
            if doc.kind not in ("BOARD", *owners):
                continue
            try:
                metadata[doc.uuid] = meta(doc)
                if doc.kind == "BOARD":
                    continue
                field, owner_kind = ("schematic", "SCH") if doc.kind == "SCH_PAGE" else ("board", "BOARD")
                owner_id = metadata[doc.uuid].get(field)
                if not isinstance(owner_id, str) or not owner_id:
                    raise Epro2Error(f"{doc.kind} {doc.uuid}: missing {field} association")
                owners[doc.kind][owner_id].append(doc.uuid)
                owner = self.docs.get(owner_id)
                if owner is None or owner.kind != owner_kind:
                    raise Epro2Error(f"{doc.kind} {doc.uuid}: no uniquely declared {owner_kind} {owner_id}")
            except Epro2Error as error:
                issues[doc.uuid].append(str(error))
                self.diagnostics.append({**origin(doc), "reason": str(error)})

        self.boards, self.schematics = [], []
        sch_by_id = {}
        for doc in snapshot.documents:
            if doc.kind != "SCH":
                continue
            info = metadata.get(doc.uuid, {})
            pages = owners["SCH_PAGE"][doc.uuid]
            problems = [] if doc.uuid in metadata else list(issues[doc.uuid])
            if not pages:
                problems.append(f"SCH {doc.uuid}: missing source pages")
            for key in pages:
                problems.extend(issues[key])
                z = metadata[key].get("zIndex")
                if z is not None and type(z) not in (int, float):
                    problems.append(f"SCH_PAGE {key}: invalid page order")
            if not problems:
                pages = sorted(pages, key=lambda key: (metadata[key].get("zIndex") or 0, self.docs[key].first_line))
            row = {"index": len(self.schematics) + 1, "name": str(info.get("title") or doc.uuid),
                   "schematic_id": doc.uuid, "board_id": info.get("board"), "page_ids": pages,
                   "diagnostics": problems, "association_diagnostics": issues[doc.uuid]}
            self.schematics.append(row)
            sch_by_id[doc.uuid] = row
        for doc in snapshot.documents:
            if doc.kind != "BOARD":
                continue
            sch_ids, pcb_ids = owners["SCH"][doc.uuid], owners["PCB"][doc.uuid]
            problems = list(issues[doc.uuid])
            if len(sch_ids) != 1 or len(pcb_ids) != 1:
                problems.append(f"BOARD {doc.uuid}: conversion requires exactly one SCH and one PCB")
            for key in sch_ids:
                problems.extend(sch_by_id[key]["diagnostics"])
            for key in pcb_ids:
                problems.extend(issues[key])
            self.boards.append({"index": len(self.boards) + 1, "name": str(metadata.get(doc.uuid, {}).get("title") or doc.uuid),
                                "board_id": doc.uuid, "pcb_ids": pcb_ids, "schematic_ids": sch_ids,
                                "pcb_id": pcb_ids[0] if len(pcb_ids) == 1 else None,
                                "schematic_id": sch_ids[0] if len(sch_ids) == 1 else None,
                                "diagnostics": problems})
        for board in self.boards:
            if board["diagnostics"]:
                for key in board["schematic_ids"]:
                    sch_by_id[key]["association_diagnostics"].extend(board["diagnostics"])
        self._sch_by_id = sch_by_id

    def select(self, selection=None, *, schematic_only=False):
        kind, choices = ("SCH", self.schematics) if schematic_only else ("BOARD", self.boards)
        key = "schematic_id" if schematic_only else "board_id"
        if selection is not None:
            choices = [row for row in choices if selection in (str(row["index"]), row["name"], row[key])]
            if len(choices) != 1:
                raise Epro2Error(f"design selector does not identify exactly one source {kind}")
        if not choices:
            raise Epro2Error(f"no uniquely declared {kind}")
        return choices

    def resolve(self, row):
        if row["diagnostics"]:
            raise Epro2Error("; ".join(row["diagnostics"]))
        sch = self._sch_by_id[row["schematic_id"]]
        board = self.docs[row["board_id"]] if "pcb_ids" in row else None
        pcb = self.docs[row["pcb_id"]] if board else None
        return Design(self.snapshot, board, pcb, self.docs[sch["schematic_id"]],
                      tuple(self.docs[key] for key in sch["page_ids"]), self.docs)


def designs(snapshot):
    """Strict whole-archive lookup for callers requiring complete board associations."""
    catalog = DesignCatalog(snapshot)
    if catalog.diagnostics:
        raise Epro2Error(catalog.diagnostics[0]["reason"])
    return [catalog.resolve(row) for row in catalog.select()]


def by_parent(doc):
    grouped = defaultdict(list)
    for row in doc.records:
        if row.kind == "ATTR" and isinstance(row.data, dict):
            grouped[row.data.get("parentId", "")].append(row)
    return grouped


def attr_rows(rows):
    result = {}
    for row in rows:
        key = row.data["key"]
        if key in result and result[key].data.get("value") != row.data.get("value"):
            raise Epro2Error(f"conflicting {key!r} ATTRs at lines {result[key].line} and {row.line}")
        result[key] = row
    return result


@dataclass(frozen=True)
class Instance:
    row: Record
    attrs: dict
    fields: dict
    device: Document | None
    footprint: str
    symbol: str

    @property
    def ref(self):
        return str(self.attrs.get("Designator") or "")

    @property
    def identity(self):
        return str(self.attrs.get("Unique ID") or "")


def component(design, row, children):
    fields = attr_rows(children)
    attrs = dict(row.data.get("attrs") or {})
    attrs.update({k: r.data["value"] for k, r in fields.items() if r.data.get("value") is not None})
    device_uuid = attrs.get("Device")
    device = design.lookup(device_uuid, "DEVICE") if device_uuid else None
    inherited = meta(device).get("attributes", {}) if device else {}
    merged = {**inherited, **attrs}
    return Instance(row, merged, fields, device,
                    str(attrs.get("Footprint") or inherited.get("Footprint") or ""),
                    str(attrs.get("Symbol") or inherited.get("Symbol") or ""))


def text_value(attrs, key, default=""):
    value = attrs.get(key)
    if value in (None, ""):
        return default
    value = str(value)
    if value.startswith("={") and value.endswith("}"):
        return str(attrs.get(value[2:-1]) or default)
    return value


def lib_table(kind, filename):
    return expr(kind, expr("version", 7),
                expr("lib", expr("name", LIBRARY), expr("type", "KiCad"),
                     expr("uri", "${KIPRJMOD}/" + filename), expr("options", ""), expr("descr", "")))
