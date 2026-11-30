"""Verified normal-via identities shared by source machining-clearance maps."""
from collections import Counter

from ..pcb.epro2_geometry import mil
from ..pcb.epro2_via_lands import fixed_partial_padstack
from ...kicad.kicad_document import S,nodes,one,value
from ...source.epro2_design import uid
from .epro2_map import layer_map

VIA_SCOPE='EPRO2 source concentric normal vias'


def normal_via_scope(board,document,land_policy,*,allow_existing=False):
    targets=nodes(board,'via');counts=Counter(value(v,'uuid') for v in targets)
    vias={value(v,'uuid'):v for v in targets if counts[value(v,'uuid')]==1}
    source_counts=Counter(r.identifier for r in document.records if r.kind=='VIA')
    groups=nodes(board,'group')
    roots=[g for g in groups if str(g[1]).casefold()==VIA_SCOPE.casefold()]
    if roots and (not allow_existing or len(roots)!=1):
        return {},None,['normal via scope group already exists']
    enabled=layer_map(document,board);inner=[i for i in enabled if i not in (1,2)]
    valid={};reasons=Counter()
    for source in document.records:
        if source.kind!='VIA' or source.data.get('viaType')!='NORMAL':continue
        data=source.data;key=uid(document.uuid,'VIA',source.identifier);target=vias.get(key)
        try:
            if source_counts[source.identifier]!=1:raise ValueError('ambiguous source via identity')
            if target is None:raise ValueError('source via has no unique native target')
            outer=round(mil(data['viaDiameter'])*1e6);hole=round(mil(data['holeDiameter'])*1e6)
            if not 0<hole<=outer:raise ValueError('via diameters are not positive ordered lengths')
            if data.get('groupId'):raise ValueError('source via belongs to an unresolved source group')
            if (round(float(value(target,'size'))*1e6)!=outer or round(float(value(target,'drill'))*1e6)!=hole
                    or one(target,'layers')[1:]!=['F.Cu','B.Cu'] or any(str(x) in ('blind','micro') for x in target[1:])):
                raise ValueError('native via dimensions or type differ from source')
            padstack=one(target,'padstack');end_only=str(value(target,'start_end_only',''))=='yes'
            if data.get('unusedInnerLayers'):
                all_hidden=(set(data['unusedInnerLayers'])==set(inner) and end_only and padstack is None)
                if not all_hidden and (not land_policy.get('enabled') or padstack!=fixed_partial_padstack(data,inner,land_policy)[0]):
                    raise ValueError('native partial via padstack differs from verified fixed-land representation')
            elif padstack is not None or end_only:raise ValueError('unexpected native via padstack')
            valid[key]=(outer,hole)
        except (KeyError,TypeError,ValueError,IndexError) as error:reasons[str(error)]+=1
    allowed={g['name'] for g in land_policy.get('pair_rule_adapter',{}).get('groups',[])}
    claimed={str(m) for g in groups for m in (one(g,'members') or [])[1:]}
    if roots:
        root=roots[0];children={value(g,'uuid'):g for g in groups if g[1] in allowed}
        members=list((one(root,'members') or [])[1:]);leaves=[];owned={id(root)}
        if value(root,'uuid') in claimed:return {},None,['existing normal via group is unexpectedly nested']
        for member in members:
            if member in children:
                child=children[member];owned.add(id(child));leaves.extend((one(child,'members') or [])[1:])
            else:leaves.append(member)
        if (len(leaves)!=len(set(leaves)) or not leaves or not set(leaves)<=valid.keys()
                or any(set((one(g,'members') or [])[1:])&set(leaves) for g in groups if id(g) not in owned)):
            return {},None,['existing normal via group no longer matches verified source vias']
        return {k:valid[k] for k in leaves},None,[f'{reason}: {count}' for reason,count in sorted(reasons.items())]
    children={};excluded=set()
    for group in groups:
        members=set((one(group,'members') or [])[1:]);touch=members&valid.keys()
        if not touch:continue
        if group[1] in allowed and members<=valid.keys() and value(group,'uuid') not in claimed:
            children[value(group,'uuid')]=members
        else:excluded|=touch
    if excluded:
        reasons['native source via belongs to a conflicting or mixed group']+=len(excluded)
        for key in excluded:valid.pop(key,None)
    children={key:members for key,members in children.items() if members<=valid.keys()}
    nested=set().union(*children.values()) if children else set()
    group=[S('group'),VIA_SCOPE,[S('uuid'),uid(document.uuid,'RULE_SCOPE',VIA_SCOPE)],
           [S('members'),*sorted(set(valid)-nested),*sorted(children)]] if valid else None
    return valid,group,[f'{reason}: {count}' for reason,count in sorted(reasons.items())]
