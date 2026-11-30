# 为满足条件的源封装内过孔建立规则投影和可随封装移动的镀通焊盘。
"""Source footprint VIA projection and native, movable plated-hole carriers.

The projection is an internal rule-calculation view, never an edited snapshot.
Source VIA roles are retained when its native carrier is a footprint pad.
"""
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from math import cos, sin, radians

from ...source.epro2 import Epro2Error, Record
from ...source.epro2_design import expr, origin, uid, unique
from .epro2_geometry import layer_name, measure, mil, pcb_xy, rotate, xy
from ...kicad.kicad_document import S, nodes, one, value

EDITOR = '3.2.149.88089769'
SCOPE = 'EPRO2 source footprint VIA'
FIELDS = {'centerX','centerY','viaDiameter','holeDiameter','viaType','ruleName','groupId',
          'unusedInnerLayers','topSolderExpansion','bottomSolderExpansion','locked','zIndex','netName'}


# 校验源过孔的几何及网络绑定，要求候选关联满足已验证的对象条件。
def admit(row, doc, bindings, inner_layers):
    d=row.data
    if not isinstance(d,dict) or set(d)!=FIELDS:
        raise Epro2Error('footprint VIA has missing or unknown fields')
    if d['viaType']!='NORMAL' or d['ruleName']!='' or type(d['groupId']) is not int or d['groupId']!=0:
        raise Epro2Error('unverified footprint VIA type, named padstack or group')
    for k in ('centerX','centerY','viaDiameter','holeDiameter','zIndex'):measure(d[k])
    if (type(d['locked']) is not bool or not 0<d['holeDiameter']<=d['viaDiameter']
            or not 0<mil(d['holeDiameter'])<=mil(d['viaDiameter'])):
        raise Epro2Error('invalid footprint VIA dimensions or lock field')
    if d['locked']:
        raise Epro2Error('native footprint pads cannot persist an individual source VIA lock')
    if not isinstance(d['netName'],str):raise Epro2Error('invalid footprint VIA library net field')
    hidden=d['unusedInnerLayers']
    if (not isinstance(hidden,list) or any(type(i) is not int for i in hidden)
            or len(set(hidden))!=len(hidden) or not set(hidden)<=set(inner_layers)):
        raise Epro2Error('unknown footprint VIA hidden-layer mask')
    if any(d[k] not in (None,-1000) for k in ('topSolderExpansion','bottomSolderExpansion')):
        raise Epro2Error('unverified footprint VIA local mask expansion')
    binding=bindings.get(row.identifier)
    if (binding is None or tuple(binding.identifier[2:])!=(row.identifier,row.identifier)
            or not isinstance(binding.data.get('padNet'),str)):
        raise Epro2Error('missing unique footprint VIA PAD_NET')
    net=binding.data['padNet']
    if d['netName'] and d['netName']!=net:
        raise Epro2Error('conflicting footprint VIA library and instance net evidence')
    if not net:return dict(number='',source_net='',alias_pad=None)
    choices=[]
    for pad in doc.records:
        if pad.kind!='PAD':continue
        p=pad.data;n=bindings.get(pad.identifier)
        if n is None or tuple(n.identifier[2:])!=(p.get('num'),pad.identifier):
            raise Epro2Error('missing or ambiguous source pad net evidence for VIA alias')
        if n.data['padNet']!=net:continue
        shape=p.get('defaultPad',{})
        if (p.get('specialPad') or p.get('hole') or p.get('layerId') not in (1,2)
                or shape.get('padType')!='RECT' or shape.get('radius')):
            raise Epro2Error('unverified same-net source pad geometry for VIA alias')
        w,h=measure(shape['width']),measure(shape['height'])
        if min(w,h)<=0:raise Epro2Error('invalid containing source pad size')
        dx,dy=d['centerX']-measure(p['centerX']),d['centerY']-measure(p['centerY'])
        a=radians(measure(p['padAngle']));x=dx*cos(a)+dy*sin(a);y=-dx*sin(a)+dy*cos(a)
        margin=min(w/2-abs(x),h/2-abs(y))-d['viaDiameter']/2
        if margin>1e-9:choices.append((str(p['num']),pad.identifier))
    if len(choices)!=1:raise Epro2Error('VIA needs one fully containing same-net source pad')
    number,pad_id=choices[0]
    if not number:raise Epro2Error('VIA alias requires a nonempty source logical pad number')
    return dict(number=number,source_net=net,alias_pad=pad_id)


