"""Plan nanometre geometry from uniquely identified EasyEDA Pro V2 records."""

from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
import math
from zipfile import ZipFile

from .epro_regions import registration
from ...verify.epro_source_parity import strict_rows
from ...kicad.kicad_document import nodes, one, prop, read, set_value, value, walk


MIL_MM = Decimal('0.0254')
NM_MM = Decimal('0.000001')
NATIVE_STEP_MM = Decimal('0.0005')
NATIVE_ENVELOPE_MM = 0.001000001
ROUTE_BUCKET_MM = .002
ROUTED_KINDS = {'LINE':'segment', 'ARC':'arc', 'VIA':'via'}
COPPER_LAYERS = {1:'F.Cu', 2:'B.Cu', **{k:f'In{k-14}.Cu' for k in range(15,45)}}
BASIS = ('KiCad 10.0.6 PCB_IO_EASYEDAPRO_PARSER createPAD and ParseBoard, '
         'ScaleSize/ScalePos; source V2 lengths in internal mils')


def _decimal(number):
    if not isinstance(number,(int,float,Decimal)) or isinstance(number,bool):
        raise ValueError('expected_numeric_source_length')
    result = Decimal(str(number))
    if not result.is_finite():
        raise ValueError('nonfinite_source_length')
    return result


def _mm(length):
    return _decimal(length)*MIL_MM


def _nm(mm):
    return float(mm.quantize(NM_MM,rounding=ROUND_HALF_UP))


def _point(x, y, shift):
    return [_nm(_mm(x)+_decimal(shift[0])), _nm(_decimal(shift[1])-_mm(y))]


def routed_fields(record, shift):
    kind=record[0]
    if kind=='VIA':
        outer, hole = _mm(record[8]), _mm(record[7])
        if not 0<hole<=outer:
            raise ValueError('unsupported_via_diameter_or_drill')
        return {'at':_point(record[5],record[6],shift),'size':[_nm(outer)],'drill':[_nm(hole)]}
    if kind not in ('LINE','ARC'):
        raise ValueError('unknown_routed_kind')
    width = _mm(record[9] if kind=='LINE' else record[10])
    if width<=0:
        raise ValueError('invalid_track_width')
    start,end=_point(record[5],record[6],shift),_point(record[7],record[8],shift)
    if start==end:
        raise ValueError('collapsed_source_route')
    fields={'start':start,'end':end,'width':[_nm(width)]}
    if kind=='ARC':
        x0,y0,x1,y1=map(_decimal,record[5:9])
        sweep=float(_decimal(record[9]))
        if not 0<abs(sweep)<360:
            raise ValueError('unsupported_arc_sweep')
        # The source centre lies to the left of the chord for a positive
        # quarter turn. Its arc midpoint lies on the opposite side.
        tangent=Decimal(str(math.tan(math.radians(sweep)/4)))/2
        fields['mid']=_point((x0+x1)/2+(y1-y0)*tangent,
                             (y0+y1)/2-(x1-x0)*tangent,shift)
    return fields


def _stored(obj, field):
    entry=one(obj,field)
    return list(entry[1:]) if entry else []


def _native_difference(obj, fields):
    largest=0.
    for name,new in fields.items():
        old=_stored(obj,name)
        if len(old)!=len(new) or not all(isinstance(n,(int,float)) for n in old):
            return math.inf
        for a,b in zip(old,new):
            native=float((Decimal(str(b))/NATIVE_STEP_MM).quantize(
                Decimal(1),rounding=ROUND_HALF_UP)*NATIVE_STEP_MM)
            largest=max(largest,abs(a-native))
    return largest


def _changes(obj, fields):
    return {k:{'before':_stored(obj,k),'after':v} for k,v in fields.items() if _stored(obj,k)!=v}


def _candidate_route(obj, records):
    candidates=[]
    for record,fields in records:
        layouts=[fields]
        if 'start' in fields:
            layouts.append({**fields,'start':fields['end'],'end':fields['start']})
        distance,match=min(((_native_difference(obj,layout),layout) for layout in layouts), key=lambda item:item[0])
        if distance<=NATIVE_ENVELOPE_MM:
            candidates.append((record,match,distance))
    return candidates


