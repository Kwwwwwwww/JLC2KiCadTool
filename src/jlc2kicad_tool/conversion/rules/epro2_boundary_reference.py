"""Source-equivalent representation of one verified edge-crossing slot.

Material contours are derived, full source copper/drill references remain,
numeric constraints retain their order and values, and edits invalidate the
mapping explicitly. Unknown inputs leave both the board and plan untouched.
"""
from collections import Counter
from copy import deepcopy
import re

from sexpdata import dumps,loads

from ...kicad.kicad_document import S,nodes,one,value
from ...source.epro2 import Epro2Error
from ...source.epro2_design import uid
from .epro2_boundary_conditions import verify_conditions
from .epro2_boundary_geometry import ancestors,descendants,objects_and_groups,prepare,properties
from .epro2_boundary_native import capture,expression
from .epro2_map import quoted
from .epro2_slots import EDITOR


def _shape(n):
    result={'kind':str(n[0]),'layer':value(n,'layer'),'width':value(one(n,'stroke'),'width'),
            'stroke_type':str(value(one(n,'stroke'),'type')),'points':{}}
    for name in ('start','mid','end'):
        if one(n,name):result['points'][name]=list(one(n,name)[1:3])
    result['other']=[dumps(v) for v in n[1:] if not(isinstance(v,list) and str(v[0]) in
                    ('uuid','layer','stroke','start','mid','end'))]
    return result


def _group(g):return {'name':str(g[1]),'members':sorted(one(g,'members')[1:])}


def _selected_groups(objects,groups,roots):
    root_leaves={root:set(descendants(objects,groups,root)) for root in roots}
    leaves=set().union(*root_leaves.values())
    return {key for key in groups if key in roots or set(descendants(objects,groups,key))<=leaves}


def verify_references(board,report):
    if not report or not report.get('applied'):return
    if report.get('schema')!=1:raise Epro2Error('unknown boundary reference metadata schema')
    objects,groups=objects_and_groups(board)
    shapes=report['shape_variants'];expected_groups=report['groups']
    top_level={value(n,'uuid') for n in board if isinstance(n,list) and value(n,'uuid')}
    if not shapes.keys()<=top_level:raise Epro2Error('boundary reference moved into a footprint')
    if not shapes.keys()<=objects.keys() or not expected_groups.keys()<=groups.keys():
        raise Epro2Error('missing source/derived boundary object or group')
    for key,variants in shapes.items():
        if _shape(objects[key]) not in variants:raise Epro2Error('source reference or derived material boundary changed')
    for key,expected in expected_groups.items():
        if _group(groups[key])!=expected:raise Epro2Error('source/derived boundary association changed')
    claims=Counter(key for g in groups.values() for key in one(g,'members')[1:])
    if any(claims[key]!=count for key,count in report['parent_counts'].items()):
        raise Epro2Error('ambiguous boundary parent group')
    if sorted(value(n,'uuid') for n in board if isinstance(n,list) and value(n,'layer')=='Edge.Cuts')!=report['edge_inventory']:
        raise Epro2Error('material boundary inventory changed')


def original_source_view(board,report):
    """Validated original source paths for source-defined regional edge bands."""
    verify_references(board,report)
    if not report or not report.get('applied'):return board
    removed=report['shape_variants'].keys()|report['groups'].keys()
    result=[n for n in board if not(isinstance(n,list) and value(n,'uuid') in removed)]
    result.extend(loads(text) for text in report['original_shapes'].values())
    result.extend(loads(text) for text in report['original_groups'].values())
    return result


