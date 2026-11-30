"""Source-verified subset of footprint prohibition regions.

The source original domain and its pour-only offset are deliberately separate.
This does not repair target tessellation, or claim general REGION support.
"""
from math import acos, ceil, cos, dist, pi, sin
from collections import Counter

from shapely import Point, Polygon

from ..pcb.epro2_geometry import layer_name, measure, mil, pcb_xy, rotate
from ...kicad.kicad_document import S, nodes, one, value
from ...source.epro2 import Epro2Error
from ...source.epro2_design import expr, origin, uid
from .epro2_map import FILL_GROUP

EDITOR = '3.2.149.88089769'
FLAGS = {'TRACK', 'COMPONENT', 'COPPER', 'FILL', 'PLANE'}
REQUIRED_FIELDS = {'regionType', 'prohibitType', 'layerId', 'path', 'width', 'groupId', 'locked'}
KNOWN_FIELDS = REQUIRED_FIELDS | {'name', 'zIndex'}
POUR_OFFSET_MM = .00254
GRID_GUARD_MM = .000002
ENVELOPE_MM = .000004
WORKER_SHA256 = '8fb01a34b948165c4973d47adf505e8a34eae567e0d28c00dc6b46b93d0f4875'
DRC_WORKER_SHA256 = '52b8cc6434ade9f913e32e01feb254c7605b9cf251181027bc5de364fe82ca6e'


def prepare_regions(design, instances, copper):
    docs = {doc.uuid: doc for _, doc in instances.values()}
    if not any(r.kind == 'REGION' for d in docs.values() for r in d.records):
        return None
    source_layers = {r.identifier[1] for r in design.pcb.records
                     if r.kind == 'LAYER' and r.data.get('use')
                     and r.identifier[1] in (1, 2, *range(15, 45))
                     and layer_name(r.identifier[1]) in copper}
    copper_rows = [r for r in design.pcb.records if r.data.get('layerId') in source_layers]
    fill_blockers = []
    if any(r.kind == 'TEARDROP' for r in copper_rows):
        fill_blockers.append('existing fixed-copper group includes source TEARDROP')
    if any(r.kind == 'FILL' and not r.data.get('netName') for r in copper_rows):
        fill_blockers.append('unnetted copper FILL identity is not verified')
    if any(r.kind == 'FILL' and r.data.get('layerId') in source_layers
           for d in docs.values() for r in d.records):
        fill_blockers.append('footprint copper FILL identity is not verified')
    plane_present = any(r.kind == 'LAYER_FILL' or (r.kind == 'LAYER' and r.data.get('use')
                         and r.data.get('layerType') == 'PLANE') for r in design.pcb.records)
    return dict(schema=1, editor_version=design.snapshot.project.get('editorVersion'),
                copper_layers=list(copper), fill_blockers=fill_blockers, plane_present=plane_present,
                expected_fill_members=sorted(uid(design.pcb.uuid, 'FILL', r.identifier)
                    for r in copper_rows if r.kind == 'FILL' and r.data.get('netName')),
                written=[], blocked=[], rules={})


def _circle_polygon(center, radius):
    """Circumscribed circle on a 1 nm grid, with an explicitly checked bound."""
    ratio = radius / (radius + .000001)
    if not 0 < ratio < 1:
        raise Epro2Error('circular REGION radius cannot be bounded at target resolution')
    count = 4 * ceil(pi / acos(ratio) / 4)
    if count > 20000:
        raise Epro2Error('circular REGION exceeds verified polygon complexity')
    outer = (radius + GRID_GUARD_MM) / cos(pi / count)
    vertices = [tuple(round(center[j] + outer * (cos(2*pi*i/count) if j == 0 else sin(2*pi*i/count)), 6)
                      for j in range(2)) for i in range(count)]
    ring = Polygon(vertices)
    minimum = ring.exterior.distance(Point(center))
    maximum = max(dist(center, p) for p in vertices)
    if not ring.is_valid or minimum < radius or maximum - radius >= ENVELOPE_MM:
        raise Epro2Error('circular REGION polygon violates its quantization envelope')
    proof = dict(vertices=count, minimum_radius_mm=minimum, maximum_radius_mm=maximum,
                 reference_radius_mm=radius, maximum_outward_error_mm=ENVELOPE_MM,
                 quantization_guard_mm=GRID_GUARD_MM)
    return expr('pts', *(expr('xy', *p) for p in vertices)), proof