# 在规则规划前构造内部投影视图，并为不符合条件的实例记录诊断。
def prepare(design, instances, bindings, model, evidence):
    """Return a separate rule-view design and an explicit source provenance map."""
    candidates=[(key,inst,doc) for key,(inst,doc) in instances.items() if any(r.kind=='VIA' for r in doc.records)]
    context=dict(items=[],prepared=set(),inner_layers=[],blocked=[])
    if not candidates:return design,context
    from .epro2_board import _board_layers
    _,_,inner=_board_layers(design.pcb);context['inner_layers']=inner
    solder=[r for r in model.rules if r.kind=='SOLDER' and r.default]
    valid=(design.snapshot.project.get('editorVersion')==EDITOR and len(solder)==1
           and solder[0].context.viaTopExpan==-1000 and solder[0].context.viaBotExpan==-1000
           and not any(set(s.ruleKeyValue)&{'SOLDER','RADIUS','OTHER'} for s in model.selectors))
    by_library=defaultdict(list)
    for key,inst,doc in candidates:
        for row in doc.records:
            if row.kind!='VIA':continue
            try:
                if not valid:raise Epro2Error('footprint VIA requires verified editor, global tenting and unscoped size rules')
                match=admit(row,doc,bindings[key],inner)
                anchor=xy(unique(doc,'CANVAS').data,'originX','originY')
                side=inst.row.data.get('layerId',1);angle=measure(inst.row.data.get('angle',0))
                if side!=1:raise Epro2Error('source back-side footprint VIA layer-order mapping is not verified')
                center=xy(row.data,'centerX','centerY');delta=tuple(center[i]-anchor[i] for i in range(2))
                transformed=rotate(delta,angle);at=xy(inst.row.data)
                position=tuple(at[i]+transformed[i] for i in range(2))
                identity=uid('footprint VIA projection',key,doc.uuid,row.identifier)
                projected=Record('VIA',identity,row.ticket,row.line,{**row.data,'centerX':position[0],
                    'centerY':position[1],'netName':match['source_net']})
                by_library[doc.uuid].append(dict(instance=key,document=doc,row=row,projected=projected,
                    source=origin(doc,row),number=match['number'],source_net=match['source_net'],
                    alias_pad=match['alias_pad'],anchor=anchor,local_source_delta=delta,reference=inst.ref,
                    native_uuid=uid(design.pcb.uuid,'VIA',identity),fp_uuid=uid(key,'board-footprint',design.pcb.uuid)))
            except (ValueError,KeyError,TypeError,IndexError) as error:
                issue={**origin(doc,row),'instance':key,'reason':str(error)}
                context['blocked'].append(issue)
    # A shared footprint must not acquire incompatible pin aliases across its instances.
    for doc_id,items in by_library.items():
        aliases=defaultdict(set)
        for item in items:aliases[item['row'].identifier].add((item['number'],item['alias_pad']))
        failed={r['record'] for r in context['blocked'] if r['document']==doc_id}
        for item in items:
            record=item['row'].identifier
            if record in failed or len(aliases[record])!=1:
                context['blocked'].append({**item['source'],'instance':item['instance'],'reason':'inconsistent or incomplete VIA alias across library instances'})
            else:
                context['items'].append(item);context['prepared'].add((doc_id,record))
    for issue in context['blocked']:
        evidence.issue(design.pcb,None,'source footprint VIA admission blocked',details=issue)
    if not context['items']:return design,context
    original_ids={r.identifier for r in design.pcb.records}
    projected=[item['projected'] for item in context['items']]
    if any(r.identifier in original_ids for r in projected) or len({r.identifier for r in projected})!=len(projected):
        raise Epro2Error('footprint VIA projection identity collision')
    pcb=replace(design.pcb,records=[*design.pcb.records,*projected])
    return replace(design,pcb=pcb),context


# 由已验证的过孔参数生成封装焊盘，区分板实例和库定义。
def _carrier(item, native, library=False):
    local=pcb_xy(item['local_source_delta']);size=value(native,'size');drill=value(native,'drill')
    identity=uid(item['document'].uuid,item['row'].identifier,'footprint VIA carrier') if library else item['native_uuid']
    pad=expr('pad',item['number'],S('thru_hole'),S('circle'),expr('at',*local),expr('size',size,size),
        expr('drill',drill),expr('layers','*.Cu'),expr('zone_connect',2),expr('uuid',identity))
    if item['source_net'] and not library:pad.append(deepcopy(one(native,'net')))
    stack=one(native,'padstack')
    if stack:
        layers=[]
        for layer in nodes(stack,'layer'):
            entry=deepcopy(layer);v=value(layer,'size')
            entry[:]=expr('layer',layer[1],expr('shape',S('circle')),expr('size',v,v))
            layers.append(entry)
        pad.append(expr('padstack',expr('mode',S('custom')),*layers))
    elif one(native,'start_end_only'):
        hidden=item['row'].data['unusedInnerLayers']
        pad.append(expr('padstack',expr('mode',S('custom')),expr('layer','F.Cu',expr('shape',S('circle')),expr('size',size,size)),
            *(expr('layer',layer_name(i),expr('shape',S('circle')),expr('size',drill,drill)) for i in hidden),
            expr('layer','B.Cu',expr('shape',S('circle')),expr('size',size,size))))
    return pad


