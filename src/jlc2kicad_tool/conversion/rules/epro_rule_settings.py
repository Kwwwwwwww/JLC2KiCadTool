"""Verified V2 rule properties, applied together rather than in partial states."""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
import math
from ...kicad.kicad_document import S,nodes,one,value,prop,walk

BASIS='Source rule editor evidence and original V2 records'

def nm(value):return float((Decimal(str(value))*Decimal('.0254')).quantize(Decimal('.000001')))

def review_rules(rows,mapping,properties):
    """Audit actual generated definitions, including exact mil-to-mm field values."""
    reviewed=[]
    for r in rows:
        if r[0]!='RULE':continue
        typ,name,data=str(r[1]),r[2],r[4]
        generated=[g for g in mapping['generated_rules'] if
            (g.get('rule_type')==typ and g.get('rule_name')==name) or
            {'rule_type':typ,'rule_name':name} in g.get('source_rules',[])]
        fields=[deepcopy(f) for f in properties['field_audit'] if f.get('rule_type')==typ and r[3]==1]
        def field(key,constraint,bound=None,multiplier=1):
            v=data.get(key) if isinstance(data,dict) else data[key] if key<len(data) else None
            valid=isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v) and v>0
            fields.append({'source_field':key,'source_mil':v,'target_constraint':constraint,'target_bound':bound,
                'target_mm':float(Decimal(str(v))*Decimal('.0254')*multiplier) if valid else None,
                'multiplier':multiplier,'status':'mapped' if valid and generated else 'skipped',
                'reason':None if valid and generated else 'null_or_nonpositive_value' if not valid else 'definition_not_generated',
                'basis':'Verified source rule editor and original V2 record; internal mil; radius fields converted to diameter'})
        if typ=='2':
            for key,constraint in [('holeClearance','hole_to_hole'),('deviceClearance',None),('thru2SmdClearance',None)]:
                field(key,constraint,'min')
                if constraint is None:fields[-1].update(status='skipped',reason='no_exact_supported_constraint')
        elif typ in ('3','10'):
            for i,bound in enumerate(('min','opt','max'),1):field(i,'track_width',bound)
            if typ=='10':
                for i,bound in enumerate(('min','opt','max'),4):field(i,'diff_pair_gap',bound)
                if len(data)>7:fields.append({'source_field':7,'source_value':data[7],'status':'skipped','reason':'differential_pair_tail_semantics_unverified'})
        elif typ=='5':
            for prefix,bound in [('min','min'),('def','opt'),('max','max')]:
                field(prefix+'Radius','via_diameter',bound,2);field(prefix+'Inner','hole_size',bound,2)
        elif typ=='11':
            field('netLenMin','length','min');field('netLenMax','length','max')
        elif typ in ('4','12'):fields.append({'source_value':data,'status':'skipped','reason':'empty_blind_via_definition' if typ=='4' and not data else 'unverified_routing_or_blind_via_semantics'})
        reviewed.append({'source_record':r,'source_scale':'mil','generated_rules':generated,'field_audit':fields,
            'matrix_cells':[m for m in mapping.get('matrix_cells',[]) if m['source_rule']==r],
            'evidence':'Source rule editor, field-change experiment, original V2 records; no cross-project claim'})
    mapping['source_rule_review']=reviewed
    # The low-level rule writer does not apply board/zone properties. Supersede
    # its old unsupported labels with this transaction's explicit field audit.
    mapped_types={f['rule_type'] for f in properties['field_audit'] if f.get('status')=='mapped'}
    mapping['skipped']=[s for s in mapping['skipped'] if not (s.get('rule_type') in mapped_types and s.get('reason')=='unsupported_rule_type')]
    mapping['skipped_count']=len(mapping['skipped'])
    mapping['mapping_audit']=[a for a in mapping['mapping_audit'] if a.get('rule_type') not in ('6','7','8','9')]+deepcopy(properties['field_audit'])
    mapping['scope']['excluded']=[x for x in mapping['scope']['excluded'] if x not in ('paste_mask','solder_mask')]
    mapping['scope']['board_zone_properties']='bounded RULE 7 whitelist and verified RULE 8/9 fields; see field_audit for skips'
    return reviewed

