"""Restricted, source-associated display repairs; never change electrical values.

Missing theme defaults and unresolved source associations remain diagnostic. Net
ports only decorate an already represented, identically named wire endpoint;
hierarchical connectivity is not inferred from matching text.
"""
from copy import deepcopy
from types import SimpleNamespace
from collections import Counter
from .layout import (S,nodes,one,value,number,close,uid,meta,by_parent,component,
                                   UNIT,ALIGNMENTS,FrameError,Epro2Error,repair_text)
from jlc2kicad_tool.kicad.kicad_document import prop
from jlc2kicad_tool.conversion.schematic.epro2_schematic import symbol_parts,symbol_origin,symbol_pins,place_pin,on_segment

def hidden(effects):
    return S('hide') in effects or value(effects,'hide')==S('yes')

def visibility(effects,visible):
    effects[:]=[x for x in effects if not (x==S('hide') or isinstance(x,list) and x and str(x[0])=='hide')]
    if not visible:effects.append([S('hide'),S('yes')])

def explicit_property_style(target,source,symbol):
    """Only explicit fields, with source and target positions already verified.

    KiCad toggles the stored field orientation for a 90/270 degree parent.
    Justification is only changed for unmirrored zero-rotation parents here.
    Other cases need effective-justification mapping; retaining is explicit.
    """
    d=source.data;out=deepcopy(target);effects=one(out,'effects');font=one(effects,'font')
    if effects is None or font is None:raise FrameError('Missing property font/effects')
    for key in ('valueVisible','fontWeight','italic'):
        if d.get(key) is not None and type(d[key]) is not bool:raise FrameError(f'Unknown {key}')
    if d.get('keyVisible') not in (None,False):raise FrameError('Visible attribute key needs separate source text representation')
    if d.get('underline') not in (None,False) or d.get('strikeout') not in (None,False):
        raise FrameError('Unsupported property decoration')
    notes=[]
    if d.get('valueVisible') is not None:visibility(effects,d['valueVisible'])
    if d.get('fontSize') is not None:
        size=number(d['fontSize'])*UNIT*.6
        if size<=0:raise FrameError('Invalid property font size')
        one(font,'size')[1:]=[round(max(.254,size),6)]*2
    else:notes.append('source_font_size_unspecified_target_size_retained')
    for key,token in (('fontWeight','bold'),('italic','italic')):
        if d.get(key) is not None:
            font[:]=[x for x in font if x!=S(token) and not (isinstance(x,list) and x and str(x[0])==token)]
            if d[key]:font.append(S(token))
    # User explicitly accepts the KiCad default family; no custom font is forced.
    if nodes(font,'face'):raise FrameError('Manually selected target font retained')
    rotation=d.get('rotation');parent=number(one(symbol,'at')[3])%360
    if parent%90:raise FrameError('Nonorthogonal parent rotation')
    if rotation is not None:
        angle=number(rotation)%360
        if angle%90:raise FrameError('Nonorthogonal property rotation')
        one(out,'at')[3]=int((angle%180+parent%180)%180)
    else:notes.append('source_rotation_unspecified_target_rotation_retained')
    align=d.get('align')
    if align is not None:
        if align not in ALIGNMENTS:raise FrameError('Unknown property alignment')
        # Restrict the verified field mapping to centered axes, or an identity
        # parent. Rotated/mirrored parent alignment is retained, never guessed.
        if parent==0 and not nodes(symbol,'mirror'):
            effects[:]=[x for x in effects if not(isinstance(x,list) and x and str(x[0])=='justify')]
            if ALIGNMENTS[align]:effects.append([S('justify'),*(S(x) for x in ALIGNMENTS[align])])
        else:notes.append('rotated_or_mirrored_property_justification_retained')
    else:notes.append('source_alignment_unspecified_target_alignment_retained')
    target[:]=out
    return notes

