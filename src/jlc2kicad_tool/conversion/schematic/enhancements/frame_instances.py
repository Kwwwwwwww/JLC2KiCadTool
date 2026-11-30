"""Bounded frame repair: explicit rectangles and independently anchored title art.

The border decoration algorithm is NOT inferred from a single cached template.
On resized frames those records are omitted with raw diagnostics. This is a
partial review artifact, never a source-complete conversion.
"""
from copy import deepcopy
from types import SimpleNamespace
from .layout import S, nodes, one, value, number, close, uid, meta, by_parent, component, UNIT, FrameError,read
from jlc2kicad_tool.conversion.schematic.epro2_schematic import graphic, symbol_origin, symbol_point, symbol_local

def frame_plan(lib, inst):
    if meta(lib).get('docType') != 20:raise FrameError('Not a drawing symbol')
    if inst.row.data.get('rotation') != 0 or inst.row.data.get('isMirror') is not False:
        raise FrameError('Frame transform outside verified subset')
    attrs=inst.attrs
    w,h=(number(attrs[k]) for k in ('Width','Height'))
    margin=number(attrs['Blade Width'])
    if min(w,h)<=2*margin or margin<=0:raise FrameError('Invalid frame dimensions or margin')
    if any(attrs.get(k)!=v for k,v in [('Border','1'),('Title Block','1'),('Title Block Position','3')]):
        raise FrameError('Frame switch or title position outside verified subset')
    groups=[r.identifier for r in lib.records if r.kind=='GROUP' and r.data.get('title')=='border']
    if len(groups)!=1:raise FrameError('No unique semantic border group')
    group=groups[0]
    borders=[r for r in lib.records if r.kind=='RECT' and r.data.get('groupId')==group]
    if len(borders)!=2:raise FrameError('Expected outer and inner border rectangles')
    def box(r):return tuple(number(r.data[k]) for k in ('dotX1','dotY1','dotX2','dotY2'))
    outer,inner=sorted(borders,key=lambda r:(r.data['dotX2']-r.data['dotX1'])*(r.data['dotY2']-r.data['dotY1']),reverse=True)
    x1,y1,x2,y2=box(outer);tw,th=x2-x1,y2-y1
    if min(tw,th)<=0 or any(not close(a,b) for a,b in zip(box(inner),(x1+margin,y1+margin,x2-margin,y2-margin))):
        raise FrameError('Border geometry and explicit margin disagree')
    if any(any(r.data.get(k) for k in ('rotation','radiusX','radiusY')) for r in borders):
        raise FrameError('Curved or rotated border not supported')
    if close(w,tw) and close(h,th):return None
    # Bottom/right attachment is corroborated by independently stored positions
    # of every matching positioned title attribute, not by an object ID/name.
    delta=(w-tw,0.)
    source_attrs={}
    for r in lib.records:
        if r.kind=='ATTR' and r.data.get('valueVisible') is True:
            key=r.data['key']
            if key in source_attrs:raise FrameError('Ambiguous template title attribute')
            source_attrs[key]=r
    anchors=[];origin=symbol_origin(lib)
    for key,r in source_attrs.items():
        field=inst.fields.get(key)
        if field is None or any(field.data.get(k) is None for k in ('x','y')):continue
        shift=[number(field.data[k])-number(inst.row.data[k])-(number(r.data[k])-origin[i]) for i,k in enumerate(('x','y'))]
        if not all(close(a,b) for a,b in zip(shift,delta)):raise FrameError('Title attribute positions contradict bottom/right attachment')
        anchors.append(key)
    if len(anchors)<2:raise FrameError('Insufficient independent title anchors')
    records=[];omitted=[]
    structural={'META','CANVAS','PART','GROUP','ATTR','ELE_PLACEHOLDER'}
    for r in lib.records:
        if r.kind in structural:continue
        copied=deepcopy(r);d=copied.data
        if r.data.get('groupId')==group:
            if r not in borders:
                omitted.append({'record':r.identifier,'kind':r.kind,'raw':r.data,'reason':'Resized zone decoration semantics unverified'})
                continue
            b=(x1,y2-h,x1+w,y2) if r==outer else (x1+margin,y2-h+margin,x1+w-margin,y2-margin)
            for k,v in zip(('dotX1','dotY1','dotX2','dotY2'),b):d[k]=v
        else:
            # Only title art geometrically contained in its original frame.
            points=[]
            if r.kind=='RECT':points=[(d['dotX1'],d['dotY1']),(d['dotX2'],d['dotY2'])]
            elif r.kind=='POLY':points=[(p['x'],p['y']) for p in d['points']]
            elif r.kind=='TEXT':points=[(d['x'],d['y'])]
            elif r.kind=='OBJ':
                omitted.append({'record':r.identifier,'kind':r.kind,'raw':r.data,'reason':'Library image requires separate instance mapping'})
                continue
            else:raise FrameError('Unsupported title artwork '+r.kind)
            if not points or any(not(x1<=x<=x2 and y1<=y<=y2) for x,y in points):raise FrameError('Title art outside verified template region')
            for k in ('x','dotX1','dotX2'):
                if k in d:d[k]+=delta[0]
            for p in d.get('points',[]):p['x']+=delta[0]
        records.append(copied)
    return {'records':records,'omitted':omitted,'size':[w,h],'template_size':[tw,th],
            'title_translation':list(delta),'anchor_fields':anchors}