def plan_properties(rows,board,*,identities=None):
    result={'status':'success','actions':[],'field_audit':[],'diagnostics':[],
            'pad_overrides':[],'zone_clearances':[],'basis':BASIS,'cross_project_verified':False}
    defs=defaultdict(list)
    for r in rows:
        if r[0]=='RULE' and len(r)==5 and r[3]==1:defs[str(r[1])].append(r)
    def skip(typ, reason, **fields):
        entry={'rule_type':typ,'status':'skipped','reason':reason,**fields}
        result['field_audit'].append(entry)
        result['diagnostics'].append(entry)
    def action(obj,kind,field,after,evidence):
        before=deepcopy(one(obj,field))
        if before!=after:result['actions'].append({'kind':kind,'uuid':str(value(obj,'uuid')),
            'field':field,'before':before,'after':after,'evidence':evidence})
    from .epro_zone_connection import plan_zone_connections

    connections = plan_zone_connections(rows, board, identities=identities, native_projection=True)
    result['zone_connection_audit'] = connections
    result['actions'].extend(connections['actions'])
    for entry in connections['blocked']:
        skip('7', entry['reason'], **{k:v for k,v in entry.items() if k not in ('reason','status')})
    result['field_audit'].append({'rule_type':'6', 'status':'skipped', 'evidence':connections['rule_6']})
    for entry in connections['zones']:
        result['field_audit'].append({**entry, 'status':'mapped', 'rule_type':'7',
                                      'source_semantics':'SOURCE_SEMANTICS_VERIFIED'})
    setup=one(board,'setup')
    for fp in nodes(board,'footprint'):
        for pad in nodes(fp,'pad'):
            overrides={k:deepcopy(one(pad,k)) for k in ('zone_connect','solder_mask_margin','solder_paste_margin','solder_paste_margin_ratio') if one(pad,k)}
            if overrides:result['pad_overrides'].append({'reference':prop(fp,'Reference'),'pad':pad[1],
                'uuid':str(value(pad,'uuid')),'values':overrides,'policy':'preserve native pad-level source overrides; no addition to board margin'})
    for z in nodes(board,'zone'):
        if one(z,'keepout') or not str(value(z,'layer')).endswith('.Cu'):continue
        old=one(z,'connect_pads')
        result['zone_clearances'].append({'uuid':str(value(z,'uuid')),'layer':value(z,'layer'),
            'clearance_mm':value(old,'clearance') if old else None,'policy':'native clearance retained; unknown source POUR clearance not inferred'})
    for typ,prefix,field in [('9','pad','pad_to_mask_clearance'),('8','pad','pad_to_paste_clearance')]:
        if len(defs[typ])!=1:
            skip(typ,'missing_or_conflicting_default_rule_'+typ,source_rules=defs[typ])
            continue
        row=defs[typ][0];data=row[4]
        if not isinstance(data,dict):
            skip(typ,'invalid_mask_paste_payload',source_rule=row)
            continue
        top,bot=data.get(prefix+'TopExpan'),data.get(prefix+'BotExpan')
        audit={'rule_type':typ,'source_fields':['padTopExpan','padBotExpan'],'source_mil':[top,bot],
               'target_setting':'setup.'+field,'basis':'named V2 fields; KiCad 10.0.6 setup parser','status':'skipped'}
        if setup is None:
            audit['reason']='missing_board_setup';result['diagnostics'].append(audit)
        elif any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) for v in (top,bot)):
            audit['reason']='missing_or_invalid_pad_expansion';result['diagnostics'].append(audit)
        elif top!=bot:
            audit['reason']='asymmetric_pad_expansion_cannot_be_board_level';result['diagnostics'].append(audit)
        elif top==-1000:
            audit['reason']='pad_full_suppression_requires_pad_type_evidence';result['diagnostics'].append(audit)
        else:
            audit.update(status='mapped',target_mm=nm(top),exact_source_mm=str(Decimal(str(top))*Decimal('.0254')))
            action(setup,'setup',field,[S(field),nm(top)],audit)
        result['field_audit'].append(audit)
        for k,v in data.items():
            if k.startswith('testPoint'):
                result['field_audit'].append({'rule_type':typ,'source_field':k,'source_mil':v,'status':'skipped',
                    'reason':'V2_test_point_identity_unverified; preserve existing pad fields'})
    mask=defs['9'][0][4] if len(defs['9'])==1 else None
    if setup is not None and isinstance(mask,dict) and mask.get('viaTopExpan')==mask.get('viaBotExpan')==-1000:
        tent=[S('tenting'),[S('front'),S('yes')],[S('back'),S('yes')]]
        conflicts=[str(value(via,'uuid')) for via in nodes(board,'via') if one(via,'tenting') not in (None,tent)]
        if conflicts:
            skip('9','via_local_tenting_override_requires_source_evidence',via_uuids=conflicts)
        else:
            action(setup,'setup','tenting',tent,{'source_fields':['viaTopExpan','viaBotExpan'],'source_mil':[-1000,-1000]})
            result['field_audit'].append({'rule_type':'9','source_fields':['viaTopExpan','viaBotExpan'],
                'source_mil':[-1000,-1000],'target_setting':'setup.tenting front/back yes',
                'status':'mapped','basis':'Source -1000 full suppression; KiCad 10.0.6 setup tenting parser'})
    else:
        skip('9','via_expansion_semantics_unverified',source_fields=['viaTopExpan','viaBotExpan'])
    return result