def source_transform(document,page):
    placed={value(s,'uuid'):s for s in nodes(document,'symbol')}
    candidates=[]
    for row in (r for r in page.records if r.kind=='COMPONENT'):
        match=placed.get(uid(page.uuid,'component',row.identifier))
        if match is not None:
            candidates.append([number(one(match,'at')[i+1])-number(row.data[k])*UNIT for i,k in enumerate(('x','y'))])
    if not candidates:raise FrameError('No source/target anchor verifies this page transform')
    shift=candidates[0]
    if any(not all(close(a,b) for a,b in zip(p,shift)) for p in candidates):
        raise FrameError('Component positions do not share one source coordinate transform')
    return shift

def netport_shape(document,page,row,inst,symbol_doc,parents,shift):
    parts=symbol_parts(symbol_doc);pins=symbol_pins(symbol_doc,parts,symbol_origin(symbol_doc))
    if len(parts)!=1 or len(pins)!=1:raise FrameError('Port requires one unambiguous source pin')
    if inst.attrs.get('Relevance') not in (None,'','[]'):
        raise FrameError('Port has hierarchical relevance; explicit hierarchy mapping required')
    name=inst.attrs.get('Name')
    if not isinstance(name,str) or not name:raise FrameError('Port has no explicit name')
    location=place_pin(pins[0].point,inst)
    wires=set()
    for line in (r for r in page.records if r.kind=='LINE' and r.data.get('lineGroup')):
        d=line.data
        if on_segment(location,(d['startX'],d['startY']),(d['endX'],d['endY'])):
            wires.add(d['lineGroup'])
    if len(wires)!=1:raise FrameError('Port does not identify exactly one source WIRE')
    wire=next(iter(wires))
    net=[a for a in parents[wire] if a.data.get('key')=='NET']
    if len(net)!=1 or net[0].data.get('value')!=name:
        raise FrameError('Port name is not independently established by WIRE.NET')
    expected=[location[i]*UNIT+shift[i] for i in range(2)]
    labels=[l for l in nodes(document,'global_label') if l[1]==name
            and all(close(a,b) for a,b in zip(one(l,'at')[1:3],expected))]
    if len(labels)!=1:raise FrameError('No unique existing target net label at source port pin')
    shape={'input':'input','output':'output','bidirectional':'bidirectional','passive':'passive'}.get(pins[0].kind)
    if shape is None:raise FrameError('Unknown port pin direction')
    old=deepcopy(labels[0]);one(labels[0],'shape')[1]=S(shape)
    return {'source_record':row.identifier,'wire':wire,'name':name,'pin_type':pins[0].kind,
            'target_uuid':value(labels[0],'uuid'),'shape':shape,'changed':labels[0]!=old,
            'scope':'source pin direction on an existing WIRE.NET label; connectivity unchanged; no hierarchy inferred'}

def unresolved_graphics(pages,docs,restored_images=()):
    """Retain raw unsupported records from the actually referenced source docs."""
    referenced={p.uuid:p for p in pages}
    design=SimpleNamespace(lookup=lambda k,t:docs[k])
    associations=[]
    for page in pages:
        parents=by_parent(page)
        for row in (r for r in page.records if r.kind=='COMPONENT'):
            try:
                inst=component(design,row,parents[row.identifier])
                if inst.symbol in docs:referenced[inst.symbol]=docs[inst.symbol]
            except (ValueError,KeyError,TypeError) as exc:
                associations.append({'document':page.uuid,'record':row.identifier,'line':row.line,
                                     'reason':str(exc),'raw':row.data})
    found=[]
    for doc in referenced.values():
        for row in doc.records:
            if row.kind=='OBJ' and (doc.uuid,row.identifier) in restored_images:
                continue
            if row.kind in ('ELLIPSE','BEZIER','TABLE','OBJ','META_PLACEHOLDER'):
                reason='source object not yet mapped; geometry/style semantics must be verified separately'
                if row.kind=='ELLIPSE' and any(isinstance(row.data.get(k),(int,float)) and row.data[k]<0 for k in ('radiusX','radiusY')):
                    reason='negative-radius source variant and default fill/style require verification'
                found.append({'document':doc.uuid,'document_type':doc.kind,'record':row.identifier,
                              'line':row.line,'kind':row.kind,'reason':reason,'raw':row.data})
    return {'unsupported_graphics':found,'conflicting_associations':associations}