def _zone(key, name, layers, ring, forbidden, locked):
    item = expr('zone', expr('uuid', key), expr('layers', *layers), expr('name', name),
                expr('hatch', S('edge'), .5), expr('connect_pads', expr('clearance', 0)),
                expr('min_thickness', .1),
                expr('keepout', *(expr(k, S('not_allowed' if k in forbidden else 'allowed'))
                    for k in ('tracks', 'vias', 'pads', 'footprints', 'copperpour'))),
                expr('polygon', ring))
    if locked:
        item.append(expr('locked', S('yes')))
    return item


def _fill_condition(area):
    return f"A.Type == 'Graphic' && A.memberOfGroup('{FILL_GROUP}') && A.intersectsArea('{area}')"


def render_region(doc, row, fp, anchor, back, rotation, context, evidence):
    """Append a verified REGION atomically, with source evidence for every node."""
    if context is None or context['editor_version'] != EDITOR:
        raise Epro2Error('footprint REGION editor semantics are unverified')
    d = row.data
    if set(d) - KNOWN_FIELDS or REQUIRED_FIELDS - set(d):
        raise Epro2Error('footprint REGION has unknown or missing source fields')
    flags = d.get('prohibitType')
    if (row.kind != 'REGION' or d.get('regionType') != 'PROHIBIT' or d.get('layerId') != 12
            or type(d.get('groupId')) is not int or d.get('groupId') != 0
            or not isinstance(flags, list) or not flags or any(type(x) is not str for x in flags)
            or len(set(flags)) != len(flags) or not set(flags) <= FLAGS
            or type(d.get('locked')) is not bool):
        raise Epro2Error('footprint REGION requires verified multilayer prohibition flags and ownership')
    if 'FILL' in flags and context['fill_blockers']:
        raise Epro2Error('footprint REGION FILL identity is blocked: ' + '; '.join(context['fill_blockers']))
    if 'PLANE' in flags and context['plane_present']:
        raise Epro2Error('footprint REGION with actual PLANE fill needs a separately verified mapping')
    path = d.get('path')
    if (not isinstance(path, list) or len(path) != 1 or not isinstance(path[0], list)
            or len(path[0]) != 4 or path[0][0] != 'CIRCLE'):
        raise Epro2Error('footprint REGION supports one verified circular path only')
    _, cx, cy, source_radius = path[0]
    cx, cy, source_radius = measure(cx), measure(cy), measure(source_radius)
    if source_radius <= 0 or measure(d['width']) < 0:
        raise Epro2Error('footprint REGION has invalid radius or stroke')
    radius = mil(source_radius)
    if radius <= 0:
        raise Epro2Error('footprint REGION circle is below target resolution')
    center = pcb_xy((cx-anchor[0], -(cy-anchor[1]) if back else cy-anchor[1]))
    placed = one(fp, 'at')
    if placed is not None:
        a, b = rotate((center[0], -center[1]), rotation)
        center = round(placed[1]+a, 6), round(placed[2]-b, 6)
    owner = value(fp, 'uuid')
    if not owner or any(n for n in nodes(fp, 'zone') if value(n, 'uuid') == uid(owner, row.identifier, 'region-original')):
        raise Epro2Error('footprint REGION owner or identity is ambiguous')
    area = 'EPRO2 source footprint region ' + uid(doc.uuid, row.identifier, 'original domain')
    domain_id = uid(owner, row.identifier, 'region-original')
    forbidden = ({'tracks'} if 'TRACK' in flags else set()) | ({'footprints'} if 'COMPONENT' in flags else set())
    domain_ring, domain_envelope = _circle_polygon(center, radius)
    new_nodes = [_zone(domain_id, area, context['copper_layers'], domain_ring, forbidden, d['locked'])]
    envelope = None
    if 'COPPER' in flags:
        ring, envelope = _circle_polygon(center, radius + POUR_OFFSET_MM)
        new_nodes.append(_zone(uid(owner, row.identifier, 'region-pour'), area+' pour', context['copper_layers'],
                               ring, {'copperpour'}, d['locked']))
    rule = None
    if 'FILL' in flags:
        rule = dict(type='REGION', source_rule=f'{doc.uuid}/{row.identifier}', source_line=row.line,
                    field='prohibitType.FILL', source_value=flags, status='MAPPED',
                    name='EPRO2 footprint fixed fill prohibition '+uid(doc.uuid, row.identifier),
                    layer=None, condition=_fill_condition(area), constraint='disallow', bounds={'style':'graphic'},
                    source_footprint_region=dict(schema=1, editor_version=EDITOR, area=area, role='FILL'))
        if area in context['rules'] and context['rules'][area] != rule:
            raise Epro2Error('conflicting footprint REGION definitions')
    existing_keys = {value(n, 'uuid') for n in fp if isinstance(n, list)}
    if any(value(n, 'uuid') in existing_keys for n in new_nodes):
        raise Epro2Error('footprint REGION target identity is already occupied')
    fp.extend(new_nodes)
    if rule is not None:
        context['rules'][area] = rule
    proof = dict(owner_uuid=owner, library=placed is None, source_flags=flags, domain_name=area,
                 uuids=[value(z, 'uuid') for z in new_nodes], target_center_mm=list(center),
                 source_radius_mil=source_radius, target_original_radius_mm=radius,
                 source_pour_extra_clearance_mm=POUR_OFFSET_MM if 'COPPER' in flags else None,
                 original_domain_envelope=domain_envelope, circle_envelope=envelope, source_worker_sha256=WORKER_SHA256,
                 source_drc_worker_sha256=DRC_WORKER_SHA256, source_semantics='SOURCE_SEMANTICS_VERIFIED',
                 scope='single-circle multilayer source footprint REGION; explicit type and context admission')
    context['written'].append({**origin(doc, row), **proof})
    evidence.record(doc, row, 'source footprint prohibition region', **proof)