def _route_bucket(point):
    return tuple(math.floor(v / ROUTE_BUCKET_MM) for v in point)


def _pad_fields(pad, source, canvas):
    shape=source[10]
    if shape[0]=='RECT':
        expected='roundrect' if len(shape)>3 and shape[3] else 'rect'
        if expected=='roundrect' and abs(value(pad,'roundrect_rratio',-1)-float(_decimal(shape[3]))/100)>1e-6:
            raise ValueError('edited_pad_rounding_ratio')
    elif shape[0]=='ELLIPSE' and shape[1]==shape[2]:
        expected='circle'
    elif shape[0]=='OVAL':
        expected='oval'
    else:
        raise ValueError('unverified_pad_shape')
    if str(pad[3])!=expected or one(pad,'offset') or one(pad,'padstack'):
        raise ValueError('target_pad_shape_or_stack_differs')
    at=[_nm(_mm(_decimal(source[6])-_decimal(canvas[1]))),
        _nm(_mm(_decimal(canvas[2])-_decimal(source[7]))), *_stored(pad,'at')[2:]]
    fields={'at':at,'size':[_nm(_mm(shape[1])),_nm(_mm(shape[2]))]}
    if min(fields['size'])<=0:
        raise ValueError('invalid_source_pad_size')
    drill=source[9]
    if drill and any(drill[1:3]):
        if drill[0]!='ROUND' or len(drill)<3 or drill[1]!=drill[2] or str(pad[2])!='thru_hole':
            raise ValueError('unverified_pad_drill_or_plating')
        fields['drill']=[_nm(_mm(drill[1]))]
    elif str(pad[2])!='smd' or one(pad,'drill'):
        raise ValueError('target_pad_drill_differs')
    return fields


