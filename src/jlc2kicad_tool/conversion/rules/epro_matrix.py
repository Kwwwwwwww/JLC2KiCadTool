"""Bounded V2 ten-row clearance matrix mapping; never collapse a matrix.

Source row evidence: user-provided editor screenshots and the 2026-11-17
single-cell experiment, compared with the original 2026-11-15 records. This
is a verified ten-row layout, not a claim about every editor/version layout.
Target syntax: KiCad 10.0.6 qa issue6879 and PCB editor custom-rule properties.
"""
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from uuid import NAMESPACE_URL, uuid5

from ...kicad.kicad_document import S,nodes,one,value,walk

ROW_TYPES=('track','smd_pad','through_hole_pad','via','fill_or_teardrop',
           'slot_region','line_graphic','text_or_image','board_outline','drill')
ROW_LENGTHS=(1,2,3,4,5,6,7,8,8,9)
BASIS='Editor screenshots plus original/field-position experiment; KiCad 10.0.6 rule syntax and issue6879'


def condition_for(index,side):
    a=side
    return {
        0:f"({a}.Type == 'Track' || {a}.Type == 'Arc')",
        1:f"({a}.Type == 'Pad' && {a}.Pad_Type == 'SMD')",
        2:f"({a}.Type == 'Pad' && {a}.Pad_Type == 'Through-hole')",
        3:f"{a}.Type == 'Via'",
        4:f"{a}.Type == 'Graphic'",
        6:f"{a}.Type == 'Graphic'",
        7:f"{a}.Type == 'Text'",
        8:f"{a}.Layer == 'Edge.Cuts'",
        9:f"({a}.Type == 'Via' || ({a}.Type == 'Pad' && ({a}.Pad_Type == 'Through-hole' || {a}.Pad_Type == 'NPTH, mechanical')))"
    }.get(index)


def map_matrix(row):
    result={'status':'skipped','source_rule':row,'cells':[],'rules':[],
            'board_settings':{},'basis':BASIS,'source_semantics':'SOURCE_SEMANTICS_VERIFIED',
            'cross_project_verified':False}
    try:
        if len(row)!=5 or str(row[1])!='1':raise ValueError('unverified_rule_shape')
        unit,matrix=row[4]
        if unit not in ('mil','mm') or tuple(map(len,matrix))!=ROW_LENGTHS:
            raise ValueError('unverified_matrix_layout_or_display_unit')
        if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) or v<0 for r in matrix for v in r):
            raise ValueError('invalid_matrix_value')
    except (ValueError,TypeError,IndexError) as exc:
        result['reason']=str(exc);return result
    for i,values in enumerate(matrix):
        for j,v in enumerate(values):
            cell={'row':i,'column':j,'source_types':[ROW_TYPES[i],ROW_TYPES[j]],'source_mil':v,
                  'target_mm':str(Decimal(str(v))*Decimal('.0254')),'basis':BASIS,'status':'skipped'}
            # KiCad uses Graphic for both fixed FILL and line art. Their union
            # is safe only when ALL aliased source object pairs have equal values.
            # Never use this to relabel a POUR zone as a fixed FILL.
            aliases=lambda k:(4,6) if k in (4,6) else (k,)
            equal_graphic_values=all(matrix[max(a,b)][min(a,b)]==v for a in aliases(i) for b in aliases(j))
            if 5 in (i,j):cell['reason']='slot_region_target_geometry_not_uniquely_identified'
            elif not equal_graphic_values:cell['reason']='Graphic aliases have different source pair values; no guessed precedence'
            elif (i,j)==(9,8):cell['reason']='hole_clearance_is_hole_to_copper; hole_to_board_edge_constraint_not_verified'
            else:
                cond=f"(({condition_for(i,'A')} && {condition_for(j,'B')}) || ({condition_for(j,'A')} && {condition_for(i,'B')}))"
                constraint={8:'edge_clearance',9:'hole_clearance'}.get(i,'clearance')
                name=f'EPRO matrix {row[2]} [{i},{j}]'
                cell.update(status='mapped',constraint=constraint,condition=cond,name=name)
                if 4 in (i,j) or 6 in (i,j):cell['coverage']='Graphic covers fixed FILL after C2 and line art with verified equal pair values; live teardrop zones excluded'
                if 7 in (i,j):cell['text_coverage']='Text only; source bitmap has no verified copper representation'
                result['rules'].append(cell)
            result['cells'].append(cell)
    # A uniform source edge row can be represented by the board-level setting.
    # Nonuniform rows retain per-pair constraints, never an inferred minimum.
    if len(set(matrix[8]))==1:
        result['board_settings']['min_copper_edge_clearance']=float(Decimal(str(matrix[8][0]))*Decimal('.0254'))
    result['status']='success'
    return result


