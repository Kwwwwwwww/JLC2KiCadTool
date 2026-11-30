"""Read-only determinism recorder/comparator, not a second conversion entry.

Set JLC_CHECK_DETERMINISM=1 while running the normal Batch-Convert.ps1 chain.
Then: python -m jlc2kicad.check_determinism BOARD_DIR_1 BOARD_DIR_2 BOARD_DIR_3
      --output EXISTING_BATCH_DIR/determinism-comparison.json

Identity fields uuid/tstamp/path are omitted only from the cross-run geometry
multiset. Raw boards and physical_snapshot(include_nets=True) remain available.
Independent object/property order is normalized; contour vertex order is not.
Filled polygons and all board/footprint graphics are included, unlike the
original copper-focused physical_snapshot. No coordinate tolerance is used.
"""
from collections import Counter
from copy import deepcopy
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil

from ..kicad.physical_geometry import physical_snapshot
from ..kicad.kicad_document import nodes, read, value, walk, prop

IDENTITY_FIELDS = {'uuid', 'tstamp', 'path'}
BOARD_OBJECTS = {'footprint', 'segment', 'arc', 'via', 'zone'}


def key(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def canonical(node):
    if not isinstance(node, list):
        return node if isinstance(node, (str, int, float, bool)) else str(node)
    if node and str(node[0]) in IDENTITY_FIELDS:
        return None
    items = [canonical(item) for item in node]
    items = [item for item in items if item is not None]
    # Vertex sequences, custom pad primitives, and unknown nested sequences
    # retain their order. Only known independent property lists are sorted.
    kind = str(node[0]) if node else ''
    if kind in BOARD_OBJECTS or kind.startswith(('gr_', 'fp_')) or kind in {'pad', 'property'}:
        scalars = [x for x in items if not isinstance(x, list)]
        children = [x for x in items if isinstance(x, list)]
        return scalars + sorted(children, key=key)
    return items


def board_snapshot(board):
    uuids = [str(obj[1]) for obj in walk(board) if obj and str(obj[0]) == 'uuid' and len(obj) == 2]
    duplicates = {uid: count for uid, count in Counter(uuids).items() if count > 1}
    physical_board = board
    if duplicates:
        # Native imports reuse footprint definition UUIDs across instances.
        # Keep the raw board unchanged; unique observation-only identities let
        # the existing physical_snapshot retain every occurrence and its owner.
        physical_board = deepcopy(board)
        for index, obj in enumerate(walk(physical_board)):
            if obj and str(obj[0]) == 'uuid' and len(obj) == 2:
                obj[1] = f'observation:{index}'
    physical = physical_snapshot(physical_board, include_nets=True)
    owners = {str(value(fp, 'uuid')): {'library': str(fp[1]), 'reference': prop(fp, 'Reference'),
              'at': canonical(nodes(fp, 'at')), 'layer': canonical(nodes(fp, 'layer'))}
              for fp in nodes(physical_board, 'footprint')}
    anonymous = []
    for item in physical.values():
        item = deepcopy(item)
        parent = item.get('parent')
        if parent != 'board':
            if parent not in owners:
                raise ValueError('Cannot resolve physical owner: '+str(parent))
            item['parent'] = owners[parent]
        anonymous.append(key(item))
    geometry = [key(canonical(obj)) for obj in board if isinstance(obj, list) and obj
                and (str(obj[0]) in BOARD_OBJECTS or str(obj[0]).startswith('gr_'))]
    return {'physical': physical, 'physical_multiset': sorted(anonymous),
            'geometry_multiset': sorted(geometry),
            'uuid_set': sorted(uuids), 'duplicate_uuids': duplicates,
            'physical_identity_mode': 'observation_only' if duplicates else 'original'}


def drc_multiset(report):
    result = []
    for section in ('violations', 'unconnected_items', 'schematic_parity'):
        for violation in report.get(section, []):
            items = []
            for item in violation.get('items', []):
                position = item.get('pos', {})
                items.append((item.get('description', ''),
                              tuple((axis, round(float(position[axis]), 4))
                                    for axis in sorted(position))))
            result.append(key((violation.get('type', section), violation.get('severity'), sorted(items))))
    return sorted(result)


def delta(before, after):
    removed = Counter(before) - Counter(after)
    added = Counter(after) - Counter(before)
    if not removed and not added:
        return {}
    return {'removed': [{'value': json.loads(k), 'count': v} for k, v in sorted(removed.items())],
            'added': [{'value': json.loads(k), 'count': v} for k, v in sorted(added.items())]}


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str)+'\n', encoding='utf-8')


def _separate_mask_cache(geometry):
    """Temporary user-authorized deferral of mask-zone CACHE only until C2.

    All zone outlines, layer/net/priority and unknown fields remain blocking.
    Complete unfiltered snapshots and deltas are always retained.
    """
    strict, caches = [], []
    for entry in geometry:
        obj = json.loads(entry)
        layer = next((x[1] for x in obj if isinstance(x,list) and len(x)==2 and x[0]=='layer'), None)
        if obj[0]=='zone' and layer in ('F.Mask','B.Mask'):
            cache = [x for x in obj if isinstance(x,list) and x and x[0] in
                     ('filled_polygon','filled_segments','filled_areas_thickness')]
            core = [x for x in obj if x not in cache]
            strict.append(key(core))
            caches.append(key({'owner':core,'cache':cache}))
        else:
            strict.append(entry)
    return sorted(strict), sorted(caches)


