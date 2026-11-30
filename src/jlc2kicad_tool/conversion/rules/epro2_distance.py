"""Invert the witnessed different-net source copper DRC comparison.

Source 3.2.149 iu.checkIsDRCError rounds distance and clearance to two
decimals in ten-mil units, then compares strictly. These rules do not select
POUR zones, so their nominal generation clearances remain unchanged.
"""
from .epro2_map import mm
from .epro2_region_scope import straight_via_distance_window

EDITOR = '3.2.149.88089769'


def apply_copper_distance_comparison(plan, editor_version):
    result={'enabled':editor_version==EDITOR,'source_editor_version':editor_version,
            'step_mil':.1,'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'3.2.149 iu.checkIsDRCError + nt + ten-mil source decoder; KiCad 10.0.6 copper sub_e',
            'written':[],'blocked':[],'excluded':'POUR, slot, graphic/text, board edges, holes, differential routing gap and skew'}
    if not result['enabled']:return result
    for item in plan.rules:
        cell=item.get('cell')
        ordinary = (item.get('type')=='SAFE' and isinstance(cell,list) and len(cell)==2
                    and all(type(i) is int and 0<=i<=6 for i in cell))
        differential = (item.get('type')=='DIFFER_ENTAIL'
                        and 'source_differential_gap_mil' in item)
        if item.get('constraint')!='clearance' or not (ordinary or differential):
            continue
        source=item.get('source_differential_gap_mil') if differential else item.get('source_mil')
        if source==0:continue
        if item.get('source_distance_comparison'):continue
        window=straight_via_distance_window(source)
        if window is None or item.get('bounds')!={'min':str(mm(source))}:
            result['blocked'].append({'rule':item['name'],'reason':'unverified source limit or already modified constraint'})
            continue
        original=item['bounds']['min']
        item['bounds']['min']=window['native_min_mm']
        item['source_distance_comparison']={**window,'nominal_target_min_mm':original,
            'scope':('resolved differential track pair copper clearance' if differential else
                     'mapped ordinary copper matrix cells 0..6; different-net DRC only')}
        result['written'].append(item['name'])
    return result
