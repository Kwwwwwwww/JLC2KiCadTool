# 为已验证的板级阻焊开窗桥接提供稳定的回归标识。
"""Stable regression identity for proven board-level mask aperture bridges."""
from collections import defaultdict

from shapely.errors import GEOSException

from .epro_copper_audit import copper_shapes, polygon
from ..kicad.kicad_document import nodes, value


def aperture_exposures(board, drc):
    """Only the standalone filled mask polygon branch is proven in 10.0.6.

    The provider records the first exposed copper item as a witness. The
    aperture and the set of its exposed nets are invariant to that choice.
    Ordinary pad-mask bridge checks still use both object identities.
    """
    ids = {item.get('uuid') for finding in drc.get('violations', [])
           if finding.get('type') == 'solder_mask_bridge'
           for item in finding.get('items', [])}
    # 阻焊开窗仅与同面的铜比较，且只接受已验证的独立实心多边形。
    side = {'F.Mask': 'F.Cu', 'B.Mask': 'B.Cu'}
    apertures = [obj for obj in nodes(board, 'gr_poly') if value(obj, 'uuid') in ids
                 and value(obj, 'layer') in side and str(value(obj, 'fill')) == 'yes']
    if not apertures:
        return {}
    shapes, diagnostics = copper_shapes(board)
    if diagnostics:
        return {}
    result = {}
    for obj in apertures:
        nets = defaultdict(set)
        layer = side[value(obj, 'layer')]
        try:
            window = polygon(obj)
            for shape in shapes:
                if shape['layer'] != layer or shape['net'] in ('', 'None'):
                    continue
                geom = shape['geometry']
                if window.intersects(geom) and window.intersection(geom).area > 0:
                    nets[shape['net']].add(shape['uuid'])
        except (ValueError, TypeError, GEOSException):
            continue
        # 只记录同时露出至少两个有名网络的开窗，保存可核对的铜对象 UUID。
        if len(nets) >= 2:
            result[str(value(obj, 'uuid'))] = {
                'layer': value(obj, 'layer'), 'nets': sorted(nets),
                'witnesses': sorted(set().union(*nets.values())),
            }
    return result


# 有充分证据时用开窗及露铜网络集合标识桥接，其余情况沿用原违规对象 UUID。
def witness_independent_ids(finding, report):
    items = tuple(sorted(item.get('uuid', '') for item in finding.get('items', [])))
    openings = report.get('mask_aperture_exposures', {})
    if finding.get('type') != 'solder_mask_bridge' or len(items) != 2:
        return items
    for aperture, witness in (items, items[::-1]):
        proof = openings.get(aperture)
        if proof and witness in proof['witnesses'] and len(set(proof['nets'])) >= 2:
            return ('aperture:' + aperture, *('exposed-net:' + name for name in sorted(set(proof['nets']))))
    return items
