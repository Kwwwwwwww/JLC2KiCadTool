"""Resolved rectangular SAFE scope for ordinary POUR / pad pairs.

3.2.149 d4.constraint uses the obstacle's region before network fallback.
Native clearance uses the nominal source value because it also controls
subsequent refills. Dedicated copper DRC/refill differences are recorded.
"""
from .epro2_map import both,mm,quoted,rowscope
from .epro2_region_scope import _overlap,_point,rectangle
from ..pcb.epro2_geometry import paths,primitives,single_polygon
from ...kicad.kicad_document import nodes,one,value


def apply_pour_pad_regions(active,document,model,board,areas,unresolved,block):
    result={'written_rules':[],'supported_pours':[], 'supported_objects':['SMD pad','SMD testpoint','PTH pad','PTH testpoint'],
            'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'3.2.149 d4.constraint/Jc.query and c_.getConstraintRule copper branch',
            'source_drc_differences':[]}
    if not areas:return result
    if unresolved or any('SAFE' in s.ruleKeyValue and s.target_type not in ('POUR','REGION') for s in model.selectors):
        block('SAFE','regional POUR/pad clearance requires resolved ordinary selectors')
        return result
    records={r.identifier:r for r in document.records if r.kind=='REGION'}
    pours={r.identifier:r for r in document.records if r.kind=='POUR'}
    rules={r.name:r for r in model.rules if r.kind=='SAFE'}
    default=next((r for r in model.rules if r.kind=='SAFE' and r.default),None)
    targets={value(z,'uuid'):z for z in nodes(board,'zone')}
    custom={s.target for s in model.selectors if s.target_type=='POUR' and 'SAFE' in s.ruleKeyValue}
    eligible=[];rejected=[];refill_only={}
    for area in areas:
        ref=area['source_rule_refs'].get('SAFE')
        rule=default if ref in ('','default',None) else rules.get(ref)
        copper_refs=area.get('source_copper_refs',{})
        copper_rule=rules.get(copper_refs.get('COPPER'))
        known_copper_only=(set(copper_refs)=={'COPPER'} and 'SAFE' not in area['source_rule_refs']
                           and copper_rule is not None and copper_rule.context.isForAll=='ALL'
                           and copper_rule.context.safeSpacing[0].isOpen)
        if (not rectangle(records.get(area['source_id']))
                or (copper_refs and not known_copper_only) or area.get('source_inner_plane_refs')
                or not rule or rule.context.isForAll!='ALL' or not rule.context.safeSpacing[0].isOpen):
            rejected.append(area)
        else:
            eligible.append((area,rule,rule.context.safeSpacing[0]))
            if known_copper_only:refill_only[area['source_id']]=copper_rule
    if not eligible:return result
    for entry in active.pours:
        source=pours.get(entry['source_id']);zone=targets.get(entry.get('target_uuid'))
        if (source is None or zone is None or entry['source_id'] in custom
                or entry.get('scoped_safe_status')!='WRITTEN'):
            continue
        layer=entry['target_layer'];name=entry['target_name']
        applicable=[a for a in areas if layer in a['layers']]
        try:
            path,=paths(source.data['path'])
            if not all(p[0]=='line' for p in primitives(path,close=True)):continue
            single_polygon(source.data['path'])
            pts=one(one(zone,'polygon'),'pts')[1:]
            bounds=[min(p[axis+1] for p in pts) for axis in (0,1)]+[max(p[axis+1] for p in pts) for axis in (0,1)]
        except (ValueError,KeyError,TypeError,IndexError):continue
        # For a linear source contour, an extent outside a region's bbox proves
        # the POUR itself has no whole-control-point regional membership.
        contains=[a for a in applicable if all(bounds[i]>=a['bounds_mm'][i] and bounds[i+2]<=a['bounds_mm'][i+2] for i in (0,1))]
        own_region=None
        if contains:
            if len(contains)!=1 or not any(a is contains[0] for a,_,_ in eligible):
                block('SAFE','POUR itself may select an unresolved regional rule; pad-only mapping withheld',source_id=entry['source_id'])
                continue
            own_region=contains[0]
        local=[(a,r,row) for a,r,row in eligible if layer in a['layers']]
        if own_region:local=[v for v in local if v[0] is own_region]
        if not local:continue
        unknown=[a for a in rejected if layer in a['layers']]
        for opposite in (1,2,3,4):
            bases=[r for r in active.rules if r.get('cell')==[7,opposite] and r.get('source_scope')==name
                   and r.get('layer')==layer and r.get('constraint')=='clearance' and not r.get('source_pour_pad_region')]
            if len(bases)!=1:continue
            base=bases[0]
            def pad(side):
                layer_guard=f" && {side}.Layer == {quoted(layer)}" if opposite in (1,3) else ''
                return f"({rowscope(opposite,side)}{layer_guard})"
            def zone_scope(side):
                inside=f" && {side}.enclosedByArea({quoted(own_region['name'])})" if own_region else ''
                return f"({side}.Type == 'Zone' && {side}.Name == {quoted(name)}{inside})"
            def condition(area):
                def obstacle(side):
                    safe=' && '.join(f"!{side}.intersectsArea({quoted(a['name'])})" for a in unknown) or '1'
                    match=_point(area,side,'Position_') if area else ' && '.join(f"!{_point(a,side,'Position_')}" for a,_,_ in local)
                    if area:
                        exclusive=' && '.join(f"!{_point(a,side,'Position_')}" for a,_,_ in eligible
                                               if a is not area and layer in a['layers']) or '1'
                        match=f"({match}) && ({exclusive})"
                    return f"({pad(side)} && ({safe}) && ({match}))"
                return both(zone_scope,obstacle)
            choices=[] if own_region else [(None,None,base['source_mil'])]
            choices += [(a,r if 'SAFE' in a['types'] else None,
                         row.content[7][opposite] if 'SAFE' in a['types'] else base['source_mil']) for a,r,row in local]
            for area,rule,source_mil in choices:
                if source_mil<0:continue
                drc_rule=refill_only.get(area['source_id']) if area else None
                drc_mil=drc_rule.context.safeSpacing[0].content[7][opposite] if drc_rule else None
                if drc_rule and not 0<=drc_mil<=source_mil:
                    block('SAFE','dedicated regional copper DRC is stricter than proven refill base; mapping withheld',
                          source_id=area['source_id'],cell=[7,opposite])
                    continue
                item=dict(base,bounds={'min':str(mm(source_mil))},condition=condition(area),
                          name=base['name']+' source pad scope '+(area['name'] if area else 'default'),
                          source_mil=source_mil,source_value=source_mil,target_mm=str(mm(source_mil)))
                if rule:item.update(source_rule=rule.name,source_line=rule.line,
                                    field=f'safeSpacing[layerId={rule.context.safeSpacing[0].layerId}].content[7][{opposite}]')
                item['source_pour_pad_region']={'source_id':area['source_id'] if area else None,
                    'membership':'pad center; source POUR outside regions or in the same verified region',
                    'source_pour_region':own_region['source_id'] if own_region else None,
                    'evidence_level':'SOURCE_SEMANTICS_VERIFIED','nominal_refill_clearance':True,
                    'refill_selection':'regional_override' if rule else 'pour_base'}
                if drc_rule and drc_mil!=source_mil:
                    difference={'source_id':area['source_id'],'source_drc_rule':drc_rule.name,
                                'source_drc_line':drc_rule.line,'source_drc_mil':drc_mil,
                                'source_refill_mil':source_mil,'source_pour':entry['source_id'],
                                'cell':[7,opposite],'native_behavior':'refill base also acts as the stricter native DRC minimum',
                                'limitation':'native clearance cannot independently expose these two source controls'}
                    item['source_refill_drc_difference']=difference
                    result['source_drc_differences'].append(difference)
                active.rules.append(item);active.coverage.append(item);result['written_rules'].append(item['name'])
        result['supported_pours'].append(entry['source_id'])
    return result