def repair_source_page(document,page,docs):
    shift=source_transform(document,page);parents=by_parent(page)
    lookup=lambda key,kind: docs[key] if key in docs and docs[key].kind==kind else (_ for _ in ()).throw(FrameError(f'Missing {kind} {key}'))
    design=SimpleNamespace(lookup=lookup)
    targets={value(s,'uuid'):s for s in nodes(document,'symbol')}
    if len(targets)!=len(nodes(document,'symbol')):raise FrameError('Duplicate target component UUID')
    result={'texts':[],'properties':[],'ports':[],'diagnostics':[],'source_transform_mm':shift}
    for row in page.records:
        if row.kind=='TEXT':
            matches=[t for t in nodes(document,'text') if value(t,'uuid')==uid(page.uuid,row.identifier,'graphic')]
            try:
                if len(matches)!=1:raise FrameError('Missing or duplicate target text')
                if row.data.get('fontFamily') is not None and not isinstance(row.data['fontFamily'],str):
                    raise FrameError('Unknown font family value')
                normalized=deepcopy(row);normalized.data['fontFamily']=None
                scratch=deepcopy(matches[0]);note=repair_text(scratch,normalized,shift)
                changed=scratch!=matches[0];matches[0][:]=scratch
                result['texts'].append({'record':row.identifier,'changed':changed,'font':'KiCad Font',
                                        'source_font_family':row.data.get('fontFamily'),'limitation':note})
            except (FrameError,KeyError,TypeError) as exc:
                result['diagnostics'].append({'record':row.identifier,'kind':'TEXT','reason':str(exc)})
        elif row.kind=='COMPONENT':
            try:
                inst=component(design,row,parents[row.identifier]);lib=lookup(inst.symbol,'SYMBOL')
                typ=meta(lib).get('docType')
                if typ==19:
                    try:result['ports'].append(netport_shape(document,page,row,inst,lib,parents,shift))
                    except (FrameError,Epro2Error,KeyError,TypeError) as exc:
                        result['diagnostics'].append({'record':row.identifier,'kind':'NET_PORT','reason':str(exc),'raw_component':row.data,'attributes':inst.attrs})
                    continue
                symbol=targets.get(uid(page.uuid,'component',row.identifier))
                if symbol is None:continue
                for target_name,source_name in (('Reference','Designator'),('Value','Value'),('Footprint','Footprint'),('Datasheet','Datasheet')):
                    field=inst.fields.get(source_name) or (inst.fields.get('Name') if target_name=='Value' else None)
                    if field is None:continue
                    target=next((p for p in nodes(symbol,'property') if p[1]==target_name),None)
                    try:
                        if target is None:raise FrameError('No target property')
                        xy=[number(field.data[k])*UNIT+shift[i] for i,k in enumerate(('x','y'))]
                        if not all(close(a,b) for a,b in zip(xy,one(target,'at')[1:3])):
                            raise FrameError('Property position no longer matches source')
                        before=deepcopy(target);notes=explicit_property_style(target,field,symbol)
                        if target[2]!=before[2]:raise AssertionError('Electrical property value changed')
                        result['properties'].append({'component':row.identifier,'ref':inst.ref,'property':target_name,
                                                     'source_record':field.identifier,'changed':before!=target,'limitations':notes})
                    except (FrameError,KeyError,TypeError) as exc:
                        result['diagnostics'].append({'record':field.identifier,'kind':'ATTR','reason':str(exc)})
            except (FrameError,Epro2Error,KeyError,TypeError) as exc:
                result['diagnostics'].append({'record':row.identifier,'kind':'COMPONENT','reason':str(exc)})
    return result
