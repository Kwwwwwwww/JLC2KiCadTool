# 根据旧版 EPRO 源记录核对原理图和 PCB 的关联差异。
"""Prove source schematic/PCB differences using scoped V2 records."""
from collections import Counter
import json
import re
from zipfile import ZipFile

from .epro_acceptance import policy_proof
from ..source.epro_links import build_design_link_manifest
from ..kicad.kicad_document import nodes, prop, value


def strict_rows(archive, member):
    rows = [json.loads(line) for line in archive.read(member).decode('utf-8-sig').splitlines() if line.strip()]
    if any(not isinstance(row,list) or not row or not isinstance(row[0],str) for row in rows):
        raise ValueError('invalid_source_record')
    return rows


# 先按源归档中的板关联定位原理图，再找该原理图的图页。
def source_sheets(archive, pcb_id):
    project = json.loads(archive.read('project.json'))
    linked = {item.get('schematic') for item in project['boards'].values()
              if item.get('pcb')==pcb_id and item.get('schematic')}
    if len(linked)!=1:
        raise ValueError('source_schematic_board_association_not_unique')
    schematic_id, = linked
    declared = project['schematics'][schematic_id]['sheets']
    members = [f"SHEET/{schematic_id}/{sheet['id']}.esch" for sheet in declared]
    found = {n for n in archive.namelist() if n.startswith(f'SHEET/{schematic_id}/') and n.endswith('.esch')}
    if len(members)!=len(found) or set(members)!=found:
        raise ValueError('source_schematic_pages_not_complete')
    sheets = {member:strict_rows(archive,member) for member in members}
    if any(row[0]=='OVERRIDE' for rows in sheets.values() for row in rows):
        raise ValueError('source_hierarchy_overrides_not_resolved')
    return schematic_id, sheets


def source_pin_numbers(symbol_rows):
    pins = {r[1] for r in symbol_rows if r[0]=='PIN'}
    attrs = [r for r in symbol_rows if r[0]=='ATTR' and len(r)>4 and r[2] in pins and r[3] in ('NUMBER','Pin Number')]
    counts = Counter(r[2] for r in attrs)
    if set(counts)!=pins or any(n!=1 for n in counts.values()):
        raise ValueError('source_symbol_pin_numbers_incomplete')
    return {str(r[4]) for r in attrs if r[4]!=''}, attrs


# 从源元件关联清单提取单侧元件和重复映射等差异。
def component_differences(manifest):
    """Absence is proven only when source identity cannot name a counterpart."""
    result = []
    for domain, opposite, condition in (
        ('schematic','pcb','component_present_only_in_source_schematic'),
        ('pcb','schematic','component_present_only_in_source_pcb'),
    ):
        others = manifest[opposite+'_components']
        for component in manifest[domain+'_only']:
            ref, uid = component['designator'], component['unique_id']
            if not ref or not uid:
                continue
            same_identity = [other for other in others if other['unique_id']==uid]
            if same_identity:
                # Source PCB can contain two physical instances claiming one schematic identity.
                # Classify the excess only when every claim resolves to the same source symbol.
                paired = [pair for pair in manifest['pairs'] if domain=='pcb'
                          and pair['schematic'] in same_identity
                          and pair['pcb']['channel_id']==component['channel_id']
                          and pair['pcb']['designator']==ref
                          and pair['pcb']['device_id']==component['device_id']
                          and pair['pcb']['footprint_id']==component['footprint_id']]
                if len(same_identity)==len(paired)==1 and component['channel_id']:
                    result.append({'condition':'extra_source_pcb_instance_for_one_schematic_identity',
                                   'source':component,'source_pair':paired[0],'reference':ref})
                continue
            if domain=='schematic' and any(other['designator']==ref for other in others):
                continue
            if domain=='pcb':
                channel = component['channel_id'].removeprefix('$')
                if any(other['source_file'].rsplit('/',1)[1].split('.')[0]+other['object_id']==channel for other in others):
                    continue
                same_ref=[other for other in others if other['designator']==ref]
                # Duplicate source reference can name a different, independently paired component.
                if any(not any(pair['schematic']==other and pair['match_method'] in ('unique_id','channel_id')
                                   and pair['pcb']['unique_id']!=uid for pair in manifest['pairs'])
                       for other in same_ref):
                    continue
            result.append({'condition':condition,'source':component,'reference':ref})
    return result