def valid_region_rule(row):
    meta = row.get('source_footprint_region', {})
    area = meta.get('area')
    return (meta.get('schema') == 1 and meta.get('editor_version') == EDITOR and meta.get('role') == 'FILL'
            and isinstance(area, str) and area.startswith('EPRO2 source footprint region ')
            and row.get('type') == 'REGION' and row.get('status') == 'MAPPED'
            and row.get('field') == 'prohibitType.FILL' and row.get('layer') is None
            and row.get('constraint') == 'disallow' and row.get('bounds') == {'style':'graphic'}
            and row.get('condition') == _fill_condition(area))


def _fill_members(board):
    """Validate the complete existing group tree, including native subgroups."""
    entries = [n for n in board if isinstance(n, list) and value(n, 'uuid')]
    objects = {value(n, 'uuid'): n for n in entries}
    if len(objects) != len(entries):
        raise Epro2Error('duplicate fixed FILL target identity')
    groups = nodes(board, 'group')
    roots = [g for g in groups if str(g[1]).casefold() == FILL_GROUP.casefold()]
    if not roots:
        return []
    if len(roots) != 1 or roots[0][1] != FILL_GROUP:
        raise Epro2Error('ambiguous fixed FILL root group')
    claims = Counter(k for g in groups for k in (one(g, 'members') or [])[1:])

    def walk(key, trail=()):
        node = objects.get(key)
        if node is None or key in trail:
            raise Epro2Error('missing or cyclic fixed FILL group member')
        if str(node[0]) != 'group':
            if not str(node[0]).startswith('gr_') or value(node, 'layer') not in ('F.Cu', 'B.Cu', *(f'In{i}.Cu' for i in range(1,31))):
                raise Epro2Error('fixed FILL leaf is not a copper graphic')
            return [key]
        members = one(node, 'members')
        if not members or len(members) < 2 or any(claims[k] != 1 for k in members[1:]):
            raise Epro2Error('empty or ambiguous fixed FILL group membership')
        return [leaf for k in members[1:] for leaf in walk(k, (*trail, key))]

    return walk(value(roots[0], 'uuid'))


def apply_region_rules(plan, board, context):
    if context is None:
        return None
    report = {k:v for k,v in context.items() if k not in ('rules', 'expected_fill_members')}
    report['rules'] = list(context['rules'].values())
    if not report['rules']:
        return report
    try:
        members = _fill_members(board)
        if sorted(members) != context['expected_fill_members']:
            raise Epro2Error('native fixed FILL group does not match source identity inventory')
    except Epro2Error as exc:
        report['blocked'].append(dict(reason=str(exc)))
        report['rules'] = []
        return report
    if plan is None:
        report['blocked'].append(dict(reason='executable rule plan is unavailable for footprint REGION FILL'))
        report['rules'] = []
        return report
    for row in report['rules']:
        if not valid_region_rule(row):
            raise Epro2Error('invalid footprint REGION rule provenance')
    plan.rules.extend(report['rules'])
    plan.coverage.extend(report['rules'])
    return report