def _target(board,a):
    if a['kind']=='setup':return one(board,'setup')
    if a['kind']=='general':return one(board,'general')
    hits=[n for n in walk(board) if n and str(n[0])==a['kind'] and str(value(n,'uuid'))==a['uuid']]
    if len(hits)!=1:raise ValueError('property_target_not_unique')
    return hits[0]

def apply_properties(board,actions):
    targets=[];index=defaultdict(list)
    for n in walk(board):
        if n and value(n,'uuid'):index[(str(n[0]),str(value(n,'uuid')))].append(n)
    for a in actions:
        if a['kind'] in ('setup','general'):obj=one(board,a['kind'])
        else:
            hits=index[(a['kind'],a['uuid'])]
            if len(hits)!=1:raise ValueError('property_target_not_unique')
            obj=hits[0]
        if one(obj,a['field'])!=a['before']:raise ValueError('stale_source_rule_property')
        targets.append((obj,a))
    for obj,a in targets:
        old=one(obj,a['field'])
        if old is not None:obj.remove(old)
        obj.append(deepcopy(a['after']))

def verify_properties(board,actions):
    index=defaultdict(list)
    for n in walk(board):
        if n and value(n,'uuid'):index[(str(n[0]),str(value(n,'uuid')))].append(n)
    for a in actions:
        if a['kind'] in ('setup','general'):obj=one(board,a['kind'])
        else:
            hits=index[(a['kind'],a['uuid'])]
            if len(hits)!=1:return False
            obj=hits[0]
        got=one(obj,a['field'])
        if got==a['after']:continue
        # KiCad omits the zero-valued board paste margin when writing defaults.
        if got is None and a['kind']=='setup' and a['after']==[S('pad_to_paste_clearance'),0]:continue
        if got is None and a['kind']=='pad' and a['field'] in ('solder_mask_margin','solder_paste_margin') and a['after'][1]==0:continue
        # KiCad writes only non-default zone fill modes. Polygon omission is
        # exactly the parser's solid default, not a relaxed geometry tolerance.
        if a['kind']=='zone' and a['field']=='fill' and got==[x for x in a['after'] if x!=[S('mode'),S('polygon')]]:continue
        return False
    return True