def plan_precision(rows, board, *, shift=None, renames=None, by_footprint=None, identities=None):
    """Return changes without mutating the board or any source record."""
    shift=registration(rows,board) if shift is None else shift
    renames=renames or {}
    identities=identities or {}
    by_footprint=by_footprint or {}
    candidates=defaultdict(list)
    skipped=[]
    for index, record in enumerate(rows):
        kind=ROUTED_KINDS.get(record[0])
        if kind is None:
            continue
        try:
            layer=None if kind=='via' else COPPER_LAYERS[record[4]]
            net=renames.get(record[3],record[3])
            fields=routed_fields(record,shift)
            ends=[fields['at']] if kind=='via' else [fields['start'],fields['end']]
            for x,y in {_route_bucket(point) for point in ends}:
                candidates[kind,net,layer,x,y].append((index,record,fields))
        except (ValueError,IndexError,KeyError,TypeError) as error:
            skipped.append({'source_id':record[1],'kind':kind,'reason':str(error)})

    proposed=[]
    for kind in ROUTED_KINDS.values():
        for obj in nodes(board,kind):
            uid=str(value(obj,'uuid'))
            key=(kind,str(value(obj,'net')),None if kind=='via' else value(obj,'layer'))
            at=_stored(obj,'at' if kind=='via' else 'start')
            nearby={}
            if len(at)==2 and all(type(n) in (float,int) and math.isfinite(n) for n in at):
                bx,by=_route_bucket(at)
                # A source endpoint can be reversed and moved by at most the
                # rounding envelope plus a half grid cell. The nine buckets
                # are only a lookup, not an acceptance tolerance.
                for x in range(bx-1,bx+2):
                    for y in range(by-1,by+2):
                        for index,record,fields in candidates.get((*key,x,y),()):
                            nearby[index]=record,fields
            record_matches=_candidate_route(obj,(nearby[i] for i in sorted(nearby)))
            if len(record_matches)!=1:
                reason='source_identity_ambiguous' if record_matches else 'outside_native_rounding_envelope'
                skipped.append({'uuid':uid,'kind':kind,'reason':reason,
                                'candidates':[r[1] for r,_,_ in record_matches]})
                continue
            record, fields, distance=record_matches[0]
            proposed.append({'uuid':uid,'kind':kind,'source_id':record[1],'source_record':record,
                             'native_deviation_mm':distance,'fields':_changes(obj,fields)})
    source_counts=Counter((a['kind'],a['source_id']) for a in proposed)
    actions=[]
    for action in proposed:
        if source_counts[action['kind'],action['source_id']]!=1:
            skipped.append({**action,'reason':'source_record_reused_by_multiple_targets'})
        elif action['fields']:
            actions.append(action)

    components={r[1]:r for r in rows if r[0]=='COMPONENT'}
    attrs=defaultdict(dict)
    for row in rows:
        if row[0]=='ATTR' and len(row)>8 and row[3] in components:
            attrs[row[3]][row[7]]=row[8]
    by_ref=defaultdict(list)
    for cid,data in attrs.items():
        by_ref[data.get('Designator')].append(cid)
    board_refs=Counter(prop(fp,'Reference') for fp in nodes(board,'footprint'))
    for fp in nodes(board,'footprint'):
        uid=str(value(fp,'uuid'))
        reference=prop(fp,'Reference')
        match=identities.get(uid,'')
        refs=[match] if match in components else by_ref.get(reference,[])
        if len(refs)!=1 or board_refs[reference]!=1:
            skipped.append({'uuid':uid,'kind':'footprint','reason':'component_identity_not_unique'})
            continue
        cid=refs[0]
        comp=components[cid]
        try:
            pos=_stored(fp,'at')
            angle=float(_decimal(comp[6]))
            if len(pos) not in (2,3) or abs((angle-(pos[2] if len(pos)==3 else 0)+180)%360-180)>1e-6:
                raise ValueError('component_rotation_differs')
            if value(fp,'layer')!=COPPER_LAYERS.get(comp[3]):
                raise ValueError('component_layer_differs')
            target=_point(comp[4],comp[5],shift)
            distance=_native_difference(fp,{'at':[*target,*pos[2:]]})
            if distance>NATIVE_ENVELOPE_MM:
                raise ValueError('component_outside_native_rounding_envelope')
            change=_changes(fp,{'at':[*target,*pos[2:]]})
            if change:
                actions.append({'uuid':uid,'kind':'footprint','source_id':cid,'source_record':comp,'fields':change,
                                'native_deviation_mm':distance})
        except (ValueError,IndexError,TypeError) as error:
            skipped.append({'uuid':uid,'kind':'footprint','reason':str(error),'source_id':cid})
            continue
        fid=attrs[cid].get('Footprint')
        records=by_footprint.get(fid,())
        canvases=[r for r in records if r[0]=='CANVAS']
        if len(canvases)!=1 or comp[3]!=1:
            skipped.append({'uuid':uid,'kind':'pad_group','reason':'unverified_footprint_canvas_or_back_transform'})
            continue
        pads=defaultdict(list)
        for row in records:
            if row[0]=='PAD' and len(row)>10:
                pads[str(row[5])].append(row)
        local=[]
        for pad in nodes(fp,'pad'):
            if str(pad[2])=='np_thru_hole':
                skipped.append({'uuid':str(value(pad,'uuid')),'kind':'pad','reason':'preserve_separately_mapped_npth'})
                continue
            matches=[]
            for record in pads[str(pad[1])]:
                try:
                    fields=_pad_fields(pad,record,canvases[0])
                    distance=_native_difference(pad,fields)
                    if distance<=NATIVE_ENVELOPE_MM:
                        matches.append((record,fields,distance))
                except (ValueError,TypeError,IndexError):
                    continue
            pid=str(value(pad,'uuid'))
            if len(matches)!=1:
                skipped.append({'uuid':pid,'kind':'pad','reason':'unverified_pad_shape_or_identity',
                                'component_id':cid,'candidate_source_ids':[r[1] for r,_,_ in matches]})
                continue
            record, fields, distance=matches[0]
            local.append({'uuid':pid,'kind':'pad','source_id':record[1],'source_record':record,'component_id':cid,
                          'owner_uuid':uid,'library_id':str(fp[1]),'pad_number':str(pad[1]),
                          'native_deviation_mm':distance,'fields':_changes(pad,fields)})
        pad_counts=Counter(a['source_id'] for a in local)
        for action in local:
            if pad_counts[action['source_id']]!=1:
                skipped.append({**action,'reason':'source_pad_reused_by_multiple_targets'})
            elif action['fields']:
                actions.append(action)
    return {'basis':BASIS,'registration_mm':shift,'actions':actions,'skipped':skipped,
            'geometry_resolution_nm':1}


