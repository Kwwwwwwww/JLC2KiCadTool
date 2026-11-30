"""Bounded, source-backed fiducial keepout repair, never a DRC suppression.

KiCad stores footprint rule-area vertices in board coordinates. Only existing
convex, near-circular keepouts tangent to an explicit circular mask opening are
eligible. Evidence providers are format-specific; geometry and DRC gates are not.
"""
from collections import Counter, defaultdict
from copy import deepcopy
import math
import os
import json
from pathlib import Path
import shutil
import tempfile
import sexpdata

from ...kicad.kicad_document import S, nodes, one, prop, read, remove, value, walk, write
from ...kicad.physical_geometry import ring_matches

OFFSET_MM = .01
TANGENCY_MM = .001


def filesystem_path(path):
    path = Path(path).absolute()
    if os.name == 'nt' and not str(path).startswith('\\\\?\\'):
        text = str(path)
        return Path('\\\\?\\UNC\\' + text[2:] if text.startswith('\\\\') else '\\\\?\\' + text)
    return path


def polygon_points(zone):
    polygons = nodes(zone, 'polygon')
    if len(polygons) != 1 or one(polygons[0], 'pts') is None:
        return []
    return [list(p[1:]) for p in nodes(one(polygons[0], 'pts'), 'xy')]


def circular_keepout(points, center):
    """Return oriented supporting lines and inradius, rejecting ambiguous shapes."""
    if not 12 <= len(points) <= 128 or any(len(p) != 2 for p in points):
        raise ValueError('not_single_near_circular_polygon')
    if not all(math.isfinite(float(v)) for p in points for v in p):
        raise ValueError('non_finite_geometry')
    radii = [math.dist(p, center) for p in points]
    if min(radii) < .05 or max(radii) - min(radii) > .001:
        raise ValueError('not_concentric_circle')
    centroid = [sum(p[a] for p in points) / len(points) for a in (0, 1)]
    if math.dist(centroid, center) > .001:
        raise ValueError('not_concentric_circle')
    area = sum(p[0]*q[1] - q[0]*p[1] for p, q in zip(points, points[1:] + points[:1]))
    sign = 1 if area > 0 else -1
    lines, gaps = [], []
    for p, q in zip(points, points[1:] + points[:1]):
        dx, dy = q[0]-p[0], q[1]-p[1]
        length = math.hypot(dx, dy)
        if length < .000001:
            raise ValueError('degenerate_edge')
        nx, ny = sign*dy/length, -sign*dx/length
        h = nx*p[0] + ny*p[1]
        if any(nx*r[0] + ny*r[1] > h + .000001 for r in points):
            raise ValueError('not_convex_polygon')
        lines.append((nx, ny, h))
        gaps.append(h - nx*center[0] - ny*center[1])
    if min(gaps) <= 0 or max(gaps)-min(gaps) > .001:
        raise ValueError('not_regular_circle_approximation')
    return lines, min(gaps)


def offset_keepout(points, center):
    lines, before = circular_keepout(points, center)
    shifted = []
    for a, b in zip(lines[-1:] + lines[:-1], lines):
        det = a[0]*b[1] - b[0]*a[1]
        if abs(det) < 1e-8:
            raise ValueError('parallel_adjacent_edges')
        ha, hb = a[2] + OFFSET_MM, b[2] + OFFSET_MM
        shifted.append([round((ha*b[1]-hb*a[1])/det, 6),
                        round((a[0]*hb-b[0]*ha)/det, 6)])
    _, after = circular_keepout(shifted, center)
    if (abs(after-before-OFFSET_MM) > .000002
            or any(math.dist(a, b) > .011 for a, b in zip(points, shifted))):
        raise ValueError('offset_outside_precision_budget')
    return shifted, before, after


