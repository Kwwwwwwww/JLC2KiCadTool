# 为 KiCad 板建立物理几何快照，并比较操作前后的对象和轮廓。
"""Exact physical comparisons with explicit, independently proved format changes."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json

from .kicad_document import nodes, one, value


# 保留历史异常类型及其错误代码和证据字段，用于报告几何标识冲突。
class AltiumError(ValueError):
    def __init__(self, code, message, **evidence):
        super().__init__(message)
        self.code = code
        self.evidence = evidence


# 按 UUID 提取焊盘、走线、过孔和铺铜等对象的物理属性，可选记录网络。
def physical_snapshot(pcb, *, include_nets=False):
    def fields(obj, names):
        result = {name: deepcopy(one(obj, name)) for name in names if one(obj, name) is not None}
        if 'polygon' in names:
            polygons = deepcopy(nodes(obj, 'polygon'))
            for polygon in polygons:
                pts = one(polygon, 'pts')
                if pts and len(pts) > 4 and pts[1] == pts[-1] and str(pts[1][0]) == 'xy':
                    pts.pop()
            if polygons:
                result['polygon'] = polygons[0] if len(polygons) == 1 else polygons
        if include_nets:
            result['net'] = deepcopy(one(obj, 'net'))
        return result
    result, counts = {}, Counter()
    def add(obj, parent, names):
        item = fields(obj, names)
        item['object_type'] = str(obj[0])
        item['parent'] = parent
        if str(obj[0]) == 'pad':
            item['pad_type'] = str(obj[2]); item['shape'] = str(obj[3])
            # NPTH evidence may never disregard a connection or assigned pin number.
            if str(obj[2]) == 'np_thru_hole':
                item['number'] = str(obj[1]); item['npth_net'] = deepcopy(one(obj, 'net'))
        key = str(value(obj, 'uuid', ''))
        # 缺少有效 UUID 的对象以几何签名和出现次数建立可比较的标识。
        if not key or key == '00000000-0000-0000-0000-000000000000':
            signature = sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()
            counts[signature] += 1
            key = f'anon:{signature}:{counts[signature]}'
        if key in result:
            raise AltiumError('duplicate_geometry_identity', '几何快照检测到重复非空 UUID', uuid=key)
        result[key] = item
        return key
    for fp in nodes(pcb, 'footprint'):
        parent = add(fp, 'board', ('at', 'layer'))
        for pad in nodes(fp, 'pad'):
            add(pad, parent, ('at', 'size', 'layers', 'drill', 'offset', 'primitives', 'padstack',
                             'solder_mask_margin', 'solder_paste_margin', 'solder_paste_margin_ratio',
                             'roundrect_rratio', 'chamfer_ratio', 'chamfer'))
        for zone in nodes(fp, 'zone'):
            add(zone, parent, ('layer', 'layers', 'polygon', 'keepout'))
    for kind in ('segment', 'arc', 'via'):
        for obj in nodes(pcb, kind):
            add(obj, 'board', ('start', 'mid', 'end', 'at', 'width', 'size', 'drill', 'layer', 'layers'))
    for zone in nodes(pcb, 'zone'):
        add(zone, 'board', ('layer', 'layers', 'polygon', 'keepout'))
    return result


# 按身份与物理内容检查变化，仅在有对应证据的情况下接受已知的原生格式归一化。
def compare_physical(before, after, proofs=None):
    """No general tolerance: unchanged identity or exact anonymous multiset only."""
    proofs = proofs or {}
    differences, normalized, reidentified = [], [], []
    remaining = set(after) - set(before)
    for key in sorted(before):
        old = before[key]
        new = after.get(key)
        if new is None and key.startswith('anon:'):
            hits = sorted(k for k in remaining if after[k] == old)
            if hits:
                target = hits[0]
                remaining.remove(target)
                reidentified.append({'before': key, 'after': target, 'basis': 'exact anonymous geometry multiset'})
                continue
        if old == new:
            continue
        proof = proofs.get(key, {})
        if (new and proof.get('inactive_paste_sentinel_proven') is True and
                proof.get('load_save_equivalent') is True and old.get('object_type') == 'pad' and
                old.get('layers') and not any(str(layer).endswith('.Paste') for layer in old['layers'][1:]) and
                old.get('solder_paste_margin', [])[1:] == [-2147.48364] and
                new.get('solder_paste_margin', [])[1:] == [-2147.483637] and
                {k:v for k,v in old.items() if k!='solder_paste_margin'} ==
                {k:v for k,v in new.items() if k!='solder_paste_margin'}):
            normalized.append({'uuid': key, 'kind': 'inactive_paste_sentinel_serialization',
                               'before_margin': -2147.48364, 'after_margin': -2147.483637, 'proof': proof})
            continue
        if (new and proof.get('source_npth_proven') is True and proof.get('load_save_equivalent') is True and
                old.get('pad_type') == new.get('pad_type') == 'np_thru_hole' and
                old.get('shape') == new.get('shape') == 'circle' and
                old.get('number') == new.get('number') == '' and
                not old.get('npth_net') and not new.get('npth_net') and
                old.get('size', [])[1:] == [0, 0] and new.get('size', [])[1:] == [.001, .001] and
                {k:v for k,v in old.items() if k!='size'} == {k:v for k,v in new.items() if k!='size'}):
            normalized.append({'uuid': key, 'before_size': [0, 0], 'after_size': [.001, .001], 'proof': proof})
            continue
        differences.append({'uuid': key, 'before': old, 'after': new})
    differences += [{'uuid': k, 'before': None, 'after': after[k]} for k in sorted(remaining)]
    return {'status': 'error' if differences else 'success', 'differences': differences,
            'normalizations': normalized, 'identity_mappings': reidentified}


# 在给定容差内比较两条闭合环，允许选取不同的起始顶点、反向遍历以及合并相邻近重复点。
def ring_matches(left, right, tolerance=.0001):
    def compact(points):
        result = []
        for p in points:
            if not result or max(abs(a-b) for a, b in zip(p, result[-1])) > tolerance:
                result.append(p)
        if len(result) > 1 and max(abs(a-b) for a, b in zip(result[0], result[-1])) <= tolerance:
            result.pop()
        return result
    left, right = compact(left), compact(right)
    if len(left) != len(right) or len(left) < 3:
        return False
    for candidate in (right, list(reversed(right))):
        for offset in range(len(candidate)):
            if all(max(abs(a-b) for a, b in zip(p, candidate[(i+offset) % len(candidate)])) <= tolerance
                   for i, p in enumerate(left)):
                return True
    return False
