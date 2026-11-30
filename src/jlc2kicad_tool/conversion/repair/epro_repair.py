"""Transactional, source-backed V2 repairs using the existing AD safety gates."""
from copy import deepcopy
import json
from pathlib import Path
import shutil

from ...kicad.physical_geometry import physical_snapshot, compare_physical
from ...kicad.kicad_document import nodes, value, read, set_value, write, walk
from .pcb_mask_clearance import drc_regression
from ...source.epro_net_audit import audit_nets, source_records
from .epro_regions import plan_regions, apply_regions
from ...native.check_determinism import capture


def save(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str)+'\n', encoding='utf-8')


def graphic_snapshot(board):
    # physical_snapshot intentionally focuses on copper. Also guard every board
    # and footprint graphic, especially Edge.Cuts, which can affect DRC output.
    return {str(value(obj, 'uuid')): deepcopy(obj) for obj in walk(board)
            if str(obj[0]).startswith(('gr_', 'fp_')) and value(obj, 'uuid')}


def run_drc(executable, output, label):
    from ...native.backend import run_kicad
    from ...verify.epro_drc_witness import aperture_exposures
    path = output / 'project.kicad_pcb'
    result = output / (label+'.json')
    base = ['pcb', 'drc', '--all-track-errors', '--refill-zones', '--severity-all', '--format', 'json']
    if (output/'project.kicad_sch').is_file():
        base += ['--schematic-parity']
    for suffix, options in [('save', ['--save-board']), ('reopen', [])]:
        report = result if suffix == 'reopen' else output/(label+'-save.json')
        cmd = run_kicad(executable, [*base, *options, '-o', str(report), str(path)],
                        output, output/'.kicad_runtime', 300)
        if cmd.exit_code != 0 or not report.is_file():
            raise RuntimeError('DRC failed: '+cmd.stderr)
        # save = refill + serialize; reopen = reload + refill + DRC without
        # saving. The copied board is the on-disk state, never an invented
        # snapshot of unsaved in-memory refill geometry.
        capture(output, label+'-'+suffix, drc=report)
    payload = json.loads(result.read_text(encoding='utf-8-sig'))
    if any(v.get('type') == 'solder_mask_bridge' for v in payload.get('violations', [])):
        evidence = aperture_exposures(read(path), payload)
        if evidence:
            payload['mask_aperture_exposures'] = evidence
            save(output/(label+'-aperture-exposures.json'), evidence)
    return payload


