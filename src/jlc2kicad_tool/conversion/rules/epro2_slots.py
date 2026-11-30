"""Explicit source Slot Region clearances, separate from drill and board outline.

The verified 3.2.149 SOLID FILL loader calls multilayer fills Slot Region.
Initially support circular machining contours versus straight tracks and SMD
pads, with non-overlapping rectangular regional scopes. No drilled-object
subsumption, composite-slot membership, or custom-pour priority is guessed.
"""
from math import isfinite
from ...kicad.kicad_document import nodes,one,value,S
from ...source.epro2_design import uid
from .epro2_map import both,rowscope,quoted,ROW_TYPES,LINE_GROUP
from .epro2_region_scope import LINE_SCOPE,LINEAR_FILL_SCOPE,membership,rectangle,_overlap,straight_via_distance_window

EDITOR = "3.2.149.88089769"
SLOT_SCOPE = "EPRO2 source circular slot contours"


def circle_region(record, area):
    path = record.data.get('path', []) if record else []
    target = area.get('source_circle_mm', [])
    return (len(path) == 1 and len(path[0]) == 4 and path[0][0] == 'CIRCLE'
            and len(target) == 3
            and all(type(v) in (int, float) and isfinite(v) for v in [*path[0][1:], *target])
            and path[0][3] > 0 and target[2] > 0)


def circle_point(area, x, y):
    cx, cy, radius = area['source_circle_mm']
    dx, dy = f'(({x}) - {cx:.6f}mm)', f'(({y}) - {cy:.6f}mm)'
    return f'({dx} * {dx} + {dy} * {dy} <= {radius:.6f}mm * {radius:.6f}mm)'


def circle_in_area(area, side, group=SLOT_SCOPE):
    if 'source_circle_mm' in area:
        checks = [circle_point(area, f'{side}.Center_X{dx}', f'{side}.Center_Y{dy}')
                  for dx, dy in (('', ''), (f' - {side}.Radius', ''),
                                 (f' + {side}.Radius', ''), ('', f' - {side}.Radius'),
                                 ('', f' + {side}.Radius'))]
        return (f"({side}.Type == 'Graphic' && {side}.Shape == 'Circle' && "
                f"{side}.memberOfGroup({quoted(group)}) && {' && '.join(checks)})")
    x0,y0,x1,y1=area["bounds_mm"]
    return (f"({side}.Type == 'Graphic' && {side}.Shape == 'Circle' && "
            f"{side}.memberOfGroup({quoted(group)}) && "
            f"{side}.Center_X - {side}.Radius >= {x0:.6f}mm && "
            f"{side}.Center_X + {side}.Radius <= {x1:.6f}mm && "
            f"{side}.Center_Y - {side}.Radius >= {y0:.6f}mm && "
            f"{side}.Center_Y + {side}.Radius <= {y1:.6f}mm)")


def copper_in_area(area, side):
    if 'source_circle_mm' not in area:
        return membership(area, side)
    start = circle_point(area, f'{side}.Start_X', f'{side}.Start_Y')
    end = circle_point(area, f'{side}.End_X', f'{side}.End_Y')
    pad = circle_point(area, f'{side}.Position_X', f'{side}.Position_Y')
    return (f"(({side}.Type == 'Track' && {side}.memberOfGroup({quoted(LINE_SCOPE)}) && {start} && {end})"
            f" || ({side}.Type == 'Pad' && {side}.Pad_Type == 'SMD' && {pad}))")