def read_source_footprints(source,rows):
    ids={r[8] for r in rows if r[0]=='ATTR' and len(r)>8 and r[7]=='Footprint' and r[8]}
    with ZipFile(source) as archive:
        members=set(archive.namelist())
        return {fid:strict_rows(archive,f'FOOTPRINT/{fid}.efoo') for fid in sorted(ids)
                if f'FOOTPRINT/{fid}.efoo' in members}


def sync_precision_templates(board, output, plan):
    """Keep local pad changes only when every placed copy agrees with the library."""
    templates=defaultdict(list)
    for footprint in nodes(board,'footprint'):
        templates[str(footprint[1])].append(footprint)
    table=output/'fp-lib-table'
    catalog={value(lib,'name'):value(lib,'uri') for lib in nodes(read(table),'lib')} if table.is_file() else {}
    grouped=defaultdict(list)
    for action in plan['actions']:
        if action['kind']=='pad':
            grouped[action['library_id'],action['source_id'],action['pad_number']].append(action)
    changed={}
    rejected=set()
    for (lib_id,_,number), actions in grouped.items():
        try:
            library, sep, name=lib_id.partition(':')
            uri=catalog.get(library,'')
            if not sep or not uri.startswith('${KIPRJMOD}/'):
                raise ValueError('source_pad_local_library_not_registered')
            path=(output/uri.removeprefix('${KIPRJMOD}/')/(name+'.kicad_mod')).resolve()
            if not path.is_relative_to(output.resolve()) or not path.is_file():
                raise ValueError('source_pad_local_library_missing')
            all_owners={str(value(f,'uuid')) for f in templates[lib_id]}
            if {a['owner_uuid'] for a in actions}!=all_owners or len(actions)!=len(all_owners):
                raise ValueError('shared_template_pad_instance_not_verified')
            lookup={str(value(pad,'uuid')):pad for f in templates[lib_id] for pad in nodes(f,'pad')}
            representative=actions[0]
            placed=lookup[representative['uuid']]
            target={k:list(v['after']) for k,v in representative['fields'].items()}
            for action in actions:
                if action['fields'].keys()!=target.keys():
                    raise ValueError('shared_template_pad_changes_disagree')
                for field, expected in action['fields'].items():
                    size=2 if field=='at' else len(expected['after'])
                    if expected['after'][:size]!=target[field][:size]:
                        raise ValueError('shared_template_pad_changes_disagree')
            template=changed.get(path)
            if template is None:
                template=read(path)
            position=_stored(placed,'at')[:2]
            matches=[p for p in nodes(template,'pad') if str(p[1])==number
                     and len(_stored(p,'at'))>=2
                     and math.dist(_stored(p,'at')[:2],position)<=NATIVE_ENVELOPE_MM
                     and str(p[3])==str(placed[3])]
            if len(matches)!=1:
                raise ValueError('template_pad_identity_not_unique')
            pad,=matches
            if 'at' in target:
                target['at']=target['at'][:2]+_stored(pad,'at')[2:]
            if _native_difference(pad,target)>NATIVE_ENVELOPE_MM:
                raise ValueError('template_pad_outside_native_rounding_envelope')
            for field, values in target.items():
                set_value(pad,field,*values)
            changed[path]=template
        except (OSError,TypeError,ValueError) as error:
            for action in actions:
                rejected.add(action['uuid'])
                plan['skipped'].append({**action,'reason':str(error)})
    plan['actions']=[a for a in plan['actions'] if a['uuid'] not in rejected]
    plan['updated_library_paths']=[str(p.relative_to(output.resolve())) for p in sorted(changed)]
    return changed


def apply_precision(board,actions):
    index=defaultdict(list)
    for obj in walk(board):
        if obj and value(obj,'uuid'):
            index[str(value(obj,'uuid'))].append(obj)
    edits=[]
    for action in actions:
        matches=index[action['uuid']]
        if len(matches)!=1:
            raise ValueError('precision_target_uuid_not_unique')
        obj,=matches
        for field, expected in action['fields'].items():
            if _stored(obj,field)!=expected['before']:
                raise ValueError('stale_precision_geometry')
            edits.append((obj,field,expected['after']))
    for obj,field,after in edits:
        set_value(obj,field,*after)