def altium_mask_evidence(source, translation):
    """Existing source cutouts + explicit footprint meaning; never reference-name only."""
    result = defaultdict(list)
    components = source.get('components', [])
    references = Counter(c.get('SOURCEDESIGNATOR') for c in components)
    for region in source.get('shape_regions', []):
        index = region['component_index']
        if not 0 <= index < len(components):
            continue
        component = components[index]
        ref = component.get('SOURCEDESIGNATOR', '')
        if references[ref] != 1 or 'FIDUCIAL' not in component.get('PATTERN', '').upper():
            continue
        layer = {1: 'F.Cu', 32: 'B.Cu'}.get(region['layer'])
        if (not layer or region['properties'].get('KIND') != '1' or region['hole_count']
                or region['curved'] or region['net_index'] != 65535):
            continue
        result[ref].append({'source_region': region['index'], 'source_pattern': component['PATTERN'],
                            'layer': layer, 'polygon': [[p[0]+translation[0], p[1]+translation[1]]
                                                       for p in region['outline_mm']]})
    return dict(result)


def plan_mask_clearance(board, drc, evidence):
    report = {'schema': 'pcb-mask-clearance/v1', 'policy': 'conservative',
              'status': 'no_change', 'offset_mm': OFFSET_MM, 'actions': [], 'unresolved': []}
    pad_index = defaultdict(list)
    for fp in nodes(board, 'footprint'):
        for pad in nodes(fp, 'pad'):
            pad_index[str(value(pad, 'uuid'))].append((fp, pad))
    zone_index = defaultdict(list)
    for zone in nodes(board, 'zone'):
        zone_index[str(value(zone, 'uuid'))].append(zone)
    planned = set()
    for violation in drc.get('violations', []):
        if violation['type'] != 'solder_mask_bridge':
            continue
        ids = [i.get('uuid', '') for i in violation.get('items', [])]
        try:
            pads = [pair for uid in ids for pair in pad_index.get(uid, [])]
            pours = [z for uid in ids for z in zone_index.get(uid, []) if not one(z, 'keepout')]
            if len(ids) != 2 or len(pads) != 1 or len(pours) != 1:
                raise ValueError('not_unique_pad_to_pour_violation')
            fp, pad = pads[0]
            ref = prop(fp, 'Reference')
            if len(nodes(fp, 'pad')) != 1 or value(pad, 'net') not in ('', 0):
                raise ValueError('not_single_unconnected_fiducial_pad')
            layer = value(fp, 'layer')
            mask = {'F.Cu': 'F.Mask', 'B.Cu': 'B.Mask'}.get(layer)
            layers = one(pad, 'layers') or []
            copper_layers = [v for v in layers[1:] if str(v).endswith('.Cu')]
            if mask not in layers or copper_layers != [layer] or value(pours[0], 'layer') != layer:
                raise ValueError('ambiguous_or_different_layer')
            size = one(pad, 'size') or []
            margin = value(pad, 'solder_mask_margin', None)
            if (str(pad[2]) != 'smd' or str(pad[3]) != 'circle' or len(size) != 3
                    or abs(size[1]-size[2]) > .000001 or size[1] <= 0
                    or not isinstance(margin, (int, float)) or not math.isfinite(margin) or margin <= 0):
                raise ValueError('requires_circular_pad_and_explicit_positive_mask_margin')
            # Restrict to origin-centred pads. Off-centre or padstack overrides need
            # a dedicated native geometry adapter, not an assumed transform.
            at = one(pad, 'at') or []
            if len(at) < 3 or any(abs(v) > .000001 for v in at[1:3]) or one(pad, 'padstack'):
                raise ValueError('unsupported_off_origin_pad_or_padstack')
            center = list(one(fp, 'at')[1:3])
            eligible = []
            for zone in nodes(fp, 'zone'):
                keepout = one(zone, 'keepout')
                if (not keepout or value(zone, 'layer') != layer
                        or str(value(keepout, 'copperpour')) != 'not_allowed'):
                    continue
                points = polygon_points(zone)
                matching = [e for e in evidence.get(ref, []) if e['layer'] == layer
                            and ring_matches(points, e['polygon'])]
                if len(matching) == 1:
                    eligible.append((zone, points, matching[0]))
            if len(eligible) != 1:
                raise ValueError('source_keepout_not_unique_or_not_proven')
            zone, points, proof = eligible[0]
            new_points, before, after = offset_keepout(points, center)
            mask_radius = size[1]/2 + margin
            if abs(before-mask_radius) > TANGENCY_MM:
                raise ValueError('not_near_tangent_precision_case')
            uid = str(value(zone, 'uuid'))
            if not uid:
                raise ValueError('missing_keepout_uuid')
            if uid not in planned:
                report['actions'].append({'reference': ref, 'footprint_uuid': str(value(fp, 'uuid')),
                    'pad_uuid': str(value(pad, 'uuid')), 'zone_uuid': uid, 'layer': layer,
                    'source_region': proof['source_region'], 'source_pattern': proof['source_pattern'],
                    'mask_radius_mm': mask_radius, 'before_gap_mm': before-mask_radius,
                    'after_gap_mm': after-mask_radius, 'before_polygon': points, 'after_polygon': new_points})
                planned.add(uid)
        except (ValueError, TypeError, IndexError) as exc:
            report['unresolved'].append({'item_uuids': ids, 'reason': str(exc)})
    if report['actions']:
        report['status'] = 'proposed'
    return report