def plan_graphic_matrix(rows, board, fixed_fills, *, shift, renames=None):
    """Specialize matrix cells with actual source item provenance."""
    renames=renames or {}
    group_names={4:'EPRO source fixed copper',6:'EPRO source copper line graphics'}
    info={'status':'no_change','groups':[],'rules':[],'diagnostics':[],
          'basis':'Verified source provenance plus KiCad 10.0.6 memberOfGroup rule evaluator'}
    source_rules=[r for r in rows if r[0]=='RULE' and str(r[1])=='1' and r[3]==1]
    active_non_pour=[r for r in rows if r[0]=='RULE_SELECTOR' and isinstance(r[1],list) and r[1]
                     and r[1][0]!='POUR' and isinstance(r[3],dict) and '1' in r[3]]
    if len(source_rules)!=1 or active_non_pour:
        info['diagnostics'].append('matrix_group_priority_not_verified')
        return info
    source_rule,=source_rules
    validated=map_matrix(source_rule)
    if validated['status']!='success':
        info['diagnostics'].append(validated['reason'])
        return info
    groups=[g for g in walk(board) if g and str(g[0])=='group']
    if any(g[1] in group_names.values() for g in groups):
        info['diagnostics'].append('source_graphic_group_name_in_use')
        return info
    existing={uid for g in groups for uid in (one(g,'members') or [])[1:]}
    graphics=defaultdict(list)
    for graphic in (*nodes(board,'gr_poly'),*nodes(board,'gr_line')):
        if str(value(graphic,'layer')).endswith('.Cu'):
            graphics[str(value(graphic,'uuid'))].append(graphic)
    sources=defaultdict(list)
    for row in rows:
        if row[0]=='FILL':
            sources[row[1]].append(row)
    matches=defaultdict(list)
    for a in fixed_fills:
        record=a.get('source_record',[])
        uid=a.get('graphic_uuid')
        if a.get('layer') not in ('F.Cu','B.Cu') or len(graphics[uid])!=1 or uid in existing:
            continue
        g,=graphics[uid]
        if (len(record)>3 and sources[record[1]]==[record] and str(g[0])=='gr_poly'
                and value(g,'layer')==a['layer'] and value(g,'net')==renames.get(record[3],record[3])
                and a.get('net')==record[3]):
            matches[4].append({'uuid':uid,'source_record':record,'layer':a['layer']})
    source_lines=[r for r in rows if r[0]=='POLY' and len(r)>6 and r[4] in (1,2)]
    for record in source_lines:
        path=record[6]
        if not isinstance(path,list):
            continue
        if len(path)==5 and path[2]=='L':
            path=path[:2]+path[3:]
        if len(path)!=4 or any(not isinstance(p,(int,float)) or isinstance(p,bool) for p in path):
            continue
        a=(path[0]*.0254+shift[0],shift[1]-path[1]*.0254)
        b=(path[2]*.0254+shift[0],shift[1]-path[3]*.0254)
        layer='F.Cu' if record[4]==1 else 'B.Cu'
        hits=[]
        for uid, items in graphics.items():
            if uid in existing or len(items)!=1:
                continue
            g,=items
            if (str(g[0])!='gr_line' or value(g,'layer')!=layer
                    or value(g,'net')!=renames.get(record[3],record[3])):
                continue
            width=value(one(g,'stroke') or [],'width')
            if not isinstance(width,(int,float)) or abs(width-record[5]*.0254)>.000251:
                continue
            start,end=(one(g,k)[1:3] for k in ('start','end'))
            if min(max(math.dist(a,x),math.dist(b,y)) for x,y in ((start,end),(end,start)))<=.000355:
                hits.append({'uuid':uid,'source_record':record,'layer':layer})
        if len(hits)==1:
            matches[6].extend(hits)
    for row, audited in sorted(matches.items()):
        counts=Counter(a['uuid'] for a in audited)
        accepted=[a for a in audited if counts[a['uuid']]==1]
        if not accepted:
            continue
        members=sorted(a['uuid'] for a in accepted)
        uid=str(uuid5(NAMESPACE_URL,group_names[row]+'/'+','.join(members)))
        info['groups'].append({'source_row':row,'name':group_names[row],'uuid':uid,'members':members,'associations':accepted})
    scopes={g['source_row']:g['name'] for g in info['groups']}
    def scope(row, side):
        if row in scopes:
            return f"({side}.Type == 'Graphic' && {side}.memberOfGroup('{scopes[row]}'))"
        return condition_for(row,side)
    for cell in validated['cells']:
        i,j=cell['row'],cell['column']
        used={i,j}&group_names.keys()
        if not used or not used<=scopes.keys() or 5 in (i,j):
            continue
        condition=f"(({scope(i,'A')} && {scope(j,'B')}) || ({scope(j,'A')} && {scope(i,'B')}))"
        info['rules'].append({**cell,'status':'mapped','condition':condition,'source_rule':source_rule,
                              'constraint':{8:'edge_clearance',9:'hole_clearance'}.get(i,'clearance'),
                              'name':f'EPRO source matrix {source_rule[2]} [{i},{j}]'})
    info['status']='success' if info['rules'] else 'no_change'
    return info


