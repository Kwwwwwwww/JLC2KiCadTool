"""Restore evidenced regional DIRECT pad connections in the scoped writer."""
from .epro2_map import quoted
from .epro2_region_scope import _point,rectangle


def apply_region_pad_connections(active,document,model,areas,unresolved,block):
    result={'written':[], 'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'3.2.149 d4.constraint + getCopperPlane/getRule default inheritance',
            'unsupported':'PLANE, thermal angles, overlapping membership, unknown region geometry'}
    if unresolved:
        block('COPPER','regional pad connections require resolved source scopes')
        return result
    definitions={r.name:r for r in model.rules if r.kind=='COPPER'}
    default=next((r for r in model.rules if r.kind=='COPPER' and r.default),None)
    if not default:return result
    records={r.identifier:r for r in document.records if r.kind=='REGION'}
    known=[a for a in areas if rectangle(records.get(a['source_id']))]
    unknown=[a for a in areas if a not in known]
    custom={s.target for s in model.selectors if s.target_type=='POUR' and 'COPPER' in s.ruleKeyValue}
    line_kinds={r.line:r.kind for r in model.rules}
    for entry in active.pours:
        if (entry['source_id'] in custom or entry.get('scoped_connection_status')!='WRITTEN'
                or line_kinds.get(entry.get('connection_line'))!='COPPER'):
            continue
        layer=entry['target_layer'];layer_id=entry['layer_id'];name=entry['target_name']
        local=[a for a in known if layer in a['layers']]
        blocked=[a for a in unknown if layer in a['layers']]
        for area in local:
            ref=area['source_rule_refs'].get('COPPER')
            rule=default if ref in (None,'','default') else definitions.get(ref)
            if rule is None:
                block('COPPER','unknown regional pad connection definition',source_id=area['source_id'])
                continue
            for section,pad_type in (('sglPad','SMD'),('mulPad','Through-hole')):
                table=getattr(rule.context,section,None)
                if not table or table.isOpen is not True:continue
                rows={r.layerId:r for r in table.content};row=rows.get(layer_id,rows.get(1))
                if not row or row.connType!='DIRECT':continue
                exclusive=' && '.join(f"!{_point(a,'A','Position_')}" for a in local if a is not area) or '1'
                safe=' && '.join(f"!A.intersectsArea({quoted(a['name'])})" for a in blocked) or '1'
                condition=(f"A.Type == 'Pad' && A.Pad_Type == {quoted(pad_type)} && "
                           f"B.Type == 'Zone' && B.Name == {quoted(name)} && A.NetName == B.NetName && "
                           f"{_point(area,'A','Position_')} && ({exclusive}) && ({safe})")
                item=active.emit(rule,f'{section}.content[layerId={row.layerId}].connType',row.connType,
                                 'regional '+section+' direct connection '+area['name'],'zone_connection',{'style':'solid'},
                                 condition,layer,scope=name,
                                 evidence='3.2.149 d4.constraint + getCopperPlane/getRule default inheritance')
                item['source_pad_connection_region']={'source_id':area['source_id'],
                     'source_rule_reference':ref,'default_inherited':ref in (None,'','default'),
                     'membership':'pad center uniquely within this rectangle'}
                result['written'].append(item['name'])
    return result
