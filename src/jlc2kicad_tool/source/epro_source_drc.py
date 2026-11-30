"""Source DRC records are evidence for findings rather than configuration."""
from hashlib import sha256
import json


NETLIST_CONDITIONS = {
    'component_present_only_in_source_schematic',
    'component_present_only_in_source_pcb',
    'extra_source_pcb_instance_for_one_schematic_identity',
    'source_symbol_and_footprint_use_incompatible_pin_numbers',
}
NETLIST_TYPES = {'missing_footprint', 'extra_footprint', 'source_footprint_association'}


def source_drc_evidence(source):
    path=source.parent/'源DRC'/'source_drc.json'
    result={'path':str(path),'status':'unavailable','jlc_items':[]}
    if not path.is_file():
        return result
    try:
        registry=json.loads(path.read_text(encoding='utf-8-sig'))
        if registry['schema']!='jlc2kicad-source-drc/v1':
            raise ValueError('unrecognized_source_drc_schema')
        entries=[r for r in registry['projects'] if r['epro_filename']==source.name]
        if len(entries)!=1:
            raise ValueError('source_drc_entry_absent_or_ambiguous')
        record,=entries
        if not isinstance(record['jlc_items'],list):
            raise ValueError('invalid_source_drc_findings')
        # Verify evidence lineage from the intake record. No classification
        # or conversion behavior is selected by a predefined source hash.
        if sha256(source.read_bytes()).hexdigest()!=record['epro_sha256']:
            raise ValueError('source_drc_evidence_is_for_different_archive_bytes')
        if record['all_checks_enabled'] is not True or record['repoured_before_drc'] is not False:
            raise ValueError('source_drc_check_conditions_differ')
        return {**record,'path':str(path),'status':'verified'}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {**result,'status':'unverified','reason':str(exc)}


def match_source_item(source, violation, condition):
    if source.get('status')!='verified':
        return None
    kind=violation.get('type')
    if kind in NETLIST_TYPES and condition in NETLIST_CONDITIONS:
        def matches(item):
            return (item.get('type')=='网表错误' and item.get('rule')=='导入更新'
                    and {item.get('obj1'),item.get('obj2')}=={'原理图网表','PCB网表'})
    else:
        def matches(item):
            # A non-aggregate manufacturing match requires the same check,
            # both exact object descriptions, and the same explicit layer.
            observed={obj.get('description') for obj in violation.get('items',[])}
            return (item.get('type')==kind and len(observed)==2 and None not in observed
                    and observed=={item.get('obj1'),item.get('obj2')}
                    and bool(item.get('layer')) and item['layer']==violation.get('layer'))
    items=[item for item in source['jlc_items'] if isinstance(item,dict) and matches(item)]
    if len(items)==1:
        return {'registry':source['path'],'project':source['project'],'item':items[0],'evidence':source['evidence']}
    return None