def apply_graphic_groups(board,plan):
    for group in plan['groups']:
        board.append([S('group'),group['name'],[S('uuid'),group['uuid']],
                      [S('members'),*group['members']]])


def render_graphic_matrix(plan):
    return ''.join(
        f"\n# Source RULE 1 {json.dumps(r['source_rule'][2],ensure_ascii=False)} matrix [{r['row']}][{r['column']}]; graphics by proven provenance.\n"
        f"(rule {json.dumps(r['name'],ensure_ascii=False)}\n"
        f"  (condition {json.dumps(r['condition'],ensure_ascii=False)})\n"
        f"  (constraint {r['constraint']} (min {r['target_mm']}mm))\n)\n"
        for r in plan['rules']
    )


def source_rule_regression(before,after,cells):
    """Keep every DRC record; classify only new exact source-rule violations.

    The user permits new violations explained by the mapped source constraint.
    A name/value/type mismatch, connectivity change or warning remains blocking.
    """
    from collections import Counter
    import re
    from ..repair.pcb_mask_clearance import drc_regression
    from ...verify.epro_acceptance import violation_key
    raw=drc_regression(before,after,set(),finding_key=violation_key)
    old=Counter(violation_key(c,v,before) for c in ('violations','unconnected_items','schematic_parity') for v in before.get(c,[]))
    accepted=[];unexpected=[]
    for category in ('violations','unconnected_items','schematic_parity'):
        for v in after.get(category,[]):
            k=violation_key(category,v,after)
            if old[k]:old[k]-=1;continue
            desc=v.get('description','')
            matches=[c for c in cells if c['name'] in desc and c['constraint']==v.get('type')]
            numbers=re.search(r'([0-9.]+) mm; actual ([0-9.]+) mm',desc)
            if category=='violations' and v.get('severity')=='error' and len(matches)==1 and numbers and abs(float(numbers[1])-float(matches[0]['target_mm']))<=.00005 and float(numbers[2])<float(matches[0]['target_mm']):
                accepted.append({'classification':'RULE_ALIGNED','violation':v,'source_cell':matches[0],'actual_mm':float(numbers[2])})
            else:unexpected.append({'classification':'UNEXPLAINED','category':category,'violation':v})
    return {**raw,'status':'error' if unexpected else 'success','raw_status':raw['status'],
            'source_rule_violations':accepted,'unexplained_new_violations':unexpected}


