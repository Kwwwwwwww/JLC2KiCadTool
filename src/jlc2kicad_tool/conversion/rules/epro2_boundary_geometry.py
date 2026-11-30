"""Restricted material difference and retained source-boundary identities."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import math

from shapely import LineString,MultiLineString,Polygon,line_merge

from ...kicad.kicad_document import S,nodes,one,set_value,value
from ...source.epro2 import Epro2Error
from ...source.epro2_design import uid
from .epro2_edge_band import _outline
from .epro2_outline_clearance import OUTLINE_GROUP
from .epro2_pad_edges import native_edge_stroke_nm


def objects_and_groups(board):
    def walk(n):
        if not isinstance(n,list):return
        if value(n,'uuid'):yield n
        for child in n:
            if isinstance(child,list):yield from walk(child)
    entries=list(walk(board))
    counts=Counter(value(n,'uuid') for n in entries)
    if any(n!=1 for n in counts.values()):raise Epro2Error('duplicate boundary input identity')
    objects={value(n,'uuid'):n for n in entries}
    # Footprint-internal groups may legitimately repeat library-local names.
    # Boundary groups are board-level; their leaves can include pad UUIDs.
    groups={value(n,'uuid'):n for n in nodes(board,'group')}
    names=[str(g[1]).casefold() for g in groups.values()]
    if len(names)!=len(set(names)):raise Epro2Error('duplicate boundary group name')
    return objects,groups


def descendants(objects,groups,key,trail=()):
    if key not in objects:raise Epro2Error('missing boundary group member')
    if key not in groups:return [key]
    if key in trail:raise Epro2Error('cyclic boundary grouping')
    members=one(groups[key],'members')
    if not members or len(members)<2:raise Epro2Error('empty boundary group')
    leaves=[leaf for child in members[1:] for leaf in descendants(objects,groups,child,(*trail,key))]
    if len(leaves)!=len(set(leaves)):raise Epro2Error('ambiguous boundary membership')
    return leaves


def ancestors(objects,groups,key):
    return {str(g[1]) for identity,g in groups.items() if key in descendants(objects,groups,identity)}


def properties(shape,groups):
    width=native_edge_stroke_nm(shape)
    if width is None:raise Epro2Error('unverified boundary stroke')
    return dict(Type='Graphic',Layer=value(shape,'layer'),Shape={'gr_line':'Segment','gr_arc':'Arc'}[str(shape[0])],
                Line_Width=Decimal(width).scaleb(-6),groups=groups)


def _line(shape):
    if str(shape[0])!='gr_line':raise Epro2Error('unsupported crossing boundary primitive')
    return LineString([one(shape,'start')[1:3],one(shape,'end')[1:3]])


def _parts(geometry):
    if geometry.is_empty:return []
    if geometry.geom_type=='LineString':return [geometry]
    if geometry.geom_type=='MultiLineString':return list(geometry.geoms)
    raise Epro2Error('point or ambiguous intersection in boundary difference')


def prepare(board,slots):
    """Return a mutated *copy* and provenance, or None for no crossing.

    slots must come from the verified rectangular-slot mapper. This helper
    independently checks target geometry, group identity and the clipping
    preconditions; no board/project identity selects a branch.
    """
    if not slots:return None
    objects,groups=objects_and_groups(board)
    roots={str(g[1]):key for key,g in groups.items()}
    if OUTLINE_GROUP not in roots:raise Epro2Error('missing source main boundary')
    outer,curves,_=_outline(board)
    main_ids=descendants(objects,groups,roots[OUTLINE_GROUP])
    if any(str(objects[key][0]) not in ('gr_line','gr_arc') for key in main_ids):
        raise Epro2Error('unsupported source main boundary')
    candidates=[]
    for slot in slots:
        if slot['group'] not in roots:raise Epro2Error('missing rectangular slot group')
        keys=descendants(objects,groups,roots[slot['group']])
        if set(keys)!=set(slot['edge_ids']) or len(keys)!=4:raise Epro2Error('rectangular slot membership mismatch')
        shapes=[objects[key] for key in keys]
        if any(value(s,'layer')!='Edge.Cuts' for s in shapes):raise Epro2Error('rectangular slot layer mismatch')
        lines=[_line(shape) for shape in shapes]
        if any((a[0]!=b[0] and a[1]!=b[1]) or a==b for line in lines for a,b in [(line.coords[0],line.coords[-1])]):
            raise Epro2Error('non-axis-aligned rectangular slot')
        chain=line_merge(MultiLineString(lines))
        if chain.geom_type!='LineString' or not chain.is_ring:raise Epro2Error('invalid rectangular slot contour')
        cut=Polygon(chain)
        if list(cut.bounds)!=slot['source_bounds_mm']:raise Epro2Error('rectangular slot source bounds changed')
        if not outer.overlaps(cut):continue
        candidates.append((slot,keys,cut))
    if not candidates:return None
    if len(candidates)!=1:raise Epro2Error('multiple crossing slots require separate semantic proof')
    slot,slot_ids,cut=candidates[0]
    for via in nodes(board,'via'):
        if (any(str(v) in ('blind','micro') for v in via[1:] if not isinstance(v,list))
                or (one(via,'layers') or [])[1:]!=['F.Cu','B.Cu']):
            raise Epro2Error('reference drill checks are not verified for non-through vias')
    if any(curve.intersects(cut) for curve in curves):raise Epro2Error('slot crosses or touches a curved main boundary')
    affected=[key for key in main_ids if str(objects[key][0])=='gr_line' and _line(objects[key]).intersection(cut).length>0]
    if len(affected)!=1:raise Epro2Error('slot must cross exactly one straight main boundary')
    result=outer.difference(cut)
    if result.geom_type!='Polygon' or not result.is_valid or result.interiors:
        raise Epro2Error('slot difference is not one simply connected material contour')
    source_keys=[*main_ids,*slot_ids]
    if len(set(source_keys))!=len(source_keys):raise Epro2Error('source boundaries share object identities')
    claims=Counter(key for g in groups.values() for key in one(g,'members')[1:])
    if any(claims[key]!=1 for key in source_keys):raise Epro2Error('ambiguous source boundary parent')
    original_shapes={key:deepcopy(objects[key]) for key in source_keys}
    original_roots={key:OUTLINE_GROUP if key in main_ids else slot['group'] for key in source_keys}
    root_ids={roots[OUTLINE_GROUP],roots[slot['group']]}
    selected_groups={key:g for key,g in groups.items() if key in root_ids or any(
        child in source_keys for child in descendants(objects,groups,key))}
    # Roots may not themselves belong to an external source group: its
    # downstream geometry semantics have not been established here.
    if any(claims[key] for key in root_ids):raise Epro2Error('source root has an unverified parent')
    candidate=deepcopy(board);target,target_groups=objects_and_groups(candidate)
    physical_by_root={name:[] for name in set(original_roots.values())}
    source_to_physical={key:[] for key in source_keys}
    def emit(source_key,part,index):
        shape=deepcopy(original_shapes[source_key]);identity=uid(source_key,'source material portion',index)
        if part is not None:
            if len(part.coords)!=2 or part.length<.000001:raise Epro2Error('degenerate physical boundary portion')
            points=[]
            for point in part.coords:
                rounded=tuple(round(n,6) for n in point)
                if any(not math.isfinite(n) or abs(n-r)>1e-12 for n,r in zip(point,rounded)):
                    raise Epro2Error('physical boundary intersection is off the native nm grid')
                points.append(rounded)
            set_value(shape,'start',*points[0]);set_value(shape,'end',*points[1])
        set_value(shape,'uuid',identity);candidate.append(shape)
        source_to_physical[source_key].append(identity);physical_by_root[original_roots[source_key]].append(identity)
    for key in main_ids:
        if key in affected:
            for i,part in enumerate(_parts(_line(original_shapes[key]).difference(cut))):emit(key,part,i)
        else:emit(key,None,0)
    for key in slot_ids:
        for i,part in enumerate(_parts(_line(original_shapes[key]).intersection(outer))):emit(key,part,i)
    hole_ids={key:uid(key,'source original drill boundary') for key in source_keys}
    for key,shape in original_shapes.items():
        width=native_edge_stroke_nm(shape)
        if width is None:raise Epro2Error('unverified boundary stroke')
        hole=deepcopy(shape);set_value(hole,'uuid',hole_ids[key]);set_value(hole,'layer','F.CrtYd')
        set_value(one(hole,'stroke'),'width',width/1e6);candidate.append(hole)
        set_value(target[key],'layer','Margin');set_value(one(target[key],'stroke'),'width',.000001)
    for name in sorted(physical_by_root):
        for label,ids in (('source material portions',physical_by_root[name]),
                          ('source original drill boundaries',[hole_ids[key] for key in source_keys if original_roots[key]==name])):
            group_id=uid(name,'source boundary representation',label)
            group=[S('group'),name+' '+label,[S('uuid'),group_id],[S('members'),*ids]]
            candidate.append(group);one(target_groups[roots[name]],'members').append(group_id)
    layers=one(candidate,'layers');layer_names={row[1] for row in layers[1:]}
    for number,name in ((27,'Margin'),(31,'F.CrtYd')):
        if name not in layer_names:layers.append([number,name,S('user')])
    return candidate,dict(source_shapes=original_shapes,source_groups=deepcopy(selected_groups),
        source_roots=original_roots,root_ids=sorted(root_ids),source_to_physical=source_to_physical,
        source_to_drill=hole_ids,removed_material_mm2=outer.area-result.area,
        source_slot=slot['source_id'],material_semantics='source main material minus whole source rectangular slot')
