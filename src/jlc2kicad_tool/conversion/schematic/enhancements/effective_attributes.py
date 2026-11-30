"""Explicit display attributes; binding values and unknown inheritance stay intact."""
from copy import deepcopy
from html import unescape
from types import SimpleNamespace
from .layout import S,nodes,one,value,number,uid,UNIT,ALIGNMENTS,FrameError,repair_text
from jlc2kicad_tool.conversion.schematic.epro2_schematic import graphic

BINDINGS={'Device','Symbol','Footprint','Unique ID'}
FIXED={'Designator','Value','Name','Footprint','Datasheet'}

def display_data(row):
    d=deepcopy(row.data)
    if d.get('keyVisible') is not False:raise FrameError('Attribute key visibility or key/value delimiter unverified')
    if d.get('valueVisible') is not True:raise FrameError('Attribute visibility inheritance unverified')
    if not isinstance(d.get('value'),str):raise FrameError('Attribute value missing or nontext')
    if d.get('key') in BINDINGS or str(d.get('key','')).startswith('@'):
        raise FrameError('Binding or dynamic attribute needs a separate display resolver')
    if d.get('rotation')!=0 or d.get('align') not in ALIGNMENTS:raise FrameError('Attribute rotation/alignment outside verified subset')
    if number(d.get('fontSize'))<=0:raise FrameError('Attribute requires explicit positive font size')
    number(d.get('x'));number(d.get('y'));d['fontFamily']=None
    return d

def repair_attributes(document,page,shift):
    result={'mapped':[],'diagnostics':[],'display_mismatches':[]}
    components={r.identifier:r for r in page.records if r.kind=='COMPONENT'}
    for row in page.records:
        if row.kind!='ATTR':continue
        d=row.data;key=d.get('key');parent=d.get('parentId');visible=d.get('valueVisible')
        # Never hide/delete electrical labels to emulate a hidden source value.
        if key=='NET' and visible is False and isinstance(d.get('value'),str):
            labels=[n for n in nodes(document,'global_label') if n[1]==unescape(d['value'])]
            if labels:result['display_mismatches'].append({'record':row.identifier,'kind':'NET','reason':'Source NET hidden; target electrical label visible; equivalent representation unverified','target_uuids':[value(n,'uuid') for n in labels],'raw':d})
        if parent not in components or key in FIXED:continue
        if visible is False:continue
        try:
            data=display_data(row)
            comp=components[parent]
            if comp.data.get('rotation')!=0 or comp.data.get('isMirror') is not False:
                raise FrameError('Rotated/mirrored parent attribute not supported')
            source=SimpleNamespace(kind='TEXT',identifier=row.identifier,data=data)
            target=graphic(source,lambda p:tuple(round(p[i]*UNIT+shift[i],6) for i in range(2)))
            repair_text(target,source,shift)
            ident=uid(page.uuid,row.identifier,'attribute-display');target.append([S('uuid'),ident])
            matches=[n for n in nodes(document,'text') if value(n,'uuid')==ident]
            if len(matches)>1:raise FrameError('Duplicate attribute display UUID')
            if matches:matches[0][:]=target
            else:document.append(target)
            result['mapped'].append({'record':row.identifier,'target_uuid':ident,'key':key,'binding_unchanged':True})
        except (ValueError,KeyError,TypeError) as exc:
            result['diagnostics'].append({'record':row.identifier,'kind':'ATTR','reason':str(exc),'raw':d})
    return result