def slot_regions(document, model, areas, default, report):
    source_regions={r.identifier:r for r in document.records if r.kind=='REGION'}
    selected={s.target for s in model.selectors if s.target_type=='REGION'}
    if selected!={a['source_id'] for a in areas}:
        report['blocked'].append('unresolved source region geometry')
        return None
    by_name={r.name:r for r in model.rules if r.kind=='SAFE'}
    regions=[];rejected=[]
    for area in areas:
        # A COPPER-only region returns no SAFE candidate in getConstraintRule;
        # it must not contribute the default SAFE against the other object.
        if 'SAFE' not in area['source_rule_refs']:
            continue
        ref=area['source_rule_refs']['SAFE']
        rule=default if ref in (None,'','default') else by_name.get(ref)
        if (not (rectangle(source_regions.get(area['source_id']))
                 or circle_region(source_regions.get(area['source_id']),area))
                or any(other is not area and _overlap(area,other) for other in areas)
                or not rule or rule.context.isForAll!='ALL' or not rule.context.safeSpacing[0].isOpen):
            rejected.append(area)
            report['blocked'].append(f"unverified circular slot membership in source region {area['source_id']}")
        else:regions.append((area,rule,rule.context.safeSpacing[0]))
    return regions,rejected


def apply_slot_clearances(plan, board, document, model, members, areas, editor_version):
    report={"written":[],"blocked":[],"members":len(members),"evidence_level":"SOURCE_SEMANTICS_VERIFIED"}
    if not members:
        return report
    def block(reason):
        report["blocked"].append(reason)
        return report
    if editor_version != EDITOR:
        return block("unverified source editor for Slot Region classification")
    default=next((r for r in model.rules if r.kind=="SAFE" and r.default),None)
    if (not default or default.context.isForAll!="ALL" or not default.context.safeSpacing[0].isOpen
            or any("SAFE" in s.ruleKeyValue and s.target_type not in ("POUR","REGION") for s in model.selectors)):
        return block("unresolved ordinary SAFE selector or layer table")
    resolved=slot_regions(document,model,areas,default,report)
    if resolved is None:return report
    regions,rejected=resolved
    parents=[board,*nodes(board,"footprint")]
    shapes=[n for parent in parents for kind in ("gr_circle","fp_circle")
            for n in nodes(parent,kind) if value(n,"uuid") in members and value(n,"layer")=="Edge.Cuts"]
    if len(set(members))!=len(members) or {value(n,"uuid") for n in shapes}!=set(members):
        return block("source slot identities do not resolve to unique circular Edge.Cuts shapes")
    group_ids={str(m) for p in parents for g in nodes(p,"group") for m in (one(g,"members") or [])[1:]}
    pending_groups=[]
    for parent in parents:
        local={value(n,"uuid") for kind in ("gr_circle","fp_circle") for n in nodes(parent,kind)}&set(members)
        claimed=set()
        for group in nodes(parent,"group"):
            ids=set((one(group,"members") or [])[1:])
            if group[1]==SLOT_SCOPE:
                if not ids or not ids<=local:
                    return block("source slot group contains non-slot objects or crosses object containers")
                claimed|=ids
            elif ids&local:
                return block("source slot group conflicts with an existing editor group")
        if (local-claimed)&group_ids:
            return block("source slot identities belong to a group in a different object container")
        if local-claimed:
            name_id=value(parent,"uuid",document.uuid) if parent is not board else document.uuid
            pending_groups.append((parent,[S("group"),SLOT_SCOPE,[S("uuid"),uid(name_id,"RULE_SCOPE",SLOT_SCOPE)],
                                           [S("members"),*sorted(local-claimed)]]))
    # The source type group permits dynamic coordinate checks under movement.
    # Newly created, unclassified tracks retain the native fallback.
    new_line_group=None
    if not any(g[1]==LINE_SCOPE for g in nodes(board,"group")):
        known={uid(document.uuid,"LINE",r.identifier) for r in document.records if r.kind=="LINE"}
        lines=sorted(value(n,"uuid") for n in nodes(board,"segment") if value(n,"uuid") in known)
        if set(lines)&group_ids:
            return block("source straight tracks already belong to another editor group")
        new_line_group=[S("group"),LINE_SCOPE,[S("uuid"),uid(document.uuid,"RULE_SCOPE",LINE_SCOPE)],[S("members"),*lines]]
    def slot(side):
        return f"({side}.Type == 'Graphic' && {side}.Shape == 'Circle' && {side}.memberOfGroup({quoted(SLOT_SCOPE)}))"
    has_linear_fills=any(g[1]==LINEAR_FILL_SCOPE for g in nodes(board,'group'))
    has_line_graphics=any(g[1]==LINE_GROUP for g in nodes(board,'group'))
    copper_layers=[row[1] for row in one(board,'layers')[1:] if str(row[1]).endswith('.Cu')]
    opposites=[0,1,3]+([6] if has_linear_fills else [])+([9] if has_line_graphics else [])
    for opposite in opposites:
        cell_i,cell_j=max(8,opposite),min(8,opposite)
        limit=lambda row:row.content[cell_i][cell_j]
        def copper(side):
            if opposite==9:
                layer=' || '.join(f"{side}.Layer == {quoted(name)}" for name in copper_layers) or '0'
                return f"({rowscope(9,side)} && {side}.Shape == 'Circle' && ({layer}))"
            if opposite==6:
                return (f"({side}.Type == 'Graphic' && {side}.memberOfGroup({quoted(LINEAR_FILL_SCOPE)})"
                        f" && {side}.Shape == 'Polygon' && {side}.Line_Width == 0mm)")
            base=rowscope(opposite,side)
            return f"({base} && {side}.memberOfGroup({quoted(LINE_SCOPE)}))" if opposite==0 else base
        local=[(a,r,row) for a,r,row in regions if opposite!=6 or 'source_circle_mm' not in a]
        excluded=[*rejected,*[a for a,_,_ in regions if opposite==6 and 'source_circle_mm' in a]]
        def inside(area,side):
            c=(f"({copper(side)} && {side}.enclosedByArea({quoted(area['name'])}))" if opposite==6
               else circle_in_area(area,side,LINE_GROUP) if opposite==9 else copper_in_area(area,side))
            return f"({circle_in_area(area,side)} || {c})"
        def pair_in_area(area):
            layer_guard = '1' if area['source_layer_id'] == 12 else (
                f"(({copper('A')} && A.Layer == {quoted(area['layers'][0])}) || "
                f"({copper('B')} && B.Layer == {quoted(area['layers'][0])}))")
            return f"(({inside(area,'A')} || {inside(area,'B')}) && {layer_guard})"
        known=" || ".join(pair_in_area(a) for a,_,_ in local) or "0"
        unknown=" && ".join(f"!{side}.intersectsArea({quoted(a['name'])})" for a in excluded for side in ('A','B')) or '1'
        guard=f"({both(slot,copper)}) && ({unknown})"
        choices=[(None,default,default.context.safeSpacing[0],f"!({known})")]
        choices += [(a,r,row,pair_in_area(a)) for a,r,row in sorted(local,key=lambda x:(limit(x[2]),x[0]["name"]))]
        if any(straight_via_distance_window(limit(row)) is None for _,_,row,_ in choices):
            report["blocked"].append(f"nonpositive or unsupported rounded Slot Region limit for [{cell_i},{cell_j}]")
            continue
        for area,rule,row,condition in choices:
            source=limit(row);window=straight_via_distance_window(source)
            item=plan.emit(rule,f"safeSpacing[layerId={row.layerId}].content[{cell_i}][{cell_j}]",source,
                           f"slot to copper [{cell_i},{cell_j}]","edge_clearance",{"min":window["native_min_mm"]},
                           f"({guard}) && ({condition})",scope=area["name"] if area else "source default",
                           evidence="3.2.149 SOLID FILL loader / Slot Region SAFE row 8 / gE.isInConstraint / checkIsDRCError")
            item.update(cell=[cell_i,cell_j],source_mil=source,source_types=['Slot region',ROW_TYPES[opposite]],
                        source_scope=area["name"] if area else "source default",source_distance_comparison=window,
                        slot_region={"group":SLOT_SCOPE,"membership":"circle cardinal extrema / straight-track endpoints / SMD pad center / linear fill containment"})
            report["written"].append(item["name"])
    if report["written"]:
        if new_line_group:board.append(new_line_group)
        for parent,group in pending_groups:parent.append(group)
    report["unsupported"]="drilled copper, curved fills, fills near circular regions, pours, noncircular slots, overlapping/unknown source scopes"
    return report