def apply_mask_clearance(board, actions):
    zones = defaultdict(list)
    for fp in nodes(board, 'footprint'):
        for zone in nodes(fp, 'zone'):
            zones[str(value(zone, 'uuid'))].append(zone)
    for action in actions:
        matches = zones[action['zone_uuid']]
        if len(matches) != 1 or polygon_points(matches[0]) != action['before_polygon']:
            raise ValueError('Stale or ambiguous mask-clearance proposal')
        pts = one(one(matches[0], 'polygon'), 'pts')
        pts[:] = [S('pts'), *[[S('xy'), *p] for p in action['after_polygon']]]


def static_board_snapshot(board):
    """Includes nets, links, pad numbers, models and ALL zone outlines, not fill caches."""
    result = deepcopy(board)
    for obj in list(walk(result)):
        for field in ('filled_polygon', 'render_cache'):
            remove(obj, field)
    # Native save may reorder independent board items (including by renumbered
    # net codes). Compare their complete definitions as a multiset, not their
    # serialization order. Never sort vertices, pads or other nested fields.
    item_types = {'segment', 'arc', 'via', 'footprint', 'zone', 'gr_line',
                  'gr_arc', 'gr_rect', 'gr_circle', 'gr_poly', 'gr_curve',
                  'gr_text', 'gr_text_box', 'dimension', 'target', 'image'}
    slots = [i for i, obj in enumerate(result) if isinstance(obj, list) and obj
             and str(obj[0]) in item_types]
    ordered = sorted((result[i] for i in slots), key=sexpdata.dumps)
    for i, obj in zip(slots, ordered):
        result[i] = obj
    return result


def drc_regression(before, after, repaired_pad_uuids, *, finding_key=None):
    """No replacement/new violations, including warnings and connectivity changes."""
    def counts(report):
        return Counter((finding_key(category,v,report) if finding_key else
                        (category, v.get('type'), v.get('severity'),
                         tuple(sorted(i.get('uuid', '') for i in v.get('items', [])))))
                       for category in ('violations', 'unconnected_items', 'schematic_parity')
                       for v in report.get(category, []))
    added = counts(after) - counts(before)
    remaining = [v for v in after.get('violations', []) if v.get('type') == 'solder_mask_bridge'
                 and any(i.get('uuid') in repaired_pad_uuids for i in v.get('items', []))]
    return {'status': 'error' if added or remaining else 'success',
            'new_violation_count': sum(added.values()), 'remaining_target_count': len(remaining),
            'new_violations': [{'category': k[0], 'type': k[1], 'severity': k[2],
                                'item_uuids': list(k[3]), 'count': v} for k, v in added.items()]}


