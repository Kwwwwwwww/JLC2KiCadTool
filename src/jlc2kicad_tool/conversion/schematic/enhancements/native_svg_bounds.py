"""Strict painted-bounds reader for KiCad native SVG, not a general SVG engine.

Native stroke-font paths measure actual glyphs, including CJK. Supported circular
arcs use a conservative full-circle bound. Unknown visible geometry is rejected.
Use --no-background-color when exporting so the canvas is not mistaken for ink.
"""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import base64

class BoundsError(ValueError):
    pass

NUMBER = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
TOKEN = re.compile(r'[A-Za-z]|' + NUMBER)
IDENTITY = (1., 0., 0., 1., 0., 0.)

def number(text):
    if not re.fullmatch(NUMBER, str(text).strip()):
        raise BoundsError(f'Non-numeric SVG dimension: {text!r}')
    x = float(text)
    if not math.isfinite(x):
        raise BoundsError('Non-finite SVG coordinate')
    return x

def numbers(text):
    parts = re.findall(NUMBER, text)
    if re.sub(NUMBER, '', text).strip(' ,\r\n\t'):
        raise BoundsError(f'Unexpected numeric syntax: {text!r}')
    return list(map(number, parts))

def multiply(a, b):
    x,y,z,w,u,v = a; A,B,C,D,E,F = b
    return (x*A+z*B, y*A+w*B, x*C+z*D, y*C+w*D, x*E+z*F+u, y*E+w*F+v)

def point(m, p):
    a,b,c,d,e,f=m;x,y=p
    return (a*x+c*y+e,b*x+d*y+f)

def transform(text):
    m = IDENTITY
    cursor = 0
    for match in re.finditer(r'([A-Za-z]+)\s*\(([^()]*)\)', text):
        if text[cursor:match.start()].strip(' ,\t\r\n'):
            raise BoundsError('Unexpected transform syntax')
        # The unmatched prefix is validated separately below; do not evaluate JS/CSS.
        kind, raw = match.groups();v=numbers(raw)
        if kind == 'translate' and len(v) in (1,2):
            t=(1,0,0,1,v[0],v[1] if len(v)==2 else 0)
        elif kind == 'scale' and len(v) in (1,2):
            t=(v[0],0,0,v[-1],0,0)
        elif kind == 'rotate' and len(v) in (1,3):
            a=math.radians(v[0]);c=math.cos(a);s=math.sin(a);t=(c,s,-s,c,0,0)
            if len(v)==3:t=multiply(multiply((1,0,0,1,v[1],v[2]),t),(1,0,0,1,-v[1],-v[2]))
        elif kind == 'matrix' and len(v)==6:t=tuple(v)
        else:raise BoundsError(f'Unsupported SVG transform {kind}')
        m=multiply(m,t)
        cursor = match.end()
    if text[cursor:].strip(' ,\r\n\t'):
        raise BoundsError('Malformed transform')
    return m

def union(a,b):
    if a is None:return b
    if b is None:return a
    return [min(a[0],b[0]),min(a[1],b[1]),max(a[2],b[2]),max(a[3],b[3])]

def points_box(points):
    if not points:return None
    xs,ys=zip(*points)
    return [min(xs),min(ys),max(xs),max(ys)]

def circle_box(cx,cy,r,m):
    x,y=point(m,(cx,cy));a,b,c,d,_,_=m
    rx=r*math.hypot(a,c);ry=r*math.hypot(b,d)
    return [x-rx,y-ry,x+rx,y+ry]

def path_box(data,m):
    tokens=TOKEN.findall(data)
    if TOKEN.sub('',data).strip(' ,\r\n\t'):
        raise BoundsError('Unexpected SVG path syntax')
    i=0;command=None;current=None;start=None;box=None
    while i<len(tokens):
        if re.fullmatch('[A-Za-z]',tokens[i]):
            command=tokens[i];i+=1
            if command=='Z':
                if start is None:raise BoundsError('Close without subpath')
                current=start;continue
        if command not in ('M','L','A'):
            raise BoundsError(f'Unverified native SVG path command {command}')
        count=7 if command=='A' else 2
        if i+count>len(tokens):raise BoundsError('Incomplete SVG path')
        v=list(map(number,tokens[i:i+count]));i+=count
        if command in ('M','L'):
            if command=='L' and current is None:raise BoundsError('Line without initial move')
            current=tuple(v);box=union(box,points_box([point(m,current)]))
            if command=='M':start=current;command='L'
        else:
            if current is None:raise BoundsError('Arc without start')
            rx,ry,rotation,large,sweep,x,y=v
            if rx<0 or ry<0 or large not in (0,1) or sweep not in (0,1):
                raise BoundsError('Invalid arc parameters')
            if not math.isclose(rx,ry,rel_tol=1e-8,abs_tol=1e-8):
                raise BoundsError('Native elliptical SVG arcs are not yet verified')
            end=(x,y);dx=current[0]-x;dy=current[1]-y;chord=math.hypot(dx,dy)
            if rx==0 or chord==0:
                box=union(box,points_box([point(m,current),point(m,end)]))
            else:
                r=max(rx,chord/2)
                sign=-1 if large==sweep else 1
                h=math.sqrt(max(0,r*r-chord*chord/4))
                cx=(current[0]+x)/2+sign*h*dy/chord
                cy=(current[1]+y)/2-sign*h*dx/chord
                box=union(box,circle_box(cx,cy,r,m))
            current=end
    return box