def uniform_edge_rule(rows):
    """Determine a scalar edge rule independent of the other rule families."""
    matrices=[r for r in rows if r and r[0]=='RULE' and str(r[1])=='1']
    defaults=[r for r in matrices if len(r)==5 and r[3]==1]
    if len(defaults)!=1 or any(len(row)!=5 for row in matrices):
        return {'status':'skipped','reason':'unique_default_clearance_matrix_required'}
    names={r[2] for r in matrices}
    selectors=[r for r in rows if r and r[0]=='RULE_SELECTOR' and len(r)==4 and isinstance(r[3],dict) and '1' in r[3]]
    if any(r[3]['1'] not in names for r in selectors):
        return {'status':'skipped','reason':'clearance_selector_references_unknown_matrix'}
    plans=[map_matrix(r) for r in matrices]
    field='min_copper_edge_clearance'
    if any(field not in plan['board_settings'] for plan in plans):
        return {'status':'skipped','reason':'unverified_or_nonuniform_source_edge_row'}
    values={plan['board_settings'][field] for plan in plans}
    if len(values)!=1:
        return {'status':'skipped','reason':'source_matrices_disagree_on_global_edge_clearance'}
    mm,=values
    return {'status':'verified','field':field,'source_mm':mm,'default_rule':defaults[0][2],
            'source_matrix_edges':[{'rule':r[2],'state':r[3],'edge_row_mil':r[4][1][8]} for r in matrices],
            'selector_count':len(selectors),'basis':BASIS}