def repair_frames(document,page,docs):
    parents=by_parent(page);design=SimpleNamespace(lookup=lambda k,t:docs[k]);out=[]
    for row in page.records:
        if row.kind!='COMPONENT':continue
        try:
            inst=component(design,row,parents[row.identifier]);lib=docs[inst.symbol]
            if meta(lib).get('docType')!=20:continue
            if not any(k in inst.attrs for k in ('Width','Height')):continue
            plan=frame_plan(lib,inst)
            if plan is None:continue
            targets=[s for s in nodes(document,'symbol') if value(s,'uuid')==uid(page.uuid,'component',row.identifier)]
            if len(targets)!=1:raise FrameError('Missing or ambiguous target frame')
            target=targets[0];old_id=value(target,'lib_id');cache=one(document,'lib_symbols')
            originals=[s for s in nodes(cache,'symbol') if s[1]==old_id]
            if len(originals)!=1:raise FrameError('Missing or ambiguous frame cache')
            fresh=deepcopy(originals[0]);units=nodes(fresh,'symbol')
            if len(units)!=1 or nodes(units[0],'pin'):raise FrameError('Frame must be one non-electrical unit')
            new_id=old_id+'-instance-'+uid(page.uuid,row.identifier,'frame').split('-')[0]
            fresh[1]=new_id;units[0][1]=new_id.split(':',1)[-1]+'_1_1'
            origin=symbol_origin(lib)
            units[0][2:]=[graphic(r,lambda p:symbol_point(symbol_local(p,origin))) for r in plan['records']]
            # Commit only after the complete supported subset was constructed.
            existing=[s for s in nodes(cache,'symbol') if s[1]==new_id]
            if existing:raise FrameError('Duplicate frame instance cache')
            cache.append(fresh);one(target,'lib_id')[1]=new_id
            out.append({'record':row.identifier,'changed':True,'target_lib_id':new_id,
                'symbol_document':lib.uuid,
                'size_source':plan['size'],'size_mm':[v*UNIT for v in plan['size']],
                'title_translation_source':plan['title_translation'],'anchor_fields':plan['anchor_fields'],
                'omitted':plan['omitted'],'status':'partial','reason':'Border size and title translation repaired; decorations remain unverified'})
        except (ValueError,KeyError,TypeError) as exc:
            out.append({'record':row.identifier,'changed':False,'status':'unsupported','reason':str(exc),'raw':row.data})
    return out

def sync_frame_library(document,library,reports):
    for r in reports:
        if not r.get('changed'):continue
        full=r['target_lib_id'];short=full.split(':',1)[-1]
        sym=deepcopy(next(s for s in nodes(one(document,'lib_symbols'),'symbol') if s[1]==full));sym[1]=short
        old=[s for s in nodes(library,'symbol') if s[1]==short]
        if old:
            if len(old)!=1 or old[0]!=sym:raise FrameError('Conflicting frame library instance')
        else:library.append(sym)

def frame_geometry_signature(folder):
    result={}
    coordinate_keys={'start','end','mid','center','at','xy','radius','size'}
    def geometry(n):
        values=[]
        for c in n:
            if not isinstance(c,list) or not c:continue
            if str(c[0]) in coordinate_keys:values.append(tuple([str(c[0])]+[round(x,5) if isinstance(x,(int,float)) else str(x) for x in c[1:]]))
            else:values.extend(geometry(c))
        return values
    for file in folder.glob('*.kicad_sch'):
        doc=read(file);entries=[]
        for sym in nodes(one(doc,'lib_symbols') or [],'symbol'):
            if '-instance-' not in sym[1]:continue
            for unit in nodes(sym,'symbol'):
                for shape in unit[2:]:
                    if isinstance(shape,list):entries.append((sym[1],str(shape[0]),shape[1] if str(shape[0])=='text' else '',tuple(geometry(shape))))
        result[file.name]=sorted(entries,key=repr)
    return result
