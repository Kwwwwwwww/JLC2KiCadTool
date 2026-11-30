"""Keep source PTH copper and drill edge limits as independent native checks."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
from math import isfinite

from ..pcb.epro2_geometry import mil
from ...kicad.kicad_document import S,nodes,one,value
from ...source.epro2_design import uid
from .epro2_map import both,quoted,rowscope,ROW_TYPES
from .epro2_outline_clearance import OUTLINE_GROUP
from .epro2_region_scope import _point,straight_via_distance_window
from .epro2_slots import EDITOR,SLOT_SCOPE,circle_in_area,circle_point,slot_regions

PAD_SCOPE='EPRO2 source concentric PTH pads'


def native_edge_stroke_nm(shape):
    """10.0.6 unfilled line/arc/rect loader and physical clearance geometry."""
    if str(shape[0]) not in ('gr_line','gr_arc','gr_rect','fp_line','fp_arc','fp_rect'):return None
    width=value(one(shape,'stroke'),'width')
    if type(width) not in (int,float) or not isfinite(width) or width<0:return None
    if width==0 and str(value(shape,'fill')) not in ('yes','solid'):width=.1
    return round(width*1e6)


def edge_window(source_value):
    if type(source_value) in (int,float) and source_value==0:
        return {'source_cutoff_nm':0,'native_min_nm':0,'nominal_source_mil':0,
                'comparison':'source rounded distance < 0; no positive inside-board clearance floor'}
    return straight_via_distance_window(source_value)


def source_pad_records(document,instances):
    for inst,footprint in instances.values():
        identity=uid(inst.row.identifier,'board-footprint',document.uuid)
        for row in footprint.records:
            if row.kind=='PAD':yield uid(identity,row.identifier),row
    for row in document.records:
        if row.kind=='PAD':
            identity=uid(document.uuid,'standalone pad',row.identifier)
            yield uid(identity,'pad'),row


def matching_concentric_pad(source,target):
    d=source.data
    if (d.get('layerId')!=12 or d.get('plated') is not True
            or d.get('padType') not in ('NORMAL','TEST') or d.get('groupId')
            or d.get('specialPad') or d.get('unusedInnerLayers')
            or d.get('padOffsetX',0)!=0 or d.get('padOffsetY',0)!=0):
        return False
    if (str(target[2])!='thru_hole' or one(target,'padstack')
            or '*.Cu' not in (one(target,'layers') or [])):
        return False
    try:
        shape=d['defaultPad'];hole=d['hole'];angle=d.get('relativeAngle',0)%180
        if angle not in (0,90) or shape['padType'] not in ('RECT','OVAL','ELLIPSE'):
            return False
        sizes=[mil(shape['width']),mil(shape['height'])]
        holes=[mil(hole['width']),mil(hole['height'])]
        if angle==90:holes.reverse()
        expected=('roundrect' if shape.get('radius') else 'rect') if shape['padType']=='RECT' else (
            'circle' if shape['padType']=='ELLIPSE' and sizes[0]==sizes[1] else 'oval')
        drill=one(target,'drill')
        if not drill or one(drill,'offset') or one(drill,'top_post_machining') or one(drill,'bottom_post_machining'):
            return False
        actual=list(drill[2:4]) if str(drill[1])=='oval' else [drill[1],drill[1]]
        return (min(sizes+holes)>0 and str(target[3])==expected
                and list(one(target,'size')[1:3])==sizes and actual==holes
                and ((hole['holeType']=='SLOT')==(str(drill[1])=='oval'))
                and hole['holeType'] in ('ROUND','SLOT')
                and (d['padType']=='TEST')==(str(value(target,'property'))=='pad_prop_testpoint'))
    except (KeyError,TypeError,ValueError,IndexError):
        return False


def apply_pad_edge_clearances(plan,board,document,model,instances,areas,editor_version):
    report={'written':[],'blocked':[],'source_pads':0,
            'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'3.2.149 separate SAFE copper/drill fields and checkOutlinePad; original KiCad independent physical_hole_clearance',
            'limits':'concentric source PTH pads; resolved non-overlapping source regions; circle slots and unchanged main outline',
            'editor_note':'physical_hole_clearance has no dedicated numeric panel in KiCad 10.0.6; retained in Custom'}
    if editor_version!=EDITOR:return report
    parents=[board,*nodes(board,'footprint')]
    groups={str(g[1]) for p in parents for g in nodes(p,'group')}
    edges=[(name,index) for name,index in ((SLOT_SCOPE,8),(OUTLINE_GROUP,11)) if name in groups]
    if not edges:return report
    default=next((r for r in model.rules if r.kind=='SAFE' and r.default),None)
    if (not default or default.context.isForAll!='ALL' or not default.context.safeSpacing[0].isOpen
            or any('SAFE' in s.ruleKeyValue and s.target_type not in ('REGION','POUR') for s in model.selectors)):
        report['blocked'].append('unverified PTH edge SAFE selector or layer table');return report
    resolved=slot_regions(document,model,areas,default,report)
    if resolved is None:return report
    regions,rejected=resolved
    source_rows=list(source_pad_records(document,instances))
    source_counts=Counter(key for key,_ in source_rows)
    source={key:row for key,row in source_rows if source_counts[key]==1}
    target_counts=Counter(value(pad,'uuid') for fp in nodes(board,'footprint') for pad in nodes(fp,'pad'))
    valid={};reasons=Counter();pending=[]
    claimed={str(m) for p in parents for g in nodes(p,'group') for m in (one(g,'members') or [])[1:]}
    for parent in nodes(board,'footprint'):
        if any(str(g[1]).casefold()==PAD_SCOPE.casefold() for g in nodes(parent,'group')):
            report['blocked'].append('source PTH scope group already exists');return report
        local=[]
        for pad in nodes(parent,'pad'):
            if str(pad[2])!='thru_hole':continue
            key=value(pad,'uuid');row=source.get(key)
            if row is None or target_counts[key]!=1 or not matching_concentric_pad(row,pad):
                reasons['PTH source/target geometry, offsets, layers or type not verified']+=1;continue
            if key in claimed:
                reasons['PTH belongs to a conflicting editor group']+=1;continue
            valid[key]=4 if row.data['padType']=='TEST' else 2;local.append(key)
        if local:
            pending.append((parent,[S('group'),PAD_SCOPE,
                [S('uuid'),uid(value(parent,'uuid'),'RULE_SCOPE',PAD_SCOPE)],[S('members'),*sorted(local)]]))
    report['blocked'].extend(f'{reason}: {count}' for reason,count in sorted(reasons.items()))
    if not valid:return report
    choices=[(None,default,default.context.safeSpacing[0]),*regions]
    for edge_group,edge_index in edges:
        group_members={str(m) for p in parents for g in nodes(p,'group') if g[1]==edge_group
                       for m in (one(g,'members') or [])[1:]}
        stroke_shapes={}
        if edge_index==11:
            for parent in parents:
                for kind,shape_name in (('gr_line','Segment'),('gr_arc','Arc'),('gr_rect','Rectangle')):
                    for shape in nodes(parent,kind):
                        if value(shape,'uuid') not in group_members:continue
                        stroke_nm=native_edge_stroke_nm(shape)
                        if stroke_nm is not None:stroke_shapes.setdefault(stroke_nm,set()).add(shape_name)
        # The entire source main outline is already proved outside every
        # region. One retained segment touching an unrelated region must not
        # suppress a valid PTH rule elsewhere along that outline.
        unknown=' && '.join(
            f"({side}.Type != 'Pad' || !{side}.intersectsArea({quoted(a['name'])}))" if edge_index==11
            else f"!{side}.intersectsArea({quoted(a['name'])})"
            for a in rejected for side in ('A','B')) or '1'
        def edge(side):
            shape=f" && {side}.Shape == 'Circle'" if edge_index==8 else ''
            return f"({side}.Type == 'Graphic' && {side}.Layer == 'Edge.Cuts'{shape} && {side}.memberOfGroup({quoted(edge_group)}))"
        def inside(area,side):
            point=(circle_point(area,f'{side}.Position_X',f'{side}.Position_Y') if 'source_circle_mm' in area
                   else _point(area,side,'Position_'))
            pad=f"({side}.Type == 'Pad' && {side}.Pad_Type == 'Through-hole' && {point})"
            # outline_group() proved the original whole board outline is not
            # contained in a source region. Circular slots use source extrema.
            return f'({pad} || {circle_in_area(area,side)})' if edge_index==8 else pad
        def pair_in(area):return f"({inside(area,'A')} || {inside(area,'B')})"
        known=' || '.join(pair_in(a) for a,_,_ in regions) or '0'
        for opposite in sorted(set(valid.values())):
            def pad(side):return f"({rowscope(opposite,side)} && {side}.memberOfGroup({quoted(PAD_SCOPE)}))"
            guard=f'({both(edge,pad)}) && ({unknown})'
            cells=((edge_index,opposite),(12,edge_index))
            if any(edge_window(row.content[i][j]) is None for _,_,row in choices for i,j in cells):
                report['blocked'].append(f'unverified PTH copper/drill edge limit pair {cells}');continue
            # A compiled generic band is a different native constraint kind;
            # later edge_clearance rules cannot override it. Keep that fallback
            # only for PTH scopes not covered by this independent mapping.
            unknown_pad=' && '.join(f"!A.intersectsArea({quoted(a['name'])})" for a in rejected) or '1'
            covered_pad=f'({pad("A")}) && ({unknown_pad})'
            if edge_index==11:
                for old in plan.rules:
                    if (old.get('edge_band') and old.get('main_outline') and old.get('cell')==[11,opposite]
                            and old['constraint']=='disallow' and old.get('bounds')=={'style':'pad'}):
                        old['condition']+=f' && !({covered_pad})'
                        old['superseded_verified_pth_scope']=covered_pad
            for constraint,cell in (('edge_clearance',(edge_index,opposite)),
                                    ('physical_hole_clearance',(12,edge_index))):
                def limit(row):return row.content[cell[0]][cell[1]]
                ordered=[choices[0],*sorted(choices[1:],key=lambda c:(limit(c[2]),c[0]['name']))]
                for area,rule,row in ordered:
                    source_value=limit(row);window=edge_window(source_value)
                    native=window['native_min_nm'] if constraint=='edge_clearance' else window['source_cutoff_nm']
                    membership=pair_in(area) if area else f'!({known})'
                    item=plan.emit(rule,f'safeSpacing[layerId={row.layerId}].content[{cell[0]}][{cell[1]}]',source_value,
                        f'PTH {opposite} edge {edge_index} {constraint}','edge_clearance' if constraint=='edge_clearance' else constraint,
                        {'min':str(Decimal(native).scaleb(-6))},f'({guard}) && ({membership})',
                        scope=area['name'] if area else 'source default',evidence=report['basis'])
                    item.update(cell=list(cell),source_mil=source_value,
                        source_types=[ROW_TYPES[edge_index],ROW_TYPES[opposite] if constraint=='edge_clearance' else 'Drill'],
                        source_scope=area['name'] if area else 'source default',
                        pad_edge_mapping={'pad_group':PAD_SCOPE,'edge_group':edge_group,'source_cell':list(cell),
                            'independent_drill_check':constraint=='physical_hole_clearance','source_comparison':window,
                            'native_min_nm':native,'native_epsilon_nm':500 if constraint=='edge_clearance' else 0,
                            'scope_membership':'source PTH center; circular-slot axis extrema; source region layer applies to multilayer objects'})
                    if edge_index==11 and constraint=='edge_clearance' and area is not None:
                        item['pad_edge_mapping']['band_candidate']={'source_area':area['name'],
                            'pad_condition':f'({covered_pad}) && ({inside(area,"A")})'}
                    report['written'].append(item['name'])
                    if constraint=='physical_hole_clearance' and native>0:
                        for stroke_nm,shape_names in sorted(stroke_shapes.items()):
                            adjusted=native-stroke_nm//2
                            if adjusted<=0:
                                report['blocked'].append('positive main-outline drill limit cannot be represented after stroke compensation')
                                continue
                            def style(side):
                                shapes=' || '.join(f'{side}.Shape == {quoted(name)}' for name in sorted(shape_names))
                                return f"({side}.Type == 'Graphic' && ({shapes}) && {side}.Line_Width == {stroke_nm/1e6:.6f}mm)"
                            corrected=deepcopy(item)
                            corrected['name']+=f' native stroke {stroke_nm}'
                            corrected['bounds']['min']=str(Decimal(adjusted).scaleb(-6))
                            corrected['condition']+=f" && ({style('A')} || {style('B')})"
                            corrected['pad_edge_mapping'].update(native_min_nm=adjusted,native_stroke_compensation_nm=stroke_nm//2,
                                native_loaded_stroke_nm=stroke_nm,target_rounding_bound_nm=1,
                                fallback='original conservative constraint retained for unknown edited stroke')
                            plan.rules.append(corrected);plan.coverage.append(corrected)
                            report['written'].append(corrected['name'])
    if report['written']:
        for parent,group in pending:parent.append(group)
        report['source_pads']=len(valid)
    return report