# 比对源端元件关系、符号引脚号与封装焊盘号，保留证据来源。
def audit_source_parity(source, pcb_id, output, board, policy):
    try:
        with ZipFile(source) as archive:
            schematic_id, sheets = source_sheets(archive,pcb_id)
            pcb_rows = strict_rows(archive,f'PCB/{pcb_id}.epcb')
            manifest = build_design_link_manifest(source,schematic_id,pcb_id)
            findings = component_differences(manifest)
            for pair in manifest['pairs']:
                schematic, pcb = pair['schematic'], pair['pcb']
                attributes = [r for r in sheets[schematic['source_file']] if r[0]=='ATTR' and len(r)>4
                              and r[2]==schematic['object_id'] and r[3]=='Symbol']
                if len(attributes)!=1 or not pcb['footprint_id']:
                    continue
                symbol_member = f'SYMBOL/{attributes[0][4]}.esym'
                footprint_member = f"FOOTPRINT/{pcb['footprint_id']}.efoo"
                try:
                    pin_numbers, pin_records = source_pin_numbers(strict_rows(archive,symbol_member))
                    pad_records = [r for r in strict_rows(archive,footprint_member) if r[0]=='PAD']
                except (KeyError, ValueError, TypeError, IndexError):
                    continue
                pad_numbers = {str(r[5]) for r in pad_records if len(r)>5 and r[5]!=''}
                if not pin_numbers or not pad_numbers or not pin_numbers-pad_numbers:
                    continue
                if schematic['footprint_id'] and schematic['footprint_id']!=pcb['footprint_id']:
                    continue  # Explicit alternative footprint requires a different source diagnosis.
                findings.append({'condition':'source_symbol_and_footprint_use_incompatible_pin_numbers',
                                 'reference':pair['designator'],'source_schematic':schematic,'source_pcb':pcb,
                                 'symbol_member':symbol_member,'footprint_member':footprint_member,
                                 'source_pin_records':pin_records,'source_pad_records':pad_records,
                                 'source_pin_numbers_without_pad':sorted(pin_numbers-pad_numbers)})
    except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
        return {'status':'skipped','reason':str(exc),'findings':[]}

    reference_report = output/'reference-normalization-report.json'
    if reference_report.is_file():
        actions=json.loads(reference_report.read_text(encoding='utf-8'))['actions']
        updates={a['source_object_id']:a['new_reference'] for a in actions if a['domain']=='pcb' and not a['paired']}
        for finding in findings:
            if finding['condition'] in ('component_present_only_in_source_pcb',
                                        'extra_source_pcb_instance_for_one_schematic_identity'):
                finding['reference']=updates.get(finding['source']['object_id'],finding['reference'])

    for finding in findings:
        proof=policy_proof(policy,{'type':'source_footprint_association','severity':'warning'},
                           finding['condition'],{'source_records_compared':True})
        if proof:
            finding['classification']=proof['classification']
            finding['source_drc_match']=proof.get('source_drc_match')
    return {'status':'measured','source_sheets':list(sheets),'source_pcb_member':f'PCB/{pcb_id}.epcb',
            'source_pcb_records':len(pcb_rows),'schematic_id':schematic_id,'findings':findings}


# 把 KiCad 的缺失或额外封装发现绑定到唯一对应的源端证据。
def parity_proof(policy, violation, audit, board):
    ftype = violation.get('type')
    if ftype=='missing_footprint':
        match = re.match(r'Missing footprint (\S+) \(',violation.get('description',''))
        if not match:
            return None
        reference=match[1]
        conditions={'component_present_only_in_source_schematic'}
    elif ftype=='extra_footprint':
        ids={item.get('uuid') for item in violation.get('items',[])}
        footprints=[fp for fp in nodes(board,'footprint') if str(value(fp,'uuid')) in ids]
        if len(footprints)!=1:
            return None
        fp,=footprints
        reference=prop(fp,'Reference')
        conditions={'component_present_only_in_source_pcb',
                    'extra_source_pcb_instance_for_one_schematic_identity'}
        if not value(fp,'path'):
            conditions.add('source_symbol_and_footprint_use_incompatible_pin_numbers')
    else:
        return None
    matches=[f for f in audit['findings'] if f['condition'] in conditions and f['reference']==reference]
    return policy_proof(policy,violation,matches[0]['condition'],matches[0]) if len(matches)==1 else None


# 只计划有唯一且已确认源证据的未映射封装，使其可被原生一致性检查发现。
def plan_parity_visibility(board, audit, native_missing):
    """Expose source-confirmed unmapped footprints to ordinary native parity."""
    from ..kicad.kicad_document import one
    permitted={'component_present_only_in_source_pcb',
               'extra_source_pcb_instance_for_one_schematic_identity',
               'source_symbol_and_footprint_use_incompatible_pin_numbers'}
    candidates=[]
    for reference in sorted(native_missing):
        sources=[f for f in audit['findings'] if f['reference']==reference
                 and f['condition'] in permitted and f.get('classification')=='SOURCE_CONFIRMED'
                 and f.get('source_drc_match')]
        footprints=[fp for fp in nodes(board,'footprint') if prop(fp,'Reference')==reference]
        if len(sources)!=1 or len(footprints)!=1:
            continue
        fp,=footprints
        attrs=one(fp,'attr')
        if value(fp,'path') or not attrs or not any(str(a)=='board_only' for a in attrs[1:]):
            continue
        candidates.append({'reference':reference,'uuid':value(fp,'uuid'),'source':sources[0],
                           'old_attrs':[str(a) for a in attrs[1:]],'absent_schematic_path':True})
    return candidates


# 先校验所有候选仍符合计划时的状态，再移除相应封装的 board_only 属性。
def apply_parity_visibility(board, candidates):
    from ..kicad.kicad_document import one
    footprints={value(fp,'uuid'):fp for fp in nodes(board,'footprint')}
    changes=[]
    for action in candidates:
        footprint=footprints.get(action['uuid'])
        attrs=one(footprint,'attr') if footprint is not None else None
        if (not attrs or [str(a) for a in attrs[1:]]!=action['old_attrs']
                or value(footprint,'path') or prop(footprint,'Reference')!=action['reference']):
            raise ValueError('stale_parity_visibility_footprint')
        changes.append((footprint,attrs))
    for footprint,attrs in changes:
        attrs[:]=[a for a in attrs if str(a)!='board_only']
        if len(attrs)==1:
            footprint.remove(attrs)