def repair_mask_clearance(output: Path, evidence: dict, *, policy: str, command,
                          python: Path, analysis_cli: Path, footprint_script: Path) -> dict:
    """Transactional AD integration. Requires a freshly refilled drc.json baseline."""
    if policy not in ('off', 'conservative'):
        raise ValueError('Unknown mask-clearance policy')
    report_path = output / 'pcb-mask-clearance-report.json'

    def save(path, payload):
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')

    if policy == 'off':
        report = {'schema': 'pcb-mask-clearance/v1', 'policy': policy, 'status': 'disabled',
                  'actions': [], 'unresolved': []}
        save(report_path, report)
        return report
    path = output / 'project.kicad_pcb'
    board = read(path)
    baseline = json.loads((output / 'drc.json').read_text(encoding='utf-8'))
    report = plan_mask_clearance(board, baseline, evidence)
    save(report_path, report)
    if not report['actions']:
        return report
    save(output / 'drc-before-mask-fix.json', baseline)
    # Copy only the files this stage can mutate. A failed geometry/DRC gate
    # restores all of them and fails conversion, retaining the failed report.
    names = ('project.kicad_pcb', 'drc.json', 'footprint-extraction-report.json')
    library = output / 'project-altium.pretty'
    backup = Path(tempfile.mkdtemp(prefix='mask-rollback-', dir=output / '.runtime'))
    try:
        for name in names:
            shutil.copy2(filesystem_path(output / name), filesystem_path(backup / name))
        shutil.copytree(filesystem_path(library), filesystem_path(backup / library.name))
        try:
            apply_mask_clearance(board, report['actions'])
            expected = static_board_snapshot(board)
            write(path, board)
            command('extract-footprints-mask-fix', [str(footprint_script), str(path), str(library)],
                    cli=python, analysis=True)
            command('drc-mask-fix', ['pcb', 'drc', '--all-track-errors', '--refill-zones', '--save-board', '--schematic-parity',
                    '--format', 'json', '-o', str(output / 'drc.json'), str(path)],
                    cli=analysis_cli, analysis=True)
            final = read(path)
            if static_board_snapshot(final) != expected:
                raise ValueError('Mask repair changed data outside approved keepout polygons / fill caches')
            after = json.loads((output / 'drc.json').read_text(encoding='utf-8'))
            report['validation'] = drc_regression(baseline, after, {a['pad_uuid'] for a in report['actions']})
            if report['validation']['status'] != 'success':
                raise ValueError('Mask repair left target errors or introduced new DRC/connectivity issues')
            report.update(status='success', static_board_verified=True,
                          footprint_library_synchronized=True, drc_refilled=True,
                          drc_track_policy='all-track-errors (baseline and final)')
        except Exception as exc:
            from ...kicad.physical_geometry import physical_snapshot
            try:
                save(output/'physical-stage-mask-rejected.json', physical_snapshot(read(path), include_nets=True))
            except Exception as diagnostic_error:
                report['rejected_snapshot_error'] = str(diagnostic_error)
            if (output / 'drc.json').is_file():
                shutil.copy2(filesystem_path(output / 'drc.json'),
                             filesystem_path(output / 'drc-mask-fix-rejected.json'))
            for name in names:
                shutil.copy2(filesystem_path(backup / name), filesystem_path(output / name))
            # Extraction uses the same existing names; it cannot create new IDs.
            shutil.copytree(filesystem_path(backup / library.name), filesystem_path(library),
                            dirs_exist_ok=True)
            try:
                save(output/'physical-stage-mask-rollback.json', physical_snapshot(read(path), include_nets=True))
            except Exception as diagnostic_error:
                report['rollback_snapshot_error'] = str(diagnostic_error)
            report.update(status='rolled_back', error=str(exc))
            save(report_path, report)
            raise
    finally:
        # Nested backups inherit long footprint names; plain rmtree cannot remove them.
        shutil.rmtree(filesystem_path(backup), ignore_errors=True)
    save(report_path, report)
    return report