def transactional_stage(output, label, actions, apply, drc, *, allowed_fields=(),
                        added_objects=(), removed_graphics=(), file_changes=(), regression=None, verify=None,
                        removed_objects=(), added_graphics=(), verify_graphics=None, renamed_nets=None):
    """Keep exact backups and both attempted/rolled-back diagnostics in the result."""
    path = output/'project.kicad_pcb'
    report = dict(schema='jlc2kicad-repair-stage/v1', stage=label, actions=actions, status='no_change',
                  drc_track_policy='all-track-errors on both baseline and final')
    if not actions:
        save(output/(label+'-report.json'), report)
        return report
    backup = output/(label+'-before.kicad_pcb')
    shutil.copy2(path, backup)
    side_backups={}
    try:
        for i,change in enumerate(file_changes):
            extra=Path(change['path']).resolve()
            if not extra.is_relative_to(output.resolve()) or extra==path.resolve():
                raise ValueError('Side file outside transaction output or aliases board')
            if extra.read_bytes()!=change['before']:raise ValueError('Stale transaction side file')
            side_backups[extra]=change['before']
            (output/f'{label}-side-{i}-before{extra.suffix}').write_bytes(change['before'])
        baseline = drc(label+'-before')
        before = read(path)
        snap = physical_snapshot(before, include_nets=True)
        save(output/(label+'-physical-before.json'), snap)
        expected = deepcopy(before)
        apply(expected, actions)
        target = physical_snapshot(expected, include_nets=True)
        # Only the declared field on declared identities may differ before DRC.
        authorized = deepcopy(snap)
        for action in actions:
            uid = action.get('pad_uuid') or action.get('zone_uuid')
            if uid is None:continue
            for field in allowed_fields:
                if action.get('field') and action['field']!=field:continue
                if field in target[uid]:
                    authorized[uid][field] = target[uid][field]
                else:
                    authorized[uid].pop(field, None)
        for uid in added_objects:
            if uid in snap or uid not in target:raise ValueError('Invalid declared new physical identity')
            authorized[uid]=deepcopy(target[uid])
        for uid in removed_objects:
            if uid not in authorized or uid in target:raise ValueError('Invalid declared removed physical identity')
            authorized.pop(uid)
        report['geometry_application'] = compare_physical(authorized, target)
        authorized_graphics=graphic_snapshot(before)
        if renamed_nets:
            for graphic in authorized_graphics.values():
                for node in walk(graphic):
                    if node and str(node[0])=='net' and node[-1] in renamed_nets:
                        node[-1]=renamed_nets[node[-1]]
        for uid in removed_graphics:
            if uid not in authorized_graphics:raise ValueError('Missing declared removed graphic')
            authorized_graphics.pop(uid)
        for uid in added_graphics:
            if uid in authorized_graphics:raise ValueError('New graphic identity already exists')
            authorized_graphics[uid]=graphic_snapshot(expected)[uid]
        if report['geometry_application']['status'] != 'success' or authorized_graphics!=graphic_snapshot(expected):
            raise ValueError('Changes outside authorized fields')
        write(path, expected)
        expected_side_files={}
        for change in file_changes:
            extra=Path(change['path']).resolve()
            if 'after_bytes' in change:extra.write_bytes(change['after_bytes'])
            else:write(extra,change['after'])
            expected_side_files[extra]=extra.read_bytes()
        capture(output, label+'-applied')
        after = drc(label+'-after')
        final_board = read(path)
        final = physical_snapshot(final_board, include_nets=True)
        save(output/(label+'-physical-after.json'), final)
        report['geometry_roundtrip'] = compare_physical(target, final)
        from ...verify.epro_acceptance import violation_key
        report['drc_regression'] = (regression(baseline,after) if regression else
                                    drc_regression(baseline,after,set(),finding_key=violation_key))
        report['graphics_unchanged'] = verify_graphics(expected,final_board) if verify_graphics else graphic_snapshot(expected)==graphic_snapshot(final_board)
        report['side_files_unchanged_after_drc']=all(p.read_bytes()==data for p,data in expected_side_files.items())
        report['declared_properties_preserved']=verify(final_board) if verify else True
        if report['geometry_roundtrip']['status'] != 'success' or report['drc_regression']['status'] != 'success' or not report['graphics_unchanged']:
            raise ValueError('Geometry/DRC regression gate failed')
        if not report['side_files_unchanged_after_drc']:raise ValueError('Transaction side file changed during DRC')
        if not report['declared_properties_preserved']:raise ValueError('Source rule property changed during save/reopen')
        report['status'] = 'success'
    except Exception as exc:
        if path.is_file():
            shutil.copy2(path, output/(label+'-rejected.kicad_pcb'))
        shutil.copy2(backup, path)
        for extra,data in side_backups.items():extra.write_bytes(data)
        report.update(status='rolled_back', reason=str(exc))
    save(output/(label+'-report.json'), report)
    return report


def apply_pad_nets(board, actions):
    pads = {str(value(p, 'uuid')): p for fp in nodes(board, 'footprint') for p in nodes(fp, 'pad')}
    for action in actions:
        pad = pads[action['pad_uuid']]
        if str(value(pad, 'net')) != action['imported_net']:
            raise ValueError('Stale pad net repair')
        set_value(pad, 'net', action['source_net'])