# 把内部投影落实到板和封装库，同时保留规则作用域所需的分组。
def materialize(board, libraries, fp_names, context, evidence):
    """Replace temporary board vias by same-geometry footprint pads and library members."""
    if not context['items']:return None
    vias={value(v,'uuid'):v for v in nodes(board,'via')};fps={value(f,'uuid'):f for f in nodes(board,'footprint')}
    groups={value(g,'uuid'):g for g in nodes(board,'group')}
    parents=defaultdict(list)
    for key,g in groups.items():
        for member in one(g,'members')[1:]:parents[str(member)].append(key)
    def ancestry(key):
        result=[];seen=set()
        while parents.get(key):
            if len(parents[key])!=1 or key in seen:raise Epro2Error('ambiguous or cyclic temporary VIA group hierarchy')
            seen.add(key);key=parents[key][0];result.append(str(groups[key][1]))
        return result
    added=[];library_done={};library_chains={};fp_members=defaultdict(list)
    for item in context['items']:
        key=item['native_uuid']
        if key not in vias:raise Epro2Error('admitted source footprint VIA failed ordinary VIA rendering')
        native=vias[key];fp=fps[item['fp_uuid']];pad=_carrier(item,native)
        # Check the carrier's local transform against the projected native center.
        at=one(fp,'at');delta=rotate(one(pad,'at')[1:3],-(at[3] if len(at)>3 else 0))
        center=tuple(round(at[i+1]+delta[i],6) for i in range(2))
        if any(abs(a-b)>.00000101 for a,b in zip(center,one(native,'at')[1:3])):
            raise Epro2Error('source footprint VIA local/world coordinate disagreement')
        fp.append(pad);chain=ancestry(key);child=key
        for n,name in enumerate(chain):
            gid=uid(key,'source VIA role',n,name)
            fp.append(expr('group',name,expr('uuid',gid),expr('members',child)));child=gid
        fp_members[item['fp_uuid']].append(child)
        libname=fp_names[item['document'].uuid];lib=libraries[libname]
        libkey=(libname,item['row'].identifier)
        if libkey not in library_done:
            lp=_carrier(item,native,True);lib.append(lp);child=value(lp,'uuid')
            for n,name in enumerate(chain):
                gid=uid(child,'library source VIA role',n,name)
                lib.append(expr('group',name,expr('uuid',gid),expr('members',child)));child=gid
            library_done[libkey]=child;library_chains[libkey]=chain
            evidence.record(item['document'],item['row'],'library source VIA carrier',uuid=value(lp,'uuid'),number=item['number'])
        elif library_chains[libkey]!=chain:
            raise Epro2Error('shared footprint VIA has different instance role-group semantics')
        info={**item['source'],'reference':item['reference'],'instance':item['instance'],'uuid':key,
            'library':libname,'number':item['number'],'source_net':item['source_net'],'target_net':value(native,'net',''),
            'plated':True,'diameter_mm':value(native,'size'),'drill_mm':value(native,'drill'),
            'target_position':one(native,'at')[1:3],'local_at':one(pad,'at')[1:3],
            'hidden_source_inner_layers':item['row'].data['unusedInnerLayers'],'inherited_role_groups':chain}
        added.append(info)
        evidence.record(item['document'],item['row'],'source footprint VIA carrier',**{k:v for k,v in info.items() if k not in item['source']})
        for r in evidence.objects:
            if r.get('target')=='source footprint VIA network identity' and r.get('record',[None,None])[1]==item['instance'] and r.get('via',{}).get('record')==item['row'].identifier:
                r.update(status='MAPPED',native_object_written=True,uuid=key)
    for fid,members in fp_members.items():
        fps[fid].append(expr('group',SCOPE,expr('uuid',uid(fid,SCOPE)),expr('members',*members)))
    by_lib=defaultdict(list)
    for (name,_),key in library_done.items():by_lib[name].append(key)
    for name,keys in by_lib.items():libraries[name].append(expr('group',SCOPE,expr('uuid',uid(name,SCOPE)),expr('members',*keys)))
    removed={r['uuid'] for r in added}
    board[:]=[n for n in board if not(isinstance(n,list) and str(n[0])=='via' and value(n,'uuid') in removed)]
    # Drop only emptied temporary groups; all ordinary members retain their groups.
    changed=True
    while changed:
        changed=False
        for g in nodes(board,'group'):
            members=one(g,'members');members[:]=[members[0],*(m for m in members[1:] if str(m) not in removed)]
            if len(members)==1:
                removed.add(value(g,'uuid'));board.remove(g);changed=True
    projected_ids={item['projected'].identifier for item in context['items']}
    evidence.objects[:]=[r for r in evidence.objects if not(r.get('document_type')=='PCB'
        and r.get('type')=='VIA' and r.get('record') in projected_ids)]
    return dict(editor_version=EDITOR,scope=SCOPE,objects=added,library_objects=len(library_done),
                source_semantics='SOURCE_SEMANTICS_VERIFIED',cross_project_verified=False,blocked=context['blocked'])