def compare_snapshots(before, after, *, defer_mask_zone_cache=True):
    comparison = {}
    for field in ('physical_multiset','geometry_multiset','drc_multiset'):
        if field in before:
            comparison[field] = delta(before[field],after[field])
    blocking_geometry = comparison.get('geometry_multiset', {})
    if defer_mask_zone_cache:
        a, ac = _separate_mask_cache(before['geometry_multiset'])
        b, bc = _separate_mask_cache(after['geometry_multiset'])
        blocking_geometry = delta(a,b)
        comparison['deferred_mask_zone_cache'] = delta(ac,bc)
    comparison['blocking_geometry_multiset'] = blocking_geometry
    comparison['equal'] = not (comparison.get('physical_multiset') or blocking_geometry or comparison.get('drc_multiset'))
    return comparison


def capture(output, stage, *, drc=None, source=None, executable=None):
    if os.environ.get('JLC_CHECK_DETERMINISM') != '1':
        return
    directory = output/'determinism'
    directory.mkdir(exist_ok=True)
    manifest_path = directory/'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {
        'schema': 'jlc2kicad-determinism/v1', 'stages': [],
        'geometry_tolerance_mm': 0, 'drc_coordinate_precision_mm': 0.0001,
        'ignored_identity_fields': sorted(IDENTITY_FIELDS)}
    if stage in manifest['stages']:
        raise ValueError('Duplicate determinism stage: '+stage)
    for name, path in [('source', source), ('executable', executable)]:
        if path is not None:
            manifest[name] = {'path': str(path), 'sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()}
    path = output/'project.kicad_pcb'
    shutil.copy2(path, directory/(stage+'.kicad_pcb'))
    snap = board_snapshot(read(path))
    if drc is not None:
        report = json.loads(Path(drc).read_text(encoding='utf-8-sig'))
        snap['drc_multiset'] = drc_multiset(report)
        snap['drc_error_counts'] = dict(Counter(v.get('type', section)
            for section in ('violations', 'unconnected_items', 'schematic_parity')
            for v in report.get(section, []) if v.get('severity') == 'error'))
        shutil.copy2(drc, directory/(stage+'-drc.json'))
    save(directory/(stage+'.json'), snap)
    manifest['stages'].append(stage)
    save(manifest_path, manifest)


def compare_runs(outputs, *, defer_mask_zone_cache=False):
    if len(outputs) != 3:
        raise ValueError('Exactly three fresh conversion directories are required')
    manifests = [json.loads((p/'determinism/manifest.json').read_text(encoding='utf-8')) for p in outputs]
    result = {'schema': 'jlc2kicad-determinism-comparison/v1', 'runs': [str(p) for p in outputs],
              'status': 'success', 'stages': [], 'first_difference': None,
              'mask_zone_cache_policy': 'record_nonblocking_until_C2' if defer_mask_zone_cache else 'strict'}
    if any(m['stages'] != manifests[0]['stages'] for m in manifests):
        raise ValueError('Stage lists differ; a conversion is incomplete')
    for name in ('source', 'executable'):
        hashes = [m[name]['sha256'] for m in manifests]
        if len(set(hashes)) != 1:
            raise ValueError(name+' differs between runs')
        result[name+'_sha256'] = hashes[0]
    stages = manifests[0]['stages'] + ['final-wrapper-reopen']
    for stage in stages:
        snaps = []
        for p in outputs:
            if stage == 'final-wrapper-reopen':
                snap = board_snapshot(read(p/'project.kicad_pcb'))
                report = json.loads((p/'_validation/drc-parity.json').read_text(encoding='utf-8-sig'))
                snap['drc_multiset'] = drc_multiset(report)
            else:
                snap = json.loads((p/'determinism'/(stage+'.json')).read_text(encoding='utf-8'))
            snaps.append(snap)
        entry = {'stage': stage, 'uuids_equal': all(s['uuid_set'] == snaps[0]['uuid_set'] for s in snaps), 'comparisons': []}
        for i in (1, 2):
            comparison = {'run': i+1, **compare_snapshots(snaps[0],snaps[i],defer_mask_zone_cache=defer_mask_zone_cache)}
            if not comparison['equal']:
                result['status'] = 'error'
                if result['first_difference'] is None:
                    result['first_difference'] = {'stage': stage, 'run': i+1}
            entry['comparisons'].append(comparison)
        result['stages'].append(entry)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs', nargs=3, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--strict-mask-zone-cache', action='store_true', default=True, help='Strict is now the default; option retained for existing invocations')
    args = parser.parse_args()
    report = compare_runs(args.runs, defer_mask_zone_cache=not args.strict_mask_zone_cache)
    save(args.output, report)
    print(key({'status': report['status'], 'first_difference': report['first_difference']}))
    return 0 if report['status'] == 'success' else 1


if __name__ == '__main__':
    raise SystemExit(main())
