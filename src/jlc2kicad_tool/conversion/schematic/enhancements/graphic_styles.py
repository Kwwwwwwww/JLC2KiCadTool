"""Explicit string stroke enums only; unknown fill/theme semantics are diagnosed."""
from copy import deepcopy
from .layout import S,nodes,one,value,uid,FrameError

STROKES={'SOLID':'solid','SHORT_DASH':'dash','DOT':'dot','DOT_DASH':'dash_dot'}
KINDS={'RECT','CIRCLE','ARC','LINE','POLY'}

def apply_style(target,data):
    out=deepcopy(target);notes=[]
    stroke=data.get('strokeStyle')
    if stroke is not None:
        if stroke not in STROKES:raise FrameError('Unknown source stroke style')
        target_stroke=one(out,'stroke')
        if target_stroke is None or one(target_stroke,'type') is None:raise FrameError('Missing target stroke')
        one(target_stroke,'type')[1]=S(STROKES[stroke])
        if stroke!='SOLID':notes.append('Line pattern category mapped; exact dash period uses KiCad defaults')
    else:notes.append('Source stroke style inherits an unverified default')
    if data.get('strokeColor') is not None:notes.append('Explicit source stroke color not represented')
    if data.get('fillColor')=='' or data.get('fillStyle')=='NONE':
        if data.get('fillColor')=='' and data.get('fillStyle') not in (None,'NONE'):
            raise FrameError('Conflicting fill style and no-fill color')
        fill=one(out,'fill')
        if fill is not None:one(fill,'type')[1]=S('none')
    elif data.get('fillStyle') is not None or data.get('fillColor') is not None:
        notes.append('Source fill/color requires verified theme or target-color mapping')
    else:notes.append('Source fill default not verified')
    target[:]=out
    return notes

def repair_page_styles(document,page):
    result={'mapped':[],'diagnostics':[]}
    for row in page.records:
        if row.kind not in KINDS or row.kind=='LINE' and row.data.get('lineGroup'):continue
        try:
            targets=[n for n in document[1:] if isinstance(n,list) and value(n,'uuid')==uid(page.uuid,row.identifier,'graphic')]
            if len(targets)!=1:raise FrameError('Graphic has no unique target UUID')
            before=deepcopy(targets[0]);notes=apply_style(targets[0],row.data)
            result['mapped'].append({'record':row.identifier,'changed':before!=targets[0],'limitations':notes})
        except (ValueError,KeyError,TypeError) as exc:
            result['diagnostics'].append({'record':row.identifier,'kind':row.kind,'reason':str(exc),'raw':row.data})
    return result