STYLE_KEYS={'fill','fill-opacity','stroke','stroke-opacity','stroke-width','stroke-linecap','stroke-linejoin',
            'stroke-miterlimit','stroke-dasharray','stroke-dashoffset','fill-rule','opacity','visibility','display'}

def painted_bounds(path:Path):
    tree=ET.parse(path);root=tree.getroot()
    if root.tag.split('}')[-1]!='svg':raise BoundsError('Not an SVG')
    view=numbers(root.get('viewBox',''))
    if len(view)!=4 or view[:2]!=[0,0] or min(view[2:])<=0:
        raise BoundsError('Unsupported SVG viewport')
    counts=Counter();box=None;images=[]
    def visit(e,parent_style,m,parent_opacity=1):
        nonlocal box
        tag=e.tag.split('}')[-1]
        if tag in ('title','desc','metadata'):return
        style=dict(parent_style)
        own={}
        for item in e.get('style','').split(';'):
            if item.strip():
                k,v=item.split(':',1);own[k.strip()]=v.strip()
        own.update({k:v for k,v in e.attrib.items() if k in STYLE_KEYS})
        unknown=set(own)-STYLE_KEYS
        if unknown:raise BoundsError(f'Unverified SVG styles: {sorted(unknown)}')
        style.update(own)
        opacity=parent_opacity*number(own.get('opacity','1'))
        if opacity==0 or style.get('display')=='none':return
        if style.get('visibility','visible') not in ('visible','hidden','collapse'):
            raise BoundsError('Unknown SVG visibility')
        visible=style.get('visibility','visible')=='visible'
        m=multiply(m,transform(e.get('transform','')))
        if tag in ('svg','g'):
            allowed_group=({'version','width','height','viewBox','style','transform'} if tag=='svg'
                           else {'style','transform','class','id'}) | STYLE_KEYS
            if set(e.attrib)-allowed_group:raise BoundsError(f'Unsupported {tag} attributes: {set(e.attrib)-allowed_group}')
            for child in e:visit(child,style,m,opacity)
            return
        if not visible:return
        if tag=='image':
            allowed={'x','y','width','height','transform','style','preserveAspectRatio','href',
                     '{http://www.w3.org/1999/xlink}href'} | STYLE_KEYS
            if set(e.attrib)-allowed:raise BoundsError('Unsupported image attributes')
            href=e.get('href',e.get('{http://www.w3.org/1999/xlink}href',''))
            if not href.startswith('data:image/png;base64,'):raise BoundsError('Only embedded PNG SVG images verified')
            from .embedded_images import pixel_digest
            encoded=re.sub(r'[ \t\r\n]','',href.split(',',1)[1])
            pixels=pixel_digest(base64.b64decode(encoded+'='*((-len(encoded))%4),validate=True))
            x=number(e.get('x','0'));y=number(e.get('y','0'));w=number(e.get('width','0'));h=number(e.get('height','0'))
            if min(w,h)<=0:raise BoundsError('Invalid image size')
            extent=points_box([point(m,p) for p in ((x,y),(x+w,y),(x,y+h),(x+w,y+h))])
            images.append({'bbox_mm':extent,'pixels':list(pixels[:2]),'pixel_sha256':pixels[2]})
            box=union(box,extent)
            counts['image']+=1
            return
        fill=style.get('fill','black')!='none' and number(style.get('fill-opacity','1'))>0
        stroke=style.get('stroke','none')!='none' and number(style.get('stroke-opacity','1'))>0
        if not fill and not stroke:return
        allowed={'style','transform',*STYLE_KEYS}
        shape=None
        if tag=='path':
            allowed|={'d'};shape=path_box(e.get('d',''),m)
        elif tag=='rect':
            allowed|={'x','y','width','height','rx','ry'}
            x=number(e.get('x','0'));y=number(e.get('y','0'))
            w=number(e.get('width','0'));h=number(e.get('height','0'))
            if min(w,h)<0:raise BoundsError('Negative rectangle size')
            shape=points_box([point(m,p) for p in ((x,y),(x+w,y),(x,y+h),(x+w,y+h))])
        elif tag=='circle':
            allowed|={'cx','cy','r'};r=number(e.get('r','0'))
            if r<0:raise BoundsError('Negative circle radius')
            shape=circle_box(number(e.get('cx','0')),number(e.get('cy','0')),r,m)
        else:raise BoundsError(f'Unsupported visible SVG element {tag}')
        if set(e.attrib)-allowed:raise BoundsError(f'Unsupported {tag} attributes {set(e.attrib)-allowed}')
        if shape is None:return
        if stroke:
            width=number(style.get('stroke-width','1'))
            if width<0:raise BoundsError('Negative stroke width')
            if style.get('stroke-linecap','butt') not in ('round','butt') or style.get('stroke-linejoin','miter')!='round':
                raise BoundsError('Only round joins and round/butt caps are verified')
            a,b,c,d,_,_=m
            px=width/2*math.hypot(a,c);py=width/2*math.hypot(b,d)
            shape=[shape[0]-px,shape[1]-py,shape[2]+px,shape[3]+py]
        box=union(box,shape);counts[tag]+=1
    visit(root,{},IDENTITY)
    return {'paper_mm':view[2:], 'paint_bbox_mm':box, 'painted_shapes':dict(counts),'images':images,
            'all_ink_inside':box is None or (box[0]>=-1e-7 and box[1]>=-1e-7 and box[2]<=view[2]+1e-7 and box[3]<=view[3]+1e-7),
            'arc_bounds':'conservative full-circle enclosure; all actual glyph outlines measured'}