def repair_uniform_edge_rule(source,pcb_id,output,executable):
    """Lock only the uniform edge mapping when unrelated mappings are unavailable."""
    import json
    from ...native.check_determinism import canonical, drc_multiset, key
    from ...source.epro_net_audit import source_records
    from ..repair.epro_repair import run_drc, save, transactional_stage
    from ...kicad.kicad_document import nodes, read, value
    from ..repair.pcb_mask_clearance import drc_regression

    label='uniform-edge-rule'
    report=label+'-report.json'
    plan=uniform_edge_rule(source_records(source,pcb_id))
    path=output/'project.kicad_pro'
    if plan['status']!='verified':
        save(output/report,{**plan,'status':'no_change'})
        return {**plan,'status':'no_change','report':report}
    before=path.read_bytes()
    project=json.loads(before.decode('utf-8-sig'))
    rules=project.setdefault('board',{}).setdefault('design_settings',{}).setdefault('rules',{})
    field=plan['field']
    previous=rules.get(field)
    if isinstance(previous,(int,float)) and abs(previous-plan['source_mm'])<=.0000005:
        save(output/report,{**plan,'status':'no_change','before_mm':previous})
        return {**plan,'status':'no_change','report':report}
    rules[field]=plan['source_mm']
    plan['before_mm']=previous
    after=(json.dumps(project,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    caches={}
    def check(stem):
        result=run_drc(executable,output,stem)
        board=read(output/'project.kicad_pcb')
        caches[stem]=sorted((value(z,'uuid'),key(canonical(p))) for z in nodes(board,'zone')
                            for p in nodes(z,'filled_polygon') if str(value(p,'layer')).endswith('.Cu'))
        return result
    def regression(before_drc,after_drc):
        result=drc_regression(before_drc,after_drc,set())
        conserved=caches[label+'-before']==caches[label+'-after']
        same_connectivity_and_parity=drc_multiset({**before_drc,'violations':[]})==drc_multiset({**after_drc,'violations':[]})
        result.update(copper_fill_unchanged=conserved,connectivity_and_parity_unchanged=same_connectivity_and_parity)
        if not (conserved and same_connectivity_and_parity):
            result['status']='error'
        return result
    result=transactional_stage(output,label,[plan],lambda *_:None,check,
                               file_changes=[{'path':path,'before':before,'after_bytes':after}],
                               regression=regression)
    converted=output/'drc-conversion-report.json'
    if converted.is_file():
        details=json.loads(converted.read_text(encoding='utf-8-sig'))
        details['uniform_edge_rule']={**plan,'transaction_status':result['status'],'report':report}
        save(converted,details)
    return {'status':result['status'],'report':report}


def pairwise_coverage(mapping,properties,default):
    """Coverage by actual target copper family; holes are distinct constraints."""
    families={'Track/Arc':0,'SMD Pad':1,'PTH Pad':2,'Via':3,'Graphic':4,'Text':7,'Zone':None}
    cells=[c for m in mapping['matrix_cells'] for c in m['rules']]
    result=[]
    for i,(a,ri) in enumerate(families.items()):
        for b,rj in list(families.items())[:i+1]:
            if ri is None or rj is None:
                result.append(dict(pair=[a,b],status='PENDING_POUR_CLEARANCE',target_netclass_mm=default.get('clearance',.2),
                    native_local_zone_clearances=properties['zone_clearances'],
                    basis='drc_engine.cpp: explicit custom rules first; otherwise max netclass/local; source POUR clearance field unverified'))
            else:
                hits=[c for c in cells if c['row']==max(ri,rj) and c['column']==min(ri,rj)]
                if not hits:raise ValueError('uncovered_nonzone_copper_pair:'+a+'/'+b)
                result.append(dict(pair=[a,b],status='EXPLICIT',rules=hits))
    result.append(dict(pair=['drilled objects','copper'],status='EXPLICIT',rules=[c for c in cells if c['row']==9]))
    result.append(dict(pair=['drilled objects','drilled objects'],status='EXPLICIT',constraint='hole_to_hole',source='RULE 2 holeClearance'))
    result.append(dict(pair=['NPTH','copper clearance'],status='NOT_APPLICABLE',basis='NPTH has no conductive annulus; copper-to-drill covered by row9'))
    result.append(dict(pair=['drill','board edge'],status='UNSUPPORTED_TARGET_CONSTRAINT',source_cell=[9,8]))
    return result


def repair_matrix_rules(source,pcb_id,output,executable,*,minimum_width_verified=True):
    """One source-rule transaction. SOLID fineness is specification-verified.

    The first real-board isolated comparison retained all other rule properties
    and reduced XOR on all four copper layers. Unknown POUR strategies still
    reject, and the flag permits an explicit evidence hold for other callers.
    """
    import json
    from .drc import convert_epro_drc
    from ..repair.epro_repair import transactional_stage,run_drc,save
    from ...native.check_determinism import capture
    from ...source.epro_net_audit import source_records
    from .epro_rule_settings import plan_properties,apply_properties,verify_properties,selector_audit,verify_fill_deferrals,review_rules
    from ...kicad.kicad_document import read
    from .epro_rule_audit_fixes import plan_local_margins,source_netclass,pour_actions,stackup_audit
    rows=source_records(source,pcb_id);board=read(output/'project.kicad_pcb')
    identities=json.loads((output/'native-identities-report.json').read_text(encoding='utf-8'))
    properties=plan_properties(rows,board,identities=identities)
    selectors=selector_audit(rows,board,identities)
    if properties['status']!='success':
        save(output/'rule-conversion-blocked.json',{'properties':properties,'selectors':selectors})
        return {'status':'blocked','report':'rule-conversion-blocked.json'}
    try:
        margins={a['field']:a['after'][1] for a in properties['actions'] if a['kind']=='setup' and a['field'] in ('pad_to_mask_clearance','pad_to_paste_clearance')}
        from ...kicad.kicad_document import one,value
        local,library_changes,pad_audit=plan_local_margins(source,rows,board,output,identities,
            {'solder_mask_margin':margins.get('pad_to_mask_clearance',value(one(board,'setup'),'pad_to_mask_clearance',0)),
             'solder_paste_margin':margins.get('pad_to_paste_clearance',value(one(board,'setup'),'pad_to_paste_clearance',0))})
        stackup=stackup_audit(rows,board)
        properties['actions'].extend(local+[stackup['action']])
        properties['actions'].extend(pour_actions(rows,board,identities,minimum_width_verified=minimum_width_verified))
        properties.update(local_pad_audit=pad_audit,stackup=stackup,default_netclass=source_netclass(rows))
    except (ValueError,KeyError,IndexError,TypeError) as exc:
        save(output/'rule-conversion-blocked.json',{'reason':str(exc),'properties':properties,'selectors':selectors})
        return {'status':'blocked','reason':str(exc),'report':'rule-conversion-blocked.json'}
    paths=[output/'project.kicad_dru',output/'project.kicad_pro',output/'drc-conversion-report.json']
    original={p:p.read_bytes() for p in paths}
    try:
        mapping=convert_epro_drc(source,pcb_id,output)
        mapping['rule_properties']=properties
        mapping['selector_identity_audit']=selectors
        review_rules(rows,mapping,properties)
        # Keep preceding source audits in the one cumulative rule report.
        old=json.loads(original[paths[2]].decode('utf-8-sig'))
        for k in ('region_audit','region_transaction'):
            if k in old:mapping[k]=old[k]
        project=json.loads(original[paths[1]].decode('utf-8-sig'))
        rules=project.setdefault('board',{}).setdefault('design_settings',{}).setdefault('rules',{})
        mapping['matrix_board_settings_before']={k:rules.get(k) for k in mapping['matrix_board_settings']}
        rules.update(mapping['matrix_board_settings'])
        # KiCad's implicit Default is 0.2 mm. Keep that pending POUR behavior,
        # explicitly identify its source instead of claiming it was mapped.
        classes=project.setdefault('net_settings',{}).setdefault('classes',[])
        defaults=[c for c in classes if c.get('name')=='Default']
        if len(defaults)>1:raise ValueError('duplicate_Default_netclass')
        if not defaults:
            defaults=[{'name':'Default','clearance':.2}];classes.extend(defaults)
        mapping['default_netclass_before']=dict(defaults[0])
        defaults[0].update(properties['default_netclass'])
        mapping['default_netclass_after']=dict(defaults[0])
        mapping['pairwise_coverage']=pairwise_coverage(mapping,properties,defaults[0])
        save(paths[1],project);save(paths[2],mapping)
        changes=[{'path':p,'before':original[p],'after_bytes':p.read_bytes()} for p in paths]+library_changes
    finally:
        for p,data in original.items():p.write_bytes(data)
    cells=[c for m in mapping['matrix_cells'] for c in m['rules']]
    if not cells:
        return {'status':'skipped','reason':'no_verified_default_matrix'}
    result=transactional_stage(output,'rule-conversion',properties['actions'] or [{'source_rule_cells':len(cells)}],
        lambda board,actions:apply_properties(board,properties['actions']),
        lambda label:run_drc(executable,output,label),file_changes=changes,
        allowed_fields=('solder_mask_margin','solder_paste_margin','layers'),
        regression=lambda before,after:verify_fill_deferrals(rows,output,executable,identities,source_rule_regression(before,after,cells)),
        verify=lambda board:verify_properties(board,properties['actions']))
    # Preserve attempted mapping even on rollback; never claim skipped changes applied.
    save(output/'rule-conversion-proposal.json',mapping)
    effective=json.loads(paths[2].read_text(encoding='utf-8-sig'))
    effective['rules_transaction']={'status':result['status'],'report':'rule-conversion-report.json',
                                    'reason':result.get('reason')}
    if result['status']!='success':
        effective['attempted_matrix_cells']=mapping['matrix_cells']
        effective['attempted_matrix_board_settings']=mapping['matrix_board_settings']
        effective['attempted_rule_properties']=properties
        effective['selector_identity_audit']=selectors
    save(paths[2],effective)
    capture(output,'rule-conversion-complete')
    return {'status':result['status'],'report':'rule-conversion-report.json'}