def repair_source_semantics(source, pcb_id, output, executable):
    capture(output, 'before-source-semantics')
    regions = plan_regions(source_records(source, pcb_id), read(output/'project.kicad_pcb'))
    save(output/'source-region-audit.json', regions)
    region_result = transactional_stage(output, 'region-repair', regions['actions'], apply_regions,
                                        lambda label: run_drc(executable, output, label), allowed_fields=('keepout',))
    capture(output, 'region-repair-complete')
    rule_report = output/'drc-conversion-report.json'
    if rule_report.is_file():
        payload = json.loads(rule_report.read_text(encoding='utf-8'))
        payload['region_audit'] = regions
        payload['region_transaction'] = region_result
        save(rule_report, payload)
    audit = audit_nets(source, pcb_id, read(output/'project.kicad_pcb'))
    save(output/'source-net-audit-before.json', audit)
    result = transactional_stage(output, 'pad-net-repair', audit['actions'], apply_pad_nets,
                                 lambda label: run_drc(executable, output, label), allowed_fields=('net',))
    capture(output, 'pad-net-repair-complete')
    save(output/'source-net-audit.json', audit_nets(source, pcb_id, read(output/'project.kicad_pcb')))
    # User-approved step locks: a failed step cannot undo an accepted predecessor.
    shutil.copy2(output/'project.kicad_pcb',output/'source-sequence-before.kicad_pcb')
    from ...verify.epro_acceptance import run_locked_stages
    from .epro_courtyard import repair_courtyards
    from ..rules.epro_matrix import repair_matrix_rules, repair_uniform_edge_rule
    from .epro_footprint_outline import repair_redundant_footprint_outline
    from .epro_holes import repair_source_holes
    from .epro_fills import repair_fills, repair_fill_angles
    from ..rules.epro_diffpairs import repair_diffpairs
    from ...verify.epro_final_report import emit_final_report
    from ..schematic.epro_schematic_editability import repair_editability
    sequence=run_locked_stages(output,[
        ('courtyards',lambda:repair_courtyards(source,pcb_id,output,executable),()),
        ('rules',lambda:repair_matrix_rules(source,pcb_id,output,executable),()),
        ('uniform_edge_rule',lambda:repair_uniform_edge_rule(source,pcb_id,output,executable),()),
        ('redundant_footprint_outline',lambda:repair_redundant_footprint_outline(source,pcb_id,output,executable),()),
        ('npth_fills',lambda:repair_source_holes(source,pcb_id,output,executable),('rules',)),
        ('fixed_fills',lambda:repair_fills(source,pcb_id,output,executable),('rules',)),
        ('diffpairs',lambda:repair_diffpairs(source,pcb_id,output,executable),()),
        ('fill_angles',lambda:repair_fill_angles(source,pcb_id,output,executable),('fixed_fills',)),
        ('schematic_editability',lambda:repair_editability(source,pcb_id,output,executable),()),
        ('classification',lambda:emit_final_report(source,pcb_id,output),())])
    matrix=sequence['stages']['rules'];holes=sequence['stages']['npth_fills'];fills=sequence['stages']['fixed_fills']
    payload=json.loads(rule_report.read_text(encoding='utf8'))
    payload['sequence_transaction']=sequence;save(rule_report,payload)
    capture(output,'source-sequence-complete')
    return {'pad_nets':result, 'regions':region_result,'matrix':matrix,'npth_fills':holes,'fixed_fills':fills,
            'uniform_edge_rule':sequence['stages']['uniform_edge_rule'],
            'redundant_footprint_outline':sequence['stages']['redundant_footprint_outline'],
            'diffpairs':sequence['stages']['diffpairs'],'fill_angles':sequence['stages']['fill_angles'],
            'schematic_editability':sequence['stages']['schematic_editability'],
            'classification':sequence['stages']['classification'],'sequence':sequence['status']}
