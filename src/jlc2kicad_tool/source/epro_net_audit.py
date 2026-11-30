"""V2 PAD_NET audit with source pad identities, never just duplicate pin numbers."""
from collections import Counter, defaultdict
import json
from zipfile import ZipFile

from ..kicad.kicad_document import nodes, one, prop, value

BASIS = 'EasyEDA Pro V2.2 pcb.pdf §10.1 PAD_NET fields 2–5; footprint PAD coordinates in internal mils'


def source_records(source, pcb_id):
    with ZipFile(source) as z:
        return [json.loads(line) for line in z.read(f'PCB/{pcb_id}.epcb').decode('utf-8').splitlines() if line.strip()]


def pcb_document_records(rows):
    """A V2 .epcb may prefix the board with embedded FOOTPRINT documents."""
    headers = [(i, r[1]) for i, r in enumerate(rows) if r[0] == "DOCTYPE" and len(r) >= 2]
    if not headers:
        return rows
    boards = [i for i, kind in headers if kind == "PCB"]
    if len(boards) != 1:
        raise ValueError("source_pcb_document_not_unique")
    start, = boards
    stop = next((i for i, _ in headers if i > start), len(rows))
    return rows[start:stop]


def audit_nets(source, pcb_id, board):
    # Local import avoids a backend import cycle and reuses the existing audit.
    from ..kicad.net_partitions import compare_net_partitions
    rows = source_records(source, pcb_id)
    components = {r[1]: r for r in rows if r[0] == 'COMPONENT'}
    attrs = defaultdict(dict)
    for r in rows:
        if r[0] == 'ATTR' and len(r) > 8 and r[3] in components:
            attrs[r[3]][r[7]] = r[8]
    refs = Counter(a.get('Designator') for a in attrs.values())
    fps = defaultdict(list)
    for fp in nodes(board, 'footprint'):
        fps[prop(fp, 'Reference')].append(fp)
    findings, matched, actions = [], [], []
    left, right = defaultdict(list), defaultdict(list)
    def finding(code, message, **evidence):
        findings.append(dict(code=code, severity='error', message=message, **evidence))
    declarations = defaultdict(list)
    for r in rows:
        if r[0] == 'PAD_NET' and len(r) >= 4:
            declarations[(r[1], r[4] if len(r) > 4 else ('number', r[2]))].append(r)
    with ZipFile(source) as z:
        cache = {}
        for (cid, identity), decls in declarations.items():
            a = attrs.get(cid, {}); ref = a.get('Designator', '')
            evidence = dict(reference=ref, source_component_id=cid, source_pad_id=identity, source_records=decls)
            try:
                fid = a.get('Footprint', '')
                if fid not in cache:
                    cache[fid] = [json.loads(x) for x in z.read(f'FOOTPRINT/{fid}.efoo').decode('utf-8').splitlines() if x.strip()]
                records = cache[fid]
                candidates = [p for p in records if p[0] == 'PAD' and
                              (p[1] == identity if isinstance(identity, str) else str(p[5]) == str(identity[1]))]
                if not candidates and all(not r[2] and not r[3] for r in decls):
                    continue  # Native archives also attach empty PAD_NET to graphics.
                if len(candidates) != 1:
                    raise ValueError('source_pad_id_missing_or_ambiguous')
                p = candidates[0]; evidence['source_pad_id'] = p[1]
                if len({(str(r[2]), str(r[3])) for r in decls}) != 1 or str(decls[0][2]) != str(p[5]):
                    raise ValueError('conflicting_PAD_NET_or_pad_number')
                if refs[ref] != 1 or len(fps[ref]) != 1:
                    raise ValueError('component_reference_not_unique')
                fp = fps[ref][0]
                if value(fp, 'layer') != 'F.Cu':
                    raise ValueError('backside_local_transform_not_verified')
                canvas = [r for r in records if r[0] == 'CANVAS']
                if len(canvas) != 1:
                    raise ValueError('canvas_origin_not_unique')
                xy = ((p[6]-canvas[0][1])*.0254, -(p[7]-canvas[0][2])*.0254)
                # Axis bound is exactly the native 500 nm rounding budget.
                hits = [pad for pad in nodes(fp, 'pad') if str(pad[1]) == str(p[5]) and
                        one(pad, 'at') and all(abs(float(one(pad, 'at')[i+1])-xy[i]) <= .000251 for i in (0, 1))]
                if len(hits) != 1:
                    raise ValueError('imported_pad_geometry_not_unique_within_native_rounding')
                pad = hits[0]; uid = str(value(pad, 'uuid'))
                if not uid:
                    raise ValueError('missing_target_pad_uuid')
                net = one(pad, 'net')
                actual = str(net[-1]) if net else ''
                expected = str(decls[0][3] or '')
                evidence.update(pad_number=str(p[5]), pad_uuid=uid, source_net=expected,
                                imported_net=actual, local_source_mm=xy, basis=BASIS)
                matched.append(evidence)
                pin = [ref, str(p[1])]
                # No-net pins are separate partitions, never one shared empty net.
                left[expected or ('isolated', ref, p[1])].append(pin)
                right[actual or ('isolated', ref, p[1])].append(pin)
                if actual != expected:
                    finding('pad_net_mismatch', 'PAD_NET 与导入焊盘网络不一致', **evidence)
                    if expected and not actual and str(pad[2]) != 'np_thru_hole':
                        actions.append(evidence)
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                finding('pad_net_unverifiable', str(exc), **evidence)
    repeated = Counter(row['pad_uuid'] for row in matched)
    ambiguous = {uid for uid, n in repeated.items() if n > 1}
    if ambiguous:
        finding('target_pad_reused', '多个源焊盘映射到同一目标焊盘', pad_uuids=sorted(ambiguous))
        actions = [a for a in actions if a['pad_uuid'] not in ambiguous]
    differences = compare_net_partitions([{'pins': p} for p in left.values()], [{'pins': p} for p in right.values()])
    if differences:
        finding('net_partition_mismatch', 'PCB 网络分组与源 PAD_NET 不一致',
                comparison_mode='exact', different_pin_count=len(differences), differences=differences)
    return dict(schema='jlc2kicad-net-audit/v1', findings=findings, matched_pads=matched,
                actions=actions, matched_count=len(matched), source_semantics='SOURCE_SEMANTICS_VERIFIED',
                cross_project_verified=False)