def selector_audit(rows,board,identities):
    """Resolve each source identity, but do not invent a missing POUR matrix row."""
    result=[];source={(r[0],str(r[1])):r for r in rows if r[0]=='POUR'}
    for r in rows:
        if r[0]!='RULE_SELECTOR':continue
        entry={'source_record':r,'status':'skipped'};result.append(entry)
        if not r[3]:entry['reason']='empty_assignments';continue
        if not isinstance(r[1],list) or len(r[1])!=2 or r[1][0]!='POUR':
            entry['reason']='selector_scope_not_verified_by_this_adapter';continue
        sid='POUR:'+str(r[1][1]);ids=[o['uuid'] for o in identities.get('objects',[]) if o.get('source_identity')==sid]
        hits=[z for z in nodes(board,'zone') if str(value(z,'uuid')) in ids]
        if len(ids)!=1 or len(hits)!=1:
            entry['reason']='source_zone_identity_not_unique';continue
        z=hits[0];src=source.get(('POUR',str(r[1][1])))
        if src is None or str(value(z,'net'))!=src[3]:entry['reason']='source_zone_net_mismatch';continue
        entry.update(target_uuid=ids[0],target_name=value(z,'name'),native_clearance_mm=value(one(z,'connect_pads') or [],'clearance'),
          identity_status='unique_source_identity_verified',
          reason='POUR is absent from verified 10-row matrix; row4 is fixed FILL/teardrop, not POUR. Applying a zone scope to Track/Pad pairs matches nothing. Preserve native POUR clearance until its source field is established.')
    return result

def classify_fill_deferrals(regression,plan,preview_drc,proof):
    """Deferral is earned by verified source geometry and a real C2 experiment."""
    deferred=[];unexplained=[]
    eligible={a['zone_uuid']:a for a in plan.get('actions',[]) if a.get('boundary_proof',{}).get('bidirectional_containment')}
    valid=plan.get('status')=='success' and 'unconnected_items' in preview_drc and not preview_drc['unconnected_items']
    for finding in regression['unexplained_new_violations']:
        v=finding['violation'];ids={i['uuid'] for i in v.get('items',[])}
        if valid and v['type']=='unconnected_items' and ids and ids<=eligible.keys():
            deferred.append({**finding,'classification':'DEFERRED_WITH_PROOF','owner_step':'C2',
                'source_fills':[eligible[u]['source_id'] for u in sorted(ids)],'proof':proof,
                'mechanism':'Native FILL is a refilled bounding-box zone; restoring source fixed contours eliminates all missing connections in saved/reopened preview',
                'geometry_evidence':[eligible[u]['boundary_proof'] for u in sorted(ids)]})
        else:unexplained.append(finding)
    regression.update(status='error' if unexplained else 'success',deferred_with_proof=deferred,unexplained_new_violations=unexplained)
    return regression

def verify_fill_deferrals(rows,output,executable,identities,regression):
    """Isolated diagnostic copy: never change the accepted board or its rules."""
    if not regression['unexplained_new_violations']:return regression
    import json
    from ..repair.epro_fills import plan_fills,apply_fills,verify_fixed_graphics
    from ...kicad.kicad_document import read,write
    from ..repair.epro_repair import save
    from ...native.backend import run_kicad
    board=read(output/'project.kicad_pcb')
    plan=plan_fills(rows,read(output/'native-identities-before.kicad_pcb'),board,identities)
    proof=output/'rule-fill-deferral-proof.json'
    if plan['status']!='success':
        save(proof,plan);return regression
    apply_fills(board,plan['actions'])
    preview=output/'rule-fill-preview.kicad_pcb';write(preview,board)
    for suffix in ('.kicad_pro','.kicad_dru'):
        (output/('rule-fill-preview'+suffix)).write_bytes((output/('project'+suffix)).read_bytes())
    for label,options in [('save',['--save-board']),('reopen',[])]:
        drc_path=output/('rule-fill-preview-'+label+'.json')
        cmd=run_kicad(executable,['pcb','drc','--all-track-errors','--refill-zones',*options,'--severity-all','--format','json','-o',str(drc_path),str(preview)],output,output/'.kicad_runtime',300)
        if cmd.exit_code:raise ValueError('C2 proof DRC failed: '+cmd.stderr)
    drc=json.loads(drc_path.read_text(encoding='utf-8-sig'))
    geometry_preserved=verify_fixed_graphics(read(preview),plan['actions'])
    save(proof,{'purpose':'DEFERRED_WITH_PROOF evaluation only; not an acceptance of other C2 violations',
                'geometry_plan':plan,'saved_geometry_preserved':geometry_preserved,
                'saved_reopened_drc':str(drc_path),'remaining_unconnected':drc.get('unconnected_items',[])})
    if not geometry_preserved:return regression
    return classify_fill_deferrals(regression,plan,drc,proof.name)