def _adapt(plan,board,details,cli,work,*,original_rules):
    original_objects=details['source_shapes'];original_groups=details['source_groups']
    objects,groups=objects_and_groups(board)
    selected_names={str(g[1]) for g in original_groups.values()}
    changed=[]
    for rule in plan.rules:
        condition=rule.get('condition') or ''
        if not any(f'memberOfGroup({quoted(name)})' in condition for name in selected_names):continue
        kind=rule['constraint'];before=deepcopy(rule)
        if kind=='assertion':
            if not rule.get('rect_slot_geometry_guard'):raise Epro2Error('unknown existing boundary assertion')
            rule['bounds']['expression']=rule['bounds']['expression'].replace("A.Layer == 'Edge.Cuts'","A.Layer == 'Margin'")
            rule['bounds']['expression']=re.sub(r'A.Line_Width == [-+0-9.]+mm','A.Line_Width == 0.000001mm',rule['bounds']['expression'])
        elif kind=='edge_clearance':
            rule['condition']=re.sub(r"([AB])\.Layer == 'Edge.Cuts'",
                lambda m:f"({m[1]}.Layer == 'Edge.Cuts' || {m[1]}.Layer == 'Margin')",condition)
        elif kind=='physical_hole_clearance':
            if not(rule.get('pad_edge_mapping') or rule.get('rect_slot_mapping')) or ".Layer == 'Edge.Cuts'" not in condition:
                raise Epro2Error('unverified independent drill boundary rule')
            rule['condition']=condition.replace(".Layer == 'Edge.Cuts'",".Layer == 'F.CrtYd'")
        elif kind=='disallow' and rule.get('edge_band'):pass
        else:raise Epro2Error('unverified constraint referring to source boundary')
        if before!=rule:
            changed.append(rule['name']);rule['boundary_reference']={'source_scope_preserved':True,'numeric_bounds_unchanged':kind!='assertion'}
    roles={key:'copper' for key in original_objects}
    reverse={key:key for key in original_objects}
    for key,ids in details['source_to_physical'].items():
        roles.update({child:'material' for child in ids});reverse.update({child:key for child in ids})
    for key,child in details['source_to_drill'].items():roles[child]='drill';reverse[child]=key
    old_objects={**original_objects,**original_groups}
    old_props={key:properties(shape,ancestors(old_objects,original_groups,key)) for key,shape in original_objects.items()}
    pairs=[(role,old_props[reverse[key]],properties(objects[key],ancestors(objects,groups,key))) for key,role in roles.items()]
    checked=verify_conditions(original_rules,plan.rules,pairs)
    native,normalized=capture(board,set(roles),cli,work)
    parents={key:g for g in groups.values() for key in one(g,'members')[1:]}
    guard_clauses={root:[] for root in details['root_ids']}
    roots_by_name={str(groups[key][1]):key for key in details['root_ids']}
    for number,(key,role) in enumerate(roles.items(),1):
        group_name=f'EPRO2 boundary identity {number}';group_id=uid(key,'boundary identity guard')
        if any(str(g[1]).casefold()==group_name.casefold() for g in groups.values()):raise Epro2Error('boundary guard group conflict')
        group=[S('group'),group_name,[S('uuid'),group_id],[S('members'),key]]
        members=one(parents[key],'members');members[members.index(key)]=group_id;board.append(group)
        variants=list(dict.fromkeys(expression(native[step][key]) for step in ('loaded','reopened')))
        clause=f"A.memberOfGroup({quoted(group_name)}) && (("+') || ('.join(variants)+'))'
        root=roots_by_name[details['source_roots'][reverse[key]]];guard_clauses[root].append('('+clause+')')
    template=next((r for r in plan.rules if r.get('rect_slot_geometry_guard')),None)
    if template is None:raise Epro2Error('missing verified source slot provenance for boundary guard')
    guard_names=[]
    for index,(root,clauses) in enumerate(guard_clauses.items(),1):
        rule={key:deepcopy(template[key]) for key in ('type','source_rule','source_line','source_value','layer')}
        rule.update(name=f'EPRO2 source boundary mapping validity {index}',field='source boundary / derived material identity',
                    constraint='assertion',bounds={'expression':' || '.join(clauses)},
                    condition=f'A.memberOfGroup({quoted(groups[root][1])})',status='TARGET_MAPPING_GUARD',
                    evidence='stock 10.0.6 ordered endpoints/arc center and source material difference',
                    boundary_geometry_guard={'schema':1,'root_group':str(groups[root][1]),'objects':len(clauses)})
        plan.rules.append(rule);plan.coverage.append(rule);guard_names.append(rule['name'])
    objects,groups=objects_and_groups(board)
    selected_groups=_selected_groups(objects,groups,details['root_ids'])
    variants={}
    for key in roles:
        variants[key]=[_shape(objects[key])]
        saved=_shape(normalized[key])
        if saved not in variants[key]:variants[key].append(saved)
    parent_counts=Counter(key for g in groups.values() for key in one(g,'members')[1:])
    report=dict(schema=1,applied=True,blocked=[],evidence_level='SOURCE_SEMANTICS_VERIFIED',
        implementation_evidence='stock 10.0.6 native boundary/reference and edit fixtures; full project checks separate',
        cross_project_feature_verified=False,source_slot=details['source_slot'],
        material_semantics=details['material_semantics'],removed_source_material_mm2=details['removed_material_mm2'],
        source_to_physical=details['source_to_physical'],source_to_drill=details['source_to_drill'],
        shape_variants=variants,groups={key:_group(groups[key]) for key in sorted(selected_groups)},
        parent_counts={key:parent_counts[key] for key in sorted(roles.keys()|selected_groups)},
        edge_inventory=sorted(value(n,'uuid') for n in board if isinstance(n,list) and value(n,'layer')=='Edge.Cuts'),
        original_shapes={key:dumps(n) for key,n in original_objects.items()},
        original_groups={key:dumps(n) for key,n in original_groups.items()},
        changed_conditions=changed,guard_rules=guard_names,condition_equivalence_checks=checked,
        numeric_bounds_and_order_preserved=True,
        limitations=['one straight main edge / one unrotated rectangular crossing slot / through-drilled boards',
                     'deletion of references or guard groups requires metadata readback verification'])
    verify_references(board,report)
    return report


def apply_boundary_references(plan,board,slot_report,editor_version,cli,work):
    report={'schema':1,'applied':False,'blocked':[]}
    if not slot_report or not slot_report.get('slots'):return report
    try:
        if editor_version!=EDITOR:raise Epro2Error('unverified source editor for boundary difference')
        prepared=prepare(board,slot_report['slots'])
        if prepared is None:return report
        candidate,details=prepared;planned=deepcopy(plan)
        # The transaction already owns a deep copy. Keep the caller's
        # unchanged rows as the baseline for the equivalence check.
        report=_adapt(planned,candidate,details,cli,work,original_rules=plan.rules)
    except (Epro2Error,KeyError,TypeError,ValueError,IndexError) as error:
        return {'schema':1,'applied':False,'blocked':[str(error)]}
    board[:]=candidate;plan.rules=planned.rules;plan.coverage=planned.coverage
    return report
